"""The workflow layer: one gate per general mechanism.

The record suites gate one tool behaviour each. This one runs the shapes that
only exist above a single record action - a half-said request that has to be
asked about, a compound whose destructive clause must wait while the rest is
queued, an anaphor resolved from the clause before it, a question that spans
tools, a bulk request stated in words, a payload that is not the title, and an
external action that must not become a lookalike record write.

Run: python3 tests/test_workflow_mechanisms.py
Exit 0 = every gate passed.
"""
import os
import sys
import tempfile

os.environ.setdefault("REBAR_BASE_DATE", "2026-12-18")
os.environ["REBAR_TOTEM"] = "0"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from rebar_mcp_server import testing  # noqa: E402
from rebar_mcp_server.workflow import (MECHANISMS, WorkflowEngine,  # noqa: E402
                                       WorkflowFlags)

FAILS = 0


def gate(name, ok, detail=""):
    global FAILS
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, str(detail)[:240]))
    if not ok:
        FAILS += 1


def session():
    ctl = testing.engine_ctl(user="wf", data=tempfile.mkdtemp(prefix="wf_test_"))
    wf = WorkflowEngine(ctl, flags=WorkflowFlags(MECHANISMS))
    return ctl, wf


def rows(ctl, tool):
    return ctl._read(tool)


def one(items, **want):
    for rec in items:
        if all(str(rec.get(k)).lower() == str(v).lower()
               for k, v in want.items()):
            return rec
    return {}


# ------------------------------------------------------- clarification
ctl, wf = session()
r = wf.turn("add a meeting with Ana")
gate("an incomplete create asks instead of acting",
     r.get("status") == "clarify" and "date" in (r.get("question") or "").lower()
     and not rows(ctl, "meetings"), r)
r = wf.turn("tomorrow at 15:00")
meet = one(rows(ctl, "meetings"), who="ana")
gate("the answer fills the half-said request",
     r.get("status") == "done" and meet.get("date") == "2026-12-19"
     and meet.get("time") == "15:00", (r, rows(ctl, "meetings")))

ctl, wf = session()
wf.turn("add an expense for lunch")
r = wf.turn("12 dollars")
gate("a second tool clarifies the same way",
     r.get("status") == "done"
     and bool(one(rows(ctl, "expenses"), item="lunch", amount="12.0")), r)

ctl, wf = session()
wf.turn("add a meeting with Ana")
r = wf.turn("what is on my shopping list")
gate("an unrelated question drops the pending clarification",
     r.get("tool") == "shopping" and wf.clarify is None, r)
wf.turn("tomorrow at 15:00")
gate("the dropped clarification is not filled later",
     not rows(ctl, "meetings"), rows(ctl, "meetings"))

# ------------------------------------------------------------- compounds
ctl, wf = session()
wf.turn("add eggs to my shopping list")
r = wf.turn("add milk to my shopping list and delete the eggs")
gate("a mixed compound runs the safe clause",
     bool(one(rows(ctl, "shopping"), item="milk")), rows(ctl, "shopping"))
gate("the destructive clause waits", r.get("status") == "pending_confirm", r)
r = wf.turn("confirm")
gate("the confirm applies the queued delete",
     r.get("status") == "done"
     and not one(rows(ctl, "shopping"), item="eggs"), (r, rows(ctl, "shopping")))

ctl, wf = session()
wf.turn("add milk to my shopping list")
wf.turn("delete the milk and add eggs")
wf.turn("confirm")
gate("clauses behind a confirmation still run after it",
     bool(one(rows(ctl, "shopping"), item="eggs"))
     and not one(rows(ctl, "shopping"), item="milk"), rows(ctl, "shopping"))

ctl, wf = session()
wf.turn("add a contact for Ana")
r = wf.turn("schedule a meeting with her tomorrow at 15:00 and add a note: intro")
gate("an anaphor resolves to the clause before it",
     bool(one(rows(ctl, "meetings"), who="ana")), (r, rows(ctl, "meetings")))

# ------------------------------------------------------------ cross-tool
ctl, wf = session()
wf.turn("add an invoice for Acme 500 due 2027-01-15")
wf.turn("add a contract with Acme 300 due 2027-02-01")
r = wf.turn("how much do i owe Acme")
gate("a cross-tool total adds every money field",
     r.get("total") == 800, r)
r = wf.turn("show me everything about Acme")
gate("a dossier groups the archives that mention the entity",
     len(r.get("groups") or {}) >= 2
     and "invoices" in (r.get("groups") or {}), r)

ctl, wf = session()
wf.turn("add a contact for Ana in Montevideo")
wf.turn("add a contact for Pablo in Bogota")
wf.turn("schedule a meeting with Ana on 2026-12-22 at 10:00")
wf.turn("schedule a meeting with Pablo on 2026-01-05 at 10:00")
r = wf.turn("which contacts have meetings next week")
blob = str(r).lower()
gate("a relation join keeps the matching contact",
     r.get("status") == "done" and "ana" in blob, r)
gate("and drops the one outside the window", "pablo" not in blob, r)

# -------------------------------------------------------------- bulk by NL
ctl, wf = session()
wf.turn("add an invoice for Acme 100 due 2026-11-01")
wf.turn("add an invoice for Beta 200 due 2026-11-15")
wf.turn("add an invoice for Gamma 300 due 2027-01-15")
r = wf.turn("mark all invoices due before December as paid")
gate("a bulk request previews before writing",
     r.get("status") == "pending_confirm" and r.get("count") == 2, r)
r = wf.turn("confirm")
gate("the confirm applies exactly the previewed rows",
     r.get("status") == "done" and len(r.get("updated") or []) == 2, r)
gate("the out-of-range invoice is untouched",
     not one(rows(ctl, "invoices"), title="gamma").get("done"), rows(ctl, "invoices"))

# ---------------------------------------------------------------- payloads
ctl, wf = session()
r = wf.turn("note: call the bank about the mortgage")
note = rows(ctl, "notes")[0] if rows(ctl, "notes") else {}
gate("a colon payload becomes the note body",
     r.get("status") == "done" and note.get("body") == "call the bank about the mortgage",
     (r, note))

ctl, wf = session()
wf.turn("add a note titled standup with body: discussed roadmap")
note = rows(ctl, "notes")[0] if rows(ctl, "notes") else {}
gate("a titled note keeps title and body apart",
     note.get("title") == "standup" and note.get("body") == "discussed roadmap",
     note)

# ---------------------------------------------------------- action memory
ctl, wf = session()
wf.turn("add a contact for Ana in Montevideo")
r = wf.turn("what did i just add")
gate("the last action is answerable",
     r.get("status") == "done" and "ana" in str(r).lower(), r)

# ----------------------------------------------------------- intent guard
ctl, wf = session()
r = wf.turn("book a flight to Rome")
gate("an external booking is refused, not stored as a book",
     r.get("status") == "abstain" and not rows(ctl, "books"), (r, rows(ctl, "books")))
r = wf.turn("log my weight 82kg today")
gate("a health measurement is not filed as spending",
     r.get("status") == "abstain" and not rows(ctl, "expenses"), (r, rows(ctl, "expenses")))
r = wf.turn("send an email to Ana about the invoice")
gate("an email is recorded as a message, never an invoice",
     r.get("tool") == "messages" and not rows(ctl, "invoices"),
     (r, rows(ctl, "invoices")))

# ---------------------------------------------------------------- controls
ctl, wf = session()
r = wf.turn("add milk and bread to my shopping list")
gate("an ordinary multi-item create is left to the engine",
     r.get("status") == "done" and len(rows(ctl, "shopping")) == 2, r)
r = wf.turn("i spent 10 on coffee and 20 on lunch")
gate("an ordinary multi-create is left to the engine",
     r.get("status") == "done" and len(rows(ctl, "expenses")) == 2, r)


# ------------------------------------------------------------------- flags
def env_flags(values):
    old = {k: v for k, v in os.environ.items()
           if k == "REBAR_WORKFLOW" or k.startswith("REBAR_WORKFLOW_")}
    for k in old:
        os.environ.pop(k, None)
    os.environ.update(values)
    try:
        return WorkflowFlags.from_env()
    finally:
        for k in [k for k in os.environ
                  if k == "REBAR_WORKFLOW" or k.startswith("REBAR_WORKFLOW_")]:
            os.environ.pop(k, None)
        os.environ.update(old)


f = env_flags({})
gate("no flag enables nothing", not f.any(), f)
f = env_flags({"REBAR_WORKFLOW": "1"})
gate("the master flag enables every mechanism",
     set(f.enabled()) == set(MECHANISMS), f)
f = env_flags({"REBAR_WORKFLOW": "1", "REBAR_WORKFLOW_COMPOUND": "0"})
gate("a per-mechanism flag overrides the master off",
     not f.on("compound") and f.on("clarify"), f)
f = env_flags({"REBAR_WORKFLOW_CLARIFY": "1"})
gate("a per-mechanism flag works without the master",
     f.enabled() == ("clarify",), f)
def _raises(fn):
    try:
        fn()
    except ValueError:
        return True
    return False


gate("an unknown mechanism is refused",
     _raises(lambda: WorkflowFlags.coerce("clarify,nope")))


def engines(flags):
    """Two fresh identical workspaces: the engine and the flagged layer."""
    a = testing.engine_ctl(user="wf", data=tempfile.mkdtemp(prefix="wf_par_"))
    b = testing.engine_ctl(user="wf", data=tempfile.mkdtemp(prefix="wf_par_"))
    return a, b, WorkflowEngine(b, flags=WorkflowFlags(flags))


CLEAN = ("valid_from", "stated_since", "was", "ask", "provenance")


def canon(value):
    if isinstance(value, dict):
        return {k: canon(v) for k, v in value.items() if k not in CLEAN}
    if isinstance(value, list):
        return [canon(v) for v in value]
    return value


def same_turn(text, flags=()):
    a, b, wf = engines(flags)
    ra, rb = a.handle(text), wf.turn(text)
    sa = {t: canon(a._read(t)) for t in sorted(a.tools) if a._read(t)}
    sb = {t: canon(b._read(t)) for t in sorted(b.tools) if b._read(t)}
    return canon(ra) == canon(rb) and sa == sb, (ra, rb)


ok, detail = same_turn("add milk to my shopping list")
gate("all flags off is exactly the engine", ok, detail)
ok, detail = same_turn("add milk to my shopping list", ["payload"])
gate("a mechanism left off does not fire", ok, detail)
ok, detail = same_turn("add milk to my shopping list", ["clarify"])
gate("clarification alone leaves an ordinary create alone", ok, detail)

# ------------------------------------------- clarification bounds/hijack
ctl, wf = session()
wf.turn("add a meeting with Ana")
r = wf.turn("yes")
gate("a confirmation word drops the pending clarification",
     wf.clarify is None, r)
wf.turn("tomorrow at 15:00")
gate("and the dropped clarification is not filled later",
     not rows(ctl, "meetings"), rows(ctl, "meetings"))

ctl, wf = session()
wf.turn("add a meeting with Ana")
for _ in range(WorkflowEngine.CLARIFY_TTL):
    wf.turn("hmm")
gate("a half-said request expires instead of living forever",
     wf.clarify is None)

# ------------------------------------------------------------- calendar
ctl, wf = session()
r = wf.turn("add this to my google calendar")
gate("an external calendar action is refused",
     r.get("status") == "abstain"
     and "calendar" in (r.get("detail") or "").lower(), r)
r = wf.turn("add a calendar event for the dentist on Friday at 10:00")
gate("a plain calendar event is still a local meeting",
     r.get("tool") == "meetings" and bool(rows(ctl, "meetings")), r)

# ------------------------------------------------------- relation graph
ctl, wf = session()
wf.turn("add a contact for Ana in Montevideo")
wf.turn("add an invoice for Acme 500 due 2027-01-15")
wf.turn("add a contract with Acme 300 due 2027-02-01")
r = wf.turn("how much do i owe Acme")
gate("the graph total reads the linked archives",
     r.get("total") == 800, r)
r = wf.turn("show me everything about Acme")
gate("the graph dossier groups by identity",
     set((r.get("groups") or {})) >= {"invoices", "contracts"}, r)
ctl, wf = session()
wf.turn("add a contact for Ana in Montevideo")
wf.turn("schedule a meeting with Ana on 2026-12-22 at 10:00")
r = wf.turn("which contacts have meetings next week")
gate("the graph join follows the stored relation",
     r.get("status") == "done" and "ana" in str(r).lower(), r)


print("test_workflow_mechanisms: %d gate(s) failed" % FAILS)
sys.exit(1 if FAILS else 0)
