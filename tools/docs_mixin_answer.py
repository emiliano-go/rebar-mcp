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

from tools.docs_business import (
    _CITE_ASK_RE,
    _cite_line,
    _conversion_target,
    _join_candidates,
)

from tools.docs_business_block import (
    _business_block,
    _canonical_answer,
)

from tools.docs_data import (
    _data_records,
    _is_data_file,
    _record_noun,
)

from tools.docs_patterns import (
    COMMAND_QUESTION_RE,
    DOCS_AVERAGE_RE,
    DOCS_DATA_EXT,
    DOCS_SUMMARY_RE,
    HOW_WORKS_RE,
    JOIN_STOP,
    _BUSINESS_INTENT_RE,
    _DOC_CODE_LANG,
    _DOC_CODE_RE,
    _DOC_CODE_STRONG_RE,
    _DOC_CODE_TOPIC_RE,
    _DOC_LOCATOR_RE,
    _DOC_WANTED_LANG_RE,
    _DOC_WORD_RE,
    _LANG_NAME_RE,
    _PRE_RE,
    _TAG_RE,
    _docs_non_doc_intent,
    _docs_own_snippet_explanation,
    _docs_snippet_lang,
    _ledger_spend_owns,
)

class DocsAnswerMixin:
    def _docs_code_index(self):
        """The structure index of the ingested code, built once per archive.

        A question about a function, a class, an import or a call graph is a
        question about structure, and retrieval over text cannot answer it
        even when it quotes the right file. The index is keyed by the
        archive's source and file list, so a re-ingest rebuilds it and an
        unchanged archive reuses it. None when the archive holds no code.
        """
        docs = self.docs if isinstance(self.docs, dict) else None
        if not docs:
            return None
        files = tuple(docs.get("files") or ())
        if not files:
            return None
        key = (docs.get("source"), files)
        cached = getattr(self, "_code_index_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            from core_py.code_index import CodeIndex
            src = docs.get("source") or ""
            root = None
            if src and os.path.isdir(src) and all(
                    os.path.abspath(f).startswith(os.path.abspath(src) + os.sep)
                    for f in files):
                root = src
            idx = CodeIndex(files, root=root)
        except Exception as e:      # never let an index failure eat the turn
            sys.stderr.write("rebar code index failed: %s\n" % e)
            idx = None
        self._code_index_cache = (key, idx)
        return idx

    def _docs_code_example(self, text):
        """A code question over the loaded archive: answer with a real,
        cited code block instead of handing the turn to the code lane.

        Two sources, in order: a named ingested file is quoted verbatim
        (the person's own material); otherwise the best <pre> example is
        lifted out of the ranked spans and cited to its section. When
        the archive holds no example that answers the question, the
        refusal is one sentence and names the closest construct with
        its citation - never an invented snippet. Returns
        (status, value, span) or None when the turn is not a
        code-over-the-archive question, so every other turn flows
        through the normal consumer path unchanged.

        16/12/2026: the intake veto sent every question containing
        "bash"/"function"/"script" to the code lane, so a person who
        had ingested the Bash manual got silence from it.
        """
        import html as _html
        own = _docs_own_snippet_explanation(text)
        if own is not None:
            return own
        # structure questions (symbol, import, call graph, walkthrough,
        # failure, diagram) are answered from the parsed code, not from a
        # chunk that happens to contain the word
        _idx = self._docs_code_index()
        if _idx is not None:
            got = _idx.answer(text)
            if got is not None:
                return got
        if not text or not _DOC_CODE_RE.search(text):
            return None
        if HOW_WORKS_RE.match(text):
            return None   # "how does X work" belongs to the explain path
        strong = _DOC_CODE_STRONG_RE.search(text) is not None
        if not strong and _DOC_LOCATOR_RE.search(text):
            return None   # locator question: the consumer answers the
                          # bare filename (docs_test "doc question")
        if self.docs is None:
            self._docs_reload()
            if self.docs is None:
                # An archive that failed to load is not an archive with
                # nothing in it: the recorded failure answers with its
                # reason and trace instead of falling through as no_tool.
                failed = self._docs_failure_answer("query")
                if failed is not None:
                    return failed
                return None
        try:
            _ingest, ce = self._docs_modules()
            spans = ce.ranked_spans(
                text, self.docs["L"], self.docs["ctx"], k=5)
        except Exception:
            return None
        qlow = text.lower()
        qwords = set(_DOC_WORD_RE.findall(qlow))

        def _src(tx, fname):
            # ranked_spans prepends "### <file> (text)" to the chunk, which
            # is not in the ingested document; _docs_source looks the
            # passage up by its position, so retry without the header
            s = self._docs_source(tx, fname)
            if ">" not in s and "\n" in tx:
                s2 = self._docs_source(tx.split("\n", 1)[1], fname)
                if ">" in s2:
                    return s2
            return s

        # the language the person asked for, normalized once: "py" and
        # "python" are the same request, and a request naming a language
        # must never be answered with a block in another one
        _want = _DOC_WANTED_LANG_RE.search(text or "")
        _want = _docs_snippet_lang("", _want.group(1)) if _want else ""

        def _cand_lang(fname, payload, tag=""):
            """The language of one candidate block: its fence tag when it
            has one, else what the content looks like, else the file type."""
            if tag:
                return _docs_snippet_lang(payload, tag)
            ext = os.path.splitext(str(fname))[1].lower()
            if ext == ".py":
                return "python"
            if ext in (".sh", ".bash"):
                return "bash"
            lang = _docs_snippet_lang(payload)
            if lang == "text":
                # a block with no tag and no recognizable code: the file's
                # own kind is the last honest signal (an HTML manual is a
                # shell manual, a Markdown note is prose)
                lang = _DOC_CODE_LANG.get(ext, lang)
            return lang

        # 1. a named ingested file: quote it verbatim
        for path in (self.docs.get("files") or []):
            base = os.path.basename(str(path))
            stem, ext = os.path.splitext(base)
            ext = ext.lower()
            if len(stem) < 3:
                continue
            stem_words = _DOC_WORD_RE.findall(stem.lower())
            named = stem.lower() in qlow or (
                stem_words and
                sum(1 for w in stem_words if w in qwords) >=
                max(1, -(-len(stem_words) * 3 // 5)))   # >=60% of stem
            if not named:
                continue
            if ext in (".html", ".htm", ".pdf", ".doc", ".docx", ".odt",
                       ".rtf", ".xlsx"):
                continue   # markup/binary: extraction below is the honest
                           # route for these (the manual lives here)
            if _want and _DOC_CODE_LANG.get(ext, "text") != _want:
                continue   # a text document is not the code language asked
            try:
                raw = open(path, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            raw = raw.strip()
            if not raw:
                continue
            note = "your ingested file"
            if len(raw) > 3000:
                raw = raw[:3000].rstrip()
                note = "your ingested file, first 3000 characters"
            block = "```%s\n%s\n```\n\nFrom %s (%s)." % (
                _DOC_CODE_LANG.get(ext, "text"), raw, base, note)
            return ("answer", block, [("", base)])

        # 2. lift the best example out of the WHOLE ingested archive.
        #    ranked spans chunk the corpus: a <pre> can straddle a chunk
        #    boundary and a span that merely mentions the word can supply
        #    an unrelated block, so instead scan every <pre>/fenced block
        #    in every document, keep the section heading that precedes it,
        #    and demand a query-term hit inside the block or its heading.
        # query words are scored by inverse document frequency, so words
        # the USER uses to ask ("example", "code", "give") must not compete
        # with the topic: they are rare in <pre> blocks and used to make
        # "cp example.pot es.po" answer case/trap questions. "for" is a
        # JOIN_STOP word but a construct head ("for loop"), so it stays.
        _INSTR = {"example", "examples", "code", "snippet", "snippets",
                  "give", "make", "write", "create", "get"}
        qw = [w for w in _DOC_WORD_RE.findall(qlow)
              if (w not in JOIN_STOP or w == "for")
              and w != "bash" and w not in _INSTR]

        def _hit(w, hay, toks):
            if w in hay:
                return True
            for t in toks:
                if len(w) >= 5 and t.startswith(w[:5]):
                    return True
                if len(t) >= 5 and w.startswith(t[:5]):
                    return True
            return False

        def _hits(lo, toks):
            return sum(1 for w in qw if _hit(w, lo, toks))

        top = None         # best ranked span: the refusal citation
        for tx, fname in (spans or []):
            if os.path.splitext(str(fname))[1].lower() in (".css", ".js"):
                continue
            body = tx.split("\n", 1)[1] if "\n" in tx else tx
            ss = _hits(body.lower(), _DOC_WORD_RE.findall(body.lower()))
            if top is None or ss > top[0]:
                top = (ss, tx, fname, body)

        best = None        # (score, order, text_block, fname, heading, lang)
        cands = []         # (order, text_block, fname, heading, blow, btoks,
                           #  lang)
        try:
            ctx = (self.docs or {}).get("ctx") or {}
            doc_raw = ctx.get("doc") or b""
            if isinstance(doc_raw, str):
                doc_raw = doc_raw.encode("utf-8", "ignore")
            doc = doc_raw.decode("utf-8", "ignore")
        except Exception:
            doc = ""
        if doc and qw:
            parts = []
            marks = [(m.start(), m.group(1)) for m in
                     re.finditer(r"(?m)^### (.+?) \(text\)", doc)]
            if marks:
                for i, (at, fname) in enumerate(marks):
                    end = marks[i + 1][0] if i + 1 < len(marks) else len(doc)
                    parts.append((fname.strip(), doc[at:end]))
            else:
                parts.append(("", doc))
            heading_re = re.compile(
                r"<h[1-4][^>]*>(.*?)</h[1-4]>|"
                r"^#{1,4}[ \t]+([^\n]+)", re.M | re.S)
            fence_re = re.compile(r"```(\w*)\n(.*?)```", re.S)
            order = 0
            for fname, part in parts:
                ext = os.path.splitext(fname)[1].lower()
                if ext in (".css", ".js", ".png", ".jpg", ".jpeg", ".gif",
                           ".ico", ".woff", ".woff2"):
                    continue
                events = []
                for m in heading_re.finditer(part):
                    h = _html.unescape(_TAG_RE.sub(
                        "", m.group(1) if m.group(1) is not None
                        else (m.group(2) or "")))
                    events.append((m.start(), "h", h.strip()))
                cand = []
                if ext in (".html", ".htm"):
                    for m in _PRE_RE.finditer(part):
                        payload = _html.unescape(
                            _TAG_RE.sub("", m.group(1)))
                        cand.append((m.start(), payload, ""))
                if ext in (".html", ".htm", ".md", ".txt"):
                    for m in fence_re.finditer(part):
                        cand.append((m.start(), m.group(2), m.group(1)))
                if ext in (".py", ".sh", ".bash"):
                    body = part.split("\n", 1)[1] if "\n" in part else part
                    cand.append((0, body, ""))
                events.extend((at, "b", raw) for at, raw, _tag in cand)
                events.sort(key=lambda e: e[0])
                heading = ""
                tags = {at: tag for at, _raw, tag in cand}
                for _at, kind, payload in events:
                    if kind == "h":
                        if payload:
                            heading = payload[:80]
                        continue
                    lang = _cand_lang(fname, payload, tags.get(_at, ""))
                    if _want and lang != _want:
                        continue   # never quote another language as the ask
                    order += 1
                    lines = [ln.rstrip() for ln in payload.splitlines()]
                    while lines and not lines[0].strip():
                        lines.pop(0)
                    while lines and not lines[-1].strip():
                        lines.pop()
                    text_block = "\n".join(lines)
                    if len(text_block) < 10:
                        continue
                    blow = text_block.lower()
                    cands.append((order, text_block, fname, heading, blow,
                                  _DOC_WORD_RE.findall(blow), lang))
        if _want and not any(c[6] == _want for c in cands):
            return None    # the archive has nothing in the language asked
        if cands and qw:
            # inverse-document-frequency scoring: a query word that shows
            # up in most blocks ("file", "script") says nothing about which
            # block answers the question; a rare one does
            df = {w: 0 for w in qw}
            for _o, _tb, _fn, _h, blow, btoks, _lang in cands:
                for w in qw:
                    if _hit(w, blow, btoks):
                        df[w] += 1
            weight = {w: (len(cands) + 1) / (df[w] + 1) for w in qw}
            for o, text_block, fname, heading, blow, btoks, lang in cands:
                hits = sum(weight[w] for w in qw if _hit(w, blow, btoks))
                hsum = 0.0
                if heading:
                    hlow = heading.lower()
                    htoks = _DOC_WORD_RE.findall(hlow)
                    hsum = sum(weight[w] for w in qw if _hit(w, hlow, htoks))
                if hits <= 0 and hsum <= 0:
                    continue
                score = hits + hsum
                if best is None or (score, -o) > best[:2]:
                    best = (score, -o, text_block, fname, heading, lang)
        if best is not None and (strong or best[0] >= 4.0):
            _score, _ord, text_block, fname, heading, lang = best
            lines = text_block.splitlines()
            note = ""
            if len(lines) > 25:
                text_block = "\n".join(lines[:25])
                note = " (first 25 lines)"
            src = "%s > %s" % (fname, heading) if heading else fname
            block = "```%s\n%s\n```\n\nFrom %s%s." % (
                lang, text_block, src, note)
            # the block just shown is the one a later "put that in a fenced
            # block" formats; the language travels with it
            self._last_code = (lang, text_block)
            return ("answer", block, [("", fname)])

        # 3. no example: one-sentence refusal, closest construct cited
        if not strong or not spans:
            return None
        topic = "that"
        mt = _DOC_CODE_TOPIC_RE.search(text)
        if mt and mt.group(1).strip(" .?!"):
            topic = mt.group(1).strip(" .?!")[:60]
        if top is not None and top[0] >= 1:
            _ss, tx, fname, body = top
            first = re.split(r"(?<=[.!?])\s+",
                             _TAG_RE.sub(" ", body).strip())
            first = " ".join((first[0] if first else "").split())[:240]
            return ("answer",
                    "The %s does not include a runnable example for %s — "
                    "the closest it covers is: %s From: %s." % (
                        fname, topic, first, _src(tx, fname)),
                    [(tx, fname)])
        tx, fname = spans[0]
        return ("answer",
                "Nothing in your ingested archive bears on %s, so I have "
                "no example to quote — From: %s." % (topic, _src(tx, fname)),
                [(tx, fname)])
    def _docs_data_files(self):
        """Data files newest-first: a fresh upload outranks an older copy.

        The inbox is read directly, so the file a question is about is
        found even when the archive has not been reloaded into this turn.
        """
        out, seen = [], set()
        # this turn's uploads first (newest first), then the inbox, then any
        # copy that only lives in the archive
        for _name, path in reversed(getattr(self, "_received_sources", [])
                                    or []):
            if (path not in seen
                    and _is_data_file(path)
                    and os.path.isfile(path)):
                out.append(path)
                seen.add(path)
        for _name, path in reversed(self._docs_inbox_files()):
            if (path not in seen
                    and _is_data_file(path)
                    and os.path.isfile(path)):
                out.append(path)
                seen.add(path)
        for f in ((self.docs or {}).get("files") or []):
            f = str(f)
            # the archive can hold thousands of prose pages: a text file is
            # only read as data while it is a received upload or in the
            # inbox, never by scanning every Markdown page for a table
            if (f not in seen
                    and os.path.splitext(f)[1].lower() in DOCS_DATA_EXT
                    and os.path.isfile(f)):
                out.append(f)
                seen.add(f)
        return out
    def _docs_business_answer(self, text):
        """Answer a business question from the newest uploaded data file.

        Records are parsed back from XML/CSV/JSON and from text files that
        hold a table or labelled figures, every figure is arithmetic over
        those records, money is grouped per currency, and the source file is
        cited. A metric the file lacks is a named refusal, so neither the
        databases tool nor the web can answer over data already on file.
        """
        files = self._docs_data_files()
        if not files:
            return None
        data, errors, empty = [], [], []
        for i, f in enumerate(files):
            try:
                root, record_tag, rows, fields, issues = _data_records(f)
            except Exception as e:
                if i == 0:
                    # the newest upload is the subject: a broken one is said
                    # out loud, never skipped in favour of an older file
                    return {"status": "abstain", "reason": "no_field",
                            "tool": "docs", "action": "query",
                            "detail": "%s could not be read: %s"
                                      % (os.path.basename(f), e)}
                errors.append("%s: %s" % (os.path.basename(f), e))
                continue
            if rows:
                data.append((f, record_tag, rows, fields, issues))
            else:
                if i == 0:
                    return {"status": "abstain", "reason": "no_record",
                            "tool": "docs", "action": "query",
                            "detail": "%s holds no records, so there is "
                                      "nothing to answer from."
                                      % os.path.basename(f)}
                empty.append(os.path.basename(f))
        if not data:
            if errors:
                return {"status": "abstain", "reason": "no_field",
                        "tool": "docs", "action": "query",
                        "detail": "the received data could not be read: %s"
                                  % "; ".join(errors[:3])}
            if empty:
                return {"status": "abstain", "reason": "no_record",
                        "tool": "docs", "action": "query",
                        "detail": "%s holds no records, so there is nothing "
                                  "to answer from." % empty[0]}
            return None
        return self._business_from_data(data, text)
    def _business_answer_out(self, name, rows, fields, record_tag, text,
                             block, source_cited, question=""):
        """Record the last data answer and shape the tool response."""
        self._docs_last_data = {"name": name, "records": len(rows),
                                "fields": fields,
                                "record_tag": record_tag,
                                "value": text, "question": question}
        if block is not None:
            # "export that as CSV" after a computed table means that table,
            # not every raw row of the file it was read from
            self._last_list = {"title": block.get("title") or "last answer",
                               "headers": list(block.get("headers") or []),
                               "rows": [list(r) for r in block.get("rows")
                                        or []],
                               "summary": True}
        out = {"status": "done", "tool": "docs", "action": "query",
               "value": text}
        if source_cited:
            # the answer already carries the source line; the field is for
            # the UI's citation card, and the renderer does not repeat a
            # source the text already names
            out["source"] = name
        return out
    def _business_from_data(self, data, text):
        """Answer from any of the parsed data files, newest first.

        The newest upload is the subject, so its refusal is kept as the
        answer of last resort - but it never preempts a figure an older file
        can compute (a customers list arriving after the orders must not
        turn "total sales" into a refusal). When no single file holds both
        sides of the question, files that share a key are joined and the
        merged records are tried before giving up.
        """
        refusal = None
        for i, (f, record_tag, rows, fields, issues) in enumerate(data):
            got = _business_block(os.path.basename(f), record_tag, rows,
                                  fields, text)
            if got is None:
                continue
            body, refused, block = got
            if issues:
                body += "\n\nData quality: " + " ".join(issues)
            if refused:
                if refusal is None:
                    refusal = body
                continue
            if i:
                # the answer comes from an older file than the newest
                # upload: say which one, never let it pass as the new one
                body += "\n\n" + _cite_line(os.path.basename(f), len(rows),
                                            _record_noun(record_tag,
                                                         len(rows)))
            return self._business_answer_out(
                os.path.basename(f), rows, fields, record_tag, body, block,
                bool(_CITE_ASK_RE.search(text or "")) or bool(i),
                question=text)
        for label, f, record_tag, rows, fields in _join_candidates(data):
            got = _business_block(label, record_tag, rows, fields, text)
            if got is None:
                continue
            body, refused, block = got
            if refused:
                continue
            return self._business_answer_out(
                label, rows, fields, record_tag, body, block, True,
                question=text)
        if refusal is not None:
            f = data[0][0]
            return {"status": "done", "tool": "docs", "action": "query",
                    "value": refusal, "source": os.path.basename(f),
                    "refused": True}
        return None
    def _docs_citation_answer(self, text):
        """The source of the last data answer, when the owner asks for it.

        "Where did you get that?" has no data words in it, so the business
        route cannot see it; this answers from what the previous data answer
        actually read, and stays silent when nothing was answered yet.
        """
        if not _CITE_ASK_RE.search(text or ""):
            return None
        line = self._last_data_citation()
        if not line:
            return None
        return {"status": "done", "tool": "docs", "action": "query",
                "value": line}
    def _last_data_citation(self):
        """The source line for the last data answer, or None.

        Shared by the citation request and the follow-up provenance intent
        ("source?" after a table), so both name the same file and count.
        """
        last = getattr(self, "_docs_last_data", None)
        if not last:
            return None
        noun = _record_noun(last.get("record_tag"), last["records"])
        return _cite_line(last["name"], last["records"], noun)
    def _docs_file_business(self, text):
        """Early route: a business question the received file can answer.

        Runs before record/database routing. None means no data file or no
        business shape, so the ordinary pipeline owns the turn.
        """
        if not _BUSINESS_INTENT_RE.search(text or ""):
            # "where did you get that" names no business words, so a pure
            # citation question is answered from the last data answer here;
            # a question that also asks for figures goes through the
            # business block below, which appends the source when asked
            follow = self._business_followup(text)
            if follow is not None:
                return self._docs_business_answer(follow)
            return self._docs_citation_answer(text)
        if _ledger_spend_owns(text):
            # the record layer owns the owner's own spending, even when a
            # data file is loaded; the file still answers questions about
            # itself (sales, orders, averages)
            return None
        # "compare" and "analysis" are research words, but a comparison of
        # the loaded data is business work: only a remainder that still reads
        # as research ("latest news") sends the turn to that lane.
        analysis = re.sub(r"\b(?:compare|comparison|analys[ey]|analysing)\b",
                          " ", text or "", flags=re.I)
        if (_docs_non_doc_intent(text)
                and not re.search(r"\.(?:xml|csv|json)\b", text or "", re.I)
                and _docs_non_doc_intent(analysis)):
            return None   # code/research lane owns the turn
        if self.docs is None:
            self._docs_reload()
        ans = self._docs_business_answer(text)
        if isinstance(ans, dict) and (
                ans.get("status") != "done" or ans.get("refused")):
            # A refusal from a data file that the question did not name must
            # not swallow a text answer: "how much did the workshop and venue
            # cost" matched an unrelated old orders XML in the inbox and
            # refused for a missing cost field, while the ingested notes
            # answer $42. Keep the refusal only when the turn actually names
            # a loaded data file (or an explicit data extension).
            low = (text or "").lower()
            names = [os.path.basename(f).lower()
                     for f in self._docs_data_files()]
            named = any(name and name in low for name in names) or bool(
                re.search(r"\.(?:xml|csv|json)\b", low))
            if not named:
                return None
        return ans
    def _business_followup(self, text):
        """A short follow-up rewritten onto the last business question.

        "and in EUR?", "now by region" and "top products?" carry no business
        noun of their own, so the previous question supplies the metric.
        None means the sentence does not lean on the last answer.
        """
        last = getattr(self, "_docs_last_data", None) or {}
        prev = last.get("question") or ""
        if not prev:
            return None
        t = (text or "").strip().rstrip("?.!").strip().lower()
        lead = r"^(?:and\s+|now\s+|also\s+|what\s+about\s+|what\s+of\s+)*"
        m = re.match(lead + r"(?:in|to)\s+(.+)$", t)
        if m and _conversion_target("in " + m.group(1)):
            base = re.sub(r"\b(?:in|to)\s+[a-z$\u20ac\u00a3\u00a5]{1,12}"
                          r"(?:\s+[a-z]+){0,2}\s*$", "", prev, flags=re.I)
            return ("%s in %s" % (base, m.group(1))).strip()
        m = re.match(lead + r"(?:by|per|grouped\s+by|for\s+each)\s+(.+)$", t)
        if m:
            return "%s by %s" % (prev, m.group(1))
        m = re.match(lead + r"(?:the\s+)?(top|best|highest)\s+(.+)$", t)
        if m:
            return "%s %s" % (m.group(1), m.group(2))
        return None
    def _docs_numeric_answer(self, text):
        """Answer an average question from a structured file in the archive.

        The archive holds the uploaded XML as text, but "average sale" shares
        no word with the tags, so retrieval abstains and (with auto-web on)
        the turn leaves for the open web. Parsing the records back gives the
        figure deterministically: field values are read per record, grouped by
        currency, and cited to the file. A question that cannot be averaged is
        a named refusal, so the web never answers over data already on file.
        """
        if not DOCS_AVERAGE_RE.search(text or ""):
            return None
        if (re.search(r"\bwhat does\b.*\bmean\b", text or "", re.I)
                and not re.search(r"\b(?:average|avg)\b", text or "", re.I)):
            return None   # "what does X mean": a definition, not a figure
        return self._docs_business_answer(text)
    def _docs_answer(self, text, depth=False, memory_only=False):
        """Consumer QA over the loaded archive. Answer/conflict -> response dict;
        abstain -> None with the reason stashed for the final no_tool note."""
        _wants_process_diagram = bool(
            re.search(r"\b(?:diagram|mermaid|graph|flowchart|chart|step\s+by\s+step)\b", text or "", re.I)
            and re.search(r"\b(?:how|explain|describe|walk|work|works|process|flow)\b", text or "", re.I)
        )
        _doc_code = None if (memory_only or _wants_process_diagram) else self._docs_code_example(text)
        if _doc_code is None and not _wants_process_diagram and _docs_non_doc_intent(text) and COMMAND_QUESTION_RE.match(text or "") is None:
            return None   # code/research lane owns this turn
        # read gate: a principal may be barred from the archive entirely
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            self._docs_note = "the access policy denies the document " \
                              "archive for this workspace"
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "query", "note": note}
        if self.docs is None:
            self._docs_reload()
            if self.docs is None:
                return None
        if not memory_only:
            numeric = self._docs_numeric_answer(text)
            if numeric is not None:
                return numeric
        _ingest, ce = self._docs_modules()
        # a trailing summary request rides on a real question: answer the
        # question, refuse the summary explicitly - silently ignoring half
        # of what was asked is not honest
        want_note = False
        q = text
        ms = DOCS_SUMMARY_RE.search(text)
        if ms:
            q = text[:ms.start()].strip(" ,;:.?!")
            if not q:
                return None      # a pure summary request: the pipeline abstains
            want_note = True
        # "how does X work" is the explain question in working clothes:
        # rewrite into the measured explain path. A family plural ("how
        # do the G series work") stays as written - the roster branch owns
        # it; a bare pronoun resolves to the last docs topic.
        mh = None if (_doc_code is not None or _wants_process_diagram) else HOW_WORKS_RE.match(q)
        if mh:
            subj = mh.group(1).strip()
            if not re.match(r"^[a-z][\s-]*(?:series|rules|family|class|"
                            r"group)s?\s*$", subj.lower()):
                if subj.lower() in ("it", "that", "this", "they", "you"):
                    subj = (self._docs_topic or "").strip()
                    if not subj:
                        return {"status": "abstain", "reason": "no_tool",
                                "detail": "work out of what? the thread of "
                                "the last question is not on record - name "
                                "the subject"}
                self._docs_topic = subj
                q = "explain %s" % subj
                depth = True
        # a possessive anaphor binds to the last what-is subject: after
        # "what is H064", "explain its architecture" is about H064, not
        # whatever the archive ranks first for "architecture" alone
        if (self._docs_topic and re.search(r"\b(?:its|it)\b", q)
                and re.search(r"\b(?:explain|describe|architecture|"
                              r"diagram|flow|pipeline|scope)\b", q)):
            tail = re.sub(r"\b(?:can|could|you|please|explain|"
                          r"describe|tell|me|about|its|it|the|of|is|"
                          r"what|how)\b", " ", q.lower())
            tail = " ".join(tail.split()).strip(" ?!.,")
            if tail:
                q = "%s %s" % (self._docs_topic, tail)
            else:
                q = "what is %s" % self._docs_topic
        try:
            if _doc_code is not None:
                status, value, span = _doc_code
            elif memory_only:
                status, value, span = ce.answer_memory(
                    q, self.docs.get("doc") or self.docs["ctx"].get("doc"))
            else:
                status, value, span = ce.answer(
                    q, self.docs["L"], self.docs["ctx"], depth=depth)
                if status == "abstain":
                    mstatus, mvalue, mspan = ce.answer_memory(
                        q, self.docs.get("doc") or self.docs["ctx"].get("doc"))
                    if mstatus == "answer":
                        status, value, span = mstatus, mvalue, mspan
                if status == "conflict" and q.lower().startswith("explain "):
                    # A concept question rephrased as "explain X" can collide
                    # with a CLI command named X (e.g. "trustsight explain").
                    # Retry as a definition; keep the conflict if that also
                    # cannot answer.
                    try:
                        alt = ce.answer(
                            "what is " + q[8:], self.docs["L"],
                            self.docs["ctx"], depth=depth)
                    except Exception:
                        alt = None
                    if alt and alt[0] == "answer":
                        status, value, span = alt
        except Exception as e:
            sys.stderr.write("rebar docs answer failed: %s\n" % e)
            self._docs_note = "docs layer error: %s" % e
            return None
        if status == "abstain" and value == "unknown question type":
            # unrouted question shape: answer extractively from retrieved
            # spans (cited) instead of surfacing the routing failure
            status, value, span = self._docs_fallback(q, ce)
        # A command question ("what does `cat` do") is a definition request:
        # the consumer does not route it, and the extractive fallback misses
        # because the manual's defining sentence does not repeat the question's
        # words. Ask the definition engine for that one name instead.
        if status == "abstain":
            m = COMMAND_QUESTION_RE.match(q)
            if m is not None:
                name = m.group(1)
                try:
                    dstatus, dvalue, dspan = ce.answer(
                        "what is %s" % name, self.docs["L"], self.docs["ctx"],
                        depth=False)
                except Exception:
                    dstatus, dvalue, dspan = "abstain", "", None
                if dstatus != "abstain" and dvalue:
                    status, value, span = "answer", dvalue, dspan
        if status == "answer" and value:
            # A definition question is about its SUBJECT. Retrieval can
            # answer on the strength of the language name alone ("python"
            # appears in unittest.md), which is no evidence that the
            # document defines "zorblax". Require one content word of the
            # subject in the cited material; otherwise the definition path
            # (organ) keeps the turn and gives its honest refusal.
            try:
                from organ.consumer.consumer_answer import definition_subject
            except Exception:
                definition_subject = None
            _subj = definition_subject(q) if definition_subject else None
            if _subj:
                _sw = [w for w in re.findall(r"[a-z0-9]{3,}", _subj.lower())
                       if w not in JOIN_STOP
                       and not _LANG_NAME_RE.fullmatch(w)]
                if _sw:
                    _hay = " ".join((
                        str(value), str(span),
                        str(self.docs.get("source") or ""))).lower()
                    _htoks = re.findall(r"[a-z0-9]{3,}", _hay)

                    def _ident(w):
                        # Q12 and Q012 are the same identifier: the archive
                        # pads, the person does not (or the other way round)
                        return re.sub(r"(?<=[a-z])0+(\d)", r"\1", w)

                    def _shares(w):
                        nw = _ident(w)
                        if w in _hay or nw in _hay:
                            return True
                        return any(
                            _ident(t) == nw
                            or (len(w) >= 5 and (t.startswith(w[:5])
                                                 or w.startswith(t[:5])))
                            for t in _htoks)

                    if not any(_shares(w) for w in _sw):
                        status = "abstain"
                        value, span = "no subject match", None
        # Fused-answer policy (organ/fused_answer.py in the rebar checkout):
        # the answer is checked against the archive's typed ledger fields and
        # the cited span before it leaves the server. It can refuse an answer
        # whose shape the question did not ask for, or render the grounded
        # value canonically; it never looks one up. Its core modes
        # (verify,render,trace) are mandatory and cannot be switched off;
        # REBAR_FUSION_ANSWER only adds optional modes.
        _fused_trace = None
        _docs_status = status
        try:
            from organ import fused_answer as _fused_answer
            _span_text = ""
            if isinstance(span, (tuple, list)) and span:
                _span_text = str(span[0] or "")
            _decision = _fused_answer.decide(
                q, status, value if status == "answer" else "",
                self.docs, span_text=_span_text, user=self.user)
            status, value = _decision.status, _decision.value
            _fused_trace = _decision.trace or None
        except Exception as _why:
            sys.stderr.write("rebar fused answer failed: %s\n" % _why)
            # The only remaining fallback is an error: keep the consumer's
            # answer, but name the failure in the trace instead of leaving
            # the turn looking as if the policy had run and passed.
            _fused_trace = {"verdict": "unavailable",
                            "reason": str(_why)[:200]}
        # The policy can only refuse an answer the consumer produced. When it
        # did, the refusal is the docs layer's own verdict and has to travel
        # back structured - with its trace - instead of falling through as a
        # bare None that loses the reason and the field evidence.
        _fused_refused = status == "abstain" and _docs_status == "answer"
        if status == "abstain" and not memory_only and "code" in q.lower():
            # A code question reaches this layer only because no record tool
            # matched it, and the archive is prose: quoting a manual passage
            # as the answer pretends the passage is the code asked for. The
            # pipeline's code lane owns these turns, so the layer hands the
            # turn back instead of letting the archive overrule it.
            self._docs_note = None
            return None
        if status == "abstain":
            self._docs_note = value
            # a list request ("list all Z series rules") is unambiguous - the
            # docs layer owns it; falling through to a "list" keyword of the
            # shopping tool would answer the wrong question
            # q_list lives in consumer_answer; the flat import path (this
            # layer imports consumer_extract as a bare module) does not
            # re-export it, so resolve it from either module instead of
            # silently dropping every list request to the tool layer
            q_list = getattr(ce, "q_list", None)
            if q_list is None:
                try:
                    from organ.consumer.consumer_answer import q_list
                except Exception:
                    q_list = None
            try:
                if q_list and q_list(q):
                    out = {"status": "abstain", "reason": "no_tool",
                           "detail": "documents say: %s" % value}
                    if _fused_trace:
                        out["fused_answer"] = _fused_trace
                    return out
            except Exception:
                pass
            if _fused_refused:
                return {"status": "abstain", "reason": "fused_answer",
                        "tool": "docs", "action": "query",
                        "detail": value,
                        "fused_answer": _fused_trace or {}}
            return None
        if isinstance(span, tuple):
            src = self._docs_source(span[0], span[1])
        elif isinstance(span, list):
            src = [self._docs_source(s[0], s[1]) if isinstance(s, tuple)
                   else s for s in span]
        else:
            src = None
        self._docs_note = None
        self._docs_last = q      # a bare depth follow-up re-asks this
        # the topic is STICKY: "explain X" or a diagram answer keeps the
        # last what-is subject alive for "how does it work" / "diagram it"
        mt = re.match(r"what (?:is|are|was|were) (.+?)(?:\s*\?|$)", q, re.I)
        if mt:
            self._docs_topic = mt.group(1).strip()
        self.docs_cta = None
        # record every ident this question touched as shown: a later ask-back
        # proposing one of them is a loop, and gets stripped from the answer.
        # the SAME repair the model applies to the question ("R 104" -> R104)
        # must apply here, or a spaced ident records nothing and the loop
        # breaker goes blind
        nq = " ".join(q.split())
        nq = re.sub(r"\b([A-Z])[\s\-\.]{1,2}(\d{1,4})\b", r"\1\2", nq)
        for idt in re.findall(r"\b[A-Za-z]+\d+[A-Za-z0-9]*\b", nq):
            low = idt.lower()
            if low not in self.docs_shown:
                self.docs_shown.append(low)
        if len(self.docs_shown) > 24:
            self.docs_shown = self.docs_shown[-24:]
        mc = re.search(r"Want to know about \*{0,2}([A-Za-z][A-Za-z0-9]*)\*{0,2}\?\s*$",
                       value or "")
        if mc:
            cta = mc.group(1)
            if cta.lower() in self.docs_shown:
                # the ask-back must not loop back to a term this session
                # already showed (R104 -> R099 -> R104)
                value = value[:mc.start()].rstrip(" \n")
            else:
                # a follow-up ("yes") resolves to this question
                self.docs_cta = cta
        # THE ANSWER BOUNDARY.  Everything below composes onto the answer:
        # a summary refusal, the knowledge join.  Render the consumer's
        # value canonically first, so an annotation can never become part of
        # the answer it annotates.  The CTA was read above, while it was
        # still in the value.
        value = _canonical_answer(value)
        note = None
        if want_note:
            note = ("I don't write summaries - this is the grounded "
                    "extract from the archive.")
        # the knowledge join: what the user personally put on record rides
        # along with the document answer, cited - never mixed into it.  It
        # is an annotation, so it travels in `note`, not in `value`.
        try:
            join = self._docs_join(q, value)
            if join:
                note = join if not note else note + "\n" + join
        except Exception as e:
            sys.stderr.write("rebar docs join failed: %s\n" % e)
        # keep the passages this answer was built from, exactly as retrieved:
        # the span text with the file/section its citation names, and nothing
        # the answer did not actually show
        _spans = (span if isinstance(span, list)
                  else [span] if isinstance(span, tuple) else [])
        try:
            import cited_material as _cited
            _srcs = (src if isinstance(src, list)
                     else [src] if src else [])
            _pairs, _cites = [], []
            for _i, _s in enumerate(_spans):
                if isinstance(_s, tuple) and len(_s) >= 2:
                    _pairs.append((_s[0], _s[1], "",
                                   self._span_evidence(_s) or {}))
                    _cites.append(_srcs[_i] if _i < len(_srcs) else "")
            _cited.note_archive(q, _pairs, _cites, answer_text=value)
        except Exception:
            pass
        out = {"status": "done" if status == "answer" else "conflict",
               "tool": "docs", "action": "query", "value": value,
               "source": src}
        if _fused_trace:
            out["fused_answer"] = _fused_trace
        # exact retrieved passage(s) behind the citation: the organ hit keeps
        # doc_id/version/start/end/section and the section text, so a verifier
        # reads the real source instead of reconstructing it from the folder.
        _evidence = self._docs_evidence(q, ce, _spans, src)
        if _evidence:
            out["source_text"] = _evidence[0]["text"]
            out["evidence"] = _evidence
        if note:
            out["note"] = note
        return out
