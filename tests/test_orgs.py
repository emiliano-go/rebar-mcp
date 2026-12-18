#!/usr/bin/env python3
"""Organisation model: accounts, roles, invites, settings, audit, quota.

Every test runs on a throwaway data root. The shared-workspace cases use the
real engine (the same ToolCtl the MCP server serves), because the claim being
tested is that org scope is a workspace scope, not a flag each tool honours:
records written by one member are visible to another member and to nobody
outside the organisation, while the same person's private workspace stays
private.

Run: python3 -m pytest tests/test_orgs.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
"""
import json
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
from rebar_mcp_server.orgs import (OrgStore, ProfileStore,  # noqa: E402
                                  org_workspace, valid_uid)


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_orgs_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def member(root, uid):
    return ToolCtl(user=uid, data=root)


def org_ctl(root, org):
    return ToolCtl(user=org_workspace(org), data=root,
                   settings_root=os.path.join(root, "orgs", org))


def make_org(root, name="Acme", owner="alice"):
    out = member(root, owner).org_create(name)
    assert out["ok"], out
    return out["org"]["id"]


def add_member(root, org, actor, uid, role="member"):
    out = member(root, actor).org_member_add(org, uid, role=role)
    assert out["ok"], out


# ---------------------------------------------------------------- profiles
def test_profile_defaults_and_onboarding(root):
    p = ProfileStore(root)
    got = p.get("alice")
    assert got["id"] == "alice" and got["onboarded"] is False
    assert got["onboarding"] == {"profile": False, "org": False, "scope": False}

    bad = p.set("alice", email="not-an-address")
    assert bad["code"] == "invalid_email"
    assert p.set("alice", display_name="Alice A", email="Alice@Example.com")[
        "profile"]["email"] == "alice@example.com"

    assert p.complete_step("alice", "profile", "Alice A")["complete"] is False
    assert p.complete_step("alice", "org", "acme")["complete"] is False
    done = p.complete_step("alice", "scope", "org")
    assert done["complete"] is True
    assert done["profile"]["onboarded"] is True
    assert done["profile"]["default_scope"] == "org"
    assert p.complete_step("alice", "nope")["code"] == "invalid_step"


def test_profile_is_per_user_and_rejects_org_workspace(root):
    p = ProfileStore(root)
    p.set("alice", display_name="Alice")
    assert p.get("bob")["display_name"] == "bob"
    assert p.get("org-acme")["code"] == "invalid_user"


# ---------------------------------------------------------------- org basics
def test_create_list_and_membership(root):
    s = OrgStore(root)
    made = s.create("Acme Corp", "alice")
    assert made["ok"] and made["org"]["id"] == "acme-corp"
    assert made["org"]["owner"] == "alice"

    assert [o["id"] for o in s.list_for("alice")["orgs"]] == ["acme-corp"]
    assert s.list_for("bob")["orgs"] == []
    assert s.get("acme-corp", "bob")["code"] == "forbidden"

    inv = s.create_invite("acme-corp", "alice", role="member")
    assert inv["ok"] and inv["code"]
    joined = s.accept_invite(inv["code"], "bob")
    assert joined["ok"] and joined["role"] == "member"
    assert [m["user"] for m in s.members("acme-corp", "alice")["members"]] == [
        "alice", "bob"]
    assert s.list_for("bob")["orgs"][0]["role"] == "member"


def test_roles_and_permissions(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    inv = s.create_invite("acme", "alice", role="member")
    s.accept_invite(inv["code"], "bob")
    inv = s.create_invite("acme", "alice", role="viewer")
    s.accept_invite(inv["code"], "carol")

    # a member cannot administer, and a viewer cannot spend a turn
    assert s.create_invite("acme", "bob")["code"] == "forbidden"
    assert s.set_settings("acme", "bob", {"join_mode": "open"})[
        "code"] == "forbidden"
    assert s.consume_turn("acme", "carol")["code"] == "forbidden"
    assert s.scope("acme", "carol", for_turn=True)["code"] == "forbidden"
    assert s.scope("acme", "carol", for_turn=False)["ok"] is True

    # an admin may, and the owner is the only one who can hand over ownership
    assert s.set_role("acme", "alice", "bob", "admin")["ok"]
    assert s.create_invite("acme", "bob")["ok"]
    assert s.set_role("acme", "bob", "carol", "owner")["code"] == "forbidden"
    assert s.set_role("acme", "alice", "bob", "owner")["ok"]
    assert s.members("acme", "alice")["members"][0] == {
        "user": "alice", "role": "admin",
        "joined": s.members("acme", "alice")["members"][0]["joined"],
        "invited_by": None}
    assert s.remove_member("acme", "bob", "bob")["code"] == "forbidden"


def test_owner_cannot_leave_or_be_removed(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    inv = s.create_invite("acme", "alice", role="admin")
    s.accept_invite(inv["code"], "bob")
    assert s.leave("acme", "alice")["code"] == "owner_must_transfer"
    assert s.remove_member("acme", "bob", "alice")["code"] == "forbidden"
    assert s.set_role("acme", "alice", "bob", "owner")["ok"]
    assert s.leave("acme", "bob")["code"] == "owner_must_transfer"
    assert s.leave("acme", "alice")["ok"]


# ---------------------------------------------------------------- invites
def test_invites_are_single_use_capabilities(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    inv = s.create_invite("acme", "alice")
    assert s.accept_invite(inv["code"], "bob")["ok"]
    assert s.accept_invite(inv["code"], "carol")["code"] == "invite_used"
    assert s.accept_invite("bogus", "carol")["code"] == "invite_invalid"

    inv2 = s.create_invite("acme", "alice", max_uses=2)
    assert s.accept_invite(inv2["code"], "carol")["ok"]
    assert s.accept_invite(inv2["code"], "dave")["ok"]

    inv3 = s.create_invite("acme", "alice")
    s.revoke_invite("acme", "alice", inv3["id"])
    assert s.accept_invite(inv3["code"], "erin")["code"] == "invite_revoked"


def test_invite_expiry_and_email_binding(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    inv = s.create_invite("acme", "alice")
    path = os.path.join(root, "orgs", "acme", "invites.json")
    doc = json.load(open(path))
    doc["invites"][inv["id"]]["expires"] = "2020-01-01T00:00:00Z"
    json.dump(doc, open(path, "w"))
    assert s.accept_invite(inv["code"], "bob")["code"] == "invite_expired"

    ProfileStore(root).set("bob", email="bob@example.com")
    bound = s.create_invite("acme", "alice", email="bob@example.com")
    assert s.accept_invite(bound["code"], "carol")[
        "code"] == "invite_email_mismatch"
    assert s.accept_invite(bound["code"], "bob")["ok"]


def test_join_modes_and_member_quota(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    assert s.join("acme", "bob")["code"] == "invite_required"

    assert s.set_settings("acme", "alice", {"join_mode": "open"})["ok"]
    assert s.join("acme", "bob")["ok"]
    assert s.join("acme", "bob")["code"] == "already_member"

    assert s.set_settings("acme", "alice", {"quota": {"max_members": 2}})[
        "ok"]
    assert s.join("acme", "carol")["code"] == "quota_exceeded"

    assert s.set_settings("acme", "alice", {"join_mode": "closed"})["ok"]
    assert s.join("acme", "dave")["code"] == "invite_required"


# ---------------------------------------------------------------- settings
def test_org_caps_defaults_persist_and_isolate(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    s.create("Globex", "bob")

    acme = s.settings("acme", "alice")
    assert acme["ok"]
    # the product defaults are unchanged by organisations: 2k attention, 32k
    # document context
    assert acme["windows"]["attention"]["window"] == 2048
    assert acme["windows"]["document"]["window"] == 32768

    changed = s.set_settings("acme", "alice",
                             {"caps": {"doc_context_window": 65536}})
    assert changed["ok"], changed
    # persisted for a new store/process, and only for this organisation
    assert OrgStore(root).settings("acme", "alice")[
        "windows"]["document"]["window"] == 65536
    assert s.settings("globex", "bob")[
        "windows"]["document"]["window"] == 32768

    bad = s.set_settings("acme", "alice",
                         {"caps": {"doc_context_window": 99999999}})
    assert bad["ok"] is False and bad["code"] == "invalid_caps"
    assert s.settings("acme", "alice")[
        "windows"]["document"]["window"] == 65536

    settings = s.settings("acme", "alice")["settings"]
    assert s.set_settings("acme", "alice",
                          {"default_scope": "org"})["ok"]
    assert s.settings("acme", "alice")["settings"]["default_scope"] == "org"
    assert settings.get("default_scope") == "personal"


def test_org_settings_and_caps_reach_the_shared_workspace(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    s.set_settings("acme", "alice", {"caps": {"doc_context_window": 65536}})
    c = org_ctl(root, "acme")
    assert c._settings_path() == os.path.join(
        root, "orgs", "acme", "settings.json")
    from core_py import harness_caps
    assert harness_caps.document_window(os.path.join(
        root, "orgs", "acme")) == 65536


# ---------------------------------------------------------------- secrets
def test_secrets_are_write_only_and_never_audited(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    inv = s.create_invite("acme", "alice")
    s.accept_invite(inv["code"], "bob")

    assert s.secret_set("acme", "bob", "K", "v")["code"] == "forbidden"
    out = s.secret_set("acme", "alice", "OPENAI_API_KEY", "sk-super-secret")
    assert out["ok"]
    listed = s.secrets_list("acme", "alice")
    assert listed["secrets"][0]["name"] == "OPENAI_API_KEY"
    assert listed["secrets"][0]["set"] is True
    assert "sk-super-secret" not in json.dumps(listed)

    audit = json.dumps(s.audit("acme", "alice"))
    assert "sk-super-secret" not in audit
    assert "OPENAI_API_KEY" in audit
    assert s.secret_delete("acme", "alice", "OPENAI_API_KEY")["ok"]
    assert s.secrets_list("acme", "alice")["secrets"] == []


# ---------------------------------------------------------------- quota
def test_turn_quota_is_enforced_and_shared(root):
    s = OrgStore(root)
    s.create("Acme", "alice")
    s.set_settings("acme", "alice",
                   {"quota": {"turns_per_min": 2, "turns_per_day": 10}})
    assert s.consume_turn("acme", "alice")["ok"]
    assert s.consume_turn("acme", "alice")["ok"]
    third = s.consume_turn("acme", "alice")
    assert third["code"] == "rate_limited" and third["retry_after"] >= 1
    # the counters are on disk, so a second process sees the same budget
    assert OrgStore(root).consume_turn("acme", "alice")["code"] == "rate_limited"
    usage = s.quota("acme", "alice")["usage"]
    assert usage["minute"]["count"] == 2 and usage["total"] == 2


# ---------------------------------------------------------------- shared data
def test_shared_vs_personal_records():
    root = tempfile.mkdtemp(prefix="rebar_org_share_")
    try:
        s = OrgStore(root)
        s.create("Acme", "alice")
        s.create("Globex", "bob")
        inv = s.create_invite("acme", "alice")
        s.accept_invite(inv["code"], "bob")

        acme = org_ctl(root, "acme")
        globex = org_ctl(root, "globex")
        alice = member(root, "alice")
        bob = member(root, "bob")

        acme.do_create("facts", {"title": "office wifi", "value": "acme5"})
        assert [r["value"] for r in acme._load("facts")] == ["acme5"]
        # the same shared workspace answers for every member
        assert bob.org_scope("acme")["ok"] is True
        assert [r["value"] for r in acme._load("facts")] == ["acme5"]
        # personal workspaces and the other organisation are untouched
        assert alice._load("facts") == []
        assert bob._load("facts") == []
        assert globex._load("facts") == []

        alice.do_create("facts", {"title": "home", "value": "alice-only"})
        assert [r["value"] for r in alice._load("facts")] == ["alice-only"]
        assert [(r["title"], r["value"]) for r in acme._load("facts")] == [
            ("office wifi", "acme5")]
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_cross_org_and_platform_admin(root, monkeypatch):
    s = OrgStore(root)
    s.create("Acme", "alice")
    s.create("Globex", "bob")
    inv = s.create_invite("globex", "bob")
    s.accept_invite(inv["code"], "carol")

    assert s.get("globex", "alice")["code"] == "forbidden"
    assert s.scope("globex", "alice")["code"] == "forbidden"
    assert s.settings("globex", "alice")["code"] == "forbidden"
    assert [o["id"] for o in s.list_for("alice")["orgs"]] == ["acme"]

    monkeypatch.setenv("REBAR_ADMIN_USERS", "root")
    all_orgs = s.list_for("root", all_orgs=True)
    assert {o["id"] for o in all_orgs["orgs"]} == {"acme", "globex"}
    assert s.get("globex", "root")["role"] == "platform_admin"


def test_invalid_ids_never_become_paths(root):
    s = OrgStore(root)
    for bad in ("../etc", "a/b", "", ".", "A", "x" * 40):
        assert s.get(bad, "alice")["ok"] is False
    assert valid_uid("alice") and not valid_uid("org-acme")
    assert not os.path.exists(os.path.join(root, "etc"))


def test_org_binding_requires_membership(root, monkeypatch):
    s = OrgStore(root)
    s.create("Acme", "alice")
    monkeypatch.setenv("REBAR_ORG", "acme")
    monkeypatch.setenv("REBAR_STATE", os.path.join(root, "state.json"))
    # a member's workspace may use the organisation layer
    assert member(root, "alice")._org_name() == "acme"
    # a non-member cannot bind to it by naming it in the environment
    assert member(root, "bob")._org_name() is None
    # the shared workspace is the organisation itself
    assert org_ctl(root, "acme")._org_name() == "acme"


def test_memory_rows_keep_their_workspace_owner():
    """Shared memory is owned by the org workspace, never by a member."""
    import memory_ownership

    row = {"tags": ["rebar", "user:org-acme"],
           "metadata": {"rebar_user": "org-acme"}}
    assert memory_ownership.owner_of(row) == "org-acme"
    assert memory_ownership.owned_by(row, "org-acme") is True
    assert memory_ownership.owned_by(row, "alice") is False
    assert memory_ownership.owned_by(row, "bob") is False
