#!/usr/bin/env python3
"""Shared learning/routine scoping: tenancy, provenance, roles, migration.

The organisation is the tenant: one learning layer per organisation, read only
by its current members, changed only by a role that may change it, with the
provenance of every change kept beside the entry. These tests drive the real
engine (the same ToolCtl the MCP server serves) on throwaway data roots.

Run: python3 -m pytest tests/test_org_learning_scope.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
"""
import json
import os
import shutil
import sys
import tempfile
import threading

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"

from rebar_mcp_server import server, testing  # noqa: E402
from rebar_mcp_server.orgs import OrgStore  # noqa: E402


@pytest.fixture()
def root():
    path = tempfile.mkdtemp(prefix="rebar_org_learning_")
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("REBAR_ORG", raising=False)


def ctl(root, uid="alice", org=None):
    return testing.engine_ctl(user=uid, data=root, org=org)


def make_org(root, name="Acme", owner="alice"):
    out = OrgStore(root).create(name, owner)
    assert out["ok"], out
    return out["org"]["id"]


def add_member(root, org, actor, uid, role="member"):
    out = OrgStore(root).add_member(org, actor, uid, role=role)
    assert out["ok"], out
    return out


def rows(word, users, uses=2):
    return [{"verdict": "accepted", "text": "zz %s 20 lunch" % word,
             "proposal": "zz 20 lunch", "user": u}
            for u in users for _ in range(uses)]


def pending_word(c, word, users=("alice", "bob", "carol")):
    """Put one proposal in the organisation's pending file."""
    c._private_json(c._org_pending_path(),
                    {"candidates": [{"word": word, "users": len(users),
                                     "uses": 6, "lineage": sorted(users),
                                     "source": "journal"}]})


# ---------------------------------------------------------------- tenancy
def test_cross_org_isolation(root):
    """A word promoted in one organisation is invisible in another."""
    acme = make_org(root, "Acme")
    globex = make_org(root, "Globex", owner="carol")
    add_member(root, acme, "alice", "bob")
    add_member(root, acme, "alice", "carol")
    add_member(root, globex, "carol", "alice")

    in_acme = ctl(root, "alice", org=acme)
    in_globex = ctl(root, "alice", org=globex)
    pending_word(in_acme, "kindly")
    out = in_acme.promote_word("kindly")
    assert out["ok"], out

    assert "kindly" in in_acme._org_phrasing_get()
    assert "kindly" not in in_globex._org_phrasing_get()
    # the same person, two turns, two organisations: no shared cache
    assert in_acme._org_phrasing_path() != in_globex._org_phrasing_path()
    # an outsider of acme reads nothing even with the right org name
    outsider = ctl(root, "dave", org=acme)
    assert outsider._org_name() is None
    assert outsider._org_phrasing_get() == set()


def test_revoked_member_reads_nothing(root):
    """Removing a member empties the next turn without a restart."""
    acme = make_org(root, "Acme")
    add_member(root, acme, "alice", "bob")
    alice = ctl(root, "alice", org=acme)
    bob = ctl(root, "bob", org=acme)
    pending_word(alice, "kindly")
    assert alice.promote_word("kindly")["ok"]
    assert "kindly" in bob._org_phrasing_get()

    assert OrgStore(root).remove_member(acme, "alice", "bob")["ok"]
    assert bob._org_name() is None
    assert bob._org_phrasing_get() == set()
    assert bob._org_entries() == {}
    # the layer itself is intact for the remaining member
    assert "kindly" in alice._org_phrasing_get()


def test_membership_bounds_the_scan(root):
    """A real organisation never falls back to sweeping every workspace."""
    acme = make_org(root, "Acme")
    for uid in ("bob", "carol"):
        add_member(root, acme, "alice", uid)
    # a stranger's record names a word that must not block promotion
    stranger = ctl(root, "mallory")
    stranger._save("shopping", [{"id": "m-1", "item": "zylex",
                                "valid_from": "2026-12-01T00:00:00"}])
    alice = ctl(root, "alice", org=acme)
    assert set(alice._org_member_uids()) == {"alice", "bob", "carol"}
    rep = alice.consolidate(rows=rows("zylex", ("alice", "bob", "carol")))
    assert "zylex" in [c["word"] for c in rep["candidates"]], rep
    assert rep["scope"] == "membership"


# ------------------------------------------------------------- provenance
def test_provenance_and_audit(root):
    """Every promoted/revoked entry says who, when and from what source."""
    acme = make_org(root, "Acme")
    add_member(root, acme, "alice", "bob")
    add_member(root, acme, "alice", "carol")
    alice = ctl(root, "alice", org=acme)
    rep = alice.consolidate(rows=rows("sorely", ("alice", "bob", "carol")))
    assert [c["word"] for c in rep["candidates"]] == ["sorely"], rep

    out = alice.promote_word("sorely")
    assert out["ok"], out
    ent = alice._org_entries()["sorely"]
    prov = ent["provenance"]
    assert prov["actor"] == "alice"
    assert prov["source"] == "consolidate"
    assert prov["at"]
    assert prov["lineage"] == ["alice", "bob", "carol"]
    assert ent["users"] == 3

    out = alice.revoke_word("sorely")
    assert out["ok"], out
    summary = OrgStore(root).learning_summary(acme, "alice")
    revoked = [r for r in summary["entries"] if r["key"] == "sorely"]
    assert len(revoked) == 1 and revoked[0]["state"] == "revoked"
    assert revoked[0]["provenance"]["reason"] == "operator"
    # the evidence survives the revocation: a tombstone, not a delete
    assert revoked[0]["users"] == 3

    audit = [json.loads(line) for line in
             open(os.path.join(root, "orgs", acme, "audit.jsonl"))]
    events = [r["event"] for r in audit]
    assert "learning.promote" in events
    assert "learning.revoke" in events
    promote = [r for r in audit if r["event"] == "learning.promote"][0]
    assert promote["actor"] == "alice" and promote["target"] == "sorely"


# ------------------------------------------------------------------ roles
def test_promotion_roles(root):
    """Viewer/member may read, only admin/owner may promote or revoke."""
    acme = make_org(root, "Acme")
    add_member(root, acme, "alice", "bob", role="member")
    add_member(root, acme, "alice", "carol", role="viewer")
    alice = ctl(root, "alice", org=acme)
    bob = ctl(root, "bob", org=acme)
    carol = ctl(root, "carol", org=acme)
    pending_word(alice, "kindly")

    viewer = carol.consolidate(rows=rows("sorely", ("alice", "bob", "carol")))
    assert viewer.get("code") == "forbidden", viewer
    member = bob.promote_word("kindly")
    assert member.get("ok") is False and member.get("code") == "forbidden", \
        member
    assert not bob._org_entries()

    assert alice.promote_word("kindly")["ok"]
    assert "kindly" in bob._org_phrasing_get()   # reading is still allowed
    assert bob.revoke_word("kindly").get("code") == "forbidden"
    assert "kindly" in bob._org_phrasing_get()
    assert alice.revoke_word("kindly")["ok"]
    assert "kindly" not in bob._org_phrasing_get()


# ------------------------------------------------------------ concurrency
def test_concurrent_writes(root):
    """Parallel promotions all land and never leave a torn document."""
    acme = make_org(root, "Acme")
    errors = []

    def promote(i):
        try:
            c = ctl(root, "alice", org=acme)
            out = c._org_store().learning_promote(
                acme, "alice", "phrasing", "word-%d" % i,
                evidence={"users": 3, "uses": 3, "last": "2026-12-01",
                          "lineage": ["a", "b", "c"]},
                source="thread")
            if not out.get("ok"):
                errors.append(out)
        except Exception as exc:  # noqa: BLE001 - the failure is the result
            errors.append("%s: %s" % (type(exc).__name__, exc))

    threads = [threading.Thread(target=promote, args=(i,)) for i in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors[:3]
    path = os.path.join(root, "orgs", acme, "learning.json")
    with open(path) as fh:
        doc = json.load(fh)
    words = [k for k in doc["entries"] if k.startswith("phrasing:word-")]
    assert len(words) == 16, sorted(words)
    assert not [n for n in os.listdir(os.path.dirname(path))
                if n.endswith(".tmp")]


# --------------------------------------------------------------- migration
def test_migration_and_dual_read(root):
    """Legacy files answer before the backfill; the backfill is idempotent."""
    acme = make_org(root, "Acme")
    org_dir = os.path.join(root, "orgs", acme)
    with open(os.path.join(org_dir, "phrasing.json"), "w") as fh:
        json.dump({"version": 1, "words": {
            "kindly": {"users": 3, "uses": 6, "first": "2026-12-01",
                       "last": "2026-12-08", "lineage": ["ana", "bo", "cy"]}}},
            fh)
    with open(os.path.join(org_dir, "routines.json"), "w") as fh:
        json.dump({"version": 1, "routines": {
            "quibbly": {"shopping": {"n": 9, "last": "2026-12-08",
                                     "users": ["ana", "bo", "cy"]}}}}, fh)
    alice = ctl(root, "alice", org=acme)

    ent = alice._org_entries()["kindly"]
    assert ent["legacy"] is True
    assert ent["provenance"]["source"] == "legacy:phrasing.json"
    assert alice._org_routines_get()["quibbly"]["shopping"]["n"] == 9

    migrated = OrgStore(root).learning_migrate(acme, "alice")
    assert migrated["ok"] and migrated["migrated"] == 2, migrated
    again = OrgStore(root).learning_migrate(acme, "alice")
    assert again["migrated"] == 0, again
    stored = OrgStore(root).learning(acme).entries(include_revoked=True)
    assert stored["phrasing:kindly"]["provenance"]["source"] == \
        "legacy:phrasing.json"
    assert stored["routine:quibbly"]["migrated"] is True

    # a tombstone outlives a legacy file rewritten by an older process
    assert alice.revoke_word("kindly")["ok"]
    with open(os.path.join(org_dir, "phrasing.json"), "w") as fh:
        json.dump({"version": 1, "words": {
            "kindly": {"users": 3, "uses": 6, "last": "2026-12-08"}}}, fh)
    assert "kindly" not in alice._org_phrasing_get()


# ------------------------------------------------------------ per-turn
def test_per_turn_resolution(root):
    """The organisation is resolved per controller, not per process."""
    acme = make_org(root, "Acme")
    globex = make_org(root, "Globex", owner="carol")
    add_member(root, acme, "alice", "bob")
    add_member(root, globex, "carol", "alice")
    a = ctl(root, "alice", org=acme)
    b = ctl(root, "alice", org=globex)
    assert a._org_name() == acme
    assert b._org_name() == globex
    assert a._org_binding() == (acme, "turn")

    # an explicit turn binding is re-read, and never falls back
    moved = a.set_turn_org(globex)
    assert moved["org"] == globex and moved["source"] == "turn"
    os.environ["REBAR_ORG"] = "legacy-org"
    try:
        assert a._org_name() == globex
        untrusted = a.set_turn_org("not-a-real-org")
        # no membership document: the turn name is refused, not swept
        assert untrusted["org"] is None
        assert untrusted["source"] == "turn"
    finally:
        os.environ.pop("REBAR_ORG", None)


def test_org_workspace_is_one_tenant(root, monkeypatch):
    """The shared workspace principal reads only its own organisation."""
    acme = make_org(root, "Acme")
    globex = make_org(root, "Globex", owner="carol")
    add_member(root, acme, "alice", "bob")
    alice = ctl(root, "alice", org=acme)
    pending_word(alice, "kindly")
    assert alice.promote_word("kindly")["ok"]

    shared_a = testing.engine_ctl(
        user="org-" + acme, data=root,
        settings_root=os.path.join(root, "orgs", acme))
    shared_b = testing.engine_ctl(
        user="org-" + globex, data=root,
        settings_root=os.path.join(root, "orgs", globex))
    assert "kindly" in shared_a._org_phrasing_get()
    assert shared_b._org_phrasing_get() == set()
    # a workspace principal is not a skeleton key for another tenant
    assert OrgStore(root).learning_entries(acme, "org-" + globex) == {}

    # the server refuses a workspace session that names another organisation
    monkeypatch.setenv("REBAR_DATA_ROOT", root)
    with pytest.raises(ValueError):
        server._check_open({"user": "org-" + acme, "data": root,
                            "settings_root": os.path.join(root, "orgs", acme),
                            "org": globex})
