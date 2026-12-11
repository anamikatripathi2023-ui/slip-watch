"""Turn incoming mail (raw .eml, Postmark/SendGrid-style JSON, or a simple JSON) into
plain fields. PDF attachments are converted to text when pypdf is installed."""
from __future__ import annotations

import base64
import html
import io
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses, parseaddr, parsedate_to_datetime


@dataclass
class ParsedEmail:
    from_address: str
    subject: str
    body_text: str
    received_at: datetime
    message_id: str | None = None
    attachment_texts: list[str] = field(default_factory=list)
    to_addresses: list[str] = field(default_factory=list)  # To + Cc
    forwarded_by: str | None = None  # set when someone manually forwarded this email to us

    @property
    def sender_domain(self) -> str:
        return self.from_address.rsplit("@", 1)[-1].lower() if "@" in self.from_address else ""

    @property
    def full_text(self) -> str:
        """Body plus attachment text; what extraction and matching read."""
        parts = [self.body_text.strip()]
        for i, t in enumerate(self.attachment_texts, 1):
            if t.strip():
                parts.append(f"[Attachment {i}]\n{t.strip()}")
        return "\n\n".join(p for p in parts if p)

    @property
    def latest_message(self) -> str:
        """Body with quoted earlier replies removed, so an old 'confirmed' in the
        quoted thread isn't read as today's news."""
        return strip_quoted(self.body_text)


_QUOTE_MARKERS = [
    re.compile(r"^On .{5,200}wrote:\s*$", re.M),
    re.compile(r"^-{2,}\s*Original Message\s*-{2,}", re.M | re.I),
    re.compile(r"^From:\s.+$\n^(Sent|Date):\s", re.M),
    re.compile(r"^_{5,}\s*$", re.M),
]


def strip_quoted(text: str) -> str:
    cut = len(text)
    for pat in _QUOTE_MARKERS:
        m = pat.search(text)
        if m:
            cut = min(cut, m.start())
    kept = [ln for ln in text[:cut].splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(kept).strip()


def html_to_text(s: str) -> str:
    s = re.sub(r"(?is)<(script|style).*?</\1>", " ", s)
    s = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>", "\n", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t]+", " ", s)
    return re.sub(r"\n\s*\n+", "\n\n", s).strip()


def pdf_to_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader  # optional dependency
    except ImportError:
        return ""
    try:
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((page.extract_text() or "") for page in reader.pages[:10])
    except Exception:
        return ""


_FWD_MARKERS = re.compile(
    r"^\s*(?:-{3,}\s*Forwarded message\s*-{3,}|Begin forwarded message:|-{3,}\s*Original Message\s*-{3,}|_{10,})\s*$",
    re.I | re.M,
)
_HDR = re.compile(r"^\s*\**(From|Sent|Date|To|Cc|Subject)\**\s*:\s*(.*)$", re.I)


def _addresses(raw: str) -> list[str]:
    return [a.lower() for _, a in getaddresses([raw or ""]) if "@" in a]


def unwrap_forward(p: "ParsedEmail") -> "ParsedEmail":
    """If a person forwarded this email by hand, treat the ORIGINAL message as the email:
    its sender, recipients, date and subject. Gmail, Outlook and Apple Mail formats."""
    m = _FWD_MARKERS.search(p.body_text)
    if not m or not (re.match(r"^\s*(fwd?|fw)\s*:", p.subject, re.I) or "forwarded message" in m.group(0).lower()):
        return p
    lines = p.body_text[m.end():].lstrip("\n").splitlines()
    hdr: dict[str, str] = {}
    i = 0
    while i < len(lines) and i < 12:
        h = _HDR.match(lines[i])
        if h:
            hdr[h.group(1).lower()] = h.group(2).strip()
        elif lines[i].strip() and hdr:
            break
        i += 1
    orig_from = parseaddr(hdr.get("from", ""))[1].lower()
    if not orig_from:
        return p
    when = None
    for k in ("date", "sent"):
        if hdr.get(k):
            try:
                when = _to_naive_utc(parsedate_to_datetime(hdr[k]))
            except (TypeError, ValueError):
                try:
                    from dateutil import parser as dp
                    when = dp.parse(re.sub(r"\bat\b", "", hdr[k]), fuzzy=True)
                except (ValueError, OverflowError):
                    when = None
            if when:
                break
    p.forwarded_by = p.from_address
    p.from_address = orig_from
    p.to_addresses = _addresses(", ".join(x for x in (hdr.get("to"), hdr.get("cc")) if x)) or p.to_addresses
    p.subject = hdr.get("subject") or re.sub(r"^\s*(fwd?|fw)\s*:\s*", "", p.subject, flags=re.I)
    p.body_text = "\n".join(lines[i:]).strip()
    if when:
        p.received_at = when
    return p


def _to_naive_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(timezone.utc).replace(tzinfo=None)
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def parse_eml(raw: bytes) -> ParsedEmail:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    from_address = parseaddr(str(msg.get("From", "")))[1].lower()
    subject = str(msg.get("Subject", "") or "")
    try:
        received = parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else None
    except (TypeError, ValueError):
        received = None

    body_plain, body_html, attachments = "", "", []
    for part in msg.walk():
        if part.is_multipart():
            continue
        ctype = part.get_content_type()
        disp = (part.get_content_disposition() or "").lower()
        if ctype == "application/pdf" or (disp == "attachment" and (part.get_filename() or "").lower().endswith(".pdf")):
            attachments.append(pdf_to_text(part.get_payload(decode=True) or b""))
        elif disp == "attachment":
            continue
        elif ctype == "text/plain" and not body_plain:
            body_plain = part.get_content()
        elif ctype == "text/html" and not body_html:
            body_html = part.get_content()

    body = body_plain or html_to_text(body_html)
    return unwrap_forward(ParsedEmail(
        from_address=from_address,
        subject=subject,
        body_text=body,
        received_at=_to_naive_utc(received),
        message_id=str(msg.get("Message-ID") or "") or None,
        attachment_texts=[a for a in attachments if a],
        to_addresses=_addresses(", ".join(str(msg.get(h, "")) for h in ("To", "Cc"))),
    ))


def parse_json_payload(p: dict) -> ParsedEmail:
    """Accepts Postmark inbound JSON (From/Subject/TextBody/HtmlBody/Date/MessageID/Attachments),
    SendGrid-ish keys (from/subject/text/html), or our own simple shape."""
    g = lambda *keys: next((p[k] for k in keys if p.get(k)), "")  # noqa: E731
    from_raw = g("from_address", "From", "from", "FromFull")
    if isinstance(from_raw, dict):
        from_raw = from_raw.get("Email", "")
    body = g("body_text", "TextBody", "text", "StrippedTextReply") or html_to_text(g("HtmlBody", "html"))
    date_raw = g("received_at", "Date", "date")
    received = None
    if date_raw:
        try:
            received = datetime.fromisoformat(str(date_raw).replace("Z", "+00:00"))
        except ValueError:
            try:
                received = parsedate_to_datetime(str(date_raw))
            except (TypeError, ValueError):
                received = None
    attachments = []
    for a in p.get("Attachments") or []:
        if str(a.get("ContentType", "")).lower() == "application/pdf" and a.get("Content"):
            try:
                attachments.append(pdf_to_text(base64.b64decode(a["Content"])))
            except Exception:
                pass
    to = p.get("to_addresses") or []
    if isinstance(to, str):
        to = _addresses(to)
    for key in ("ToFull", "CcFull"):
        to += [str(x.get("Email", "")).lower() for x in (p.get(key) or []) if isinstance(x, dict) and "@" in str(x.get("Email", ""))]
    if not to:
        to = _addresses(", ".join(str(p.get(k, "")) for k in ("To", "to", "Cc", "cc")))
    return unwrap_forward(ParsedEmail(
        from_address=parseaddr(str(from_raw))[1].lower(),
        subject=str(g("subject", "Subject")),
        body_text=str(body),
        received_at=_to_naive_utc(received),
        message_id=str(g("message_id", "MessageID", "Message-Id")) or None,
        attachment_texts=[a for a in attachments if a],
        to_addresses=list(dict.fromkeys(a for a in to if a)),
    ))
