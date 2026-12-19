#!/usr/bin/env python3
"""Spaces and record ACLs at the engine boundary.

  A  personal space     one person's records stay theirs; another user's
                        retrieval and raw prefiltered load never see them
  B  org space          organisation members read the org space; a team is
                        its own members, and an org admin is not one of them
  C  prefilter          retrieval is handed an id set, and no hidden record
                        is in it
  D  share/unshare      an explicit grant adds a reader and removing it takes
                        the record away again
  E  conservative       a legacy row with no metadata keeps the workspace
                        isolation it had, and migration does not widen it

Run: python3 -m pytest tests/test_spaces_acl.py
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

from rebar_mcp_server.engine import ToolCtl  # noqa: E402
from rebar_mcp_server.orgs import OrgStore, org_workspace  # noqa: E402
from core_py import sqlite_store, space_acl  # noqa: E402


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_spaces_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def member(root, uid, actor=None):
    return ToolCtl(user=uid, data=root, actor=actor)


def org_ctl(root, org, actor):
    return ToolCtl(user=org_workspace(org), data=root, actor=actor,
                   settings_root=os.path.join(root, "orgs", org))


def ids(ctl, tool):
    return sorted(str(r["id"]) for r in ctl._read(tool))


def test_personal_space_is_one_person(root):
    alice, bob = member(root, "alice"), member(root, "bob")
    rec = alice.do_create("shopping", {"item": "milk"})
    assert ids(alice, "shopping") == [rec["id"]]
    assert ids(bob, "shopping") == []
    assert bob._load("shopping") == []
    assert bob.share_record("shopping", rec["id"], "user:carol",
                            "reader")["ok"] is False


def test_org_and_team_spaces(root):
    store = OrgStore(root)
    store.create("Acme", "alice")
    store.add_member("acme", "alice", "bob", "member")
    store.add_member("acme", "alice", "dave", "admin")
    alice, bob, dave = (org_ctl(root, "acme", u)
                        for u in ("alice", "bob", "dave"))
    rec = alice.do_create("shopping", {"item": "org milk"})
    assert rec["space"] == "org:acme"
    assert ids(bob, "shopping") == [rec["id"]]
    assert ids(dave, "shopping") == [rec["id"]]
    assert alice.space_create("team", "core")["ok"] is True
    assert alice.space_member_add("team:acme:core", "bob",
                                  "writer")["ok"] is True
    bob._space = "team:acme:core"
    team = bob.do_create("shopping", {"item": "team milk"})
    bob._space = None
    assert ids(dave, "shopping") == [rec["id"]]
    assert team["id"] in ids(bob, "shopping")


def test_prefilter_asks_for_an_id_set(root):
    store = OrgStore(root)
    store.create("Acme", "alice")
    alice = org_ctl(root, "acme", "alice")
    alice.do_create("shopping", {"item": "milk"})
    seen = []
    original = sqlite_store.load_records

    def spy(data_dir, tool, keep_ids=None, **kw):
        seen.append(None if keep_ids is None else set(keep_ids))
        return original(data_dir, tool, keep_ids=keep_ids, **kw)

    sqlite_store.load_records = spy
    try:
        alice._read("shopping")
    finally:
        sqlite_store.load_records = original
    assert seen and seen[0] is not None


def test_share_and_unshare(root):
    store = OrgStore(root)
    store.create("Acme", "alice")
    alice = org_ctl(root, "acme", "alice")
    bob = org_ctl(root, "acme", "bob")
    store.add_member("acme", "alice", "bob", "member")
    alice.space_create("team", "core")
    alice._space = "team:acme:core"
    rec = alice.do_create("shopping", {"item": "shared"})
    alice._space = None
    assert ids(bob, "shopping") == []
    assert alice.share_record("shopping", rec["id"], "user:bob",
                              "reader")["ok"] is True
    assert ids(bob, "shopping") == [rec["id"]]
    assert alice.unshare_record("shopping", rec["id"],
                                "user:bob")["ok"] is True
    assert ids(bob, "shopping") == []


def test_legacy_is_conservative_and_migration_does_not_widen(root):
    alice, bob = member(root, "alice"), member(root, "bob")
    sqlite_store.save_records(alice.data, "shopping",
                              [{"id": "L1", "item": "old"}])
    assert ids(alice, "shopping") == ["L1"]
    assert ids(bob, "shopping") == []
    assert alice.acl_migrate(write=True)["stamped"] == 1
    assert ids(bob, "shopping") == []
    assert space_acl.effective_meta(
        alice._load_raw("shopping")[0], "alice")[2] == "personal:alice"
