#!/usr/bin/env python3
"""Data export from natural language: content, format and source choice.

The export command has three independent decisions, and this suite pins each:

  1. content - "export all" writes the full rows; "export average of sales
                and average per country" writes a computed summary. A
                previous aggregate is never replayed as "all".
  2. format  - named format words pick the writer: xlsx, csv, pdf, docx,
                md, json; pages/printable map to a paginated PDF and say so.
  3. source  - newest uploaded XML/CSV, else the connected database table,
                else the last list/query.

Every generated file is re-opened with a real reader (zipfile + XML for
xlsx/docx, a content-stream text scan for pdf, csv/json for the rest), so a
writer that emits a plausible suffix but a broken file fails here.
"""
import csv
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
# rebar_api (the deployment renderer) and core_py live in the rebar checkout
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(os.path.dirname(HERE)), "rebar")
sys.path.insert(0, os.path.join(REBAR_HOME, "tool_system"))
sys.path.insert(0, REBAR_HOME)
os.environ["REBAR_TOTEM"] = "0"

ROOT = os.path.join(os.environ.get("TMPDIR") or tempfile.gettempdir(),
                    "rebar_export_test")
STAGE = os.path.join(ROOT, "stage")
os.environ["TMPDIR"] = os.path.join(ROOT, "tmp")

import rebar_mcp_server.engine as tool_ctl  # noqa: E402
import rebar_api  # noqa: E402
from tools import docs_layer  # noqa: E402

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-52s %s %s" % (name, "PASS" if cond else "FAIL", detail),
          flush=True)
    if not cond:
        FAIL += 1


shutil.rmtree(ROOT, ignore_errors=True)
os.makedirs(STAGE)
os.makedirs(os.environ["TMPDIR"])

ROWS = [
    ("SO-1001", "Acme Corp", "Widget A", 2, 19.99, "USD", "2026-11-01"),
    ("SO-1002", "Beta LLC", "Gadget B", 1, 249.50, "USD", "2026-11-02"),
    ("SO-1003", "Acme Corp", "Widget A", 5, 19.99, "USD", "2026-12-03"),
    ("SO-1004", "Gamma Inc", "Widget C", 3, 12.25, "USD", "2026-12-04"),
    ("SO-1005", "Delta Ltd", "Gadget B", 2, 249.50, "USD", "2026-11-05"),
    ("SO-1006", "Beta LLC", "Support plan", 1, 99.00, "USD", "2026-12-06"),
    ("SO-1007", "Euro GmbH", "Widget A", 4, 18.00, "EUR", "2026-11-07"),
    ("SO-1008", "Euro GmbH", "Gadget B", 1, 220.00, "EUR", "2026-12-08"),
]
FIELDS = ("order_id", "customer", "product", "quantity", "unit_price",
          "currency", "ordered_at")


def orders_xml(rows):
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<orders>"]
    for oid, cust, prod, qty, price, cur, when in rows:
        out += ["  <order>", "    <order_id>%s</order_id>" % oid,
                "    <customer>%s</customer>" % cust,
                "    <product>%s</product>" % prod,
                "    <quantity>%d</quantity>" % qty,
                "    <unit_price>%.2f</unit_price>" % price,
                "    <currency>%s</currency>" % cur,
                "    <ordered_at>%s</ordered_at>" % when, "  </order>"]
    out.append("</orders>")
    return "\n".join(out) + "\n"


def orders_csv(rows):
    out = [",".join(FIELDS)]
    for row in rows:
        out.append(",".join(str(x) for x in row))
    return "\n".join(out) + "\n"


def stage(name, body):
    path = os.path.join(STAGE, name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    return path


def stage_csv(name, headers, rows):
    path = os.path.join(STAGE, name)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(headers)
        writer.writerows(rows)
    return path


def value(r):
    return r.get("value") or ""


def rendered(r):
    return rebar_api.render(r)


def no_raw_json(r):
    text = rendered(r)
    return not text.lstrip().startswith('{"status"') and \
        '"status": "done"' not in text


def one_download(r):
    ds = r.get("downloads") or []
    return ds[0] if len(ds) == 1 else {}


def xlsx_text(path):
    with zipfile.ZipFile(path) as zf:
        sheet = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
    return sheet


def docx_text(path):
    with zipfile.ZipFile(path) as zf:
        doc = zf.read("word/document.xml")
    root = ET.fromstring(doc)
    return " ".join(t.text or "" for t in root.iter(
        "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}t"))


def pdf_text(path):
    raw = open(path, "rb").read()
    if not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-20:]:
        return ""
    out = []
    for m in re.finditer(rb"\(((?:\\.|[^()])*)\) Tj", raw):
        s = m.group(1).decode("latin-1")
        s = s.replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
        out.append(s)
    return "\n".join(out)


def pdf_ok(path):
    """Magic, EOF, and an xref whose entries point at their own objects."""
    raw = open(path, "rb").read()
    if not raw.startswith(b"%PDF-") or b"%%EOF" not in raw[-20:]:
        return False
    m = re.search(rb"startxref\s+(\d+)", raw)
    if not m:
        return False
    off = int(m.group(1))
    if not raw[off:].startswith(b"xref"):
        return False
    entries = re.findall(rb"(\d{10}) (\d{5}) ([nf])", raw[off:])
    return bool(entries) and all(
        e[2] != b"n"
        or raw[int(e[0]):].startswith(("%d 0 obj" % i).encode())
        for i, e in enumerate(entries[1:], 1))


def package_ok(path):
    """Every XML part of an xlsx/docx package parses (a real reader would)."""
    try:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if name.endswith((".xml", ".rels")):
                    ET.fromstring(zf.read(name))
        return True
    except Exception:
        return False


def package_text(path, part):
    try:
        with zipfile.ZipFile(path) as zf:
            root = ET.fromstring(zf.read(part))
    except Exception:
        return ""
    return " ".join(t.text or "" for t in root.iter())


def csv_rows(path):
    with open(path, newline="", encoding="utf-8") as fh:
        return list(csv.reader(fh))


p_xml = stage("orders.xml", orders_xml(ROWS))
ctl = tool_ctl.ToolCtl(user="alice", data=os.path.join(ROOT, "data"))
exp_dir = os.path.join(ctl.data, "exports")
r = ctl.handle("Read that", files=[("orders.xml", p_xml)])
gate("upload is readable before exporting",
     r.get("status") == "done" and "8 <order> records" in value(r),
     value(r)[:100])

# --- 1. export all: the raw rows, in every named format --------------------
r = ctl.handle("export all as excel")
d = one_download(r)
gate("export all as excel answers and offers the file",
     r.get("status") == "done" and d.get("format") == "xlsx"
     and os.path.isfile(d.get("path") or "") and d.get("label"),
     json.dumps(d)[:160])
sheet = xlsx_text(d["path"]) if d.get("path") else ""
gate("xlsx re-opens with the header and every order id",
     all(x in sheet for x in FIELDS) and "SO-1001" in sheet
     and "SO-1008" in sheet, sheet[:120])

r = ctl.handle("export all as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("csv re-opens with the header and 8 rows",
     rows and rows[0] == list(FIELDS) and len(rows) == 9
     and rows[1][0] == "SO-1001", str(rows[:2])[:140])

r = ctl.handle("export all as json")
d = one_download(r)
payload = json.load(open(d["path"])) if d.get("path") else {}
gate("json re-opens with headers and 8 rows",
     payload.get("headers") == list(FIELDS)
     and len(payload.get("rows") or []) == 8, str(payload)[:120])

r = ctl.handle("export all as markdown")
d = one_download(r)
md = open(d["path"], encoding="utf-8").read() if d.get("path") else ""
gate("markdown re-opens as a table with every row",
     "| order_id |" in md and "| SO-1001 |" in md and "| SO-1008 |" in md,
     md[:100].replace("\n", " / "))

r = ctl.handle("export all as word")
d = one_download(r)
doc = docx_text(d["path"]) if d.get("path") else ""
gate("docx is a valid package with the rows in it",
     d.get("format") == "docx" and "SO-1001" in doc
     and "SO-1008" in doc and "order_id" in doc, doc[:120])

r = ctl.handle("export all as pages")
d = one_download(r)
ptext = pdf_text(d["path"]) if d.get("path") else ""
gate("pages maps to a readable paginated PDF",
     d.get("format") == "pdf" and "SO-1001" in ptext
     and pdf_ok(d["path"])
     and ".pages file is not produced" in value(r),
     ptext[:100].replace("\n", " / "))

r = ctl.handle("export")
d = one_download(r)
gate("a bare export defaults to the spreadsheet",
     d.get("format") == "xlsx" and "Excel" in value(r),
     value(r)[:120])

# --- 2. export a summary, not the rows -------------------------------------
r = ctl.handle("export average of sales and average per country as pdf")
d = one_download(r)
ptext = pdf_text(d["path"]) if d.get("path") else ""
gate("multi-metric summary is one PDF",
     d.get("format") == "pdf" and "Average order value" in ptext
     and "not available: no country" in ptext,
     ptext[:200].replace("\n", " / "))
gate("summary does not contain raw rows",
     "SO-1001" not in ptext and "Acme Corp" not in ptext, ptext[:120])
gate("missing field is refused in the answer text",
     "no country field" in value(r) or "no such field" in value(r),
     value(r)[:160])

r = ctl.handle("export average sales as spreadsheet")
d = one_download(r)
sheet = xlsx_text(d["path"]) if d.get("path") else ""
gate("summary spreadsheet holds averages, not rows",
     d.get("format") == "xlsx" and "Average" in sheet
     and "SO-1001" not in sheet, sheet[:160])

# a summary table reads like the on-screen one: highest value first, so the
# biggest group is not buried between two alphabetical neighbours
r = ctl.handle("export average sales as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
vals = []
for row in rows[1:]:
    try:
        vals.append(float(str(row[2]).replace(",", "")))
    except (IndexError, ValueError):
        pass
gate("summary rows are ordered by value, highest first",
     len(vals) >= 2 and vals == sorted(vals, reverse=True), str(rows)[:200])

r = ctl.handle("export average per country as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("a summary with no matching dimension refuses honestly",
     any("not available: no country field" in ",".join(row)
         for row in rows), str(rows)[:160])

# --- 2b. a record list is a source too -------------------------------------
ctl.handle("add milk to my shopping list")
r = ctl.handle("list my shopping list")
gate("record list is answerable before exporting",
     r.get("status") == "done" and bool(r.get("records")),
     json.dumps(r)[:120])
r = ctl.handle("export this list as json")
d = one_download(r)
payload = json.load(open(d["path"])) if d.get("path") else {}
gate("a record list exports its records",
     payload.get("headers") and any(
         "milk" in " ".join(str(c) for c in row).lower()
         for row in payload.get("rows") or []),
     str(payload)[:160])

# --- 2c. an uploaded CSV is a data file like the XML -----------------------
p_csv = stage("orders.csv", orders_csv(ROWS))
ctl.handle("Read that file", files=[("orders.csv", p_csv)])
r = ctl.handle("export all as json")
d = one_download(r)
payload = json.load(open(d["path"])) if d.get("path") else {}
gate("CSV upload exports the same 8 records",
     payload.get("headers") == list(FIELDS)
     and len(payload.get("rows") or []) == 8, str(payload)[:120])

# --- 3. source: database table and the last list ---------------------------
# a separate workspace: an uploaded file deliberately outranks a database in
# the same one, and this section is about the database source
ctl_db = tool_ctl.ToolCtl(user="carol", data=os.path.join(ROOT, "dbdata"))
dbpath = os.path.join(ROOT, "shop.db")
conn = sqlite3.connect(dbpath)
conn.execute("create table orders (order_id text, country text, "
             "amount real, ordered_at text)")
conn.executemany("insert into orders values (?,?,?,?)", [
    ("A1", "UY", 100.0, "2026-01-02"), ("A2", "UY", 50.0, "2026-02-02"),
    ("A3", "US", 200.0, "2026-01-05"), ("A4", "US", 25.0, "2026-03-05")])
conn.commit()
conn.close()
r = ctl_db.handle("connect database %s" % dbpath)
gate("database connects", r.get("status") == "done", rendered(r)[:80])

r = ctl_db.handle("how much sales by country")
gate("grouped database answer is a list to export",
     r.get("status") == "done" and "US" in rendered(r)
     and "UY" in rendered(r), rendered(r)[:100])
r = ctl_db.handle("export this list as xlsx")
d = one_download(r)
sheet = xlsx_text(d["path"]) if d.get("path") else ""
gate("'this list' exports the grouped result, not raw rows",
     "US" in sheet and "225" in sheet and "<t>A3</t>" not in sheet,
     sheet[:160])

r = ctl_db.handle("export the orders table as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("a named database table exports all its rows",
     rows and rows[0] == ["order_id", "country", "amount", "ordered_at"]
     and len(rows) == 5 and any(r0[0] == "A4" for r0 in rows[1:]),
     str(rows[:2])[:140])

r = ctl_db.handle("export average sales by country as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("database summary is per country, not raw",
     any(row and row[1] == "US" and row[2] == "112.50" for row in rows)
     and any(row and row[1] == "UY" and row[2] == "75.00" for row in rows)
     and not any("A3" in ",".join(row) for row in rows), str(rows)[:200])

r = ctl_db.handle("export all as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("'export all' after a summary goes back to the raw table",
     any(row and row[0] == "A1" for row in rows)
     and len(rows) == 5, str(rows[:2])[:140])

# --- 4. nothing to export is an honest abstain -----------------------------
ctl2 = tool_ctl.ToolCtl(user="bob", data=os.path.join(ROOT, "empty"))
r = ctl2.handle("export all as excel")
gate("export with no source abstains instead of inventing data",
     r.get("status") == "abstain" and "nothing to export" in json.dumps(r),
     json.dumps(r)[:160])

# --- 5. every answer is prose, and every download is a real file -----------
asked = ["export all as excel", "export all as csv", "export all as json",
         "export all as markdown", "export all as word",
         "export all as pages", "export",
         "export average of sales and average per country as pdf",
         "export average sales as spreadsheet",
         "export average per country as csv",
         "export this list as xlsx", "export the orders table as csv"]
bad, bad_paths = [], []
for q in asked:
    r = ctl.handle(q)
    if not no_raw_json(r):
        bad.append(q)
    for d in r.get("downloads") or []:
        path = d.get("path") or ""
        if not (os.path.isabs(path) and os.path.dirname(path) == exp_dir
                and d.get("label") and d.get("format")):
            bad_paths.append((q, path))
gate("export answers never render raw JSON", bad == [], str(bad))
gate("every download is labelled and absolute inside exports",
     bad_paths == [], str(bad_paths))
missing = []
for name in os.listdir(exp_dir):
    path = os.path.join(exp_dir, name)
    if not os.path.isfile(path) or os.path.getsize(path) == 0:
        missing.append(name)
gate("every generated export exists and is non-empty",
     missing == [] and len(os.listdir(exp_dir)) >= 10,
     "%d files, missing %s" % (len(os.listdir(exp_dir)), missing))

# --- 6. edge cases the first version of this suite did not reach -----------
# every case gets its own workspace: an export remembers the last list, and a
# shared one would let an earlier case answer for a later one
def edge_ctl(name):
    return tool_ctl.ToolCtl(user=name, data=os.path.join(ROOT, "edge_" + name))


# 6a. re-exporting the same prompt is idempotent: same path, same bytes
ctl_i = edge_ctl("ida")
p = stage("iorders.xml", orders_xml(ROWS))
ctl_i.handle("Read that", files=[("iorders.xml", p)])
r1 = ctl_i.handle("export all as json")
r2 = ctl_i.handle("export all as json")
d1, d2 = one_download(r1), one_download(r2)
same = bool(d1.get("path") and d1.get("path") == d2.get("path")
            and open(d1["path"], "rb").read()
            == open(d2["path"], "rb").read())
gate("re-exporting the same prompt is idempotent", same, str(d1.get("path")))

# 6b. plural metric words are still a summary, not a replay of the rows
ctl_p = edge_ctl("paula")
p = stage("porders.xml", orders_xml(ROWS))
ctl_p.handle("Read that", files=[("porders.xml", p)])
r = ctl_p.handle("export averages as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("plural 'averages' exports a summary, not the raw rows",
     rows and rows[0] == ["Metric", "Group", "Value", "Records"]
     and any(str(row[0]).startswith("Average order value")
             and row[2] != "-" for row in rows[1:]),
     str(rows)[:160])

# 6c. a numeric id column is not the measure a bare average means
ctl_a = edge_ctl("amy")
p = stage_csv("aorders.csv", ["id", "amount", "country"],
              [[1, 10, "US"], [2, 20, "US"], [3, 20, "UY"]])
ctl_a.handle("Read that file", files=[("aorders.csv", p)])
r = ctl_a.handle("export average per country as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("a bare average skips a numeric id column",
     any(row[:3] == ["Average amount per country", "US", "15.00"]
         for row in rows)
     and any(row[:3] == ["Average amount per country", "UY", "20.00"]
             for row in rows), str(rows)[:200])

# 6d. the newest upload wins even when it is empty; a blank file abstains
ctl_e = edge_ctl("emma")
p = stage("eorders.xml", orders_xml(ROWS))
ctl_e.handle("Read that", files=[("eorders.xml", p)])
ctl_e.handle("export all as csv")
p = stage("eempty.csv", "order_id,customer,amount\n")
ctl_e.handle("Read that file", files=[("eempty.csv", p)])
r = ctl_e.handle("export all as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("an empty upload exports its own header, not older rows",
     rows == [["order_id", "customer", "amount"]]
     and "0 records" in value(r), str(rows)[:120])
p = stage("eblank.csv", "")
ctl_e.handle("Read that file", files=[("eblank.csv", p)])
r = ctl_e.handle("export all as csv")
gate("a blank upload abstains rather than replaying older data",
     r.get("status") == "abstain" and "eblank.csv" in json.dumps(r),
     json.dumps(r)[:160])

# 6e. an unknown named format is refused, never silently swapped for xlsx
ctl_u = edge_ctl("uma")
p = stage("uorders.xml", orders_xml(ROWS[:1]))
ctl_u.handle("Read that", files=[("uorders.xml", p)])
r = ctl_u.handle("export all as tsv")
gate("an unknown named format is refused, not silently swapped",
     r.get("status") == "abstain" and "tsv" in json.dumps(r).lower()
     and "CSV" in json.dumps(r), json.dumps(r)[:160])

# 6f. the row cap applies to a file source too, and says it did
ctl_c = edge_ctl("carl")
p = stage("corders.xml", orders_xml(ROWS))
ctl_c.handle("Read that", files=[("corders.xml", p)])
old_cap = docs_layer._EXPORT_MAX_ROWS
try:
    docs_layer._EXPORT_MAX_ROWS = 3
    r = ctl_c.handle("export all as csv")
finally:
    docs_layer._EXPORT_MAX_ROWS = old_cap
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("a file export over the row cap is cut and says so",
     len(rows) == 4 and "Only the first 3 records" in value(r),
     "%d rows, %s" % (len(rows), value(r)[:100]))

# 6g. one record is singular in the answer
ctl_g = edge_ctl("gina")
p = stage("gone.csv", "order_id,customer,amount\nX1,Solo,10.5\n")
ctl_g.handle("Read that file", files=[("gone.csv", p)])
r = ctl_g.handle("export all as csv")
gate("a one-record export says record, not records",
     "1 record from" in value(r) and "1 records" not in value(r),
     value(r)[:120])

# 6h. control characters cannot break the zip-based formats, and a CR or
# newline stays inside its markdown cell
ctl_n = edge_ctl("nina")
nasty = [["N1", "a,b", "line1\nline2", "pipe|value", 'quote"d',
          "cr\rhere", "ctrl\x01char", "emoji \U0001F600"],
         ["N2", "\u00fc\u00f1\u00ee", "&<>", "", "back\\slash",
          "x", "y", "\u6f22\u5b57"]]
p = stage_csv("nasty.csv", ["id", "comma", "newline", "pipe", "quote",
                            "cr", "ctrl", "emoji"], nasty)
ctl_n.handle("Read that file", files=[("nasty.csv", p)])
r = ctl_n.handle("export all as word")
d = one_download(r)
gate("docx with a control character is a well-formed package",
     package_ok(d.get("path") or "")
     and "ctrlchar" in package_text(d["path"], "word/document.xml"),
     d.get("path") or "")
r = ctl_n.handle("export all as excel")
d = one_download(r)
gate("xlsx with a control character is a well-formed package",
     package_ok(d.get("path") or "")
     and "ctrlchar" in package_text(d["path"], "xl/worksheets/sheet1.xml"),
     d.get("path") or "")
r = ctl_n.handle("export all as markdown")
d = one_download(r)
md = open(d["path"], encoding="utf-8").read() if d.get("path") else ""
gate("markdown keeps a CR or newline inside one table row",
     "\r" not in md and "cr here" in md and "line1 line2" in md,
     repr(md[:160]))
r = ctl_n.handle("export all as csv")
d = one_download(r)
rows = csv_rows(d["path"]) if d.get("path") else []
gate("csv quoting round-trips comma, quote, newline and unicode",
     len(rows) == 3 and rows[1][1:5] == ["a,b", "line1\nline2",
                                       "pipe|value", 'quote"d']
     and rows[1][7] == "emoji \U0001F600" and rows[2][7] == "\u6f22\u5b57",
     str(rows[:2])[:200])
r = ctl_n.handle("export all as json")
d = one_download(r)
payload = json.load(open(d["path"])) if d.get("path") else {}
gate("json escaping round-trips the same values",
     (payload.get("rows") or [])[0][1:5] == ["a,b", "line1\nline2",
                                            "pipe|value", 'quote"d']
     and (payload.get("rows") or [])[1][7] == "\u6f22\u5b57",
     str(payload)[:200])

# 6i. a newline in a source name stays out of the markdown heading
ctl_t = edge_ctl("tom")
p = stage("tweird\nname.xml", orders_xml(ROWS[:1]))
ctl_t.handle("Read that file", files=[("tweird\nname.xml", p)])
r = ctl_t.handle("export all as markdown")
d = one_download(r)
md = open(d["path"], encoding="utf-8").read() if d.get("path") else ""
gate("a source name with a newline stays one heading line",
     md.splitlines()[:1] == ["# tweird name.xml - all data"],
     repr(md[:80]))

# 6j. two long source names that share their first 60 characters must not
# share one export path (the second used to overwrite the first)
ctl_s = edge_ctl("sam")
prefix = "very-long-common-prefix-" * 4
name_a, name_b = prefix + "alpha.xml", prefix + "beta.xml"
ctl_s.handle("Read that", files=[(name_a, stage(name_a, orders_xml(ROWS[:1])))])
r = ctl_s.handle("export all as csv")
path_a = one_download(r).get("path") or ""
ctl_s.handle("Read that", files=[(name_b, stage(name_b, orders_xml(ROWS[1:2])))])
r = ctl_s.handle("export all as csv")
path_b = one_download(r).get("path") or ""
kept_a = open(path_a, encoding="utf-8").read() if path_a else ""
gate("two long source names do not overwrite each other",
     path_a and path_b and path_a != path_b and "SO-1001" in kept_a
     and "SO-1002" in open(path_b, encoding="utf-8").read(),
     "%s vs %s" % (os.path.basename(path_a), os.path.basename(path_b)))

print("\n%s: %d" % ("EXPORT-DONE" if not FAIL else "EXPORT-FAIL", FAIL))
sys.exit(1 if FAIL else 0)
