#!/usr/bin/env python3
"""The code-fixing session: patches, approvals, tests and rollback.

Every case runs in a throwaway repository. The claims are the ones the tool
layer makes to a model: a patch is all or nothing, a pre-image is restored
exactly, an unapproved change never lands, and a test run comes back parsed
rather than as an unread blob.

Run: python3 -m pytest tests/test_code_session.py
"""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from rebar_mcp_server.code_session import CodeError, CodeSession  # noqa: E402


def make_repo(tmp_path, files=None):
    files = files or {
        "pkg/__init__.py": "",
        "pkg/math.py": ("def add(a, b):\n"
                        "    return a - b\n"),
        "tests/test_math.py": ("from pkg.math import add\n\n\n"
                               "def test_add():\n"
                               "    assert add(2, 3) == 5\n"),
    }
    for rel, text in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return CodeSession(str(tmp_path), policy="auto")


PATCH = """--- a/pkg/math.py
+++ b/pkg/math.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
"""


def test_read_search_and_context(tmp_path):
    session = make_repo(tmp_path)
    read = session.read("pkg/math.py", start=2)
    assert read["text"] == "    return a - b"
    assert read["total_lines"] == 2
    found = session.search(r"return a", glob="*.py")
    assert [(m["path"], m["line"]) for m in found["matches"]] == [
        ("pkg/math.py", 2)]
    context = session.context("pkg/math.py", 2)
    assert context["enclosing"]["name"] == "add"
    assert context["enclosing"]["kind"] == "FunctionDef"


def test_unified_diff_applies_and_rolls_back_exactly(tmp_path):
    session = make_repo(tmp_path)
    before = (tmp_path / "pkg/math.py").read_bytes()
    result = session.stage_patch(patch=PATCH)
    assert result["status"] == "applied"
    assert "return a + b" in (tmp_path / "pkg/math.py").read_text()
    rolled = session.rollback()
    assert rolled["status"] == "rolled_back"
    assert (tmp_path / "pkg/math.py").read_bytes() == before


def test_a_bad_hunk_refuses_the_whole_patch(tmp_path):
    session = make_repo(tmp_path)
    before = (tmp_path / "pkg/math.py").read_bytes()
    bad = PATCH + """--- a/tests/test_math.py
+++ b/tests/test_math.py
@@ -1,2 +1,2 @@
 from pkg.math import add
-from pkg.other import nope
+from pkg.other import yes
"""
    with pytest.raises(CodeError, match="does not match"):
        session.stage_patch(patch=bad)
    assert (tmp_path / "pkg/math.py").read_bytes() == before
    assert session.status()["applied"] == []


def test_confirm_policy_needs_approval_and_token(tmp_path):
    session = make_repo(tmp_path)
    session.policy = "confirm"
    staged = session.stage_patch(patch=PATCH)
    assert staged["status"] == "staged"
    assert "return a - b" in (tmp_path / "pkg/math.py").read_text()
    with pytest.raises(CodeError, match="not been approved"):
        session.commit(staged["change"])
    approval = session.approve(staged["change"])
    with pytest.raises(CodeError, match="does not match"):
        session.commit(staged["change"], approval_token="wrong")
    done = session.commit(staged["change"],
                          approval_token=approval["approval_token"])
    assert done["status"] == "applied"
    assert "return a + b" in (tmp_path / "pkg/math.py").read_text()


def test_deny_policy_is_read_only(tmp_path):
    session = make_repo(tmp_path)
    session.policy = "deny"
    with pytest.raises(CodeError, match="read-only"):
        session.stage_patch(patch=PATCH)
    assert "return a - b" in (tmp_path / "pkg/math.py").read_text()


def test_rollback_refuses_after_an_outside_edit(tmp_path):
    session = make_repo(tmp_path)
    session.stage_patch(patch=PATCH)
    (tmp_path / "pkg/math.py").write_text("def add(a, b):\n    return 0\n")
    with pytest.raises(CodeError, match="changed since the patch"):
        session.rollback()
    # and the refusal changed nothing
    assert (tmp_path / "pkg/math.py").read_text() == (
        "def add(a, b):\n    return 0\n")


def test_exact_edits_new_file_and_rollback(tmp_path):
    session = make_repo(tmp_path)
    result = session.stage_patch(edits=[
        {"path": "pkg/math.py", "old": "return a - b", "new": "return a + b"}])
    assert result["status"] == "applied"
    session.rollback()
    assert "return a - b" in (tmp_path / "pkg/math.py").read_text()


def test_edit_must_be_unique(tmp_path):
    session = make_repo(tmp_path, {
        "pkg/math.py": "x = 1\nx = 1\n", "tests/test_math.py": ""})
    with pytest.raises(CodeError, match="occurs 2 times"):
        session.stage_patch(edits=[
            {"path": "pkg/math.py", "old": "x = 1", "new": "x = 2"}])


def test_edits_to_one_file_chain(tmp_path):
    session = make_repo(tmp_path, {
        "pkg/math.py": "a = 1\nb = 2\n", "tests/test_math.py": ""})
    session.stage_patch(edits=[
        {"path": "pkg/math.py", "old": "a = 1", "new": "a = 10"},
        {"path": "pkg/math.py", "old": "a = 10", "new": "a = 100"}])
    assert (tmp_path / "pkg/math.py").read_text() == "a = 100\nb = 2\n"
    session.rollback()
    assert (tmp_path / "pkg/math.py").read_text() == "a = 1\nb = 2\n"


def test_new_file_patch_and_rollback_deletes_it(tmp_path):
    session = make_repo(tmp_path)
    patch = """--- /dev/null
+++ b/pkg/new.py
@@ -0,0 +1,2 @@
+VALUE = 1
+OTHER = 2
"""
    session.stage_patch(patch=patch)
    assert (tmp_path / "pkg/new.py").read_text() == "VALUE = 1\nOTHER = 2\n"
    session.rollback()
    assert not (tmp_path / "pkg/new.py").exists()


@pytest.mark.parametrize("target", ["../outside.py", "/etc/passwd"])
def test_reads_stay_inside_the_root(tmp_path, target):
    session = make_repo(tmp_path)
    with pytest.raises(CodeError, match="outside the session root"):
        session.read(target)


def test_version_control_internals_are_not_writable(tmp_path):
    session = make_repo(tmp_path, {".git/config": "x\n", "pkg/a.py": "x\n"})
    with pytest.raises(CodeError, match="refusing to write under"):
        session.stage_patch(edits=[
            {"path": ".git/config", "old": "x", "new": "y"}])


def test_symlink_cannot_escape(tmp_path):
    session = make_repo(tmp_path)
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("secret")
    os.symlink(outside, tmp_path / "link.txt")
    with pytest.raises(CodeError, match="outside the session root"):
        session.read("link.txt")


def test_test_runner_parses_a_failure_then_a_pass(tmp_path):
    session = make_repo(tmp_path)
    failing = session.run_tests()
    assert failing["exit_code"] != 0
    assert failing["failed"] == 1
    assert failing["failures"][0]["file"] == "tests/test_math.py"
    assert failing["location"]["file"] == "tests/test_math.py"
    assert "assert" in failing["output"].lower()
    session.stage_patch(patch=PATCH)
    passing = session.run_tests()
    assert passing["ok"] and passing["passed"] == 1


def test_test_runner_rejects_an_unknown_runner(tmp_path):
    session = make_repo(tmp_path)
    with pytest.raises(CodeError, match="runner must be"):
        session.run_tests(runner="bash")


def test_collection_error_is_parsed_not_just_an_exit_code(tmp_path):
    session = make_repo(tmp_path, {
        "pkg/broken.py": "def x(:\n",
        "tests/test_broken.py": "from pkg.broken import x\n"})
    run = session.run_tests()
    assert not run["ok"] and run["exit_code"] == 2
    assert run["errors"] == 1
    assert run["location"]["file"] == "tests/test_broken.py"
    assert "SyntaxError" in run["error"]


def test_script_runner_runs_gate_style_suites(tmp_path):
    session = make_repo(tmp_path, {
        "check.py": ("import sys\n"
                     "if '--bad' in sys.argv:\n"
                     "    print('FAIL the gate')\n"
                     "    sys.exit(1)\n"
                     "print('gate ok')\n"),
        "tests/test_math.py": ""})
    ok = session.run_tests(runner="python", target="check.py")
    assert ok["ok"] and ok["exit_code"] == 0
    bad = session.run_tests(runner="python", target="check.py",
                            args=["--bad"])
    assert not bad["ok"] and bad["failed"] == 1
    assert bad["summary"] == "FAIL the gate"


def test_close_can_roll_back(tmp_path):
    session = make_repo(tmp_path)
    before = (tmp_path / "pkg/math.py").read_bytes()
    session.stage_patch(patch=PATCH)
    result = session.close(rollback=True)
    assert result["rollback"]["status"] == "rolled_back"
    assert (tmp_path / "pkg/math.py").read_bytes() == before


def test_empty_file_reads_as_empty(tmp_path):
    session = make_repo(tmp_path, {"pkg/empty.py": "",
                                   "tests/test_math.py": ""})
    result = session.read("pkg/empty.py")
    assert result["text"] == ""
    assert result["total_lines"] == 0


def test_delete_patch_removes_and_rollback_restores(tmp_path):
    session = make_repo(tmp_path)
    before = (tmp_path / "pkg/math.py").read_bytes()
    patch = """--- a/pkg/math.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def add(a, b):
-    return a - b
"""
    session.stage_patch(patch=patch)
    assert not (tmp_path / "pkg/math.py").exists()
    session.rollback()
    assert (tmp_path / "pkg/math.py").read_bytes() == before
