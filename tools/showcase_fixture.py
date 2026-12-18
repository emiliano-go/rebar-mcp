"""The showcase script's record baseline, as deterministic seed data.

The showcase script (``rebar-showcase-prompts.md``) opens with a baseline:
10 shopping rows, 10 USD expenses totalling 412, 12 meetings with distinct
titles, one contact, and so on.  A live store drifts as people demo on it, so
a run that starts from whatever happens to be on disk cannot match the
script.  This module is that baseline as data: :func:`seed` writes it into a
user workspace and :func:`check` compares a workspace against it.

Records live in ``<data-root>/users/<user>/rebar.db`` (SQLite, the only
storage backend the engine reads).  The ``*.json`` archives beside it are
legacy mirrors, so seeding writes the store and never the mirrors - writing
both would only recreate the drift this fixture exists to remove.

::

    # build a dedicated showcase root (never a live one)
    python3 -m tools.showcase_fixture --data-root /var/tmp/showcase-data

    # verify a root against the baseline
    python3 -m tools.showcase_fixture --data-root /var/tmp/showcase-data --check

    # replace an existing workspace: the backup is written and verified first,
    # and --yes is the explicit confirmation
    python3 -m tools.showcase_fixture --data-root ~/.rebar/tool_data \
        --replace --yes --backup-dir ~/.rebar/backups

``--replace`` refuses to delete anything when the backup cannot be written,
so the live archive is never destroyed without a copy.  The seed is
idempotent: two runs write the same rows.
"""
import argparse
import json
import os
import shutil
import sys
import tarfile
import time

USER = "default"

# ---------------------------------------------------------------------------
# The baseline.  Every row is what the showcase script says is on record
# before any prompt runs; ids are stable so the seed is byte-for-byte
# reproducible and a create's generated id never collides with a seeded one.
# ---------------------------------------------------------------------------
FIXTURE = {
    "shopping": [
        {"id": "s1", "item": "milk", "qty": 1, "unit": "litre",
         "bought": True},
        {"id": "s2", "item": "juice", "qty": 2, "unit": "litres"},
        {"id": "s3", "item": "eggs", "qty": 12, "unit": "units"},
        {"id": "s4", "item": "miel", "qty": 500, "unit": "g"},
        {"id": "s5", "item": "bread", "qty": 1, "unit": "loaf"},
        {"id": "s6", "item": "flour", "qty": 1, "unit": "kg"},
        {"id": "s7", "item": "bananas", "qty": 6, "unit": "units"},
        {"id": "s8", "item": "cookies", "qty": 1, "unit": "pack"},
        {"id": "s9", "item": "rice", "qty": 2, "unit": "kg"},
        {"id": "s10", "item": "coffee", "qty": 500, "unit": "g"},
    ],
    "expenses": [
        {"id": "e1", "item": "coffee", "amount": 6, "currency": "USD"},
        {"id": "e2", "item": "coffee", "amount": 16, "currency": "USD"},
        {"id": "e3", "item": "coffee", "amount": 26, "currency": "USD"},
        {"id": "e4", "item": "coffee", "amount": 36, "currency": "USD"},
        {"id": "e5", "item": "lunch", "amount": 25, "currency": "USD"},
        {"id": "e6", "item": "lunch", "amount": 30, "currency": "USD"},
        {"id": "e7", "item": "taxi", "amount": 18, "currency": "USD"},
        {"id": "e8", "item": "groceries", "amount": 120, "currency": "USD"},
        {"id": "e9", "item": "internet", "amount": 45, "currency": "USD"},
        {"id": "e10", "item": "pharmacy", "amount": 90, "currency": "USD"},
    ],
    "meetings": [
        {"id": "m1", "who": "Ana", "date": "2026-12-08", "time": "10:00",
         "title": "Quarterly budget review with Ana"},
        {"id": "m2", "who": "Nina", "date": "2026-12-09", "time": "14:00",
         "title": "Design review with Nina"},
        {"id": "m3", "who": "Pablo", "date": "2026-12-10", "time": "09:00",
         "title": "Onboarding with Pablo"},
        {"id": "m4", "who": "Leo", "date": "2026-12-11", "time": "11:00",
         "title": "Roadmap planning with Leo"},
        {"id": "m5", "who": "Mia", "date": "2026-12-12", "time": "15:00",
         "title": "Customer interview with Mia"},
        {"id": "m6", "who": "Ana", "date": "2026-12-15", "time": "16:00",
         "title": "Sprint retro with Ana"},
        {"id": "m7", "who": "Pablo", "date": "2026-12-16", "time": "10:30",
         "title": "Hiring sync with Pablo"},
        {"id": "m8", "who": "Nina", "date": "2026-12-17", "time": "13:00",
         "title": "Architecture review with Nina"},
        {"id": "m9", "who": "Leo", "date": "2026-12-18", "time": "09:30",
         "title": "Partner call with Leo"},
        {"id": "m10", "who": "Mia", "date": "2026-12-19", "time": "14:30",
         "title": "Budget check with Mia"},
        {"id": "m11", "who": "Ana", "date": "2026-12-22", "time": "11:00",
         "title": "Release planning with Ana"},
        {"id": "m12", "who": "Pablo", "date": "2026-12-23", "time": "17:00",
         "title": "Year-end review with Pablo"},
    ],
    "contacts": [
        {"id": "c1", "title": "ana", "city": "Montevideo"},
    ],
    "invoices": [
        {"id": "v1", "title": "acme", "amount": 400, "currency": "USD",
         "due": "2026-12-31"},
    ],
    "subscriptions": [
        {"id": "r1", "title": "netflix", "amount": 12, "currency": "EUR",
         "renewal": "2027-01-05"},
    ],
    "books": [
        {"id": "b1", "title": "emma"},
        {"id": "b2", "title": "dune"},
    ],
    "travel": [
        {"id": "t1", "title": "paris"},
        {"id": "t2", "title": "tokyo", "city": "Tokyo"},
        {"id": "t3", "title": "rome"},
    ],
    "jobs": [
        {"id": "j1", "title": "backend"},
        {"id": "j2", "title": "data analyst"},
    ],
    "messages": [
        {"id": "g1", "title": "quarterly"},
        {"id": "g2", "title": "weekly"},
    ],
    "facts": [
        {"id": "f1", "title": "motto", "value": "ship it"},
    ],
    "issues": [
        {"id": "i1", "title": "login redirect bug", "assignee": "Ana",
         "due": "2026-12-11"},
        {"id": "i2", "title": "Q1 demo deck", "assignee": "Pablo",
         "due": "2026-12-22"},
        {"id": "i3", "title": "SSL certificate", "assignee": "Nina",
         "due": "2026-12-19", "done": True},
    ],
}

# The figures the script repeats on stage, computed from FIXTURE so the seed
# and the expectations cannot disagree.
EXPENSES = FIXTURE["expenses"]
EXPENSE_TOTAL = sum(float(r["amount"]) for r in EXPENSES)
EXPENSE_COUNT = len(EXPENSES)
EXPENSE_AVERAGE = round(EXPENSE_TOTAL / EXPENSE_COUNT, 2)
COFFEE_TOTAL = sum(float(r["amount"]) for r in EXPENSES
                   if r["item"] == "coffee")
LUNCH_TOTAL = sum(float(r["amount"]) for r in EXPENSES
                  if r["item"] == "lunch")


def _sqlite_store():
    """core_py's store, from an installed package or the sibling checkout."""
    try:
        from core_py import sqlite_store
        return sqlite_store
    except ImportError:
        pass
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    rebar_home = os.environ.get("REBAR_HOME") or os.path.join(
        os.path.dirname(here), "rebar")
    if os.path.isdir(os.path.join(rebar_home, "core_py")):
        sys.path.insert(0, rebar_home)
        from core_py import sqlite_store
        return sqlite_store
    raise SystemExit(
        "cannot import core_py: put the rebar checkout on PYTHONPATH or set "
        "REBAR_HOME (looked in %r)" % rebar_home)


def user_dir(data_root, user=USER):
    """The workspace for one user under a data root."""
    return os.path.join(os.path.abspath(os.path.expanduser(data_root)),
                        "users", user)


def _existing(user_path):
    """Tool names already stored in a workspace (empty when there is none)."""
    if not os.path.exists(os.path.join(user_path, "rebar.db")):
        return []
    store = _sqlite_store()
    try:
        return store.list_archives(user_path)
    except Exception:
        return []


def seed(data_root, user=USER, replace=False):
    """Write the showcase baseline into ``<data_root>/users/<user>``.

    Refuses to overwrite a workspace that already holds records unless
    ``replace`` is true; replacing is the caller's decision because it
    destroys what was there (the CLI backs it up first).
    """
    store = _sqlite_store()
    ud = user_dir(data_root, user)
    held = _existing(ud)
    if held and not replace:
        raise SystemExit(
            "%s already holds %d tool(s) of records (%s); refusing to "
            "overwrite it. Use --replace (the CLI backs it up first) or a "
            "fresh --data-root." % (ud, len(held), ", ".join(held[:6])))
    if replace and os.path.isdir(ud):
        shutil.rmtree(ud)
    os.makedirs(ud, exist_ok=True)
    for tool, rows in FIXTURE.items():
        store.save_records(ud, tool, [dict(r) for r in rows])
    return {"data_root": os.path.abspath(os.path.expanduser(data_root)),
            "user_dir": ud,
            "tools": {tool: len(rows) for tool, rows in FIXTURE.items()},
            "expenses": {"count": EXPENSE_COUNT, "total": EXPENSE_TOTAL,
                         "average": EXPENSE_AVERAGE}}


def stored(data_root, user=USER):
    """The records this data root holds now, as ``{tool: rows}``."""
    store = _sqlite_store()
    ud = user_dir(data_root, user)
    out = {}
    for tool in store.list_archives(ud):
        loaded = store.load_records(ud, tool)
        out[tool] = loaded[1] if loaded else []
    return out


def check(data_root, user=USER):
    """Mismatches between a workspace and the baseline, as readable lines.

    Compares rows exactly for the seeded tools, plus the figures the script
    quotes (expense count/total/average).  An empty list means the workspace
    is the documented baseline.
    """
    have = stored(data_root, user)
    problems = []
    for tool, want in FIXTURE.items():
        got = have.get(tool) or []
        if got != want:
            problems.append(
                "%s: %d row(s), documented %d" % (tool, len(got), len(want)))
            for i, (g, w) in enumerate(zip(got, want)):
                if g != w:
                    problems.append("  %s[%d]: %r != %r" % (tool, i, g, w))
                    break
    for tool in sorted(set(have) - set(FIXTURE)):
        if have[tool]:
            problems.append("%s: %d row(s) not in the documented baseline"
                            % (tool, len(have[tool])))
    exp = have.get("expenses") or []
    total = sum(float(r.get("amount") or 0) for r in exp)
    if exp and (len(exp) != EXPENSE_COUNT
                or abs(total - EXPENSE_TOTAL) > 1e-9):
        problems.append("expenses: %d rows totalling %g, documented %d "
                        "totalling %g" % (len(exp), total, EXPENSE_COUNT,
                                          EXPENSE_TOTAL))
    return problems


def backup(data_root, user=USER, backup_dir=None):
    """A verified tar.gz of one workspace, written before anything is removed.

    Returns the archive path.  Raises when the archive cannot be written or
    read back, so a caller can never mistake a failed backup for one it may
    delete data behind.
    """
    ud = user_dir(data_root, user)
    if not os.path.isdir(ud):
        raise SystemExit("no workspace to back up at %s" % ud)
    dest = os.path.abspath(os.path.expanduser(
        backup_dir or os.path.join(os.path.expanduser("~"), ".rebar",
                                   "backups")))
    os.makedirs(dest, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(dest, "rebar-%s-%s.tar.gz" % (user, stamp))
    with tarfile.open(path, "w:gz") as tar:
        tar.add(ud, arcname=os.path.join("users", user))
    with tarfile.open(path, "r:gz") as tar:
        names = tar.getnames()
    if not names:
        raise SystemExit("backup %s is empty; refusing to continue" % path)
    return path


def _print_report(summary):
    print("seeded %s" % summary["user_dir"])
    for tool, n in sorted(summary["tools"].items()):
        print("  %-14s %d" % (tool, n))
    e = summary["expenses"]
    print("expenses: %d rows, total %g, average %.2f"
          % (e["count"], e["total"], e["average"]))


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="showcase_fixture",
        description="Seed or check the showcase script's record baseline.")
    ap.add_argument("--data-root", required=True,
                    help="record root (holds users/<user>/rebar.db)")
    ap.add_argument("--user", default=USER)
    ap.add_argument("--check", action="store_true",
                    help="compare an existing root with the baseline; no write")
    ap.add_argument("--replace", action="store_true",
                    help="replace an existing workspace (backed up first)")
    ap.add_argument("--yes", action="store_true",
                    help="explicit confirmation for --replace")
    ap.add_argument("--backup-dir", default=None,
                    help="where the pre-replace backup goes "
                         "(default ~/.rebar/backups)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    args = ap.parse_args(argv)

    if args.check:
        problems = check(args.data_root, args.user)
        out = {"data_root": os.path.abspath(os.path.expanduser(
                   args.data_root)),
               "ok": not problems, "mismatches": problems}
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            print("%s: %s" % (out["data_root"],
                             "matches the showcase baseline" if not problems
                             else "%d mismatch(es)" % len(problems)))
            for line in problems:
                print("  " + line)
        return 0 if not problems else 1

    if args.replace and not args.yes:
        print("--replace deletes the existing workspace; pass --yes to "
              "confirm (a backup is written first)", file=sys.stderr)
        return 2
    saved = None
    if args.replace and _existing(user_dir(args.data_root, args.user)):
        saved = backup(args.data_root, args.user, args.backup_dir)
        print("backed up %s" % saved)
    summary = seed(args.data_root, args.user, replace=args.replace)
    summary["backup"] = saved
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        _print_report(summary)
        if saved:
            print("previous workspace saved at %s" % saved)
    return 0


if __name__ == "__main__":
    sys.exit(main())
