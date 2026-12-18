#!/usr/bin/env python3
"""A policy crosses the MCP boundary as data and is enforced server-side.

The wire carries JSON, not Python objects. AccessPolicy.to_spec() describes a
policy and rebar_access.policy_from_spec() rebuilds it, so a client can hand
the server rules (or a rules file, or a factory) without the server silently
running open. This drives the server's own dispatch, the same entry the stdio
loop uses.

Run: python3 tests/test_policy_wire.py
Needs the rebar checkout for core_py: REBAR_HOME, else ../rebar.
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

from rebar_mcp_server import server  # noqa: E402
from core_py import rebar_access  # noqa: E402

FAILS = []


def gate(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print("%-52s %s %s" % (name, "ok" if ok else "FAIL", "" if ok else detail))


def call(name, args):
    res = server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": name, "arguments": args}})
    return res["result"]


def structured(name, args):
    return call(name, args).get("structuredContent")


def open_session(policy=None, user="alice"):
    args = {"user": user,
            "data": tempfile.mkdtemp(prefix="policy_wire_")}
    if policy is not None:
        args["policy"] = policy
    return structured("rebar_open_session", args)["session"]


def turn(session, text):
    return structured("rebar_handle", {"session": session, "text": text})


def denied(r):
    return r.get("status") == "abstain" and r.get("reason") == "access_denied"


# -- the spec forms ---------------------------------------------------------
for spec in ({"rules": {"alice": {"deny": ["shopping:create"]}}},
             {"alice": {"deny": ["shopping:create"]}}):
    label = "rules wrapper" if "rules" in spec else "bare rules document"
    sid = open_session(spec)
    gate("%s denies a create" % label,
         denied(turn(sid, "add milk to my shopping list")))
    gate("%s still answers a query" % label,
         turn(sid, "what is on my shopping list").get("status") == "done")

# -- an object describes itself, and the description is what crosses --------
spec = rebar_access.RulePolicy(
    {"alice": {"deny": ["shopping:create"]}}).to_spec()
gate("RulePolicy.to_spec is JSON", spec ==
     {"rules": {"alice": {"deny": ["shopping:create"]}}}, spec)
sid = open_session(spec)
gate("a rebuilt policy denies a create",
     denied(turn(sid, "add milk to my shopping list")))

# -- a policy file travels by path, not by object ---------------------------
import json  # noqa: E402
path = os.path.join(tempfile.mkdtemp(prefix="policy_file_"), "rules.json")
json.dump({"alice": {"deny": ["shopping:create"]}}, open(path, "w"))
sid = open_session({"file": path})
gate("a rules file is read server-side",
     denied(turn(sid, "add milk to my shopping list")))

# -- open and malformed ----------------------------------------------------
sid = open_session({})
gate("an empty spec is open", turn(sid, "add milk to my shopping list")
     .get("status") in ("done", "pending_confirm"))
gate("a malformed spec is refused, not opened",
     call("rebar_open_session", {
         "user": "alice", "data": tempfile.mkdtemp(prefix="policy_wire_"),
         "policy": {"rules": 3}}).get("isError") is True)

print("test_policy_wire: %s"
      % ("FAIL " + ", ".join(FAILS) if FAILS else "all gates ok"))
sys.exit(1 if FAILS else 0)
