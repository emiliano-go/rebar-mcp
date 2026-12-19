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


# --- file operations, SEARCH/REPLACE, checkpoints and refactors -------------

def test_create_rename_edit_delete_chain_then_rollback(tmp_path):
    session = make_repo(tmp_path)
    original_math = (tmp_path / "pkg/math.py").read_bytes()
    session.stage_patch(edits=[
        {"op": "create", "path": "pkg/new.py", "content": "X = 1\n"},
        {"op": "rename", "path": "pkg/math.py", "to": "pkg/arithmetic.py"},
        {"path": "pkg/new.py", "old": "X = 1", "new": "X = 2"},
        {"op": "delete", "path": "tests/test_math.py"},
    ])
    assert not (tmp_path / "pkg/math.py").exists()
    assert (tmp_path / "pkg/arithmetic.py").read_text() == \
        "def add(a, b):\n    return a - b\n"
    assert (tmp_path / "pkg/new.py").read_text() == "X = 2\n"
    assert not (tmp_path / "tests/test_math.py").exists()
    session.rollback()
    assert (tmp_path / "pkg/math.py").read_bytes() == original_math
    assert not (tmp_path / "pkg/new.py").exists()
    assert (tmp_path / "tests/test_math.py").exists()


def test_create_refuses_an_existing_file(tmp_path):
    session = make_repo(tmp_path)
    with pytest.raises(CodeError, match="already exists"):
        session.stage_patch(edits=[
            {"op": "create", "path": "pkg/math.py", "content": "x\n"}])


def test_delete_then_create_in_one_change_is_an_edit(tmp_path):
    session = make_repo(tmp_path)
    session.stage_patch(edits=[
        {"op": "delete", "path": "pkg/math.py"},
        {"op": "create", "path": "pkg/math.py", "content": "def add(a, b):\n"
                                                          "    return a + b\n"},
    ])
    assert (tmp_path / "pkg/math.py").read_text() == (
        "def add(a, b):\n    return a + b\n")
    session.rollback()
    assert (tmp_path / "pkg/math.py").read_text() == (
        "def add(a, b):\n    return a - b\n")


def test_search_replace_blocks_apply_and_roll_back(tmp_path):
    session = make_repo(tmp_path)
    head, mid, tail = ("<<<<<<< SEARCH", "=======", ">>>>>>> REPLACE")
    blocks = "\n".join([
        "pkg/math.py", head, "    return a - b", mid, "    return a + b", tail,
        "pkg/created.py", head, mid, "VALUE = 1", tail, ""])
    session.stage_patch(search_replace=blocks)
    assert "return a + b" in (tmp_path / "pkg/math.py").read_text()
    assert (tmp_path / "pkg/created.py").read_text() == "VALUE = 1"
    session.rollback()
    assert "return a - b" in (tmp_path / "pkg/math.py").read_text()
    assert not (tmp_path / "pkg/created.py").exists()


def test_pure_rename_patch_moves_the_file_and_rolls_back(tmp_path):
    session = make_repo(tmp_path)
    patch = """diff --git a/pkg/math.py b/pkg/arithmetic.py
similarity index 100%
rename from pkg/math.py
rename to pkg/arithmetic.py
"""
    result = session.stage_patch(patch=patch)
    assert result["status"] == "applied"
    assert not (tmp_path / "pkg/math.py").exists()
    assert (tmp_path / "pkg/arithmetic.py").read_text() == (
        "def add(a, b):\n    return a - b\n")
    session.rollback()
    assert (tmp_path / "pkg/math.py").exists()
    assert not (tmp_path / "pkg/arithmetic.py").exists()


def test_rename_with_content_patch_applies_to_the_new_path(tmp_path):
    session = make_repo(tmp_path)
    patch = """diff --git a/pkg/math.py b/pkg/arithmetic.py
--- a/pkg/math.py
+++ b/pkg/arithmetic.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
"""
    session.stage_patch(patch=patch)
    assert not (tmp_path / "pkg/math.py").exists()
    assert (tmp_path / "pkg/arithmetic.py").read_text() == (
        "def add(a, b):\n    return a + b\n")


def test_git_prefix_configured_as_c_and_w_is_still_understood(tmp_path):
    session = make_repo(tmp_path)
    patch = """diff --git c/pkg/math.py w/pkg/math.py
--- c/pkg/math.py
+++ w/pkg/math.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
"""
    session.stage_patch(patch=patch)
    assert "return a + b" in (tmp_path / "pkg/math.py").read_text()


def test_duplicate_patch_entry_is_refused(tmp_path):
    session = make_repo(tmp_path)
    entry = """--- a/pkg/math.py
+++ b/pkg/math.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
"""
    with pytest.raises(CodeError, match="names .* twice"):
        session.stage_patch(patch=entry + entry)


def test_read_past_the_end_is_an_empty_range(tmp_path):
    session = make_repo(tmp_path)
    result = session.read("pkg/math.py", start=99)
    assert result["text"] == ""
    assert result["total_lines"] == 2


def test_search_does_not_follow_a_symlink_out_of_the_root(tmp_path):
    session = make_repo(tmp_path)
    outside = tmp_path.parent / "outside-secret.txt"
    outside.write_text("SECRET-MARKER\n")
    os.symlink(outside, tmp_path / "link.txt")
    found = session.search("SECRET-MARKER")
    assert found["matches"] == []


def test_commit_refuses_a_file_changed_after_staging(tmp_path):
    session = make_repo(tmp_path)
    session.policy = "confirm"
    staged = session.stage_patch(patch=PATCH)
    (tmp_path / "pkg/math.py").write_text("def add(a, b):\n    return 0\n")
    token = session.approve(staged["change"])["approval_token"]
    with pytest.raises(CodeError, match="changed since it was staged"):
        session.commit(staged["change"], approval_token=token)
    assert (tmp_path / "pkg/math.py").read_text() == (
        "def add(a, b):\n    return 0\n")


def test_rollback_all_is_all_or_nothing(tmp_path):
    session = make_repo(tmp_path)
    one = session.stage_patch(edits=[
        {"path": "pkg/math.py", "old": "return a - b", "new": "return a + b"}])
    session.stage_patch(edits=[
        {"path": "tests/test_math.py", "old": "== 5", "new": "== 6"}])
    (tmp_path / "pkg/math.py").write_text("outside edit\n")
    with pytest.raises(CodeError, match="changed since the patch"):
        session.rollback(all_changes=True)
    # the second change is still applied: nothing was half-undone
    assert "== 6" in (tmp_path / "tests/test_math.py").read_text()
    assert session.changes[one["change"]].applied


def test_checkpoint_rolls_back_only_later_changes(tmp_path):
    session = make_repo(tmp_path)
    session.stage_patch(edits=[
        {"path": "pkg/math.py", "old": "return a - b", "new": "return a + b"}])
    session.checkpoint("after-fix")
    session.stage_patch(edits=[
        {"path": "tests/test_math.py", "old": "== 5", "new": "== 6"}])
    result = session.rollback(checkpoint="after-fix")
    assert result["status"] == "rolled_back"
    assert "return a + b" in (tmp_path / "pkg/math.py").read_text()
    assert "== 5" in (tmp_path / "tests/test_math.py").read_text()
    history = session.history()
    assert "after-fix" in history["checkpoints"]


def test_rename_file_updates_python_imports_and_rolls_back(tmp_path):
    session = make_repo(tmp_path, {
        "pkg/__init__.py": "",
        "pkg/old.py": "VALUE = 1\n",
        "pkg/user.py": ("from pkg.old import VALUE\n\n\n"
                        "def get():\n    return VALUE\n"),
        "pkg/rel.py": "from .old import VALUE\n",
        "tests/test_user.py": ("from pkg.old import VALUE\n"
                               "from pkg import old\n\n\n"
                               "def test():\n    assert old.VALUE == 1\n"),
    })
    before = {rel: (tmp_path / rel).read_bytes() for rel in (
        "pkg/old.py", "pkg/user.py", "pkg/rel.py", "tests/test_user.py")}
    result = session.rename_file("pkg/old.py", "pkg/new.py")
    assert not (tmp_path / "pkg/old.py").exists()
    assert (tmp_path / "pkg/new.py").read_text() == "VALUE = 1\n"
    assert "from pkg.new import VALUE" in (tmp_path / "pkg/user.py").read_text()
    assert "from .new import VALUE" in (tmp_path / "pkg/rel.py").read_text()
    test_text = (tmp_path / "tests/test_user.py").read_text()
    assert "from pkg.new import VALUE" in test_text
    assert "from pkg import new" in test_text
    assert result["references"]
    session.rollback()
    for rel, data in before.items():
        assert (tmp_path / rel).read_bytes() == data
    assert not (tmp_path / "pkg/new.py").exists()


def test_rename_symbol_is_token_aware_and_previews(tmp_path):
    session = make_repo(tmp_path, {
        "pkg/a.py": ("def helper(x):\n    return x\n\n\n"
                     "def use():\n    return helper(1)\n"),
        "pkg/b.py": ("from pkg.a import helper\n\n"
                     "NOTE = 'helper'  # helper\nhelper(2)\n"),
    })
    preview = session.rename_symbol("helper", "assist", dry_run=True)
    assert preview["status"] == "preview"
    assert "helper" in (tmp_path / "pkg/a.py").read_text()
    session.rename_symbol("helper", "assist")
    a_text = (tmp_path / "pkg/a.py").read_text()
    b_text = (tmp_path / "pkg/b.py").read_text()
    assert "def assist(x):" in a_text and "return assist(1)" in a_text
    assert "from pkg.a import assist" in b_text
    assert "NOTE = 'helper'  # helper" in b_text
    assert "assist(2)" in b_text
    session.rollback()
    assert "def helper(x):" in (tmp_path / "pkg/a.py").read_text()


def test_apply_review_suggestion(tmp_path):
    session = make_repo(tmp_path)
    body = ("this subtracts\n```suggestion\n    return a + b\n```\n")
    result = session.apply_review("pkg/math.py", 2, body=body)
    assert result["review"]["replaced"] == 1
    assert (tmp_path / "pkg/math.py").read_text() == (
        "def add(a, b):\n    return a + b\n")
    session.rollback()
    assert (tmp_path / "pkg/math.py").read_text() == (
        "def add(a, b):\n    return a - b\n")


def test_apply_review_without_a_suggestion_refuses(tmp_path):
    session = make_repo(tmp_path)
    with pytest.raises(CodeError, match="no .*suggestion"):
        session.apply_review("pkg/math.py", 2, body="please fix this")


def test_export_then_import_a_patch(tmp_path):
    session = make_repo(tmp_path)
    code = session.stage_patch(patch=PATCH)
    exported = session.export_patch(path="fix.patch")
    assert exported["exported"] == "fix.patch"
    assert "return a + b" in (tmp_path / "fix.patch").read_text()
    # Undo only the code change: the exported patch file stays on disk.
    session.rollback(change_id=code["change"])
    assert "return a - b" in (tmp_path / "pkg/math.py").read_text()

    # A fresh session imports the saved patch and can roll it back.
    shared = CodeSession(str(tmp_path), policy="auto")
    result = shared.import_patch("fix.patch")
    assert result["status"] == "applied"
    assert "return a + b" in (tmp_path / "pkg/math.py").read_text()
    shared.rollback()
    assert "return a - b" in (tmp_path / "pkg/math.py").read_text()


def test_git_refuses_to_move_head_while_changes_are_applied(tmp_path):
    import subprocess
    session = make_repo(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path,
                   check=True)
    for key, value in (("user.email", "t@example.com"),
                       ("user.name", "T")):
        subprocess.run(["git", "config", key, value], cwd=tmp_path,
                       check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path,
                   check=True)
    session.stage_patch(patch=PATCH)
    session.git("branch", branch_action="create", name="other")
    with pytest.raises(CodeError, match="pending"):
        session.git("branch", branch_action="switch", name="other")
    session.rollback()
    assert session.git("branch", branch_action="switch",
                       name="other")["ok"]


def test_git_writes_follow_the_session_policy(tmp_path):
    import subprocess
    session = make_repo(tmp_path)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    session.policy = "deny"
    assert session.git("status")["ok"]
    with pytest.raises(CodeError, match="read-only"):
        session.git("commit", message="nope")


def _git_repo(tmp_path):
    import subprocess
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=tmp_path,
                   check=True)
    for key, value in (("user.email", "t@example.com"), ("user.name", "T"),
                       ("diff.mnemonicPrefix", "true")):
        subprocess.run(["git", "config", key, value], cwd=tmp_path,
                       check=True)
    subprocess.run(["git", "add", "-A"], cwd=tmp_path, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=tmp_path,
                   check=True)

    def git(*argv):
        return subprocess.run(["git"] + list(argv), cwd=tmp_path, check=True,
                              capture_output=True, text=True).stdout
    return git


def test_a_real_git_diff_with_mnemonic_prefixes_applies(tmp_path):
    session = make_repo(tmp_path)
    git = _git_repo(tmp_path)
    (tmp_path / "pkg/math.py").write_text("def add(a, b):\n    return a + b\n")
    diff = git("diff", "HEAD")
    assert "--- c/pkg/math.py" in diff and "+++ w/pkg/math.py" in diff
    # A patch describes a transition: put the tree back to its old side.
    git("reset", "-q", "--hard", "HEAD")
    session.stage_patch(patch=diff)
    assert (tmp_path / "pkg/math.py").read_text() == (
        "def add(a, b):\n    return a + b\n")


def test_a_real_git_rename_diff_applies(tmp_path):
    session = make_repo(tmp_path)
    git = _git_repo(tmp_path)
    git("mv", "pkg/math.py", "pkg/arithmetic.py")
    diff = git("diff", "HEAD", "-M")
    assert "rename from pkg/math.py" in diff
    git("reset", "-q", "--hard", "HEAD")
    session.stage_patch(patch=diff)
    assert not (tmp_path / "pkg/math.py").exists()
    assert (tmp_path / "pkg/arithmetic.py").exists()
    session.rollback()
    assert (tmp_path / "pkg/math.py").exists()
    assert not (tmp_path / "pkg/arithmetic.py").exists()
