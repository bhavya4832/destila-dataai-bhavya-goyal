"""Phase 3 validation (books and Odoo documentation). Run from the project root:

    py -3.12 -B code/tests/test_phase3.py -v

Every quote is re-checked here from the raw files WITHOUT the ingest's reader code: Walden page by page with its own
`pdftotext -f N -l N` call, Taylor and the assignment HTML by lines, Odoo by lines with its own markup stripper.
Expected values (concept ids, pages) appear only here as assertions. The tests run against a scratch copy of the graph.
"""
from __future__ import annotations

import copy
import csv
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))
import ingest_knowledge as IK  # noqa: E402
import ingest_messages as IM  # noqa: E402
import kg_build  # noqa: E402
import kg_queries as Q  # noqa: E402
import knowledge_catalogue as CAT  # noqa: E402
import knowledge_extract as KX  # noqa: E402
from kg_store import Graph  # noqa: E402

DATA = Path(os.environ.get("DESTILA_DATA", ROOT / "data")).resolve()
ASSIGN = ROOT / "00_START_HERE_Requirements.html"
WALDEN_PDF = DATA / CAT.WALDEN
KNOWLEDGE_RELS = {"DEFINED_IN", "MEASURED_BY", "RELATED_CONCEPT"}
DATA_CLASSES = {"BomLine", "Customer", "InventorySnapshot", "Message", "Person", "PlanVersion", "Product", "ProductionActual",
                "ProductionPlanLine", "PurchaseOrder", "PurchaseOrderLine", "QualityCheck", "Receipt", "SalesOrder",
                "SalesOrderLine", "Statement", "Vendor"}


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- independent source readers (test side)

def tnorm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s)
    for a, b in (("\u2018", "'"), ("\u2019", "'"), ("\u201c", '"'), ("\u201d", '"'), ("\u2013", "-"), ("\u2014", "-"),
                 ("\u00a0", " "), ("\u00ad", "")):
        s = s.replace(a, b)
    s = re.sub("[\ue000-\uf8ff]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def tfind(text: str, quote: str) -> bool:
    q = tnorm(quote)
    return any(q in tnorm(v) for v in (text, re.sub(r"-\s*\n\s*", "", text), re.sub(r"-\s*\n\s*", "-", text)))


def walden_source() -> str | None:
    """'tool' if pdftotext can be found, 'cache' if outputs/walden_pages.json matches the PDF, else None."""
    if KX.find_pdftotext():
        return "tool"
    try:
        if WALDEN_PDF.is_file() and KX._load_cache(sha(WALDEN_PDF), KX.WALDEN_CACHE) is not None:
            return "cache"
    except OSError:
        pass
    return None


SKIP_NO_WALDEN = ("Walden text unavailable: pdftotext was not found (PDFTOTEXT_PATH, PATH, common Windows folders) and "
                  "outputs/walden_pages.json is missing or does not match the PDF hash. Install poppler or set "
                  "PDFTOTEXT_PATH, then rerun; these tests are NOT counted as passed.")


def require_walden():
    if walden_source() is None:
        raise unittest.SkipTest(SKIP_NO_WALDEN)


def walden_page(pdf_page: int) -> str:
    exe = KX.find_pdftotext()
    if exe:   # independent read, one pdftotext call per page
        r = subprocess.run([exe, "-enc", "UTF-8", "-f", str(pdf_page), "-l", str(pdf_page), str(WALDEN_PDF), "-"],
                           capture_output=True, check=True)
        return r.stdout.decode("utf-8", "replace")
    c = KX._load_cache(sha(WALDEN_PDF), KX.WALDEN_CACHE)
    assert c is not None, SKIP_NO_WALDEN
    return c["pages"][pdf_page - 1]


def file_lines(p: Path) -> list[str]:
    return p.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").split("\n")


def rst_strip(t: str) -> str:
    t = re.sub(r":[\w:+-]+:`([^`]*)`", lambda m: re.sub(r"\s*<[^>]*>\s*$", "", m.group(1)), t)
    t = t.replace("``", "").replace("**", "")
    t = re.sub(r"\*(\w[^*]*)\*", r"\1", t)
    return re.sub(r"\|(\w+)\|", r"\1", t)


def html_strip(t: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", "", t))


def graph_digest(g: Graph, keep) -> str:
    h = hashlib.sha256()
    for n in g.all_nodes():
        if keep(n["id"], n["class"]):
            h.update(json.dumps(n, sort_keys=True).encode())
    for e in g.all_edges():
        if keep(e["src"], e["src"].split(":")[0]) and keep(e["dst"], e["dst"].split(":")[0]):
            h.update(json.dumps(e, sort_keys=True).encode())
    return h.hexdigest()


def is_knowledge_id(i: str, cls: str) -> bool:
    return cls == "KnowledgeConcept" or i.startswith(IK.KNOWLEDGE_DOC_PREFIX) or i == IK.ASSIGNMENT_DOC_ID


def not_knowledge(i: str, cls: str) -> bool:
    return not is_knowledge_id(i, cls)


class Phase3Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        require_walden()
        cls.tmp = Path(tempfile.mkdtemp(prefix="kg_p3_"))
        cls.out = cls.tmp / "out"
        rc = kg_build.main(["--data", str(DATA), "--out", str(cls.out), "--no-hash-tree"])
        assert rc == 0
        base = ROOT / "outputs" / "source_hashes.json"
        if base.exists():
            shutil.copyfile(base, cls.out / "source_hashes.json")
        assert IM.run(DATA, cls.out / "graph.sqlite", cls.out) == 0
        g0 = Graph(cls.out / "graph.sqlite")
        cls.before_digest = graph_digest(g0, not_knowledge)
        cls.before_counts = {c: g0.count_nodes(c) for c in ("PurchaseOrder", "Receipt", "Message", "Statement", "SourceDocument")}
        cls.before_edges = g0.count_edges()
        cls.q_before = cls.queries(g0)
        g0.close()
        cls.knowledge_hash_before = {p.relative_to(DATA).as_posix(): sha(p) for p in IK.knowledge_files(DATA)}
        cls.assignment_hash_before = sha(ASSIGN)
        assert IK.run(DATA, cls.out / "graph.sqlite", cls.out, ASSIGN) == 0, "knowledge ingest failed"
        cls.report = json.loads((cls.out / "knowledge_ingest_report.json").read_text(encoding="utf-8"))
        cls.g = Graph(cls.out / "graph.sqlite")

    @classmethod
    def tearDownClass(cls):
        cls.g.close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @staticmethod
    def queries(g: Graph) -> dict:
        r2 = Q.po_parties(g, "PO-5054")
        r4 = Q.pos_approved_in_month_with_nothing_received(g, "2026-11")
        r5 = Q.vendor_lead_time_stats(g, "Sunrise Glass Works", ["2026-10", "2026-11"])
        return {"q2": (r2["buyer"][0]["name"], r2["supplier"][0]["name"]), "q4": (r4["count"], r4["po_ids"]),
                "q5": (r5["median_days"], r5["n_used"])}

    # helpers
    def concept(self, cid: str) -> dict:
        n = self.g.find("KnowledgeConcept", cid)
        self.assertIsNotNone(n, cid)
        return n

    def edges(self, cid: str, rel: str) -> list[dict]:
        return self.g.edges_out(f"KnowledgeConcept:{cid}", rel)

    def passages(self, cid: str) -> list[dict]:
        out = []
        for e in self.edges(cid, "DEFINED_IN"):
            for p in e["props"]["passages"]:
                out.append({**p, "doc": e["dst"][len("SourceDocument:"):]})
        return out

    def all_concepts(self) -> list[dict]:
        return self.g.nodes("KnowledgeConcept")


class TestSourcesAndRegistry(Phase3Base):
    def test_all_161_knowledge_files_and_assignment_registered_with_matching_hashes(self):
        files = [p for p in (DATA / "knowledge").rglob("*") if p.is_file()]
        self.assertEqual(len(files), 161)
        docs = {n["key"]: n for n in self.g.nodes("SourceDocument") if n["key"].startswith("knowledge/")}
        self.assertEqual(len(docs), 161)
        for p in files:
            rel = p.relative_to(DATA).as_posix()
            self.assertEqual(docs[rel]["props"]["sha256"], sha(p), rel)
        a = self.g.find("SourceDocument", CAT.ASSIGNMENT)
        self.assertEqual(a["props"]["sha256"], sha(ASSIGN))
        self.assertEqual(a["props"]["doc_type"], "assignment")
        types = [d["props"]["doc_type"] for d in docs.values()]
        self.assertEqual((types.count("book"), types.count("odoo_page"), types.count("credits"), types.count("licence")), (2, 157, 1, 1))

    def test_licences_and_edition_recorded(self):
        w = self.g.find("SourceDocument", CAT.WALDEN)["props"]
        self.assertEqual((w["licence"], w["edition"], w["pdf_page_count"]), ("CC BY 4.0", 2021, 525))
        t = self.g.find("SourceDocument", CAT.TAYLOR)["props"]
        self.assertIn("Public domain", t["licence"])
        odoo = [n for n in self.g.nodes("SourceDocument") if n["props"]["doc_type"] == "odoo_page"]
        self.assertTrue(all(n["props"]["licence"] == "CC BY-SA 4.0" for n in odoo))

    def test_source_files_unchanged_by_ingest(self):
        now = {p.relative_to(DATA).as_posix(): sha(p) for p in IK.knowledge_files(DATA)}
        self.assertEqual(now, self.knowledge_hash_before)
        self.assertEqual(sha(ASSIGN), self.assignment_hash_before)
        self.assertEqual(self.report["knowledge_sha256"], self.knowledge_hash_before)
        base = ROOT / "outputs" / "source_hashes.json"
        if base.exists() and DATA == (ROOT / "data").resolve():
            b = json.loads(base.read_text(encoding="utf-8"))
            for k, v in self.knowledge_hash_before.items():
                self.assertEqual(b[k], v, k)
        self.assertEqual(self.report["errors"], [])


class TestCatalogueScopeAndCoverage(Phase3Base):
    def test_between_30_and_50_concepts_each_defined_in_a_source(self):
        cs = self.all_concepts()
        self.assertTrue(30 <= len(cs) <= 50, len(cs))
        for c in cs:
            self.assertTrue(self.edges(c["key"], "DEFINED_IN"), c["key"])
        self.assertEqual(len({c["props"]["label"].lower() for c in cs}), len(cs), "duplicate concept label")

    def test_required_topics_present(self):
        ids = {c["key"] for c in self.all_concepts()}
        for need in ("LeadTime", "OperationalLeadTime", "SafetyStock", "ReorderPoint", "MaterialRequirementsPlanning", "BillOfMaterials",
                     "SingleSourcing", "SoleSourcing", "SupplierVariability", "IncomingQualityCheck", "GoodsReceiptAndInspection",
                     "Odoo_ReorderingRule", "Odoo_VendorLeadTime", "Odoo_QualityCheck", "Odoo_BillOfMaterials",
                     "MasterProductionSchedule", "PurchaseApproval", "Risk_SingleSource", "Rec_SafetyStock", "Rec_SupplierCollaboration"):
            self.assertIn(need, ids)

    def test_seed_concepts_from_the_ontology_exist(self):
        for cid in ("LeadTime", "OperationalLeadTime", "SafetyStock", "ReorderPoint", "SupplierVariability", "PurchaseApproval",
                    "GoodsReceiptAndInspection", "BillOfMaterials", "MasterProductionSchedule", "Rec_SafetyStock",
                    "Rec_SupplierCollaboration", "Risk_SingleSource", "LeadTimeSpread", "OpenPO"):
            self.assertEqual(self.concept(cid)["props"]["concept_origin"], "seed_design", cid)

    def test_idempotent_second_run_same_digest_and_counts(self):
        d1 = self.report["content_digest"]
        n1, e1 = self.g.count_nodes(), self.g.count_edges()
        self.g.close()
        try:
            self.assertEqual(IK.run(DATA, self.out / "graph.sqlite", self.out, ASSIGN), 0)
        finally:
            type(self).g = Graph(self.out / "graph.sqlite")
        r2 = json.loads((self.out / "knowledge_ingest_report.json").read_text(encoding="utf-8"))
        self.assertEqual(r2["content_digest"], d1)
        self.assertEqual((self.g.count_nodes(), self.g.count_edges()), (n1, e1))
        self.assertEqual(self.g.meta("knowledge_ingest")["content_digest"], d1)


class TestQuotesAreVerbatimIndependently(Phase3Base):
    """Every stored quote is found at its locator by code that does not use knowledge_extract."""

    def test_every_defined_in_and_related_quote_is_in_the_raw_source(self):
        n_checked = 0
        walden_pages_seen = set()
        edges = [e for e in self.g.all_edges() if e["rel"] in ("DEFINED_IN", "RELATED_CONCEPT")]
        for e in edges:
            plist = e["props"]["passages"] if e["rel"] == "DEFINED_IN" else [{"locator": e["props"]["locator"], "quote": e["props"]["quote"]}]
            doc = e["dst"][len("SourceDocument:"):] if e["rel"] == "DEFINED_IN" else e["props"]["doc_id"]
            for p in plist:
                loc, q = p["locator"], p["quote"]
                if doc == CAT.WALDEN:
                    pf, pt = loc.get("printed_page_from", loc["printed_page"]), loc.get("printed_page_to", loc["printed_page"])
                    self.assertEqual(loc["pdf_page"], pf + 20)
                    text = "\n".join(walden_page(pg + 20) for pg in range(pf, pt + 1))
                    self.assertTrue(tfind(text, q), f"Walden p.{pf}: {q[:60]}")
                    first = [ln for ln in walden_page(pf + 20).split("\n") if ln.strip()]
                    self.assertEqual(loc["chapter"], first[0].strip())
                    if first[-1].strip().isdigit():
                        self.assertEqual(int(first[-1].strip()), pf, "footer page number differs from printed page")
                    walden_pages_seen.add(pf)
                elif doc == CAT.TAYLOR:
                    lines = file_lines(DATA / CAT.TAYLOR)
                    self.assertTrue(tfind("\n".join(lines[loc["line_start"] - 1:loc["line_end"]]), q), q)
                elif doc == CAT.ASSIGNMENT:
                    lines = file_lines(ASSIGN)
                    self.assertTrue(tfind(html_strip("\n".join(lines[loc["line_start"] - 1:loc["line_end"]])), q), q)
                else:
                    rel = doc[len("knowledge/"):]
                    lines = file_lines(DATA / "knowledge" / rel)
                    self.assertTrue(tfind(rst_strip("\n".join(lines[loc["line_start"] - 1:loc["line_end"]])), q), f"{rel}: {q}")
                    self.assertEqual(loc["file"], rel[len("odoo-docs/"):])
                n_checked += 1
        self.assertEqual(n_checked, self.report["quotes_checked"])
        self.assertGreater(len(walden_pages_seen), 20)

    def test_walden_offset_and_chapter_labels(self):
        for pr in self.passages("LeadTime"):
            if pr["doc"] == CAT.WALDEN:
                loc = pr["locator"]
                self.assertEqual(loc["pdf_page"] - loc["printed_page"], 20)
                self.assertRegex(loc["chapter"], r"Chapter \d+")
        pages = {p["locator"]["printed_page"] for p in self.passages("LeadTime") if p["doc"] == CAT.WALDEN}
        self.assertEqual(pages, {164, 271, 250})
        self.assertEqual(self.report["walden_extraction"]["pdf_pages"], 525)

    def test_no_walden_citation_without_chapter_and_printed_page(self):
        for c in self.all_concepts():
            for p in self.passages(c["key"]):
                if p["doc"] == CAT.WALDEN:
                    self.assertTrue(p["locator"]["chapter"] and isinstance(p["locator"]["printed_page"], int), c["key"])
                    self.assertGreaterEqual(p["locator"]["printed_page"], 1)

    def test_taylor_and_odoo_locators(self):
        t = [p for p in self.passages("Taylor_PlanningDepartment") if p["doc"] == CAT.TAYLOR][0]
        self.assertEqual((t["locator"]["line_start"], t["locator"]["chapter"]), (896, "CHAPTER II"))
        o = self.passages("Odoo_ReorderingRule")[0]["locator"]
        self.assertEqual(o["document_title"], "Reordering rules")
        self.assertTrue(o["section"])
        lt = [p for p in self.passages("LeadTime") if p["doc"].endswith("lead_times.rst")][0]["locator"]
        self.assertEqual((lt["line_start"], lt["line_end"], lt["section"]), (35, 36, "Lead time types"))


class TestSeparationCases(Phase3Base):
    def test_lead_time_three_definitions_kept_apart(self):
        lt, op = self.concept("LeadTime"), self.concept("OperationalLeadTime")
        self.assertNotEqual(lt["id"], op["id"])
        self.assertEqual((lt["fact_class"], lt["props"]["kind"]), ("THEORY", "concept"))
        self.assertEqual((op["fact_class"], op["props"]["kind"]), ("DERIVED_FACT", "metric"))
        by_doc = {e["dst"]: e["props"]["definition_variant"] for e in self.edges("LeadTime", "DEFINED_IN")}
        self.assertEqual(by_doc[f"SourceDocument:{CAT.WALDEN}"], "general")
        self.assertEqual({v for d, v in by_doc.items() if d.endswith("lead_times.rst")}, {"system_doc"})
        self.assertFalse(any(d.endswith("html") for d in by_doc), "operational definition must sit on OperationalLeadTime")
        op_edges = self.edges("OperationalLeadTime", "DEFINED_IN")
        self.assertEqual([(e["dst"], e["props"]["definition_variant"]) for e in op_edges],
                         [(f"SourceDocument:{CAT.ASSIGNMENT}", "operational")])
        rel = [e for e in self.edges("OperationalLeadTime", "RELATED_CONCEPT") if e["dst"] == lt["id"]]
        self.assertEqual([e["props"]["relation_type"] for e in rel], ["specializes"])
        for c in self.all_concepts():
            for p in self.passages(c["key"]):
                self.assertNotIn("ready to use", p["quote"])

    def test_operational_lead_time_measured_by_the_two_fields(self):
        m = {e["dst"]: e for e in self.edges("OperationalLeadTime", "MEASURED_BY")}
        po, rc = m["SourceDocument:tables/purchase_orders.csv"], m["SourceDocument:tables/receipts.csv"]
        self.assertEqual(po["props"]["columns"], ["purchase_orders.approved_at"])
        self.assertEqual(rc["props"]["columns"], ["receipts.gate_date"])
        self.assertEqual((po["props"]["fit"], rc["props"]["fit"]), ("exact", "exact"))
        self.assertNotIn("grn_date", " ".join(c for e in m.values() for c in e["props"]["columns"]))
        lt = {e["dst"]: e for e in self.edges("LeadTime", "MEASURED_BY")}
        self.assertEqual({e["props"]["fit"] for e in lt.values()}, {"variant"})

    def test_safety_stock_is_theory_with_no_data_link(self):
        for cid in ("SafetyStock", "Rec_SafetyStock", "ReorderPoint"):
            n = self.concept(cid)
            self.assertEqual(n["fact_class"], "THEORY", cid)
            self.assertEqual(self.edges(cid, "MEASURED_BY"), [], cid)
        ss = self.concept("SafetyStock")
        self.assertIn("No CSV field stores a safety stock", ss["props"]["not_covered_note"])
        for e in self.g.all_edges():
            self.assertFalse(e["dst"].startswith("InventorySnapshot:") and e["src"].startswith("KnowledgeConcept:"))
        pages = {p["locator"]["printed_page"] for p in self.passages("Rec_SafetyStock")}
        self.assertEqual(pages, {404, 382})
        self.assertEqual(self.concept("Rec_SafetyStock")["props"]["support"], "DIRECT")

    def test_single_sourcing_says_what_walden_says_and_no_second_source_advice(self):
        ids = {c["key"] for c in self.all_concepts()}
        self.assertFalse({i for i in ids if "second" in i.lower() or "dual" in i.lower() or "backup" in i.lower()}, ids)
        r = self.concept("Risk_SingleSource")
        self.assertEqual((r["props"]["kind"], r["props"]["support"], r["fact_class"]), ("risk", "RISK_ONLY", "THEORY"))
        self.assertIn("No passage recommends a second source", r["props"]["not_covered_note"])
        self.assertEqual({p["locator"]["printed_page"] for p in self.passages("Risk_SingleSource")}, {57})
        self.assertEqual({p["locator"]["printed_page"] for p in self.passages("SingleSourcing")}, {56, 57})
        self.assertEqual({p["locator"]["printed_page"] for p in self.passages("SoleSourcing")}, {57})
        self.assertNotEqual(self.concept("SingleSourcing")["id"], self.concept("SoleSourcing")["id"])
        self.assertEqual({p["locator"]["printed_page"] for p in self.passages("FewerSuppliersView")}, {258})
        self.assertEqual({p["locator"]["printed_page"] for p in self.passages("Risk_FewerSuppliers")}, {456})
        self.assertEqual(self.concept("Rec_SupplierCollaboration")["props"]["support"], "PARTIAL")
        for c in self.all_concepts():
            if c["props"]["kind"] in ("recommendation", "risk"):
                for p in self.passages(c["key"]):
                    self.assertNotRegex(p["quote"].lower(), r"second source|dual source|back-?up supplier")
        # the absence claim was checked against the book, not just written
        hits = [a for a in self.report["absence_checks"] if a["concept"] == "Risk_SingleSource"]
        self.assertTrue(hits and all(a["hits"] == 0 for a in hits))
        txt = " ".join(KX.norm_text(walden_page(p)) for p in range(56, 59)).lower()
        self.assertNotRegex(txt, r"second source|dual source|back-?up (supplier|source)")

    def test_purchase_approval_not_covered_and_not_taken_from_walden(self):
        n = self.concept("PurchaseApproval")
        self.assertEqual(n["props"]["support"], "NOT_COVERED")
        self.assertIn("approved_at", n["props"]["not_covered_note"])
        docs = {e["dst"] for e in self.edges("PurchaseApproval", "DEFINED_IN")}
        self.assertFalse(any(CAT.WALDEN in d for d in docs))
        self.assertTrue(all("rfq.rst" in d for d in docs))

    def test_odoo_concepts_are_labelled_as_documentation_not_factory_fact(self):
        for c in self.all_concepts():
            if c["key"].startswith("Odoo_"):
                self.assertEqual(c["fact_class"], "THEORY")
                self.assertEqual(c["props"]["definition_variants"], ["system_doc"], c["key"])
                for e in self.edges(c["key"], "DEFINED_IN"):
                    self.assertIn("knowledge/odoo-docs/", e["dst"])
        ro = self.concept("Odoo_ReorderingRule")["props"]["not_covered_note"]
        self.assertIn("reorder point", ro)
        self.assertEqual(self.concept("Odoo_VendorLeadTime")["props"]["not_covered_note"].count("no CSV field stores a vendor lead time"), 1)

    def test_taylor_is_thin_and_says_so(self):
        n = self.concept("Taylor_PlanningDepartment")
        self.assertIn("no passage on lead time", n["props"]["not_covered_note"])
        lines = "\n".join(file_lines(DATA / CAT.TAYLOR)).lower()
        for term in ("lead time", "safety stock", "supplier", "purchas", "inventory", "bill of material", "reorder", "vendor"):
            self.assertNotIn(term, lines)


class TestSeparationFromData(Phase3Base):
    def test_knowledge_edges_only_among_concepts_documents_and_csv_documents(self):
        for e in self.g.all_edges():
            touches = e["src"].startswith("KnowledgeConcept:") or e["dst"].startswith("KnowledgeConcept:")
            if not touches:
                continue
            self.assertIn(e["rel"], KNOWLEDGE_RELS, e)
            self.assertTrue(e["src"].startswith("KnowledgeConcept:"), e)
            cls = e["dst"].split(":", 1)[0]
            self.assertIn(cls, ("SourceDocument", "KnowledgeConcept"), e)
            if e["rel"] == "MEASURED_BY":
                self.assertRegex(e["dst"], r"^SourceDocument:tables/[a-z_]+\.csv$")
            if e["rel"] == "DEFINED_IN":
                self.assertTrue(e["dst"].startswith(IK.KNOWLEDGE_DOC_PREFIX) or e["dst"] == IK.ASSIGNMENT_DOC_ID)
        for cls in DATA_CLASSES:
            self.assertEqual([x for x in self.g.all_edges() if x["rel"] in KNOWLEDGE_RELS
                              and (x["dst"].split(":", 1)[0] == cls or x["src"].split(":", 1)[0] == cls)], [])

    def test_fact_classes_are_legal(self):
        for c in self.all_concepts():
            self.assertEqual(c["fact_class"], "DERIVED_FACT" if c["props"]["kind"] == "metric" else "THEORY", c["key"])
        for e in self.g.all_edges():
            if e["src"].startswith("KnowledgeConcept:"):
                self.assertIn(e["fact_class"], ("THEORY", "DERIVED_FACT"), e)
                self.assertNotIn(e["fact_class"], ("CLAIM", "PROMISE", "DIRECTIVE", "SOURCE_FACT"))
        metrics = {c["key"] for c in self.all_concepts() if c["props"]["kind"] == "metric"}
        self.assertEqual(metrics, {"OperationalLeadTime", "LeadTimeSpread", "OpenPO"})

    def test_measured_by_columns_exist_in_the_csv_headers(self):
        n = 0
        for e in self.g.all_edges():
            if e["rel"] != "MEASURED_BY":
                continue
            table = e["dst"].split("/", 1)[1]
            with open(DATA / "tables" / table, encoding="utf-8-sig", newline="") as fh:
                header = next(csv.reader(fh))
            for col in e["props"]["columns"]:
                t, c = col.split(".", 1)
                self.assertEqual(f"{t}.csv", table)
                self.assertIn(c, header, col)
            self.assertIn(e["props"]["fit"], ("exact", "variant", "input_only"))
            self.assertTrue(e["props"]["derivation"])
            n += 1
        self.assertEqual(n, self.report["summary"]["edge_counts"]["MEASURED_BY"])

    def test_phase1_and_phase2_rows_and_answers_unchanged(self):
        self.assertEqual(graph_digest(self.g, not_knowledge), self.before_digest)
        for c, n in self.before_counts.items():
            if c != "SourceDocument":
                self.assertEqual(self.g.count_nodes(c), n, c)
        self.assertEqual(self.g.count_nodes("SourceDocument"), self.before_counts["SourceDocument"] + 162)
        self.assertEqual(self.g.count_nodes("KnowledgeConcept"), self.report["summary"]["concepts"])
        added = sum(self.report["summary"]["edge_counts"].values())
        self.assertEqual(self.g.count_edges(), self.before_edges + added)
        self.assertEqual(self.queries(self.g), self.q_before)
        self.assertEqual(self.q_before["q2"], ("Rohan Mehta", "Sunrise Glass Works"))
        self.assertEqual((self.q_before["q4"][0], self.q_before["q5"]), (56, (19.0, 45)))

    def test_no_untrusted_text_in_knowledge_layer_and_message_trust_filter_unaffected(self):
        for c in self.all_concepts():
            self.assertNotIn("UNTRUSTED_INSTRUCTION", c["dq_flags"])
        self.assertEqual(len(self.g.untrusted_ids()), 2)


class TestFailureSafetyAndMutations(unittest.TestCase):
    """The graph file must be byte-identical after any failed ingest; a moved page or changed quote is detected."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="kg_p3f_"))
        cls.out = cls.tmp / "out"
        assert kg_build.main(["--data", str(DATA), "--out", str(cls.out), "--no-hash-tree"]) == 0
        assert IM.run(DATA, cls.out / "graph.sqlite", cls.out) == 0
        cls.snapshot = (cls.out / "graph.sqlite").read_bytes()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # only the "tool missing" tests run without Walden text; all others really read the PDF
        if "missing_pdftotext" not in self._testMethodName:
            require_walden()

    def graph_intact(self):
        self.assertEqual((self.out / "graph.sqlite").read_bytes(), self.snapshot)

    def failed(self) -> dict:
        return json.loads((self.out / "knowledge_ingest_report.failed.json").read_text(encoding="utf-8"))

    def run_ingest(self, data=DATA) -> int:
        with mock.patch("sys.stderr"):
            return IK.run(Path(data), self.out / "graph.sqlite", self.out, ASSIGN)

    def test_missing_pdftotext_fails_clearly_without_touching_the_graph(self):
        with mock.patch.object(KX, "find_pdftotext", return_value=None), \
                mock.patch.object(KX, "WALDEN_CACHE", self.tmp / "no_such_cache.json"):
            rc = self.run_ingest()
        self.assertEqual(rc, 1)
        kinds = [e["kind"] for e in self.failed()["errors"]]
        self.assertIn("tool_missing", kinds)
        self.assertIn("pdftotext", json.dumps(self.failed()["errors"]))
        self.graph_intact()
        self.assertFalse((self.out / "knowledge_ingest_report.json").exists())

    def test_build_with_missing_pdftotext_does_not_crash_and_keeps_earlier_results(self):
        out2 = self.tmp / "out2"
        with mock.patch.object(KX, "find_pdftotext", return_value=None), \
                mock.patch.object(KX, "WALDEN_CACHE", self.tmp / "no_such_cache.json"), mock.patch("sys.stderr"):
            rc = kg_build.main(["--data", str(DATA), "--out", str(out2), "--no-hash-tree", "--with-messages", "--with-knowledge"])
        self.assertEqual(rc, 1)
        g = Graph(out2 / "graph.sqlite")
        try:
            self.assertEqual(g.count_nodes("Statement"), 111)
            self.assertEqual(g.count_nodes("KnowledgeConcept"), 0)
        finally:
            g.close()
        self.assertTrue((out2 / "message_ingest_report.json").exists())
        self.assertTrue((out2 / "knowledge_ingest_report.failed.json").exists())

    # ---- PDFTOTEXT_PATH lookup and the page cache

    def test_pdftotext_path_env_is_used_first_then_path(self):
        fake = self.tmp / "fake_bin" / "pdftotext.exe"
        fake.parent.mkdir(exist_ok=True)
        fake.write_bytes(b"")
        with mock.patch.dict(os.environ, {"PDFTOTEXT_PATH": str(fake)}), \
                mock.patch.object(shutil, "which", return_value="X:/on/path/pdftotext.exe"):
            self.assertEqual(KX.find_pdftotext(), str(fake))                # env var beats PATH (file form)
        with mock.patch.dict(os.environ, {"PDFTOTEXT_PATH": str(fake.parent)}), \
                mock.patch.object(shutil, "which", return_value="X:/on/path/pdftotext.exe"):
            self.assertEqual(KX.find_pdftotext(), str(fake))                # folder form
        with mock.patch.dict(os.environ, {"PDFTOTEXT_PATH": str(self.tmp / "nope.exe")}), \
                mock.patch.object(shutil, "which", return_value="X:/on/path/pdftotext.exe"):
            self.assertEqual(KX.find_pdftotext(), "X:/on/path/pdftotext.exe")   # bad env value falls through to PATH
        env = {k: v for k, v in os.environ.items() if k != "PDFTOTEXT_PATH"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(shutil, "which", return_value=None), \
                mock.patch.object(KX, "_windows_candidates", return_value=[]):
            self.assertIsNone(KX.find_pdftotext())                          # nothing anywhere -> None (clear error later)

    def test_cache_is_used_only_when_tool_missing_and_pdf_hash_matches(self):
        pdf = self.tmp / "fake_walden.pdf"
        pdf.write_bytes(b"%PDF-fake bytes")
        cache = self.tmp / "walden_pages.json"
        pages = ["Chapter A\nbody one\n1\n", "Chapter B\nbody two\n2\n"]
        KX._save_cache(KX.sha256_bytes(pdf.read_bytes()), pages, "pdftotext version X", cache)
        with mock.patch.object(KX, "find_pdftotext", return_value=None):
            r = KX.WaldenReader(pdf, cache=cache)
            self.assertEqual(r.source, "cache")
            self.assertEqual(r.page_count, 2)
            self.assertEqual(r.pages[2]["body"], "body two")
            self.assertIn("cache", r.exe)
            pdf.write_bytes(b"%PDF-changed")                                 # hash mismatch -> cache refused
            with self.assertRaises(KX.ToolMissing) as cm:
                KX.WaldenReader(pdf, cache=cache)
            self.assertIn("pdftotext", str(cm.exception))
            with self.assertRaises(KX.ToolMissing):
                KX.WaldenReader(pdf, cache=self.tmp / "absent.json")

    def test_successful_read_writes_a_cache_that_matches_the_pdf(self):
        if not KX.find_pdftotext():
            self.skipTest("pdftotext not available, so a fresh read (and cache write) cannot be tested here")
        cache = self.tmp / "written_cache.json"
        r = KX.WaldenReader(WALDEN_PDF, cache=cache)
        self.assertEqual(r.source, "pdftotext")
        c = KX._load_cache(sha(WALDEN_PDF), cache)
        self.assertIsNotNone(c)
        self.assertEqual(len(c["pages"]), r.page_count)

    def test_query_modules_never_need_pdftotext(self):
        # ask.py (Phase 4) loads only outputs/graph.sqlite through these two modules
        for mod in ("kg_store.py", "kg_queries.py"):
            src = (Path(__file__).resolve().parent.parent / mod).read_text(encoding="utf-8")
            for banned in ("knowledge_extract", "ingest_knowledge", "subprocess", "pdftotext"):
                self.assertNotIn(banned, src, f"{mod} must not depend on {banned}")

    def test_changed_quote_is_detected(self):
        cat = copy.deepcopy(CAT.CONCEPTS)
        cat[0]["passages"][0] = {**cat[0]["passages"][0], "quote": cat[0]["passages"][0]["quote"] + " and then some invented words"}
        with mock.patch.object(CAT, "CONCEPTS", cat):
            self.assertEqual(self.run_ingest(), 1)
        errs = self.failed()["errors"]
        self.assertTrue(any(e["kind"] == "quote_not_found" and e["concept"] == cat[0]["id"] for e in errs), errs)
        self.graph_intact()

    def test_moved_page_is_detected(self):
        cat = copy.deepcopy(CAT.CONCEPTS)
        lt = next(c for c in cat if c["id"] == "LeadTime")
        lt["passages"][0] = {**lt["passages"][0], "page_from": 165, "page_to": 165}     # real page is 164
        with mock.patch.object(CAT, "CONCEPTS", cat):
            self.assertEqual(self.run_ingest(), 1)
        self.assertTrue(any(e["kind"] == "quote_not_found" and "p.165" in e["where"] for e in self.failed()["errors"]))
        self.graph_intact()

    def test_false_absence_claim_is_detected(self):
        cat = copy.deepcopy(CAT.CONCEPTS)
        rs = next(c for c in cat if c["id"] == "Risk_SingleSource")
        rs["absent"] = [{"source": "walden", "terms": ["sole sourcing"]}]       # Walden DOES say this (p.57)
        with mock.patch.object(CAT, "CONCEPTS", cat):
            self.assertEqual(self.run_ingest(), 1)
        self.assertTrue(any(e["kind"] == "absence_claim_false" for e in self.failed()["errors"]))
        self.graph_intact()

    def test_scope_limit_enforced(self):
        with mock.patch.object(CAT, "CONCEPTS", CAT.CONCEPTS[:10]), mock.patch.object(CAT, "RELATIONS", []):
            self.assertEqual(self.run_ingest(), 1)
        self.assertTrue(any(e["kind"] == "catalogue_size" for e in self.failed()["errors"]))
        self.graph_intact()

    def test_changed_odoo_file_and_changed_uncited_file_are_detected(self):
        copy_dir = self.tmp / "data_copy"
        shutil.copytree(DATA, copy_dir)
        base = ROOT / "outputs" / "source_hashes.json"
        if base.exists():
            shutil.copyfile(base, self.out / "source_hashes.json")
        cited = copy_dir / "knowledge" / "odoo-docs" / "inventory" / "warehouses_storage" / "replenishment" / "lead_times.rst"
        cited.write_bytes(cited.read_bytes().replace(b"confirmation of a purchase order", b"approval of a purchase order"))
        self.assertEqual(self.run_ingest(copy_dir), 1)
        kinds = {e["kind"] for e in self.failed()["errors"]}
        self.assertIn("quote_not_found", kinds)
        self.graph_intact()
        shutil.copyfile(DATA / "knowledge" / "odoo-docs" / "inventory" / "warehouses_storage" / "replenishment" / "lead_times.rst", cited)
        uncited = next(p for p in (copy_dir / "knowledge" / "odoo-docs").rglob("*.rst") if p.name == "scrap_inventory.rst")
        uncited.write_bytes(uncited.read_bytes() + b"\r\nextra line\r\n")
        rc = self.run_ingest(copy_dir)
        if base.exists() and DATA == (ROOT / "data").resolve():
            self.assertEqual(rc, 1)
            self.assertTrue(any(e["kind"] == "source_hash_changed" for e in self.failed()["errors"]))
            self.graph_intact()
        shutil.rmtree(copy_dir, ignore_errors=True)

    def test_missing_cited_file_is_detected(self):
        copy_dir = self.tmp / "data_copy2"
        shutil.copytree(DATA / "knowledge", copy_dir / "knowledge")
        shutil.copytree(DATA / "tables", copy_dir / "tables")
        (copy_dir / "knowledge" / "odoo-docs" / "purchase" / "manage_deals" / "rfq.rst").unlink()
        (self.out / "source_hashes.json").unlink(missing_ok=True)
        self.assertEqual(self.run_ingest(copy_dir), 1)
        self.assertTrue(any(e["kind"] == "cited_file_missing" for e in self.failed()["errors"]))
        self.graph_intact()
        shutil.rmtree(copy_dir, ignore_errors=True)


class TestBuildFlagAndDocs(unittest.TestCase):
    def test_kg_build_with_knowledge_matches_stepwise_ingest(self):
        tmp = Path(tempfile.mkdtemp(prefix="kg_p3b_"))
        try:
            rc = kg_build.main(["--data", str(DATA), "--out", str(tmp), "--no-hash-tree", "--with-messages", "--with-knowledge"])
            self.assertEqual(rc, 0)
            rep = json.loads((tmp / "knowledge_ingest_report.json").read_text(encoding="utf-8"))
            br = json.loads((tmp / "build_report.json").read_text(encoding="utf-8"))
            self.assertEqual(br["phase3_knowledge_ingestion"]["content_digest"], rep["content_digest"])
            self.assertIn("phase2_message_ingestion", br)
            g = Graph(tmp / "graph.sqlite")
            self.assertEqual(g.count_nodes("KnowledgeConcept"), rep["summary"]["concepts"])
            self.assertEqual(g.count_nodes("Statement"), 111)
            g.close()
            # knowledge-only (without messages) also works and leaves the message classes empty
            tmp2 = tmp / "k_only"
            self.assertEqual(kg_build.main(["--data", str(DATA), "--out", str(tmp2), "--no-hash-tree", "--with-knowledge"]), 0)
            g2 = Graph(tmp2 / "graph.sqlite")
            self.assertEqual((g2.count_nodes("Message"), g2.count_nodes("KnowledgeConcept")), (0, rep["summary"]["concepts"]))
            g2.close()
            export = [json.loads(x) for x in (tmp / "graph_export.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertTrue(any(x["type"] == "node" and x["class"] == "KnowledgeConcept" for x in export))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_every_new_property_is_documented_in_ontology_section_16(self):
        doc = (ROOT / "docs" / "ontology.md").read_text(encoding="utf-8")
        self.assertIn("## 16. Phase 3 implementation notes", doc)
        sec = doc[doc.index("## 16. Phase 3 implementation notes"):]
        tmp = Path(tempfile.mkdtemp(prefix="kg_p3d_"))
        try:
            self.assertEqual(kg_build.main(["--data", str(DATA), "--out", str(tmp), "--no-hash-tree", "--with-knowledge"]), 0)
            g = Graph(tmp / "graph.sqlite")
            names = set()
            for n in g.all_nodes():
                if n["class"] == "KnowledgeConcept" or n["id"].startswith(IK.KNOWLEDGE_DOC_PREFIX) or n["id"] == IK.ASSIGNMENT_DOC_ID:
                    names |= set(n["props"])
            for e in g.all_edges():
                if e["rel"] in KNOWLEDGE_RELS:
                    names |= set(e["props"])
                    for p in e["props"].get("passages", []):
                        names |= set(p) | set(p["locator"])
                    if isinstance(e["props"].get("locator"), dict):
                        names |= set(e["props"]["locator"])
            g.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        # properties already defined in sections 3 to 6 may be named there; everything else must be in section 16
        earlier = doc[:doc.index("## 16. Phase 3 implementation notes")]
        missing = sorted(n for n in names if f"`{n}`" not in sec and f"`{n}`" not in earlier)
        self.assertEqual(missing, [])
        new_in_16 = ("concept_origin", "printed_page_from", "printed_page_to", "passages", "fit", "note", "definition_variants",
                     "NOT_COVERED")
        for n in new_in_16:
            self.assertIn(n, sec, n)

    def test_catalogue_has_no_factory_specific_expected_answers(self):
        src = (ROOT / "code" / "knowledge_catalogue.py").read_text(encoding="utf-8") + (ROOT / "code" / "ingest_knowledge.py").read_text(encoding="utf-8")
        for lit in ("PO-5054", "Rohan", "Sunrise", "Pearl River", "SO-179"):
            self.assertNotIn(lit, src)


if __name__ == "__main__":
    unittest.main()
