#!/usr/bin/env python3
"""A builtin command question answers with the manual's own definition.

Regression for "what does cat do" / "what does echo do", which abstained
"unknown question type: retrieved spans share no sentence with the question"
even with the Bash manual ingested: the door staff asked WHICH command, so a
quoted name has to count as the subject, and the answer has to be a definition
plus the manual's own example rather than a passage that merely mentions it.

This checks the docs-layer pattern where the docs layer now lives (this
repository); only the text extraction helper comes from the rebar rules layer.

Run: python3 tests/test_command_definition.py
Needs the rebar checkout for core_py/api_text: REBAR_HOME, else ../rebar.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    sys.path.insert(0, _p)

from api_text import extract_user_text  # noqa: E402
from tools.docs_layer import COMMAND_QUESTION_RE  # noqa: E402

fails = [0]


def check(name, ok, extra=""):
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else " :: " + str(extra)[:200]))
    if not ok:
        fails[0] += 1


CASES = [
    'what does "cat" do',
    "what does cat do",
    "what does 'echo' do",
    "what does echo do?",
    "how does cat work",
]
for text in CASES:
    m = COMMAND_QUESTION_RE.match(text)
    check("reads the command from %r" % text, m is not None and m.group(1).isalpha(),
          m.group(1) if m else None)

for text in ["what is a quokka", "what did we just talk about", "explain this code"]:
    check("leaves %r alone" % text, COMMAND_QUESTION_RE.match(text) is None)

# The sentence the turn actually carries: the quoted name survives the text
# extraction the engine applies before routing.
check("quoted names survive extraction",
      extract_user_text([{"role": "user", "content": 'what does "cat" do'}]) == 'what does "cat" do')

print("\n%d fail(s)" % fails[0])
sys.exit(1 if fails[0] else 0)
