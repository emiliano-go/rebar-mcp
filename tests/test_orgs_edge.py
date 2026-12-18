#!/usr/bin/env python3
"""Organisation edge cases: expiry, transfer, corruption, aliasing, races.

These are the cases a happy-path suite never reaches: an expiry compared in
the wrong time zone, a member map that is half-written, an invite redeemed
through another organisation's URL, two turns spending one budget at once.
Every case asserts a refusal or an invariant, not just "no crash", because a
silent success is exactly what these paths used to answer.

Run: python3 -m pytest tests/test_orgs_edge.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
"""
import calendar
import contextlib
import json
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

from rebar_mcp_server.orgs import (OrgStore, _atomic_json,  # noqa: E402
                                  _parse_when)


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_orgs_edge_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_org(root, name="Acme", owner="alice"):
    out = OrgStore(root).create(name, owner)
    assert out["ok"], out
    return out["org"]["id"]


def org_file(root, org, name):
    return os.path.join(root, "orgs", org, name)


@contextlib.contextmanager
def timezone(name):
    """Run a block under one local zone, restoring the process's own after."""
    old = os.environ.get("TZ")

    def apply(value):
        if value is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = value
        time.tzset()

    apply(name)
    try:
        yield
    finally:
        apply(old)


# ---------------------------------------------------------------- expiry
def test_expiry_is_utc_whatever_the_local_zone(root):
    stamp = "2026-01-01T00:00:00Z"
    expected = calendar.timegm(time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ"))
    for zone in ("America/Montevideo", "Asia/Tokyo", "UTC"):
        with timezone(zone):
            assert _parse_when(stamp) == expected, zone


def test_an_expired_invite_is_refused_in_every_zone(root):
    s = OrgStore(root)
    org = make_org(root)
    for zone in ("America/Montevideo", "Asia/Tokyo"):
        inv = s.create_invite(org, "alice")
        path = org_file(root, org, "invites.json")
        doc = json.load(open(path))
        doc["invites"][inv["id"]]["expires"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 3600))
        json.dump(doc, open(path, "w"))
        with timezone(zone):
            assert s.accept_invite(inv["code"], "bob")["code"] == (
                "invite_expired"), zone


def test_a_live_invite_is_accepted_in_every_zone(root):
    s = OrgStore(root)
    org = make_org(root)
    for zone in ("America/Montevideo", "Asia/Tokyo"):
        inv = s.create_invite(org, "alice")
        with timezone(zone):
            assert s.accept_invite(inv["code"], "bob")["ok"], zone
        s.remove_member(org, "alice", "bob")


# ---------------------------------------------------------------- invitations
def test_an_invite_code_is_bound_to_the_organisation_in_the_url(root):
    s = OrgStore(root)
    acme = make_org(root, "Acme", "alice")
    globex = make_org(root, "Globex", "bob")
    inv = s.create_invite(acme, "alice")

    out = s.join(globex, "carol", code=inv["code"])
    assert out["code"] == "invite_invalid", out
    assert s.list_for("carol")["orgs"] == []

    # The accept endpoint still treats the code as its own capability.
    assert s.accept_invite(inv["code"], "carol")["org"] == acme


def test_join_with_a_code_for_a_missing_org_is_not_a_join(root):
    s = OrgStore(root)
    make_org(root, "Acme", "alice")
    inv = s.create_invite("acme", "alice")
    assert s.join("nope", "bob", code=inv["code"])["code"] == "not_found"
    assert s.join("../x", "bob", code=inv["code"])["code"] == "invalid_org"
    assert s.list_for("bob")["orgs"] == []


def test_invite_use_count_and_acceptors_are_recorded(root):
    s = OrgStore(root)
    org = make_org(root)
    inv = s.create_invite(org, "alice", max_uses=2)
    assert s.accept_invite(inv["code"], "bob")["ok"]
    assert s.accept_invite(inv["code"], "carol")["ok"]
    assert s.accept_invite(inv["code"], "dave")["code"] == "invite_used"
    row = s.invites(org, "alice")["invites"][0]
    assert row["uses"] == 2 and row["accepted_by"] == ["bob", "carol"]


def test_revocation_beats_a_second_use(root):
    s = OrgStore(root)
    org = make_org(root)
    inv = s.create_invite(org, "alice", max_uses=5)
    assert s.accept_invite(inv["code"], "bob")["ok"]
    assert s.revoke_invite(org, "alice", inv["id"])["ok"]
    assert s.accept_invite(inv["code"], "carol")["code"] == "invite_revoked"


# ---------------------------------------------------------------- transfer
def test_ownership_transfer_is_explicit_and_one_at_a_time(root):
    s = OrgStore(root)
    org = make_org(root, "Acme", "alice")
    assert s.add_member(org, "alice", "bob", role="admin")["ok"]

    # An admin is not the owner, even for their own promotion.
    assert s.set_role(org, "bob", "bob", "owner")["code"] == "forbidden"
    assert s.delete(org, "bob")["code"] == "forbidden"

    assert s.set_role(org, "alice", "bob", "owner")["ok"]
    assert s.get(org, "bob")["org"]["owner"] == "bob"
    roles = {m["user"]: m["role"] for m in s.members(org, "alice")["members"]}
    assert roles == {"alice": "admin", "bob": "owner"}

    # The new owner cannot be demoted or removed; the old one can.
    assert s.set_role(org, "bob", "bob", "admin")["code"] == "forbidden"
    assert s.remove_member(org, "bob", "bob")["code"] == "forbidden"
    assert s.remove_member(org, "bob", "alice")["ok"]
    assert s.leave(org, "bob")["code"] == "owner_must_transfer"
    assert s.delete(org, "bob")["ok"]


def test_a_deleted_org_is_closed_to_every_operation(root):
    s = OrgStore(root)
    org = make_org(root, "Acme", "alice")
    inv = s.create_invite(org, "alice")
    assert s.delete(org, "alice")["ok"]
    closed = [
        s.get(org, "alice"), s.members(org, "alice"), s.settings(org, "alice"),
        s.invites(org, "alice"), s.quota(org, "alice"),
        s.add_member(org, "alice", "bob"), s.join(org, "bob"),
        s.accept_invite(inv["code"], "bob"),
    ]
    assert all(out.get("ok") is False for out in closed), closed
    assert all(out.get("code") in ("not_found", "invite_invalid")
               for out in closed), closed
    assert s.list_for("alice")["orgs"] == []


# ---------------------------------------------------------------- corruption
def test_a_corrupt_members_file_is_never_overwritten(root, monkeypatch):
    monkeypatch.setenv("REBAR_ADMIN_USERS", "root")
    s = OrgStore(root)
    org = make_org(root)
    path = org_file(root, org, "members.json")
    with open(path, "w") as fh:
        fh.write('{"members": {"alice": {"role": "owner"')  # truncated
    before = open(path).read()
    out = s.add_member(org, "root", "bob")
    assert out["code"] == "store_corrupt", out
    assert open(path).read() == before


def test_a_member_entry_that_is_not_an_object_is_refused(root, monkeypatch):
    monkeypatch.setenv("REBAR_ADMIN_USERS", "root")
    s = OrgStore(root)
    org = make_org(root)
    path = org_file(root, org, "members.json")
    json.dump({"version": 1, "members": {
        "alice": {"role": "owner"}, "bob": "admin"}}, open(path, "w"))
    out = s.set_role(org, "root", "bob", "member")
    assert out["code"] == "store_corrupt", out


def test_corrupt_secrets_invites_and_usage_refuse_writes(root):
    s = OrgStore(root)
    org = make_org(root)
    cases = [
        ("secrets.json", lambda: s.secret_set(org, "alice", "K", "v")),
        ("invites.json", lambda: s.create_invite(org, "alice")),
        ("usage.json", lambda: s.consume_turn(org, "alice")),
    ]
    for name, call in cases:
        path = org_file(root, org, name)
        with open(path, "w") as fh:
            fh.write("{not json")
        before = open(path).read()
        out = call()
        assert out["code"] == "store_corrupt", (name, out)
        assert open(path).read() == before, name


def test_a_failed_atomic_write_leaves_no_temporary_file(root):
    directory = os.path.join(root, "staging")
    os.makedirs(directory)
    target = os.path.join(directory, "doc.json")
    with pytest.raises(TypeError):
        _atomic_json(target, {"bad": object()})
    assert os.listdir(directory) == []


# ---------------------------------------------------------------- identity
def test_directory_hides_a_deleted_organisation(root, monkeypatch):
    monkeypatch.setenv("REBAR_ADMIN_USERS", "root")
    s = OrgStore(root)
    alive = make_org(root, "Alive", "alice")
    gone = make_org(root, "Gone", "bob")
    from rebar_mcp_server.orgs import ProfileStore
    ProfileStore(root).set("bob", display_name="Bob")
    assert s.delete(gone, "bob")["ok"]
    rows = {row["id"]: row for row in s.directory("root")["users"]}
    assert rows["alice"]["orgs"] == [alive]
    assert rows["bob"]["orgs"] == []


def test_a_workspace_name_can_never_be_an_org_workspace(root):
    from rebar_mcp_server.orgs import valid_uid
    for name in ("org-acme", "org-", "org-org"):
        assert not valid_uid(name), name
    # And the workspace id of an org cannot be reached through the person path.
    assert OrgStore(root).get("acme", "org-acme")["code"] == "invalid_org" \
        or OrgStore(root).get("acme", "org-acme")["code"] == "not_found"


def test_a_symlinked_org_directory_is_not_followed(root):
    outside = tempfile.mkdtemp(prefix="rebar_orgs_outside_")
    try:
        os.makedirs(os.path.join(root, "orgs"))
        os.symlink(outside, os.path.join(root, "orgs", "evil"))
        out = OrgStore(root).get("evil", "alice")
        assert out["code"] == "invalid_org", out
        assert not os.listdir(outside)
    finally:
        shutil.rmtree(outside, ignore_errors=True)


def test_create_suffixes_past_a_file_that_reserves_the_slug(root):
    os.makedirs(os.path.join(root, "orgs"))
    with open(os.path.join(root, "orgs", "acme"), "w") as fh:
        fh.write("not a directory")
    made = OrgStore(root).create("Acme", "alice")
    assert made["ok"] and made["org"]["id"] == "acme-2", made
    assert open(os.path.join(root, "orgs", "acme")).read() == "not a directory"


# ---------------------------------------------------------------- concurrency
def test_concurrent_turns_spend_one_shared_budget(root):
    s = OrgStore(root)
    org = make_org(root)
    ok = []

    def worker():
        store = OrgStore(root)  # a fresh instance, like another server
        for _ in range(10):
            ok.append(store.consume_turn(org, "alice").get("ok"))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(ok) == 80 and all(ok)
    usage = json.load(open(org_file(root, org, "usage.json")))
    assert usage["total"] == 80
    assert usage["minute"]["count"] == 80


def test_a_member_cannot_outrun_the_org_quota_from_two_stores(root):
    s = OrgStore(root)
    org = make_org(root)
    assert s.set_settings(org, "alice", {"quota": {"turns_per_min": 3}})["ok"]
    other = OrgStore(root)
    answers = [s.consume_turn(org, "alice"), other.consume_turn(org, "alice"),
               s.consume_turn(org, "alice"), other.consume_turn(org, "alice")]
    assert [a.get("ok") for a in answers] == [True, True, True, False]
    assert answers[-1]["code"] == "rate_limited"


def _consume_in_own_process(root, org, count, queue):
    from rebar_mcp_server.orgs import OrgStore
    store = OrgStore(root)
    ok = all(store.consume_turn(org, "alice").get("ok")
             for _ in range(count))
    queue.put(ok)


def test_turns_from_several_processes_share_one_counter(root):
    if "fork" not in multiprocessing.get_all_start_methods():
        pytest.skip("needs the fork start method")
    ctx = multiprocessing.get_context("fork")
    s = OrgStore(root)
    org = make_org(root)
    queue = ctx.Queue()
    procs = [ctx.Process(target=_consume_in_own_process,
                         args=(root, org, 20, queue)) for _ in range(4)]
    for proc in procs:
        proc.start()
    for proc in procs:
        proc.join(120)
        assert proc.exitcode == 0
    assert [queue.get(timeout=5) for _ in procs] == [True] * 4
    usage = json.load(open(org_file(root, org, "usage.json")))
    assert usage["total"] == 80


# ---------------------------------------------------------------- MCP wire
def test_two_people_and_two_orgs_over_the_mcp_session_surface(root):
    """The same model, reached through the MCP tools/call wire.

    A session is one workspace; the org tools check membership themselves, so
    being able to call one is not being allowed to use it.
    """
    import rebar_mcp_server.server as server

    saved = (dict(server._SESSIONS), list(server._ORDER), dict(server._DEFAULT))
    server._SESSIONS.clear()
    del server._ORDER[:]
    server._DEFAULT.clear()

    def call(name, **args):
        return server.dispatch({"jsonrpc": "2.0", "id": 1,
                                "method": "tools/call",
                                "params": {"name": name,
                                           "arguments": args}})

    def body(res):
        return (res.get("result") or {}).get("structuredContent")

    try:
        alice = body(call("rebar_open_session", user="alice", data=root))
        bob = body(call("rebar_open_session", user="bob", data=root))
        sa, sb = alice["session"], bob["session"]
        ta, tb = alice["session_token"], bob["session_token"]

        def engine(sid, tok, method, *args, **kwargs):
            return body(call("rebar_engine_call", session=sid,
                             session_token=tok, method=method,
                             args=list(args), kwargs=kwargs))

        made = engine(sa, ta, "org_create", "Acme")
        assert made["ok"] and made["org"]["id"] == "acme", made
        assert engine(sb, tb, "org_get", "acme")["code"] == "forbidden"
        assert engine(sb, tb, "org_members", "acme")["code"] == "forbidden"
        assert engine(sb, tb, "org_settings", "acme")["code"] == "forbidden"
        assert engine(sb, tb, "org_secrets", "acme")["code"] == "forbidden"

        inv = engine(sa, ta, "org_invite_create", "acme", role="member")
        assert inv["ok"], inv
        joined = engine(sb, tb, "org_invite_accept", inv["code"])
        assert joined["ok"] and joined["org"] == "acme", joined
        assert engine(sb, tb, "org_get", "acme")["role"] == "member"
        assert engine(sb, tb, "org_member_add", "acme", "carol")[
            "code"] == "forbidden"

        assert engine(sa, ta, "org_member_set_role", "acme", "bob",
                      "admin")["ok"]
        view = engine(sb, tb, "org_invite_create", "acme", role="viewer")
        carol = body(call("rebar_open_session", user="carol", data=root))
        sc, tc = carol["session"], carol["session_token"]
        assert engine(sc, tc, "org_invite_accept", view["code"])["ok"]
        assert engine(sc, tc, "org_scope", "acme", for_turn=True)[
            "code"] == "forbidden"
        assert engine(sc, tc, "org_scope", "acme", for_turn=False)["ok"]

        globex = engine(sb, tb, "org_create", "Globex")
        assert globex["ok"], globex
        assert engine(sa, ta, "org_get", "globex")["code"] == "forbidden"
        assert engine(sc, tc, "org_get", "globex")["code"] == "forbidden"

        assert engine(sb, tb, "org_member_set_role", "globex", "carol",
                      "owner")["code"] == "not_member"
        assert engine(sb, tb, "org_delete", "globex")["ok"]
        assert engine(sb, tb, "org_get", "globex")["code"] == "not_found"
    finally:
        server._SESSIONS.clear()
        server._SESSIONS.update(saved[0])
        server._ORDER[:] = saved[1]
        server._DEFAULT.update(saved[2])
