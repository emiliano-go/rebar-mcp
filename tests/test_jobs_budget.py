#!/usr/bin/env python3
"""Standing-job gates: the daily budget and digest delivery.

A budget is counted per job per day from the journal, and a digest is written
under the workspace even when the job id came from an editable archive. Both
used to be plain file handles: the journal read was never closed, and the
digest write used the process locale instead of UTF-8.

Run: python3 tests/test_jobs_budget.py
"""
import json
import os
import sys
import tempfile
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from tools.jobs import JobsMixin  # noqa: E402

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-58s %s %s" % (name, "PASS" if cond else "FAIL", detail))
    if not cond:
        FAIL += 1


class Stub(JobsMixin):
    def __init__(self, data):
        self.data = data


DATA = tempfile.mkdtemp(prefix="jobs_budget_")
ctl = Stub(DATA)
now = datetime(2026, 12, 18, 12, 0, 0)

jp = os.path.join(DATA, "jobs_journal.jsonl")
rows = [
    {"ts": "2026-12-18T08:00:00", "job": "j1"},
    {"ts": "2026-12-18T09:00:00", "job": "j1"},
    {"ts": "2026-12-17T09:00:00", "job": "j1"},
    {"ts": "2026-12-18T09:00:00", "job": "j2"},
]
with open(jp, "w", encoding="utf-8") as fh:
    for row in rows:
        fh.write(json.dumps(row) + "\n")
    fh.write("not json\n")

gate("today's runs for one job are counted",
     ctl._job_budget_ok({"id": "j1", "budget": 3}, now) is True)
gate("the budget is exhausted at the cap",
     ctl._job_budget_ok({"id": "j1", "budget": 2}, now) is False)
gate("another job has its own budget",
     ctl._job_budget_ok({"id": "j2", "budget": 2}, now) is True)
gate("a malformed journal line is skipped, not fatal",
     ctl._job_budget_ok({"id": "j2", "budget": 1}, now) is False)
gate("no journal means no limit",
     Stub(os.path.join(DATA, "empty"))._job_budget_ok(
         {"id": "j1", "budget": 1}, now) is True)

job = {"id": "../../escape", "kind": "remind", "note": "hi"}
fp = ctl._job_deliver(job, "hello \u00e9", now)
digests = os.path.realpath(os.path.join(DATA, "digests"))
gate("the digest lands under the workspace",
     os.path.realpath(fp).startswith(digests + os.sep), fp)
with open(fp, encoding="utf-8") as fh:
    gate("the digest is written as UTF-8", fh.read() == "hello \u00e9\n")
with open(jp, encoding="utf-8") as fh:
    last = json.loads([line for line in fh if line.strip()][-1])
gate("the run is journaled", last.get("job") == job["id"]
     and last.get("file") == fp, last)

print("%d failure(s)" % FAIL)
sys.exit(1 if FAIL else 0)
