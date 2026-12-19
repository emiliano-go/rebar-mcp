#!/usr/bin/env python3
"""Cross-repo contract: the producer's digest is the verifier's digest.

rebar-mcp writes the citation (``tools/learn_cmd_misc.py`` -> ``_digest``,
``tools/evidence_digest.py``); rebar verifies it independently
(``tool_system/verify_answer.py`` -> ``digest_of``, ``union_check``).  The two
implementations share no code on purpose, so this test is the contract that
keeps them byte-identical, and it drives the real verifier end to end over an
archive written by the real producer:

  A valid citation, a valid union total, a wrong total, a duplicate citation,
  an undeclared-field claim, an undeclared field changed after the citation,
  and two citations split across turns.

Run: python3 tests/test_evidence_digest.py
Needs the rebar checkout: REBAR_HOME, else ../rebar.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    sys.path.insert(0, _p)

from tools.learn_cmd_misc import LearnMiscMixin  # noqa: E402
from tools import evidence_digest  # noqa: E402

FAILS = []


def gate(name, ok, detail=""):
    if not ok:
        FAILS.append(name)
    print("%-58s %s %s" % (name, "PASS" if ok else "FAIL",
                          "" if ok else str(detail)[:160]))


def load_verifier():
    path = os.path.join(REBAR_HOME, "tool_system", "verify_answer.py")
    spec = importlib.util.spec_from_file_location("verify_answer_contract",
                                                 path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


verify_answer = load_verifier()

SPEC = {"fields": {"title": "s", "value": "n"}}
REC = {"id": 7, "title": "Widget", "item": "w", "value": 12, "secret": "old"}
REC2 = {"id": 8, "title": "Gadget", "item": "g", "value": 8, "secret": "new"}

WORK = tempfile.mkdtemp(prefix="rebar-mcp-evidence-")
DATA = os.path.join(WORK, "data")
os.makedirs(DATA)
ARCH = os.path.join(DATA, "items.json")
REG = os.path.join(WORK, "registry.json")
with open(REG, "w", encoding="utf-8") as fh:
    json.dump({"tools": [{"name": "items", "archive": "items.json",
                          "fields": SPEC["fields"]}]}, fh)


def write_arch(rows):
    with open(ARCH, "w", encoding="utf-8") as fh:
        json.dump(rows, fh)


write_arch([REC, REC2])


class Producer(LearnMiscMixin):
    """The real producer mixin with only the state it reads."""

    tools = {"items": {"archive": "items.json", "fields": SPEC["fields"]}}


def produce(rows):
    result = Producer()._with_evidence(
        {"status": "done", "tool": "items", "records": rows})
    return result["evidence"]


def run_verifier(name, answer, want):
    path = os.path.join(WORK, name.replace(" ", "_") + ".json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(answer, fh)
    proc = subprocess.run(
        [sys.executable,
         os.path.join(REBAR_HOME, "tool_system", "verify_answer.py"),
         path, "--data", DATA, "--registry", REG],
        capture_output=True, text=True)
    got = proc.returncode
    gate(name, got == want,
         "want exit %d, got %d\n%s%s" % (want, got, proc.stdout,
                                        proc.stderr))


# --- the encoding contract -------------------------------------------------
gate("producer digest equals verifier digest",
     produce([REC])[0]["digest"] == verify_answer.digest_of("items", REC, SPEC),
     (produce([REC])[0]["digest"], verify_answer.digest_of("items", REC, SPEC)))
gate("digest names the v2 schema",
     evidence_digest.DIGEST_SCHEMA == verify_answer.DIGEST_SCHEMA
     == "rebar-evidence-v2",
     evidence_digest.DIGEST_SCHEMA)
gate("digest ignores mapping order",
     evidence_digest.digest_of("items", {"id": 7, "a": 1, "b": 2})
     == evidence_digest.digest_of("items", {"b": 2, "id": 7, "a": 1}))
gate("digest keeps JSON types distinct",
     len({evidence_digest.digest_of("items", {"id": 7, "value": v})
          for v in (1, 1.0, True, "1")}) == 4)
gate("digest keeps list order significant",
     evidence_digest.digest_of("items", {"id": 7, "tags": ["a", "b"]})
     != evidence_digest.digest_of("items", {"id": 7, "tags": ["b", "a"]}))
_legacy = __import__("hashlib").sha256(json.dumps(
    {"tool": "items", "id": str(REC.get("id")),
     "fields": {"title": json.dumps(REC["title"]),
                "value": json.dumps(REC["value"])}},
    sort_keys=True, default=str).encode("utf-8")).hexdigest()
gate("v2 digest differs from the v1 projection digest",
     produce([REC])[0]["digest"] != _legacy, _legacy)

# --- end to end through the verifier ---------------------------------------
run_verifier("valid citation", {"evidence": produce([REC])}, 0)
run_verifier("valid union total",
             {"answer": "the total is 20",
              "evidence": produce([REC]) + produce([REC2])}, 0)
run_verifier("wrong union total",
             {"answer": "the total is 999",
              "evidence": produce([REC]) + produce([REC2])}, 1)
run_verifier("duplicate citation",
             {"answer": "the title is Widget",
              "evidence": produce([REC]) + produce([REC])}, 1)
run_verifier("undeclared field stated",
             {"answer": "the secret is old", "evidence": produce([REC])}, 1)
run_verifier("wrong field value",
             {"answer": "the value is 13", "evidence": produce([REC])}, 1)
run_verifier("split calls still form one union",
             {"answer": "the total is 20",
              "evidence": produce([REC]) + produce([REC2])}, 0)
run_verifier("split calls duplicate one record",
             {"answer": "the title is Widget",
              "evidence": produce([REC]) + produce([REC])}, 1)

# an undeclared field changed after the citation invalidates it
write_arch([dict(REC, secret="changed"), REC2])
run_verifier("undeclared field change invalidates digest",
             {"evidence": produce([REC])}, 1)
write_arch([REC, REC2])

print("\nEVIDENCE-DIGEST-%s fails=%d"
      % ("OK" if not FAILS else "FAILED", len(FAILS)))
sys.exit(0 if not FAILS else 1)
