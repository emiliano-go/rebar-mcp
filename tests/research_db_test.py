"""Research reports and database questions, over fakes built here.

Databases: a sqlite file with hand-computed quarter totals. The engine must
connect it (manifest from introspection, roles declared), answer aggregate
questions in plain words, refuse writes, and refuse questions naming
dimensions the manifest does not declare - all over a read-only connection.

Research: a report request checks the owner's documents folder first and
only researches what is missing there; the report it saves states what came
from the folder, what came from research, and what is missing, at the
length asked for (words, or pages at 500 words a page).
"""
import os
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "..", "rebar", "tool_system"))

from rebartools import tool_ctl  # noqa: E402

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:160]))
    if not cond:
        fails += 1


ROWS = [
    ("Acme", "widget", "north", 100, "2026-01-15"),
    ("Acme", "gadget", "south", 200, "2026-02-10"),
    ("Beta", "widget", "north", 150, "2026-03-01"),
    ("Globex", "gadget", "north", 50, "2026-01-20"),
    ("Beta", "widget", "south", 400, "2026-04-11"),
    ("Acme", "widget", "north", 100, "2026-05-01"),
    ("Globex", "widget", "north", 100, "2026-06-15"),
    ("Globex", "gadget", "south", 250, "2026-05-20"),
    ("Acme", "gadget", "south", 300, "2026-07-07"),
    ("Acme", "widget", "north", 200, "2026-08-08"),
    ("Beta", "gadget", "south", 350, "2026-09-09"),
    ("Globex", "widget", "north", 900, "2026-07-21"),
    ("Acme", "widget", "north", 10, "2026-10-01"),
    ("Beta", "widget", "north", 20, "2026-11-01"),
    ("Globex", "widget", "north", 30, "2026-12-01"),
]


def make_db():
    path = os.path.join(tempfile.mkdtemp(prefix="salesdb_"), "sales.db")
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY, client TEXT,"
                 " product TEXT, region TEXT, amount INTEGER,"
                 " sale_date TEXT)")
    conn.executemany(
        "INSERT INTO sales (client, product, region, amount, sale_date)"
        " VALUES (?, ?, ?, ?, ?)", ROWS)
    conn.commit()
    conn.close()
    return path


def scratch():
    return tool_ctl.ToolCtl(user="probe",
                            data=tempfile.mkdtemp(prefix="rdb_data_"))


# --- databases -------------------------------------------------------------
ctl = scratch()
early = ctl.handle("which client had more sales in the third quarter")
gate("a database question with nothing connected is refused, not guessed",
     early.get("status") == "abstain", (early.get("status"),
                                        early.get("reason")))

path = make_db()
conn = ctl.handle("connect database %s" % path)
gate("connecting a sqlite file introspects and declares it",
     conn.get("status") == "done" and "sales" in str(conn.get("answer"))
     and "client:dimension" in str(conn.get("answer")),
     (conn.get("status"), str(conn.get("answer"))[:120]))

q3 = ctl.handle("which client had more sales in the third quarter")
gate("Q3 top client by sales is Globex with 900",
     q3.get("status") == "done" and "Globex" in q3.get("answer", "")
     and "900" in q3.get("answer", ""), q3.get("answer"))
ev = (q3.get("evidence") or [{}])[0]
gate("and the evidence carries the table, roles and summed rows",
     ev.get("table") == "sales" and ev.get("dimension") == "client"
     and ev.get("measure") == "amount"
     and ev.get("rows", [{}])[0] == {"key": "Globex", "value": 900}, ev)

q1 = ctl.handle("which client had the most sales in the first quarter")
gate("Q1 top client by sales is Acme with 300",
     q1.get("status") == "done" and "Acme" in q1.get("answer", "")
     and "300" in q1.get("answer", ""), q1.get("answer"))

grp = ctl.handle("how much sales by product in the second quarter")
gate("grouped Q2 sales by product: widget 600, gadget 250",
     grp.get("status") == "done" and "widget: 600" in grp.get("answer", "")
     and "gadget: 250" in grp.get("answer", ""), grp.get("answer"))

cmp = ctl.handle("compare Acme and Beta sales in the third quarter")
gate("compare names both figures and the winner",
     cmp.get("status") == "done" and "Acme" in cmp.get("answer", "")
     and "500" in cmp.get("answer", "") and "350" in cmp.get("answer", "")
     and "Acme had more" in cmp.get("answer", ""), cmp.get("answer"))

reg = ctl.handle("which region had more amount in the fourth quarter")
gate("a different dimension and measure word resolve the same way",
     reg.get("status") == "done" and "north" in reg.get("answer", "")
     and "60" in reg.get("answer", ""), reg.get("answer"))

yr = ctl.handle("which client had more sales in q3 2026")
gate("q3 2026 notation and an explicit year filter agree",
     yr.get("status") == "done" and "Globex" in yr.get("answer", ""),
     yr.get("answer"))

wipe = ctl.handle("delete from sales where client = 'Acme'")
gate("a write against the database is refused as read-only",
     wipe.get("status") == "abstain"
     and wipe.get("reason") == "read_only",
     (wipe.get("status"), wipe.get("reason")))
after = sqlite3.connect(path).execute(
    "SELECT COUNT(*) FROM sales").fetchone()[0]
gate("and the data is untouched afterwards", after == len(ROWS), after)

emp = ctl.handle("which employee had more sales in the third quarter")
gate("an undeclared dimension is refused by name, not mapped to the nearest",
     emp.get("status") == "abstain" and emp.get("reason") == "no_dimension"
     and "client" in str(emp.get("detail")), emp.get("detail"))

lst = ctl.handle("list databases")
gate("list databases shows the connection and its declared roles",
     lst.get("status") == "done" and "sales" in lst.get("answer", ""), lst)

# --- research reports --------------------------------------------------------
rctl = scratch()
docs = os.path.join(rctl.data, "docs")
os.makedirs(docs)
with open(os.path.join(docs, "tides.md"), "w") as fh:
    fh.write("# Tide clocks\n\n" + " ".join(
        "Tide clocks on the harbour wall were wound every morning by the "
        "harbour master who kept the offices on the %s quay." % side
        for side in ("north", "south", "east", "west", "upper", "lower")))
with open(os.path.join(docs, "bells.md"), "w") as fh:
    fh.write("# Harbour bells\n\n" + " ".join(
        "Harbour bells rang across the water whenever fog closed over the "
        "bay and ships were making for the %s entrance channel." % name
        for name in ("narrow", "wide", "inner", "outer", "rocky", "sandy")))

calls = []


def fake_research(topic, target_words):
    calls.append(topic)
    return {"claims": [{"text": "Quartz oscillators replaced pendulum "
                                "clocks in observatories because their "
                                "frequency stays stable across seasons "
                                "and temperatures.",
                        "url": "https://example.org/quartz",
                        "title": "Example"}],
            "sources": [{"url": "https://example.org/quartz"}],
            "words": 21, "blocked": None}


rctl._research_run = fake_research

rep = rctl.handle("research about tide clocks and harbour bells and "
                  "give me a 200 word report")
ev = (rep.get("evidence") or [{}])[0]
body = open(ev.get("file") or "/nonexistent").read() if ev.get("file") else ""
gate("a report over local documents is written at the length asked for",
     rep.get("status") == "done"
     and ev.get("target_words") == 200
     and 150 <= (ev.get("words") or 0) <= 260
     and os.path.exists(ev.get("file") or ""),
     (rep.get("status"), ev.get("words"), ev.get("target_words")))
gate("and its material cites the owner's folder, with no research needed",
     "tides.md" in body and "bells.md" in body and calls == [],
     ("tide clocks" in body.lower(), "harbour bells" in body.lower(), calls))

calls_before = len(calls)
rep2 = rctl.handle("research about quartz oscillators and give me a "
                   "200 word report")
ev2 = (rep2.get("evidence") or [{}])[0]
body2 = open(ev2.get("file") or "/nonexistent").read() if ev2.get("file") else ""
gate("a topic the folder does not hold is researched",
     rep2.get("status") == "done" and len(calls) > calls_before
     and "Quartz oscillators replaced" in body2
     and "example.org/quartz" in body2,
     (rep2.get("status"), calls))

rctl._research_run = lambda topic, tw: {
    "claims": [], "sources": [], "words": 0,
    "blocked": "search unreachable: connection refused"}
rep3 = rctl.handle("research about unobtainium springs and give me a "
                   "200 word report")
ev3 = (rep3.get("evidence") or [{}])[0]
gate("when research is unreachable the gap is named, never filled in",
     rep3.get("status") == "done"
     and "search unreachable" in str(rep3.get("answer"))
     and ev3.get("gaps") and "unobtainium" in str(ev3.get("gaps")),
     (rep3.get("status"), ev3.get("gaps")))

rep4 = rctl.handle("give me a 1 page report on tide clocks")
ev4 = (rep4.get("evidence") or [{}])[0]
gate("a page is 500 words when the length is asked for in pages",
     rep4.get("status") == "done" and ev4.get("target_words") == 500
     and ev4.get("topics") == ["tide clocks"],
     (rep4.get("status"), ev4.get("target_words"), ev4.get("topics")))

print("RESEARCH-DB-DONE fails=%d" % fails)
sys.exit(0 if fails == 0 else 1)
