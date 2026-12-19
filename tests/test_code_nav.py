#!/usr/bin/env python3
"""rebar_code_nav: the MCP face of the organ's code index.

The organ binary is faked here (a script that records its argv and answers
JSON), so the gates test this server's own contract: root policy, index
placement, verb and option mapping, and honest errors. The last section runs
against the real rebar-organ when REBAR_ORGAN_BIN points at one and
REBAR_CODE_NAV_INTEGRATION=1, so the same test is hermetic by default and
end-to-end on a host that built the organ.

Run: python3 tests/test_code_nav.py
"""
import json
import os
import stat
import subprocess
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from rebar_mcp_server import code_nav  # noqa: E402

# The real organ, when the caller supplied one, is kept aside: most gates
# replace REBAR_ORGAN_BIN with the fake, and the integration section restores it.
REAL_ORGAN = os.environ.get("REBAR_ORGAN_BIN")

FAIL = 0
TMP = tempfile.mkdtemp(prefix="code_nav_test_",
                      dir=os.environ.get("TMPDIR") or None)


def gate(name, cond, detail=""):
    global FAIL
    print("%-64s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:200] if not cond else ""), flush=True)
    if not cond:
        FAIL += 1


def fake_organ():
    path = os.path.join(TMP, "fake-organ")
    log = os.path.join(TMP, "calls.jsonl")
    with open(path, "w") as f:
        f.write("#!/usr/bin/env python3\n"
                "import json, os, sys\n"
                "a = sys.argv[1:]\n"
                "open(os.environ['FAKE_ORGAN_LOG'], 'a').write(json.dumps(a) + '\\n')\n"
                "if '--index' in a:\n"
                "    ip = a[a.index('--index') + 1]\n"
                "    os.makedirs(os.path.dirname(ip), exist_ok=True)\n"
                "    open(ip, 'a').write('fake')\n"
                "print(json.dumps({'verb': a[0], 'args': a[1:], 'count': 1}))\n")
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR)
    return path, log


def calls(log):
    if not os.path.exists(log):
        return []
    return [json.loads(line) for line in open(log) if line.strip()]


def clear(log):
    if os.path.exists(log):
        os.unlink(log)


def main():
    repo = os.path.join(TMP, "repo")
    os.makedirs(repo, exist_ok=True)
    with open(os.path.join(repo, "a.py"), "w") as f:
        f.write("def alpha():\n    return beta()\n\ndef beta():\n    return 1\n")
    data = os.path.join(TMP, "data")
    os.makedirs(data, exist_ok=True)
    ctl = types.SimpleNamespace(data=data)
    binary, log = fake_organ()
    os.environ["REBAR_ORGAN_BIN"] = binary
    os.environ["FAKE_ORGAN_LOG"] = log

    # 1. index: the organ code-index verb, index cached in the workspace
    clear(log)
    r = code_nav.run(ctl, {"action": "index", "root": repo})
    c = calls(log)
    gate("index calls code-index once", len(c) == 1 and c[0][0] == "code-index", c)
    gate("index passes --index and --json",
         "--index" in c[0] and "--json" in c[0], c)
    idx = r["index"]
    gate("index lives under the session workspace, not the repo",
         idx.startswith(os.path.realpath(data)) and not idx.startswith(repo), idx)
    gate("index result is the organ's JSON plus routing fields",
         r["verb"] == "code-index" and r["action"] == "index" and r["root"] == os.path.realpath(repo), r)

    # 2. search: verb, query and bounded k
    clear(log)
    code_nav.run(ctl, {"action": "search", "root": repo, "query": "beta", "k": 7})
    c = calls(log)
    gate("search reuses the index (no rebuild)", len(c) == 1 and c[0][0] == "code-search", c)
    gate("search passes query and --k",
         "beta" in c[0] and "--k" in c[0] and c[0][c[0].index("--k") + 1] == "7", c)

    # 3. definition / references / callers verbs
    for action, verb in (("definition", "code-def"),
                         ("references", "code-refs"),
                         ("callers", "code-callers")):
        clear(log)
        code_nav.run(ctl, {"action": action, "root": repo, "name": "beta"})
        c = calls(log)
        gate("%s maps to %s with the name" % (action, verb),
             len(c) == 1 and c[0][0] == verb and "beta" in c[0], c)

    # 4. context: budget is clamped to the documented range
    clear(log)
    code_nav.run(ctl, {"action": "context", "root": repo,
                       "query": "who calls beta", "budget": 999999})
    c = calls(log)
    gate("context maps to code-context with a clamped budget",
         c and c[0][0] == "code-context"
         and c[0][c[0].index("--budget") + 1] == str(code_nav.MAX_BUDGET), c)

    # 5. outline / imports take a repo-relative path
    clear(log)
    code_nav.run(ctl, {"action": "outline", "root": repo, "path": "a.py"})
    c = calls(log)
    gate("outline maps to code-outline with the path",
         c and c[0][0] == "code-outline" and "a.py" in c[0], c)

    # 6. a missing index is built once before the query
    clear(log)
    other = os.path.join(TMP, "repo2")
    os.makedirs(other, exist_ok=True)
    open(os.path.join(other, "b.py"), "w").write("def gamma():\n    pass\n")
    code_nav.run(ctl, {"action": "definition", "root": other, "name": "gamma"})
    c = calls(log)
    gate("first query builds then queries",
         [x[0] for x in c] == ["code-index", "code-def"], [x[0] for x in c])

    # 7. policy: a root outside the served roots is refused
    try:
        code_nav.run(ctl, {"action": "stats", "root": "/"})
        gate("outside root refused", False, "no error")
    except code_nav.CodeNavError as exc:
        gate("outside root refused", "outside" in str(exc), exc)

    # 8. honest error when the organ is missing
    old = os.environ.pop("REBAR_ORGAN_BIN", None)
    old_home = os.environ.pop("REBAR_HOME", None)
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = "/nonexistent"
    try:
        code_nav.run(ctl, {"action": "stats", "root": repo})
        gate("missing organ is an error", False, "no error")
    except code_nav.CodeNavError as exc:
        gate("missing organ is an error", "rebar-organ not found" in str(exc), exc)
    finally:
        os.environ["PATH"] = old_path
        if old:
            os.environ["REBAR_ORGAN_BIN"] = old
        if old_home:
            os.environ["REBAR_HOME"] = old_home

    # 9. the tool is registered in the MCP surface
    from rebar_mcp_server import server
    names = [t.get("name") for t in server.mcp_tools()]
    gate("rebar_code_nav is in the MCP tool list", "rebar_code_nav" in names, names)

    # 10. end to end against the real organ binary (opt in)
    if (os.environ.get("REBAR_CODE_NAV_INTEGRATION") == "1"
            and REAL_ORGAN and os.access(REAL_ORGAN, os.X_OK)):
        os.environ["REBAR_ORGAN_BIN"] = REAL_ORGAN
        os.environ.pop("FAKE_ORGAN_LOG", None)
        r = code_nav.run(ctl, {"action": "search", "root": repo, "query": "beta"})
        gate("real organ search finds beta",
             r.get("count", 0) >= 1 and any(x["name"] == "beta"
                                          for x in r.get("results", [])), r)
        r = code_nav.run(ctl, {"action": "callers", "root": repo, "name": "beta"})
        gate("real organ callers of beta name alpha",
             any(g["owner"] == "alpha" for g in r.get("callers", [])), r)

    print("\n%s" % ("CODE-NAV-TEST-DONE" if FAIL == 0 else "FAILURES: %d" % FAIL))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
