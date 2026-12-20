"""The ten tools the answering model may call (Phase 4). Standard library only, Python 3.11+.

Rules kept here:
  * Every tool reads through the filtered Graph methods (nodes, out, inn, edges_in, edges_out), so statements
    flagged UNTRUSTED_INSTRUCTION never appear. The only exact reads (`g.con`) touch InventorySnapshot rows,
    which can never be untrusted.
  * Every tool returns small JSON-ready dicts. Every fact carries `sources`/`source`.
  * When the data does not hold what was asked, a tool returns {"no_data": true, "missing": [...]}; it never guesses.
  * Nothing here contains an expected answer. Names, ids and numbers come from the graph at call time.
"""
from __future__ import annotations

import json
import re
from typing import Any, Callable

from kg_store import Graph, is_untrusted as is_untrusted_node
import plan_exposure
from kg_queries import (pos_approved_in_month_with_nothing_received, validate_month, validate_months,
                        vendor_lead_time_stats)

MAX_STATEMENTS = 12
TEXT_CUT = 300

# Which knowledge concepts speak about supplier lead-time variability (a topic list, not an answer).
SPREAD_TOPIC_CONCEPTS = ["LeadTimeSpread", "SupplierVariability", "Rec_SafetyStock",
                         "Rec_SupplierCollaboration", "Risk_SingleSource"]


# --------------------------------------------------------------------------- helpers
ANSWER_RULE = ("The data does not contain this. Begin the answer with \"I don't know:\", say what is missing, then give the closest "
               "facts you do have, labelled as such. Do not guess, and do not say it does not exist in the factory.")


def no_data(tool: str, missing: list[str], **extra: Any) -> dict:
    return {"no_data": True, "tool": tool, "missing": missing, "answer_rule": ANSWER_RULE, **extra}


def _cut(text: str | None, n: int = TEXT_CUT) -> str | None:
    if text is None or len(text) <= n:
        return text
    return text[: n - 1].rstrip() + "…"


def src_row(node_or_sources) -> list[dict]:
    """Compact table sources: file, row, pk."""
    srcs = node_or_sources["sources"] if isinstance(node_or_sources, dict) and "sources" in node_or_sources \
        else node_or_sources
    out = []
    for s in srcs:
        if s.get("source_type") == "message":
            out.append(_msg_src(s))
        elif s.get("file"):
            out.append({k: s[k] for k in ("file", "row", "pk") if s.get(k) is not None})
    return out


def _msg_src(s: dict) -> dict:
    ls, le = s.get("line_start"), s.get("line_end")
    lines = None if ls is None else (str(ls) if ls == le else f"{ls}-{le}")
    return {"file": s.get("file"), "lines": lines, "message_date": s.get("message_date"),
            "message_time": s.get("message_time")}


def norm_id(value: Any, prefix: str) -> str | None:
    """'po-12', '12' or 'PO-12' -> 'PO-12'. Anything else -> None."""
    if value is None:
        return None
    m = re.fullmatch(rf"\s*(?:{prefix}[-_ ]?)?(\d+)\s*", str(value), re.I)
    return f"{prefix}-{m.group(1)}" if m else None


def _person(g: Graph, nodes: list[dict]) -> dict | None:
    if not nodes:
        return None
    p = nodes[0]
    return {"person_id": p["key"], "name": p["props"]["name"], "department": p["props"].get("department"),
            "role": p["props"].get("role"), "sources": src_row(p)}


def _vendor(g: Graph, nodes: list[dict]) -> dict | None:
    if not nodes:
        return None
    v = nodes[0]
    return {"vendor_id": v["key"], "name": v["props"]["name"], "country": v["props"].get("country"),
            "lane": v["props"].get("lane"), "sources": src_row(v)}


def vendor_facts(v: dict) -> dict:
    """Name, country and lane of a Vendor node: the three things to show wherever a supplier is named."""
    return {"vendor_id": v["key"], "name": v["props"]["name"], "country": v["props"].get("country"),
            "lane": v["props"].get("lane"), "sources": src_row(v)}


def statement_view(st: dict, links: list[dict] | None = None, compact: bool = False) -> dict:
    p = st["props"]
    v = {
        "statement_id": st["key"], "sent_at": p.get("sent_at"), "sender": p.get("sender_label"),
        "channel": p.get("channel"), "text": _cut(p.get("text")), "speech_acts": p.get("speech_acts"),
        "fact_class": st["fact_class"], "certainty": p.get("certainty"),
        "source": src_row(st)[:1],
    }
    if compact:
        for k in ("channel", "certainty"):
            v.pop(k, None)
        if p.get("date_from"):
            v["stated_date"] = {"from": p["date_from"], "to": p.get("date_to"), "role": p.get("date_role"),
                                "event": p.get("date_event")}
        if links:
            v["linked_by"] = [{"about": l["about"], "confidence": l["confidence"]} for l in links[:1]]
        return v
    if p.get("dates"):
        v["dates"] = [{k: d.get(k) for k in ("date_from", "date_to", "role", "event", "kind", "text", "resolution")
                       if d.get(k) is not None} for d in p["dates"][:3]] \
            if isinstance(p["dates"][0], dict) else p["dates"][:3]
    if p.get("date_event") or p.get("date_role"):
        v["date_role"], v["date_event"] = p.get("date_role"), p.get("date_event")
    if p.get("promise_outcome"):
        v["promise_outcome"] = p["promise_outcome"]
    if links:
        v["linked_by"] = [{"about": l["about"], "basis": l["basis"], "confidence": l["confidence"]} for l in links[:2]]
    return v


def _statements_about(g: Graph, targets: list[str]) -> dict[str, tuple[dict, list[dict]]]:
    found: dict[str, tuple[dict, list[dict]]] = {}
    for t in targets:
        for e in g.edges_in(t, "ABOUT"):
            st = g.node(e["src"])
            if st is None:
                continue
            link = {"about": t.split(":", 1)[1], "basis": e["props"].get("link_basis"),
                    "confidence": e["props"].get("link_confidence")}
            found.setdefault(st["id"], (st, []))[1].append(link)
    return found


def _conflict_view(g: Graph, e: dict) -> dict:
    p = e["props"]
    st = g.node(e["src"])
    stmt_src = src_row(st)[:1] if st else []
    return {
        "conflict_kind": p.get("conflict_kind"), "field": p.get("field"),
        "rules": [f.get("rule") for f in p.get("fields", [])] or None, "status": p.get("status"),
        "message_says": p.get("message_side"), "table_says": p.get("csv_side"),
        "timezone_dependent": p.get("timezone_dependent"),
        "sources": stmt_src + src_row(p.get("csv_side_sources", [])),
        "about": e["dst"].split(":", 1)[1],
    }


def _conflicts_for(g: Graph, node_ids: list[str], statement_ids: list[str] = ()) -> list[dict]:
    seen, out = set(), []
    for nid in node_ids:
        for e in g.edges_in(nid, "CONFLICTS_WITH"):
            k = (e["src"], e["dst"])
            if k not in seen:
                seen.add(k)
                out.append(_conflict_view(g, e))
    for sid in statement_ids:
        for e in g.edges_out(sid, "CONFLICTS_WITH"):
            k = (e["src"], e["dst"])
            if k not in seen:
                seen.add(k)
                out.append(_conflict_view(g, e))
    # a hard conflict (the message and the table state different facts) before a tension (a promise that looks stale)
    out.sort(key=lambda c: 0 if c["conflict_kind"] == "CONFLICT" else 1)
    return out


def _stmt_list(found: dict, limit: int = MAX_STATEMENTS, compact: bool = False,
               newest_first: bool = False) -> tuple[list[dict], int]:
    items = sorted(found.values(), key=lambda t: (t[0]["props"].get("sent_at") or "", t[0]["key"]), reverse=newest_first)
    return [statement_view(st, links, compact) for st, links in items[:limit]], len(items)


def received_status(qty: int, received: int) -> str:
    """A plain sentence about receipt, from the table values only."""
    if received <= 0:
        return f"NOT RECEIVED: 0 of {qty} received"
    if received < qty:
        return f"PARTLY RECEIVED: {received} of {qty} received, {qty - received} outstanding"
    return f"FULLY RECEIVED: {received} of {qty}"


def _receipt_view(g: Graph, rc: dict) -> dict:
    p = rc["props"]
    qcs = g.inn(rc["id"], "INSPECTS")
    q = qcs[0]["props"] if qcs else None
    return {
        "receipt_id": rc["key"], "gate_date": p.get("gate_date"), "grn_date": p.get("grn_date"), "qty": p.get("qty"),
        "quality": None if q is None else {"checked_at": q.get("checked_at"), "qty_passed": q.get("qty_passed"),
                                           "qty_rejected": q.get("qty_rejected")},
        "sources": src_row(rc) + (src_row(qcs[0]) if qcs else []),
    }


def _product_name(g: Graph, code: str) -> str | None:
    p = g.find("Product", code)
    return p["props"]["name"] if p else None


# --------------------------------------------------------------------------- tool 1
def get_po_status(g: Graph, po_id: str) -> dict:
    pid = norm_id(po_id, "PO")
    po = g.find("PurchaseOrder", pid) if pid else None
    if po is None:
        return no_data("get_po_status", [f"purchase order {po_id!r} is not in purchase_orders.csv"])
    p = po["props"]
    lines, receipts, nodes_for_links = [], [], [po["id"]]
    for ln in g.out(po["id"], "HAS_LINE"):
        nodes_for_links.append(ln["id"])
        lp = ln["props"]
        rcs = g.inn(ln["id"], "AGAINST_LINE")
        for rc in rcs:
            nodes_for_links.append(rc["id"])
            receipts.append(_receipt_view(g, rc))
        lines.append({"po_line_id": ln["key"], "rm_code": lp["rm_code"], "part": _product_name(g, lp["rm_code"]),
                      "qty": lp["qty"], "qty_received": lp["qty_received"], "outstanding_qty": lp["outstanding_qty"],
                      "received_status": received_status(lp["qty"], lp["qty_received"]),
                      "promised_date": lp["promised_date"], "n_receipts": len(rcs), "sources": src_row(ln)})
    found = _statements_about(g, nodes_for_links)
    stmts, total = _stmt_list(found)
    tot_q, tot_r = sum(x["qty"] for x in lines), sum(x["qty_received"] for x in lines)
    buyer_n, vend_n = g.out(po["id"], "BUYER"), g.out(po["id"], "FROM_VENDOR")
    vd = vend_n[0]["props"] if vend_n else {}
    res = {
        "summary": (f"{po['key']}: status {p['status']}, "
                    + (f"approved {p['approved_at']}" if p["approved_at"] else "NOT approved (approved_at empty)")
                    + f"; buyer {buyer_n[0]['props']['name'] if buyer_n else 'unknown'}; supplier "
                    + (f"{vd.get('name')} ({vd.get('country')}, {vd.get('lane')})" if vend_n else "unknown")
                    + f"; {received_status(tot_q, tot_r)}."),
        "po_id": po["key"], "status": p["status"], "created_at": p["created_at"], "approved_at": p["approved_at"],
        "is_approved": p["is_approved"],
        "received_summary": received_status(tot_q, tot_r) + " (purchase_order_lines.csv); " + (
            "no receipt row exists in receipts.csv" if not receipts else f"{len(receipts)} receipt row(s) in receipts.csv"),
        "buyer": _person(g, g.out(po["id"], "BUYER")), "supplier": _vendor(g, g.out(po["id"], "FROM_VENDOR")),
        "for_order": [s["key"] for s in g.out(po["id"], "FOR_ORDER")],
        "lines": lines, "receipts": receipts[:20], "n_receipts": len(receipts),
        "statements": stmts, "n_statements": total,
        "conflicts": _conflicts_for(g, nodes_for_links), "data_quality_flags": po["dq_flags"],
        "sources": src_row(po),
    }
    if not p["is_approved"]:
        res["note"] = "approved_at is empty in purchase_orders.csv: no approval is recorded for this PO"
    if not receipts:
        res["receipts_note"] = "no receipt row exists for this PO in receipts.csv (not in the data; not proof of non-delivery)"
    return res


# --------------------------------------------------------------------------- tool 2
def _bom_parts(g: Graph, fg_code: str) -> list[dict]:
    parts = []
    prod = g.find("Product", fg_code)
    if prod is None:
        return parts
    for bl in g.inn(prod["id"], "BOM_OF"):
        for rm in g.out(bl["id"], "COMPONENT"):
            others = sorted({f["key"] for b2 in g.inn(rm["id"], "COMPONENT") for f in g.out(b2["id"], "BOM_OF")} - {fg_code})
            parts.append({"rm_code": rm["key"], "part": rm["props"]["name"], "qty_per_fg": bl["props"]["qty_per_fg"],
                          "bom_status": bl["props"].get("bom_status"), "bom_version": bl["props"].get("bom_version"),
                          "also_used_by_finished_goods": [f"{c} {_product_name(g, c)}" for c in others],
                          "sources": src_row(bl)})
    return sorted(parts, key=lambda x: x["rm_code"])


def _plan_lines(g: Graph, so_node: dict) -> list[dict]:
    out = []
    for pl in g.inn(so_node["id"], "FOR_ORDER"):
        if pl["class"] == "ProductionPlanLine":
            q = pl["props"]
            out.append({"plan_line_id": pl["key"], "plan_version": q["plan_version"], "plan_status": q["plan_status"],
                        "fg_code": q["fg_code"], "build_date": q["build_date"], "planned_qty": q["planned_qty"],
                        "sources": src_row(pl)})
    return sorted(out, key=lambda x: (x["build_date"], x["plan_version"], x["fg_code"]))


def where_used(g: Graph, part: str, so_node: dict | None = None) -> dict:
    """Every finished good whose BOM contains a part, with the part's PO lines (tagged to the order, if one is given)."""
    prod, cands = _resolve_item(g, part)
    if prod is None:
        return no_data("get_order_details", [f"no single part matches {part!r} in products.csv"], candidates=cands or None)
    fgs = sorted({f["key"]: f for b in g.inn(prod["id"], "COMPONENT") for f in g.out(b["id"], "BOM_OF")}.values(), key=lambda f: f["key"])
    po_lines = []
    if so_node is not None:
        for po in g.inn(so_node["id"], "FOR_ORDER"):
            if po["class"] != "PurchaseOrder":
                continue
            v = g.out(po["id"], "FROM_VENDOR")
            for ln in g.out(po["id"], "HAS_LINE"):
                if ln["props"]["rm_code"] == prod["key"]:
                    po_lines.append(f"{ln['key']} | {po['props']['status']}, {'approved' if po['props']['is_approved'] else 'NOT approved'} | "
                                    f"{received_status(ln['props']['qty'], ln['props']['qty_received'])} | "
                                    f"{v[0]['props']['name'] if v else None} ({v[0]['props'].get('country')}, {v[0]['props'].get('lane')}) | "
                                    f"promised {ln['props']['promised_date']}")
    return {"summary": f"{prod['key']} {prod['props']['name']} is in the BOM of {len(fgs)} finished good(s): "
                       + ", ".join(f"{f['key']} {f['props']['name']}" for f in fgs)
                       + (f". PO line(s) for it tagged to {so_node['key']}: {len(po_lines)}." if so_node is not None else "."),
            "part": {"code": prod["key"], "name": prod["props"]["name"]},
            "finished_goods_using_it": [{"fg_code": f["key"], "name": f["props"]["name"]} for f in fgs],
            "po_lines_for_this_part_tagged_to_the_order": po_lines if so_node is not None else None,
            "sources": src_row(prod) + [{"file": "bom.csv", "row": r["row"], "pk": r["pk"]} for b in g.inn(prod["id"], "COMPONENT")
                                         for r in src_row(b)[:1]][:30]}


def get_order_details(g: Graph, so_id: str, part: str | None = None) -> dict:
    sid = norm_id(so_id, "SO")
    so = g.find("SalesOrder", sid) if sid else None
    if so is None:
        return no_data("get_order_details", [f"sales order {so_id!r} is not in sales_orders.csv"])
    if (part or "").strip():
        return where_used(g, part, so)
    p = so["props"]
    cust = g.out(so["id"], "PLACED_BY")
    lines, fgs = [], []
    for ln in g.out(so["id"], "HAS_LINE"):
        lp = ln["props"]
        prods = g.out(ln["id"], "FOR_PRODUCT")
        code = prods[0]["key"] if prods else None
        fgs.append(code)
        lines.append({"so_line_id": ln["key"], "fg_code": code, "product": prods[0]["props"]["name"] if prods else None,
                      "qty": lp["qty"], "planned_qty_final": lp.get("planned_qty_final"),
                      "planned_qty_draft": lp.get("planned_qty_draft"),
                      "built_qty_excl_repeats": lp.get("built_qty_excl_repeats"), "sources": src_row(ln)})
    plan = _plan_lines(g, so)
    tagged = []                                   # purchase orders whose so_id is this order: who supplies which part, and is it in
    for po in sorted(g.inn(so["id"], "FOR_ORDER"), key=lambda x: x["key"]):
        if po["class"] != "PurchaseOrder":
            continue
        v = g.out(po["id"], "FROM_VENDOR")
        for ln in g.out(po["id"], "HAS_LINE"):
            tagged.append({"po_id": po["key"], "po_line_id": ln["key"], "rm_code": ln["props"]["rm_code"],
                           "part": _product_name(g, ln["props"]["rm_code"]), "po_status": po["props"]["status"],
                           "is_approved": po["props"]["is_approved"],
                           "received_status": received_status(ln["props"]["qty"], ln["props"]["qty_received"]),
                           "vendor": v[0]["props"]["name"] if v else None,
                           "vendor_country_lane": f"{v[0]['props'].get('country')}, {v[0]['props'].get('lane')}" if v else None})
    tagged_txt = [f"{t['po_line_id']} {t['rm_code']} {t['part']} | {t['po_status']}, "
                  f"{'approved' if t['is_approved'] else 'NOT approved'} | {t['received_status']} | {t['vendor']} ({t['vendor_country_lane']})"
                  for t in tagged]
    bom_txt = []
    for c in dict.fromkeys(fgs):
        if not c:
            continue
        parts = _bom_parts(g, c)
        bom_txt.append({"fg_code": c, "n_parts": len(parts), "parts": [
            f"{x['rm_code']} {x['part']} x{x['qty_per_fg']} per piece (bom {x['bom_status']})"
            + (f"; also used by {len(x['also_used_by_finished_goods'])} other finished good(s)" if x["also_used_by_finished_goods"] else "")
            for x in parts],
            "sources": [{"file": "bom.csv", "row": r["row"]} for x in parts for r in x["sources"][:1]]})
    plan_txt = [f"{x['plan_line_id']} {x['build_date']} {x['fg_code']} {x['planned_qty']} ({x['plan_version']})" for x in plan[:30]]
    plan_src = [{"file": "production_plan.csv", "row": x["sources"][0]["row"]} for x in plan[:30] if x["sources"]]
    return {
        "summary": (f"{so['key']}: {p['status']}, due {p['due_date']}, finished goods "
                    + ", ".join(f"{c} x{l['qty']}" for c, l in zip(fgs, lines)) + f"; {len(tagged)} PO line(s) tagged to this order. This shows the order's structure only: for stock, arrivals, "
                                                                f"delays and what messages say about them call why_blocked."),
        "so_id": so["key"], "status": p["status"], "due_date": p["due_date"], "created_at": p["created_at"],
        "customer": None if not cust else {"customer_id": cust[0]["key"], "name": cust[0]["props"]["name"],
                                           "sources": src_row(cust[0])},
        "lines": lines, "plan_lines": plan_txt, "n_plan_lines": len(plan), "plan_line_sources": plan_src,
        "purchase_order_lines_tagged_to_this_order": tagged_txt[:40], "n_po_lines_tagged": len(tagged),
        "bom": bom_txt,
        "data_quality_flags": so["dq_flags"], "sources": src_row(so),
    }


# --------------------------------------------------------------------------- tool 3
def _latest_snapshot_date(g: Graph) -> str | None:
    r = g.con.execute("SELECT MAX(json_extract(props,'$.snapshot_date')) FROM nodes "
                      "WHERE class='InventorySnapshot'").fetchone()
    return r[0] if r else None


def _stock(g: Graph, rm_code: str, so_key: str, snap_date: str | None) -> dict:
    if snap_date is None:
        return {"snapshot_date": None, "note": "no inventory snapshot in the data"}
    rows = g.con.execute(
        "SELECT n.props, n.sources FROM edges e JOIN nodes n ON n.id=e.src WHERE e.dst=? AND e.rel='FOR_PRODUCT' "
        "AND n.class='InventorySnapshot' AND json_extract(n.props,'$.snapshot_date')=?",
        (f"Product:{rm_code}", snap_date)).fetchall()
    import json as _j
    held = free = other = 0
    srcs = []
    for pr, sr in rows:
        pr = _j.loads(pr)
        sk = pr["alias_key"].split("::")[-1]
        if pr["is_free_stock"]:
            free += pr["qty_usable"]
        elif sk == so_key:
            held += pr["qty_usable"]
        else:
            other += pr["qty_usable"]
            continue
        srcs += src_row(_j.loads(sr))
    return {"snapshot_date": snap_date, "held_for_this_order": held, "free_stock": free,
            "held_for_other_orders_not_counted": other, "free_stock_is_separate": True, "sources": srcs[:1]}


def _po_line_view(g: Graph, ln: dict, po: dict) -> dict:
    lp, pp = ln["props"], po["props"]
    v = _vendor(g, g.out(po["id"], "FROM_VENDOR"))
    b = g.out(po["id"], "BUYER")
    return {"po_id": po["key"], "po_line_id": ln["key"], "po_status": pp["status"], "created_at": pp["created_at"],
            "approved_at": pp["approved_at"], "received_status": received_status(lp["qty"], lp["qty_received"]),
            "vendor": None if not v else {k: v[k] for k in ("vendor_id", "name", "country", "lane")},
            "buyer": None if not b else b[0]["props"]["name"], "qty": lp["qty"], "qty_received": lp["qty_received"],
            "outstanding_qty": lp["outstanding_qty"], "promised_date": lp["promised_date"],
            "sources": src_row(po) + src_row(ln)}


def _why_blocked_full(g: Graph, so_id: str, date: str | None = None) -> dict:
    sid = norm_id(so_id, "SO")
    so = g.find("SalesOrder", sid) if sid else None
    if so is None:
        return no_data("why_blocked", [f"sales order {so_id!r} is not in sales_orders.csv"])
    if date is not None and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(date)):
        return no_data("why_blocked", [f"date {date!r} is not YYYY-MM-DD"])
    could_not = []
    plan_all = _plan_lines(g, so)
    plan = [x for x in plan_all if date is None or x["build_date"] == date]
    if not plan_all:
        could_not.append("no production plan line exists for this sales order")
    elif not plan:
        could_not.append(f"no plan line with build_date {date}; build dates in the plan: "
                         f"{sorted({x['build_date'] for x in plan_all})}")
    so_pos = {po["key"]: po for po in g.inn(so["id"], "FOR_ORDER") if po["class"] == "PurchaseOrder"}
    snap = _latest_snapshot_date(g)
    fgs = []
    for ln in g.out(so["id"], "HAS_LINE"):
        fg = g.out(ln["id"], "FOR_PRODUCT")
        if fg:
            fgs.append((fg[0]["key"], fg[0]["props"]["name"], ln))
    fg_codes = {c for c, _, _ in fgs}
    plan = [x for x in plan if x["fg_code"] in fg_codes] or plan
    parts_out, skipped = [], []
    stmt_pool: dict[str, dict] = {}
    conf_pool: dict[str, dict] = {}
    for fg_code, fg_name, ln in fgs:
        sel = [x for x in plan if x["fg_code"] == fg_code]
        if plan and not sel:
            skipped.append(fg_code)
            continue
        parts = _bom_parts(g, fg_code)
        if not parts:
            could_not.append(f"no BOM lines for {fg_code}")
        for part in parts:
            need: dict[str, int] = {}
            for x in sel:
                need[x["plan_status"]] = need.get(x["plan_status"], 0) + x["planned_qty"] * part["qty_per_fg"]
            tagged = []
            for ln_po in g.inn(f"Product:{part['rm_code']}", "FOR_PRODUCT"):
                if ln_po["class"] != "PurchaseOrderLine":
                    continue
                po = so_pos.get(ln_po["props"]["po_id"])
                if po is not None:
                    tagged.append((ln_po, po))
            tagged.sort(key=lambda t: t[1]["props"]["created_at"], reverse=True)
            open_lines = [(l, p) for l, p in tagged if l["props"]["outstanding_qty"] > 0]
            stock = _stock(g, part["rm_code"], so["key"], snap)
            po_nodes = [p["id"] for _, p in tagged] + [l["id"] for l, _ in tagged]
            found = _statements_about(g, po_nodes + [f"Product:{part['rm_code']}"])
            # statements about a PO that is still open come first (they say what is late and when it will arrive)
            open_nodes = [p["id"] for _, p in open_lines] + [l["id"] for l, _ in open_lines]
            found_open = _statements_about(g, open_nodes) if open_nodes else {}
            stmts, n_st = _stmt_list(found_open, 3, compact=True, newest_first=True)
            if len(stmts) < 3:
                rest = {k: v for k, v in found.items() if k not in found_open}
                more, _ = _stmt_list(rest, 3 - len(stmts), compact=True, newest_first=True)
                stmts += more
            n_st = len(found)
            conflicts = _conflicts_for(g, po_nodes + [f"Product:{part['rm_code']}"])[:4]
            for st in stmts:
                stmt_pool.setdefault(st["statement_id"], st)
            conf_ids = []
            for c in conflicts:
                cid = f"{c['about']}|{c['field']}|{(c['message_says'] or '')[:60]}"
                conf_pool.setdefault(cid, c)
                conf_ids.append(cid)
            signals = []
            on_hand = stock.get("held_for_this_order", 0)
            if need:
                signals.append(f"needs {need} (qty_per_fg {part['qty_per_fg']} x planned qty by plan status); "
                               f"stock held for this order on {snap}: {on_hand}")
            if not tagged:
                signals.append("no PO line tagged to this order for this part (stock and POs are tagged per order; "
                               "supply from free stock or another order's PO is neither confirmed nor excluded)")
            for l, p in open_lines[:4]:
                rs = received_status(l["props"]["qty"], l["props"]["qty_received"])
                if not p["props"]["is_approved"]:
                    signals.append(f"{p['key']} is {p['props']['status']} and NOT approved (approved_at empty); {rs}; "
                                   f"outstanding {l['props']['outstanding_qty']}")
                else:
                    signals.append(f"{p['key']} approved {p['props']['approved_at']}; {rs}; outstanding "
                                   f"{l['props']['outstanding_qty']} of {l['props']['qty']}, promised {l['props']['promised_date']}")
            if tagged and not open_lines:
                signals.append("all tagged PO lines are fully received per the table")
            if conflicts:
                signals.append(f"{len(conflicts)} message-versus-table conflict(s); both sides are shown")
            parts_out.append({
                "fg_code": fg_code, "rm_code": part["rm_code"], "part": part["part"],
                "qty_per_fg": part["qty_per_fg"], "bom_status": part["bom_status"], "required_by_plan_status": need,
                "stock": stock,
                "tagged_po_lines": [_po_line_view(g, l, p) for l, p in tagged[:3]], "n_tagged_po_lines": len(tagged),
                "statement_ids": [x["statement_id"] for x in stmts], "n_statements": n_st, "conflict_ids": conf_ids,
                "signals": signals,
                "sources": part["sources"][:1],
            })
    def covered(p):
        need = max(p["required_by_plan_status"].values(), default=0)
        return p["stock"].get("held_for_this_order", 0) >= need

    def has_open(p):
        return any(l["outstanding_qty"] > 0 for l in p["tagged_po_lines"])

    def rank(p):
        unappr = any(l["outstanding_qty"] > 0 and not l["approved_at"] for l in p["tagged_po_lines"])
        return (0 if unappr else 1 if has_open(p) else 2, p["rm_code"])

    detail = sorted([p for p in parts_out if has_open(p) or not covered(p)], key=rank)
    ok_parts = [f"{p['rm_code']} ({p['part']}): needs {p['required_by_plan_status']}, held for this order "
                f"{p['stock'].get('held_for_this_order')}" for p in parts_out if p not in detail]
    used_st = {i for p in detail for i in p["statement_ids"]}
    used_cf = {i for p in detail for i in p["conflict_ids"]}
    conf_list = {k: v for k, v in conf_pool.items() if k in used_cf}
    if not so_pos:
        could_not.append("no purchase order is tagged to this sales order (purchase_orders.so_id)")
    if skipped:
        could_not.append(f"finished goods with no plan line{' on ' + date if date else ''}, not walked: {skipped}")
    could_not.append("the data has no supplier capacity, no vendor lead-time field and no stored safety stock")
    res = {
        "so_id": so["key"], "due_date": so["props"]["due_date"], "date_asked": date,
        "finished_goods": [{"fg_code": c, "name": n, "so_line_id": l["key"], "qty": l["props"]["qty"]} for c, n, l in fgs],
        "plan_lines": plan[:20], "stock_snapshot_date": snap,
        "parts_needing_attention": detail[:8], "n_parts_total": len(parts_out),
        "parts_covered_by_held_stock": ok_parts,
        "statements": [v for k, v in stmt_pool.items() if k in used_st], "conflicts": conf_list,
        "could_not_find": could_not, "sources": src_row(so),
    }
    res = {"key_facts": _why_key_facts(detail[:8], conf_list, snap), **res}
    res["reading_note"] = ("parts_needing_attention: an open PO line or held stock below the plan need. 'covered' compares "
                           "stock held for THIS order only (stock is tagged per order). Statements and conflicts are "
                           "listed once under statements/conflicts and referenced by id.")
    if len(detail) > 8:
        res["parts_note"] = "only the 8 first parts needing attention (unapproved PO first) are shown"
    return res


WHY_BLOCKED_DEFAULT_LIMIT = 8000


def _why_key_facts(parts: list[dict], conflicts: dict, snap: str | None, cut: int = 230) -> list[str]:
    """Plain sentences, one per part and per message-versus-table conflict, placed first in the result so a short or
    cut read still sees the facts that decide the answer."""
    out = []
    for p in parts:
        held = p.get("held_for_this_order", (p.get("stock") or {}).get("held_for_this_order"))
        sig = [x for x in p["signals"] if not x.startswith("needs ")][:2]
        out.append(f"{p['rm_code']} {p['part']} (for {p['fg_code']}): stock held for this order on {snap}: {held}. "
                   + " ".join(x + "." for x in sig if "conflict(s)" not in x))
        for cid in p["conflict_ids"][:2]:
            c = conflicts.get(cid)
            if c:
                kind = "CONFLICT" if c.get("conflict_kind", c.get("kind")) == "CONFLICT" else "tension"
                out.append(f"MESSAGE vs TABLE ({kind}, {c['field']}): message says {_cut(c['message_says'], cut)}; "
                           f"table says {_cut(c['table_says'], cut)}")
    return out


def _truthy(v) -> bool:
    return v is True or str(v).strip().lower() in ("true", "1", "yes", "y")


def _compact_why(full: dict) -> dict:
    """Default view of why_blocked: collapsed, under WHY_BLOCKED_DEFAULT_LIMIT characters. Facts are not changed,
    only fewer of them are listed and long texts are cut; detail=true returns everything."""
    for n_parts, n_stmts, n_conf, cut in ((6, 6, 5, 140), (5, 5, 4, 110), (4, 4, 3, 90), (3, 3, 2, 70), (2, 2, 1, 60)):
        parts = []
        for p in full["parts_needing_attention"][:n_parts]:
            pos = []
            for l in p["tagged_po_lines"][:2]:
                state = "approved " + l["approved_at"] if l["approved_at"] else "NOT approved"
                vd = l["vendor"] or {}
                pos.append(f"{l['po_id']} ({l['po_status']}, {state}) line {l['po_line_id']}: {l['received_status']}; "
                           f"outstanding {l['outstanding_qty']} of {l['qty']}, promised {l['promised_date']}; vendor "
                           f"{vd.get('name')} ({vd.get('country')}, {vd.get('lane')}); buyer {l['buyer']}")
            parts.append({"fg_code": p["fg_code"], "rm_code": p["rm_code"], "part": p["part"],
                          "needs": p["required_by_plan_status"], "held_for_this_order": p["stock"].get("held_for_this_order"),
                          "po_lines": pos, "signals": [x for x in p["signals"] if not x.startswith("needs ")][:3],
                          "statement_ids": p["statement_ids"][:3], "conflict_ids": p["conflict_ids"][:3],
                          "sources": p["tagged_po_lines"][0]["sources"][:2] if p["tagged_po_lines"] else p["sources"]})
        # take each part's first statement before any part's second one, so a cap never leaves a late part with none
        order_s = [i for rank in range(3) for p in parts for i in p["statement_ids"][rank:rank + 1]]
        order_s = list(dict.fromkeys(order_s))[:n_stmts]
        by_id = {x["statement_id"]: x for x in full["statements"]}
        stmts = [{"statement_id": i, "sent_at": by_id[i]["sent_at"], "sender": by_id[i]["sender"],
                  "text": _cut(by_id[i]["text"], cut), "source": by_id[i]["source"]} for i in order_s if i in by_id]
        keep_s = {x["statement_id"] for x in stmts}
        for p in parts:
            p["statement_ids"] = [i for i in p["statement_ids"] if i in keep_s]
        want_c = list(dict.fromkeys(k for rank in range(3) for p in parts for k in p["conflict_ids"][rank:rank + 1]))[:n_conf]
        conf = {k: {"kind": full["conflicts"][k]["conflict_kind"], "field": full["conflicts"][k]["field"],
                    "message_says": _cut(full["conflicts"][k]["message_says"], cut),
                    "table_says": _cut(full["conflicts"][k]["table_says"], cut), "sources": full["conflicts"][k]["sources"][:2]}
                for k in want_c if k in full["conflicts"]}
        for p in parts:
            p["conflict_ids"] = [i for i in p["conflict_ids"] if i in conf]
        res = {
            "key_facts": _why_key_facts(parts, conf, full["stock_snapshot_date"]),
            "so_id": full["so_id"], "due_date": full["due_date"], "date_asked": full["date_asked"],
            "finished_goods": [f"{f['fg_code']} {f['name']} x{f['qty']}" for f in full["finished_goods"]],
            "plan_lines": [f"{x['build_date']} {x['fg_code']} {x['planned_qty']} ({x['plan_version']})" for x in full["plan_lines"][:6]],
            "stock_snapshot_date": full["stock_snapshot_date"], "n_parts_total": full["n_parts_total"],
            "parts_needing_attention": parts,
            "n_parts_needing_attention": len(full["parts_needing_attention"]),
            "parts_covered_by_held_stock": [x.split(" (")[0] for x in full["parts_covered_by_held_stock"]],
            "statements": stmts, "conflicts": conf, "could_not_find": full["could_not_find"],
            "sources": full["sources"],
            "note": "Collapsed view. Call why_blocked with detail=true for every field. 'covered' compares stock held "
                    "for THIS order only; stock and POs are tagged per order.",
        }
        if len(json.dumps(res, ensure_ascii=False)) <= WHY_BLOCKED_DEFAULT_LIMIT:
            return res
    return res


def why_blocked(g: Graph, so_id: str, date: str | None = None, detail: Any = False) -> dict:
    full = _why_blocked_full(g, so_id, date)
    if full.get("no_data") or _truthy(detail):
        return full
    return _compact_why(full)


# --------------------------------------------------------------------------- tool 7: count_pos
MAX_LISTED_POS = 100
_MONTH_NAMES = {n: i + 1 for i, n in enumerate(["january", "february", "march", "april", "may", "june", "july", "august",
                                                 "september", "october", "november", "december"])}


def _months_with_data(g: Graph, field: str) -> list[str]:
    return sorted({(po["props"].get(field) or "")[:7] for po in g.nodes("PurchaseOrder") if (po["props"].get(field) or "")[:7]})


def resolve_month(g: Graph, text: Any, field: str) -> tuple[str | None, str | None]:
    """'2026-11', 'November 2026', 'Nov', '11' -> 'YYYY-MM'. With no year, the year is the one the data has for that month
    (the latest if several). Returns (month, None) or (None, reason)."""
    t = str(text or "").strip().lower()
    have = _months_with_data(g, field)
    m = re.fullmatch(r"(\d{4})[-/](\d{1,2})", t)
    if m:
        return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}", None
    mon = yr = None
    m = re.fullmatch(r"([a-z]{3,9})\.?,?\s*(\d{4})?", t)
    if m:
        name = next((n for n in _MONTH_NAMES if n == m.group(1) or (len(m.group(1)) >= 3 and n.startswith(m.group(1))) ), None)
        mon, yr = (_MONTH_NAMES[name] if name else None), m.group(2)
    elif re.fullmatch(r"\d{1,2}", t) and 1 <= int(t) <= 12:
        mon = int(t)
    if mon is None:
        return None, f"month must be like 2026-11 or a month name like November, got {text!r}"
    if yr:
        return f"{int(yr):04d}-{mon:02d}", None
    years = sorted({x[:4] for x in have if x[5:7] == f"{mon:02d}"})
    if not years:
        return None, f"no purchase order has a {field} in any {t.title()}; months with data: {have[0] if have else '-'} to {have[-1] if have else '-'}"
    return f"{years[-1]}-{mon:02d}", None


def count_pos(g: Graph, approved_month: str | None = None, received: Any = None, date_field: str = "approved",
              month: str | None = None) -> dict:
    """Count and list POs whose approval month (date_field='approved') or creation month (date_field='created') is `month`,
    optionally by whether anything has been received (de-duplicated PO lines). `approved_month` is the older name of `month`."""
    df = str(date_field or "approved").strip().lower()
    if df not in ("approved", "created"):
        return no_data("count_pos", [f"date_field must be 'approved' or 'created', got {date_field!r}"])
    field = "approved_at" if df == "approved" else "created_at"
    mth, why = resolve_month(g, month or approved_month, field)
    if why:
        return no_data("count_pos", [f"bad month: {why}"])
    r = "" if received is None else str(received).strip().lower()
    if r == "":
        r = "false" if df == "approved" else "any"     # the long-standing default: approved POs with nothing received
    if r in ("false", "0", "no", "none", "nothing", "n", "not_received", "zero"):
        mode = "nothing_received"
    elif r in ("true", "1", "yes", "y", "some", "received"):
        mode = "something_received"
    elif r in ("any", "all", "either", "both", "ignore"):
        mode = "any"
    else:
        return no_data("count_pos", [f"received must be false (nothing received), true (something received) or any, got {received!r}"])
    in_month = [po for po in g.nodes("PurchaseOrder") if (po["props"].get(field) or "").startswith(mth)]
    if not in_month:
        have = _months_with_data(g, field)
        return no_data("count_pos", [f"no purchase order has {field} in {mth}; {field} months with data run from "
                                     f"{have[0] if have else '-'} to {have[-1] if have else '-'} (the year may be wrong)"],
                       months_with_data=have)
    if df == "approved" and mode == "nothing_received":
        base = pos_approved_in_month_with_nothing_received(g, mth)      # the original Q4 logic, unchanged
        wanted = set(base["po_ids"])
        definition = base["definition"]
    else:
        wanted = set()
        for po in in_month:
            got = sum(l["props"]["qty_received"] for l in g.out(po["id"], "HAS_LINE"))
            if mode == "any" or (mode == "nothing_received") == (got == 0):
                wanted.add(po["key"])
        definition = (f"{field} in month; " + {"nothing_received": "sum of qty_received over de-duplicated PO lines is 0",
                                               "something_received": "sum of qty_received over de-duplicated PO lines is above 0",
                                               "any": "no filter on receipts"}[mode])
    chosen = sorted((po for po in in_month if po["key"] in wanted), key=lambda po: po["key"])
    by_status: dict[str, int] = {}
    for po in chosen:
        by_status[po["props"]["status"]] = by_status.get(po["props"]["status"], 0) + 1
    ids = [po["key"] for po in chosen]
    shown = chosen[:MAX_LISTED_POS]
    what = {"nothing_received": "with nothing received", "something_received": "with something received", "any": "(any receipt state)"}[mode]
    res = {"summary": f"{len(ids)} POs {df} in {mth} {what}, out of {len(in_month)} POs {df} in {mth}; "
                      f"by status: {', '.join(f'{v} {k}' for k, v in sorted(by_status.items()))}.",
           "date_field": df, "month": mth, "received": mode, "count": len(ids),
           "count_by_status": by_status, "count_not_approved": sum(1 for po in chosen if not po["props"]["approved_at"]),
           "total_pos_with_this_date_in_month": len(in_month),
           "po_ids": [po["key"] for po in shown], "definition": definition,
           "sources": [{"file": "purchase_orders.csv", "field": field,
                        "rows_by_po": {po["key"]: po["sources"][0]["row"] for po in shown}},
                       {"file": "purchase_order_lines.csv", "field": "qty_received",
                        "note": "summed per PO over de-duplicated lines"}]}
    if len(ids) > MAX_LISTED_POS:
        res["list_truncated"] = f"count is exact; only the first {MAX_LISTED_POS} ids are listed"
    if df == "approved":
        res["approved_month"] = mth
        res["approved_in_month_total"] = len(in_month)
    return res


# --------------------------------------------------------------------------- tool 10: get_stock
def _resolve_item(g: Graph, item: str) -> tuple[dict | None, list[str]]:
    q = (item or "").strip().lower()
    if not q:
        return None, []
    prods = g.nodes("Product")
    for key in (lambda p: p["key"].lower() == q, lambda p: p["props"]["name"].lower() == q, lambda p: q in p["props"]["name"].lower()):
        hit = [p for p in prods if key(p)]
        if len(hit) == 1:
            return hit[0], []
        if len(hit) > 1:
            return None, [f"{p['key']} {p['props']['name']}" for p in hit][:10]
    return None, []


def get_stock(g: Graph, item: str, date: str | None = None, so_id: str | None = None) -> dict:
    """Stock of one raw material or finished good from inventory_snapshots.csv: on the latest snapshot, or on a stated snapshot date."""
    prod, cands = _resolve_item(g, item)
    if prod is None:
        return no_data("get_stock", [f"no single product matches {item!r} in products.csv"], candidates=cands or None)
    rows = g.con.execute(
        "SELECT n.props, n.sources FROM edges e JOIN nodes n ON n.id=e.src WHERE e.dst=? AND e.rel='FOR_PRODUCT' "
        "AND n.class='InventorySnapshot'", (prod["id"],)).fetchall()
    snaps_all = sorted({r[0] for r in g.con.execute("SELECT DISTINCT json_extract(props,'$.snapshot_date') FROM nodes WHERE class='InventorySnapshot'")})
    import json as _j
    by_date: dict[str, list] = {}
    for pr, sr in rows:
        pr = _j.loads(pr)
        by_date.setdefault(pr["snapshot_date"], []).append((pr, _j.loads(sr)))
    if not snaps_all:
        return no_data("get_stock", ["the data holds no inventory snapshot"])
    want = (date or "").strip() or snaps_all[-1]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", want):
        return no_data("get_stock", [f"date must be YYYY-MM-DD, got {date!r}"])
    if want not in snaps_all:
        earlier = [d for d in snaps_all if d < want]
        return no_data("get_stock", [f"there is no inventory snapshot dated {want}"], snapshot_dates_in_the_data=snaps_all,
                       latest_snapshot=snaps_all[-1],
                       closest_earlier_snapshot=earlier[-1] if earlier else None,
                       hint="snapshots are only on the listed dates; stock on any other date is not in the data; "
                            "you may report the closest earlier snapshot as such, never as the asked date")
    got = by_date.get(want, [])
    free = sum(pr["qty_usable"] for pr, _ in got if pr["is_free_stock"])
    held: dict[str, int] = {}
    for pr, _ in got:
        if not pr["is_free_stock"]:
            k = pr["alias_key"].split("::")[-1]
            held[k] = held.get(k, 0) + pr["qty_usable"]
    total = free + sum(held.values())
    sid = norm_id(so_id, "SO") if so_id else None
    # the table can lag the floor: show what messages and conflicts say about this part's PO lines that are still open
    open_nodes, open_lines = [], []
    for ln in g.inn(prod["id"], "FOR_PRODUCT"):
        if ln["class"] != "PurchaseOrderLine" or ln["props"]["outstanding_qty"] <= 0:
            continue
        po = next(iter(g.inn(ln["id"], "HAS_LINE")), None)
        if po is None or (sid and sid not in [x["key"] for x in g.out(po["id"], "FOR_ORDER")]):
            continue
        open_lines.append(f"{ln['key']}: {received_status(ln['props']['qty'], ln['props']['qty_received'])}, promised {ln['props']['promised_date']}")
        open_nodes += [po["id"], ln["id"]]
    found = _statements_about(g, open_nodes)
    msgs, _n = _stmt_list(found, 3, compact=True, newest_first=True)
    confl = _conflicts_for(g, open_nodes)[:3]
    for_order = (f" Held for {sid}: {held.get(sid, 0)}." if sid else "")
    hard = [c for c in confl if c["conflict_kind"] == "CONFLICT"]
    conflict_txt = ("".join(f" MESSAGES DISAGREE WITH THE TABLES ({c['field']}): message says {_cut(c['message_says'], 190)}; table says "
                            f"{_cut(c['table_says'], 110)}." for c in hard[:2]))
    res = {"summary": (f"{prod['key']} {prod['props']['name']} on the {want} inventory snapshot: {total} usable in total "
                       f"({free} free stock, {sum(held.values())} held for {len(held)} order(s)).{for_order} Latest snapshot in the data is {snaps_all[-1]}.{conflict_txt}"
                       if got else f"{prod['key']} {prod['props']['name']}: the {want} inventory snapshot has no row for it "
                                   f"(no stock recorded). Latest snapshot in the data is {snaps_all[-1]}."),
           "item": {"code": prod["key"], "name": prod["props"]["name"]}, "snapshot_date": want, "total_usable": total,
           "free_stock": free, "held_for_this_order": held.get(sid, 0) if sid else None,
           "held_for_orders": dict(sorted(held.items())), "snapshot_dates_in_the_data": snaps_all,
           "open_po_lines_for_this_part": open_lines[:8], "n_open_po_lines_for_this_part": len(open_lines),
           "messages_about_those_open_pos_newest_first": [{"sent_at": m["sent_at"], "sender": m["sender"], "text": _cut(m["text"], 200),
                                                           "source": m["source"]} for m in msgs],
           "message_vs_table_conflicts_on_those_open_pos": [{"kind": c["conflict_kind"], "field": c["field"], "about": c["about"],
                                                             "message_says": _cut(c["message_says"], 200), "table_says": _cut(c["table_says"], 160),
                                                             "sources": c["sources"][:2]} for c in confl],
           "note": "stock is tagged per sales order (inventory_snapshots.so_id); free stock is separate and not counted for an order. "
                   "The table says nothing about goods that arrived but are not yet booked: for 'can this order be built' use why_blocked",
           "sources": [r for _, sr in got[:3] for r in src_row(sr)][:3] or src_row(prod)}
    return res


# --------------------------------------------------------------------------- tool 8: plan_value_blockers
def _money(x) -> float | int:
    f = round(float(x), 2)
    return int(f) if f == int(f) else f


def plan_value_blockers(g: Graph, plan_version: str) -> dict:
    pv, known = plan_exposure.resolve_plan_version(g, plan_version)
    if pv is None:
        return no_data("plan_value_blockers", [f"plan version {plan_version!r} is not a single known plan version"],
                       known_plan_versions=known)
    r = plan_exposure.compute(g, pv["key"])
    if "error" in r:
        return no_data("plan_value_blockers", [r["error"]])
    if not r["n_plan_lines"]:
        return no_data("plan_value_blockers", [f"plan version {pv['key']} has no plan lines"])
    exp, value, bomp = r["exp"], r["value"], r["bom_pending"]
    ranked = sorted(((exp(v), k) for k, v in r["po_lines_touched"].items()), key=lambda x: (-x[0], x[1]))
    parts_rank = sorted(((exp(v), k) for k, v in r["part_lines_po"].items()), key=lambda x: (-x[0], x[1]))
    uncovered_parts = sorted(((exp(v), k) for k, v in r["part_lines"].items() if k not in r["part_lines_po"]),
                             key=lambda x: (-x[0], x[1]))

    def item(rank: int, e, lid: str, full: bool) -> dict:
        a = r["po_meta"][lid]
        ln, po = a["c"]["line"], a["c"]["po"]
        lines = sorted(r["po_lines_touched"][lid])
        buyer = g.out(po["id"], "BUYER")
        pp = ln["props"]
        other = sum(1 for k in lines if any(rm != pp["rm_code"] for rm in r["uncovered_by_line"].get(k, ())))
        vn = g.out(po["id"], "FROM_VENDOR")
        it = {"rank": rank, "part": {"rm_code": pp["rm_code"], "name": _product_name(g, pp["rm_code"])},
              "vendor": None if not vn else {k: vendor_facts(vn[0])[k] for k in ("name", "country", "lane")},
              "po_id": po["key"], "po_line_id": ln["key"], "po_status": po["props"]["status"],
              "approved_at": po["props"]["approved_at"], "promised_date": pp["promised_date"],
              "qty": pp["qty"], "qty_received": pp["qty_received"], "outstanding_qty": pp["outstanding_qty"],
              "allocated_to_plan_lines": r["po_alloc_qty"][lid],
              "owner": (buyer[0]["props"]["name"] + (" (PO not approved; the data does not say who approves it)"
                                                     if not po["props"]["approved_at"] else "")) if buyer else
              "not established by the data",
              "exposure_inr": _money(e), "n_plan_lines": len(lines),
              "exposure_inr_excluding_pending_bom": _money(exp(lines, skip_pending=True)),
              "timing_breakdown": dict(r["po_status_counts"][lid]),
              "lines_also_affected_by_another_shortfall": other}
        if full:
            why = [f"{a['status']}: " + {
                "DRAFT_NOT_APPROVED": "the PO has no approved_at, so no arrival date is inferred",
                "UNKNOWN_OVERDUE_PROMISE": "promised_date is before the reference date and quantity is still outstanding",
                "LATE_SUPPLIER_ETA": "the supplier's own exact ETA is after the build date",
                "UNKNOWN_SUPPLIER_ETA_ONLY": "a supplier ETA exists but does not show arrival at the factory",
                "LATE_BY_PROMISE": "promised after the build date",
                "ON_TIME_BY_PROMISE": "promised before the build, unconfirmed (a promise is not availability)",
                "UNKNOWN_NO_DATE": "no promised date"}[a["status"]],
                   f"{pp['qty_received']} of {pp['qty']} received per purchase_order_lines.csv"]
            it["why"] = why
            it["sample_plan_lines"] = [{"plan_line_id": k, "value_inr": _money(value[k])} for k in lines[:3]]
            found = _statements_about(g, [po["id"], ln["id"]])
            st, n = _stmt_list(found, 3, compact=True)
            it["statements"], it["n_statements"] = st, n
            it["conflicts"] = _conflicts_for(g, [po["id"], ln["id"]])[:3]
            it["sources"] = src_row(po) + src_row(ln)
        return it

    if not ranked:
        return no_data("plan_value_blockers", [f"no plan line of {pv['key']} has a PO line allocated to a shortfall"],
                       affected_lines=len(r["affected_lines"]))
    top_e = ranked[0][0]
    tied = [x for x in ranked if x[0] == top_e]
    headline = [item(1, e, lid, True) for e, lid in tied]
    nxt, rank, prev = [], len(tied) + 1, None
    for e, lid in ranked[len(tied):len(tied) + 4]:
        nxt.append(item(rank, e, lid, False))
        rank += 1
    top_part = parts_rank[0] if parts_rank else None
    plan_stmts, n_plan = _stmt_list(_statements_about(g, [pv["id"]]), 5)
    res = {
        "plan_version": pv["key"], "plan_status": r["plan_status"], "reference_date": r["t"],
        "n_plan_lines": r["n_plan_lines"], "n_lines_affected": len(r["affected_lines"]),
        "total_value_of_distinct_affected_lines_inr": _money(exp(r["affected_lines"])),
        "n_shortfall_records": len(r["records"]), "n_short_pairs": r["n_pairs_short"],
        "n_lines_with_a_po_allocation": len({k for v in r["po_lines_touched"].values() for k in v}),
        "headline_ranked_first": headline, "tied_at_rank_1": len(tied) > 1,
        "next_ranked_po_lines": nxt,
        "part_with_highest_part_exposure_among_po_linked_parts": None if top_part is None else {
            "rm_code": top_part[1], "name": _product_name(g, top_part[1]), "exposure_inr": _money(top_part[0]),
            "n_plan_lines": len(r["part_lines_po"][top_part[1]]),
            "same_part_as_headline": any(h["part"]["rm_code"] == top_part[1] for h in headline)},
        "uncovered_parts_no_owner": {"n_parts": len(uncovered_parts), "top": [
            {"rm_code": k, "name": _product_name(g, k), "exposure_inr": _money(e), "owner": "not established by the data"}
            for e, k in uncovered_parts[:3]]},
        "plan_statements": plan_stmts, "n_plan_statements": n_plan,
        "required_wording": "ranked by affected sales exposure; values overlap and must not be added; this is not lost revenue",
        "limitations": [
            "an allocated PO line only means the line is open on paper; a promise or ETA is not material availability",
            "stock and POs are tagged per order; supply from free stock or another order's PO is neither confirmed nor excluded",
            "the latest stock snapshot is assumed net of builds to the day before; no source states this",
        ],
        "method": f"{plan_exposure.METHOD_ID} (ontology section 8.6)",
        "sources": src_row(pv),
    }
    if "draft" in r["plan_status"]:
        res["draft_note"] = "this plan version is a draft; see plan_statements for what a meeting said about it"
    if r["unmatched_plan_lines"]:
        res["lines_not_valued_no_sales_order_line"] = r["unmatched_plan_lines"][:10]
    if not plan_stmts:
        res["could_not_find"] = ["no message statement is linked to this plan version"]
    return res


# --------------------------------------------------------------------------- tool 4
def _match_targets(g: Graph, q: str) -> tuple[list[str], list[str], list[dict]]:
    """Resolve a query to graph node ids. Returns (target ids, labels of what was recognised, entity facts)."""
    targets, labels, entities = [], [], []
    ql = q.strip().lower()
    for m in re.finditer(r"\bPO[-_ ]?(\d{3,5})\b", q, re.I):
        po = g.find("PurchaseOrder", f"PO-{m.group(1)}")
        if po:
            labels.append(f"PurchaseOrder {po['key']}")
            targets.append(po["id"])
            entities.append({"type": "PurchaseOrder", "id": po["key"], "status": po["props"]["status"],
                             "approved_at": po["props"]["approved_at"], "sources": src_row(po)})
            for ln in g.out(po["id"], "HAS_LINE"):
                targets.append(ln["id"])
                targets += [rc["id"] for rc in g.inn(ln["id"], "AGAINST_LINE")]
    for m in re.finditer(r"\bGRN[-_ ]?(\d{3,6})\b", q, re.I):
        rc = g.find("Receipt", f"GRN-{m.group(1)}")
        if rc:
            labels.append(f"Receipt {rc['key']}")
            targets.append(rc["id"])
    for v in g.nodes("Vendor"):
        words = v["props"]["name"].lower().split()
        distinctive = " ".join(words[:2]) if len(words) >= 3 else None      # the first two words of a long name
        if v["props"]["name"].lower() in ql or (len(ql) >= 4 and ql in v["props"]["name"].lower()) or (distinctive and distinctive in ql):
            labels.append(f"Vendor {v['props']['name']} ({v['props'].get('country')}, {v['props'].get('lane')})")
            entities.append({"type": "Vendor", **vendor_facts(v)})
            targets.append(v["id"])
            for po in g.inn(v["id"], "FROM_VENDOR"):
                targets.append(po["id"])
                targets += [ln["id"] for ln in g.out(po["id"], "HAS_LINE")]
    for pr in g.nodes("Product"):
        name = pr["props"]["name"].lower()
        if pr["key"].lower() in ql or name in ql or (len(ql) >= 5 and ql in name):
            labels.append(f"Product {pr['key']} ({pr['props']['name']})")
            entities.append({"type": "Product", "id": pr["key"], "name": pr["props"]["name"], "kind": pr["props"].get("type"),
                             "sources": src_row(pr)})
            targets.append(pr["id"])
    for pe in g.nodes("Person"):
        if pe["props"]["name"].lower() in ql:
            labels.append(f"Person {pe['props']['name']}")
            entities.append({"type": "Person", "id": pe["key"], "name": pe["props"]["name"], "role": pe["props"].get("role"),
                             "department": pe["props"].get("department"), "sources": src_row(pe)})
            targets.append(pe["id"])
    return list(dict.fromkeys(targets)), labels, entities


def search_messages(g: Graph, entity_or_keyword: str) -> dict:
    q = (entity_or_keyword or "").strip()
    if len(q) < 2:
        return no_data("search_messages", ["a PO id, vendor, part, person or keyword is needed"])
    targets, labels, entities = _match_targets(g, q)
    found = _statements_about(g, targets)
    kw = q.lower()
    # keyword match inside statement text (also catches words the links do not cover)
    if not labels or len(labels) == 0:
        for st in g.nodes("Statement"):
            if kw in (st["props"].get("text") or "").lower():
                found.setdefault(st["id"], (st, [{"about": None, "basis": "keyword_in_text", "confidence": None}]))
    if not found and entities:
        # the thing exists in the tables but no message mentions it: say both, instead of "no data"
        return {"query": q, "recognised": labels, "recognised_entities": entities[:6], "statements": [], "n_statements": 0,
                "conflicts": [], "n_conflicts": 0,
                "note": "found in the tables; no trusted message statement mentions it (absence of a message is a fact about "
                        "the files read, not about the world)"}
    if not found:
        return no_data("search_messages", [f"no trusted message statement mentions or is linked to {q!r}"],
                       recognised=labels,
                       note="absence of a message is a fact about the files read, not about the world")
    stmts, total = _stmt_list(found)
    conflicts = _conflicts_for(g, targets, [s_id for s_id in found])
    return {"query": q, "recognised": labels, "recognised_entities": entities[:6], "statements": stmts, "n_statements": total,
            "conflicts": conflicts[:10], "n_conflicts": len(conflicts),
            "note": "links marked inferred are the graph's reading, not stated in the message"}


# --------------------------------------------------------------------------- tool 6 helper first
_WALDEN = "Introduction to Supply Chain and Operations Management"


def cite_locator(loc: dict | None, doc_id: str | None = None) -> str:
    loc = loc or {}
    if "printed_page" in loc:
        pf, pt = loc.get("printed_page_from", loc["printed_page"]), loc.get("printed_page_to")
        pages = f"p.{pf}" if not pt or pt == pf else f"pp.{pf}-{pt}"
        return f"Walden {loc.get('edition', '')}, {loc.get('chapter', '')}, {pages}".replace(" ,", ",")
    if loc.get("file", "").endswith(".html"):
        return f"assignment {loc['file']}, lines {loc.get('line_start')}-{loc.get('line_end')}"
    if "file" in loc:
        return (f"Odoo 18 docs {loc['file']}, section '{loc.get('section')}', "
                f"lines {loc.get('line_start')}-{loc.get('line_end')}")
    if "chapter" in loc and "line_start" in loc:
        return f"Taylor 1911, {loc['chapter']}, lines {loc['line_start']}-{loc['line_end']}"
    return doc_id or "unknown locator"


def _concept_view(g: Graph, c: dict, max_passages: int = 3) -> dict:
    p = c["props"]
    passages, measured, related = [], [], []
    for e in g.edges_out(c["id"], "DEFINED_IN"):
        for ps in e["props"].get("passages", []):
            passages.append({"cite": cite_locator(ps.get("locator"), e["dst"]), "quote": _cut(ps.get("quote"), 300),
                             "variant": ps.get("definition_variant"), "evidence": ps.get("evidence_label")})
    for e in g.edges_out(c["id"], "MEASURED_BY"):
        measured.append({"file": e["dst"].split("tables/")[-1], "fields": e["props"].get("columns"),
                         "fit": e["props"].get("fit"), "how": e["props"].get("derivation")})
    for e in g.edges_out(c["id"], "RELATED_CONCEPT"):
        related.append({"concept": e["dst"].split(":", 1)[1], "relation": e["props"].get("relation_type"),
                        "cite": cite_locator(e["props"].get("locator"), e["props"].get("doc_id"))})
    return {"concept": c["key"], "label": p.get("label"), "kind": p.get("kind"), "fact_class": c["fact_class"],
            "support": p.get("support"), "summary": p.get("summary"), "method": p.get("method"),
            "not_covered": p.get("not_covered_note"), "definitions": passages[:max_passages],
            "n_definitions": len(passages), "measured_by_table_fields": measured, "related": related[:6]}


def _squash(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def explain_concept(g: Graph, term: str) -> dict:
    t = (term or "").strip()
    if len(t) < 2:
        return no_data("explain_concept", ["a term is needed"])
    ts = _squash(t)
    tokens = [w for w in re.findall(r"[a-z0-9]+", t.lower()) if len(w) > 2]
    scored = []
    for c in g.nodes("KnowledgeConcept"):
        label = c["props"].get("label") or ""
        ids, ls = _squash(c["key"]), _squash(label)
        hay = f"{label} {c['props'].get('summary') or ''}".lower()
        if ts == ids or ts == ls:
            s = 100
        elif ts and (ts in ids or ts in ls):
            s = 60 - abs(len(ls) - len(ts)) / 10
        elif tokens and all(w in hay for w in tokens):
            s = 20
        else:
            continue
        scored.append((s, c))
    scored.sort(key=lambda x: (-x[0], x[1]["key"]))
    if not scored:
        return no_data("explain_concept", [f"no knowledge concept matches {t!r}",
                                           "the books and Odoo pages ingested define 43 concepts only"],
                       note="a concept missing here may exist in a book page not catalogued; this is not proof the books are silent")
    return {"term": t, "matches": [_concept_view(g, c) for _, c in scored[:3]],
            "note": "THEORY is how a source defines a term; it is not a fact about this factory"}


# --------------------------------------------------------------------------- tool 5
def _parse_period(period: Any) -> list[str]:
    if isinstance(period, (list, tuple)):
        return validate_months(list(period))
    s = str(period).strip()
    m = re.fullmatch(r"(\d{4})-(\d{2})\s*(?:\.\.|to|-|–|—|,)\s*(\d{4})-(\d{2})", s, re.I)
    if m:
        y, mo, y2, mo2 = map(int, m.groups())
        out = []
        while (y, mo) <= (y2, mo2):
            out.append(f"{y:04d}-{mo:02d}")
            mo += 1
            if mo == 13:
                y, mo = y + 1, 1
        return validate_months(out)
    return validate_months([x for x in re.split(r"[\s,;]+", s) if x])


def supplier_lead_time_stats(g: Graph, period: Any, min_deliveries: int = 1, vendor_name: str | None = None) -> dict:
    try:
        months = _parse_period(period)
        min_n = int(min_deliveries)
    except (ValueError, TypeError) as ex:
        return no_data("supplier_lead_time_stats", [f"bad input: {ex}"])
    if vendor_name:
        r = vendor_lead_time_stats(g, vendor_name, months)
        if not r.get("found"):
            return no_data("supplier_lead_time_stats", [f"vendor {vendor_name!r} is not a single vendor in vendors.csv"],
                           candidates=r.get("candidates"))
        concepts, missing = _spread_knowledge(g)
        res = {"summary": _lt_sentence(r, months)} | _vendor_row(g, r, with_ids=True) | {"months": months, "method": r["method"], "definition": r["definition"],
                                                   "knowledge_that_applies": concepts,
                                                   "knowledge_note": "book advice is THEORY: it says what is generally done, "
                                                                     "not what this factory must do"}
        if missing:
            res["knowledge_missing"] = missing
        return res
    rows = []
    for v in g.nodes("Vendor"):
        r = vendor_lead_time_stats(g, v["props"]["name"], months)
        if r.get("found") and r["n_used"] >= min_n:
            rows.append(r)
    if not rows:
        return no_data("supplier_lead_time_stats", [f"no vendor has at least {min_n} usable deliveries gated in {months}"])
    rows.sort(key=lambda r: (-(r["spread_p90_minus_median"] or 0), r["vendor_name"]))
    top = [_vendor_row(g, r, with_ids=False) for r in rows[:10]]
    concepts, missing = _spread_knowledge(g)
    res = {"summary": f"{len(rows)} vendors have at least {min_n} usable deliveries in {', '.join(months)}. Widest P90-minus-median "
                      "spread first: " + " | ".join(_lt_sentence(r, months, short=True) for r in rows[:3]),
           "months": months, "min_deliveries": min_n, "n_vendors_qualifying": len(rows), "ranked_by": "P90 minus median, widest first",
           "vendors": top, "method": rows[0]["method"],
           "definition": rows[0]["definition"] + "; deliveries counted = receipts used after exclusions (n_used)",
           "knowledge_that_applies": concepts,
           "knowledge_note": "book advice is THEORY: it says what is generally done, not what this factory must do"}
    if missing:
        res["knowledge_missing"] = missing
    return res


def _lt_sentence(r: dict, months: list, short: bool = False) -> str:
    d = r["display"]
    base = (f"{r['vendor_name']}: median {d['median_days']} days from PO approval to gate entry over {r['n_used']} deliveries "
            f"in {', '.join(months)}; P90 {d['p90_days']} days; spread (P90 minus median) "
            f"{d['spread_p90_minus_median']} days")
    return base + ("." if not short else "")


def _spread_knowledge(g: Graph) -> tuple[list[dict], list[str]]:
    """Knowledge concepts that speak about supplier lead-time variability, with book pages. Always includes the
    single-sourcing risk concept, so a ranking of suppliers carries what the books do and do not say about relying on one."""
    concepts, missing = [], []
    for cid in SPREAD_TOPIC_CONCEPTS:
        c = g.find("KnowledgeConcept", cid)
        if c is None:
            missing.append(cid)
            continue
        v = _concept_view(g, c, max_passages=2)
        d = {k: v[k] for k in ("concept", "label", "kind", "support", "summary", "not_covered", "definitions")}
        d["book_pages"] = sorted({x["cite"] for x in v["definitions"]})
        concepts.append(d)
    return concepts, missing


def _vendor_row(g: Graph, r: dict, with_ids: bool) -> dict:
    vn = g.find("Vendor", r["vendor_id"])
    d = {"vendor_id": r["vendor_id"], "vendor": r["vendor_name"],
         "country": vn["props"].get("country") if vn else None, "lane": vn["props"].get("lane") if vn else None,
         "n_deliveries_used": r["n_used"],
         "median_days": r["display"]["median_days"], "p90_days": r["display"]["p90_days"],
         "spread_days": r["display"]["spread_p90_minus_median"], "min_days": r["min_days"], "max_days": r["max_days"],
         "excluded": r["excluded"], "no_gate_approximation_count": r["no_gate_approximation"]["count"],
         "sources": [{"file": "purchase_orders.csv", "field": "approved_at"}, {"file": "receipts.csv", "field": "gate_date"}]
                    + (src_row(vn) if vn else [])}
    if with_ids:
        used = r.get("receipt_sources", [])
        d["receipt_sources"] = [s[0] for s in used if s][:60]
    return d


# --------------------------------------------------------------------------- tool 9: open_pos_for_person
MAX_OPEN_PO_ITEMS = 12


def _resolve_person(g: Graph, name: str) -> tuple[dict | None, list[str]]:
    q = (name or "").strip().lower()
    people = g.nodes("Person")
    if not q:
        return None, []
    for key in (lambda p: p["props"]["name"].lower() == q, lambda p: p["key"].lower() == q,
                lambda p: p["props"]["name"].lower().split()[0] == q,
                lambda p: q in p["props"]["name"].lower()):
        hit = [p for p in people if key(p)]
        if len(hit) == 1:
            return hit[0], []
        if len(hit) > 1:
            return None, [p["props"]["name"] for p in hit]
    return None, []


def _buyer_names(g: Graph) -> list[str]:
    return sorted({p["props"]["name"] for p in g.nodes("Person") if g.inn(p["id"], "BUYER")})


def rank_buyers_by_open_pos(g: Graph) -> dict:
    """Every buyer with the number of POs that still have an outstanding line, most first."""
    rows = []
    for pe in g.nodes("Person"):
        pos = g.inn(pe["id"], "BUYER")
        if not pos:
            continue
        opn = [po for po in pos if sum(l["props"]["outstanding_qty"] for l in g.out(po["id"], "HAS_LINE")) > 0]
        rows.append({"buyer": pe["props"]["name"], "person_id": pe["key"], "n_open_pos": len(opn),
                     "n_open_approved": sum(1 for po in opn if po["props"]["is_approved"]),
                     "n_open_not_approved": sum(1 for po in opn if not po["props"]["is_approved"]),
                     "n_pos_as_buyer": len(pos), "sources": src_row(pe)})
    rows.sort(key=lambda r: (-r["n_open_pos"], r["buyer"]))
    tied = [r["buyer"] for r in rows if rows and r["n_open_pos"] == rows[0]["n_open_pos"]]
    return {"summary": (f"Buyer with the most open POs (not fully received): {rows[0]['buyer']} with {rows[0]['n_open_pos']}"
                        + (f" (tie with {', '.join(tied[1:])})" if len(tied) > 1 else "") + ". All buyers: "
                        + "; ".join(f"{r['buyer']} {r['n_open_pos']}" for r in rows) + ".") if rows else "no buyer found",
            "ranking": rows, "definition": "open PO = at least one PO line with outstanding_qty above 0 (de-duplicated lines), "
                                            "counted per PO under its BUYER edge; approved or not is shown separately"}


def open_pos_for_person(g: Graph, name: str | None = None) -> dict:
    """A buyer's open POs (any line not fully received) with approval state, and the leave-cover pairs that name them.
    With no name (or 'all'), ranks every buyer by number of open POs."""
    if not (name or "").strip() or (name or "").strip().lower() in ("all", "everyone", "everybody", "each", "any", "*", "buyers"):
        return rank_buyers_by_open_pos(g)
    person, cands = _resolve_person(g, name)
    if person is None:
        return no_data("open_pos_for_person", [f"no single person called {name!r} in people.csv"], candidates=cands or None,
                       buyers_in_the_data=_buyer_names(g),
                       hint="use one of buyers_in_the_data, or call again with no name to rank all buyers")
    pid = person["id"]
    open_pos, n_owned = [], 0
    for po in g.inn(pid, "BUYER"):
        n_owned += 1
        lines = g.out(po["id"], "HAS_LINE")
        out_qty = sum(l["props"]["outstanding_qty"] for l in lines)
        if out_qty <= 0:
            continue
        v = g.out(po["id"], "FROM_VENDOR")
        open_pos.append({"po_id": po["key"], "status": po["props"]["status"], "approved_at": po["props"]["approved_at"],
                         "is_approved": po["props"]["is_approved"], "created_at": po["props"]["created_at"],
                         "vendor": v[0]["props"]["name"] if v else None, "lane": v[0]["props"].get("lane") if v else None,
                         "country": v[0]["props"].get("country") if v else None,
                         "outstanding_qty": out_qty, "oldest_promised_date": min((l["props"]["promised_date"] for l in lines
                                                                                  if l["props"]["outstanding_qty"] > 0 and l["props"]["promised_date"]), default=None),
                         "sources": src_row(po)})
    open_pos.sort(key=lambda x: (x["created_at"] or "", x["po_id"]), reverse=True)

    def view(edge: dict, direction: str) -> dict:
        p = edge["props"]
        other = g.node(edge["src"] if direction == "covers_for_this_person" else edge["dst"])
        cover, absent = (g.node(edge["src"]), g.node(edge["dst"]))
        stmts = []
        for sid in (p.get("statement_id"), p.get("leave_statement_id")):
            st = g.node(f"Statement:{sid}") if sid else None
            if st is not None and not is_untrusted_node(st):
                stmts.append(statement_view(st, None, compact=True))
        scope = {"kind": p.get("scope_kind"), "value": p.get("scope_value"), "breadth": p.get("scope_breadth")}
        v = {"covering_person": cover["props"]["name"], "covered_person": absent["props"]["name"], "scope": scope,
             "valid_from": p.get("valid_from"), "valid_to": p.get("valid_to"), "status": p.get("status"),
             "link_basis": p.get("link_basis"), "statements": stmts, "sources": src_row(edge["sources"])[:2]}
        if direction == "covered_by_others" and scope["kind"] == "vendor_lane":
            ids = [x["po_id"] for x in open_pos if x["lane"] == scope["value"]]
            v["open_pos_in_scope"] = {"lane": scope["value"], "count": len(ids), "po_ids": "see open_po_ids_by_lane"}
        return v

    covered_by = [view(e, "covered_by_others") for e in g.edges_in(pid, "COVERS_FOR")]
    covers = [view(e, "covers_for_this_person") for e in g.edges_out(pid, "COVERS_FOR")]
    by_lane: dict[str, int] = {}
    for x in open_pos:
        by_lane[x["lane"]] = by_lane.get(x["lane"], 0) + 1
    return {
        "summary": f"{person['props']['name']} has {len(open_pos)} open POs (not fully received) out of {n_owned} POs as buyer; "
                   f"{sum(1 for x in open_pos if x['is_approved'])} approved, {sum(1 for x in open_pos if not x['is_approved'])} not approved.",
        "person": {"person_id": person["key"], "name": person["props"]["name"], "role": person["props"].get("role"),
                   "department": person["props"].get("department"), "sources": src_row(person)},
        "n_pos_as_buyer": n_owned, "n_open_pos": len(open_pos),
        "n_open_approved": sum(1 for x in open_pos if x["is_approved"]), "n_open_not_approved": sum(1 for x in open_pos if not x["is_approved"]),
        "open_by_lane": by_lane, "open_pos": open_pos[:MAX_OPEN_PO_ITEMS],
        "open_po_ids_by_lane": {ln: [x["po_id"] for x in open_pos if x["lane"] == ln] for ln in by_lane},
        "open_pos_listed_in_detail": "the newest created first; all ids are in open_po_ids_by_lane", "truncated": len(open_pos) > MAX_OPEN_PO_ITEMS,
        "leave_cover_pairs_covering_this_person": covered_by, "this_person_covers_for": covers,
        "definition": "open = at least one de-duplicated PO line with qty_received below qty; oldest-first listing is newest created first",
        "note": "cover pairs are directives read from messages (status shown), not confirmed assignments; "
                "open POs include old ones that may be stale",
        "sources": [{"file": "purchase_orders.csv", "field": "buyer_id"}, {"file": "purchase_order_lines.csv", "field": "qty_received"}],
    }


# --------------------------------------------------------------------------- registry
def _schema(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc,
                                              "parameters": {"type": "object", "properties": props, "required": required}}}


TOOL_SCHEMAS = [
    _schema("get_po_status",
            "Use for questions about ONE purchase order (who is the buyer, which supplier, approved or not, received or not, "
            "what the messages say). Starts with a one-line summary.",
            {"po_id": {"type": "string", "description": "the PO id exactly as written, e.g. PO-1234"}}, ["po_id"]),
    _schema("get_order_details",
            "Use for the structure of ONE sales order: customer, finished goods, planned builds, the BOM parts of each finished "
            "good and the PO lines tagged to the order. Give `part` to get every finished good that uses that part (where-used) "
            "and the order's PO lines for it. For 'is it in stock / why is it late' use why_blocked.",
            {"so_id": {"type": "string", "description": "a sales order id, e.g. SO-123"},
             "part": {"type": "string", "description": "optional part code or name, e.g. RM-GLS-90S: which finished goods use it"}},
            ["so_id"]),
    _schema("why_blocked",
            "Use for 'is it in stock / why can't it be built / what is late / is it waiting on an import supplier' about ONE "
            "sales order. Walks order -> finished good -> BOM part -> PO -> vendor -> buyer with stock, receipts and message "
            "conflicts. Starts with key_facts sentences. Leave detail unset unless asked for everything: it is very large.",
            {"so_id": {"type": "string", "description": "a sales order id, e.g. SO-123"},
             "date": {"type": "string", "description": "optional build date as YYYY-MM-DD, e.g. 2026-12-18"},
             "detail": {"type": "boolean", "description": "default false (short view). true = full output, very large"}},
            ["so_id"]),
    _schema("search_messages",
            "Use to find what chats, emails and meeting notes say about a PO id, vendor, part, person, plan or keyword "
            "(deadlines, delays, promises, decisions, conflicts with the tables). Not for counting or statistics.",
            {"entity_or_keyword": {"type": "string",
                                   "description": "one PO id, vendor name, part name, person, or short keyword, e.g. PO-1234 or a vendor's name"}},
            ["entity_or_keyword"]),
    _schema("supplier_lead_time_stats",
            "Use for questions about supplier delivery time: median, P90 and spread of days from PO approval to gate entry, "
            "for one vendor or ranking all vendors, over given months. Starts with a summary sentence that states the median "
            "and the number of deliveries.",
            {"period": {"type": "string", "description": "months of gate entry: '2026-10..2026-11' (range) or '2026-10' (one month)"},
             "min_deliveries": {"type": "integer", "description": "only vendors with at least this many deliveries, e.g. 5 (default 1)"},
             "vendor_name": {"type": "string", "description": "optional: one vendor's name as in the data; omit to rank all vendors"}},
            ["period"]),
    _schema("count_pos",
            "Use for 'how many POs' questions: counts and lists POs approved (or created) in one month, optionally only those "
            "with nothing received. Starts with a summary sentence containing the count.",
            {"month": {"type": "string",
                       "description": "'2026-11', or just a month name such as 'November' when the question gives no year "
                                      "(the tool uses the year found in the data). Do not invent a year."},
             "date_field": {"type": "string", "enum": ["approved", "created"],
                            "description": "which date the month refers to: approved (default) or created"},
             "received": {"type": "string", "enum": ["false", "true", "any"],
                          "description": "false = only POs with nothing received (default for approved); true = only POs with "
                                         "something received; any = all"}},
            ["month"]),
    _schema("plan_value_blockers",
            "Use for 'which part / PO / buyer blocks the most sales value' in a production plan version: the ranked blockers "
            "with reasons, ties, sources and what messages or meetings said about that plan.",
            {"plan_version": {"type": "string", "description": "plan version name, e.g. '2027-01 draft v1', or just 'january draft'"}},
            ["plan_version"]),
    _schema("open_pos_for_person",
            "Use for 'what POs does <buyer> have open / who covers for <buyer>': that person's open (not fully received) POs "
            "with approval state, and leave-cover pairs naming them. With NO name it ranks ALL buyers by open POs "
            "('which buyer owns the most'). Never invent names.",
            {"name": {"type": "string", "description": "a buyer's name as written in the question; OMIT to rank every buyer"}},
            []),
    _schema("get_stock",
            "Use for 'how much / is there any stock of <part or product>' and 'what did the inventory snapshot show on <date>': "
            "usable quantity of ONE part or product from inventory_snapshots.csv (free and held per order). Snapshots exist only "
            "on certain dates; a date without one returns no_data with the dates that exist. For stock of a sales order's "
            "parts use why_blocked.",
            {"item": {"type": "string", "description": "a product code such as RM-GLS-90S, or the product name"},
             "date": {"type": "string", "description": "optional snapshot date YYYY-MM-DD; default the latest snapshot"},
             "so_id": {"type": "string", "description": "optional sales order id, e.g. SO-123, to show the stock held for that order"}},
            ["item"]),
    _schema("explain_concept",
            "Use for what a supply-chain term means or what the books advise (theory, not facts about this factory): "
            "definitions with book page or Odoo file citations and the table fields that measure it.",
            {"term": {"type": "string", "description": "the term, e.g. 'lead time', 'safety stock', 'single sourcing'"}}, ["term"]),
]

_FUNCS: dict[str, Callable[..., dict]] = {
    "get_po_status": get_po_status, "get_order_details": get_order_details, "why_blocked": why_blocked,
    "search_messages": search_messages, "supplier_lead_time_stats": supplier_lead_time_stats,
    "explain_concept": explain_concept, "count_pos": count_pos, "plan_value_blockers": plan_value_blockers,
    "open_pos_for_person": open_pos_for_person, "get_stock": get_stock,
}


def call_tool(g: Graph, name: str, args: dict | None) -> dict:
    """Run one tool by name. Bad names or arguments return an error dict, never an exception."""
    fn = _FUNCS.get(name)
    if fn is None:
        return {"error": f"unknown tool {name!r}", "available": sorted(_FUNCS)}
    args = args if isinstance(args, dict) else {}
    allowed = set(next(s["function"]["parameters"]["properties"] for s in TOOL_SCHEMAS if s["function"]["name"] == name))
    clean = {k: v for k, v in args.items() if k in allowed}
    try:
        return fn(g, **clean)
    except TypeError as ex:
        return {"error": f"bad arguments for {name}: {ex}"}
    except Exception as ex:  # a tool must not crash the loop
        return {"error": f"{name} failed: {type(ex).__name__}: {ex}"}
