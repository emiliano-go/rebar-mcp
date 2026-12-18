#!/usr/bin/env python3
"""REBAR_HOOKS is honoured by the server process, not only by the client.

Hooks are callables and cannot cross the MCP wire, but both processes read
the same environment, so a factory named there installs the same hooks in
the server that runs the turn. This drives the server's dispatch directly and
proves the hook fired on the turn.

Run: python3 tests/test_hooks_env.py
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


mod_dir = tempfile.mkdtemp(prefix="hooks_mod_")
log = os.path.join(mod_dir, "hook.log")
with open(os.path.join(mod_dir, "hookmod.py"), "w") as fh:
    fh.write(
        "import os\n"
        "class Recorder:\n"
        "    def on_turn_start(self, ctx):\n"
        "        open(os.environ['REBAR_HOOK_LOG'], 'a').write('start\\n')\n"
        "    def on_turn_end(self, ctx):\n"
        "        open(os.environ['REBAR_HOOK_LOG'], 'a').write('end\\n')\n"
        "def factory():\n"
        "    return [Recorder()]\n")
sys.path.insert(0, mod_dir)
os.environ["REBAR_HOOKS"] = "hookmod:factory"
os.environ["REBAR_HOOK_LOG"] = log

sid = structured("rebar_open_session", {
    "user": "hooktest",
    "data": tempfile.mkdtemp(prefix="hooks_data_")})["session"]
turn = structured("rebar_handle", {"session": sid, "text": "hello"})
events = open(log).read().split() if os.path.exists(log) else []
gate("the server installed the env hooks",
     events[:1] == ["start"] and "end" in events, events)
gate("the turn still answered", bool(turn.get("status")), turn)

print("test_hooks_env: %s"
      % ("FAIL " + ", ".join(FAILS) if FAILS else "all gates ok"))
sys.exit(1 if FAILS else 0)
