from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .models import Vendor

# Free mail providers: never treat the whole domain as one vendor or as "us".
PUBLIC_DOMAINS = {"gmail.com", "yahoo.com", "yahoo.co.in", "outlook.com", "hotmail.com", "live.com", "rediffmail.com",
                  "icloud.com", "proton.me", "protonmail.com", "aol.com", "zoho.com", "ymail.com"}


def upsert_vendor(db: Session, org_id: int, name: str, domains: list[str], contacts: list[str]) -> Vendor:
    v = db.scalar(select(Vendor).where(Vendor.org_id == org_id, func.lower(Vendor.name) == name.strip().lower()))
    if not v:
        v = Vendor(org_id=org_id, name=name.strip(), email_domains=[], contact_emails=[])
        db.add(v)
        db.flush()
    doms = {d.lower().lstrip("@").strip() for d in (v.email_domains or []) + domains
            if d and d.strip() and d.lower().lstrip("@").strip() not in PUBLIC_DOMAINS}
    cons = {c.lower().strip() for c in (v.contact_emails or []) + contacts if c and c.strip()}
    v.email_domains, v.contact_emails = sorted(doms), sorted(cons)
    return v
