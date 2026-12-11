"""Buyer-facing features on top of the core pipeline:
notes & call log, chase-vendor email drafts, vendor scorecards, delay trend, weekly PDF report."""
from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import get_session
from .deps import current_org
from .models import Email, Extraction, Organization, PONote, PurchaseOrder, RiskEvent, Vendor, utcnow

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


def _po(db: Session, org: Organization, po_id: int) -> PurchaseOrder:
    po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.id == po_id, PurchaseOrder.org_id == org.id))
    if not po:
        raise HTTPException(404, "PO not found")
    return po


# ------------------------------------------------------- notes & calls ---

class NoteIn(BaseModel):
    kind: str = "note"  # note | call | chase
    text: str


def note_out(n: PONote) -> dict:
    return {"id": n.id, "po_id": n.po_id, "kind": n.kind, "text": n.text, "created_at": n.created_at.isoformat()}


@router.get("/pos/{po_id}/notes")
def list_notes(po_id: int, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    _po(db, org, po_id)
    return [note_out(n) for n in db.scalars(select(PONote).where(PONote.po_id == po_id).order_by(PONote.created_at.desc()))]


@router.post("/pos/{po_id}/notes")
def add_note(po_id: int, body: NoteIn, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    _po(db, org, po_id)
    if body.kind not in {"note", "call", "chase"}:
        raise HTTPException(400, "kind must be note, call or chase")
    text = body.text.strip()
    if not text:
        raise HTTPException(400, "Write something first")
    n = PONote(org_id=org.id, po_id=po_id, kind=body.kind, text=text[:4000])
    db.add(n)
    db.commit()
    return note_out(n)


# -------------------------------------------------------- chase vendor ---

def _vendor_email(db: Session, po: PurchaseOrder) -> str:
    v = po.vendor
    if v and v.contact_emails:
        return v.contact_emails[0]
    last = db.scalar(select(Email).join(Extraction, Extraction.email_id == Email.id)
                     .where(Extraction.po_id == po.id).order_by(Email.received_at.desc()))
    return last.from_address if last else ""


def template_chase(po: PurchaseOrder, org: Organization, today: date) -> tuple[str, str]:
    codes = set(po.risk_codes or [])
    need = po.need_by_date.strftime("%d %b %Y")
    num = po.po_number if po.po_number.upper().startswith("PO") else f"PO {po.po_number}"
    ref = f"{num} ({po.item}{', qty ' + str(po.quantity) if po.quantity else ''})"
    if "overdue" in codes:
        ask = (f"{ref} was due on {need} and we have not received it yet. "
               "Please share the dispatch status and the exact delivery date today.")
        subject = f"Urgent: {po.po_number} overdue since {need}"
    elif "eta_after_need_by" in codes or "delay_past_need_by" in codes:
        eta = po.vendor_eta.strftime("%d %b") if po.vendor_eta else "the revised date"
        ask = (f"Thank you for the update on {ref}. A delivery on {eta} is after our need-by date of {need}, "
               "which will affect our production. Can you dispatch earlier, even as a partial shipment, so it reaches us by "
               f"{need}? Please confirm by tomorrow.")
        subject = f"{po.po_number}: we need delivery by {need}"
    elif "partial" in codes:
        ask = (f"We have noted the partial dispatch against {ref}. Please confirm when the balance quantity "
               f"will be dispatched and share the LR / tracking number. We need the full quantity by {need}.")
        subject = f"{po.po_number}: balance quantity dispatch date"
    elif "no_response" in codes or "stale" in codes:
        ask = (f"We have not received an update on {ref}. Please confirm the order and share the expected "
               f"dispatch date. We need it delivered by {need}.")
        subject = f"{po.po_number}: please confirm order and dispatch date"
    elif "not_dispatched" in codes:
        ask = (f"{ref} is due on {need} and we have not received dispatch details yet. "
               "Please share the dispatch date and LR / tracking number today.")
        subject = f"{po.po_number}: dispatch details needed"
    elif "hedging" in codes or "delay_no_date" in codes:
        ask = (f"Regarding {ref}, we need a firm delivery date to plan our production. "
               f"Please confirm a committed date (our need-by is {need}) and let us know if anything is blocking it.")
        subject = f"{po.po_number}: firm delivery date needed"
    else:
        ask = f"Please share the current status of {ref}. We need it delivered by {need}."
        subject = f"{po.po_number}: status update"
    sign = "\n".join(x for x in [(org.owner_name or "").strip(), org.name] if x)
    body = f"Dear {po.vendor.name if po.vendor else 'Sir/Madam'} team,\n\n{ask}\n\nThank you,\n{sign}"
    return subject, body


def llm_chase(po: PurchaseOrder, org: Organization, quote: str | None) -> tuple[str, str] | None:
    if not settings.llm_enabled:
        return None
    try:
        import anthropic
        client = anthropic.Anthropic(api_key=settings.anthropic_api_key, timeout=settings.llm_timeout_s, max_retries=1)
        facts = (f"PO {po.po_number}; item {po.item}; qty {po.quantity}; vendor {po.vendor.name if po.vendor else ''}; "
                 f"our need-by date {po.need_by_date:%d %b %Y}; vendor ETA {po.vendor_eta or 'not given'}; "
                 f"tracking {po.tracking_number or 'none'}; problems: {'; '.join(po.risk_reasons or [])}; "
                 f"vendor's last words: {quote or 'none'}; sender: {org.owner_name or ''}, {org.name}")
        msg = client.messages.create(
            model=settings.anthropic_model, max_tokens=500,
            system=("You write short, polite but firm follow-up emails from an Indian buyer to a supplier about a purchase order. "
                    "Plain English, no flattery, max 90 words in the body, one clear ask with a deadline. "
                    "Reply exactly as:\nSUBJECT: <subject>\n\n<body ending with the sender's name and company>"),
            messages=[{"role": "user", "content": facts}])
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
        if text.upper().startswith("SUBJECT:"):
            first, _, rest = text.partition("\n")
            return first.split(":", 1)[1].strip(), rest.strip()
    except Exception as e:
        log.warning("LLM chase draft failed, using template: %s", e)
    return None


@router.post("/pos/{po_id}/chase")
def chase_draft(po_id: int, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    po = _po(db, org, po_id)
    ev = db.scalar(select(RiskEvent).where(RiskEvent.po_id == po.id).order_by(RiskEvent.created_at.desc()))
    drafted = llm_chase(po, org, ev.evidence_quote if ev else None)
    subject, body = drafted or template_chase(po, org, date.today())
    return {"to": _vendor_email(db, po), "subject": subject, "body": body, "drafted_by": "ai" if drafted else "template"}


# ---------------------------------------------------- vendor scorecards ---

def scorecards(db: Session, org: Organization) -> list[dict]:
    vendors = list(db.scalars(select(Vendor).where(Vendor.org_id == org.id)))
    pos = list(db.scalars(select(PurchaseOrder).where(PurchaseOrder.org_id == org.id)))
    exts = list(db.scalars(select(Extraction).where(Extraction.org_id == org.id, Extraction.po_id.is_not(None))))
    first_reply: dict[int, datetime] = {}
    delay_reports: dict[int, int] = {}
    for e in exts:
        if e.data.get("status") == "po_sent":
            continue
        t = e.email.received_at
        if e.po_id not in first_reply or t < first_reply[e.po_id]:
            first_reply[e.po_id] = t
        if e.data.get("status") in {"delayed", "partial"}:
            delay_reports[e.po_id] = delay_reports.get(e.po_id, 0) + 1
    out = []
    for v in vendors:
        mine = [p for p in pos if p.vendor_id == v.id]
        if not mine:
            continue
        open_ = [p for p in mine if p.status == "open"]
        flagged = [p for p in open_ if p.risk_level in {"late", "at_risk"}]
        done = [p for p in mine if p.status == "delivered" and p.delivered_at]
        on_time = [p for p in done if p.delivered_at.date() <= p.need_by_date]
        late_days = [(p.delivered_at.date() - p.need_by_date).days for p in done if p.delivered_at.date() > p.need_by_date]
        replies = [(first_reply[p.id] - datetime.combine(p.order_date, datetime.min.time())).total_seconds() / 86400
                   for p in mine if p.id in first_reply]
        replies = [r for r in replies if r >= 0]
        on_time_rate = len(on_time) / len(done) if done else None
        reply_days = sum(replies) / len(replies) if replies else None
        # Reliability: mostly on-time delivery, partly how fast they answer. Only scored with some history.
        score = None
        if on_time_rate is not None:
            speed = 1 - min((reply_days if reply_days is not None else 5) / 5, 1)
            score = round(on_time_rate * 75 + speed * 25)
        out.append({
            "vendor_id": v.id, "name": v.name, "contact": (v.contact_emails or [None])[0] or (("@" + v.email_domains[0]) if v.email_domains else None),
            "total_pos": len(mine), "open_pos": len(open_), "flagged": len(flagged), "delivered": len(done),
            "on_time_rate": round(on_time_rate, 3) if on_time_rate is not None else None,
            "avg_days_late": round(sum(late_days) / len(late_days), 1) if late_days else 0,
            "avg_reply_days": round(reply_days, 1) if reply_days is not None else None,
            "delay_reports": sum(delay_reports.get(p.id, 0) for p in mine),
            "score": score,
        })
    out.sort(key=lambda x: (x["score"] is None, x["score"] if x["score"] is not None else 0, -x["flagged"]))
    return out


@router.get("/vendors/scorecards")
def vendor_scorecards(org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    return scorecards(db, org)


# ---------------------------------------------------------- delay trend ---

def week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def trend(db: Session, org: Organization, weeks: int = 8, today: date | None = None) -> list[dict]:
    today = today or date.today()
    starts = [week_start(today) - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    rows = {s: {"week_start": s.isoformat(), "delay_emails": 0, "flags": 0, "delivered_on_time": 0, "delivered_late": 0} for s in starts}
    first = starts[0]
    for e in db.scalars(select(Extraction).where(Extraction.org_id == org.id)):
        if e.data.get("status") in {"delayed", "partial"}:
            w = week_start(e.email.received_at.date())
            if w >= first and w in rows:
                rows[w]["delay_emails"] += 1
    for ev in db.scalars(select(RiskEvent).where(RiskEvent.org_id == org.id, RiskEvent.level.in_(["at_risk", "late"]))):
        w = week_start(ev.created_at.date())
        if w in rows:
            rows[w]["flags"] += 1
    for p in db.scalars(select(PurchaseOrder).where(PurchaseOrder.org_id == org.id, PurchaseOrder.delivered_at.is_not(None))):
        w = week_start(p.delivered_at.date())
        if w in rows:
            rows[w]["delivered_on_time" if p.delivered_at.date() <= p.need_by_date else "delivered_late"] += 1
    return [rows[s] for s in starts]


@router.get("/stats/trend")
def delay_trend(weeks: int = 8, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    return trend(db, org, max(2, min(weeks, 26)))


# ------------------------------------------------------ weekly PDF report ---

_ASCII = str.maketrans({"—": "-", "–": "-", "“": '"', "”": '"', "‘": "'", "’": "'", "…": "...", "→": "->", "₹": "Rs ", "·": "-", "•": "-"})


def _t(s) -> str:
    return str(s if s is not None else "").translate(_ASCII).encode("latin-1", "replace").decode("latin-1")


@router.get("/reports/weekly.pdf")
def weekly_report(org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    try:
        from fpdf import FPDF
    except ImportError:
        raise HTTPException(501, "PDF reports need one extra package. Run: pip install fpdf2")
    from .risk import SEVERITY

    today = date.today()
    start = today - timedelta(days=6)
    pos = list(db.scalars(select(PurchaseOrder).where(PurchaseOrder.org_id == org.id)))
    open_ = [p for p in pos if p.status == "open"]
    counts = {k: sum(1 for p in open_ if p.risk_level == k) for k in ("late", "at_risk", "watch", "on_track")}
    flagged = sorted([p for p in open_ if p.risk_level in {"late", "at_risk", "watch"}],
                     key=lambda p: (-SEVERITY[p.risk_level], p.need_by_date))
    week_emails = db.scalars(select(Email).where(Email.org_id == org.id, Email.received_at >= datetime.combine(start, datetime.min.time()))).all()
    delivered_week = [p for p in pos if p.delivered_at and p.delivered_at.date() >= start]
    cards = scorecards(db, org)

    pdf = FPDF(format="A4")
    pdf.set_auto_page_break(True, margin=16)
    pdf.add_page()
    pdf.set_fill_color(14, 14, 17)
    pdf.rect(0, 0, 210, 34, "F")
    pdf.set_fill_color(212, 242, 90)
    pdf.rect(14, 12, 9, 2.6, "F")
    pdf.rect(17, 16.5, 9, 2.6, "F")
    pdf.set_text_color(243, 244, 248)
    pdf.set_font("Helvetica", "B", 17)
    pdf.set_xy(30, 9.5)
    pdf.cell(0, 8, "Slip Watch weekly report")
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_text_color(160, 162, 172)
    pdf.set_xy(30, 18)
    who = f"{org.owner_name} - " if org.owner_name else ""
    pdf.cell(0, 6, _t(f"{who}{org.name}  |  {start:%d %b} to {today:%d %b %Y}"))

    pdf.set_text_color(14, 14, 17)
    pdf.set_y(42)
    boxes = [("Late", counts["late"], (255, 75, 62)), ("At risk", counts["at_risk"], (255, 138, 51)),
             ("Watch", counts["watch"], (201, 150, 42)), ("On track", counts["on_track"], (52, 173, 116))]
    x = 14
    for label, n, rgb in boxes:
        pdf.set_draw_color(220, 222, 232)
        pdf.rect(x, 42, 43, 24)
        pdf.set_fill_color(*rgb)
        pdf.rect(x, 42, 1.6, 24, "F")
        pdf.set_xy(x + 5, 44)
        pdf.set_font("Helvetica", "", 9)
        pdf.cell(30, 5, label)
        pdf.set_xy(x + 5, 51)
        pdf.set_font("Helvetica", "B", 20)
        pdf.cell(30, 10, str(n))
        x += 46
    pdf.set_xy(14, 70)
    pdf.set_font("Helvetica", "", 9.5)
    pdf.set_text_color(80, 84, 100)
    pdf.cell(0, 6, _t(f"This week: {len(week_emails)} vendor emails read, {len(delivered_week)} orders delivered, "
                      f"{len(open_)} orders open."))

    def section(title: str):
        pdf.ln(10)
        pdf.set_x(14)
        pdf.set_text_color(14, 14, 17)
        pdf.set_font("Helvetica", "B", 12.5)
        pdf.cell(0, 7, title, new_x="LMARGIN", new_y="NEXT")
        pdf.ln(1)

    def table(headers: list[str], widths: list[float], rows: list[list[str]], empty: str):
        pdf.set_x(14)
        pdf.set_font("Helvetica", "B", 8.5)
        pdf.set_fill_color(236, 238, 248)
        pdf.set_text_color(70, 75, 96)
        for h, w in zip(headers, widths):
            pdf.cell(w, 7, h, border=0, fill=True)
        pdf.ln(7)
        pdf.set_font("Helvetica", "", 8.5)
        pdf.set_text_color(14, 14, 17)
        if not rows:
            pdf.set_x(14)
            pdf.cell(sum(widths), 8, empty)
            pdf.ln(8)
        for r in rows:
            pdf.set_x(14)
            for v, w in zip(r, widths):
                txt = _t(v)
                while pdf.get_string_width(txt) > w - 2 and len(txt) > 3:
                    txt = txt[:-4] + "..."
                pdf.cell(w, 7, txt)
            pdf.ln(7)
            pdf.set_draw_color(230, 232, 240)
            pdf.line(14, pdf.get_y(), 14 + sum(widths), pdf.get_y())

    label = {"late": "Late", "at_risk": "At risk", "watch": "Watch"}
    section("Orders that need attention")
    table(["Status", "PO", "Vendor", "Need-by", "Vendor ETA", "Why"], [17, 22, 40, 19, 20, 64],
          [[label[p.risk_level], p.po_number, p.vendor.name if p.vendor else "", f"{p.need_by_date:%d %b}",
            f"{p.vendor_eta:%d %b}" if p.vendor_eta else "-", (p.risk_reasons or [""])[0]] for p in flagged],
          "Nothing needs attention. All open orders are on track.")
    section("Vendor scorecards")
    table(["Vendor", "Open", "Flagged", "On-time", "Avg late", "Reply time", "Score"], [56, 15, 17, 20, 20, 22, 32],
          [[c["name"], c["open_pos"], c["flagged"], f"{round(c['on_time_rate'] * 100)}%" if c["on_time_rate"] is not None else "-",
            f"{c['avg_days_late']} d" if c["delivered"] else "-", f"{c['avg_reply_days']} d" if c["avg_reply_days"] is not None else "-",
            f"{c['score']}/100" if c["score"] is not None else "not enough history"] for c in cards],
          "No vendors yet.")
    pdf.set_auto_page_break(False)
    pdf.set_y(-14)
    pdf.set_font("Helvetica", "", 7.5)
    pdf.set_text_color(140, 144, 160)
    pdf.cell(0, 5, _t(f"Generated by Slip Watch on {today:%d %b %Y}"))
    data = bytes(pdf.output())
    fname = f"slip-watch-weekly-{today:%Y-%m-%d}.pdf"
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{fname}"'})
