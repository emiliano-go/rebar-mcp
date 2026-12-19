"""Documentary memory survives the module split.

8e92275 moved ToolCtl's CRUD and memory methods into mixins. ``_doc_tags``
moved nowhere: ``CrudMemoryMixin._documentary_memory`` kept calling it, so
every document ingest printed ``rebar documentary mirror failed: 'ToolCtl'
object has no attribute '_doc_tags'`` and wrote no documentary memory. The
class attribute is also read directly by rebar's documentary suite.

These gates pin the tag contract and the ingest-to-mirror path. The mirror is
driven with a fake Totem client, so the suite proves what rebar writes without
needing a Totem server; the full ingest gate needs the organ binary and is
skipped when it is absent (like tests/test_docs_sequential_ingest.py).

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

# the Gallier volume's filename: 208 characters, longer than the store's
# 100-character tag limit on its own
LONG_NAME = ("Linear Algebra and Optimization with Applications to Machine "
             "Learning Volume I Linear Algebra for Computer Vision Robotics "
             "and Machine Learning (Jean H. Gallier, Jocelyn Quaintance).md")


def _needs_archive():
    return pytest.mark.skipif(
        not os.path.isdir(os.path.join(REBAR_HOME, "core_py"))
        or not os.path.isfile(ORGAN),
        reason="needs a rebar checkout at %s with a built organ at %s"
               % (REBAR_HOME, ORGAN))


class FakeTotem:
    """The slice of the Totem client documentary memory actually uses."""

    def __init__(self):
        self.created = []
        self.written = set()
        self.searches = []

    def memory_search(self, query, tags=None, limit=1,
                      require_all_tags=False):
        tags = list(tags or [])
        self.searches.append(tags)
        return [{"id": "hit"}] if any(t in self.written for t in tags) else []

    def memory_create(self, kind, title, statement, tags, metadata=None,
                      asserted_by=None, valid_from=None):
        tags = list(tags or [])
        for tag in tags:
            assert len(tag) <= 100, tag
        rec = {"kind": kind, "title": title, "statement": statement,
               "tags": tags, "metadata": dict(metadata or {}),
               "asserted_by": asserted_by, "valid_from": valid_from}
        self.created.append(rec)
        self.written.update(tags)
        return {"id": str(len(self.created))}


@pytest.fixture
def fake():
    return FakeTotem()


@pytest.fixture
def ctl(tmp_path, monkeypatch, fake):
    monkeypatch.setenv("REBAR_TOTEM", "1")
    monkeypatch.delenv("REBAR_TOTEM_PROJECT", raising=False)
    monkeypatch.setenv("REBAR_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.setenv("REBAR_ORGAN_RS_BIN", ORGAN)
    monkeypatch.setenv("REBAR_IMPRINT", "0")
    monkeypatch.setenv("REBAR_TOTEM_EPISODIC", "0")
    monkeypatch.delenv("REBAR_ORGAN_RS_ARCHIVE", raising=False)
    from rebar_mcp_server.engine import ToolCtl
    monkeypatch.setattr(ToolCtl, "_totem", lambda self: fake)
    c = ToolCtl(user="probe", data=str(tmp_path / "data"))
    try:
        yield c
    finally:
        c.close()


def _file(root, name, text):
    path = os.path.join(str(root), name)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path


def test_doc_tags_direct():
    """The class attribute the rebar suite calls is back on ToolCtl."""
    from rebar_mcp_server.engine import ToolCtl
    plain, version = ToolCtl._doc_tags("notes.md", "abcdef123456")
    assert plain == "doc:notes.md"
    assert version == "doc:notes.md:abcdef123456"


def test_doc_tags_long_name_fits_the_store():
    from rebar_mcp_server.engine import ToolCtl
    plain, version = ToolCtl._doc_tags(LONG_NAME, "abcdef123456")
    assert version.startswith(plain + ":")
    assert len(plain) <= 100 and len(version) <= 100, version
    twin_plain, twin = ToolCtl._doc_tags(
        LONG_NAME.replace("Quaintance", "Quaintance2"), "abcdef123456")
    assert twin != version, "two long names sharing a prefix collided"
    assert twin_plain != plain
    assert ToolCtl._doc_tags(LONG_NAME, "abcdef123456") == (plain, version)


def test_documentary_memory_writes_sections(ctl, fake, tmp_path):
    """Ingest's mirror stage writes one memory per section, then dedupes."""
    doc = (b"# Harbour notes\n\nThe harbour wall was rebuilt in 1998.\n\n"
           b"## Tides\n\nThe tidal range at the wall is eleven feet.\n")
    second = doc.index(b"## Tides")
    sections = [
        {"file": "notes.md", "section": "Harbour notes",
         "start": 0, "end": second},
        {"file": "notes.md", "section": "Tides",
         "start": second, "end": len(doc)},
    ]
    kept = [_file(tmp_path, "notes.md", doc.decode("utf-8"))]
    got = ctl._documentary_memory(doc, sections, kept)
    assert got == {"written": 2, "files_skipped": 0, "failed": 0,
                   "deferred": 0}, got
    assert len(fake.created) == 2, fake.created
    for rec, section in zip(fake.created, sections):
        assert "memory:documentary" in rec["tags"], rec["tags"]
        assert rec["metadata"]["file"] == "notes.md"
        assert rec["metadata"]["section"] == section["section"]
        assert rec["metadata"]["anchor"] == [section["start"], section["end"]]
        assert section["section"] in rec["title"]
        assert rec["asserted_by"] == "runtime"
    again = ctl._documentary_memory(doc, sections, kept)
    assert again["written"] == 0 and again["files_skipped"] == 1, again
    assert len(fake.created) == 2, "unchanged file was written twice"


def test_documentary_memory_long_name_is_remembered(ctl, fake, tmp_path):
    """The regression: a book whose name exceeds the tag limit is mirrored."""
    doc = b"# Eigenvalues\n\nSymmetric matrices have real eigenvalues.\n"
    sections = [{"file": LONG_NAME, "section": "Eigenvalues",
                 "start": 0, "end": len(doc)}]
    kept = [_file(tmp_path, LONG_NAME, doc.decode("utf-8"))]
    got = ctl._documentary_memory(doc, sections, kept)
    assert got["written"] == 1 and got["failed"] == 0, got
    assert len(fake.created) == 1
    rec = fake.created[0]
    assert rec["metadata"]["file"] == LONG_NAME
    assert all(len(t) <= 100 for t in rec["tags"]), rec["tags"]


@_needs_archive()
def test_ingest_writes_documentary_mirror(ctl, fake, tmp_path):
    """A real ingest reaches the mirror and reports its writes."""
    folder = os.path.join(str(tmp_path), "papers")
    os.makedirs(folder)
    _file(folder, "notes.md",
          "# Harbour notes\n\nThe harbour wall was rebuilt in 1998.\n\n"
          "## Tides\n\nThe tidal range at the wall is eleven feet.\n")
    r = ctl._docs_ingest(folder)
    assert r.get("status") == "done", r
    mem = r.get("memory") or {}
    assert mem.get("written", 0) >= 2, mem
    assert mem.get("failed", 0) == 0, mem
    docs = [c for c in fake.created if "memory:documentary" in c["tags"]]
    assert len(docs) >= 2, fake.created
    assert {c["metadata"]["file"] for c in docs} == {"notes.md"}
    again = ctl._docs_ingest(folder)
    assert (again.get("memory") or {}).get("written", -1) == 0, again
