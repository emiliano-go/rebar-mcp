#!/usr/bin/env python3
"""code_git: the git face of a code session.

Real git repositories are made in throwaway directories: the claims are the
ones the tool makes to a model - a read verb is parsed, a write verb is
bounded, a path cannot leave the session roots, and there is no push.

Run: python3 -m pytest tests/test_code_git.py
"""
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from rebar_mcp_server.code_git import GitError, GitRepo  # noqa: E402

GIT_ENV = {"GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
           "GIT_COMMITTER_NAME": "Test",
           "GIT_COMMITTER_EMAIL": "test@example.com"}


def run(root, *argv):
    return subprocess.run(["git"] + list(argv), cwd=root, check=True,
                          capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV})


def make_repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    run(root, "init", "-q", "-b", "main")
    run(root, "config", "user.email", "test@example.com")
    run(root, "config", "user.name", "Test")
    (root / "app.py").write_text("def add(a, b):\n    return a - b\n")
    (root / "README.md").write_text("# demo\n")
    run(root, "add", "-A")
    run(root, "commit", "-qm", "initial")
    return root


@pytest.fixture
def repo(tmp_path):
    return GitRepo(str(make_repo(tmp_path)), policy="auto")


def test_status_diff_log_blame(repo):
    root = repo.root
    with open(os.path.join(root, "app.py"), "a") as fh:
        fh.write("\n# a comment\n")
    status = repo.status()
    assert status["dirty"]
    assert status["entries"][0]["path"] == "app.py"
    assert status["branch"]["head"] == "main"

    diff = repo.diff()
    assert not diff["empty"]
    assert "+# a comment" in diff["output"]

    log = repo.log(limit=5)
    assert len(log["commits"]) == 1
    assert log["commits"][0]["subject"] == "initial"

    blame = repo.blame("app.py")
    assert blame["lines"][0]["author"] == "Test"
    assert blame["lines"][0]["text"] == "def add(a, b):"
    assert len(blame["lines"][0]["commit"]) == 40
    assert blame["lines"][0]["line"] == 1


def test_add_and_commit(repo):
    root = repo.root
    with open(os.path.join(root, "new.py"), "w") as fh:
        fh.write("VALUE = 1\n")
    repo.add(["new.py"])
    result = repo.commit("add new module")
    assert result["ok"] and result["commit"]
    assert len(repo.log()["commits"]) == 2
    assert repo.status()["entries"] == []


def test_commit_needs_a_message(repo):
    with pytest.raises(GitError, match="message"):
        repo.commit("")


def test_branch_create_switch_list_delete(repo):
    repo.branch("create", name="feature")
    names = {b["name"] for b in repo.branch()["branches"]}
    assert {"main", "feature"} <= names
    repo.branch("switch", name="feature")
    assert repo.status()["branch"]["head"] == "feature"
    repo.branch("switch", name="main")
    repo.branch("delete", name="feature")
    assert "feature" not in {b["name"] for b in repo.branch()["branches"]}


def test_merge_conflict_is_reported_then_aborted(repo):
    root = repo.root
    repo.branch("create", name="feature")
    repo.branch("switch", name="feature")
    with open(os.path.join(root, "app.py"), "w") as fh:
        fh.write("def add(a, b):\n    return a + b\n")
    repo.commit("fix add", all=True)
    repo.branch("switch", name="main")
    with open(os.path.join(root, "app.py"), "w") as fh:
        fh.write("def add(a, b):\n    return b + a\n")
    repo.commit("other add", all=True)
    merged = repo.merge("feature")
    assert merged["merged"] is False
    assert [c["path"] for c in merged["conflicts"]] == ["app.py"]
    assert repo.status()["conflicts"]
    aborted = repo.merge(None, abort=True)
    assert aborted["ok"]
    assert repo.status()["conflicts"] == []


def test_worktree_add_list_remove(repo):
    path = os.path.join(repo.root, "wt")
    added = repo.worktree("add", path=path, branch="topic")
    assert added["ok"]
    trees = repo.worktree()["worktrees"]
    assert len(trees) == 2
    assert any(t["path"] == os.path.realpath(path) for t in trees)
    removed = repo.worktree("remove", path=path)
    assert removed["ok"]
    assert len(repo.worktree()["worktrees"]) == 1


def test_worktree_outside_roots_is_refused(tmp_path):
    root = make_repo(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    strict = GitRepo(str(root), policy="auto")
    with pytest.raises(GitError, match="outside the session root"):
        strict.worktree("add", path=str(elsewhere / "wt"), branch="topic")
    allowed = GitRepo(str(root), policy="auto", extra_roots=[str(elsewhere)])
    result = allowed.worktree("add", path=str(elsewhere / "wt"),
                              branch="topic")
    assert result["ok"]


def test_hooks_lists_installed_hooks(repo):
    # core.hooksPath may be set globally; a local value keeps the test
    # hermetic and exercises the configured-path branch.
    run(repo.root, "config", "core.hooksPath", ".githooks")
    os.makedirs(os.path.join(repo.root, ".githooks"))
    hook = os.path.join(repo.root, ".githooks", "pre-commit")
    with open(hook, "w") as fh:
        fh.write("#!/bin/sh\nexit 0\n")
    os.chmod(hook, 0o755)
    result = repo.hooks()
    assert "pre-commit" in result["installed"]
    assert result["configured"] == ".githooks"
    assert result["hooks_path"] == os.path.join(repo.root, ".githooks")


def test_path_outside_the_root_is_refused(repo, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    with pytest.raises(GitError, match="outside the session root"):
        repo.diff(path=str(outside))


def test_there_is_no_push(repo):
    with pytest.raises(GitError, match="unknown git subcommand"):
        repo.dispatch("push")
    with pytest.raises(GitError, match="unknown git subcommand"):
        repo.dispatch("fetch")


def test_deny_policy_is_read_only(tmp_path):
    root = make_repo(tmp_path)
    repo = GitRepo(str(root), policy="deny")
    assert repo.status()["ok"]
    with pytest.raises(GitError, match="read-only"):
        repo.commit("nope")


def test_bisect_start_bad_good_then_reset(repo):
    root = repo.root
    for n in range(2, 5):
        with open(os.path.join(root, "app.py"), "a") as fh:
            fh.write("# change %d\n" % n)
        repo.commit("change %d" % n, all=True)
    first = repo.log(limit=10)["commits"][-1]["commit"]
    head = repo.rev("HEAD")["commit"]
    started = repo.bisect("start", ref="HEAD")
    assert started["ok"]
    bad = repo.bisect("bad", ref="HEAD")
    good = repo.bisect("good", ref=first)
    assert bad["ok"] and good["ok"]
    reset = repo.bisect("reset")
    assert reset["ok"]
    assert repo.rev("HEAD")["commit"] == head


def test_stash_push_list_pop(repo):
    with open(os.path.join(repo.root, "app.py"), "a") as fh:
        fh.write("# work in progress\n")
    pushed = repo.stash("push", message="wip")
    assert pushed["ok"]
    assert os.path.exists(os.path.join(repo.root, "app.py"))
    assert "# work in progress" not in open(
        os.path.join(repo.root, "app.py")).read()
    assert repo.stash("list")["stashes"]
    popped = repo.stash("pop")
    assert popped["ok"]
    assert "# work in progress" in open(
        os.path.join(repo.root, "app.py")).read()


def test_a_subdirectory_root_reports_session_relative_paths(tmp_path):
    root = make_repo(tmp_path)
    package = root / "pkg"
    package.mkdir()
    (package / "mod.py").write_text("VALUE = 1\n")
    run(root, "add", "-A")
    run(root, "commit", "-qm", "add package")
    repo = GitRepo(str(package), policy="auto")
    with open(package / "mod.py", "a") as fh:
        fh.write("VALUE = 2\n")
    status = repo.status()
    assert [e["path"] for e in status["entries"]] == ["mod.py"]
    diff = repo.diff()
    assert "mod.py" in diff["output"]
    assert "pkg/mod.py" not in diff["output"]
    blame = repo.blame("mod.py")
    assert blame["lines"][0]["path"] == "mod.py"
