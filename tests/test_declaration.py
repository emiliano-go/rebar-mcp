"""A tool that exists only as a declaration, used in plain words.

Finding 1A asks for a contract complete enough that a controller generates
validation, extraction and the MCP surface from it instead of an adapter per
tool. These gates build a tool with no Python anywhere - no phrasing entry, no
extractor, no noun list outside its own spec - and show it validated,
understood and written from an ordinary sentence.

The last gate is the one that matters: delete a field from the declaration and
the value stops being extracted from the very same sentence. That is what
proves the declaration is doing the work rather than a built-in that happens
to have the same shape.
"""
import copy
import json
import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from rebartools import server, tool_ctl

fails = 0


def gate(name, ok, note=""):
    global fails
    print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                       ("  [%s]" % note) if note else ""))
    if not ok:
        fails += 1


BASE = json.load(open(tool_ctl.REG))
TEMPLATE = next(t for t in BASE["tools"] if t["name"] == "expenses")
SENTENCE = "add a probe diesel for 60 on 08/12/26"


def declared(fields, name="probes"):
    """A tool that exists only as this declaration."""
    spec = copy.deepcopy(TEMPLATE)
    spec["name"] = name
    spec["id_prefix"] = "pt"
    spec["archive"] = "archive_%s.json" % name
    spec["keywords"] = ["probe"]
    spec["strong_keywords"] = ["probe"]
    spec["fields"] = fields
    spec["nouns"] = {"specific": ["diesel"], "generic": ["probe"]}
    for k in ("phrasing", "unique_topic", "verbs"):
        spec.pop(k, None)
    return spec


def fresh(specs, tag):
    root = "/tmp/declaration_%s" % tag
    shutil.rmtree(root, ignore_errors=True)
    return tool_ctl.ToolCtl(user="default", data=root, registry={"tools": specs})


full = declared({"item": "keyword", "cost": "money", "on": "date"})
ctl = fresh([full], "full")

gate("a declaration alone is a valid tool", tool_ctl.validate_tool(full, ctl.data) == [],
     tool_ctl.validate_tool(full, ctl.data))

gate("nothing about it is written in Python",
     "probes" not in server.PHRASING and not hasattr(ctl, "ex_probes"))

got = ctl.extract(SENTENCE, "probes")
gate("its declared fields are read from a plain sentence",
     got.get("cost") == 60 and str(got.get("on", "")).startswith("2026"),
     {k: v for k, v in got.items() if not k.startswith("_")})

res = ctl.handle(SENTENCE)
gate("a plain sentence writes a record",
     res.get("status") == "done" and len(ctl._load("probes")) == 1, res)

try:
    said = server._sentence(ctl.tools["probes"], "create",
                            {"action": "create", "item": "diesel", "cost": 60,
                             "on": "2026-12-08"})
except ValueError as e:
    said = "refused: %s" % e
gate("the adapter says it without a table entry", "probe" in said, said)

short = declared({"item": "keyword", "on": "date"}, name="probe_short")
ctl2 = fresh([short], "short")
got2 = ctl2.extract(SENTENCE, "probe_short")
gate("removing the field removes the value, so the spec is the source",
     "cost" not in got2, {k: v for k, v in got2.items() if not k.startswith("_")})

# the MCP surface is generated from the same declaration, description included
surf = {t["name"]: t for t in server.mcp_tools(ctl)}
gate("the MCP surface is generated for the declared tool",
     "probes" in surf
     and "create" in surf["probes"]["inputSchema"]["properties"]["action"]["enum"],
     sorted(surf))
gate("its declared fields are the schema's properties",
     set(surf["probes"]["inputSchema"]["properties"]) >= {"cost", "on", "item"},
     sorted(surf["probes"]["inputSchema"]["properties"]))

described = declared({"item": "keyword", "cost": "money"})
described["description"] = "Fuel bought for the truck."
ctl3 = fresh([described], "described")
said3 = server.mcp_tools(ctl3)[0]["description"]
gate("a declared description reaches the MCP surface",
     said3.startswith("Fuel bought for the truck."), said3)

print("\n%d gate(s) failed" % fails)
print("DECLARATION-DONE" if not fails else "DECLARATION-FAILED")
sys.exit(1 if fails else 0)
