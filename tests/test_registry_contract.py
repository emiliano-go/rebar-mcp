#!/usr/bin/env python3
"""The registry contract: every tool declares itself completely.

The registry is the one source of a tool's routing vocabulary and of the
contract fields the engine generalizes from. A typo in one of those keys is
not a runtime error - the engine simply never reads it - so this gate checks
the shape instead:

  * required fields are declared fields;
  * person fields are declared fields;
  * an on-hand contract names declared quantity fields and a preposition;
  * a surname contract belongs to a tool with exactly one keyword field;
  * names, archives and id prefixes are unique;
  * every registry entry is served by the MCP manifest.

Run: python3 tests/test_registry_contract.py
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from rebar_mcp_server import declarations  # noqa: E402

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-58s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:160]))
    if not cond:
        FAIL += 1


reg = declarations.load_registry()
tools = reg["tools"]
by_name = {t["name"]: t for t in tools}

gate("tool names are unique", len(by_name) == len(tools))
gate("archives are unique", len({t["archive"] for t in tools}) == len(tools))
gate("id prefixes are unique",
     len({t["id_prefix"] for t in tools}) == len(tools))

bad_required = [(t["name"], f) for t in tools
                for f in (t.get("required") or ())
                if f not in (t.get("fields") or {})]
gate("required fields are declared fields", not bad_required,
     bad_required[:3])

bad_person = [(t["name"], f) for t in tools
              for f in (t.get("person_fields") or ())
              if f not in (t.get("fields") or {})]
gate("person fields are declared fields", not bad_person, bad_person[:3])

bad_on_hand = []
for t in tools:
    contract = t.get("on_hand")
    if not contract:
        continue
    if contract.get("preposition") not in ("on", "in"):
        bad_on_hand.append((t["name"], "preposition",
                            contract.get("preposition")))
    for f in contract.get("quantity_fields") or ():
        if f not in (t.get("fields") or {}):
            bad_on_hand.append((t["name"], "quantity field", f))
gate("on-hand contracts name declared fields", not bad_on_hand,
     bad_on_hand[:3])

kw = {t["name"]: [f for f, ty in (t.get("fields") or {}).items()
                  if ty == "keyword"] for t in tools}
bad_surname = [t["name"] for t in tools
               if t.get("surname_after_noun") and len(kw[t["name"]]) != 1]
gate("surname contract has one keyword field", not bad_surname,
     bad_surname[:3])

served = {m["name"] for m in declarations.mcp_tools(reg)}
gate("every registry tool is in the MCP manifest",
     served == set(by_name), sorted(served ^ set(by_name))[:5])

bad_cap = [t["name"] for t in tools
           if list((t.get("capability") or {}).get("actions") or [])
           != list(t.get("actions") or [])]
gate("capability actions mirror the declared actions", not bad_cap,
     bad_cap[:3])

bad_priv = [t["name"] for t in tools
            if "delete" in (t.get("actions") or [])
            and "destructive" not in
            ((t.get("capability") or {}).get("privileges") or [])]
gate("a deleting tool declares the destructive privilege", not bad_priv,
     bad_priv[:3])

bad_rel = [(t["name"], field, decl.get("target"))
           for t in tools
           for field, decl in (t.get("relations") or {}).items()
           if isinstance(decl, dict) and decl.get("target")
           and decl["target"] not in by_name]
gate("every relation target is a registered tool", not bad_rel,
     bad_rel[:3])

bad_rel_field = [(t["name"], field) for t in tools
                 for field in (t.get("relations") or {})
                 if field != "uses" and field not in (t.get("fields") or {})]
gate("every field relation names a declared field", not bad_rel_field,
     bad_rel_field[:3])

# --- the rest of the contract: declared, typed, and honest about it --------

CRUD = {"create", "edit", "delete", "query"}
bad_actions = [(t["name"], a) for t in tools for a in (t.get("actions") or ())
               if a not in CRUD]
gate("actions are the CRUD vocabulary", not bad_actions, bad_actions[:3])

bad_hard = [(t["name"], f) for t in tools for f in (t.get("hard_fields") or ())
            if f not in (t.get("fields") or {})]
gate("hard fields are declared fields", not bad_hard, bad_hard[:3])

FLAGS = ("set_like", "unique_topic", "locked", "confirm_create",
         "surname_after_noun")
bad_flags = [(t["name"], k) for t in tools for k in FLAGS
             if k in t and not isinstance(t[k], bool)]
gate("boolean contract flags are booleans", not bad_flags, bad_flags[:3])

LEVELS = {"store", "compute", "external"}
bad_cap_shape = []
for t in tools:
    capability = t.get("capability") or {}
    if capability.get("level") not in LEVELS:
        bad_cap_shape.append((t["name"], "level", capability.get("level")))
    if not capability.get("evidence"):
        bad_cap_shape.append((t["name"], "evidence", capability.get("evidence")))
    if not isinstance(capability.get("privileges"), list):
        bad_cap_shape.append((t["name"], "privileges", capability.get("privileges")))
gate("capability declares a level, evidence and privileges",
     not bad_cap_shape, bad_cap_shape[:3])

bad_meta = [t["name"] for t in tools
            if not t.get("description") or not t.get("version")]
gate("every tool has a description and a version", not bad_meta,
     bad_meta[:3])

bad_ident = [t["name"] for t in tools
             if not re.fullmatch(r"[a-z0-9]{1,8}", str(t.get("id_prefix") or ""))
             or not str(t.get("archive") or "").endswith(".json")]
gate("id prefixes and archive names are well formed", not bad_ident,
     bad_ident[:3])

bad_phrasing = []
for t in tools:
    entry = t.get("phrasing")
    if not entry:
        continue
    pairs = [entry] if isinstance(entry[0], str) else entry
    for pair in pairs:
        lead, tail = pair[0], pair[1] if len(pair) > 1 else {}
        for placeholder in re.findall(r"{(\w+)}", lead):
            if placeholder not in (t.get("fields") or {}):
                bad_phrasing.append((t["name"], "lead", placeholder))
        for field in (tail or {}):
            if field not in (t.get("fields") or {}):
                bad_phrasing.append((t["name"], "tail", field))
gate("phrasing names only declared fields", not bad_phrasing,
     bad_phrasing[:3])

manifest = declarations.mcp_tools(reg)
gate("every manifest tool carries the structured ops capability",
     all("ops" in m["inputSchema"]["properties"] for m in manifest))

OPS = (manifest[0]["inputSchema"]["properties"].get("ops") or {}) \
    .get("properties") or {}
gate("the structured ops schema declares the pipeline options",
     {"filter", "ids", "sort", "group_by", "aggregate", "having", "join",
      "fields", "format", "file", "confirm_token"} <= set(OPS),
     sorted(OPS))

print("\nREGISTRY-CONTRACT-DONE fails=%d" % FAIL)
sys.exit(0 if FAIL == 0 else 1)
