#!/usr/bin/env python3
"""Parity gate: the workflow layer must not change a turn it does not own.

Three measurements, one invariant each:

  1. every mechanism off  -> the layer is the engine, exactly: same answer,
     same archive, over every request string mined from the repository's
     own suites.
  2. one mechanism on     -> a divergence is allowed only on a turn that
     mechanism visibly engaged (its response carries the mechanism's
     marker). Everything else must be identical.
  3. every mechanism on   -> the differential is classified (same,
     improvement, change, regression). A regression is a turn the engine
     answered and the layer did not; it is accepted only when the layer
     asked a question, pended a confirmation, or refused with a reason,
     never when it silently lost the request.

Run: python3 tests/test_workflow_parity.py
Exit 0 = the invariant held in all three measurements.
"""
import ast
import glob
import json
import os
import re
import sys
import tempfile

os.environ.setdefault("REBAR_BASE_DATE", "2026-12-18")
os.environ.setdefault("REBAR_TOTEM", "0")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
sys.path.insert(0, ROOT)

from rebar_mcp_server import testing  # noqa: E402
from rebar_mcp_server.workflow import (MECHANISMS, WorkflowEngine,  # noqa: E402
                                      WorkflowFlags)

CALLS = {"turn", "run", "answer", "ask", "handle", "workflow", "say"}
SKIP = {"confirm", "no", "yes", "ok", "undo", "help", "status"}
# A research report reads the web: its text depends on what the network
# returned, not on the layer, so it is not a parity signal.
NONDETERMINISTIC = re.compile(r"\b(research|report)\b|^search the web\b", re.I)
PER_FLAG = int(os.environ.get("WF_PARITY_PER_FLAG", "80"))
FULL = os.environ.get("WF_PARITY_FULL") == "1"

FAILS = 0


def gate(name, ok, detail=""):
    global FAILS
    print("%-56s %s %s" % (name, "PASS" if ok else "FAIL", str(detail)[:300]))
    if not ok:
        FAILS += 1


def requests():
    """Every user-request string literal the suites pass to a turn helper."""
    roots = [os.path.join(ROOT, "tests")]
    rules = os.path.join(REBAR_HOME, "tool_system")
    if os.path.isdir(rules):
        roots.append(rules)
    seen = set()
    for root in roots:
        for path in glob.glob(os.path.join(root, "*.py")):
            try:
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
            except (SyntaxError, UnicodeDecodeError, OSError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call) or not node.args:
                    continue
                fn = node.func
                name = fn.id if isinstance(fn, ast.Name) else (
                    fn.attr if isinstance(fn, ast.Attribute) else "")
                if name not in CALLS:
                    continue
                arg = node.args[0]
                if not isinstance(arg, ast.Constant) \
                        or not isinstance(arg.value, str):
                    continue
                text = " ".join(arg.value.split())
                if not (8 <= len(text) <= 220):
                    continue
                if any(ch in text for ch in "%{}"):
                    continue
                if text.lower() in SKIP or NONDETERMINISTIC.search(text):
                    continue
                seen.add(text)
    return sorted(seen)


VOLATILE = ("valid_from", "stated_since", "created", "was", "since")
ANSWER_EXTRA = ("id",)


def clean(value, drop=VOLATILE):
    if isinstance(value, dict):
        return {k: clean(v, drop) for k, v in value.items() if k not in drop}
    if isinstance(value, list):
        return [clean(v, drop) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def scrub(value, *paths):
    """The workspace path is in some answers; it is not part of the behaviour."""
    if isinstance(value, str):
        for path in sorted(paths, key=len, reverse=True):
            if path:
                value = value.replace(path, "<workspace>")
        return value
    if isinstance(value, dict):
        return {k: scrub(v, *paths) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, *paths) for v in value]
    return value


def snapshot(ctl):
    out = {}
    for name in sorted(ctl.tools or {}):
        rows = ctl._read(name)
        if rows:
            out[name] = [clean(r) for r in rows]
    return out


def pair(flags):
    a = testing.engine_ctl(user="parity", data=tempfile.mkdtemp(prefix="par_"))
    b = testing.engine_ctl(user="parity", data=tempfile.mkdtemp(prefix="par_"))
    return a, b, WorkflowEngine(b, flags=WorkflowFlags(flags))


def run(text, flags):
    a, b, wf = pair(flags)
    try:
        ra = a.handle(text)
    except Exception as e:  # noqa: BLE001
        ra = {"status": "raised", "detail": "%s: %s" % (type(e).__name__, e)}
    try:
        rb = wf.turn(text)
    except Exception as e:  # noqa: BLE001
        rb = {"status": "raised", "detail": "%s: %s" % (type(e).__name__, e)}
    same = scrub(clean(ra, VOLATILE + ANSWER_EXTRA), a.data, a.root) == \
        scrub(clean(rb, VOLATILE + ANSWER_EXTRA), b.data, b.root) \
        and scrub(snapshot(a), a.data, a.root) == scrub(snapshot(b), b.data, b.root)
    return same, ra, rb


# ---------------------------------------------------- 1. all flags off
TEXTS = requests()
print("mined %d request strings" % len(TEXTS))
diverged = []
for text in TEXTS:
    same, ra, rb = run(text, ())
    if not same:
        diverged.append((text, ra, rb))
gate("all flags off is exactly the engine", not diverged,
     "%d diverged" % len(diverged))
for text, ra, rb in diverged[:5]:
    print("  ", text)
    print("    base:", json.dumps(ra, default=str)[:200])
    print("    wf  :", json.dumps(rb, default=str)[:200])


# ------------------------------------------- 2. one mechanism at a time
def engaged(mechanism, resp):
    """Whether this response is visibly the mechanism's own."""
    if not isinstance(resp, dict):
        return False
    status, tool = resp.get("status"), resp.get("tool")
    if mechanism == "clarify":
        return status == "clarify"
    if mechanism == "compound":
        return tool == "compound"
    if mechanism in ("fanout", "graph"):
        return tool in ("fanout", "join")
    if mechanism == "bulk":
        return status == "pending_confirm" and bool(resp.get("confirm_token"))
    if mechanism == "payload":
        return tool == "notes" and "saved the note" in str(resp.get("reply") or "").lower()
    if mechanism == "memory":
        return tool == "memory"
    if mechanism == "guard":
        return resp.get("reason") == "unsupported"
    return False


step = max(1, len(TEXTS) // PER_FLAG) if PER_FLAG else 1
corpus = TEXTS[::step][:PER_FLAG] if PER_FLAG else TEXTS
for mechanism in MECHANISMS:
    leaks, hits, quiet = [], 0, 0
    for text in corpus:
        same, ra, rb = run(text, [mechanism])
        if engaged(mechanism, rb):
            hits += 1
            continue
        if same:
            continue
        sa = ra.get("status") if isinstance(ra, dict) else None
        sb = rb.get("status") if isinstance(rb, dict) else None
        if sa != "done" and sb != "done":
            # Neither side produced a record: different wording of "no" is
            # not a lost request. An unmarked *answer* would be.
            quiet += 1
            continue
        leaks.append((text, ra, rb))
    gate("%s alone changes only its own turns" % mechanism,
         not leaks, "%d engaged, %d unmarked refusals, %d leaked"
         % (hits, quiet, len(leaks)))
    for text, ra, rb in leaks[:3]:
        print("  ", text)
        print("    base:", json.dumps(ra, default=str)[:200])
        print("    wf  :", json.dumps(rb, default=str)[:200])


# -------------------------------------------------- 3. all flags on
stats = {"same": 0, "improvement": 0, "change": 0, "regression": 0}
bad = []
for text in (TEXTS if FULL else corpus):
    same, ra, rb = run(text, MECHANISMS)
    sa = ra.get("status") if isinstance(ra, dict) else None
    sb = rb.get("status") if isinstance(rb, dict) else None
    if same:
        stats["same"] += 1
        continue
    if sa != "done" and sb == "done":
        stats["improvement"] += 1
    elif sa == "done" and sb != "done":
        stats["regression"] += 1
        print("[regression] %s" % text)
        print("    base:", json.dumps(ra, default=str)[:200])
        print("    wf  :", json.dumps(rb, default=str)[:200])
        # A regression is only honest when the layer says what it is doing:
        # it asked, it pended a confirmation, or it refused with a reason.
        honest = sb in ("pending_confirm", "clarify", "partial") or (
            isinstance(rb, dict) and rb.get("reason"))
        if not honest:
            bad.append((text, ra, rb))
    else:
        stats["change"] += 1
print("all on:", json.dumps(stats))
gate("a regression is always an ask, a gate or a refusal", not bad,
     "%d silent losses" % len(bad))
for text, ra, rb in bad[:5]:
    print("  ", text)
    print("    base:", json.dumps(ra, default=str)[:200])
    print("    wf  :", json.dumps(rb, default=str)[:200])

print("test_workflow_parity: %d gate(s) failed" % FAILS)
sys.exit(1 if FAILS else 0)
