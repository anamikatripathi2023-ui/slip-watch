"""Create a demo organisation with realistic POs and vendor emails, dated relative to today.

    python -m scripts.seed_demo            # prints the demo API key
    python -m scripts.seed_demo --files    # also writes sample_data/ CSV + .eml files for manual upload
"""
from __future__ import annotations

import argparse
import csv
from datetime import date, datetime, time, timedelta
from email.utils import format_datetime
from pathlib import Path

from sqlalchemy import select

from app.db import SessionLocal, init_db
from app.email_parser import parse_eml
from app.models import Organization
from app.pipeline import process_email, reevaluate_po
from app.vendors import upsert_vendor
from app.models import PurchaseOrder

ROOT = Path(__file__).resolve().parent.parent


def build(today: date):
    d = lambda n: today + timedelta(days=n)  # noqa: E731
    fmt = lambda x: x.strftime("%d %b %Y")  # noqa: E731
    pos = [
        # po, vendor, contact email, item, qty, order offset, need-by offset
        ("PO-24001", "Acme Steel Pvt Ltd", "dispatch@acmesteel.in", "MS sheet 2mm", 500, -12, 6),
        ("PO-24002", "Shenzhen Brightway Electronics", "sales@brightway-elec.com", "PCB assembly rev C", 1000, -20, 15),
        ("PO-24003", "Gorakhpur Packaging Co", "orders@gkppack.co.in", "Corrugated boxes 3-ply", 2000, -10, 3),
        ("PO-24004", "Kanpur Polymers", "info@kanpurpolymers.in", "HDPE granules", 750, -5, 20),
        ("PO-24005", "Shenzhen Brightway Electronics", "sales@brightway-elec.com", "LED driver board", 400, -8, 12),
        ("PO-24006", "Acme Steel Pvt Ltd", "dispatch@acmesteel.in", "GI pipe 1 inch", 300, -9, 9),
        ("PO-24007", "Lucknow Fasteners", "accounts@lkofasteners.com", "SS bolt M8", 5000, -25, -2),
        ("PO-24008", "Delhi Label House", "print@delhilabels.in", "Printed label rolls", 60, -6, 7),
    ]
    emails = [
        # (from, subject, body, received offset days)
        ("dispatch@acmesteel.in", "RE: PO-24001 delivery update",
         f"Dear Sir,\n\nDue to a raw material shortage at our mill, dispatch of PO-24001 (MS sheet 2mm) has been delayed.\n"
         f"Revised delivery date: {fmt(d(10))}.\n\nSorry for the inconvenience.\nRegards,\nVikas, Acme Steel", -1),
        ("sales@brightway-elec.com", "PO 24002 shipped",
         f"Hi,\n\nPO 24002 (PCB assembly rev C, 1000 pcs) was shipped today via DHL. AWB 7834562190.\n"
         f"Expected delivery {fmt(d(8))}.\n\nBest,\nLily Chen", -2),
        ("orders@gkppack.co.in", "Order acknowledgement PO-24003",
         "Namaste,\n\nWe confirm receipt of PO-24003 for 2000 corrugated boxes. Production is in progress.\n\nThanks,\nGorakhpur Packaging", -6),
        ("sales@brightway-elec.com", "Re: LED driver boards",
         "Hello,\n\nWe are trying our best to complete PO 24005 but it is subject to availability of driver ICs from our supplier. "
         "We will update you next week.\n\nLily", -1),
        ("dispatch@acmesteel.in", "Dispatch details PO-24006",
         "Sir,\n\nAgainst PO-24006 we have dispatched 180 of 300 pcs GI pipe today, LR no 55123987 (VRL Logistics). "
         "Balance quantity will follow.\n\nVikas", 0),
        ("accounts@lkofasteners.com", "PO-24007 confirmation",
         f"Dear Customer,\n\nPO-24007 for SS bolt M8 x 5000 is confirmed. Delivery by {fmt(d(-2))}.\n\nLucknow Fasteners", -9),
        ("print@delhilabels.in", "Label rolls",
         "Hi, your label rolls are printed and packed. We confirm dispatch tomorrow morning.\n- Delhi Label House", 0),
        ("rajesh.k.boxes@gmail.com", "boxes order",
         "Sir, the boxes order will be late by 4 days due to labour issue at the factory. Sorry.\nRajesh", 0),
        ("newsletter@tradeindia-weekly.com", "This week in Indian manufacturing",
         "Top stories: steel prices, new export incentives, and 5 tips for MSME growth. Unsubscribe anytime.", 0),
        # POs the buyer sent with Slip Watch in BCC -> orders created automatically
        ("purchase@demo-buyer.in", "Purchase Order PO-24009",
         f"To,\nM/s Acme Steel Pvt Ltd\n\nPlease supply against our Purchase Order PO-24009.\n\nItem: MS round bar 12mm\nQty: 800 kg\n"
         f"Rate: Rs 62/kg\nDelivery date: {fmt(d(16))}\n\nRegards,\nPurchase team, Demo Buyer Pvt Ltd", 0, "dispatch@acmesteel.in"),
        ("purchase@demo-buyer.in", "PO-24010 HDPE granules",
         "Dear Sir,\n\nPurchase Order PO-24010\n1. HDPE granules - 500 kg\n\nPlease confirm the dispatch schedule.\n\nRegards,\nPurchase team",
         0, "info@kanpurpolymers.in"),
    ]
    return pos, emails


def to_eml(frm: str, subject: str, body: str, when: datetime, n: int, to: str = "purchase@demo-buyer.in") -> bytes:
    return (
        f"From: {frm}\nTo: {to}\nSubject: {subject}\nDate: {format_datetime(when)}\n"
        f"Message-ID: <demo-{n}-{when:%Y%m%d}@shipsentinel.demo>\nContent-Type: text/plain; charset=utf-8\n\n{body}\n"
    ).encode()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--files", action="store_true", help="also write sample_data/ files")
    ap.add_argument("--name", default="Demo Buyer Pvt Ltd")
    ap.add_argument("--owner", default=None, help="first name to greet on the dashboard")
    args = ap.parse_args()

    init_db()
    today = date.today()
    pos, emails = build(today)

    if args.files:
        out = ROOT / "sample_data"
        (out / "emails").mkdir(parents=True, exist_ok=True)
        with open(out / "purchase_orders.csv", "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["po_number", "vendor_name", "vendor_email", "item", "quantity", "order_date", "need_by_date"])
            for po, v, e, item, q, od, nb in pos:
                w.writerow([po, v, e, item, q, (today + timedelta(days=od)).isoformat(), (today + timedelta(days=nb)).isoformat()])
        for i, (frm, subj, body, off, *to) in enumerate(emails, 1):
            when = datetime.combine(today + timedelta(days=off), time(10, 30))
            (out / "emails" / f"{i:02d}_{frm.split('@')[0]}.eml").write_bytes(to_eml(frm, subj, body, when, i, *to))
        print(f"Wrote sample files to {out}")

    with SessionLocal() as db:
        org = db.scalar(select(Organization).where(Organization.name == args.name))
        if org:
            print(f"Demo org already exists. API key: {org.api_key}")
            return
        org = create_demo(db, args.name, args.owner)
        print(f"Created demo org '{org.name}'.\nAPI key: {org.api_key}\nInbound token: {org.inbound_token}")


def create_demo(db, name: str = "Demo Buyer Pvt Ltd", owner: str | None = None, api_key: str | None = None) -> Organization:
    """Build the full demo company (open orders, vendor emails, sent POs, 8 weeks of history)."""
    from scripts.seed_history import add_history

    today = date.today()
    pos, emails = build(today)
    org = Organization(name=name, owner_name=owner, alert_emails=[], own_addresses=["demo-buyer.in"])
    if api_key:
        org.api_key = api_key
    db.add(org)
    db.flush()
    for po, v, e, item, q, od, nb in pos:
        vend = upsert_vendor(db, org.id, v, [e.split("@")[1]], [e])
        db.add(PurchaseOrder(org_id=org.id, vendor_id=vend.id, po_number=po, item=item, quantity=q,
                             order_date=today + timedelta(days=od), need_by_date=today + timedelta(days=nb)))
    db.commit()
    for p in db.scalars(select(PurchaseOrder).where(PurchaseOrder.org_id == org.id)):
        reevaluate_po(db, org, p, today, send_alerts=False)
    db.commit()
    for i, (frm, subj, body, off, *to) in enumerate(emails, 1):
        when = datetime.combine(today + timedelta(days=off), time(10, 30) if not to else time(9, 15))
        process_email(db, org, parse_eml(to_eml(frm, subj, body, when, i, *to)), today)
    add_history(db, org)
    return org


if __name__ == "__main__":
    main()
