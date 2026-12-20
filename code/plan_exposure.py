"""Affected sales exposure of a plan version (ontology section 8.6, method Q12_EXPOSURE_v2).

Standard library only. Read-only over a Graph. Nothing here knows an expected answer: every figure is computed from
the graph at call time. The reference date T is the latest inventory snapshot date.

Method in one paragraph. For every (sales order, raw material) pair that a line of the plan version needs:
stock held for that order is consumed first by reserved final lines (build date on or after T), then by the plan
version's lines in build-date order; what stock cannot cover is the line's shortfall; open PO lines tagged to the same
order and part (approved before draft, then earliest expected date) are allocated to the shortfalls in order.
A line is affected when any of its parts has a shortfall; its value is planned_qty x unit_price. The exposure of a part
or a PO line is the sum of the values of the DISTINCT affected lines it touches. Exposure is non-additive.
"""
from __future__ import annotations

import json
from collections import defaultdict
from decimal import Decimal
from typing import Any

from kg_store import Graph

METHOD_ID = "Q12_EXPOSURE_v2"
TIMING_WORST_FIRST = ["DRAFT_NOT_APPROVED", "LATE_SUPPLIER_ETA", "LATE_BY_PROMISE", "UNKNOWN_SUPPLIER_ETA_ONLY",
                      "UNKNOWN_NO_DATE", "UNKNOWN_OVERDUE_PROMISE", "ON_TIME_BY_PROMISE"]


def latest_snapshot_date(g: Graph) -> str | None:
    r = g.con.execute("SELECT MAX(json_extract(props,'$.snapshot_date')) FROM nodes WHERE class='InventorySnapshot'").fetchone()
    return r[0] if r else None


def resolve_plan_version(g: Graph, text: Any) -> tuple[dict | None, list[str]]:
    versions = g.nodes("PlanVersion")
    names = [v["key"] for v in versions]
    t = str(text or "").strip().lower()
    if not t:
        return None, names
    exact = [v for v in versions if v["key"].lower() == t]
    if exact:
        return exact[0], names
    months = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
              "november", "december"]
    toks = [("-%02d" % (months.index(w) + 1)) if w in months else w for w in t.replace("_", " ").split() if w]
    hit = [v for v in versions if all(w in v["key"].lower() for w in toks)]
    if len(hit) == 1:
        return hit[0], names
    return None, names


def _stock_by_pair(g: Graph, t: str) -> dict[tuple[str, str], int]:
    rows = g.con.execute(
        "SELECT e.dst, n.props FROM edges e JOIN nodes n ON n.id=e.src WHERE e.rel='FOR_PRODUCT' "
        "AND n.class='InventorySnapshot' AND json_extract(n.props,'$.snapshot_date')=?", (t,)).fetchall()
    out: dict[tuple[str, str], int] = defaultdict(int)
    for dst, props in rows:
        p = json.loads(props)
        if p.get("is_free_stock"):
            continue  # free stock is not tagged to an order and is not counted (ontology R2)
        out[(p["alias_key"].split("::")[-1], dst.split(":", 1)[1])] += p["qty_usable"]
    return out


def _bom(g: Graph) -> dict[str, list[tuple[str, int, str | None]]]:
    bom: dict[str, list] = defaultdict(list)
    for bl in g.nodes("BomLine"):
        fg, rm = bl["key"].split("::")
        bom[fg].append((rm, bl["props"]["qty_per_fg"], bl["props"].get("bom_status")))
    return bom


def _open_po_lines(g: Graph) -> dict[tuple[str, str], list[dict]]:
    so_of_po = {src.split(":", 1)[1]: dst.split(":", 1)[1] for src, dst in g.con.execute(
        "SELECT src, dst FROM edges WHERE rel='FOR_ORDER' AND src LIKE 'PurchaseOrder:%'")}
    pos = {po["key"]: po for po in g.nodes("PurchaseOrder")}
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for ln in g.nodes("PurchaseOrderLine"):
        p = ln["props"]
        if p["outstanding_qty"] <= 0:
            continue
        po = pos.get(p["po_id"])
        so = so_of_po.get(p["po_id"])
        if po is None or so is None:
            continue
        out[(so, p["rm_code"])].append({"line": ln, "po": po})
    return out


def _supplier_eta(g: Graph, line_id: str, cache: dict) -> dict | None:
    """Latest supplier-stated ETA statement that is ABOUT this PO line (not merely its PO)."""
    if line_id in cache:
        return cache[line_id]
    best = None
    for e in g.edges_in(line_id, "ABOUT"):
        st = g.node(e["src"])
        p = st["props"] if st else {}
        if str(p.get("date_role") or "").startswith("eta") and p.get("date_from"):
            if best is None or (p.get("sent_at") or "") > (best["sent_at"] or ""):
                best = {"statement_id": st["key"], "sent_at": p.get("sent_at"), "date": p["date_from"],
                        "date_role": p["date_role"], "date_precision": p.get("date_precision"),
                        "source": [{"file": s.get("file"), "lines": f"{s.get('line_start')}-{s.get('line_end')}",
                                    "message_date": s.get("message_date")} for s in st["sources"][:1]]}
    cache[line_id] = best
    return best


def timing_status(po: dict, line: dict, eta: dict | None, build_date: str, t: str) -> str:
    if not po["props"].get("approved_at"):
        return "DRAFT_NOT_APPROVED"
    if eta:
        if eta["date_precision"] == "exact_day" and eta["date"] > build_date:
            return "LATE_SUPPLIER_ETA"
        return "UNKNOWN_SUPPLIER_ETA_ONLY"
    pd = line["props"].get("promised_date")
    if not pd:
        return "UNKNOWN_NO_DATE"
    if pd < t:
        return "UNKNOWN_OVERDUE_PROMISE"
    if pd <= build_date:
        return "ON_TIME_BY_PROMISE"
    return "LATE_BY_PROMISE"


def compute(g: Graph, plan_version_key: str) -> dict:
    t = latest_snapshot_date(g)
    if t is None:
        return {"error": "no inventory snapshot in the graph"}
    bom, stock, open_po = _bom(g), _stock_by_pair(g, t), _open_po_lines(g)
    eta_cache: dict = {}
    all_lines = g.nodes("ProductionPlanLine")
    target = [l for l in all_lines if l["props"]["plan_version"] == plan_version_key]
    target_status = {l["props"]["plan_status"] for l in target}
    reserved = [l for l in all_lines if l["props"]["plan_status"] == "final" and l["props"]["plan_version"] != plan_version_key
                and l["props"]["build_date"] >= t and not l["dq_flags"]]
    # line value (sales price x planned qty); lines without a matched order line cannot be valued
    value, unmatched = {}, []
    for l in target:
        m = g.out(l["id"], "MATCHES_SO_LINE")
        if not m:
            unmatched.append(l["key"])
            continue
        value[l["key"]] = Decimal(str(m[0]["props"]["unit_price"])) * l["props"]["planned_qty"]
    bom_pending = {l["key"]: any(s == "pending" for _, _, s in bom.get(l["props"]["fg_code"], [])) for l in target}

    pairs: dict[tuple[str, str], dict] = defaultdict(lambda: {"target": [], "reserved": []})
    for kind, lines in (("target", target), ("reserved", reserved)):
        for l in lines:
            if kind == "target" and l["key"] not in value:
                continue
            for rm, qpf, _ in bom.get(l["props"]["fg_code"], []):
                pairs[(l["props"]["so_id"], rm)][kind].append((l, l["props"]["planned_qty"] * qpf))

    records = []  # (draft line, part) shortfall records
    for (so, rm), d in pairs.items():
        if not d["target"]:
            continue
        order = [("reserved", l, n) for l, n in sorted(d["reserved"], key=lambda x: (x[0]["props"]["build_date"], x[0]["key"]))]
        order += [("target", l, n) for l, n in sorted(d["target"], key=lambda x: (x[0]["props"]["build_date"], x[0]["key"]))]
        left = stock.get((so, rm), 0)
        short = []
        for kind, l, need in order:
            take = min(left, need)
            left -= take
            short.append([kind, l, need, take, need - take, []])  # kind, line, need, stock_used, shortfall, allocations
        cands = []
        for c in open_po.get((so, rm), []):
            eta = _supplier_eta(g, c["line"]["id"], eta_cache)
            pd = c["line"]["props"].get("promised_date")
            expected = eta["date"] if eta else (pd if pd and pd >= t else None)
            cands.append((0 if c["po"]["props"].get("approved_at") else 1, expected or "9999-99-99",
                          c["line"]["key"], c, eta, {"left": c["line"]["props"]["outstanding_qty"]}))
        cands.sort(key=lambda x: x[:3])
        for row in short:
            for _, _, _, c, eta, box in cands:
                if row[4] <= 0:
                    break
                q = min(box["left"], row[4])
                if q <= 0:
                    continue
                box["left"] -= q
                row[4] -= q
                row[5].append({"c": c, "qty": q, "eta": eta,
                               "status": timing_status(c["po"], c["line"], eta, row[1]["props"]["build_date"], t)})
            # row[4] is now the uncovered quantity; recompute the original shortfall for the record
        for kind, l, need, used, rest, allocs in short:
            if kind != "target":
                continue
            shortfall = need - used
            if shortfall > 0:
                records.append({"line": l, "rm": rm, "so": so, "need": need, "stock_used": used, "shortfall": shortfall,
                                "uncovered": rest, "allocs": allocs})

    affected_lines = {r["line"]["key"] for r in records}
    # exposure per part and per PO line: sum of the values of DISTINCT lines touched
    part_lines, part_lines_po, po_lines_touched = defaultdict(set), defaultdict(set), defaultdict(set)
    po_status_counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    po_alloc_qty: dict[str, int] = defaultdict(int)
    po_meta: dict[str, dict] = {}
    for r in records:
        k = r["line"]["key"]
        part_lines[r["rm"]].add(k)
        for a in r["allocs"]:
            lid = a["c"]["line"]["key"]
            part_lines_po[r["rm"]].add(k)
            po_lines_touched[lid].add(k)
            po_status_counts[lid][a["status"]] += 1
            po_alloc_qty[lid] += a["qty"]
            po_meta[lid] = a
    uncovered_by_line = defaultdict(set)
    for r in records:
        if r["uncovered"] > 0:
            uncovered_by_line[r["line"]["key"]].add(r["rm"])

    def exp(keys, skip_pending=False):
        return sum((value[k] for k in keys if not (skip_pending and bom_pending.get(k))), Decimal(0))

    return {
        "t": t, "plan_version": plan_version_key, "plan_status": sorted(target_status),
        "n_plan_lines": len(target), "unmatched_plan_lines": unmatched,
        "n_reserved_final_lines": len(reserved), "records": records, "affected_lines": affected_lines,
        "value": value, "bom_pending": bom_pending, "part_lines": part_lines, "part_lines_po": part_lines_po,
        "po_lines_touched": po_lines_touched, "po_status_counts": po_status_counts, "po_alloc_qty": po_alloc_qty,
        "po_meta": po_meta, "uncovered_by_line": uncovered_by_line, "exp": exp,
        "n_pairs_short": len({(r["so"], r["rm"]) for r in records}),
    }
