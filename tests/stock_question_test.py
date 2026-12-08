"""What the owner has is not what they need to buy and not what they spent.

Three questions sound alike and are different: a shopping list holds what to
buy, a ledger holds what was spent, and stock holds what is in the cupboard.
Nothing here holds stock, so the answer to an on-hand question must name that
gap rather than serve the nearest number from a list or a ledger. A correction
cannot talk the system out of it either: a correction changes which tool answers
a question, it does not give a tool a capability it does not have, and the live
service once answered a corrected "how much milk do i have" with the total of
every expense, which is a different question answered confidently.
"""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rebartools.tool_ctl as tool_ctl  # noqa: E402

os.environ["REBAR_TOTEM"] = "0"
DATA = tempfile.mkdtemp(prefix="stock_question_")
fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:180]))
    if not cond:
        fails += 1


def on_hand(r):
    return (r.get("status") == "abstain" and r.get("reason") == "no_stock"
            and r.get("sum") is None and r.get("count") is None
            and "on hand" in (r.get("advice") or ""))


ctl = tool_ctl.ToolCtl(user="probe", data=DATA)
for item, amt in (("milk", 6.5), ("eggs", 3.25)):
    ctl.do_create("expenses", {"item": item, "amount": amt})

for q in ("how much milk do i have",
          "how much milk is left",
          "what do i have",
          "do i have any milk left"):
    gate("on-hand question refuses and names the gap: %s" % q,
         on_hand(ctl.handle(q)), ctl.handle(q).get("reason"))

# a price question and a spend question are not stock questions, and must keep
# their answers: the refusal is for the third question, not for the word milk
r = ctl.handle("how much did i spend on milk")
gate("a spend question still answers from the ledger",
     r.get("status") == "done" and r.get("tool") == "expenses"
     and r.get("sum") == 6.5, (r.get("tool"), r.get("sum")))
r = ctl.handle("how much did i spend in total")
gate("the total is untouched", r.get("sum") == 9.75, r.get("sum"))
r = ctl.handle("what do i need to buy")
gate("what to buy is not an on-hand question", r.get("reason") != "no_stock",
     (r.get("tool"), r.get("reason")))
r = ctl.handle("add milk to the shopping list")
gate("a request to buy is not an on-hand question",
     r.get("reason") != "no_stock", (r.get("tool"), r.get("status")))
r = ctl.handle("how much did i buy milk for")
gate("a price question is not an on-hand question",
     r.get("reason") != "no_stock", (r.get("tool"), r.get("reason")))

# the correction: a person may believe the ledger holds it. It does not, and
# recording the lesson would answer "what do i have" with "what did i spend"
ctl.handle("how much milk do i have")
cor = ctl.handle("no, that's the expenses tool")
gate("a correction cannot give a tool stock it does not have",
     cor.get("status") == "abstain" and cor.get("reason") == "no_stock"
     and "on hand" in (cor.get("advice") or ""),
     (cor.get("status"), cor.get("reason")))
records = []
for root, _dirs, files in os.walk(DATA):
    if "intent_corrections.json" not in files:
        continue
    try:
        with open(os.path.join(root, "intent_corrections.json")) as fh:
            records = json.load(fh)
    except (OSError, ValueError):
        records = []
gate("nothing was learned from it", not records, records)

print("STOCK-QUESTION-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
