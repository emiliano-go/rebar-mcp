#!/usr/bin/env python3
"""The workflow layer over the MCP wire, in a strict session.

`rebar_workflow` is an engine tool like the others: it needs an open session,
and in strict mode that session is a capability (id + token) opened by the
caller that started the server. This test drives the mechanisms the layer
adds through the real stdio server, and checks the opt-in contract: with no
workflow flag the tool is not on the list at all, so a deployment that does
not adopt it sees exactly the tool surface it had.

Run: python3 tests/test_mcp_workflow.py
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
BASE = tempfile.mkdtemp(prefix="mcp_workflow_")
DATA = os.path.join(BASE, "data")

env = os.environ.copy()
env["REBAR_MCP_HOME"] = ROOT
env["REBAR_TOTEM"] = "0"
env["REBAR_DATA_ROOT"] = DATA
env["REBAR_MCP_STRICT"] = "1"
env["REBAR_MCP_CALLER_TOKEN"] = "caller-secret"
env.pop("REBAR_WORKFLOW", None)
for _name in list(env):
    if _name.startswith("REBAR_WORKFLOW_"):
        env.pop(_name, None)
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
        self.rpc("initialize", {"protocolVersion": "2025-06-18",
                                "capabilities": {},
                                "clientInfo": {"name": "workflow-test",
                                               "version": "0"}})
        self.notify("notifications/initialized", {})

    def send(self, msg):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def rpc(self, method, params=None):
        self.n += 1
        self.send({"jsonrpc": "2.0", "id": self.n, "method": method,
                   "params": params or {}})
        while True:
            line = self.proc.stdout.readline()
            if not line:
                raise RuntimeError("server exited")
            msg = json.loads(line)
            if msg.get("id") == self.n:
                return msg

    def tool(self, name, **arguments):
        msg = self.rpc("tools/call", {"name": name, "arguments": arguments})
        return msg.get("result") or {}

    def structured(self, name, **arguments):
        result = self.tool(name, **arguments)
        text = (result.get("content") or [{}])[0].get("text", "")
        if result.get("isError"):
            return {"error": text}
        try:
            return json.loads(text)
        except ValueError:
            return text

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=5)
        except Exception:
            self.proc.kill()


# --------------------------------------------------- opt-in tool surface
off = Mcp()
try:
    names = {t["name"] for t in
             off.rpc("tools/list", {}).get("result", {}).get("tools", [])}
    gate("with no workflow flag the tool is not listed",
         "rebar_workflow" not in names, sorted(names))
finally:
    off.close()

m = Mcp({"REBAR_WORKFLOW": "1"})
try:
    names = {t["name"] for t in
             m.rpc("tools/list", {}).get("result", {}).get("tools", [])}
    gate("the master flag puts rebar_workflow on the tool list",
         "rebar_workflow" in names)

    opened = m.structured("rebar_open_session", user="wf", data=DATA,
                          caller_token="caller-secret")
    sid, stoken = opened.get("session"), opened.get("session_token")
    gate("a strict session opens", bool(sid) and bool(stoken), opened)

    def wf(text, **kw):
        return m.structured("rebar_workflow", text=text, session=sid,
                            session_token=stoken, **kw)

    def turn(text):
        return m.structured("rebar_handle", text=text, session=sid,
                            session_token=stoken)

    refused = m.structured("rebar_workflow", text="add milk", session=sid)
    gate("the workflow tool needs the session token",
         "error" in refused, refused)

    # clarification carry-over
    r = wf("add a meeting with Ana")
    gate("an incomplete create asks over the wire",
         r.get("status") == "clarify" and "date" in (r.get("question") or "").lower(),
         r)
    r = wf("tomorrow at 15:00")
    gate("the next turn fills it", r.get("status") == "done"
         and r.get("tool") == "meetings", r)

    # cross-tool dossier
    r = wf("everything about Ana")
    gate("a dossier fans out over the archives",
         r.get("status") == "done" and "meetings" in (r.get("groups") or {}), r)

    # bulk by words, structured preview then confirm
    turn("add an invoice for Acme 100 due 2026-11-01")
    turn("add an invoice for Beta 200 due 2027-01-15")
    r = wf("mark all invoices due before December as paid")
    gate("a bulk request previews with a token",
         r.get("status") == "pending_confirm" and r.get("count") == 1
         and bool(r.get("confirm_token")), r)
    r = wf("confirm")
    gate("the confirm applies the previewed row",
         r.get("status") == "done" and len(r.get("updated") or []) == 1, r)

    # compound queue behind the existing confirm gate
    turn("add eggs to my shopping list")
    r = wf("add milk to my shopping list and delete the eggs")
    gate("a mixed compound pends the destructive clause",
         r.get("status") == "pending_confirm", r)
    r = wf("confirm")
    left = turn("what is on my shopping list")
    gate("confirming applies the queued delete",
         r.get("status") == "done"
         and "eggs" not in json.dumps(left).lower(), (r, left))

    # intent guard
    r = wf("book a flight to Rome")
    gate("an external action is refused, not stored",
         r.get("status") == "abstain"
         and turn("what books do i have").get("count", 0) == 0, r)
finally:
    m.close()

print("test_mcp_workflow: %d gate(s) failed" % FAIL)
sys.exit(1 if FAIL else 0)
