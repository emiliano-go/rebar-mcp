"""Gates for the Python side of the Rust-organ boundary.

Evidence classes:
  1. slices      - VirtualDoc slicing returns byte-identical results for
                   random (including negative and stepped) ranges and
                   integer indices, and keeps the bytes-like conveniences.
  2. scaling     - a slice bisects once and touches only the chunks it
                   spans: the chunk-access counter stays flat from 500 to
                   2000 chunks (the old loop walked every chunk per slice),
                   and the returned bytes match the reference at both sizes.
  3. caches      - the chunk LRU obeys its entry/byte budgets, evicted
                   chunks are refetched identically, and full-document
                   memoization is bounded by bytes.
  4. rust organ  - fetch/search/join results are cached, search returns a
                   defensive copy, ingest invalidates the query caches but
                   not the versioned fetch cache, and close() releases them.
  5. processes   - close() terminates a real child and is idempotent, and
                   every docs-layer path that drops the archive (forget,
                   re-ingest, archive reset, close) closes the organ.
Run with the project python; exit 0 iff every gate passes.
"""
import base64
import os
import random
import shutil
import subprocess
import sys
import tempfile
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system"),
          os.path.join(REBAR_HOME, "organ", "consumer")):
    sys.path.insert(0, p)
os.environ.setdefault("REBAR_TOTEM", "0")

import rust_organ as ro  # noqa: E402
from rust_organ import RustOrgan, VirtualDoc  # noqa: E402
from tools.docs_layer import DocsMixin  # noqa: E402

FAILS = 0


def check(name, ok, detail=""):
    global FAILS
    if not ok:
        FAILS += 1
    print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  " + repr(detail)))


class FakeOrgan:
    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    def fetch_bytes(self, doc_id, version, start, end):
        self.calls.append((doc_id, version, start, end))
        body = self.payloads[doc_id]
        if start < 0 or end > len(body) or start > end:
            raise AssertionError("bad fetch range %r" % ((doc_id, start, end),))
        return body[start:end]


class CountingChunks(list):
    """Counts element access so the slice loop's work is observable."""

    def __init__(self, items):
        super().__init__(items)
        self.accesses = 0

    def __getitem__(self, i):
        self.accesses += 1
        return super().__getitem__(i)


def make_chunks(n, chunk_size=11, seed=0):
    rnd = random.Random(seed)
    chunks, payloads, off = [], {}, 0
    for i in range(n):
        header = ("### file-%d.txt (text)\n" % i).encode()
        body = bytes(rnd.randrange(32, 127) for _ in range(chunk_size + i % 5))
        doc_id = "doc%d" % i
        payloads[doc_id] = body
        size = len(header) + len(body)
        chunks.append((off, off + size, header, doc_id, 1, 0, len(body)))
        off += size
    reference = b"".join(c[2] + payloads[c[3]] for c in chunks)
    return chunks, payloads, reference


# ---------------------------------------------------------------- 1. slices

def test_slices_identical():
    chunks, payloads, reference = make_chunks(240, seed=3)
    vd = VirtualDoc(FakeOrgan(payloads), chunks, cache_entries=3,
                    cache_bytes=4096, doc_cache_bytes=1 << 20)
    n, rnd, bad = len(reference), random.Random(11), None
    for _ in range(250):
        key = slice(rnd.randint(-n - 5, n + 5), rnd.randint(-n - 5, n + 5),
                    rnd.choice([1, 1, 1, 2, -1, 3]))
        if vd[key] != reference[key]:
            bad = key
            break
    for key in [slice(None), slice(None, None, -1), slice(None, None, 2),
                slice(-5, None), slice(None, -5), slice(-n - 3, n + 3)]:
        if bad is None and vd[key] != reference[key]:
            bad = key
    check("random slices are byte-identical", bad is None, bad)

    bad_idx = None
    for i in [0, 1, 17, n - 1, -1, -n, -n // 2]:
        if vd[i] != reference[i]:
            bad_idx = (i, vd[i], reference[i])
            break
    check("integer indices are byte-identical (incl. wrap-around)",
          bad_idx is None, bad_idx)
    check("integer index wrap-around matches the old semantics",
          vd[n] == reference[0] and vd[n + 1] == reference[1])

    empty = VirtualDoc(FakeOrgan({}), [], doc_cache_bytes=0)
    try:
        empty[0]
        raised = False
    except IndexError:
        raised = True
    check("empty document slices to empty and refuses an index",
          len(empty) == 0 and empty[:] == b"" and bytes(empty) == b"" and raised)

    needle = reference[100:124]
    check("find/index/count/contains match bytes",
          vd.find(needle) == reference.find(needle)
          and vd.index(needle) == reference.index(needle)
          and vd.count(b"###") == reference.count(b"###")
          and needle in vd and b"not-present" not in vd)
    check("bytes()/decode()/eq match", bytes(vd) == reference
          and vd.decode("latin-1") == reference.decode("latin-1")
          and vd == reference)

    span = slice(n // 3, n // 3 + 40)
    cold = vd[span]
    for i in range(0, len(chunks), 37):
        vd[chunks[i][0]]
    check("slice bytes are identical cold and after eviction",
          cold == vd[span] == reference[span] and vd.cache_info()["hits"] > 0)

    first = bytes(vd)
    for i in range(0, len(chunks), 29):
        vd[chunks[i][0]]
    check("materialized document is memoized and byte-identical",
          first == reference and bytes(vd) is first)


# --------------------------------------------------------------- 2. scaling

def slice_work(n, width=24):
    """(bisect calls, chunk accesses, slice bytes, reference bytes) for one
    slice at the middle of an n-chunk corpus."""
    chunks, payloads, reference = make_chunks(n, chunk_size=9, seed=n)
    counting = CountingChunks(chunks)
    vd = VirtualDoc(FakeOrgan(payloads), counting, cache_entries=8,
                    cache_bytes=1 << 16, doc_cache_bytes=0)
    calls, real = [], ro.bisect_right

    def counting_bisect(seq, pos):
        calls.append(pos)
        return real(seq, pos)

    ro.bisect_right = counting_bisect
    try:
        pos = len(vd) // 2
        got = vd[pos:pos + width]
    finally:
        ro.bisect_right = real
    return len(calls), counting.accesses, got, reference[pos:pos + width]


def test_slice_scaling():
    b500, a500, g500, r500 = slice_work(500)
    b2000, a2000, g2000, r2000 = slice_work(2000)
    check("one bisect locates the slice start", b500 == b2000 == 1, (b500, b2000))
    check("chunk accesses do not grow with corpus size",
          a2000 <= a500 + 4 and a2000 <= 12, (a500, a2000))
    check("narrow slices are byte-identical at 500 and 2000 chunks",
          g500 == r500 and g2000 == r2000 and len(g500) == len(g2000) == 24)
    # a slice wider than the chunk cache: work follows the span, not the corpus
    _b, w500, gw500, rw500 = slice_work(500, width=400)
    _b, w2000, gw2000, rw2000 = slice_work(2000, width=400)
    check("wide-slice chunk accesses do not grow with corpus size",
          w2000 <= w500 + 4 and w2000 <= 64, (w500, w2000))
    check("wide slices are byte-identical at 500 and 2000 chunks",
          gw500 == rw500 and gw2000 == rw2000)


# ---------------------------------------------------------------- 3. caches

def test_cache_bounds():
    chunks, payloads, reference = make_chunks(12, chunk_size=8, seed=5)
    organ = FakeOrgan(payloads)
    vd = VirtualDoc(organ, chunks, cache_entries=4, cache_bytes=1 << 20,
                    doc_cache_bytes=0)
    for i in range(12):
        vd[chunks[i][0]]
    check("chunk cache honours the entry budget",
          len(vd._cache) == 4 and list(vd._cache) == [8, 9, 10, 11],
          vd.cache_info())
    vd[chunks[8][0]]
    vd[chunks[0][0]]
    check("chunk cache is LRU (touched entry survives)",
          list(vd._cache) == [10, 11, 8, 0], list(vd._cache))
    before = len(organ.calls)
    check("evicted chunk is refetched identically",
          vd[chunks[9][0]:chunks[9][1]] == reference[chunks[9][0]:chunks[9][1]]
          and len(organ.calls) > before)

    max_chunk = max(len(c[2]) + len(payloads[c[3]]) for c in chunks)
    vd2 = VirtualDoc(FakeOrgan(payloads), chunks, cache_entries=100,
                     cache_bytes=max_chunk * 2, doc_cache_bytes=0)
    for i in range(12):
        vd2[chunks[i][0]]
    info2 = vd2.cache_info()
    check("chunk cache honours the byte budget",
          info2["bytes"] <= max_chunk * 2 and info2["entries"] < 12, info2)

    vd3 = VirtualDoc(FakeOrgan(payloads), chunks, doc_cache_bytes=1 << 20)
    first = vd3._materialize()
    check("small document materialization is memoized",
          first is vd3._materialize())
    vd4 = VirtualDoc(FakeOrgan(payloads), chunks, doc_cache_bytes=1)
    big = vd4._materialize()
    check("large document is not retained past its budget",
          vd4._mat is None and big == reference)


# ------------------------------------------------------------ 4. rust organ

def test_rust_organ_caches():
    root = tempfile.mkdtemp(prefix="organ_cache_")
    organ = RustOrgan("/bin/true", root)
    calls = []

    def fake_call(obj):
        calls.append(dict(obj))
        op = obj.get("op")
        if op == "fetch":
            return {"bytes_b64": base64.b64encode(b"abcdef").decode()}
        if op == "search":
            return [{"doc_id": "d", "text": "t", "score": 1.0}]
        if op == "join_on_record":
            return {"join": True}
        if op == "ingest":
            return {"ingested": ["d@v1 (text)"]}
        return {"ok": True}

    organ._call = fake_call
    try:
        check("fetch returns the daemon bytes",
              organ.fetch_bytes("d", 1, 0, 6) == b"abcdef")
        organ.fetch_bytes("d", 1, 0, 6)
        check("repeated fetch uses the cache",
              [c["op"] for c in calls] == ["fetch"], calls)

        hits = organ.search_hits("q", k=2)
        hits[0]["text"] = "mutated"
        hits2 = organ.search_hits("q", k=2)
        check("repeated search uses the cache and returns a copy",
              [c["op"] for c in calls].count("search") == 1
              and hits2[0]["text"] == "t", (calls, hits2))
        organ.join_on_record(["b", "a"])
        organ.join_on_record(["a", "b"])
        check("join verdict is cached independent of stem order",
              [c["op"] for c in calls].count("join_on_record") == 1, calls)

        # ingest changes archive contents: query caches must go, versioned
        # fetch results stay valid
        organ.ingest("/tmp/not-read")
        ops = [c["op"] for c in calls]
        organ.search_hits("q", k=2)
        organ.join_on_record(["a", "b"])
        organ.fetch_bytes("d", 1, 0, 6)
        after = [c["op"] for c in calls][len(ops):]
        check("ingest invalidates search/join but keeps versioned fetch",
              [c["op"] for c in calls].count("search") == 2
              and [c["op"] for c in calls].count("join_on_record") == 2
              and [c["op"] for c in calls].count("fetch") == 1
              and after == ["search", "join_on_record"], (after, calls))
    finally:
        organ.close()
        shutil.rmtree(root, ignore_errors=True)
    check("close releases the caches", len(organ._fetch_cache) == 0
          and len(organ._search_cache) == 0 and len(organ._join_cache) == 0)


# ------------------------------------------------------------- 5. processes

def test_rust_close_terminates_process():
    root = tempfile.mkdtemp(prefix="organ_close_")
    try:
        organ = RustOrgan("/bin/true", root)
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE)
        organ._proc = child
        organ.close()
        check("close terminates the organ process", child.poll() is not None)
        organ.close()  # idempotent
        check("close is idempotent", organ._proc is None)
    finally:
        shutil.rmtree(root, ignore_errors=True)


class AllowPolicy:
    def allowed(self, user, request):
        return True, ""


class FakeRust:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class DocsDummy(DocsMixin):
    def __init__(self, data):
        self.data = data
        self.user = "test"
        self.policy = AllowPolicy()
        self.docs = None

    def _documentary_memory(self, *args, **kwargs):
        return {"written": 0}

    def _totem_forget_documentary(self, names=None):
        return {"forgotten": 0}


def test_docs_layer_closes_organ():
    root = tempfile.mkdtemp(prefix="docs_cleanup_")
    try:
        data = os.path.join(root, "data")
        os.makedirs(data)
        d = DocsDummy(data)

        fake = FakeRust()
        d.docs = {"ctx": {"rust": fake}}
        d._docs_forget("note.md")
        check("forget one document closes the organ",
              fake.closed and d.docs is None)

        fake2 = FakeRust()
        d.docs = {"ctx": {"rust": fake2}}
        d._docs_forget(None)
        check("forget everything closes the organ",
              fake2.closed and d.docs is None)

        fake3 = FakeRust()
        d.docs = {"ctx": {"rust": fake3}}
        d._docs_cover_tree()
        check("archive reset closes the organ",
              fake3.closed and d.docs is None)

        fake4 = FakeRust()
        d.docs = {"ctx": {"rust": fake4}}
        d.close()
        check("close closes the organ", fake4.closed and d.docs is None)

        # re-ingest replaces the loaded archive: the old organ must go first
        folder = os.path.join(root, "folder")
        os.makedirs(folder)
        with open(os.path.join(folder, "one.txt"), "w") as fh:
            fh.write("hello archive\n")
        old, new = FakeRust(), FakeRust()
        d.docs = {"ctx": {"rust": old}}

        class FakeIngest:
            def read_file(self, path):
                return b"hello archive\n", "text"

            def ingest_files(self, kept):
                return b"hello archive\n", None, {"rust": new}

        d._docs_modules = lambda: (FakeIngest(), None)
        result = d._docs_ingest(folder)
        check("re-ingest closes the previous organ",
              result.get("status") == "done" and old.closed
              and d.docs["ctx"]["rust"] is new, result)
        d.close()
        check("re-ingested organ closes too", new.closed)

        # a real child process is not leaked by the forget path
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.read()"],
            stdin=subprocess.PIPE)
        real = RustOrgan("/bin/true", data)
        real._proc = child
        d.docs = {"ctx": {"rust": real}}
        d._docs_forget("leak.md")
        check("forget terminates a real organ process", child.poll() is not None)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def main():
    tests = [test_slices_identical, test_slice_scaling, test_cache_bounds,
             test_rust_organ_caches, test_rust_close_terminates_process,
             test_docs_layer_closes_organ]
    for test in tests:
        print("\n-- " + test.__name__)
        try:
            test()
        except Exception:
            global FAILS
            FAILS += 1
            traceback.print_exc()
    print("\n%d gate(s) failed" % FAILS if FAILS else "\nall gates passed")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
