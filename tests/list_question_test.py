"""Asking for the list you keep is not asking about a subject nobody has.

"what is on my shopping list" was refused as "nothing here is about shopping",
which is the one question that store exists to answer. The word that made it
fail was the store's own name: the question narrowed to a thing called shopping
that no record mentioned, so the guard that stops a grand total being spoken for
an unknown subject refused the list itself.

The narrow fix is that a store's own name is not a subject it should hold a row
about, and a listing may be qualified by the store's own vocabulary ("from the
shop") because a list has no derived number that could be quietly wrong. A
figure keeps the strict rule: "how much did i spend on a submarine" must still
refuse, and so must a keyword the ledger declares but holds no record for,
because the total of everything is not the total for that thing.

These gates hold both halves, since a fix that made every listing answer would
pass the first half alone. They also hold what the answer looks like: a list
line leads with the thing, and the day the store recorded it appears as a day
rather than as a timestamp with microseconds.
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.abspath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "..", "rebar", "tool_system")))

os.environ["REBAR_TOTEM"] = "0"
DATA = tempfile.mkdtemp(prefix="list_q_")

import rebartools.tool_ctl as tool_ctl  # noqa: E402
import rebar_api  # noqa: E402

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:220]))
    if not cond:
        fails += 1


ctl = tool_ctl.ToolCtl(user="probe", data=DATA)
ctl.do_create("shopping", {"item": "milk"})
ctl.do_create("shopping", {"item": "juice"})
ctl.do_create("expenses", {"item": "coffee", "amount": 4.5})
ctl.do_create("expenses", {"item": "lunch", "amount": 25})

# 1. the everyday ways of asking for a list, all of them about the same list
for phrase in ("what is on my shopping list",
               "what do i need to buy",
               "what should i buy",
               "what do i need from the shop",
               "what is on the list",
               "show me my shopping list"):
    r = ctl.handle(phrase)
    gate("answers: %s" % phrase,
         r.get("status") == "done" and r.get("tool") == "shopping"
         and r.get("count") == 2,
         (r.get("status"), r.get("reason"), r.get("tool"), r.get("count")))

# 2. the name of a store is not a subject the store lacks, and the check says
# so for the label and the archive as well as the name, because a registry may
# spell any of them and the rule must not be a special case for one tool
shop = ctl.tools["shopping"]
gate("the store name is not a subject",
     tool_ctl.names_the_store("shopping", "shopping", shop))
gate("the archive stem is not a subject",
     tool_ctl.names_the_store("shopping", "shopping",
                              {"archive": "shopping.json"}))
gate("a thing inside the store is still a subject",
     not tool_ctl.names_the_store("coffee", "shopping", shop))
gate("an unknown word is still a subject",
     not tool_ctl.names_the_store("submarine", "shopping", shop))

# 3. the strict half: a figure about something the ledger holds no record of is
# not the total of everything, and this is what the guard was built for
sub = ctl.handle("how much did i spend on a submarine")
gate("a figure about an unknown thing still refuses",
     sub.get("status") == "abstain" and sub.get("reason") == "no_record",
     (sub.get("status"), sub.get("reason")))
# "hotel" is a declared expenses noun with no record behind it: declared
# vocabulary is not evidence, so the figure still has nothing to be about. It
# refuses as a filtered query that found nothing rather than as an unknown
# subject, which is the more precise of the two answers
hotel = ctl.handle("how much did i spend on a hotel")
gate("a declared noun with no record behind it refuses instead of totalling",
     hotel.get("status") == "abstain"
     and hotel.get("reason") in ("no_record", "nonexistent"),
     (hotel.get("status"), hotel.get("reason")))
listed = ctl.handle("what is on my submarine list")
gate("a listing about an unknown thing still refuses",
     listed.get("status") == "abstain", (listed.get("status"),
                                         listed.get("reason")))

# 4. and the whole point: the figures that were already right are still right
coffee = ctl.handle("how much did i spend on coffee")
gate("a figure with a record behind it still answers",
     coffee.get("status") == "done" and coffee.get("sum") == 4.5,
     (coffee.get("status"), coffee.get("sum")))
total = ctl.handle("how much did i spend in total")
gate("the total is still the total",
     total.get("status") == "done" and total.get("sum") == 29.5,
     (total.get("status"), total.get("sum")))

# 5. the singular wording is the same question, and the answer reads like a list
grocery = ctl.handle("what is on my grocery list")
rows = grocery.get("records") or []
gate("the singular wording answers the same list",
     grocery.get("status") == "done" and len(rows) == 2,
     (grocery.get("status"), len(rows)))
listed = [line for line in
          rebar_api.render(ctl.handle("what is on my shopping list")).splitlines()
          if line.startswith("- ")]
first = listed[0] if listed else ""
gate("a list line leads with what the thing is",
     "item:" in first and first.index("item:") < first.index("since:")
     if "since:" in first else False, first)
gate("a recorded day is shown as a day, not a timestamp",
     "since:" in first and "T" not in first.split("since:")[1], first)

print("LIST-QUESTION-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
