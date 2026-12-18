#!/usr/bin/env python3
"""A CSV export is data, never a formula a spreadsheet will run.

Untrusted values reach an export from uploaded documents and connected
databases. Excel and LibreOffice evaluate a CSV cell that starts with
= + - @ (or a tab/CR), so those cells are written with a leading apostrophe;
a plain negative number keeps its sign because it is a number.
"""
import csv
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("REBAR_TOTEM", "0")

from tools import export_files  # noqa: E402

fails = 0


def gate(name, cond, detail=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(detail)[:140]))
    if not cond:
        fails += 1


work = tempfile.mkdtemp(prefix="rebar_csv_inject_")
path = os.path.join(work, "out.csv")
export_files.write_csv(
    path, ["=header", "amount"],
    [["=HYPERLINK(\"http://evil\")", -5],
     ["@SUM(A1)", "+1"],
     ["+cmd", "-3.5"],
     ["plain", 2]])
with open(path, newline="", encoding="utf-8") as fh:
    rows = list(csv.reader(fh))

gate("a formula header is escaped", rows[0][0] == "'=header", rows[0])
gate("a formula cell is escaped",
     rows[1][0].startswith("'=HYPERLINK"), rows[1])
gate("a negative number keeps its sign", rows[1][1] == "-5", rows[1])
gate("@ is escaped", rows[2][0] == "'@SUM(A1)", rows[2])
gate("+ is escaped", rows[2][1] == "'+1", rows[2])
gate("+ text is escaped", rows[3][0] == "'+cmd", rows[3])
gate("a negative decimal keeps its sign", rows[3][1] == "-3.5", rows[3])
gate("plain text is unchanged", rows[4] == ["plain", "2"], rows[4])

import shutil
shutil.rmtree(work, ignore_errors=True)
print("CSV-INJECTION %s" % ("OK" if not fails else "FAILED %d" % fails))
sys.exit(1 if fails else 0)
