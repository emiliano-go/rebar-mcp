#!/usr/bin/env python3
"""The organisation tenant store: one workspace per org, migration, rollback.

The workspace principal is unchanged (``org-<org>``); what these cases pin is
where its files live and how an existing deployment gets there without losing
anything:

  A  layout       an org workspace resolves under orgs/<org>/data, a person
                  stays under users/<uid>, and the principal is unchanged
  B  migration    the legacy tree is copied and verified, never moved; the
                  marker records files, bytes, hashes and row counts
  C  dual-read    before migration reads resolve to the legacy path, after it
                  to the tenant, and the legacy copy is still intact
  D  rollback     rolling back serves the legacy workspace again, a resolve
                  does not silently re-migrate, and force migrates again
  E  conflicts    a differing target file is kept and reported, not clobbered
  F  verify       the restore drill compares both trees and names a changed file
  G  spaces       the tenant document carries the spaces and their metadata
  H  sharing      records written by one member are read by another through
                  the tenant, while personal workspaces stay separate

Run: python3 -m pytest tests/test_orgs_tenant.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
"""
import hashlib
import json
import os
import shutil
import sqlite3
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

from rebar_mcp_server import tenant  # noqa: E402
from rebar_mcp_server.engine import ToolCtl  # noqa: E402
from rebar_mcp_server.orgs import OrgStore, org_workspace  # noqa: E402


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_tenant_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_org(root, name="Acme", owner="alice"):
    out = OrgStore(root).create(name, owner)
    assert out["ok"], out
    return out["org"]["id"]


def org_ctl(root, org):
    return ToolCtl(user=org_workspace(org), data=root,
                   settings_root=os.path.join(root, "orgs", org))


def member(root, uid):
    return ToolCtl(user=uid, data=root)


def sha(path):
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def seed_legacy(root, org):
    """A legacy org workspace with a JSON archive, a journal and a SQLite db."""
    legacy = os.path.join(root, "users", org_workspace(org))
    os.makedirs(legacy)
    with open(os.path.join(legacy, "facts.json"), "w") as fh:
        json.dump([{"title": "wifi", "value": "acme5"},
                   {"title": "door", "value": "1234"}], fh)
    with open(os.path.join(legacy, "journal_facts"), "w") as fh:
        fh.write(json.dumps({"user": "alice", "op": "create"}) + "\n")
    conn = sqlite3.connect(os.path.join(legacy, "rebar.db"))
    try:
        conn.execute("CREATE TABLE archives (tool TEXT PRIMARY KEY,"
                     " payload TEXT NOT NULL)")
        conn.execute("INSERT INTO archives VALUES ('facts', '[]')")
        conn.execute("INSERT INTO archives VALUES ('notes', '[]')")
        conn.commit()
    finally:
        conn.close()
    return legacy


# ------------------------------------------------------------------ A layout
def test_org_workspace_resolves_to_tenant_and_keeps_principal(root):
    make_org(root)
    ctl = org_ctl(root, "acme")
    assert ctl.user == "org-acme"          # the principal never changes
    assert ctl.data == os.path.join(root, "orgs", "acme", "data")
    assert ctl.settings_root == os.path.join(root, "orgs", "acme")
    # a person is untouched: still their own users/<uid>
    assert member(root, "alice").data == os.path.join(root, "users", "alice")
    # no member-lookalike workspace was created for the org
    assert not os.path.isdir(os.path.join(root, "users", "org-acme"))


# --------------------------------------------------------------- B migration
def test_migration_copies_verifies_and_never_moves(root):
    make_org(root)
    legacy = seed_legacy(root, "acme")
    before = {name: sha(os.path.join(legacy, name))
              for name in os.listdir(legacy)}
    out = tenant.migrate_workspace(root, "acme")
    assert out["ok"] and out["already"] is False, out
    target = os.path.join(root, "orgs", "acme", "data")
    marker = json.load(open(os.path.join(target, tenant.TENANT_MARKER)))
    assert marker["total_files"] == len(before)
    assert marker["total_bytes"] > 0
    rows = {r["path"]: r for r in marker["files"]}
    assert rows["facts.json"]["rows"] == 2
    assert rows["rebar.db"]["rows"] == {"archives": 2}
    for name, digest in before.items():
        if name.endswith(".db"):
            # a live SQLite copy is a backup (data equal, bytes may not be)
            assert tenant._row_count(os.path.join(target, name)) == \
                tenant._row_count(os.path.join(legacy, name))
        else:
            assert sha(os.path.join(target, name)) == digest
        # the source is still there, byte for byte
        assert sha(os.path.join(legacy, name)) == digest
    # idempotent: a second run is a no-op, not a second copy
    again = tenant.migrate_workspace(root, "acme")
    assert again["ok"] and again["already"] is True


# --------------------------------------------------------------- C dual-read
def test_dual_read_window_before_and_after_migration(root):
    make_org(root)
    legacy = seed_legacy(root, "acme")
    # before: the legacy path is what reads resolve to
    assert tenant.workspace_data_dir(root, "org-acme", migrate=False) == legacy
    tenant.migrate_workspace(root, "acme")
    target = os.path.join(root, "orgs", "acme", "data")
    # after: the tenant is canonical, and the legacy copy still exists
    assert tenant.workspace_data_dir(root, "org-acme") == target
    assert os.path.isdir(legacy)
    assert open(os.path.join(legacy, "facts.json")).read() == \
        open(os.path.join(target, "facts.json")).read()


# --------------------------------------------------------------- D rollback
def test_rollback_serves_legacy_again_and_does_not_remigrate(root):
    make_org(root)
    legacy = seed_legacy(root, "acme")
    tenant.migrate_workspace(root, "acme")
    out = tenant.rollback(root, "acme")
    assert out["ok"] and os.path.isdir(out["aside"]), out
    assert not os.path.isdir(os.path.join(root, "orgs", "acme", "data"))
    assert tenant.workspace_data_dir(root, "org-acme") == legacy
    # the explicit rollback is respected: a resolve does not migrate again
    assert tenant.migrate_workspace(root, "acme")["code"] == "rolled_back"
    # ... until an operator asks for it
    assert tenant.migrate_workspace(root, "acme", force=True)["ok"]
    assert tenant.workspace_data_dir(root, "org-acme") == \
        os.path.join(root, "orgs", "acme", "data")


# -------------------------------------------------------------- E conflicts
def test_a_differing_target_file_is_kept_and_reported(root):
    make_org(root)
    legacy = seed_legacy(root, "acme")
    target = os.path.join(root, "orgs", "acme", "data")
    os.makedirs(target)
    with open(os.path.join(target, "facts.json"), "w") as fh:
        fh.write("tenant-live")
    out = tenant.migrate_workspace(root, "acme")
    assert out["ok"]
    assert out["marker"]["conflicts"] == ["facts.json"]
    assert open(os.path.join(target, "facts.json")).read() == "tenant-live"
    assert json.load(open(os.path.join(legacy, "facts.json")))[0]["title"] == \
        "wifi"


# ----------------------------------------------------------------- F verify
def test_verify_is_a_restore_drill(root):
    make_org(root)
    seed_legacy(root, "acme")
    tenant.migrate_workspace(root, "acme")
    good = tenant.verify(root, "acme")
    assert good["ok"] and good["matched"] >= 3, good
    target = os.path.join(root, "orgs", "acme", "data", "facts.json")
    with open(target, "w") as fh:
        fh.write("[]")
    bad = tenant.verify(root, "acme")
    assert not bad["ok"] and bad["changed"] == ["facts.json"]


# ------------------------------------------------------------------ G spaces
def test_spaces_live_in_the_tenant_document(root):
    make_org(root)
    ids = [s["id"] for s in tenant.spaces(root, "acme")]
    assert ids[:4] == ["personal", "team", "project", "org"]
    out = tenant.set_space(root, "acme", "team", name="Acme Team",
                           retention_days=30)
    assert out["ok"]
    team = [s for s in tenant.spaces(root, "acme") if s["id"] == "team"][0]
    assert team["name"] == "Acme Team" and team["retention_days"] == 30
    doc = json.load(open(os.path.join(root, "orgs", "acme", "tenant.json")))
    assert doc["version"] == tenant.TENANT_VERSION and doc["org"] == "acme"
    # tags name the org, the owner and the space for an indexed query
    assert tenant.tenant_tags("acme", "alice") == [
        "org:acme", "user:alice", "space:personal"]
    assert tenant.tenant_tags("acme", "acme") == [
        "org:acme", "user:acme", "space:org"]


# ----------------------------------------------------------------- H sharing
def test_members_share_through_the_tenant_and_people_stay_private(root):
    make_org(root)
    s = OrgStore(root)
    inv = s.create_invite("acme", "alice")
    assert s.accept_invite(inv["code"], "bob")["ok"]

    acme = org_ctl(root, "acme")
    acme.do_create("facts", {"title": "office wifi", "value": "acme5"})
    assert [r["value"] for r in org_ctl(root, "acme")._load("facts")] == ["acme5"]
    assert [r["value"] for r in member(root, "bob")._load("facts")] == []
    assert os.path.exists(os.path.join(
        root, "orgs", "acme", "data", "facts.json"))
    assert not os.path.exists(os.path.join(
        root, "users", "org-acme", "facts.json"))


# ------------------------------------------------------------ I space authority
def test_space_metadata_is_member_readable_and_admin_writable(root):
    make_org(root)
    s = OrgStore(root)
    inv = s.create_invite("acme", "alice")
    assert s.accept_invite(inv["code"], "bob")["ok"]

    listed = s.spaces("acme", "bob")
    assert listed["ok"] and listed["role"] == "member", listed
    assert [x["id"] for x in listed["spaces"]][:4] == [
        "personal", "team", "project", "org"]
    assert s.spaces("acme", "carol")["code"] == "forbidden"

    denied = s.set_space("acme", "bob", "team", name="Bob's Team")
    assert denied["code"] == "forbidden", denied
    changed = s.set_space("acme", "alice", "team", name="Acme Team",
                          retention_days=30)
    assert changed["ok"], changed
    team = [x for x in s.spaces("acme", "bob")["spaces"]
            if x["id"] == "team"][0]
    assert team["name"] == "Acme Team" and team["retention_days"] == 30
    # the change is audited, never with request text
    audit = s.audit("acme", "alice")["events"]
    assert any(row.get("event") == "org.space" for row in audit), audit


# ------------------------------------------------------- J status/rollback API
def test_tenant_status_and_owner_only_rollback(root):
    make_org(root)
    s = OrgStore(root)
    inv = s.create_invite("acme", "alice")
    assert s.accept_invite(inv["code"], "bob")["ok"]

    status = s.tenant("acme", "bob")
    assert status["ok"] and status["mode"] == "tenant", status
    assert status["tenant"] == os.path.join(root, "orgs", "acme", "data")
    assert s.tenant("acme", "carol")["code"] == "forbidden"
    assert s.rollback_tenant("acme", "bob")["code"] == "forbidden"
    assert tenant.ensure_tenant(root, "acme")["mode"] == "tenant"

    out = s.rollback_tenant("acme", "alice")
    assert out["ok"] and os.path.isdir(out["aside"]), out
    after = s.tenant("acme", "alice")
    assert after["mode"] == "legacy", after
    assert any(row.get("event") == "org.tenant.rollback"
               for row in s.audit("acme", "alice")["events"])
    # reversible: an explicit force migration brings the tenant back
    assert tenant.migrate_workspace(root, "acme", force=True)["ok"]
    assert s.tenant("acme", "alice")["mode"] == "tenant"


# ------------------------------------------------------- K memory ownership tags
def test_org_turn_memory_tags_name_the_org_and_space(root):
    make_org(root)
    acme = org_ctl(root, "acme")
    tags = acme._memory_tags(["rebar", "user:org-acme"])
    assert "org:acme" in tags and "space:org" in tags, tags
    meta = acme._memory_meta({"rebar": True})
    assert meta["rebar_org"] == "acme" and meta["rebar_space"] == "org", meta
    # a person's private turn gains no organisation tag
    alice = member(root, "alice")
    assert alice._memory_tags(["rebar"]) == ["rebar"]
    assert alice._memory_meta({"rebar": True}) == {"rebar": True}
