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

from tools.docs_patterns import (
    COMMAND_QUESTION_RE,
    DIAGRAM_ANAPHORA,
    DIAGRAM_CMD,
    JOIN_STOP,
    _docs_non_doc_intent,
)

class DocsMoreMixin:
    def _docs_fallback(self, q, ce):
        """Extractive fallback for question shapes consumer_extract does not
        route (it abstains "unknown question type", consumer_extract.py:213):
        retrieve the top spans and quote the sentences sharing content words
        with the question. Returns (status, value, span) in answer()'s
        shape, or a named abstention when retrieval yields nothing usable."""
        if getattr(ce, "ranked_spans", None) is None:
            return ("abstain",
                    "unknown question type (no retrieval path)", None)
        try:
            spans = ce.ranked_spans(q, self.docs["L"], self.docs["ctx"], k=5)
        except Exception:
            spans = []
        if not spans:
            return ("abstain",
                    "unknown question type: no document retrieved", None)
        stop = {"what", "which", "when", "where", "who", "with", "from",
                "that", "this", "about", "does", "have", "been", "were"}
        words = [w for w in re.findall(r"[a-z0-9]{4,}", q.lower())
                 if w not in stop]
        # Score every candidate sentence by how many question words it
        # shares before picking: the first span retrieved is not always the
        # one that answers ("what time does the harbour release train leave"
        # retrieved the Bash manual above the note that says it, and a lone
        # shared "time" beat four shared words). Ties keep retrieval order.
        cands = []
        for rank, span in enumerate(spans):
            tx, fname = span
            body = tx.split("\n", 1)[1] if "\n" in tx else tx
            for s in re.split(r"(?<=[.!?])\s+", body.replace("\n", " ")):
                s = s.strip()
                if not s:
                    continue
                low_s = s.lower()
                score = sum(1 for w in words if w in low_s)
                if score:
                    cands.append((score, -rank, s, span))
        cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
        picked = [c[2] for c in cands[:3]]
        used = [c[3] for c in cands[:3]]
        if not picked:
            return ("abstain",
                    "unknown question type: retrieved spans share no "
                    "sentence with the question", None)
        return ("answer", " ".join(picked)[:600], used)
    def _docs_join(self, q, value):
        """The knowledge join (plan B1, 07/12/26): relate the archive's
        answer to the user's own records - taught facts first, other
        archives and the Totem mirror to follow. Purely lexical, stage 1:
        a shared content word between the QUESTION and a record's topic
        names the relation; every attachment carries its citation; no
        match is silence, and the join NEVER edits or qualifies the
        document answer - it only appends what the user personally put
        on record. Conflict claims need semantic judgment (the pair
        scorer, B3) - a missing value in the doc text is evidence of a
        different subject far more often than of a contradiction."""
        if "facts" not in self.tools:
            return None
        qw = set(w for w in re.findall(r"[a-z0-9]{4,}", q.lower())
                 if w not in JOIN_STOP)
        lines, attached = [], set()
        if qw:
            for r in self._read("facts"):
                title = str(r.get("title", ""))
                tw = set(re.findall(r"[a-z0-9]{4,}", title.lower()))
                if not (qw & tw):
                    continue
                attached.add(title)
                lines.append("%s = %s" % (title, r.get("value")))
                if len(lines) >= 3:
                    break
        # stage 2 (plan B3): the trained pair scorer bridges same-subject
        # records whose surface vocabulary is disjoint from the question -
        # the lexical stage cannot see those. Gated by REBAR_PAIRS=1; the
        # scorer's own battery gate (pair_battery.json) demands zero wrong
        # joins on traps, and its failures fail-safe to "not related".
        if (os.environ.get("REBAR_PAIRS") == "1" and len(lines) < 3
                and value):
            try:
                try:
                    import pair_scorer
                except ImportError:
                    pair_scorer = _ABSENT
                if pair_scorer.available():
                    # the scorer's doc side is the answer's definitional
                    # first sentence - the battery's span shape - not the
                    # whole rendered answer (markdown headers stripped:
                    # the scorer was trained on clean sentences)
                    _body = "\n".join(
                        ln for ln in value.strip().splitlines()
                        if not ln.startswith("#")
                        and not ln.startswith("*from"))
                    span = re.split(r"(?<=[.!?])\s", _body.strip())[0]
                    for r in self._read("facts"):
                        title = str(r.get("title", ""))
                        if not title or title in attached:
                            continue
                        if pair_scorer.related(span, title,
                                               r.get("value")):
                            attached.add(title)
                            lines.append("%s = %s"
                                          % (title, r.get("value")))
                            if len(lines) >= 3:
                                break
            except Exception as e:  # never let the join break an answer
                sys.stderr.write("pair scorer join failed: %s\n" % e)
        if not lines:
            return None
        return "Related from your notes: " + "; ".join(lines) \
            + " (facts, your own record)"
    def _docs_diagram(self, text):
        """A diagram request over the archive: the grounded extract for the
        subject becomes a mermaid outline (topic -> its sentences). An
        anaphor tail ("make a diagram explaining it") diagrams the last
        answered topic; no topic, no match, or a thin extract is an honest
        abstain - the model never invents diagram content."""
        if _docs_non_doc_intent(text) and COMMAND_QUESTION_RE.match(text or "") is None:
            return None   # code/research lane owns this turn
        m = DIAGRAM_CMD.search(text)
        if not m:
            return None
        if self.docs is None:
            self._docs_reload()
            if self.docs is None:
                return None   # no archive: fall through to the normal pipeline
        # a code archive can diagram structure (imports, call trees) from the
        # parsed index; let _docs_answer render that instead of extracting
        # sentences from a chunk that merely mentions the subject
        _idx = self._docs_code_index()
        if _idx is not None and _idx.answer(text) is not None:
            return None
        tail = re.sub(r"[^\w\s-]", " ", m.group(1) or "").strip().lower()
        if tail in DIAGRAM_ANAPHORA:
            subject = self._docs_topic
            if subject is None:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "nothing to diagram yet - ask about "
                                  "something first, then say diagram it"}
        else:
            subject = tail
        _ing, ce = self._docs_modules()
        try:
            status, value, span = ce.answer("what is %s" % subject,
                                            self.docs["L"], self.docs["ctx"])
        except Exception as e:
            sys.stderr.write("rebar docs diagram failed: %s\n" % e)
            return None
        if status != "answer" or not span:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "documents say: no grounded extract for %s"
                              % subject}
        # the raw span text, not the model's formatted whatis answer
        # (that one carries a title line, meta and bullets - sentences of
        # THAT would be markdown fragments, not archive sentences)
        raw = span[0] if isinstance(span, tuple) else (
            span[0][0] if isinstance(span, list) and span else "")
        raw = re.sub(r"^###.*?\n", "", raw or "", flags=re.S)
        src = span[1] if isinstance(span, tuple) else (
            span[0][1] if isinstance(span, list) and span else None)
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw)
                 if len(s.strip()) > 20][:6]
        if len(sents) < 2:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "the extract for %s is a single point - the "
                              "text answer stands; a diagram would add "
                              "nothing" % subject}
        def _lbl(s):
            s = (s.replace('"', "'").replace("[", "(")
                 .replace("]", ")").replace("{", "(").replace("}", ")")
                 .replace("\n", " "))
            return (s[:58] + "...") if len(s) > 60 else s
        lines = ["flowchart TD", '  R["%s"]' % _lbl(subject)]
        for i, s in enumerate(sents, 1):
            lines.append('  R --> N%d["%s"]' % (i, _lbl(s)))
        self._docs_note = None
        return {"status": "done", "tool": "docs", "action": "diagram",
                "subject": subject, "value": "\n".join(lines), "source": src}
