#!/usr/bin/env python3
"""An identical create is the same thing said twice, not a second row.

The multiuser metadata (owner/tenant/space/acl) is stamped when a record is
saved, so the first copy carries it and the restatement, compared before the
save, did not. Every repeated create therefore wrote a new row. This gate
creates the same record twice through the chat surface and checks one row,
then checks a real change still makes a second row and a ledger row is still
an occurrence.

Run: python3 tests/test_duplicate_create.py   (or pytest this file)
"""
import os
import tempfile

from rebar_mcp_server import testing

CASE = "create an order for zephyr dune amount 25 due 20/12/2026"


def _ctl():
    return testing.engine_ctl(
        user="dupe", data=tempfile.mkdtemp(prefix="rebar_dupe_"))


def test_identical_create_is_one_record():
    ctl = _ctl()
    first = ctl.handle(CASE)
    second = ctl.handle(CASE)
    assert first["status"] == "done" and second["status"] == "done"
    assert second["record"]["id"] == first["record"]["id"], (first, second)
    assert len(ctl._load_raw("orders")) == 1


def test_a_real_change_is_a_second_record():
    ctl = _ctl()
    first = ctl.handle(CASE)
    second = ctl.handle(CASE.replace("amount 25", "amount 26"))
    assert second["record"]["id"] != first["record"]["id"]
    assert len(ctl._load_raw("orders")) == 2


def test_a_ledger_row_is_an_occurrence():
    ctl = _ctl()
    ctl.handle("add an expense of 12 for coffee today")
    ctl.handle("add an expense of 12 for coffee today")
    assert len(ctl._load_raw("expenses")) == 2


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print("PASS", name)
            except Exception as exc:
                failures += 1
                print("FAIL", name, repr(exc)[:300])
    print("DUPLICATE-CREATE-DONE", "ok" if not failures else "%d failed" % failures)
    raise SystemExit(1 if failures else 0)
