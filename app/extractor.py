"""Read a vendor email and pull out structured shipment facts.

Two extractors share one output schema:
  * LLMExtractor  - Claude via the Anthropic API (used when ANTHROPIC_API_KEY is set)
  * RuleExtractor - regex/keyword fallback, so the app works offline and in tests,
                    and as a safety net if the LLM call fails or returns bad JSON.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta
from typing import Literal

from dateutil import parser as dateparser
from pydantic import BaseModel, Field, ValidationError, field_validator

from .config import settings
from .email_parser import ParsedEmail

log = logging.getLogger(__name__)

Status = Literal[
    "confirmed", "dispatched", "delivered", "delayed", "partial", "on_hold", "cancelled", "info_request", "other"
]


class ShipmentExtraction(BaseModel):
    is_vendor_shipment_email: bool = True
    po_numbers: list[str] = Field(default_factory=list)
    status: Status = "other"
    new_eta: date | None = None
    dispatch_date: date | None = None
    delay_days: int | None = None
    quantity_shipped: int | None = None
    quantity_ordered: int | None = None
    tracking_number: str | None = None
    hedging: bool = False
    risk_reason: str = ""
    evidence_quote: str = ""
    confidence: float = 0.5

    @field_validator("confidence")
    @classmethod
    def _clamp(cls, v: float) -> float:
        return max(0.0, min(1.0, float(v)))

    @field_validator("po_numbers")
    @classmethod
    def _clean_pos(cls, v: list[str]) -> list[str]:
        out = []
        for p in v:
            p = str(p).strip().strip(".,;:")
            if p and p not in out:
                out.append(p)
        return out


# ---------------------------------------------------------------- rules ---

PO_RE = re.compile(
    r"\b(?:P\.?\s?O\.?|purchase\s+order)\s*(?:no\.?|number|num|#)?\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-/]{2,24})",
    re.I,
)
TRACKING_RE = re.compile(
    r"\b(?:AWB|LR|tracking|docket|consignment|waybill|BL|B/L)\s*(?:no\.?|number|#|id)?\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-]{5,24})",
    re.I,
)
MONTHS = r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
DATE_RE = re.compile(
    rf"\b(\d{{4}}-\d{{1,2}}-\d{{1,2}}"
    rf"|\d{{1,2}}[/.\-]\d{{1,2}}[/.\-]\d{{2,4}}"
    rf"|\d{{1,2}}(?:st|nd|rd|th)?\s+{MONTHS}\.?,?(?:\s+\d{{4}})?"
    rf"|{MONTHS}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?(?:\s+\d{{4}})?)\b",
    re.I,
)
DELAY_WORDS = re.compile(
    r"\b(delay(?:ed|s)?|postpone[ds]?|push(?:ed)? (?:back|out)|reschedul\w*|held up|late(?:r than)?|slip(?:ped|page)?|"
    r"not be able to (?:ship|dispatch|deliver)|cannot (?:ship|dispatch|deliver)|can't (?:ship|dispatch|deliver)|"
    r"shortage|stuck|backlog|revised (?:date|eta|delivery))\b",
    re.I,
)
HEDGE_WORDS = re.compile(
    r"(trying (?:our|my) best|will try|subject to (?:availability|material)|tentative(?:ly)?|hopefully|"
    r"cannot confirm|can't confirm|not sure|as soon as possible|asap|we will update|will revert|"
    r"depends on|awaiting (?:raw )?material|working on it)",
    re.I,
)
DISPATCH_WORDS = re.compile(r"\b(dispatched|shipped|handed over|picked up|in transit|on the way|despatched|sent out)\b", re.I)
DELIVERED_WORDS = re.compile(r"\b(delivered|received at your|reached your|unloaded at)\b", re.I)
CONFIRM_WORDS = re.compile(r"\b(confirm(?:ed|ing)?|acknowledg\w*|accepted|order is on track|on schedule|as per schedule)\b", re.I)
CANCEL_WORDS = re.compile(r"\b(cancel(?:led|ed|lation)?|unable to (?:supply|fulfil|fulfill)|discontinued)\b", re.I)
HOLD_WORDS = re.compile(r"\b(on hold|hold the order|payment pending|awaiting payment|advance payment)\b", re.I)
PARTIAL_RE = re.compile(
    r"\b(partial(?:ly)?|short(?:fall| shipment| supply)?|(\d[\d,]*)\s*(?:units|pcs|nos|pieces|kg|qty)?\s*(?:out of|of)\s*(\d[\d,]*))\b",
    re.I,
)
DELAY_DAYS_RE = re.compile(r"\b(?:by|of|another|extra|additional)?\s*(\d{1,2}|one|two|three|four|five|six|seven|ten)\s*(?:more\s+)?(day|week)s?\b", re.I)
WORD_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "ten": 10}
ETA_CONTEXT = re.compile(r"\b(eta|deliver\w*|arriv\w*|reach\w*|expect\w*|revised|new date|by|ready|complete\w*|now)\b", re.I)
SHIP_CONTEXT = re.compile(r"\b(dispatch\w*|despatch\w*|ship\w*|sent|picked)\b", re.I)


def _sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[.!?])\s+|\n+", text)
    return [p.strip() for p in parts if p.strip()]


def parse_date(s: str, ref: date) -> date | None:
    """Parse a date mention; Indian/UK day-first order; missing year resolved near ref."""
    s = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", s.strip(), flags=re.I)
    try:
        default = datetime(ref.year, 1, 1)
        d = dateparser.parse(s, dayfirst=not re.match(r"^\d{4}-", s), default=default, fuzzy=True).date()
    except (ValueError, OverflowError):
        return None
    if not re.search(r"\d{4}", s) and not re.search(r"\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2}\b", s):
        if d < ref - timedelta(days=60):  # "5 Jan" written in December means next year
            d = d.replace(year=d.year + 1)
    return d


def _relative_dates(sentence: str, ref: date) -> list[date]:
    out = []
    low = sentence.lower()
    if "tomorrow" in low:
        out.append(ref + timedelta(days=1))
    if re.search(r"\bnext week\b", low):
        out.append(ref + timedelta(days=7))
    if re.search(r"\bend of (?:the )?month\b", low):
        nxt = (ref.replace(day=28) + timedelta(days=4))
        out.append(nxt - timedelta(days=nxt.day))
    return out


class RuleExtractor:
    name = "rules"

    def extract(self, email: ParsedEmail, candidate_pos: list[dict] | None = None) -> ShipmentExtraction:
        ref = email.received_at.date()
        latest = email.latest_message or email.body_text
        text = f"{email.subject}\n{latest}\n" + "\n".join(email.attachment_texts)
        full = f"{email.subject}\n{email.full_text}"

        po_numbers = [m.group(1) for m in PO_RE.finditer(full) if re.search(r"\d", m.group(1))]
        known = {str(p["po_number"]).upper() for p in (candidate_pos or [])}
        for k in known:  # catch bare PO numbers like "4500123" written without "PO"
            if k and re.search(rf"(?<![A-Z0-9]){re.escape(k)}(?![A-Z0-9])", full, re.I) and k not in {p.upper() for p in po_numbers}:
                po_numbers.append(k)

        tracking = next((m.group(1) for m in TRACKING_RE.finditer(text) if re.search(r"\d", m.group(1))), None)

        new_eta = dispatch_date = None
        evidence = ""
        delay_sentence = ""
        for sent in _sentences(text):
            dates = [d for d in (parse_date(m.group(0), ref) for m in DATE_RE.finditer(sent)) if d] + _relative_dates(sent, ref)
            if DELAY_WORDS.search(sent) and not delay_sentence:
                delay_sentence = sent
            if not dates:
                continue
            latest_date = max(dates)
            if SHIP_CONTEXT.search(sent) and not ETA_CONTEXT.search(sent.replace("shipped", "")):
                dispatch_date = dispatch_date or latest_date
            elif ETA_CONTEXT.search(sent) or DELAY_WORDS.search(sent):
                if new_eta is None or latest_date > new_eta:
                    new_eta = latest_date
                    evidence = sent

        delay_days = None
        if delay_sentence:
            m = DELAY_DAYS_RE.search(delay_sentence)
            if m:
                tok = m.group(1).lower()
                n = int(tok) if tok.isdigit() else WORD_NUM.get(tok)
                if n:
                    delay_days = n * (7 if m.group(2).lower() == "week" else 1)

        qty_shipped = qty_ordered = None
        partial = False
        for m in PARTIAL_RE.finditer(text):
            if m.group(2) and m.group(3):
                a, b = int(m.group(2).replace(",", "")), int(m.group(3).replace(",", ""))
                if 0 < a < b:
                    qty_shipped, qty_ordered, partial = a, b, True
                    break
            elif m.group(1).lower().startswith(("partial", "short")):
                partial = True

        hedging = bool(HEDGE_WORDS.search(text))
        if CANCEL_WORDS.search(text):
            status, conf = "cancelled", 0.75
        elif HOLD_WORDS.search(text):
            status, conf = "on_hold", 0.7
        elif delay_sentence:
            status, conf = "delayed", 0.75
        elif partial:
            status, conf = "partial", 0.7
        elif DELIVERED_WORDS.search(text):
            status, conf = "delivered", 0.7
        elif DISPATCH_WORDS.search(text) or tracking:
            status, conf = "dispatched", 0.7
        elif CONFIRM_WORDS.search(text):
            status, conf = "confirmed", 0.65
        elif hedging:
            status, conf = "other", 0.65
        elif "?" in latest:
            status, conf = "info_request", 0.5
        else:
            status, conf = "other", 0.4

        if delay_sentence:
            evidence = delay_sentence
        elif not evidence:
            hit = next((s for s in _sentences(text) if HEDGE_WORDS.search(s) or PARTIAL_RE.search(s) or DISPATCH_WORDS.search(s)), "")
            evidence = hit or (_sentences(latest)[:1] or [""])[0]

        reasons = {
            "delayed": "Vendor reports a delay",
            "partial": "Vendor reports a partial/short shipment",
            "cancelled": "Vendor cancelled or cannot supply",
            "on_hold": "Order on hold at vendor",
        }
        is_shipment = bool(po_numbers or tracking or status not in {"other", "info_request"} or new_eta)
        return ShipmentExtraction(
            is_vendor_shipment_email=is_shipment,
            po_numbers=po_numbers,
            status=status,
            new_eta=new_eta,
            dispatch_date=dispatch_date,
            delay_days=delay_days,
            quantity_shipped=qty_shipped,
            quantity_ordered=qty_ordered,
            tracking_number=tracking,
            hedging=hedging,
            risk_reason=reasons.get(status, "Vague / non-committal language" if hedging else ""),
            evidence_quote=evidence[:400],
            confidence=conf if is_shipment else 0.3,
        )


# ------------------------------------------------------------------ LLM ---

SYSTEM_PROMPT = """You are a procurement analyst. You read one email from a supplier/vendor and extract \
facts about purchase-order shipments as strict JSON. Be literal: only report what the email states. \
Dates must be ISO YYYY-MM-DD; resolve relative dates ("tomorrow", "next Monday") against the email's sent date. \
Indian vendors often write dates day-first (05/01 = 5 January). Ignore quoted earlier messages in the thread \
except to identify PO numbers."""

USER_TEMPLATE = """Email sent date: {sent}
From: {sender}
Subject: {subject}

Latest message (quoted history removed):
<<<
{latest}
>>>

Attachment text (may be empty):
<<<
{attachments}
>>>

Open purchase orders for this vendor (use these to recognise PO numbers and items):
{pos}

Return ONLY a JSON object with exactly these keys:
{{
  "is_vendor_shipment_email": bool,      // false for newsletters, invoices-only, unrelated mail
  "po_numbers": [string],                // PO numbers this email is about, as written in the PO list when possible
  "status": "confirmed|dispatched|delivered|delayed|partial|on_hold|cancelled|info_request|other",
  "new_eta": "YYYY-MM-DD" | null,        // latest delivery/ready date the vendor now commits to
  "dispatch_date": "YYYY-MM-DD" | null,
  "delay_days": int | null,
  "quantity_shipped": int | null,
  "quantity_ordered": int | null,
  "tracking_number": string | null,      // AWB / LR / docket / BL number
  "hedging": bool,                       // vague or non-committal ("trying our best", "subject to availability")
  "risk_reason": string,                 // one short sentence, empty if no risk
  "evidence_quote": string,              // exact sentence from the email supporting status/risk
  "confidence": number                   // 0-1, your confidence in this extraction
}}"""


class LLMExtractor:
    def __init__(self, api_key: str, model: str, timeout: float = 30.0):
        import anthropic  # imported lazily so the app runs without the SDK in rules mode

        self.client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=2)
        self.model = model
        self.name = model

    def _call(self, prompt: str) -> str:
        resp = self.client.messages.create(
            model=self.model,
            max_tokens=800,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        return "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")

    @staticmethod
    def _parse(raw: str) -> ShipmentExtraction:
        m = re.search(r"\{.*\}", raw, re.S)
        if not m:
            raise ValueError("no JSON object in model output")
        return ShipmentExtraction.model_validate(json.loads(m.group(0)))

    def extract(self, email: ParsedEmail, candidate_pos: list[dict] | None = None) -> ShipmentExtraction:
        pos_txt = "\n".join(
            f"- {p['po_number']}: {p.get('item', '')} qty {p.get('quantity')} need-by {p.get('need_by_date')}"
            for p in (candidate_pos or [])[:40]
        ) or "(none on file)"
        prompt = USER_TEMPLATE.format(
            sent=email.received_at.date().isoformat(),
            sender=email.from_address,
            subject=email.subject,
            latest=(email.latest_message or email.body_text)[:6000],
            attachments="\n".join(email.attachment_texts)[:6000],
            pos=pos_txt,
        )
        raw = self._call(prompt)
        try:
            return self._parse(raw)
        except (ValueError, ValidationError, json.JSONDecodeError) as e:
            log.warning("LLM output invalid (%s); retrying once", e)
            raw = self._call(prompt + f"\n\nYour previous answer was invalid ({e}). Return only the JSON object.")
            return self._parse(raw)


class Extractor:
    """Uses the LLM when configured, falls back to rules on any failure."""

    def __init__(self):
        self.rules = RuleExtractor()
        self.llm = None
        if settings.llm_enabled:
            try:
                self.llm = LLMExtractor(settings.anthropic_api_key, settings.anthropic_model, settings.llm_timeout_s)
            except Exception as e:  # SDK missing or bad config
                log.error("LLM extractor unavailable, using rules: %s", e)

    def extract(self, email: ParsedEmail, candidate_pos: list[dict] | None = None) -> tuple[ShipmentExtraction, str]:
        if self.llm is not None:
            try:
                return self.llm.extract(email, candidate_pos), self.llm.name
            except Exception as e:
                log.error("LLM extraction failed, falling back to rules: %s", e)
        return self.rules.extract(email, candidate_pos), self.rules.name
