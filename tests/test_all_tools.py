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

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import rebartools.server as server
from rebartools import tool_ctl, paths

DATA = "/tmp/all_tools_probe"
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

# A skeleton is written against the registry, so a renamed field has to fail
# HERE and by name instead of surfacing later as a confusing refusal.
for spec in registry["tools"]:
    entry = server.PHRASING.get(spec["name"])
    if entry is None:
        print("FAIL %-14s no phrasing for this tool" % spec["name"])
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
    routed = out.get("tool") == name and out.get("action") == "create"
    ok = routed or out.get("status") in ("pending_confirm", "ask") and \
        out.get("tool") == name
    print("%-4s %-14s %-58s -> %s" % ("ok" if ok else "FAIL", name, sentence,
                                     out.get("status") or out.get("reason")))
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

print("\n%d tool(s) failed" % fails)
sys.exit(1 if fails else 0)
