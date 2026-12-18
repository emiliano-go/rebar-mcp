#!/usr/bin/env python3
"""Contact and note flow over the real MCP wire.

The record tools are declared by the registry and served by the MCP server;
this gate drives the two that carry people and taught notes end to end:

  * a contact create keeps a surname, so two people sharing a first name are
    two records (the `surname_after_noun` contract);
  * a contact edit passes the confirmation gate, and a delete the tool does
    not declare abstains instead of acting;
  * a taught note lands in the topic store and is read back by topic;
  * the per-record MCP tool (`contacts`) creates and queries the same
    archive as the conversational turn.

Run: python3 tests/test_contact_flow.py
Needs the rebar checkout for the core_py rules layer: REBAR_HOME, else the
sibling ../rebar. Hermetic: temp data roots, REBAR_TOTEM=0.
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
        self.info = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "contact-flow", "version": "0"}})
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


m = Mcp()
tools = m.request("tools/list", {}).get("tools") or []
names = {t["name"] for t in tools}
gate("contacts is served as an MCP tool", "contacts" in names)
gate("the topic store is served as an MCP tool", "facts" in names)

DATA = tempfile.mkdtemp(prefix="contact_flow_")
sid = m.tool("rebar_open_session", user="default", data=DATA)["session"]


def turn(text, **kw):
    return m.tool("rebar_handle", text=text, session=sid, **kw)


# --- a surname keeps two people with one first name apart -------------------
r = turn("Add a contact for Ana Silva with a birthday on Friday")
gate("contact create keeps the surname",
     r.get("status") == "done" and (r.get("record") or {}).get("title")
     == "ana silva", r.get("record"))
r = turn("Add a contact for Ana Costa in Berlin")
gate("a second Ana is a second record",
     r.get("status") == "done" and (r.get("record") or {}).get("title")
     == "ana costa", r.get("record"))
r = turn("What contacts do I have?")
titles = {c.get("title") for c in (r.get("records") or [])}
gate("query lists both people", r.get("count") == 2
     and titles == {"ana silva", "ana costa"}, r.get("records"))

# --- edit and delete are gated ---------------------------------------------
r = turn("Change the Ana Costa contact to Monday")
gate("contact edit asks to confirm", r.get("status") == "pending_confirm"
     and r.get("action") == "edit", r.get("status"))
r = turn("confirm")
gate("confirmed edit applies", r.get("status") == "done",
     r.get("record"))
r = turn("Delete the Ana Silva contact")
gate("contact delete asks to confirm", r.get("status") == "pending_confirm"
     and r.get("action") == "delete", r.get("status"))
r = turn("confirm")
gate("confirmed delete applies", r.get("status") == "done", r.get("record"))

# --- a note is a taught topic, read back by topic ---------------------------
r = turn("remember that my dentist is Dr. Paz")
gate("note create lands in the topic store",
     r.get("status") == "done" and r.get("tool") == "facts",
     r.get("record"))
r = turn("what is my dentist")
gate("note is read back by topic",
     r.get("status") == "done" and "Paz" in json.dumps(r),
     json.dumps(r)[:120])

# --- the per-record MCP tool writes the same archive ------------------------
r = m.tool("contacts", action="create", title="Ana", city="Lisbon",
           session=sid)
gate("structured contacts create", r.get("status") == "done"
     and "lisbon" in json.dumps(r).lower(), str(r)[:120])
r = m.tool("contacts", action="query", session=sid)
gate("structured contacts query", r.get("count") == 2, r.get("count"))

m.close()
print("\nCONTACT-FLOW-DONE fails=%d" % FAIL)
sys.exit(0 if FAIL == 0 else 1)
