#!/usr/bin/env python3
"""MCP round trip: a client, the wire, and the engine behind it.

This is the gate the architecture split exists for. It starts
`rebar_mcp_server.server` as a child process exactly as the rebar client does,
speaks JSON-RPC 2.0 over stdio, and drives a full turn for each capability the
tools own: records (create/query/edit/delete with a pending confirm), docs,
databases, uploaded XML, currency, calculator, and export.

Run: python3 tests/test_mcp_roundtrip.py
Needs the rebar checkout for the core_py rules layer: REBAR_HOME, else the
sibling ../rebar. Hermetic: temp data roots, REBAR_TOTEM=0.
"""
import json
import os
import sqlite3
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
        init = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "roundtrip", "version": "0"}})
        self.notify("notifications/initialized", {})
        self.info = init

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
gate("initialize speaks MCP", m.info.get("protocolVersion") == "2025-06-18",
     m.info.get("serverInfo"))
tools = m.request("tools/list", {}).get("tools") or []
names = {t["name"] for t in tools}
gate("tools/list carries the turn surface", "rebar_handle" in names)
gate("tools/list carries the record tools",
     {"shopping", "meetings", "expenses", "facts", "tasks", "reminders",
      "approvals", "documents", "outbox"} <= names,
     sorted(names)[:8])
gate("every tool is MCP-shaped",
     all(t.get("inputSchema", {}).get("type") == "object" for t in tools))

DATA = tempfile.mkdtemp(prefix="mcp_roundtrip_")
sid = m.tool("rebar_open_session", user="default", data=DATA)["session"]

# A method returning a set must cross the wire as a JSON list. The encoder's
# str() fallback used to send "set()": truthy while empty, and a string where
# the caller iterates the names. _docs_excluded is the one such method here.
excluded = m.tool("rebar_engine_call", session=sid,
                  method="_docs_excluded", args=[], kwargs={})
gate("a set crosses the wire as a list", excluded == [], excluded)


def turn(text, **kw):
    return m.tool("rebar_handle", text=text, session=sid, **kw)


# --- records: create / query / edit / delete --------------------------------
r = turn("add milk to my shopping list")
gate("record create", r.get("status") == "done" and r.get("tool") == "shopping",
     r.get("record"))
r = turn("what is on my shopping list")
gate("record query", r.get("count") == 1 and
     r["records"][0].get("item") == "milk", r.get("records"))
r = turn("remove milk from my shopping list")
gate("delete asks to confirm", r.get("status") == "pending_confirm")
r = turn("confirm")
gate("delete applies", r.get("status") == "done")
r = turn("what is on my shopping list")
gate("delete is visible", r.get("count") in (0, None), r.get("records"))

r = turn("add a meeting with Ana on friday at 3pm")
gate("meeting create", r.get("status") == "done" and
     r.get("tool") == "meetings", r.get("record"))
r = turn("what meetings do i have")
gate("meeting list", r.get("count") == 1, r.get("records"))
r = turn("change the meeting with Ana to 4pm")
gate("edit asks to confirm", r.get("status") == "pending_confirm" and
     (r.get("changes") or {}).get("time") == "16:00", r.get("changes"))
r = turn("confirm")
gate("edit applies", r.get("status") == "done")
r = turn("what meetings do i have")
gate("edit is visible", "16:00" in json.dumps(r), r.get("records"))
r = turn("i spent 12 dollars on lunch")
gate("expense create", r.get("status") == "done" and
     r.get("tool") == "expenses")
r = turn("how much did i spend in total")
gate("expense total", r.get("sum") == 12, r.get("sum"))

# --- docs ------------------------------------------------------------------
notes = os.path.join(DATA, "notes.txt")
with open(notes, "w", encoding="utf-8") as fh:
    fh.write("the boiler service is due in march")
r = turn("Read that", files=[["notes.txt", notes]])
gate("docs reads an uploaded file", r.get("status") == "done" and
     r.get("tool") == "docs", r.get("value"))
r = turn("what's in that file")
gate("docs answers a question", r.get("status") == "done" and
     "boiler" in json.dumps(r), json.dumps(r)[:120])

# --- databases -------------------------------------------------------------
db = os.path.join(DATA, "sales.db")
con = sqlite3.connect(db)
con.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, client TEXT,"
            " product TEXT, region TEXT, amount INTEGER, sale_date TEXT)")
con.executemany("INSERT INTO sales (client, product, region, amount,"
                " sale_date) VALUES (?,?,?,?,?)",
                [("Acme", "widget", "US", 300, "2024-02-10"),
                 ("Globex", "gadget", "EU", 900, "2024-07-01"),
                 ("Beta", "widget", "US", 250, "2024-05-05")])
con.commit()
con.close()
r = turn("connect database %s" % db)
gate("database connects", r.get("status") == "done" and
     "sales" in str(r.get("answer")), str(r.get("answer"))[:100])
r = turn("how much sales by product")
gate("database answers", r.get("status") == "done" and
     "gadget: 900" in str(r.get("answer")), str(r.get("answer"))[:120])

# --- data-driven chart -----------------------------------------------------
r = m.tool("rebar_chart", session=sid,
           source={"kind": "database", "name": "sales",
                   "sql": "select region, sum(amount) as total from sales "
                          "group by region"},
           aggregate={"group_by": "region", "value": "total", "agg": "sum"},
           chart={"type": "bar"})
gate("chart draws from a connected database",
     r.get("status") == "done" and r["chart"]["valid"]
     and set(r["chart"]["labels"]) == {"US", "EU"}, r.get("chart", {}).get("labels"))
r = m.tool("rebar_chart", session=sid,
           source={"kind": "inline",
                   "data": "month,revenue\n2026-01,10\n2026-02,15\n"
                           "2026-03,7\n", "format": "csv"},
           aggregate={"time": "month", "value": "revenue", "agg": "sum"},
           chart={"type": "line"})
gate("chart draws a time series",
     r.get("status") == "done" and r["chart"]["type"] == "line"
     and r["chart"]["series"][0]["values"] == [10.0, 15.0, 7.0],
     r.get("chart", {}).get("series"))
try:
    m.tool("rebar_chart", session=sid,
           source={"kind": "database", "name": "sales",
                   "sql": "drop table sales"})
    gate("chart refuses a write", False)
except RuntimeError as exc:
    gate("chart refuses a write", "SELECT" in str(exc), exc)

# --- uploaded XML business answer ------------------------------------------
xml = os.path.join(DATA, "orders.xml")
with open(xml, "w", encoding="utf-8") as fh:
    fh.write("<orders>"
             "<order><order_id>1</order_id><customer>Ana</customer>"
             "<product>Widget</product><quantity>2</quantity>"
             "<unit_price>10</unit_price><currency>USD</currency>"
             "<ordered_at>2026-11-01</ordered_at></order>"
             "<order><order_id>2</order_id><customer>Bo</customer>"
             "<product>Gadget</product><quantity>1</quantity>"
             "<unit_price>30</unit_price><currency>USD</currency>"
             "<ordered_at>2026-11-02</ordered_at></order>"
             "<order><order_id>3</order_id><customer>Ana</customer>"
             "<product>Widget</product><quantity>3</quantity>"
             "<unit_price>10</unit_price><currency>USD</currency>"
             "<ordered_at>2026-11-03</ordered_at></order>"
             "</orders>")
r = turn("Read that", files=[["orders.xml", xml]])
gate("xml uploads", r.get("status") == "done", r.get("value"))
r = turn("Average sales?")
gate("xml business answer", r.get("status") == "done" and
     "26.67" in json.dumps(r) and "USD" in json.dumps(r),
     json.dumps(r)[:160])

# --- currency / calculator -------------------------------------------------
r = turn("convert 10 usd to eur")
gate("currency converts", r.get("status") == "done" and
     "9.26" in json.dumps(r), r.get("value"))
r = turn("what is 17 plus 26")
gate("calculator path answers or refuses honestly",
     r.get("status") in ("done", "abstain"), r.get("status"))

# --- export ----------------------------------------------------------------
r = turn("export all as json")
paths = [d.get("path") for d in (r.get("downloads") or [])]
gate("export writes a file", r.get("status") == "done" and
     bool(paths) and all(os.path.exists(p) for p in paths), paths)

m.close()
print("\nMCP-ROUNDTRIP-DONE fails=%d" % FAIL)
sys.exit(0 if FAIL == 0 else 1)
