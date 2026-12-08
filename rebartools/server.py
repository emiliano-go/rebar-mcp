"""The rebar record tools, as an MCP server.

This package is the tool layer on its own: the record engine, its contract, the
registry of fifteen tools and the archives they write. None of it imports the
model, and none of it needs a GPU - which is why it lives here rather than
inside the organ that happens to route to it.

Two entry points:

    python -m rebartools.server            # MCP over stdio
    python -m rebartools.server --list     # the tool list, for inspection

The wire is JSON-RPC 2.0 over newline-delimited JSON, which is what MCP's stdio
transport is. One MCP tool is exposed per organ tool, with an `action` argument
and the tool's own typed fields, so a client never has to know a particular
tool's shape to use it.
"""
import argparse
import json
import os
import re
import sys

from . import tool_ctl

PROTOCOL = "2025-06-18"

_TYPE_SCHEMA = {
    "date": {"type": "string", "description": "a day, YYYY-MM-DD"},
    "time": {"type": "string", "description": "a clock time, HH:MM"},
    "person": {"type": "string", "description": "a person"},
    "place": {"type": "string", "description": "a place"},
    "money": {"type": "number", "description": "an amount"},
    "number": {"type": "number", "description": "a number"},
    "boolean": {"type": "boolean", "description": "true or false"},
    "keyword": {"type": "string", "description": "the record's own name"},
}

def _controller(data=None):
    return tool_ctl.ToolCtl(user=os.environ.get("REBAR_MCP_USER", "default"),
                            data=data or os.environ.get("REBAR_MCP_DATA"))


def mcp_tools(ctrl):
    """One MCP tool per organ tool: an action plus that tool's typed fields."""
    out = []
    for name in sorted(getattr(ctrl, "tools", {})):
        spec = ctrl.tools[name]
        props = {"text": {"type": "string",
                          "description": "the request in your own words; "
                                         "overrides the structured fields"},
                 "action": {"type": "string",
                            "enum": spec.get("actions") or ["create"],
                            "description": "what to do with this record"}}
        for field, typ in (spec.get("fields") or {}).items():
            props[field] = dict(_TYPE_SCHEMA.get(typ, {"type": "string"}))
        actions = ", ".join(spec.get("actions") or ["create"])
        name_field = next((f for f, t in (spec.get("fields") or {}).items()
                           if t == "keyword"), "its name")
        out.append({
            "name": name,
            "description": "%s. Actions: %s. A create needs %s."
                           % (name.replace("_", " "), actions, name_field),
            "inputSchema": {"type": "object", "required": ["action"],
                            "properties": props},
        })
    return out


# The phrasing each tool is known to accept, filled from the call's own fields.
# These are the same shapes the organ's battery tests, so a structured call
# lands on a sentence the engine has been measured against. A tool with no
# template here is not guessed at: it refuses and asks for `text`.
# The lead is the sentence's skeleton: every placeholder in it is required, and
# a missing one is a refusal. The tail is detail - appended only when the caller
# actually supplied that field, so a partial call still renders.
PHRASING = {
    "meetings": ("schedule a meeting with {who}",
                 {"date": "on {v}", "time": "at {v}", "location": "in {v}"}),
    "expenses": ("i spent {amount} on {item}", {"date": "on {v}"}),
    "shopping": ("add {item} to my shopping list", {}),
    "contacts": ("add contact {title}",
                 {"birthday": "birthday {v}", "city": "in {v}"}),
    "issues": ("add an issue: {title}",
               {"assignee": "assign to {v}", "due": "due {v}"}),
    "invoices": ("create an invoice for {title}",
                 {"amount": "amount {v}", "due": "due {v}"}),
    "crm": ("add a deal: {title}",
            {"contact": "with {v}", "value": "worth {v}"}),
    "inventory": ("add {qty} {item} to inventory", {"location": "in {v}"}),
    "books": ("add {title} to my books", {"due": "due {v}"}),
    "meds": ("i took my {title}", {"time": "at {v}"}),
    "subscriptions": ("add a subscription: {title}",
                      {"amount": "{v} a month", "renewal": "renewing {v}"}),
    "travel": ("add a trip to {city}", {"title": "for {v}", "date": "on {v}"}),
    "jobs": ("log a job: {title}", {"applied": "applied {v}"}),
    "messages": ("add a message: {title}", {"recipient": "to {v}"}),
    "facts": ("remember that my {title} is {value}", {}),
}


def _sentence(spec, action, args):
    """The canonical sentence for one structured call.

    The engine is a text contract - that is the guarantee it makes - so a
    structured call is rendered back into that contract rather than reaching
    around it. Anything this cannot render is a refusal, never a guess.
    """
    if isinstance(args.get("text"), str) and args["text"].strip():
        # the caller said it in words: that is the contract itself
        return args["text"].strip()
    if action == "query":
        return "what is in my %s" % spec["name"].replace("_", " ")
    name = spec["name"]
    phrasing = PHRASING.get(name)
    if phrasing is None:
        raise ValueError("%s has no phrasing here yet; pass `text` with the "
                         "request in your own words, which is what the engine "
                         "validates anyway" % name)
    lead, tail = phrasing
    fields = spec.get("fields") or {}
    slots = {}
    for field, typ in fields.items():
        if field in args and args[field] not in (None, ""):
            slots[field] = args[field]
    try:
        text = lead.format(**slots)
    except KeyError as e:
        raise ValueError("%s needs %s for a %s; say it in words with `text` "
                         "instead" % (name, e, action))
    used = set(re.findall(r"{(\w+)}", lead))
    parts = [text]
    for field, clause in tail.items():
        if field in slots and field not in used:
            parts.append(clause.format(v=slots[field]))
    return " ".join(" ".join(parts).split())


def call(ctrl, name, args):
    """Run one MCP tool call. Returns an MCP result, never raises."""
    spec = getattr(ctrl, "tools", {}).get(name)
    if spec is None:
        return {"content": [{"type": "text",
                             "text": "There is no tool called %r." % name}],
                "isError": True}
    want = args.get("action")
    allowed = spec.get("actions") or []
    if want not in allowed:
        return {"content": [{"type": "text",
                             "text": "%s does not support %r; it supports %s."
                                     % (name, want, ", ".join(allowed))}],
                "isError": True}
    try:
        text = _sentence(spec, want, args)
    except ValueError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    try:
        got = ctrl.handle(text)
    except Exception as e:                      # pragma: no cover - defensive
        return {"content": [{"type": "text",
                             "text": "the engine failed: %s" % e}],
                "isError": True}
    body = got.get("reply") or got.get("note") or json.dumps(got, default=str)
    return {"content": [{"type": "text", "text": body}],
            "isError": got.get("status") not in (None, "ok", "done")}


def dispatch(ctrl, req):
    """One JSON-RPC request in, one response out (or None for a notification)."""
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params") or {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code, msg):
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": code, "message": msg}}

    if method == "initialize":
        return ok({"protocolVersion": PROTOCOL,
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "rebar-tools", "version": "1.0.0"}})
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": mcp_tools(ctrl)})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return err(-32602, "arguments must be an object")
        return ok(call(ctrl, name, args))
    return err(-32601, "unknown method %r" % method)


def serve(ctrl, stdin=None, stdout=None):
    src = stdin or sys.stdin
    dst = stdout or sys.stdout
    for line in src:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            dst.write(json.dumps({"jsonrpc": "2.0", "id": None,
                                  "error": {"code": -32700,
                                            "message": "parse error"}}) + "\n")
            dst.flush()
            continue
        res = dispatch(ctrl, req)
        if res is not None:
            dst.write(json.dumps(res, ensure_ascii=False) + "\n")
            dst.flush()


def main(argv=None):
    ap = argparse.ArgumentParser(description="the rebar record tools over MCP")
    ap.add_argument("--list", action="store_true",
                    help="print the MCP tool list and exit")
    ap.add_argument("--selftest", action="store_true",
                    help="create and read one record in a scratch archive")
    ap.add_argument("--data", default=None, help="data directory to use")
    ns = ap.parse_args(argv)
    ctrl = _controller(ns.data)
    if ns.list:
        print(json.dumps({"tools": mcp_tools(ctrl)}, indent=2))
        return 0
    if ns.selftest:
        return _selftest(ctrl)
    serve(ctrl)
    return 0


def _selftest(ctrl):
    """Prove the round trip without an MCP client in the way."""
    fails = 0
    for name, args in (("expenses", {"action": "create", "item": "coffee",
                                     "amount": 3.5}),
                       ("expenses", {"action": "query"}),
                       ("shopping", {"action": "create", "item": "milk"}),
                       ("facts", {"action": "create", "title": "wifi",
                                  "value": "net5"})):
        got = call(ctrl, name, args)
        body = got["content"][0]["text"]
        flag = "ok " if not got["isError"] else "ERR"
        if got["isError"]:
            fails += 1
        print("%s %-9s %-28s %s" % (flag, name, json.dumps(args), body[:90]))
    print("\n%d failure(s)" % fails)
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
