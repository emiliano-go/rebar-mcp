"""Learn Cmd (ToolCtl mixin)."""
import copy
import json
import os
import re

from core_py.shared import (CREATE_VERBS, DELETE_VERBS, EDIT_VERBS,
                     QUANTITY_RX, QUERY_VERBS, _ABSENT, _noun_rx, _now_iso,
                     pure_confirm, pure_decline)
from core_py import rebar_access# noqa: F401

from core_py.shared import (HOSTILE_RE, LEARN_DECLINE, NO_STOCK_ADVICE, SECRET_RE, _verb_hit, _vocabulary, aggregate_plan, names_the_store, qualifier_word, subject_word)
from organ import grounding

from tools import evidence_digest


LEARN_TEACH_QUOTED_RE = re.compile(
    r'^"([^"]{2,60})"\s+(?:means|is)\s+(.{2,60})[.?!]*$', re.I)


LEARN_MEANS_RE = re.compile(
    r"^(.{2,60}?)\s+means\s+(?:the\s+|called\s+|aka\s+)?(.{2,60})[.?!]*$", re.I)


LEARN_QUERY_RE = re.compile(
    r"^what does (.{2,60}?) mean\b[?.!]*$", re.I)


LEARN_LIST_RE = re.compile(
    r"^(?:list|show)\s+(?:my\s+)?(?:aliases|learned|teachings)\b", re.I)


# A comma followed by an explicit request verb starts a second request. The
# verb is what makes it safe: "add milk, eggs and bread" is still one list of
# items, while "add milk, remove eggs" is two requests and used to be read as
# one delete, which removed the milk. Longest verb first so "how much" wins
# over "how".
_COMPOUND_COMMA_RE = re.compile(
    r",\s+(?=(?:%s)\b)" % "|".join(
        re.escape(v) for v in sorted(
            set(CREATE_VERBS + DELETE_VERBS + EDIT_VERBS + QUERY_VERBS),
            key=len, reverse=True)),
    re.I)

# A half that opens with one of these is a fronted context phrase, not a
# request: "to my shopping list, add milk" and "with Ana at 2pm, schedule a
# meeting" modify the request that follows. Routing alone sees a tool in them
# (and "list" even reads as a query verb), so the splitter has to look at the
# shape, not the score.
_CONTEXT_LEAD_RE = re.compile(
    r"^(?:to|with|for|on|in|at|from|about|by|of|regarding|as for|"
    r"when|after|before|during|under|over)\b", re.I)


LEARN_FORGET_RE = re.compile(
    r'^forget (?:the\s+)?alias (?:for\s+)?["\']?(.{2,60}?)["\']?[?.!]*$', re.I)

# Same intent across the inflections the strict pattern misses ("what did we
# just talk about"): the strict one keeps owning the canonical phrasings.
_LEARN_SESSION_GATE = re.compile(
    r"^(?:what did |what have )(?:we|i|you)(?: just)?(?: talk| talked| discuss|"
    r" discussed| say| said| ask| asked)(?: about)?\b", re.I)

LEARN_SESSION_RE = re.compile(
    r"^(?:what did i (?:just )?say|what did i ask|what did we (?:just )?"
    r"(?:talk about|discuss|say)|what have we (?:talked about|discussed|said)|"
    r"session context|(?:what did )?we (?:just )?(?:talked|discussed) about|what did you just say|"
    r"what was (?:the )?last thing(?: i said)?|chat history)\b[?.!]*$",
    re.I)


PAST_RE = re.compile(
    r"\b(?:what|which)\s+(?:was|were)\b.*\bbefore\b"
    r"|\bwhat\s+did\b.*\buse[ds]?\s+to\s+be\b"
    r"|\bwhat\s+used\s+to\s+be\b"
    r"|\b(?:what|which)\s+(?:was|were)\b.*\bprevious(?:ly)?\b")


# The language word may sit between "this" and "code": "explain this python
# code: ..." is the same request as "explain this code: ...".
EXPLAIN_CODE_RE = re.compile(
    r"^\s*explain\s+(?:me\s+)?(?:this\s+|the\s+)?"
    r"(?:(?:python|bash|shell|sh|javascript|js|ruby|perl|java|rust|go|"
    r"c|c\+\+)\s+)?"
    r"(?:code|snippet|script|program|function|loop)\b\s*:?\s*(.*)$",
    re.I | re.S)

# "put the code in a fenced block tagged python" is a formatting instruction
# about the code already in the conversation, not a request for new code.
FORMAT_CODE_RE = re.compile(
    r"^\s*(?:put|wrap|format|render|show)\s+(?:the|that|this|my)?\s*"
    r"code\b[^.]{0,40}?\b(?:fenced|fence|code\s+block|block)\b"
    r"(?:[^.]{0,20}?\b(?:tagged|as|in|with)\s+"
    r"(python|bash|sh|shell|javascript|js|text))?\s*[.!?]*\s*$", re.I)

# A snippet that is already fenced is quoted as it is: wrapping it again
# produced a block inside a block (```` ```python ```` around ```` ```python ````).
_FENCE_RE = re.compile(r"^```(\w*)\n(.*?)```\s*$", re.S)

class LearnMiscMixin:
    def _project(self, tool, rec):
        """What an answer states about a record, and nothing else.

        The comparison has to be on the fields an answer actually states. A
        record also carries bookkeeping that never reaches the person (its
        derived relations, the window rows), and holding an answer to those
        would turn a harmless metadata change into a refusal.
        """
        keys = set((self.tools.get(tool) or {}).get("fields") or {})
        keys.update(("title", "item", "value"))
        out = {}
        for key in sorted(keys):
            if key in rec:
                out[key] = json.dumps(rec[key], sort_keys=True, default=str)
        return out
    def _digest(self, tool, rec):
        """A fingerprint of one cited record, computable outside REBAR.

        Anyone holding the answer can read the archive and recompute this,
        which is what makes the claim checkable rather than merely confident.
        `verify_answer.py` does exactly that, sharing no code with this method.

        The encoding is `rebar-evidence-v2` (tools/evidence_digest.py): the
        whole stored record, canonically, not the registry-declared
        projection.  The projection said nothing about a field the registry
        never declared, so such a field could change after the citation
        without invalidating it.  `rec` must be the record as the archive
        stores it, which is what the verifier reads again.
        """
        return evidence_digest.digest_of(tool, rec)
    def _is_past(self, text):
        """Whether the question asks what a value used to be."""
        return bool(PAST_RE.search((text or "").lower()))
    def _past_rows(self, rows):
        """The earlier values in an answered query, with the window each held.

        The store keeps every replaced value with the window it was true, and
        until now a past-tense question was planned as an ordinary query: it
        answered with today's value and let the history ride along in the
        payload. That is the shape a person cannot use, because they asked what
        it was and were told what it is now.

        The rows returned here are a reading of `was`, not a rewrite of the
        record: the answer keeps the real records alongside, so its citations
        stay recomputable from the archive. An empty list means the question was
        about the past and nothing has replaced the value yet.
        """
        out = []
        for rec in rows or []:
            was = rec.get("was") or []
            if not was:
                continue
            last = was[-1] or {}
            changed = last.get("changed") or {}
            if "value" not in changed:
                continue
            out.append({"id": str(rec.get("id")),
                        "title": rec.get("title") or rec.get("item"),
                        "was": changed.get("value"),
                        "now": rec.get("value"),
                        "since": last.get("valid_from"),
                        "at": last.get("at")})
        return out
    def _refuse_unverifiable(self, result, why):
        """An answer nobody can check is not an answer."""
        return {"status": "abstain", "reason": "verify_failed",
                "tool": result.get("tool"),
                "note": ("I will not answer that: %s. Ask me again, or tell me "
                         "once more so I can store it." % why)}
    def _verify_mirror(self, result, answered):
        """Re-read a mirror answer from the mirror.

        A record that came from Totem cannot be checked against the archive,
        which never held it: the archive is the wrong witness, and using it
        refused every mirror answer, turning a remembered fact into "I won't
        answer that". The witness for a mirror claim is the mirror, so each
        memory is read back and its value compared, and a memory the mirror no
        longer holds, or now holds differently, is refused rather than repeated.
        """
        c = self._totem()
        if c is None:
            return self._refuse_unverifiable(
                result, "the mirror is not reachable now")
        for rec in answered:
            mid = str(rec.get("id", "")).split("totem:", 1)[-1]
            topic = str(rec.get("title") or "")
            try:
                hits = c.memory_search(
                    topic, tags=["rebar", "fact", "user:" + self.user],
                    limit=10, require_all_tags=True)
            except Exception:
                return self._refuse_unverifiable(
                    result, "the mirror could not be read back")
            same = [h for h in hits if str(h.get("id")) == mid]
            if not same:
                return self._refuse_unverifiable(
                    result, "the mirror no longer holds that memory")
            meta = same[0].get("metadata") or {}
            if str(meta.get("value")) != str(rec.get("value")):
                return self._refuse_unverifiable(
                    result, "the mirror holds a different value now")
        return result
    def _verify(self, result):
        """Re-derive the answer from the store before it is allowed out.

        A citation says which record answered, which only shows where the
        answer claims to come from. This reads the archive off disk again,
        after the answer was built, and compares what the person is about to be
        told with what the file holds now.

        The value is in the second pass being separate: a concurrent turn may
        have moved the record, and a read path may produce something the file
        cannot reproduce. Either way the answer is refused rather than shipped.
        A wrong answer that cites itself is worse than a refusal, because the
        citation makes it look checked.

        The refusal drops the values. Handing back the records it just declined
        to stand behind would be the same mistake in a different shape.
        """
        if not isinstance(result, dict) or result.get("status") != "done":
            return result
        if "evidence" in result:
            return result
        if result.get("tool") == "learn" \
                and result.get("action") == "session_context":
            # A recap is the answer: naming the store, the session and the
            # number of turns read is the provenance for a conversation
            # nobody can recompute from an archive.
            result.setdefault("evidence", {
                "source": "session log",
                "store": ".rebar/session_context.json",
                "session": result.get("session") or "most recent",
                "verified": "stored"})
            return result
        tool = result.get("tool")
        answered = result.get("records")
        if not isinstance(tool, str) or not isinstance(answered, list):
            return result
        if not answered or tool not in self.tools:
            return result
        if all(isinstance(r, dict) and r.get("source") == "totem"
               for r in answered):
            return self._verify_mirror(result, answered)
        try:
            fresh = {str(r.get("id")): r for r in self._read(tool)}
        except (OSError, ValueError):
            return self._refuse_unverifiable(
                result, "the archive could not be read back")
        for rec in answered:
            if not isinstance(rec, dict):
                continue
            rid = rec.get("id")
            now = fresh.get(str(rid)) if rid else None
            if now is None:
                # a row written by hand may carry no id. It can still be
                # verified on what it states, so it is not refused for missing
                # bookkeeping, and it is not accepted on a match of many.
                want = self._project(tool, rec)
                same = [r for r in fresh.values()
                        if self._project(tool, r) == want]
                if len(same) == 1:
                    now = same[0]
            if now is None:
                return self._refuse_unverifiable(
                    result, "the record behind this is no longer stored")
            before = self._project(tool, rec)
            after = self._project(tool, now)
            if before != after:
                moved = sorted(k for k in set(before) | set(after)
                               if before.get(k) != after.get(k))
                return self._refuse_unverifiable(
                    result, "the record changed while I was answering (%s)"
                    % ", ".join(moved))
        return result
    def _with_evidence(self, result):
        """Every answer about the person's records says where it came from.

        A value without provenance cannot be told apart from a guess, which is
        the one failure this product cannot afford. An answer that came from a
        store names the tool, the archive, the record, the window the value was
        true for and the fact that a store rather than a model produced it. An
        abstention carries no evidence at all: there is nothing to cite, and
        inventing a citation would be worse than the abstention it decorates.
        """
        if not isinstance(result, dict) or result.get("status") != "done":
            return result
        if "evidence" in result:
            return result
        tool = result.get("tool")
        recs = result.get("records")
        if not isinstance(tool, str) or not isinstance(recs, list) or not recs:
            return result
        spec = self.tools.get(tool) or {}
        archive = spec.get("archive")
        if not archive:
            return result
        cites = []
        for rec in recs[:6]:
            if not isinstance(rec, dict):
                continue
            if rec.get("source") == "totem":
                # a mirror record is cited by the memory it came from: the
                # archive never held it, so a digest over it would be a
                # citation nobody can reproduce from the file
                cites.append({"source": "totem",
                              "memory": str(rec.get("id", "")).split(
                                  "totem:", 1)[-1],
                              "title": rec.get("title"),
                              "value": rec.get("value")})
                continue
            cite = {"tool": tool, "archive": archive, "id": rec.get("id"),
                    "title": rec.get("title") or rec.get("item"),
                    "verified": "stored"}
            # A record written before the store kept windows has no known
            # start, and reading one off a file timestamp would be exactly the
            # fabrication this field exists to prevent, so it says unknown.
            cite["since"] = rec.get("valid_from") or "unknown"
            if rec.get("source"):
                cite["source"] = rec["source"]
            cite["digest"] = self._digest(tool, rec)
            cites.append(cite)
        if cites:
            result["evidence"] = cites
        return result
    def _grammar_tokens(self):
        """Registry vocabulary: tool names, their verbs, field names and
        anchored field anchors. These are GRAMMAR, not values - a canonical
        rephrasing into a tool's own grammar ('base_currency JPY') must not
        be blocked by the copy gate; slot VALUES and numbers stay strict."""
        if self._gram_cache is None:
            toks = set()
            tools = (self.registry.get("tools")
                     if isinstance(self.registry, dict)
                     and "tools" in self.registry else self.registry)
            if isinstance(tools, dict):
                tools = tools.values()
            for t in tools:
                toks.add((t.get("name") or "").lower())
                for vv in (t.get("verbs") or {}).values():
                    toks.update(v.lower() for v in vv)
                for f, ty in (t.get("fields") or {}).items():
                    toks.add(f.lower())
                    if "@" in ty:
                        toks.add(ty.split("@")[1].lower())
            # Canonical template literals (e.g. "reading list") are grammar
            # words, never slot values.  They may appear in a decoder
            # proposal even when the registry's own phrasing sits elsewhere.
            try:
                import intent_decoder
                tmpls = intent_decoder.battery_templates() or []
            except Exception:
                tmpls = []
            for template in tmpls:
                literal = re.sub(r"\{[^}]*\}", " ", str(template).lower())
                for word in re.findall(r"[a-z0-9]+", literal):
                    if len(word) >= 2:
                        toks.add(word)
            # The canonical verb vocabulary ("add", "remember", "mark",
            # ...) and the WORD tokens of every grammar phrase: a
            # canonical renders "shopping list" as two words, so each word
            # must be exempt on its own. Verbs and name words are
            # structural grammar; slot VALUES and numbers stay strict.
            for v in (CREATE_VERBS + EDIT_VERBS + DELETE_VERBS
                      + QUERY_VERBS):
                toks.update(v.lower().split())
            for s in list(toks):
                for w in re.split(r"[^a-z0-9]+", s):
                    if len(w) >= 3:
                        toks.add(w)
            self._gram_cache = toks
        return self._gram_cache
    def _copy_ok(self, orig, prop):
        """The decoder repairs PHRASING, it never invents values. Numbers
        must recur verbatim (a digit bleed like 25 -> 225 is a fabricated
        value, never a repair). Alpha tokens must occur in the original
        within edit distance 1 - 2 for words of 6+ letters (double typos
        like remebmer -> remember are still recognisable copies, short
        slot values like a name are not). Registry grammar (tool names,
        verbs, field anchors) is exempt: canonicals are rephrasings into
        the tool's own grammar, and anchors name slots, not values."""
        otoks = set(re.findall(r"[a-z0-9:/]+", orig.lower()))
        gram = self._grammar_tokens()
        for p in re.findall(r"[a-z0-9:/]+", prop.lower()):
            if p in self._COPY_STOP or p in otoks or p in gram:
                continue
            if any(ch.isdigit() for ch in p):
                return False     # a number not in the original is invented
            reach = 2 if len(p) >= 6 else 1
            if any(grounding.close_within(p, o, reach) for o in otoks):
                continue
            return False
        # The other direction: a repair may substitute a word, never drop one.
        # "add olive coil" repaired to "add oil" quietly loses "olive", and a
        # request answered with a word removed is a narrower request than the
        # one that was made. A word that survives as a near-miss is a repaired
        # typo, which is the whole point of the decoder; a word that simply
        # vanishes is the decoder editing the ask.
        ptoks = set(re.findall(r"[a-z0-9:/]+", prop.lower()))
        # a word is allowed to survive as a repair: "sped" against "spend" is
        # grammar misspelt, treated exactly like a value misspelt. The stop set
        # and the learned phrasing words are the two halves of "this word was
        # carrying the phrasing, not a value" - the seed and the feedback.
        keep = ptoks | gram | self._COPY_STOP | self._phrasing_keep()
        for o in otoks:
            if o in keep:
                continue
            if any(ch.isdigit() for ch in o):
                return False     # a dropped quantity changes the ask
            reach = 2 if len(o) >= 6 else 1
            if any(grounding.close_within(o, k, reach) for k in keep):
                continue
            if self._phrasing_drop_ok(orig, o):
                continue
            return False
        return True
    def _phrasing_drop_ok(self, orig, token):
        """Dropped temporal phrasing is allowed only in fixed collocations.

        "queue ... for later" and "get ... next time" use later/next as
        filler, while "next Friday" or a bare time is a value the copy gate
        must keep strict.  A near-match typo of the collocation word counts
        (laer / nexxt).
        """
        tok = (token or "").lower()
        low = (orig or "").lower()
        if (self._edit_within(tok, "later", 1)
                or self._swap_within(tok, "later")) \
                and re.search(r"\bfor\s+%s\b" % re.escape(tok), low):
            return True
        if (self._edit_within(tok, "next", 1)
                or self._swap_within(tok, "next")) \
                and re.search(r"\b%s\s+time\b" % re.escape(tok), low):
            return True
        return False
    @staticmethod
    def _swap_within(a, b):
        """Adjacent transposition (waht -> what, sepnt -> spent): the classic
        finger slip. Counts as a copy for gate purposes."""
        return grounding.swap_within(a, b)
    @staticmethod
    def _edit_within(a, b, k):
        """true when a and b are within k insert/delete/substitute ops."""
        return grounding.edit_within(a, b, k)
    def _slot_fill(self, tool, text, fields):
        """Trained slot extractor: copy-only span fills for anchored
        fields the deterministic parsers missed. Fires only for
        call-style specs (the caller gates on t["verbs"]) and only when
        REBAR_SLOT=1. A span binds to the nearest missing field whose
        ANCHOR word precedes it in the text (bench questions carry
        their anchors); fields with no anchor in the text fall back to
        declaration order, the same convention extract()'s positional
        fill uses. Spans are exact substrings of the request, so the
        tagger cannot inject a value that was not typed; any failure
        degrades to the parsed fields untouched."""
        if os.environ.get("REBAR_SLOT") != "1":
            return fields
        ftypes = self.tools[tool].get("fields", {})
        miss_n = [f for f, ty in ftypes.items()
                  if ty.startswith("number@") and f not in fields]
        miss_s = [f for f, ty in ftypes.items()
                  if ty.startswith("value@") and f not in fields]
        if not miss_n and not miss_s:
            return fields
        if not fields:
            # the extractor COMPLETES a partially-parsed call, it never
            # starts one: a request where not a single declared field
            # parsed deterministically is not evidence of a call shape,
            # and filling it would turn a wrong route into a committed
            # record. (Measured against the >=2-keyword-hits variant:
            # the borderline irrelevance questions are legitimate
            # keyword matches - a global 369-tool registry cannot see
            # the benchmark's per-question candidate sets - so that
            # gate bought zero violations and cost 5 real args.)
            return fields
        try:
            try:
                import slot_extractor
            except ImportError:
                slot_extractor = _ABSENT
            if not slot_extractor.available():
                return fields
            spans = slot_extractor.decode(text)
        except Exception:
            return fields

        # Pass 1 - anchor proximity: bench questions carry their field
        # anchors ("the base is 10 and height of 5"), so a span binds to
        # the nearest missing field whose anchor word precedes it. This
        # is what keeps junk spans out on anchored benches: a generic
        # noun with no anchor ahead of it binds to nothing. Pass 2 -
        # order-based zip for fields whose anchor never appears (SNIPS
        # utterances never say "entity_name"): the original convention.
        low = text.encode("utf-8").lower()

        def _anchor_pos(a):
            best, start = -1, 0
            ab = a.encode("utf-8")
            while True:
                i = low.find(ab, start)
                if i < 0:
                    return best
                before = chr(low[i - 1]) if i else " "
                j = i + len(ab)
                after = chr(low[j]) if j < len(low) else " "
                if not (before.isalnum() or after.isalnum()):
                    best = i
                start = i + 1

        def _bind(missing, pool):
            bound, used, left_f = {}, set(), []
            for f in missing:
                ty = ftypes[f]
                a = ty.split("@", 1)[1] if "@" in ty else ""
                p = _anchor_pos(a) if a else -1
                if p < 0:
                    left_f.append(f)
                    continue
                best_i, best_d = -1, 41
                for i, sp in enumerate(pool):
                    if i in used:
                        continue
                    d = sp[0] - p
                    if 0 <= d <= 40 and d < best_d:
                        best_i, best_d = i, d
                if best_i < 0:
                    left_f.append(f)
                else:
                    used.add(best_i)
                    bound[f] = pool[best_i][3]
            left_sp = [sp for i, sp in enumerate(pool) if i not in used]
            return bound, left_f, left_sp

        pool_n = [sp for sp in spans if sp[2] == "num"]
        pool_s = [sp for sp in spans if sp[2] == "str"]
        bn, lfn, lsn = _bind(miss_n, pool_n)
        bs2, lfs, lss = _bind(miss_s, pool_s)
        for f, v in bn.items():
            fv = float(v)
            fields[f] = int(fv) if fv == int(fv) else fv
        for f, v in bs2.items():
            if re.search(r"[,;]", v):
                # comma-values mirror the extractor-data BAD_VAL rule:
                # a comma in a copied span usually means the span ran
                # past the value into the next clause
                continue
            fields[f] = v
        for f, sp in zip(lfn, lsn):
            fv = float(sp[3])
            fields[f] = int(fv) if fv == int(fv) else fv
        for f, sp in zip(lfs, lss):
            if re.search(r"[,;]", sp[3]):
                continue
            fields[f] = sp[3]
        return fields
    def _corrections_path(self):
        return os.path.join(self.data, "intent_corrections.json")
    def _corrections_get(self):
        if getattr(self, "_corrections_cache", None) is None:
            if os.path.exists(self._corrections_path()):
                try:
                    self._corrections_cache = json.load(
                        open(self._corrections_path()))
                except ValueError:
                    self._corrections_cache = []
            else:
                self._corrections_cache = []
        return self._corrections_cache
    def _corrections_save(self):
        tmp = self._corrections_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._corrections_cache, f, indent=1)
        os.replace(tmp, self._corrections_path())
    @staticmethod
    def _same_ask(a, b):
        """Whether two turns ask the same thing, ignoring punctuation."""
        def norm(s):
            s = re.sub(r"[^a-z0-9]+", " ", (s or "").lower())
            return re.sub(r"\s+", " ", s).strip()
        return bool(norm(a)) and norm(a) == norm(b)
    def _tool_named(self, word):
        """The tool a person just named, allowing the plural they use aloud."""
        w = (word or "").strip().lower()
        for cand in (w, w + "s", w[:-1] if w.endswith("s") else ""):
            if cand and cand in self.tools:
                return cand
        return None
    def _corrected_tool(self, text):
        """The correction that already covers this question, if any.

        Two ways a correction covers a question. The same ask, word for word
        apart from noise, is the correction coming back and the plainest case.
        A question that names the same subject and asks for the same shape is
        covered too, because what the owner corrected was a topic, not a
        sentence: learning that stops at the exact wording is a lookup table
        wearing the name. The shape has to agree so a question about adding
        milk is not dragged into a spending total.
        """
        records = [e for e in reversed(self._corrections_get())
                   if e.get("kind") == "intent"
                   and e.get("tool") in self.tools]
        for e in records:
            if self._same_ask(e.get("phrase"), text):
                return e
        low = (text or "").lower()
        for e in records:
            word = (e.get("subject") or "").strip()
            if not word:
                continue
            if not re.search(r"\b%s\b" % re.escape(word), low):
                continue
            plan = aggregate_plan(low, self.tools.get(e.get("tool")) or {})
            kind = plan.get("kind") if isinstance(plan, dict) else None
            if e.get("shape") and kind != e.get("shape"):
                continue
            hit = dict(e)
            hit["via"] = "subject"
            return hit
        return None
