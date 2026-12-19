#!/usr/bin/env python3
"""The rebar_code tool over the real MCP wire.

The unit suite drives CodeSession directly; this one starts
`rebar_mcp_server.server` as a child process, opens an engine session and a
code session, and fixes a file through tools/call, because the wiring (tool
schema, dispatch, session state) is what a model actually sees.

Run: python3 tests/test_code_tools_mcp.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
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


class Mcp:
    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "rebar_mcp_server.server"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env,
            text=True, bufsize=1)
        self.n = 0
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "code-tools", "version": "0"}})
        self.notify("notifications/initialized", {})

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params):
        self.n += 1
        rid = self.n
        self.send({"jsonrpc": "2.0", "id": rid, "method": method,
                   "params": params})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise SystemExit("server exited during %s" % method)
            msg = json.loads(line)
            if msg.get("id") != rid:
                continue
            if "error" in msg:
                raise RuntimeError(msg["error"])
            return msg.get("result") or {}

    def tool(self, name, **args):
        res = self.request("tools/call", {"name": name, "arguments": args})
        text = (res.get("content") or [{}])[0].get("text", "")
        if res.get("isError"):
            raise RuntimeError(text)
        try:
            return json.loads(text)
        except ValueError:
            return text

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


repo = tempfile.mkdtemp(prefix="mcp_code_repo_")
workspace = tempfile.mkdtemp(prefix="mcp_code_ws_")
os.makedirs(os.path.join(repo, "pkg"))
os.makedirs(os.path.join(repo, "tests"))
open(os.path.join(repo, "pkg", "__init__.py"), "w").close()
open(os.path.join(repo, "pkg", "math.py"), "w").write(
    "def add(a, b):\n    return a - b\n")
open(os.path.join(repo, "tests", "test_math.py"), "w").write(
    "from pkg.math import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n")
before = open(os.path.join(repo, "pkg", "math.py"), "rb").read()

m = Mcp()
tools = {t["name"]: t for t in m.request("tools/list", {}).get("tools") or []}
gate("tools/list carries rebar_code", "rebar_code" in tools)
gate("rebar_code advertises its actions",
     "apply" in (tools.get("rebar_code", {}).get("inputSchema", {})
                 .get("properties", {}).get("action", {}).get("enum", [])))
sid = m.tool("rebar_open_session", user="default", data=workspace)["session"]

opened = m.tool("rebar_code", action="open", root=repo, policy="auto",
                session=sid)
gate("code session opens on the repo", opened.get("root") == repo,
     opened.get("root"))
read = m.tool("rebar_code", action="read", path="pkg/math.py", session=sid)
gate("read returns the file", read.get("text") == "def add(a, b):\n    return a - b",
     read.get("text"))
run = m.tool("rebar_code", action="test", session=sid)
gate("test runs and fails", run.get("exit_code") != 0 and run.get("failed") == 1,
     run.get("summary"))
applied = m.tool("rebar_code", action="apply", session=sid, edits=[
    {"path": "pkg/math.py", "old": "return a - b", "new": "return a + b"}])
gate("apply reports the diff", applied.get("status") == "applied"
     and "+    return a + b" in applied.get("diff", ""), applied.get("diff"))
run = m.tool("rebar_code", action="test", session=sid)
gate("test passes after the fix", run.get("ok") and run.get("passed") == 1,
     run.get("summary"))
rolled = m.tool("rebar_code", action="rollback", session=sid)
gate("rollback restores the pre-image",
     open(os.path.join(repo, "pkg", "math.py"), "rb").read() == before,
     rolled.get("status"))
run = m.tool("rebar_code", action="test", session=sid)
gate("the original failure is back", run.get("exit_code") != 0,
     run.get("summary"))
subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
git = m.tool("rebar_code", action="git", sub="status", session=sid)
gate("git status is served through the tool", git.get("sub") == "status"
     and git.get("ok"), git.get("branch"))
sr = m.tool("rebar_code", action="apply", session=sid, search_replace=(
    "pkg/math.py\n<<<<<<< SEARCH\n    return a - b\n=======\n"
    "    return a + b\n>>>>>>> REPLACE\n"))
gate("SEARCH/REPLACE applies through the tool", sr.get("status") == "applied",
     sr.get("diff"))
run = m.tool("rebar_code", action="test", session=sid)
gate("the SEARCH/REPLACE fix passes", run.get("ok"), run.get("summary"))
rolled = m.tool("rebar_code", action="rollback", session=sid)
gate("the SEARCH/REPLACE change rolls back",
     open(os.path.join(repo, "pkg", "math.py")).read()
     == "def add(a, b):\n    return a - b\n", rolled.get("status"))
closed = m.tool("rebar_code", action="close", session=sid)
gate("close ends the code session", "root" in closed, closed)
m.tool("rebar_close_session", session=sid)
m.close()
print("FAILURES:", FAIL)
sys.exit(1 if FAIL else 0)
