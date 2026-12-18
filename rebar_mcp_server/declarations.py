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

#: The structured-operation options every record tool accepts beside its own
#: fields. One object rather than a dozen top-level arguments, so a tool's
#: schema stays its declaration plus one documented capability. The behaviour
#: is in tools/record_ops.py; the schema stays here with the other manifest
#: tables so this module keeps importing nothing from the engine.
OPS_SCHEMA = {
    "type": "object",
    "description": (
        "structured operation options. query: filter/ids/sort/limit/offset, "
        "or group_by/sum_field/aggregate to reduce, join to resolve a relation, "
        "fields to project, or format (with path) to export. "
        "create: file (CSV/TSV/JSON inside this workspace) to import. "
        "edit/delete: filter or ids to select rows, changes for an edit, and "
        "the confirm_token the preview returns. tags_add/tags_remove annotate. "
        "An import or a bulk edit/delete previews first and writes nothing "
        "until the call is repeated with confirm_token."),
    "properties": {
        "filter": {"type": "object",
                   "description": "field -> value; text matches a substring, "
                                  "numbers and booleans match by value, a "
                                  "list-valued field such as tags matches "
                                  "membership"},
        "ids": {"type": "array", "items": {"type": "string"},
                "description": "record ids to select"},
        "changes": {"type": "object",
                    "description": "field -> new value, applied to every "
                                   "selected row of an edit"},
        "tags_add": {"type": "array", "items": {"type": "string"}},
        "tags_remove": {"type": "array", "items": {"type": "string"}},
        "limit": {"type": "integer"},
        "offset": {"type": "integer"},
        "sort": {"type": "string",
                 "description": "field to sort by; prefix - for descending"},
        "group_by": {"type": "string",
                     "description": "field to group an aggregate by"},
        "sum_field": {"type": "string",
                      "description": "numeric field an aggregate sums"},
        "aggregate": {
            "type": "array",
            "description": "reductions to compute per group: count, sum, avg, "
                           "min, max or count_distinct of a field",
            "items": {"type": "object",
                      "properties": {
                          "op": {"type": "string",
                                 "enum": ["count", "sum", "avg", "min", "max",
                                          "count_distinct"]},
                          "field": {"type": "string"},
                          "as": {"type": "string",
                                 "description": "name the result is stored as"}},
                      "required": ["op"]}},
        "having": {"type": "object",
                   "description": "aggregate name -> value, or {eq,min,max}, "
                                  "to keep only the groups that match"},
        "join": {"type": "array", "items": {"type": "string"},
                 "description": "declared relation fields to resolve; each row "
                                "gains <field>_record and a dotted path such "
                                "as project.title reads through it"},
        "fields": {"type": "array", "items": {"type": "string"},
                   "description": "project only these fields (a relation field "
                                  "must also be joined to read a dotted path)"},
        "format": {"type": "string",
                   "enum": ["csv", "json", "md", "xlsx", "pdf", "docx"],
                   "description": "export format for a query"},
        "path": {"type": "string",
                 "description": "export target inside this workspace"},
        "file": {"type": "string",
                 "description": "import source inside this workspace"},
        "confirm_token": {"type": "string",
                          "description": "the token a preview returned; "
                                         "supplying it applies exactly that "
                                         "selection"},
    },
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
                                            "about"},
                 "ops": dict(OPS_SCHEMA)}
        for fname, ftype in (t.get("fields") or {}).items():
            props[fname] = dict(_TYPE_SCHEMA.get(ftype,
                                                 {"type": "string"}))
        out.append({
            "name": t["name"],
            "description": t.get("description") or t["name"],
            "inputSchema": {"type": "object", "properties": props},
        })
    return out
