"""The docs layer: folder -> archive -> consumer QA (ToolCtl mixin)."""
import datetime
import json
import os
import re
import sys

from core_py.shared import BUILTIN_SPECS, _ABSENT, _MODEL_DIR
from tools.xml_bounds import (XmlBudget, XmlLimitError, XmlLimits,
                              iterparse_bounded)
from tools.lexicon import DOC_EXT
from tools.currency_cmd import (RATE_DATE, RATE_SOURCE, _find_currency,
                                convert_amount, rate_text)

try:
    # the house voice lives in the rebar checkout this server imports from;
    # the rotation is per user, seeded by the turn's own words
    from core_py.voice import choose as _voice_choose
except Exception:                                    # pragma: no cover
    # a standalone tools package still answers: same determinism, no
    # rotation against recent turns
    def _voice_choose(lane, options, *context):
        import hashlib
        options = tuple(o for o in options if o)
        if not options:
            return ""
        digest = hashlib.sha256(
            "\x1f".join(str(c) for c in context).encode("utf-8")).digest()
        return options[int.from_bytes(digest[:8], "big") % len(options)]

from tools.docs_business_block import (
    _EXPORT_MAX_ROWS,
)

from tools.docs_data import (
    _data_records,
    _data_summary,
    _is_data_file,
    _xml_summary,
)

from tools.docs_patterns import (
    DOCS_DATA_EXT,
    DOCS_DOC_EXT,
    DOCS_JUNK_BASENAMES,
    DOCS_MAX_BYTES,
    DOCS_SKIP_DIRS,
    PARENT,
    _docs_cap,
)

# What to do about a recorded archive failure, per kind. The advice is part
# of the answer rather than a log line: a person who asked a question and got
# "the archive is unavailable" needs the next step in the same breath.
_DOCS_FAILURE_ADVICE = {
    "organ_missing": (
        "Build the Rust organ (cargo build --release --manifest-path "
        "organ-rs/Cargo.toml) or point REBAR_ORGAN_RS_BIN at rebar-organ, "
        "then read the documents again."),
    "archive_corrupt": (
        "The archive on disk is not readable as it stands: reinitialise it "
        "into a fresh directory (rebar-organ init) and read the documents "
        "again."),
    "storage": (
        "The archive could not be written: check free space and permissions "
        "for the workspace data directory, then read the documents again."),
    "backend": (
        "The Rust organ refused the request: check that rebar-organ runs "
        "against this archive, then read the documents again."),
    "ingest": (
        "Reading the documents failed: retry once the archive is repaired."),
}

class DocsIngestMixin:
    def _docs_manifest_path(self):
        return os.path.join(self.data, "docs_manifest.json")
    def _docs_failure_path(self):
        """Where this workspace records why its archive is not readable.

        Beside the manifest, under the same owner-scoped data root: a fresh
        ToolCtl for the same owner (another process, another benchmark date)
        has to know that an ingest failed, or the next question answers
        no_tool as if the archive had never been asked for.
        """
        return os.path.join(self.data, "docs_ingest_error.json")
    @staticmethod
    def _docs_failure_kind(exc):
        """What a person has to repair, from the exception that stopped us.

        Only patterns that name a layer are read - a missing organ binary, an
        unreadable archive, a write that hit the filesystem - so an ordinary
        document-level error stays a generic ingest failure instead of being
        dressed up as a broken deployment.
        """
        # a CalledProcessError's own text names the command and the exit
        # code; the organ's complaint is on stderr, so read that too
        msg = "%s %s %s" % (exc or "",
                            getattr(exc, "stderr", "") or "",
                            getattr(exc, "stdout", "") or "")
        msg = msg.lower()
        name = type(exc).__name__
        if "rust organ binary not found" in msg or (
                isinstance(exc, FileNotFoundError) and "rebar-organ" in msg):
            return "organ_missing"
        if any(w in msg for w in ("corrupt", "manifest", "checksum",
                                 "truncated", "bad magic", "version mismatch",
                                 "refused the ingest")):
            return "archive_corrupt"
        if isinstance(exc, OSError):
            return "storage"
        if name in ("CalledProcessError", "OrganError", "TimeoutExpired",
                    "JSONDecodeError") or "organ" in msg or "daemon" in msg:
            return "backend"
        return "ingest"
    def _docs_failure_record(self, exc, action="ingest", source=None):
        """Persist an archive failure as a clear, owner-scoped answer.

        Called only when the archive itself could not be read or written, not
        for a request the archive answered with an ordinary refusal (a
        missing path, a forgotten file, a folder over the cap). The record is
        what a later turn reads, so the failure is never silent just because
        the turn that caused it has ended.
        """
        kind = self._docs_failure_kind(exc)
        why = "%s: %s" % (type(exc).__name__, exc)
        if len(why) > 400:
            why = why[:397] + "..."
        state = {
            "version": 1,
            "at": datetime.datetime.now(datetime.timezone.utc).isoformat(
                timespec="seconds"),
            "owner": str(getattr(self, "user", "") or ""),
            "reason": "archive_unavailable",
            "kind": kind,
            "action": action,
            "source": str(source) if source else None,
            "detail": "the document archive is unavailable: %s" % why,
            "error": {"kind": kind, "type": type(exc).__name__,
                      "message": why},
            "trace": [{"step": ("archive ingest" if action == "ingest"
                                else "archive read"),
                       "verdict": "failed",
                       "reason": "archive_unavailable",
                       "detail": why}],
        }
        path = self._docs_failure_path()
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(state, fh)
            os.replace(tmp, path)
        except OSError as e:
            sys.stderr.write("rebar docs failure record write failed: %s\n" % e)
        return state
    def _docs_failure_state(self):
        """The archive failure recorded for this workspace, or None.

        Owner-scoped twice: the record lives under this ToolCtl's data root,
        and a record written for another principal is ignored even when a
        deployment hands two owners the same root.
        """
        path = self._docs_failure_path()
        if not os.path.exists(path):
            return None
        try:
            with open(path, encoding="utf-8") as fh:
                state = json.load(fh)
        except (OSError, ValueError):
            return None
        if not isinstance(state, dict) \
                or state.get("reason") != "archive_unavailable":
            return None
        owner = state.get("owner")
        mine = str(getattr(self, "user", "") or "")
        if isinstance(owner, str) and owner and mine and owner != mine:
            return None
        return state
    def _docs_failure_clear(self):
        """The archive works again: the recorded failure is no longer true."""
        try:
            os.remove(self._docs_failure_path())
        except FileNotFoundError:
            pass
        except OSError as e:
            sys.stderr.write("rebar docs failure record clear failed: %s\n" % e)
    def _docs_failure_answer(self, action="query", state=None):
        """The recorded failure as an abstain a turn can return.

        Same reason and trace for an explicit read and for a question that
        needed the archive: the reason names the layer, the detail names what
        failed, and the trace keeps the step for a reader of the decision
        record. None when nothing failed.
        """
        state = state if isinstance(state, dict) else self._docs_failure_state()
        if not state:
            return None
        err = state.get("error") if isinstance(state.get("error"), dict) else {}
        kind = err.get("kind") or state.get("kind") or "ingest"
        out = {
            "status": "abstain",
            "reason": "archive_unavailable",
            "tool": "docs",
            "action": action,
            "detail": state.get("detail")
                      or "the document archive is unavailable",
            "error": {"kind": kind,
                      "type": err.get("type") or "",
                      "message": err.get("message") or ""},
            "trace": list(state.get("trace") or []),
            "retryable": True,
        }
        advice = _DOCS_FAILURE_ADVICE.get(kind)
        if advice:
            out["advice"] = advice
        if out["trace"]:
            # the pipeline's own trace channel, so a reader of
            # fallback_trace sees the archive step instead of an empty path
            out["fallback_trace"] = list(out["trace"])
        return out
    def _docs_drop(self):
        """Release the loaded archive, including its Rust organ process.

        Every path that discards ``self.docs`` (forget, re-ingest, archive
        reset) goes through here: dropping the dict alone leaves the organ
        daemon running with the archive open."""
        docs = getattr(self, "docs", None)
        self.docs = None
        if not isinstance(docs, dict):
            return
        ctx = docs.get("ctx")
        if not isinstance(ctx, dict):
            return
        rust = ctx.pop("rust", None)
        if rust is not None:
            try:
                rust.close()
            except Exception:
                pass
    def close(self):
        """Close the document archive and its Rust organ process."""
        self._docs_drop()
    def __del__(self):
        try:
            self._docs_drop()
        except Exception:
            pass
    def _docs_modules(self):
        # lazy import: numpy/sklearn only load once an archive is actually used,
        # so the stdlib-only suites and a bare ToolCtl stay import-hermetic
        # the network and its ingestion live in model/ in the engine repo,
        # and at the repo root in older checkouts: search both
        roots = [PARENT, os.path.join(PARENT, "model")]
        try:
            for _root in roots:
                if _root not in sys.path:
                    sys.path.insert(0, _root)
            try:
                import ingest
            except ImportError:
                ingest = _ABSENT
            try:
                import consumer_extract
            except ImportError:
                consumer_extract = _ABSENT
            if ingest is _ABSENT:
                # say what is actually wrong: a bare tool server has no docs
                # model, and "no readable files" would blame the user's folder
                raise RuntimeError(
                    "the docs layer is not importable from %s - this build "
                    "carries records only" % " or ".join(roots))
            return ingest, consumer_extract
        except Exception as e:
            raise RuntimeError(
                "docs layer unavailable (%s); the server needs the venv python "
                "with numpy+sklearn" % e) from e
    def _docs_source(self, tx, hdr):
        """The file an answer came from, and the part of it that said so.

        A citation naming the whole book is true and useless: the person still
        has to find the passage themselves. Ingest records which section each
        span belongs to (a heading chain, or a PDF page), so this looks the
        passage back up in the archive and says where it was read. A document
        that declared no sections returns the filename alone, because naming a
        section nobody wrote dresses a guess up as a citation.
        """
        ctx = (getattr(self, "docs", None) or {}).get("ctx") or {}
        doc, secs = ctx.get("doc") or b"", ctx.get("sections") or []
        if not secs or not tx:
            return hdr
        try:
            at = doc.find(tx.encode("latin-1"))
        except (UnicodeEncodeError, AttributeError):
            return hdr
        if at < 0:
            return hdr
        for s in secs:
            if s.get("start", 0) <= at < s.get("end", 0):
                part = (s.get("section") or "").strip()
                return "%s > %s" % (hdr, part) if part else hdr
        return hdr
    @staticmethod
    def _span_evidence(span):
        """Exact organ provenance for one retrieved span, or None.

        ``ranked_spans`` returns ``(text, header)`` pairs; when the pair is a
        ``SpanHit`` it also carries the organ hit (doc_id/version/start/end/
        section/text).  Uncitted or non-organ spans carry no hit and stay
        evidence-less rather than inventing coordinates.
        """
        hit = getattr(span, "hit", None)
        if not isinstance(hit, dict):
            # the consumer rebuilds "(text, header)" pairs in several answer
            # branches; the text keeps the hit even when the pair is new
            text = span[0] if isinstance(span, (tuple, list)) and span else span
            hit = getattr(text, "hit", None)
        if not isinstance(hit, dict) or hit.get("doc_id") is None:
            return None
        return {"doc_id": hit.get("doc_id"),
                "version": hit.get("version"),
                "start": hit.get("start"),
                "end": hit.get("end"),
                "section": hit.get("section") or "",
                "text": hit.get("text") or ""}
    def _docs_evidence(self, q, ce, spans, src):
        """Exact organ spans behind a docs answer.

        The answer branches sometimes rebuild a plain ``(text, header)`` pair
        (or drop the span entirely) while keeping only the citation string.
        When that happens, ask retrieval once more - it is the same cached
        organ search the answer just ran - and match the answer/citation to a
        hit instead of reconstructing text from the archive folder. No match
        means no evidence, never a guessed span.
        """
        out = [e for e in (self._span_evidence(s) for s in spans) if e]
        if out:
            return out
        # the answer's own retrieval left the full package on ctx: use its
        # exact section bytes before running any search again
        ctx = (getattr(self, "docs", None) or {}).get("ctx") or {}
        pkg = ctx.get("_context_package") or {}
        filemap = ctx.get("rust_filemap") or {}
        srcs = (src if isinstance(src, list) else [src] if src else [])
        sources = " ".join(str(x) for x in srcs).lower()
        for e in pkg.get("evidence") or []:
            if not isinstance(e, dict):
                continue
            fname = str(filemap.get(e.get("doc_id"), e.get("doc_id") or ""))
            section = str(e.get("section") or "").lower()
            base = os.path.basename(fname).lower()
            if ((fname and fname.lower() in sources) or (base and base in sources)) \
                    or (section and section in sources):
                return [{"doc_id": e.get("doc_id"),
                         "version": e.get("version"),
                         "start": e.get("start"),
                         "end": e.get("end"),
                         "section": e.get("section") or "",
                         "text": e.get("excerpt") or ""}]
        # last exact route: the citation names a document, so search that
        # document in the same archive instead of guessing from the folder
        rust = ctx.get("rust")
        if rust is not None and sources:
            first = srcs[0] if srcs else ""
            want_sec = (str(first).split(">", 1)[1].strip().lower()
                        if ">" in str(first) else "")
            for did, fname in filemap.items():
                if (str(fname).lower() not in sources
                        and os.path.basename(str(fname)).lower() not in sources):
                    continue
                try:
                    hits = rust.search_hits(want_sec or q, k=5, doc_ids=[did])
                except Exception:
                    hits = []
                for h in hits:
                    if not isinstance(h, dict) or h.get("doc_id") != did:
                        continue
                    if want_sec and want_sec not in str(h.get("section") or "").lower():
                        continue
                    return [{"doc_id": h.get("doc_id"),
                             "version": h.get("version"),
                             "start": h.get("start"),
                             "end": h.get("end"),
                             "section": h.get("section") or "",
                             "text": h.get("text") or ""}]
                # the citation names the document even when its heading text
                # is indexed differently: the document's own top hit is the
                # exact span we can honestly pin
                if hits and isinstance(hits[0], dict):
                    h = hits[0]
                    return [{"doc_id": h.get("doc_id"),
                             "version": h.get("version"),
                             "start": h.get("start"),
                             "end": h.get("end"),
                             "section": h.get("section") or "",
                             "text": h.get("text") or ""}]
        get = getattr(ce, "ranked_spans", None)
        if get is None or not q:
            return []
        try:
            hits = get(q, self.docs["L"], self.docs["ctx"], k=8)
        except Exception:
            return []
        want = set(re.findall(r"[a-z0-9]{3,}", sources))
        best, best_score = None, 0.0
        for rank, s in enumerate(hits):
            e = self._span_evidence(s)
            if not e:
                continue
            header = str(s[1] if isinstance(s, (tuple, list)) and len(s) > 1
                         else "").lower()
            score = 0.0
            if header and (header in sources or
                           os.path.splitext(header)[0] in sources):
                score += 2.0
            hay = (e.get("text") or "").lower()
            score += sum(0.25 for w in want if w in hay)
            score += 0.1 / (rank + 1)
            if score > best_score:
                best, best_score = e, score
        return [best] if best is not None and best_score >= 0.5 else []
    def _docs_collect(self, path, everything=False):
        path = os.path.expanduser(path.strip().strip("'\"").rstrip(".,;:!?"))
        if os.path.isdir(path):
            out = []
            # A person can point this at "/" or a huge tree. Collecting every
            # name before the archive cap is checked would spend the process's
            # memory on a request that can only end in a refusal, so the walk
            # stops a little past the cap and the caller refuses it.
            hard = max(_docs_cap() * 4, 10000)
            stopped = False
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(d for d in dirs
                                  if not d.startswith(".")
                                  and d not in DOCS_SKIP_DIRS
                                  and not os.path.islink(os.path.join(root, d)))
                for f in sorted(files):
                    # a symlinked file can point outside the approved root
                    # (a downloaded repo's link into /etc or a home dir)
                    if not f.startswith(".") and \
                            not os.path.islink(os.path.join(root, f)):
                        out.append(os.path.join(root, f))
                        if len(out) >= hard:
                            stopped = True
                            break
                if stopped:
                    break
            # whole-repo mode: every file in the tree, docs-only heuristic off
            if everything:
                return path, out, False, ""
            # a repo root is 40k files of code and fixtures with the
            # architecture prose living in its ~1k documents; when a folder
            # holds 100+ document files, "Read <repo>" means the documentation
            # corpus. A code folder (no documents) reads everything.
            docs = [f for f in out
                    if os.path.splitext(f)[1].lower() in DOCS_DOC_EXT
                    and os.path.basename(f).lower()
                    not in DOCS_JUNK_BASENAMES]
            junk = len([f for f in out
                        if os.path.basename(f).lower() in DOCS_JUNK_BASENAMES])
            if len(docs) >= 100:
                note = ""
                if junk:
                    note = ("skipped %d generated files (search indexes)"
                            % junk)
                if len(docs) > _docs_cap():
                    # a generated-site corpus (9k+ documents, node_modules
                    # included) still means its REAL docs: keep the
                    # shallowest files - the hand-written tree beats the
                    # vendored depth - and say exactly what was left out
                    docs.sort(key=lambda p: (p[len(path):].count("/"), p))
                    kept = docs[:_docs_cap()]
                    note = ("took the %d shallowest documents of %d - "
                            "deeper files were left out"
                            % (len(kept), len(docs))) + ("; " + note
                                                        if note else "")
                    return path, kept, True, note
                return path, docs, True, note
            return path, out, False, ""
        if os.path.isfile(path):
            return path, [path], False, ""
        return path, None, False, ""
    def _docs_ingest(self, path, everything=False):
        # docs gate: ingestion reads files from the host - the policy
        # sees the path and may scope a principal to allowed roots
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "ingest",
            "mutation": True, "path": path,
            "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "ingest", "note": note}
        src, files, docsonly, note = self._docs_collect(path, everything)
        if files is None:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "docs path not found: %s" % src}
        excluded = self._docs_excluded()
        if excluded:
            if os.path.isfile(src):
                # reading that very file again is asking for it back
                self._docs_include(os.path.basename(src))
            else:
                # a forgotten file stays forgotten when its folder is read
                files = [f for f in files
                         if os.path.basename(f).lower() not in excluded]
        if len(files) > _docs_cap():
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "docs folder exceeds %d files" % _docs_cap()}
        try:
            ingest, _ce = self._docs_modules()
        except Exception as exc:
            # The ingest layer itself is not importable (a bare tool server,
            # a broken checkout). That is the archive being unavailable, not
            # the folder being unreadable, and it gets its own named answer.
            return self._docs_failure_answer(
                "ingest", self._docs_failure_record(
                    exc, action="ingest", source=src))
        kept, skipped, total = [], [], 0
        for f in files:
            try:
                if os.path.getsize(f) > DOCS_MAX_BYTES:
                    skipped.append({"file": os.path.basename(f),
                                    "error": "larger than the archive cap"})
                    continue
            except OSError:
                pass
            try:
                blob, _kind = ingest.read_file(f)
            except Exception as e:
                skipped.append({"file": os.path.basename(f), "error": str(e)[:120]})
                continue
            total += len(blob)
            if total > DOCS_MAX_BYTES:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "docs archive exceeds %d MB"
                                  % (DOCS_MAX_BYTES // 1024 // 1024)}
            kept.append(f)
        if not kept:
            detail = "no readable files in %s" % src
            if not files:
                # told apart from unreadable, because the answer to "read it
                # again" is different when the file was forgotten on purpose
                detail = "every file in %s is forgotten" % src
            return {"status": "abstain", "reason": "no_tool", "detail": detail}
        # the view a second ingest builds on: the same workspace archive keeps
        # its earlier documents (see the assignment below)
        _prev = self.docs if isinstance(self.docs, dict) else None
        _prev_ctx = (_prev or {}).get("ctx") if _prev else None
        _prev_files = list((_prev or {}).get("files") or [])
        try:
            doc, L, ctx = ingest.ingest_files(kept, base_ctx=_prev_ctx)
        except Exception as exc:
            # The organ refusing its own archive (a truncated document whose
            # length disagrees with the manifest is one) is an answer, not a
            # crash: the caller gets a named refusal and the running archive
            # is left untouched, instead of a 500 that hides which step failed.
            # The refusal is recorded, so the next turn knows the archive is
            # unavailable instead of reading its absence as no_tool.
            return self._docs_failure_answer(
                "ingest", self._docs_failure_record(
                    exc, action="ingest", source=src))
        # The document context window and the retrieval count are harness
        # settings, and the organ is a layer below the harness: it takes them
        # as plain data on ctx (consumer_text.ranked_spans) instead of
        # importing core_py. A missing settings module leaves the organ's own
        # 16k/section defaults in place rather than failing an ingest.
        try:
            from core_py import harness_caps
            ctx["document_context_budget"] = harness_caps.document_window(
                self.data)
            ctx["retrieval_k"] = harness_caps.get("retrieval_k", self.data)
        except Exception:
            pass
        # A second ingest into the same workspace archive ADDS to it: the
        # organ archive is persistent, so replacing the loaded view would
        # make the documents read a moment ago unsearchable while they are
        # still on disk (the reported bug: ingest folder A, then folder B,
        # and only B answers). ingest_files merges into the previous context
        # when it belongs to the same archive and starts a fresh view when
        # the workspace changed; the organ process is only closed when the
        # view it served is really being dropped.
        _same_archive = (isinstance(ctx, dict) and isinstance(_prev_ctx, dict)
                         and ctx.get("rust") is _prev_ctx.get("rust"))
        if not _same_archive:
            self._docs_drop()
        _all_files = _prev_files + [f for f in kept if f not in _prev_files]
        self.docs = {"doc": doc, "L": L, "ctx": ctx, "files": _all_files,
                     "skipped": skipped, "source": src}
        # manifest: a fresh instance lazily re-ingests the same folders, so
        # the archive survives restarts (files are re-read, so edits are
        # picked up). Entries merge per path with their own mode and the
        # forgotten list survives (overwriting it resurrected forgotten
        # files on the next ingest of their folder).
        _mp = self._docs_manifest_path()
        _man = {}
        try:
            _old = json.load(open(_mp))
            if isinstance(_old, dict):
                _man = _old
        except Exception:
            pass
        _entries = []
        _seen_src = set()
        for _e in (_man.get("paths") or []):
            if isinstance(_e, (list, tuple)) and len(_e) == 2:
                _p, _ev = str(_e[0]), bool(_e[1])
            else:
                _p, _ev = str(_e), bool(_man.get("everything"))
            if _p not in _seen_src:
                _seen_src.add(_p)
                _entries.append([_p, _ev])
        if src not in _seen_src:
            _entries.append([src, bool(everything)])
        _tmp = _mp + ".tmp"
        try:
            with open(_tmp, "w") as _fh:
                json.dump({"paths": _entries,
                           "forgotten": _man.get("forgotten") or []}, _fh)
            os.replace(_tmp, _mp)
        except OSError as exc:
            # The documents are loaded for this turn, but the manifest that
            # re-opens them after a restart could not be written: say so on
            # the result and keep the failure for the session that will find
            # the archive missing. Reporting "done" alone would make the next
            # start answer no_tool with no clue.
            _manifest_error = self._docs_failure_record(
                exc, action="ingest", source=src)
        else:
            _manifest_error = None
            self._docs_failure_clear()
        try:
            remembered = self._documentary_memory(doc, ctx.get("sections"),
                                                 kept)
        except Exception as e:
            sys.stderr.write("rebar documentary mirror failed: %s\n" % e)
            remembered = {"written": 0, "reason": "failed"}
        # The distilled half of the same ingest: the documentary mirror keeps
        # each section verbatim, the imprint keeps the durable claims in it
        # (a fact, a preference, an event, a procedure) with the same file,
        # section and byte anchor as provenance. Opt-in, idempotent per file
        # digest, and never a reason for an ingest to fail.
        try:
            from core_py import memory_imprint as _imprint
            if _imprint.enabled():
                imprinted = _imprint.imprint_sections(
                    doc, ctx.get("sections"), kept, owner=self.user)
            else:
                imprinted = {"written": 0, "documents": 0, "reason": "off"}
        except Exception as e:
            sys.stderr.write("rebar memory imprint failed: %s\n" % e)
            imprinted = {"written": 0, "documents": 0, "reason": "failed"}
        r = {"status": "done", "tool": "docs", "action": "ingest",
             "files": len(kept), "bytes": len(doc), "source": src,
             "documents_only": docsonly, "skipped": skipped,
             "memory": remembered, "imprint": imprinted}
        if _manifest_error:
            r["manifest"] = {"written": False,
                             "error": (_manifest_error.get("error") or {}
                                       ).get("message") or ""}
        if note:
            r["note"] = note
        return r
    def _docs_reload(self):
        """Re-open the workspace archive from its manifest.

        Returns the archive-unavailable answer when the manifest lists
        documents but they cannot be read, so a caller that expected the
        archive can say why instead of treating the empty result as
        no_tool. A manifest that is itself unreadable is the same failure
        named at the file it came from.
        """
        if self.docs is not None:
            return None
        mp = self._docs_manifest_path()
        if not os.path.exists(mp):
            return None
        try:
            with open(mp) as fh:
                man = json.load(fh)
        except Exception as e:
            sys.stderr.write("rebar docs reload failed: %s\n" % e)
            return self._docs_failure_answer(
                "query", self._docs_failure_record(
                    e, action="reload", source=mp))
        if not isinstance(man, dict):
            return None
        for entry in man.get("paths", []):
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                p, ev = str(entry[0]), bool(entry[1])
            else:  # legacy flat paths + one global mode
                p, ev = str(entry), bool(man.get("everything"))
            try:
                out = self._docs_ingest(p, ev)
            except Exception as e:
                sys.stderr.write("rebar docs reload failed: %s\n" % e)
                return self._docs_failure_answer(
                    "query", self._docs_failure_record(
                        e, action="reload", source=p))
            if isinstance(out, dict) \
                    and out.get("reason") == "archive_unavailable":
                return out
        return None
    def _docs_excluded(self):
        """The file names this archive is not holding any more.

        The manifest lists folders, so a restart re-ingests everything in them.
        A document forgotten on its own would come back on the next start unless
        the forget is written down, and a forget that lasts until the next start
        is not a forget.
        """
        try:
            man = json.load(open(self._docs_manifest_path()))
        except Exception:
            return set()
        if not isinstance(man, dict):
            return set()
        return {str(n).strip().lower() for n in (man.get("forgotten") or [])
                if str(n).strip()}
    def _docs_include(self, name):
        """A forgotten file that is ingested again rejoins the archive.

        The exclusion is what keeps a forgotten file out when its folder is read
        again, so it has to be withdrawn when the owner asks for that file by
        name, or the request would be silently ignored by its own record.
        """
        try:
            man = json.load(open(self._docs_manifest_path()))
        except Exception:
            return
        if not isinstance(man, dict):
            return
        held = [n for n in (man.get("forgotten") or []) if isinstance(n, str)]
        kept = [n for n in held if n.lower() != name.lower()]
        if len(kept) == len(held):
            return
        man["forgotten"] = kept
        try:
            json.dump(man, open(self._docs_manifest_path(), "w"))
        except Exception as e:
            sys.stderr.write("rebar docs exclusion write failed: %s\n" % e)
    def _docs_forget(self, name=None):
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "forget",
            "mutation": True, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "forget", "note": note}
        name = os.path.basename(str(name or "").strip()) or None
        if name:
            # One document. The index holds the whole archive as one body, so it
            # is dropped and rebuilt on the next use without this file, and the
            # name goes into the manifest because the manifest records folders:
            # without the exclusion the file reads straight back on the restart.
            self._docs_drop()
            try:
                man = json.load(open(self._docs_manifest_path()))
            except Exception:
                man = {}
            if not isinstance(man, dict):
                man = {}
            held = [n for n in (man.get("forgotten") or []) if isinstance(n, str)]
            if name.lower() not in [n.lower() for n in held]:
                held.append(name)
            man["forgotten"] = held
            man.setdefault("paths", [])
            try:
                json.dump(man, open(self._docs_manifest_path(), "w"))
            except Exception as e:
                sys.stderr.write("rebar docs exclusion write failed: %s\n" % e)
            try:
                forgotten = self._totem_forget_documentary([name])
            except Exception as e:
                sys.stderr.write("rebar totem docs forget failed: %s\n" % e)
                forgotten = {"forgotten": 0, "reason": "failed"}
            return {"status": "done", "tool": "docs", "action": "forget",
                    "document": name, "memory": forgotten}
        self._docs_drop()
        # the archive is gone on purpose: a failure recorded for it is no
        # longer a fact about anything the person is asking about
        self._docs_failure_clear()
        if os.path.exists(self._docs_manifest_path()):
            os.remove(self._docs_manifest_path())
        # The index is not the memory. Every section written at ingest lives in
        # the store under its own id, and clearing the manifest left all of it
        # answering questions about documents that had just been forgotten, so
        # the forget reaches the memory as well and says how much it removed.
        try:
            forgotten = self._totem_forget_documentary()
        except Exception as e:
            sys.stderr.write("rebar totem docs forget failed: %s\n" % e)
            forgotten = {"forgotten": 0, "reason": "failed"}
        return {"status": "done", "tool": "docs", "action": "forget",
                "memory": forgotten}
    def _docs_tree(self):
        return os.path.join(self.data, "documents")
    def _docs_inbox_files(self):
        """Inbox contents oldest-first, so the newest received file is
        the natural target of a follow-up 'save it with the others'."""
        d = os.path.join(self._docs_tree(), "inbox")
        if not os.path.isdir(d):
            return []
        out = []
        for n in os.listdir(d):
            p = os.path.join(d, n)
            # a link in the inbox is not a received file: saving or reading it
            # would act on whatever it points at, outside the documents tree
            if os.path.isfile(p) and not os.path.islink(p):
                out.append((n, p))
        out.sort(key=lambda np: os.path.getmtime(np[1]))
        return out
    def _docs_receive(self, files):
        """Copy received (name, path) uploads into documents/inbox and
        make the documents tree part of the searchable archive."""
        import shutil
        # the staged copies are read-only but readable; remembering them
        # means a read request can still answer when the inbox copy failed
        self._received_sources = [
            (os.path.basename(name or "file"), src)
            for name, src in (files or [])]
        inbox = os.path.join(self._docs_tree(), "inbox")
        os.makedirs(inbox, exist_ok=True)
        kept = []
        total = 0
        for name, src in files or []:
            try:
                if not os.path.isfile(src):
                    continue
                size = os.path.getsize(src)
                if size > DOCS_MAX_BYTES or total + size > DOCS_MAX_BYTES:
                    # the archive is one body: a turn cannot file more than
                    # it could ever hold, and a huge upload must not fill the
                    # disk before the ingest refuses it
                    continue
                leaf = os.path.basename(name or "file")
                dst = os.path.join(inbox, leaf)
                stem, ext = os.path.splitext(leaf)
                i = 2
                while os.path.lexists(dst):
                    dst = os.path.join(inbox, "%s-%d%s" % (stem, i, ext))
                    i += 1
                shutil.copy2(src, dst)
                total += size
                kept.append(leaf)
            except Exception:
                continue
        if kept:
            self._docs_cover_tree()
        return kept
    def _docs_read_received(self):
        """Read back the file just received, citing it by name.

        "Read that file" names no path, so the newest upload in the inbox is
        the one meant; when the inbox copy failed, the staged source path is
        read instead. A binary or malformed file is an honest refusal, never
        a made-up summary.
        """
        sources = getattr(self, "_received_sources", []) or []
        if sources:
            # this turn received a file: "that file" is exactly it, even when
            # the inbox copy failed - the staged path is still readable
            name, path = sources[-1]
            path = dict(self._docs_inbox_files()).get(name) or path
            if os.path.islink(path) or not os.path.isfile(path):
                return {"status": "abstain", "reason": "no_tool",
                        "tool": "docs", "action": "query",
                        "file_read": True,
                        "detail": "%s was received but its copy is gone (%s)"
                                  % (name, path)}
            candidates = [(name, path)]
        else:
            candidates = self._docs_inbox_files()
        if not candidates:
            return {"status": "abstain", "reason": "no_subject", "tool": "docs",
                    "action": "query",
                    "file_read": True,
                    "detail": "no readable received file - attach one first"}
        name, path = candidates[-1]
        try:
            with open(path, "rb") as fh:
                raw = fh.read(64 * 1024)
        except OSError as e:
            return {"status": "abstain", "reason": "no_tool", "tool": "docs",
                    "action": "query",
                    "file_read": True,
                    "detail": "%s could not be read: %s" % (name, e)}
        if b"\x00" in raw:
            return {"status": "abstain", "reason": "no_tool", "tool": "docs",
                    "action": "query",
                    "file_read": True,
                    "detail": "%s is a binary file, not readable text"
                              % name}
        ext = os.path.splitext(name)[1].lower()
        # A text file that parses as records is data here for the same reason
        # it is data in a numeric question: the read-back must not call it a
        # document while the arithmetic calls it a table. Prose still reads
        # as a document, because _is_data_file probes before anything is
        # summarized.
        if ext in DOCS_DATA_EXT or _is_data_file(path):
            try:
                root, record_tag, rows, fields, issues = _data_records(path)
            except Exception as e:
                if ext in DOCS_DATA_EXT:
                    if ext == ".xml" and isinstance(e, XmlLimitError):
                        what = "is too large or too complex to read safely"
                    else:
                        what = ("is not well-formed XML" if ext == ".xml"
                                else "could not be read as records")
                    return {"status": "abstain", "reason": "no_tool",
                            "tool": "docs", "action": "query",
                            "file_read": True,
                            "detail": "%s %s: %s" % (name, what, e)}
                # a text file that stopped parsing between the probe and the
                # read is a document after all, not a malformed data file
                rows = None
            if rows is not None:
                if ext == ".xml":
                    value = _xml_summary(name, root, record_tag, rows, fields)
                else:
                    value = _data_summary(name, record_tag, rows, fields)
                if issues:
                    value += "\n\nData quality: " + " ".join(issues)
                self._docs_last_data = {"name": name, "records": len(rows),
                                        "fields": fields,
                                        "record_tag": record_tag,
                                        "value": value}
                return {"status": "done", "tool": "docs", "action": "query",
                        "file_read": True, "value": value, "source": name}
        text = raw.decode("utf-8", "replace")
        lines = text.splitlines()
        value = ("%s holds %d line%s (%d bytes). First lines:\n```text\n"
                 "%s\n```" % (name, len(lines),
                              "" if len(lines) == 1 else "s", len(raw),
                              "\n".join(lines[:10])))
        return {"status": "done", "tool": "docs", "action": "query",
                "file_read": True, "value": value, "source": name}
    def _docs_cover_tree(self):
        """The documents tree (uploads and kind folders) joins the
        archive manifest, so searches cover every filed file."""
        tree = self._docs_tree()
        mp = self._docs_manifest_path()
        try:
            man = json.load(open(mp))
        except Exception:
            man = {}
        if not isinstance(man, dict):
            man = {}
        paths = [p for p in man.get("paths", []) if p != tree]
        man["paths"] = paths + [tree]
        json.dump(man, open(mp, "w"))
        # a loaded archive must see the new tree on its next search
        if self.docs is not None:
            self._docs_drop()
    def _docs_kind_folder(self, target, name):
        """The folder a save names: 'the reports' -> reports; 'the
        others' infers the kind from the file's own name or type."""
        words = re.sub(r"\b(?:the|my|our|other|others|same|files?|"
                       r"docs?|documents?)\b", " ", (target or "").lower())
        words = re.sub(r"[^a-z0-9 -]", " ", words).split()
        if words:
            return " ".join(words)[:40]
        low = os.path.basename(name or "").lower()
        for hint, folder in (("report", "reports"),
                             ("invoice", "invoices"),
                             ("receipt", "receipts"),
                             ("ticket", "tickets"),
                             ("photo", "photos"),
                             ("note", "notes")):
            if hint in low:
                return folder
        ext = os.path.splitext(low)[1].lstrip(".")
        return {"txt": "notes", "md": "notes"}.get(ext, "documents")
    def _docs_save(self, target):
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "save",
            "mutation": True, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "save", "note": note}
        inbox = self._docs_inbox_files()
        if not inbox:
            return {"status": "abstain", "reason": "no_subject",
                    "tool": "docs", "action": "save",
                    "detail": "no received file to save - attach one "
                              "first"}
        import shutil
        pend = set(self._pending_files or [])
        pick = [np for np in inbox if np[0] in pend] or [inbox[-1]]
        folder = self._docs_kind_folder(target, pick[0][0])
        dst_dir = os.path.join(self._docs_tree(), folder)
        os.makedirs(dst_dir, exist_ok=True)
        moved = []
        for n, p in pick:
            dst = os.path.join(dst_dir, n)
            stem, ext = os.path.splitext(n)
            i = 2
            while os.path.lexists(dst):
                dst = os.path.join(dst_dir, "%s-%d%s" % (stem, i, ext))
                i += 1
            shutil.move(p, dst)
            moved.append(dst)
        self._docs_cover_tree()
        self._pending_files = []
        return {"status": "done", "tool": "docs", "action": "save",
                "folder": folder, "files": [os.path.basename(p)
                                            for p in moved],
                "path": moved[0] if len(moved) == 1 else dst_dir}
    def _db_export_source(self, text):
        """A connected sqlite table as export rows, or None.

        The database or table is used only when it is named, unless exactly
        one of each is connected - with several, guessing would export
        somebody else's table.
        """
        layer = getattr(self, "databases", None)
        dbs = layer.dbs if layer is not None else {}
        if not dbs:
            return None
        low = (text or "").lower()
        dbname = next((n for n in sorted(dbs) if n.lower() in low), None)
        if dbname is None and len(dbs) == 1:
            dbname = next(iter(dbs))
        if dbname is None:
            return None
        tables = dbs[dbname].get("tables") or {}
        tname = next((t for t in sorted(tables) if t.lower() in low), None)
        if tname is None and len(tables) == 1:
            tname = next(iter(tables))
        if tname is None:
            return None
        import sqlite3
        from tools import db_tool
        conn = layer._connect(dbs[dbname]["path"])
        try:
            cur = conn.execute('SELECT * FROM "%s"'
                               % tname.replace('"', '""'))
            fields = [d[0] for d in cur.description]
            rows = [dict(zip(fields, r))
                    for r in cur.fetchmany(_export_row_cap() + 1)]
        finally:
            conn.close()
        cut = len(rows) > _export_row_cap()
        return {"kind": "db", "label": "%s.%s" % (dbname, tname),
                "record_tag": tname, "fields": fields,
                "rows": rows[:_export_row_cap()], "truncated": cut}
    def _export_source(self, text, summary=False):
        """Pick the dataset an export names: list, database or data file."""
        low = (text or "").lower()
        last = getattr(self, "_last_list", None) \
            or getattr(self, "_last_export", None)
        wants_list = bool(re.search(r"\b(?:this|the|last)\s+(?:list|result|"
                                    r"query|answer)\b|\blist\b", low))
        if (not wants_list and last and re.search(r"\b(?:that|this)\b", low)
                and not re.search(r"\b(?:file|data|records?|rows?|"
                                  r"upload\w*)\b", low)):
            # "export that as CSV" right after a table means the table; a
            # sentence that names a file or the raw data still means those
            wants_list = True
        wants_db = bool(re.search(r"\b(?:database|table|sql)\b", low))

        def as_list(exp):
            headers = list(exp.get("headers") or [])
            return {"kind": "list", "label": exp.get("title") or "last list",
                    "record_tag": "row", "fields": headers,
                    "rows": [dict(zip(headers, row))
                             for row in (exp.get("rows") or [])],
                    "headers": headers, "raw_rows": list(exp.get("rows") or [])}

        if wants_list and last:
            return as_list(last)
        if wants_db:
            src = self._db_export_source(text)
            if src:
                return src
        files = self._docs_data_files()
        if files:
            f = files[0]
            _root, record_tag, rows, fields, _issues = _data_records(f)
            # the newest upload is the subject even when it holds no rows:
            # falling through here once replayed an older file's rows under a
            # prompt that named the empty one
            if fields:
                return {"kind": "file", "label": os.path.basename(f),
                        "record_tag": record_tag, "fields": fields,
                        "rows": rows}
            return {"kind": "empty-file", "label": os.path.basename(f)}
        # a raw "all" may replay the last list only when that list was raw
        # rows; a previous aggregate is never passed off as the full data
        if last and (summary or not last.get("summary")):
            return as_list(last)
        src = self._db_export_source(text)
        if src:
            return src
        if last:
            return {"kind": "summary-only",
                    "label": last.get("title") or "the last result"}
        return None

def _export_row_cap():
    # the historical patch point is tools.docs_layer._EXPORT_MAX_ROWS
    module = sys.modules.get("tools.docs_layer")
    return getattr(module, "_EXPORT_MAX_ROWS", _EXPORT_MAX_ROWS)
