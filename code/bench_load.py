"""Fresh-process timing of the graph store. Each measurement starts a NEW interpreter.

Usage: python code/bench_load.py [--graph outputs/graph.sqlite] [--runs 7]
Reports wall-clock seconds (process start to result), median and range, per scenario.
"""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent

SCENARIOS = {
    "interpreter_only": "pass",
    "open_and_lookup_po": (
        "import kg_store, kg_queries as Q; g=kg_store.Graph(GRAPH); "
        "po=g.nodes('PurchaseOrder')[0]['key']; r=Q.po_parties(g, po); assert r['found']"),
    "q4_style_month_scan": (
        "import kg_store, kg_queries as Q; g=kg_store.Graph(GRAPH); "
        "r=Q.pos_approved_in_month_with_nothing_received(g, '2026-11'); assert r['count']>=0"),
    "q5_style_vendor_stats": (
        "import kg_store, kg_queries as Q; g=kg_store.Graph(GRAPH); "
        "n=g.nodes('Vendor')[0]['props']['name']; r=Q.vendor_lead_time_stats(g, n, ['2026-10','2026-11']); assert r['found']"),
    "comparison_load_everything_into_dicts": (
        "import kg_store; g=kg_store.Graph(GRAPH); "
        "N={n['id']:n for n in g.all_nodes()}; E=list(g.all_edges()); assert N and E"),
}


def run_once(code: str, graph: str) -> float:
    prog = f"GRAPH={graph!r}\n" + code
    t0 = time.perf_counter()
    subprocess.run([sys.executable, "-c", prog], cwd=str(HERE), check=True)
    return time.perf_counter() - t0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--graph", default="outputs/graph.sqlite")
    ap.add_argument("--runs", type=int, default=7)
    a = ap.parse_args()
    graph = str(Path(a.graph).resolve())
    out = {"python": sys.version.split()[0], "graph_bytes": Path(graph).stat().st_size, "runs": a.runs, "scenarios": {}}
    for name, code in SCENARIOS.items():
        times = [run_once(code, graph) for _ in range(a.runs)]
        out["scenarios"][name] = {"median_s": round(statistics.median(times), 3),
                                  "min_s": round(min(times), 3), "max_s": round(max(times), 3)}
        print(f"{name:42s} median {statistics.median(times):.3f}s  (min {min(times):.3f}, max {max(times):.3f})")
    Path(a.graph).resolve().parent.joinpath("load_benchmark.json").write_text(json.dumps(out, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
