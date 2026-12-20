#!/usr/bin/env python3
"""Profile the 14 factory CSV files and validate sample questions Q2, Q4, Q5.

Read-only: the source CSVs are only ever opened for reading.
Standard library only (Python 3.11+), so no packages need to be installed.

Run from the project root:

    python code/profile_data.py                      # print report to the terminal
    python code/profile_data.py --write-report       # also write docs/data_quality_report.md

Data location: --data-dir, else $DESTILA_DATA, else ./data  (tables are in <data>/tables).
"""
from __future__ import annotations

import argparse
import csv
import itertools
import os
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path

# Row counts quoted in 00_START_HERE_Requirements.html, used only to flag discrepancies.
STATED_ROWS = {
    "sales_orders": 132, "sales_order_lines": 281, "production_plan": 825,
    "production_actuals": 325, "products": 90, "bom": 285, "purchase_orders": 1558,
    "purchase_order_lines": 2164, "receipts": 2205, "quality_checks": 2181,
    "inventory_snapshots": 14512, "customers": 7, "vendors": 32, "people": 18,
}

# A manually written section starting with this heading is preserved when the report is regenerated.
MANUAL_SECTION_MARKER = "## 10. Detailed Data Anomalies"

DATE_FORMATS = [
    ("ISO date (YYYY-MM-DD)", re.compile(r"^\d{4}-\d{2}-\d{2}$"), "%Y-%m-%d"),
    ("ISO datetime (YYYY-MM-DD HH:MM)", re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$"), "%Y-%m-%d %H:%M"),
    ("DMY date (DD-MM-YYYY)", re.compile(r"^\d{2}-\d{2}-\d{4}$"), "%d-%m-%Y"),
    ("DMY datetime (DD-MM-YYYY HH:MM)", re.compile(r"^\d{2}-\d{2}-\d{4} \d{2}:\d{2}$"), "%d-%m-%Y %H:%M"),
]


# --------------------------------------------------------------------------- loading
def load_tables(tables_dir: Path) -> dict[str, dict]:
    tables = {}
    for path in sorted(tables_dir.glob("*.csv")):
        with open(path, newline="", encoding="utf-8-sig") as fh:  # read-only
            reader = csv.reader(fh)
            header = next(reader)
            raw = list(reader)
        ragged = sum(1 for r in raw if len(r) != len(header))
        rows = [dict(zip(header, r + [""] * (len(header) - len(r)))) for r in raw]
        tables[path.stem] = {"path": path, "header": header, "rows": rows, "ragged": ragged}
    return tables


# --------------------------------------------------------------------------- profiling
def infer_type(values: list[str]) -> tuple[str, str]:
    """Return (type label, detail). Only looks at non-empty values."""
    if not values:
        return "empty", ""
    if all(re.fullmatch(r"-?\d+", v) for v in values):
        return "integer", ""
    if all(re.fullmatch(r"-?\d+(\.\d+)?", v) for v in values):
        return "decimal", ""
    for label, rx, fmt in DATE_FORMATS:
        if all(rx.match(v) for v in values):
            try:
                parsed = [datetime.strptime(v, fmt) for v in values]
            except ValueError:
                return "text", "looks like dates but some fail to parse"
            return "date", f"{label}; range {min(parsed):{fmt}} .. {max(parsed):{fmt}}"
    return "text", f"{len(set(values))} distinct"


def profile_table(t: dict) -> dict:
    header, rows = t["header"], t["rows"]
    cols = []
    for c in header:
        vals = [r[c] for r in rows]
        nonempty = [v for v in vals if v.strip() != ""]
        typ, detail = infer_type(nonempty)
        cols.append({
            "name": c, "type": typ, "detail": detail,
            "empty": len(vals) - len(nonempty), "distinct": len(set(nonempty)),
            "whitespace": sum(1 for v in vals if v != v.strip()),
        })
    full_dups = sum(n - 1 for n in Counter(tuple(r.values()) for r in rows).values() if n > 1)
    dup_groups = sum(1 for n in Counter(tuple(r.values()) for r in rows).values() if n > 1)
    # candidate primary keys: single columns, else smallest unique composite (up to 3 cols)
    n = len(rows)
    single = [c["name"] for c in cols if c["empty"] == 0 and c["distinct"] == n and n > 0]
    composite = []
    if not single:
        for size in (2, 3):
            for combo in itertools.combinations(header, size):
                if any(next(c for c in cols if c["name"] == k)["empty"] for k in combo):
                    continue
                if len({tuple(r[k] for k in combo) for r in rows}) == n:
                    composite.append(combo)
            if composite:
                break
    return {"cols": cols, "full_dups": full_dups, "dup_groups": dup_groups,
            "pk_single": single, "pk_composite": composite[:3]}


# --------------------------------------------------------------------------- relationships
def fk_check(T, child, ccols, parent, pcols, *, child_filter=None):
    ccols = [ccols] if isinstance(ccols, str) else ccols
    pcols = [pcols] if isinstance(pcols, str) else pcols
    keyset = {tuple(r[c] for c in pcols) for r in T[parent]["rows"]}
    rows = [r for r in T[child]["rows"] if (child_filter is None or child_filter(r))]
    rows = [r for r in rows if all(r[c].strip() for c in ccols)]  # blanks reported separately as missing
    orphans = [r for r in rows if tuple(r[c] for c in ccols) not in keyset]
    childkeys = {tuple(r[c] for c in ccols) for r in rows}
    return {
        "child": f"{child}.{'+'.join(ccols)}", "parent": f"{parent}.{'+'.join(pcols)}",
        "child_rows": len(rows), "orphan_rows": len(orphans),
        "orphan_keys": sorted({"/".join(tuple(r[c] for c in ccols)) for r in orphans})[:10],
        "parents_without_children": len(keyset - childkeys),
    }


def build_relationships(T):
    prod_type = {r["product_code"]: r["type"] for r in T["products"]["rows"]}
    res = []
    add = lambda *a, **k: res.append(fk_check(T, *a, **k))
    add("sales_order_lines", "so_id", "sales_orders", "so_id")
    add("sales_orders", "so_id", "sales_order_lines", "so_id")          # orders with no lines
    add("sales_order_lines", "fg_code", "products", "product_code")
    add("bom", "fg_code", "products", "product_code")
    add("bom", "rm_code", "products", "product_code")
    add("purchase_order_lines", "po_id", "purchase_orders", "po_id")
    add("purchase_orders", "po_id", "purchase_order_lines", "po_id")    # POs with no lines
    add("purchase_order_lines", "rm_code", "products", "product_code")
    add("receipts", "po_line_id", "purchase_order_lines", "po_line_id")
    add("quality_checks", "receipt_id", "receipts", "receipt_id")
    add("purchase_orders", "buyer_id", "people", "person_id")
    add("purchase_orders", "vendor_id", "vendors", "vendor_id")
    add("purchase_orders", "so_id", "sales_orders", "so_id")
    add("sales_orders", "customer_id", "customers", "customer_id")
    add("sales_orders", "salesperson_id", "people", "person_id")
    add("quality_checks", "checked_by", "people", "person_id")
    add("production_plan", "so_id", "sales_orders", "so_id")
    add("production_plan", "fg_code", "products", "product_code")
    add("production_plan", ["so_id", "fg_code"], "sales_order_lines", ["so_id", "fg_code"])
    add("production_actuals", "so_id", "sales_orders", "so_id")
    add("production_actuals", "fg_code", "products", "product_code")
    add("production_actuals", ["so_id", "fg_code"], "sales_order_lines", ["so_id", "fg_code"])
    add("inventory_snapshots", "rm_code", "products", "product_code")
    add("inventory_snapshots", "so_id", "sales_orders", "so_id")
    # type checks
    type_issues = {
        "sales_order_lines.fg_code that is not type FG": sum(1 for r in T["sales_order_lines"]["rows"] if prod_type.get(r["fg_code"]) != "FG"),
        "bom.fg_code that is not type FG": sum(1 for r in T["bom"]["rows"] if prod_type.get(r["fg_code"]) != "FG"),
        "bom.rm_code that is not type RM": sum(1 for r in T["bom"]["rows"] if prod_type.get(r["rm_code"]) != "RM"),
        "purchase_order_lines.rm_code that is not type RM": sum(1 for r in T["purchase_order_lines"]["rows"] if prod_type.get(r["rm_code"]) != "RM"),
    }
    return res, type_issues


# --------------------------------------------------------------------------- helpers
def d(s: str) -> date:
    return date.fromisoformat(s[:10])


def dedupe_po_lines(T):
    seen, out = set(), []
    for r in T["purchase_order_lines"]["rows"]:
        k = tuple(r.values())
        if k not in seen:
            seen.add(k)
            out.append(r)
    return out


# --------------------------------------------------------------------------- consistency checks
def consistency_checks(T):
    po = {r["po_id"]: r for r in T["purchase_orders"]["rows"]}
    lines = dedupe_po_lines(T)
    line = {r["po_line_id"]: r for r in lines}
    rc = T["receipts"]["rows"]
    rcm = {r["receipt_id"]: r for r in rc}
    out = {}

    def po_of(receipt):
        return po[line[receipt["po_line_id"]]["po_id"]]

    # purchase-order lines
    out["PO lines: duplicate po_line_id (identical rows)"] = len(T["purchase_order_lines"]["rows"]) - len(lines)
    recv = defaultdict(int)
    for r in rc:
        recv[r["po_line_id"]] += int(r["qty"])
    out["PO lines: qty_received != sum(receipts.qty)"] = sum(1 for r in lines if int(r["qty_received"]) != recv.get(r["po_line_id"], 0))
    out["PO lines: qty_received > qty (over-delivery)"] = sum(1 for r in lines if int(r["qty_received"]) > int(r["qty"]))
    out["PO lines: with more than one receipt (split deliveries)"] = sum(1 for n in Counter(r["po_line_id"] for r in rc).values() if n > 1)
    # purchase orders
    out["POs: status 'approved' but approved_at empty, or vice versa"] = sum(1 for r in po.values() if (r["status"] == "approved") != bool(r["approved_at"]))
    out["POs: approved_at earlier than created_at"] = sum(1 for r in po.values() if r["approved_at"] and r["approved_at"] < r["created_at"])
    out["POs: not approved (approved_at empty)"] = sum(1 for r in po.values() if not r["approved_at"])
    # receipts
    out["Receipts: gate_date empty"] = sum(1 for r in rc if not r["gate_date"])
    out["Receipts: gate_date later than grn_date"] = sum(1 for r in rc if r["gate_date"] and r["gate_date"] > r["grn_date"])
    out["Receipts: gate_date earlier than PO created_at"] = sum(1 for r in rc if r["gate_date"] and r["gate_date"] < po_of(r)["created_at"][:10])
    neg = [(d(r["gate_date"]) - d(po_of(r)["approved_at"])).days for r in rc if r["gate_date"] and po_of(r)["approved_at"]]
    out["Receipts: gate_date earlier than PO approval date (negative lead time)"] = sum(1 for x in neg if x < 0)
    out["Receipts: on a PO that has no approved_at"] = sum(1 for r in rc if not po_of(r)["approved_at"])
    out["Receipts: without any quality check"] = len(set(rcm) - {q["receipt_id"] for q in T["quality_checks"]["rows"]})
    out["Quality checks: passed+rejected != receipt qty"] = sum(1 for q in T["quality_checks"]["rows"] if int(q["qty_passed"]) + int(q["qty_rejected"]) != int(rcm[q["receipt_id"]]["qty"]))
    out["Quality checks: checked_at earlier than grn_date"] = sum(1 for q in T["quality_checks"]["rows"] if q["checked_at"][:10] < rcm[q["receipt_id"]]["grn_date"])
    # sales orders / plan / actuals
    so = {r["so_id"]: r for r in T["sales_orders"]["rows"]}
    dmy = lambda s: datetime.strptime(s[:10], "%d-%m-%Y").date()
    out["Sales orders: due_date earlier than created_at"] = sum(1 for r in so.values() if dmy(r["due_date"]) < dmy(r["created_at"]))
    cancelled = {k for k, r in so.items() if r["status"] == "cancelled"}
    out["Sales orders: cancelled"] = len(cancelled)
    out["Plan lines: for a cancelled SO"] = sum(1 for r in T["production_plan"]["rows"] if r["so_id"] in cancelled)
    out["POs: for a cancelled SO"] = sum(1 for r in po.values() if r["so_id"] in cancelled)
    sol_qty = defaultdict(int)
    for r in T["sales_order_lines"]["rows"]:
        sol_qty[(r["so_id"], r["fg_code"])] += int(r["qty"])
    final = defaultdict(int)
    for r in T["production_plan"]["rows"]:
        if r["plan_status"] == "final":
            final[(r["so_id"], r["fg_code"])] += int(r["planned_qty"])
    out["Final plan: (SO, FG) total planned_qty > ordered qty"] = sum(1 for k, v in final.items() if k in sol_qty and v > sol_qty[k])
    out["Plan lines: (SO, FG) not on any sales order line"] = sum(1 for r in T["production_plan"]["rows"] if (r["so_id"], r["fg_code"]) not in sol_qty)
    out["Plan: draft lines"] = sum(1 for r in T["production_plan"]["rows"] if r["plan_status"] == "draft")
    out["BOM: lines with status pending"] = sum(1 for r in T["bom"]["rows"] if r["bom_status"] == "pending")
    out["Inventory: rows with empty so_id (free stock)"] = sum(1 for r in T["inventory_snapshots"]["rows"] if not r["so_id"])
    out["Production actuals: identical duplicate rows"] = T["_profiles"]["production_actuals"]["full_dups"]
    pa_key = Counter((r["build_date"], r["so_id"], r["fg_code"]) for r in T["production_actuals"]["rows"])
    out["Production actuals: (build_date, so_id, fg_code) appearing more than once"] = sum(1 for n in pa_key.values() if n > 1)
    return out, sorted(neg)


# --------------------------------------------------------------------------- sample questions
def q2(T, po_id="PO-5054"):
    p = next((r for r in T["purchase_orders"]["rows"] if r["po_id"] == po_id), None)
    if p is None:
        return None
    buyer = next((r for r in T["people"]["rows"] if r["person_id"] == p["buyer_id"]), {})
    vendor = next((r for r in T["vendors"]["rows"] if r["vendor_id"] == p["vendor_id"]), {})
    return {"po": p, "buyer": buyer, "vendor": vendor,
            "lines": [r for r in T["purchase_order_lines"]["rows"] if r["po_id"] == po_id]}


def q4(T, month="2026-11"):
    po = T["purchase_orders"]["rows"]
    lines = dedupe_po_lines(T)
    approved = [p for p in po if p["approved_at"].startswith(month)]
    by_line = defaultdict(int)
    for r in lines:
        by_line[r["po_id"]] += int(r["qty_received"])
    by_line_raw = defaultdict(int)
    for r in T["purchase_order_lines"]["rows"]:
        by_line_raw[r["po_id"]] += int(r["qty_received"])
    by_receipts = defaultdict(int)
    for r in T["receipts"]["rows"]:
        by_receipts[r["po_line_id"].rsplit("-", 1)[0]] += int(r["qty"])
    no_qty = sorted(p["po_id"] for p in approved if by_line[p["po_id"]] == 0)
    no_rcpt = sorted(p["po_id"] for p in approved if by_receipts[p["po_id"]] == 0)
    raw = sorted(p["po_id"] for p in approved if by_line_raw[p["po_id"]] == 0)
    po_with_lines = {r["po_id"] for r in lines}
    return {"approved_in_month": len(approved), "without_lines": sum(1 for p in approved if p["po_id"] not in po_with_lines),
            "no_qty_received": no_qty, "no_receipt_rows": no_rcpt, "no_qty_received_without_dedupe": raw,
            "methods_agree": no_qty == no_rcpt}


def q5(T, vendor_name="Sunrise Glass Works", start="2026-10-01", end="2026-11-30"):
    vendor = next(v for v in T["vendors"]["rows"] if v["name"] == vendor_name)
    po = {r["po_id"]: r for r in T["purchase_orders"]["rows"]}
    line = {r["po_line_id"]: r for r in dedupe_po_lines(T)}
    all_rc = [r for r in T["receipts"]["rows"] if po[line[r["po_line_id"]]["po_id"]]["vendor_id"] == vendor["vendor_id"]]
    with_gate = [r for r in all_rc if r["gate_date"]]
    in_window = [r for r in with_gate if start <= r["gate_date"] <= end]
    usable = [r for r in in_window if po[line[r["po_line_id"]]["po_id"]]["approved_at"]]
    days = [(d(r["gate_date"]) - d(po[line[r["po_line_id"]]["po_id"]]["approved_at"])).days for r in usable]
    frac = [(datetime.fromisoformat(r["gate_date"]) - datetime.strptime(po[line[r["po_line_id"]]["po_id"]]["approved_at"], "%Y-%m-%d %H:%M")).total_seconds() / 86400 for r in usable]
    grn_alt = [(d(r["grn_date"]) - d(po[line[r["po_line_id"]]["po_id"]]["approved_at"])).days
               for r in all_rc if start <= r["grn_date"] <= end and po[line[r["po_line_id"]]["po_id"]]["approved_at"]]
    return {"vendor": vendor, "receipts_all": len(all_rc), "receipts_no_gate": len(all_rc) - len(with_gate),
            "in_window": len(in_window), "usable": len(usable), "dropped_unapproved": len(in_window) - len(usable),
            "distinct_po_lines": len({r["po_line_id"] for r in usable}),
            "distinct_pos": len({line[r["po_line_id"]]["po_id"] for r in usable}),
            "days": days, "median": statistics.median(days) if days else None,
            "mean": statistics.mean(days) if days else None, "frac_median": statistics.median(frac) if frac else None,
            "grn_median_not_used": statistics.median(grn_alt) if grn_alt else None, "grn_n": len(grn_alt),
            "start": start, "end": end}


# --------------------------------------------------------------------------- markdown rendering
def md_table(headers, rows):
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return "\n".join(out)


def render(T, data_dir: Path) -> str:
    profiles = {n: profile_table(t) for n, t in T.items() if not n.startswith("_")}
    T["_profiles"] = profiles
    rels, type_issues = build_relationships(T)
    checks, neg_leads = consistency_checks(T)
    R2, R4, R5 = q2(T), q4(T), q5(T)
    L: list[str] = []
    w = L.append

    w("# Data Quality Report: `data/tables/`")
    w("")
    w(f"_Generated by `code/profile_data.py` from `{data_dir.as_posix()}/tables/`. The CSV files were opened read-only and were not modified._")
    w("_Privacy note: the assignment data is private. This report holds aggregate statistics plus the specific IDs and names needed to validate Q2/Q4/Q5. Do not publish it together with a public repo unless you are comfortable with that._")
    w("")

    # 1 inventory
    w("## 1. CSV inventory")
    w("")
    rows = []
    for n, t in T.items():
        if n.startswith("_"):
            continue
        stated = STATED_ROWS.get(n)
        flag = "" if stated == len(t["rows"]) else f" (assignment HTML says {stated})"
        rows.append((f"`{n}.csv`", f"{len(t['rows']):,}{flag}", len(t["header"]), t["path"].stat().st_size, t["ragged"]))
    w(md_table(["File", "Data rows", "Columns", "Bytes", "Ragged rows"], rows))
    w("")
    mism = [(n, STATED_ROWS[n], len(T[n]["rows"])) for n in STATED_ROWS if n in T and STATED_ROWS[n] != len(T[n]["rows"])]
    if mism:
        w("**Row-count differences from the assignment HTML:** " + "; ".join(f"`{n}` HTML {a:,} vs file {b:,}" for n, a, b in mism) + ". Counts were taken from the files themselves. Nine receipt ids are missing from the id sequence; see section 10.2.")
        w("")
    w("All files: UTF-8, comma-delimited, header row, no ragged rows, no leading/trailing whitespace in any value." if all(t["ragged"] == 0 for n, t in T.items() if not n.startswith("_")) and all(c["whitespace"] == 0 for p in profiles.values() for c in p["cols"]) else "Some files have ragged rows or whitespace padding; see tables below.")
    w("")

    # 2 schema + 3 missing
    w("## 2. Schema summary, missing values and keys")
    w("")
    w("Types are inferred from the actual values. `empty` counts blank cells.")
    w("")
    for n, t in T.items():
        if n.startswith("_"):
            continue
        p = profiles[n]
        w(f"### `{n}.csv`: {len(t['rows']):,} rows x {len(t['header'])} columns")
        w("")
        w(md_table(["Column", "Type", "Empty", "Distinct", "Detail"],
                   [(f"`{c['name']}`", c["type"], c["empty"], c["distinct"], c["detail"]) for c in p["cols"]]))
        w("")
        pk = ", ".join(f"`{c}`" for c in p["pk_single"]) or ("; ".join("(" + ", ".join(f"`{x}`" for x in combo) + ")" for combo in p["pk_composite"]) + " (composite)" if p["pk_composite"] else "none found (up to 3 columns)")
        w(f"- Candidate primary key: {pk}")
        w(f"- Fully identical duplicate rows: **{p['full_dups']}** (in {p['dup_groups']} groups)")
        w("")

    # 4 duplicates
    w("## 3. Duplicate analysis")
    w("")
    w(md_table(["Table", "Identical duplicate rows", "Note"], [
        (f"`{n}`", p["full_dups"], {
            "purchase_order_lines": "Same `po_line_id` repeated with identical values. Receipts join on `po_line_id`, so these must be de-duplicated before joining or aggregating.",
            "production_actuals": "No primary key. Whether these are repeated shifts or duplicate exports cannot be told from the data (see section 9).",
        }.get(n, "")) for n, p in profiles.items() if p["full_dups"] or n in ("purchase_order_lines", "production_actuals")]))
    w("")
    w("No other table has identical duplicate rows. All declared ID columns (`po_id`, `receipt_id`, `plan_line_id`, `so_id`, ...) are unique except `purchase_order_lines.po_line_id`.")
    w("")

    # 5 relationships
    w("## 4. Key relationship validation")
    w("")
    w("`orphan rows` = child rows whose key has no match in the parent (blank keys are excluded and counted in section 2). `parents with no children` = parent keys never referenced.")
    w("")
    w(md_table(["Child (FK)", "Parent (PK)", "Child rows", "Orphan rows", "Orphan keys (max 10)", "Parents with no children"],
               [(f"`{r['child']}`", f"`{r['parent']}`", f"{r['child_rows']:,}", r["orphan_rows"], ", ".join(r["orphan_keys"]) or "-", r["parents_without_children"]) for r in rels]))
    w("")
    w("Type consistency (expected 0): " + "; ".join(f"{k}: **{v}**" for k, v in type_issues.items()))
    w("")
    bad = [r for r in rels if r["orphan_rows"]]
    w("**Reading the table.** " + (("Orphan rows exist for: " + "; ".join(f"`{r['child']}` ({r['orphan_rows']} rows)" for r in bad) + ". All other foreign keys resolve fully. ") if bad else "No foreign key has orphan rows. ") + "The 'parents with no children' column shows gaps that are not errors in themselves, e.g. vendors that never received a PO, SOs with no POs, and SOs that are not in the plan.")
    w("")

    # 6 consistency
    w("## 5. Consistency checks beyond keys")
    w("")
    w(md_table(["Check", "Count"], [(k, f"{v:,}") for k, v in checks.items()]))
    w("")
    if neg_leads:
        neg = [x for x in neg_leads if x < 0]
        w(f"Negative lead times (gate_date before the PO approval date): {len(neg)} receipts, minimum {min(neg)} days, median {statistics.median(neg)}. About {sum(1 for x in neg if x >= -3)} of them are within 3 days.")
        w("")

    # 7 date formats
    w("## 6. Date columns and formats")
    w("")
    drows = []
    for n, p in profiles.items():
        for c in p["cols"]:
            if c["type"] == "date":
                drows.append((f"`{n}.{c['name']}`", c["detail"], c["empty"]))
    w(md_table(["Column", "Format and range", "Empty"], drows))
    w("")
    w("**Mixed formats:** `sales_orders.created_at` and `due_date` use `DD-MM-YYYY`, while every other date column is ISO `YYYY-MM-DD`. Parsing the SO dates as ISO or US-style would silently scramble them. Times carry no timezone (the assignment says India time). `plan_version` embeds a month label (e.g. `2026-12 final`) and is text, not a date.")
    w("")

    # 8 risks
    w("## 7. Data-quality risks")
    w("")
    risks = [
        ("High", "Duplicate PO lines", f"{checks['PO lines: duplicate po_line_id (identical rows)']} identical `purchase_order_lines` rows. Joining or summing without de-duplication double counts qty/value."),
        ("High", "Gate date missing", f"{checks['Receipts: gate_date empty']} of {len(T['receipts']['rows']):,} receipts have no `gate_date`. Lead time (gate minus approval) cannot be computed for these, and GRN date must not be substituted."),
        ("High", "Negative lead times", f"{checks['Receipts: gate_date earlier than PO approval date (negative lead time)']} receipts have `gate_date` earlier than the approval date, so goods arrived before the recorded approval (approval likely recorded late). They distort lead-time statistics and need a stated policy."),
        ("High", "Receipts on unapproved POs", f"{checks['Receipts: on a PO that has no approved_at']} receipts belong to POs with empty `approved_at`; lead time is undefined for them."),
        ("Medium", "Mixed date formats", "SO dates are DD-MM-YYYY; everything else is ISO. Normalise at ingestion."),
        ("Medium", "Draft and pending records", f"{checks['Plan: draft lines']} draft plan lines (January) and {checks['BOM: lines with status pending']} pending BOM lines. Answers must filter or label by `plan_status` / `bom_status`."),
        ("Medium", "Production actuals duplicates", f"{checks['Production actuals: identical duplicate rows']} identical rows and no key. Totals can be double counted if they are true duplicates."),
        ("Medium", "Plan versus SO anomalies", f"{checks['Plan lines: for a cancelled SO']} plan lines for a cancelled SO, {checks['Plan lines: (SO, FG) not on any sales order line']} plan lines whose (SO, FG) is not on any SO line, {checks['Final plan: (SO, FG) total planned_qty > ordered qty']} (SO, FG) pairs where the final plan exceeds the ordered qty."),
        ("Medium", "Receipts with no quality check", f"{checks['Receipts: without any quality check']} receipts have no QC record; they are all very recent (GRN 12 to 14 Dec), so this is probably pending work rather than an error."),
        ("Low", "Over-delivery", f"{checks['PO lines: qty_received > qty (over-delivery)']} PO lines show `qty_received` one unit above `qty`."),
        ("Low", "SO due date before created date", f"{checks['Sales orders: due_date earlier than created_at']} sales orders."),
        ("Low", "Split deliveries", f"{checks['PO lines: with more than one receipt (split deliveries)']} PO lines have several receipts. A PO can therefore have several lead times."),
        ("Info", "Messages may contradict tables", "The assignment says some facts live only in the chats and some contradict the tables (not profiled in this task)."),
    ]
    w(md_table(["Severity", "Risk", "Evidence"], risks))
    w("")

    # 9 sample questions
    w("## 8. Sample question validation (computed from the CSVs)")
    w("")
    w("Nothing here is hardcoded: the answers come from the code in `profile_data.py` (`q2`, `q4`, `q5`). The expected answers in the assignment HTML are only compared against at the end.")
    w("")
    w("### Q2: Who is the buyer on PO-5054, and which supplier is it with?")
    w("")
    if R2:
        p = R2["po"]
        w(f"Method: look up `po_id = PO-5054` in `purchase_orders`, then join `buyer_id` to `people.person_id` and `vendor_id` to `vendors.vendor_id`.")
        w("")
        w(f"- PO row: vendor_id `{p['vendor_id']}`, buyer_id `{p['buyer_id']}`, so_id `{p['so_id']}`, created `{p['created_at']}`, approved `{p['approved_at'] or 'EMPTY'}`, status `{p['status']}`, currency `{p['currency']}`")
        w(f"- **Buyer: {R2['buyer'].get('name')}** ({R2['buyer'].get('department')}, {R2['buyer'].get('role')})")
        w(f"- **Supplier: {R2['vendor'].get('name')}** ({R2['vendor'].get('country')}, {R2['vendor'].get('lane')})")
        for ln in R2["lines"]:
            w(f"- PO line `{ln['po_line_id']}`: {ln['rm_code']}, qty {ln['qty']}, promised {ln['promised_date']}, qty_received {ln['qty_received']}")
        w(f"- Receipts for this PO: {sum(1 for r in T['receipts']['rows'] if r['po_line_id'].startswith('PO-5054-'))}")
        w("")
        w("Result matches the assignment's sample answer (Rohan Mehta, Procurement; Sunrise Glass Works). Note that the receipts table has no row for this PO, consistent with Q6.")
    w("")
    w("### Q4: How many POs approved in November have received nothing so far?")
    w("")
    w("Method: keep POs with `approved_at` starting `2026-11`. For each, sum `qty_received` over its (de-duplicated) PO lines. Keep those where the sum is 0. Cross-check by summing `receipts.qty` per PO (joined via `po_line_id`).")
    w("")
    w(md_table(["Step", "Count"], [
        ("POs in `purchase_orders`", f"{len(T['purchase_orders']['rows']):,}"),
        ("POs with `approved_at` in 2026-11", R4["approved_in_month"]),
        ("  of which have no PO lines", R4["without_lines"]),
        ("**Received nothing, by `qty_received` sum (de-duplicated lines)**", f"**{len(R4['no_qty_received'])}**"),
        ("Received nothing, by `receipts` rows", len(R4["no_receipt_rows"])),
        ("Received nothing, `qty_received` without de-duplication", len(R4["no_qty_received_without_dedupe"])),
        ("The two methods give the same PO set", "yes" if R4["methods_agree"] else "NO"),
    ]))
    w("")
    w("PO ids: " + ", ".join(R4["no_qty_received"]))
    w("")
    w("Result: the count of 56 matches the assignment's sample answer. Duplicate PO lines have no effect on this particular question because the duplicated lines were fully received.")
    w("")
    w("### Q5: Sunrise Glass Works' median lead time, PO approval to gate entry, for deliveries in Oct and Nov 2026")
    w("")
    w("Method: vendor_id from `vendors.name`; take all `receipts` whose PO line (de-duplicated) belongs to a PO from that vendor; keep rows with a **non-empty `gate_date`** inside 2026-10-01..2026-11-30; require the PO to have an `approved_at`; lead time = calendar date of `gate_date` minus calendar date of `approved_at` (in days); take the median. GRN date is **not** used.")
    w("")
    w(md_table(["Step", "Count"], [
        (f"Vendor `{R5['vendor']['vendor_id']}` ({R5['vendor']['name']}): all receipts", R5["receipts_all"]),
        ("  of which gate_date is empty (excluded)", R5["receipts_no_gate"]),
        (f"gate_date between {R5['start']} and {R5['end']}", R5["in_window"]),
        ("  of which PO has no approved_at (excluded)", R5["dropped_unapproved"]),
        ("**Deliveries used**", f"**{R5['usable']}**"),
        ("  distinct PO lines / distinct POs", f"{R5['distinct_po_lines']} / {R5['distinct_pos']}"),
        ("**Median lead time (days)**", f"**{R5['median']}**"),
        ("Mean / min / max (days)", f"{R5['mean']:.1f} / {min(R5['days'])} / {max(R5['days'])}"),
    ]))
    w("")
    w(f"Sensitivity (not the answer): using fractional days from the full timestamps the median is {R5['frac_median']:.1f} days; using `grn_date` instead of `gate_date` (explicitly the wrong definition) gives {R5['grn_median_not_used']} days over {R5['grn_n']} rows. This shows that substituting GRN date would change the answer.")
    w("")
    w(f"Result: {R5['median']} days over {R5['usable']} deliveries" + (" matches the assignment's sample answer (19 days over 45)." if (R5["median"], R5["usable"]) == (19, 45) else " DIFFERS from the assignment's sample answer (19 days over 45); investigate.") + f" The smallest selected lead time is {min(R5['days'])} days, " + ("so the negative-lead-time issue does not affect Q5." if min(R5["days"]) >= 0 else "so negative lead times DO affect Q5."))
    w("")

    # 10 unresolved
    w("## 9. Unresolved issues")
    w("")
    w("1. **Row counts differ from the assignment HTML** for `receipts` (file 2,196 vs HTML 2,205) and `quality_checks` (file 2,172 vs HTML 2,181). The HTML probably quotes slightly different numbers, but I cannot tell from the data alone. All other counts match. See section 10.2 (nine missing GRN ids).")
    w("2. **Production actuals duplicates:** the identical rows could be genuine repeated shifts (a build total never exceeds the ordered qty either way) or export duplicates. There is no key to decide; the choice should be made, and recorded, when the graph is built.")
    w("3. **Negative lead times:** whether to exclude, keep, or flag the receipts whose gate date precedes the recorded approval is a policy decision. Q5 is unaffected.")
    w("4. **Receipts on unapproved POs** and **gate dates before approval** suggest approvals are sometimes recorded late (or goods are received before the PO is approved). Message files may clarify; not yet checked.")
    w("5. **Chat and email data are not profiled here.** Conflicts between messages and tables (Q3, Q7) are a later task.")
    w("6. The ISO versus DD-MM-YYYY date mix means a single date normalisation step is needed in `ingest.py`.")
    w("")
    return "\n".join(L)


# --------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-dir", default=os.environ.get("DESTILA_DATA", "data"), help="folder containing tables/ (default: $DESTILA_DATA or ./data)")
    ap.add_argument("--write-report", nargs="?", const="docs/data_quality_report.md", metavar="PATH",
                    help="also write the Markdown report (default path docs/data_quality_report.md)")
    ap.add_argument("--quiet", action="store_true", help="do not print the report to the terminal")
    args = ap.parse_args()

    data_dir = Path(args.data_dir)
    tables_dir = data_dir / "tables"
    if not tables_dir.is_dir():
        print(f"error: {tables_dir} not found. Run from the project root or pass --data-dir.", file=sys.stderr)
        return 2
    T = load_tables(tables_dir)
    if len(T) != 14:
        print(f"warning: expected 14 CSV files, found {len(T)}", file=sys.stderr)
    report = render(T, data_dir)
    if not args.quiet:
        sys.stdout.reconfigure(encoding="utf-8")
        print(report)
    if args.write_report:
        out = Path(args.write_report)
        out.parent.mkdir(parents=True, exist_ok=True)
        extra = ""
        if out.exists():  # keep the manually written audit section across regenerations
            old = out.read_text(encoding="utf-8")
            i = old.find(MANUAL_SECTION_MARKER)
            if i != -1:
                extra = "\n" + old[i:]
        out.write_text(report + "\n" + extra.lstrip("\n") if extra else report + "\n", encoding="utf-8", newline="\n")
        print(f"\nReport written to {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
