"""A destructive sentence must name the record it means, not the nearest one.

"Forget that my milk is two litres" names a fact: the sentence quotes the value.
The session-subject rule that turns "delete that" into a sentence that stands
alone read the demonstrative as a pronoun referring back to the last record, so
the sentence became "forget my milk my milk is two litres" and its extra noun
routed to the shopping list, which confirmed and deleted the list row instead of
the fact. That happened on the owner's own store on 08/12/26 and the row had to
be restored from the journal.

The rule under test is narrow: a demonstrative in front of another determiner
introduces the thing the sentence names, so it is not replaced; a bare
demonstrative ("delete that") still binds to the record the last turn touched,
because that is the sentence the rule was written for. A missed binding asks a
question; a wrong binding deletes something.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rebartools.tool_ctl as tool_ctl  # noqa: E402

os.environ["REBAR_TOTEM"] = "0"
DATA = tempfile.mkdtemp(prefix="forget_target_")
fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:180]))
    if not cond:
        fails += 1


# the order that failed live: the list row exists before the fact, so a title
# match across stores finds the list first
ctl = tool_ctl.ToolCtl(user="probe", data=DATA)
ctl.do_create("shopping", {"item": "milk"})
ctl.do_create("facts", {"title": "milk", "value": "two litres",
                        "source": "user:probe"})

asked = ctl.handle("forget that my milk is two litres")
gate("a forget that quotes a value names the store that holds it",
     asked.get("status") == "pending_confirm" and asked.get("tool") == "facts",
     (asked.get("status"), asked.get("tool")))
gate("and the record it names is the fact, not the list row",
     (asked.get("record") or {}).get("id") == "f1",
     (asked.get("record") or {}).get("id"))

done = ctl.handle("confirm")
gate("confirming removes the fact", done.get("status") == "done",
     done.get("status"))
still = [r.get("id") for r in ctl._read("shopping")]
gone = [r.get("id") for r in ctl._read("facts")]
gate("the shopping row is untouched", still == ["s1"], still)
gate("the fact is gone", gone == [], gone)


def said(text):
    return ctl.handle(text)


# the binding the rule exists for: a bare demonstrative with nothing after it
ctl2 = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="ft2_"))
ctl2.do_create("shopping", {"item": "bread"})
bare = ctl2.handle("delete that")
gate("a bare 'delete that' still binds to the last record",
     bare.get("status") == "pending_confirm"
     and (bare.get("record") or {}).get("id") == "s1",
     (bare.get("status"), (bare.get("record") or {}).get("id")))

ctl3 = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="ft3_"))
ctl3.do_create("meetings", {"who": "ana", "date": "2026-12-09"})
ctl3._last_record = {"label": "ana", "tool": "meetings", "id": "m1"}
gate("a plain pronoun still stands in for the record",
     ctl3._resolve_anaphor("delete it") == "delete ana",
     ctl3._resolve_anaphor("delete it"))
gate("a demonstrative in front of a determiner is left alone",
     ctl3._resolve_anaphor("forget that my milk is two litres")
     == "forget that my milk is two litres",
     ctl3._resolve_anaphor("forget that my milk is two litres"))
gate("a sentence with no destructive verb is never rewritten",
     ctl3._resolve_anaphor("what is that noise") == "what is that noise",
     ctl3._resolve_anaphor("what is that noise"))
gate("an edit whose demonstrative stands alone still binds",
     ctl3._resolve_anaphor("update this to 5") == "update ana to 5",
     ctl3._resolve_anaphor("update this to 5"))

# the sentence that caused the incident, run again with the correction in place
# and nothing destructive left pending
ctl4 = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="ft4_"))
ctl4.do_create("shopping", {"item": "milk"})
ctl4.do_create("facts", {"title": "milk", "value": "two litres",
                         "source": "user:probe"})
second = ctl4.handle("forget that my milk is two litres")
ctl4.handle("confirm")
left = [r.get("id") for r in ctl4._read("shopping")]
gate("the same sentence run twice still leaves the list alone",
     second.get("tool") == "facts" and left == ["s1"],
     (second.get("tool"), left))

# a quoted value describes two parts, and a record holding one of them is not
# that description: with no fact on record the sentence must say so rather than
# offer to delete the list row that shares the noun
ctl5 = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="ft5_"))
ctl5.do_create("shopping", {"item": "milk"})
none = ctl5.handle("forget that my milk is two litres")
gate("a value nothing holds is refused, not confirmed",
     none.get("status") == "abstain" and none.get("reason") == "nonexistent",
     (none.get("status"), none.get("reason")))
gate("and nothing is left pending", ctl5.pending is None, ctl5.pending)
gate("the row that shares the noun is untouched",
     [r.get("id") for r in ctl5._read("shopping")] == ["s1"],
     [r.get("id") for r in ctl5._read("shopping")])
plain = ctl5.handle("forget my milk")
gate("a sentence quoting no value still offers the row",
     plain.get("status") == "pending_confirm"
     and (plain.get("record") or {}).get("id") == "s1",
     (plain.get("status"), (plain.get("record") or {}).get("id")))

ctl6 = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="ft6_"))
ctl6.do_create("expenses", {"item": "lunch", "amount": 12})
ok = ctl6.handle("delete the expense of 12")
gate("a value the record does hold is still deletable",
     ok.get("status") == "pending_confirm"
     and (ok.get("record") or {}).get("amount") == 12,
     (ok.get("status"), (ok.get("record") or {}).get("amount")))

print("FORGET-TARGET-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
