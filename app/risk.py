"""Decide how risky each open PO is, from its dates plus everything vendors have said.

Pure functions, no database access, so every rule is unit-testable.
Levels, worst first: late > at_risk > watch > on_track. Closed POs are 'delivered' or 'cancelled'.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

SEVERITY = {"delivered": 0, "cancelled": 0, "on_track": 1, "watch": 2, "at_risk": 3, "late": 4}


@dataclass
class Signal:
    """One extraction linked to this PO (already filtered to trusted confidence)."""
    received_at: datetime
    data: dict
    email_id: int | None = None


@dataclass
class POState:
    po_number: str
    order_date: date
    need_by_date: date
    status: str = "open"
    quantity: int | None = None


@dataclass
class RiskResult:
    level: str
    reasons: list[str] = field(default_factory=list)
    codes: list[str] = field(default_factory=list)  # stable ids for reasons, used to detect *new* problems
    evidence_quote: str | None = None
    email_id: int | None = None
    vendor_eta: date | None = None
    last_vendor_status: str | None = None
    tracking_number: str | None = None
    last_contact: datetime | None = None


def _d(v) -> date | None:
    if v is None or isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def evaluate(po: POState, signals: list[Signal], today: date, *, buffer_days: int = 2,
             silence_days: int = 3, dispatch_lead_days: int = 4) -> RiskResult:
    signals = sorted(signals, key=lambda s: s.received_at)
    latest = signals[-1] if signals else None
    eta_sig = next((s for s in reversed(signals) if _d(s.data.get("new_eta"))), None)
    eta = _d(eta_sig.data.get("new_eta")) if eta_sig else None
    tracking = next((s.data.get("tracking_number") for s in reversed(signals) if s.data.get("tracking_number")), None)
    statuses = [s.data.get("status") for s in signals]
    dispatched = any(st in {"dispatched", "delivered"} for st in statuses) or bool(tracking)
    last_status = latest.data.get("status") if latest else None

    res = RiskResult(level="on_track", vendor_eta=eta, last_vendor_status=last_status,
                     tracking_number=tracking, last_contact=latest.received_at if latest else None)

    if po.status in {"delivered", "cancelled"}:
        res.level = po.status
        return res
    if "delivered" in statuses:
        res.level = "delivered"
        res.reasons = ["Vendor reports delivery — confirm receipt and close the PO"]
        return res

    days_left = (po.need_by_date - today).days
    found: list[tuple[str, str, str, Signal | None]] = []  # (level, code, reason, source)

    def add(level: str, code: str, reason: str, src: Signal | None = None):
        found.append((level, code, reason, src))

    if days_left < 0:
        add("late", "overdue", f"Past need-by date ({po.need_by_date:%d %b}) by {-days_left} day(s) and not delivered", latest)

    if last_status == "cancelled":
        add("at_risk", "cancelled", "Vendor says it cannot supply / cancelled the order", latest)
    if last_status == "on_hold":
        add("at_risk", "on_hold", "Vendor has put the order on hold", latest)

    if eta:
        slip = (eta - po.need_by_date).days
        if slip > 0:
            add("at_risk", "eta_after_need_by", f"Vendor ETA {eta:%d %b} is {slip} day(s) after need-by ({po.need_by_date:%d %b})", eta_sig)
        elif slip > -buffer_days and days_left >= 0:
            add("watch", "eta_in_buffer", f"Vendor ETA {eta:%d %b} leaves under {buffer_days} day(s) of buffer before need-by", eta_sig)

    if last_status == "delayed":
        if not eta or eta < (latest.received_at.date() if latest else today):
            dd = latest.data.get("delay_days") if latest else None
            if dd and today + timedelta(days=int(dd)) > po.need_by_date:
                add("at_risk", "delay_past_need_by", f"Vendor reports ~{dd}-day delay, which pushes past need-by", latest)
            elif days_left <= 14:
                add("at_risk", "delay_no_date", "Vendor reports a delay with no firm new date", latest)
            else:
                add("watch", "delay_no_date", "Vendor reports a delay with no firm new date", latest)
        elif eta <= po.need_by_date - timedelta(days=buffer_days):
            add("watch", "delay_within_need_by", "Vendor reports a delay, but the new date still meets need-by", latest)

    partial_sig = next((s for s in reversed(signals) if s.data.get("status") == "partial"), None)
    if partial_sig and partial_sig is latest:
        q, o = partial_sig.data.get("quantity_shipped"), partial_sig.data.get("quantity_ordered") or po.quantity
        add("at_risk", "partial", f"Partial shipment: {q} of {o}" if q and o else "Vendor reports a partial / short shipment", partial_sig)

    if latest and latest.data.get("hedging") and not dispatched:
        add("watch", "hedging", "Vendor's latest reply is vague / non-committal", latest)

    if not signals:
        since = (today - po.order_date).days
        if since >= silence_days:
            lvl = "at_risk" if days_left <= 7 else "watch"
            add(lvl, "no_response", f"No vendor response {since} days after PO was placed", None)
    elif not dispatched:
        quiet = (today - latest.received_at.date()).days
        if quiet >= 7 and 0 <= days_left <= 10:
            add("watch", "stale", f"No vendor update for {quiet} days, {days_left} day(s) to need-by", latest)

    if not dispatched and 0 <= days_left <= dispatch_lead_days:
        add("at_risk", "not_dispatched", f"Not dispatched yet with only {days_left} day(s) to need-by", latest)

    if not found:
        res.reasons = ["Dispatched" + (f" (tracking {tracking})" if tracking else "")] if dispatched else (
            ["Vendor confirmed"] if "confirmed" in statuses else [])
        return res

    found.sort(key=lambda f: -SEVERITY[f[0]])
    res.level = found[0][0]
    res.reasons = [r for _, _, r, _ in found]
    res.codes = [c for _, c, _, _ in found]
    top_src = next((src for _, _, _, src in found if src is not None), None)
    if top_src:
        res.evidence_quote = top_src.data.get("evidence_quote") or None
        res.email_id = top_src.email_id
    return res

