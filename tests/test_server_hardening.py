#!/usr/bin/env python3
"""The MCP stdio surface refuses hostile shapes instead of dying on them.

A tool server is a process a client talks to over a pipe. Three properties
are checked here, all of them about input that is not a well-formed request:

  1. a session user id is one workspace component - ".." cannot put the
     session's data outside the root;
  2. a JSON-RPC message that is not an object, or whose params are not an
     object, gets an error response instead of an exception;
  3. one oversized line is refused and the server keeps serving the next
     request (the byte cap is what stops a line with no newline from growing
     the process until it swaps).
"""
import io
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from rebar_mcp_server import server  # noqa: E402

fails = 0


def gate(name, cond, detail=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(detail)[:160]))
    if not cond:
        fails += 1


root = tempfile.mkdtemp(prefix="rebar_mcp_hardening_")
outside = "/var/tmp/escaped_" + os.path.basename(root)
try:
    hostile = ["../../../../var/tmp/escaped", "..", ".",
               "a" + os.sep + "b"]
    if os.altsep:
        hostile.append("a" + os.altsep + "b")
    for uid in hostile:
        r = server.dispatch({
            "jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "rebar_open_session",
                       "arguments": {"user": uid, "data": root}}})
        text = (r.get("result") or {}).get("content", [{}])[0].get("text", "")
        gate("session user %r is refused" % uid,
             (r.get("result") or {}).get("isError") is True
             and "invalid user" in text, text)
    gate("nothing was created outside the root",
         not os.path.isdir(outside),
         outside)

    # An absent user is the documented default workspace, not a hostile id.
    r = server.dispatch({
        "jsonrpc": "2.0", "id": 9, "method": "tools/call",
        "params": {"name": "rebar_open_session",
                   "arguments": {"data": root}}})
    gate("an absent user opens the default workspace",
         (r.get("result") or {}).get("isError") is False
         and os.path.isdir(os.path.join(root, "users", "default")), r)

    good = server.dispatch({
        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
        "params": {"name": "rebar_open_session",
                   "arguments": {"user": "alice", "data": root}}})
    gate("a plain user id still opens a session",
         (good.get("result") or {}).get("isError") is False,
         good)
    gate("the plain session is under users/",
         os.path.isdir(os.path.join(root, "users", "alice")),
         os.listdir(root))

    r = server.dispatch([1, 2])
    gate("a JSON array is a request error, not a crash",
         r.get("error", {}).get("code") == -32600, r)
    r = server.dispatch({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                         "params": [1, 2]})
    gate("list params are a params error",
         r.get("error", {}).get("code") == -32602, r)

    r = server.dispatch({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": "rebar_handle",
                   "arguments": {"text": "hi", "files": [1]}}})
    gate("a malformed files entry is refused",
         (r.get("result") or {}).get("isError") is True, r)

    # A session argument must not replace a policy the deployment configured.
    deny = os.path.join(root, "deny.json")
    with open(deny, "w") as fh:
        json.dump({"*": {"deny": ["*"]}}, fh)
    old = os.environ.get("REBAR_POLICY_FILE")
    os.environ["REBAR_POLICY_FILE"] = deny
    try:
        r = server.dispatch({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "rebar_open_session",
                       "arguments": {"user": "bob", "data": root,
                                     "policy": {"__rebar_policy__": "open"}}}})
        sid = ((r.get("result") or {}).get("structuredContent") or {}).get(
            "session")
        gate("the session opened", bool(sid), r)
        r = server.dispatch({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "rebar_handle",
                       "arguments": {"session": sid,
                                     "text": "add milk to my shopping list"}}})
        text = (((r.get("result") or {}).get("structuredContent") or {})
                .get("reason") or "")
        gate("a session cannot replace the deployment policy",
             text == "access_denied",
             (r.get("result") or {}).get("content"))
        server.dispatch({
            "jsonrpc": "2.0", "id": 8, "method": "tools/call",
            "params": {"name": "rebar_close_session",
                       "arguments": {"session": sid}}})
    finally:
        if old is None:
            os.environ.pop("REBAR_POLICY_FILE", None)
        else:
            os.environ["REBAR_POLICY_FILE"] = old

    # one line past the cap, then a valid request on the next line
    cap = server.MAX_LINE
    src = io.StringIO("x" * (cap + 10) + "\n"
                      + json.dumps({"jsonrpc": "2.0", "id": 5,
                                    "method": "initialize"}) + "\n")
    dst = io.StringIO()
    server.serve(stdin=src, stdout=dst)
    lines = [json.loads(ln) for ln in dst.getvalue().splitlines() if ln]
    gate("an oversized line is refused",
         lines and lines[0].get("error", {}).get("code") == -32600
         and "longer than" in lines[0]["error"]["message"], lines[:1])
    gate("the next request after it is still served",
         len(lines) > 1 and lines[1].get("result", {}).get("protocolVersion"),
         lines[1:])
finally:
    import shutil
    shutil.rmtree(root, ignore_errors=True)

print("MCP-SERVER-HARDENING %s" % ("OK" if not fails else "FAILED %d" % fails))
sys.exit(1 if fails else 0)
