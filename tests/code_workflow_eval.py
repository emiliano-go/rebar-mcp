#!/usr/bin/env python3
"""Workflow utility of a code session: completion, regression, time.

The fixed-bug harness (code_fix_eval.py) measures the original patch/test/
rollback loop. This one measures the workflows added around it: file moves
with import updates, token-aware symbol renames, SEARCH/REPLACE, review
suggestions, checkpoints, and a git commit flow. Every scenario runs in a
throwaway repository with its own test suite, so "completed" means the tests
pass after the action and the expected file state holds - not that a call
returned.

The last section runs the same session against a copy of this repository:
real history, real files, a symbol rename across the package, followed by the
repository's own code-session test file. That is the regression measure.

Run: python3 tests/code_workflow_eval.py [--trials N] [--json PATH]
                                       [--real /path/to/repo] [--no-real]
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from rebar_mcp_server.code_session import CodeSession  # noqa: E402


def _write(root, files):
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path) or root, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)


def _run(root):
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"], cwd=root,
        capture_output=True, text=True, timeout=180,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
             "PYTHONPATH": root})
    return done.returncode, done.stdout + done.stderr


def _snapshot(root):
    state = {}
    for base, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in
                   {".git", "__pycache__", ".pytest_cache"}]
        for name in names:
            path = os.path.join(base, name)
            state[os.path.relpath(path, root)] = open(path, "rb").read()
    return state


def _git(root, *argv):
    subprocess.run(["git"] + list(argv), cwd=root, check=True,
                   capture_output=True, text=True)


# --- synthetic scenarios ----------------------------------------------------

BASE_STATS = {
    "pkg/__init__.py": "",
    "pkg/stats.py": ("def mean(values):\n"
                     "    return sum(values) / (len(values) - 1)\n"),
    "tests/test_stats.py": ("from pkg.stats import mean\n\n\n"
                            "def test_mean():\n"
                            "    assert mean([1, 2, 3]) == 2\n"),
}


def _rename_file(session):
    return session.rename_file("pkg/old.py", "pkg/new.py")


def _rename_symbol(session):
    return session.rename_symbol("helper", "assist")


def _search_replace(session):
    return session.stage_patch(search_replace=(
        "pkg/stats.py\n<<<<<<< SEARCH\n"
        "    return sum(values) / (len(values) - 1)\n=======\n"
        "    return sum(values) / len(values)\n>>>>>>> REPLACE\n"))


def _review_suggestion(session):
    return session.apply_review(
        "pkg/stats.py", 2,
        body="off by one\n```suggestion\n"
             "    return sum(values) / len(values)\n```\n")


def _checkpoint_undo(session):
    session.stage_patch(edits=[{"path": "pkg/a.py", "old": "A = 1",
                               "new": "A = 10"}])
    session.checkpoint("kept")
    session.stage_patch(edits=[{"path": "pkg/a.py", "old": "B = 2",
                               "new": "B = 20"}])
    return session.rollback(checkpoint="kept")


def _git_flow(session):
    status = session.git("status")
    session.stage_patch(edits=[{"path": "pkg/stats.py",
                                "old": "(len(values) - 1)",
                                "new": "len(values)"}])
    run = session.run_tests()
    session.git("add", all=True)
    commit = session.git("commit", message="fix mean")
    branch = session.git("branch", branch_action="create", name="fix-mean")
    log = session.git("log", limit=5)
    return {"status": status["dirty"], "tests_ok": run["ok"],
            "commit": commit["commit"], "branch": branch["ok"],
            "commits": len(log["commits"])}


SCENARIOS = [
    {
        "name": "file_rename_updates_imports",
        "files": {
            "pkg/__init__.py": "",
            "pkg/old.py": "VALUE = 1\n",
            "pkg/user.py": ("from pkg.old import VALUE\n\n\n"
                            "def get():\n    return VALUE\n"),
            "tests/test_user.py": ("from pkg.old import VALUE\n\n\n"
                                   "def test_value():\n"
                                   "    assert VALUE == 1\n"),
        },
        "action": _rename_file,
        "expect": lambda root: (
            not os.path.exists(os.path.join(root, "pkg/old.py"))
            and os.path.exists(os.path.join(root, "pkg/new.py"))
            and "from pkg.new import VALUE" in open(
                os.path.join(root, "pkg/user.py")).read()),
        "tests_after": True,
    },
    {
        "name": "symbol_rename_across_modules",
        "files": {
            "pkg/__init__.py": "",
            "pkg/a.py": ("def helper(x):\n    return x + 1\n\n\n"
                         "def use():\n    return helper(1)\n"),
            "pkg/b.py": ("from pkg.a import helper\n\n\n"
                         "def call():\n    return helper(2)\n"),
            "tests/test_b.py": ("from pkg.b import call\n\n\n"
                                "def test_call():\n    assert call() == 3\n"),
        },
        "action": _rename_symbol,
        "expect": lambda root: (
            "def assist(x):" in open(os.path.join(root, "pkg/a.py")).read()
            and "from pkg.a import assist" in open(
                os.path.join(root, "pkg/b.py")).read()),
        "tests_after": True,
    },
    {
        "name": "search_replace_fix",
        "files": dict(BASE_STATS),
        "action": _search_replace,
        "expect": lambda root: "len(values)" in open(
            os.path.join(root, "pkg/stats.py")).read(),
        "tests_after": True,
    },
    {
        "name": "review_suggestion_fix",
        "files": dict(BASE_STATS),
        "action": _review_suggestion,
        "expect": lambda root: "sum(values) / len(values)" in open(
            os.path.join(root, "pkg/stats.py")).read(),
        "tests_after": True,
    },
    {
        "name": "checkpoint_undo",
        "files": {"pkg/a.py": "A = 1\nB = 2\n"},
        "action": _checkpoint_undo,
        "expect": lambda root: open(os.path.join(root, "pkg/a.py")).read()
        == "A = 10\nB = 2\n",
        "tests_after": False,
    },
    {
        "name": "git_commit_flow",
        "files": dict(BASE_STATS),
        "git_init": True,
        "action": _git_flow,
        "expect": lambda root: subprocess.run(
            ["git", "log", "--oneline"], cwd=root, capture_output=True,
            text=True).stdout.count("\n") == 2,
        "tests_after": True,
    },
]


def one_scenario(spec, trials):
    rows = []
    for _ in range(trials):
        root = tempfile.mkdtemp(prefix="wf-%s-" % spec["name"])
        try:
            _write(root, spec["files"])
            if spec.get("git_init"):
                _git(root, "init", "-q", "-b", "main")
                for key, value in (("user.email", "t@example.com"),
                                   ("user.name", "T")):
                    _git(root, "config", key, value)
                _git(root, "add", "-A")
                _git(root, "commit", "-qm", "init")
            base = _snapshot(root)
            session = CodeSession(root, policy="auto")
            started = time.time()
            result = spec["action"](session)
            elapsed = time.time() - started
            expected = bool(spec["expect"](root))
            tests_ok = True
            if spec["tests_after"]:
                code, out = _run(root)
                tests_ok = code == 0
                if not tests_ok:
                    print(out[-1200:])
            session.rollback(all_changes=True)
            if spec.get("git_init"):
                # a commit is history, not a working-tree change
                _git(root, "reset", "-q", "--hard", "HEAD~1")
            restored = _snapshot(root) == base
            rows.append({"completed": expected and tests_ok,
                         "expected_state": expected,
                         "tests_pass": tests_ok,
                         "rollback_exact": restored,
                         "seconds": round(elapsed, 3),
                         "result": (result if isinstance(result, dict)
                                    else str(result))})
        except Exception:
            rows.append({"completed": False, "error": traceback.format_exc(),
                         "seconds": 0.0, "rollback_exact": False})
        finally:
            shutil.rmtree(root, ignore_errors=True)
    return rows


# --- real repository copy --------------------------------------------------

def real_copy(source, trials=1):
    """Git reads, a symbol rename and the repo's own test file on a copy."""
    rows = []
    for _ in range(trials):
        work = tempfile.mkdtemp(prefix="wf-real-")
        dest = os.path.join(work, "repo")
        try:
            started = time.time()
            shutil.copytree(source, dest, symlinks=True,
                            ignore=shutil.ignore_patterns("__pycache__",
                                                         ".pytest_cache"))
            copy_s = time.time() - started
            session = CodeSession(dest, policy="auto")
            started = time.time()
            status = session.git("status")
            log = session.git("log", limit=3)
            blame = session.git("blame", path="rebar_mcp_server/code_session.py",
                                start=1, end=20)
            git_s = time.time() - started
            before = _snapshot(dest)
            started = time.time()
            renamed = session.rename_symbol("_tail", "_tail_text",
                                            scope="rebar_mcp_server/*.py")
            rename_s = time.time() - started
            done = subprocess.run(
                [sys.executable, "-m", "pytest", "tests/test_code_session.py",
                 "-q"], cwd=dest, capture_output=True, text=True, timeout=300,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1",
                     "PYTHONPATH": dest})
            tests_ok = done.returncode == 0
            session.rollback(all_changes=True)
            restored = _snapshot(dest) == before
            rows.append({
                "completed": tests_ok and bool(renamed.get("references")),
                "tests_pass": tests_ok,
                "rollback_exact": restored,
                "files_renamed": len(renamed.get("references") or []),
                "git_files": len(status.get("entries") or []),
                "commits_seen": len(log.get("commits") or []),
                "blame_lines": len(blame.get("lines") or []),
                "copy_s": round(copy_s, 3),
                "git_s": round(git_s, 3),
                "rename_s": round(rename_s, 3),
                "pytest_tail": done.stdout.strip().splitlines()[-1]
                if done.stdout.strip() else done.stderr[-200:],
            })
        except Exception:
            rows.append({"completed": False,
                         "error": traceback.format_exc()})
        finally:
            shutil.rmtree(work, ignore_errors=True)
    return rows


def _median(values):
    values = sorted(values)
    if not values:
        return 0.0
    mid = len(values) // 2
    return (values[mid] if len(values) % 2
            else (values[mid - 1] + values[mid]) / 2)


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--json", default=os.path.join(
        tempfile.gettempdir(), "code_workflow_eval.json"))
    parser.add_argument("--real", default=ROOT,
                        help="repository to copy for the real-repo measure")
    parser.add_argument("--no-real", action="store_true")
    args = parser.parse_args(argv)
    report = {"trials": args.trials, "scenarios": {}, "real": []}
    all_rows = []
    for spec in SCENARIOS:
        rows = one_scenario(spec, args.trials)
        report["scenarios"][spec["name"]] = rows
        all_rows.extend(rows)
        print("%-32s completed %d/%d  rollback %d/%d  %.3fs"
              % (spec["name"],
                 sum(r.get("completed", False) for r in rows), len(rows),
                 sum(r.get("rollback_exact", False) for r in rows), len(rows),
                 _median([r.get("seconds", 0.0) for r in rows])))
    summary = {
        "scenarios": len(SCENARIOS),
        "completion_rate": (sum(r.get("completed", False) for r in all_rows)
                            / len(all_rows) if all_rows else 0.0),
        "rollback_exact_rate": (
            sum(r.get("rollback_exact", False) for r in all_rows)
            / len(all_rows) if all_rows else 0.0),
        "median_seconds": _median([r.get("seconds", 0.0) for r in all_rows]),
    }
    if not args.no_real and os.path.isdir(args.real):
        rows = real_copy(args.real, trials=1)
        report["real"] = rows
        row = rows[0]
        summary["real_repo"] = {
            "completed": row.get("completed"),
            "tests_pass": row.get("tests_pass"),
            "rollback_exact": row.get("rollback_exact"),
            "files_renamed": row.get("files_renamed"),
            "git_s": row.get("git_s"),
            "rename_s": row.get("rename_s"),
            "copy_s": row.get("copy_s"),
        }
        print("%-32s completed %s  rollback %s  git %.3fs  rename %.3fs  %s"
              % ("real repo copy", row.get("completed"),
                 row.get("rollback_exact"), row.get("git_s") or 0.0,
                 row.get("rename_s") or 0.0, row.get("pytest_tail", "")))
    report["summary"] = summary
    with open(args.json, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print("\n".join("%-30s %s" % (k, v) for k, v in summary.items()
                    if not isinstance(v, dict)))
    print("report:", args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
