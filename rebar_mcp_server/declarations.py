"""The tools themselves: declarations an engine plugs into an MCP server.

This repository holds only the tools - the registry, the bundled archives
they seed, and this manifest generator. The engine that validates the
registry, routes to it, and serves it over MCP lives in the main rebar
repository (`tool_system/rebartools/`); it reads
`tools_registry.json` from here (see that package's `paths.py` fallback
chain). Nothing in this module imports the engine, so the declaration
contract can be checked on its own:

    from tools import load_registry, mcp_tools
    tools = mcp_tools()   # [{"name", "description", "inputSchema"}, ...]

One MCP tool per registry entry: the declared actions become the `action`
enum, the declared fields become typed properties. A tool that cannot be
described this way does not belong in the registry.
"""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
REGISTRY = os.path.join(REPO, "tools_registry.json")

_TYPE_SCHEMA = {
    "date": {"type": "string", "description": "a day, YYYY-MM-DD"},
    "time": {"type": "string", "description": "a clock time, HH:MM"},
    "person": {"type": "string", "description": "a person"},
    "place": {"type": "string", "description": "a place"},
    "money": {"type": "number", "description": "an amount"},
    "number": {"type": "number", "description": "a number"},
    "boolean": {"type": "boolean", "description": "true or false"},
    "keyword": {"type": "string", "description": "a record name"},
}


def load_registry():
    with open(REGISTRY, encoding="utf-8") as fh:
        return json.load(fh)


def mcp_tools(registry=None):
    reg = registry if registry is not None else load_registry()
    out = []
    for t in reg["tools"]:
        props = {"text": {"type": "string",
                          "description": "the request in your own words"},
                 "action": {"type": "string",
                            "enum": list(t["actions"]),
                            "description": "the operation to perform"},
                 "items": {"type": "array", "items": {"type": "string"},
                           "description": "a structured list: one record is "
                                          "created per entry"},
                 "target": {"type": "string",
                            "description": "the contact/record the items "
                                           "belong to"},
                 "confirm": {"type": "boolean",
                             "description": "confirm a batch the tool asked "
                                            "about"}}
        for fname, ftype in (t.get("fields") or {}).items():
            props[fname] = dict(_TYPE_SCHEMA.get(ftype,
                                                 {"type": "string"}))
        out.append({
            "name": t["name"],
            "description": t.get("description") or t["name"],
            "inputSchema": {"type": "object", "properties": props},
        })
    return out
