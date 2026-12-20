#!/usr/bin/env python3
"""An archive that failed is never silent: a named reason, not no_tool.

The failure this pins: with the Rust organ binary missing, ``_docs_ingest``
returned an abstain that only a benchmark's ``row["ingests"]`` kept, and the
question turn that followed answered ``no_tool`` - the archive was never
empty, it was unavailable, and the person was told the wrong thing.

What is checked:
  1. a missing organ binary answers ``archive_unavailable`` with an
     ``organ_missing`` error and an archive step in the trace;
  2. a broken binary is a backend failure, and a corrupt archive is named as
     one - both still ``archive_unavailable``;
  3. the record survives into a FRESH ToolCtl for the same owner and data
     root (a runner recreates its controller per date), so the question turn
     carries the reason too;
  4. another owner's workspace is untouched, and a workspace with no failure
     still answers an irrelevant question with the ordinary ``no_tool``;
  5. an ordinary refusal (a path that does not exist) stays ``no_tool`` and
     records nothing - only a real ingest failure is surfaced;
  6. a successful ingest clears the record (needs a real organ binary).

Run: python3 tests/test_docs_ingest_failure.py
Env:
  REBAR_HOME            the rebar checkout holding core_py/organ
                        (default: the sibling ../rebar or the parent worktree)
  REBAR_ORGAN_RS_BIN    a real organ binary, for case 6 only
  REBAR_FASTPATH_LIB    core-rs build, if the checkout has none; otherwise the
                        handle() assertions are reported SKIP, not failed.
"""
import os
import shutil
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)

FAILS = []
PASSES = []
SKIPS = []

# Kept from the start: the failure cases unset the environment variable, so
# the success case could not find the binary the run was given.
REAL_ORGAN = os.environ.get("REBAR_ORGAN_RS_BIN") or ""

CORPUS = {
    "alpha.md": "# Alpha\n\nThe alpha rule says keep the widget blue.\n",
    "beta.md": "# Beta\n\nThe beta rule says the gadget is round.\n",
}


def check(name, ok, extra=None):
    print(("ok   " if ok else "FAIL ") + name
          + ("" if ok else " :: " + repr(extra)[:300]))
    if ok:
        PASSES.append(name)
    else:
        FAILS.append(name)


def skip(name, why):
    print("skip " + name + " :: " + why)
    SKIPS.append(name)


def _corpus(root):
    folder = os.path.join(str(root), "corpus")
    os.makedirs(folder, exist_ok=True)
    for name, text in CORPUS.items():
        with open(os.path.join(folder, name), "w", encoding="utf-8") as fh:
            fh.write(text)
    return folder


def _ctl(root, user="alice", organ=None):
    """One engine, with the organ binary this case wants (None = missing)."""
    os.makedirs(str(root), exist_ok=True)
    if organ is None:
        os.environ.pop("REBAR_ORGAN_RS_BIN", None)
    else:
        os.environ["REBAR_ORGAN_RS_BIN"] = str(organ)
    os.environ["REBAR_TOTEM"] = "0"
    os.environ["REBAR_DATA_ROOT"] = str(root)
    os.environ["REBAR_ORGAN_RS_ARCHIVE"] = os.path.join(str(root), "organ")
    from rebar_mcp_server import testing
    return testing.engine_ctl(user=user, data=str(root))


def _handle(ctl, text):
    """handle(), or None when this checkout cannot route (no core-rs build)."""
    try:
        return ctl.handle(text)
    except RuntimeError as exc:
        if "fastpath" in str(exc).lower() or "routing requires" in str(exc).lower():
            return None
        raise


def _fake_binary(root, name, body):
    path = os.path.join(str(root), name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)
    os.chmod(path, 0o755)
    return path


def case_missing(root):
    ctl = _ctl(os.path.join(str(root), "missing-owner"),
               organ=os.path.join(str(root), "no-such-rebar-organ"))
    try:
        r = ctl._docs_ingest(_corpus(root))
        check("missing binary: reason is archive_unavailable",
              r.get("status") == "abstain"
              and r.get("reason") == "archive_unavailable", r)
        check("missing binary: error kind names the organ",
              (r.get("error") or {}).get("kind") == "organ_missing", r)
        check("missing binary: detail says what is missing",
              "rust organ binary not found" in (r.get("detail") or ""), r)
        check("missing binary: trace keeps the archive step",
              bool(r.get("trace"))
              and r["trace"][0].get("step") == "archive ingest"
              and r["trace"][0].get("verdict") == "failed", r)
        return ctl
    finally:
        ctl.close()


def case_reaches_turn_and_fresh_instance(root):
    data = os.path.join(str(root), "turn-owner")
    first = _ctl(data, organ=os.path.join(str(root), "no-such-rebar-organ"))
    try:
        first._docs_ingest(_corpus(root))
    finally:
        first.close()
    # A runner that recreates its controller per date loses every attribute
    # but keeps the data root: the reason must come back from there.
    fresh = _ctl(data)
    try:
        r = _handle(fresh, "what does the alpha rule say")
        if r is None:
            skip("fresh instance: question carries the failure",
                 "no core-rs fastpath in this checkout")
            return
        check("fresh instance: question carries the failure",
              r.get("reason") == "archive_unavailable"
              and bool(r.get("trace"))
              and "rust organ binary not found" in (r.get("detail") or ""), r)
        check("fresh instance: no_tool is not the answer",
              r.get("reason") != "no_tool", r)
    finally:
        fresh.close()


def case_broken_binary(root):
    organ = _fake_binary(root, "broken-organ",
                         "#!/bin/sh\necho 'cannot execute: broken build' >&2\n"
                         "exit 3\n")
    ctl = _ctl(os.path.join(str(root), "broken-owner"), organ=organ)
    try:
        r = ctl._docs_ingest(_corpus(root))
        check("broken binary: archive_unavailable",
              r.get("reason") == "archive_unavailable", r)
        check("broken binary: backend error kind",
              (r.get("error") or {}).get("kind") == "backend", r)
    finally:
        ctl.close()


def case_corrupt_archive(root):
    organ = _fake_binary(
        root, "corrupt-organ",
        "#!/bin/sh\n"
        "case \"$1\" in\n"
        "  init) mkdir -p \"$2\"; printf 'not a manifest\\n' > \"$2/manifest.tsv\"; exit 0 ;;\n"
        "  serve) exit 0 ;;\n"
        "  *) echo 'archive manifest is corrupt: bad magic' >&2; exit 4 ;;\n"
        "esac\n")
    ctl = _ctl(os.path.join(str(root), "corrupt-owner"), organ=organ)
    try:
        r = ctl._docs_ingest(_corpus(root))
        check("corrupt archive: archive_unavailable",
              r.get("reason") == "archive_unavailable", r)
        check("corrupt archive: named as an archive failure",
              (r.get("error") or {}).get("kind") == "archive_corrupt", r)
    finally:
        ctl.close()


def case_owner_isolation(root):
    failed = _ctl(os.path.join(str(root), "iso-alice"),
                  user="alice", organ=os.path.join(str(root), "no-such-organ"))
    try:
        failed._docs_ingest(_corpus(root))
    finally:
        failed.close()
    other = _ctl(os.path.join(str(root), "iso-bob"), user="bob")
    try:
        r = _handle(other, "what color is the teapot on mars")
        if r is None:
            skip("another owner is untouched", "no core-rs fastpath")
            return
        check("another owner is untouched",
              r.get("reason") == "no_tool"
              and not r.get("trace"), r)
    finally:
        other.close()


def case_personal_history(root):
    """A refusal from a record store is not silent when the archive failed."""
    data = os.path.join(str(root), "history-owner")
    first = _ctl(data, organ=os.path.join(str(root), "no-such-organ"))
    try:
        first._docs_ingest(_corpus(root))
    finally:
        first.close()
    fresh = _ctl(data)
    try:
        r = _handle(fresh, "I was going through our previous chat - "
                           "what was the venue?")
        if r is None:
            skip("personal-history refusal is not silent",
                 "no core-rs fastpath in this checkout")
            return
        check("personal-history refusal is not silent",
              r.get("reason") == "archive_unavailable"
              and bool(r.get("trace")), r)
    finally:
        fresh.close()


def case_normal_no_tool(root):
    ctl = _ctl(os.path.join(str(root), "clean-owner"))
    try:
        check("a clean workspace records nothing",
              ctl._docs_failure_state() is None)
        r = _handle(ctl, "what color is the teapot on mars")
        if r is None:
            skip("normal irrelevant turn stays no_tool", "no core-rs fastpath")
            return
        check("normal irrelevant turn stays no_tool",
              r.get("status") == "abstain" and r.get("reason") == "no_tool"
              and not r.get("trace"), r)
    finally:
        ctl.close()


def case_ordinary_refusal(root):
    ctl = _ctl(os.path.join(str(root), "refusal-owner"))
    try:
        r = ctl._docs_ingest(os.path.join(str(root), "not-there"))
        check("a missing path is still an ordinary refusal",
              r.get("reason") == "no_tool", r)
        check("a missing path records no archive failure",
              ctl._docs_failure_state() is None)
    finally:
        ctl.close()


def case_success_clears(root):
    organ = REAL_ORGAN or os.path.join(
        REBAR_HOME, "organ-rs", "target", "release", "rebar-organ")
    if not os.path.isfile(organ):
        skip("a successful ingest clears the record",
             "no real organ binary at %s" % organ)
        return
    ctl = _ctl(os.path.join(str(root), "success-owner"), organ=organ)
    try:
        r = ctl._docs_ingest(_corpus(root))
        check("successful ingest is done", r.get("status") == "done", r)
        check("successful ingest clears the record",
              ctl._docs_failure_state() is None)
    finally:
        ctl.close()


def main():
    root = tempfile.mkdtemp(prefix="rebar_ingest_failure_")
    try:
        case_missing(root)
        case_reaches_turn_and_fresh_instance(root)
        case_broken_binary(root)
        case_corrupt_archive(root)
        case_owner_isolation(root)
        case_personal_history(root)
        case_normal_no_tool(root)
        case_ordinary_refusal(root)
        case_success_clears(root)
    finally:
        shutil.rmtree(root, ignore_errors=True)
    print("\n%d passed, %d failed, %d skipped"
          % (len(PASSES), len(FAILS), len(SKIPS)))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
