"""Sequential document ingests accumulate: no folder is lost by reading another.

The organ archive is persistent, so a second ``_docs_ingest`` into the same
workspace must extend the loaded view, not replace it. The reported bug was
order-dependent: ingest the evidence folder first and the answer was found;
ingest it first and then an unrelated folder, and the evidence was gone even
though every call returned ``done`` with the right file count.

The test is deliberately about SEARCH, not about one answer string: after
both folders are read, a query for either folder's subject must retrieve
that folder's text. It runs both ingest orders and a re-ingest case, with
the archive in its own tmp root per case.

  REBAR_HOME            the rebar checkout holding core_py/organ
                        (default: the sibling ../rebar)
  REBAR_ORGAN_RS_BIN    the rebar-organ binary (default: the build output
                        under REBAR_HOME)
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

ORGAN = os.environ.get("REBAR_ORGAN_RS_BIN") or os.path.join(
    REBAR_HOME, "organ-rs", "target", "release", "rebar-organ")

ALPHA = "The quokka project codename is Blue Harbor and it ships in April."
BETA = "The capybara project codename is Sand Dune and it ships in June."


def _needs_archive():
    return pytest.mark.skipif(
        not os.path.isdir(os.path.join(REBAR_HOME, "core_py"))
        or not os.path.isfile(ORGAN),
        reason="needs a rebar checkout at %s with a built organ at %s"
               % (REBAR_HOME, ORGAN))


def _folder(root, name, text):
    d = os.path.join(str(root), name)
    os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, name + ".md"), "w", encoding="utf-8") as fh:
        fh.write(text)
    return d


def _ctl(root):
    os.environ["REBAR_ORGAN_RS_BIN"] = ORGAN
    os.environ["REBAR_TOTEM"] = "0"
    os.environ["REBAR_DATA_ROOT"] = str(root)
    os.environ.pop("REBAR_ORGAN_RS_ARCHIVE", None)
    import rebar_mcp_server.engine as engine
    return engine.ToolCtl(user="seq", data=str(root))


def _search(ctx, query, k=5):
    from organ.consumer.consumer_text import ranked_spans
    return [tx for tx, _fname in ranked_spans(query, None, ctx, k=k)]


@_needs_archive()
@pytest.mark.parametrize("order", [(0, 1), (1, 0)], ids=["alpha-first", "beta-first"])
def test_sequential_ingests_keep_every_document(tmp_path, order):
    folders = [_folder(tmp_path, "alpha", ALPHA),
               _folder(tmp_path, "beta", BETA)]
    ctl = _ctl(tmp_path)
    try:
        for i in order:
            r = ctl._docs_ingest(folders[i])
            assert r.get("status") == "done", r
            assert r.get("files") == 1, r
        ctx = ctl.docs["ctx"]
        assert set(ctx.get("rust_doc_ids") or []) == {"alpha", "beta"}, ctx.get("rust_doc_ids")
        assert any("Blue Harbor" in tx for tx in
                   _search(ctx, "quokka project codename")), "alpha unsearchable"
        assert any("Sand Dune" in tx for tx in
                   _search(ctx, "capybara project codename")), "beta unsearchable"
    finally:
        ctl.close()


@_needs_archive()
def test_reingesting_one_folder_keeps_the_other(tmp_path):
    alpha = _folder(tmp_path, "alpha", ALPHA)
    beta = _folder(tmp_path, "beta", BETA)
    ctl = _ctl(tmp_path)
    try:
        assert ctl._docs_ingest(alpha).get("status") == "done"
        assert ctl._docs_ingest(beta).get("status") == "done"
        # reading alpha again is a new version of alpha, not a new workspace
        assert ctl._docs_ingest(alpha).get("status") == "done"
        ctx = ctl.docs["ctx"]
        assert set(ctx.get("rust_doc_ids") or []) == {"alpha", "beta"}
        assert any("Sand Dune" in tx for tx in
                   _search(ctx, "capybara project codename")), "beta lost on re-ingest"
    finally:
        ctl.close()
