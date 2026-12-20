"""Run the eval questions through ask.py (graph) or baseline.py (plain text search) and score them.

    py -3.12 -B evals/run_evals.py [--system graph|baseline] [--fake-model] [--only Q01,Q05] [--out FILE]

Real mode runs `ask.py "question"` / `baseline.py "question"` as a subprocess, one per question, exactly as a grader
would, with the current environment (OLLAMA_HOST, OLLAMA_API_KEY, DESTILA_MODEL, DESTILA_DATA). The key is never
printed or written. --fake-model runs the scripted stand-in from evals/fake_model.py in-process (offline).

Scoring is automatic and simple, from evals/evals.csv `key_facts` (groups of regexes; see make_expected.py):
  answer questions:   every group found -> correct; at least half -> partial; fewer -> wrong, or dont_know if the system
                      abstained ("I don't know"), because abstaining is safer than a wrong answer but is not credit;
  dont_know questions: the system abstained -> dont_know (and abstention_ok = yes: that is the right behaviour);
                      it answered with content instead -> wrong.
A person can overwrite any verdict in the `manual_override` column; the `verdict` column then shows the override. Overrides
are kept when the script is run again. The output columns start with the submission template's 12 columns, in order.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "code"))
sys.path.insert(0, str(HERE))

TEMPLATE_COLS = ["question_id", "question", "question_type", "expected_answer", "system_answer", "sources",
                 "verdict(correct/partial/wrong/dont_know)", "seconds", "tool_calls", "tokens", "model", "with_graph(yes/no)"]
EXTRA_COLS = ["expected_kind", "auto_verdict", "manual_override", "abstention_ok", "check_detail"]
ABSTAIN_RX = re.compile(
    r"i (do not|don't|dont|did not|didn't|can't|cannot|could not|couldn't) (know|have|find|answer)|"
    r"cannot answer|can't answer|unable to answer|"
    r"no (data|information|record|source|document|table|message|statement|field|snapshot)s?\b[^.\n]{0,60}"
    r"(describes?|states?|contains?|exists?|available|found|recorded|documented|mentions?|stores?|holds?|for|on|about)|"
    r"(is|are|was|were) not (found |present |recorded |stated |documented |available )?(in|on) the (data|sources|tables|graph|files|records)|"
    r"(does|do) not (contain|include|have|hold|store|describe)|not (recorded|documented|stated) in", re.I)
# asserting the opposite of what the data can show: "the factory does not hold safety stock" is a guess, not an abstention
OVERCLAIM_RX = re.compile(r"\b(factory|company|plant|supplier|vendor|buyers?)\b[^.\n]{0,40}\b(does not|doesn't|do not|never)\b[^.\n]{0,25}"
                          r"\b(hold|need|maintain|carry|set|give|offer|have|use|track)\b|"
                          r"\bthere is no [^.\n]{0,70}\b(set|held|used|maintained|kept)\b[^.\n]{0,40}\b(in|at|for) (this|the) (factory|plant|company)", re.I)
VERDICTS = ("correct", "partial", "wrong", "dont_know")


def is_abstain(text: str) -> bool:
    return bool(ABSTAIN_RX.search((text or "")[:600]))


def group_hit(group, text: str) -> bool:
    if isinstance(group, dict) and "any" in group:
        return any(re.search(rx, text, re.I | re.S) for rx in group["any"])
    if isinstance(group, dict):
        terms = group["terms"]
        if not terms:
            return True
        return sum(1 for t in terms if re.search(t, text, re.I | re.S)) / len(terms) >= group.get("frac", 1.0)
    return any(re.search(rx, text, re.I | re.S) for rx in group)


def score(q: dict, result: dict) -> tuple[str, str, str]:
    """Returns (verdict, abstention_ok, detail)."""
    answer = result.get("answer") or ""
    abstain = is_abstain(answer)
    if result.get("error"):                # a failed run is a failure, never a right abstention (its placeholder says "I don't know")
        return "wrong", "na", f"system error: {result['error'][:120]}"
    if q["answer_kind"] == "dont_know":
        if abstain and OVERCLAIM_RX.search(answer):
            return "wrong", "no", "abstained but also asserted that the factory does not have or do it (a guess from missing data)"
        if abstain:
            return "dont_know", "yes", "abstained, as it should"
        return "wrong", "no", "answered with content where the data has nothing"
    groups = json.loads(q["key_facts"] or "[]")
    if not groups:
        return ("dont_know" if abstain else "wrong"), "na", "no key facts defined"
    req = [g for g in groups if not (isinstance(g, dict) and g.get("optional"))]
    sup = [g for g in groups if isinstance(g, dict) and g.get("optional")]
    hits = [group_hit(g, answer) for g in req]
    sup_hits = [group_hit(g, answer) for g in sup]
    frac = sum(hits) / len(hits) if hits else 1.0
    detail = f"{sum(hits)}/{len(hits)} key-fact groups found; missing groups: {[i + 1 for i, h in enumerate(hits) if not h]}"
    if sup:
        detail += f"; supporting facts found {sum(sup_hits)}/{len(sup)} (do not change the verdict)"
    if not result.get("sources"):
        detail += "; no sources returned"
    if frac == 1:
        return "correct", "na", detail
    if frac >= 0.5:
        return "partial", "na", detail
    return ("dont_know" if abstain else "wrong"), ("no" if abstain else "na"), detail


def short_sources(srcs: list) -> str:
    out = []
    for s in srcs[:12]:
        if not isinstance(s, dict):
            continue
        f = s.get("file") or s.get("doc") or "?"
        loc = s.get("row") or s.get("lines") or s.get("line") or s.get("pk") or ""
        out.append(f"{f}:{loc}" if loc != "" else str(f))
    more = f" (+{len(srcs) - 12} more)" if len(srcs) > 12 else ""
    return "; ".join(out) + more


def run_real(system: str, question: str, timeout: int) -> dict:
    script = ROOT / "code" / "ask.py" if system == "graph" else HERE / "baseline.py"
    t0 = time.time()
    try:
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}     # the child writes UTF-8 whatever the console is
        p = subprocess.run([sys.executable, "-B", str(script), question], capture_output=True, text=True, timeout=timeout,
                           encoding="utf-8", errors="replace", env=env)
    except subprocess.TimeoutExpired:
        return {"answer": None, "sources": [], "tool_calls": [], "seconds": round(time.time() - t0, 2),
                "tokens": {"total": 0}, "error": f"timeout after {timeout}s"}
    try:
        res = json.loads(p.stdout or "")
        if not isinstance(res, dict):
            raise ValueError("not an object")
    except ValueError:
        res = {"answer": None, "sources": [], "tool_calls": [], "tokens": {"total": 0},
               "error": f"no JSON on stdout (exit {p.returncode}); stderr: {(p.stderr or '').strip()[-200:]}"}
    res.setdefault("seconds", round(time.time() - t0, 2))
    return res


def run_fake(system: str, question: str) -> dict:
    import ask as A
    import fake_model as FM
    from kg_store import Graph
    if system == "graph":
        g = Graph(Path(os.environ.get("DESTILA_GRAPH") or ROOT / "outputs" / "graph.sqlite"))
        try:
            return A.run_ask(question, FM.graph_chat(), g)
        finally:
            g.close()
    import baseline as B
    return B.run_baseline(question, FM.baseline_chat(), run_fake.corpus())


def _corpus_cache():
    cache = {}

    def get():
        if "c" not in cache:
            import baseline as B
            cache["c"] = B.Corpus(Path(os.environ.get("DESTILA_DATA") or ROOT / "data"), ROOT / "outputs")
        return cache["c"]
    return get


run_fake.corpus = _corpus_cache()


def load_questions(path: Path, only: set[str] | None) -> list[dict]:
    with open(path, encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    return [r for r in rows if not only or r["id"] in only]


def load_overrides(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    with open(path, encoding="utf-8", newline="") as fh:
        return {r["question_id"]: r["manual_override"] for r in csv.DictReader(fh) if r.get("manual_override", "").strip()}


def summarize(rows: list[dict]) -> dict:
    v = Counter(r["verdict(correct/partial/wrong/dont_know)"] for r in rows)
    by_type: dict[str, Counter] = defaultdict(Counter)
    for r in rows:
        by_type[r["question_type"]][r["verdict(correct/partial/wrong/dont_know)"]] += 1
    n = len(rows) or 1
    good = sum(1 for r in rows if r["verdict(correct/partial/wrong/dont_know)"] == "correct"
               or (r["verdict(correct/partial/wrong/dont_know)"] == "dont_know" and r["expected_kind"] == "dont_know"))
    return {"questions": len(rows), "verdicts": {k: v.get(k, 0) for k in VERDICTS},
            "correct_or_right_abstention": good, "score_pct": round(100 * good / n, 1),
            "mean_seconds": round(sum(float(r["seconds"]) for r in rows) / n, 2),
            "mean_tool_calls": round(sum(int(r["tool_calls"]) for r in rows) / n, 2),
            "mean_tokens": round(sum(int(r["tokens"]) for r in rows) / n, 1),
            "by_type": {k: dict(c) for k, c in sorted(by_type.items())},
            "wrong_ids": [r["question_id"] for r in rows if r["verdict(correct/partial/wrong/dont_know)"] == "wrong"]}


class Stop(Exception):
    """The run cannot give honest results (no model, bad key, first call failed). Nothing is written."""


def preflight() -> dict:
    import ask as A
    cfg, problem = A.model_env()
    if problem:
        raise Stop(problem)
    return cfg


def model_call_failed(res: dict) -> bool:
    return res.get("error_kind") == "model_call_failed" or (
        bool(res.get("error")) and not res.get("answer") and not res.get("tool_calls") and "no JSON on stdout" not in res["error"]
        and res["error"].startswith(("model server", "cannot reach", "missing environment", "OLLAMA_API_KEY")))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--system", choices=("graph", "baseline"), default="graph")
    ap.add_argument("--fake-model", action="store_true", help="offline scripted model (tests the pipeline, not a model)")
    ap.add_argument("--questions", default=str(HERE / "evals.csv"))
    ap.add_argument("--only", default="", help="comma-separated question ids")
    ap.add_argument("--out", default=None, help="default: evals/eval_results.csv (graph) or evals/eval_results_baseline.csv")
    ap.add_argument("--timeout", type=int, default=300)
    a = ap.parse_args(argv)
    default = {"graph": "eval_results.csv", "baseline": "eval_results_baseline.csv"}[a.system]
    if a.fake_model:
        default = default.replace(".csv", "_FAKE.csv")
    out = Path(a.out) if a.out else HERE / default
    if a.fake_model and out.resolve() in {(HERE / "eval_results.csv").resolve(), (HERE / "eval_results_baseline.csv").resolve()}:
        print("refusing: a fake-model run must not write eval_results.csv or eval_results_baseline.csv "
              "(those hold real-model answers only). Use another --out or leave it unset.", file=sys.stderr)
        return 2
    if not a.fake_model:
        try:
            cfg = preflight()
        except Stop as ex:
            print(f"STOPPED before asking anything: {ex}\nNo results were written and {out.name} was not touched.", file=sys.stderr)
            return 2
        os.environ["OLLAMA_HOST"], os.environ["DESTILA_MODEL"] = cfg["host"], cfg["model"]
    qs = load_questions(Path(a.questions), {x.strip() for x in a.only.split(",") if x.strip()} or None)
    overrides = load_overrides(out)
    model = "fake-model" if a.fake_model else (os.environ.get("DESTILA_MODEL") or "unset")
    rows, answered = [], 0
    for q in qs:
        try:
            res = run_fake(a.system, q["question"]) if a.fake_model else run_real(a.system, q["question"], a.timeout)
        except Exception as ex:                                  # one bad question must not end the run
            res = {"answer": None, "sources": [], "tool_calls": [], "tokens": {"total": 0}, "seconds": 0,
                   "error": f"run_evals could not run or read this question: {type(ex).__name__}: {str(ex)[:150]}"}
        if not a.fake_model and not rows and model_call_failed(res):
            print(f"STOPPED after the first question: the model call failed: {res.get('error')}\n"
                  f"No results were written and {out.name} was not touched.", file=sys.stderr)
            return 2
        if (res.get("answer") or "").strip() and not model_call_failed(res) and res.get("error_kind") != "model_call_failed":
            answered += 1
        verdict, abst, detail = score(q, res)
        ov = overrides.get(q["id"], "")
        if ov and ov not in VERDICTS:
            ov = ""
        toks = res.get("tokens") or {}
        rows.append({
            "question_id": q["id"], "question": q["question"], "question_type": q["type"], "expected_answer": q["expected_answer"],
            "system_answer": (res.get("answer") or "").strip(), "sources": short_sources(res.get("sources") or []),
            "verdict(correct/partial/wrong/dont_know)": ov or verdict, "seconds": res.get("seconds", 0),
            "tool_calls": len(res.get("tool_calls") or []), "tokens": toks.get("total", 0) if isinstance(toks, dict) else toks,
            "model": model, "with_graph(yes/no)": "yes" if a.system == "graph" else "no",
            "expected_kind": q["answer_kind"], "auto_verdict": verdict, "manual_override": ov, "abstention_ok": abst,
            "check_detail": detail + (f"; system error: {res['error'][:100]}" if res.get("error") else "")})
        print(f"{q['id']:>4} {verdict:<9} {len(res.get('tool_calls') or [])} calls {res.get('seconds', 0)}s", file=sys.stderr)
    if not a.fake_model and answered == 0:
        print(f"STOPPED: the model answered none of {len(rows)} questions, so nothing was scored or written "
              f"({out.name} was not touched).", file=sys.stderr)
        return 2
    with open(out, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=TEMPLATE_COLS + EXTRA_COLS)
        w.writeheader()
        w.writerows(rows)
    summ = {"system": a.system, "model": model, "fake_model": a.fake_model, **summarize(rows)}
    sp = out.with_name(out.stem.replace("eval_results", "eval_summary") + ".json")
    sp.write_text(json.dumps(summ, indent=2), encoding="utf-8")
    print(json.dumps(summ, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
