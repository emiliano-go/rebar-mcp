"""A tool declared from the contract answers the three shapes people ask.

The tool below is declared from the published contract and nothing else, and no
adapter mentions it: the point is that a question about a column, a breakdown by
a column, and a count of rows all work for a store that was declared rather than
written. Its record type is named by a noun that is not the tool's own name, so
"how many hives" is a count of rows and not a question about what is on hand,
and "which hive" names the row rather than something the archive is missing.

Each gate here fails on the build before 08/12/26 in a different way, which is
why they are together: the count was refused as a stock question, the breakdown
by a declared column reported no such record, and the superlative never reached
the plan at all.
"""

import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ["REBAR_TOTEM"] = "0"
DATA = tempfile.mkdtemp(prefix="declared_dimension_")

import rebartools.tool_ctl as tool_ctl  # noqa: E402

BEES = {
    "name": "bees",
    "keywords": ["bee", "bees", "hive", "hives", "honey", "apiary"],
    "archive": "bees.json",
    "actions": ["create", "edit", "delete", "query"],
    "id_prefix": "b",
    "fields": {"title": "keyword", "honey": "money", "inspected": "date"},
    "nouns": {"specific": ["hive", "apiary"], "generic": []},
    "capability": {"level": "store", "topics_from": "stored",
                   "evidence": "record",
                   "actions": ["create", "edit", "delete", "query"],
                   "privileges": ["read", "local_write", "destructive"]},
    "version": "1.0",
    "description": "Hives and the honey each one gave.",
}

reg = json.load(open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "rebartools", "tools_registry.json")))
reg["tools"].append(BEES)

ctl = tool_ctl.ToolCtl(user="probe", data=DATA, registry=reg)
json.dump([{"id": "b1", "title": "alpha", "honey": 4.5,
            "inspected": "2026-05-01"},
           {"id": "b2", "title": "bravo", "honey": 2.0,
            "inspected": "2026-05-08"},
           {"id": "b3", "title": "alpha", "honey": 3.0,
            "inspected": "2026-05-15"}],
          open(os.path.join(ctl.data, "bees.json"), "w"))

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:220]))
    if not cond:
        fails += 1


def ask(text):
    return ctl.handle(text)


# 1. a count of rows is not a question about what is on hand
r = ask("how many hives do i have")
gate("a count of the record type is answered, not refused",
     r.get("status") == "done" and r.get("tool") == "bees"
     and r.get("count") == 3,
     (r.get("status"), r.get("reason"), r.get("tool"), r.get("count")))

# 2. the plain total over a declared money field
r = ask("how much honey did i get in total")
gate("a total names the field it added up",
     r.get("status") == "done" and r.get("sum") == 9.5
     and r.get("sumField") == "honey", (r.get("sum"), r.get("sumField")))

# 3. a breakdown by a declared column: the column's word is the question's
#    dimension, so it is not also looked for inside the records
r = ask("how much honey by title")
groups = {g.get("key"): g.get("sum") for g in (r.get("groups") or [])}
gate("a breakdown by a declared column groups instead of filtering",
     r.get("status") == "done" and r.get("aggregate") == "group"
     and groups == {"alpha": 7.5, "bravo": 2.0},
     (r.get("status"), r.get("reason"), groups))

# 4 and 5. a superlative over the money field, where the record type noun names
#    which row is the answer
r = ask("which hive gave the most honey")
extreme = (r.get("extreme") or {}).get("value")
gate("a superlative over a column is the largest row",
     r.get("status") == "done" and r.get("aggregate") == "max"
     and extreme == 4.5, (r.get("status"), r.get("reason"), extreme))

r = ask("which hive gave the least honey")
extreme = (r.get("extreme") or {}).get("value")
gate("and the smallest",
     r.get("status") == "done" and r.get("aggregate") == "min"
     and extreme == 2.0, (r.get("status"), r.get("reason"), extreme))

# 6. the promise that made the refusal honest still holds: a column the tool does
#    not declare is refused by name rather than answered under a wrong heading
r = ask("how much honey by hive")
gate("grouping by a column that is not declared is still refused",
     r.get("status") == "abstain" and r.get("reason") == "no_field",
     (r.get("status"), r.get("reason")))

# 7. exempting the dimension word did not disarm the guard: a subject nothing
#    holds is still refused instead of being answered with the total of all rows
r = ask("how much honey on the moon")
gate("a subject no row holds is still refused",
     r.get("status") == "abstain"
     and r.get("reason") in ("no_record", "nonexistent"),
     (r.get("status"), r.get("reason")))

# 8. a plain listing of the declared store still works, so the family is not
#    passing by refusing everything
r = ask("what hives do i have")
rows = r.get("records") or []
gate("the declared store still lists its own rows",
     r.get("status") == "done" and len(rows) == 3,
     (r.get("status"), r.get("reason"), len(rows)))

# 9-12. the generic word for a tool's rows names a kind of row, not one row. A
#    row filed under that word must not become the answer to a question that
#    asks for the extreme over the column, which is what the live archive did
#    with a row whose item was literally "expense".
DATA2 = tempfile.mkdtemp(prefix="declared_generic_")
reg2 = json.load(open(os.path.join(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))), "rebartools", "tools_registry.json")))
ctl2 = tool_ctl.ToolCtl(user="probe", data=DATA2, registry=reg2)
json.dump([{"id": "l1", "item": "lunch", "amount": 25.0,
            "date": "2026-05-01"},
           {"id": "l2", "item": "coffee", "amount": 12.0,
            "date": "2026-05-02"},
           {"id": "l3", "item": "expense", "amount": 3.0,
            "date": "2026-05-03"}],
          open(os.path.join(ctl2.data, "expenses.json"), "w"))

for text in ("which expense was the most expensive",
             "which expense cost the most",
             "what was my most expensive expense"):
    r = ctl2.handle(text)
    ext = r.get("extreme") or {}
    gate("the generic word names rows, not one row: %s" % text,
         r.get("status") == "done" and r.get("tool") == "expenses"
         and ext.get("value") == 25.0 and r.get("count") == 3,
         (r.get("status"), r.get("reason"), r.get("tool"), ext.get("value"),
          r.get("count")))

r = ctl2.handle("what expenses do i have")
gate("the row filed under the generic word is still listed",
     r.get("status") == "done" and len(r.get("records") or []) == 3,
     (r.get("status"), r.get("reason"), len(r.get("records") or [])))

print("DECLARED-DIMENSION-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
