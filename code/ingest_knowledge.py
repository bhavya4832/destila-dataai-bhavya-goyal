"""Phase 3: ingest data/knowledge/* into the existing graph.sqlite. Standard library only, Python 3.11+
(the one external program is `pdftotext`, used by subprocess; if it is missing the ingest stops with a clear message).

Pipeline (catalogue-driven, no model, nothing mined from free text):
  1. hash every knowledge file (161) and the assignment HTML; compare with outputs/source_hashes.json
  2. read Walden (pdftotext, printed pages), Taylor (lines), Odoo pages (lines), assignment HTML (lines)
  3. resolve every catalogue passage: the quote must be found at the stated page or lines, or the ingest fails
  4. check the catalogue's absence claims ("no source says X") by searching the sources
  5. build SourceDocument nodes (all files), KnowledgeConcept nodes, DEFINED_IN / RELATED_CONCEPT / MEASURED_BY edges
  6. run integrity checks, then replace every Phase-3 row in a COPY of graph.sqlite in one transaction and swap it in

The knowledge layer only ever holds THEORY (what a source says in general) and the design's metric definitions. It has no
edge to a Message, Statement, Receipt, PurchaseOrder, Vendor or any other data node. Phase 1 and Phase 2 rows are never
modified.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
import time
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kg_store  # noqa: E402
import knowledge_catalogue as CAT  # noqa: E402
import knowledge_extract as KX  # noqa: E402
from kg_build import sha256_file  # noqa: E402

INGEST_VERSION = "phase3-knowledge-1"
M_RESOLVE, M_ABSENT = "quote_resolve_v1", "absence_check_v1"
KNOWLEDGE_DOC_PREFIX = "SourceDocument:knowledge/"
ASSIGNMENT_DOC_ID = f"SourceDocument:{CAT.ASSIGNMENT}"
KNOWLEDGE_RELS = {"DEFINED_IN", "MEASURED_BY", "RELATED_CONCEPT"}
RELATION_TYPES = {"specializes", "informs", "mitigated_by", "risk_of"}
KINDS = {"concept", "metric", "recommendation", "risk"}
SUPPORTS = {None, "DIRECT", "PARTIAL", "RISK_ONLY", "NOT_COVERED"}
FITS = {"exact", "variant", "input_only"}
CONCEPT_MIN, CONCEPT_MAX = 30, 50
SEED_CONCEPTS = {"LeadTime", "OperationalLeadTime", "LeadTimeSpread", "OpenPO", "SafetyStock", "Rec_SafetyStock", "ReorderPoint",
                 "SupplierVariability", "Rec_SupplierCollaboration", "Risk_SingleSource", "PurchaseApproval",
                 "GoodsReceiptAndInspection", "BillOfMaterials", "MasterProductionSchedule"}
WALDEN_TITLE = "Introduction to Supply Chain and Operations Management: A Real World Perspective"


class KnowledgeIngestError(Exception):
    """One or more problems; the graph is not touched."""

    def __init__(self, errors: list[dict]):
        super().__init__(f"{len(errors)} problem(s)")
        self.errors = errors


# --------------------------------------------------------------------------- source documents

def knowledge_files(data_dir: Path) -> list[Path]:
    root = data_dir / "knowledge"
    return sorted(p for p in root.rglob("*") if p.is_file())


def rel_doc_id(data_dir: Path, p: Path) -> str:
    return p.relative_to(data_dir).as_posix()


def find_assignment(data_dir: Path, explicit: Path | None) -> Path | None:
    for c in ([explicit] if explicit else []) + [data_dir.parent / CAT.ASSIGNMENT, data_dir / CAT.ASSIGNMENT, Path.cwd() / CAT.ASSIGNMENT]:
        if c and Path(c).is_file():
            return Path(c)
    return None


def doc_node(acc: "Acc", doc_id: str, doc_type: str, title: str, sha: str, licence: str | None, **extra) -> None:
    props = {"doc_id": doc_id, "doc_type": doc_type, "title": title, "sha256": sha, "licence": licence,
             "row_count_actual": None, "row_count_declared": None, "known_gaps": [], "ingested_at": None}
    props.update(extra)
    acc.node("SourceDocument", doc_id, "SOURCE_FACT", props,
             [{"doc_id": doc_id, "file": doc_id, "source_type": "file", "line_start": None, "line_end": None}])


class Acc:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.edges: dict[tuple, dict] = {}

    def node(self, cls, key, fact_class, props, sources, flags=()):
        nid = f"{cls}:{key}"
        self.nodes[nid] = {"id": nid, "class": cls, "key": key, "fact_class": fact_class, "props": props,
                           "sources": sources, "dq_flags": set(flags)}
        return self.nodes[nid]

    def edge(self, src, rel, dst, fact_class, props, sources):
        self.edges[(src, rel, dst)] = {"src": src, "rel": rel, "dst": dst, "fact_class": fact_class,
                                       "props": props, "sources": sources}


# --------------------------------------------------------------------------- catalogue checks

def check_catalogue(errors: list[dict]) -> dict[str, dict]:
    by_id: dict[str, dict] = {}
    labels: dict[str, str] = {}
    for c in CAT.CONCEPTS:
        cid = c["id"]
        if cid in by_id:
            errors.append({"kind": "catalogue_duplicate_id", "concept": cid})
        by_id[cid] = c
        if c["label"].lower() in labels:
            errors.append({"kind": "catalogue_duplicate_label", "concept": cid, "other": labels[c["label"].lower()]})
        labels[c["label"].lower()] = cid
        if c["kind"] not in KINDS:
            errors.append({"kind": "catalogue_bad_kind", "concept": cid, "value": c["kind"]})
        if c.get("support") not in SUPPORTS:
            errors.append({"kind": "catalogue_bad_support", "concept": cid, "value": c.get("support")})
        if c["kind"] in ("recommendation", "risk") and not c.get("support"):
            errors.append({"kind": "catalogue_missing_support", "concept": cid})
        if c["kind"] == "metric" and not c.get("method"):
            errors.append({"kind": "catalogue_metric_without_method", "concept": cid})
        if not c.get("passages"):
            errors.append({"kind": "catalogue_concept_without_definition", "concept": cid})
        tables = [m["table"] for m in c.get("measured_by", [])]
        if len(tables) != len(set(tables)):
            errors.append({"kind": "catalogue_duplicate_measured_by_table", "concept": cid})
        for m in c.get("measured_by", []):
            if m["fit"] not in FITS:
                errors.append({"kind": "catalogue_bad_fit", "concept": cid, "value": m["fit"]})
    if not CONCEPT_MIN <= len(CAT.CONCEPTS) <= CONCEPT_MAX:
        errors.append({"kind": "catalogue_size", "detail": f"{len(CAT.CONCEPTS)} concepts; the approved scope is {CONCEPT_MIN} to {CONCEPT_MAX}"})
    seen = set()
    for src, rtype, dst, passage, _note in CAT.RELATIONS:
        if src not in by_id or dst not in by_id:
            errors.append({"kind": "catalogue_relation_unknown_concept", "src": src, "dst": dst})
        if rtype not in RELATION_TYPES:
            errors.append({"kind": "catalogue_bad_relation_type", "src": src, "dst": dst, "value": rtype})
        if (src, dst) in seen:
            errors.append({"kind": "catalogue_duplicate_relation", "src": src, "dst": dst})
        seen.add((src, dst))
    return by_id


# --------------------------------------------------------------------------- passage resolution

class Sources:
    def __init__(self, data_dir: Path, assignment: Path | None, errors: list[dict], report: dict):
        self.data_dir, self.errors, self.report = data_dir, errors, report
        self.walden = self.taylor = self.html = None
        self.odoo: dict[str, KX.RstDoc] = {}
        self.assignment = assignment
        wp = data_dir / CAT.WALDEN
        try:
            self.walden = KX.WaldenReader(wp)
        except KX.ToolMissing as e:
            errors.append({"kind": "tool_missing", "detail": str(e)})
        except OSError as e:
            errors.append({"kind": "file_unreadable", "file": CAT.WALDEN, "detail": str(e)})
        try:
            self.taylor = KX.TaylorReader(data_dir / CAT.TAYLOR)
        except (OSError, UnicodeDecodeError) as e:
            errors.append({"kind": "file_unreadable", "file": CAT.TAYLOR, "detail": f"{type(e).__name__}: {e}"})
        if assignment is None:
            errors.append({"kind": "assignment_html_missing",
                           "detail": f"{CAT.ASSIGNMENT} was not found next to the data folder; pass --assignment PATH"})
        else:
            self.html = KX.HtmlDoc(assignment, CAT.ASSIGNMENT)

    def odoo_doc(self, rel: str) -> KX.RstDoc | None:
        if rel not in self.odoo:
            p = self.data_dir / "knowledge" / "odoo-docs" / rel
            if not p.is_file():
                self.errors.append({"kind": "cited_file_missing", "file": f"knowledge/odoo-docs/{rel}"})
                return None
            try:
                self.odoo[rel] = KX.RstDoc(p, rel)
            except (OSError, UnicodeDecodeError) as e:
                self.errors.append({"kind": "file_unreadable", "file": rel, "detail": str(e)})
                return None
        return self.odoo[rel]

    def resolve(self, ps: dict, owner: str) -> dict | None:
        """Return {'doc_id','source_type','locator','quote','variant','label'} or None after recording an error."""
        try:
            if ps["src"] == "walden":
                if self.walden is None:
                    return None
                loc = self.walden.locate(ps["page_from"], ps["page_to"], ps["quote"])
                full = {"title": WALDEN_TITLE, "edition": 2021, **loc}
                stype = "book"
            elif ps["src"] == "taylor":
                if self.taylor is None:
                    return None
                full, stype = self.taylor.locate(ps["ls"], ps["le"], ps["quote"]), "book"
            elif ps["src"] == "odoo":
                d = self.odoo_doc(ps["file"])
                if d is None:
                    return None
                full, stype = d.locate(ps["ls"], ps["le"], ps["quote"]), "odoo"
            else:
                if self.html is None:
                    return None
                full, stype = self.html.locate(ps["ls"], ps["le"], ps["quote"]), "assignment"
        except KX.QuoteNotFound as e:
            self.errors.append({"kind": "quote_not_found", "concept": owner, "where": e.where, "quote": ps["quote"], "detail": e.detail})
            return None
        return {"doc_id": ps["doc"], "source_type": stype, "locator": full, "quote": ps["quote"],
                "variant": ps["variant"], "label": ps["label"]}


def check_absences(srcs: Sources, errors: list[dict]) -> list[dict]:
    """A catalogue note that says "no source says X" is only kept if X really has no hit. Hits fail the ingest."""
    results: list[dict] = []
    for c in CAT.CONCEPTS:
        for chk in c.get("absent", []):
            for term in chk["terms"]:
                rx = re.compile(term, re.I)
                hits = []
                if chk["source"] == "walden" and srcs.walden is not None:
                    for p in range(KX.WALDEN_FIRST_PDF_PAGE, srcs.walden.page_count + 1):
                        if rx.search(KX.norm_text(srcs.walden.pages[p]["body"])):
                            hits.append(p - KX.WALDEN_PAGE_OFFSET)
                elif chk["source"] == "taylor" and srcs.taylor is not None:
                    hits = [i for i, ln in enumerate(srcs.taylor.lines, start=1) if rx.search(KX.norm_text(ln))]
                elif chk["source"] == "odoo":
                    root = srcs.data_dir / "knowledge" / "odoo-docs"
                    files = chk.get("files") or sorted(p.relative_to(root).as_posix() for p in root.rglob("*.rst"))
                    for f in files:
                        d = srcs.odoo_doc(f) if chk.get("files") else None
                        lines = d.lines if d else KX.read_lines_utf8(root / f)
                        if any(rx.search(KX.norm_text(KX.rst_plain(ln))) for ln in lines):
                            hits.append(f)
                results.append({"concept": c["id"], "source": chk["source"], "term": term, "hits": len(hits),
                                "where": hits[:5], "scope": chk.get("files") or "whole source"})
                if hits:
                    errors.append({"kind": "absence_claim_false", "concept": c["id"], "source": chk["source"], "term": term,
                                   "hits": len(hits), "where": hits[:5]})
    return results


# --------------------------------------------------------------------------- building

def edge_source(r: dict) -> dict:
    return {"doc_id": r["doc_id"], "source_type": r["source_type"], **r["locator"], "quote": r["quote"]}


def build(data_dir: Path, graph_path: Path, assignment: Path | None, baseline: dict | None, errors: list[dict], report: dict) -> Acc | None:
    by_id = check_catalogue(errors)
    files = knowledge_files(data_dir)
    hashes_before = {rel_doc_id(data_dir, p): sha256_file(p) for p in files}
    report["knowledge_files"] = len(files)
    if baseline:
        for rel, h in hashes_before.items():
            if rel in baseline and baseline[rel] != h:
                errors.append({"kind": "source_hash_changed", "file": rel, "baseline": baseline[rel], "now": h})
        report["new_files_not_in_baseline"] = sorted(r for r in hashes_before if r not in baseline)
        report["baseline_files_missing_now"] = sorted(r for r in baseline if r.startswith("knowledge/") and r not in hashes_before)
        for r in report["baseline_files_missing_now"]:
            errors.append({"kind": "baseline_file_missing", "file": r})
    srcs = Sources(data_dir, assignment, errors, report)

    # ---- passages
    resolved: dict[str, list[dict]] = {}
    n_quotes = 0
    for c in CAT.CONCEPTS:
        resolved[c["id"]] = []
        for ps in c["passages"]:
            r = srcs.resolve(ps, c["id"])
            n_quotes += 1
            if r:
                resolved[c["id"]].append(r)
    rel_resolved: list[tuple] = []
    for src, rtype, dst, ps, note in CAT.RELATIONS:
        r = srcs.resolve(ps, f"{src}->{dst}")
        n_quotes += 1
        rel_resolved.append((src, rtype, dst, r, note))
    report["quotes_checked"] = n_quotes
    report["absence_checks"] = check_absences(srcs, errors)

    # ---- table columns exist
    table_cols: dict[str, list[str]] = {}
    for c in CAT.CONCEPTS:
        for m in c.get("measured_by", []):
            t = m["table"]
            if t not in table_cols:
                tp = data_dir / "tables" / f"{t}.csv"
                if not tp.is_file():
                    errors.append({"kind": "measured_by_table_missing", "concept": c["id"], "table": t})
                    table_cols[t] = []
                else:
                    with open(tp, encoding="utf-8-sig", newline="") as fh:
                        table_cols[t] = next(csv.reader(fh), [])
            for col in m["columns"]:
                if col.split(".", 1)[1] not in table_cols[t]:
                    errors.append({"kind": "measured_by_column_missing", "concept": c["id"], "column": col})
    g = kg_store.Graph(graph_path)
    try:
        for c in CAT.CONCEPTS:
            for m in c.get("measured_by", []):
                if g.node(f"SourceDocument:tables/{m['table']}.csv") is None:
                    errors.append({"kind": "measured_by_document_not_in_graph", "concept": c["id"], "table": m["table"]})
    finally:
        g.close()
    if errors:
        return None

    acc = Acc()
    # ---- SourceDocuments for all knowledge files
    odoo_titles = {}
    for p in files:
        rel = rel_doc_id(data_dir, p)
        did = rel
        sha = hashes_before[rel]
        size = p.stat().st_size
        if rel == CAT.WALDEN:
            w = srcs.walden
            doc_node(acc, did, "book", WALDEN_TITLE, sha, "CC BY 4.0", author="Joe Walden", edition=2021, size_bytes=size,
                     pdf_page_count=w.page_count, printed_page_rule="printed page = PDF page - 20 for PDF pages 21..525; "
                     "PDF pages 1..20 are front matter and are not cited")
        elif rel == CAT.TAYLOR:
            doc_node(acc, did, "book", srcs.taylor.title, sha, "Public domain (Project Gutenberg #6435)", author="Frederick W. Taylor",
                     edition="1911", size_bytes=size, line_count=len(srcs.taylor.lines),
                     locator_rule="no page numbers; physical line numbers of the .txt")
        elif rel.startswith("knowledge/odoo-docs/") and rel.endswith(".rst"):
            d = srcs.odoo_doc(rel[len("knowledge/odoo-docs/"):])
            doc_node(acc, did, "odoo_page", d.title, sha, "CC BY-SA 4.0", edition="Odoo 18", size_bytes=size,
                     line_count=len(d.lines), headings=len(d.headings))
        elif rel == "knowledge/CREDITS.md":
            doc_node(acc, did, "credits", "Credits and licences of the knowledge files", sha, None, size_bytes=size)
        elif rel == "knowledge/odoo-docs/LICENSE-CC-BY-SA-4.0.txt":
            doc_node(acc, did, "licence", "Creative Commons Attribution-ShareAlike 4.0 licence text", sha, "CC BY-SA 4.0", size_bytes=size)
        elif baseline and rel not in baseline:
            # A knowledge file added later (ingest.py). It is registered with its hash and title only: the catalogue is
            # hand-reviewed, so no concept is made from it and nothing is invented about its content.
            title, n_lines = p.name, None
            if p.suffix.lower() in (".md", ".txt", ".rst"):
                text = p.read_text(encoding="utf-8", errors="replace")
                n_lines = len(text.splitlines())
                first = next((ln.strip().lstrip("# ").strip() for ln in text.splitlines() if ln.strip()), "")
                title = first or p.name
            extra = {"size_bytes": size, "added_after_baseline": True}
            if n_lines is not None:
                extra["line_count"] = n_lines
            doc_node(acc, did, "added_document", title, sha, None, **extra)
            report.setdefault("added_knowledge_files", []).append(rel)
        else:
            errors.append({"kind": "unexpected_knowledge_file", "file": rel})
    if assignment is not None:
        m = re.search(r"<title>(.*?)</title>", assignment.read_text(encoding="utf-8"), re.S | re.I)
        doc_node(acc, CAT.ASSIGNMENT, "assignment", (m.group(1).strip() if m else CAT.ASSIGNMENT), sha256_file(assignment), None,
                 size_bytes=assignment.stat().st_size, line_count=len(srcs.html.lines))
    # ---- concepts
    cited_docs: Counter = Counter()
    for c in CAT.CONCEPTS:
        cid = c["id"]
        rs = resolved[cid]
        fact_class = "DERIVED_FACT" if c["kind"] == "metric" else "THEORY"
        props = {"concept_id": cid, "label": c["label"], "kind": c["kind"], "summary": c["summary"], "support": c.get("support"),
                 "not_covered_note": c.get("not_covered_note"), "method": c.get("method"),
                 "concept_origin": "seed_design" if cid in SEED_CONCEPTS else "extracted",
                 "definition_variants": sorted({r["variant"] for r in rs}), "passage_count": len(rs)}
        acc.node("KnowledgeConcept", cid, fact_class, props, [edge_source(r) for r in rs])
        by_doc: dict[str, list[dict]] = {}
        for r in rs:
            by_doc.setdefault(r["doc_id"], []).append(r)
        for doc, group in sorted(by_doc.items()):
            dst = f"SourceDocument:{doc}"
            if dst not in acc.nodes:
                errors.append({"kind": "defined_in_target_missing", "concept": cid, "doc": doc})
                continue
            cited_docs[doc] += 1
            first = group[0]
            labels = {r["label"] for r in group}
            passages = [{"locator": r["locator"], "quote": r["quote"], "definition_variant": r["variant"], "evidence_label": r["label"]} for r in group]
            acc.edge(f"KnowledgeConcept:{cid}", "DEFINED_IN", dst, fact_class,
                     {"locator": first["locator"], "quote": first["quote"], "definition_variant": first["variant"],
                      "evidence_label": "DIRECT" if "DIRECT" in labels else "PARTIAL", "passages": passages, "passage_count": len(passages)},
                     [edge_source(r) for r in group])
        for m in c.get("measured_by", []):
            dst = f"SourceDocument:tables/{m['table']}.csv"
            acc.edge(f"KnowledgeConcept:{cid}", "MEASURED_BY", dst, "DERIVED_FACT",
                     {"columns": m["columns"], "derivation": m["derivation"], "fit": m["fit"]},
                     [{"doc_id": f"tables/{m['table']}.csv", "source_type": "csv", "file": f"{m['table']}.csv", "columns": m["columns"]}])
    for src, rtype, dst, r, note in rel_resolved:
        s_fact = acc.nodes[f"KnowledgeConcept:{src}"]["fact_class"]
        props = {"relation_type": rtype, "locator": r["locator"], "quote": r["quote"], "evidence_label": r["label"],
                 "doc_id": r["doc_id"]}
        if note:
            props["note"] = note
        acc.edge(f"KnowledgeConcept:{src}", "RELATED_CONCEPT", f"KnowledgeConcept:{dst}", s_fact, props, [edge_source(r)])
    report["cited_documents"] = len(cited_docs)
    report["walden_extraction"] = {"text_source": srcs.walden.source,
                                   "note": ("Walden page text came from the cache outputs/walden_pages.json (pdftotext not available; "
                                            "PDF sha256 matched)" if srcs.walden.source == "cache" else "Walden page text read with pdftotext"),
                                   "pdf_sha256": srcs.walden.pdf_sha256, "tool": srcs.walden.exe, "tool_version": srcs.walden.tool_version, "pdf_pages": srcs.walden.page_count,
                                   "printed_page_rule": "printed = PDF - 20 (PDF pages 21..525)",
                                   "footer_disagreements": srcs.walden.footer_disagreements,
                                   "pages_with_unreadable_glyphs": srcs.walden.pages_with_bad_glyphs}
    report["odoo_pages_unmapped"] = sorted(n["props"]["doc_id"] for n in acc.nodes.values()
                                           if n["class"] == "SourceDocument" and n["props"]["doc_type"] == "odoo_page" and n["props"]["doc_id"] not in cited_docs)
    # source files must be unchanged by the run
    hashes_after = {rel_doc_id(data_dir, p): sha256_file(p) for p in knowledge_files(data_dir)}
    if hashes_after != hashes_before:
        errors.append({"kind": "source_changed_during_ingest"})
    report["knowledge_sha256"] = hashes_before
    errors += integrity(acc)
    return None if errors else acc


def integrity(acc: Acc) -> list[dict]:
    out: list[dict] = []
    for n in acc.nodes.values():
        if n["class"] == "KnowledgeConcept":
            want = "DERIVED_FACT" if n["props"]["kind"] == "metric" else "THEORY"
            if n["fact_class"] != want:
                out.append({"kind": "integrity_fact_class", "node": n["id"], "got": n["fact_class"], "want": want})
    for e in acc.edges.values():
        if e["rel"] not in KNOWLEDGE_RELS:
            out.append({"kind": "integrity_unknown_relationship", "edge": [e["src"], e["rel"], e["dst"]]})
        if not e["src"].startswith("KnowledgeConcept:") or e["src"] not in acc.nodes:
            out.append({"kind": "integrity_bad_source", "edge": [e["src"], e["rel"], e["dst"]]})
        if e["dst"] not in acc.nodes and not (e["rel"] == "MEASURED_BY" and e["dst"].startswith("SourceDocument:tables/")):
            out.append({"kind": "integrity_dangling_target", "edge": [e["src"], e["rel"], e["dst"]]})
        if e["rel"] in ("DEFINED_IN", "RELATED_CONCEPT") and not (e["props"].get("locator") and e["props"].get("quote")):
            out.append({"kind": "integrity_edge_without_locator_or_quote", "edge": [e["src"], e["rel"], e["dst"]]})
    return out


# --------------------------------------------------------------------------- persistence and report

def content_digest(acc: Acc) -> str:
    h = hashlib.sha256()
    for n in sorted(acc.nodes.values(), key=lambda x: x["id"]):
        h.update(kg_store._dumps({**n, "dq_flags": sorted(n["dq_flags"])}).encode())
    for e in sorted(acc.edges.values(), key=lambda x: (x["src"], x["rel"], x["dst"])):
        h.update(kg_store._dumps(e).encode())
    return h.hexdigest()


def apply_to_graph(graph_path: Path, acc: Acc, meta_extra: dict) -> None:
    """Replace every Phase-3 row in a COPY of graph.sqlite, then swap the file in atomically."""
    tmp = graph_path.with_suffix(".sqlite.tmp")
    shutil.copyfile(graph_path, tmp)
    con = sqlite3.connect(str(tmp))
    try:
        con.execute("BEGIN")
        con.execute("DELETE FROM edges WHERE src LIKE 'KnowledgeConcept:%' OR dst LIKE 'KnowledgeConcept:%' OR dst LIKE ? OR dst = ?",
                    (KNOWLEDGE_DOC_PREFIX + "%", ASSIGNMENT_DOC_ID))
        con.execute("DELETE FROM nodes WHERE class = 'KnowledgeConcept' OR id LIKE ? OR id = ?",
                    (KNOWLEDGE_DOC_PREFIX + "%", ASSIGNMENT_DOC_ID))
        dumps = kg_store._dumps
        con.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?)", (
            (n["id"], n["class"], n["key"], n["fact_class"], dumps(n["props"]), dumps(n["sources"]), dumps(sorted(n["dq_flags"])))
            for n in sorted(acc.nodes.values(), key=lambda x: x["id"])))
        con.executemany("INSERT INTO edges (src, rel, dst, fact_class, props, sources) VALUES (?,?,?,?,?,?)", (
            (e["src"], e["rel"], e["dst"], e["fact_class"], dumps(e["props"]), dumps(e["sources"]))
            for e in sorted(acc.edges.values(), key=lambda x: (x["src"], x["rel"], x["dst"]))))
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", ("knowledge_ingest", dumps(meta_extra)))
        con.commit()
    except Exception:
        con.rollback()
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    os.replace(tmp, graph_path)


def export_graph(graph_path: Path, dest: Path) -> None:
    g = kg_store.Graph(graph_path)
    try:
        tmp = dest.with_suffix(".jsonl.tmp")
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            for n in g.all_nodes():
                fh.write(json.dumps({"type": "node", **n}, ensure_ascii=False, sort_keys=True) + "\n")
            for e in g.all_edges():
                fh.write(json.dumps({"type": "edge", **e}, ensure_ascii=False, sort_keys=True) + "\n")
    finally:
        g.close()
    os.replace(tmp, dest)


def summarize(acc: Acc) -> dict:
    concepts = [n for n in acc.nodes.values() if n["class"] == "KnowledgeConcept"]
    docs = [n for n in acc.nodes.values() if n["class"] == "SourceDocument"]
    return {"concepts": len(concepts),
            "concepts_by_kind": dict(Counter(n["props"]["kind"] for n in concepts)),
            "concepts_by_origin": dict(Counter(n["props"]["concept_origin"] for n in concepts)),
            "concepts_by_support": dict(Counter(str(n["props"]["support"]) for n in concepts)),
            "concepts_by_source_family": dict(Counter(("odoo" if k.startswith("Odoo_") else "taylor" if k.startswith("Taylor_") else "walden_or_assignment")
                                                      for k in (n["props"]["concept_id"] for n in concepts))),
            "edge_counts": dict(Counter(e["rel"] for e in acc.edges.values())),
            "measured_by_fit": dict(Counter(e["props"]["fit"] for e in acc.edges.values() if e["rel"] == "MEASURED_BY")),
            "related_by_type": dict(Counter(e["props"]["relation_type"] for e in acc.edges.values() if e["rel"] == "RELATED_CONCEPT")),
            "source_documents": len(docs), "source_documents_by_type": dict(Counter(n["props"]["doc_type"] for n in docs)),
            "concepts_without_measured_by": sorted(n["props"]["concept_id"] for n in concepts
                                                   if not any(e["src"] == n["id"] and e["rel"] == "MEASURED_BY" for e in acc.edges.values()))}


def run(data_dir: Path, graph_path: Path, out_dir: Path, assignment: Path | None = None) -> int:
    t0 = time.perf_counter()
    out_dir.mkdir(parents=True, exist_ok=True)
    failed = out_dir / "knowledge_ingest_report.failed.json"
    report: dict = {"ingest_version": INGEST_VERSION, "catalogue_version": CAT.CATALOGUE_VERSION, "python": platform.python_version(),
                    "method_ids": {"quote_resolution": M_RESOLVE, "absence_check": M_ABSENT}, "errors": [], "warnings": []}
    errors: list[dict] = []
    acc = None
    try:
        if not graph_path.is_file():
            errors.append({"kind": "graph_missing", "detail": f"{graph_path} does not exist; build the graph first"})
        else:
            bp = out_dir / "source_hashes.json"
            baseline = json.loads(bp.read_text(encoding="utf-8")) if bp.exists() else None
            acc = build(data_dir, graph_path, find_assignment(data_dir, assignment), baseline, errors, report)
    except Exception as e:      # unexpected: still a diagnostic, and the graph file was never opened for writing
        errors.append({"kind": "unexpected", "detail": f"{type(e).__name__}: {e}"})
        acc = None
    if acc is None or errors:
        report["errors"] = errors
        failed.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        tm = [e for e in errors if e["kind"] == "tool_missing"]
        print("KNOWLEDGE INGEST FAILED (graph left untouched):", *(tm[0]["detail"] if tm else [f"{e['kind']}: " + json.dumps({k: v for k, v in e.items() if k != 'kind'}, default=str)[:300] for e in errors[:12]]), sep="\n  ", file=sys.stderr)
        return 1
    report["summary"] = summarize(acc)
    report["content_digest"] = content_digest(acc)
    try:
        apply_to_graph(graph_path, acc, {"ingest_version": INGEST_VERSION, "catalogue_version": CAT.CATALOGUE_VERSION,
                                         "concepts": report["summary"]["concepts"], "edges": len(acc.edges),
                                         "content_digest": report["content_digest"]})
        export_graph(graph_path, out_dir / "graph_export.jsonl")
    except Exception as e:
        report["errors"] = [{"kind": "write_failed", "detail": f"{type(e).__name__}: {e}; the previous graph file was kept"}]
        failed.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print("KNOWLEDGE INGEST FAILED:", report["errors"][0]["detail"], file=sys.stderr)
        return 1
    report["seconds"] = round(time.perf_counter() - t0, 3)
    (out_dir / "knowledge_ingest_report.json").write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    if failed.exists():
        failed.unlink()
    bpath = out_dir / "build_report.json"
    if bpath.exists():
        br = json.loads(bpath.read_text(encoding="utf-8"))
        br["phase3_knowledge_ingestion"] = {"report": "knowledge_ingest_report.json", "concepts": report["summary"]["concepts"],
                                            "source_documents": report["summary"]["source_documents"],
                                            "quotes_checked": report["quotes_checked"], "content_digest": report["content_digest"],
                                            "ingest_version": INGEST_VERSION}
        bpath.write_text(json.dumps(br, indent=2, sort_keys=True), encoding="utf-8")
    s = report["summary"]
    print(f"ingested {s['concepts']} concepts, {s['source_documents']} source documents, {s['edge_counts'].get('DEFINED_IN', 0)} DEFINED_IN, "
          f"{s['edge_counts'].get('MEASURED_BY', 0)} MEASURED_BY, {s['edge_counts'].get('RELATED_CONCEPT', 0)} RELATED_CONCEPT, "
          f"{report['quotes_checked']} quotes verified in {report['seconds']}s")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ingest data/knowledge into the graph (Phase 3)")
    ap.add_argument("--data", default=os.environ.get("DESTILA_DATA", "data"))
    ap.add_argument("--out", default="outputs")
    ap.add_argument("--graph", default=None)
    ap.add_argument("--assignment", default=None, help="path of 00_START_HERE_Requirements.html (default: next to the data folder)")
    a = ap.parse_args(argv)
    out = Path(a.out).resolve()
    graph = Path(a.graph).resolve() if a.graph else out / "graph.sqlite"
    return run(Path(a.data).resolve(), graph, out, Path(a.assignment).resolve() if a.assignment else None)


if __name__ == "__main__":
    sys.exit(main())
