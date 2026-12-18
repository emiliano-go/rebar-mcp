#!/usr/bin/env python3
"""Security regressions for the REBAR MCP surface.

Three boundaries are pinned here:

  1. a user id is one directory name - `rebar_open_session` cannot name a
     path that puts a workspace (and its 0700 chmod) outside the data root;
  2. one malformed JSON-RPC line (params that are not an object, a batch
     array, an oversized line) is answered with an error, not a dead server;
  3. a valid session still round-trips a record after those refusals.

Run: python3 tests/test_mcp_security.py
Needs the rebar checkout for the core_py rules layer (REBAR_HOME, else the
sibling ../rebar). Hermetic: temp data roots, REBAR_TOTEM=0.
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

env = os.environ.copy()
env["REBAR_MCP_HOME"] = ROOT
env["REBAR_TOTEM"] = "0"
parts = [ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")]
if env.get("PYTHONPATH"):
    parts.append(env["PYTHONPATH"])
env["PYTHONPATH"] = os.pathsep.join(parts)

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-58s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:160]), flush=True)
    if not cond:
        FAIL += 1


# --- 1. the user id is a directory name, not a path -------------------------
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(REBAR_HOME, "tool_system"))
sys.path.insert(0, REBAR_HOME)
from rebar_mcp_server import engine  # noqa: E402

root = tempfile.mkdtemp(prefix="mcp_security_")
outside = os.path.join(root, "escape")
bad_ids = ["../escape", "..", ".", "/etc", "a/b", "", "x\x00y"]
if os.altsep:
    bad_ids.append("a" + os.altsep + "b")
for bad in bad_ids:
    try:
        engine.ToolCtl(user=bad, data=root)
        refused = False
    except ValueError:
        refused = True
    gate("user id %r is refused" % (bad,), refused)
gate("no workspace was made outside users/",
     not os.path.exists(outside))
ok = engine.ToolCtl(user="alice", data=root)
gate("a plain user id still opens", os.path.isdir(ok.data),
     ok.data)
gate("its workspace is under users/",
     os.path.dirname(ok.data) == os.path.join(root, "users"))


# --- 2. malformed JSON-RPC is answered, not fatal ---------------------------
class Mcp:
    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "rebar_mcp_server.server"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, env=env, text=True, bufsize=1)
        self.n = 0
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "security", "version": "0"}})

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def send_raw(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()

    def read(self):
        line = self.proc.stdout.readline()
        if not line:
            raise SystemExit("the MCP server exited")
        return json.loads(line)

    def request(self, method, params):
        self.n += 1
        rid = self.n
        self.send({"jsonrpc": "2.0", "id": rid, "method": method,
                   "params": params})
        while True:
            msg = self.read()
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(msg["error"])
                return msg.get("result") or {}

    def ping(self):
        return self.request("ping", {})

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


m = Mcp()
m.send({"jsonrpc": "2.0", "id": 100, "method": "tools/call",
        "params": [1]})
answer = m.read()
gate("non-object params answer an error",
     answer.get("id") == 100 and answer.get("error", {}).get("code") == -32602,
     answer)
gate("the server survives non-object params", m.ping() == {})

m.send_raw(json.dumps([{"jsonrpc": "2.0", "id": 101, "method": "ping"}]))
answer = m.read()
gate("a batch array answers an error", "error" in answer, answer)
gate("the server survives a batch array", m.ping() == {})

m.send_raw("[" * 20000 + "]" * 20000)
answer = m.read()
gate("deeply nested JSON answers an error", "error" in answer, answer)
gate("the server survives deeply nested JSON", m.ping() == {})

from rebar_mcp_server.server import MAX_REQUEST_LINE  # noqa: E402
m.send_raw("x" * (MAX_REQUEST_LINE + 10))
answer = m.read()
gate("an oversized line answers an error", "error" in answer, answer)
gate("the server survives an oversized line", m.ping() == {})

# --- 3. a valid session still works -----------------------------------------
DATA = tempfile.mkdtemp(prefix="mcp_security_data_")
sid = m.request("tools/call", {
    "name": "rebar_open_session",
    "arguments": {"user": "alice", "data": DATA}})["structuredContent"]["session"]
res = m.request("tools/call", {
    "name": "rebar_handle",
    "arguments": {"text": "add milk to my shopping list", "session": sid}})
gate("a record still round-trips after the refusals",
     not res.get("isError") and
     res.get("structuredContent", {}).get("status") == "done",
     res.get("structuredContent"))

# --- 4. a session's registry stays that session's registry ------------------
REGISTRY = json.load(open(os.path.join(ROOT, "tools_registry.json"),
                          encoding="utf-8"))
REGISTRY["tools"] = [t for t in REGISTRY["tools"] if t["name"] != "shopping"]
custom = os.path.join(DATA, "custom_registry.json")
with open(custom, "w", encoding="utf-8") as fh:
    json.dump(REGISTRY, fh)


def open_session(user, **extra):
    return m.request("tools/call", {
        "name": "rebar_open_session",
        "arguments": {"user": user, "data": DATA, **extra}})[
        "structuredContent"]["session"]


def tool_names(session):
    return set(m.request("tools/call", {
        "name": "rebar_list_tools",
        "arguments": {"session": session}})[
        "structuredContent"]["tools"])


alice = open_session("alice", registry_file=custom)
bob = open_session("bob")
gate("the custom registry serves the session that named it",
     "shopping" not in tool_names(alice))
gate("another session keeps the shipped registry",
     "shopping" in tool_names(bob))
m.close()

print("\nMCP-SECURITY-DONE fails=%d" % FAIL)
sys.exit(0 if FAIL == 0 else 1)
