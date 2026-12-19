"""Workflow layer: composition mechanisms above single-turn record routing.

The mechanisms a complex request needs and a single CRUD turn does not
provide. It wraps an engine handle and only takes a turn when a request is
demonstrably more than one record action:

  - clarification   an incomplete create asks for its missing field and
                    carries the half-said request into the next turn
  - compound        "add milk and delete eggs" runs clause by clause, queues
                    the clauses behind a confirmation gate, and resolves an
                    anaphor ("with her") from the clause just executed
  - fanout          "everything about Acme" searches every archive;
                    "which contacts have meetings next week" joins two tools
  - graph           the fanout queries read a registry-driven identity and
                    relation graph instead of field heuristics
  - bulk by words   "mark all invoices due before December as paid" compiles
                    to the structured bulk operation
  - payload         "note: <body>" and "titled X with body: Y" keep the body
  - action memory   "what did I just add" answers from the last mutation
  - intent guard    an external action ("book a flight", "add it to my
                    Google calendar") is refused rather than misrouted onto a
                    lookalike record tool

The layer is deliberately opt-in and every mechanism is behind its own
switch: `WorkflowEngine(ctl).turn(text)` is the entry point, and with no
mechanism enabled it returns exactly `ctl.handle(text)` (the parity gate in
tests/test_workflow_parity.py measures that). The master switch is
REBAR_WORKFLOW; REBAR_WORKFLOW_<MECHANISM>=0/1 overrides one mechanism either
way, so a deployment can adopt them one at a time and a test can run one in
isolation.
"""
import datetime
import json
import os
import re

from core_py.shared import (BASE_DATE, CREATE_VERBS, DELETE_VERBS, EDIT_VERBS,
                            QUERY_VERBS, _verb_hit)
from tools import record_ops

from .relations import RelationGraph

MASTER_FLAG = "REBAR_WORKFLOW"
MECHANISMS = ("clarify", "compound", "fanout", "graph", "bulk", "payload",
              "memory", "guard")


def _env_flag(name):
    """The repository's flag convention: empty/0/false/no/off is off."""
    return os.environ.get(name, "").strip().lower() not in (
        "", "0", "false", "no", "off")


class WorkflowFlags:
    """Which workflow mechanisms are enabled in this process.

    The master switch decides the default for every mechanism; a
    per-mechanism variable that is present overrides it either way. Explicit
    construction (`WorkflowFlags(on=[...])`) is what the tests use to run one
    mechanism in isolation without touching the environment.
    """

    NAMES = MECHANISMS

    def __init__(self, on=(), off=()):
        self._on = frozenset(n for n in on if n in MECHANISMS)
        self._off = frozenset(n for n in off if n in MECHANISMS)

    @classmethod
    def from_env(cls):
        master = _env_flag(MASTER_FLAG)
        on, off = set(), set()
        for name in MECHANISMS:
            env = "%s_%s" % (MASTER_FLAG, name.upper())
            if env in os.environ:
                (on if _env_flag(env) else off).add(name)
            elif master:
                on.add(name)
        return cls(on, off)

    @classmethod
    def coerce(cls, value):
        if value is None:
            return cls.from_env()
        if isinstance(value, cls):
            return value
        if isinstance(value, dict):
            return cls([k for k, v in value.items() if v],
                       [k for k, v in value.items() if not v])
        if isinstance(value, str):
            value = [p for p in re.split(r"[,\s]+", value) if p]
        names = set(value)
        unknown = names - set(MECHANISMS)
        if unknown:
            raise ValueError("unknown workflow mechanism(s): %s"
                             % ", ".join(sorted(unknown)))
        return cls(names, set(MECHANISMS) - names)

    def on(self, name):
        return name in self._on

    def any(self):
        return bool(self._on)

    def enabled(self):
        return tuple(n for n in MECHANISMS if n in self._on)

    def as_dict(self):
        return {n: n in self._on for n in MECHANISMS}

    def __repr__(self):
        return "WorkflowFlags(%s)" % ", ".join(self.enabled())


_CONFIRM = re.compile(r"^\s*(confirm|yes|yep|ok|okay|do it|go ahead)\s*[.!]?\s*$", re.I)
_DECLINE = re.compile(r"^\s*(no|nope|decline|cancel|never mind|nevermind|stop)\s*[.!]?\s*$", re.I)
_ANAPHOR = re.compile(r"\b(her|him|them|it|that|those|these)\b", re.I)
_SPLIT = re.compile(r"\s+(?:and|then|also)\s+|,\s*(?:then|and)\s+", re.I)

_FIELD_QUESTION = {
    "date": "What date?", "time": "What time?", "amount": "How much was it?",
    "item": "What was it?", "title": "What should I call it?",
    "who": "Who was it with?", "location": "Where?", "recipient": "Who for?",
    "qty": "How many?", "body": "What should the note say?",
}


def _low(value):
    return str(value or "").strip().lower()


def _today():
    """BASE_DATE is the pinned ISO string; mechanisms want a real date."""
    return datetime.date.fromisoformat(str(BASE_DATE)[:10])


def _payload(result):
    """Unwrap the MCP-shaped result structured helpers return."""
    if isinstance(result, dict) and "content" in result:
        try:
            return json.loads(result["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            return result
    return result


def _norm_word(word):
    w = _low(word).strip(" .,!?:;'\"")
    if w.endswith("ies") and len(w) > 3:
        return w[:-3] + "y"
    if w.endswith("es") and len(w) > 2:
        return w[:-2]
    if w.endswith("s") and len(w) > 1:
        return w[:-1]
    return w


def _records_of(resp):
    if not isinstance(resp, dict):
        return []
    rows = resp.get("records")
    if isinstance(rows, list) and rows:
        return [r for r in rows if isinstance(r, dict)]
    rec = resp.get("record")
    return [rec] if isinstance(rec, dict) else []


def _summary(resp):
    if not isinstance(resp, dict):
        return str(resp)
    bits = [str(resp.get("status") or "?")]
    if resp.get("tool"):
        bits.append(str(resp["tool"]))
    if resp.get("action"):
        bits.append(str(resp["action"]))
    recs = _records_of(resp)
    if recs:
        labels = [str(r.get("title") or r.get("item") or r.get("id"))
                  for r in recs[:3]]
        bits.append(", ".join(labels))
    if resp.get("reason"):
        bits.append(str(resp["reason"]))
    return ": ".join(bits[:2]) + (" " + " / ".join(bits[2:]) if bits[2:] else "")


class WorkflowEngine:
    """One conversation's worth of workflow state over a record engine."""

    def __init__(self, ctl, flags=None):
        self.ctl = ctl
        self.flags = WorkflowFlags.coerce(flags)
        self.clarify = None          # {"text", "tool", "note", "ttl"}
        self.deferred = []           # clauses behind the current confirm gate
        self.compound_open = False
        self.bulk_pending = None     # {"tool","ids","changes","action","token"}
        self.last_mutation = None    # {"tool","action","record","records"}
        self.trace = []
        self._graph = None           # relation graph for this turn's archives

    # ------------------------------------------------------------- plumbing
    def _relations(self):
        """The workspace's relation graph, rebuilt after any mutation."""
        if not self.flags.on("graph"):
            return None
        if self._graph is None:
            self._graph = RelationGraph(self.ctl)
        return self._graph

    def _handle(self, text):
        r = self.ctl.handle(text)
        if isinstance(r, dict):
            self.trace.append({"say": text, "status": r.get("status"),
                               "tool": r.get("tool"), "action": r.get("action")})
            if r.get("status") == "done" and r.get("action") in (
                    "create", "edit", "delete", "undo", "import"):
                self._graph = None
                rows = _records_of(r)
                if rows:
                    self.last_mutation = {"tool": r.get("tool"),
                                          "action": r.get("action"),
                                          "record": rows[-1], "records": rows}
            if r.get("status") == "done" and r.get("action") == "create":
                self._backfill_person(text, r)
        return r

    def _person_in(self, text):
        m = re.search(r"\b(?:to|for|with|from)\s+([A-Z][a-z]+)\b", text)
        return m.group(1) if m else None

    def _backfill_person(self, text, r):
        """Fill a declared person field the sentence named but extraction missed.

        A join is only as good as the relation it reads: a message stored
        without its recipient is invisible to 'which contacts have messages'.
        Only an empty declared field is filled, never an extracted one.
        """
        if not (self.flags.on("graph") or self.flags.on("fanout")):
            return
        tool = r.get("tool")
        spec = (self.ctl.tools or {}).get(tool) or {}
        fields = [f for f in (spec.get("person_fields") or [])
                  if not (r.get("record") or {}).get(f)]
        if not fields:
            return
        person = self._person_in(text)
        if not person:
            return
        rec = r.get("record") or {}
        row = next((x for x in self.ctl._read(tool)
                    if x.get("id") == rec.get("id")), None)
        if row is None:
            return
        updated = self.ctl.do_edit(tool, row, {fields[0]: person})
        self._graph = None
        if updated:
            r["record"] = updated
            r["backfilled"] = {fields[0]: person}

    def _merge(self, parts, status=None, extra=None):
        parts = [p for p in parts if isinstance(p, dict)]
        recs = []
        for p in parts:
            recs.extend(_records_of(p))
        if status is None:
            sts = [p.get("status") for p in parts]
            if "pending_confirm" in sts:
                status = "pending_confirm"
            elif sts and all(s == "done" for s in sts):
                status = "done"
            elif any(s == "done" for s in sts):
                status = "partial"
            else:
                status = sts[-1] if sts else "abstain"
        out = {"status": status, "tool": "compound", "action": "compose",
               "parts": parts, "reply": " ; ".join(_summary(p) for p in parts)}
        if recs:
            out["records"] = recs
            out["record"] = recs[-1]
        for key in ("echo", "question", "confirm_token", "count", "sum"):
            for p in reversed(parts):
                if p.get(key) is not None:
                    out.setdefault(key, p[key])
        if extra:
            out.update(extra)
        return out

    # --------------------------------------------------------------- public
    def turn(self, text):
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        if not self.flags.any():
            # Every mechanism is off: this is the engine, verbatim, with none
            # of the layer's bookkeeping. The parity gate relies on it.
            return self.ctl.handle(text)
        raw = text
        # a bulk preview or a queued compound clause owns the next confirm
        if self.flags.on("bulk") and self.bulk_pending \
                and (_CONFIRM.match(raw) or _DECLINE.match(raw)):
            return self._bulk_answer(raw)
        if self.flags.on("compound") and self.compound_open \
                and (_CONFIRM.match(raw) or _DECLINE.match(raw)):
            return self._compound_answer(raw)
        if self.flags.on("compound") and self.compound_open \
                and self.ctl.pending is None and self.deferred:
            # the person asked something else and the gate was dropped:
            # the queued clauses go with it instead of firing later
            self.deferred = []
            self.compound_open = False

        if self.flags.on("clarify") and self.clarify:
            r = self._clarify_turn(raw)
            if r is not None:
                return r

        if self.flags.on("guard"):
            r = self._guard(raw)
            if r is not None:
                return r

        if self.flags.on("memory"):
            r = self._memory_query(raw)
            if r is not None:
                return r

        if self.flags.on("payload"):
            r = self._payload(raw)
            if r is not None:
                return r

        if self.flags.on("bulk"):
            r = self._bulk_request(raw)
            if r is not None:
                return r

        if self.flags.on("fanout") or self.flags.on("graph"):
            r = self._fanout(raw)
            if r is not None:
                return r

        if self.flags.on("compound"):
            r = self._compound(raw)
            if r is not None:
                return r

        r = self._handle(raw)
        if self.flags.on("clarify"):
            self._maybe_clarify(raw, r)
            if self.clarify:
                return self._clarify_reply(raw, self.clarify.get("note"),
                                           self.clarify.get("tool"))
        return r

    # --------------------------------------------------------- clarification
    CLARIFY_TTL = 6   # turns a half-said request stays open before it expires

    def _maybe_clarify(self, text, r):
        if not isinstance(r, dict):
            return
        if r.get("status") != "abstain" or r.get("reason") not in (
                "no_value", "no_subject"):
            return
        if r.get("action") != "create" or not r.get("tool"):
            return
        self.clarify = {"text": text, "tool": r.get("tool"),
                        "note": r.get("note") or "", "ttl": self.CLARIFY_TTL}

    def _clarify_question(self, note, tool):
        m = re.search(r"needs?\s+(.+?)(?:\s+-\s+state|\s*$)", note or "", re.I)
        fields = []
        if m:
            fields = [w for w in re.findall(r"[a-z_]+", m.group(1).lower())
                      if w not in ("and", "a", "an", "the")]
        qs = [_FIELD_QUESTION.get(f) for f in fields]
        qs = [q for q in qs if q]
        if qs:
            return " ".join(qs)
        if fields:
            return "What %s should I use?" % " and ".join(fields)
        return "What detail is missing for that %s?" % tool

    def _clarify_reply(self, text, note, tool, extra=None):
        out = {"status": "clarify", "tool": tool, "action": "ask",
               "question": self._clarify_question(note, tool),
               "pending": True, "echo": text,
               "note": note or "the request needs one more detail"}
        if extra:
            out.update(extra)
        self.trace.append({"say": text, "status": "clarify", "tool": tool})
        return out

    def _clarify_turn(self, text):
        """Continue or drop a half-said create. None means 'handle normally'."""
        if _DECLINE.match(text):
            self.clarify = None
            return {"status": "done", "tool": "clarify", "action": "cancel",
                    "reply": "Dropped that request."}
        # a pending confirmation owns the next turn: filling the half-said
        # request with "confirm" would answer the wrong question
        if self.ctl.pending is not None or _CONFIRM.match(text):
            self.clarify = None
            return None
        if self._looks_new(text):
            self.clarify = None
            return None
        pending = self.clarify
        ttl = int(pending.get("ttl") or self.CLARIFY_TTL) - 1
        if ttl <= 0:
            self.clarify = None
            return None
        merged = pending["text"].strip() + " " + text.strip()
        r = self._handle(merged)
        if isinstance(r, dict) and r.get("status") == "abstain" \
                and r.get("reason") in ("no_value", "no_subject") \
                and r.get("tool") == pending["tool"]:
            self.clarify = {"text": merged, "tool": pending["tool"],
                            "note": r.get("note") or "", "ttl": ttl}
            return self._clarify_reply(merged, r.get("note"),
                                       pending["tool"], {"filled": text})
        self.clarify = None
        return r

    def _looks_new(self, text):
        low = _low(text)
        if re.match(r"^(what|which|who|when|where|how|why|show|list|find|"
                    r"do i|did i|have i|is |are |was |were |can you|could you)\b",
                    low):
            return True
        if _verb_hit(low, CREATE_VERBS + EDIT_VERBS + DELETE_VERBS + QUERY_VERBS):
            try:
                if self.ctl.route(text):
                    return True
            except Exception:  # noqa: BLE001 - a route refusal is not a crash
                return True
        return False

    # ---------------------------------------------------------------- guards
    def _guard(self, text):
        low = _low(text)
        # an external side effect must not become a lookalike record write
        if re.match(r"^(send|email|mail)\b", low):
            person = re.search(r"\b(?:to|for)\s+([A-Z][a-z]+)\b", text)
            if person and not re.search(r"\b(invoice|deal|contract)\b.*\b\d", low):
                name = person.group(0)
                topic = re.sub(r"^(send|email|mail)\s+(an?\s+)?(email|message|mail)"
                               r"\s*(to\s+)?", "", text, flags=re.I)
                topic = re.sub(r"\b%s\b" % re.escape(name), "", topic,
                               flags=re.I).strip(" ,.-")
                try:
                    rec = self.ctl.do_create(
                        "messages", {"title": topic or "email",
                                     "recipient": name})
                except Exception as e:  # noqa: BLE001
                    return {"status": "abstain", "reason": "unsupported",
                            "detail": "I cannot send email (%s), and could "
                                      "not record it either." % e}
                return {"status": "done", "tool": "messages",
                        "action": "create", "record": rec,
                        "reply": "I cannot send email. I recorded it as a "
                                 "message for %s: %s" % (name, topic or "email")}
        if re.match(r"^(book|reserve)\b", low) and re.search(
                r"\b(flight|flights|hotel|ticket|tickets|ride|table)\b", low):
            return {"status": "abstain", "reason": "unsupported",
                    "detail": "I have no booking tool, so I will not pretend "
                              "the booking happened. I can store it as a trip "
                              "or a note instead."}
        # a calendar service is an external side effect: writing the meeting
        # here is honest, claiming an invite was sent is not. Plain "add a
        # calendar event" is a local meeting and is left to the engine.
        if re.search(r"\b(google|outlook|icloud|apple)\s+calendar\b|"
                     r"\bcalendar\s+(?:invite|invitation)\b|"
                     r"\bsend\s+(?:an?\s+)?invite\b|"
                     r"\badd\s+(?:it|this|that)\s+to\s+(?:my|the)\s+calendar\b|"
                     r"\bsync\b.*\bcalendar\b", low):
            return {"status": "abstain", "reason": "unsupported",
                    "detail": "I cannot change an external calendar or send an "
                              "invite. I can keep the meeting in your records "
                              "instead: say 'schedule a meeting with ...'."}
        if re.match(r"^(cancel|change|reschedule|check ?in)\b", low) and re.search(
                r"\b(flight|hotel|airline|boarding pass)\b", low):
            return {"status": "abstain", "reason": "unsupported",
                    "detail": "I cannot act on an airline or hotel booking; "
                              "that is outside this workspace. I can record "
                              "the trip or a note about it."}
        if re.search(r"\b(weight|height|blood pressure|heart rate|sleep|"
                     r"glucose|temperature)\b", low) and re.search(r"\d", low):
            return {"status": "abstain", "reason": "unsupported",
                    "detail": "I have no health-measurement tool; I will not "
                              "file that number under spending. Say 'add a "
                              "note: ...' if you want it kept."}
        return None

    # --------------------------------------------------------- action memory
    def _memory_query(self, text):
        low = _low(text)
        if not re.match(r"^(what|which|show).*(just|last)\s+(add|added|do|did|"
                        r"change|changed|delete|deleted|create|created)\b", low):
            return None
        if not self.last_mutation:
            return {"status": "abstain", "reason": "no_record",
                    "detail": "Nothing has been written in this conversation yet."}
        last = self.last_mutation
        rec = last.get("record") or {}
        label = rec.get("title") or rec.get("item") or rec.get("id")
        return {"status": "done", "tool": "memory", "action": "recall",
                "record": rec, "records": last.get("records") or [rec],
                "reply": "The last change was %s on %s: %s"
                         % (last.get("action"), last.get("tool"), label)}

    # --------------------------------------------------------------- payload
    def _payload(self, text):
        m = re.match(r"^\s*(note|memo)\s*:\s*(.+)$", text, re.I)
        if m:
            body = m.group(2).strip()
            r = self._handle("add a note: " + body)
            rec = (r.get("record") if isinstance(r, dict) else None) or {}
            if rec.get("id"):
                row = next((x for x in self.ctl._read("notes")
                            if x.get("id") == rec["id"]), None)
                if row is not None and not row.get("body"):
                    self.ctl.do_edit("notes", row, {"body": body})
                    self._graph = None
                    rec = row
            if isinstance(r, dict):
                r = dict(r)
                r["record"] = rec
                r["reply"] = "Saved the note."
                return r
        m = re.match(r"^\s*add a note titled\s+(.+?)\s+with body\s*:\s*(.+)$",
                     text, re.I)
        if m:
            title, body = m.group(1).strip(), m.group(2).strip()
            r = self._handle("add a note: " + title)
            rec = (r.get("record") if isinstance(r, dict) else None) or {}
            row = next((x for x in self.ctl._read("notes")
                        if x.get("id") == rec.get("id")), None)
            if row is not None:
                self.ctl.do_edit("notes", row, {"body": body})
                self._graph = None
                return {"status": "done", "tool": "notes", "action": "create",
                        "record": row,
                        "reply": "Saved the note %s." % title}
        return None

    # ---------------------------------------------------------------- bulk op
    def _tool_in_text(self, text):
        low = " %s " % _low(text)
        best = None
        for name, spec in (self.ctl.tools or {}).items():
            words = [name] + list(spec.get("keywords") or [])
            for w in words:
                if re.search(r"\b%s\b" % re.escape(_low(w)), low):
                    if best is None or len(w) > best[1]:
                        best = (name, len(w))
        return best[0] if best else None

    def _predicate(self, spec, text):
        """field -> callable(record) for the filter words in the request."""
        low = _low(text)
        fields = spec.get("fields") or {}
        preds = {}
        date_fields = [f for f, t in fields.items() if t == "date"]
        bool_fields = [f for f, t in fields.items() if t == "boolean"]
        money_fields = [f for f, t in fields.items() if t == "money"]
        # "due before December", "before 2027-01-01", "after May"
        m = re.search(r"\b(before|after|since|until)\s+"
                      r"(\d{4}-\d{2}-\d{2}|[a-z]+(?:\s+\d{4})?)", low)
        if m and date_fields:
            bound = self._date_bound(m.group(2))
            if bound:
                field = date_fields[0]
                op = m.group(1)
                def cmp(rec, field=field, bound=bound, op=op):
                    v = str(rec.get(field) or "")
                    return v[:10] < bound if op == "before" else (
                        v[:10] >= bound if op in ("after", "since") else v[:10] <= bound)
                preds[field] = cmp
        for f in bool_fields:
            if re.search(r"\bunpaid\b|\bnot paid\b|\bopen\b", low) and f == "done":
                preds[f] = lambda rec, f=f: not rec.get(f)
            elif re.search(r"\bpaid\b|\bdone\b|\bcompleted?\b", low) and f == "done":
                preds[f] = lambda rec, f=f: bool(rec.get(f))
            elif re.search(r"\bbought\b", low) and f == "bought":
                preds[f] = lambda rec, f=f: bool(rec.get(f))
            elif re.search(r"\bunbought\b|\bnot bought\b", low) and f == "bought":
                preds[f] = lambda rec, f=f: not rec.get(f)
        m = re.search(r"\b(?:in|at)\s+([A-Za-z][\w -]{1,30})$", text.strip())
        if m and "location" in fields:
            want = _low(m.group(1))
            preds["location"] = lambda rec, want=want: want in _low(rec.get("location"))
        if money_fields and re.search(r"\bover\s+(\d+)", low):
            n = float(re.search(r"\bover\s+(\d+)", low).group(1))
            f = money_fields[0]
            preds[f] = lambda rec, f=f, n=n: float(rec.get(f) or 0) > n
        return preds

    def _date_bound(self, word):
        word = _low(word)
        m = re.match(r"(\d{4})-(\d{2})-(\d{2})", word)
        if m:
            return word[:10]
        months = {name: i for i, name in enumerate(
            ["january", "february", "march", "april", "may", "june", "july",
             "august", "september", "october", "november", "december"], 1)}
        m = re.match(r"([a-z]+)(?:\s+(\d{4}))?", word)
        if m and m.group(1) in months:
            today = _today()
            year = int(m.group(2) or today.year)
            month = months[m.group(1)]
            if not m.group(2) and month < today.month:
                year += 1
            return "%04d-%02d-01" % (year, month)
        return None

    def _bulk_request(self, text):
        low = _low(text)
        if not re.search(r"\b(all|every|each)\b", low):
            return None
        if not re.search(r"\b(mark|set|change|update|delete|remove|clear|paid|done)\b", low):
            return None
        tool = self._tool_in_text(text)
        if not tool:
            return None
        spec = self.ctl.tools[tool]
        action = "delete" if re.search(r"\b(delete|remove|clear)\b", low) else "edit"
        if action not in (spec.get("actions") or []):
            return None
        changes = {}
        if action == "edit":
            if re.search(r"\b(as\s+)?paid\b", low) and "done" in (spec.get("fields") or {}):
                changes["done"] = True
            elif re.search(r"\b(as\s+)?done\b|\bcomplete\b", low) and "done" in (spec.get("fields") or {}):
                changes["done"] = True
            elif re.search(r"\bbought\b", low) and "bought" in (spec.get("fields") or {}):
                changes["bought"] = True
            else:
                m = re.search(r"\bto\s+([\w -]{1,30})$", text.strip())
                if not m:
                    return None
                changes[next(iter(spec.get("fields") or {"title": "keyword"}))] = m.group(1).strip()
        # the words that name the change ("as paid") are not a filter:
        # selecting only already-paid rows would make the request a no-op
        filter_text = text
        if changes.get("done"):
            filter_text = re.sub(r"\b(as\s+)?(paid|done|complete[d]?)\b", "",
                                 filter_text, flags=re.I)
        if changes.get("bought"):
            filter_text = re.sub(r"\bas\s+bought\b", "", filter_text, flags=re.I)
        preds = self._predicate(spec, filter_text)
        if action == "delete" and not preds:
            # the engine refuses an unfiltered bulk delete; an empty archive
            # must not turn that refusal into a cheerful "done, 0"
            return {"status": "abstain", "reason": "unsupported",
                    "detail": "A bulk delete needs a filter; say which ones."}
        rows = [r for r in self.ctl._read(tool)
                if all(p(r) for p in preds.values())]
        if not rows:
            return {"status": "done", "tool": tool, "action": action,
                    "count": 0, "reply": "No %s record matches that." % tool}
        ids = [r.get("id") for r in rows]
        ops = {"ids": ids}
        if changes:
            ops["changes"] = changes
        preview = _payload(record_ops._bulk(self.ctl, spec, ops, action))
        if preview.get("status") == "pending_confirm":
            self.bulk_pending = {"tool": tool, "ids": ids, "changes": changes,
                                 "action": action,
                                 "token": preview.get("confirm_token")}
            preview["reply"] = ("%d %s record(s) match. Say confirm to %s them."
                                % (len(ids), tool, action))
        return preview

    def _bulk_answer(self, text):
        pending = self.bulk_pending
        self.bulk_pending = None
        if _DECLINE.match(text):
            return {"status": "done", "tool": pending["tool"],
                    "action": "cancel", "reply": "Dropped that bulk change."}
        spec = self.ctl.tools[pending["tool"]]
        ops = {"ids": pending["ids"], "confirm_token": pending["token"]}
        if pending["changes"]:
            ops["changes"] = pending["changes"]
        result = _payload(record_ops._bulk(self.ctl, spec, ops,
                                          pending["action"]))
        self._graph = None
        return result

    # --------------------------------------------------------------- fanout
    def _tool_by_word(self, word):
        want = _norm_word(word)
        for name, spec in (self.ctl.tools or {}).items():
            forms = {_norm_word(name)} | {_norm_word(k) for k in
                                          (spec.get("keywords") or [])}
            if want in forms:
                return name
        return None

    def _match_entity(self, rec, entity):
        needle = _low(entity)
        for k, v in rec.items():
            if k in ("valid_from", "stated_since", "id"):
                continue
            if isinstance(v, str) and needle and needle in _low(v):
                return True
            if isinstance(v, (int, float)) and needle == _low(v):
                return True
        return False

    def _fanout(self, text):
        low = _low(text)
        # 1. entity dossier: everything about X
        m = re.match(r"^(?:show me |tell me )?(?:everything|all|anything)\s+"
                     r"(?:about|on|for)\s+(.+?)\s*[?.!]?$", text, re.I)
        if m:
            entity = m.group(1).strip()
            graph = self._relations()
            if graph is not None:
                groups = graph.dossier(entity)
            else:
                groups = {}
                for name in sorted(self.ctl.tools or {}):
                    found = [r for r in self.ctl._read(name)
                             if self._match_entity(r, entity)]
                    if found:
                        groups[name] = found
            if not groups:
                return {"status": "abstain", "reason": "no_record",
                        "tool": "fanout",
                        "detail": "Nothing on record mentions %s." % entity}
            counts = {k: len(v) for k, v in groups.items()}
            return {"status": "done", "tool": "fanout", "action": "search",
                    "entity": entity, "groups": groups, "counts": counts,
                    "total": sum(counts.values()),
                    "reply": "%s: %s" % (entity, ", ".join(
                        "%s (%d)" % (k, v) for k, v in sorted(counts.items())))}
        # 2. relation join: which <A> have <B> <when>
        m = re.match(r"^(?:which|what)\s+([a-z ]+?)\s+(?:have|has|with|got)\s+"
                     r"([a-z ]+?)(?:\s+(next week|this week|this month|today|"
                     r"tomorrow))?\s*[?.!]?$", low)
        if m:
            left = self._tool_by_word(m.group(1).strip())
            right = self._tool_by_word(m.group(2).strip())
            if left and right and left != right:
                window = self._date_window(m.group(3))
                right_rows = self.ctl._read(right)
                if window:
                    date_fields = [f for f, t in
                                   (self.ctl.tools[right].get("fields") or {}).items()
                                   if t == "date"]
                    if date_fields:
                        right_rows = [r for r in right_rows
                                      if window(str(r.get(date_fields[0]) or "")[:10])]
                left_rows = self.ctl._read(left)
                graph = self._relations()
                matches = []
                for rr in right_rows:
                    for lr in left_rows:
                        linked = graph.related(left, lr, right, rr) \
                            if graph is not None else self._related(lr, rr)
                        if linked:
                            matches.append({"left": lr, "right": rr})
                            break
                if not matches:
                    return {"status": "done", "tool": "join", "left": left,
                            "right": right, "matches": [], "records": [],
                            "reply": "No %s matches a %s." % (left, right)}
                keep = []
                for mt in matches:
                    if mt["left"] not in keep:
                        keep.append(mt["left"])
                return {"status": "done", "tool": "join", "left": left,
                        "right": right, "matches": matches, "records": keep,
                        "groups": {left: keep},
                        "reply": "; ".join(
                            "%s (%s)" % (mt["left"].get("title") or mt["left"].get("item"),
                                         mt["right"].get("date") or mt["right"].get("title"))
                            for mt in matches)}
        # 3. cross-tool money: how much do I owe X / X total across tools
        m = re.match(r"^(?:how much (?:do i|did i|have i) owe|"
                     r"what is the total (?:for|of))\s+(.+?)\s*[?.!]?$", low)
        if m:
            entity = m.group(1).strip()
            graph = self._relations()
            if graph is not None:
                total, groups = graph.money_total(entity)
            else:
                total, groups = 0.0, {}
                for name, spec in (self.ctl.tools or {}).items():
                    money = [f for f, t in (spec.get("fields") or {}).items()
                             if t == "money"]
                    if not money:
                        continue
                    rows = [r for r in self.ctl._read(name)
                            if self._match_entity(r, entity)]
                    if not rows:
                        continue
                    groups[name] = rows
                    for r in rows:
                        for f in money:
                            try:
                                total += float(r.get(f) or 0)
                            except (TypeError, ValueError):
                                pass
            if not groups:
                return {"status": "abstain", "reason": "no_record",
                        "tool": "join",
                        "detail": "Nothing on record matches %s." % entity}
            return {"status": "done", "tool": "join", "action": "sum",
                    "entity": entity, "total": total, "groups": groups,
                    "reply": "Total for %s: %.2f across %s"
                             % (entity, total, ", ".join(sorted(groups)))}
        return None

    def _related(self, left, right):
        lname = _low(left.get("title") or left.get("item") or left.get("name"))
        if not lname:
            return False
        for k, v in right.items():
            if isinstance(v, str) and _low(v) == lname:
                return True
            if isinstance(v, str) and lname in _low(v).split():
                return True
        # a stored id relation (who_id) is the strongest link
        for k, v in right.items():
            if k.endswith("_id") and v == left.get("id"):
                return True
        return False

    def _date_window(self, phrase):
        if not phrase:
            return None
        today = _today()
        phrase = _low(phrase)
        if phrase == "today":
            return lambda d: d == today.isoformat()
        if phrase == "tomorrow":
            t = today + datetime.timedelta(days=1)
            return lambda d: d == t.isoformat()
        if phrase in ("next week", "this week"):
            start = today - datetime.timedelta(days=today.weekday())
            if phrase == "next week":
                start += datetime.timedelta(days=7)
            end = start + datetime.timedelta(days=6)
            return lambda d: bool(d) and start.isoformat() <= d <= end.isoformat()
        if phrase == "this month":
            return lambda d: bool(d) and d[:7] == today.strftime("%Y-%m")
        return None

    # -------------------------------------------------------------- compound
    def _split_clauses(self, text):
        """The clause boundaries of a turn, or None when it is not a sequence."""
        raw = [p.strip(" .,!?") for p in _SPLIT.split(text) if p.strip()]
        if not raw:
            return None
        verbs = CREATE_VERBS + EDIT_VERBS + DELETE_VERBS + QUERY_VERBS
        # an "and" inside a noun list ("eggs and milk") is not a clause
        # boundary: a fragment without a leading verb rejoins the clause
        parts = []
        for p in raw:
            if parts and not self._starts_with_verb(p, verbs):
                parts[-1] = parts[-1] + " and " + p
            else:
                parts.append(p)
        if not (2 <= len(parts) <= 6):
            return None
        if not all(self._starts_with_verb(p, verbs) for p in parts):
            return None
        return parts

    def _clauses(self, text):
        """The clauses the compound mechanism owns: a sequence plus a reason.

        Only a destructive clause or an anaphor makes a turn a compound; an
        ordinary multi-item create stays one engine turn.
        """
        parts = self._split_clauses(text)
        if not parts:
            return None
        destructive = any(_verb_hit(_low(p), DELETE_VERBS + EDIT_VERBS)
                          for p in parts)
        anaphora = any(_ANAPHOR.search(p) for p in parts)
        return parts if (destructive or anaphora) else None

    def _starts_with_verb(self, clause, verbs):
        """A clause is a step only when its verb leads it.

        Matching a verb anywhere let a noun phrase carrying a verb-shaped
        word ('flour from my shopping list') become a second step.
        """
        words = re.findall(r"[a-z0-9:']+", _low(clause))
        for w in words[:3]:
            if w in ("please", "also", "then", "and", "can", "could", "would"):
                continue
            return _verb_hit(w, verbs)
        return False

    def _compound(self, text):
        clauses = self._clauses(text)
        if not clauses:
            return None
        if self.last_mutation and _ANAPHOR.search(text):
            # an anaphor may point at the previous turn, not only at an
            # earlier clause of this one
            rec = self.last_mutation.get("record") or {}
            name = rec.get("title") or rec.get("item") or rec.get("name")
            if name:
                text = re.sub(r"\b(her|him|them|it|that|those|these)\b",
                              str(name), text, count=1, flags=re.I)
                clauses = self._split_clauses(text) or clauses
        parts = []
        i = 0
        while i < len(clauses):
            clause = self._bind_anaphor(clauses[i], parts)
            r = self._handle(clause)
            parts.append(r)
            if isinstance(r, dict) and r.get("status") == "pending_confirm":
                self.deferred = clauses[i + 1:]
                self.compound_open = True
                return self._merge(parts, "pending_confirm",
                                   {"deferred": list(self.deferred)})
            i += 1
        return self._merge(parts)

    def _bind_anaphor(self, clause, parts):
        if not parts or not _ANAPHOR.search(clause):
            return clause
        recs = []
        for p in parts:
            recs.extend(_records_of(p))
        if not recs:
            return clause
        rec = recs[-1]
        name = rec.get("title") or rec.get("item") or rec.get("name")
        if not name:
            return clause
        return re.sub(r"\b(her|him|them|it|that|those|these)\b", str(name),
                      clause, count=1, flags=re.I)

    def _compound_answer(self, text):
        parts = []
        if _DECLINE.match(text):
            r = self._handle("no")
            parts.append(r)
            self.deferred = []
            self.compound_open = False
            return self._merge(parts, "done",
                               {"reply": "Dropped the queued changes."})
        r = self._handle("confirm")
        parts.append(r)
        while self.deferred:
            clause = self._bind_anaphor(self.deferred.pop(0), parts)
            rr = self._handle(clause)
            parts.append(rr)
            if isinstance(rr, dict) and rr.get("status") == "pending_confirm":
                self.compound_open = True
                return self._merge(parts, "pending_confirm",
                                   {"deferred": list(self.deferred)})
        self.compound_open = False
        return self._merge(parts)
