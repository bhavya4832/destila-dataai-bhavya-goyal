"""Scripted stand-ins for the language model, used only to test the eval pipeline offline (no network, no key).

They are NOT a measure of any real model. They do three things a model would: choose a tool from the question, read the
tool results, and write an answer. The graph fake picks tools with simple patterns on the question and answers with the
tool output itself, so a "correct" fake score means "the tool output contained the key facts", not that a model could
find them. The baseline fake searches for the ids and words in the question. Both abstain ("I don't know") when every
tool result says no data, or when the question asks for something the data is known not to hold (cue words below).
"""
from __future__ import annotations

import json
import re

MONTHS = {"january": "01", "february": "02", "march": "03", "april": "04", "may": "05", "june": "06", "july": "07",
          "august": "08", "september": "09", "october": "10", "november": "11", "december": "12"}
CUES = re.compile(r"capacity|discount|safety stock level|approval limit|22 december", re.I)
ABSTAIN = "I don't know: the tools returned no data for this."
VENDOR_RX = re.compile(r"\b((?:[A-Z][\w&']+ )+(?:Works|Co\.|Processors|Components|GmbH|Plastics|Cartons|Foam|Industries))")


def _resp(content="", calls=None, p=120, c=20):
    msg = {"role": "assistant", "content": content}
    if calls:
        msg["tool_calls"] = [{"function": {"name": n, "arguments": a}} for n, a in calls]
    return {"message": msg, "prompt_eval_count": p, "eval_count": c}


def _question(messages):
    return next(m["content"] for m in messages if m["role"] == "user")


def _tool_results(messages):
    out = []
    for m in messages:
        if m["role"] == "tool":
            try:
                out.append(json.loads(m["content"]))
            except ValueError:
                out.append({"error": "unparsable"})
    return out


def graph_routes(q: str) -> list[tuple[str, dict]]:
    ql = q.lower()
    calls: list[tuple[str, dict]] = []
    pos = list(dict.fromkeys(re.findall(r"\bPO-\d{4}\b", q)))
    sos = list(dict.fromkeys(re.findall(r"\bSO-\d{3}\b", q)))
    vend = VENDOR_RX.search(q)
    for term in ("lead time", "safety stock", "bill of materials", "sole sourcing", "single sourcing"):
        if term in ql and ("walden" in ql or "what is lead time" in ql or "difference" in ql or "second supplier" in ql
                           or "safety stock is set" in ql or "safety stock level" in ql):
            calls.append(("explain_concept", {"term": term}))
    if "difference between single sourcing and sole" in ql:
        calls = [("explain_concept", {"term": "sole sourcing"}), ("explain_concept", {"term": "single sourcing"})]
    mc = re.search(r"how many pos were created in (\w+)", ql)
    if mc:
        calls.append(("count_pos", {"month": f"2026-{MONTHS[mc.group(1)]}", "date_field": "created", "received": "any"}))
    if re.search(r"how many pos approved in (\w+)", ql):
        m = MONTHS[re.search(r"how many pos approved in (\w+)", ql).group(1)]
        calls.append(("count_pos", {"month": f"2026-{m}", "received": "false"}))
    if "median" in ql and vend:
        calls.append(("supplier_lead_time_stats", {"period": "2026-10..2026-11", "vendor_name": vend.group(1)}))
    m = re.search(r"at least (\d+) deliveries", ql)
    if m:
        calls.append(("supplier_lead_time_stats", {"period": "2026-10..2026-11", "min_deliveries": int(m.group(1))}))
        if "what do the books suggest" in ql:
            calls.append(("explain_concept", {"term": "safety stock"}))
    if "second supplier" in ql and vend:
        calls.append(("supplier_lead_time_stats", {"period": "2026-10..2026-11", "vendor_name": vend.group(1)}))
    if re.search(r"\b(january|draft plan)\b.*\b(plan|value)\b|blocks? the most value|january draft", ql):
        calls.append(("plan_value_blockers", {"plan_version": "january draft"}))
    if "planning meeting" in ql:
        calls.append(("search_messages", {"entity_or_keyword": "January draft plan"}))
    if "which buyer owns the most" in ql:
        calls += [("open_pos_for_person", {"name": n}) for n in ("Rohan Mehta", "Arjun Bhatia", "Kavya Nair")]
    elif re.search(r"rohan.*(leave|open pos)|(leave|covers).*rohan|rohan's open", ql):
        calls.append(("open_pos_for_person", {"name": "Rohan Mehta"}))
    for po in pos:
        calls.append(("get_po_status", {"po_id": po}))
        calls.append(("search_messages", {"entity_or_keyword": po}))
    for so in sos:
        d = re.search(r"(\d{1,2}) dec", ql)
        a = {"so_id": so}
        if d and "build" in ql:
            a["date"] = f"2026-12-{int(d.group(1)):02d}"
        calls.append(("why_blocked", a))
        if re.search(r"plan|built|bill of materials|finished goods use", ql):
            calls.append(("get_order_details", {"so_id": so}))
    if "toughened glass for so-" in ql and not sos:
        calls.append(("why_blocked", {"so_id": "SO-179"}))
    if "finished goods use" in ql and "SO-179" in q:
        calls.append(("get_order_details", {"so_id": "SO-179"}))
    if not calls:
        key = next((w for w in ("capacity", "discount", "safety stock", "approv") if w in ql), None)
        if key:
            calls = [("search_messages", {"entity_or_keyword": key}), ("explain_concept", {"term": key})]
        elif vend:
            calls = [("search_messages", {"entity_or_keyword": vend.group(1)})]
        else:
            calls = [("search_messages", {"entity_or_keyword": " ".join(re.findall(r"[A-Za-z0-9-]{4,}", q)[:4])})]
    seen, out = set(), []
    for n, a in calls:
        k = (n, json.dumps(a, sort_keys=True))
        if k not in seen:
            seen.add(k)
            out.append((n, a))
    return out


def graph_chat():
    def chat(messages, tools):
        q = _question(messages)
        results = _tool_results(messages)
        if not results:
            return _resp(calls=graph_routes(q))
        if CUES.search(q) or all(r.get("no_data") for r in results):
            miss = "; ".join(str(m) for r in results for m in r.get("missing", []))[:300]
            return _resp(f"{ABSTAIN} {miss}".strip())
        body = " ".join(json.dumps(r, ensure_ascii=False, separators=(",", ":"))[:9000] for r in results if not r.get("no_data"))
        return _resp("Answer from the tool results: " + body, p=900, c=300)
    return chat


def baseline_chat():
    def chat(messages, tools):
        q = _question(messages)
        results = _tool_results(messages)
        if not results:
            ids = re.findall(r"\b(?:PO|SO|GRN)-\d{3,5}\b", q)
            vend = VENDOR_RX.search(q)
            words = [w for w in re.findall(r"[A-Za-z]{5,}", q) if w.lower() not in ("which", "where", "should", "about")]
            query = " ".join(ids + ([vend.group(1)] if vend else []) + words[:3]) or q
            return _resp(calls=[("search_text", {"query": query})])
        lines = [x for r in results for x in r.get("lines", [])]
        if CUES.search(q) or not lines:
            return _resp(f"{ABSTAIN} The search found no matching lines." if not lines else ABSTAIN)
        return _resp("Lines found: " + " | ".join(f"[{x['source']}] {x['text']}" for x in lines[:12]), p=700, c=200)
    return chat
