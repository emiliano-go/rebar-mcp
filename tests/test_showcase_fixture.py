"""The showcase fixture is the documented baseline, and seeding is safe.

These pin the data the showcase script quotes (10 USD expenses totalling
412, 12 distinctly titled meetings, one contact) and the two properties that
make the seed usable on a real machine: a second seed refuses to overwrite a
workspace, and a replace backs the old one up before it deletes anything.

Run: python3 -m pytest tests/test_showcase_fixture.py -q
"""
import json
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tools import showcase_fixture as sf  # noqa: E402


def test_the_baseline_is_the_figures_the_script_quotes():
    assert sf.EXPENSE_COUNT == 10
    assert sf.EXPENSE_TOTAL == 412
    assert sf.EXPENSE_AVERAGE == 41.20
    assert sf.COFFEE_TOTAL == 84
    assert sf.LUNCH_TOTAL == 55
    assert {r.get("currency") for r in sf.FIXTURE["expenses"]} == {"USD"}


def test_every_baseline_list_has_the_documented_shape():
    shopping = sf.FIXTURE["shopping"]
    assert len(shopping) == 10
    assert all(r.get("item") and r.get("qty") and r.get("unit")
               for r in shopping)
    meetings = sf.FIXTURE["meetings"]
    assert len(meetings) == 12
    titles = [r.get("title") for r in meetings]
    assert all(titles) and len(set(titles)) == 12
    assert [r.get("title") for r in sf.FIXTURE["contacts"]] == ["ana"]
    assert sf.FIXTURE["contacts"][0]["city"] == "Montevideo"
    assert sf.FIXTURE["invoices"] == [{"id": "v1", "title": "acme",
                                      "amount": 400, "currency": "USD",
                                      "due": "2026-12-31"}]
    assert sf.FIXTURE["subscriptions"][0]["renewal"] == "2027-01-05"
    assert sf.FIXTURE["facts"] == [{"id": "f1", "title": "motto",
                                   "value": "ship it"}]
    assert [r.get("assignee") for r in sf.FIXTURE["issues"]] == [
        "Ana", "Pablo", "Nina"]


def test_seed_then_check_is_clean(tmp_path):
    summary = sf.seed(str(tmp_path))
    assert summary["expenses"] == {"count": 10, "total": 412,
                                   "average": 41.20}
    assert sf.check(str(tmp_path)) == []


def test_seed_is_deterministic(tmp_path):
    sf.seed(str(tmp_path))
    first = sf.stored(str(tmp_path))
    sf.seed(str(tmp_path), replace=True)
    assert sf.stored(str(tmp_path)) == first


def test_a_second_seed_refuses_to_overwrite(tmp_path):
    sf.seed(str(tmp_path))
    with pytest.raises(SystemExit) as exc:
        sf.seed(str(tmp_path))
    assert "refusing to overwrite" in str(exc.value)
    assert sf.check(str(tmp_path)) == []


def test_replace_backs_up_before_deleting(tmp_path, capsys):
    data = tmp_path / "data"
    backups = tmp_path / "backups"
    sf.seed(str(data))
    assert sf.main(["--data-root", str(data), "--replace", "--yes",
                    "--backup-dir", str(backups)]) == 0
    archives = os.listdir(str(backups))
    assert len(archives) == 1
    assert os.path.getsize(os.path.join(str(backups), archives[0])) > 0
    assert sf.check(str(data)) == []
    capsys.readouterr()


def test_replace_without_yes_changes_nothing(tmp_path):
    data = tmp_path / "data"
    sf.seed(str(data))
    before = sf.stored(str(data))
    assert sf.main(["--data-root", str(data), "--replace"]) == 2
    assert sf.stored(str(data)) == before


def test_check_names_drift(tmp_path):
    sf.seed(str(tmp_path))
    store = sf._sqlite_store()
    ud = sf.user_dir(str(tmp_path))
    store.save_records(ud, "expenses",
                       [{"id": "x1", "item": "coffee", "amount": 1,
                         "currency": "USD"}])
    problems = sf.check(str(tmp_path))
    assert any("expenses" in line for line in problems), problems


def test_json_output_is_machine_readable(tmp_path, capsys):
    rc = sf.main(["--data-root", str(tmp_path), "--json"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["expenses"]["total"] == 412
    rc = sf.main(["--data-root", str(tmp_path), "--check", "--json"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True
