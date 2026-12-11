"""The end-to-end flow: email in -> extract -> match -> re-score POs -> alert."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import alerts
from .config import settings
from .email_parser import ParsedEmail
from .extractor import Extractor
from .matcher import find_vendor, match_pos
from .models import Email, Extraction, Organization, PurchaseOrder, RiskEvent, Vendor, utcnow
from .po_intake import _vendor_recipient, intake, is_own, learn_own_address, looks_like_po
from .risk import SEVERITY, POState, Signal, evaluate

log = logging.getLogger(__name__)
_extractor: Extractor | None = None
LEVEL_LABEL = {"late": "LATE", "at_risk": "AT RISK", "watch": "WATCH", "on_track": "On track"}


def get_extractor() -> Extractor:
    global _extractor
    if _extractor is None:
        _extractor = Extractor()
    return _extractor


def open_pos(db: Session, org_id: int) -> list[PurchaseOrder]:
    return list(db.scalars(select(PurchaseOrder).where(PurchaseOrder.org_id == org_id, PurchaseOrder.status == "open")))


def _po_dict(p: PurchaseOrder) -> dict:
    return {"po_number": p.po_number, "item": p.item, "quantity": p.quantity, "need_by_date": p.need_by_date.isoformat()}


def process_email(db: Session, org: Organization, parsed: ParsedEmail, today: date | None = None) -> Email:
    if parsed.message_id:
        dup = db.scalar(select(Email).where(Email.org_id == org.id, Email.message_id == parsed.message_id))
        if dup:
            return dup

    em = Email(org_id=org.id, message_id=parsed.message_id, from_address=parsed.from_address,
               subject=parsed.subject[:500], body_text=parsed.full_text, received_at=parsed.received_at)
    db.add(em)
    db.flush()

    try:
        vendors = list(db.scalars(select(Vendor).where(Vendor.org_id == org.id)))
        pos = open_pos(db, org.id)
        vendor = find_vendor(vendors, parsed.from_address)

        # A purchase order the buyer sent (BCC'd or forwarded to us) -> create/update the order.
        own = is_own(org, parsed.from_address)
        po_text = f"{parsed.subject}\n{parsed.full_text}"
        if own or (vendor is None and looks_like_po(po_text) and _vendor_recipient(org, parsed)):
            em.is_vendor_mail = False
            if not looks_like_po(po_text):
                em.processing_status = "ignored"
                db.add(Extraction(org_id=org.id, email_id=em.id, data={"status": "own_mail"}, confidence=1.0, extractor="rules"))
                db.commit()
                return em
            res = intake(db, org, parsed, em.id)
            if not own and res.po:
                learn_own_address(org, parsed.from_address)
            em.processing_status = "processed" if res.po else "needs_review"
            if res.po:
                reevaluate_po(db, org, res.po, today, send_alerts=False)
            db.commit()
            return em

        candidates = [p for p in pos if vendor and p.vendor_id == vendor.id] or pos

        ext, extractor_name = get_extractor().extract(parsed, [_po_dict(p) for p in candidates])
        em.is_vendor_mail = bool(vendor) or ext.is_vendor_shipment_email
        data = ext.model_dump(mode="json")

        if not ext.is_vendor_shipment_email and not vendor:
            em.processing_status = "ignored"
            db.add(Extraction(org_id=org.id, email_id=em.id, data=data, confidence=ext.confidence, extractor=extractor_name))
            db.commit()
            return em

        matches = match_pos(ext.po_numbers, f"{parsed.subject}\n{parsed.full_text}", parsed.from_address, pos, vendors)
        if not matches:
            em.processing_status = "needs_review"
            db.add(Extraction(org_id=org.id, email_id=em.id, data=data, confidence=ext.confidence, extractor=extractor_name))
            db.commit()
            return em

        low_conf = False
        for m in matches:
            conf = round(min(ext.confidence, m.confidence), 3)
            low_conf |= conf < settings.min_alert_confidence
            db.add(Extraction(org_id=org.id, email_id=em.id, po_id=m.po.id, match_method=m.method,
                              data=data, confidence=conf, extractor=extractor_name))
        em.processing_status = "needs_review" if low_conf else "processed"
        db.flush()
        for m in matches:
            reevaluate_po(db, org, m.po, today)
        db.commit()
    except Exception as e:
        db.rollback()
        log.exception("processing failed for email from %s", parsed.from_address)
        em = Email(org_id=org.id, message_id=parsed.message_id, from_address=parsed.from_address,
                   subject=parsed.subject[:500], body_text=parsed.full_text, received_at=parsed.received_at,
                   processing_status="error", error=str(e)[:2000])
        db.add(em)
        db.commit()
    return em


def reevaluate_po(db: Session, org: Organization, po: PurchaseOrder, today: date | None = None,
                  send_alerts: bool = True) -> RiskEvent | None:
    today = today or date.today()
    exts = db.scalars(select(Extraction).where(Extraction.po_id == po.id,
                                               Extraction.confidence >= settings.min_alert_confidence))
    # The buyer's own PO email is not something the vendor said, so it never counts as a vendor reply.
    signals = [Signal(received_at=e.email.received_at, data=e.data, email_id=e.email_id) for e in exts if e.data.get("status") != "po_sent"]
    state = POState(po_number=po.po_number, order_date=po.order_date, need_by_date=po.need_by_date,
                    status=po.status, quantity=po.quantity)
    r = evaluate(state, signals, today, buffer_days=settings.buffer_days,
                 silence_days=settings.silence_days, dispatch_lead_days=settings.dispatch_lead_days)

    old, old_codes = po.risk_level, set(po.risk_codes or [])
    po.risk_level, po.risk_reasons, po.risk_codes = r.level, r.reasons, r.codes
    po.vendor_eta, po.last_vendor_status = r.vendor_eta, r.last_vendor_status
    po.tracking_number, po.last_vendor_contact_at = r.tracking_number, r.last_contact
    po.risk_evaluated_at = utcnow()
    if r.level == "delivered" and po.status == "open":
        po.status = "delivered"
        po.delivered_at = po.delivered_at or r.last_contact or utcnow()

    event = None
    worse = SEVERITY.get(r.level, 0) > SEVERITY.get(old, 1)
    # Same level but a new kind of problem (e.g. silent PO now has a vendor-reported delay) is news too.
    new_problem = r.level in {"at_risk", "late"} and bool(set(r.codes) - old_codes - {"no_response", "stale"})
    if r.level in {"watch", "at_risk", "late"} and (worse or new_problem):
        event = RiskEvent(org_id=org.id, po_id=po.id, level=r.level, previous_level=old, reasons=r.reasons,
                          evidence_quote=r.evidence_quote, email_id=r.email_id)
        db.add(event)
        if send_alerts and r.level in {"at_risk", "late"}:
            vendor = po.vendor.name if po.vendor else ""
            body = (f"PO {po.po_number} ({po.item}) from {vendor}\nNeed-by: {po.need_by_date:%d %b %Y}\n"
                    f"Status: {LEVEL_LABEL[r.level]}\n\nWhy:\n- " + "\n- ".join(r.reasons))
            if r.evidence_quote:
                body += f'\n\nVendor wrote: "{r.evidence_quote}"'
            alerts.dispatch(db, org, "instant", f"[{LEVEL_LABEL[r.level]}] PO {po.po_number} — {vendor}", body)
    return event


def run_daily(db: Session, org: Organization, today: date | None = None) -> dict:
    """Re-score every open PO (catches silence/overdue with no new email), send a digest, purge old bodies."""
    today = today or date.today()
    pos = open_pos(db, org.id)
    events = [e for p in pos if (e := reevaluate_po(db, org, p, today))]
    flagged = sorted((p for p in pos if p.risk_level in {"late", "at_risk", "watch"}),
                     key=lambda p: (-SEVERITY[p.risk_level], p.need_by_date))
    if flagged:
        lines = [f"{len(flagged)} purchase order(s) need attention ({today:%d %b %Y}):\n"]
        for p in flagged:
            lines.append(f"[{LEVEL_LABEL[p.risk_level]}] PO {p.po_number} — {p.vendor.name} — {p.item} — need-by {p.need_by_date:%d %b}")
            lines += [f"    • {r}" for r in p.risk_reasons[:3]]
        alerts.dispatch(db, org, "digest", f"Slip Watch daily digest — {len(flagged)} PO(s) need attention", "\n".join(lines))

    cutoff = datetime.now() - timedelta(days=settings.retention_days)
    purged = 0
    for em in db.scalars(select(Email).where(Email.org_id == org.id, Email.created_at < cutoff, Email.body_text.is_not(None))):
        em.body_text = None
        purged += 1
    db.commit()
    return {"evaluated": len(pos), "new_events": len(events), "flagged": len(flagged), "bodies_purged": purged}
