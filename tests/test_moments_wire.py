#!/usr/bin/env python3
"""The moments gate over the wire: allowlisted, callable, and equal.

`rebar check` used to fail over MCP for three separate reasons: the names it
calls were not on the strict allowlist, `decision_key` was invoked without the
session arguments the server needs, and `moment_score` was handed a Python
callable, which the JSON wire turns into a string. This suite pins the engine
half of the fix:

- the allowlists admit `moment_set`, `moment_score` and `root`
- `decision_key` compares decisions, not timestamps
- `moment_score(moments)` replays server-side, in an isolated copy, without
  writing to the live workspace or capturing its own replays
- a repair that succeeds scores as a win where the record says it was right

Run: python3 tests/test_moments_wire.py
Needs the rebar checkout for core_py (REBAR_HOME, else sibling ../rebar).
"""
import json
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

# The router needs the Rust fastpath. A checkout that was built has it; a test
# run on one that was not says so instead of failing differently.
_FASTPATH = os.environ.get("REBAR_FASTPATH_LIB") or os.path.join(
    REBAR_HOME, "core-rs", "target", "release", "librebar_core.so")
if os.path.exists(_FASTPATH):
    os.environ.setdefault("REBAR_FASTPATH_LIB", _FASTPATH)

from rebar_mcp_server import testing  # noqa: E402
from rebar_mcp_server import server_tools  # noqa: E402

PASS = FAIL = 0


def gate(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS %s" % name)
    else:
        FAIL += 1
        print("FAIL %s %s" % (name, str(detail)[:300]))


def main():
    # -- the allowlist -------------------------------------------------
    gate("moment_set is on the strict method allowlist",
         "moment_set" in server_tools._METHOD_ALLOW)
    gate("moment_score is on the strict method allowlist",
         "moment_score" in server_tools._METHOD_ALLOW)
    gate("root is readable on the strict attribute allowlist",
         "root" in server_tools._ATTR_ALLOW)
    gate("decision_key is reachable at the class level",
         "decision_key" in server_tools._CLASS_ALLOW)

    # -- decision_key is a decision, not a clock ----------------------
    ctl = testing.engine_ctl(user="alice",
                            data=tempfile.mkdtemp(prefix="mom_wire_"))
    a = ctl.handle("add milk to my shopping list")
    b = ctl.handle("add milk to my shopping list")
    key_a = ctl.decision_key(a)
    key_b = ctl.decision_key(b)
    gate("two identical decisions have the same key", key_a == key_b,
         (key_a, key_b))
    gate("the key keeps the tool and action",
         key_a[0] == "shopping" and key_a[1] == "create", key_a)
    gate("the key drops write timestamps",
         all(name not in dict(key_a[2]) for name in
             ("valid_from", "valid_to", "created", "updated")), key_a)

    # -- the replay is isolated --------------------------------------
    root = tempfile.mkdtemp(prefix="mom_live_")
    live = testing.engine_ctl(user="alice", data=root)
    capture = os.path.join(root, "capture.jsonl")
    os.environ["REBAR_CAPTURE"] = capture
    try:
        replay_key = live._moment_replay("add milk to my shopping list")
    finally:
        saved = os.environ.pop("REBAR_CAPTURE", None)
    gate("a replay returns a decision key", replay_key is not None,
         replay_key)
    records = live._read("shopping")
    gate("a replay writes nothing to the live workspace", records == [],
         records)
    gate("a replay is not captured",
         not os.path.exists(capture) or os.path.getsize(capture) == 0,
         capture)
    gate("the capture setting is restored",
         saved == capture, saved)

    # -- moment_score without a callable -----------------------------
    moments = [{"ts": float(i), "text": "add milk to my shopping list",
                "proposal": "add milk to my shopping list",
                "verdict": "accepted", "reason": "ambiguous"}
               for i in range(5)]
    live.CHECK_MIN_MOMENTS = 5
    report = live.moment_score(moments)
    gate("the wire-safe call measures every moment",
         report["measured"] == 5, report)
    gate("an accepted repair that replays the same way is a win",
         report["wins"] == 5 and report["losses"] == 0, report)
    gate("five measured moments are enough to decide",
         report["decision"] in ("serve", "hold"), report)
    few = live.moment_score(moments[:2])
    gate("under the floor the gate refuses", few["decision"] == "refuse",
         few)

    print("")
    print("moments wire: %d pass, %d fail" % (PASS, FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
