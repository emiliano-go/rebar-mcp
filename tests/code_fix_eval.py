#!/usr/bin/env python3
"""Fix rate, time and regression handling on synthetic bug repositories.

Six repositories are generated in a scratch directory, each with a real bug
and a test suite that fails because of it. For every repository the harness
measures the same fix twice:

* **raw**: write the oracle patch with plain file writes, run pytest as a
  subprocess, and handle a regression by hand (there is nothing to undo with);
* **session**: the CodeSession tool layer - atomic patch, parsed test
  result, rollback.

It then applies a *bad* patch that makes the failing test pass but breaks a
test that was passing, and records whether the regression is caught and
whether the pre-image comes back byte for byte. Finally it checks that a
multi-edit patch with one invalid edit changes nothing.

Run: python3 tests/code_fix_eval.py [--trials N] [--json PATH]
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

from rebar_mcp_server.code_session import CodeError, CodeSession  # noqa: E402


def _write(root, files):
    for rel, text in files.items():
        path = os.path.join(root, rel)
        os.makedirs(os.path.dirname(path) or root, exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)


def _run(root):
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q"], cwd=root,
        capture_output=True, text=True, timeout=120,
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


# --- fixtures --------------------------------------------------------------
# Each one is a repository, the bug its tests expose, the oracle patch, and a
# bad patch that fixes the visible failure while breaking something else.
FIXTURES = [
    {
        "name": "off_by_one",
        "files": {
            "pkg/__init__.py": "",
            "pkg/stats.py": (
                "def mean(values):\n"
                "    return sum(values) / (len(values) - 1)\n"
                "\n"
                "def median(values):\n"
                "    ordered = sorted(values)\n"
                "    return ordered[len(ordered) // 2]\n"),
            "tests/test_stats.py": (
                "import pytest\n"
                "from pkg.stats import mean, median\n"
                "\n"
                "def test_mean():\n"
                "    assert mean([1, 2, 3]) == 2\n"
                "\n"
                "def test_median_odd():\n"
                "    assert median([3, 1, 2]) == 2\n"),
        },
        "bug_file": "pkg/stats.py",
        "fix": [{"path": "pkg/stats.py",
                 "old": "sum(values) / (len(values) - 1)",
                 "new": "sum(values) / len(values)"}],
        "bad": [{"path": "pkg/stats.py",
                 "old": "sum(values) / (len(values) - 1)",
                 "new": "sum(values) / len(values)"},
                {"path": "pkg/stats.py",
                 "old": "ordered[len(ordered) // 2]",
                 "new": "ordered[0]"}],
    },
    {
        "name": "import_cycle",
        "files": {
            "pkg/__init__.py": "",
            "pkg/a.py": ("from .b import CONST\n\n\n"
                         "def alpha():\n"
                         "    return CONST + 1\n"),
            "pkg/b.py": ("from .a import alpha\n\n"
                         "CONST = 10\n\n\n"
                         "def helper():\n"
                         "    return alpha()\n"),
            "tests/test_a.py": (
                "from pkg.a import alpha\n"
                "from pkg.b import CONST\n"
                "\n"
                "def test_alpha():\n"
                "    assert alpha() == 11\n"
                "\n"
                "def test_const():\n"
                "    assert CONST == 10\n"),
        },
        "bug_file": "pkg/b.py",
        "fix": [{"path": "pkg/b.py",
                 "old": "from .a import alpha\n\nCONST = 10\n\n\n"
                        "def helper():\n    return alpha()\n",
                 "new": "CONST = 10\n\n\n"
                        "def helper():\n    from .a import alpha\n"
                        "    return alpha()\n"}],
        "bad": [{"path": "pkg/b.py",
                 "old": "from .a import alpha\n\nCONST = 10\n\n\n"
                        "def helper():\n    return alpha()\n",
                 "new": "CONST = 9\n\n\n"
                        "def helper():\n    from .a import alpha\n"
                        "    return alpha()\n"}],
    },
    {
        "name": "shared_util",
        "files": {
            "pkg/__init__.py": "",
            "pkg/text.py": (
                "def normalize(s):\n"
                "    return s.strip().lower().replace(' ', '_')\n"
                "\n"
                "def truncate(s, n):\n"
                "    return s[:n]\n"),
            "pkg/blog.py": (
                "from .text import normalize\n\n\n"
                "def slug(title):\n"
                "    return normalize(title).replace(' ', '-')\n"),
            "pkg/api.py": (
                "from .text import normalize\n\n\n"
                "def user_key(name):\n"
                "    return normalize(name).replace(' ', '.')\n"),
            "tests/test_blog.py": (
                "from pkg.blog import slug\n\n"
                "def test_slug():\n"
                "    assert slug('My Post') == 'my-post'\n"),
            "tests/test_api.py": (
                "from pkg.api import user_key\n\n"
                "def test_user_key():\n"
                "    assert user_key('Ana Maria') == 'ana.maria'\n"),
            "tests/test_text.py": (
                "from pkg.text import truncate\n\n"
                "def test_truncate():\n"
                "    assert truncate('abcdef', 3) == 'abc'\n"),
        },
        "bug_file": "pkg/text.py",
        "fix": [{"path": "pkg/text.py",
                 "old": "return s.strip().lower().replace(' ', '_')",
                 "new": "return s.strip().lower()"}],
        "bad": [{"path": "pkg/text.py",
                 "old": "return s.strip().lower().replace(' ', '_')",
                 "new": "return s.strip().lower()"},
                {"path": "pkg/text.py",
                 "old": "return s[:n]",
                 "new": "return s[:n - 1]"}],
    },
    {
        "name": "swallowed_exception",
        "files": {
            "pkg/__init__.py": "",
            "pkg/csvish.py": (
                "def parse_row(line):\n"
                "    try:\n"
                "        name, age = line.split(',')\n"
                "        return {'name': name, 'age': int(age)}\n"
                "    except Exception:\n"
                "        return {}\n"),
            "tests/test_csvish.py": (
                "import pytest\n"
                "from pkg.csvish import parse_row\n"
                "\n"
                "def test_good_row():\n"
                "    assert parse_row('ana,30') == {'name': 'ana', 'age': 30}\n"
                "\n"
                "def test_bad_row_raises():\n"
                "    with pytest.raises(ValueError):\n"
                "        parse_row('ana')\n"),
        },
        "bug_file": "pkg/csvish.py",
        "fix": [{"path": "pkg/csvish.py",
                 "old": "    except Exception:\n        return {}\n",
                 "new": "    except ValueError as exc:\n"
                        "        raise ValueError('bad row: %s' % line) "
                        "from exc\n"}],
        "bad": [{"path": "pkg/csvish.py",
                 "old": "    except Exception:\n        return {}\n",
                 "new": "    except ValueError as exc:\n"
                        "        raise ValueError('bad row: %s' % line) "
                        "from exc\n"},
                {"path": "pkg/csvish.py",
                 "old": "'age': int(age)",
                 "new": "'age': age"}],
    },
    {
        "name": "dependency_api",
        "files": {
            "pkg/__init__.py": "",
            "vendor/__init__.py": "",
            "vendor/tinyconf.py": (
                "def loads(text, default=None):\n"
                "    data = {}\n"
                "    for line in text.splitlines():\n"
                "        if not line.strip():\n"
                "            continue\n"
                "        key, _, value = line.partition('=')\n"
                "        data[key.strip()] = value.strip()\n"
                "    return data or default\n"),
            "pkg/config.py": (
                "from vendor import tinyconf\n\n\n"
                "def parse(text):\n"
                "    return tinyconf.load(text)\n"
                "\n"
                "def parse_or_empty(text):\n"
                "    return tinyconf.loads(text, {})\n"),
            "tests/test_config.py": (
                "from pkg.config import parse, parse_or_empty\n"
                "\n"
                "def test_parse():\n"
                "    assert parse('a=1') == {'a': '1'}\n"
                "\n"
                "def test_default():\n"
                "    assert parse_or_empty('') == {}\n"),
        },
        "bug_file": "pkg/config.py",
        "fix": [{"path": "pkg/config.py",
                 "old": "return tinyconf.load(text)",
                 "new": "return tinyconf.loads(text)"}],
        "bad": [{"path": "pkg/config.py",
                 "old": "return tinyconf.load(text)",
                 "new": "return tinyconf.loads(text)"},
                {"path": "pkg/config.py",
                 "old": "tinyconf.loads(text, {})",
                 "new": "tinyconf.loads(text, None)"}],
    },
    {
        "name": "mutable_default",
        "files": {
            "pkg/__init__.py": "",
            "pkg/basket.py": (
                "def add(item, basket=[]):\n"
                "    basket.append(item)\n"
                "    return basket\n"
                "\n"
                "def total(basket):\n"
                "    return sum(basket)\n"),
            "tests/test_basket.py": (
                "from pkg.basket import add, total\n"
                "\n"
                "def test_add_one():\n"
                "    assert add(1) == [1]\n"
                "\n"
                "def test_add_two():\n"
                "    assert add(2) == [2]\n"
                "\n"
                "def test_total():\n"
                "    assert total([1, 2]) == 3\n"),
        },
        "bug_file": "pkg/basket.py",
        "fix": [{"path": "pkg/basket.py",
                 "old": "def add(item, basket=[]):\n    basket.append(item)",
                 "new": "def add(item, basket=None):\n"
                        "    basket = [] if basket is None else basket\n"
                        "    basket.append(item)"}],
        "bad": [{"path": "pkg/basket.py",
                 "old": "def add(item, basket=[]):\n    basket.append(item)",
                 "new": "def add(item, basket=None):\n"
                        "    basket = [] if basket is None else basket\n"
                        "    basket.append(item)"},
                {"path": "pkg/basket.py",
                 "old": "return sum(basket)",
                 "new": "return sum(basket) + 1"}],
    },
]


def _raw_apply(root, edits):
    for edit in edits:
        path = os.path.join(root, edit["path"])
        text = open(path, encoding="utf-8").read()
        if text.count(edit["old"]) != 1:
            raise RuntimeError("fixture edit is not unique: %r" % edit["old"])
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text.replace(edit["old"], edit["new"], 1))


def one_fixture(spec, trials):
    rows = []
    for _ in range(trials):
        root = tempfile.mkdtemp(prefix="fix-%s-" % spec["name"])
        try:
            _write(root, spec["files"])
            base = _snapshot(root)
            code, out = _run(root)
            assert code != 0, "fixture %s does not fail" % spec["name"]

            # raw: write the oracle patch, run the suite, no rollback.
            started = time.time()
            _raw_apply(root, spec["fix"])
            code, out = _run(root)
            raw_fixed = code == 0
            raw_time = time.time() - started
            for rel, data in base.items():
                open(os.path.join(root, rel), "wb").write(data)

            # raw with a bad patch: the tests catch it, nothing undoes it.
            _raw_apply(root, spec["bad"])
            code_bad, _ = _run(root)
            raw_regression_caught = code_bad != 0
            for rel, data in base.items():
                open(os.path.join(root, rel), "wb").write(data)

            # session: atomic patch, parsed run, exact rollback.
            session = CodeSession(root, policy="auto")
            # The failing run is the diagnosis step: its parsed failures and
            # location are what the model reads before writing a patch.
            diagnosis = session.run_tests()
            started = time.time()
            session.stage_patch(edits=spec["fix"])
            run = session.run_tests()
            session_time = time.time() - started
            location = (diagnosis.get("location") or {}).get("file") or ""
            localized = location == spec["bug_file"]
            project_location = bool(location) and not os.path.isabs(location)
            # Back to the buggy state before the bad patch: it is written
            # against the same pre-image as the oracle.
            session.rollback()
            restored_after_fix = _snapshot(root) == base
            session.stage_patch(edits=spec["bad"])
            bad_run = session.run_tests()
            regression_caught = not bad_run["ok"]
            session.rollback()
            restored = restored_after_fix and _snapshot(root) == base
            after = session.run_tests()

            # atomicity: one good edit plus one that cannot match.
            atomic = None
            try:
                session.stage_patch(edits=spec["fix"] + [
                    {"path": spec["bug_file"], "old": "no such text",
                     "new": "x"}])
                atomic = False
            except CodeError:
                atomic = _snapshot(root) == base
            rows.append({
                "raw_fixed": raw_fixed, "raw_time": raw_time,
                "raw_regression_caught": raw_regression_caught,
                "session_fixed": run["ok"], "session_time": session_time,
                "session_regression_caught": regression_caught,
                "rollback_restored": restored,
                "localized": localized,
                "project_location": project_location,
                "location": location,
                "atomic_on_bad_edit": atomic,
                "baseline_still_failing": not after["ok"],
                "failures": len(run["failures"]),
                "bad_failures": len(bad_run["failures"]),
                "diagnosis_failures": len(diagnosis["failures"]),
                "diagnosis_error": diagnosis.get("error") or "",
            })
        finally:
            shutil.rmtree(root, ignore_errors=True)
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
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--json", default=os.path.join(
        tempfile.gettempdir(), "code_fix_eval.json"))
    args = parser.parse_args(argv)
    report = {"trials": args.trials, "fixtures": {}}
    rows = []
    for spec in FIXTURES:
        try:
            fixtures = one_fixture(spec, args.trials)
        except Exception:
            report["fixtures"][spec["name"]] = {"error": traceback.format_exc()}
            print("%-20s ERROR\n%s" % (spec["name"], traceback.format_exc()))
            continue
        report["fixtures"][spec["name"]] = fixtures
        rows.extend(fixtures)
        print("%-20s fixed raw/session %d/%d  regression caught %d/%d  "
              "rollback %d/%d  localized %d/%d  raw %.2fs  session %.2fs"
              % (spec["name"],
                 sum(r["raw_fixed"] for r in fixtures), len(fixtures),
                 sum(r["raw_regression_caught"] for r in fixtures),
                 len(fixtures),
                 sum(r["rollback_restored"] for r in fixtures), len(fixtures),
                 sum(r["localized"] for r in fixtures), len(fixtures),
                 _median([r["raw_time"] for r in fixtures]),
                 _median([r["session_time"] for r in fixtures])))
    summary = {
        "repositories": len(report["fixtures"]),
        "raw_fix_rate": (sum(r["raw_fixed"] for r in rows) / len(rows)
                         if rows else 0),
        "session_fix_rate": (sum(r["session_fixed"] for r in rows) / len(rows)
                             if rows else 0),
        "raw_regression_detection": (
            sum(r["raw_regression_caught"] for r in rows) / len(rows)
            if rows else 0),
        "session_regression_detection": (
            sum(r["session_regression_caught"] for r in rows) / len(rows)
            if rows else 0),
        "rollback_restore_rate": (sum(r["rollback_restored"] for r in rows)
                                  / len(rows) if rows else 0),
        "atomic_patch_rate": (sum(bool(r["atomic_on_bad_edit"]) for r in rows)
                              / len(rows) if rows else 0),
        "localization_to_project": (
            sum(r["project_location"] for r in rows) / len(rows)
            if rows else 0),
        "localization_to_bug_source": (
            sum(r["localized"] for r in rows) / len(rows) if rows else 0),
        "median_raw_seconds": _median([r["raw_time"] for r in rows]),
        "median_session_seconds": _median([r["session_time"] for r in rows]),
    }
    report["summary"] = summary
    with open(args.json, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print("\n".join("%-34s %s" % (k, v) for k, v in summary.items()))
    print("report:", args.json)
    return 0


if __name__ == "__main__":
    sys.exit(main())
