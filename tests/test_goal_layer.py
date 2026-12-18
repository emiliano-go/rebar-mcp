#!/usr/bin/env python3
"""Goal reconciliation suite: explicit state -> plan -> confirm -> verify.

The production method is exercised directly and through the ordinary
confirm/decline turn, so the guard is not a bench-only path.

This suite needs the engine *instance* (G10 sets a pending goal, G12 spies on
do_create), which the MCP wire cannot carry. It therefore composes the same
in-process engine the server composes through the documented test seam
(rebar_mcp_server.testing) instead of importing the tool modules from a
separate checkout.

Run: python3 tests/test_goal_layer.py
Needs the rebar checkout for core_py: REBAR_HOME, else the sibling ../rebar.
"""
import os
import sys
import tempfile

os.environ["REBAR_TOTEM"] = "0"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    sys.path.insert(0, _p)

from rebar_mcp_server import testing  # noqa: E402
from tools import goal_layer  # noqa: E402

PASS = FAIL = 0


def gate(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS %s" % name)
    else:
        FAIL += 1
        print("FAIL %s %s" % (name, str(detail)[:300]))


CELLAR = {
    "name": "cellar", "keywords": ["cellar", "wine"],
    "archive": "cellar.json",
    "actions": ["create", "edit", "delete", "query"],
    "id_prefix": "w",
    "fields": {"title": "keyword", "vintage": "date"},
    "nouns": {"specific": ["rioja", "barolo"], "generic": ["wine"]},
}
READONLY = {
    "name": "notes", "keywords": ["note"], "archive": "notes.json",
    "actions": ["create", "edit", "query"], "id_prefix": "n",
    "fields": {"title": "keyword"},
    "nouns": {"specific": ["note"], "generic": []},
}
root = tempfile.mkdtemp(prefix="goal_data_")
ctl = testing.engine_ctl(user="goal", data=root,
                         registry={"tools": [CELLAR, READONLY]})


def rows():
    return ctl._read("cellar")


def titles():
    return sorted(r.get("title") for r in rows())


# G1 preview is inert and stores a pending goal
before = titles()
r = ctl.reconcile_goal("cellar", [{"title": "rioja",
                                  "vintage": "2026-12-09"}])
gate("G1 preview pends without changing state",
     r.get("status") == "pending_confirm" and r.get("count") == 1
     and titles() == before and ctl.pending is not None, r)

# G2 the ordinary confirm turn executes the stored goal and verifies it
r = ctl.handle("confirm")
gate("G2 confirm applies and verifies",
     r.get("status") == "done" and r.get("verified") is True
     and r.get("count") == 1 and ctl.pending is None, r)
gate("G2 state is the goal", rows()[0].get("title") == "rioja"
     and rows()[0].get("vintage") == "2026-12-09", rows())

# G3 an already-satisfied goal is a verified no-op, not a new pending
r = ctl.reconcile_goal("cellar", [{"title": "rioja",
                                  "vintage": "2026-12-09"}])
gate("G3 no-op returns done", r.get("status") == "done"
     and r.get("verified") is True and r.get("changed") is False
     and ctl.pending is None, r)

# G4 decline drops a preview and leaves the state untouched
r = ctl.reconcile_goal("cellar", [{"title": "barolo",
                                  "vintage": "2026-12-10"}])
gate("G4 preview before decline", r.get("status") == "pending_confirm", r)
r = ctl.handle("no")
gate("G4 decline leaves state", r.get("status") == "declined"
     and titles() == ["rioja"], r)

# G5 apply an edit and a delete through an explicit confirmation
ctl.do_create("cellar", {"title": "barolo", "vintage": "2026-12-11"})
r = ctl.reconcile_goal("cellar", [{"title": "barolo",
                                  "vintage": "2026-12-12"}], confirm=True)
gate("G5 direct confirm applies edits and deletes",
     r.get("status") == "done" and r.get("verified") is True
     and titles() == ["barolo"] and rows()[0].get("vintage") == "2026-12-12",
     (r, rows()))

# G6 preview + public confirm with the same goal clears pending and applies
r = ctl.reconcile_goal("cellar", [{"title": "barolo",
                                  "vintage": "2026-12-13"}])
gate("G6 second preview", r.get("status") == "pending_confirm", r)
r = ctl.reconcile_goal("cellar", [{"title": "barolo",
                                  "vintage": "2026-12-13"}], confirm=True)
gate("G6 public confirm clears pending",
     r.get("status") == "done" and r.get("verified") is True
     and ctl.pending is None and rows()[0].get("vintage") == "2026-12-13", r)

# G7 unknown fields and duplicate goal names are refused before mutation
snapshot = titles()
r = ctl.reconcile_goal("cellar", [{"title": "x", "color": "red"}])
gate("G7 unknown goal field refused",
     r.get("status") == "abstain" and r.get("reason") == "bad_goal"
     and titles() == snapshot, r)
r = ctl.reconcile_goal("cellar", [{"title": "x"}, {"title": "x"}])
gate("G7 duplicate goal name refused",
     r.get("status") == "abstain" and r.get("reason") == "bad_goal", r)

# G8 duplicate current names are ambiguous, not silently collapsed
ctl.do_create("cellar", {"title": "rioja", "vintage": "2026-01-01"})
ctl.do_create("cellar", {"title": "rioja", "vintage": "2026-01-02"})
r = ctl.reconcile_goal("cellar", [{"title": "rioja",
                                  "vintage": "2026-01-01"}])
gate("G8 duplicate current state refused",
     r.get("status") == "abstain" and r.get("reason") == "ambiguous_state", r)

# G9 a tool that cannot delete is refused when the goal would drop a record
r = ctl.reconcile_goal("notes", [{"title": "keep"}])
gate("G9 create-only preview", r.get("status") == "pending_confirm", r)
ctl.handle("confirm")
r = ctl.reconcile_goal("notes", [])
gate("G9 unsupported delete refused",
     r.get("status") == "abstain" and r.get("reason") == "unsupported_action",
     r)
gate("G9 notes unchanged", len(ctl._read("notes")) == 1, ctl._read("notes"))

# G10 likely pending work is not overwritten by a new goal preview
ctl.pending = {"action": "edit", "tool": "cellar", "record": rows()[0],
               "changes": {"vintage": "nope"}}
r = ctl.reconcile_goal("notes", [{"title": "other"}])
gate("G10 other pending is not overwritten",
     r.get("status") == "abstain" and r.get("reason") == "pending_exists"
     and ctl.pending.get("action") == "edit", r)
ctl.pending = None

# G11 pure planner sees only goal fields and keeps existing extra fields
spec = CELLAR
cur = [{"id": "w1", "title": "rioja", "vintage": "2026-01-01",
        "note": "kept"}]
plan, err = goal_layer.plan_goal(spec, cur, [{"title": "rioja",
                                             "vintage": "2026-01-02"}])
gate("G11 edit compares only goal fields",
     err is None and len(plan) == 1 and plan[0]["changes"] ==
     {"vintage": "2026-01-02"}, plan)

# G12 the verifier is independent of the action's claimed success
with testing.patched(ctl, "do_create", lambda tool, fields: {"id": "fake"}):
    r = ctl.reconcile_goal("cellar", [{"title": "ghost",
                                      "vintage": "2026-12-20"}],
                           confirm=True)
gate("G12 verifier catches an action that changed nothing",
     r.get("status") == "abstain" and r.get("reason") == "verify_failed"
     and r.get("verified") is False, r)

print("test_goal_layer: %d passed, %d failed" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
