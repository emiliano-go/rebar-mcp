#!/usr/bin/env python3
"""In-process seams of the multisource scan, kept out of the MCP-wire suite.

`tool_system/multihop_test.py` in the rebar checkout drives the product path
over MCP. Two of its gates are not product path: one injects a DB-API
connection object, the other patches the module clock. Neither can cross the
wire, so they live here, against the same in-process engine the server
composes (the documented test seam). Every assertion from the original gates
is preserved.

Run: python3 tests/test_multisource_seams.py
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

from rebar_mcp_server import testing  # noqa: E402

FAILS = []


def gate(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print("%-40s %s %s" % (name, "ok" if ok else "FAIL", "" if ok else detail))


def ask(ctl, text):
    r = ctl.handle(text)
    if r.get("status") == "pending_confirm":
        r = ctl.handle("confirm")
    return r


def test_db_api_connection():
    """multisource reads rows off any cursor() connection, no file path."""
    ms = testing.tool_module("multisource")

    class _Cur:
        description = None

        def execute(self, q):
            if "sqlite_master" in q:
                self._rows = [("providers",), ("sales",)]
            elif "providers" in q:
                self._rows = [("Solaris LTD", "Helios Group")]
                self.description = [("company",), ("provider",)]
            else:
                self._rows = [("Helios Group", 70)]
                self.description = [("company",), ("revenue",)]

        def fetchall(self):
            return self._rows

    class _Conn:
        def cursor(self):
            return _Cur()

    _e, _s, _n = ms.scan("/tmp/rebar_multihop_nodata",
                        databases=[{"name": "fake",
                                    "connection": _Conn()}])
    gate("db-api connection edges", any(
        e[0] == "Solaris LTD" and e[2] == "Helios Group" for e in _e), _e)
    gate("db-api connection sales", any(
        x["amount"] == 70.0 for x in _s), _s)


def test_timeout_clock():
    """The scan deadline is observable: a clock that jumps past it after the
    first file still keeps that file's rows and warns 'timeout'."""
    root = tempfile.mkdtemp(prefix="seams_data_")
    ctl = testing.engine_ctl(user="default", data=root)
    inbox = os.path.join(root, "users", "default", "documents", "inbox")
    os.makedirs(inbox, exist_ok=True)
    with open(os.path.join(inbox, "a_sales.csv"), "w") as fh:
        fh.write("company,revenue\nHelios Group,70\n")
    with open(os.path.join(inbox, "b_sales.csv"), "w") as fh:
        fh.write("company,revenue\nHelios Group,30\n")
    ms = testing.tool_module("multisource")
    ticks = iter([0.0, 0.0, 9999.0, 9999.0, 9999.0])
    with testing.patched(ms, "_now", lambda: next(ticks, 9999.0)):
        r = ask(ctl, "what are the sales of Helios Group")
    gate("timeout warns partial scan", r.get("status") == "done"
         and any(w["kind"] == "timeout"
                 for w in r.get("warnings") or []), r)


def main():
    test_db_api_connection()
    test_timeout_clock()
    print("test_multisource_seams: %s"
          % ("FAIL " + ", ".join(FAILS) if FAILS else "all gates ok"))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
