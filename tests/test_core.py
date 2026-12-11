from datetime import date, datetime

from app.email_parser import ParsedEmail, parse_eml, strip_quoted
from app.extractor import RuleExtractor, parse_date
from app.risk import POState, Signal, evaluate

TODAY = date(2026, 12, 11)
NOW = datetime(2026, 12, 11, 10, 0)


def em(body, subject="", sender="v@vendor.in", when=NOW):
    return ParsedEmail(from_address=sender, subject=subject, body_text=body, received_at=when)


X = RuleExtractor()


# ------------------------------------------------------------ extraction ---

def test_delay_with_new_date():
    r = X.extract(em("Dispatch of PO-24001 is delayed due to raw material shortage. Revised delivery date: 21 Dec 2026."))
    assert r.status == "delayed"
    assert r.new_eta == date(2026, 12, 21)
    assert "PO-24001" in r.po_numbers or "24001" in r.po_numbers
    assert "delayed" in r.evidence_quote


def test_dispatched_with_tracking():
    r = X.extract(em("PO 24002 shipped today via DHL. AWB 7834562190. Expected delivery 19/12/2026."))
    assert r.status == "dispatched"
    assert r.tracking_number == "7834562190"
    assert r.new_eta == date(2026, 12, 19)


def test_day_first_dates_and_year_rollover():
    assert parse_date("05/01/2027", TODAY) == date(2027, 1, 5)
    assert parse_date("5 Jan", TODAY) == date(2027, 1, 5)  # written in December -> next January
    assert parse_date("2026-12-20", TODAY) == date(2026, 12, 20)


def test_partial_shipment():
    r = X.extract(em("Against PO-24006 we have dispatched 180 of 300 pcs today, LR no 55123987."))
    assert r.status == "partial"
    assert (r.quantity_shipped, r.quantity_ordered) == (180, 300)
    assert r.tracking_number == "55123987"


def test_hedging():
    r = X.extract(em("We are trying our best to complete PO 24005 but it is subject to availability of ICs."))
    assert r.hedging is True


def test_delay_days_words():
    r = X.extract(em("The boxes order will be late by 4 days due to labour issue."))
    assert r.status == "delayed" and r.delay_days == 4


def test_newsletter_not_shipment():
    r = X.extract(em("Top stories this week: steel prices and MSME growth tips. Unsubscribe anytime.", sender="news@x.com"))
    assert r.is_vendor_shipment_email is False


def test_quoted_history_ignored():
    body = "Thanks, noted.\n\nOn Mon, 7 Dec 2026, Buyer wrote:\n> PO-1 is delayed, new date 30 Dec"
    assert "delayed" not in strip_quoted(body)


def test_parse_eml_roundtrip():
    raw = b"From: Vikas <dispatch@acmesteel.in>\nSubject: PO-1 update\nDate: Thu, 10 Dec 2026 10:30:00 +0530\n\nDelayed to 20 Dec."
    p = parse_eml(raw)
    assert p.from_address == "dispatch@acmesteel.in" and p.sender_domain == "acmesteel.in"
    assert p.received_at.date() == date(2026, 12, 10)


# ------------------------------------------------------------------ risk ---

PO = POState(po_number="PO-1", order_date=date(2026, 12, 1), need_by_date=date(2026, 12, 17), quantity=500)


def sig(**data):
    return Signal(received_at=datetime(2026, 12, 10, 9), data=data, email_id=1)


def test_eta_after_need_by_is_at_risk():
    r = evaluate(PO, [sig(status="delayed", new_eta="2026-12-21", evidence_quote="delayed")], TODAY)
    assert r.level == "at_risk" and "eta_after_need_by" in r.codes and r.evidence_quote == "delayed"


def test_eta_inside_buffer_is_watch():
    r = evaluate(PO, [sig(status="confirmed", new_eta="2026-12-16")], TODAY, buffer_days=2)
    assert r.level == "watch"


def test_silence_is_flagged():
    far = POState("PO-4", date(2026, 12, 1), date(2027, 1, 20))
    r = evaluate(far, [], TODAY, silence_days=3)
    assert r.level == "watch" and r.codes == ["no_response"]
    # silence with a week or less to go is more serious
    assert evaluate(PO, [], TODAY, silence_days=3).level == "at_risk"


def test_overdue_is_late():
    po = POState("PO-2", date(2026, 11, 1), date(2026, 12, 9))
    assert evaluate(po, [sig(status="confirmed")], TODAY).level == "late"


def test_dispatched_on_track():
    r = evaluate(PO, [sig(status="dispatched", tracking_number="AWB1", new_eta="2026-12-14")], TODAY)
    assert r.level == "on_track"


def test_not_dispatched_close_to_need_by():
    po = POState("PO-3", date(2026, 12, 1), date(2026, 12, 14))
    assert evaluate(po, [sig(status="confirmed")], TODAY, dispatch_lead_days=4).level == "at_risk"


def test_delivered_closes():
    assert evaluate(PO, [sig(status="delivered")], TODAY).level == "delivered"


def test_llm_output_parsing_validates_schema():
    from app.extractor import LLMExtractor
    raw = 'Here you go:\n{"is_vendor_shipment_email": true, "po_numbers": ["PO-1"], "status": "delayed", "new_eta": "2026-12-21", ' \
          '"dispatch_date": null, "delay_days": 4, "quantity_shipped": null, "quantity_ordered": null, "tracking_number": null, ' \
          '"hedging": false, "risk_reason": "late", "evidence_quote": "delayed", "confidence": 1.4}'
    r = LLMExtractor._parse(raw)
    assert r.status == "delayed" and r.new_eta == date(2026, 12, 21) and r.confidence == 1.0
    import pytest
    with pytest.raises(Exception):
        LLMExtractor._parse('{"status": "exploded"}')


def test_whatsapp_payload(monkeypatch):
    from app import alerts
    sent = {}

    class R:
        def raise_for_status(self):
            pass

    def fake_post(url, json, headers, timeout):
        sent.update(url=url, json=json, headers=headers)
        return R()

    monkeypatch.setattr(alerts.httpx, "post", fake_post)
    monkeypatch.setattr(alerts.settings, "wa_token", "tok")
    monkeypatch.setattr(alerts.settings, "wa_phone_number_id", "123")
    alerts._send_whatsapp("+91 98765 43210", "[AT RISK] PO-1", "Why:\n- ETA after need-by\n\n  late")
    assert sent["url"].endswith("/123/messages") and sent["headers"]["Authorization"] == "Bearer tok"
    p = sent["json"]["template"]["components"][0]["parameters"][0]["text"]
    assert sent["json"]["to"] == "919876543210" and "\n" not in p and "  " not in p
