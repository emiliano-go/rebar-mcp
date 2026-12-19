#!/usr/bin/env python3
"""Data-driven chart pipeline: structured data in, a true chart out.

Every gate compares the tool's answer with a ground truth computed here from
the fixture rows, not with a snapshot of the tool's own output. The chart
syntax is checked by the tool's validator, and - when the Mermaid package is
available - by Mermaid's own parser (see chart_eval in the rebar checkout for
the browser-backed check).

Run: python3 tests/test_chart_tool.py
Exit 0 iff every gate passes.
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tools import chart_tool as C  # noqa: E402
from tools.db_tool import DatabaseLayer  # noqa: E402

TMP = tempfile.mkdtemp(prefix="chart_test_", dir=os.environ.get("TMPDIR") or None)
GATES = []


def gate(name, ok, detail=""):
    GATES.append((name, bool(ok)))
    print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                       (" | " + str(detail)[:240]) if detail and not ok else ""))


def close(a, b, tol=1e-9):
    if a is None or b is None:
        return a is b
    return abs(float(a) - float(b)) <= tol


def envelope(source, aggregate=None, chart=None, databases=None):
    return C.chart(source, aggregate, chart, data_root=TMP,
                   databases=databases)


# --- fixtures -------------------------------------------------------------

ORDERS = [
    # date, region, product, qty, unit price
    ("2026-01-05", "North", "A", 2, 10.5),
    ("2026-01-20", "South", "B", 1, 99.0),
    ("2026-02-03", "North", "A", 3, 10.5),
    ("2026-02-11", "East", "C", 5, -4.0),
    ("2026-03-02", "South", "B", 2, 99.0),
    ("2026-03-15", "North", "A", None, 10.5),   # missing qty
    ("2026-04-01", "West", "C", 4, 25.0),
    ("2026-05-09", "North", "A", 1, 10.5),
    ("2026-06-18", "South", "B", 3, 99.0),
    ("2026-07-07", "East", "C", 2, 12.0),
    ("2026-08-22", "West", "C", 1, 25.0),
    ("2026-09-30", "North", "A", 6, 10.5),
    ("2026-10-14", "South", "B", 1, 99.0),
    ("2026-11-05", "East", "C", 3, 12.0),
    ("2026-12-24", "West", "C", 2, 25.0),
]


def orders_xml(rows):
    body = []
    for day, region, product, qty, price in rows:
        body.append(
            "<order><date>%s</date><region>%s</region><product>%s</product>"
            "<qty>%s</qty><price>%s</price></order>"
            % (day, region, product, "" if qty is None else qty, price))
    return "<orders>%s</orders>" % "".join(body)


def qty_times_price(rows):
    """Independent revenue: qty * price, a row without qty is skipped."""
    out = {}
    for day, _region, _product, qty, price in rows:
        if qty is None:
            continue
        key = day[:7]
        out[key] = out.get(key, 0.0) + qty * price
    return out


# --- 1. CSV: grouped totals, exact labels and values ------------------------
csv_text = "region,sales\nNorth,10\nSouth,5\nNorth,7.5\nEast,\n"
out = envelope({"kind": "inline", "data": csv_text, "format": "csv"},
               {"group_by": "region", "value": "sales", "agg": "sum"},
               {"type": "bar"})
chart = out["chart"]
gate("csv status", out["status"] == "done", out)
gate("csv labels", set(chart["labels"]) == {"North", "South"},
     chart["labels"])
gate("csv sums", close(chart["series"][0]["values"][chart["labels"].index("North")], 17.5)
     and close(chart["series"][0]["values"][chart["labels"].index("South")], 5.0),
     chart["series"])
gate("csv empty group dropped and noted",
     any("no numeric value" in n for n in chart["notes"]), chart["notes"])
gate("csv chart valid", chart["valid"] and not C.validate_mermaid(chart["mermaid"]),
     chart["errors"])

gate("ambiguous slash date is not guessed", C.to_date("03/04/2026") is None)
gate("unambiguous slash dates parse",
     str(C.to_date("15/01/2026")) == "2026-01-15"
     and str(C.to_date("01/15/2026")) == "2026-01-15")

# --- 2. XML sales over a year: monthly time series --------------------------
xml_text = orders_xml(ORDERS)
out = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
               {"time": "date", "value": "price", "agg": "sum",
                "bucket": "month"},
               {"type": "line"})
chart = out["chart"]
truth = {}
for day, _region, _product, _qty, price in ORDERS:
    truth[day[:7]] = truth.get(day[:7], 0.0) + price
gate("xml months", chart["labels"] == sorted(truth), chart["labels"])
gate("xml monthly sums",
     all(close(v, truth[l]) for l, v in zip(chart["labels"],
                                           chart["series"][0]["values"])),
     dict(zip(chart["labels"], chart["series"][0]["values"])))
gate("xml time is a line", chart["type"] == "line", chart["type"])

# --- 3. JSON rows: mean by category -----------------------------------------
rows = [{"team": "a", "score": 10}, {"team": "b", "score": 4},
        {"team": "a", "score": 20}, {"team": "b", "score": 8}]
out = envelope({"kind": "rows", "rows": rows},
               {"group_by": "team", "value": "score", "agg": "mean"},
               {"type": "bar"})
chart = out["chart"]
means = {"a": 15.0, "b": 6.0}
gate("json mean",
     all(close(chart["series"][0]["values"][chart["labels"].index(k)], v)
         for k, v in means.items()), chart["series"])

# --- 4. SQLite file source: a real query, with parameters -------------------
db_path = os.path.join(TMP, "sales.db")
conn = sqlite3.connect(db_path)
conn.execute("create table orders(id integer, region text, amount real, day text)")
conn.executemany("insert into orders values(?,?,?,?)",
                 [(i, r, p, d) for i, (d, r, _pr, _q, p) in enumerate(ORDERS)])
conn.commit()
conn.close()
out = envelope({"kind": "database", "path": db_path,
                "sql": "select region, amount from orders where amount > ?",
                "params": [10]},
               {"group_by": "region", "value": "amount", "agg": "sum"},
               {"type": "bar"})
chart = out["chart"]
sql_truth = {}
for _d, r, _pr, _q, p in ORDERS:
    if p > 10:
        sql_truth[r] = sql_truth.get(r, 0.0) + p
gate("sqlite file sums",
     all(close(chart["series"][0]["values"][chart["labels"].index(k)], v)
         for k, v in sql_truth.items()), chart["series"])
gate("sqlite source names the sql", "where amount" in out["source"]["sql"],
     out["source"])

# --- 5. Connected database: owner scoping and safe SQL ----------------------
workspace = os.path.join(TMP, "ws")
os.makedirs(workspace, exist_ok=True)
inside = os.path.join(workspace, "own.db")
shutil.copy(db_path, inside)
outside = os.path.join(TMP, "other-owner.db")
shutil.copy(db_path, outside)


def policy(path, action="query"):
    """The owner's workspace is the boundary; anything else is denied."""
    real = os.path.realpath(path)
    root = os.path.realpath(workspace)
    if real == root or real.startswith(root + os.sep):
        return True, None
    return False, "outside the workspace"


layer = DatabaseLayer(workspace, path_check=policy)
name, err = layer.connect(inside, "sales")
gate("connect database", name == "sales" and err is None, (name, err))
out = envelope({"kind": "database", "name": "sales",
                "sql": "select region, sum(amount) as total from orders "
                       "group by region"},
               {"group_by": "region", "value": "total", "agg": "sum"},
               {"type": "bar"}, databases=layer)
gate("connected db chart", out["status"] == "done"
     and set(out["chart"]["labels"]) == {"North", "South", "East", "West"},
     out.get("chart", {}).get("labels"))

for bad, why in [
        ("drop table orders", "write"),
        ("select 1; select 2", "statement"),
        ("attach database '/tmp/x' as x", "attach"),
        ("pragma table_info(orders)", "pragma"),
        ("with x as (select 1) delete from orders", "cte delete")]:
    try:
        envelope({"kind": "database", "name": "sales", "sql": bad},
                 databases=layer)
        gate("sql refuses %s" % why, False, bad)
    except C.ChartError as exc:
        gate("sql refuses %s" % why, True, exc)

try:
    envelope({"kind": "database", "name": "not-connected", "sql": "select 1"},
             databases=layer)
    gate("unknown database refused", False)
except PermissionError:
    gate("unknown database refused", True)

# A manifest is a file, not a standing grant: edit it to name another
# owner's database and the policy has to say no at open time.
manifest = os.path.join(workspace, "databases.json")
raw = json.load(open(manifest))
raw["sales"]["path"] = outside
json.dump(raw, open(manifest, "w"))
layer2 = DatabaseLayer(workspace, path_check=policy)
try:
    envelope({"kind": "database", "name": "sales", "sql": "select 1"},
             databases=layer2)
    gate("manifest path re-authorised", False, "opened another owner's db")
except PermissionError:
    gate("manifest path re-authorised", True)

try:
    envelope({"kind": "file", "path": "../../etc/passwd"})
    gate("file traversal refused", False)
except PermissionError:
    gate("file traversal refused", True)

alice = os.path.join(TMP, "alice")
bob = os.path.join(TMP, "bob")
os.makedirs(alice, exist_ok=True)
os.makedirs(bob, exist_ok=True)
with open(os.path.join(alice, "private.csv"), "w") as fh:
    fh.write("k,v\na,1\n")
out = C.chart({"kind": "file", "path": "private.csv"},
              data_root=alice)
gate("a workspace sees its own file", out["status"] == "done")
try:
    C.chart({"kind": "file", "path": "private.csv"}, data_root=bob)
    gate("another workspace cannot", False, "bob read alice's file")
except C.ChartError:
    gate("another workspace cannot", True)

# --- 6. Missing and negative values -----------------------------------------
out = envelope({"kind": "inline", "data": "k,v\na,-3\nb,2\nc,,\n",
                "format": "csv"},
               {"group_by": "k", "value": "v", "agg": "sum"},
               {"type": "pie"})
chart = out["chart"]
gate("negative pie falls back to bar", chart["type"] == "bar", chart["type"])
gate("negative kept", close(chart["series"][0]["values"][chart["labels"].index("a")], -3.0),
     chart["series"])
gate("negative note", any("negative" in n for n in chart["notes"]),
     chart["notes"])

out = envelope({"kind": "inline", "data": "k,v\na,0\nb,0\n", "format": "csv"},
               {"group_by": "k", "value": "v", "agg": "sum"},
               {"type": "pie"})
gate("all-zero pie falls back to table", out["chart"]["type"] == "table"
     and "positive total" in (out["chart"]["fallback"] or ""),
     out["chart"]["fallback"])

# --- 7. Count needs no measure, and must not name one ----------------------
out = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
               {"group_by": "region", "agg": "count"}, {"type": "bar"})
chart = out["chart"]
counts = {}
for _d, r, _p, _q, _pr in ORDERS:
    counts[r] = counts.get(r, 0) + 1
gate("count values",
     all(close(chart["series"][0]["values"][chart["labels"].index(k)], v)
         for k, v in counts.items()), chart["series"])
gate("count title has no measure", "Price" not in chart["title"],
     chart["title"])

# --- 8. Additive limit folds the tail into Other, keeping the total ---------
out = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
               {"group_by": "region", "value": "price", "agg": "sum",
                "limit": 3}, {"type": "bar"})
chart = out["chart"]
whole = sum(p for *_x, p in ORDERS)
drawn = sum(chart["series"][0]["values"])
gate("Other keeps the total", close(drawn, whole), (drawn, whole))
gate("Other is last", chart["labels"][-1] == "Other", chart["labels"])

out = envelope({"kind": "inline", "data": "k,v\na,1\nb,9\nc,5\n",
                "format": "csv"},
               {"group_by": "k", "value": "v", "agg": "sum",
                "sort": "desc"}, {"type": "bar"})
gate("sort desc is value_desc",
     out["chart"]["labels"] == ["b", "c", "a"], out["chart"]["labels"])

# --- 9. Units and labels ----------------------------------------------------
out = envelope({"kind": "inline",
                "data": "region,amount,currency\nN,10,USD\nS,5,USD\n",
                "format": "csv"},
               {"group_by": "region", "value": "amount", "agg": "sum"},
               {"type": "bar"})
gate("currency unit read from data", out["chart"]["unit"] == "USD",
     out["chart"]["unit"])
gate("axis carries the unit", "(USD)" in out["chart"]["mermaid"],
     out["chart"]["mermaid"].splitlines()[:6])
out = envelope({"kind": "inline",
                "data": "region,amount,currency\nN,10,USD\nS,5,USD\n",
                "format": "csv"},
               {"group_by": "region", "value": "amount", "agg": "sum"},
               {"type": "bar", "unit": "currency"})
gate("generic currency request uses the data's currency",
     out["chart"]["unit"] == "USD", out["chart"]["unit"])

out = envelope({"kind": "inline", "data": "k,v\na,12.5\nb,7.5\n",
                "format": "csv"},
               {"group_by": "k", "value": "v", "agg": "sum"},
               {"type": "bar", "unit": "$", "precision": 2})
gate("requested unit and precision",
     '"$"' not in out["chart"]["mermaid"]
     and "$" in out["chart"]["mermaid"],
     out["chart"]["mermaid"].splitlines()[:6])

# --- 10. Data labels are Mermaid's own, not fake value tokens --------------
mermaid = out["chart"]["mermaid"]
gate("label directive uses xyChart", "%%{init:" in mermaid
     and '"xyChart"' in mermaid, mermaid.splitlines()[0])
gate("bar values are numeric only",
     all(__import__("re").fullmatch(r"-?\d+(\.\d+)?", tok.strip())
         for tok in mermaid.split("bar [", 1)[1].rstrip("]").split(",")),
     mermaid.splitlines()[-1])

# --- 11. Multi-series: one valid chart per series, all named ---------------
out = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
               {"time": "date", "value": "price", "agg": "sum",
                "series": "region"}, {"type": "bar"})
charts = out["chart"].get("charts") or []
gate("one chart per series", len(charts) == len(out["chart"]["series"]),
     (len(charts), len(out["chart"]["series"])))
gate("every series chart valid",
     all(not C.validate_mermaid(text) for text in charts), charts)
gate("series named in the title",
     all(s["name"] in t for s, t in zip(out["chart"]["series"], charts)),
     [t.splitlines()[2] for t in charts])

# --- 12. Bad requests are named, not guessed --------------------------------
for aggregate, chart_opts, needle in [
        ({"agg": "mode"}, {}, "unknown aggregate"),
        ({"group_by": "nope"}, {}, "not in the dataset"),
        ({}, {"type": "donut"}, "unknown chart type"),
        ({"bucket": "fortnight", "time": "date"}, {}, "unknown bucket")]:
    try:
        data = (xml_text if aggregate.get("time")
                else csv_text)
        fmt = "xml" if aggregate.get("time") else "csv"
        envelope({"kind": "inline", "data": data, "format": fmt},
                 aggregate, chart_opts)
        gate("refuses %s" % needle, False)
    except C.ChartError as exc:
        gate("refuses %s" % needle, needle in str(exc), exc)

# --- 13. Every chart this test drew validates -------------------------------
drawn = []
for source, aggregate, opts in [
        ({"kind": "inline", "data": xml_text, "format": "xml"}, {}, {}),
        ({"kind": "inline", "data": xml_text, "format": "xml"},
         {"group_by": "product", "value": "price", "agg": "mean"},
         {"type": "pie"}),
        ({"kind": "rows", "rows": rows}, {"group_by": "team", "value": "score",
                                         "agg": "median"}, {"type": "line"})]:
    got = envelope(source, aggregate, opts)
    if got.get("chart", {}).get("mermaid"):
        drawn.append(got["chart"]["mermaid"])
gate("drawn charts all validate",
     len(drawn) == 3 and all(not C.validate_mermaid(t) for t in drawn),
     [C.validate_mermaid(t) for t in drawn])

# --- 14. Edges that used to crash or lie ------------------------------------
# A chart-level limit runs after aggregation; it must keep the envelope the
# chart chooser reads and still respect the cap.
out = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
               {"group_by": "region", "value": "price", "agg": "sum"},
               {"type": "bar", "limit": 2})
gate("chart limit is applied", len(out["chart"]["labels"]) == 2,
     out["chart"]["labels"])
gate("chart limit keeps the aggregate",
     out["chart"]["type"] == "bar" and out["aggregate"]["agg"] == "sum",
     out.get("aggregate"))
out = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
               {"group_by": "region", "value": "price", "agg": "sum"},
               {"type": "bar", "limit": 1})
gate("a limit of one is one label", len(out["chart"]["labels"]) == 1,
     out["chart"]["labels"])

for opts, needle in [({"precision": "abc"}, "precision"),
                     ({"limit": "abc"}, "limit"),
                     ({"limit": float("inf")}, "limit")]:
    try:
        envelope({"kind": "inline", "data": csv_text, "format": "csv"},
                 {"group_by": "region", "value": "sales", "agg": "sum"},
                 opts)
        gate("refuses bad %s" % needle, False, opts)
    except C.ChartError as exc:
        gate("refuses bad %s" % needle, needle in str(exc), exc)

for spec in ({"group_by": 42}, {"group_by": ["region", None]}):
    try:
        envelope({"kind": "inline", "data": csv_text, "format": "csv"}, spec)
        gate("refuses bad group_by %r" % (spec["group_by"],), False)
    except C.ChartError:
        gate("refuses bad group_by %r" % (spec["group_by"],), True)

try:
    envelope({"kind": "inline", "data": "a,b\n1," + "x" * 200000})
    gate("a pasted cell over the CSV field limit is refused", False)
except C.ChartError as exc:
    gate("a pasted cell over the CSV field limit is refused",
         "CSV" in str(exc), exc)

# The shapes real exports carry, read the same way in both locales.
gate("number shapes from exports",
     C.to_number("-$5.00") == -5 and C.to_number("(1,234.50)") == -1234.5
     and C.to_number("\u20ac1.234,56") == 1234.56
     and C.to_number("1,234.56") == 1234.56
     and C.to_number("\u22125") == -5,
     [C.to_number(x) for x in
      ("-$5.00", "(1,234.50)", "\u20ac1.234,56", "1,234.56", "\u22125")])

# The table is the always-true fallback: a cell must not break it.
out = envelope({"kind": "inline", "data": 'k,v\n"a|b",1\n"x\ny",2\n',
                "format": "csv"},
               {"group_by": "k", "value": "v", "agg": "sum"},
               {"type": "table"})
table = out["chart"]["table"]
gate("table escapes a pipe", "a\\|b" in table, table)
gate("table keeps a row on one line", "x<br>y" in table, table)

# A real value is never printed as zero.
gate("tiny values are not zero",
     C.format_value(0.0001) != "0" and C.format_value(1e-9) != "0",
     (C.format_value(0.0001), C.format_value(1e-9)))
gate("negative zero is zero", C.format_value(-0.0) == "0",
     C.format_value(-0.0))

# The validator reads labels the way Mermaid does.
gate("quoted bracket label validates",
     not C.validate_mermaid('xychart-beta\n    x-axis ["a[b", "c"]\n'
                            '    y-axis 0 --> 10\n    bar [1, 2]'))
gate("pie label ending in a backslash is rejected",
     bool(C.validate_mermaid('pie showData\n    "a\\\\" : 1\n    "b" : 2')))

# A bad query is a request error with a sentence, not a raw sqlite error.
try:
    envelope({"kind": "database", "path": db_path, "sql": "select from"})
    gate("bad SQL is a chart error", False)
except C.ChartError as exc:
    gate("bad SQL is a chart error", "SQL" in str(exc), exc)

try:
    envelope({"kind": "database", "path": db_path,
              "sql": "select region from orders where region = 'x'; "
                     "drop table orders; --"})
    gate("SQL injection refused", False)
except C.ChartError:
    gate("SQL injection refused", True)
out = envelope({"kind": "database", "path": db_path,
                "sql": "select count(*) as n from orders"}, {"agg": "count"})
gate("injection left the table intact", out["status"] == "done", out)

# --- 15. Seeded request fuzz: only ChartError, and never an invalid chart ---
import random as _random  # noqa: E402

_rng = _random.Random(4242)
_datasets = [
    "k,v\na,1\nb,2\nc,3\n", "k,v\n,1\n2,\n-3,0\n", "a,b\n1,2\n",
    "k,v\n\"x|y\",1\n\"p\nq\",2\n", "k,v\n1e-9,1\n1e9,-2\n",
    "k,v\né,1\n南,2\n", "a\n1\n2\n3\n", "a,b,c\nx,1,2026-01-01\n",
]
_specs = [
    {}, {"agg": "sum", "value": "v", "group_by": "k"},
    {"agg": "count", "group_by": "k"}, {"agg": "mean", "value": "v"},
    {"agg": "median", "value": "v", "group_by": "k", "limit": 2},
    {"agg": "sum", "value": "v", "time": "k", "bucket": "month"},
    {"agg": "sum", "value": "v", "group_by": "k", "series": "k"},
]
_opts = [{}, {"type": "bar"}, {"type": "line"}, {"type": "pie"},
         {"type": "table"}, {"limit": 1}, {"limit": 2}, {"precision": 0},
         {"data_labels": False}]
_fuzz_bad = []
for _ in range(200):
    _source = {"kind": "inline", "data": _rng.choice(_datasets)}
    _spec = dict(_rng.choice(_specs))
    _opt = dict(_rng.choice(_opts))
    try:
        _out = envelope(_source, _spec, _opt)
    except C.ChartError:
        continue
    except Exception as _exc:                 # a fuzz failure, not a crash
        _fuzz_bad.append("%s: %s" % (type(_exc).__name__, _exc))
        continue
    if _out.get("status") != "done":
        continue
    _chart = _out["chart"]
    if _chart.get("mermaid") and C.validate_mermaid(_chart["mermaid"]):
        _fuzz_bad.append("invalid mermaid: %r" % _chart["mermaid"][:80])
    if len(_chart.get("labels") or []) > 60:
        _fuzz_bad.append("%d labels over the cap" % len(_chart["labels"]))
    for _row in (_chart.get("table") or "").splitlines():
        if _row.startswith("|") and _row.count("|") - len(
                __import__("re").findall(r"\\\|", _row)) != 2 + len(
                _chart.get("series") or []):
            _fuzz_bad.append("table row with the wrong cells: %r" % _row[:80])
gate("seeded request fuzz", not _fuzz_bad, _fuzz_bad[:2])

# --- 16. Deterministic -----------------------------------------------------
a = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
             {"time": "date", "value": "price", "agg": "sum"})
b = envelope({"kind": "inline", "data": xml_text, "format": "xml"},
             {"time": "date", "value": "price", "agg": "sum"})
gate("deterministic", a["chart"]["mermaid"] == b["chart"]["mermaid"])

shutil.rmtree(TMP, ignore_errors=True)
failed = [name for name, ok in GATES if not ok]
print("\n%d gates, %d failed" % (len(GATES), len(failed)))
if failed:
    print("failed: " + ", ".join(failed))
sys.exit(1 if failed else 0)
