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
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import uuid

from . import paths as _paths
from .orgs import org_of_workspace
from tools import chart_tool

# The server owns the shipped contract: point the rules layer at its registry

from rebar_mcp_server.server_control import (
    _jsonable,
    _session,
    _session_arg,
)

from rebar_mcp_server.server_state import (
    MAX_DEPTH,
    MAX_LINE,
    PROTOCOL,
    SERVER_NAME,
    SERVER_VERSION,
)

from rebar_mcp_server.server_tools import (
    _ENGINE_DISPATCH,
    tool_handle,
)

from rebar_mcp_server.server_wire import (
    _records,
    _reject_constant,
    _too_deep,
    _wire_safe,
    mcp_tools,
)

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
                # The result is encoded twice - once here into the text
                # content, once by the wire - so both encodings must agree on
                # what a value JSON does not have becomes. With str() here, a
                # set arrived as "set()" inside the text even when the outer
                # encoding could have written it as a list.
                shaped = _jsonable(result)
                return ok({"content": [{"type": "text",
                                        "text": json.dumps(
                                            shaped, ensure_ascii=False)}],
                           "structuredContent": shaped,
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
            from core_py import rebar_access as _ra
            text = ("%s: %s" % (type(exc).__name__, exc)
                    if str(exc) else type(exc).__name__)
            # The proxy restores AccessDenied by its marker; the note is the
            # only part that names the capability, so it travels too.
            if isinstance(exc, _ra.AccessDenied) and exc.note:
                text += ": %s" % exc.note
            return ok({"content": [{"type": "text", "text": text}],
                       "isError": True})
    return err(-32601, "unknown method %r" % method)


def serve(stdin=None, stdout=None):
    src = stdin or sys.stdin
    dst = stdout or sys.stdout

    def wire_default(value):
        """What the encoder does with a value JSON does not have.

        A set used to fall through to str(), so a method returning
        {'notes.md'} arrived at the client as the STRING "{'notes.md'}":
        truthy even when empty ("set()"), uniterable as the names it holds,
        and the docs-forget suite read a cleared exclusion set as still
        holding a file. A set has a JSON shape - a list, since order is not
        part of its meaning - so it gets that instead of its repr.
        """
        if isinstance(value, (set, frozenset)):
            return sorted(value, key=repr)
        return str(value)

    def write(obj):
        dst.write(json.dumps(_wire_safe(obj), ensure_ascii=False,
                             default=wire_default) + "\n")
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
