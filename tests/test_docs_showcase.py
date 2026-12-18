"""Showcase: Python concept questions are answered from the document archive.

The Python material lives in the showcase folder (python-docs). This test
ingests that real folder and checks that the concept question is answered by
the archive with a citation, not by a hardcoded concept bank. The folder and
the rebar checkout are configurable:

  SHOWCASE_PYTHON_DOCS  default /home/eclipse/Documents/showcase/python-docs
  REBAR_HOME            the rebar checkout holding core_py/organ
                        (default: the sibling ../rebar)
  REBAR_ORGAN_RS_BIN    the rebar-organ binary (default: the build output
                        under REBAR_HOME)

The archive test SKIPs when the folder, the checkout or the organ binary is
missing, so the suite stays runnable on a clean machine.
"""
import os
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
if os.path.isdir(os.path.join(REBAR_HOME, "core_py")):
    sys.path.insert(0, os.path.join(REBAR_HOME, "tool_system"))
    sys.path.insert(0, REBAR_HOME)

from tools import docs_layer  # noqa: E402

PY_DOCS = os.environ.get("SHOWCASE_PYTHON_DOCS",
                         "/home/eclipse/Documents/showcase/python-docs")
ORGAN = os.environ.get("REBAR_ORGAN_RS_BIN") or os.path.join(
    REBAR_HOME, "organ-rs", "target", "release", "rebar-organ")


def test_language_name_alone_is_not_a_code_lane():
    # a knowledge question that happens to name a language is the archive's
    assert not docs_layer._docs_non_doc_intent(
        "why are mutable default arguments dangerous in python")
    assert not docs_layer._docs_non_doc_intent(
        "what is a mutable default argument in python")


def test_imperative_code_ask_stays_in_the_code_lane():
    assert docs_layer._docs_non_doc_intent("write a python function")
    assert docs_layer._docs_non_doc_intent("fix my code")
    # no question lead: a bare code-ish phrase keeps its old route
    assert docs_layer._docs_non_doc_intent("python sort list")
    # research is still the research lane
    assert docs_layer._docs_non_doc_intent("research about tide clocks")


@pytest.mark.skipif(not os.path.isdir(PY_DOCS),
                    reason="no Python docs folder at %s" % PY_DOCS)
@pytest.mark.skipif(not os.path.isdir(os.path.join(REBAR_HOME, "core_py")),
                    reason="no rebar checkout at %s" % REBAR_HOME)
@pytest.mark.skipif(not os.path.isfile(ORGAN),
                    reason="no rebar-organ binary at %s" % ORGAN)
def test_concept_question_is_answered_from_the_archive(tmp_path):
    os.environ["REBAR_ORGAN_RS_BIN"] = ORGAN
    os.environ["REBAR_TOTEM"] = "0"
    os.environ["REBAR_DATA_ROOT"] = str(tmp_path)
    import rebar_mcp_server.engine as engine

    ctl = engine.ToolCtl(user="showcase", data=str(tmp_path))
    ing = ctl._docs_ingest(PY_DOCS)
    assert ing.get("status") == "done", ing
    r = ctl.handle("what is a mutable default argument in python")
    assert r.get("tool") == "docs", r
    assert r.get("status") == "done", r
    assert "mutable-default-arguments.md" in str(r.get("source") or ""), r
