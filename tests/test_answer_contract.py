"""The manifest publishes the questions each tool answers, and the tool answers them.

Finding 1 asked for a capability contract complete enough that a caller
generates from it instead of keeping an adapter per tool. Privileges, fields and
versions were declared; the shapes a tool can actually answer were not, so the
only way to learn them was to ask and be refused.

This gate holds the published contract to behaviour. A tool whose declarations
include a money field answers a total over its rows; a tool with no money field
is published without a total and answers only the shapes it does publish. The
rules the engine uses (first declared money field, declared date, declared
breakdown field, declared privileges) are the rules the manifest now reads, so
the two cannot drift.
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import rebartools.rebar_access as rebar_access  # noqa: E402
import rebartools.tool_ctl as tool_ctl  # noqa: E402

DATA = tempfile.mkdtemp(prefix="answer_contract_")
os.environ["REBAR_TOTEM"] = "0"

fails = 0


def gate(name, ok, note=""):
    global fails
    print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                       ("  <- " + str(note)[:220]) if note else ""))
    if not ok:
        fails += 1


with open(os.path.join(ROOT, "rebartools", "tools_registry.json")) as fh:
    shipped = json.load(fh)["tools"]
by_name = {t["name"]: t for t in shipped}

manifest = {m["tool"]: m for m in rebar_access.manifest(by_name)}
gate("every shipped tool publishes an answer contract",
     len(manifest) == len(by_name)
     and all(isinstance(m.get("answers"), dict) for m in manifest.values()),
     "%d of %d" % (len(manifest), len(by_name)))

wrong_sum, wrong_when, overreach = [], [], []
for name, spec in by_name.items():
    answers = rebar_access.answer_contract(spec)
    fields = spec.get("fields") or {}
    money = [f for f, ty in fields.items() if str(ty) == "money"]
    dates = [f for f, ty in fields.items() if str(ty) == "date"]
    if answers["sum"] != (money[0] if money else None):
        wrong_sum.append(name)
    if answers["extreme"] != (money[0] if money else None):
        wrong_sum.append(name)
    if answers["when"] != (dates[0] if dates else None):
        wrong_when.append(name)
    if not set(answers["breakdown"]) <= set(fields):
        overreach.append(name)
gate("a total is offered exactly where a money field is declared",
     not wrong_sum, ",".join(sorted(set(wrong_sum))))
gate("a time question is offered exactly where a date field is declared",
     not wrong_when, ",".join(sorted(set(wrong_when))))
gate("a breakdown never names a field the tool does not declare",
     not overreach, ",".join(sorted(set(overreach))))

claimed = [name for name, spec in by_name.items()
           if rebar_access.answer_contract(spec)["write"]
           and "local_write" not in rebar_access.declared_privileges(spec)]
gate("writing is only offered where writing is declared", not claimed,
     ",".join(claimed))

# ---------- behaviour: the declared shape is the answered shape ----------
ctl = tool_ctl.ToolCtl(user="probe", data=DATA)
contract = {row["tool"]: row["answers"] for row in ctl.capabilities()}
gate("the running organ publishes the same contract it enforces",
     contract.get("expenses", {}).get("sum") == "amount"
     and contract.get("issues", {}).get("sum") is None
     and contract.get("meetings", {}).get("when") == "date",
     (contract.get("expenses"), contract.get("books")))

rows = [{"item": "coffee", "amount": 12, "date": "2026-12-01"},
        {"item": "milk", "amount": 30, "date": "2026-12-02"},
        {"item": "milk", "amount": 5, "date": "2026-12-03"}]
def seed(tool, records):
    with open(ctl._path(tool), "w") as fh:
        json.dump(records, fh)


seed("expenses", rows)
seed("issues", [{"title": "leak"}, {"title": "noise"}])

paid = ctl.handle("how much did i spend in total")
gate("a tool that declares a money field answers a total",
     paid.get("status") == "done", paid.get("message"))
gate("the total is the sum of the rows it names",
     paid.get("sum") == 47.0 and paid.get("count") == 3,
     (paid.get("sum"), paid.get("count")))

listed = ctl.handle("how many issues do i have")
gate("a tool with no money field publishes no total",
     manifest["issues"]["answers"]["sum"] is None)
gate("it answers the shapes it does publish, and no others",
     listed.get("status") == "done" and listed.get("count") == 2
     and listed.get("sum") is None,
     (listed.get("status"), listed.get("count"), listed.get("sum")))

broken = ctl.handle("how much did i spend by item")
keys = sorted(g.get("key") for g in (broken.get("groups") or []))
gate("a breakdown works on a declared field",
     broken.get("status") == "done" and keys == ["coffee", "milk"], keys)
gate("the breakdown accounts for every row",
     sum(int(g.get("count") or 0) for g in (broken.get("groups") or [])) == 3,
     broken.get("groups"))

named = ctl.handle("what is my most expensive expense")
gate("an extreme is offered where a total is offered",
     named.get("status") == "done"
     and (named.get("extreme") or {}).get("value") == 30.0,
     (named.get("status"), named.get("extreme")))

print("\n%d gate(s) failed" % fails)
print("ANSWER-CONTRACT-DONE" if not fails else "ANSWER-CONTRACT-FAILED")
sys.exit(1 if fails else 0)
