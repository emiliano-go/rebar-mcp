#!/usr/bin/env python3
"""Randomised multi-user/multi-session isolation of one shared controller.

One ToolCtl serves every conversation of a workspace, and an organisation's
workspace is served for every member. The deterministic suite proves named
cases; this one interleaves the same operations in random order and checks
the two invariants after every step:

  1  an export replays only the list the exporting conversation last saw,
     never a list produced in another conversation after it;
  2  a confirmation applies only to the pending write of the same member and
     the same conversation - a stranger's confirm changes nothing and leaves
     the owner's pending intact.

A failure prints the seed and the step, so a run is reproducible.

Run: python3 tests/test_multiuser_fuzz.py [rounds]
Needs the rebar checkout for core_py (REBAR_HOME, else sibling ../rebar) and
the Rust fastpath (REBAR_FASTPATH_LIB or built core-rs).
Hermetic: temp data root under TMPDIR, REBAR_TOTEM=0, no network.
"""
import json
import os
import random
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"
os.environ.setdefault("TMPDIR", os.path.join("/var/tmp", "rebar_mu_fuzz_tmp"))
BASE = tempfile.mkdtemp(prefix="rebar_mu_fuzz_")
os.environ["REBAR_TOOL_DATA"] = os.path.join(BASE, "tool_data")

import rebar_mcp_server.engine as engine  # noqa: E402

SEED = 20261218
FAILS = []


def gate(name, cond, detail=""):
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(detail)[:200]),
          flush=True)
    if not cond:
        FAILS.append(name)


def org_workspace(root, org="acme", members=("alice", "bob")):
    base = os.path.join(root, "orgs", org)
    os.makedirs(os.path.join(base, "data"), exist_ok=True)
    with open(os.path.join(base, "org.json"), "w") as fh:
        json.dump({"name": org}, fh)
    with open(os.path.join(base, "members.json"), "w") as fh:
        json.dump({"members": {u: {"role": "member"} for u in members}}, fh)
    return engine.ToolCtl(user="org-" + org, data=root)


def fact_value(ctl, title="wifi"):
    rows = [r for r in ctl._load_raw("facts") if r.get("title") == title]
    return rows[0].get("value") if rows else None


def pending_slots(ctl):
    try:
        with open(os.path.join(ctl.data, "pending.json")) as fh:
            return list((json.load(fh).get("sessions") or {}))
    except (OSError, ValueError):
        return []


def export_markers(ctl, who, known):
    """(status, markers from `known` found in the export) for a conversation."""
    r = ctl.handle("export that as csv", session_id=who[1], actor=who[0])
    path = os.path.join(ctl.data, "exports", "export-of-shopping-list.csv")
    got = set()
    if os.path.exists(path):
        body = open(path, errors="replace").read().lower()
        got = {m for m in known if m in body}
        os.unlink(path)
    return r.get("status"), got


def state_rounds(c, rng, people, rounds):
    """Invariant 1: an export only ever replays its own conversation's list."""
    markers = set()
    listed = {}          # (actor, sid) -> the markers that list held
    for step in range(rounds):
        who = rng.choice(people)
        op = rng.choice(("add", "list", "export"))
        if op == "add":
            marker = "m%s%s" % (chr(97 + step // 26), chr(97 + step % 26))
            r = c.handle("add %s to my shopping list" % marker,
                         session_id=who[1], actor=who[0])
            if r.get("status") == "done":
                markers.add(marker)
        elif op == "list":
            c.handle("show my shopping list", session_id=who[1], actor=who[0])
            listed[who] = set(markers)
        else:
            status, got = export_markers(c, who, markers)
            want = listed.get(who, set())
            ok = (status == "done" and got == want) or \
                 (status != "done" and not want)
            gate("state round %d: %s/%s export" % (step, who[0], who[1]), ok,
                 "status=%s got=%s want=%s"
                 % (status, sorted(got), sorted(want)))


def pending_rounds(c, rng, people, rounds):
    """Invariant 2: a confirm applies only to its own member and conversation."""
    c.do_create("facts", {"title": "wifi", "value": "v0"})
    current = "v0"
    for step in range(rounds):
        owner = rng.choice(people)
        asker = rng.choice(people)
        value = "v%d" % (step + 1)
        r = c.handle("remember that my wifi is %s" % value,
                     session_id=owner[1], actor=owner[0])
        gate("pending round %d: %s/%s pends" % (step, owner[0], owner[1]),
             r.get("status") == "pending_confirm", r.get("status"))
        slot = "%s\x1f%s" % owner
        gate("pending round %d: the slot names member and session" % step,
             slot in pending_slots(c), pending_slots(c))
        c.handle("confirm", session_id=asker[1], actor=asker[0])
        if asker == owner:
            gate("pending round %d: the owner applies it" % step,
                 fact_value(c) == value, fact_value(c))
        else:
            gate("pending round %d: a stranger changes nothing" % step,
                 fact_value(c) == current, fact_value(c))
            gate("pending round %d: the owner's pending survives" % step,
                 slot in pending_slots(c), pending_slots(c))
            c.handle("confirm", session_id=owner[1], actor=owner[0])
            gate("pending round %d: the owner applies it afterwards" % step,
                 fact_value(c) == value, fact_value(c))
        current = value


def run(rounds):
    root = tempfile.mkdtemp(prefix="ws_", dir=BASE)
    c = org_workspace(root)
    rng = random.Random(SEED)
    # two members, two conversations each; the same session id is reused
    # across members on purpose - a session id is not an identity.
    people = [("alice", "s1"), ("alice", "s2"), ("bob", "s1"), ("bob", "s2")]
    state_rounds(c, rng, people, rounds)
    pending_rounds(c, rng, people, max(1, rounds // 4))


def main(argv):
    rounds = int(argv[1]) if len(argv) > 1 else 60
    try:
        run(rounds)
    finally:
        shutil.rmtree(BASE, ignore_errors=True)
    print("\n%d gate(s) failed (seed %d)" % (len(FAILS), SEED))
    print("MULTIUSER-FUZZ-%s" % ("OK" if not FAILS else "FAILED"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
