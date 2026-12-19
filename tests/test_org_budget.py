#!/usr/bin/env python3
"""Durable reserve/commit budgets: scopes, leases, crashes, overspend.

The concurrency cases run real threads and real processes against one SQLite
ledger: the claim is that used + reserved never passes a limit, not that a
single-process counter happens to be right.

Run: python3 -m pytest tests/test_org_budget.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
"""
import multiprocessing
import os
import shutil
import sys
import tempfile
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"

from rebar_mcp_server.org_budget import (  # noqa: E402
    BudgetExceeded, BudgetStore, member_scope, org_scope)
from rebar_mcp_server.orgs import OrgStore  # noqa: E402


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_budget_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def ledger(root):
    return BudgetStore(os.path.join(root, "budget.db"))


# ---------------------------------------------------------------- basics
def test_reserve_commit_release_and_report(root):
    b = ledger(root)
    b.set_limit("org:acme", "turns", "total", 3)
    first = b.reserve(["org:acme"], "turns", amount=2)
    with pytest.raises(BudgetExceeded):
        b.reserve(["org:acme"], "turns", amount=2)
    assert b.report("org:acme")["rows"][0]["remaining"] == 1

    b.commit(first["lease"], amount=1)
    row = b.report("org:acme")["rows"][0]
    assert (row["used"], row["reserved"], row["remaining"]) == (1, 0, 2)

    second = b.reserve(["org:acme"], "turns", amount=2)
    b.release(second["lease"])
    assert b.report("org:acme")["rows"][0]["remaining"] == 2


def test_commit_cannot_exceed_the_reservation(root):
    b = ledger(root)
    lease = b.reserve(["org:acme"], "llm_units", amount=1)
    with pytest.raises(BudgetExceeded):
        b.commit(lease["lease"], amount=5)
    assert b.usage("org:acme", "llm_units") == []
    assert b.commit(lease["lease"])["state"] == "committed"


def test_reserve_is_idempotent_by_request_id(root):
    b = ledger(root)
    b.set_limit("org:acme", "cost_micros", "day", 10)
    first = b.reserve(["org:acme"], "cost_micros", amount=4,
                      request_id="job-17")
    again = b.reserve(["org:acme"], "cost_micros", amount=4,
                      request_id="job-17")
    assert again["lease"] == first["lease"] and again["idempotent"]
    assert b.report("org:acme")["rows"][0]["reserved"] == 4


def test_an_expired_lease_is_reclaimed_and_can_be_rearmed(root):
    b = ledger(root)
    b.set_limit("org:acme", "proactive_runs", "total", 1)
    crashed = b.reserve(["org:acme"], "proactive_runs", lease_seconds=1,
                        request_id="run-9")
    with pytest.raises(BudgetExceeded):
        b.reserve(["org:acme"], "proactive_runs")
    time.sleep(1.1)
    assert b.reclaim_expired()["reclaimed"] == 1
    retry = b.reserve(["org:acme"], "proactive_runs", lease_seconds=5,
                      request_id="run-9")
    assert retry["lease"] == crashed["lease"] and retry.get("rearmed")
    b.commit(retry["lease"])
    assert b.usage("org:acme", "proactive_runs")[0]["used"] == 1


def test_member_and_org_scopes_are_checked_together(root):
    b = ledger(root)
    b.set_limit(org_scope("acme"), "turns", "total", 5)
    b.set_limit(member_scope("acme", "alice"), "turns", "total", 2)
    b.reserve([org_scope("acme"), member_scope("acme", "alice")], "turns")
    b.reserve([org_scope("acme"), member_scope("acme", "alice")], "turns")
    with pytest.raises(BudgetExceeded) as caught:
        b.reserve([org_scope("acme"), member_scope("acme", "alice")], "turns")
    assert caught.value.extra["scope"] == member_scope("acme", "alice")
    # bob is untouched by alice's member budget, only by the org one
    b.reserve([org_scope("acme"), member_scope("acme", "bob")], "turns")


def test_storage_hook_uses_the_same_ledger(root):
    b = ledger(root)
    b.set_limit("org:acme", "storage_bytes", "total", 100)
    b.spend(["org:acme"], "storage_bytes", 60)
    with pytest.raises(BudgetExceeded):
        b.spend(["org:acme"], "storage_bytes", 50)
    b.spend(["org:acme"], "storage_bytes", 40)
    assert b.report("org:acme")["rows"][0]["used"] == 100


# ---------------------------------------------------------------- concurrency
def test_threads_never_overspend_one_limit(root):
    b = ledger(root)
    b.set_limit("org:acme", "turns", "total", 50)
    admitted = []
    refused = []

    def worker():
        store = BudgetStore(b.path)
        for _ in range(20):
            try:
                lease = store.reserve(["org:acme"], "turns")
            except BudgetExceeded:
                refused.append(1)
                continue
            admitted.append(1)
            store.commit(lease["lease"])

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(admitted) == 50
    assert b.usage("org:acme", "turns")[0]["used"] == 50


def _process_worker(path, limit, queue):
    store = BudgetStore(path)
    ok = 0
    for _ in range(30):
        try:
            lease = store.reserve(["org:acme"], "turns")
        except BudgetExceeded:
            continue
        store.commit(lease["lease"])
        ok += 1
    queue.put(ok)


def test_processes_never_overspend_one_limit(root):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("needs the fork start method")
    b = ledger(root)
    b.set_limit("org:acme", "turns", "total", 40)
    ctx = multiprocessing.get_context("fork")
    queue = ctx.Queue()
    procs = [ctx.Process(target=_process_worker,
                        args=(b.path, 40, queue)) for _ in range(8)]
    for proc in procs:
        proc.start()
    got = [queue.get(timeout=60) for _ in procs]
    for proc in procs:
        proc.join(60)
        assert proc.exitcode == 0
    assert sum(got) == 40
    assert b.usage("org:acme", "turns")[0]["used"] == 40


def _crash_after_reserve(path, out_path):
    store = BudgetStore(path)
    lease = store.reserve(["org:acme"], "turns", lease_seconds=1,
                          request_id="crashed-job")
    with open(out_path, "w") as fh:
        fh.write(lease["lease"])
    os._exit(1)


def test_a_crashed_hold_blocks_until_its_lease_expires(root):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("needs the fork start method")
    b = ledger(root)
    b.set_limit("org:acme", "turns", "total", 1)
    ctx = multiprocessing.get_context("fork")
    out_path = os.path.join(root, "lease.txt")
    proc = ctx.Process(target=_crash_after_reserve, args=(b.path, out_path))
    proc.start()
    proc.join(30)
    assert proc.exitcode == 1
    with open(out_path) as fh:
        lease = fh.read()
    # the dead process's hold is still budget: no overspend, no lost limit
    with pytest.raises(BudgetExceeded):
        b.reserve(["org:acme"], "turns")
    time.sleep(1.1)
    retry = b.reserve(["org:acme"], "turns", lease_seconds=30,
                      request_id="crashed-job")
    assert retry["lease"] == lease and retry.get("rearmed")
    b.commit(retry["lease"])
    assert b.usage("org:acme", "turns")[0]["used"] == 1


# ---------------------------------------------------------------- org surface
def test_org_budget_commands_check_membership_and_roles(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    inv = s.create_invite("acme", "alice", role="viewer")
    s.accept_invite(inv["code"], "carol")
    assert s.budget("acme", "alice")["ok"]
    assert s.budget("acme", "carol")["ok"] is True       # a viewer may read
    assert s.budget("acme", "nobody")["code"] == "forbidden"
    assert s.budget_member("acme", "carol", "carol")["ok"]
    assert s.budget_member("acme", "carol", "alice")["code"] == "forbidden"
    assert s.budget_set("acme", "carol",
                        {"turns": 5})["code"] == "forbidden"
    assert s.budget_set("acme", "alice",
                        {"turns": {"minute": 2}})["ok"]
    assert s.budget_reserve("acme", "carol", "turns")["code"] == "forbidden"


def test_setting_a_turn_budget_updates_the_legacy_quota(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    assert s.budget_set("acme", "alice", {"turns": {"minute": 2}})["ok"]
    assert s.get("acme", "alice")["org"]["quota"]["turns_per_min"] == 2
    assert s.consume_turn("acme", "alice")["ok"]
    assert s.consume_turn("acme", "alice")["ok"]
    assert s.consume_turn("acme", "alice")["code"] == "rate_limited"


def test_consume_turn_writes_both_the_counter_and_the_ledger(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    s.set_settings("acme", "alice", {"quota": {"turns_per_day": 5}})
    assert s.consume_turn("acme", "alice")["ok"]
    usage = s.quota("acme", "alice")["usage"]
    assert usage["day"]["count"] == 1 and usage["total"] == 1
    report = s.budget("acme", "alice")
    row = next(r for r in report["rows"]
               if r["unit"] == "turns" and r["period"] == "day")
    assert row["used"] == 1 and row["limit"] == 5
