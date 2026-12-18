#!/usr/bin/env python3
"""Structured record operations over the real MCP wire.

The per-record tools carry one generic `ops` capability beside their own
declared fields: filter/sort/page a list, aggregate it, export it, import it,
tag it, and edit or delete a bounded selection behind a preview token. This
gate drives that capability as a client would - JSON-RPC over stdio, a real
server process, real archives - and checks the parts that would be dangerous
if they drifted:

  * a filtered query returns only the rows that match, and a page is bounded;
  * an aggregate groups and sums the same rows;
  * an export lands inside the workspace and holds the records;
  * an import previews without writing, then writes exactly the previewed
    rows when the token is repeated;
  * a bulk edit/delete without the token writes nothing, a stale token is
    refused, and the right token applies the change;
  * a path outside the session workspace is refused, and a second user's
    session sees none of the first's records;
  * a contact delete - now a declared action - still passes the confirm gate.

Run: python3 tests/test_record_ops.py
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
            "clientInfo": {"name": "record-ops", "version": "0"}})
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

    def raw_tool(self, name, **args):
        res = self.request("tools/call", {"name": name, "arguments": args})
        text = (res.get("content") or [{}])[0].get("text", "")
        try:
            body = json.loads(text)
        except ValueError:
            body = text
        return res, body

    def tool(self, name, **args):
        res, body = self.raw_tool(name, **args)
        if res.get("isError"):
            raise RuntimeError(body)
        return body

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.wait(timeout=10)
        except Exception:
            self.proc.kill()


m = Mcp()
tools = m.request("tools/list", {}).get("tools") or []
by_name = {t["name"]: t for t in tools}
props = (by_name.get("contacts") or {}).get("inputSchema", {}) \
    .get("properties") or {}
gate("a record tool declares the ops capability", "ops" in props,
     sorted(props))
gate("ops names the structured options",
     {"filter", "ids", "changes", "format", "file", "confirm_token"}
     <= set((props.get("ops") or {}).get("properties") or {}))

DATA = tempfile.mkdtemp(prefix="record_ops_")
sid = m.tool("rebar_open_session", user="default", data=DATA)["session"]
other = m.tool("rebar_open_session", user="other", data=DATA)["session"]
WORK = os.path.join(DATA, "users", "default")


def contacts(**args):
    return m.tool("contacts", session=sid, **args)


def turn(text):
    return m.tool("rebar_handle", text=text, session=sid)


# --- seed through the ordinary turn ----------------------------------------
for who, city in (("ana", "Berlin"), ("leo", "Rome"), ("mia", "Berlin")):
    r = turn("Add a contact for %s in %s" % (who, city))
    gate("seed contact %s" % who, r.get("status") == "done", r)

r = contacts(action="query", ops={"filter": {"city": "berlin"}})
gate("a filter returns only the matching rows",
     r.get("count") == 2 and {x["title"] for x in r["records"]}
     == {"ana", "mia"}, r.get("records"))
r = contacts(action="query", ops={"filter": {"city": "Berlin"},
                                  "sort": "title", "limit": 1})
gate("a paged query is bounded and reports the total",
     r.get("count") == 2 and r.get("returned") == 1
     and r["records"][0]["title"] == "ana", r)

r = contacts(action="query", ops={"group_by": "city"})
groups = {g["key"]: g["count"] for g in r.get("groups") or []}
gate("an aggregate groups the rows", groups == {"Berlin": 2, "Rome": 1},
     groups)

# --- export ----------------------------------------------------------------
out = os.path.join(WORK, "exports", "contacts.csv")
r = contacts(action="query", ops={"format": "csv", "path": out})
gate("an export writes a file inside the workspace",
     r.get("count") == 3 and os.path.exists(out), r)
with open(out, encoding="utf-8") as fh:
    body = fh.read()
gate("the export holds the records",
     "ana" in body.lower() and "mia" in body.lower(),
     body[:100])
res, _ = m.raw_tool("contacts", session=sid, action="query",
                   ops={"format": "csv",
                        "path": os.path.join(DATA, "users", "other", "x.csv")})
gate("an export outside the workspace is refused", res.get("isError"))

# --- import ----------------------------------------------------------------
src = os.path.join(WORK, "import.csv")
with open(src, "w", encoding="utf-8") as fh:
    fh.write("title,city\nZoe,Paris\nIan,Oslo\n")
preview = contacts(action="create", ops={"file": src})
gate("an import previews without writing",
     preview.get("status") == "pending_confirm"
     and preview.get("confirm_token"), preview)
r = contacts(action="query", ops={"filter": {"city": "Paris"}})
gate("the preview wrote nothing", r.get("count") == 0, r)
done = contacts(action="create", ops={"file": src,
                                      "confirm_token": preview["confirm_token"]})
gate("the confirmed import writes the rows",
     done.get("status") == "done" and len(done.get("created") or []) == 2,
     done)
res, _ = m.raw_tool("contacts", session=sid, action="create",
                   ops={"file": "/etc/hostname"})
gate("an import outside the workspace is refused", res.get("isError"))

# --- tagging and bulk edit -------------------------------------------------
preview = contacts(action="edit", ops={"filter": {"city": "Berlin"},
                                       "changes": {"city": "Munich"},
                                       "tags_add": ["vip"]})
gate("a bulk edit previews with a token",
     preview.get("status") == "pending_confirm"
     and preview.get("count") == 2 and preview.get("confirm_token"), preview)
r = contacts(action="query", ops={"filter": {"city": "Berlin"}})
gate("the edit preview wrote nothing", r.get("count") == 2, r)
res, _ = m.raw_tool("contacts", session=sid, action="edit",
                   ops={"filter": {"city": "Berlin"},
                        "changes": {"city": "Munich"},
                        "confirm_token": "stale"})
gate("a stale token is refused", res.get("isError"))
done = contacts(action="edit", ops={"filter": {"city": "Berlin"},
                                    "changes": {"city": "Munich"},
                                    "tags_add": ["vip"],
                                    "confirm_token": preview["confirm_token"]})
gate("the confirmed edit applies", done.get("count") == 2, done)
r = contacts(action="query", ops={"filter": {"tags": "vip"}})
gate("the tag is stored and filterable", r.get("count") == 2, r)

# --- bulk delete -----------------------------------------------------------
res, _ = m.raw_tool("contacts", session=sid, action="delete", ops={})
gate("an unbounded bulk delete is refused", res.get("isError"))
preview = contacts(action="delete", ops={"filter": {"city": "Paris"}})
gate("a bulk delete previews", preview.get("status") == "pending_confirm"
     and preview.get("count") == 1, preview)
done = contacts(action="delete",
                ops={"filter": {"city": "Paris"},
                     "confirm_token": preview["confirm_token"]})
gate("the confirmed delete removes the row", done.get("count") == 1, done)

# --- isolation -------------------------------------------------------------
r = m.tool("contacts", session=other, action="query", ops={})
gate("a second user's session sees none of the first's records",
     r.get("count") == 0, r)
res, _ = m.raw_tool("contacts", session=other, action="query",
                   ops={"format": "csv", "path": out})
gate("a second user cannot export into the first's workspace",
     res.get("isError"))

# --- complete CRUD through the turn, still gated ---------------------------
r = turn("Add a contact for Silvia North")
gate("a contact is created by a turn", r.get("status") == "done", r)
r = turn("delete the Silvia North contact")
gate("a contact delete asks to confirm",
     r.get("status") == "pending_confirm" and r.get("action") == "delete", r)
r = turn("confirm")
gate("the confirmed contact delete applies", r.get("status") == "done", r)

# --- a relation resolves a person field against the stored record ---------
created = turn("Add a contact for Bo").get("record") or {}
r = turn("schedule a meeting with Bo on Friday at 3pm")
gate("a meeting with a stored person records the relation id",
     r.get("status") == "done"
     and (r.get("record") or {}).get("who_id") == created.get("id"),
     r.get("record"))

# --- hostile argument shapes are refused, never silently ignored ----------
res, _ = m.raw_tool("contacts", session=sid, action="query", ops="x")
gate("a non-object ops is refused", res.get("isError"))
res, _ = m.raw_tool("contacts", session=sid, action="query", ops=[])
gate("a list ops is refused", res.get("isError"))
res, _ = m.raw_tool("contacts", session=sid, action="create", target=123)
gate("a non-string target is refused", res.get("isError"))
res, _ = m.raw_tool("contacts", session=sid, action="create", items="Silvia")
gate("a non-list items is refused", res.get("isError"))

# a list is text: an entry that is not a string is rejected, not coerced
made = m.tool("shopping", session=sid, action="create",
              items=[None, 1, {}, "milk"])
gated = m.tool("shopping", session=sid, action="query")
names = {x.get("item") for x in gated.get("records") or []}
gate("non-string list entries never become records",
     names == {"milk"} and made.get("counts", {}).get("rejected") == 3,
     (names, made.get("counts")))
row = next((x for x in gated.get("records") or []
            if x.get("item") == "milk"), {})
gate("a batch item is written as the item, not as the unit",
     row and not row.get("unit"), row)

m.close()
print("\nRECORD-OPS-DONE fails=%d" % FAIL)
sys.exit(0 if FAIL == 0 else 1)
