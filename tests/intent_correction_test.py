"""A correction of intent is a lesson, and it is not a correction of data.

The claim is not that the words are recognised. It is that a question the owner
has already corrected goes where they pointed it, says so, and stays fixed the
next time it is asked - while a correction of data stays what it was, an edit
with a confirm gate, and a sentence that carries a request is still that
request. A correction that is recorded and then ignored would be worse than
none, because the owner would believe the system had learned something.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["REBAR_TOTEM"] = "0"

import rebartools.tool_ctl as tool_ctl  # noqa: E402

DATA = tempfile.mkdtemp(prefix="intent_correction_")
fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:220]))
    if not cond:
        fails += 1


# a fresh install: one word that two tools each have a claim on, asked about as
# a price. What the owner has in the cupboard is a different question and is
# refused by name, so a lesson must not be built on it
ctl = tool_ctl.ToolCtl(user="probe", data=DATA)
ctl.handle("Remember that my coffee is dark")
asked = "how much did i buy milk for"
before = ctl.handle(asked)
gate("the question misroutes before any correction",
     before.get("tool") == "shopping", before.get("tool"))

# the correction itself
cor = ctl.handle("no, that's the expenses tool")
row = (ctl._corrections_get() or [{}])[0]
gate("a correction of intent is answered, not swallowed",
     cor.get("status") in ("done", "abstain"), cor.get("status"))
gate("it is kept as its own record apart from any data edit",
     row.get("kind") == "intent" and row.get("phrase") == asked
     and row.get("source") == "owner", row.get("kind"))
gate("the record says what it corrected",
     row.get("tool") == "expenses" and row.get("was") == "shopping",
     (row.get("was"), row.get("tool")))
gate("the correction re-answers the question from the tool it named",
     cor.get("tool") == "expenses", cor.get("tool"))
gate("it changes no stored record: a correction of intent writes no row",
     ctl._read("expenses") == [] and len(ctl._read("facts")) == 1,
     (ctl._read("expenses"), len(ctl._read("facts"))))

# a correction changes which tool answers a question; it cannot give a tool a
# capability it does not have. The owner may believe the ledger tracks what is
# in the cupboard, and if that were recorded the system would answer "what do i
# have" with "what did i spend" on every rewording of it
stock_before = len(ctl._corrections_get() or [])
ctl.handle("how much milk do i have")
refused = ctl.handle("no, that's the expenses tool")
gate("a correction of an on-hand question is refused by name",
     refused.get("status") == "abstain" and refused.get("reason") == "no_stock"
     and "on hand" in (refused.get("advice") or ""),
     (refused.get("status"), refused.get("reason")))
gate("and nothing is learned from it",
     len(ctl._corrections_get() or []) == stock_before,
     len(ctl._corrections_get() or []))
gate("a subject no row holds is refused, not totalled, when the tool is forced",
     cor.get("status") == "abstain" and cor.get("reason") == "no_record"
     and cor.get("sum") is None and "milk" in (cor.get("advice") or ""),
     (cor.get("status"), cor.get("reason"), cor.get("sum")))

# the same question, asked again: the lesson holds
again = ctl.handle(asked)
gate("the same question is answered by the corrected tool next time",
     again.get("tool") == "expenses", again.get("tool"))
gate("and it says so, so the owner can see the lesson working",
     (again.get("corrected_tool") or {}).get("to") == "expenses"
     and "as you corrected" in (again.get("note") or ""),
     again.get("note"))

# a different question is untouched by it
other = ctl.handle("what is my coffee")
gate("another question is not dragged along by the correction",
     other.get("tool") == "facts" and not other.get("corrected_tool"),
     (other.get("tool"), other.get("corrected_tool")))

# sentences that only look like corrections
ctl.handle("what is my coffee")
only = len(ctl._corrections_get())
bare = ctl.handle("no, that's the milk")
gate("naming something that is not a tool corrects nothing",
     len(ctl._corrections_get()) == only and not bare.get("correction"),
     (len(ctl._corrections_get()), bare.get("reason")))
req = ctl.handle("no, add milk to the shopping list")
gate("a sentence that carries a request is that request",
     req.get("action") == "create" and len(ctl._corrections_get()) == only,
     (req.get("action"), len(ctl._corrections_get())))

# correcting the same question twice replaces rather than piles up
ctl.handle(asked)
ctl.handle("i meant shopping")
gate("re-correcting replaces the earlier correction rather than piling up",
     len(ctl._corrections_get()) == only,
     len(ctl._corrections_get()))
last = [e for e in ctl._corrections_get() if e.get("phrase") == asked][0]
gate("the later instruction is the one that stands",
     last.get("tool") == "shopping" and last.get("was") == "expenses",
     (last.get("was"), last.get("tool")))

# a correction with nothing to correct
fresh = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="ic2_"))
orphan = fresh.handle("that should have been the meds tool")
gate("a correction with no question to correct says so and keeps nothing",
     orphan.get("reason") == "no_tool"
     and fresh._corrections_get() == [], orphan.get("reason"))

# every recognised form reaches the same place
forms = {
    "no, that's the expenses tool": "expenses",
    "that should have been the expenses tool": "expenses",
    "use expenses for that": "expenses",
}
seen = {}
for sentence, want in forms.items():
    c2 = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="ic3_"))
    c2.handle("how much did i buy milk for")
    r2 = c2.handle(sentence)
    seen[sentence] = (r2.get("correction") or {}).get("tool") or r2.get("tool")
gate("each phrasing a person uses reaches the same tool",
     all(v == "expenses" for v in seen.values()), seen)

print("corrections kept: %s" % json.dumps(
    [{k: e.get(k) for k in ("phrase", "tool", "was", "kind")}
     for e in ctl._corrections_get()]))
print("INTENT-CORRECTION-%s" % ("OK" if fails == 0 else "FAILED: %d" % fails))
sys.exit(1 if fails else 0)
