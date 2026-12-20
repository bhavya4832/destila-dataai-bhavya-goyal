"""Generic graph queries (Phase 1). Standard library only, Python 3.11+.

Every function takes parameters; none contains an expected answer.
Results carry the sources (file, row) of the facts they use.
"""
from __future__ import annotations

import math
import re
from typing import Iterable

from kg_store import Graph

P90_METHOD = "P90 by linear interpolation between order statistics (type 7; NumPy default, Excel PERCENTILE.INC)"


def percentile(values: Iterable[float], p: float) -> float | None:
    """Type 7 percentile, p in [0, 1]. Median is percentile(values, 0.5)."""
    xs = sorted(values)
    n = len(xs)
    if n == 0:
        return None
    h = 1 + (n - 1) * p
    k = math.floor(h)
    if k >= n:
        return float(xs[-1])
    return xs[k - 1] + (h - k) * (xs[k] - xs[k - 1])


_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def validate_month(month) -> str:
    """Accept exactly YYYY-MM with a real month 01..12. Anything else raises ValueError (no prefix guessing)."""
    if not isinstance(month, str) or not _MONTH_RE.match(month):
        raise ValueError(f"month must be exactly YYYY-MM with month 01-12, got {month!r}")
    return month


def validate_months(months) -> list[str]:
    if isinstance(months, str) or not months:
        raise ValueError(f"gate_months must be a non-empty list of YYYY-MM strings, got {months!r}")
    return [validate_month(m) for m in months]


def _r(x, places: int = 1):
    """Display rounding only (e.g. 55.800000000000004 -> 55.8)."""
    return None if x is None else round(x, places)


def _src(node: dict) -> list[dict]:
    return [{"file": s.get("file"), "row": s.get("row"), "pk": s.get("pk")} for s in node["sources"]]


def po_parties(g: Graph, po_id: str) -> dict:
    """Buyer and supplier of one purchase order, found by following BUYER and FROM_VENDOR edges."""
    po = g.find("PurchaseOrder", po_id)
    if po is None:
        return {"found": False, "po_id": po_id, "note": "no such purchase order in the graph"}
    buyers = g.out(po["id"], "BUYER")
    vendors = g.out(po["id"], "FROM_VENDOR")
    return {
        "found": True, "po_id": po_id,
        "buyer": [{"person_id": b["key"], **{k: b["props"][k] for k in ("name", "department", "role")},
                   "sources": _src(b)} for b in buyers],
        "supplier": [{"vendor_id": v["key"], **{k: v["props"][k] for k in ("name", "country", "lane")},
                      "sources": _src(v)} for v in vendors],
        "po_sources": _src(po), "po_status": po["props"]["status"], "dq_flags": po["dq_flags"],
    }


def pos_approved_in_month_with_nothing_received(g: Graph, month: str) -> dict:
    """POs whose approved_at falls in `month` (YYYY-MM) and whose de-duplicated lines have qty_received summing to 0."""
    month = validate_month(month)
    selected, approved_in_month = [], 0
    for po in g.nodes("PurchaseOrder"):
        approved_at = po["props"].get("approved_at")
        if not approved_at or not approved_at.startswith(month):
            continue
        approved_in_month += 1
        lines = g.out(po["id"], "HAS_LINE")
        if sum(l["props"]["qty_received"] for l in lines) == 0:
            selected.append({"po_id": po["key"], "n_lines": len(lines), "sources": _src(po)})
    return {
        "month": month, "approved_in_month": approved_in_month, "count": len(selected),
        "po_ids": [s["po_id"] for s in selected], "items": selected,
        "definition": "approved_at in month; sum of qty_received over de-duplicated PO lines is 0",
    }


def vendor_lead_time_stats(g: Graph, vendor_name: str, gate_months: list[str],
                           include_negative: bool = False) -> dict:
    """Operational lead time (approval date to gate date, calendar days) for one vendor's deliveries.

    A delivery is one Receipt; it belongs to the month of its gate_date. Default population is
    same_day + valid. Exclusions are counted and returned, never silent.
    """
    gate_months = validate_months(gate_months)
    cands = [v for v in g.nodes("Vendor") if v["props"]["name"].lower() == vendor_name.lower()]
    if len(cands) != 1:
        return {"found": False, "vendor_name": vendor_name, "candidates": [c["key"] for c in cands]}
    vendor = cands[0]
    months = set(gate_months)
    receipts = {}
    for po in g.inn(vendor["id"], "FROM_VENDOR"):
        for line in g.out(po["id"], "HAS_LINE"):
            for rc in g.inn(line["id"], "AGAINST_LINE"):
                receipts[rc["id"]] = rc
    used, counts = [], {"receipts_total": len(receipts), "no_gate_date_all_months": 0, "gated_in_window": 0,
                        "negative": 0, "po_not_approved": 0, "same_day": 0, "valid": 0, "other": 0}
    sources = []
    no_gate_grn_in_window = []
    for rc in receipts.values():
        p = rc["props"]
        st = p["lead_time_status"]
        if st == "no_gate_date":
            counts["no_gate_date_all_months"] += 1
            if p.get("grn_date") and p["grn_date"][:7] in months:
                no_gate_grn_in_window.append(rc["key"])
            continue
        if p["gate_month"] not in months:
            continue
        counts["gated_in_window"] += 1
        if st == "negative_gate_before_approval":
            counts["negative"] += 1
            if include_negative:
                used.append(p["lead_time_days"])
                sources.append(_src(rc))
        elif st == "po_not_approved":
            counts["po_not_approved"] += 1
        elif st in ("same_day", "valid"):
            counts[st] += 1
            used.append(p["lead_time_days"])
            sources.append(_src(rc))
        else:
            counts["other"] += 1
    return {
        "found": True, "vendor_id": vendor["key"], "vendor_name": vendor["props"]["name"],
        "gate_months": sorted(months), "include_negative": include_negative,
        "n_used": len(used), "median_days": percentile(used, 0.5), "p90_days": percentile(used, 0.9),
        "spread_p90_minus_median": (None if not used else percentile(used, 0.9) - percentile(used, 0.5)),
        "min_days": min(used) if used else None, "max_days": max(used) if used else None,
        "excluded": {"negative": 0 if include_negative else counts["negative"],
                     "po_not_approved": counts["po_not_approved"],
                     "no_gate_date_any_month": counts["no_gate_date_all_months"]},
        "no_gate_approximation": {
            "count": len(no_gate_grn_in_window), "receipt_ids": sorted(no_gate_grn_in_window),
            "label": "APPROXIMATION ONLY: receipts with no gate_date whose grn_date falls in the window. "
                     "Not a confirmed gate-entry measurement; not counted in n_used, median or P90; grn_date is "
                     "never substituted for gate_date.",
        },
        "display": {  # rounded for presentation only; the unrounded values above are what is calculated
            "median_days": _r(percentile(used, 0.5)), "p90_days": _r(percentile(used, 0.9)),
            "spread_p90_minus_median": _r(None if not used else percentile(used, 0.9) - percentile(used, 0.5)),
        },
        "counts": counts, "method": P90_METHOD,
        "definition": "date(gate_date) - date(PO approved_at), calendar days; grn_date never used",
        "receipt_sources": sources,
    }
