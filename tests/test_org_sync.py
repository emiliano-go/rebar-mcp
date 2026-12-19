#!/usr/bin/env python3
"""Offline outbox and monotonic ACL merge: revocation, epochs, conflicts.

The central claim is that a revocation is a tombstone with an epoch, so a
grant written by an offline replica with an older epoch can never resurrect a
removed member - regardless of wall clocks or lamport order.

Run: python3 -m pytest tests/test_org_sync.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
"""
import os
import shutil
import sys
import tempfile

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"

from rebar_mcp_server.org_sync import OrgSyncStore, SyncError  # noqa: E402
from rebar_mcp_server.orgs import OrgStore  # noqa: E402


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_sync_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def replica(root, name):
    store = OrgSyncStore(os.path.join(root, name + ".db"), origin=name)
    store.configure(origin=name)
    return store


# ---------------------------------------------------------------- merge rules
def test_an_offline_grant_cannot_resurrect_a_revoked_member(root):
    a, b = replica(root, "A"), replica(root, "B")
    a.local_grant("bob", "member")
    a.local_revoke("bob")
    b.local_grant("bob", "admin")
    out = a.merge(b.pending()["ops"])
    assert out["applied"] == []
    assert out["conflicts"][0]["reason"] == "revoked"
    bob = a.acl_snapshot()[0]
    assert bob["tombstone"] == 1 and bob["role"] is None


def test_only_an_explicit_regrant_at_a_new_epoch_restores_a_member(root):
    a = replica(root, "A")
    a.local_grant("bob", "member")
    a.local_revoke("bob")
    stale = a.local_grant("bob", "viewer")   # an admin who saw the tombstone
    assert stale["op"]["epoch"] == 2
    row = a.acl_snapshot()[0]
    assert (row["tombstone"], row["role"], row["epoch"]) == (0, "viewer", 2)


def test_a_stale_revocation_does_not_undo_a_newer_grant(root):
    a = replica(root, "A")
    a.local_grant("bob", "member")
    old_revoke = a.local_revoke("bob")
    a.local_grant("bob", "admin")
    out = a.merge([old_revoke["op"]])       # replay of an old op
    assert out["duplicates"] == 1          # it is in the local applied log
    row = a.acl_snapshot()[0]
    assert row["tombstone"] == 0 and row["role"] == "admin"


def test_concurrent_same_epoch_grants_keep_one_and_report_the_other(root):
    a, b = replica(root, "Z"), replica(root, "A")
    a.local_grant("bob", "admin")
    b.local_grant("bob", "viewer")
    out = a.merge(b.pending()["ops"])
    assert out["applied"] == []
    assert out["conflicts"][0]["reason"] == "stale"
    assert a.acl_snapshot()[0]["role"] == "admin"
    assert a.conflict_rows()[0]["op_id"] == "A:1"


def test_merge_is_idempotent(root):
    a, b = replica(root, "A"), replica(root, "B")
    b.local_grant("carol", "member")
    ops = b.pending()["ops"]
    assert len(a.merge(ops)["applied"]) == 1
    again = a.merge(ops)
    assert again["duplicates"] == 1 and again["applied"] == []


def test_outbox_export_and_ack():
    root = tempfile.mkdtemp(prefix="rebar_sync_")
    try:
        a = replica(root, "A")
        a.local_grant("bob", "member")
        a.local_grant("carol", "viewer")
        ops = a.pending()["ops"]
        assert [op["op_id"] for op in ops] == ["A:1", "A:2"]
        assert a.ack([ops[0]["op_id"]])["acked"] == 1
        assert [op["op_id"] for op in a.pending()["ops"]] == ["A:2"]
        assert a.report()["acked"] == 1 and a.report()["pending"] == 1
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_tenant_epoch_cannot_go_backwards(root):
    a = replica(root, "A")
    a.configure(epoch=5)
    with pytest.raises(SyncError) as caught:
        a.configure(epoch=3)
    assert caught.value.code == "epoch_regression"
    assert a.report()["epoch"] == 5


def test_reconcile_applies_grants_and_tombstones_to_a_member_map(root):
    a = replica(root, "A")
    a.local_grant("bob", "admin")
    a.local_revoke("carol")
    members = {"bob": {"role": "member"}, "carol": {"role": "member"},
               "dave": {"role": "owner"}}
    fixed = a.reconcile(members)
    assert fixed["bob"]["role"] == "admin"
    assert "carol" not in fixed
    assert fixed["dave"] == {"role": "owner"}


# ---------------------------------------------------------------- org surface
def test_org_merge_updates_members_and_never_resurrects(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    assert s.add_member("acme", "alice", "bob")["ok"]
    assert s.remove_member("acme", "alice", "bob")["ok"]

    other = replica(root, "B")
    other.local_grant("bob", "admin")
    out = s.sync_merge("acme", "alice", other.pending()["ops"])
    assert out["ok"], out
    assert out["conflicts"][0]["reason"] == "revoked"
    members = {row["user"] for row in s.members("acme", "alice")["members"]}
    assert "bob" not in members
    assert s.sync_conflicts("acme", "alice")["conflicts"]


def test_org_merge_applies_a_grant_and_protects_the_owner(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    other = replica(root, "B")
    other.local_grant("carol", "member")
    other.local_revoke("alice")            # the owner must not be removed
    out = s.sync_merge("acme", "alice", other.pending()["ops"])
    assert out["ok"], out
    members = {row["user"]: row["role"]
               for row in s.members("acme", "alice")["members"]}
    assert members["carol"] == "member"
    assert members["alice"] == "owner"
    reasons = [c["reason"] for c in
               s.sync_conflicts("acme", "alice")["conflicts"]]
    assert "protected" in reasons


def test_org_merge_honours_an_invite_revocation(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    invite = s.create_invite("acme", "alice")
    other = replica(root, "B")
    other.local_invite_revoke(invite["id"])
    out = s.sync_merge("acme", "alice", other.pending()["ops"])
    assert out["ok"] and out["applied"][0]["kind"] == "invite_revoke"
    rows = {row["id"]: row for row in s.invites("acme", "alice")["invites"]}
    assert rows[invite["id"]]["revoked"] is True


def test_org_outbox_records_local_membership_changes(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    s.add_member("acme", "alice", "bob")
    s.remove_member("acme", "alice", "bob")
    ops = s.sync_outbox("acme", "alice")["ops"]
    kinds = [(op["kind"], op["subject"]) for op in ops]
    assert ("grant", "bob") in kinds and ("revoke", "bob") in kinds
    assert s.sync_ack("acme", "alice", [ops[0]["op_id"]])["acked"] == 1
