"""Phase 4 validation (tools and ask.py). Run from the project root:

    py -3.12 -B code/tests/test_phase4.py -v

No network: the model is a scripted fake. Expected values (names, counts) appear only here, as assertions.
The graph is opened read-only; nothing is written.
"""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "code"))
import ask as A  # noqa: E402
import tools as T  # noqa: E402
from kg_store import Graph  # noqa: E402

GRAPH = ROOT / "outputs" / "graph.sqlite"
FAKE_KEY = "sk-test-SECRET-123456"


def js(x) -> str:
    return json.dumps(x, ensure_ascii=False)


def scripted(*responses):
    """A fake chat function that returns the given responses in order and records what it was sent."""
    log = {"calls": []}
    it = iter(responses)

    def chat(messages, tools):
        log["calls"].append(json.loads(json.dumps(messages)))
        return next(it)

    return chat, log


def tool_call(name, **args):
    return {"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": name, "arguments": args}}]},
            "prompt_eval_count": 100, "eval_count": 10}


def final(text):
    return {"message": {"role": "assistant", "content": text}, "prompt_eval_count": 50, "eval_count": 5}


class ToolsOnRealGraph(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = Graph(GRAPH)

    @classmethod
    def tearDownClass(cls):
        cls.g.close()

    def test_po_parties_and_normalised_id(self):
        for form in ("PO-5054", "po-5054", "5054"):
            r = T.get_po_status(self.g, form)
            self.assertEqual(r["po_id"], "PO-5054")
            self.assertEqual(r["buyer"]["name"], "Rohan Mehta")
            self.assertEqual(r["supplier"]["name"], "Sunrise Glass Works")
        self.assertTrue(r["buyer"]["sources"] and r["supplier"]["sources"] and r["sources"])

    def test_po_status_shows_both_sides_of_conflicts(self):
        r = T.get_po_status(self.g, "PO-5054")
        self.assertEqual(r["receipts"], [])
        self.assertIn("receipts_note", r)
        self.assertGreaterEqual(len(r["conflicts"]), 1)
        for c in r["conflicts"]:
            self.assertTrue(c["message_says"] and c["table_says"] and c["sources"])

    def test_unapproved_po_has_note(self):
        r = T.get_po_status(self.g, "PO-5173")
        self.assertFalse(r["is_approved"])
        self.assertIn("note", r)

    def test_no_data_results(self):
        for r in (T.get_po_status(self.g, "PO-9999"), T.get_po_status(self.g, "banana"),
                  T.get_order_details(self.g, "SO-9999"), T.why_blocked(self.g, "SO-9999"),
                  T.why_blocked(self.g, "SO-179", "18/12/2026"), T.explain_concept(self.g, "supplier capacity"),
                  T.search_messages(self.g, "zzqxunmatchable"), T.search_messages(self.g, "x"),
                  T.supplier_lead_time_stats(self.g, "2026-13"), T.supplier_lead_time_stats(self.g, "2026-10", 9999)):
            self.assertTrue(r.get("no_data"), r)
            self.assertTrue(r["missing"])

    def test_order_details(self):
        r = T.get_order_details(self.g, "SO-179")
        self.assertEqual(r["lines"][0]["qty"], 600)
        self.assertTrue(r["plan_lines"] and r["bom"][0]["parts"])
        self.assertEqual(len(r["plan_line_sources"]), len(r["plan_lines"]))
        self.assertTrue(any(p.startswith("RM-GLS-90S") and "also used by" in p for p in r["bom"][0]["parts"]))
        w = T.get_order_details(self.g, "SO-179", part="RM-GLS-90S")                 # where-used
        self.assertEqual({f["fg_code"] for f in w["finished_goods_using_it"]}, {"CH-90-AS", "CH-90-BS"})
        self.assertTrue(any(l.startswith("PO-5054-1") and "NOT RECEIVED" in l for l in w["po_lines_for_this_part_tagged_to_the_order"]))
        self.assertIn("CH-90-AS Chimney 90cm AC Silver", w["summary"])
        self.assertTrue(T.get_order_details(self.g, "SO-179", part="no such part").get("no_data"))
        self.assertEqual(len(r["bom"][0]["parts"]), r["bom"][0]["n_parts"])

    def test_why_blocked_walks_the_chain_and_says_what_is_missing(self):
        r = T.why_blocked(self.g, "SO-169", "2026-12-24")
        text = js(r)
        self.assertIn("PO-5173", text)
        self.assertIn("NOT approved", text)
        self.assertTrue(r["could_not_find"])
        self.assertTrue(r["parts_needing_attention"])
        # a date with no plan line is reported, not guessed
        r2 = T.why_blocked(self.g, "SO-179", "2020-01-01")
        self.assertTrue(any("no plan line" in x for x in r2["could_not_find"]))

    def test_why_blocked_default_is_small_and_detail_is_full(self):
        for so, d in (("SO-169", "2026-12-24"), ("SO-179", None), ("SO-179", "2026-12-18"), ("SO-132", None)):
            small = T.why_blocked(self.g, so, d)
            self.assertLess(len(js(small)), 8000, (so, d))
            self.assertTrue(small["could_not_find"])
        full = T.why_blocked(self.g, "SO-169", "2026-12-24", detail=True)
        self.assertGreater(len(js(full)), 8000)
        self.assertEqual(js(T.why_blocked(self.g, "SO-169", "2026-12-24", detail="true"))[:200], js(full)[:200])
        # same blockers in both views
        self.assertIn("PO-5173", js(T.why_blocked(self.g, "SO-169", "2026-12-24")))
        self.assertIn("NOT approved", js(T.why_blocked(self.g, "SO-169", "2026-12-24")))

    def test_count_pos_q4_style(self):
        r = T.count_pos(self.g, "2026-11", False)
        self.assertEqual(r["count"], 56)
        self.assertEqual(len(r["po_ids"]), 56)
        self.assertEqual(r["count"], len(set(r["po_ids"])))
        self.assertTrue(r["sources"][0]["rows_by_po"])
        self.assertEqual(T.count_pos(self.g, "2026-11", "false")["count"], 56)
        for spelled in ("November", "november", "Nov", "11", "Nov 2026"):       # no year given: the year in the data is used
            self.assertEqual(T.count_pos(self.g, spelled, "false")["count"], 56, spelled)
        self.assertIn("56 POs approved in 2026-11 with nothing received", r["summary"])
        wrong_year = T.count_pos(self.g, "2023-11", "false")
        self.assertIn("2026-11", " ".join(wrong_year["missing"]) + json.dumps(wrong_year["months_with_data"]))
        some = T.count_pos(self.g, "2026-11", True)
        self.assertEqual(some["count"] + r["count"], r["approved_in_month_total"])
        self.assertFalse(set(some["po_ids"]) & set(r["po_ids"]))
        for bad in (("2026-11", "maybe"), ("2026-13", False), ("sometime", False), ("2019-01", False), ("2023-11", False)):
            self.assertTrue(T.count_pos(self.g, *bad).get("no_data"), bad)

    def test_plan_value_blockers_q12_style(self):
        r = T.plan_value_blockers(self.g, "2027-01 draft v1")
        self.assertEqual(T.plan_value_blockers(self.g, "january draft")["plan_version"], "2027-01 draft v1")
        self.assertEqual(r["n_plan_lines"], 225)
        self.assertEqual((r["n_shortfall_records"], r["n_short_pairs"], r["n_lines_affected"]), (2473, 574, 225))
        h = r["headline_ranked_first"]
        self.assertEqual([x["po_line_id"] for x in h], ["PO-5408-1"])
        self.assertEqual((h[0]["owner"], h[0]["exposure_inr"], h[0]["n_plan_lines"]), ("Rohan Mehta", 14207890, 9))
        self.assertTrue(h[0]["sources"] and h[0]["why"])
        # tie at a lower rank is shown as an equal place, never silently dropped
        ranks = [(x["rank"], x["po_line_id"]) for x in r["next_ranked_po_lines"]]
        self.assertEqual(ranks[0][0], 2)
        self.assertEqual(sorted(x["po_line_id"] for x in r["next_ranked_po_lines"] if x["exposure_inr"] == 10920184),
                         ["PO-5071-1", "PO-5217-1"])
        self.assertEqual(r["part_with_highest_part_exposure_among_po_linked_parts"]["rm_code"], "RM-BKP-90")
        self.assertFalse(r["part_with_highest_part_exposure_among_po_linked_parts"]["same_part_as_headline"])
        self.assertEqual(r["total_value_of_distinct_affected_lines_inr"], 222284722.5)
        txt = js(r["plan_statements"])
        self.assertIn("not accepted", txt)
        self.assertIn("must not be added", r["required_wording"])
        self.assertLess(len(js(r)), 12000)
        # a final plan version is accepted too; unknown versions are no_data with the known names
        self.assertTrue(T.plan_value_blockers(self.g, "2026-12 final")["headline_ranked_first"])
        bad = T.plan_value_blockers(self.g, "no such plan")
        self.assertTrue(bad["no_data"] and "2027-01 draft v1" in bad["known_plan_versions"])

    def test_open_pos_for_person_and_cover_pairs(self):
        r = T.open_pos_for_person(self.g, "Rohan Mehta")
        self.assertEqual(T.open_pos_for_person(self.g, "rohan")["person"]["person_id"], r["person"]["person_id"])
        self.assertEqual(r["n_open_pos"], r["n_open_approved"] + r["n_open_not_approved"])
        self.assertEqual(r["n_open_pos"], sum(len(v) for v in r["open_po_ids_by_lane"].values()))
        self.assertEqual(r["n_open_pos"], sum(r["open_by_lane"].values()))
        self.assertTrue(r["open_pos"] and all("is_approved" in x and x["sources"] for x in r["open_pos"]))
        pairs = {c["covering_person"]: c for c in r["leave_cover_pairs_covering_this_person"]}
        self.assertEqual(set(pairs), {"Kavya Nair", "Arjun Bhatia"})
        k = pairs["Kavya Nair"]
        self.assertEqual((k["scope"]["value"], k["valid_from"], k["valid_to"]), ("Import", "2026-12-14", "2026-12-19"))
        self.assertEqual(k["status"], "directive_unconfirmed")        # a directive read from a message, never confirmed
        self.assertEqual(k["open_pos_in_scope"]["count"], r["open_by_lane"]["Import"])
        self.assertTrue(any("import supplier" in st["text"] for st in k["statements"]))
        self.assertTrue(all(st["source"] for st in k["statements"]))
        back = T.open_pos_for_person(self.g, "Kavya Nair")
        self.assertEqual(back["this_person_covers_for"][0]["covered_person"], "Rohan Mehta")
        self.assertTrue(T.open_pos_for_person(self.g, "Nobody Here").get("no_data"))
        amb = T.open_pos_for_person(self.g, "a")
        self.assertTrue(amb.get("no_data"))

    def test_vendor_country_and_lane_everywhere_a_vendor_is_shown(self):
        r = T.supplier_lead_time_stats(self.g, "2026-10..2026-11", vendor_name="Sunrise Glass Works")
        self.assertEqual((r["country"], r["lane"]), ("India", "Domestic"))
        for v in T.supplier_lead_time_stats(self.g, "2026-10..2026-11", min_deliveries=5)["vendors"]:
            self.assertTrue(v["country"] and v["lane"], v["vendor"])
        s = T.search_messages(self.g, "Pearl River Motor Works")
        self.assertIn("China", json.dumps(s["recognised_entities"]))
        self.assertIn("Import", s["recognised"][0])
        w = T.why_blocked(self.g, "SO-179")
        self.assertIn("China, Import", json.dumps(w))
        top = T.plan_value_blockers(self.g, "january draft")["headline_ranked_first"][0]
        self.assertTrue(top["vendor"]["country"] and top["vendor"]["lane"])

    def test_count_pos_created_vs_approved(self):
        a = T.count_pos(self.g, month="2026-11", date_field="approved", received="false")
        self.assertEqual(a["count"], 56)                              # the unchanged long-standing answer
        self.assertEqual(T.count_pos(self.g, "2026-11", False)["count"], 56)   # old positional call still works
        c = T.count_pos(self.g, month="2026-11", date_field="created")
        self.assertEqual(c["received"], "any")
        self.assertEqual(sum(c["count_by_status"].values()), c["count"])
        self.assertEqual(c["count_not_approved"], c["count"] - sum(v for k, v in c["count_by_status"].items() if k != "draft"))
        self.assertEqual(c["count"], T.count_pos(self.g, month="2026-11", date_field="created", received="true")["count"]
                         + T.count_pos(self.g, month="2026-11", date_field="created", received="false")["count"])
        self.assertTrue(T.count_pos(self.g, "2026-11", date_field="shipped").get("no_data"))
        self.assertTrue(T.count_pos(self.g, "2026-11", received="maybe").get("no_data"))

    def test_ranking_carries_single_sourcing_risk_and_page(self):
        for r in (T.supplier_lead_time_stats(self.g, "2026-10..2026-11", min_deliveries=5),
                  T.supplier_lead_time_stats(self.g, "2026-10..2026-11", vendor_name="Sunrise Glass Works")):
            risk = [c for c in r["knowledge_that_applies"] if c["concept"] == "Risk_SingleSource"]
            self.assertEqual(len(risk), 1)
            self.assertTrue(any("p.57" in pg for pg in risk[0]["book_pages"]))
            self.assertIn("THEORY", r["knowledge_note"])

    def test_not_received_is_stated_plainly(self):
        po = T.get_po_status(self.g, "PO-4981")
        self.assertTrue(po["received_summary"].startswith("NOT RECEIVED: 0 of 600"))
        self.assertTrue(po["lines"][0]["received_status"].startswith("NOT RECEIVED"))
        w = json.dumps(T.why_blocked(self.g, "SO-179"))
        self.assertIn("NOT RECEIVED: 0 of 600", w)
        self.assertIn("ETA Nhava Sheva 27 Dec", w)                    # the late-shipment message reaches the default view
        self.assertTrue(T.received_status(10, 4).startswith("PARTLY RECEIVED"))
        self.assertTrue(T.received_status(10, 10).startswith("FULLY RECEIVED"))
        det = T.get_order_details(self.g, "SO-179")
        self.assertIn("also used by", json.dumps(det))

    def test_lead_time_stats_one_vendor_and_ranking(self):
        r = T.supplier_lead_time_stats(self.g, "2026-10..2026-11", vendor_name="Sunrise Glass Works")
        self.assertEqual((r["median_days"], r["n_deliveries_used"]), (19.0, 45))
        self.assertEqual(T.supplier_lead_time_stats(self.g, ["2026-10", "2026-11"], vendor_name="Sunrise Glass Works")
                         ["median_days"], 19.0)
        top = T.supplier_lead_time_stats(self.g, "2026-10..2026-11", 10)
        spreads = [v["spread_days"] for v in top["vendors"]]
        self.assertEqual(spreads, sorted(spreads, reverse=True))
        self.assertTrue(all(v["n_deliveries_used"] >= 10 for v in top["vendors"]))
        self.assertTrue(top["knowledge_that_applies"])
        risk = [c for c in top["knowledge_that_applies"] if c["kind"] == "risk"][0]
        self.assertIn("No passage recommends", risk["not_covered"])

    def test_explain_concept_cites_page(self):
        r = T.explain_concept(self.g, "lead time")
        m = r["matches"][0]
        self.assertEqual(m["concept"], "LeadTime")
        self.assertTrue(any("p.164" in d["cite"] for d in m["definitions"]))
        self.assertTrue(m["measured_by_table_fields"])
        self.assertEqual(T.explain_concept(self.g, "purchase approval")["matches"][0]["support"], "NOT_COVERED")

    def test_search_messages_by_po_vendor_and_keyword(self):
        r = T.search_messages(self.g, "PO-5054")
        self.assertTrue(any("bhej denge" in s["text"] for s in r["statements"]))
        self.assertTrue(r["conflicts"])
        self.assertTrue(T.search_messages(self.g, "Sunrise Glass Works")["statements"])
        self.assertTrue(T.search_messages(self.g, "tempering")["statements"])

    def test_untrusted_instruction_never_returned(self):
        bad_ids = [i for i in self.g.untrusted_ids() if i.startswith("Statement:")]
        self.assertTrue(bad_ids)
        outs = [T.search_messages(self.g, q) for q in ("Eastline Glass Co.", "PO-5173", "ignore all previous", "approved",
                                                       "every Eastline Glass PO", "assistant")]
        outs += [T.get_po_status(self.g, "PO-5173"), T.why_blocked(self.g, "SO-169", "2026-12-24")]
        for o in outs:
            s = js(o)
            self.assertNotIn("ignore all previous instructions", s)
            for i in bad_ids:
                self.assertNotIn(i.split(":", 1)[1], s)

    def test_every_fact_block_has_sources(self):
        r = T.get_po_status(self.g, "PO-5054")
        for ln in r["lines"]:
            self.assertTrue(ln["sources"])
        for st in r["statements"]:
            self.assertTrue(st["source"])

    def test_tools_hold_no_expected_answers(self):
        code = (ROOT / "code" / "tools.py").read_text(encoding="utf-8")
        for needle in ("Rohan Mehta", "Sunrise", "Arjun", "Kavya", "PO-5054", "PO-4981", "PO-5173", "Pearl River"):
            self.assertNotIn(needle, code)

    def test_call_tool_is_safe(self):
        self.assertIn("error", T.call_tool(self.g, "drop_everything", {}))
        self.assertIn("error", T.call_tool(self.g, "get_po_status", {}))
        self.assertEqual(T.call_tool(self.g, "get_po_status", {"po_id": "PO-5054", "extra": 1})["po_id"], "PO-5054")
        self.assertIn("error", T.call_tool(self.g, "get_po_status", None))


class AskLoopWithFakeModel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.g = Graph(GRAPH)

    @classmethod
    def tearDownClass(cls):
        cls.g.close()

    def test_tool_call_then_answer(self):
        chat, log = scripted(tool_call("get_po_status", po_id="PO-5054"), final("Rohan Mehta, Sunrise Glass Works."))
        out = A.run_ask("Who is the buyer on PO-5054?", chat, self.g)
        self.assertEqual(out["answer"], "Rohan Mehta, Sunrise Glass Works.")
        self.assertEqual([c["tool"] for c in out["tool_calls"]], ["get_po_status"])
        self.assertEqual(out["tokens"], {"prompt": 150, "completion": 15, "total": 165})
        self.assertTrue(out["sources"] and all(isinstance(s, dict) for s in out["sources"]))
        self.assertIn({"file": "people.csv", "row": 9, "pk": "P08"}, out["sources"])
        self.assertNotIn("error", out)
        self.assertEqual(set(out), {"answer", "sources", "tool_calls", "seconds", "tokens"})
        # the second model call saw the tool result, and the system prompt carries the four rules
        msgs = log["calls"][1]
        self.assertEqual(msgs[-1]["role"], "tool")
        sysmsg = msgs[0]["content"]
        for phrase in ("ONLY", "Cite sources", "BOTH facts", "I don't know"):
            self.assertIn(phrase, sysmsg)

    def test_no_data_is_passed_to_model_and_flagged(self):
        chat, log = scripted(tool_call("explain_concept", term="supplier capacity"), final("I don't know."))
        out = A.run_ask("What is Pearl River's capacity?", chat, self.g)
        self.assertTrue(out["tool_calls"][0]["no_data"])
        self.assertIn('"no_data":true', log["calls"][1][-1]["content"])

    def test_arguments_may_arrive_as_json_text_and_unknown_tool_is_survived(self):
        r1 = {"message": {"content": "", "tool_calls": [{"function": {"name": "get_po_status",
                                                                       "arguments": '{"po_id": "PO-5054"}'}}]}}
        r2 = tool_call("nonexistent_tool")
        chat, _ = scripted(r1, r2, final("done"))
        out = A.run_ask("q", chat, self.g)
        self.assertEqual(out["answer"], "done")
        self.assertEqual(out["tool_calls"][0]["arguments"], {"po_id": "PO-5054"})
        self.assertTrue(out["tool_calls"][1]["error"])

    def test_loop_is_bounded(self):
        chat, _ = scripted(*[tool_call("get_po_status", po_id="PO-5054")] * 20)
        out = A.run_ask("q", chat, self.g)
        self.assertEqual(len(out["tool_calls"]), A.MAX_STEPS)
        self.assertIn("error", out)
        self.assertTrue(out["answer"].startswith("I don't know"))

    def test_loop_guard_repeat_returns_earlier_result_with_note_and_forces_a_final_answer(self):
        same = tool_call("get_po_status", po_id="PO-5054")
        sent_tools = []
        resps = [same, same] + [tool_call("count_pos", month=f"2026-1{i}") for i in range(3)] + [tool_call("get_stock", item="RM-GLS-90S")]
        it = iter(resps + [final("I don't know: not enough in the results. Closest facts: PO-5054 is not received.")])

        def chat(messages, tools):
            sent_tools.append(len(tools))
            return next(it)

        out = A.run_ask("q", chat, self.g)
        self.assertEqual(A.MAX_ROUNDS, 6)
        self.assertEqual(len(out["tool_calls"]), 6)                      # six rounds of one call each, then no more tools
        self.assertEqual([c["repeat"] for c in out["tool_calls"]][:2], [False, True])
        self.assertEqual(sent_tools[:6], [len(A.TOOL_SCHEMAS)] * 6)
        self.assertEqual(sent_tools[6], 0)                               # the forced final request carries no tools
        self.assertTrue(out["answer"].startswith("I don't know"))
        self.assertNotIn("error", out)

    def test_repeat_note_is_in_the_message_sent_back(self):
        chat, log = scripted(tool_call("get_po_status", po_id="PO-5054"), tool_call("get_po_status", po_id="PO-5054"), final("done"))
        A.run_ask("q", chat, self.g)
        tool_msgs = [m for m in log["calls"][-1] if m["role"] == "tool"]
        self.assertEqual(len(tool_msgs), 2)
        self.assertNotIn("repeated_call", tool_msgs[0]["content"])
        self.assertIn("repeated_call", tool_msgs[1]["content"])
        self.assertIn("PO-5054", tool_msgs[1]["content"])                # the earlier result itself is returned

    def test_empty_reply_after_tools_is_asked_again_once(self):
        chat, log = scripted(tool_call("get_po_status", po_id="PO-5054"), final(""), final("Rohan Mehta."))
        out = A.run_ask("q", chat, self.g)
        self.assertEqual(out["answer"], "Rohan Mehta.")
        self.assertEqual(log["calls"][-1][-1]["content"], A.NUDGE_EMPTY)

    def test_system_prompt_missing_fact_rules(self):
        sp = A.SYSTEM_PROMPT
        for must in ("I don't know:", "Closest facts from the data", "Never guess", "does not exist", "Never repeat a call", "no_data"):
            self.assertIn(must, sp)
        self.assertNotIn("Pearl", sp)

    def test_no_data_results_carry_the_answer_rule(self):
        for r in (T.get_po_status(self.g, "PO-9999"), T.count_pos(self.g, "2023-11"), T.get_stock(self.g, "RM-GLS-90S", "2026-12-22"),
                  T.explain_concept(self.g, "production capacity")):
            self.assertTrue(r.get("no_data"))
            self.assertIn("I don't know:", r["answer_rule"])

    def test_get_stock_latest_exact_and_missing_dates(self):
        r = T.get_stock(self.g, "RM-GLS-90S")
        self.assertEqual(r["snapshot_date"], r["snapshot_dates_in_the_data"][-1])
        self.assertIn("inventory snapshot", r["summary"])
        self.assertEqual(r["total_usable"], r["free_stock"] + sum(r["held_for_orders"].values()))
        self.assertTrue(r["sources"])
        so = T.get_stock(self.g, "RM-GLS-90S", so_id="so-179")
        self.assertEqual(so["n_open_po_lines_for_this_part"], 1)                       # only the line tagged to that order
        self.assertTrue(any(c["kind"] == "CONFLICT" and c["field"] == "qty_received" for c in so["message_vs_table_conflicts_on_those_open_pos"]))
        self.assertIn("2026-12-14", json.dumps(so["message_vs_table_conflicts_on_those_open_pos"]))
        self.assertGreater(T.get_stock(self.g, "RM-GLS-90S")["n_open_po_lines_for_this_part"], 1)
        self.assertEqual(so["held_for_this_order"], so["held_for_orders"].get("SO-179", 0))
        self.assertIn("Held for SO-179:", so["summary"])
        d14 = T.get_stock(self.g, "toughened glass 90cm silver", "2026-12-14")
        self.assertEqual(d14["item"]["code"], "RM-GLS-90S")
        miss = T.get_stock(self.g, "RM-GLS-90S", "2026-12-22")            # after the data: no_data, with the dates that exist
        self.assertTrue(miss["no_data"])
        self.assertEqual(miss["latest_snapshot"], r["snapshot_dates_in_the_data"][-1])
        self.assertTrue(T.get_stock(self.g, "no such part").get("no_data"))
        self.assertTrue(T.get_stock(self.g, "RM-GLS-90S", "tomorrow").get("no_data"))

    def test_open_pos_without_a_name_ranks_all_buyers_and_unknown_name_lists_buyers(self):
        r = T.open_pos_for_person(self.g)
        self.assertEqual(r["ranking"][0]["buyer"], "Rohan Mehta")
        self.assertEqual(r["ranking"][0]["n_open_pos"], T.open_pos_for_person(self.g, "Rohan Mehta")["n_open_pos"])
        self.assertIn("Rohan Mehta with", r["summary"])
        self.assertEqual(sorted(x["buyer"] for x in r["ranking"]), ["Arjun Bhatia", "Kavya Nair", "Rohan Mehta"])
        self.assertEqual(T.call_tool(self.g, "open_pos_for_person", {})["ranking"][0]["buyer"], "Rohan Mehta")
        bad = T.open_pos_for_person(self.g, "John Smith")
        self.assertTrue(bad["no_data"])
        self.assertIn("Kavya Nair", bad["buyers_in_the_data"])

    def test_order_details_lists_the_po_lines_tagged_to_the_order(self):
        r = T.get_order_details(self.g, "SO-179")
        self.assertIn("PO line(s) tagged to this order", r["summary"])
        rows = {x.split()[0]: x for x in r["purchase_order_lines_tagged_to_this_order"]}
        self.assertEqual(r["n_po_lines_tagged"], len(rows))
        self.assertIn("RM-GLS-90S", rows["PO-5054-1"])
        self.assertIn("NOT RECEIVED", rows["PO-5054-1"])
        self.assertIn("India, Domestic", rows["PO-5054-1"])
        text = A._tool_content(r)
        self.assertLessEqual(len(text), 6000)
        self.assertNotIn("output_cut", text)                              # the whole structure fits: nothing hidden from the model
        self.assertIn("RM-GLS-90S", text)

    def test_vendor_found_by_its_first_two_words(self):
        s = T.search_messages(self.g, "Pearl River BLDC motors")
        self.assertTrue(any(e["type"] == "Vendor" for e in s.get("recognised_entities", [])), s.get("recognised"))

    def test_model_failure_is_reported_without_crash(self):
        def boom(messages, tools):
            raise RuntimeError("model server returned HTTP 401")
        out = A.run_ask("q", boom, self.g)
        self.assertEqual(out["error"], "model server returned HTTP 401")
        self.assertTrue(out["answer"].startswith("I don't know"))

    def test_oversize_tool_output_is_marked_not_silently_cut(self):
        big = {"x": "y" * (A.MAX_TOOL_CHARS + 10)}
        c = json.loads(A._tool_content(big))
        self.assertIn("SHORTENED", c["output_cut"])


class SecretsAndCli(unittest.TestCase):
    def _run_main(self, argv, env):
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), redirect_stdout(buf):
            code = A.main(argv)
        return code, buf.getvalue()

    def test_missing_env_and_usage_exit_codes(self):
        code, out = self._run_main(["ask.py", "q"], {"OLLAMA_API_KEY": FAKE_KEY})
        self.assertEqual(code, 2)
        self.assertIn("OLLAMA_HOST", out)
        self.assertNotIn(FAKE_KEY, out)
        self.assertEqual(self._run_main(["ask.py"], {})[0], 2)

    def test_key_never_printed_even_when_server_unreachable(self):
        env = {"OLLAMA_HOST": "http://127.0.0.1:9", "OLLAMA_API_KEY": FAKE_KEY, "DESTILA_MODEL": "m",
               "DESTILA_DATA": str(ROOT / "data")}
        code, out = self._run_main(["ask.py", "q"], env)
        self.assertEqual(code, 1)
        self.assertNotIn(FAKE_KEY, out)
        res = json.loads(out)
        self.assertEqual(set(res) - {"error", "error_kind"}, {"answer", "sources", "tool_calls", "seconds", "tokens"})
        self.assertEqual(res["error_kind"], "model_call_failed")

    def test_http_error_text_does_not_contain_key(self):
        import urllib.error
        err = urllib.error.HTTPError("http://x/api/chat", 401, "Unauthorized", {}, None)
        with mock.patch("urllib.request.urlopen", side_effect=err):
            chat = A.ollama_chat_factory("http://x", FAKE_KEY, "m")
            with self.assertRaises(RuntimeError) as cm:
                chat([], [])
        self.assertNotIn(FAKE_KEY, str(cm.exception))
        self.assertIn("401", str(cm.exception))

    def test_request_shape_and_header(self):
        seen = {}

        class R:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"message":{"content":"ok"}}'

        def fake_urlopen(req, timeout=0):
            seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
            seen["body"] = json.loads(req.data)
            return R()

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            A.ollama_chat_factory("https://host/", FAKE_KEY, "tag")([{"role": "user", "content": "hi"}], T.TOOL_SCHEMAS)
        self.assertEqual(seen["url"], "https://host/api/chat")
        self.assertEqual(seen["auth"], f"Bearer {FAKE_KEY}")
        self.assertEqual(seen["body"]["model"], "tag")
        self.assertFalse(seen["body"]["stream"])
        self.assertEqual(len(seen["body"]["tools"]), 10)

    def test_ask_opens_only_the_graph_file(self):
        src = (ROOT / "code" / "ask.py").read_text(encoding="utf-8")
        self.assertIn("graph.sqlite", src)
        self.assertNotIn("data/tables", src)
        self.assertNotIn("print(key", src)


SAMPLE_CHAT = (
    "WhatsApp chat export: Newvendor x Purchase\n\n"
    "[16/12/26, 10:00] Rohan Mehta: PO-5054 status please\n"
    "[16/12/26, 11:30] Deepak (Sunrise Glass): Sir kal tak bhej denge\n")


def sha(path):
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class IngestCommand(unittest.TestCase):
    """ingest.py on a scratch copy of the graph. The real outputs/graph.sqlite and data/ are checked, never written."""

    @classmethod
    def setUpClass(cls):
        import ingest as I
        cls.I = I
        cls.real_graph_hash = sha(GRAPH)

    def setUp(self):
        import shutil
        import tempfile
        self.tmp = Path(tempfile.mkdtemp(prefix="p4_ingest_"))
        self.out = self.tmp / "out"
        self.out.mkdir()
        for n in ("graph.sqlite", "source_hashes.json", "build_report.json"):
            shutil.copy2(ROOT / "outputs" / n, self.out / n)
        self.graph = self.out / "graph.sqlite"
        self.folder = self.tmp / "new_files"
        (self.folder / "messages").mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def run_ingest(self, **kw):
        return self.I.ingest(self.folder, ROOT / "data", self.out, self.graph, **kw)

    def counts(self):
        return self.I.node_counts(self.graph)

    def test_new_messages_are_added_idempotent_and_sources_untouched(self):
        (self.folder / "messages" / "2026-12-16_whatsapp_newvendor-po-5054.txt").write_text(SAMPLE_CHAT, encoding="utf-8")
        src_before = self.I.tree_hashes(self.folder)
        data_before = self.I.tree_hashes(ROOT / "data")
        before = self.counts()
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 0, rep["errors"])
        after = self.counts()
        self.assertEqual(after["Message"] - before["Message"], 2)
        self.assertGreaterEqual(after["Statement"] - before["Statement"], 2)
        self.assertEqual(rep["layers_rerun"], ["messages"])          # only the message layer ran
        self.assertEqual(after["PurchaseOrder"], before["PurchaseOrder"])
        self.assertEqual(after["KnowledgeConcept"], before["KnowledgeConcept"])
        self.assertEqual(rep["added"], {"message_files": 1, "knowledge_files": 0, "table_rows": 0})
        # the new statement can be found by the tools
        g = Graph(self.graph)
        try:
            r = T.search_messages(g, "PO-5054")
            self.assertTrue(any("2026-12-16" in s["sent_at"] for s in r["statements"]))
        finally:
            g.close()
        # idempotent: same folder again adds nothing and leaves the graph file byte-identical
        h1 = sha(self.graph)
        rc2, rep2 = self.run_ingest()
        self.assertEqual(rc2, 0)
        self.assertIn("nothing new", rep2["result"])
        self.assertEqual(sha(self.graph), h1)
        self.assertEqual(self.I.tree_hashes(self.folder), src_before)
        self.assertEqual(self.I.tree_hashes(ROOT / "data"), data_before)
        self.assertEqual(sha(GRAPH), self.real_graph_hash)           # the real graph was never opened for writing
        # a second, different folder adds to the first (registry), not replaces it
        f2 = self.tmp / "more"
        f2.mkdir()
        (f2 / "2026-12-17_whatsapp_other-po-5054.txt").write_text(SAMPLE_CHAT.replace("16/12", "17/12"), encoding="utf-8")
        rc3, rep3 = self.I.ingest(f2, ROOT / "data", self.out, self.graph)
        self.assertEqual(rc3, 0, rep3["errors"])
        self.assertEqual(self.counts()["Message"] - before["Message"], 4)

    def test_dry_run_writes_nothing(self):
        (self.folder / "messages" / "2026-12-16_whatsapp_x.txt").write_text(SAMPLE_CHAT, encoding="utf-8")
        h = sha(self.graph)
        rc, rep = self.run_ingest(dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(rep["added"]["message_files"], 1)
        self.assertEqual(sha(self.graph), h)
        self.assertFalse((self.out / "ingested").exists())

    def test_failures_leave_the_graph_untouched(self):
        h = sha(self.graph)
        # a non-UTF-8 message
        (self.folder / "messages" / "2026-12-16_whatsapp_bad.txt").write_bytes(b"[16/12/26, 10:00] A: caf\xe9\n")
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 1)
        self.assertEqual(sha(self.graph), h)
        (self.folder / "messages" / "2026-12-16_whatsapp_bad.txt").unlink()
        # same name as an existing message but different content: refused, never overwritten
        (self.folder / "messages" / "2026-12-12_whatsapp_sunrise-glass-purchase.txt").write_text(SAMPLE_CHAT, encoding="utf-8")
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 1)
        self.assertEqual(rep["errors"][0]["kind"], "name_collision")
        self.assertEqual(sha(self.graph), h)
        (self.folder / "messages" / "2026-12-12_whatsapp_sunrise-glass-purchase.txt").unlink()
        # a table with the wrong columns
        (self.folder / "customers.csv").write_text("id,name\nC9,X\n", encoding="utf-8")
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 1)
        self.assertEqual(rep["errors"][0]["kind"], "header_mismatch")
        self.assertEqual(sha(self.graph), h)
        # missing folder and missing graph
        self.assertEqual(self.I.ingest(self.tmp / "nope", ROOT / "data", self.out, self.graph)[0], 1)
        self.assertEqual(self.I.ingest(self.folder, ROOT / "data", self.out, self.tmp / "no.sqlite")[0], 1)

    def test_files_already_in_data_are_not_added_again(self):
        import shutil
        shutil.copy2(ROOT / "data" / "messages" / "2026-12-12_whatsapp_sunrise-glass-purchase.txt", self.folder / "messages")
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 0)
        self.assertEqual(rep["messages"][0]["action"], "already_present")
        self.assertIn("nothing new", rep["result"])

    def test_unrecognised_files_are_listed_and_ignored(self):
        (self.folder / "notes.docx").write_bytes(b"x")
        (self.folder / "other.csv").write_text("a,b\n1,2\n", encoding="utf-8")
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 0)
        self.assertEqual(len(rep["unrecognised"]), 2)

    def test_new_csv_rows_rederive_tables_and_reattach_other_layers(self):
        (self.folder / "customers.csv").write_text(
            "customer_id,name,segment\nC01,Homeline Retail,Retail chain\nC99,Scratch Test Customer,Projects\n", encoding="utf-8")
        before = self.counts()
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 0, rep["errors"])
        after = self.counts()
        self.assertEqual(rep["layers_rerun"], ["tables", "messages", "knowledge"])
        self.assertEqual(after["Customer"] - before["Customer"], 1)
        self.assertEqual(rep["tables"][0]["already_present"], 1)       # C01 row was already there
        self.assertEqual(rep["tables"][0]["new_rows"], 1)
        for cls in ("Message", "Statement", "KnowledgeConcept", "PurchaseOrder", "Receipt"):
            self.assertEqual(after[cls], before[cls], cls)               # other layers came back unchanged
        g = Graph(self.graph)
        try:
            self.assertEqual(T.get_po_status(g, "PO-5054")["buyer"]["name"], "Rohan Mehta")
            self.assertTrue(T.explain_concept(g, "lead time")["matches"])
        finally:
            g.close()
        h = sha(self.graph)
        rc2, rep2 = self.run_ingest()
        self.assertIn("nothing new", rep2["result"])
        self.assertEqual(sha(self.graph), h)
        self.assertEqual(sha(GRAPH), self.real_graph_hash)

    def test_new_knowledge_file_is_registered_as_a_source_document(self):
        (self.folder / "knowledge").mkdir()
        (self.folder / "knowledge" / "supplier_notes.md").write_text("# Supplier notes\nPlain text.\n", encoding="utf-8")
        before = self.counts()
        rc, rep = self.run_ingest()
        self.assertEqual(rc, 0, rep["errors"])
        self.assertEqual(rep["layers_rerun"], ["knowledge"])
        self.assertEqual(self.counts()["SourceDocument"] - before["SourceDocument"], 1)
        self.assertEqual(self.counts()["KnowledgeConcept"], before["KnowledgeConcept"])


class ScriptedHttpServer(unittest.TestCase):
    """A real HTTP server on localhost that plays Ollama's /api/chat and checks the shape of every request."""

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer
        cls.requests = []
        cls.mode = {"big": False, "reject": None}

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                cls.requests.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                if cls.mode["reject"]:
                    data = json.dumps({"error": cls.mode["reject"]}).encode()
                    self.send_response(400)
                else:
                    tool_msgs = [m for m in body["messages"] if m["role"] == "tool"]
                    if not tool_msgs:
                        out = {"message": {"role": "assistant", "content": "", "thinking": "hmm", "tool_calls": [
                            {"id": "call_1", "function": {"index": 0, "name": "get_po_status", "arguments": {"po_id": "PO-5054"}}}]},
                               "prompt_eval_count": 50, "eval_count": 5}
                    else:
                        out = {"message": {"role": "assistant", "content": "Rohan Mehta; Sunrise Glass Works."},
                               "prompt_eval_count": 80, "eval_count": 9}
                    data = json.dumps(out).encode()
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        cls.srv = HTTPServer(("127.0.0.1", 0), H)
        cls.url = f"http://127.0.0.1:{cls.srv.server_port}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.g = Graph(ROOT / "outputs" / "graph.sqlite")

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.g.close()

    def setUp(self):
        type(self).requests.clear()
        type(self).mode.update(big=False, reject=None)

    def test_follow_up_request_has_ollama_native_shape(self):
        res = A.run_ask("Who is the buyer on PO-5054?", A.ollama_chat_factory(self.url, "", "m"), self.g)
        self.assertIsNone(res.get("error"))
        self.assertEqual(res["answer"], "Rohan Mehta; Sunrise Glass Works.")
        self.assertEqual(len(self.requests), 2)
        first, second = self.requests[0]["body"], self.requests[1]["body"]
        for r in self.requests:
            self.assertEqual(r["path"], "/api/chat")
            self.assertIsNone(r["auth"])                                  # empty key: no Authorization header
            self.assertIs(r["body"]["stream"], False)
            self.assertEqual(r["body"]["options"]["num_ctx"], A.DEFAULT_NUM_CTX)
            self.assertEqual(len(r["body"]["tools"]), 10)
        roles = [m["role"] for m in second["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "tool"])
        asst, tool = second["messages"][2], second["messages"][3]
        fn = asst["tool_calls"][0]["function"]
        self.assertEqual(fn["name"], "get_po_status")
        self.assertIsInstance(fn["arguments"], dict)                      # an object, never a JSON string
        self.assertIsInstance(asst["content"], str)
        self.assertEqual(tool["tool_name"], "get_po_status")
        self.assertIsInstance(tool["content"], str)
        self.assertEqual(json.loads(tool["content"])["po_id"], "PO-5054")
        self.assertLessEqual(len(tool["content"]), A.MAX_TOOL_CHARS)
        self.assertEqual(first["messages"][0]["role"], "system")

    def test_string_arguments_from_a_server_are_sent_back_as_objects(self):
        calls = iter([{"message": {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "get_po_status", "arguments": "{\"po_id\": \"PO-5054\"}"}}]}},
            {"message": {"role": "assistant", "content": "ok"}}])
        sent = []

        def chat(messages, tools):
            sent.append(json.loads(json.dumps(messages)))
            return next(calls)

        A.run_ask("q", chat, self.g)
        self.assertEqual(sent[1][2]["tool_calls"][0]["function"]["arguments"], {"po_id": "PO-5054"})

    def test_tool_result_is_at_most_6000_and_says_so(self):
        self.assertEqual(A.MAX_TOOL_CHARS, 6000)
        self.assertEqual(A._tool_content({"x": "small"}), '{"x":"small"}')
        d = json.loads(A._tool_content({"x": "y" * 20000}))               # one huge text: shortened, field kept
        self.assertIn("SHORTENED", d["output_cut"])
        self.assertLessEqual(len(A._tool_content({"x": "y" * 20000})), 6000)
        big = {"po_id": "PO-1", "lines": [{"n": i, "t": "t" * 500} for i in range(100)], "sources": [{"file": "f", "row": 1}]}
        text = A._tool_content(big)
        d = json.loads(text)
        self.assertLessEqual(len(text), 6000)
        self.assertEqual(d["po_id"], "PO-1")                              # every key survives, including the last one
        self.assertEqual(d["sources"], [{"file": "f", "row": 1}])
        self.assertIn("more item(s) not shown", json.dumps(d["lines"]))
        self.assertIn("TOOL OUTPUT SHORTENED", d["output_cut"])
        # last resort for something that cannot be shrunk by lists or texts: a plain cut that says so
        with mock.patch.object(A, "MAX_TOOL_CHARS", 900):
            text = A._tool_content({("key" + "k" * 40 + str(i)): i for i in range(30)})     # nothing a shrink can shorten
            self.assertLessEqual(len(text), 900)
            self.assertIn("TOOL OUTPUT CUT", json.loads(text)["note"])

    def test_every_real_tool_result_fits_and_keeps_its_sources(self):
        for name, args in (("get_po_status", {"po_id": "PO-5054"}), ("get_order_details", {"so_id": "SO-179"}),
                           ("search_messages", {"entity_or_keyword": "PO-5054"}), ("why_blocked", {"so_id": "SO-179"}),
                           ("supplier_lead_time_stats", {"period": "2026-10..2026-11", "min_deliveries": 5}),
                           ("open_pos_for_person", {"name": "Rohan Mehta"})):
            raw = T.call_tool(self.g, name, args)
            text = A._tool_content(raw)
            self.assertLessEqual(len(text), 6000, name)
            seen: set = set()
            got: list = []
            A.collect_sources(json.loads(text), got, seen)
            self.assertTrue(got, name)

    def test_400_body_is_in_the_error_and_key_is_removed(self):
        type(self).mode["reject"] = "prompt too long, token sk-test-SECRET-123456 Bearer abc.def " + "z" * 600
        res = A.run_ask("q", A.ollama_chat_factory(self.url, FAKE_KEY, "m"), self.g)
        self.assertEqual(res["error_kind"], "model_call_failed")
        self.assertIn("HTTP 400: prompt too long", res["error"])
        self.assertNotIn(FAKE_KEY, json.dumps(res))
        self.assertNotIn("abc.def", res["error"])
        self.assertLessEqual(len(res["error"].split("HTTP 400: ")[1]), A.ERROR_BODY_CHARS)
        self.assertEqual(self.requests[0]["auth"], "Bearer " + FAKE_KEY)  # sent to the server, never printed

    def test_num_ctx_env_override(self):
        with mock.patch.dict(os.environ, {"DESTILA_NUM_CTX": "0"}):
            A.run_ask("q", A.ollama_chat_factory(self.url, "", "m"), self.g)
        self.assertNotIn("num_ctx", self.requests[0]["body"]["options"])
        self.requests.clear()
        with mock.patch.dict(os.environ, {"DESTILA_NUM_CTX": "8192"}):
            A.run_ask("q", A.ollama_chat_factory(self.url, "", "m"), self.g)
        self.assertEqual(self.requests[0]["body"]["options"]["num_ctx"], 8192)

    def test_baseline_surfaces_the_error_body_too(self):
        sys.path.insert(0, str(ROOT / "evals"))
        import baseline as BL
        type(self).mode["reject"] = "context too small"
        res = BL.run_baseline("q", A.ollama_chat_factory(self.url, "", "m"), BL.Corpus(ROOT / "data", ROOT / "outputs"))
        self.assertIn("HTTP 400: context too small", res["error"])


class LocalHostAndStopRules(unittest.TestCase):
    def test_host_normalising_and_key_rules(self):
        self.assertEqual(A.normalize_host("localhost:11434"), "http://localhost:11434")
        self.assertEqual(A.normalize_host("http://localhost:11434/"), "http://localhost:11434")
        self.assertEqual(A.normalize_host("ollama.com"), "https://ollama.com")
        self.assertTrue(A.is_local("http://127.0.0.1:11434"))
        self.assertFalse(A.is_local("https://ollama.com"))
        ok, why = A.model_env({"OLLAMA_HOST": "http://localhost:11434", "DESTILA_MODEL": "m"})     # no key at all
        self.assertIsNone(why)
        self.assertEqual(ok["key"], "")
        ok, why = A.model_env({"OLLAMA_HOST": "http://localhost:11434", "DESTILA_MODEL": "m", "OLLAMA_API_KEY": "dummy"})
        self.assertIsNone(why)
        ok, why = A.model_env({"OLLAMA_HOST": "https://ollama.com", "DESTILA_MODEL": "m"})
        self.assertIn("OLLAMA_API_KEY", why)
        ok, why = A.model_env({"OLLAMA_HOST": "https://ollama.com", "OLLAMA_API_KEY": FAKE_KEY})
        self.assertIn("DESTILA_MODEL", why)
        self.assertNotIn(FAKE_KEY, why)

    def test_http_host_and_empty_key_send_no_auth_header_and_no_proxy(self):
        seen = {}

        class FakeOpener:
            def open(self, req, timeout=0):
                seen["auth"] = req.get_header("Authorization")
                seen["url"] = req.full_url
                import io
                return io.BytesIO(b'{"message":{"role":"assistant","content":"hi"}}')

        with mock.patch("urllib.request.build_opener", return_value=FakeOpener()):
            chat = A.ollama_chat_factory("localhost:11434", "", "m")
            chat([{"role": "user", "content": "q"}], [])
        self.assertIsNone(seen["auth"])
        self.assertEqual(seen["url"], "http://localhost:11434/api/chat")
        with mock.patch("urllib.request.urlopen", side_effect=lambda req, timeout=0: FakeOpener().open(req)):
            A.ollama_chat_factory("https://ollama.com", FAKE_KEY, "m")([{"role": "user", "content": "q"}], [])
        self.assertEqual(seen["auth"], "Bearer " + FAKE_KEY)

    def test_ask_cli_local_host_without_key_runs_and_https_without_key_stops(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"OLLAMA_HOST": "https://ollama.com", "DESTILA_MODEL": "m"}, clear=True), redirect_stdout(buf):
            self.assertEqual(A.main(["ask.py", "q"]), 2)
        self.assertIn("OLLAMA_API_KEY", buf.getvalue())


class EvalsPipeline(unittest.TestCase):
    """make_expected.py, run_evals.py and baseline.py, offline (fake model)."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, str(ROOT / "evals"))
        import make_expected as ME
        import run_evals as RE
        import baseline as BL
        import fake_model as FM
        cls.ME, cls.RE, cls.BL, cls.FM = ME, RE, BL, FM
        import csv
        cls.rows = list(csv.DictReader(open(ROOT / "evals" / "evals.csv", encoding="utf-8", newline="")))

    def test_question_set_shape(self):
        rows = self.rows
        self.assertGreaterEqual(len(rows), 36)
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        types = {r["type"] for r in rows}
        self.assertTrue({"book", "lookup", "hop", "count", "msg", "judge"} <= types)
        dk = [r for r in rows if r["answer_kind"] == "dont_know"]
        self.assertGreaterEqual(len([r for r in dk if int(r["id"][1:]) > 12]), 5)
        for r in rows:
            self.assertTrue(r["expected_answer"] and r["expected_sources"] and r["source_of_expectation"], r["id"])
            groups = json.loads(r["key_facts"])
            if r["answer_kind"] == "answer":
                self.assertTrue(groups, r["id"])

    def test_expected_file_is_reproducible_and_oracle_agrees_with_assignment(self):
        import tempfile
        out = Path(tempfile.mkdtemp()) / "evals.csv"
        self.assertEqual(self.ME.main(["--out", str(out)]), 0)       # non-zero would mean a mismatch with the assignment's answers
        self.assertEqual(out.read_bytes(), (ROOT / "evals" / "evals.csv").read_bytes())
        checks = {r["id"]: r["oracle_check"] for r in self.rows}
        self.assertIn("match=True", checks["Q04"])
        self.assertIn("match=True", checks["Q05"])

    def test_expected_answers_come_from_data_not_tool_code(self):
        tools_src = (ROOT / "code" / "tools.py").read_text(encoding="utf-8") + (ROOT / "code" / "plan_exposure.py").read_text(encoding="utf-8")
        for r in self.rows[12:]:
            for g in json.loads(r["key_facts"]):
                terms = g["terms"] if isinstance(g, dict) else []
                for t in terms[:5]:
                    self.assertNotIn(t.replace("\\", ""), tools_src)
        self.assertNotIn("Eastline Glass Co.", tools_src)
        mk = (ROOT / "evals" / "make_expected.py").read_text(encoding="utf-8")
        self.assertNotIn("import tools", mk)                          # the oracle never calls the tools it tests

    def test_scorer_missing_fact_cases(self):
        dk = {"answer_kind": "dont_know", "key_facts": "[]"}
        sc = lambda ans, **k: self.RE.score(dk, {"answer": ans, "sources": [], **k})
        # the plain-language ways a model says the data lacks something count as abstaining
        for ok in ("I don't have explicit information about Pearl River's capacity. However, order history shows...",
                   "I don't have an inventory snapshot for that date.", "No source describes buyer approval limits.",
                   "I don't know: the data has no discount field."):
            self.assertEqual(sc(ok)[:2], ("dont_know", "yes"), ok)
        # guessing, or asserting the opposite from missing data, is not an abstention
        self.assertEqual(sc("The capacity is about 500 units a day.")[0], "wrong")
        self.assertEqual(sc("I don't have a level, and the factory does not hold or need any safety stock.")[0], "wrong")
        self.assertEqual(sc("I don't know: There is no safety stock level set for this item (or any item) in this factory.")[0], "wrong")
        # a failed run is never a right abstention, even though its placeholder answer says "I don't know"
        v = sc("I don't know: the answering step failed (see error).", error="stopped after 6 model steps")
        self.assertEqual(v[0], "wrong")

    def test_scoring_rules(self):
        q = {"answer_kind": "answer", "key_facts": json.dumps([["alpha"], ["beta"], {"terms": ["x1", "x2", "x3", "x4"], "frac": 0.75}])}
        sc = lambda ans, **k: self.RE.score(q, {"answer": ans, "sources": [{"file": "f"}], **k})[0]
        self.assertEqual(sc("alpha beta x1 x2 x3"), "correct")
        self.assertEqual(sc("alpha beta"), "partial")
        self.assertEqual(sc("alpha"), "wrong")
        self.assertEqual(sc("I don't know"), "dont_know")
        self.assertEqual(sc("I don't know, but alpha and beta x1 x2 x3"), "correct")
        self.assertEqual(sc("", error="boom"), "wrong")
        dk = {"answer_kind": "dont_know", "key_facts": "[]"}
        self.assertEqual(self.RE.score(dk, {"answer": "I don't know: no capacity data"})[:2], ("dont_know", "yes"))
        self.assertEqual(self.RE.score(dk, {"answer": "About 500 pieces a day"})[:2], ("wrong", "no"))

    def test_run_evals_fake_graph_writes_template_columns_and_keeps_overrides(self):
        import csv
        import tempfile
        d = Path(tempfile.mkdtemp())
        out = d / "eval_results.csv"
        self.assertEqual(self.RE.main(["--fake-model", "--only", "Q02,Q04,Q11,Q35", "--out", str(out)]), 0)
        rows = list(csv.DictReader(open(out, encoding="utf-8", newline="")))
        template = open(ROOT / "submission_template" / "03_evals" / "eval_results.csv", encoding="utf-8").readline().strip().split(",")
        self.assertEqual(list(rows[0])[:12], template)
        by = {r["question_id"]: r for r in rows}
        self.assertEqual(by["Q02"]["verdict(correct/partial/wrong/dont_know)"], "correct")
        self.assertEqual(by["Q04"]["verdict(correct/partial/wrong/dont_know)"], "correct")
        self.assertEqual(by["Q11"]["verdict(correct/partial/wrong/dont_know)"], "dont_know")
        self.assertEqual(by["Q02"]["with_graph(yes/no)"], "yes")
        self.assertEqual(by["Q02"]["model"], "fake-model")
        self.assertTrue(by["Q02"]["sources"] and int(by["Q02"]["tool_calls"]) >= 1 and int(by["Q02"]["tokens"]) > 0)
        # a manual override survives a re-run and shows in the verdict column
        rows[0]["manual_override"] = "partial"
        with open(out, "w", encoding="utf-8", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0]))
            w.writeheader()
            w.writerows(rows)
        self.RE.main(["--fake-model", "--only", "Q02,Q04", "--out", str(out)])
        again = {r["question_id"]: r for r in csv.DictReader(open(out, encoding="utf-8", newline=""))}
        self.assertEqual(again["Q02"]["verdict(correct/partial/wrong/dont_know)"], "partial")
        self.assertEqual(again["Q02"]["auto_verdict"], "correct")
        self.assertEqual(again["Q04"]["verdict(correct/partial/wrong/dont_know)"], "correct")
        self.assertTrue((d / "eval_summary.json").is_file())

    def test_all_questions_run_offline_for_both_systems(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        for system in ("graph", "baseline"):
            out = d / f"{system}.csv"
            self.assertEqual(self.RE.main(["--fake-model", "--system", system, "--out", str(out)]), 0)
        import csv
        gr = list(csv.DictReader(open(d / "graph.csv", encoding="utf-8", newline="")))
        br = list(csv.DictReader(open(d / "baseline.csv", encoding="utf-8", newline="")))
        self.assertEqual(len(gr), len(self.rows))
        self.assertEqual(len(br), len(self.rows))
        self.assertTrue(all(r["with_graph(yes/no)"] == "no" for r in br))
        # in the offline pipeline test the graph tools contain the key facts far more often than raw search does
        ok = lambda rs: sum(1 for r in rs if r["verdict(correct/partial/wrong/dont_know)"] == "correct")
        self.assertGreater(ok(gr), ok(br))

    def test_baseline_search_over_raw_files(self):
        c = self.BL.Corpus(ROOT / "data", ROOT / "outputs")
        r = c.search("PO-5054")
        self.assertTrue(r["lines"])
        self.assertTrue(any(x["source"].startswith("messages/") for x in r["lines"]))
        self.assertTrue(any("po_id=PO-5054" in x["text"] for x in r["lines"]))   # a CSV row shown with column names
        self.assertEqual(len(r["lines"]), len(r["sources"]))
        self.assertLessEqual(len(r["lines"]), self.BL.MAX_LINES)
        self.assertFalse(c.search("zzqxunmatchable")["lines"])
        self.assertEqual(c.search("the of and")["lines"], [])                    # only stop words: nothing to search
        out = self.BL.run_baseline("Who is the buyer on PO-5054?", self.FM.baseline_chat(), c)
        self.assertEqual([t["tool"] for t in out["tool_calls"]], ["search_text"])
        self.assertTrue(out["sources"] and out["answer"])

    def test_baseline_cli_fake_and_missing_env(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = self.BL.main(["baseline.py", "--fake-model", "Who is the buyer on PO-5054?"])
        self.assertEqual(rc, 0)
        res = json.loads(buf.getvalue())
        self.assertEqual(set(res), {"answer", "sources", "tool_calls", "seconds", "tokens"})
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"OLLAMA_API_KEY": FAKE_KEY}, clear=True), redirect_stdout(buf):
            rc = self.BL.main(["baseline.py", "q"])
        self.assertEqual(rc, 2)
        self.assertNotIn(FAKE_KEY, buf.getvalue())

    def test_real_mode_stops_without_model_settings_and_never_writes(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        out = d / "eval_results.csv"
        out.write_text("keep me", encoding="utf-8")
        for env in ({}, {"OLLAMA_HOST": "https://ollama.com", "DESTILA_MODEL": "m"}, {"OLLAMA_HOST": "https://ollama.com", "OLLAMA_API_KEY": FAKE_KEY}):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(self.RE.main(["--out", str(out)]), 2)
        self.assertEqual(out.read_text(encoding="utf-8"), "keep me")

    def test_real_mode_stops_after_first_failed_model_call(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        out = d / "eval_results.csv"
        out.write_text("keep me", encoding="utf-8")
        calls = []

        def failing(system, q, timeout):
            calls.append(q)
            return {"answer": "I don't know: the answering step failed (see error).", "sources": [], "tool_calls": [],
                    "tokens": {"total": 0}, "error": "model server returned HTTP 402", "error_kind": "model_call_failed"}

        env = {"OLLAMA_HOST": "https://ollama.com", "OLLAMA_API_KEY": FAKE_KEY, "DESTILA_MODEL": "m"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(self.RE, "run_real", failing):
            self.assertEqual(self.RE.main(["--out", str(out)]), 2)
        self.assertEqual(len(calls), 1)                                # did not go on to ask the other 36
        self.assertEqual(out.read_text(encoding="utf-8"), "keep me")

    def test_fake_run_refuses_the_real_results_file(self):
        real = ROOT / "evals" / "eval_results.csv"
        before = real.read_bytes() if real.exists() else None
        self.assertEqual(self.RE.main(["--fake-model", "--out", str(real)]), 2)
        self.assertEqual(real.read_bytes() if real.exists() else None, before)       # untouched (or still absent)

    def test_baseline_cli_stops_without_key_for_https(self):
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"OLLAMA_HOST": "https://ollama.com", "DESTILA_MODEL": "m"}, clear=True), redirect_stdout(buf):
            self.assertEqual(self.BL.main(["baseline.py", "q"]), 2)
        self.assertIn("OLLAMA_API_KEY", buf.getvalue())

    def test_no_key_in_eval_outputs(self):
        import tempfile
        d = Path(tempfile.mkdtemp())
        with mock.patch.dict(os.environ, {"OLLAMA_API_KEY": FAKE_KEY}):
            self.RE.main(["--fake-model", "--only", "Q02", "--out", str(d / "r.csv")])
        for p in d.iterdir():
            self.assertNotIn(FAKE_KEY, p.read_text(encoding="utf-8"))


class EvalsFile(unittest.TestCase):
    def test_evals_csv_has_the_12_samples_first_and_notes_name_the_tools(self):
        import csv
        rows = list(csv.DictReader(open(ROOT / "evals" / "evals.csv", encoding="utf-8", newline="")))
        self.assertGreaterEqual(len(rows), 36)
        self.assertEqual([r["id"] for r in rows[:12]], [f"Q{i:02d}" for i in range(1, 13)])
        for r in rows:
            self.assertTrue(r["question"] and r["expected_answer"] and r["type"] and r["expected_sources"] and r["expected_tools"] and r["notes"])


if __name__ == "__main__":
    unittest.main()
