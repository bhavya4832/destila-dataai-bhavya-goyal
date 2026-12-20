"""ingest.py <folder>: learn new files without a full rebuild.

    py -3.12 -B code/ingest.py <folder> [--data DATA] [--out OUT] [--graph FILE] [--dry-run]

A folder may hold, in any mix (found recursively):
  * message files   (*.txt named YYYY-MM-DD_<channel>_<name>.txt, or any *.txt under a folder called `messages`)
  * knowledge files (any file under a folder called `knowledge`; kept with its path below that folder)
  * table files     (<table>.csv with exactly the columns of the table, e.g. receipts.csv; or any CSV under `tables`)
Anything else is listed as unrecognised and ignored.

What happens
  * The source folder and DATA are only read, never written (hashes are checked before and after).
  * Only the layers that the new files touch are re-run, reusing the existing steps:
      new messages   -> message ingestion (message rows only are replaced);
      new knowledge  -> knowledge ingestion (knowledge rows only are replaced);
      new CSV rows   -> the table layer is re-derived from the old rows plus the new rows (every derived fact, such as
                        lead times, outstanding quantities and plan matches, depends on all rows), then the message and
                        knowledge layers are re-attached because conflict checks read the tables.
    No other layer is touched, and nothing is parsed twice when the folder adds only messages or only knowledge.
  * New files are kept under OUT/ingested/ (never inside DATA or the source folder) and listed in
    OUT/ingest_registry.json, so a later run adds to them. Running the same folder again adds nothing.
  * Everything is built on a scratch copy; the real graph is replaced in one atomic step only after all steps pass.
    On any failure the graph file is untouched and OUT/ingest_report.failed.json says why.
Standard library only.
"""
from __future__ import annotations

import argparse
import contextlib
import csv
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ingest_knowledge  # noqa: E402
import ingest_messages  # noqa: E402
import kg_build  # noqa: E402

INGEST_VERSION = "ingest_v1"
MSG_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_[A-Za-z]+_.+\.txt$")
ROOT = Path(__file__).resolve().parent.parent


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tree_hashes(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)).replace("\\", "/"): sha256_file(p) for p in sorted(root.rglob("*")) if p.is_file()}


def node_counts(graph: Path) -> dict[str, int]:
    con = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    try:
        return dict(con.execute("SELECT class, COUNT(*) FROM nodes GROUP BY class").fetchall())
    finally:
        con.close()


def edge_total(graph: Path) -> int:
    con = sqlite3.connect(f"file:{graph}?mode=ro", uri=True)
    try:
        return con.execute("SELECT COUNT(*) FROM edges").fetchone()[0]
    finally:
        con.close()


def classify(folder: Path) -> dict:
    out = {"messages": [], "knowledge": [], "tables": [], "unrecognised": []}
    for p in sorted(folder.rglob("*")):
        if not p.is_file():
            continue
        parts = [x.lower() for x in p.relative_to(folder).parts]
        rel = "/".join(p.relative_to(folder).parts)
        if "knowledge" in parts:
            i = parts.index("knowledge")
            out["knowledge"].append((p, "/".join(p.relative_to(folder).parts[i + 1:]) or p.name))
        elif p.suffix.lower() == ".csv" and (p.name in kg_build.TABLES or "tables" in parts):
            if p.name in kg_build.TABLES:
                out["tables"].append((p, p.name))
            else:
                out["unrecognised"].append({"file": rel, "why": "CSV is not one of the known tables"})
        elif p.suffix.lower() == ".txt" and ("messages" in parts or MSG_RE.match(p.name)):
            out["messages"].append((p, p.name))
        else:
            out["unrecognised"].append({"file": rel, "why": "not a message, knowledge or table file"})
    return out


def read_rows(p: Path) -> tuple[list[str] | None, list[list[str]]]:
    with open(p, "r", encoding="utf-8", newline="") as fh:
        rd = csv.reader(fh)
        header = next(rd, None)
        return header, [r for r in rd if r]


def link_or_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def plan(folder: Path, data: Path, out: Path) -> dict:
    """Decide what is new. Reads only. Returns the plan with per-file decisions and the errors found."""
    cls = classify(folder)
    reg_dir = out / "ingested"
    rep = {"messages": [], "knowledge": [], "tables": [], "unrecognised": cls["unrecognised"], "errors": []}
    new = {"messages": [], "knowledge": [], "tables": {}}

    for p, name in cls["messages"]:
        h = sha256_file(p)
        known = [d / name for d in (data / "messages", reg_dir / "messages") if (d / name).is_file()]
        if known:
            same = sha256_file(known[0]) == h
            if same:
                rep["messages"].append({"file": name, "action": "already_present"})
            else:
                rep["errors"].append({"kind": "name_collision", "file": f"messages/{name}",
                                      "detail": "a message file with this name but different content is already ingested; "
                                                "files are never overwritten (rename the new file)"})
        else:
            new["messages"].append((p, name))
            rep["messages"].append({"file": name, "action": "new", "sha256": h})

    for p, rel in cls["knowledge"]:
        h = sha256_file(p)
        known = [d / rel for d in (data / "knowledge", reg_dir / "knowledge") if (d / rel).is_file()]
        if known:
            if sha256_file(known[0]) == h:
                rep["knowledge"].append({"file": rel, "action": "already_present"})
            else:
                rep["errors"].append({"kind": "name_collision", "file": f"knowledge/{rel}",
                                      "detail": "a knowledge file with this path but different content exists; not overwritten"})
        else:
            new["knowledge"].append((p, rel))
            rep["knowledge"].append({"file": rel, "action": "new", "sha256": h})

    for p, name in cls["tables"]:
        want = kg_build.TABLES[name]
        header, rows = read_rows(p)
        if header != want:
            rep["errors"].append({"kind": "header_mismatch", "file": name, "detail": f"columns {header} != expected {want}"})
            continue
        bheader, brows = read_rows(data / "tables" / name)
        existing = {tuple(r) for r in brows}
        xp = reg_dir / "tables" / name
        if xp.is_file():
            existing |= {tuple(r) for r in read_rows(xp)[1]}
        keys = {r[0] for r in brows}
        added, seen_here = [], set()
        stats = {"file": name, "rows_in_file": len(rows), "new_rows": 0, "already_present": 0, "duplicate_in_file": 0,
                 "new_rows_with_an_existing_first_column_value": 0}
        for r in rows:
            t = tuple(r)
            if len(r) != len(want):
                rep["errors"].append({"kind": "bad_row", "file": name, "detail": f"row with {len(r)} cells: {r[:3]}"})
                continue
            if t in existing:
                stats["already_present"] += 1
            elif t in seen_here:
                stats["duplicate_in_file"] += 1
            else:
                seen_here.add(t)
                added.append(r)
                stats["new_rows"] += 1
                if r[0] in keys:
                    stats["new_rows_with_an_existing_first_column_value"] += 1
        rep["tables"].append(stats)
        if added:
            new["tables"][name] = added
    return {"report": rep, "new": new}


def build_workspace(tmp: Path, data: Path, out: Path, new: dict, need_knowledge_tree: bool) -> Path:
    """tmp/data = old files + registry + new files (hard links or copies). The inputs are never written."""
    wd = tmp / "data"
    reg = out / "ingested"
    for sub in ("tables", "messages"):
        for p in sorted((data / sub).iterdir()):
            if p.is_file():
                link_or_copy(p, wd / sub / p.name)
    for p in sorted((reg / "messages").glob("*")) if (reg / "messages").is_dir() else []:
        link_or_copy(p, wd / "messages" / p.name)
    for p, name in new["messages"]:
        shutil.copy2(p, wd / "messages" / name)
    if need_knowledge_tree:
        for p in sorted((data / "knowledge").rglob("*")):
            if p.is_file():
                link_or_copy(p, wd / "knowledge" / p.relative_to(data / "knowledge"))
        if (reg / "knowledge").is_dir():
            for p in sorted((reg / "knowledge").rglob("*")):
                if p.is_file():
                    link_or_copy(p, wd / "knowledge" / p.relative_to(reg / "knowledge"))
        for p, rel in new["knowledge"]:
            dst = wd / "knowledge" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dst)
    # tables: copy (not link) because rows are appended; earlier extra rows first, then the new ones
    for name in kg_build.TABLES:
        dst = wd / "tables" / name
        extra: list[list[str]] = []
        xp = reg / "tables" / name
        if xp.is_file():
            extra += read_rows(xp)[1]
        extra += new["tables"].get(name, [])
        if extra:
            raw = (data / "tables" / name).read_bytes()
            dst.unlink(missing_ok=True)
            nl = "\r\n" if b"\r\n" in raw[:4096] else "\n"
            with open(dst, "wb") as fh:
                fh.write(raw if raw.endswith(b"\n") else raw + nl.encode())
            with open(dst, "a", encoding="utf-8", newline="") as fh:
                csv.writer(fh, lineterminator=nl).writerows(extra)
    return wd


def run_step(label: str, fn, *args) -> tuple[int, str]:
    buf_out, buf_err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
        try:
            rc = fn(*args)
        except SystemExit as e:
            rc = int(e.code or 0)
        except Exception as e:  # a step must never leave the real graph half written; it only ever sees the scratch copy
            rc = 1
            buf_err.write(f"unexpected {type(e).__name__}: {e}")
    return rc, (buf_out.getvalue() + buf_err.getvalue()).strip()


def atomic_copy(src: Path, dst: Path) -> None:
    tmp = dst.with_name(dst.name + ".tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def ingest(folder: Path, data: Path, out: Path, graph: Path, dry_run: bool = False) -> tuple[int, dict]:
    t0 = time.perf_counter()
    report: dict = {"ingest_version": INGEST_VERSION, "folder": str(folder), "dry_run": dry_run, "errors": [], "steps": []}
    if not folder.is_dir():
        report["errors"].append({"kind": "folder_missing", "detail": str(folder)})
        return 1, report
    if not graph.is_file():
        report["errors"].append({"kind": "graph_missing", "detail": f"{graph} does not exist; build the graph first"})
        return 1, report
    folder_before = tree_hashes(folder)
    data_before = tree_hashes(data) if data.is_dir() else {}
    pl = plan(folder, data, out)
    rep, new = pl["report"], pl["new"]
    report.update({k: rep[k] for k in ("messages", "knowledge", "tables", "unrecognised")})
    report["errors"] += rep["errors"]
    if report["errors"]:
        return 1, report
    n_new_msg, n_new_kn, n_new_rows = len(new["messages"]), len(new["knowledge"]), sum(len(v) for v in new["tables"].values())
    report["added"] = {"message_files": n_new_msg, "knowledge_files": n_new_kn, "table_rows": n_new_rows}
    if not (n_new_msg or n_new_kn or n_new_rows):
        report["result"] = "nothing new: every recognised file or row is already in the graph; the graph was not touched"
        report["seconds"] = round(time.perf_counter() - t0, 3)
        return 0, report
    if dry_run:
        report["result"] = "dry run: nothing was written"
        return 0, report

    before = node_counts(graph)
    has_msgs, has_kn = before.get("Message", 0) > 0, before.get("KnowledgeConcept", 0) > 0
    rerun = {"tables": n_new_rows > 0,
             "messages": n_new_msg > 0 or (n_new_rows > 0 and has_msgs),
             "knowledge": n_new_kn > 0 or (n_new_rows > 0 and has_kn)}
    report["layers_rerun"] = [k for k, v in rerun.items() if v]
    out.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix="kg_ingest_"))
    try:
        wd = build_workspace(tmp, data, out, new, need_knowledge_tree=rerun["knowledge"])
        tout = tmp / "out"
        tout.mkdir()
        for name in ("source_hashes.json", "build_report.json"):
            if (out / name).is_file():
                shutil.copy2(out / name, tout / name)
        shutil.copy2(graph, tout / "graph.sqlite")
        steps = []
        if rerun["tables"]:
            rc, log = run_step("tables", kg_build.main, ["--data", str(wd), "--out", str(tout), "--no-hash-tree"])
            steps.append({"step": "tables", "rc": rc, "log": log[-400:]})
            if rc:
                report["errors"].append({"kind": "step_failed", "step": "tables", "detail": log[-800:]})
        if not report["errors"] and rerun["messages"]:
            rc, log = run_step("messages", ingest_messages.run, wd, tout / "graph.sqlite", tout)
            steps.append({"step": "messages", "rc": rc, "log": log[-400:]})
            if rc:
                report["errors"].append({"kind": "step_failed", "step": "messages", "detail": log[-800:]})
        if not report["errors"] and rerun["knowledge"]:
            rc, log = run_step("knowledge", ingest_knowledge.run, wd, tout / "graph.sqlite", tout,
                               ROOT / "00_START_HERE_Requirements.html" if (ROOT / "00_START_HERE_Requirements.html").is_file() else None)
            steps.append({"step": "knowledge", "rc": rc, "log": log[-400:]})
            if rc:
                report["errors"].append({"kind": "step_failed", "step": "knowledge", "detail": log[-800:]})
        report["steps"] = steps
        if report["errors"]:
            return 1, report
        after = node_counts(tout / "graph.sqlite")
        report["node_counts_before"], report["node_counts_after"] = before, after
        report["node_delta"] = {k: after.get(k, 0) - before.get(k, 0) for k in sorted(set(before) | set(after))
                                if after.get(k, 0) != before.get(k, 0)}
        report["edges_before"], report["edges_after"] = edge_total(graph), edge_total(tout / "graph.sqlite")
        for nm in ("message_ingest_report.json", "knowledge_ingest_report.json"):
            if (tout / nm).is_file():
                r = json.loads((tout / nm).read_text(encoding="utf-8"))
                report[nm.split("_")[0] + "_content_digest"] = r.get("content_digest")
        # the source folder and DATA must be exactly as they were
        if tree_hashes(folder) != folder_before:
            report["errors"].append({"kind": "source_changed", "detail": "the source folder changed during ingestion"})
        if data_before and tree_hashes(data) != data_before:
            report["errors"].append({"kind": "source_changed", "detail": "the data folder changed during ingestion"})
        if report["errors"]:
            return 1, report
        # ---- commit: graph first (atomic), then the exports and reports, then the registry of kept files
        os.replace(tout / "graph.sqlite", graph)
        for name in ("graph_export.jsonl", "build_report.json", "message_ingest_report.json", "knowledge_ingest_report.json",
                     "source_hashes.json"):
            if (tout / name).is_file() and not (name == "source_hashes.json" and (out / name).is_file()):
                atomic_copy(tout / name, out / name)
        reg = out / "ingested"
        for p, name in new["messages"]:
            (reg / "messages").mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, reg / "messages" / name)
        for p, rel in new["knowledge"]:
            (reg / "knowledge" / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, reg / "knowledge" / rel)
        for name, rows in new["tables"].items():
            xp = reg / "tables" / name
            xp.parent.mkdir(parents=True, exist_ok=True)
            fresh = not xp.is_file()
            with open(xp, "a", encoding="utf-8", newline="") as fh:
                w = csv.writer(fh, lineterminator="\n")
                if fresh:
                    w.writerow(kg_build.TABLES[name])
                w.writerows(rows)
        regp = out / "ingest_registry.json"
        registry = json.loads(regp.read_text(encoding="utf-8")) if regp.is_file() else {"runs": []}
        registry["runs"].append({"folder": str(folder), "ingest_version": INGEST_VERSION, "added": report["added"],
                                 "messages": [n for _, n in new["messages"]], "knowledge": [r for _, r in new["knowledge"]],
                                 "table_rows": {k: len(v) for k, v in new["tables"].items()}})
        regp.write_text(json.dumps(registry, indent=1, sort_keys=True), encoding="utf-8")
        report["result"] = "added; the graph file was replaced atomically"
        report["seconds"] = round(time.perf_counter() - t0, 3)
        report["source_folder_unchanged"] = True
        return 0, report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Add new message, knowledge or table files to the graph without a full rebuild.")
    ap.add_argument("folder", help="folder with new files (read only)")
    ap.add_argument("--data", default=os.environ.get("DESTILA_DATA", "data"), help="the original data folder (read only)")
    ap.add_argument("--out", default="outputs")
    ap.add_argument("--graph", default=None, help="default: OUT/graph.sqlite")
    ap.add_argument("--dry-run", action="store_true", help="say what would be added; write nothing")
    a = ap.parse_args(argv)
    out = Path(a.out).resolve()
    graph = Path(a.graph).resolve() if a.graph else out / "graph.sqlite"
    rc, report = ingest(Path(a.folder).resolve(), Path(a.data).resolve(), out, graph, a.dry_run)
    if not a.dry_run:
        out.mkdir(parents=True, exist_ok=True)
        name = "ingest_report.json" if rc == 0 else "ingest_report.failed.json"
        (out / name).write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
        if rc == 0 and (out / "ingest_report.failed.json").exists():
            (out / "ingest_report.failed.json").unlink()
    print(json.dumps(report, indent=2, sort_keys=True, default=str, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
