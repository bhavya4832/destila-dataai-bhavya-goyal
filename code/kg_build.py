"""Phase 1 builder: the 14 CSV tables -> graph.sqlite (+ JSONL export + build report).

Standard library only, Python 3.11+. Source data is opened read-only and hashed before and after.
No expected answer is stored anywhere in this file. All counts are discovered from the data.

Usage:
    python code/kg_build.py [--data DIR] [--out DIR]
DIR defaults: data -> $DESTILA_DATA or ./data ; out -> ./outputs
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import platform
import re
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kg_store  # noqa: E402

BUILD_VERSION = "phase1-0.1"

# Expected headers: a file whose header differs is rejected (reported, not guessed).
TABLES: dict[str, list[str]] = {
    "customers.csv": ["customer_id", "name", "segment"],
    "people.csv": ["person_id", "name", "department", "role"],
    "vendors.csv": ["vendor_id", "name", "country", "lane"],
    "products.csv": ["product_code", "name", "type", "category", "uom"],
    "bom.csv": ["fg_code", "rm_code", "qty_per_fg", "bom_version", "bom_status"],
    "sales_orders.csv": ["so_id", "customer_id", "created_at", "due_date", "salesperson_id", "status"],
    "sales_order_lines.csv": ["so_line_id", "so_id", "fg_code", "qty", "unit_price"],
    "production_plan.csv": ["plan_line_id", "plan_version", "plan_status", "build_date", "so_id", "fg_code", "planned_qty"],
    "production_actuals.csv": ["build_date", "so_id", "fg_code", "built_qty"],
    "purchase_orders.csv": ["po_id", "vendor_id", "buyer_id", "so_id", "created_at", "approved_at", "currency", "status"],
    "purchase_order_lines.csv": ["po_line_id", "po_id", "rm_code", "qty", "unit_price", "promised_date", "qty_received"],
    "receipts.csv": ["receipt_id", "po_line_id", "gate_date", "grn_date", "qty"],
    "quality_checks.csv": ["receipt_id", "checked_at", "qty_passed", "qty_rejected", "checked_by"],
    "inventory_snapshots.csv": ["snapshot_date", "rm_code", "so_id", "qty_usable"],
}

# Row counts the assignment HTML declares (metadata only; used to report gaps, never to build).
ASSIGNMENT_DECLARED_ROWS = {
    "sales_orders.csv": 132, "sales_order_lines.csv": 281, "production_plan.csv": 825,
    "production_actuals.csv": 325, "products.csv": 90, "bom.csv": 285, "purchase_orders.csv": 1558,
    "purchase_order_lines.csv": 2164, "receipts.csv": 2205, "quality_checks.csv": 2181,
    "inventory_snapshots.csv": 14512, "customers.csv": 7, "vendors.csv": 32, "people.csv": 18,
}

EXPECTED_ID_PATTERN = {"receipts.csv": ("receipt_id", r"^GRN-(\d+)$"),
                       "quality_checks.csv": ("receipt_id", r"^GRN-(\d+)$")}


# --------------------------------------------------------------------------- helpers
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def cell_hash(cells: list[str]) -> str:
    return hashlib.sha256("\x1f".join(cells).encode("utf-8")).hexdigest()[:16]


def hash_tree(data_dir: Path) -> dict[str, str]:
    out = {}
    for p in sorted(data_dir.rglob("*")):
        if p.is_file():
            out[p.relative_to(data_dir).as_posix()] = sha256_file(p)
    return out


class Builder:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.nodes: dict[str, dict] = {}
        self.edges: dict[tuple, dict] = {}
        self.dangling: list[dict] = []
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.rows: dict[str, list[dict]] = {}   # file -> [{"row", "hash", "cells", "d"}]
        self.known_gaps: dict[str, list[str]] = {}

    # ---- graph primitives ------------------------------------------------
    def add_node(self, cls, key, props, sources, fact_class="SOURCE_FACT", flags=()):
        nid = f"{cls}:{key}"
        if nid in self.nodes:
            raise ValueError(f"duplicate node id {nid}")
        if not sources:
            raise ValueError(f"node {nid} has no source")
        self.nodes[nid] = {"id": nid, "class": cls, "key": key, "fact_class": fact_class,
                           "props": props, "sources": sources, "dq_flags": set(flags)}
        return self.nodes[nid]

    def add_edge(self, src, rel, dst, props, sources, fact_class="SOURCE_FACT"):
        if not sources:
            raise ValueError(f"edge {src} {rel} {dst} has no source")
        k = (src, rel, dst)
        if k in self.edges:
            return self.edges[k]
        self.edges[k] = {"src": src, "rel": rel, "dst": dst, "fact_class": fact_class,
                         "props": props, "sources": sources}
        return self.edges[k]

    def link(self, src_id, rel, dst_cls, dst_key, fk_column, row_src, extra=None):
        """Structural edge from a foreign key. Missing target -> recorded, never invented."""
        dst_id = f"{dst_cls}:{dst_key}"
        if dst_id not in self.nodes:
            self.dangling.append({"file": row_src["file"], "row": row_src["row"], "column": fk_column,
                                  "value": dst_key, "expected_class": dst_cls, "from": src_id})
            return None
        props = {"fk_column": fk_column}
        if extra:
            props.update(extra)
        return self.add_edge(src_id, rel, dst_id, props, [row_src])

    def flag(self, nid, name):
        self.nodes[nid]["dq_flags"].add(name)

    def derive(self, nid, prop, value, method_id, derived_from):
        n = self.nodes[nid]
        n["props"][prop] = value
        n["props"].setdefault("_derived", {})[prop] = {"method_id": method_id, "derived_from": derived_from}

    # ---- reading ----------------------------------------------------------
    def read_tables(self) -> dict[str, str]:
        tdir = self.data_dir / "tables"
        hashes = {}
        for fname, header in TABLES.items():
            p = tdir / fname
            if not p.exists():
                self.errors.append(f"missing table file: {fname}")
                self.rows[fname] = []
                continue
            hashes[fname] = sha256_file(p)
            recs = []
            with open(p, "r", encoding="utf-8", newline="") as fh:
                rd = csv.reader(fh)
                try:
                    got = next(rd)
                except StopIteration:
                    self.errors.append(f"{fname}: empty file")
                    self.rows[fname] = []
                    continue
                if got != header:
                    self.errors.append(f"{fname}: header {got} != expected {header}; file skipped")
                    self.rows[fname] = []
                    continue
                for cells in rd:
                    if not cells:
                        continue
                    if len(cells) != len(header):
                        self.errors.append(f"{fname} line {rd.line_num}: {len(cells)} cells, expected {len(header)}")
                        continue
                    recs.append({"row": rd.line_num, "hash": cell_hash(cells), "cells": cells,
                                 "d": {c: (v if v != "" else None) for c, v in zip(header, cells)}})
            self.rows[fname] = recs
        return hashes

    def src(self, fname, rec, pk, occ=1):
        return {"doc_id": f"tables/{fname}", "source_type": "csv", "file": fname, "row": rec["row"],
                "pk": pk, "row_hash": rec["hash"], "occurrence_index": occ}

    # ---- value parsing ------------------------------------------------------
    def date_iso(self, value, fmt_in, with_time, nid_for_flag=None, field=""):
        if value is None:
            return None
        try:
            dt = datetime.strptime(value, fmt_in)
        except ValueError:
            if nid_for_flag:
                self.flag(nid_for_flag, f"UNPARSEABLE_DATE:{field}")
            return None
        return dt.strftime("%Y-%m-%d %H:%M") if with_time else dt.strftime("%Y-%m-%d")

    def to_int(self, value, nid_for_flag=None, field=""):
        if value is None:
            return None
        try:
            return int(value)
        except ValueError:
            if nid_for_flag:
                self.flag(nid_for_flag, f"UNPARSEABLE_NUMBER:{field}")
            return None

    @staticmethod
    def money(value):
        return value  # kept as the exact source string; Decimal is applied where arithmetic is needed

    # ---- build ---------------------------------------------------------------
    def build(self):
        self._source_documents()
        # master data
        for r in self.rows["customers.csv"]:
            d = r["d"]
            self.add_node("Customer", d["customer_id"], {"customer_id": d["customer_id"], "name": d["name"],
                          "segment": d["segment"]}, [self.src("customers.csv", r, d["customer_id"])])
        for r in self.rows["people.csv"]:
            d = r["d"]
            self.add_node("Person", d["person_id"], {"person_id": d["person_id"], "name": d["name"],
                          "department": d["department"], "role": d["role"]},
                          [self.src("people.csv", r, d["person_id"])])
        for r in self.rows["vendors.csv"]:
            d = r["d"]
            self.add_node("Vendor", d["vendor_id"], {"vendor_id": d["vendor_id"], "name": d["name"],
                          "country": d["country"], "lane": d["lane"]}, [self.src("vendors.csv", r, d["vendor_id"])])
        for r in self.rows["products.csv"]:
            d = r["d"]
            self.add_node("Product", d["product_code"], {"product_code": d["product_code"], "name": d["name"],
                          "type": d["type"], "category": d["category"], "uom": d["uom"]},
                          [self.src("products.csv", r, d["product_code"])])
        # BOM
        for r in self.rows["bom.csv"]:
            d = r["d"]
            key = f"{d['fg_code']}::{d['rm_code']}"
            s = self.src("bom.csv", r, key)
            n = self.add_node("BomLine", key, {"bom_line_id": key, "qty_per_fg": int(d["qty_per_fg"]),
                              "bom_version": int(d["bom_version"]), "bom_status": d["bom_status"]}, [s])
            nid = n["id"]
            if d["bom_status"] == "pending":
                self.flag(nid, "BOM_PENDING")
            self.link(nid, "BOM_OF", "Product", d["fg_code"], "fg_code", s)
            self.link(nid, "COMPONENT", "Product", d["rm_code"], "rm_code", s, {"qty_per_fg": int(d["qty_per_fg"])})
        # sales
        for r in self.rows["sales_orders.csv"]:
            d = r["d"]
            s = self.src("sales_orders.csv", r, d["so_id"])
            n = self.add_node("SalesOrder", d["so_id"], {"so_id": d["so_id"], "created_at_raw": d["created_at"],
                              "due_date_raw": d["due_date"], "status": d["status"]}, [s],
                              flags=["DATE_FORMAT_DMY"])
            nid = n["id"]
            n["props"]["created_at"] = self.date_iso(d["created_at"], "%d-%m-%Y %H:%M", True, nid, "created_at")
            n["props"]["due_date"] = self.date_iso(d["due_date"], "%d-%m-%Y", False, nid, "due_date")
            if d["status"] == "cancelled":
                self.flag(nid, "SO_CANCELLED")
            ca, dd = n["props"]["created_at"], n["props"]["due_date"]
            if ca and dd and dd < ca[:10]:
                self.flag(nid, "SO_DUE_BEFORE_CREATED")
            self.link(nid, "PLACED_BY", "Customer", d["customer_id"], "customer_id", s)
            self.link(nid, "SOLD_BY", "Person", d["salesperson_id"], "salesperson_id", s)
        self.so_line_by_pair: dict[tuple, str] = {}
        pair_count = Counter()
        for r in self.rows["sales_order_lines.csv"]:
            d = r["d"]
            s = self.src("sales_order_lines.csv", r, d["so_line_id"])
            n = self.add_node("SalesOrderLine", d["so_line_id"], {"so_line_id": d["so_line_id"],
                              "qty": int(d["qty"]), "unit_price": self.money(d["unit_price"])}, [s])
            self.link(f"SalesOrder:{d['so_id']}", "HAS_LINE", "SalesOrderLine", d["so_line_id"], "so_id", s)
            self.link(n["id"], "FOR_PRODUCT", "Product", d["fg_code"], "fg_code", s)
            pair = (d["so_id"], d["fg_code"])
            pair_count[pair] += 1
            self.so_line_by_pair[pair] = n["id"]
        for pair, c in pair_count.items():
            if c > 1:
                self.warnings.append(f"(SO, FG) pair {pair} has {c} order lines; MATCHES_SO_LINE skipped for it")
                self.so_line_by_pair.pop(pair, None)
        # plan versions (discovered from the data)
        versions: dict[str, set] = defaultdict(set)
        for r in self.rows["production_plan.csv"]:
            versions[r["d"]["plan_version"]].add(r["d"]["plan_status"])
        first_row = {}
        for r in self.rows["production_plan.csv"]:
            first_row.setdefault(r["d"]["plan_version"], r)
        for v, statuses in sorted(versions.items()):
            if len(statuses) > 1:
                self.warnings.append(f"plan_version {v!r} has several statuses {sorted(statuses)}")
            self.add_node("PlanVersion", v, {"plan_version": v, "plan_status": sorted(statuses)[0] if len(statuses) == 1
                          else "mixed"}, [self.src("production_plan.csv", first_row[v], v)], fact_class="DERIVED_FACT")
        for r in self.rows["production_plan.csv"]:
            d = r["d"]
            s = self.src("production_plan.csv", r, d["plan_line_id"])
            n = self.add_node("ProductionPlanLine", d["plan_line_id"], {
                "plan_line_id": d["plan_line_id"], "build_date": d["build_date"],
                "planned_qty": int(d["planned_qty"]), "plan_status": d["plan_status"],
                "plan_version": d["plan_version"], "so_id": d["so_id"], "fg_code": d["fg_code"]}, [s])
            nid = n["id"]
            self.date_iso(d["build_date"], "%Y-%m-%d", False, nid, "build_date")
            if d["plan_status"] == "draft":
                self.flag(nid, "PLAN_DRAFT")
            self.link(nid, "IN_VERSION", "PlanVersion", d["plan_version"], "plan_version", s)
            self.link(nid, "FOR_PRODUCT", "Product", d["fg_code"], "fg_code", s)
            self.link(nid, "FOR_ORDER", "SalesOrder", d["so_id"], "so_id", s)
            self._match_so_line(nid, "ProductionPlanLine", d, s)
        # production actuals: one node per row, never merged
        grp = Counter(r["hash"] for r in self.rows["production_actuals.csv"])
        seen = Counter()
        for r in self.rows["production_actuals.csv"]:
            d = r["d"]
            seen[r["hash"]] += 1
            occ = seen[r["hash"]]
            key = f"{r['hash']}#{occ}"
            s = self.src("production_actuals.csv", r, key, occ)
            n = self.add_node("ProductionActual", key, {
                "build_date": d["build_date"], "built_qty": int(d["built_qty"]), "content_hash": r["hash"],
                "occurrence_index": occ, "identical_group_size": grp[r["hash"]],
                "is_repeat_of_identical_row": occ > 1, "so_id": d["so_id"], "fg_code": d["fg_code"]}, [s])
            if occ > 1:
                self.flag(n["id"], "IDENTICAL_REPEAT")
            self.link(n["id"], "FOR_PRODUCT", "Product", d["fg_code"], "fg_code", s)
            self.link(n["id"], "FOR_ORDER", "SalesOrder", d["so_id"], "so_id", s)
            self._match_so_line(n["id"], "ProductionActual", d, s)
        self._procurement()
        self._inventory()
        self._derive()

    def _match_so_line(self, nid, cls, d, s):
        tgt = self.so_line_by_pair.get((d["so_id"], d["fg_code"]))
        if tgt:
            self.add_edge(nid, "MATCHES_SO_LINE", tgt, {"match_key": f"{d['so_id']}+{d['fg_code']}",
                          "method_id": "MATCH_SO_LINE_v1", "derived_from": [nid, tgt]}, [s], fact_class="DERIVED_FACT")
        elif cls == "ProductionPlanLine":
            self.flag(nid, "PLAN_LINE_WITHOUT_ORDER_LINE")

    def _procurement(self):
        for r in self.rows["purchase_orders.csv"]:
            d = r["d"]
            s = self.src("purchase_orders.csv", r, d["po_id"])
            n = self.add_node("PurchaseOrder", d["po_id"], {"po_id": d["po_id"], "currency": d["currency"],
                              "status": d["status"]}, [s])
            nid = n["id"]
            n["props"]["created_at"] = self.date_iso(d["created_at"], "%Y-%m-%d %H:%M", True, nid, "created_at")
            n["props"]["approved_at"] = self.date_iso(d["approved_at"], "%Y-%m-%d %H:%M", True, nid, "approved_at")
            if d["approved_at"] is None:
                self.flag(nid, "PO_NOT_APPROVED")
            if (d["status"] == "approved") != (d["approved_at"] is not None):
                self.flag(nid, "STATUS_APPROVAL_MISMATCH")
            self.link(nid, "FROM_VENDOR", "Vendor", d["vendor_id"], "vendor_id", s)
            self.link(nid, "BUYER", "Person", d["buyer_id"], "buyer_id", s)
            self.link(nid, "FOR_ORDER", "SalesOrder", d["so_id"], "so_id", s)
        # PO lines: de-duplicate by declared key BEFORE anything joins receipts
        groups: dict[str, list[dict]] = {}
        for r in self.rows["purchase_order_lines.csv"]:
            groups.setdefault(r["d"]["po_line_id"], []).append(r)
        for lid, recs in groups.items():
            first = recs[0]
            d = first["d"]
            srcs = [self.src("purchase_order_lines.csv", x, lid, i + 1) for i, x in enumerate(recs)]
            n = self.add_node("PurchaseOrderLine", lid, {
                "po_line_id": lid, "po_id": d["po_id"], "rm_code": d["rm_code"], "qty": int(d["qty"]),
                "unit_price": self.money(d["unit_price"]), "promised_date": d["promised_date"],
                "qty_received": int(d["qty_received"]), "source_row_count": len(recs)}, srcs)
            nid = n["id"]
            self.date_iso(d["promised_date"], "%Y-%m-%d", False, nid, "promised_date")
            if len(recs) > 1:
                self.flag(nid, "DUPLICATE_SOURCE_ROW")
                differing = [x for x in recs[1:] if x["d"] != d]
                if differing:  # same id, different values: a revision, not a repeat; both kept
                    self.flag(nid, "REVISED_ROW")
                    n["props"]["revisions"] = [x["d"] for x in differing]
            fp = self.link(nid, "FOR_PRODUCT", "Product", d["rm_code"], "rm_code", srcs[0])
            if fp is not None:
                fp["sources"] = list(srcs)  # every original CSV row supports this edge, as for HAS_LINE
            if f"PurchaseOrder:{d['po_id']}" in self.nodes:
                self.add_edge(f"PurchaseOrder:{d['po_id']}", "HAS_LINE", nid, {"fk_column": "po_id"}, srcs)
            else:
                self.dangling.append({"file": "purchase_order_lines.csv", "row": first["row"], "column": "po_id",
                                      "value": d["po_id"], "expected_class": "PurchaseOrder", "from": nid})
        for r in self.rows["receipts.csv"]:
            d = r["d"]
            s = self.src("receipts.csv", r, d["receipt_id"])
            n = self.add_node("Receipt", d["receipt_id"], {"receipt_id": d["receipt_id"], "qty": int(d["qty"])}, [s])
            nid = n["id"]
            n["props"]["gate_date"] = self.date_iso(d["gate_date"], "%Y-%m-%d", False, nid, "gate_date")
            n["props"]["grn_date"] = self.date_iso(d["grn_date"], "%Y-%m-%d", False, nid, "grn_date")
            self.link(nid, "AGAINST_LINE", "PurchaseOrderLine", d["po_line_id"], "po_line_id", s)
        for r in self.rows["quality_checks.csv"]:
            d = r["d"]
            s = self.src("quality_checks.csv", r, d["receipt_id"])
            n = self.add_node("QualityCheck", d["receipt_id"], {
                "receipt_id": d["receipt_id"], "qty_passed": int(d["qty_passed"]),
                "qty_rejected": int(d["qty_rejected"])}, [s])
            nid = n["id"]
            n["props"]["checked_at"] = self.date_iso(d["checked_at"], "%Y-%m-%d %H:%M", True, nid, "checked_at")
            self.link(nid, "INSPECTS", "Receipt", d["receipt_id"], "receipt_id", s)
            self.link(nid, "CHECKED_BY", "Person", d["checked_by"], "checked_by", s)

    def _inventory(self):
        grp = Counter(r["hash"] for r in self.rows["inventory_snapshots.csv"])
        seen = Counter()
        for r in self.rows["inventory_snapshots.csv"]:
            d = r["d"]
            seen[r["hash"]] += 1
            occ = seen[r["hash"]]
            key = f"{r['hash']}#{occ}"
            s = self.src("inventory_snapshots.csv", r, key, occ)
            free = d["so_id"] is None
            n = self.add_node("InventorySnapshot", key, {
                "snapshot_date": d["snapshot_date"], "qty_usable": int(d["qty_usable"]), "content_hash": r["hash"],
                "occurrence_index": occ, "is_free_stock": free,
                "alias_key": f"{d['snapshot_date']}::{d['rm_code']}::{d['so_id'] or 'FREE'}"}, [s])
            if free:
                self.flag(n["id"], "FREE_STOCK")
            self.link(n["id"], "FOR_PRODUCT", "Product", d["rm_code"], "rm_code", s)
            if not free:
                self.link(n["id"], "HELD_FOR", "SalesOrder", d["so_id"], "so_id", s)

    # ---- derived properties and flags --------------------------------------------
    def _derive(self):
        N = self.nodes
        # source documents: row counts and known gaps
        for fname in TABLES:
            doc = N.get(f"SourceDocument:tables/{fname}")
            if not doc:
                continue
            actual = len(self.rows.get(fname, []))
            doc["props"]["row_count_actual"] = actual
            doc["props"]["row_count_declared"] = ASSIGNMENT_DECLARED_ROWS.get(fname)
            if fname in EXPECTED_ID_PATTERN:
                col, pat = EXPECTED_ID_PATTERN[fname]
                nums, width = [], 0
                for rec in self.rows[fname]:
                    m = re.match(pat, rec["d"][col] or "")
                    if m:
                        nums.append(int(m.group(1)))
                        width = max(width, len(m.group(1)))
                present = set(nums)
                if fname == "quality_checks.csv":
                    # a receipt with no check is a normal state; a gap is an id absent from BOTH files
                    for rec in self.rows["receipts.csv"]:
                        m = re.match(pat, rec["d"]["receipt_id"] or "")
                        if m:
                            present.add(int(m.group(1)))
                gaps = [f"GRN-{i:0{width}d}" for i in range(1, (max(nums) if nums else 0) + 1) if i not in present]
                doc["props"]["known_gaps"] = gaps
                self.known_gaps[fname] = gaps
            else:
                doc["props"]["known_gaps"] = []
        # PO lines
        po_lines: dict[str, list[str]] = defaultdict(list)
        for n in [x for x in N.values() if x["class"] == "PurchaseOrderLine"]:
            p = n["props"]
            out = p["qty"] - p["qty_received"]
            self.derive(n["id"], "outstanding_qty", out, "OUTSTANDING_QTY_v1", [n["id"]])
            if out < 0:
                self.flag(n["id"], "OVER_DELIVERED")
            po_lines[p["po_id"]].append(n["id"])
        # POs
        for n in [x for x in N.values() if x["class"] == "PurchaseOrder"]:
            lines = [N[i] for i in po_lines.get(n["key"], [])]
            self.derive(n["id"], "is_approved", n["props"]["approved_at"] is not None, "IS_APPROVED_v1", [n["id"]])
            self.derive(n["id"], "received_nothing", sum(l["props"]["qty_received"] for l in lines) == 0,
                        "RECEIVED_NOTHING_v1", [l["id"] for l in lines])
            self.derive(n["id"], "has_outstanding", any(l["props"]["outstanding_qty"] > 0 for l in lines),
                        "OPEN_PO_v1", [l["id"] for l in lines])
        # receipts
        line_po = {n["key"]: n["props"]["po_id"] for n in N.values() if n["class"] == "PurchaseOrderLine"}
        qc_for = {n["key"] for n in N.values() if n["class"] == "QualityCheck"}
        recv_line = {}
        for (s_, rel, d_), e in self.edges.items():
            if rel == "AGAINST_LINE":
                recv_line[s_] = d_
        for n in [x for x in N.values() if x["class"] == "Receipt"]:
            p = n["props"]
            line_id = recv_line.get(n["id"])
            po_id = line_po.get(line_id.split(":", 1)[1]) if line_id else None
            po = N.get(f"PurchaseOrder:{po_id}") if po_id else None
            approved = po["props"]["approved_at"] if po else None
            gate = p["gate_date"]
            lt, status = None, None
            if gate is None:
                status = "no_gate_date"
                self.flag(n["id"], "NO_GATE_DATE")
            if po is not None and approved is None:
                self.flag(n["id"], "RECEIPT_ON_UNAPPROVED_PO")
                if status is None:
                    status = "po_not_approved"
            if po is None and status is None:
                status = "po_unresolved"
            if status is None:
                lt = (datetime.strptime(gate, "%Y-%m-%d").date() - datetime.strptime(approved[:10], "%Y-%m-%d").date()).days
                status = "negative_gate_before_approval" if lt < 0 else ("same_day" if lt == 0 else "valid")
                if lt < 0:
                    self.flag(n["id"], "NEG_LEAD_TIME")
            inputs = [n["id"]] + ([po["id"]] if po else [])
            self.derive(n["id"], "lead_time_days", lt, "OPERATIONAL_LEAD_TIME_v1", inputs)
            self.derive(n["id"], "lead_time_status", status, "OPERATIONAL_LEAD_TIME_v1", inputs)
            self.derive(n["id"], "gate_month", gate[:7] if gate else None, "GATE_MONTH_v1", [n["id"]])
            if gate and p["grn_date"] and gate > p["grn_date"]:
                self.flag(n["id"], "GATE_AFTER_GRN")
            if n["key"] not in qc_for:
                self.flag(n["id"], "RECEIPT_WITHOUT_QC")
        for n in [x for x in N.values() if x["class"] == "QualityCheck"]:
            tot = n["props"]["qty_passed"] + n["props"]["qty_rejected"]
            rr = None if tot == 0 else f"{n['props']['qty_rejected'] / tot:.6f}"
            self.derive(n["id"], "reject_rate", rr, "REJECT_RATE_v1", [n["id"]])
        # products: BOM status summary (FG only)
        by_fg: dict[str, set] = defaultdict(set)
        for n in N.values():
            if n["class"] == "BomLine":
                by_fg[n["key"].split("::", 1)[0]].add(n["props"]["bom_status"])
        for n in [x for x in N.values() if x["class"] == "Product"]:
            if n["props"]["type"] != "FG":
                continue
            st = by_fg.get(n["key"], set())
            summary = "none" if not st else (next(iter(st)) if len(st) == 1 else "mixed")
            self.derive(n["id"], "bom_status_summary", summary, "BOM_STATUS_SUMMARY_v1", [])
        # plan lines vs orders; roll-ups on order lines; plan versions
        plan = [x for x in N.values() if x["class"] == "ProductionPlanLine"]
        so_status = {n["key"]: n["props"]["status"] for n in N.values() if n["class"] == "SalesOrder"}
        for n in plan:
            if so_status.get(n["props"]["so_id"]) == "cancelled":
                self.flag(n["id"], "PLAN_LINE_FOR_CANCELLED_SO")
        planned = defaultdict(lambda: Counter())
        built_all, built_excl = Counter(), Counter()
        ids_by_line = defaultdict(list)
        match_of = {s_: d_ for (s_, rel, d_) in self.edges if rel == "MATCHES_SO_LINE"}
        for n in plan:
            tgt = match_of.get(n["id"])
            if tgt:
                planned[tgt][n["props"]["plan_status"]] += n["props"]["planned_qty"]
                ids_by_line[tgt].append(n["id"])
        for n in [x for x in N.values() if x["class"] == "ProductionActual"]:
            tgt = match_of.get(n["id"])
            if tgt:
                built_all[tgt] += n["props"]["built_qty"]
                if not n["props"]["is_repeat_of_identical_row"]:
                    built_excl[tgt] += n["props"]["built_qty"]
        for n in [x for x in N.values() if x["class"] == "SalesOrderLine"]:
            i = n["id"]
            self.derive(i, "planned_qty_final", planned[i]["final"], "PLAN_ROLLUP_v1", ids_by_line[i])
            self.derive(i, "planned_qty_draft", planned[i]["draft"], "PLAN_ROLLUP_v1", ids_by_line[i])
            self.derive(i, "built_qty_as_recorded", built_all[i], "BUILT_ROLLUP_v1", [])
            self.derive(i, "built_qty_excl_repeats", built_excl[i], "BUILT_ROLLUP_v1", [])
            if planned[i]["final"] > n["props"]["qty"]:
                self.flag(i, "PLAN_EXCEEDS_ORDER_QTY")
                for pid in ids_by_line[i]:
                    if N[pid]["props"]["plan_status"] == "final":
                        self.flag(pid, "PLAN_EXCEEDS_ORDER_QTY")
        pv_lines = defaultdict(list)
        for n in plan:
            pv_lines[n["props"]["plan_version"]].append(n)
        for n in [x for x in N.values() if x["class"] == "PlanVersion"]:
            ls = pv_lines[n["key"]]
            self.derive(n["id"], "line_count", len(ls), "PLAN_VERSION_TOTALS_v1", [])
            self.derive(n["id"], "planned_qty_total", sum(l["props"]["planned_qty"] for l in ls), "PLAN_VERSION_TOTALS_v1", [])

    def _source_documents(self):
        for fname in TABLES:
            if not (self.data_dir / "tables" / fname).exists():
                continue
            doc_id = f"tables/{fname}"
            self.add_node("SourceDocument", doc_id, {
                "doc_id": doc_id, "doc_type": "csv", "title": fname, "sha256": sha256_file(self.data_dir / "tables" / fname),
                "licence": None, "ingested_at": None},
                [{"doc_id": doc_id, "source_type": "file", "file": fname, "row": None, "pk": None}])

    # ---- validation ----------------------------------------------------------------
    def validate(self) -> list[str]:
        problems = []
        for n in self.nodes.values():
            if not n["sources"]:
                problems.append(f"node without source {n['id']}")
            for s in n["sources"]:
                if not s.get("doc_id") or not s.get("file"):
                    problems.append(f"incomplete source on {n['id']}")
        for e in self.edges.values():
            if e["src"] not in self.nodes or e["dst"] not in self.nodes:
                problems.append(f"edge with missing endpoint {e['src']} {e['rel']} {e['dst']}")
            if not e["sources"]:
                problems.append(f"edge without source {e['src']} {e['rel']} {e['dst']}")
        return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build the Phase 1 table graph.")
    ap.add_argument("--data", default=os.environ.get("DESTILA_DATA", "data"))
    ap.add_argument("--out", default="outputs")
    ap.add_argument("--no-hash-tree", action="store_true", help="skip hashing non-table files under data/")
    ap.add_argument("--with-messages", action="store_true",
                    help="after a successful build, run Phase 2 message ingestion into the new graph")
    ap.add_argument("--with-knowledge", action="store_true",
                    help="after the build (and the message ingestion if requested), run Phase 3 knowledge ingestion "
                         "(books and Odoo pages). If pdftotext is missing it stops with a message; earlier results stay.")
    args = ap.parse_args(argv)
    data_dir, out_dir = Path(args.data).resolve(), Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    t0 = time.perf_counter()

    before = hash_tree(data_dir) if not args.no_hash_tree else {}
    b = Builder(data_dir)
    table_hashes_before = b.read_tables()
    b.build()
    problems = b.validate()
    build_s = time.perf_counter() - t0

    after_tables = {f: sha256_file(data_dir / "tables" / f) for f in table_hashes_before}
    changed = [f for f in table_hashes_before if after_tables[f] != table_hashes_before[f]]
    after = hash_tree(data_dir) if not args.no_hash_tree else {}
    if before and before != after:
        problems.append("source tree hashes changed during the build")
    if changed:
        problems.append(f"source tables changed during the build: {changed}")

    node_counts = Counter(n["class"] for n in b.nodes.values())
    edge_counts = Counter(e["rel"] for e in b.edges.values())
    flag_counts: dict[str, Counter] = defaultdict(Counter)
    for n in b.nodes.values():
        for f in n["dq_flags"]:
            flag_counts[f][n["class"]] += 1
    report = {
        "build_version": BUILD_VERSION, "python": platform.python_version(),
        "data_dir": str(data_dir), "build_seconds": round(build_s, 3),
        "nodes_total": len(b.nodes), "edges_total": len(b.edges),
        "node_counts": dict(sorted(node_counts.items())), "edge_counts": dict(sorted(edge_counts.items())),
        "flag_counts": {f: dict(c) for f, c in sorted(flag_counts.items())},
        "flag_totals": {f: sum(c.values()) for f, c in sorted(flag_counts.items())},
        "known_gaps": b.known_gaps, "dangling_references": b.dangling,
        "errors": b.errors, "warnings": b.warnings, "validation_problems": problems,
        "table_sha256_before": table_hashes_before, "table_sha256_after": after_tables,
        "provenance_caveat": "sales_orders.csv and sales_order_lines.csv carry a later modification time than "
                             "the other files; owner confirms no edit; hashes match the Day 1 baseline.",
    }
    if problems or b.errors:
        (out_dir / "build_report.failed.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
        print("BUILD FAILED:", *problems, *b.errors, sep="\n  ", file=sys.stderr)
        return 1

    tmp = out_dir / "graph.sqlite.tmp"
    kg_store.write_graph(tmp, b.nodes.values(), b.edges.values(),
                         {"build_version": BUILD_VERSION, "python": platform.python_version(),
                          "node_counts": dict(node_counts), "edge_counts": dict(edge_counts)})
    os.replace(tmp, out_dir / "graph.sqlite")
    with open(out_dir / "graph_export.jsonl", "w", encoding="utf-8", newline="\n") as fh:
        for n in b.nodes.values():
            fh.write(json.dumps({"type": "node", **{**n, "dq_flags": sorted(n["dq_flags"])}}, ensure_ascii=False, sort_keys=True) + "\n")
        for e in b.edges.values():
            fh.write(json.dumps({"type": "edge", **e}, ensure_ascii=False, sort_keys=True) + "\n")
    if after:
        (out_dir / "source_hashes.json").write_text(json.dumps(after, indent=1, sort_keys=True), encoding="utf-8")
    report["total_seconds"] = round(time.perf_counter() - t0, 3)
    (out_dir / "build_report.json").write_text(json.dumps(report, indent=2, sort_keys=True), encoding="utf-8")
    stale = out_dir / "build_report.failed.json"  # only a successful build clears an old failure diagnostic
    if stale.exists():
        stale.unlink()
    print(f"built {len(b.nodes)} nodes, {len(b.edges)} edges in {report['total_seconds']}s -> {out_dir}")
    if args.with_messages:
        import ingest_messages
        rc = ingest_messages.run(data_dir, out_dir / "graph.sqlite", out_dir)
        if rc != 0:
            return rc
    if args.with_knowledge:
        import ingest_knowledge
        return ingest_knowledge.run(data_dir, out_dir / "graph.sqlite", out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
