#!/usr/bin/env python3
"""The MCP server as a shared stdio endpoint: sessions are capabilities.

Strict mode is what the rebar engine's MCP client turns on. A caller must
prove it started the server, a session is an unguessable id plus a token, the
workspace must be one this process serves, and the generic engine surface is
an allowlist.

Run: python3 tests/test_mcp_strict.py
Needs the rebar checkout for core_py (REBAR_HOME, else sibling ../rebar).
Hermetic: temp data roots, REBAR_TOTEM=0, no network.
"""
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
BASE = tempfile.mkdtemp(prefix="mcp_strict_")
DATA = os.path.join(BASE, "data")

env = os.environ.copy()
env["REBAR_MCP_HOME"] = ROOT
env["REBAR_TOTEM"] = "0"
env["REBAR_DATA_ROOT"] = DATA
env["REBAR_MCP_STRICT"] = "1"
env["REBAR_MCP_CALLER_TOKEN"] = "caller-secret"
parts = [ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")]
if env.get("PYTHONPATH"):
    parts.append(env["PYTHONPATH"])
env["PYTHONPATH"] = os.pathsep.join(parts)

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-62s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:160]), flush=True)
    if not cond:
        FAIL += 1


class Mcp:
    def __init__(self, extra_env=None):
        child_env = dict(env)
        child_env.update(extra_env or {})
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "rebar_mcp_server.server"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=child_env, text=True, bufsize=1)
        self.n = 0

    def rpc(self, method, params=None):
        self.n += 1
        self.proc.stdin.write(json.dumps(
            {"jsonrpc": "2.0", "id": self.n, "method": method,
             "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("server exited")
            msg = json.loads(line)
            if msg.get("id") == self.n:
                return msg

    def tool(self, tool_name, **arguments):
        result = self.rpc("tools/call", {"name": tool_name,
                                        "arguments": arguments})["result"]
        return result

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


def body(result):
    return (result.get("content") or [{}])[0].get("text", "")


def structured(result):
    return result.get("structuredContent") or {}


mcp = Mcp()
try:
    mcp.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                           "clientInfo": {"name": "strict-test", "version": "0"}})

    got = mcp.tool("rebar_open_session", user="alice", data=DATA)
    gate("an open without the caller token is refused", got["isError"],
         body(got))

    got = mcp.tool("rebar_open_session", user="alice", data=DATA,
                   caller_token="wrong")
    gate("an open with a wrong caller token is refused", got["isError"],
         body(got))

    got = mcp.tool("rebar_open_session", user="alice", data=DATA,
                   caller_token="caller-secret")
    opened = structured(got)
    sid, stoken = opened.get("session"), opened.get("session_token")
    gate("a proven caller gets a session and its capability token",
         not got["isError"] and bool(sid) and bool(stoken), opened)

    got = mcp.tool("rebar_handle", text="add milk to my shopping list",
                   session=sid)
    gate("a session id without its token is refused", got["isError"], body(got))

    got = mcp.tool("rebar_handle", text="add milk to my shopping list",
                   session=sid, session_token="not-the-token")
    gate("a session id with a wrong token is refused", got["isError"], body(got))

    got = mcp.tool("rebar_handle", text="add milk to my shopping list",
                   session=sid, session_token=stoken)
    gate("the owner of the session can use it", not got["isError"], body(got))

    got = mcp.tool("rebar_engine_call", session=sid, session_token=stoken,
                   method="do_create", args=["shopping", {"item": "raw"}])
    gate("a raw write is refused outside a confirmation turn",
         got["isError"] and "confirmation turn" in body(got), body(got))

    served = os.path.join(DATA, "upload-note.txt")
    with open(served, "w", encoding="utf-8") as fh:
        fh.write("hello from the served root")
    got = mcp.tool("rebar_handle", text="read that file", session=sid,
                   session_token=stoken,
                   files=[["upload-note.txt", served]])
    gate("a file inside the served roots is accepted",
         not got["isError"], body(got))
    gate("its contents are read back",
         "hello from the served root" in json.dumps(structured(got)),
         body(got))

    got = mcp.tool("rebar_handle", text="read that file", session=sid,
                   session_token=stoken,
                   files=[["hostname", "/etc/hostname"]])
    gate("a file outside the served roots is refused",
         got["isError"] and "outside" in body(got), body(got))

    got = mcp.tool("rebar_handle", text="read that file", session=sid,
                   session_token=stoken,
                   files=[["../escape.txt", served]])
    gate("a path-shaped file name is refused",
         got["isError"] and "plain name" in body(got), body(got))

    got = mcp.tool("rebar_close_session", session=sid)
    gate("a session cannot be closed without its token", got["isError"], body(got))
    got = mcp.tool("rebar_handle", text="show my shopping list",
                   session=sid, session_token=stoken)
    gate("the session still works after the failed close", not got["isError"],
         body(got))

    got = mcp.tool("rebar_open_session", user="alice",
                   data=os.path.join(DATA, "users", "bob"),
                   caller_token="caller-secret")
    gate("a session cannot name one user and open another's workspace",
         got["isError"] and "another user" in body(got), body(got))

    got = mcp.tool("rebar_open_session", user="alice", data="/etc",
                   caller_token="caller-secret")
    gate("a data root outside the served roots is refused",
         got["isError"] and "outside" in body(got), body(got))

    got = mcp.tool("rebar_open_session", user="alice", data=DATA,
                   registry_file="/etc/passwd",
                   caller_token="caller-secret")
    gate("an arbitrary registry file is refused",
         got["isError"] and "registry" in body(got), body(got))

    got = mcp.tool("rebar_engine_attr", session=sid, session_token=stoken,
                   name="_lock")
    gate("a non-allowlisted attribute is refused",
         got["isError"] and "allowlist" in body(got), body(got))

    got = mcp.tool("rebar_engine_call", session=sid, session_token=stoken,
                   method="_pending_write_all", args=[])
    gate("a non-allowlisted method is refused",
         got["isError"] and "allowlist" in body(got), body(got))

    got = mcp.tool("rebar_engine_call", session=sid, session_token=stoken,
                   method="register_tool", args=[])
    gate("a process-wide registry method is off by default",
         got["isError"] and "allowlist" in body(got), body(got))

    got = mcp.tool("rebar_engine_call", session=sid, session_token=stoken,
                   method="consolidate")
    gate("cross-user aggregation is refused",
         got["isError"] and "aggregates" in body(got), body(got))

    got = mcp.tool("rebar_engine_attr", session=sid, session_token=stoken,
                   name="REG")
    gate("the process-wide registry path is off by default",
         got["isError"] and "allowlist" in body(got), body(got))

    got = mcp.tool("rebar_engine_attr", session=sid, session_token=stoken,
                   name="data")
    gate("the workspace path stays readable (the dashboard needs it)",
         not got["isError"] and structured(got).get("kind") == "value",
         structured(got))

    got = mcp.tool("rebar_engine_class", session=sid, session_token=stoken,
                   name="__init__")
    gate("a dunder class attribute is refused", got["isError"], body(got))
finally:
    mcp.close()

relaxed = Mcp({"REBAR_MCP_ALLOW_RAW_WRITES": "1"})
try:
    relaxed.rpc("initialize", {"protocolVersion": "2025-06-18",
                               "capabilities": {},
                               "clientInfo": {"name": "strict-test", "version": "0"}})
    opened = structured(relaxed.tool(
        "rebar_open_session", user="raw", data=os.path.join(DATA, "raw"),
        caller_token="caller-secret"))
    rsid, rstoken = opened.get("session"), opened.get("session_token")
    got = relaxed.tool("rebar_engine_call", session=rsid,
                       session_token=rstoken, method="do_create",
                       args=["shopping", {"item": "raw"}])
    gate("the background proxy can opt in to raw writes",
         not got["isError"], body(got))
finally:
    relaxed.close()

print("\n%d gate(s) failed" % FAIL)
sys.exit(1 if FAIL else 0)
