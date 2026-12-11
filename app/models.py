"""Database tables. Every row that holds customer data carries org_id, and every
query in the API filters by it, so one customer can never see another's data."""
import secrets
from datetime import date, datetime, timezone

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Organization(Base):
    __tablename__ = "organizations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    owner_name: Mapped[str | None] = mapped_column(String(120), nullable=True)  # who we greet on the dashboard
    api_key: Mapped[str] = mapped_column(String(64), unique=True, index=True, default=lambda: "ss_" + secrets.token_urlsafe(24))
    inbound_token: Mapped[str] = mapped_column(String(40), unique=True, index=True, default=lambda: secrets.token_hex(8))
    alert_emails: Mapped[list] = mapped_column(JSON, default=list)
    slack_webhook_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    whatsapp_numbers: Mapped[list | None] = mapped_column(JSON, nullable=True)  # e.g. ["919876543210"]
    # The buyer's own email domains/addresses. Mail FROM these is treated as a PO the buyer sent.
    own_addresses: Mapped[list | None] = mapped_column(JSON, nullable=True)  # e.g. ["sharma.in", "ravi@gmail.com"]
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Vendor(Base):
    __tablename__ = "vendors"
    __table_args__ = (UniqueConstraint("org_id", "name"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    email_domains: Mapped[list] = mapped_column(JSON, default=list)  # e.g. ["acmesteel.in"]
    contact_emails: Mapped[list] = mapped_column(JSON, default=list)


class PurchaseOrder(Base):
    __tablename__ = "purchase_orders"
    __table_args__ = (UniqueConstraint("org_id", "po_number"),)
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    vendor_id: Mapped[int] = mapped_column(ForeignKey("vendors.id"), index=True)
    po_number: Mapped[str] = mapped_column(String(80))
    item: Mapped[str] = mapped_column(String(300), default="")
    quantity: Mapped[int | None] = mapped_column(Integer, nullable=True)
    order_date: Mapped[date] = mapped_column(Date)
    need_by_date: Mapped[date] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(30), default="open")  # open | delivered | cancelled

    # latest known state, updated by the risk engine
    vendor_eta: Mapped[date | None] = mapped_column(Date, nullable=True)
    last_vendor_status: Mapped[str | None] = mapped_column(String(30), nullable=True)
    tracking_number: Mapped[str | None] = mapped_column(String(80), nullable=True)
    last_vendor_contact_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    risk_level: Mapped[str] = mapped_column(String(20), default="on_track")
    risk_reasons: Mapped[list] = mapped_column(JSON, default=list)
    risk_codes: Mapped[list] = mapped_column(JSON, default=list)
    risk_evaluated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    vendor: Mapped[Vendor] = relationship()


class Email(Base):
    __tablename__ = "emails"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    message_id: Mapped[str | None] = mapped_column(String(300), nullable=True, index=True)
    from_address: Mapped[str] = mapped_column(String(300), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body_text: Mapped[str | None] = mapped_column(Text, nullable=True)  # purged after retention period
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    is_vendor_mail: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    processing_status: Mapped[str] = mapped_column(String(30), default="pending")  # pending|processed|needs_review|ignored|error
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class Extraction(Base):
    __tablename__ = "extractions"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    email_id: Mapped[int] = mapped_column(ForeignKey("emails.id"), index=True)
    po_id: Mapped[int | None] = mapped_column(ForeignKey("purchase_orders.id"), nullable=True, index=True)
    match_method: Mapped[str | None] = mapped_column(String(30), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    extractor: Mapped[str] = mapped_column(String(60), default="rules")  # "rules" or the LLM model id
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    email: Mapped[Email] = relationship()


class RiskEvent(Base):
    """Written whenever a PO's risk level gets worse. These are what users get alerted on
    and what they mark correct/wrong, which becomes the evaluation dataset."""

    __tablename__ = "risk_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    level: Mapped[str] = mapped_column(String(20))
    previous_level: Mapped[str | None] = mapped_column(String(20), nullable=True)
    reasons: Mapped[list] = mapped_column(JSON, default=list)
    evidence_quote: Mapped[str | None] = mapped_column(Text, nullable=True)
    email_id: Mapped[int | None] = mapped_column(ForeignKey("emails.id"), nullable=True)
    feedback: Mapped[str | None] = mapped_column(String(20), nullable=True)  # correct | wrong
    feedback_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    po: Mapped[PurchaseOrder] = relationship()


class Alert(Base):
    __tablename__ = "alerts"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20))  # instant | digest
    channel: Mapped[str] = mapped_column(String(20))  # email | slack | log
    subject: Mapped[str] = mapped_column(String(300))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20), default="sent")  # sent | failed | logged
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PONote(Base):
    """Things the buyer records against an order: a note, a phone call, or a chase email."""

    __tablename__ = "po_notes"
    id: Mapped[int] = mapped_column(primary_key=True)
    org_id: Mapped[int] = mapped_column(ForeignKey("organizations.id"), index=True)
    po_id: Mapped[int] = mapped_column(ForeignKey("purchase_orders.id"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="note")  # note | call | chase
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
