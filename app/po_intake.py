"""Create orders automatically from the purchase orders the buyer sends to vendors.

The buyer BCCs (or forwards) their Slip Watch address when emailing a PO. We recognise it as
*their own* PO, read the PO number, vendor, items and delivery date (from the body or a PDF),
and create or update the order. If anything essential is missing, it goes to the review queue
with a pre-filled form instead of guessing.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .email_parser import ParsedEmail
from .extractor import DATE_RE, PO_RE, parse_date
from .matcher import find_vendor, norm_po
from .models import Extraction, Organization, PurchaseOrder, Vendor
from .vendors import PUBLIC_DOMAINS, upsert_vendor

log = logging.getLogger(__name__)

# ------------------------------------------------------------- detection ---

PO_DOC = re.compile(r"\bpurchase\s+order\b|\bP\.?\s?O\.?\s*(?:no\.?|number|#)\s*[:#\-]?\s*[A-Z0-9]", re.I)
ACK = re.compile(r"\b(acknowledg\w*|we (?:hereby )?confirm|confirm(?:ed|ing)? (?:the )?receipt|received your (?:po|order|purchase)|"
                 r"thank(?:s| you) for (?:your|the) (?:po|order|purchase)|order is (?:confirmed|accepted)|dispatched|shipped)\b", re.I)
NEED_LABEL = re.compile(
    r"(delivery\s+date|deliver(?:y|ed)?\s+(?:by|on|before)|required\s+(?:by|date|on)|need(?:ed)?[\s-]*by|due\s+date|"
    r"delivery\s+schedule|expected\s+delivery|on\s+or\s+before|latest\s+by|delivery\s+(?:period|timeline)|lead\s+time|"
    r"deliver(?:y)?(?=\s*[:\-–]|\s+(?:within|in)\s+\d))\s*[:\-–]?\s*([^\n]{0,60})",
    re.I)
WITHIN = re.compile(r"within\s+(\d{1,3})\s*(day|week)s?", re.I)
QTY_HINT = re.compile(r"\b(qty|quantity|nos|pcs|units|kgs?|rate|amount)\b", re.I)


def own_list(org: Organization) -> list[str]:
    return [a.lower().strip().lstrip("@") for a in (org.own_addresses or []) if a and a.strip()]


def is_own(org: Organization, address: str) -> bool:
    address = (address or "").lower()
    dom = address.rsplit("@", 1)[-1] if "@" in address else ""
    for a in own_list(org):
        if "@" in a and address == a:
            return True
        if "@" not in a and dom and (dom == a or dom.endswith("." + a)):
            return True
    return False


def looks_like_po(text: str) -> bool:
    """A PO the buyer wrote, not a vendor acknowledging one."""
    return bool(PO_DOC.search(text)) and bool(NEED_LABEL.search(text) or QTY_HINT.search(text)) and not ACK.search(text[:1500])


# ------------------------------------------------------------ extraction ---

class POItem(BaseModel):
    name: str
    quantity: float | None = None
    unit: str | None = None


class PODoc(BaseModel):
    is_purchase_order: bool = True
    po_number: str | None = None
    vendor_name: str | None = None
    vendor_email: str | None = None
    order_date: date | None = None
    need_by_date: date | None = None
    items: list[POItem] = Field(default_factory=list)
    confidence: float = 0.7


UNITS = r"(?:nos?|pcs|pieces|units?|kgs?|kg|mt|tons?|tonnes?|rolls?|boxes|box|sets?|mtrs?|meters?|m|ltrs?|litres?|l|bags?|sheets?|pairs?|dozens?|reels?|cartons?|ctns?)"
ITEM_ROW = re.compile(rf"^\s*(?:\d{{1,3}}[.)]?\s+)?(?P<name>[A-Za-z][^\n|]{{2,70}}?)\s*(?:[-–:|x×]\s*|\s+)(?P<qty>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>{UNITS})\b", re.I | re.M)
TABLE_ROW = re.compile(rf"^\s*\|?\s*\d{{1,3}}\s*\|\s*(?P<name>[^|\n]{{2,70}}?)\s*\|\s*(?P<qty>\d[\d,]*(?:\.\d+)?)\s*(?:(?P<unit>{UNITS})\s*)?\|", re.I | re.M)
ITEM_LABEL = re.compile(r"^\s*(?:item|description|material|product)\s*(?:name)?\s*[:\-]\s*(?P<name>[^\n]{2,80})", re.I | re.M)
QTY_LABEL = re.compile(rf"^\s*(?:qty|quantity)\s*[:\-]\s*(?P<qty>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>{UNITS})?", re.I | re.M)
VENDOR_LABEL = re.compile(r"^\s*(?:vendor|supplier|party|to)\s*(?:name)?\s*[:\-]\s*(?:M/s\.?\s*)?(?P<name>[A-Za-z][^\n,]{2,60})", re.I | re.M)
MS = re.compile(r"\bM/s\.?\s+(?P<name>[A-Z][A-Za-z0-9&.\- ]{2,60}?)(?=\s*(?:,|\n|$))", re.M)
PO_DATE = re.compile(r"\b(?:po|order)\s*date\s*[:\-]?\s*([^\n]{4,30})", re.I)
SKIP_ITEM = re.compile(r"^(total|sub\s*total|gst|cgst|sgst|igst|tax|freight|amount|grand|rate|price|delivery|payment|terms|qty|quantity|s\.?\s?no)\b", re.I)


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def rule_extract(p: ParsedEmail, text: str) -> PODoc:
    ref = p.received_at.date()
    doc = PODoc(confidence=0.75)
    hay = f"{p.subject}\n{text}"
    po = next((m.group(1) for m in PO_RE.finditer(hay) if re.search(r"\d", m.group(1))), None)
    if po:
        # keep the number the way the buyer writes it ("PO-24009", "PO/24/009", "4500123")
        written = re.search(rf"\bP\.?O\.?[\-/ ]?{re.escape(po)}\b", hay, re.I) if re.match(r"^\d", po) else None
        doc.po_number = re.sub(r"[.\s]", "", written.group(0)).upper() if written else po

    for lm in NEED_LABEL.finditer(text):
        tail = lm.group(2)
        w = WITHIN.search(tail) or WITHIN.search(lm.group(0))
        dm = DATE_RE.search(tail)
        if dm:
            doc.need_by_date = parse_date(dm.group(0), ref)
        elif w:
            n = int(w.group(1)) * (7 if w.group(2).lower() == "week" else 1)
            doc.need_by_date = ref + timedelta(days=n)
        if doc.need_by_date:
            break

    pd = PO_DATE.search(text)
    if pd and (dm := DATE_RE.search(pd.group(1))):
        doc.order_date = parse_date(dm.group(0), ref)
    doc.order_date = doc.order_date or ref

    items: list[POItem] = []
    names, qtys = [m.group("name").strip() for m in ITEM_LABEL.finditer(text)], list(QTY_LABEL.finditer(text))
    for i, n in enumerate(names[:10]):  # "Item: X / Qty: N" style first, it's the most explicit
        q = qtys[i] if i < len(qtys) else None
        items.append(POItem(name=n, quantity=_num(q.group("qty")) if q else None, unit=(q.group("unit") if q else None)))
    for rx in (() if items else (TABLE_ROW, ITEM_ROW)):
        for im in rx.finditer(text):
            name = re.sub(r"\s{2,}", " ", im.group("name")).strip(" -:|")
            if SKIP_ITEM.match(name) or PO_RE.search(name) or len(name) < 3:
                continue
            items.append(POItem(name=name, quantity=_num(im.group("qty")), unit=(im.group("unit") or None)))
        if items:
            break
    doc.items = items[:20]

    vm = VENDOR_LABEL.search(text) or MS.search(text)
    if vm:
        doc.vendor_name = vm.group("name").strip(" .,")
    return doc


SYSTEM = ("You read a purchase order that a buyer sent to a supplier (in an email body or attached PDF) and return strict JSON. "
          "Only report what is written. Dates as YYYY-MM-DD, Indian day-first order (05/01 = 5 January). "
          "If delivery is 'within N days', add N days to the PO date.")
USER = """Email sent {sent} from {sender} to {to}
Subject: {subject}
<<<
{text}
>>>
Return ONLY JSON: {{"is_purchase_order": bool, "po_number": str|null, "vendor_name": str|null, "vendor_email": str|null,
"order_date": "YYYY-MM-DD"|null, "need_by_date": "YYYY-MM-DD"|null,
"items": [{{"name": str, "quantity": number|null, "unit": str|null}}], "confidence": number}}"""


def llm_extract(p: ParsedEmail, text: str) -> PODoc | None:
    if not settings.llm_enabled:
        return None
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=settings.llm_timeout_s, max_retries=1)
        msg = client.messages.create(model=settings.anthropic_model, max_tokens=900, system=SYSTEM, messages=[{
            "role": "user", "content": USER.format(sent=p.received_at.date().isoformat(), sender=p.from_address,
                                                   to=", ".join(p.to_addresses) or "unknown", subject=p.subject, text=text[:9000])}])
        raw = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        m = re.search(r"\{.*\}", raw, re.S)
        return PODoc.model_validate(json.loads(m.group(0))) if m else None
    except (ValidationError, json.JSONDecodeError, Exception) as e:  # noqa: BLE001 - any failure falls back to rules
        log.warning("LLM PO extraction failed, using rules: %s", e)
        return None


# --------------------------------------------------------------- intake ---

@dataclass
class IntakeResult:
    status: str  # created | updated | needs_review
    po: PurchaseOrder | None
    draft: dict = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)


def _vendor_recipient(org: Organization, p: ParsedEmail) -> str | None:
    inbound = settings.inbound_domain.lower()
    for a in p.to_addresses:
        dom = a.rsplit("@", 1)[-1]
        if not is_own(org, a) and dom != inbound and not dom.endswith("." + inbound) and a != p.from_address:
            return a
    return None


def _name_from_domain(dom: str) -> str:
    base = dom.split(".")[0]
    return " ".join(w.capitalize() for w in re.split(r"[-_]", base) if w) or dom


def _summarise_items(items: list[POItem]) -> tuple[str, int | None]:
    if not items:
        return "", None
    names = [i.name for i in items]
    label = ", ".join(names[:2]) + (f" +{len(names) - 2} more" if len(names) > 2 else "")
    qty = int(items[0].quantity) if len(items) == 1 and items[0].quantity else None
    return label[:300], qty


def build_draft(db: Session, org: Organization, p: ParsedEmail) -> tuple[dict, str]:
    text = p.full_text
    doc, by = llm_extract(p, text), "ai"
    if doc is None:
        doc, by = rule_extract(p, text), "rules"
    vendors = list(db.scalars(select(Vendor).where(Vendor.org_id == org.id)))
    vemail = (doc.vendor_email or _vendor_recipient(org, p) or "").lower() or None
    known = find_vendor(vendors, vemail) if vemail else None
    if not known and doc.vendor_name:
        known = next((v for v in vendors if v.name.lower() == doc.vendor_name.lower()), None)
    vname = known.name if known else (doc.vendor_name or (_name_from_domain(vemail.split("@")[1]) if vemail and vemail.split("@")[1] not in PUBLIC_DOMAINS else None))
    item, qty = _summarise_items(doc.items)
    draft = {
        "status": "po_sent", "po_numbers": [doc.po_number] if doc.po_number else [], "po_number": doc.po_number,
        "vendor_name": vname, "vendor_email": vemail, "item": item, "quantity": qty,
        "items": [i.model_dump() for i in doc.items], "order_date": (doc.order_date or p.received_at.date()).isoformat(),
        "need_by_date": doc.need_by_date.isoformat() if doc.need_by_date else None,
        "evidence_quote": next((ln.strip() for ln in text.splitlines() if doc.po_number and doc.po_number.split("-")[-1] in ln), "")[:300],
        "confidence": doc.confidence, "read_by": by,
    }
    return draft, by


def save_po(db: Session, org: Organization, d: dict) -> tuple[PurchaseOrder, bool]:
    """Create or update an order from a (possibly user-edited) draft. Returns (po, created)."""
    from .main import parse_any_date  # lazy: main imports pipeline which imports us

    dom = d["vendor_email"].split("@")[1] if d.get("vendor_email") and "@" in d["vendor_email"] else None
    vendor = upsert_vendor(db, org.id, d["vendor_name"], [dom] if dom else [], [d["vendor_email"]] if d.get("vendor_email") else [])
    need_by = parse_any_date(d["need_by_date"])
    order_date = parse_any_date(d["order_date"]) if d.get("order_date") else date.today()
    existing = {norm_po(p.po_number): p for p in db.scalars(select(PurchaseOrder).where(PurchaseOrder.org_id == org.id))}
    po = existing.get(norm_po(d["po_number"]))
    created = po is None
    if created:
        po = PurchaseOrder(org_id=org.id, po_number=d["po_number"].strip(), vendor_id=vendor.id,
                           order_date=order_date, need_by_date=need_by)
        db.add(po)
    po.vendor_id, po.need_by_date = vendor.id, need_by
    po.item = d.get("item") or po.item or ""
    if d.get("quantity"):
        po.quantity = int(d["quantity"])
    if created:
        po.order_date = order_date
    db.flush()
    db.refresh(po)
    return po, created


def intake(db: Session, org: Organization, p: ParsedEmail, email_id: int) -> IntakeResult:
    draft, by = build_draft(db, org, p)
    missing = [k for k, label in (("po_number", "PO number"), ("vendor_name", "vendor"), ("need_by_date", "delivery date")) if not draft.get(k)]
    if missing:
        db.add(Extraction(org_id=org.id, email_id=email_id, data={**draft, "missing": missing}, confidence=draft["confidence"], extractor=by))
        return IntakeResult("needs_review", None, draft, missing)
    po, created = save_po(db, org, draft)
    db.add(Extraction(org_id=org.id, email_id=email_id, po_id=po.id, match_method="po_sent", data=draft, confidence=1.0, extractor=by))
    return IntakeResult("created" if created else "updated", po, draft)


def learn_own_address(org: Organization, sender: str) -> None:
    """First PO recognised without configuration: remember who 'we' are."""
    if not sender or "@" not in sender:
        return
    dom = sender.rsplit("@", 1)[1]
    entry = sender if dom in PUBLIC_DOMAINS else dom
    if entry not in own_list(org):
        org.own_addresses = own_list(org) + [entry]
