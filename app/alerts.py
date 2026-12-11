"""Deliver alerts by email (SMTP) and/or Slack. With neither configured, alerts are
still recorded in the database and visible on the dashboard's Alerts tab."""
from __future__ import annotations

import logging
import re
import smtplib
from email.message import EmailMessage

import httpx
from sqlalchemy.orm import Session

from .config import settings
from .models import Alert, Organization

log = logging.getLogger(__name__)


def _send_email(to: list[str], subject: str, body: str) -> None:
    msg = EmailMessage()
    msg["From"] = settings.smtp_from
    msg["To"] = ", ".join(to)
    msg["Subject"] = subject
    msg.set_content(body)
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20) as s:
        s.starttls()
        if settings.smtp_user:
            s.login(settings.smtp_user, settings.smtp_password)
        s.send_message(msg)


def _send_slack(url: str, subject: str, body: str) -> None:
    r = httpx.post(url, json={"text": f"*{subject}*\n{body}"}, timeout=15)
    r.raise_for_status()


def _send_whatsapp(to: str, subject: str, body: str) -> None:
    # Template variables may not contain newlines/tabs or long runs of spaces.
    text = re.sub(r"\s+", " ", f"{subject} — {body}").strip()[:1000]
    url = f"https://graph.facebook.com/{settings.wa_api_version}/{settings.wa_phone_number_id}/messages"
    payload = {
        "messaging_product": "whatsapp",
        "to": re.sub(r"[^0-9]", "", to),
        "type": "template",
        "template": {"name": settings.wa_template, "language": {"code": settings.wa_lang},
                     "components": [{"type": "body", "parameters": [{"type": "text", "text": text}]}]},
    }
    r = httpx.post(url, json=payload, headers={"Authorization": f"Bearer {settings.wa_token}"}, timeout=15)
    r.raise_for_status()


def dispatch(db: Session, org: Organization, kind: str, subject: str, body: str) -> list[Alert]:
    out: list[Alert] = []

    def record(channel: str, status: str, error: str | None = None):
        a = Alert(org_id=org.id, kind=kind, channel=channel, subject=subject, body=body, status=status, error=error)
        db.add(a)
        out.append(a)

    if org.alert_emails and settings.smtp_host:
        try:
            _send_email(org.alert_emails, subject, body)
            record("email", "sent")
        except Exception as e:
            log.exception("email alert failed")
            record("email", "failed", str(e))
    if org.slack_webhook_url:
        try:
            _send_slack(org.slack_webhook_url, subject, body)
            record("slack", "sent")
        except Exception as e:
            log.exception("slack alert failed")
            record("slack", "failed", str(e))
    if kind == "instant" and org.whatsapp_numbers and settings.whatsapp_enabled:
        for num in org.whatsapp_numbers:
            try:
                _send_whatsapp(num, subject, body)
                record("whatsapp", "sent")
            except Exception as e:
                log.exception("whatsapp alert failed")
                record("whatsapp", "failed", str(e))
    if not out:
        record("log", "logged")
        log.info("ALERT [%s] %s\n%s", kind, subject, body)
    return out
