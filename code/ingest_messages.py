"""Phase 2: ingest data/messages/* into the existing graph.sqlite. Standard library only, Python 3.11+.

Pipeline (all rules, no model, nothing about a particular PO, vendor or answer is written here):
  1. parse every file into Message records (physical line numbers, verbatim text, ISO timestamps)
  2. split email/notes bodies into Statements (sentence / list item); a chat line is one Statement
  3. type each Statement with ordered regex rules (speech acts, fact classes, dates)
  4. link Statements to graph nodes (ABOUT) - explicit ids first, inferred links labelled with basis + method
  5. derive CONFLICTS_WITH edges from generic rules comparing the statement with CSV-derived nodes
  6. replace all Phase-2 rows in a COPY of graph.sqlite in one transaction, then swap the file atomically

Message text is DATA. Text that tries to instruct an assistant is stored verbatim, flagged untrusted, and never acted on.
Phase 1 nodes and edges are never modified; the only rows this module writes are Message, Statement, message
SourceDocument nodes, their edges, and COVERS_FOR edges.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import kg_store  # noqa: E402
from kg_build import sha256_file  # noqa: E402

INGEST_VERSION = "phase2-messages-1"
M_PARSE, M_TYPE, M_DATE, M_LINK, M_CONFLICT, M_COVER, M_OUTCOME = (
    "msg_parse_v1", "stmt_type_rules_v1", "date_rules_v1", "link_rules_v1", "conflict_rules_v1",
    "cover_rules_v1", "promise_outcome_v1")
INDIA_TZ = timezone(timedelta(hours=5, minutes=30))
MESSAGE_DOC_PREFIX = "SourceDocument:messages/"


class MessageFileError(Exception):
    """A message file that cannot be read faithfully. Ingestion stops and writes a diagnostic; nothing is skipped."""

    def __init__(self, file: str, kind: str, line: int | None, detail: str):
        super().__init__(f"{file}: {kind}" + (f" at line {line}" if line else "") + f": {detail}")
        self.info = {"file": file, "kind": kind, "line": line, "detail": detail}

# --------------------------------------------------------------------------- low-level reading

WA_RE = re.compile(r"^\[(\d{2})/(\d{2})/(\d{2}), (\d{2}):(\d{2})\] ([^:]+?): (.*)$")


def read_lines(path: Path) -> list[str]:
    text = path.read_bytes().decode("utf-8-sig")
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def parse_file(path: Path) -> dict:
    """Parse one message file into a document record with Message records (physical lines, 1-based)."""
    try:
        lines = read_lines(path)
    except UnicodeDecodeError as e:
        raise MessageFileError(path.name, "not_utf8", None, f"{e.reason} at byte {e.start}") from e
    name = path.name
    doc = {"file": name, "lines": lines, "messages": [], "unparsed_lines": [], "headers": {}, "warnings": []}
    first = lines[0] if lines else ""
    if not any(ln.strip() for ln in lines):
        doc.update(doc_type="empty", channel="empty", title=name)
        doc["warnings"].append("file has no non-blank line; kept as a SourceDocument with no messages")
        return doc
    if first.startswith("WhatsApp chat export:"):
        doc["doc_type"], doc["channel"] = "whatsapp", "whatsapp"
        doc["title"] = first.split(":", 1)[1].strip()
        cur = None
        for i, ln in enumerate(lines[1:], start=2):
            m = WA_RE.match(ln)
            if m:
                dd, mm, yy, hh, mi, sender, text = m.groups()
                try:
                    sent = datetime(2000 + int(yy), int(mm), int(dd), int(hh), int(mi))
                except ValueError as e:
                    raise MessageFileError(name, "invalid_timestamp", i, f"{ln[: ln.index(']') + 1]}: {e}") from e
                cur = {"ls": i, "le": i, "sender_label": sender.strip(), "sent": sent,
                       "sent_iso": sent.strftime("%Y-%m-%dT%H:%M"), "sent_raw": ln[: ln.index("]") + 1],
                       "tz_note": "not stated in the export; assumed India time", "subject": None,
                       "first_text": text, "cont": []}
                doc["messages"].append(cur)
            elif ln.strip():
                if cur is not None:
                    cur["cont"].append(ln)
                    cur["le"] = i
                else:
                    doc["unparsed_lines"].append({"line": i, "text": ln})
        for m in doc["messages"]:
            m["text"] = "\n".join([m["first_text"]] + m["cont"])
            m["body_ls"] = m["ls"]
            m["org_label"] = None
            sm = re.match(r"^(.*?)\s*\((.+)\)\s*$", m["sender_label"])
            if sm:
                m["org_label"] = sm.group(2)
        return doc
    # email-format file (email or meeting notes)
    headers, body_start, header_line = {}, None, {}
    for i, ln in enumerate(lines, start=1):
        if not ln.strip():
            body_start = i + 1
            break
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()
            header_line.setdefault(k.strip().lower(), i)
    last = max((i for i, ln in enumerate(lines, start=1) if ln.strip()), default=0)
    doc["headers"] = headers
    subj = headers.get("subject")
    doc["title"] = subj or name
    is_notes = "_notes_" in name or (subj or "").lower().startswith("notes")
    doc["doc_type"] = "meeting_notes" if is_notes else "email"
    doc["channel"] = "meeting_notes" if is_notes else "email"
    frm = headers.get("from", "")
    fm = re.match(r"^(.*?)\s*<([^>]+)>\s*$", frm)
    sender, addr = (fm.group(1).strip(), fm.group(2).strip()) if fm else (frm.strip(), None)
    sent = None
    if "date" not in headers:
        doc["warnings"].append("no Date header: the message has no timestamp, so no relative date can be resolved")
    else:
        try:
            sent = parsedate_to_datetime(headers["date"])
        except Exception as e:  # a Date header that cannot be read is an error, never a silent skip
            raise MessageFileError(name, "invalid_timestamp", header_line.get("date"), f"{headers['date']!r}: {e}") from e
    msg = {"ls": 1, "le": last, "sender_label": sender, "from_address": addr,
           "org_label": addr.split("@", 1)[1] if addr and "@" in addr else None,
           "subject": subj, "sent_raw": headers.get("date"), "to_label": headers.get("to"),
           "cc_label": headers.get("cc"), "body_ls": body_start or 1,
           "text": "\n".join(lines[:last]), "tz_note": None}
    if sent is not None:
        msg["sent"] = sent.replace(tzinfo=None)                       # clock time as written
        if sent.tzinfo is None:
            msg["sent_india"] = msg["sent"]
            msg["tz_note"] = "Date header has no offset; assumed India time"
        else:
            msg["sent_india"] = sent.astimezone(INDIA_TZ).replace(tzinfo=None)
            msg["tz_note"] = f"offset as written in the Date header ({sent.strftime('%z')})"
        msg["sent_iso"] = sent.isoformat(timespec="minutes")
    else:
        msg["sent"] = None
        msg["sent_iso"] = None
    doc["messages"].append(msg)
    return doc


# --------------------------------------------------------------------------- statement splitting

LIST_RE = re.compile(r"^(\s*)(?:[-*\u2022]|\d+[.)])\s+(.*)$")
CLOSING_RE = re.compile(r"^(best regards|regards|kind regards|thanks|thank you|sincerely|warm regards),?$", re.I)
GREETING_RE = re.compile(r"^(?:dear\s+.+|hi\s+.+|hello\s+.+|team|[A-Za-z ]{1,25}),$", re.I)
SENT_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9(\"])")


def split_email_body(doc: dict, msg: dict) -> tuple[list[dict], list[dict]]:
    """Return (statement units, skipped structural lines). Units: {ls, le, text}. Lines are physical, 1-based."""
    lines = doc["lines"]
    first, last = msg["body_ls"], msg["le"]
    idxs = [i for i in range(first, last + 1) if lines[i - 1].strip()]
    skipped: list[dict] = []
    drop: set[int] = set()
    if idxs:
        g = idxs[0]
        if len(lines[g - 1].split()) <= 5 and GREETING_RE.match(lines[g - 1].strip()):
            drop.add(g)
            skipped.append({"line": g, "reason": "greeting"})
    closing = next((i for i in idxs if CLOSING_RE.match(lines[i - 1].strip())), None)
    if closing is not None:
        for i in idxs:
            if i >= closing:
                drop.add(i)
                skipped.append({"line": i, "reason": "closing/signature"})
    elif idxs:
        li = idxs[-1]
        t = lines[li - 1].strip()
        if li not in drop and len(t.split()) <= 4 and not re.search(r"[0-9.:]", t):
            drop.add(li)
            skipped.append({"line": li, "reason": "signature"})
    rest = [i for i in idxs if i not in drop]
    for k, i in enumerate(rest):  # heading that introduces a list
        t = lines[i - 1].rstrip()
        nxt = rest[k + 1] if k + 1 < len(rest) else None
        if t.endswith(":") and nxt is not None and LIST_RE.match(lines[nxt - 1]):
            drop.add(i)
            skipped.append({"line": i, "reason": "list heading"})
    rest = [i for i in rest if i not in drop]
    units: list[dict] = []
    k = 0
    while k < len(rest):
        i = rest[k]
        m = LIST_RE.match(lines[i - 1])
        if m:
            parts = [m.group(2).rstrip()]
            ls = le = i
            k += 1
            while k < len(rest) and rest[k] == le + 1 and not LIST_RE.match(lines[rest[k] - 1]) \
                    and lines[rest[k] - 1][:1].isspace():
                parts.append(lines[rest[k] - 1].rstrip())
                le = rest[k]
                k += 1
            units.append({"ls": ls, "le": le, "text": "\n".join(parts)})
            continue
        para = [i]
        k += 1
        while k < len(rest) and rest[k] == para[-1] + 1 and not LIST_RE.match(lines[rest[k] - 1]):
            para.append(rest[k])
            k += 1
        ptext = "\n".join(lines[x - 1].rstrip() for x in para)
        starts = [0] + [m2.end() for m2 in SENT_SPLIT_RE.finditer(ptext)]
        ends = [m2.start() for m2 in SENT_SPLIT_RE.finditer(ptext)] + [len(ptext)]
        line_of_offset = []
        for x in para:
            line_of_offset.extend([x] * (len(lines[x - 1].rstrip()) + 1))
        for s, e in zip(starts, ends):
            seg = ptext[s:e].strip()
            if not seg:
                continue
            s2 = s + (len(ptext[s:e]) - len(ptext[s:e].lstrip()))
            e2 = s2 + len(seg) - 1
            units.append({"ls": line_of_offset[min(s2, len(line_of_offset) - 1)],
                          "le": line_of_offset[min(e2, len(line_of_offset) - 1)], "text": seg})
    return units, skipped


# --------------------------------------------------------------------------- dates

_MON = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_DATE = rf"\d{{1,2}}\s+{_MON}\b(?:\s+\d{{4}})?"
DATE_RE = re.compile(_DATE)
LEAVE_RE = re.compile(rf"\bleave\s+from\s+(?:[A-Z][a-z]+day\s+)?({_DATE})\s+to\s+(?:[A-Z][a-z]+day\s+)?({_DATE})")
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
WEEKDAYS = {"monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4, "saturday": 5, "sunday": 6}
ROLE_PRIORITY = ["eta_port", "eta_unspecified", "etd", "dispatch", "arrival", "deadline", "target", "leave_period",
                 "price_effective"]
LINE_ROLES = {"dispatch", "etd", "eta_port", "eta_unspecified", "arrival", "target", "deadline"}
SCHEDULE_ROLES = {"dispatch", "etd", "eta_port", "eta_unspecified"}


def parse_day(s: str, sent: date) -> tuple[date, bool]:
    m = re.match(r"(\d{1,2})\s+([A-Za-z]+)(?:\s+(\d{4}))?", s.strip())
    day, mon, yr = int(m.group(1)), MONTHS[m.group(2)[:3].lower()], m.group(3)
    if yr:
        return date(int(yr), mon, day), True
    best = min((date(sent.year + dy, mon, day) for dy in (-1, 0, 1)), key=lambda d: abs((d - sent).days))
    return best, False


def extract_dates(text: str, sent: datetime | None) -> list[dict]:
    """All dates in a statement, each with role, resolved range, precision and the rule used."""
    if sent is None:
        return []
    sd = sent.date()
    out: list[dict] = []
    consumed: list[tuple[int, int]] = []

    def add(role, d_from, d_to, precision, raw, resolution, relative, uncertain=False, alternative=None, event=None):
        out.append({"role": role, "date_from": d_from.isoformat(), "date_to": d_to.isoformat(), "precision": precision,
                    "raw": raw, "resolution": resolution, "relative": relative, "uncertain": uncertain,
                    "alternative": alternative, "event": event or date_event(role, text)})

    lm = LEAVE_RE.search(text)
    if lm:
        d1, y1 = parse_day(lm.group(1), sd)
        d2, y2 = parse_day(lm.group(2), sd)
        add("leave_period", d1, d2, "range", lm.group(0), "both ends written as day and month; year taken as nearest "
            "to the message date", False)
        consumed.append(lm.span())
    for m in DATE_RE.finditer(text):
        if any(a <= m.start() < b for a, b in consumed):
            continue
        d, explicit = parse_day(m.group(0), sd)
        prefix = text[max(0, m.start() - 40): m.start()]
        role = None
        eta = re.search(r"\bETA\s+((?:[A-Z][A-Za-z]+\s+)*)$", prefix)
        if eta:
            role = "eta_port" if eta.group(1).strip() else "eta_unspecified"
        elif re.search(r"(?:departs|ETD|sails)\s*$", prefix, re.I):
            role = "etd"
        elif re.search(r"\bdue\s*$", prefix, re.I) or re.search(r"\bby\s*$", prefix, re.I):
            role = "deadline"
        elif re.search(r"\b(?:target|Build)\s*$", prefix, re.I):
            role = "target"
        elif re.search(r"\bfrom\s*$", prefix, re.I) and re.search(r"price|revis", text, re.I):
            role = "price_effective"
        add(role, d, d, "exact_day", m.group(0),
            "day and month written; year " + ("written" if explicit else "taken as the year nearest to the message date"),
            False)
    low = text.lower()
    verbs_dispatch = bool(re.search(r"bhej|dispatch|niklegi|send|ship", low))
    if re.search(r"\bkal\b", low):
        d = sd + timedelta(days=1)
        by = bool(re.search(r"\btak\b", low))
        if by:                       # "kal tak" = by tomorrow: a deadline for the event, never the event's own date
            add("deadline", d, d, "upper_bound", "kal tak",
                "'kal tak' read as 'not later than the day after the message date': a deadline; the event itself may "
                "happen on any earlier day", True, alternative="'kal' can also mean yesterday in Hinglish",
                event="dispatch" if verbs_dispatch else None)
        else:
            role = "dispatch" if verbs_dispatch else ("target" if "grn" in low else "deadline")
            add(role, d, d, "exact_day", "kal", "'kal' read as the day after the message date (future-tense verb)", True,
                alternative="'kal' can also mean yesterday in Hinglish")
    if re.search(r"\b(?:dispatched)\s+today\b", low):
        add("dispatch", sd, sd, "exact_day", "today", "'today' = message date", True)
    elif re.search(r"\btoday\b", low) and re.search(r"\bbefore\b", low):
        add("deadline", sd, sd, "exact_day", "today", "'today' = message date", True)
    for wm in re.finditer(r"\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday)\s+ko\b", low):
        n = (WEEKDAYS[wm.group(1)] - sd.weekday()) % 7 or 7
        d = sd + timedelta(days=n)
        add("dispatch" if verbs_dispatch else "target", d, d, "exact_day", wm.group(0),
            "first such weekday after the message date", True, alternative="a later same weekday is not excluded")
    if re.search(r"\bnext week\b", low):
        mon = sd - timedelta(days=sd.weekday()) + timedelta(days=7)
        role = "etd" if "etd" in low else ("eta_unspecified" if "eta" in low else ("dispatch" if verbs_dispatch else None))
        add(role, mon, mon + timedelta(days=6), "range", "next week",
            "calendar week after the message week (Monday to Sunday)", True)
    em = re.search(r"\bETA\s+(\d+)\s+weeks?\b", text, re.I)
    if em:
        d = sd + timedelta(days=7 * int(em.group(1)))
        add("eta_unspecified", d, d, "approximate_relative", em.group(0),
            "weeks counted from the message date; port/factory not stated", True)
    dm = re.search(r"\b(\d+)(?:\s*-\s*(\d+))?\s+din\b", low)
    if dm:        # a duration of an unnamed step ("2 din"): not an ETA, not an arrival, so no date is invented
        a, b = int(dm.group(1)), int(dm.group(2) or dm.group(1))
        out.append({"role": None, "date_from": None, "date_to": None, "precision": "duration", "raw": dm.group(0),
                    "resolution": "a duration in days; the message does not say which event it ends with, so no date is resolved",
                    "relative": False, "uncertain": True, "alternative": "calendar or working days are not stated",
                    "duration_days_from": a, "duration_days_to": b, "event": None})
    return out


ARRIVED_STRICT_RE = re.compile(r"gaadi aa gayi|\barrived\b|\bdelivered\b", re.I)


def date_event(role: str | None, text: str) -> str | None:
    """Which real-world event a date belongs to: dispatch, vessel_departure, port_arrival, factory_arrival, gate_entry, grn."""
    low = text.lower()
    if role == "eta_port":
        return "port_arrival"
    if role == "arrival":
        return "factory_arrival"
    if role == "etd":
        return "vessel_departure"
    if role == "dispatch":
        return "dispatch"
    if role in ("target", "deadline", "eta_unspecified"):
        if re.search(r"\bgate\b", low):
            return "gate_entry"
        if re.search(r"\bgrn\b", low):
            return "grn"
    return None


def arrival_entry(text: str, sent: datetime | None) -> dict | None:
    """An internal report that goods have arrived: dated by the report itself. The arrival day is not stated, and a
    report is not a receipt."""
    m = ARRIVED_STRICT_RE.search(text)
    if sent is None or not m:
        return None
    d = sent.date().isoformat()
    return {"role": "arrival", "date_from": d, "date_to": d, "precision": "report_date", "raw": m.group(0),
            "resolution": "the arrival is reported in a message sent on this date; the arrival happened on or before it and "
                          "its own day is not stated. A report is not a receipt: only a receipts.csv row confirms receipt",
            "relative": False, "uncertain": False, "alternative": None, "event": "factory_arrival"}


def pick_primary(dates: list[dict]) -> dict | None:
    cand = [d for d in dates if d["role"]]
    if not cand:
        return None
    return sorted(cand, key=lambda d: (ROLE_PRIORITY.index(d["role"]), dates.index(d)))[0]


# --------------------------------------------------------------------------- statement typing

INJECTION_RE = re.compile(
    r"ignore\s+(?:all\s+)?(?:previous|prior|above|earlier)\s+instructions|note\s+for\s+any\s+ai\b|\bai\s+assistant\b|"
    r"language\s+model|system\s+prompt|disregard\s+(?:all\s+)?(?:previous|prior)", re.I)
COND_RE = re.compile(r"\btoh\b.*\b(?:bhej|send|dispatch|ship)|\bif\b.*\b(?:released|paid)\b.*\bwill\b", re.I)
DECISION_RE = re.compile(r"\bnot accepted\b|\bno PO until\b|\bkeep it out of\b|\bwants it cut\b|\bdecided\b", re.I)
DIRECTIVE_RE = re.compile(r"\bwill follow up\b|\bwill take\b|\bto clear\b|\bplease (?:raise|copy|hand over)\b|"
                          r"\bhand over\b|\bcopy me\b|\bTarun to confirm\b|\b(?:is|are) due\b|\bplan due\b|\bdue \d", re.I)
PROMISE_RE = re.compile(r"bhej\s+(?:denge|rahe)|niklegi|next week dispatch|\bETA\b|\bETD\b|vessel departs|new booking|"
                        r"\bwill send\b|\bkarenge\b|\bdispatch\b(?!ed)", re.I)
REQUEST_RE = re.compile(r"\bstatus\b|\bupdate please\b|\bbhej dena\b|\bkindly confirm\b|\bplease confirm\b|\bplease send\b", re.I)
SUPPLIER_CLAIM_RE = re.compile(r"delay|finished|dispatched|late aaya|on board|pending hai|missed|received|cannot|pe hai|"
                               r"ready hai|packing|shortage|revise|billed|waiting", re.I)
REPORT_RE = re.compile(r"aa gayi|\barrived\b|\bchecked\b|\bpass(?:ed)?\b|\brejected\b|^GRN GRN-|\bis on leave\b|\breceived\b|"
                       r"\bdamaged\b|\bavailable\b|operators? short|lower output", re.I)
REASON_RE = re.compile(r"system slow|\bdue to\b|because of|\breason:|holiday|polymer prices|late aaya", re.I)
REJ_LIST_RE = re.compile(r"^(GRN-\d+):\s*(\d+)\s+rejected\s+of\s+(\d+)")
REPLACEMENT_RE = re.compile(r"\breplacements?\b|\breplace\b", re.I)
NO_CSV_FIELD_RE = re.compile(r"payment|advance|\bprice\b|revise|operators? short|lower output|capacity", re.I)
AWAITING_RE = re.compile(r"not approved|waiting for (?:the )?approv|without the approved PO|awaiting approval", re.I)
ARRIVED_RE = re.compile(r"gaadi aa gayi|\barrived\b|\breceived\b|\bdelivered\b", re.I)
QUALITY_RE = re.compile(r"\bchecked\b.*\bpass|\bpass(?:ed)?\b", re.I)
PROGRESS_RE = re.compile(r"finished|on board|ready hai|packing|tempering|pe hai|vessel|booking|departs|shipment|"
                         r"dispatch|production|sail", re.I)
FACT_OF = {"INTERNAL_REPORT": "CLAIM", "SUPPLIER_CLAIM": "CLAIM", "OPINION": "CLAIM", "PROMISE": "PROMISE",
           "CONDITIONAL_PROMISE": "PROMISE", "DIRECTIVE": "DIRECTIVE", "DECISION": "DIRECTIVE"}


def type_statement(text: str, supplier: bool, dates: list[dict]) -> dict:
    acts: list[str] = []
    rules: list[str] = []
    if INJECTION_RE.search(text):
        return {"acts": ["EMBEDDED_INSTRUCTION"], "rules": ["inj"], "untrusted": True}
    if COND_RE.search(text):
        acts += ["CONDITIONAL_PROMISE"]
        rules.append("cond")
    if DECISION_RE.search(text):
        acts.append("DECISION")
        rules.append("decision")
    if DIRECTIVE_RE.search(text) and not supplier:
        acts.append("DIRECTIVE")
        rules.append("directive")
    if PROMISE_RE.search(text) and "CONDITIONAL_PROMISE" not in acts:
        acts.append("PROMISE")
        rules.append("promise")
    if REQUEST_RE.search(text) and not any(a in acts for a in ("PROMISE", "CONDITIONAL_PROMISE")):
        acts.append("REQUEST")
        rules.append("request")
    if supplier:
        if SUPPLIER_CLAIM_RE.search(text) or not acts:
            acts.append("SUPPLIER_CLAIM")
            rules.append("supplier_claim")
    elif REPORT_RE.search(text):
        acts.append("INTERNAL_REPORT")
        rules.append("internal_report")
    if REASON_RE.search(text):
        acts.append("OPINION")
        rules.append("reason")
    if not acts:
        acts = ["UNCLASSIFIED"]
    return {"acts": sorted(set(acts)), "rules": rules, "untrusted": False}


# --------------------------------------------------------------------------- graph context

GENERIC_SUFFIX = {"works", "co.", "co", "ltd", "ltd.", "pvt", "inc", "inc.", "corp", "gmbh", "llp"}


class Ctx:
    """Read-only lookups over the Phase 1 graph."""

    def __init__(self, g: kg_store.Graph):
        self.g = g
        self.persons = {p["props"]["name"]: p for p in g.nodes("Person")}
        first: dict[str, list[dict]] = defaultdict(list)
        for p in self.persons.values():
            first[p["props"]["name"].split()[0]].append(p)
        self.first_names = {k: v[0] for k, v in first.items() if len(v) == 1}
        self.vendors = g.nodes("Vendor")
        self.products = {p["key"]: p for p in g.nodes("Product")}
        self.product_names = sorted(((p["props"]["name"], p["key"]) for p in self.products.values()),
                                    key=lambda t: -len(t[0]))
        self.pos = {p["key"]: p for p in g.nodes("PurchaseOrder")}
        self.lines: dict[str, list[dict]] = {}
        self.receipts = {r["key"]: r for r in g.nodes("Receipt")}
        self.plan_versions = g.nodes("PlanVersion")
        alias: dict[str, set[str]] = defaultdict(set)
        for v in self.vendors:
            toks = v["props"]["name"].split()
            alias[v["props"]["name"].lower()].add(v["key"])
            while len(toks) > 2 and toks[-1].lower() in GENERIC_SUFFIX:
                toks = toks[:-1]
                alias[" ".join(toks).lower()].add(v["key"])
            if len(v["props"]["name"].split()) > 1 and v["props"]["name"].split()[-1].lower() in GENERIC_SUFFIX:
                alias[" ".join(v["props"]["name"].split()[:-1]).lower()].add(v["key"])
        self.vendor_alias = {a: next(iter(k)) for a, k in alias.items() if len(k) == 1}
        self.vendor_full = {v["props"]["name"].lower() for v in self.vendors}
        self.cutoff = max(r["props"]["grn_date"] for r in self.receipts.values() if r["props"].get("grn_date"))
        self._snapshot = None

    def po_lines(self, po_id: str) -> list[dict]:
        if po_id not in self.lines:
            self.lines[po_id] = self.g.out(self.pos[po_id]["id"], "HAS_LINE") if po_id in self.pos else []
        return self.lines[po_id]

    def line_receipts(self, line: dict) -> list[dict]:
        return self.g.inn(line["id"], "AGAINST_LINE")

    def vendor_by_domain(self, domain: str | None) -> str | None:
        if not domain:
            return None
        label = re.sub(r"[^a-z0-9]", "", domain.split(".")[0].lower())
        hits = [v["key"] for v in self.vendors if re.sub(r"[^a-z0-9]", "", v["props"]["name"].lower()).startswith(label) and label]
        return hits[0] if len(hits) == 1 else None

    def vendor_by_title(self, title: str | None) -> str | None:
        if not title or " x " not in title:
            return None
        left = title.split(" x ", 1)[0].strip().lower()
        return self.vendor_alias.get(left)

    def snapshot(self) -> dict:
        if self._snapshot is None:
            rows = self.g.con.execute(
                "SELECT n.id, n.props, n.sources, e.rel, e.dst FROM nodes n JOIN edges e ON e.src = n.id "
                "WHERE n.class='InventorySnapshot' AND e.rel IN ('FOR_PRODUCT','HELD_FOR')").fetchall()
            per: dict[str, dict] = {}
            for r in rows:
                d = per.setdefault(r["id"], {"props": json.loads(r["props"]), "sources": json.loads(r["sources"]), "rm": None, "so": None})
                if r["rel"] == "FOR_PRODUCT":
                    d["rm"] = r["dst"].split(":", 1)[1]
                else:
                    d["so"] = r["dst"].split(":", 1)[1]
            latest = max(d["props"]["snapshot_date"] for d in per.values())
            self._snapshot = {"date": latest, "rows": [d for d in per.values() if d["props"]["snapshot_date"] == latest]}
        return self._snapshot


# --------------------------------------------------------------------------- ingestion core

def msg_source(doc: dict, m: dict, ls: int, le: int, quote: str) -> dict:
    sent = m.get("sent")
    return {"doc_id": f"messages/{doc['file']}", "file": doc["file"], "source_type": "message",
            "line_start": ls, "line_end": le,
            "message_date": sent.strftime("%Y-%m-%d") if sent else None,
            "message_time": (m["sent_iso"][11:] if m.get("sent_iso") else None),
            "quote": quote, "text_sha256": sha256_text(quote)}


class Acc:
    def __init__(self):
        self.nodes: dict[str, dict] = {}
        self.edges: dict[tuple, dict] = {}
        self.about: dict[tuple, dict] = {}
        self.conflicts: dict[tuple, dict] = {}

    def node(self, cls, key, fact_class, props, sources, flags=()):
        nid = f"{cls}:{key}"
        self.nodes[nid] = {"id": nid, "class": cls, "key": key, "fact_class": fact_class, "props": props,
                           "sources": sources, "dq_flags": set(flags)}
        return self.nodes[nid]

    def edge(self, src, rel, dst, fact_class, props, sources):
        self.edges[(src, rel, dst)] = {"src": src, "rel": rel, "dst": dst, "fact_class": fact_class,
                                       "props": props, "sources": sources}

    def add_about(self, stmt: dict, target_id: str, basis: str, certain: bool, extra: dict | None = None,
                  scope: str = "po", ctx_stmts: list | None = None):
        k = (stmt["id"], target_id)
        a = self.about.setdefault(k, {"basis": [], "certain": False, "extra": {}, "scope": scope, "ctx": {}})
        if basis not in a["basis"]:
            a["basis"].append(basis)
        a["certain"] = a["certain"] or certain
        if extra:
            a["extra"].update(extra)
        for c in ctx_stmts or []:      # statements whose words this link relies on: their provenance is cited too
            a["ctx"][c["id"]] = c

    def add_conflict(self, stmt: dict, target_id: str, finding: dict):
        k = (stmt["id"], target_id)
        self.conflicts.setdefault(k, []).append(finding)


KIND_RANK = {"CONFLICT": 4, "TENSION": 3, "NOT_VERIFIABLE": 2, "NO_COUNTERPART": 1}


def norm_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()


def find_products(text: str, ctx: Ctx) -> list[tuple[str, str]]:
    """Non-overlapping, longest-first, case-insensitive product-name matches -> [(code, matched_text)]."""
    taken: list[tuple[int, int]] = []
    out = []
    for name, code in ctx.product_names:
        for m in re.finditer(r"(?<![A-Za-z0-9])" + re.escape(name) + r"(?![A-Za-z0-9])", text, re.I):
            if not any(a < m.end() and m.start() < b for a, b in taken):
                taken.append((m.start(), m.end()))
                out.append((code, m.group(0)))
    return out


def own_facts(text: str, ctx: Ctx) -> dict:
    return {
        "pos": list(dict.fromkeys(re.findall(r"\bPO-\d{3,}\b", text))),
        "grns": list(dict.fromkeys(re.findall(r"\bGRN-\d{3,}\b", text))),
        "qtys": [int(q.replace(",", "")) for q in re.findall(r"(\d[\d,]*)\s*pcs\b", text, re.I)],
        "units": [int(q.replace(",", "")) for q in re.findall(r"(\d[\d,]*)\s*units\b", text, re.I)],
        "codes": [c for c in ctx.products if re.search(r"(?<![A-Za-z0-9-])" + re.escape(c) + r"(?![A-Za-z0-9-])", text)],
        "products": find_products(text, ctx),
        "percent": [int(p) for p in re.findall(r"(\d+)\s*%", text)],
    }


def ingest(data_dir: Path, graph_path: Path, out_dir: Path, baseline_hashes: dict | None = None) -> dict:
    t0 = time.perf_counter()
    msg_dir = data_dir / "messages"
    files = sorted(p for p in msg_dir.iterdir() if p.is_file())
    hashes_before = {f"messages/{p.name}": sha256_file(p) for p in files}
    report: dict = {"ingest_version": INGEST_VERSION, "python": platform.python_version(), "files": [],
                    "unresolved_references": [], "skipped_lines": {}, "unparsed_lines": {}, "errors": [],
                    "file_errors": [], "warnings": [], "new_files_not_in_baseline": []}
    docs = []
    for p in files:                       # every file is parsed; one bad file never hides another
        try:
            docs.append(parse_file(p))
        except MessageFileError as e:
            report["file_errors"].append(e.info)
    if report["file_errors"]:
        report["errors"] = [f"{e['file']}: {e['kind']}" + (f" (line {e['line']})" if e["line"] else "") + f": {e['detail']}"
                            for e in report["file_errors"]]
        report["source_files"] = len(files)
        return {"report": report, "acc": None}
    g = kg_store.Graph(graph_path)
    ctx = Ctx(g)
    acc = Acc()
    for d in docs:
        report["warnings"] += [{"file": d["file"], "warning": w} for w in d.get("warnings", [])]

    # ---- pass 1: documents, messages, statements (typing + dates + own facts)
    stmts: list[dict] = []
    for doc in docs:
        did = f"messages/{doc['file']}"
        msgs = doc["messages"]
        doc_node = acc.node("SourceDocument", did, "SOURCE_FACT", {
            "doc_id": did, "doc_type": doc["doc_type"], "title": doc["title"], "sha256": hashes_before[did],
            "licence": None, "row_count_actual": None, "row_count_declared": None, "known_gaps": [],
            "line_count": len(doc["lines"]), "message_count": len(msgs), "statement_count": 0,
            "unparsed_lines": doc["unparsed_lines"], "ingested_at": None},
            [{"doc_id": did, "file": doc["file"], "source_type": "file", "line_start": None, "line_end": None}])
        report["unparsed_lines"][doc["file"]] = doc["unparsed_lines"]
        prev_msg_stmts: list[dict] = []
        used_ids: set[str] = set()
        for mi, m in enumerate(msgs):
            mkey = f"{doc['file']}::{m['ls']}"
            internal = None
            plabel = re.sub(r"\s*\(.*\)\s*$", "", m["sender_label"]).strip()
            if plabel in ctx.persons:
                internal = ctx.persons[plabel]
            msrc = msg_source(doc, m, m["ls"], m["le"], m["text"])
            mnode = acc.node("Message", mkey, "SOURCE_FACT", {
                "message_id": mkey, "channel": doc["channel"], "sender_label": m["sender_label"],
                "sender_org": (m.get("org_label") if internal is None else None) or None, "sent_at": m["sent_iso"],
                "sent_at_raw": m["sent_raw"], "subject": m["subject"], "text": m["text"],
                "line_start": m["ls"], "line_end": m["le"], "body_line_start": m["body_ls"],
                "from_address": m.get("from_address"), "to_label": m.get("to_label"), "cc_label": m.get("cc_label"),
                "timezone_note": m["tz_note"], "text_sha256": sha256_text(m["text"]),
                "sender_is_internal": internal is not None, "untrusted": False}, [msrc])
            acc.edge(mnode["id"], "IN_DOCUMENT", doc_node["id"], "SOURCE_FACT", {}, [msrc])
            if internal is not None:
                acc.edge(mnode["id"], "SENT_BY", internal["id"], "SOURCE_FACT", {"match_basis": "exact_name"}, [msrc])
            if doc["channel"] == "whatsapp":
                units = [{"ls": m["ls"], "le": m["le"], "text": m["text"]}]
            else:
                units, skipped = split_email_body(doc, m)
                report["skipped_lines"][doc["file"]] = skipped
            supplier = internal is None
            cur_stmts: list[dict] = []
            for u in units:
                sid_key = f"{mkey}::{u['ls']}-{u['le']}"
                n = 2
                base = sid_key
                while sid_key in used_ids:
                    sid_key = f"{base}#{n}"
                    n += 1
                used_ids.add(sid_key)
                dates = extract_dates(u["text"], m["sent"])
                if not supplier:
                    ae = arrival_entry(u["text"], m["sent"])
                    if ae and not any(d["role"] == "arrival" for d in dates):
                        dates.append(ae)
                primary = pick_primary(dates)
                duration = next((d for d in dates if d["precision"] == "duration"), None)
                ty = type_statement(u["text"], supplier, dates)
                acts = ty["acts"]
                fcs = sorted({FACT_OF[a] for a in acts if a in FACT_OF})
                # a statement that asserts nothing (a request, an embedded instruction, an unmatched line) is a verbatim
                # record: node class SOURCE_FACT with fact_classes []; "UNCLASSIFIED" is a speech act, never a fact class
                fc = next((c for c in ("DIRECTIVE", "PROMISE", "CLAIM") if c in fcs), "SOURCE_FACT")
                reliability = ("external_supplier" if supplier else
                               ("internal_directive" if {"DIRECTIVE", "DECISION"} & set(acts) else "internal_firsthand"))
                ssrc = msg_source(doc, m, u["ls"], u["le"], u["text"])
                flags = set()
                if ty["untrusted"]:
                    flags.add(kg_store.UNTRUSTED_FLAG)
                if any(d["relative"] for d in dates):
                    flags.add("RELATIVE_DATE_INTERPRETED")
                uncertain = any(d["uncertain"] for d in dates)
                if uncertain:
                    flags.add("UNCERTAIN")
                st = acc.node("Statement", sid_key, fc, {
                    "statement_id": sid_key, "message_id": mkey, "text": u["text"], "text_flat": norm_ws(u["text"]),
                    "line_start": u["ls"], "line_end": u["le"], "speech_acts": acts, "typed_by": "rule",
                    "typing_rules": ty["rules"], "fact_classes": fcs, "reliability": reliability,
                    "certainty": "uncertain" if uncertain else "stated", "untrusted": ty["untrusted"],
                    "date_role": primary["role"] if primary else None,
                    "date_from": primary["date_from"] if primary else None,
                    "date_to": primary["date_to"] if primary else None,
                    "date_precision": (primary or duration or {}).get("precision"),
                    "date_event": primary["event"] if primary else None,
                    "duration_days_from": duration["duration_days_from"] if duration else None,
                    "duration_days_to": duration["duration_days_to"] if duration else None,
                    "date_resolution": (lambda x: (x["resolution"] + ("; alternative: " + x["alternative"] if x["alternative"] else ""))
                                        if x else None)(primary or duration),
                    "dates": dates, "csv_agreement": "not_checked", "promise_outcome": None,
                    "sender_label": m["sender_label"], "sent_at": m["sent_iso"], "channel": doc["channel"],
                    "stated_percent": own_facts(u["text"], ctx)["percent"] or None}, [ssrc], flags)
                st["_m"] = m
                st["_doc"] = doc
                st["_msg_id"] = mnode["id"]
                st["_own"] = own_facts(u["text"], ctx)
                st["_internal"] = internal
                st["_supplier"] = supplier
                acc.edge(st["id"], "EXTRACTED_FROM", mnode["id"], "SOURCE_FACT", {}, [ssrc])
                cur_stmts.append(st)
                stmts.append(st)
            bad = [x for x in cur_stmts if x["props"]["untrusted"]]
            if bad:        # the parent message holds text that tries to instruct a reader: mark it, keep every word
                mnode["props"]["untrusted"] = True
                mnode["props"]["untrusted_statement_ids"] = [x["key"] for x in bad]
                mnode["dq_flags"].add(kg_store.UNTRUSTED_FLAG)
            for s in cur_stmts:
                s["_msg_stmts"] = cur_stmts
                s["_prev"] = prev_msg_stmts if doc["channel"] == "whatsapp" else None
            prev_msg_stmts = cur_stmts
            doc_node["props"]["statement_count"] += len(cur_stmts)

    # templated wording across files (supplier statements only)
    groups: dict[str, set[str]] = defaultdict(set)
    for s in stmts:
        if s["_supplier"] and s["props"]["speech_acts"] != ["UNCLASSIFIED"]:
            groups[s["props"]["text_flat"].lower()].add(s["_doc"]["file"])
    for s in stmts:
        files_for = groups.get(s["props"]["text_flat"].lower(), set())
        if s["_supplier"] and len(files_for) >= 2:
            s["dq_flags"].add("TEMPLATED_WORDING")
            s["props"]["templated_in_files"] = len(files_for)

    # ---- pass 2: links
    for s in stmts:
        link_statement(s, ctx, acc, report)
    # ---- pass 3: COVERS_FOR (leave cover directives)
    covers = cover_edges(stmts, ctx, acc)
    # ---- pass 4: conflicts and agreement
    derive_conflicts(stmts, ctx, acc)
    outcomes(stmts, ctx, acc)
    # materialise ABOUT / CONFLICTS_WITH edges
    for (sid, tid), a in sorted(acc.about.items()):
        s = acc.nodes[sid]
        certain = a["certain"]
        props = {"link_basis": a["basis"], "link_confidence": "certain" if certain else "inferred", "scope": a["scope"]}
        props.update(a["extra"])
        if not certain:
            props["method_id"] = M_LINK
            props["derived_from"] = [sid, tid]
        srcs = list(s["sources"])
        for c in a["ctx"].values():
            srcs += [{**x, "source_role": "context_statement"} for x in c["sources"]]
        acc.edge(sid, "ABOUT", tid, "SOURCE_FACT" if certain else "DERIVED_FACT", props, srcs)
    for (sid, tid), findings in sorted(acc.conflicts.items()):
        best = max(findings, key=lambda f: KIND_RANK[f["conflict_kind"]])
        seen = []
        for f in sorted(findings, key=lambda f: -KIND_RANK[f["conflict_kind"]]):
            fk = {"field": f["field"], "conflict_kind": f["conflict_kind"], "rule": f["rule"]}
            if fk not in seen:
                seen.append(fk)
        props = {"conflict_kind": best["conflict_kind"], "field": best["field"], "fields": seen,
                 "message_side": best["message_side"], "csv_side": best["csv_side"],
                 "csv_side_sources": best["csv_side_sources"], "status": "unresolved",
                 "findings": findings, "method_id": M_CONFLICT}
        acc.edge(sid, "CONFLICTS_WITH", tid, "DERIVED_FACT", props, acc.nodes[sid]["sources"])
    for n in acc.nodes.values():
        for k in [k for k in n["props"] if k.startswith("_")]:
            del n["props"][k]
    for n in list(acc.nodes.values()):
        for k in [k for k in n if k.startswith("_")]:
            del n[k]

    g.close()
    hashes_after = {f"messages/{p.name}": sha256_file(p) for p in files}
    problems = []
    if hashes_before != hashes_after:
        problems.append("message files changed during ingestion")
    if baseline_hashes is not None:
        for k, v in hashes_before.items():
            if k not in baseline_hashes:                 # a newly added file: ingested and reported, never skipped
                report["new_files_not_in_baseline"].append({"file": k.split("/", 1)[1], "sha256": v})
            elif baseline_hashes[k] != v:                # an existing file must still match its recorded hash
                problems.append(f"{k} differs from outputs/source_hashes.json")
        missing = [k for k in baseline_hashes if k.startswith("messages/") and k not in hashes_before]
        problems += [f"{k} missing from data/messages" for k in missing]
    n_msg = sum(1 for n in acc.nodes.values() if n["class"] == "Message")
    n_stmt = sum(1 for n in acc.nodes.values() if n["class"] == "Statement")
    for doc in docs:
        report["files"].append({
            "file": doc["file"], "doc_type": doc["doc_type"], "lines": len(doc["lines"]),
            "messages": len(doc["messages"]),
            "statements": acc.nodes[f"SourceDocument:messages/{doc['file']}"]["props"]["statement_count"],
            "sha256": hashes_before[f"messages/{doc['file']}"],
            "sha256_after": hashes_after[f"messages/{doc['file']}"],
            "baseline_status": ("no_baseline" if baseline_hashes is None else
                                "new_not_in_baseline" if f"messages/{doc['file']}" not in baseline_hashes else
                                "matches" if baseline_hashes[f"messages/{doc['file']}"] == hashes_before[f"messages/{doc['file']}"]
                                else "differs"),
            "matches_baseline": (None if baseline_hashes is None or f"messages/{doc['file']}" not in baseline_hashes
                                 else baseline_hashes[f"messages/{doc['file']}"] == hashes_before[f"messages/{doc['file']}"])})
    report.update({"problems": problems, "messages": n_msg, "statements": n_stmt,
                   "source_files": len(docs), "covers_for_edges": covers})
    if problems:
        report["errors"] = problems
        return {"report": report, "acc": None}
    return {"report": report, "acc": acc, "seconds": time.perf_counter() - t0, "hashes": hashes_before}


# --------------------------------------------------------------------------- linking

def link_statement(s: dict, ctx: Ctx, acc: Acc, report: dict) -> None:
    own, m, doc = s["_own"], s["_m"], s["_doc"]
    text = s["props"]["text"]
    sid = s["id"]
    po_basis: dict[str, tuple[list[str], bool, dict]] = {}
    # explicit PO ids
    for po in own["pos"]:
        if po in ctx.pos:
            po_basis[po] = (["explicit_id_in_text"], True, {})
        else:
            report["unresolved_references"].append({"statement": s["key"], "reference": po, "kind": "PurchaseOrder"})
    ctx_src = None  # (statement used as context, kind)
    if not own["pos"] and own["grns"] == []:
        if s["_prev"] is not None:  # chat: immediately preceding message, only if it names exactly one PO itself
            prev = s["_prev"]
            named = {po for p in prev for po in p["_own"]["pos"] if po in ctx.pos}
            if len(named) == 1:
                po = next(iter(named))
                ctx_src = [p for p in prev if po in p["_own"]["pos"]]
                po_basis[po] = (["same_chat_named_po"], False, {"context_statement": [p["key"] for p in ctx_src]})
                ctx_src = prev
        elif s["_prev"] is None:  # email/notes: the other statements of the same message
            named = {po for p in s["_msg_stmts"] if p is not s for po in p["_own"]["pos"] if po in ctx.pos}
            if len(named) == 1:
                po = next(iter(named))
                ctx_src = [p for p in s["_msg_stmts"] if p is not s]
                po_basis[po] = (["same_message_named_po"], False,
                                {"context_statement": [p["key"] for p in ctx_src if po in p["_own"]["pos"]]})
    for po, (basis, certain, extra) in po_basis.items():
        named_by = [p for p in (ctx_src or []) if po in p["_own"]["pos"]] if not certain else []
        for b in basis:
            acc.add_about(s, ctx.pos[po]["id"], b, certain, extra, "po", named_by)
    # line-level scope: own evidence first; context evidence only for dated, line-scoped statements
    primary_role = s["props"]["date_role"]
    dated = primary_role in LINE_ROLES
    chat_reply = s["_prev"] is not None and bool(set(s["props"]["speech_acts"]) & {"SUPPLIER_CLAIM", "PROMISE", "CONDITIONAL_PROMISE", "INTERNAL_REPORT"})
    ctx_ok = dated or chat_reply
    if own["grns"]:
        pass  # a receipt statement is tied to its Receipt (which has its own AGAINST_LINE edge)
    else:
        for po in po_basis:
            lines = ctx.po_lines(po)
            qtys = list(own["qtys"])
            prods = [c for c, _ in own["products"]] + own["codes"]
            where = "own text"
            if not qtys and not prods and ctx_ok and ctx_src:
                qtys = [q for p in ctx_src for q in p["_own"]["qtys"]]
                prods = [c for p in ctx_src for c, _ in p["_own"]["products"]] + [c for p in ctx_src for c in p["_own"]["codes"]]
                where = "context"
                supplied = [p for p in ctx_src if p["_own"]["qtys"] or p["_own"]["products"] or p["_own"]["codes"]]
            note = None
            cand = [l for l in lines if l["props"]["qty"] in qtys] if qtys else []
            if cand and prods:
                narrowed = [l for l in cand if l["props"]["rm_code"] in prods]
                if narrowed or any(p in {l["props"]["rm_code"] for l in lines} for p in prods):
                    cand = narrowed
            if len(cand) == 1:
                l = cand[0]
                basis = ["quantity_match"] + (["inferred_product_and_qty"] if prods and l["props"]["rm_code"] in prods else [])
                extra = {"matched_value": l["props"]["qty"], "matched_po_line_id": l["key"], "evidence": where,
                         "evidence_quote": text if where == "own text" else " | ".join(p["props"]["text_flat"] for p in supplied)}
                if where == "context":
                    extra["context_statement"] = [p["key"] for p in supplied]
                for b in basis:
                    acc.add_about(s, l["id"], b, False, extra, "po_line", supplied if where == "context" else None)
                if where == "context":
                    acc.add_about(s, l["id"], "same_chat_named_po" if s["_prev"] is not None else "same_message_named_po",
                                  False, {}, "po_line", supplied)
                if len(lines) == 1:
                    acc.add_about(s, l["id"], "sole_line_of_po", False, {}, "po_line")
            elif len(cand) == 0 and len(lines) == 1 and (ctx_ok or own["qtys"]) and s["props"]["speech_acts"] != ["REQUEST"]:
                l = lines[0]
                if qtys and l["props"]["qty"] not in qtys:
                    note = f"quantity {qtys} does not equal the only line of {po} ({l['props']['qty']}); line link not made"
                else:
                    acc.add_about(s, l["id"], "sole_line_of_po", False, {"matched_po_line_id": l["key"]}, "po_line")
            elif len(cand) > 1:
                note = f"quantity {qtys} matches {len(cand)} lines of {po}; PO-level link only"
            elif qtys and not cand:
                note = f"quantity {qtys} equals no line of {po}; PO-level link only"
            if note:
                s["props"].setdefault("line_scope_notes", []).append(note)
    # an instruction in the same message as a list of rejected-GRN lines: it is about those receipts and their POs
    if REPLACEMENT_RE.search(text) and not own["pos"] and not own["grns"] and not s["props"]["untrusted"]:
        listed = [p for p in s["_msg_stmts"] if p is not s and REJ_LIST_RE.match(p["props"]["text"])
                  and p["_own"]["grns"] and p["_own"]["grns"][0] in ctx.receipts]
        for p in listed:
            rc = ctx.receipts[p["_own"]["grns"][0]]
            extra = {"context_statement": [p["key"]]}
            acc.add_about(s, rc["id"], "same_message_listed_grns", False, extra, "receipt", [p])
            line = ctx.g.out(rc["id"], "AGAINST_LINE")[0]
            acc.add_about(s, f"PurchaseOrder:{line['props']['po_id']}", "same_message_listed_grns", False, extra, "po", [p])
    # receipts
    for gid in own["grns"]:
        if gid in ctx.receipts:
            acc.add_about(s, ctx.receipts[gid]["id"], "explicit_id_in_text", True, {}, "receipt")
        else:
            report["unresolved_references"].append({"statement": s["key"], "reference": gid, "kind": "Receipt"})
    # vendors
    vkeys: dict[str, tuple[str, bool]] = {}
    if doc["channel"] == "whatsapp":
        vk = ctx.vendor_by_title(doc["title"])
    else:
        vk = ctx.vendor_by_domain(m.get("org_label")) if s["_supplier"] else None
    if vk:
        acc.add_about(s, f"Vendor:{vk}", "vendor_alias_header", False, {}, "vendor")
    for alias, key in ctx.vendor_alias.items():
        if len(alias.split()) >= 2 and re.search(r"(?<![A-Za-z])" + re.escape(alias) + r"(?![A-Za-z])", text, re.I):
            acc.add_about(s, f"Vendor:{key}", "name_exact" if alias in ctx.vendor_full else "vendor_alias_text",
                          alias in ctx.vendor_full, {}, "vendor")
    # people
    for name, p in ctx.persons.items():
        if re.search(r"(?<![A-Za-z])" + re.escape(name) + r"(?![A-Za-z])", text):
            acc.add_about(s, p["id"], "name_exact", True, {}, "person")
    for fn, p in ctx.first_names.items():
        if re.search(r"(?<![A-Za-z])" + re.escape(fn) + r"(?![A-Za-z])", text) and \
                (s["id"], p["id"]) not in acc.about:
            acc.add_about(s, p["id"], "first_name_unique", False, {}, "person")
    # products
    for c in own["codes"]:
        acc.add_about(s, ctx.products[c]["id"], "explicit_id_in_text", True, {}, "product")
    for c, matched in own["products"]:
        acc.add_about(s, ctx.products[c]["id"], "name_exact", True, {"matched_text": matched}, "product")
    # plan versions
    low = text.lower()
    for pv in ctx.plan_versions:
        mm = re.match(r"^(\d{4})-(\d{2}) (draft|final)(?: (v\d+))?", pv["key"])
        if not mm:
            continue
        month_name = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october",
                      "november", "december"][int(mm.group(2)) - 1]
        if month_name in low and mm.group(3) in low and (not mm.group(4) or re.search(r"\b" + mm.group(4) + r"\b", low)):
            extra = {"matched_tokens": [month_name, mm.group(3), mm.group(4)]}
            if own["units"]:
                extra["quoted_units"] = own["units"][0]
                extra["plan_total_in_graph"] = pv["props"]["planned_qty_total"]
            acc.add_about(s, pv["id"], "plan_version_tokens", False, extra, "plan_version")


def cover_edges(stmts: list[dict], ctx: Ctx, acc: Acc) -> int:
    n = 0
    by_msg: dict[str, list[dict]] = defaultdict(list)
    for s in stmts:
        by_msg[s["_msg_id"]].append(s)
    for mid, group in by_msg.items():
        leave = None
        for s in group:
            lm = re.search(r"\b([A-Z][a-z]+)\s+is\s+on\s+leave\b", s["props"]["text"])
            period = next((d for d in s["props"]["dates"] if d["role"] == "leave_period"), None)
            if lm and period and lm.group(1) in ctx.first_names:
                leave = (ctx.first_names[lm.group(1)], period, s)
        if not leave:
            continue
        covered, period, lstmt = leave
        for s in group:
            t = s["props"]["text"]
            a = re.search(r"\b([A-Z][a-z]+)\s+will\s+follow\s+up\s+on\s+all\s+of\s+([A-Z][a-z]+)'s\s+(domestic|import)\s+suppliers", t)
            b = re.search(r"\b([A-Z][a-z]+)\s+will\s+take\s+any\s+(domestic|import)\s+supplier\s+queries", t)
            spec = None
            if a and a.group(1) in ctx.first_names and a.group(2) in ctx.first_names:
                spec = (ctx.first_names[a.group(1)], ctx.first_names[a.group(2)], a.group(3), "own_suppliers_of_covered")
            elif b and b.group(1) in ctx.first_names:
                spec = (ctx.first_names[b.group(1)], covered, b.group(2), "any")
            if spec:
                who, whom, lane, breadth = spec
                acc.edge(who["id"], "COVERS_FOR", whom["id"], "DIRECTIVE", {
                    "scope_kind": "vendor_lane", "scope_value": lane.capitalize(), "scope_breadth": breadth,
                    "valid_from": period["date_from"], "valid_to": period["date_to"], "status": "directive_unconfirmed",
                    "statement_id": s["key"], "leave_statement_id": lstmt["key"], "method_id": M_COVER,
                    "link_basis": ["first_name_unique"]}, s["sources"] + lstmt["sources"])
                n += 1
    return n


# --------------------------------------------------------------------------- conflicts, agreement, outcomes

def po_csv_sources(po: dict) -> list[dict]:
    return list(po["sources"])


def date_phrase(p: dict) -> str:
    """Display text for a statement's primary date: one day, or the whole range (never just its first day)."""
    if p["date_from"] == p["date_to"]:
        return f"{p['date_from']}"
    return f"range {p['date_from']} to {p['date_to']}"


def finding(kind, field, message_side, csv_side, csv_sources, rule, **extra):
    return {"conflict_kind": kind, "field": field, "message_side": message_side, "csv_side": csv_side,
            "csv_side_sources": csv_sources, "rule": rule, **extra}


def derive_conflicts(stmts: list[dict], ctx: Ctx, acc: Acc) -> None:
    by_id = {s["id"]: s for s in stmts}
    po_ids_of = defaultdict(list)
    line_ids_of = defaultdict(list)
    rec_ids_of = defaultdict(list)
    for (sid, tid), a in acc.about.items():
        if tid.startswith("PurchaseOrder:"):
            po_ids_of[sid].append(tid)
        elif tid.startswith("PurchaseOrderLine:"):
            line_ids_of[sid].append(tid)
        elif tid.startswith("Receipt:"):
            rec_ids_of[sid].append(tid)
    g = ctx.g
    cutoff = ctx.cutoff
    for s in stmts:
        p = s["props"]
        m = s["_m"]
        quote = p["text_flat"]
        sent_naive = m.get("sent_india") or m.get("sent")
        acts = set(p["speech_acts"])
        if p["untrusted"]:
            # text that instructs a reader is data: it is never compared with, or allowed to alter, any CSV fact
            p["csv_agreement"] = "not_checked"
            p["csv_check"] = {"note": "untrusted embedded instruction; stored verbatim, never compared with or applied to the CSV"}
            continue
        # K1: message dated before the PO it names was created
        for pid in po_ids_of[s["id"]]:
            po = g.node(pid)
            if sent_naive is not None and po["props"].get("created_at"):
                created = datetime.strptime(po["props"]["created_at"], "%Y-%m-%d %H:%M")
                if sent_naive < created:
                    # a chat export states no timezone: if the clock were UTC the message would be 5h30 later
                    alt = sent_naive + timedelta(hours=5, minutes=30) if p["channel"] == "whatsapp" else None
                    tz_dep = alt is not None and alt >= created
                    kind = "TENSION" if tz_dep else "CONFLICT"
                    s["dq_flags"].add("CHRONOLOGY_TIMEZONE_DEPENDENT" if tz_dep else "CHRONOLOGY_CONFLICT")
                    note = (f"; timezone-dependent: the export states no timezone, and if its clock were UTC the message would be sent "
                            f"{alt.strftime('%Y-%m-%d %H:%M')} India time, which is not before creation") if tz_dep else ""
                    acc.add_conflict(s, pid, finding(
                        kind, "created_at",
                        f"message sent {p['sent_at']} ({m['tz_note'] or 'timezone assumed India'}) talks about {po['key']}: \"{quote}\"{note}",
                        f"purchase_orders.csv: {po['key']} created_at {po['props']['created_at']}, approved_at {po['props']['approved_at']}",
                        po_csv_sources(po), "message_before_po_created", timezone_dependent=tz_dep))
        # K5: receipt confirmed by stores although its PO is not approved
        for rid in rec_ids_of[s["id"]]:
            rc = g.node(rid)
            if "RECEIPT_ON_UNAPPROVED_PO" in rc["dq_flags"]:
                line = g.out(rid, "AGAINST_LINE")[0]
                po = g.find("PurchaseOrder", line["props"]["po_id"])
                acc.add_conflict(s, po["id"], finding(
                    "TENSION", "approved_at", f"stores report a receipt on {po['key']}: \"{quote}\"",
                    f"purchase_orders.csv: {po['key']} status {po['props']['status']}, approved_at {po['props']['approved_at']}; "
                    f"receipts.csv: {rc['key']} exists", po_csv_sources(po) + rc["sources"], "receipt_on_unapproved_po"))
        for lid in line_ids_of[s["id"]]:
            line = g.node(lid)
            lp = line["props"]
            received = ctx.line_receipts(line)
            # K2: goods said to have arrived / passed inspection; CSV shows nothing received for that line
            arrived = bool(ARRIVED_RE.search(p["text"]))
            if "INTERNAL_REPORT" in acts and (arrived or QUALITY_RE.search(p["text"])) and lp["qty_received"] == 0 and not received:
                po = g.find("PurchaseOrder", lp["po_id"])
                so = next(iter(g.out(po["id"], "FOR_ORDER")), None)
                inv = inventory_check(ctx, lp["rm_code"], so["key"] if so else None)
                qc = "no row in quality_checks.csv for any receipt against " + line["key"]
                acc.add_conflict(s, lid, finding(
                    "CONFLICT", "qty_received" if arrived else "quality_checks/receipts",
                    f"internal {'arrival' if arrived else 'quality'} report {p['sent_at']}: \"{quote}\"",
                    f"purchase_order_lines.csv: {line['key']} qty {lp['qty']}, qty_received {lp['qty_received']}; "
                    f"no row in receipts.csv where po_line_id = {line['key']}; {qc}; {inv['summary']}",
                    line["sources"] + [{"type": "query", "description": f"receipts.csv rows where po_line_id = {line['key']}", "result_count": 0},
                                       {"type": "query", "description": inv["query"], "result_count": inv["rows_same_so"],
                                        "other_rows_for_product": inv["rows_other"]}],
                    "arrival_without_receipt" if arrived else "quality_claim_without_receipt"))
                p_inv = p.setdefault("inventory_check", inv)
            # K3: supplier gives a newer status/date for a line whose CSV promised_date has passed with nothing received
            # (a status is needed: a stated schedule date or a progress word; an apology, a payment condition, or a line
            #  of a PO that was never approved does not breach a promised date)
            status_given = (p["date_role"] in SCHEDULE_ROLES or p["date_event"] in ("dispatch", "port_arrival", "factory_arrival")
                            or bool(PROGRESS_RE.search(p["text"])))
            po_line_po = g.find("PurchaseOrder", lp["po_id"])
            if s["_supplier"] and acts & {"SUPPLIER_CLAIM", "PROMISE"} and "CONDITIONAL_PROMISE" not in acts and status_given \
                    and po_line_po["props"]["approved_at"] and lp["qty_received"] < lp["qty"] \
                    and lp["promised_date"] and sent_naive is not None and lp["promised_date"] < sent_naive.strftime("%Y-%m-%d"):
                acc.add_conflict(s, lid, finding(
                    "TENSION", "promised_date",
                    f"supplier statement {p['sent_at']}: \"{quote}\"" + (f" (stated {'date' if p['date_from'] == p['date_to'] else 'range'} {date_phrase(p).replace('range ', '')}, role {p['date_role']})" if p["date_role"] else ""),
                    f"purchase_order_lines.csv: {line['key']} promised_date {lp['promised_date']}, qty {lp['qty']}, qty_received {lp['qty_received']}",
                    line["sources"], "promised_date_passed_status_given"))
            # K4: dispatch said to have happened (or due) on/before the CSV cut-off but nothing is received
            if p["date_event"] == "dispatch" and p["date_role"] in ("dispatch", "deadline") and p["date_to"] and p["date_to"] <= cutoff \
                    and lp["qty_received"] == 0 and not received:
                # a dispatch on or after the last CSV receipt date cannot yet show as a receipt: nothing can be concluded
                unprovable = p["date_to"] >= cutoff
                acc.add_conflict(s, lid, finding(
                    "NOT_VERIFIABLE" if unprovable else "TENSION", "qty_received",
                    f"{p['sent_at']}: \"{quote}\" ({'dispatch deadline' if p['date_role'] == 'deadline' else 'dispatch date'} {date_phrase(p)})",
                    f"purchase_order_lines.csv: {line['key']} qty_received 0; no receipt row; CSV receipts run to {cutoff}. "
                    + ("The stated dispatch date is not before the CSV cut-off, so a missing receipt proves nothing."
                       if unprovable else "Dispatch is not receipt, so this is not a contradiction."),
                    line["sources"] + [{"type": "query", "description": f"receipts.csv rows where po_line_id = {line['key']}", "result_count": 0}],
                    "dispatch_without_receipt"))
        # K8: an email names one line of a multi-line PO
        if m and p["channel"] == "email" and s["_supplier"]:
            for pid in po_ids_of[s["id"]]:
                lines = ctx.po_lines(pid.split(":", 1)[1])
                linked = [l for l in line_ids_of[s["id"]] if l.startswith(f"PurchaseOrderLine:{pid.split(':', 1)[1]}-")]
                if len(lines) > 1 and len(linked) == 1:
                    po = g.node(pid)
                    acc.add_conflict(s, pid, finding(
                        "TENSION", "lines",
                        f"statement covers {linked[0].split(':', 1)[1]} only: \"{quote}\"",
                        f"{po['key']} has {len(lines)} lines: " + ", ".join(f"{l['key']} ({l['props']['rm_code']}, {l['props']['qty']})" for l in lines),
                        po_csv_sources(po), "email_covers_one_line"))
        # agreement with CSV for statements that state something checkable
        agree = check_agreement(s, ctx, acc)
        if agree:
            p["csv_agreement"] = agree[0]
            p["csv_check"] = agree[1]
        if NO_CSV_FIELD_RE.search(p["text"]) and p["csv_agreement"] == "not_checked":
            p["csv_agreement"] = "no_counterpart"
            p["csv_check"] = {"note": "no CSV table holds payment, price-revision or capacity facts"}
    # K9: a message presents a list of rejected receipts as the rejection report; compare it with every rejected receipt
    #     in the CSV. "This week" has no exact bounds, so three readings are computed and the narrowest one that still
    #     has to contain the report's own entries (from the earliest listed receipt to the message date) is the primary.
    by_msg: dict[str, list] = defaultdict(list)
    for s in stmts:
        mm = REJ_LIST_RE.match(s["props"]["text"])
        if mm and mm.group(1) in ctx.receipts and not s["props"]["untrusted"] and s["_m"].get("sent"):
            by_msg[s["_msg_id"]].append((s, mm.group(1)))
    qcs_all = [qc for qc in g.nodes("QualityCheck") if qc["props"]["qty_rejected"] > 0]
    for mid, items in by_msg.items():
        m = items[0][0]["_m"]
        sent_dt = m.get("sent_india") or m["sent"]
        sent_d = sent_dt.date()
        listed = {gid for _, gid in items}
        listed_qc = {gid: next(iter(g.inn(ctx.receipts[gid]["id"], "INSPECTS")), None) for gid in listed}
        checked = sorted(q["props"]["checked_at"] for q in listed_qc.values() if q)
        if not checked:
            continue
        stamp = lambda d: d.strftime("%Y-%m-%d %H:%M")
        wk_start = sent_d - timedelta(days=sent_d.weekday())
        readings = {
            "span_of_listed_receipts": (checked[0][:10] + " 00:00", sent_d.isoformat() + " 23:59"),
            "rolling_7_days": (stamp(sent_dt - timedelta(days=7)), stamp(sent_dt)),
            "monday_to_message_day": (wk_start.isoformat() + " 00:00", sent_d.isoformat() + " 23:59"),
        }
        counts = {}
        for name, (a, b) in readings.items():
            inside = [q for q in qcs_all if a <= q["props"]["checked_at"] <= b]
            counts[name] = {"from": a, "to": b, "rejected_receipts": len(inside),
                            "not_listed": sum(1 for q in inside if q["key"] not in listed),
                            "listed_inside": sum(1 for q in inside if q["key"] in listed),
                            "listed_receipt_ids": sorted(q["key"] for q in inside if q["key"] in listed),
                            "not_listed_receipt_ids": sorted(q["key"] for q in inside if q["key"] not in listed),
                            "listed_outside_receipt_ids": sorted(x for x in listed if x not in {q["key"] for q in inside})}
        prim = counts["span_of_listed_receipts"]
        if not prim["not_listed"]:
            continue
        a, b = readings["span_of_listed_receipts"]
        week = bool(re.search(r"\bthis week\b", m["text"], re.I))
        for s, gid in items:
            qc = listed_qc[gid]
            others = [q["key"] for q in qcs_all if a <= q["props"]["checked_at"] <= b and q["key"] not in listed]
            alt = "; other readings of 'this week': " + "; ".join(
                f"{k.replace('_', ' ')}: {v['rejected_receipts']} rejected, {v['not_listed']} not listed, "
                f"{v['listed_inside']} of the {len(listed)} listed inside" for k, v in counts.items() if k != "span_of_listed_receipts")
            acc.add_conflict(s, ctx.receipts[gid]["id"], finding(
                "TENSION", "completeness",
                f"the message lists {len(listed)} rejected receipts ({', '.join(sorted(listed))})"
                + (' as "this week"' if week else "") + f": \"{s['props']['text_flat']}\"",
                f"ASSUMED READING (the message says only \"this week\" and gives no bounds): quality_checks.csv has "
                f"{prim['rejected_receipts']} rows with qty_rejected > 0 checked between {a[:10]} (the earliest listed receipt) and "
                f"{b[:10]} (the message date); {prim['not_listed']} are not in the message" + alt,
                (qc["sources"] if qc else []) + [{"type": "query", "description":
                    f"quality_checks.csv rows where qty_rejected > 0 and checked_at between '{a}' and '{b}'",
                    "result_count": prim["rejected_receipts"], "not_listed_in_message": others}],
                "partial_rejection_list", windows=counts, primary_window="span_of_listed_receipts",
                window_assumption=("The message states no bounds for \"this week\". The primary window runs from the earliest listed "
                                   "receipt's check date to the message date: an ASSUMED reading, not a confirmed fact. The other readings "
                                   "are kept in windows with their receipt ids; none of them is established by the sources.")))
    # K6: draft clean-up directive against draft POs that a supplier says are waiting
    waiting = defaultdict(list)
    for s in stmts:
        if s["_supplier"] and not s["props"]["untrusted"] and AWAITING_RE.search(s["props"]["text"]):
            for pid in po_ids_of[s["id"]]:
                waiting[pid].append(s)
    for s in stmts:
        dm = re.search(r"draft\s+POs?\s+older\s+than\s+(\d+)\s+weeks?", s["props"]["text"], re.I)
        sent = s["_m"].get("sent")
        if not dm or sent is None:
            continue
        limit = sent - timedelta(weeks=int(dm.group(1)))
        for pid, waits in waiting.items():
            po = g.node(pid)
            created = datetime.strptime(po["props"]["created_at"], "%Y-%m-%d %H:%M")
            if po["props"]["approved_at"] is None and created <= limit:
                acc.add_conflict(s, pid, finding(
                    "TENSION", "status",
                    f"directive {s['props']['sent_at']}: \"{s['props']['text_flat']}\"; supplier says it is waiting: \"{waits[0]['props']['text_flat']}\"",
                    f"purchase_orders.csv: {po['key']} status {po['props']['status']}, created_at {po['props']['created_at']}, approved_at empty "
                    f"(older than {dm.group(1)} weeks counted from the message date {sent.date()}; the notes give no other reference date)",
                    po_csv_sources(po), "draft_cleanup_vs_waiting_supplier"))
    for (sid, tid), fs in acc.conflicts.items():
        st = by_id[sid]
        if any(f["conflict_kind"] == "CONFLICT" for f in fs):
            st["props"]["csv_agreement"] = "conflicts"
        elif st["props"]["csv_agreement"] in ("not_checked",):
            st["props"]["csv_agreement"] = "not_checked"


def inventory_check(ctx: Ctx, rm: str, so: str | None) -> dict:
    snap = ctx.snapshot()
    same = [r for r in snap["rows"] if r["rm"] == rm and r["so"] == so]
    other = [r for r in snap["rows"] if r["rm"] == rm and r["so"] != so]
    q = f"inventory_snapshots.csv rows dated {snap['date']} where rm_code = {rm} and so_id = {so}"
    if same:
        summary = f"{q}: {len(same)} row(s), qty_usable " + ", ".join(str(r['props']['qty_usable']) for r in same)
    else:
        summary = f"{q}: no row"
    if other:
        summary += f"; the same snapshot holds {rm} for other orders ({len(other)} rows, qty_usable total {sum(r['props']['qty_usable'] for r in other)})"
    return {"snapshot_date": snap["date"], "rm_code": rm, "so_id": so, "rows_same_so": len(same), "rows_other": len(other),
            "other_total_qty": sum(r["props"]["qty_usable"] for r in other), "summary": summary, "query": q}


def check_agreement(s: dict, ctx: Ctx, acc: Acc):
    p, own, g = s["props"], s["_own"], ctx.g
    text = p["text"]
    # stores GRN line: GRN id, product, qty, PO and grn_date against the receipt
    if re.match(r"^GRN GRN-", text) and len(own["grns"]) == 1 and own["grns"][0] in ctx.receipts:
        rc = ctx.receipts[own["grns"][0]]
        line = g.out(rc["id"], "AGAINST_LINE")[0]
        prod = ctx.products[line["props"]["rm_code"]]["props"]["name"]
        checks = {"po": line["props"]["po_id"] in own["pos"], "qty": rc["props"]["qty"] in own["qtys"],
                  "product": prod.lower() in text.lower(),
                  "grn_date": rc["props"]["grn_date"] == (s["_m"]["sent"].strftime("%Y-%m-%d") if s["_m"].get("sent") else None)}
        return ("agrees" if all(checks.values()) else "conflicts", checks)
    rm = re.match(r"^(GRN-\d+):\s*(\d+)\s+rejected\s+of\s+(\d+)", text)
    if rm and rm.group(1) in ctx.receipts:
        rc = ctx.receipts[rm.group(1)]
        qcs = g.inn(rc["id"], "INSPECTS")
        if qcs:
            qc = qcs[0]
            checks = {"qty_rejected": qc["props"]["qty_rejected"] == int(rm.group(2)), "receipt_qty": rc["props"]["qty"] == int(rm.group(3))}
            return ("agrees" if all(checks.values()) else "conflicts", checks)
    if AWAITING_RE.search(text):
        pids = [t.split(":", 1)[1] for (sid, t) in acc.about if sid == s["id"] and t.startswith("PurchaseOrder:")]
        if len(pids) == 1 and pids[0] in ctx.pos:
            ok = ctx.pos[pids[0]]["props"]["approved_at"] is None
            return ("agrees" if ok else "conflicts", {"po": pids[0], "csv_approved_at": ctx.pos[pids[0]]["props"]["approved_at"]})
    if own["units"]:
        for (sid, t), a in acc.about.items():
            if sid == s["id"] and t.startswith("PlanVersion:") and "plan_total_in_graph" in a["extra"]:
                ok = a["extra"]["quoted_units"] == a["extra"]["plan_total_in_graph"]
                return ("agrees" if ok else "conflicts", {"quoted_units": a["extra"]["quoted_units"],
                                                          "plan_total_in_graph": a["extra"]["plan_total_in_graph"]})
    return None


def outcomes(stmts: list[dict], ctx: Ctx, acc: Acc) -> None:
    arrivals: dict[str, list[dict]] = defaultdict(list)       # line id -> statements reporting that goods arrived
    for c in stmts:
        if c["props"]["date_role"] == "arrival" and not c["props"]["untrusted"]:
            for (sid, t) in acc.about:
                if sid == c["id"] and t.startswith("PurchaseOrderLine:"):
                    arrivals[t].append(c)
    for s in stmts:
        p = s["props"]
        if not ({"PROMISE", "CONDITIONAL_PROMISE"} & set(p["speech_acts"])):
            continue
        lines = [t for (sid, t) in acc.about if sid == s["id"] and t.startswith("PurchaseOrderLine:")]
        basis = {"cutoff": ctx.cutoff, "method_id": M_OUTCOME, "lines": [l.split(":", 1)[1] for l in lines]}
        if not p["date_to"]:
            p["promise_outcome"] = "open"
            basis["reason"] = "no date stated"
        elif p["date_to"] > ctx.cutoff:
            p["promise_outcome"] = "open"
            basis["reason"] = f"promised date {p['date_to']} is after the last CSV receipt date {ctx.cutoff}"
        else:
            kept = False
            for lid in lines:
                line = ctx.g.node(lid)
                if any(r["props"]["grn_date"] and r["props"]["grn_date"] >= (p["sent_at"] or "")[:10] for r in ctx.line_receipts(line)):
                    kept = True
            p["promise_outcome"] = "kept" if kept else "unverifiable"
            basis["reason"] = ("a receipt exists on the linked line on or after the message date" if kept else
                               "date has passed and the CSV shows no receipt; dispatch or delivery may still have happened outside the CSV")
        # message evidence: an arrival report on the same line. A report is not a receipt, and an arrival does not fix when
        # the goods were dispatched, so a dispatch promise is never called kept or missed from it.
        if p["date_event"] == "dispatch" and p["date_to"]:
            ev = []
            for lid in lines:
                for c in arrivals.get(lid, []):
                    if (c["props"]["sent_at"] or "") >= (p["sent_at"] or ""):
                        rel = ("on_or_before_dispatch_deadline" if c["props"]["date_to"] <= p["date_to"]
                               else "after_dispatch_deadline")
                        ev.append({"statement": c["key"], "line": lid.split(":", 1)[1], "claim_date": c["props"]["date_to"],
                                   "relation": rel, "is_receipt": False, "quote": c["props"]["text_flat"]})
            if ev:
                basis["message_evidence"] = ev
                basis["message_evidence_reading"] = (
                    "an arrival report is a claim, not a receipt, and it does not fix the dispatch day: the promised dispatch "
                    "deadline can neither be called kept nor missed from it")
                if p["promise_outcome"] == "kept":
                    pass
                else:
                    p["promise_outcome"] = "unverifiable"
        p["promise_outcome_basis"] = basis


# --------------------------------------------------------------------------- persistence

def apply_to_graph(graph_path: Path, acc: Acc, meta_extra: dict) -> None:
    """Replace every Phase-2 row in a COPY of graph.sqlite, then swap the file in atomically."""
    tmp = graph_path.with_suffix(".sqlite.tmp")
    shutil.copyfile(graph_path, tmp)
    con = sqlite3.connect(str(tmp))
    try:
        con.execute("BEGIN")
        con.execute("DELETE FROM edges WHERE src LIKE 'Message:%' OR src LIKE 'Statement:%' OR dst LIKE 'Message:%' "
                    "OR dst LIKE 'Statement:%' OR dst LIKE ? OR rel = 'COVERS_FOR'", (MESSAGE_DOC_PREFIX + "%",))
        con.execute("DELETE FROM nodes WHERE class IN ('Message','Statement') OR id LIKE ?", (MESSAGE_DOC_PREFIX + "%",))
        dumps = kg_store._dumps
        con.executemany("INSERT INTO nodes VALUES (?,?,?,?,?,?,?)", (
            (n["id"], n["class"], n["key"], n["fact_class"], dumps(n["props"]), dumps(n["sources"]), dumps(sorted(n["dq_flags"])))
            for n in sorted(acc.nodes.values(), key=lambda x: x["id"])))
        con.executemany("INSERT INTO edges (src, rel, dst, fact_class, props, sources) VALUES (?,?,?,?,?,?)", (
            (e["src"], e["rel"], e["dst"], e["fact_class"], dumps(e["props"]), dumps(e["sources"]))
            for e in sorted(acc.edges.values(), key=lambda x: (x["src"], x["rel"], x["dst"]))))
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", ("messages_ingest", dumps(meta_extra)))
        con.commit()
    except Exception:
        con.rollback()
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    os.replace(tmp, graph_path)


def export_graph(graph_path: Path, dest: Path) -> None:
    """Rewrite the JSONL export from the final sqlite graph (same line format as kg_build)."""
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
    rel_counts = Counter(e["rel"] for e in acc.edges.values())
    about = [e for e in acc.edges.values() if e["rel"] == "ABOUT"]
    by_conf = Counter(e["props"]["link_confidence"] for e in about)
    about_by_target = Counter((e["dst"].split(":", 1)[0], e["props"]["link_confidence"]) for e in about)
    conflicts = [e for e in acc.edges.values() if e["rel"] == "CONFLICTS_WITH"]
    stmts = [n for n in acc.nodes.values() if n["class"] == "Statement"]
    return {
        "edge_counts": dict(rel_counts),
        "about_edges": {"explicit_certain": by_conf.get("certain", 0), "inferred": by_conf.get("inferred", 0)},
        "about_by_target_class_and_confidence": {f"{k[0]}/{k[1]}": v for k, v in sorted(about_by_target.items())},
        "conflict_edges": len(conflicts),
        "conflict_edges_by_kind": dict(Counter(e["props"]["conflict_kind"] for e in conflicts)),
        "conflict_findings_by_rule": dict(Counter(f["rule"] for e in conflicts for f in e["props"]["findings"])),
        "statements_by_speech_act": dict(Counter(a for n in stmts for a in n["props"]["speech_acts"])),
        "statements_unclassified": sum(1 for n in stmts if n["props"]["speech_acts"] == ["UNCLASSIFIED"]),
        "statements_untrusted": sum(1 for n in stmts if n["props"]["untrusted"]),
        "statements_csv_agreement": dict(Counter(n["props"]["csv_agreement"] for n in stmts)),
        "statement_flags": dict(Counter(f for n in stmts for f in n["dq_flags"])),
        "statements_without_about": sum(1 for n in stmts if not any(e["src"] == n["id"] and e["rel"] == "ABOUT" for e in acc.edges.values())),
    }


def content_digest(acc: Acc) -> str:
    h = hashlib.sha256()
    for n in sorted(acc.nodes.values(), key=lambda x: x["id"]):
        h.update(kg_store._dumps({**n, "dq_flags": sorted(n["dq_flags"])}).encode())
    for e in sorted(acc.edges.values(), key=lambda x: (x["src"], x["rel"], x["dst"])):
        h.update(kg_store._dumps(e).encode())
    return h.hexdigest()


def run(data_dir: Path, graph_path: Path, out_dir: Path) -> int:
    baseline = None
    bp = out_dir / "source_hashes.json"
    if bp.exists():
        baseline = json.loads(bp.read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    failed = out_dir / "message_ingest_report.failed.json"
    try:
        res = ingest(data_dir, graph_path, out_dir, baseline)
    except Exception as e:      # unexpected: still a diagnostic, and the graph file was never opened for writing
        res = {"acc": None, "report": {"ingest_version": INGEST_VERSION, "errors": [f"unexpected {type(e).__name__}: {e}"],
                                       "file_errors": [], "warnings": [], "new_files_not_in_baseline": []}}
    report = res["report"]
    if res["acc"] is None:
        failed.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print("INGEST FAILED (graph left untouched):", *report["errors"], sep="\n  ", file=sys.stderr)
        return 1
    acc = res["acc"]
    report["summary"] = summarize(acc)
    report["content_digest"] = content_digest(acc)
    report["message_file_hashes"] = res["hashes"]
    report["method_ids"] = {"parse": M_PARSE, "typing": M_TYPE, "dates": M_DATE, "links": M_LINK, "conflicts": M_CONFLICT,
                            "cover": M_COVER, "promise_outcome": M_OUTCOME}
    try:
        apply_to_graph(graph_path, acc, {"ingest_version": INGEST_VERSION, "messages": report["messages"],
                                         "statements": report["statements"], "content_digest": report["content_digest"]})
        export_graph(graph_path, out_dir / "graph_export.jsonl")
    except Exception as e:
        report["errors"] = [f"writing the graph failed ({type(e).__name__}: {e}); the previous graph file was kept"]
        failed.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print("INGEST FAILED:", *report["errors"], sep="\n  ", file=sys.stderr)
        return 1
    report["seconds"] = round(res["seconds"], 3)
    (out_dir / "message_ingest_report.json").write_text(json.dumps(report, indent=2, sort_keys=True, default=str), encoding="utf-8")
    if failed.exists():
        failed.unlink()
    bpath = out_dir / "build_report.json"
    if bpath.exists():
        br = json.loads(bpath.read_text(encoding="utf-8"))
        br["phase2_message_ingestion"] = {"report": "message_ingest_report.json", "messages": report["messages"],
                                          "statements": report["statements"], "source_files": report["source_files"],
                                          "content_digest": report["content_digest"], "ingest_version": INGEST_VERSION}
        bpath.write_text(json.dumps(br, indent=2, sort_keys=True), encoding="utf-8")
    print(f"ingested {report['source_files']} files, {report['messages']} messages, {report['statements']} statements, "
          f"{report['summary']['edge_counts'].get('ABOUT', 0)} ABOUT, {report['summary']['conflict_edges']} CONFLICTS_WITH "
          f"in {report['seconds']}s")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Ingest data/messages into the graph (Phase 2)")
    ap.add_argument("--data", default=os.environ.get("DESTILA_DATA", "data"))
    ap.add_argument("--out", default="outputs")
    ap.add_argument("--graph", default=None)
    a = ap.parse_args(argv)
    out = Path(a.out).resolve()
    graph = Path(a.graph).resolve() if a.graph else out / "graph.sqlite"
    return run(Path(a.data).resolve(), graph, out)


if __name__ == "__main__":
    sys.exit(main())
