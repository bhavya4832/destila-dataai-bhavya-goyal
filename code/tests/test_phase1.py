"""Phase 1 validation. Run:  py -3.12 -m unittest discover -s code/tests -v   (from the project root)

Expected answers (Rohan Mehta, 56, 19 over 45 ...) appear ONLY in this file, as assertions.
Each graph answer is also compared with an independent recomputation from the raw CSVs that
uses only csv/statistics, and again on mutated copies of the data.
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import random
import re
import shutil
import statistics
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))
import kg_build  # noqa: E402
import kg_queries as Q  # noqa: E402
from kg_store import Graph  # noqa: E402

DATA = Path(os.environ.get("DESTILA_DATA", ROOT / "data")).resolve()
USING_ORIGINAL_DATA = DATA == (ROOT / "data").resolve()

DAY1_HASHES = {  # Day 1 handoff baseline (section 1.3)
    "bom.csv": "92e326b1977610b5f52bd14bb310f4099fe02112c9a6bed3dd45df9a60e9a94d",
    "customers.csv": "a1a7e9801f318de37c280fdf128c0e54d169dd5897d58f08e7305440fbbbc039",
    "inventory_snapshots.csv": "d66afcb238b9ed6b51f109b7bda7ae3c0b26b7fcb6e20fae8c4a4a185cd74430",
    "people.csv": "7e979648a5ade39b172c7322b92c402412208c1b84d634fd6c40369cf618a3f0",
    "production_actuals.csv": "dd79f57146b28d08fb3847d1d3333a343e5fd7cb9368915768fc90ee6a1c2e59",
    "production_plan.csv": "9e849a446f92e84209f26e32251e348ba96f033f9cad02664a88ae3e1734887e",
    "products.csv": "c9fa309ce54e1eeed4c12bb839fc4a9618cb2b217d54b9b046d31cb48284e898",
    "purchase_order_lines.csv": "54118cb53d45a939533c2de4179c0d077c4864dd787462ffcb8d56c75b6a08f9",
    "purchase_orders.csv": "a9dabb5552048ce84f604e505e9b1030ca9d505c697411636f603ea6b03b16f7",
    "quality_checks.csv": "c0a94ad408af97b3186863ddf05e72372ae4c270bc7899191a4a6e2318fc3f35",
    "receipts.csv": "2ae0f97b14bc6760f1e10f1c5e6c3f78b192f4cf80a04495b0d0d846624ee8ca",
    "sales_order_lines.csv": "cec9cc3c6c8f502aa940bf98dd63e8a15964157b99fba1bab27b01b71ebd8b0f",
    "sales_orders.csv": "c3d6c608db2ee043170ed8fe52224e8bbe82f320478b44d71a7db0881d48ca3f",
    "vendors.csv": "522058b06d96388c300035de6d947825b8ad2207338be33bf17ade8b1dbc2475",
}


# ----------------------------------------------------------------- independent calculation (csv only)
def raw(data_dir: Path, name: str) -> list[dict]:
    with open(data_dir / "tables" / name, "r", encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def d_(s: str):
    return datetime.strptime(s[:10], "%Y-%m-%d").date()


def indep_q2(data_dir, po_id):
    po = next(r for r in raw(data_dir, "purchase_orders.csv") if r["po_id"] == po_id)
    person = next(r for r in raw(data_dir, "people.csv") if r["person_id"] == po["buyer_id"])
    vendor = next(r for r in raw(data_dir, "vendors.csv") if r["vendor_id"] == po["vendor_id"])
    return person["name"], vendor["name"]


def indep_q4(data_dir, month):
    pos = {r["po_id"]: r for r in raw(data_dir, "purchase_orders.csv") if r["approved_at"].startswith(month)}
    lines = {}
    for r in raw(data_dir, "purchase_order_lines.csv"):
        lines[r["po_line_id"]] = r                      # de-duplicated by declared key
    by_qty = {p for p in pos if sum(int(l["qty_received"]) for l in lines.values() if l["po_id"] == p) == 0}
    line_po = {k: v["po_id"] for k, v in lines.items()}
    rc = {}
    for r in raw(data_dir, "receipts.csv"):
        po = line_po.get(r["po_line_id"])
        rc[po] = rc.get(po, 0) + int(r["qty"])
    by_receipts = {p for p in pos if rc.get(p, 0) == 0}
    nodedup = {p for p in pos
               if sum(int(r["qty_received"]) for r in raw(data_dir, "purchase_order_lines.csv") if r["po_id"] == p) == 0}
    assert by_qty == by_receipts == nodedup, "independent methods disagree (data issue)"
    return sorted(by_qty)


def indep_q5(data_dir, vendor_name, months, include_negative=False):
    vid = next(r["vendor_id"] for r in raw(data_dir, "vendors.csv") if r["name"].lower() == vendor_name.lower())
    po = {r["po_id"]: r for r in raw(data_dir, "purchase_orders.csv") if r["vendor_id"] == vid}
    line_po = {}
    for r in raw(data_dir, "purchase_order_lines.csv"):
        if r["po_id"] in po:
            line_po[r["po_line_id"]] = r["po_id"]
    vals = []
    for r in raw(data_dir, "receipts.csv"):
        p = line_po.get(r["po_line_id"])
        if p is None or not r["gate_date"] or r["gate_date"][:7] not in months or not po[p]["approved_at"]:
            continue
        lt = (d_(r["gate_date"]) - d_(po[p]["approved_at"])).days
        if lt < 0 and not include_negative:
            continue
        vals.append(lt)
    return vals


def np_type7(vals, p):
    xs = sorted(vals)
    n = len(xs)
    h = (n - 1) * p
    lo = int(h)
    hi = min(lo + 1, n - 1)
    return xs[lo] + (h - lo) * (xs[hi] - xs[lo])


def build_into(data_dir: Path, out_dir: Path) -> dict:
    rc = kg_build.main(["--data", str(data_dir), "--out", str(out_dir), "--no-hash-tree"])
    assert rc == 0, "build failed"
    return json.loads((out_dir / "build_report.json").read_text(encoding="utf-8"))


class Phase1Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="kg_test_"))
        cls.report = build_into(DATA, cls.tmp / "out")
        cls.g = Graph(cls.tmp / "out" / "graph.sqlite")

    @classmethod
    def tearDownClass(cls):
        cls.g.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)


class TestStructure(Phase1Base):
    def test_source_tables_unchanged(self):
        self.assertEqual(self.report["table_sha256_before"], self.report["table_sha256_after"])
        if USING_ORIGINAL_DATA:
            self.assertEqual(self.report["table_sha256_after"], DAY1_HASHES)

    def test_no_build_errors(self):
        self.assertEqual(self.report["errors"], [])
        self.assertEqual(self.report["validation_problems"], [])
        self.assertEqual(self.report["dangling_references"], [])

    def test_row_counts_match_raw_files(self):
        mapping = {"customers.csv": "Customer", "people.csv": "Person", "vendors.csv": "Vendor",
                   "products.csv": "Product", "bom.csv": "BomLine", "sales_orders.csv": "SalesOrder",
                   "sales_order_lines.csv": "SalesOrderLine", "production_plan.csv": "ProductionPlanLine",
                   "production_actuals.csv": "ProductionActual", "purchase_orders.csv": "PurchaseOrder",
                   "receipts.csv": "Receipt", "quality_checks.csv": "QualityCheck",
                   "inventory_snapshots.csv": "InventorySnapshot"}
        for f, cls in mapping.items():
            self.assertEqual(self.g.count_nodes(cls), len(raw(DATA, f)), f)
        lines = raw(DATA, "purchase_order_lines.csv")
        self.assertEqual(self.g.count_nodes("PurchaseOrderLine"), len({r["po_line_id"] for r in lines}))
        self.assertEqual(self.g.count_nodes("PlanVersion"), len({r["plan_version"] for r in raw(DATA, "production_plan.csv")}))

    def test_every_node_and_edge_has_source(self):
        for n in self.g.all_nodes():
            self.assertTrue(n["sources"], n["id"])
        for e in self.g.all_edges():
            self.assertTrue(e["sources"], (e["src"], e["rel"], e["dst"]))

    def test_cited_rows_reread_to_same_hash(self):
        rnd = random.Random(7)
        nodes = [n for n in self.g.all_nodes() if n["class"] != "SourceDocument"]
        for n in rnd.sample(nodes, 400):
            for s in n["sources"]:
                with open(DATA / "tables" / s["file"], "r", encoding="utf-8", newline="") as fh:
                    rd = csv.reader(fh)
                    for cells in rd:
                        if rd.line_num == s["row"]:
                            self.assertEqual(kg_build.cell_hash(cells), s["row_hash"], n["id"])
                            break
                    else:
                        self.fail(f"row {s['row']} not found for {n['id']}")

    @unittest.skipUnless(USING_ORIGINAL_DATA, "registry counts are for the delivered data")
    def test_day1_registry_counts(self):
        ft = self.report["flag_totals"]
        expected = {"NEG_LEAD_TIME": 193, "NO_GATE_DATE": 346, "RECEIPT_ON_UNAPPROVED_PO": 8, "GATE_AFTER_GRN": 6,
                    "RECEIPT_WITHOUT_QC": 24, "DUPLICATE_SOURCE_ROW": 5, "OVER_DELIVERED": 7, "PO_NOT_APPROVED": 65,
                    "IDENTICAL_REPEAT": 44, "PLAN_LINE_WITHOUT_ORDER_LINE": 4, "PLAN_LINE_FOR_CANCELLED_SO": 3,
                    "PLAN_DRAFT": 225, "BOM_PENDING": 32, "SO_CANCELLED": 5, "SO_DUE_BEFORE_CREATED": 2,
                    "DATE_FORMAT_DMY": 132, "FREE_STOCK": 120}
        for k, v in expected.items():
            self.assertEqual(ft.get(k), v, k)
        self.assertEqual(ft.get("PLAN_EXCEEDS_ORDER_QTY"), 4)  # 1 order line + its 3 final plan lines (1 pair)
        self.assertNotIn("REVISED_ROW", ft)
        self.assertEqual(self.g.count_nodes("PurchaseOrderLine"), 2159)
        self.assertEqual(self.g.count_nodes("ProductionActual"), 325)
        gaps = self.report["known_gaps"]["receipts.csv"]
        self.assertEqual(len(gaps), 9)
        self.assertEqual(gaps, self.report["known_gaps"]["quality_checks.csv"])

    @unittest.skipUnless(USING_ORIGINAL_DATA, "registry counts are for the delivered data")
    def test_lead_time_status_partition(self):
        from collections import Counter
        c = Counter(r["props"]["lead_time_status"] for r in self.g.nodes("Receipt"))
        self.assertEqual(sum(c.values()), 2196)
        self.assertEqual(dict(c), {"no_gate_date": 346, "po_not_approved": 7,
                                   "negative_gate_before_approval": 193, "same_day": 19, "valid": 1631})

    def test_plan_status_and_bom_status_first_class(self):
        for v in self.g.nodes("PlanVersion"):
            self.assertIn(v["props"]["plan_status"], ("final", "draft"))
        for p in self.g.nodes("ProductionPlanLine"):
            self.assertIn(p["props"]["plan_status"], ("final", "draft"))
            self.assertEqual(("PLAN_DRAFT" in p["dq_flags"]), p["props"]["plan_status"] == "draft")
        pending = [b for b in self.g.nodes("BomLine") if b["props"]["bom_status"] == "pending"]
        self.assertTrue(all("BOM_PENDING" in b["dq_flags"] for b in pending))
        self.assertEqual(len(pending), self.report["flag_totals"].get("BOM_PENDING", 0))

    def test_derived_values_do_not_overwrite_source_values(self):
        r = self.g.find("Receipt", "GRN-00002")
        self.assertEqual(r["props"]["gate_date"], "2026-10-02")
        self.assertIn("lead_time_days", r["props"]["_derived"])

    def test_orphan_plan_lines_are_kept_not_matched(self):
        orphans = [p for p in self.g.nodes("ProductionPlanLine") if "PLAN_LINE_WITHOUT_ORDER_LINE" in p["dq_flags"]]
        for p in orphans:
            self.assertEqual(self.g.out(p["id"], "MATCHES_SO_LINE"), [])
            self.assertTrue(self.g.out(p["id"], "FOR_ORDER"))


class TestQuestions(Phase1Base):
    def test_q2_sample(self):
        r = Q.po_parties(self.g, "PO-5054")
        self.assertEqual((r["buyer"][0]["name"], r["supplier"][0]["name"]), ("Rohan Mehta", "Sunrise Glass Works"))
        self.assertEqual(r["buyer"][0]["role"], "Buyer")
        self.assertTrue(r["po_sources"][0]["row"])

    def test_q2_matches_independent_join_on_random_pos(self):
        pos = [r["po_id"] for r in raw(DATA, "purchase_orders.csv")]
        for po in random.Random(3).sample(pos, 25):
            r = Q.po_parties(self.g, po)
            self.assertEqual((r["buyer"][0]["name"], r["supplier"][0]["name"]), indep_q2(DATA, po), po)

    def test_q2_unknown_po_is_not_invented(self):
        self.assertFalse(Q.po_parties(self.g, "PO-0000")["found"])

    def test_q4_sample(self):
        r = Q.pos_approved_in_month_with_nothing_received(self.g, "2026-11")
        self.assertEqual(r["count"], 56)
        self.assertEqual(r["po_ids"], indep_q4(DATA, "2026-11"))

    def test_q4_every_month_matches_independent(self):
        months = sorted({r["approved_at"][:7] for r in raw(DATA, "purchase_orders.csv") if r["approved_at"]})
        self.assertGreaterEqual(len(months), 5)
        for m in months:
            self.assertEqual(Q.pos_approved_in_month_with_nothing_received(self.g, m)["po_ids"], indep_q4(DATA, m), m)

    def test_q4_derived_property_agrees_with_line_sum(self):
        for po in self.g.nodes("PurchaseOrder"):
            lines = self.g.out(po["id"], "HAS_LINE")
            self.assertEqual(po["props"]["received_nothing"], sum(l["props"]["qty_received"] for l in lines) == 0)

    def test_q5_sample(self):
        r = Q.vendor_lead_time_stats(self.g, "Sunrise Glass Works", ["2026-10", "2026-11"])
        self.assertEqual((r["median_days"], r["n_used"]), (19, 45))
        self.assertIn("grn_date never used", r["definition"])
        self.assertEqual(r["excluded"]["negative"], 0)

    def test_q5_every_vendor_and_window_matches_independent(self):
        windows = [["2026-10", "2026-11"], ["2026-09"], ["2026-08", "2026-09", "2026-10", "2026-11", "2026-12"]]
        for v in raw(DATA, "vendors.csv"):
            for w in windows:
                for inc in (False, True):
                    vals = indep_q5(DATA, v["name"], set(w), inc)
                    r = Q.vendor_lead_time_stats(self.g, v["name"], w, include_negative=inc)
                    self.assertEqual(r["n_used"], len(vals), (v["name"], w, inc))
                    if vals:
                        self.assertAlmostEqual(r["median_days"], statistics.median(vals), places=9)
                        self.assertAlmostEqual(r["p90_days"], np_type7(vals, 0.9), places=9)

    def test_q5_exclusions_are_disclosed(self):
        r = Q.vendor_lead_time_stats(self.g, "Shenzhen Brightway PCB", ["2026-10", "2026-11"])
        self.assertGreater(r["excluded"]["negative"], 0)
        r2 = Q.vendor_lead_time_stats(self.g, "Shenzhen Brightway PCB", ["2026-10", "2026-11"], include_negative=True)
        self.assertEqual(r2["n_used"], r["n_used"] + r["excluded"]["negative"])


class TestNoHardcoding(unittest.TestCase):
    def test_source_files_contain_no_expected_answers(self):
        for name in ("kg_build.py", "kg_queries.py", "kg_store.py"):
            text = (ROOT / "code" / name).read_text(encoding="utf-8")
            for lit in ("PO-5054", "Rohan", "Sunrise", "Pearl River"):
                self.assertNotIn(lit, text, f"{lit} in {name}")
        q = (ROOT / "code" / "kg_queries.py").read_text(encoding="utf-8")
        self.assertIsNone(re.search(r"\b(56|19|45)\b", q), "expected-answer number literal in kg_queries.py")

    def test_percentile_function(self):
        self.assertEqual(Q.percentile([1, 2, 3, 4], 0.5), 2.5)
        self.assertEqual(Q.percentile([5], 0.9), 5)
        self.assertIsNone(Q.percentile([], 0.5))
        self.assertAlmostEqual(Q.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 0.9), np_type7(list(range(1, 11)), 0.9))


class TestMutatedData(unittest.TestCase):
    """Change the CSVs; graph answers must change exactly as an independent recomputation says."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="kg_mut_"))
        shutil.copytree(DATA / "tables", cls.tmp / "data" / "tables")
        tdir = cls.tmp / "data" / "tables"

        def rewrite(name, fn):
            rows = raw(cls.tmp / "data", name)
            fields = list(rows[0].keys())
            rows = fn(rows)
            with open(tdir / name, "w", encoding="utf-8", newline="") as fh:
                w = csv.DictWriter(fh, fieldnames=fields, lineterminator="\n")
                w.writeheader()
                w.writerows(rows)

        pos = raw(cls.tmp / "data", "purchase_orders.csv")
        cls.po_changed = pos[0]["po_id"]
        cls.old_buyer = pos[0]["buyer_id"]
        people = [p["person_id"] for p in raw(cls.tmp / "data", "people.csv")]
        cls.new_buyer = next(p for p in people if p != cls.old_buyer)
        nov_zero = indep_q4(cls.tmp / "data", "2026-11")
        cls.moved_po = nov_zero[0]
        sun = next(r["vendor_id"] for r in raw(DATA, "vendors.csv") if r["name"] == "Sunrise Glass Works")
        cls.vendor_name = "Sunrise Glass Works"

        def mutate_pos(rows):
            for r in rows:
                if r["po_id"] == cls.po_changed:
                    r["buyer_id"] = cls.new_buyer
                if r["po_id"] == cls.moved_po:
                    r["approved_at"] = "2026-10-15 10:00"
                if r["vendor_id"] == sun and r["approved_at"] and r["approved_at"][:7] == "2026-10":
                    r["approved_at"] = (datetime.strptime(r["approved_at"][:10], "%Y-%m-%d").replace(day=1)).strftime("%Y-%m-%d") + r["approved_at"][10:]
            return rows

        rewrite("purchase_orders.csv", mutate_pos)
        victim = next(r for r in raw(cls.tmp / "data", "receipts.csv") if r["gate_date"][:7] == "2026-10")
        rewrite("receipts.csv", lambda rows: [r for r in rows if r["receipt_id"] != victim["receipt_id"]])
        cls.report = build_into(cls.tmp / "data", cls.tmp / "out")
        cls.g = Graph(cls.tmp / "out" / "graph.sqlite")
        base = cls.tmp / "base"
        cls.base_report = build_into(DATA, base)
        cls.gb = Graph(base / "graph.sqlite")

    @classmethod
    def tearDownClass(cls):
        cls.g.close()
        cls.gb.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_q2_follows_the_mutation(self):
        r = Q.po_parties(self.g, self.po_changed)
        self.assertEqual(r["buyer"][0]["person_id"], self.new_buyer)
        self.assertEqual(r["buyer"][0]["name"], indep_q2(self.tmp / "data", self.po_changed)[0])
        self.assertNotEqual(Q.po_parties(self.gb, self.po_changed)["buyer"][0]["person_id"], self.new_buyer)

    def test_q4_follows_the_mutation(self):
        data = self.tmp / "data"
        mut = Q.pos_approved_in_month_with_nothing_received(self.g, "2026-11")["po_ids"]
        self.assertEqual(mut, indep_q4(data, "2026-11"))
        base = Q.pos_approved_in_month_with_nothing_received(self.gb, "2026-11")["po_ids"]
        self.assertNotEqual(mut, base)
        self.assertNotIn(self.moved_po, mut)

    def test_q5_follows_the_mutation(self):
        data = self.tmp / "data"
        w = ["2026-10", "2026-11"]
        vals = indep_q5(data, self.vendor_name, set(w))
        r = Q.vendor_lead_time_stats(self.g, self.vendor_name, w)
        self.assertEqual(r["n_used"], len(vals))
        self.assertAlmostEqual(r["median_days"], statistics.median(vals), places=9)
        rb = Q.vendor_lead_time_stats(self.gb, self.vendor_name, w)
        self.assertNotEqual((r["n_used"], r["median_days"]), (rb["n_used"], rb["median_days"]))

    def test_deleted_receipt_is_reported_as_a_gap_and_dangling_check(self):
        self.assertEqual(len(self.report["known_gaps"]["receipts.csv"]), len(self.base_report["known_gaps"]["receipts.csv"]) + 1)
        self.assertEqual(len(self.report["dangling_references"]), 1)  # its quality check now points at nothing


class TestAuditFixes(Phase1Base):
    """Regression tests for the four Phase 1 audit fixes."""

    # Fix 1: strict YYYY-MM
    def test_month_valid_inputs_accepted(self):
        for m in ("2026-01", "2026-11", "2026-12", "1999-09"):
            self.assertEqual(Q.validate_month(m), m)
        self.assertEqual(Q.pos_approved_in_month_with_nothing_received(self.g, "2026-11")["count"], 56)

    def test_month_invalid_inputs_rejected(self):
        bad = ["", "2026", "2026-1", "2026-", "2026-13", "2026-00", "2026-11-01", "26-11", "2026/11",
               " 2026-11", "2026-11 ", "2026-1x", "Nov 2026", None, 202611, ["2026-11"]]
        for m in bad:
            with self.assertRaises(ValueError, msg=repr(m)):
                Q.pos_approved_in_month_with_nothing_received(self.g, m)
            with self.assertRaises(ValueError, msg=repr(m)):
                Q.validate_month(m)

    def test_q5_months_validated_too(self):
        for w in ([], "2026-10", ["2026-1"], ["2026-10", ""], ["2026-13"]):
            with self.assertRaises(ValueError, msg=repr(w)):
                Q.vendor_lead_time_stats(self.g, "Sunrise Glass Works", w)

    # Fix 2: no-gate approximation, display rounding
    def test_q5_no_gate_approximation_matches_independent_count(self):
        windows = [["2026-10", "2026-11"], ["2026-09"], ["2026-12"]]
        total = 0
        for v in raw(DATA, "vendors.csv"):
            vpos = {p["po_id"] for p in raw(DATA, "purchase_orders.csv") if p["vendor_id"] == v["vendor_id"]}
            vlines = {l["po_line_id"] for l in raw(DATA, "purchase_order_lines.csv") if l["po_id"] in vpos}
            for w in windows:
                exp = sorted(r["receipt_id"] for r in raw(DATA, "receipts.csv")
                             if r["po_line_id"] in vlines and not r["gate_date"] and r["grn_date"][:7] in w)
                a = Q.vendor_lead_time_stats(self.g, v["name"], w)["no_gate_approximation"]
                self.assertEqual(a["receipt_ids"], exp, (v["name"], w))
                self.assertEqual(a["count"], len(exp))
                total += len(exp)
        self.assertGreater(total, 0, "test data should exercise at least one approximation")

    def test_q5_approximation_is_labelled_and_does_not_change_the_median(self):
        r = Q.vendor_lead_time_stats(self.g, "Sunrise Glass Works", ["2026-10", "2026-11"])
        self.assertIn("APPROXIMATION", r["no_gate_approximation"]["label"])
        self.assertIn("Not a confirmed gate-entry", r["no_gate_approximation"]["label"])
        self.assertEqual((r["median_days"], r["n_used"]), (19, 45))
        # approximation receipts are reported separately and never added to n_used
        self.assertEqual(r["n_used"], len(indep_q5(DATA, "Sunrise Glass Works", {"2026-10", "2026-11"})))

    def test_q5_display_rounding_does_not_alter_calculation(self):
        r = Q.vendor_lead_time_stats(self.g, "Sunrise Glass Works", ["2026-10", "2026-11"])
        vals = indep_q5(DATA, "Sunrise Glass Works", {"2026-10", "2026-11"})
        self.assertAlmostEqual(r["p90_days"], np_type7(vals, 0.9), places=12)  # unrounded value retained
        self.assertEqual(r["display"]["p90_days"], round(np_type7(vals, 0.9), 1))
        self.assertEqual(r["display"]["p90_days"], 55.8)
        self.assertEqual(r["display"]["median_days"], 19.0)

    # Fix 3: duplicate PO-line provenance on every edge
    def test_duplicate_po_line_edges_keep_all_source_rows_with_valid_hashes(self):
        counts = {}
        for r in raw(DATA, "purchase_order_lines.csv"):
            counts[r["po_line_id"]] = counts.get(r["po_line_id"], 0) + 1
        dups = [k for k, v in counts.items() if v > 1]
        self.assertTrue(dups)
        for lid in dups:
            n = self.g.find("PurchaseOrderLine", lid)
            node_rows = sorted(s["row"] for s in n["sources"])
            self.assertEqual(len(node_rows), counts[lid])
            edges = [e for e in self.g.edges_in(n["id"], "HAS_LINE")] + [e for e in self.g.edges_out(n["id"], "FOR_PRODUCT")]
            self.assertEqual(len(edges), 2)
            for e in edges:
                self.assertEqual(sorted(s["row"] for s in e["sources"]), node_rows, (lid, e["rel"]))
                for s in e["sources"]:
                    with open(DATA / "tables" / s["file"], "r", encoding="utf-8", newline="") as fh:
                        rd = csv.reader(fh)
                        for cells in rd:
                            if rd.line_num == s["row"]:
                                self.assertEqual(kg_build.cell_hash(cells), s["row_hash"], (lid, e["rel"], s["row"]))
                                break
                        else:
                            self.fail(f"row {s['row']} missing")

    # Fix 4: stale failure report
    def test_failed_report_cleared_only_by_successful_build(self):
        work = Path(tempfile.mkdtemp(prefix="kg_stale_"))
        try:
            shutil.copytree(DATA / "tables", work / "data" / "tables")
            out = work / "out"
            build_into(work / "data", out)
            failed = out / "build_report.failed.json"
            self.assertFalse(failed.exists())
            good = (out / "graph.sqlite").read_bytes()
            # make the next build fail: break a header
            vp = work / "data" / "tables" / "vendors.csv"
            orig = vp.read_text(encoding="utf-8")
            vp.write_text(orig.replace("vendor_id,name", "vendor_id,nombre", 1), encoding="utf-8")
            self.assertNotEqual(kg_build.main(["--data", str(work / "data"), "--out", str(out), "--no-hash-tree"]), 0)
            self.assertTrue(failed.exists(), "diagnostic must exist after a failed build")
            self.assertEqual((out / "graph.sqlite").read_bytes(), good, "last valid graph untouched")
            # a second failure keeps the diagnostic
            self.assertNotEqual(kg_build.main(["--data", str(work / "data"), "--out", str(out), "--no-hash-tree"]), 0)
            self.assertTrue(failed.exists())
            # repair and rebuild: diagnostic removed
            vp.write_text(orig, encoding="utf-8")
            self.assertEqual(kg_build.main(["--data", str(work / "data"), "--out", str(out), "--no-hash-tree"]), 0)
            self.assertFalse(failed.exists(), "stale failure report must be removed after success")
            self.assertTrue((out / "build_report.json").exists())
        finally:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
