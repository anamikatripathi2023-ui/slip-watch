"""Add ~8 weeks of past, delivered orders (with the vendor emails and flags they produced) to an
existing organisation, so vendor scorecards and the delay trend have history to show.

    python -m scripts.seed_history                 # first organisation
    python -m scripts.seed_history --name "Demo Buyer Pvt Ltd"
"""
from __future__ import annotations

import argparse
import random
from datetime import date, datetime, time, timedelta

from sqlalchemy import select

from app.db import SessionLocal, init_db
from app.models import Email, Extraction, Organization, PurchaseOrder, RiskEvent, Vendor

# vendor name -> (typical days late on delivery, typical days to first reply, items)
PROFILES = {
    "Acme Steel Pvt Ltd": ([0, 2, 4, 5], [1, 2], ["MS sheet 2mm", "GI pipe 1 inch", "MS angle 40mm"]),
    "Shenzhen Brightway Electronics": ([0, 0, 1, 3], [2, 3], ["PCB assembly rev B", "LED driver board"]),
    "Gorakhpur Packaging Co": ([0, 0, 0, -1], [1], ["Corrugated boxes 3-ply", "Corrugated boxes 5-ply"]),
    "Kanpur Polymers": ([0, 2, 0, 6], [3, 4], ["HDPE granules", "PP granules"]),
    "Lucknow Fasteners": ([3, 4, 0, 5], [2, 3], ["SS bolt M8", "SS nut M8"]),
    "Delhi Label House": ([0, -1, 0, 0], [1], ["Printed label rolls"]),
}


def add_email(db, org, vendor, po, when: datetime, subject: str, body: str, data: dict):
    sender = (vendor.contact_emails or [f"info@{(vendor.email_domains or ['vendor.in'])[0]}"])[0]
    em = Email(org_id=org.id, from_address=sender, subject=subject, body_text=body, received_at=when,
               is_vendor_mail=True, processing_status="processed", created_at=when)
    db.add(em)
    db.flush()
    full = {"is_vendor_shipment_email": True, "po_numbers": [po.po_number], "new_eta": None, "dispatch_date": None,
            "delay_days": None, "quantity_shipped": None, "quantity_ordered": None, "tracking_number": None,
            "hedging": False, "risk_reason": "", "evidence_quote": body.split("\n")[0], "confidence": 0.9}
    full.update(data)
    db.add(Extraction(org_id=org.id, email_id=em.id, po_id=po.id, match_method="po_number", data=full,
                      confidence=0.9, extractor="rules", created_at=when))


def add_history(db, org: Organization) -> int:
    """Add past delivered orders to `org`. Returns how many were added (0 if already there)."""
    rnd = random.Random(7)
    today = date.today()
    if db.scalar(select(PurchaseOrder).where(PurchaseOrder.org_id == org.id, PurchaseOrder.po_number.like("PO-23%"))):
        return 0
    vendors = {v.name: v for v in db.scalars(select(Vendor).where(Vendor.org_id == org.id))}
    n = 23001
    for name, (lates, replies, items) in PROFILES.items():
        v = vendors.get(name)
        if not v:
            continue
        for k, late in enumerate(lates):
            need_by = today - timedelta(days=rnd.randint(4, 56))
            order = need_by - timedelta(days=rnd.randint(14, 21))
            item = items[k % len(items)]
            po = PurchaseOrder(org_id=org.id, vendor_id=v.id, po_number=f"PO-{n}", item=item, quantity=rnd.choice([100, 250, 500, 1000]),
                               order_date=order, need_by_date=need_by, status="delivered", risk_level="delivered",
                               delivered_at=datetime.combine(need_by + timedelta(days=late), time(15, 0)))
            n += 1
            db.add(po)
            db.flush()
            at = lambda d, h=11: datetime.combine(d, time(h, 0))  # noqa: E731
            add_email(db, org, v, po, at(order + timedelta(days=rnd.choice(replies))), f"{po.po_number} confirmation",
                      f"We confirm {po.po_number} for {item}. Delivery by {need_by:%d %b}.",
                      {"status": "confirmed", "new_eta": need_by.isoformat()})
            if late > 0:
                warn = need_by - timedelta(days=rnd.randint(2, 4))
                eta = need_by + timedelta(days=late)
                add_email(db, org, v, po, at(warn), f"{po.po_number} delay",
                          f"Dispatch of {po.po_number} is delayed. Revised delivery {eta:%d %b}.",
                          {"status": "delayed", "new_eta": eta.isoformat()})
                db.add(RiskEvent(org_id=org.id, po_id=po.id, level="at_risk", previous_level="on_track",
                                 reasons=[f"Vendor ETA {eta:%d %b} is {late} day(s) after need-by ({need_by:%d %b})"],
                                 evidence_quote=f"Dispatch of {po.po_number} is delayed. Revised delivery {eta:%d %b}.",
                                 created_at=at(warn, 12), feedback=rnd.choice(["correct", "correct", "correct", None])))
            ship = need_by + timedelta(days=max(late, 0) - 2)
            add_email(db, org, v, po, at(ship), f"{po.po_number} dispatched",
                      f"{po.po_number} dispatched today, LR no {rnd.randint(10_000_000, 99_999_999)}.",
                      {"status": "dispatched"})
    db.commit()
    return n - 23001


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default=None)
    args = ap.parse_args()
    init_db()
    with SessionLocal() as db:
        q = select(Organization)
        org = db.scalar(q.where(Organization.name == args.name) if args.name else q.order_by(Organization.id))
        if not org:
            print("No organisation found. Run scripts.seed_demo first.")
            return
        added = add_history(db, org)
        print(f"Added {added} past orders with emails and flags to '{org.name}'." if added else "History already added.")


if __name__ == "__main__":
    main()
