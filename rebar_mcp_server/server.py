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
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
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


def _flag(name):
    return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no")


# Strict mode is what the rebar engine's own MCP client turns on: a session is
# then a capability (unguessable id + token), opened by the process that holds
# the caller token, in a workspace this server was configured to serve. The
# defaults stay permissive for a lone local caller that spawned the server
# itself (tests, `--selftest`, a single-user tool run).
STRICT = _flag("REBAR_MCP_STRICT")
CALLER_TOKEN = os.environ.get("REBAR_MCP_CALLER_TOKEN", "")
_USER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")


def _allowed_roots():
    """Data roots a strict session may open, from the process's own config."""
    roots = []
    for name in ("REBAR_DATA_ROOT", "REBAR_TOOL_DATA"):
        value = os.environ.get(name)
        if value:
            roots.append(value)
    roots.append(_paths.data_root())
    # Scratch workspaces (a test, a bench) are normal local use; the layout
    # check below still keeps one user out of another's users/<name> tree.
    roots.append(tempfile.gettempdir())
    extra = os.environ.get("REBAR_MCP_ALLOWED_ROOTS", "")
    roots.extend(part for part in extra.split(os.pathsep) if part)
    out = []
    for root in roots:
        real = os.path.realpath(os.path.abspath(root))
        if real not in out:
            out.append(real)
    return out


def _inside(path, roots):
    real = os.path.realpath(os.path.abspath(path))
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root:
                return real
        except ValueError:
            continue
    return None


def _check_caller(caller_token):
    """Whether the caller proved it is the process this server was started by."""
    if not CALLER_TOKEN:
        return True
    given = caller_token if isinstance(caller_token, str) else ""
    try:
        return hmac.compare_digest(given, CALLER_TOKEN)
    except TypeError:
        return False


def _check_open(cfg):
    """Validate one session's workspace before a controller is built for it."""
    user = cfg.get("user") or "default"
    if not isinstance(user, str) or not _USER_NAME.match(user) or user in (".", ".."):
        raise ValueError("user must be a plain workspace name")
    allowed_users = {part for part in os.environ.get(
        "REBAR_MCP_ALLOWED_USERS", "").split(",") if part}
    if allowed_users and user not in allowed_users:
        raise ValueError("user %r is not served by this process" % user)
    data = cfg.get("data")
    if data is not None:
        if not isinstance(data, str) or not data:
            raise ValueError("data must be a directory path")
        roots = _allowed_roots()
        real = _inside(data, roots)
        if real is None:
            raise ValueError(
                "data root is outside the roots this process serves")
        # The multi-user layout is <root>/users/<name>: a session may not name
        # one user and open another's directory.
        parent = os.path.dirname(real)
        if os.path.basename(parent) == "users" \
                and os.path.basename(real) != user:
            raise ValueError(
                "data root belongs to another user than the session names")
    reg_file = cfg.get("registry_file")
    if reg_file:
        if not isinstance(reg_file, str):
            raise ValueError("registry_file must be a path")
        allowed = (os.environ.get("REBAR_MCP_ALLOWED_REGISTRY", "")
                   .split(os.pathsep))
        startup = _STARTUP_REGISTRY or os.path.realpath(os.path.abspath(
            os.environ.get("REBAR_REGISTRY_FILE") or _paths.registry_path()))
        target = os.path.realpath(os.path.abspath(reg_file))
        if target != os.path.realpath(startup) and target not in {
                os.path.realpath(p) for p in allowed if p}:
            raise ValueError(
                "registry_file is not this process's registry")
# One JSON-RPC message is one line; a client that never sends a newline must
# not be able to make the server hold an unbounded string.
MAX_REQUEST_LINE = 8 * 1024 * 1024
# The registry this process started with. A session may name another file for
# its own engine, but must not redirect the registry every other session reads.
_STARTUP_REGISTRY = None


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
    global _STARTUP_REGISTRY
    if _STARTUP_REGISTRY is None:
        _STARTUP_REGISTRY = os.path.abspath(_shared.REG)
    reg_file = cfg.get("registry_file")
    if reg_file and os.path.abspath(reg_file) != _STARTUP_REGISTRY:
        # The caller named a registry other than this process's own (tests,
        # benches). Load it as this session's document instead of assigning
        # the shared path: the assignment used to redirect every session in
        # the process, so one caller's registry answered another's tools/list.
        # An injected registry is read-only for runtime registration, which is
        # the contract such a registry already had.
        with open(reg_file, encoding="utf-8") as fh:
            cfg = {**cfg, "registry": json.load(fh), "registry_file": None}
    policy = cfg.get("policy")
    if cfg.get("policy_env"):
        # A policy object cannot cross the MCP wire; the server child inherits
        # the same REBAR_POLICY/REBAR_POLICY_FILE environment, so load it here
        # instead of letting SafePolicy fail closed on a repr string.
        from core_py import rebar_access
        policy = rebar_access.load_policy()
    elif policy is not None:
        # the client sent the policy's own JSON spec (AccessPolicy.to_spec)
        from core_py import rebar_access
        policy = rebar_access.policy_from_spec(policy)
    # turn hooks are callables too; REBAR_HOOKS is the one form both
    # processes can read, so the server loads its own copy from it
    from core_py.hooks import load_hooks
    return engine.ToolCtl(
        user=cfg.get("user") or "default",
        data=cfg.get("data"),
        registry=cfg.get("registry"),
        policy=policy,
        hooks=load_hooks(),
        hooks_raise=bool(cfg.get("hooks_raise", True)),
    )


def _open(cfg):
    if STRICT:
        _check_open(cfg)
    ctl = _controller(cfg or {})
    sid = uuid.uuid4().hex
    _SESSIONS[sid] = {"ctl": ctl, "token": secrets.token_urlsafe(32)}
    _ORDER.append(sid)
    while len(_ORDER) > _MAX_SESSIONS:
        old = _ORDER.pop(0)
        _SESSIONS.pop(old, None)
    return {"session": sid, "session_token": _SESSIONS[sid]["token"]}


_DEFAULT = {}


def _workspace_root(ctl):
    """The data root a session's controller works in."""
    return os.path.dirname(os.path.dirname(os.path.abspath(ctl.data)))


def _default_is_ambiguous():
    """Whether a sessionless call could reach a workspace it does not name.

    _DEFAULT is the process's own default workspace. Once a session exists
    for another user or another data root, "no session" no longer means what
    the caller was just talking to, and guessing is the one answer that can
    cross a workspace boundary. In a single-workspace process every session
    agrees with the default and the fallback stays exactly as it was.
    """
    default_root = os.path.abspath(_paths.data_root())
    for record in list(_SESSIONS.values()):
        ctl = record["ctl"]
        if (getattr(ctl, "user", "default") != "default"
                or _workspace_root(ctl) != default_root):
            return True
    return False


def _session(sid, token=None):
    if sid is None:
        if STRICT:
            raise KeyError("a session is required")
        if _default_is_ambiguous():
            raise KeyError(
                "no session given: this server holds sessions for other "
                "workspaces, so pass the session you mean")
        if "ctl" not in _DEFAULT:
            _DEFAULT["ctl"] = _controller({})
        return _DEFAULT["ctl"]
    record = _SESSIONS.get(sid) if isinstance(sid, str) else None
    if record is None:
        raise KeyError("unknown session %r (it was closed or evicted)" % sid)
    expected = record.get("token")
    given = token if isinstance(token, str) else ""
    if expected and STRICT:
        try:
            ok = hmac.compare_digest(given, expected)
        except TypeError:
            ok = False
        if not ok:
            raise KeyError("unknown session %r (it was closed or evicted)" % sid)
    return record["ctl"]


def _session_arg(args):
    """The controller a tool call names, with its capability token."""
    return _session(args.get("session"), args.get("session_token"))


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        # order is not part of a set's meaning; a stable list is what crosses
        return sorted((_jsonable(v) for v in value), key=repr)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _result(value):
    # the wire's own json.dumps(default=str) normalises on the way out; doing
    # it here too was a second encode+decode of every answer
    return value


# --- the engine surface -----------------------------------------------------

def tool_handle(args):
    ctl = _session_arg(args)
    kw = {k: v for k, v in args.items()
          if k not in ("text", "session", "session_token")}
    files = kw.get("files")
    if files is not None:
        kw["files"] = [(f[0], f[1]) if isinstance(f, (list, tuple)) else f
                       for f in files]
    return _result(ctl.handle(args.get("text") or "", **kw))


def tool_open(args):
    if not _check_caller(args.get("caller_token")):
        raise ValueError("this server was not started by the caller")
    return _open(args)


def tool_close(args):
    sid = args.get("session")
    _session(sid, args.get("session_token"))
    _SESSIONS.pop(sid, None)
    if sid in _ORDER:
        _ORDER.remove(sid)
    return {"closed": sid}


# In strict mode the generic engine surface is an allowlist, not "anything
# getattr finds": a shared caller must not be able to reach process-global
# state or another workspace through a method name. The lists are the names
# the rebar engine actually uses; a deployment extends them with the env
# variables instead of opening the whole class.
_METHOD_ALLOW = frozenset({
    "handle", "route", "do_create", "do_edit", "do_delete", "record_turn",
    "forget_learning", "reconcile_goal", "run_due_jobs", "ensure_record_hook",
    "capabilities", "pending", "get", "stats", "recent_rows", "feed",
    "resolve_referent", "subject_from_result", "compact_preamble",
    "merge_turns", "ex_date", "ex_time", "_load", "_save", "_read",
    "_mark_write", "_settings_load", "_settings_save", "_settings_path", "_learn_get",
    "_turn_scope", "_auto_web", "_mcp_host", "_mcp_host_delta", "_mcp_plan",
    "_authorize", "_host_execute", "_result_text",
})
_ATTR_ALLOW = frozenset({
    "tools", "user", "data", "docs", "plan", "registry", "REG",
    "last_route_info", "learned_repairs", "REPAIR_LIMIT", "JOIN_STOP",
    "DOCS_MAX_FILES", "JOBS_MAX_PER_USER",
}) | _METHOD_ALLOW
_CLASS_ALLOW = frozenset({"decision_key"})


def _allowed(name, builtin, env_name):
    if not STRICT:
        return True
    extra = {part.strip() for part in os.environ.get(env_name, "").split(",")
             if part.strip()}
    return name in builtin or name in extra


def tool_call(args):
    ctl = _session_arg(args)
    method = args.get("method")
    if not isinstance(method, str) or not method or method.startswith("__"):
        raise ValueError("method must be a plain name")
    if not _allowed(method, _METHOD_ALLOW, "REBAR_MCP_METHOD_ALLOW"):
        raise ValueError("method %r is not on this server's allowlist" % method)
    fn = getattr(ctl, method)
    out = fn(*_args(args.get("args")), **_kwargs(args.get("kwargs")))
    return _result(out)


def tool_attr(args):
    ctl = _session_arg(args)
    name = args.get("name")
    if not isinstance(name, str) or not name or name.startswith("__"):
        raise ValueError("name must be a plain attribute")
    if not _allowed(name, _ATTR_ALLOW, "REBAR_MCP_ATTR_ALLOW"):
        raise ValueError("attribute %r is not on this server's allowlist" % name)
    value = getattr(ctl, name)
    if callable(value):
        return {"kind": "method"}
    return {"kind": "value", "value": _jsonable(value)}


def tool_class(args):
    ctl = _session_arg(args)
    name = args.get("name")
    if not isinstance(name, str) or not name or name.startswith("__"):
        raise ValueError("name must be a plain class attribute")
    if not _allowed(name, _CLASS_ALLOW, "REBAR_MCP_CLASS_ALLOW"):
        raise ValueError("class attribute %r is not on this server's allowlist" % name)
    value = getattr(type(ctl), name)
    if callable(value):
        value = value(*_args(args.get("args")), **_kwargs(args.get("kwargs")))
    return _jsonable(value)


def tool_list_tools(args):
    ctl = _session_arg(args)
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
                "session_token": {"type": "string",
                                  "description": "the capability returned when the session opened"},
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
                "policy": {"type": "object",
                           "description": ("a policy spec: RBAC rules, "
                                           "{rules}, {file} or "
                                           "{module, factory}")},
                "caller_token": {"type": "string",
                                 "description": "the token this server was started with"},
            },
        },
    },
    {
        "name": "rebar_close_session",
        "description": "Close an engine session opened with rebar_open_session.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "session_token": {"type": "string"}}, "required": ["session"]},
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
                "session_token": {"type": "string"},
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
            "session_token": {"type": "string"},
            "name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "name": "rebar_engine_class",
        "description": "Read or call one class-level engine attribute.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "session_token": {"type": "string"},
            "name": {"type": "string"},
            "args": {"type": "array"},
            "kwargs": {"type": "object"}}, "required": ["name"]},
    },
    {
        "name": "rebar_list_tools",
        "description": "The registered record tools with keywords and nouns.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "session_token": {"type": "string"}}},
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

def dispatch(req, default_registry=None):
    """One JSON-RPC request in, one response out (None for a notification)."""
    if not isinstance(req, dict):
        # A JSON array is a batch; this wire answers one object at a time, and
        # treating the array as a request used to raise AttributeError and end
        # the process.
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600,
                          "message": "invalid request: expected one JSON object"}}
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params")
    if params is None:
        params = {}
    if not isinstance(method, str):
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32600,
                          "message": "invalid request: method must be a string"}}
    if not isinstance(params, dict):
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": -32602,
                          "message": "invalid params: expected an object"}}

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code, msg):
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": code, "message": msg}}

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
            ctl = _session_arg(args)
            call_args = {k: v for k, v in args.items()
                         if k not in ("session", "session_token")}
            return ok(_records().call(ctl, name, call_args))
        except Exception as exc:  # noqa: BLE001 - the wire never carries a traceback
            # Keep the exception's own name in the text: over the wire the
            # class is all a client has to tell a JSON parse failure in one
            # workspace from any other refusal, and a log that says only
            # "Expecting property name..." hides which.
            text = ("%s: %s" % (type(exc).__name__, exc)
                    if str(exc) else type(exc).__name__)
            return ok({"content": [{"type": "text", "text": text}],
                       "isError": True})
    return err(-32601, "unknown method %r" % method)


def serve(stdin=None, stdout=None):
    src = stdin or sys.stdin
    dst = stdout or sys.stdout

    def write(message):
        dst.write(json.dumps(message, ensure_ascii=False, default=str) + "\n")
        dst.flush()

    readline = getattr(src, "readline", None)
    lines = (src if readline is None else
             iter(lambda: readline(MAX_REQUEST_LINE + 1), ""))
    for line in lines:
        if len(line) > MAX_REQUEST_LINE:
            # Discard the rest of the oversized line, then say why it was
            # refused. Draining keeps the next message aligned with its line.
            while line and not line.endswith("\n"):
                line = readline(MAX_REQUEST_LINE) if readline is not None else ""
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32600,
                             "message": "request line too large (limit %d bytes)"
                                        % MAX_REQUEST_LINE}})
            continue
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "parse error"}})
            continue
        try:
            res = dispatch(req)
        except Exception as exc:  # noqa: BLE001 - one bad request never ends the wire
            sys.stderr.write("rebar mcp dispatch failed: %s\n" % exc)
            res = {"jsonrpc": "2.0",
                   "id": req.get("id") if isinstance(req, dict) else None,
                   "error": {"code": -32603, "message": "internal error"}}
        if res is not None:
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
    serve(stdout=proto)
    return 0


if __name__ == "__main__":
    sys.exit(main())
