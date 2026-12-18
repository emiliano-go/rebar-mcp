"""Every record tool, rendered from structured args and run through the engine.

Rendering is not the claim; routing is. Each tool is called with a create built
from its own registry fields, and the gate is that the engine answers with the
same tool and the create action - not that the phrasing merely looks plausible.
"""
import json
import os
import re
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
# rebar's tool_system holds modules core_py imports (trace_render), so a
# REBAR_HOME checkout has to contribute both roots, not just the top one.
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (os.path.join(REBAR_HOME, "tool_system"), REBAR_HOME):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)
import rebar_mcp_server.records as server  # noqa: E402
import rebar_mcp_server.engine as tool_ctl  # noqa: E402
from tools import record_ops  # noqa: E402

DATA = "/var/tmp/all_tools_probe"
shutil.rmtree(DATA, ignore_errors=True)

VALUES = {"money": 25, "number": 2, "date": "2026-12-09", "time": "15:00",
          "person": "Ana", "place": "Rome", "boolean": True, "value": "net5",
          "source": "user"}
KNOWN = {"travel": "Rome", "crm": "acme", "issues": "login", "jobs": "backend",
         "messages": "quarterly", "invoices": "acme", "meds": "amoxicillin",
         "books": "dune", "meetings": "meeting",
         "shopping": "milk", "inventory": "cables"}

registry = json.load(open(tool_ctl.BUNDLED))
ctl = tool_ctl.ToolCtl(user="default", data=DATA)
fails = 0
made = {}


def body(result):
    text = (result.get("content") or [{}])[0].get("text", "")
    try:
        return json.loads(text)
    except ValueError:
        return text

# A skeleton is written against the registry, so a renamed field has to fail
# HERE and by name instead of surfacing later as a confusing refusal.
for spec in registry["tools"]:
    # the tool's own declaration wins; the adapter's table is only a fallback
    entry = spec.get("phrasing") or server.PHRASING.get(spec["name"])
    if entry is None:
        print("FAIL %-14s declares no phrasing and has no fallback"
              % spec["name"])
        fails += 1
        continue
    for lead, _tail in (entry if isinstance(entry, list) else [entry]):
        for ph in re.findall(r"{(\w+)}", lead):
            if ph not in (spec.get("fields") or {}):
                print("FAIL %-14s skeleton names '%s', which is not a field "
                      "of this tool" % (spec["name"], ph))
                fails += 1

for spec in registry["tools"]:
    name = spec["name"]
    args = {"action": "create"}
    for field, typ in (spec.get("fields") or {}).items():
        args[field] = VALUES.get(typ, KNOWN.get(name, "coffee"))
    # a meeting without a person has nothing to schedule around
    if "who" in (spec.get("fields") or {}):
        args["who"] = "Ana"
    try:
        sentence = server._sentence(spec, "create", args)
    except ValueError as e:
        print("FAIL %-14s render: %s" % (name, e))
        fails += 1
        continue
    out = ctl.handle(sentence)
    if out.get("record"):
        made[name] = out["record"]
    routed = out.get("tool") == name and out.get("action") == "create"
    ok = routed or out.get("status") in ("pending_confirm", "ask") and \
        out.get("tool") == name
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", name, sentence,
                                     out.get("status") or out.get("reason")))
    if not ok:
        fails += 1

# The generic operation layer serves every entry the same way: a declared tool
# is enough, no per-tool branch. A read selects and aggregates its rows, and a
# delete of the row just created completes the lifecycle behind a preview
# token.
for spec in registry["tools"]:
    name = spec["name"]
    got = record_ops.call(ctl, spec, {"action": "query",
                                      "ops": {"limit": 1}})
    read = body(got)
    ok = not got.get("isError") and isinstance(read, dict) \
        and read.get("tool") == name
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", name,
                                     "structured query", "read"))
    if not ok:
        fails += 1
        continue
    rec = made.get(name)
    if not rec or not rec.get("id"):
        continue
    preview = body(record_ops.call(
        ctl, spec, {"action": "delete", "ops": {"ids": [rec["id"]]}}))
    token = (preview or {}).get("confirm_token") if isinstance(preview, dict) \
        else None
    done = body(record_ops.call(
        ctl, spec, {"action": "delete",
                    "ops": {"ids": [rec["id"]], "confirm_token": token}}))
    ok = isinstance(done, dict) and done.get("count") == 1
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", name,
                                     "previewed delete", done))
    if not ok:
        fails += 1

# A declared relation is a join, and a join is what lets one tool's rows be
# grouped by another tool's fields: the same generic ops serve every entry,
# so a tool that declares a relation is read through it and aggregated
# without a per-tool branch.
for spec in registry["tools"]:
    name = spec["name"]
    rel = next((f for f in (spec.get("relations") or {}) if f != "uses"), None)
    if not rel:
        continue
    got = record_ops.call(ctl, spec, {"action": "query", "ops": {
        "join": [rel], "group_by": rel + ".title",
        "aggregate": [{"op": "count", "as": "n"}]}})
    read = body(got)
    ok = not got.get("isError") and isinstance(read, dict) \
        and read.get("groups") is not None
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", name,
                                     "join %s + aggregate" % rel,
                                     (read or {}).get("groups")
                                     if isinstance(read, dict) else read))
    if not ok:
        fails += 1

# A trip named only by its title still renders, through the second shape.
travel = next(s for s in registry["tools"] if s["name"] == "travel")
try:
    sentence = server._sentence(travel, "create",
                                {"action": "create", "title": "rome"})
    out = ctl.handle(sentence)
    ok = out.get("tool") == "travel" and out.get("action") == "create"
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", "travel-title",
                                     sentence, out.get("status")))
    if not ok:
        fails += 1
except ValueError as e:
    print("FAIL travel-title render: %s" % e)
    fails += 1

# A tool nobody wrote a sentence for still works, which is the point of moving
# phrases into the declaration: adding a tool no longer means editing the
# adapter. These use synthetic specs so the gates keep meaning something when
# the shipped registry changes.
declared = {"name": "notes", "fields": {"title": "keyword"},
            "phrasing": [["jot {title} down", {}]]}
try:
    sentence = server._sentence(declared, "create",
                                {"action": "create", "title": "milk"})
    ok = sentence == "jot milk down"
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", "declared",
                                     sentence, "declared shape used"))
    if not ok:
        fails += 1
except ValueError as e:
    print("FAIL declared      render: %s" % e)
    fails += 1

custom = {"name": "gadgets", "fields": {"title": "keyword", "place": "place"}}
try:
    sentence = server._sentence(custom, "create",
                                {"action": "create", "title": "widget",
                                 "place": "Rome"})
    ok = sentence.startswith("add a gadgets widget") and "Rome" in sentence
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", "undeclared",
                                     sentence, "rendered from its fields"))
    if not ok:
        fails += 1
except ValueError as e:
    print("FAIL undeclared    render: %s" % e)
    fails += 1

blank = {"name": "blanks", "fields": {}}
try:
    server._sentence(blank, "create", {"action": "create"})
    print("FAIL blank         rendered a sentence for a tool with no fields")
    fails += 1
except ValueError:
    print("%-4s %-14s %-58s -> %s" % ("ok", "blank",
                                     "no fields and no declaration",
                                     "refused"))

# A structured delete must never be served by the create shape: that would do
# the wrong thing to somebody who asked to remove a record.
facts_spec = next(s for s in registry["tools"] if s["name"] == "facts")
try:
    server._sentence(facts_spec, "delete", {"action": "delete",
                                            "title": "coffee"})
    print("FAIL delete        rendered a create shape for a delete")
    fails += 1
except ValueError:
    print("%-4s %-14s %-58s -> %s" % ("ok", "delete",
                                     "a structured delete of a shipped tool",
                                     "refused"))

print("\n%d tool(s) failed" % fails)
sys.exit(1 if fails else 0)
