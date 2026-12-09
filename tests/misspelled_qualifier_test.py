"""A qualifier typed with a doubled letter is read, and said out loud.

"how much did i spend on taxii" names a word the ledger does not hold and a word
one letter from one it does. The refusal that answered it was honest and
useless: the person doubled a letter and the figure they wanted was one query
away. Handing the word to the repairer was the previous round's fix, and the
repairer declined it, because a byte-level model trained on canonical sentences
has no reason to know this ledger's items.

So the word is read to a value it is one slip from, with the tolerance the
subject reader already uses for "meetinggs". Reading a word to a value is a
decision, not a guess, so it is taken only when there is nothing to choose
between: exactly one value the records hold is within reach. Two candidates are
a choice this engine has no basis for, and that is refused - with the candidates
named, so a refusal still tells the person what it nearly said.

What makes the reading auditable is that the answer says so. A figure computed
from rows the person did not spell is a figure they have to be able to check, and
a note reading "only records that mention taxi (taxii is a misspelling; read as
taxi)" is the difference between a correction and a silent substitution.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rebartools.tool_ctl as tool_ctl  # noqa: E402

os.environ["REBAR_TOTEM"] = "0"
DATA = tempfile.mkdtemp(prefix="misspelled_qualifier_")
fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:180]))
    if not cond:
        fails += 1


ctl = tool_ctl.ToolCtl(user="probe", data=DATA)
for item, amt in (("taxi", 12.0), ("lunch", 25.0)):
    ctl.do_create("expenses", {"item": item, "amount": amt})

# 1. one value within reach is a reading, and the figure is that value's
r = ctl.handle("how much did i spend on taxii")
gate("a qualifier one slip from one held value is read to it",
     r.get("status") == "done" and r.get("tool") == "expenses"
     and r.get("sum") == 12.0, (r.get("status"), r.get("tool"), r.get("sum")))

# 2. and the answer says it read the word, or the substitution is silent
note = (r.get("note") or "")
gate("the answer says which word it read",
     "taxii" in note and "taxi" in note and "misspelling" in note, note)

# 3. a word that needed no reading says nothing about one
r = ctl.handle("how much did i spend on taxi")
note = (r.get("note") or "")
gate("a correctly spelled qualifier is not called a misspelling",
     r.get("sum") == 12.0 and "misspelling" not in note, note)

# 3b. a swap of two letters is one slip, not two: "lunhc" is "lunch". Two
#     fingers landing out of order is the commonest misspelling there is, and a
#     plain edit distance calls it two edits, which refused the figure the
#     person was one keystroke from asking for.
r = ctl.handle("how much did i spend on lunhc")
gate("a transposition is read as the value it was typed for",
     r.get("status") == "done" and r.get("sum") == 25.0,
     (r.get("status"), r.get("sum"), r.get("note")))

# 4. a word nothing resembles still refuses plainly, and offers the total
r = ctl.handle("how much did i spend on a submarine")
gate("a subject the ledger does not hold still refuses",
     r.get("status") == "abstain" and r.get("reason") == "no_record",
     (r.get("status"), r.get("reason")))
gate("the plain refusal still offers the unqualified figure",
     "total on its own" in (r.get("advice") or ""),
     (r.get("advice") or "")[:80])

# 5. reading one word does not move the total
r = ctl.handle("how much did i spend in total")
gate("the total over the whole ledger is untouched", r.get("sum") == 37.0,
     r.get("sum"))

# 6. the listing path is untouched: a store's name is still not a subject
ctl.do_create("shopping", {"item": "bread"})
r = ctl.handle("what is on my shoping list")
gate("a misspelled store name still lists rather than refusing",
     r.get("status") == "done" and r.get("count") == 1,
     (r.get("status"), r.get("reason"), r.get("count")))

# 7. two values within reach is not a reading, and the refusal names them
ctl.do_create("expenses", {"item": "taxis", "amount": 5.0})
r = ctl.handle("how much did i spend on taxii")
advice = (r.get("advice") or "")
gate("two values within reach are refused rather than guessed between",
     r.get("status") == "abstain" and "sum" not in r,
     (r.get("status"), r.get("sum")))
gate("the ambiguous refusal names the candidates",
     "taxi or taxis" in advice, advice[:110])
gate("the ambiguous refusal is still offered to the repairer",
     r.get("reason") == "no_subject", r.get("reason"))

# 8. a word within reach of nothing the ledger holds keeps the plain reason
gate("no candidate keeps the reason that is not offered for repair",
     ctl.handle("how much did i spend on a submarine").get("reason")
     == "no_record",
     ctl.handle("how much did i spend on a submarine").get("reason"))

print("MISSPELLED-QUALIFIER-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
