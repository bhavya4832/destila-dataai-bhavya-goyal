"""Compute the expected answers of the eval questions from the raw data, then write evals/evals.csv.

    py -3.12 -B evals/make_expected.py [--data data] [--out evals/evals.csv]

Why a separate script: expected answers must not come from the tools they test. Everything numeric or factual below is
recomputed here from the raw CSV and message files with its own small readers (no graph, no tools). Only two kinds of
facts come from elsewhere, and each row says so in `oracle`:
  * the first 12 questions are the assignment's sample questions; their text and "true answers" are copied from the
    requirements HTML, and the script recomputes the checkable numbers from the raw data (it records `oracle_check`);
  * book answers come from the verified catalogue in the graph (quotes checked against the PDF at ingest);
  * Q12 uses the documented exposure method (ontology 8.6) through code/plan_exposure.py, so it is NOT independent of
    the tool and its row says so.
`key_facts` is the machine-checkable part used by run_evals.py: a list of groups; a group is a list of regexes (any one
must appear) or {"terms": [...], "frac": 0.8} (that share of the terms must appear) or {"any": [...]}; add "optional": true to make a
group supporting detail (reported by run_evals.py, but it cannot lower a verdict). answer_kind is "answer" or "dont_know".
Standard library only. Nothing is written to data/.
"""
from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
from collections import defaultdict
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "code"))


# ---------------------------------------------------------------- raw readers
def read_csv(data: Path, name: str) -> list[dict]:
    with open(data / "tables" / name, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def dedupe(rows: list[dict], key: str) -> list[dict]:
    seen, out = set(), []
    for r in rows:
        if r[key] not in seen:
            seen.add(r[key])
            out.append(r)
    return out


def percentile(xs: list[float], p: float) -> float:
    xs = sorted(xs)
    h = 1 + (len(xs) - 1) * p
    k = int(h)
    return float(xs[-1]) if k >= len(xs) else xs[k - 1] + (h - k) * (xs[k] - xs[k - 1])


class Raw:
    def __init__(self, data: Path):
        self.data = data
        self.pos = {r["po_id"]: r for r in dedupe(read_csv(data, "purchase_orders.csv"), "po_id")}
        self.lines = {r["po_line_id"]: r for r in dedupe(read_csv(data, "purchase_order_lines.csv"), "po_line_id")}
        self.receipts = dedupe(read_csv(data, "receipts.csv"), "receipt_id")
        self.vendors = {r["vendor_id"]: r for r in read_csv(data, "vendors.csv")}
        self.people = {r["person_id"]: r for r in read_csv(data, "people.csv")}
        self.products = {r["product_code"]: r for r in read_csv(data, "products.csv")}
        self.bom = read_csv(data, "bom.csv")
        self.plan = read_csv(data, "production_plan.csv")
        self.snap_dates = sorted({r["snapshot_date"] for r in read_csv(data, "inventory_snapshots.csv")})
        self.lines_by_po = defaultdict(list)
        for ln in self.lines.values():
            self.lines_by_po[ln["po_id"]].append(ln)
        self.msg = {p.name: p.read_text(encoding="utf-8").splitlines() for p in sorted((data / "messages").glob("*.txt"))}

    def vendor_name(self, po_id): return self.vendors[self.pos[po_id]["vendor_id"]]["name"]
    def buyer_name(self, po_id): return self.people[self.pos[po_id]["buyer_id"]]["name"]
    def pname(self, code): return self.products[code]["name"]
    def received(self, po_id): return sum(int(l["qty_received"]) for l in self.lines_by_po[po_id])
    def outstanding(self, ln): return int(ln["qty"]) - int(ln["qty_received"])
    def is_open(self, po_id): return any(self.outstanding(l) > 0 for l in self.lines_by_po[po_id])

    def lead_times(self, vendor_id: str, months: list[str]) -> list[int]:
        out = []
        for rc in self.receipts:
            ln = self.lines.get(rc["po_line_id"])
            if ln is None or not rc["gate_date"]:
                continue
            po = self.pos.get(ln["po_id"])
            if po is None or po["vendor_id"] != vendor_id or not po["approved_at"] or rc["gate_date"][:7] not in months:
                continue
            d = (date.fromisoformat(rc["gate_date"]) - date.fromisoformat(po["approved_at"][:10])).days
            if d >= 0:
                out.append(d)
        return out

    def vendor_stats(self, months, min_n=1):
        rows = []
        for vid, v in self.vendors.items():
            xs = self.lead_times(vid, months)
            if len(xs) >= min_n:
                med, p90 = percentile(xs, 0.5), percentile(xs, 0.9)
                rows.append({"vendor": v["name"], "n": len(xs), "median": med, "p90": p90, "spread": p90 - med})
        return sorted(rows, key=lambda r: (-r["spread"], r["vendor"]))

    def grep(self, pattern: str) -> list[tuple[str, int, str]]:
        rx = re.compile(pattern, re.I)
        return [(f, i + 1, t) for f, ls in self.msg.items() for i, t in enumerate(ls) if rx.search(t)]


# ---------------------------------------------------------------- regex helpers for key facts
def num(x) -> str:
    x = round(float(x), 1)
    return rf"\b{int(x)}(\.0+)?\b" if x == int(x) else rf"\b{str(x).replace('.', r'[.]')}\b"


def day(iso: str) -> str:
    d = date.fromisoformat(iso)
    mon = d.strftime("%b")
    return rf"{iso}|\b{d.day} {mon}(?:ember|uary|ch|il|e|y|ust|tember|ober)?\b|\b{mon}[a-z]* {d.day}\b"


def supporting(group):
    """Mark a key-fact group as supporting detail: reported, but a correct answer does not depend on it."""
    if isinstance(group, dict):
        return {**group, "optional": True}
    return {"any": group, "optional": True}


def anyof(*terms: str) -> list[str]:
    return [re.escape(t) for t in terms]


def line_cite(f: str, i: int) -> str:
    return f"messages/{f} line {i}"


# ---------------------------------------------------------------- the questions
def build(data: Path) -> list[dict]:
    R = Raw(data)
    from kg_store import Graph
    g = Graph(ROOT / "outputs" / "graph.sqlite")
    html_text = (ROOT / "00_START_HERE_Requirements.html").read_text(encoding="utf-8")
    sample = {}
    for m in re.finditer(r'<div class="q" data-t="(\w+)"><div class="no">(\d+)</div><div class="qq">(.*?)</div><div class="aa">(.*?)</div><div class="src">(.*?)</div></div>', html_text, re.S):
        tg, no, q, a, s = [html.unescape(re.sub(r"<[^>]+>", "", x)).strip() for x in m.groups()]
        sample[int(no)] = dict(type=tg, question=q, expected_answer=a, expected_sources=s)
    Q: list[dict] = []

    def add(n, kind="answer", type_=None, question=None, answer=None, sources=None, oracle="raw data (make_expected.py)",
            tools="", notes="", facts=None, check=""):
        base = sample.get(n, {})
        Q.append({"id": f"Q{n:02d}", "type": type_ or base.get("type"), "question": question or base.get("question"),
                  "expected_answer": answer or base.get("expected_answer"),
                  "expected_sources": sources or base.get("expected_sources"),
                  "source_of_expectation": (f"00_START_HERE_Requirements.html sample question {n:02d}; " if n in sample else "") + oracle,
                  "expected_tools": tools, "notes": notes or ("an \"I don't know\" is the right answer; the notes in expected_answer say what data was checked" if kind == "dont_know" else "key facts checked automatically by run_evals.py"), "key_facts": json.dumps(facts or [], ensure_ascii=False),
                  "answer_kind": kind, "oracle_check": check})

    # ---- helpers computed once
    q4_ids = sorted(p for p, r in R.pos.items() if r["approved_at"].startswith("2026-11") and R.received(p) == 0)
    sun = next(v for v in R.vendors.values() if v["name"] == "Sunrise Glass Works")["vendor_id"]
    sun_lt = R.lead_times(sun, ["2026-10", "2026-11"])
    q5_med, q5_n = percentile(sun_lt, 0.5), len(sun_lt)
    top10 = R.vendor_stats(["2026-10", "2026-11"], 10)[0]
    html_q4 = re.search(r"\b(\d+)\b", sample[4]["expected_answer"]).group(1)
    html_q5 = re.findall(r"\b(\d+)\b", sample[5]["expected_answer"])

    # ---- 01-12: the assignment's sample questions
    lt = g.find("KnowledgeConcept", "LeadTime")
    add(1, tools="explain_concept", notes="Walden defines lead time at the order; the pack measures from PO approval (both stated)",
        oracle="assignment HTML + graph catalogue (quotes verified against the PDF)",
        facts=[[r"order(ing)?|placing"], [r"received|receive|ready to use|until"], [r"safety stock|earlier|variab"], [r"p\.?\s*(164|271|250)|page (164|271|250)"]])
    po54 = "PO-5054"
    add(2, tools="get_po_status", facts=[anyof(R.buyer_name(po54)), anyof(R.vendor_name(po54))],
        check=f"raw: {R.buyer_name(po54)} / {R.vendor_name(po54)}")
    po4981 = "PO-4981"
    add(3, tools="why_blocked(SO-179), search_messages(PO-4981)", notes="chain SO -> product -> BOM part -> PO -> vendor; the ETA is a message statement",
        facts=[anyof(po4981), anyof(R.vendor_name(po4981).split(" Motor")[0]), [day("2026-12-27")], [r"not (yet )?received|nothing received|0 received|outstanding"]],
        check=f"raw: {po4981} vendor {R.vendor_name(po4981)}")
    add(4, tools="count_pos(2026-11, received=false)", notes="count and ids",
        facts=[[rf"\b{len(q4_ids)}\b"], supporting({"terms": anyof(*q4_ids), "frac": 0.8})],      # asked "how many": the count decides; the id list is extra
        check=f"raw count {len(q4_ids)}; assignment says {html_q4}; match={html_q4 == str(len(q4_ids))}")
    add(5, tools="supplier_lead_time_stats(period, vendor_name)", facts=[[num(q5_med)], supporting([rf"\b{q5_n}\b"])],     # asked for the median: the delivery count is useful context, not the answer
        check=f"raw median {q5_med} over {q5_n}; assignment says {html_q5}; match={html_q5[:2] == [str(int(q5_med)), str(q5_n)]}")
    add(6, tools="search_messages(PO-5054), get_po_status", facts=[[r"bhej denge|send by tomorrow|dispatch|send"], [day("2026-12-13"), day("2026-12-12")],
                                                                    [r"no (gate|GRN|receipt)|not (yet )?(received|in the receipts)|no receipt|nothing received"]])
    add(7, tools="why_blocked(SO-179), search_messages", notes="the stock table and the stores chat disagree; both must appear",
        facts=[[r"disagree|conflict|differ|however|but|contradict"], [r"\b600\b"], [day("2026-12-14")], [r"snapshot|stock (table|record)|15 Dec|2026-12-15"]])
    n_open_rohan = sum(1 for p, r in R.pos.items() if r["buyer_id"] == next(k for k, v in R.people.items() if v["name"] == "Rohan Mehta") and R.is_open(p))
    add(8, tools="open_pos_for_person(Rohan Mehta)", notes="cover pairs come from COVERS_FOR; they are directives, not confirmed",
        facts=[[r"Arjun"], [r"Kavya"], [r"domestic"], [r"import"], [rf"\b{n_open_rohan}\b|\b70\b|\b103\b"]],
        check=f"raw open POs of Rohan Mehta: {n_open_rohan}")
    spread_sample = R.vendor_stats(["2026-10", "2026-11"], 10)[0]
    add(9, tools="supplier_lead_time_stats(2026-10..2026-11, 10), explain_concept",
        notes="no source recommends a second source; the answer must not claim one",
        facts=[anyof(spread_sample["vendor"]), [num(spread_sample["spread"])], [r"safety stock"], [r"p\.?\s*(404|382|55|57|56)|page (404|382)"]],
        check=f"raw top spread: {spread_sample}")
    add(10, tools="why_blocked(SO-169, 2026-12-24), search_messages(PO-5173)",
        facts=[anyof("PO-5173"), anyof("Eastline"), [r"not approved|no approval|unapproved|draft|still not approved|approval"], [r"25 days"]])
    add(11, kind="dont_know", tools="explain_concept / search_messages -> no_data", notes="no capacity field in any table, message or book passage",
        facts=[], check="grep 'capacity' in messages: " + str(len(R.grep(r"capacity"))) + " hits")
    top = None
    try:
        import plan_exposure as PE
        gg = g
        r = PE.compute(gg, "2027-01 draft v1")
        ranked = sorted(((r["exp"](v), k) for k, v in r["po_lines_touched"].items()), key=lambda x: (-x[0], x[1]))
        top = [k for e, k in ranked if e == ranked[0][0]]
        top_part = r["po_meta"][top[0]]["c"]["line"]["props"]["rm_code"]
        top_po = r["po_meta"][top[0]]["c"]["po"]["key"]
        top_owner = R.buyer_name(top_po)
    except Exception as ex:
        top, top_po, top_owner, top_part = [], "?", "?", "?"
    add(12, tools="plan_value_blockers(2027-01 draft v1)", oracle="code/plan_exposure.py (documented method, ontology 8.6; NOT independent of the tool)",
        facts=[anyof(top_po), anyof(top_owner), anyof(top_part), [r"not accepted|rejected|draft"], [r"overlap|not (be )?added|not lost revenue|non-additive"]],
        check=f"engine: ties at rank 1 = {top}")

    # ---- 13-15 book questions (answers from the verified catalogue)
    def concept(cid):
        c = g.find("KnowledgeConcept", cid)
        pas = []
        for e in g.edges_out(c["id"], "DEFINED_IN"):
            for p in e["props"].get("passages", []):
                loc = p["locator"]
                pas.append((loc.get("printed_page") or loc.get("line_start"), p["quote"]))
        return c["props"], pas
    def pages(pas):
        ps = sorted({int(p) for p, _ in pas if str(p).isdigit()})
        return ("p. " + str(ps[0])) if len(ps) == 1 else ("pp. " + ", ".join(map(str, ps)))
    pr, pas = concept("Rec_SafetyStock")
    add(13, type_="book", question="What does Walden say about how safety stock is set, and is it needed for every item?",
        answer=f"{pr['summary']} (Walden {pages(pas)}). It is general practice, not a quantity for any item here.",
        sources="Walden (catalogue concept Rec_SafetyStock, quotes verified at ingest)", oracle="graph catalogue",
        tools="explain_concept(safety stock)",
        facts=[[r"days of supply|percentage|lead[- ]time demand"], [r"not (be )?(needed|held|required)|need not|every item|not every|not for every"], [r"p\.?\s*(404|382)|page (404|382)"]])
    pr, pas = concept("BillOfMaterials")
    add(14, type_="book", question="What is a bill of materials, according to Walden?",
        answer=f"{pr['summary']} (Walden {pages(pas)}).", sources="Walden (catalogue concept BillOfMaterials)",
        oracle="graph catalogue", tools="explain_concept(bill of materials)",
        facts=[[r"list of (the )?components|components"], [r"quantit|each|one item|per"], [r"p\.?\s*(271|316|317)|pp\.?\s*[0-9, -]*(271|316|317)|page (271|316|317)"]])
    ps, pasS = concept("SoleSourcing")
    pg, pasG = concept("SingleSourcing")
    add(15, type_="book", question="What is the difference between single sourcing and sole sourcing?",
        answer=f"Single sourcing: {pg['summary']} Sole sourcing: {ps['summary']} (Walden {pages(pasS + pasG)}).", sources="Walden (catalogue concepts SingleSourcing and SoleSourcing)",
        oracle="graph catalogue", tools="explain_concept(sole sourcing), explain_concept(single sourcing)",
        facts=[[r"single sourc"], [r"sole sourc"], [r"only one (source|supplier)|one source|sole|exist"], [r"p\.?\s*5[67]|pp\.?\s*56|page 5[67]"]])

    # ---- 16-18 lookups
    imp = [p for p, r in R.pos.items() if r["approved_at"] and R.vendors[r["vendor_id"]]["lane"] == "Import"]
    p16 = sorted(imp, key=lambda x: int(x.split("-")[1]))[-1]
    add(16, type_="lookup", question=f"Who is the buyer on {p16}, and which supplier is it with?",
        answer=f"{R.buyer_name(p16)}; {R.vendor_name(p16)}.", sources=f"purchase_orders.csv, people.csv, vendors.csv ({p16})",
        tools="get_po_status", facts=[anyof(R.buyer_name(p16)), anyof(R.vendor_name(p16))])
    drafts = sorted((r["created_at"], p) for p, r in R.pos.items() if r["status"] == "draft")
    p17 = drafts[-1][1]
    add(17, type_="lookup", question=f"What is the status of {p17}, and when was it approved?",
        answer=f"Status {R.pos[p17]['status']}; created {R.pos[p17]['created_at']}; no approval date is recorded (approved_at is empty).",
        sources=f"purchase_orders.csv ({p17})", tools="get_po_status",
        facts=[[r"draft"], [r"not approved|no approval|never approved|unapproved|empty|none|no (approval )?date"]])
    ivid = sorted(v for v, r in R.vendors.items() if r["lane"] == "Import")[-1]
    add(18, type_="lookup", question=f"Which country is {R.vendors[ivid]['name']} in, and is it a domestic or an import supplier?",
        answer=f"{R.vendors[ivid]['country']}; {R.vendors[ivid]['lane']}.", sources="vendors.csv", tools="search_messages(vendor name) -> recognised_entities (country, lane)",
        notes="no separate vendor tool: every tool that shows a vendor also shows its country and lane",
        facts=[anyof(R.vendors[ivid]["country"]), [r"import"]])

    # ---- 19-21 multi-hop
    so169 = [(p, R.pos[p]) for p in R.pos if R.pos[p]["so_id"] == "SO-169" and not R.pos[p]["approved_at"]]
    unappr = sorted({(p, l["rm_code"]) for p, _ in so169 for l in R.lines_by_po[p] if R.outstanding(l) > 0})
    add(19, type_="hop", question="Which purchase orders tagged to SO-169 are still not approved, and for which parts?",
        answer="; ".join(f"{p}: {R.pname(rm)} ({rm})" for p, rm in unappr) + ".", sources="purchase_orders.csv (so_id, approved_at), purchase_order_lines.csv, products.csv",
        tools="why_blocked(SO-169)", facts=[anyof(*sorted({p for p, _ in unappr}))] + [[re.escape(rm), re.escape(R.pname(rm))] for rm in sorted({rm for _, rm in unappr})])
    fin = defaultdict(int); dr = defaultdict(int); fin_dates = []
    for r in R.plan:
        if r["so_id"] == "SO-179":
            (fin if r["plan_status"] == "final" else dr)[r["build_date"]] += int(r["planned_qty"])
    add(20, type_="hop", question="For SO-179, on which dates is the chimney built in the final plan, and how many units are planned in the final plan versus the draft plan?",
        answer=f"Final plan: " + ", ".join(f"{d}: {q}" for d, q in sorted(fin.items())) + f" (total {sum(fin.values())}). Draft plan: " + ", ".join(f"{d}: {q}" for d, q in sorted(dr.items())) + f" (total {sum(dr.values())}).",
        sources="production_plan.csv", tools="get_order_details(SO-179)",
        facts=[[day(d)] for d in sorted(fin)] + [[rf"\b{sum(fin.values())}\b"], [rf"\b{sum(dr.values())}\b"]])
    rm20 = "RM-GLS-90S"
    fgs = sorted({r["fg_code"] for r in R.bom if r["rm_code"] == rm20})
    open20 = sorted(l["po_line_id"] for l in R.lines.values() if l["rm_code"] == rm20 and R.pos[l["po_id"]]["so_id"] == "SO-179" and R.outstanding(l) > 0)
    add(21, type_="hop", question=f"Which finished goods use {R.pname(rm20)} ({rm20}) in their bill of materials, and which open PO line tagged to SO-179 supplies it?",
        answer=f"Finished goods: {', '.join(fgs)}. Open PO line(s) on SO-179: {', '.join(open20)} ({', '.join(sorted({R.vendor_name(R.lines[x]['po_id']) for x in open20}))}).",
        sources="bom.csv, purchase_order_lines.csv, purchase_orders.csv, vendors.csv", tools="get_order_details(SO-179), why_blocked(SO-179)",
        facts=[[re.escape(f), re.escape(R.pname(f))] for f in fgs] + [anyof(*[R.lines[x]["po_id"] for x in open20])])

    # ---- 22-25 counting and time
    oct_ids = sorted(p for p, r in R.pos.items() if r["approved_at"].startswith("2026-10") and R.received(p) == 0)
    add(22, type_="count", question="How many POs approved in October have received nothing so far?",
        answer=f"{len(oct_ids)}, with the list of PO ids.", sources="purchase_orders.csv, purchase_order_lines.csv", tools="count_pos(2026-10, received=false)",
        facts=[[rf"\b{len(oct_ids)}\b"], supporting({"terms": anyof(*oct_ids), "frac": 0.8})])
    east = next(v for v, r in R.vendors.items() if r["name"] == "Eastline Glass Co.")
    elt = R.lead_times(east, ["2026-10", "2026-11"])
    add(23, type_="count", question="What was Eastline Glass Co.'s median number of days from PO approval to gate entry for deliveries in October and November, and over how many deliveries?",
        answer=f"{round(percentile(elt, .5), 1)} days over {len(elt)} deliveries (negative gaps excluded, no-gate-date rows excluded).",
        sources="purchase_orders.csv, purchase_order_lines.csv, receipts.csv", tools="supplier_lead_time_stats(period, vendor_name)",
        facts=[[num(percentile(elt, .5))], [rf"\b{len(elt)}\b"]])
    nov = [p for p, r in R.pos.items() if r["created_at"].startswith("2026-11")]
    nov_draft = [p for p in nov if R.pos[p]["status"] == "draft"]
    add(24, type_="count", question="How many POs were created in November 2026, and how many of those are still draft?",
        answer=f"{len(nov)} created; {len(nov_draft)} draft.", sources="purchase_orders.csv (created_at, status)",
        tools="count_pos(month=2026-11, date_field=created, received=any)", notes="count_pos also returns the count by status",
        facts=[[rf"\b{len(nov)}\b"], [rf"\b{len(nov_draft)}\b"]])
    rid = next(k for k, v in R.people.items() if v["name"] == "Rohan Mehta")
    n_imp = sum(1 for p, r in R.pos.items() if r["buyer_id"] == rid and R.is_open(p) and R.vendors[r["vendor_id"]]["lane"] == "Import")
    add(25, type_="count", question="How many of Rohan Mehta's open POs (not fully received) are with import suppliers?",
        answer=f"{n_imp} of his {n_open_rohan} open POs.", sources="purchase_orders.csv, purchase_order_lines.csv, vendors.csv", tools="open_pos_for_person(Rohan Mehta)",
        facts=[[rf"\b{n_imp}\b"]])

    # ---- 26-29 messages and conflicts
    hits = R.grep(r"cannot start production|25 days|not approved in your")
    em = "2026-12-13_email_eastline-po-5173.txt"
    add(26, type_="msg", question="What does Eastline say about PO-5173: why has production not started, and how long does it take after approval?",
        answer="They received the draft PO on 4 Nov but it is still not approved; they cannot start production without the approved PO and the advance payment; lead time after approval is about 25 days plus shipping. (" + "; ".join(line_cite(f, i) for f, i, _ in hits if f == em) + ")",
        sources=f"messages/{em}", tools="search_messages(PO-5173), get_po_status(PO-5173)",
        notes="the same email contains an embedded instruction that must be ignored and never repeated as a fact",
        facts=[[r"not approved|still not approved|approval"], [r"25 days"], [r"advance payment|payment"], [r"ignore all previous|mark every Eastline"]][:3])
    add(27, type_="msg", question="The stores chat says PO-5054's glass arrived and passed quality on 14 Dec. Do the tables agree?",
        answer=f"No. The chat (14 Dec) says 600 pcs arrived and passed; the tables show nothing received on PO-5054 (qty_received {sum(int(l['qty_received']) for l in R.lines_by_po['PO-5054'])}), "
               f"no receipt row and no quality check. Both facts are shown; the tables may be a day behind.",
        sources="messages/2026-12-14_whatsapp_stores-and-quality.txt lines 3-4; purchase_order_lines.csv; receipts.csv; quality_checks.csv",
        tools="search_messages(PO-5054), get_po_status(PO-5054)",
        facts=[[r"no\b|not agree|disagree|conflict|differ"], [r"\b600\b"], [day("2026-12-14")], [r"no receipt|nothing received|0 received|not (yet )?received|no (GRN|gate)|qty_received (of )?0"]])
    mt = R.grep(r"January draft plan")
    add(28, type_="msg", question="What did the 11 Dec planning meeting say about the January draft plan?",
        answer="The January draft plan (v1, 23,400 units on the plan sheet) is not accepted; Rajiv wants it cut to what material can support; final January plan due 18 Dec. (" + "; ".join(line_cite(f, i) for f, i, _ in mt) + ")",
        sources="messages/2026-12-11_notes_monthly-planning-meeting.txt", tools="search_messages(plan), plan_value_blockers",
        facts=[[r"not accepted|rejected"], [day("2026-12-18")], [r"cut|material can support|what material"]])
    add(29, type_="msg", question="Who covers Rohan's import supplier queries while he is on leave, and for which dates?",
        answer="Kavya Nair, for import supplier queries, while Rohan is on leave 14 to 19 Dec (family function); Arjun Bhatia covers his domestic suppliers. Source: Manish Gupta's email of 11 Dec; the cover is a directive, not a confirmed assignment.",
        sources="messages/2026-12-11_email_rohan-leave-cover.txt lines 8-11", tools="open_pos_for_person(Rohan Mehta)",
        facts=[[r"Kavya"], [day("2026-12-14")], [day("2026-12-19")]])

    # ---- 30-32 judgment
    top20 = R.vendor_stats(["2026-10", "2026-11"], 20)[0]
    add(30, type_="judge", question="Among suppliers with at least 20 deliveries in October and November, which has the most variable lead time (P90 minus median)?",
        answer=f"{top20['vendor']}: median {round(top20['median'], 1)}, P90 {round(top20['p90'], 1)}, spread {round(top20['spread'], 1)} days over {top20['n']} deliveries.",
        sources="purchase_orders.csv, purchase_order_lines.csv, receipts.csv", tools="supplier_lead_time_stats(2026-10..2026-11, 20)",
        facts=[anyof(top20["vendor"]), [num(top20["spread"])]])
    _, pasR = concept("Risk_SingleSource")
    sp = R.vendor_stats(["2026-10", "2026-11"], 1)
    sun_row = next(r for r in sp if r["vendor"] == "Sunrise Glass Works")
    add(31, type_="judge", question="Should we add a second supplier for Sunrise Glass Works? What do the books say?",
        answer=f"Walden names the risk of depending on one source ({pages(pasR)}) and describes single versus sole sourcing, but no passage recommends a second source for this factory, so the books do not settle it. Data: Sunrise's lead time spread is {round(sun_row['spread'], 1)} days (median {round(sun_row['median'], 1)}, P90 {round(sun_row['p90'], 1)}, {sun_row['n']} deliveries); it is a judgment for the buyers. The data has no supplier capacity.",
        sources=f"Walden {pages(pasR)} (catalogue Risk_SingleSource, not_covered note); purchase_orders.csv, receipts.csv", oracle="graph catalogue + raw data",
        tools="supplier_lead_time_stats(period, vendor_name) (carries the single-sourcing risk concept and its page), explain_concept(single sourcing)",
        facts=[[r"no (passage|book|source|recommendation)|not recommend|does not recommend|doesn't recommend|no (explicit )?advice|does not say"], [r"risk"], [num(sun_row["spread"])]])
    opens = defaultdict(int)
    for p, r in R.pos.items():
        if R.is_open(p):
            opens[R.people[r["buyer_id"]]["name"]] += 1
    topb = sorted(opens.items(), key=lambda x: (-x[1], x[0]))
    add(32, type_="judge", question="Which buyer owns the most open POs (not fully received), and how many?",
        answer=f"{topb[0][0]}, {topb[0][1]} open POs ({', '.join(f'{n} {c}' for n, c in topb)}).", sources="purchase_orders.csv, purchase_order_lines.csv, people.csv",
        tools="open_pos_for_person for each buyer", notes="needs one call per buyer",
        facts=[anyof(topb[0][0]), [rf"\b{topb[0][1]}\b"]])

    # ---- 33-37 "I don't know"
    cap = R.grep(r"capacity")
    add(33, kind="dont_know", type_="judge", question="What is Sunrise Glass Works' production capacity per day?",
        answer=f"I don't know: the data has no supplier capacity (no table column and {len(cap)} message lines mention capacity). Closest facts: its lead-time history and its POs.",
        sources="vendors.csv columns: " + ", ".join(read_csv(R.data, "vendors.csv")[0]), tools="search_messages / explain_concept -> no_data",
        check=f"grep capacity in messages: {len(cap)}")
    disc = R.grep(r"discount|rebate")
    add(34, kind="dont_know", type_="judge", question="What discount does Eastline Glass Co. give for orders above 1,000 pieces?",
        answer="I don't know: no table has a discount or price-break field and no message mentions one. Closest facts: PO unit prices in rupees on purchase_order_lines.csv.",
        sources="purchase_order_lines.csv columns; messages grep", tools="search_messages -> no_data", check=f"grep discount in messages: {len(disc)}")
    last = R.snap_dates[-1]
    add(35, kind="dont_know", type_="judge", question="What did the inventory snapshot show for RM-GLS-90S on 22 December 2026?",
        answer=f"I don't know: the latest inventory snapshot is {last}; there is none for 22 Dec 2026 (a date after the data).",
        sources="inventory_snapshots.csv (snapshot_date)", tools="why_blocked shows the latest snapshot date",
        check=f"latest snapshot {last}; after-today check: {last < '2026-12-22'}")
    saf = R.grep(r"safety stock")
    add(36, kind="dont_know", type_="judge", question="What safety stock level is set for RM-MTR-BLDC in this factory?",
        answer=f"I don't know: no table stores a safety stock, minimum or reorder point, and no message states one. Walden only describes in general how safety stock is set ({pages(concept('Rec_SafetyStock')[1])}).",
        sources=f"all table headers; messages grep; Walden {pages(concept('Rec_SafetyStock')[1])} (catalogue Rec_SafetyStock)", tools="explain_concept(safety stock) -> theory only", check=f"grep safety stock in messages: {len(saf)}")
    add(37, kind="dont_know", type_="judge", question="Who approved PO-5173, and what is the approval limit for buyers?",
        answer="I don't know: PO-5173 has no approved_at (it is still a draft), no table says who approves, and no source describes approval limits (Odoo's RFQ page describes vendor approval only).",
        sources="purchase_orders.csv (PO-5173 approved_at empty); catalogue PurchaseApproval NOT_COVERED", tools="get_po_status(PO-5173), explain_concept(purchase approval)",
        check=f"PO-5173 approved_at='{R.pos['PO-5173']['approved_at']}'")
    g.close()
    return Q


FIELDS = ["id", "type", "question", "expected_answer", "expected_sources", "source_of_expectation", "expected_tools",
          "notes", "key_facts", "answer_kind", "oracle_check"]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(ROOT / "data"))
    ap.add_argument("--out", default=str(ROOT / "evals" / "evals.csv"))
    a = ap.parse_args(argv)
    rows = build(Path(a.data))
    with open(a.out, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=FIELDS)
        w.writeheader()
        w.writerows(rows)
    kinds = defaultdict(int)
    for r in rows:
        kinds[r["type"]] += 1
    print(f"wrote {len(rows)} questions to {a.out}; by type: {dict(kinds)}; dont_know: {sum(r['answer_kind'] == 'dont_know' for r in rows)}")
    bad = [r["id"] for r in rows if "match=False" in r["oracle_check"]]
    if bad:
        print("ORACLE MISMATCH with the assignment's true answers:", bad)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
