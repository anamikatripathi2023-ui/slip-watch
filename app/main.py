"""HTTP API + dashboard. Run: uvicorn app.main:app --reload"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path

from dateutil import parser as dateparser
from fastapi import BackgroundTasks, Depends, FastAPI, File, Header, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from .config import settings
from .db import SessionLocal, get_session, init_db
from .deps import current_org
from .vendors import upsert_vendor
from .email_parser import ParsedEmail, parse_eml, parse_json_payload
from .models import Alert, Email, Extraction, Organization, PONote, PurchaseOrder, RiskEvent, Vendor
from .pipeline import get_extractor, process_email, reevaluate_po, run_daily
from .risk import SEVERITY

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("shipsentinel")
STATIC = Path(__file__).parent / "static"


async def _scheduler():
    while True:
        await asyncio.sleep(settings.scheduler_interval_hours * 3600)
        with SessionLocal() as db:
            for org in db.scalars(select(Organization)).all():
                try:
                    log.info("daily job for org %s: %s", org.id, run_daily(db, org))
                except Exception:
                    log.exception("daily job failed for org %s", org.id)


def _ensure_demo() -> None:
    """In demo mode, (re)build the demo company whenever it's missing, e.g. after a free host wipes its disk."""
    from scripts.seed_demo import create_demo

    with SessionLocal() as db:
        if not db.scalar(select(Organization).where(Organization.api_key == settings.demo_key)):
            create_demo(db, owner=settings.demo_owner or None, api_key=settings.demo_key)
            log.info("demo company created")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    if settings.demo_mode:
        _ensure_demo()
    log.info("Slip Watch started — extractor: %s", "LLM (" + settings.anthropic_model + ")" if settings.llm_enabled else "rules (set ANTHROPIC_API_KEY for AI extraction)")
    task = asyncio.create_task(_scheduler()) if settings.enable_scheduler else None
    yield
    if task:
        task.cancel()


app = FastAPI(title="Slip Watch", version="0.2.0", lifespan=lifespan)


# ------------------------------------------------------------------ auth ---

def require_admin(x_admin_token: str = Header(default="")):
    if not x_admin_token or x_admin_token != settings.admin_token:
        raise HTTPException(403, "Invalid admin token")


# -------------------------------------------------------------- helpers ---

def parse_any_date(s: str) -> date:
    s = str(s).strip()
    if not s:
        raise ValueError("empty date")
    return dateparser.parse(s, dayfirst=not re.match(r"^\d{4}-", s)).date()


def po_out(p: PurchaseOrder) -> dict:
    return {
        "id": p.id, "po_number": p.po_number, "vendor": p.vendor.name if p.vendor else None, "vendor_id": p.vendor_id,
        "item": p.item, "quantity": p.quantity, "order_date": p.order_date.isoformat(),
        "need_by_date": p.need_by_date.isoformat(), "status": p.status,
        "days_left": (p.need_by_date - date.today()).days,
        "vendor_eta": p.vendor_eta.isoformat() if p.vendor_eta else None,
        "last_vendor_status": p.last_vendor_status, "tracking_number": p.tracking_number,
        "last_vendor_contact_at": p.last_vendor_contact_at.isoformat() if p.last_vendor_contact_at else None,
        "risk_level": p.risk_level, "risk_reasons": p.risk_reasons or [],
    }


def org_out(org: Organization) -> dict:
    return {
        "id": org.id, "name": org.name, "owner_name": org.owner_name, "inbound_address": f"{org.inbound_token}@{settings.inbound_domain}",
        "inbound_webhook_path": f"/inbound/{org.inbound_token}", "alert_emails": org.alert_emails or [],
        "slack_configured": bool(org.slack_webhook_url),
        "whatsapp_numbers": org.whatsapp_numbers or [], "own_addresses": org.own_addresses or [], "whatsapp_configured": settings.whatsapp_enabled,
        "extractor": f"llm:{settings.anthropic_model}" if settings.llm_enabled else "rules",
        "smtp_configured": bool(settings.smtp_host),
    }


# ---------------------------------------------------------------- pages ---

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/api/demo")
def demo_info():
    return {"enabled": settings.demo_mode, "key": settings.demo_key if settings.demo_mode else None}


@app.get("/health")
def health():
    return {"ok": True, "extractor": "llm" if settings.llm_enabled else "rules"}


# ---------------------------------------------------------------- admin ---

class OrgCreate(BaseModel):
    name: str
    owner_name: str | None = None
    alert_emails: list[str] = []


@app.post("/admin/orgs", dependencies=[Depends(require_admin)])
def create_org(body: OrgCreate, db: Session = Depends(get_session)):
    org = Organization(name=body.name, owner_name=body.owner_name, alert_emails=body.alert_emails)
    db.add(org)
    db.commit()
    return {**org_out(org), "api_key": org.api_key}


@app.get("/admin/orgs", dependencies=[Depends(require_admin)])
def list_orgs(db: Session = Depends(get_session)):
    return [org_out(o) for o in db.scalars(select(Organization))]


# ------------------------------------------------------------------ org ---

class OrgUpdate(BaseModel):
    owner_name: str | None = None
    own_addresses: list[str] | None = None
    whatsapp_numbers: list[str] | None = None
    alert_emails: list[str] | None = None
    slack_webhook_url: str | None = None


@app.get("/api/org")
def get_org(org: Organization = Depends(current_org)):
    return org_out(org)


@app.patch("/api/org")
def update_org(body: OrgUpdate, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    org = db.merge(org)
    if body.owner_name is not None:
        org.owner_name = body.owner_name.strip()[:120] or None
    if body.own_addresses is not None:
        org.own_addresses = [a.strip().lower().lstrip("@") for a in body.own_addresses if a.strip() and "." in a]
    if body.whatsapp_numbers is not None:
        org.whatsapp_numbers = [n for n in (re.sub(r"[^0-9]", "", x) for x in body.whatsapp_numbers) if len(n) >= 10]
    if body.alert_emails is not None:
        org.alert_emails = [e.strip() for e in body.alert_emails if e.strip()]
    if body.slack_webhook_url is not None:
        org.slack_webhook_url = body.slack_webhook_url.strip() or None
    db.commit()
    return org_out(org)


@app.delete("/api/org/data")
def delete_all_data(org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    """Right-to-delete: removes every email, extraction, PO, vendor, event and alert for this org."""
    for model in (Alert, RiskEvent, PONote, Extraction, Email, PurchaseOrder, Vendor):
        db.execute(delete(model).where(model.org_id == org.id))
    db.commit()
    return {"deleted": True}


@app.get("/api/summary")
def summary(org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    rows = db.execute(select(PurchaseOrder.risk_level, func.count()).where(
        PurchaseOrder.org_id == org.id, PurchaseOrder.status == "open").group_by(PurchaseOrder.risk_level)).all()
    counts = {k: 0 for k in ("late", "at_risk", "watch", "on_track")}
    counts.update({k: v for k, v in rows})
    review = db.scalar(select(func.count()).select_from(Email).where(Email.org_id == org.id, Email.processing_status == "needs_review"))
    fb = db.execute(select(RiskEvent.feedback, func.count()).where(RiskEvent.org_id == org.id, RiskEvent.feedback.is_not(None)).group_by(RiskEvent.feedback)).all()
    fbd = dict(fb)
    judged = sum(fbd.values())
    return {"open_by_level": counts, "needs_review": review,
            "flag_precision": round(fbd.get("correct", 0) / judged, 3) if judged else None, "flags_judged": judged}


PHASES = [  # (key, label) in display order; drives the dashboard donut
    ("delayed", "Delayed"), ("partial", "Partial shipment"), ("problem", "On hold / cancelled"),
    ("confirmed", "Confirmed"), ("dispatched", "Dispatched"), ("delivered", "Delivered"),
    ("update", "General update"), ("new_po", "New PO sent"), ("needs_review", "Needs review"), ("ignored", "Not a vendor email"), ("error", "Failed to read"),
]


def email_phase(em: Email, ext_status: str | None) -> str:
    if em.processing_status in {"needs_review", "ignored", "error"}:
        return em.processing_status
    if ext_status in {"delayed", "partial", "confirmed", "dispatched", "delivered"}:
        return ext_status
    if ext_status in {"on_hold", "cancelled"}:
        return "problem"
    if ext_status == "po_sent":
        return "new_po"
    return "update"


@app.get("/api/stats/email-phases")
def email_phases(org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    """How many vendor emails were read, split by what they said (the email's 'phase')."""
    first_ext = {}
    for e in db.scalars(select(Extraction).where(Extraction.org_id == org.id).order_by(Extraction.id)):
        first_ext.setdefault(e.email_id, e.data.get("status"))
    counts = {k: 0 for k, _ in PHASES}
    for em in db.scalars(select(Email).where(Email.org_id == org.id)):
        counts[email_phase(em, first_ext.get(em.id))] += 1
    return {"total": sum(counts.values()), "phases": [{"key": k, "label": l, "count": counts[k]} for k, l in PHASES]}


# -------------------------------------------------------- vendors & POs ---

class VendorIn(BaseModel):
    name: str
    email_domains: list[str] = []
    contact_emails: list[str] = []


@app.get("/api/vendors")
def list_vendors(org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    return [{"id": v.id, "name": v.name, "email_domains": v.email_domains, "contact_emails": v.contact_emails}
            for v in db.scalars(select(Vendor).where(Vendor.org_id == org.id).order_by(Vendor.name))]


@app.post("/api/vendors")
def add_vendor(body: VendorIn, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    v = upsert_vendor(db, org.id, body.name, body.email_domains, body.contact_emails)
    db.commit()
    return {"id": v.id, "name": v.name, "email_domains": v.email_domains, "contact_emails": v.contact_emails}


HEADER_ALIASES = {
    "po_number": ["po_number", "po", "po no", "po_no", "po#", "purchase order", "order no", "order number"],
    "vendor_name": ["vendor_name", "vendor", "supplier", "supplier name", "party", "party name"],
    "vendor_email": ["vendor_email", "supplier email", "email", "vendor contact", "contact email"],
    "vendor_domain": ["vendor_domain", "domain", "email domain"],
    "item": ["item", "item name", "description", "material", "product", "sku"],
    "quantity": ["quantity", "qty", "order qty"],
    "order_date": ["order_date", "po date", "order date", "date"],
    "need_by_date": ["need_by_date", "need by", "need-by", "required by", "due date", "delivery date", "expected delivery", "required date"],
}


def _map_headers(headers: list[str]) -> dict[str, str]:
    norm = {h: re.sub(r"\s+", " ", h.strip().lower().replace("_", " ")) for h in headers}
    out = {}
    for field, aliases in HEADER_ALIASES.items():
        al = {a.replace("_", " ") for a in aliases}
        for h, n in norm.items():
            if n in al and field not in out:
                out[field] = h
    return out


@app.post("/api/pos/upload")
async def upload_pos(file: UploadFile = File(...), org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    raw = (await file.read()).decode("utf-8-sig", errors="replace")
    reader = csv.DictReader(io.StringIO(raw))
    hmap = _map_headers(reader.fieldnames or [])
    missing = [f for f in ("po_number", "vendor_name", "need_by_date") if f not in hmap]
    if missing:
        raise HTTPException(400, f"CSV is missing column(s): {', '.join(missing)}. Found: {reader.fieldnames}")

    created = updated = 0
    errors, touched = [], []
    for i, row in enumerate(reader, start=2):
        get = lambda f: (row.get(hmap[f]) or "").strip() if f in hmap else ""  # noqa: E731
        try:
            po_number, vname = get("po_number"), get("vendor_name")
            if not po_number or not vname:
                raise ValueError("po_number and vendor_name are required")
            email = get("vendor_email").lower()
            domains = [get("vendor_domain")] if get("vendor_domain") else ([email.split("@")[1]] if "@" in email else [])
            vendor = upsert_vendor(db, org.id, vname, domains, [email] if "@" in email else [])
            need_by = parse_any_date(get("need_by_date"))
            order_date = parse_any_date(get("order_date")) if get("order_date") else date.today()
            qty = int(float(get("quantity").replace(",", ""))) if get("quantity") else None
            po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.org_id == org.id, PurchaseOrder.po_number == po_number))
            if po:
                updated += 1
            else:
                po = PurchaseOrder(org_id=org.id, po_number=po_number, vendor_id=vendor.id, order_date=order_date, need_by_date=need_by)
                db.add(po)
                created += 1
            po.vendor_id, po.item, po.quantity = vendor.id, get("item"), qty
            po.order_date, po.need_by_date = order_date, need_by
            db.flush()
            touched.append(po)
        except Exception as e:
            errors.append({"row": i, "error": str(e)})
    for po in touched:
        db.refresh(po)
        reevaluate_po(db, org, po, send_alerts=False)
    db.commit()
    return {"created": created, "updated": updated, "errors": errors}


@app.get("/api/pos")
def list_pos(level: str | None = None, include_closed: bool = False, org: Organization = Depends(current_org),
             db: Session = Depends(get_session)):
    q = select(PurchaseOrder).where(PurchaseOrder.org_id == org.id)
    if not include_closed:
        q = q.where(PurchaseOrder.status == "open")
    if level:
        q = q.where(PurchaseOrder.risk_level == level)
    pos = list(db.scalars(q))
    pos.sort(key=lambda p: (-SEVERITY.get(p.risk_level, 0), p.need_by_date))
    return [po_out(p) for p in pos]


@app.get("/api/pos/{po_id}")
def po_detail(po_id: int, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.id == po_id, PurchaseOrder.org_id == org.id))
    if not po:
        raise HTTPException(404, "PO not found")
    exts = db.scalars(select(Extraction).where(Extraction.po_id == po.id))
    timeline = sorted(({
        "email_id": e.email_id, "received_at": e.email.received_at.isoformat(), "from": e.email.from_address,
        "subject": e.email.subject, "status": e.data.get("status"), "new_eta": e.data.get("new_eta"),
        "tracking_number": e.data.get("tracking_number"), "evidence_quote": e.data.get("evidence_quote"),
        "confidence": e.confidence, "match_method": e.match_method, "extractor": e.extractor,
    } for e in exts), key=lambda t: t["received_at"])
    events = [{"id": ev.id, "level": ev.level, "previous_level": ev.previous_level, "reasons": ev.reasons,
               "evidence_quote": ev.evidence_quote, "feedback": ev.feedback, "created_at": ev.created_at.isoformat()}
              for ev in db.scalars(select(RiskEvent).where(RiskEvent.po_id == po.id).order_by(RiskEvent.created_at.desc()))]
    return {**po_out(po), "timeline": timeline, "events": events}


class POUpdate(BaseModel):
    status: str | None = None
    need_by_date: date | None = None


@app.patch("/api/pos/{po_id}")
def update_po(po_id: int, body: POUpdate, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.id == po_id, PurchaseOrder.org_id == org.id))
    if not po:
        raise HTTPException(404, "PO not found")
    if body.status:
        if body.status not in {"open", "delivered", "cancelled"}:
            raise HTTPException(400, "status must be open, delivered or cancelled")
        po.status = body.status
        po.delivered_at = datetime.now() if body.status == "delivered" else None
    if body.need_by_date:
        po.need_by_date = body.need_by_date
    reevaluate_po(db, org, po)
    db.commit()
    return po_out(po)


# --------------------------------------------------------------- emails ---

class EmailIn(BaseModel):
    from_address: str
    to_addresses: list[str] = []
    subject: str = ""
    body_text: str
    received_at: datetime | None = None


def email_out(e: Email, db: Session) -> dict:
    ext = db.scalars(select(Extraction).where(Extraction.email_id == e.id)).all()
    return {
        "id": e.id, "from": e.from_address, "subject": e.subject, "received_at": e.received_at.isoformat(),
        "status": e.processing_status, "error": e.error, "body_preview": (e.body_text or "")[:600],
        "extraction": ext[0].data if ext else None, "extractor": ext[0].extractor if ext else None,
        "matched_pos": [{"po_id": x.po_id, "po_number": db.get(PurchaseOrder, x.po_id).po_number,
                         "method": x.match_method, "confidence": x.confidence} for x in ext if x.po_id],
    }


@app.post("/api/emails")
def ingest_email(body: EmailIn, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    parsed = parse_json_payload(body.model_dump(mode="json"))
    if body.received_at is None:
        parsed.received_at = datetime.now()
    em = process_email(db, org, parsed)
    return email_out(em, db)


@app.post("/api/emails/eml")
async def ingest_eml(files: list[UploadFile] = File(...), org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    out = []
    for f in files:
        em = process_email(db, org, parse_eml(await f.read()))
        out.append(email_out(em, db))
    return out


@app.get("/api/emails")
def list_emails(status: str | None = None, limit: int = 100, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    q = select(Email).where(Email.org_id == org.id)
    if status:
        q = q.where(Email.processing_status == status)
    return [email_out(e, db) for e in db.scalars(q.order_by(Email.received_at.desc()).limit(min(limit, 500)))]


class AssignIn(BaseModel):
    po_id: int


@app.post("/api/emails/{email_id}/assign")
def assign_email(email_id: int, body: AssignIn, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    """Human resolves a review-queue item: link the email to a PO. Confidence becomes 1.0."""
    em = db.scalar(select(Email).where(Email.id == email_id, Email.org_id == org.id))
    po = db.scalar(select(PurchaseOrder).where(PurchaseOrder.id == body.po_id, PurchaseOrder.org_id == org.id))
    if not em or not po:
        raise HTTPException(404, "email or PO not found")
    existing = db.scalars(select(Extraction).where(Extraction.email_id == em.id)).all()
    data = existing[0].data if existing else None
    if data is None:
        parsed = ParsedEmail(em.from_address, em.subject, em.body_text or "", em.received_at, em.message_id)
        ext, name = get_extractor().extract(parsed, [{"po_number": po.po_number, "item": po.item, "quantity": po.quantity,
                                                       "need_by_date": po.need_by_date.isoformat()}])
        data = ext.model_dump(mode="json")
    for x in existing:
        if x.po_id is None:
            db.delete(x)
    db.add(Extraction(org_id=org.id, email_id=em.id, po_id=po.id, match_method="manual", data=data, confidence=1.0,
                      extractor=existing[0].extractor if existing else "rules"))
    if po.vendor and "@" in em.from_address:
        po.vendor.contact_emails = sorted(set((po.vendor.contact_emails or []) + [em.from_address]))
    em.processing_status = "processed"
    db.flush()
    reevaluate_po(db, org, po)
    db.commit()
    return email_out(em, db)


class POFromEmail(BaseModel):
    po_number: str
    vendor_name: str
    vendor_email: str | None = None
    item: str = ""
    quantity: int | None = None
    order_date: str | None = None
    need_by_date: str


@app.post("/api/emails/{email_id}/create-po")
def create_po_from_email(email_id: int, body: POFromEmail, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    """Finish a purchase order the AI couldn't fully read: the user fills the gaps, we create the order."""
    from .po_intake import learn_own_address, save_po

    em = db.scalar(select(Email).where(Email.id == email_id, Email.org_id == org.id))
    if not em:
        raise HTTPException(404, "email not found")
    d = body.model_dump()
    if not d["po_number"].strip() or not d["vendor_name"].strip():
        raise HTTPException(400, "PO number and vendor are required")
    try:
        parse_any_date(d["need_by_date"])
    except (ValueError, OverflowError):
        raise HTTPException(400, "Delivery date isn't a valid date")
    po, _ = save_po(db, org, d)
    ext = db.scalar(select(Extraction).where(Extraction.email_id == em.id).order_by(Extraction.id))
    data = {**(ext.data if ext else {}), **d, "status": "po_sent", "po_numbers": [d["po_number"]], "missing": []}
    if ext:
        ext.po_id, ext.data, ext.confidence, ext.match_method = po.id, data, 1.0, "po_sent"
    else:
        db.add(Extraction(org_id=org.id, email_id=em.id, po_id=po.id, match_method="po_sent", data=data, confidence=1.0))
    em.processing_status = "processed"
    learn_own_address(org, em.from_address)
    reevaluate_po(db, org, po, send_alerts=False)
    db.commit()
    return email_out(em, db)


@app.post("/api/emails/{email_id}/ignore")
def ignore_email(email_id: int, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    em = db.scalar(select(Email).where(Email.id == email_id, Email.org_id == org.id))
    if not em:
        raise HTTPException(404, "email not found")
    em.processing_status = "ignored"
    db.commit()
    return {"ok": True}


# ---------------------------------------------------- events / feedback ---

@app.get("/api/risk-events")
def list_events(limit: int = 100, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    evs = db.scalars(select(RiskEvent).where(RiskEvent.org_id == org.id).order_by(RiskEvent.created_at.desc()).limit(min(limit, 500)))
    return [{"id": e.id, "po_id": e.po_id, "po_number": e.po.po_number, "vendor": e.po.vendor.name, "level": e.level,
             "previous_level": e.previous_level, "reasons": e.reasons, "evidence_quote": e.evidence_quote,
             "feedback": e.feedback, "feedback_note": e.feedback_note, "created_at": e.created_at.isoformat()} for e in evs]


class FeedbackIn(BaseModel):
    verdict: str  # correct | wrong
    note: str | None = None


@app.post("/api/risk-events/{event_id}/feedback")
def give_feedback(event_id: int, body: FeedbackIn, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    if body.verdict not in {"correct", "wrong"}:
        raise HTTPException(400, "verdict must be 'correct' or 'wrong'")
    ev = db.scalar(select(RiskEvent).where(RiskEvent.id == event_id, RiskEvent.org_id == org.id))
    if not ev:
        raise HTTPException(404, "event not found")
    ev.feedback, ev.feedback_note = body.verdict, body.note
    db.commit()
    return {"ok": True}


@app.get("/api/alerts")
def list_alerts(limit: int = 50, org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    return [{"id": a.id, "kind": a.kind, "channel": a.channel, "subject": a.subject, "body": a.body, "status": a.status,
             "error": a.error, "created_at": a.created_at.isoformat()}
            for a in db.scalars(select(Alert).where(Alert.org_id == org.id).order_by(Alert.created_at.desc()).limit(min(limit, 200)))]


@app.post("/api/jobs/daily")
def daily_job(org: Organization = Depends(current_org), db: Session = Depends(get_session)):
    return run_daily(db, org)


# -------------------------------------------------------------- inbound ---

def _process_inbound(org_id: int, parsed: ParsedEmail):
    with SessionLocal() as db:
        org = db.get(Organization, org_id)
        process_email(db, org, parsed)


@app.post("/inbound/{token}")
async def inbound(token: str, request: Request, background: BackgroundTasks, db: Session = Depends(get_session)):
    """Point your inbound-email provider here (Postmark/SendGrid/SES->Lambda).
    Accepts JSON (Postmark format) or a raw RFC822 message body."""
    org = db.scalar(select(Organization).where(Organization.inbound_token == token))
    if not org:
        raise HTTPException(404, "unknown inbound address")
    body = await request.body()
    ctype = request.headers.get("content-type", "")
    try:
        if "json" in ctype:
            parsed = parse_json_payload(json.loads(body))
        elif "multipart/form-data" in ctype:
            form = await request.form()
            if "email" in form:  # SendGrid "raw" mode
                v = form["email"]
                parsed = parse_eml(v.encode() if isinstance(v, str) else await v.read())
            else:
                parsed = parse_json_payload({k: v for k, v in form.items() if isinstance(v, str)})
        else:
            parsed = parse_eml(body)
    except Exception as e:
        raise HTTPException(400, f"could not parse email: {e}")
    background.add_task(_process_inbound, org.id, parsed)
    return {"accepted": True}


from .features import router as features_router  # noqa: E402

app.include_router(features_router)
