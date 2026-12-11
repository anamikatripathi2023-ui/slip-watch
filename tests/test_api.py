"""End-to-end through the HTTP API with a throwaway SQLite database."""
import io
import os
from datetime import date, timedelta

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    if os.path.exists("test_shipsentinel.db"):
        os.remove("test_shipsentinel.db")
    with TestClient(app) as c:
        yield c
    os.remove("test_shipsentinel.db")


def _org(client, name):
    r = client.post("/admin/orgs", json={"name": name}, headers={"X-Admin-Token": "test-admin"})
    assert r.status_code == 200
    return r.json()


def test_flow(client):
    org = _org(client, "Acme Buyer")
    H = {"X-API-Key": org["api_key"]}
    t = date.today()
    csv = ("PO No,Supplier,Vendor Email,Item,Qty,PO Date,Due Date\n"
           f"PO-9001,Steel Co,sales@steelco.in,MS sheet,100,{t - timedelta(days=5)},{t + timedelta(days=6)}\n"
           f"PO-9002,Box Co,hi@boxco.in,Cartons,50,{t - timedelta(days=1)},{t + timedelta(days=30)}\n")
    r = client.post("/api/pos/upload", files={"file": ("pos.csv", io.BytesIO(csv.encode()), "text/csv")}, headers=H)
    assert r.json() == {"created": 2, "updated": 0, "errors": []}

    eta = (t + timedelta(days=12)).strftime("%d %b %Y")
    r = client.post("/api/emails", json={"from_address": "sales@steelco.in", "subject": "PO-9001",
                                         "body_text": f"PO-9001 is delayed. Revised delivery date {eta}."}, headers=H)
    e = r.json()
    assert e["status"] == "processed" and e["matched_pos"][0]["po_number"] == "PO-9001"

    pos = {p["po_number"]: p for p in client.get("/api/pos", headers=H).json()}
    assert pos["PO-9001"]["risk_level"] == "at_risk"
    assert pos["PO-9002"]["risk_level"] == "on_track"

    alerts = client.get("/api/alerts", headers=H).json()
    assert any("PO-9001" in a["subject"] for a in alerts)

    ev = client.get("/api/risk-events", headers=H).json()[0]
    assert client.post(f"/api/risk-events/{ev['id']}/feedback", json={"verdict": "correct"}, headers=H).status_code == 200
    assert client.get("/api/summary", headers=H).json()["flag_precision"] == 1.0

    # unknown sender, no PO -> review queue -> human links it
    r = client.post("/api/emails", json={"from_address": "someone@gmail.com", "body_text": "Cartons will be late by 3 days."}, headers=H)
    assert r.json()["status"] == "needs_review"
    r = client.post(f"/api/emails/{r.json()['id']}/assign", json={"po_id": pos["PO-9002"]["id"]}, headers=H)
    assert r.json()["status"] == "processed"

    # inbound webhook (Postmark JSON)
    r = client.post(f"/inbound/{org['inbound_address'].split('@')[0]}",
                    json={"From": "sales@steelco.in", "Subject": "PO-9001", "TextBody": "PO-9001 dispatched, AWB 123456789"})
    assert r.json() == {"accepted": True}

    assert client.post("/api/jobs/daily", headers=H).json()["evaluated"] >= 1


def test_tenant_isolation(client):
    a, b = _org(client, "Org A"), _org(client, "Org B")
    t = date.today()
    csv = f"po_number,vendor_name,need_by_date\nPO-A1,V,{t + timedelta(days=9)}\n"
    client.post("/api/pos/upload", files={"file": ("p.csv", io.BytesIO(csv.encode()), "text/csv")}, headers={"X-API-Key": a["api_key"]})
    assert client.get("/api/pos", headers={"X-API-Key": b["api_key"]}).json() == []
    assert client.get("/api/pos", headers={"X-API-Key": "nope"}).status_code == 401


def test_owner_name_and_email_phases(client):
    org = _org(client, "Phase Co")
    H = {"X-API-Key": org["api_key"]}
    assert client.patch("/api/org", json={"owner_name": "Anamika"}, headers=H).json()["owner_name"] == "Anamika"
    client.post("/api/emails", json={"from_address": "x@news.com", "body_text": "Weekly newsletter. Unsubscribe."}, headers=H)
    client.post("/api/emails", json={"from_address": "a@b.com", "body_text": "Order will be delayed by 3 days."}, headers=H)
    r = client.get("/api/stats/email-phases", headers=H).json()
    got = {p["key"]: p["count"] for p in r["phases"]}
    assert r["total"] == 2 and got["ignored"] == 1 and got["needs_review"] == 1


def test_features(client):
    org = _org(client, "Feature Co")
    H = {"X-API-Key": org["api_key"]}
    t = date.today()
    csv = ("po_number,vendor_name,vendor_email,item,quantity,order_date,need_by_date\n"
           f"PO-7001,Steel Co,sales@steelco.in,MS sheet,100,{t - timedelta(days=10)},{t + timedelta(days=5)}\n"
           f"PO-7002,Steel Co,sales@steelco.in,GI pipe,50,{t - timedelta(days=20)},{t - timedelta(days=3)}\n")
    client.post("/api/pos/upload", files={"file": ("p.csv", io.BytesIO(csv.encode()), "text/csv")}, headers=H)
    eta = (t + timedelta(days=9)).strftime("%d %b %Y")
    client.post("/api/emails", json={"from_address": "sales@steelco.in", "body_text": f"PO-7001 delayed. Revised delivery {eta}."}, headers=H)
    pos = {p["po_number"]: p for p in client.get("/api/pos", headers=H).json()}

    # notes
    r = client.post(f"/api/pos/{pos['PO-7001']['id']}/notes", json={"kind": "call", "text": "Spoke to Vikas, will try 2 days earlier"}, headers=H)
    assert r.status_code == 200
    assert client.get(f"/api/pos/{pos['PO-7001']['id']}/notes", headers=H).json()[0]["kind"] == "call"
    assert client.post(f"/api/pos/{pos['PO-7001']['id']}/notes", json={"kind": "call", "text": "  "}, headers=H).status_code == 400

    # chase draft uses the right angle
    d = client.post(f"/api/pos/{pos['PO-7001']['id']}/chase", headers=H).json()
    assert d["to"] == "sales@steelco.in" and "PO-7001" in d["subject"] and "need-by" in d["body"]
    assert "overdue" in client.post(f"/api/pos/{pos['PO-7002']['id']}/chase", headers=H).json()["subject"].lower()

    # deliver one late -> scorecard + trend
    client.patch(f"/api/pos/{pos['PO-7002']['id']}", json={"status": "delivered"}, headers=H)
    card = client.get("/api/vendors/scorecards", headers=H).json()[0]
    assert card["delivered"] == 1 and card["on_time_rate"] == 0.0 and card["avg_days_late"] == 3 and card["score"] is not None
    tr = client.get("/api/stats/trend", headers=H).json()
    assert len(tr) == 8 and tr[-1]["delivered_late"] == 1 and tr[-1]["delay_emails"] == 1

    # weekly pdf
    r = client.get("/api/reports/weekly.pdf", headers=H)
    assert r.status_code == 200 and r.content[:4] == b"%PDF"

    # whatsapp numbers are cleaned
    assert client.patch("/api/org", json={"whatsapp_numbers": ["+91 98765-43210", "12"]}, headers=H).json()["whatsapp_numbers"] == ["919876543210"]


def _pdf_po_bytes():
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", size=11)
    for line in ["PURCHASE ORDER", "PO No: PO-24210", "PO Date: 09/12/2026", "To, M/s Gorakhpur Packaging Co",
                 "S.No  Description  Qty  Unit  Rate  Amount", "1 Corrugated box 5-ply 1500 Nos 18.50 27750.00",
                 "Total 27750.00", "Delivery date: 24/12/2026"]:
        pdf.cell(0, 8, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def test_po_intake(client):
    import base64
    org = _org(client, "Sharma Industries")
    H = {"X-API-Key": org["api_key"]}
    t = date.today()

    # 1) Not configured yet: a PO the buyer BCC'd is recognised from its content, and we learn the buyer's domain
    body = ("Dear Sir,\n\nPlease supply against our Purchase Order No: 4500123.\n\n"
            "1. GI pipe 1 inch - 300 nos\n2. MS angle 40mm - 120 nos\n\nDelivery: within 10 days\n\nRegards,\nRavi, Sharma Industries")
    r = client.post("/api/emails", json={"from_address": "ravi@sharma.in", "to_addresses": ["sales@steelco.in", "x@in.slipwatch.app"],
                                         "subject": "Purchase Order 4500123", "body_text": body}, headers=H).json()
    assert r["status"] == "processed" and r["matched_pos"][0]["po_number"] == "4500123"
    po = client.get(f"/api/pos/{r['matched_pos'][0]['po_id']}", headers=H).json()
    assert po["vendor"] == "Steelco" and po["item"].startswith("GI pipe 1 inch, MS angle 40mm")
    assert po["need_by_date"] == (t + timedelta(days=10)).isoformat()
    assert client.get("/api/org", headers=H).json()["own_addresses"] == ["sharma.in"]

    # 2) Configured: plain PO with labelled fields and an M/s vendor line
    body2 = ("To,\nM/s Bharat Steel Traders,\nKanpur\n\nPurchase Order PO-24109\n\nItem: MS round bar 12mm\nQty: 800 kg\n"
             "Rate: 62/kg\nDelivery date: 28/12/2026\n")
    r = client.post("/api/emails", json={"from_address": "purchase@sharma.in", "to_addresses": ["dispatch@bharatsteel.in"],
                                         "subject": "PO-24109", "body_text": body2}, headers=H).json()
    po2 = client.get(f"/api/pos/{r['matched_pos'][0]['po_id']}", headers=H).json()
    assert (po2["po_number"], po2["vendor"], po2["item"], po2["quantity"], po2["need_by_date"]) == \
           ("PO-24109", "Bharat Steel Traders", "MS round bar 12mm", 800, "2026-12-28")
    # the buyer's own PO email is NOT a vendor reply
    assert po2["last_vendor_contact_at"] is None

    # 3) Vendor acknowledges it -> normal vendor path, matched to the new order
    r = client.post("/api/emails", json={"from_address": "dispatch@bharatsteel.in", "subject": "Re: PO-24109",
                                         "body_text": "We confirm receipt of your Purchase Order PO-24109. Dispatch by 26 Dec 2026."}, headers=H).json()
    assert r["status"] == "processed" and r["matched_pos"][0]["po_number"] == "PO-24109" and r["extraction"]["status"] == "confirmed"

    # 4) Manually forwarded PO with a PDF attachment (Postmark JSON)
    fwd = ("FYI\n\n---------- Forwarded message ---------\nFrom: Ravi <ravi@sharma.in>\nDate: Wed, 9 Dec 2026 at 11:02\n"
           "Subject: Purchase order PO-24210\nTo: orders@gkppack.co.in\n\nPlease find attached our purchase order.\n")
    r = client.post(f"/inbound/{org['inbound_address'].split('@')[0]}", json={
        "From": "ravi@sharma.in", "Subject": "Fwd: Purchase order PO-24210", "TextBody": fwd,
        "Attachments": [{"ContentType": "application/pdf", "Content": base64.b64encode(_pdf_po_bytes()).decode()}]})
    assert r.json() == {"accepted": True}
    pos = {p["po_number"]: p for p in client.get("/api/pos", headers=H).json()}
    p3 = pos["PO-24210"]
    assert (p3["vendor"], p3["item"], p3["quantity"], p3["need_by_date"], p3["order_date"]) == \
           ("Gorakhpur Packaging Co", "Corrugated box 5-ply", 1500, "2026-12-24", "2026-12-09")

    # 5) PO without a delivery date -> review queue with a draft, then the user completes it
    r = client.post("/api/emails", json={"from_address": "purchase@sharma.in", "to_addresses": ["sales@steelco.in"],
                                         "subject": "Purchase order PO-24300", "body_text": "Purchase Order PO-24300\nItem: Bolts M10\nQty: 2000 pcs"}, headers=H).json()
    assert r["status"] == "needs_review" and r["extraction"]["missing"] == ["need_by_date"]
    r = client.post(f"/api/emails/{r['id']}/create-po", json={**{k: r["extraction"][k] for k in ("po_number", "vendor_name", "vendor_email", "item", "quantity", "order_date")},
                                                             "need_by_date": "2027-01-05"}, headers=H).json()
    assert r["status"] == "processed" and r["matched_pos"][0]["po_number"] == "PO-24300"

    # 6) The buyer's own non-PO email (e.g. CC on a chat) is skipped, and phases count new POs
    r = client.post("/api/emails", json={"from_address": "ravi@sharma.in", "body_text": "Thanks, noted. Lunch at 1?"}, headers=H).json()
    assert r["status"] == "ignored"
    ph = {x["key"]: x["count"] for x in client.get("/api/stats/email-phases", headers=H).json()["phases"]}
    assert ph["new_po"] == 4 and ph["confirmed"] == 1
