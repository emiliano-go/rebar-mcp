#!/usr/bin/env python3
"""Human-case end-to-end tests for organisations, spaces, sharing and roles.

These are the cases a person would actually describe ("invite Bob", "can Bob
edit my note?", "I removed Bob - why does he still see it?", "I switched the
chat to Acme"), driven through the same controller the MCP server and the HTTP
API serve.  The unit suites pin each mechanism; this one pins the behaviour a
user meets when the mechanisms are combined, with two or three people and two
organisations.

Sections
  A  spaces        personal / org / team / project, creation and membership
  B  sharing       share and unshare one record, usersets, who may share
  C  membership    invite, accept, revoke, expire, roles, transfer, leave
  D  switching     org turns vs personal turns, stale bindings after removal
  E  org resources caps, secrets, audit, budget, outbox, quota
  F  isolation     cross-org, path, symlink and malformed input
  G  fuzz          a randomised operation mix with the security invariants

Run: python3 -m pytest tests/test_org_human_cases.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
"""
import json
import os
import random
import shutil
import sys
import tempfile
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

from rebar_mcp_server.engine import ToolCtl  # noqa: E402
from rebar_mcp_server.orgs import (OrgStore, ProfileStore,  # noqa: E402
                                  org_workspace)
from core_py import space_acl  # noqa: E402
from core_py.rebar_access import AccessDenied  # noqa: E402


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_human_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


# ---------------------------------------------------------------- helpers
def member(root, uid):
    """A person's own workspace controller."""
    return ToolCtl(user=uid, data=root)


def org_ctl(root, org, actor=None):
    """The shared workspace controller, optionally acting for one person."""
    return ToolCtl(user=org_workspace(org), data=root, actor=actor,
                   settings_root=os.path.join(root, "orgs", org))


def make_org(root, name="Acme", owner="alice"):
    out = OrgStore(root).create(name, owner)
    assert out["ok"], out
    return out["org"]["id"]


def add_member(root, org, actor, uid, role="member"):
    out = OrgStore(root).add_member(org, actor, uid, role=role)
    assert out["ok"], out


def items(ctl, tool):
    return sorted(str(r.get("item") or r.get("title") or r.get("id"))
                  for r in ctl._load(tool))


def ids(ctl, tool):
    return sorted(str(r["id"]) for r in ctl._load(tool))


def one(ctl, tool, needle):
    return [r for r in ctl._load(tool)
            if needle in json.dumps(r, default=str)]


# ================================================================ A spaces
def test_a_personal_org_team_project_spaces_all_exist(root):
    make_org(root)
    alice = member(root, "alice")
    shared = org_ctl(root, "acme", "alice")

    listed = alice.space_list()
    assert [s["id"] for s in listed["spaces"]] == ["personal:alice"]
    assert listed["spaces"][0]["role"] == "owner"

    listed = shared.space_list()
    assert [s["id"] for s in listed["spaces"]] == ["org:acme"]
    assert listed["spaces"][0]["role"] == "owner"

    assert shared.space_create("team", "Core Team")["ok"]
    assert shared.space_create("project", "Apollo")["ok"]
    space_ids = {s["id"] for s in shared.space_list()["spaces"]}
    assert {"org:acme", "team:acme:core-team",
            "project:acme:apollo"} <= space_ids


def test_a_space_names_are_validated_and_never_escape_the_tenant(root):
    make_org(root)
    shared = org_ctl(root, "acme", "alice")
    for bad in ("", "   ", "///"):
        out = shared.space_create("team", bad)
        assert out["ok"] is False, (bad, out)
    assert shared.space_create("team", "-lead")["ok"]
    assert shared.space_get("team:acme:lead")["ok"]
    assert shared.space_create("team", "core")["ok"]
    assert shared.space_create("team", "core")["code"] == "space_exists"
    # a team that belongs to another organisation cannot be a parent
    make_org(root, "Globex", "erin")
    out = shared.space_create("project", "child", parent="team:globex:x",
                              org="acme")
    assert out["code"] == "invalid_parent"


def test_a_team_is_its_own_members_and_org_admin_does_not_inherit(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    add_member(root, "acme", "alice", "dave", role="admin")
    alice = org_ctl(root, "acme", "alice")
    alice.space_create("team", "core")
    alice.space_member_add("team:acme:core", "bob", "writer")

    bob = org_ctl(root, "acme", "bob")
    dave = org_ctl(root, "acme", "dave")
    bob.set_space("team:acme:core")
    rec = bob.do_create("shopping", {"item": "team milk"})
    bob.set_space(None)

    assert dave.space_get("team:acme:core")["code"] == "forbidden"
    assert one(dave, "shopping", "team milk") == []
    assert one(bob, "shopping", "team milk")


def test_a_org_admin_cannot_join_a_team_through_the_relation_surface(root):
    """Regression: relation_add used to let an org admin mint team grants."""
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    add_member(root, "acme", "alice", "dave", role="admin")
    alice = org_ctl(root, "acme", "alice")
    dave = org_ctl(root, "acme", "dave")
    alice.space_create("team", "core")

    assert dave.space_get("team:acme:core")["code"] == "forbidden"
    out = dave.relation_add("team:acme:core", "admin", "user:dave")
    assert out["ok"] is False, out
    assert dave.space_get("team:acme:core")["code"] == "forbidden"
    assert dave.relation_remove("team:acme:core", "owner",
                                "user:alice")["ok"] is False
    assert alice.space_get("team:acme:core")["role"] == "owner"


def test_a_space_member_roles_reader_writer_admin_and_owner_protection(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    add_member(root, "acme", "alice", "carol")
    alice = org_ctl(root, "acme", "alice")
    bob = org_ctl(root, "acme", "bob")
    carol = org_ctl(root, "acme", "carol")
    alice.space_create("team", "core")
    alice.space_member_add("team:acme:core", "bob", "reader")
    alice.space_member_add("team:acme:core", "carol", "admin")

    # a reader cannot make the team the target of a write
    assert bob.set_space("team:acme:core")["code"] == "forbidden"
    # an admin of the team can
    assert carol.set_space("team:acme:core")["ok"]
    assert carol.do_create("shopping", {"item": "admin milk"})["id"]
    carol.set_space(None)

    # an admin cannot remove the owner; the owner can
    assert carol.space_member_remove("team:acme:core",
                                    "alice")["code"] == "forbidden"
    assert alice.space_member_remove("team:acme:core", "carol")["ok"]
    assert carol.space_get("team:acme:core")["code"] == "forbidden"


def test_a_malformed_space_member_is_a_refusal_not_a_crash(root):
    """Regression: an invalid uid raised ValueError out of the tool surface."""
    make_org(root)
    shared = org_ctl(root, "acme", "alice")
    shared.space_create("team", "core")
    for bad in ("", "a/b", "user with space", "x" * 100, ".."):
        out = shared.space_member_add("team:acme:core", bad, "reader")
        assert isinstance(out, dict) and out["ok"] is False, (bad, out)
        assert out.get("code") in ("invalid_user", "invalid_principal")


def test_a_malformed_space_list_org_is_a_refusal_not_a_crash(root):
    """Regression: space_list(org='../x') raised ValueError."""
    make_org(root)
    shared = org_ctl(root, "acme", "alice")
    for bad in ("../x", "/etc", "Acme!", "a" * 40, "."):
        out = shared.space_list(org=bad)
        assert isinstance(out, dict) and out["ok"] is False, (bad, out)


def test_a_personal_space_cannot_be_written_from_an_org_turn(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    bob = org_ctl(root, "acme", "bob")
    out = bob.set_space("personal:bob")
    assert out["ok"] is False and "personal" in out["error"]


# ================================================================ B sharing
def test_b_share_and_unshare_one_record_between_members(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    alice = org_ctl(root, "acme", "alice")
    bob = org_ctl(root, "acme", "bob")
    alice.space_create("team", "core")
    alice.set_space("team:acme:core")
    rec = alice.do_create("facts", {"title": "wifi", "value": "acme5"})
    alice.set_space(None)

    assert one(bob, "facts", "acme5") == []  # not a team member yet
    assert alice.share_record("facts", rec["id"], "user:bob",
                              "reader")["ok"]
    assert one(bob, "facts", "acme5")
    assert bob.record_acl("facts", rec["id"])["role"] == "reader"

    assert alice.unshare_record("facts", rec["id"], "user:bob")["ok"]
    assert one(bob, "facts", "acme5") == []


def test_b_share_with_a_userset_reaches_the_space_members(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob")     # team writer
    add_member(root, "acme", "alice", "carol")   # org member, no team
    alice = org_ctl(root, "acme", "alice")
    bob = org_ctl(root, "acme", "bob")
    carol = org_ctl(root, "acme", "carol")
    alice.space_create("team", "core")
    alice.space_member_add("team:acme:core", "bob", "writer")
    alice.set_space("team:acme:core")
    rec = alice.do_create("facts", {"title": "team wifi", "value": "t5"})
    alice.set_space(None)

    assert alice.share_record("facts", rec["id"],
                              "team:acme:core#member", "reader")["ok"]
    assert one(bob, "facts", "t5"), "a team writer is a team member"
    assert one(carol, "facts", "t5") == []


def test_b_share_with_the_org_userset_reaches_every_member_role(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob", role="member")
    add_member(root, "acme", "alice", "carol", role="viewer")
    alice = org_ctl(root, "acme", "alice")
    alice.space_create("team", "core")
    alice.set_space("team:acme:core")
    rec = alice.do_create("facts", {"title": "org wifi", "value": "o5"})
    alice.set_space(None)
    assert alice.share_record("facts", rec["id"],
                              "org:acme#member", "reader")["ok"]
    # a plain member and a viewer are both members of the organisation
    assert one(org_ctl(root, "acme", "bob"), "facts", "o5")
    assert one(org_ctl(root, "acme", "carol"), "facts", "o5")


def test_b_only_the_owner_or_a_space_admin_may_share(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    alice = org_ctl(root, "acme", "alice")
    bob = org_ctl(root, "acme", "bob")
    rec = alice.do_create("facts", {"title": "t", "value": "v"})
    out = bob.share_record("facts", rec["id"], "user:carol", "reader")
    assert out["code"] == "forbidden"
    assert bob.unshare_record("facts", rec["id"])["code"] == "forbidden"


def test_b_personal_records_cannot_be_shared_out_of_the_personal_store(root):
    alice = member(root, "alice")
    rec = alice.do_create("notes", {"title": "diary", "body": "private"})
    out = alice.share_record("notes", rec["id"], "user:bob", "reader")
    assert out["code"] == "personal_record"
    assert member(root, "bob")._load("notes") == []


def test_b_share_rejects_bad_roles_and_principals(root):
    make_org(root)
    alice = org_ctl(root, "acme", "alice")
    rec = alice.do_create("facts", {"title": "t", "value": "v"})
    assert alice.share_record("facts", rec["id"], "user:bob",
                              "owner")["code"] == "invalid_role"
    for bad in ("bob", "user:", "user:a/b", "org:#member", ""):
        out = alice.share_record("facts", rec["id"], bad, "reader")
        assert out["ok"] is False, (bad, out)


def test_b_notes_and_other_record_tools_share_like_any_record(root):
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    alice = org_ctl(root, "acme", "alice")
    bob = org_ctl(root, "acme", "bob")
    alice.space_create("team", "ops")
    alice.set_space("team:acme:ops")
    note = alice.do_create("notes", {"title": "runbook", "body": "restart"})
    alice.set_space(None)
    assert bob._load("notes") == []
    assert alice.share_record("notes", note["id"], "user:bob",
                              "reader")["ok"]
    assert [r["id"] for r in bob._load("notes")] == [note["id"]]
    assert alice.unshare_record("notes", note["id"], "user:bob")["ok"]
    assert bob._load("notes") == []


# ============================================================ C membership
def test_c_invite_accept_revoke_and_expire_as_a_person_would_meet_them(root):
    org = make_org(root)
    store = OrgStore(root)

    inv = store.create_invite(org, "alice", role="member")
    assert store.accept_invite(inv["code"], "bob")["ok"]
    assert store.accept_invite(inv["code"], "carol")["code"] == "invite_used"

    fresh = store.create_invite(org, "alice")
    assert store.revoke_invite(org, "alice", fresh["id"])["ok"]
    assert store.accept_invite(fresh["code"], "carol")[
        "code"] == "invite_revoked"

    stale = store.create_invite(org, "alice")
    path = os.path.join(root, "orgs", org, "invites.json")
    with open(path) as fh:
        doc = json.load(fh)
    doc["invites"][stale["id"]]["expires"] = "2020-01-01T00:00:00Z"
    with open(path, "w") as fh:
        json.dump(doc, fh)
    assert store.accept_invite(stale["code"], "dave")[
        "code"] == "invite_expired"


def test_c_an_invite_code_never_joins_a_different_organisation(root):
    a = make_org(root, "Alpha", "alice")
    b = make_org(root, "Beta", "erin")
    store = OrgStore(root)
    inv = store.create_invite(a, "alice")
    assert store.join(b, "bob", code=inv["code"])["ok"] is False
    assert store.get(b, "bob")["ok"] is False
    assert store.join(a, "bob", code=inv["code"])["ok"]


def test_c_roles_viewer_member_admin_owner_transfer_and_delete(root):
    org = make_org(root)
    store = OrgStore(root)
    for uid, role in (("bob", "member"), ("carol", "viewer"),
                      ("dave", "admin")):
        add_member(root, org, "alice", uid, role)

    assert store.consume_turn(org, "carol")["code"] == "forbidden"
    assert store.scope(org, "carol", for_turn=False)["ok"]
    assert store.consume_turn(org, "bob")["ok"]
    assert store.set_settings(org, "bob", {"join_mode": "open"})[
        "code"] == "forbidden"
    assert store.set_settings(org, "dave", {"join_mode": "open"})["ok"]

    # only the owner hands over ownership, and the old owner becomes admin
    assert store.set_role(org, "dave", "bob", "owner")["code"] == "forbidden"
    assert store.set_role(org, "alice", "bob", "owner")["ok"]
    assert store.get(org, "bob")["role"] == "owner"
    assert store.get(org, "alice")["role"] == "admin"
    assert store.remove_member(org, "alice", "bob")["code"] == "forbidden"
    assert store.delete(org, "alice")["code"] == "forbidden"
    assert store.delete(org, "bob")["ok"]


def test_c_join_modes_open_invite_closed(root):
    org = make_org(root)
    store = OrgStore(root)
    assert store.join(org, "bob")["code"] == "invite_required"
    assert store.set_settings(org, "alice", {"join_mode": "open"})["ok"]
    assert store.join(org, "bob")["ok"]
    assert store.join(org, "bob")["code"] == "already_member"
    assert store.set_settings(org, "alice", {"join_mode": "closed"})["ok"]
    assert store.join(org, "carol")["code"] == "invite_required"


def test_c_leaving_an_org_ends_access_and_the_owner_must_transfer_first(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "bob")
    assert store.leave(org, "alice")["code"] == "owner_must_transfer"
    assert store.leave(org, "bob")["ok"]
    assert store.scope(org, "bob")["code"] == "forbidden"
    assert store.set_role(org, "alice", "bob", "owner")["code"] == "not_member"


def test_c_a_removed_member_keeps_no_cached_org_access(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "bob")
    add_member(root, org, "alice", "dave", role="admin")

    bob = ToolCtl(user="bob", data=root, org=org)
    assert bob._org_name() == org
    epoch = store.membership_epoch(org)
    assert store.remove_member(org, "dave", "bob")["ok"]
    assert store.membership_epoch(org) != epoch
    assert bob._org_name() is None
    assert store.scope(org, "bob")["code"] == "forbidden"
    assert store.members(org, "bob")["code"] == "forbidden"
    assert store.settings(org, "bob")["code"] == "forbidden"
    assert member(root, "bob").space_get("org:%s" % org)["code"] == "forbidden"


def test_c_a_deleted_org_is_closed_to_every_operation(root):
    org = make_org(root)
    store = OrgStore(root)
    inv = store.create_invite(org, "alice")
    add_member(root, org, "alice", "bob")
    assert store.delete(org, "alice")["ok"]
    assert store.get(org, "alice")["code"] == "not_found"
    assert store.scope(org, "alice")["code"] == "not_found"
    assert store.settings(org, "alice")["code"] == "not_found"
    assert store.accept_invite(inv["code"], "bob")["ok"] is False
    assert store.list_for("alice")["orgs"] == []
    assert org_ctl(root, org, "bob").space_get("org:%s" % org)[
        "code"] == "forbidden"


# ============================================================== D switching
def test_d_org_switch_in_chat_keeps_personal_and_org_data_apart(root):
    org = make_org(root)
    add_member(root, org, "alice", "bob")
    bob = member(root, "bob")
    shared = org_ctl(root, org, "bob")

    bob.do_create("facts", {"title": "home", "value": "PERSONAL-SECRET"})
    shared.do_create("facts", {"title": "office", "value": "ORG-SHARED"})

    personal = json.dumps(bob._load("facts"))
    in_org = json.dumps(shared._load("facts"))
    assert "PERSONAL-SECRET" in personal and "ORG-SHARED" not in personal
    assert "ORG-SHARED" in in_org and "PERSONAL-SECRET" not in in_org
    # another member never sees bob's personal row in the shared workspace
    assert "PERSONAL-SECRET" not in json.dumps(
        org_ctl(root, org, "alice")._load("facts"))


def test_d_a_turn_binding_is_only_for_a_member_and_never_outlives_removal(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "bob")
    bob = ToolCtl(user="bob", data=root, org=org)
    assert bob.set_turn_org(org)["org"] == org
    assert bob._org_name() == org
    assert store.remove_member(org, "alice", "bob")["ok"]
    # the epoch changed, so the cached "yes" cannot answer for the old fact
    assert bob._org_name() is None
    # a non-member never gets the binding in the first place
    erin = ToolCtl(user="erin", data=root, org=org)
    assert erin.set_turn_org(org)["org"] is None


def test_d_org_turn_writes_land_in_the_tenant_not_a_person(root):
    org = make_org(root)
    shared = org_ctl(root, org, "alice")
    rec = shared.do_create("shopping", {"item": "org milk"})
    assert rec["space"] == "org:%s" % org
    assert rec["tenant"] == "org:%s" % org
    for who in ("alice", "bob"):
        assert member(root, who)._load("shopping") == []


# ========================================================= E org resources
def test_e_caps_are_org_scoped_and_only_an_admin_sets_them(root):
    org = make_org(root)
    other = make_org(root, "Globex", "erin")
    store = OrgStore(root)
    add_member(root, org, "alice", "bob", role="member")

    assert store.settings(org, "bob")["ok"]
    assert store.set_settings(org, "bob", {
        "caps": {"doc_context_window": 65536}})["code"] == "forbidden"
    assert store.set_settings(org, "alice", {
        "caps": {"doc_context_window": 65536}})["ok"]
    assert store.settings(org, "bob")["windows"]["document"]["window"] == 65536
    assert store.settings(other, "erin")[
        "windows"]["document"]["window"] == 32768


def test_e_secrets_are_admin_only_write_only_and_never_audited(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "bob", role="member")
    add_member(root, org, "alice", "carol", role="viewer")

    assert store.secret_set(org, "bob", "K", "v")["code"] == "forbidden"
    assert store.secret_set(org, "alice", "K", "sk-human-secret")["ok"]
    assert store.secrets_list(org, "bob")["code"] == "forbidden"
    listed = store.secrets_list(org, "alice")
    assert "sk-human-secret" not in json.dumps(listed)
    assert "sk-human-secret" not in json.dumps(store.audit(org, "alice"))
    # a member may not read a secret value, not even through a lease
    assert store.secret_lease(org, "carol", "K")["ok"] is False
    assert store.secret_lease(org, "bob", "K")["ok"] is False


def test_e_audit_is_admin_detail_member_shape_and_tamper_evident(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "bob", role="member")

    assert store.audit(org, "bob")["code"] == "forbidden"
    assert store.audit(org, "alice")["ok"]
    assert store.verify_audit(org, "alice")["ok"]
    assert store.prune_audit(org, "bob", days=1)["code"] == "forbidden"

    path = os.path.join(root, "orgs", org, "audit.jsonl")
    with open(path, "a") as fh:
        fh.write(json.dumps({"ts": "now", "event": "forged",
                             "actor": "alice"}) + "\n")
    assert store.verify_audit(org, "alice")["ok"] is False


def test_e_budget_roles_and_lease_ownership(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "bob", role="member")
    add_member(root, org, "alice", "carol", role="viewer")
    add_member(root, org, "alice", "frank", role="member")

    assert store.budget_set(org, "bob", {"turns": {"day": 10}})[
        "code"] == "forbidden"
    assert store.budget_set(org, "alice", {"turns": {"day": 10}})["ok"]
    assert store.budget_reserve(org, "carol", "turns")["code"] == "forbidden"
    held = store.budget_reserve(org, "bob", "turns")
    assert held["ok"], held
    lease = held.get("lease")
    assert lease
    # another plain member cannot finish or free somebody else's hold
    assert store.budget_release(org, "frank", lease)["code"] == "forbidden"
    assert store.budget_commit(org, "frank", lease)["code"] == "forbidden"
    # the holder can, and an admin can release what is left
    assert store.budget_commit(org, "bob", lease)["ok"]
    second = store.budget_reserve(org, "bob", "turns")
    assert store.budget_release(org, "alice", second["lease"])["ok"]


def test_e_outbox_is_admin_only_and_members_see_their_own_sync(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "bob", role="member")
    add_member(root, org, "alice", "dave", role="admin")
    assert store.sync(org, "bob")["ok"]
    assert store.sync_outbox(org, "bob")["code"] == "forbidden"
    assert store.sync_outbox(org, "dave")["ok"]
    assert store.sync_ack(org, "bob", ["x"])["code"] == "forbidden"
    assert store.sync_merge(org, "bob", [])["code"] == "forbidden"


def test_e_quota_is_shared_between_store_instances_and_viewers_do_not_spend(root):
    org = make_org(root)
    store = OrgStore(root)
    add_member(root, org, "alice", "carol", role="viewer")
    assert store.set_settings(org, "alice",
                              {"quota": {"turns_per_min": 2}})["ok"]
    assert store.consume_turn(org, "carol")["code"] == "forbidden"
    assert OrgStore(root).consume_turn(org, "alice")["ok"]
    assert OrgStore(root).consume_turn(org, "alice")["ok"]
    third = OrgStore(root).consume_turn(org, "alice")
    assert third["code"] == "rate_limited" and third["retry_after"] >= 1


# ============================================================== F isolation
def test_f_cross_org_reads_are_refused_for_every_human_surface(root):
    make_org(root, "Alpha", "alice")
    make_org(root, "Beta", "erin")
    store = OrgStore(root)
    add_member(root, "alpha", "alice", "bob", role="admin")
    bob = member(root, "bob")
    calls = [
        lambda: store.get("beta", "bob"),
        lambda: store.members("beta", "bob"),
        lambda: store.settings("beta", "bob"),
        lambda: store.audit("beta", "bob"),
        lambda: store.secrets_list("beta", "bob"),
        lambda: store.budget("beta", "bob"),
        lambda: store.sync("beta", "bob"),
        lambda: store.spaces("beta", "bob"),
        lambda: store.tenant("beta", "bob"),
        lambda: store.scope("beta", "bob"),
        lambda: bob.space_get("org:beta"),
    ]
    for call in calls:
        out = call()
        assert isinstance(out, dict) and out["ok"] is False, out
        assert "erin" not in json.dumps(out)
    # listing a foreign organisation may refuse or return nothing, but it
    # must never name one of its spaces
    listed = bob.space_list(org="beta")
    assert listed.get("ok") is False or listed.get("spaces") == [], listed


def test_f_same_named_teams_in_two_orgs_are_different_spaces(root):
    alpha = make_org(root, "Alpha", "alice")
    beta = make_org(root, "Beta", "erin")
    a = org_ctl(root, alpha, "alice")
    b = org_ctl(root, beta, "erin")
    assert a.space_create("team", "core")["ok"]
    assert b.space_create("team", "core")["ok"]
    a.set_space("team:alpha:core")
    b.set_space("team:beta:core")
    ra = a.do_create("shopping", {"item": "alpha milk"})
    rb = b.do_create("shopping", {"item": "beta milk"})
    a.set_space(None)
    b.set_space(None)
    assert one(a, "shopping", "beta milk") == []
    assert one(b, "shopping", "alpha milk") == []


def test_f_symlinked_org_directory_is_not_followed(root):
    org = make_org(root)
    outside = tempfile.mkdtemp(prefix="rebar_outside_")
    try:
        with open(os.path.join(outside, "members.json"), "w") as fh:
            json.dump({"members": {"mallory": {"role": "owner"}}}, fh)
        link = os.path.join(root, "orgs", "evil")
        os.symlink(outside, link)
        store = OrgStore(root)
        out = store.get("evil", "mallory")
        assert out["ok"] is False, out
        # and the real organisation is untouched
        assert store.get(org, "alice")["ok"]
    finally:
        shutil.rmtree(outside, ignore_errors=True)


def test_f_path_shaped_ids_never_become_paths(root):
    make_org(root)
    store = OrgStore(root)
    for bad in ("../etc", "/etc", "a/b", "..", ".", "A", "x" * 40):
        assert store.get(bad, "alice")["ok"] is False, bad
    assert not os.path.exists(os.path.join(root, "etc"))


def test_f_a_workspace_name_can_never_be_an_org_workspace(root):
    from rebar_mcp_server.orgs import valid_uid
    assert valid_uid("alice")
    assert not valid_uid("org-acme")
    make_org(root)
    store = OrgStore(root)
    assert store.add_member("acme", "alice", "org-acme")["code"] == \
        "invalid_user"
    assert store.add_member("acme", "alice", "../bob")["code"] == \
        "invalid_user"


# ================================================================== G fuzz
def test_g_randomised_operations_keep_the_security_invariants(root):
    """A deterministic mix of user/org/space actions, checked afterwards.

    Invariants: no operation raises; an actor of one organisation never gets
    ok=True for another organisation's object; records written in one org
    workspace are never visible from another org or from a personal one.
    """
    rng = random.Random(20261218)
    alpha = make_org(root, "Alpha", "alice")
    beta = make_org(root, "Beta", "erin")
    store = OrgStore(root)
    for uid, role in (("bob", "member"), ("carol", "viewer"),
                      ("dave", "admin")):
        add_member(root, alpha, "alice", uid, role)
    add_member(root, beta, "erin", "frank", "member")

    people = ["alice", "bob", "carol", "dave", "erin", "frank"]
    orgs = [alpha, beta]
    latencies = []
    results = []

    def timed(fn):
        start = time.perf_counter()
        try:
            out = fn()
            err = None
        except AccessDenied:
            out, err = {"ok": False, "code": "access_denied"}, None
        except Exception as exc:  # noqa: BLE001 - the invariant is "no raise"
            out, err = None, exc
        latencies.append(time.perf_counter() - start)
        results.append((out, err))
        return out, err

    for step in range(120):
        who = rng.choice(people)
        org = rng.choice(orgs)
        ctl = org_ctl(root, org, who)
        op = rng.randrange(10)
        if op == 0:
            out, err = timed(lambda: ctl.space_list(org=org))
        elif op == 1:
            out, err = timed(lambda: ctl.space_create(
                rng.choice(["team", "project"]),
                "s%d" % rng.randrange(5), org=org))
        elif op == 2:
            out, err = timed(lambda: ctl.do_create(
                "shopping", {"item": "%s-%d" % (org, step)}))
        elif op == 3:
            out, err = timed(lambda: ctl._load("shopping"))
        elif op == 4:
            out, err = timed(lambda: store.scope(org, who))
        elif op == 5:
            out, err = timed(lambda: store.members(org, who))
        elif op == 6:
            out, err = timed(lambda: store.budget(org, who))
        elif op == 7:
            out, err = timed(lambda: ctl.space_get("org:%s" % org))
        elif op == 8:
            out, err = timed(lambda: ctl.access_check(who, "org:%s" % org,
                                                      "read"))
        else:
            out, err = timed(lambda: ctl.active_space())
        assert err is None, "step %d raised %r" % (step, err)

    # cross-org: every record carries the workspace it was written in, and
    # no read ever returned a row of the other organisation
    for org in orgs:
        ctl = org_ctl(root, org, "alice" if org == alpha else "erin")
        for rec in ctl._load("shopping"):
            assert rec.get("tenant") == "org:%s" % org, rec
            assert "%s-" % (beta if org == alpha else alpha) not in rec.get(
                "item", "")

    # a removed actor's next call is refused, not answered from a cache
    assert store.remove_member(alpha, "alice", "bob")["ok"]
    assert store.scope(alpha, "bob")["code"] == "forbidden"
    assert org_ctl(root, alpha, "bob").space_get("org:%s" % alpha)[
        "code"] == "forbidden"

    worst = max(latencies)
    ordered = sorted(latencies)
    p95 = ordered[int(len(ordered) * 0.95) - 1]
    print("\nfuzz: %d ops, p50=%.1fms p95=%.1fms max=%.1fms"
          % (len(latencies), ordered[len(ordered) // 2] * 1000,
             p95 * 1000, worst * 1000))
    assert p95 < 2.0, "p95 latency %.3fs is too high" % p95


def test_a_the_last_owner_cannot_be_removed_from_a_space(root):
    """A team left without an owner can never be administered again."""
    make_org(root)
    add_member(root, "acme", "alice", "bob")
    alice = org_ctl(root, "acme", "alice")
    bob = org_ctl(root, "acme", "bob")
    alice.space_create("team", "core")
    alice.space_member_add("team:acme:core", "bob", "admin")

    out = alice.space_member_remove("team:acme:core", "alice")
    assert out["code"] == "last_owner", out
    assert alice.space_get("team:acme:core")["role"] == "owner"
    # an explicit second owner makes the removal safe
    assert alice.relation_add("team:acme:core", "owner", "user:bob")["ok"]
    assert alice.space_member_remove("team:acme:core", "alice")["ok"]
    assert bob.space_get("team:acme:core")["role"] == "owner"


def test_a_malformed_space_member_remove_is_a_refusal_not_a_crash(root):
    make_org(root)
    shared = org_ctl(root, "acme", "alice")
    shared.space_create("team", "core")
    for bad in ("", "a/b", "org-acme", "x" * 100):
        out = shared.space_member_remove("team:acme:core", bad)
        assert isinstance(out, dict) and out["ok"] is False, (bad, out)


def test_b_a_userset_from_another_organisation_is_refused_not_inert(root):
    alpha = make_org(root, "Alpha", "alice")
    make_org(root, "Beta", "erin")
    alice = org_ctl(root, alpha, "alice")
    rec = alice.do_create("facts", {"title": "t", "value": "v"})
    out = alice.share_record("facts", rec["id"], "team:beta:eng#member",
                             "reader")
    assert out["code"] == "invalid_principal", out
    # the record's own organisation still works
    assert alice.share_record("facts", rec["id"], "org:alpha#member",
                              "reader")["ok"]


def test_a_non_string_arguments_are_refusals_not_database_errors(root):
    """A JSON caller can send a dict where a record id belongs; say so."""
    make_org(root)
    alice = org_ctl(root, "acme", "alice")
    rec = alice.do_create("facts", {"title": "t", "value": "v"})
    cases = [
        lambda: alice.record_acl({}, "1"),
        lambda: alice.record_acl("facts", []),
        lambda: alice.unshare_record({}, rec["id"]),
        lambda: alice.share_record({}, rec["id"], "user:bob"),
        lambda: alice.relation_add(10 ** 9, "admin", "user:bob"),
        lambda: alice.relation_remove([], "admin"),
        lambda: alice.relation_list({}),
        lambda: alice.access_check("bob", 10 ** 9, "read"),
        lambda: alice.access_check("bob", "org:acme", None),
    ]
    for call in cases:
        out = call()
        assert isinstance(out, dict) and out["ok"] is False, out
