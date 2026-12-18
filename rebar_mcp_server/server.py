"""The REBAR tools as an MCP server: the engine and the record tools over stdio.

The tool implementations, their registry and the archives they seed now live
in this repository (rebar-mcp). The model-facing turn engine is composed here
too, because a tool call is a turn: `rebar_handle` is one full turn
(`ToolCtl.handle`), and `rebar_engine_call` reaches the rest of the engine's
surface for clients that used to hold it in-process.

The rules layer (`core_py`) stays in the rebar repository and is imported as
a dependency, so this process needs rebar on PYTHONPATH (the rebar MCP client
sets that automatically; standalone use reads REBAR_HOME).

Wire: JSON-RPC 2.0 over newline-delimited JSON, MCP's stdio transport.

    python -m rebar_mcp_server.server            # MCP over stdio
    python -m rebar_mcp_server.server --list     # the tool list, for inspection
    python -m rebar_mcp_server.server --selftest # one record round trip
"""
import argparse
import json
import os
import re
import sys
import uuid

from . import paths as _paths

# The server owns the shipped contract: point the rules layer at its registry
# and archives before anything imports core_py.shared (which reads them once).
os.environ.setdefault("REBAR_REGISTRY_FILE", _paths.registry_path())
os.environ.setdefault("REBAR_TOOL_DATA", _paths.data_root())

PROTOCOL = "2025-06-18"
SERVER_NAME = "rebar-tools"
SERVER_VERSION = "3.0.0"

_SESSIONS = {}
_ORDER = []
_MAX_SESSIONS = 256

# One request line is read into memory before it is parsed, so a client that
# sends an unbounded line must not be able to take the process's RSS with it.
# Far above a real tool call (a document upload is the largest thing a client
# sends), and overridable for a deployment that ships bigger payloads.
MAX_LINE = int(os.environ.get("REBAR_MCP_MAX_LINE", str(16 * 1024 * 1024)))
# JSON depth a request may use. The engine's payloads are shallow (a call is
# an object of scalars and a few lists); this only exists so a hostile body
# cannot overflow the recursive walk and the serialiser that echo it.
MAX_DEPTH = 64
_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _registry():
    with open(_paths.registry_path(), encoding="utf-8") as fh:
        return json.load(fh)


class _RegistryView:
    """What records.mcp_tools needs: the tools declared by a registry."""

    def __init__(self, registry):
        self.tools = {t["name"]: t for t in registry["tools"]}


def _controller(cfg):
    from . import engine
    from core_py import shared as _shared
    reg_file = cfg.get("registry_file")
    if reg_file:
        # the caller redirected the registry (tests, benches, an isolated
        # deployment); align this process before constructing the engine
        _shared.REG = reg_file
    policy = cfg.get("policy")
    if cfg.get("policy_env"):
        # A policy object cannot cross the MCP wire; the server child inherits
        # the same REBAR_POLICY/REBAR_POLICY_FILE environment, so load it here
        # instead of letting SafePolicy fail closed on a repr string.
        from core_py import rebar_access
        policy = rebar_access.load_policy()
    return engine.ToolCtl(
        user=cfg.get("user") or "default",
        data=cfg.get("data"),
        registry=cfg.get("registry"),
        policy=policy,
        hooks=(),
    )


def _open(cfg):
    ctl = _controller(cfg or {})
    sid = uuid.uuid4().hex
    _SESSIONS[sid] = ctl
    _ORDER.append(sid)
    while len(_ORDER) > _MAX_SESSIONS:
        old = _ORDER.pop(0)
        _SESSIONS.pop(old, None)
    return sid


_DEFAULT = {}


def _session(sid):
    if sid is None:
        if "ctl" not in _DEFAULT:
            _DEFAULT["ctl"] = _controller({})
        return _DEFAULT["ctl"]
    ctl = _SESSIONS.get(sid)
    if ctl is None:
        raise KeyError("unknown session %r (it was closed or evicted)" % sid)
    return ctl


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _result(value):
    # the wire's own json.dumps(default=str) normalises on the way out; doing
    # it here too was a second encode+decode of every answer
    return value


# --- the engine surface -----------------------------------------------------

def tool_handle(args):
    ctl = _session(args.get("session"))
    kw = {k: v for k, v in args.items() if k not in ("text", "session")}
    files = kw.get("files")
    if files is not None:
        kw["files"] = [(f[0], f[1]) if isinstance(f, (list, tuple)) else f
                       for f in files]
    return _result(ctl.handle(args.get("text") or "", **kw))


def tool_open(args):
    return {"session": _open(args)}


def tool_close(args):
    sid = args.get("session")
    _SESSIONS.pop(sid, None)
    if sid in _ORDER:
        _ORDER.remove(sid)
    return {"closed": sid}


def tool_call(args):
    ctl = _session(args.get("session"))
    method = args.get("method")
    if not isinstance(method, str) or not method or method.startswith("__"):
        raise ValueError("method must be a plain name")
    fn = getattr(ctl, method)
    out = fn(*_args(args.get("args")), **_kwargs(args.get("kwargs")))
    return _result(out)


def tool_attr(args):
    ctl = _session(args.get("session"))
    name = args.get("name")
    if not isinstance(name, str) or not name or name.startswith("__"):
        raise ValueError("name must be a plain attribute")
    value = getattr(ctl, name)
    if callable(value):
        return {"kind": "method"}
    return {"kind": "value", "value": _result(value)}


def tool_class(args):
    ctl = _session(args.get("session"))
    name = args.get("name")
    if not isinstance(name, str) or not name or name.startswith("__"):
        raise ValueError("name must be a plain class attribute")
    value = getattr(type(ctl), name)
    if callable(value):
        value = value(*_args(args.get("args")), **_kwargs(args.get("kwargs")))
    return _result(value)


def tool_list_tools(args):
    ctl = _session(args.get("session"))
    return {"tools": _result(getattr(ctl, "tools", {}))}


def _args(raw):
    return tuple(raw or [])


def _kwargs(raw):
    return dict(raw or {})


_ENGINE_TOOLS = [
    {
        "name": "rebar_handle",
        "description": (
            "Send one conversational turn to the REBAR engine: small talk, "
            "record actions (meetings, expenses, shopping, contacts, facts, "
            "documents, databases...), fact teaching, queries, and honest "
            "abstentions. Destructive actions return pending_confirm - a "
            "second call with the bare text 'confirm' executes. Returns the "
            "engine response as JSON."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "the user's message"},
                "session": {"type": "string", "description": "an open session"},
                "files": {"type": "array", "items": {"type": "array",
                                                     "items": {"type": "string"}},
                           "description": "[[name, path], ...] uploaded files"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "rebar_open_session",
        "description": ("Open an engine session (user workspace, data root and "
                        "optional registry/policy). Sessions keep engine state "
                        "across calls; close one with rebar_close_session."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "data": {"type": "string",
                         "description": "data root (defaults to tool_data/)"},
                "registry": {"type": "object",
                             "description": "an injected registry document"},
                "registry_file": {"type": "string",
                                  "description": "path to a registry file"},
                "policy": {"type": "object"},
            },
        },
    },
    {
        "name": "rebar_close_session",
        "description": "Close an engine session opened with rebar_open_session.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}}, "required": ["session"]},
    },
    {
        "name": "rebar_engine_call",
        "description": ("Call one method on the engine (route, do_create, "
                        "do_query, ...). The method name and its JSON arguments "
                        "are given explicitly; the result is returned as JSON."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "method": {"type": "string"},
                "args": {"type": "array"},
                "kwargs": {"type": "object"},
            },
            "required": ["method"],
        },
    },
    {
        "name": "rebar_engine_attr",
        "description": ("Read one engine attribute (tools, data, user, "
                        "registry...). Answers {kind: value, value} or "
                        "{kind: method} for a callable."),
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "name": "rebar_engine_class",
        "description": "Read or call one class-level engine attribute.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "name": {"type": "string"},
            "args": {"type": "array"},
            "kwargs": {"type": "object"}}, "required": ["name"]},
    },
    {
        "name": "rebar_list_tools",
        "description": "The registered record tools with keywords and nouns.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"}}},
    },
]

_ENGINE_DISPATCH = {
    "rebar_handle": tool_handle,
    "rebar_open_session": tool_open,
    "rebar_close_session": tool_close,
    "rebar_engine_call": tool_call,
    "rebar_engine_attr": tool_attr,
    "rebar_engine_class": tool_class,
    "rebar_list_tools": tool_list_tools,
}


def mcp_tools(registry=None):
    reg = registry if registry is not None else _registry()
    return _ENGINE_TOOLS + _records().mcp_tools(_RegistryView(reg))


def _records():
    from . import records
    return records


# --- protocol ---------------------------------------------------------------

def _wire_safe(value):
    """A JSON value whose every string can be written to the UTF-8 wire.

    json.loads combines a valid surrogate pair but keeps an unpaired one as a
    lone surrogate (JSON syntax allows any \\uXXXX escape). Writing that back
    to stdout raised UnicodeEncodeError and ended the server, so one malformed
    request could kill every session. Replacing it with U+FFFD keeps the
    request answerable and the wire valid; the process surviving is the point.

    Iterative because the value it guards is attacker-shaped: a recursive
    rewrite would overflow on the same deep request it is meant to survive.
    """
    if isinstance(value, str):
        return _SURROGATE_RE.sub("\ufffd", value)
    if not isinstance(value, (dict, list, tuple)):
        return value
    root = [None]
    stack = [(value, root, 0)]
    while stack:
        item, parent, key = stack.pop()
        if isinstance(item, str):
            parent[key] = _SURROGATE_RE.sub("\ufffd", item)
        elif isinstance(item, dict):
            out = {}
            parent[key] = out
            for k, v in item.items():
                k2 = _SURROGATE_RE.sub("\ufffd", k) if isinstance(k, str) else k
                out[k2] = None
                stack.append((v, out, k2))
        elif isinstance(item, (list, tuple)):
            out = [None] * len(item)
            parent[key] = out
            for i, v in enumerate(item):
                stack.append((v, out, i))
        else:
            parent[key] = item
    return root[0]


def _reject_constant(name):
    """Refuse NaN/Infinity: Python's json accepts them, JSON-RPC does not."""
    raise ValueError("invalid JSON constant %s" % name)


def _too_deep(value, max_depth=MAX_DEPTH):
    """Whether this JSON value nests deeper than the protocol allows."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > max_depth:
            return True
        if isinstance(item, dict):
            for k, v in item.items():
                stack.append((k, depth + 1))
                stack.append((v, depth + 1))
        elif isinstance(item, (list, tuple)):
            for v in item:
                stack.append((v, depth + 1))
    return False


def dispatch(req, default_registry=None):
    """One JSON-RPC request in, one response out (None for a notification)."""
    if not isinstance(req, dict):
        # JSON-RPC batches are arrays. MCP's 2025-06-18 revision has no
        # batching, and the old code indexed the array with .get and died.
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600,
                          "message": "invalid request: expected a JSON object"}}
    # A lone surrogate cannot be encoded as UTF-8 anywhere downstream (the
    # engine's archives included), and a very deep value overflows the
    # serialiser that echoes it; both are normalised once, at the door.
    if _too_deep(req):
        return {"jsonrpc": "2.0", "id": req.get("id"),
                "error": {"code": -32600,
                          "message": "invalid request: nested more than %d "
                                     "levels deep" % MAX_DEPTH}}
    req = _wire_safe(req)
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params")
    if params is None:
        params = {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code, msg):
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": code, "message": msg}}

    if not isinstance(method, str) or not method:
        return err(-32600, "invalid request: method must be a string")
    if not isinstance(params, dict):
        return err(-32602, "invalid params: expected an object")

    if method == "initialize":
        return ok({"protocolVersion": PROTOCOL,
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": SERVER_NAME,
                                  "version": SERVER_VERSION}})
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": mcp_tools()})
    if method == "resources/list":
        return ok({"resources": []})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return err(-32602, "arguments must be an object")
        try:
            if name in _ENGINE_DISPATCH:
                result = _ENGINE_DISPATCH[name](args)
                return ok({"content": [{"type": "text",
                                        "text": json.dumps(
                                            result, ensure_ascii=False,
                                            default=str)}],
                           "structuredContent": result,
                           "isError": False})
            ctl = _session(args.get("session"))
            return ok(_records().call(ctl, name, args))
        except Exception as exc:  # noqa: BLE001 - the wire never carries a traceback
            return ok({"content": [{"type": "text", "text": str(exc)}],
                       "isError": True})
    return err(-32601, "unknown method %r" % method)


def serve(stdin=None, stdout=None):
    src = stdin or sys.stdin
    dst = stdout or sys.stdout

    def write(obj):
        dst.write(json.dumps(_wire_safe(obj), ensure_ascii=False,
                             default=str) + "\n")
        dst.flush()

    while True:
        try:
            line = src.readline(MAX_LINE + 1)
        except UnicodeDecodeError:
            # An invalid UTF-8 line cannot be a request; the stream is in text
            # mode and may not resynchronise, so say so and stop reading it.
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700,
                             "message": "parse error: input is not UTF-8"}})
            return
        if not line:
            return
        if len(line) > MAX_LINE:
            # Drop the rest of this line rather than keeping it in memory.
            while line and not line.endswith("\n"):
                try:
                    line = src.readline(MAX_LINE + 1)
                except UnicodeDecodeError:
                    line = ""
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32600,
                             "message": "request line longer than %d "
                                        "characters" % MAX_LINE}})
            continue
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line, parse_constant=_reject_constant)
        except ValueError:
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "parse error"}})
            continue
        try:
            res = dispatch(req)
        except Exception as exc:  # noqa: BLE001 - one request never ends the server
            res = {"jsonrpc": "2.0",
                   "id": req.get("id") if isinstance(req, dict) else None,
                   "error": {"code": -32603,
                             "message": "internal error: %s"
                                        % type(exc).__name__}}
        if res is None:
            continue
        # A notification is a *valid* request without an id: it never gets an
        # answer. An object with no method at all is an invalid request, and
        # JSON-RPC answers those with id null even though no id was sent.
        notification = (isinstance(req, dict) and "id" not in req
                        and isinstance(req.get("method"), str)
                        and bool(req.get("method")))
        if notification:
            continue
        write(res)


def _selftest():
    fails = 0
    for name, args in (("expenses", {"action": "create", "item": "coffee",
                                     "amount": 3.5}),
                       ("expenses", {"action": "query"}),
                       ("shopping", {"action": "create", "item": "milk"}),
                       ("facts", {"action": "create", "title": "wifi",
                                  "value": "net5"})):
        got = _records().call(_session(None), name, args)
        body = got["content"][0]["text"]
        flag = "ok " if not got["isError"] else "ERR"
        if got["isError"]:
            fails += 1
        print("%s %-9s %-28s %s" % (flag, name, json.dumps(args), body[:90]))
    turn = tool_handle({"text": "what is on my shopping list"})
    print("ok  turn      handle                         %s"
          % json.dumps(turn)[:90])
    print("\n%d failure(s)" % fails)
    return 1 if fails else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="the rebar tools over MCP")
    ap.add_argument("--list", action="store_true",
                    help="print the MCP tool list and exit")
    ap.add_argument("--selftest", action="store_true",
                    help="round-trip a few records and one turn")
    ns = ap.parse_args(argv)
    if ns.list:
        print(json.dumps({"tools": mcp_tools()}, indent=2))
        return 0
    if ns.selftest:
        return _selftest()
    # stdout is the wire: anything the engine prints goes to stderr instead
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    # A byte that is not UTF-8 is a client bug, not a reason to end the
    # session: decode it to U+FFFD so the line fails as a JSON parse error and
    # the next line is still served.
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    serve(stdout=proto)
    return 0


if __name__ == "__main__":
    sys.exit(main())
