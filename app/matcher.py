"""Link an email's extracted facts to the purchase order(s) it is about.

Order of evidence, strongest first:
  1. PO number written in the email           -> confidence 0.95
  2. sender's vendor has exactly one open PO  -> 0.8
  3. sender's vendor + item name in the email -> 0.7
Anything weaker goes to the review queue instead of guessing.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from .models import PurchaseOrder, Vendor


def norm_po(s: str) -> str:
    s = re.sub(r"[^A-Z0-9]", "", str(s).upper())
    return re.sub(r"^(PO|PURCHASEORDER)(?=\d)", "", s)


@dataclass
class Match:
    po: PurchaseOrder
    method: str
    confidence: float


def find_vendor(vendors: list[Vendor], sender: str) -> Vendor | None:
    sender = sender.lower()
    domain = sender.rsplit("@", 1)[-1] if "@" in sender else ""
    for v in vendors:
        if sender and sender in [c.lower() for c in (v.contact_emails or [])]:
            return v
    for v in vendors:
        doms = [d.lower().lstrip("@") for d in (v.email_domains or [])]
        if domain and any(domain == d or domain.endswith("." + d) for d in doms):
            return v
    return None


def _item_tokens(item: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9]{3,}", item.lower()) if t not in {"the", "and", "for", "with", "mm", "pcs"}}


def match_pos(
    po_numbers: list[str],
    text: str,
    sender: str,
    open_pos: list[PurchaseOrder],
    vendors: list[Vendor],
) -> list[Match]:
    by_norm = {norm_po(p.po_number): p for p in open_pos}
    matches: list[Match] = []
    for raw in po_numbers:
        po = by_norm.get(norm_po(raw))
        if po and po not in [m.po for m in matches]:
            matches.append(Match(po, "po_number", 0.95))
    if matches:
        return matches

    vendor = find_vendor(vendors, sender)
    if vendor is None:
        return []
    vendor_pos = [p for p in open_pos if p.vendor_id == vendor.id]
    if len(vendor_pos) == 1:
        return [Match(vendor_pos[0], "vendor_single_open_po", 0.8)]

    words = set(re.findall(r"[a-z0-9]{3,}", text.lower()))
    scored = []
    for p in vendor_pos:
        toks = _item_tokens(p.item or "")
        if toks:
            overlap = len(toks & words) / len(toks)
            if overlap >= 0.5:
                scored.append((overlap, p))
    scored.sort(key=lambda x: -x[0])
    if len(scored) == 1 or (len(scored) > 1 and scored[0][0] > scored[1][0]):
        return [Match(scored[0][1], "vendor_item", 0.7)]
    return []
