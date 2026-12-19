#!/usr/bin/env python3
"""The docs answer hook: fused fields verify before the answer leaves.

A plain gate script (no pytest dependency) over the real ``_docs_answer``
method with a small fake consumer, so the hook is exercised where it lives:

  * with REBAR_FUSION_ANSWER off the answer is unchanged;
  * with verify on, an answer whose shape the question did not ask for is
    refused (the method returns None and the turn abstains);
  * with render on, a unit the question asked for is dropped and the trace
    rides the response;
  * the trace is JSON and carries the bounded field context.

Run: python3 tests/fused_answer_hook_test.py
"""
import os
import sys
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
sys.path.insert(0, ROOT)
if os.path.isdir(os.path.join(REBAR_HOME, "core_py")):
    sys.path.insert(0, os.path.join(REBAR_HOME, "tool_system"))
    sys.path.insert(0, REBAR_HOME)

os.environ["REBAR_TOTEM"] = "0"
from tools.docs_mixin_answer import DocsAnswerMixin  # noqa: E402


class FakeConsumer:
    value = "2 months"

    def answer(self, q, L, ctx, depth=False):
        return ("answer", self.value, ("the cited span", "file.md"))

    def answer_memory(self, q, doc):
        return ("abstain", "no memory", None)


class FakeCtl(DocsAnswerMixin):
    user = "tester"

    def __init__(self, value):
        self.docs = {"doc": b"the cited span", "L": None,
                     "ctx": {"ledger": {}}, "source": "file.md"}
        self.policy = SimpleNamespace(allowed=lambda *a: (True, ""))
        self.ce = FakeConsumer()
        self.ce.value = value
        self._docs_topic = None
        self._docs_last = None
        self._docs_note = None
        self.docs_shown = []
        self.docs_cta = None

    def _docs_code_example(self, text):
        return None

    def _docs_numeric_answer(self, text):
        return None

    def _docs_modules(self):
        return (None, self.ce)

    def _docs_source(self, *args):
        return "file.md > section"

    def _docs_evidence(self, *args):
        return []

    def _docs_join(self, q, value):
        return None


fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %-58s %s" % ("PASS" if cond else "FAIL", name, str(note)[:110]))
    if not cond:
        fails += 1


def run(value, question, modes):
    if modes is None:
        os.environ.pop("REBAR_FUSION_ANSWER", None)
    else:
        os.environ["REBAR_FUSION_ANSWER"] = modes
    ctl = FakeCtl(value)
    return ctl._docs_answer(question)


Q_MONTHS = "How many months before my anniversary did Rachel get engaged?"
Q_KOREA = "How long was I in Korea for?"

r = run("2 months", Q_MONTHS, None)
gate("off keeps the consumer answer", r and r.get("value") == "2 months", r)

r = run("North and South", Q_KOREA, "verify,trace")
gate("verify refuses a prose duration", r is None, r)

r = run("2 months", Q_MONTHS, "verify,render,trace")
gate("render keeps the grounded number", r and r.get("value") == "2", r)
trace = (r or {}).get("fused_answer") or {}
gate("the trace rides the response", trace.get("verdict") == "render"
     and trace.get("fingerprint"), trace.get("verdict"))
gate("the trace is bounded JSON", len(str(trace)) < 4000)

os.environ.pop("REBAR_FUSION_ANSWER", None)
print("FUSED-HOOK-%s (%d failed)" % ("OK" if not fails else "FAILED", fails))
sys.exit(1 if fails else 0)
