"""A tool you name is the tool that answers, and its own name always reaches it.

Two failures made a correct registry look broken. "how many books do i have"
reached no tool at all, because books lists novel, library and loan among its
keywords and never its own name. "how much did i spend in total in my ledger"
answered from expenses, because a topic word matched and the name did not.

The rule under test is one sentence: a tool's name is the strongest evidence a
sentence carries about where its answer lives, and it outranks a topic word. A
tool that cannot answer the shape is then allowed to say so, which is the honest
refusal; the dishonest answer is a different tool inventing a total.
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import rebartools.tool_ctl as tool_ctl  # noqa: E402

DATA = tempfile.mkdtemp(prefix="routing_names_")
os.environ["REBAR_TOTEM"] = "0"

with open(os.path.join(ROOT, "rebartools", "tools_registry.json")) as fh:
    raw = json.load(fh)
rows = raw["tools"] if isinstance(raw, dict) and "tools" in raw else raw
names = [t["name"] for t in rows]

ctl = tool_ctl.ToolCtl(user="probe", data=DATA)

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:200]))
    if not cond:
        fails += 1


def seed(tool, records):
    with open(ctl._path(tool), "w") as fh:
        json.dump(records, fh)


# ---------- the name reaches its own tool ----------
missed = []
for name in names:
    got = ctl.route(name)
    if got != name:
        missed.append((name, got))
gate("every tool is reached by its own name", not missed, missed)

missed = []
for name in names:
    form = name[:-1] if name.endswith("s") else name + "s"
    got = ctl.route("my %s" % form)
    if got != name:
        missed.append((name, form, got))
gate("every tool is reached by its plural", not missed, missed)

# ---------- a name outranks a topic word ----------
gate("a named tool outranks the money topic",
     ctl.route("how much did i spend on meetings") == "meetings",
     ctl.route("how much did i spend on meetings"))
gate("recording an amount goes where amounts live, whatever was bought",
     ctl.route("i spent 40 on books this week") == "expenses",
     ctl.route("i spent 40 on books this week"))
gate("naming the money tool still reaches it",
     ctl.route("how much did i spend in total") == "expenses",
     ctl.route("how much did i spend in total"))

# ---------- word boundaries: a name is a word, not a string ----------
gate("a name inside a longer word does not pull the tool",
     ctl.route("my notebooks are full") != "books",
     ctl.route("my notebooks are full"))
gate("naming two tools never reaches a third",
     ctl.route("books and issues") in ("books", "issues"),
     ctl.route("books and issues"))

# ---------- end to end: the shape each tool can answer ----------
seed("books", [{"title": "dune", "due": "2026-12-01"},
               {"title": "emma", "due": "2026-12-02"}])
got = ctl.handle("how many books do i have")
gate("a tool with no money field answers the count it declares",
     got.get("status") == "done" and got.get("count") == 2,
     (got.get("status"), got.get("count"), got.get("reason")))

seed("expenses", [{"item": "coffee", "amount": 12, "date": "2026-12-01"},
                  {"item": "milk", "amount": 30, "date": "2026-12-02"}])
got = ctl.handle("how much did i spend on meetings")
gate("a named tool that cannot total refuses instead of borrowing a total",
     got.get("status") != "done" and got.get("tool") in (None, "meetings"),
     (got.get("status"), got.get("tool"), got.get("reason")))
gate("the refusal says what that tool can do",
     any(isinstance(got.get(k), str) and got.get(k)
         for k in ("detail", "note")),
     (got.get("note"), got.get("detail")))

got = ctl.handle("how much did i spend in total")
gate("the money tool still totals its rows",
     got.get("status") == "done" and got.get("sum") == 42.0,
     (got.get("status"), got.get("sum")))

print("ROUTING-NAMES-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
