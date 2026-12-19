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

class LearnReasonMixin:
    def _decoder_split(self, left, right, whole):
        """Compound split the rules router could not see (typo'd halves).

        The rules splitter routes on keywords; a misspelt verb routes
        nowhere, the turn stays whole, and the stronger half silently
        absorbs the weaker (measured: "scheduule a meting with Ana"
        routed to nothing, so a shopping+meeting turn wrote only the
        shopping half). The decoder repairs each half on its own, so
        decode both and split only when both proposals are real
        commands for DIFFERENT tools (canonical proposals route
        cleanly). Anything else - a half the decoder also refuses, or
        same-tool halves - keeps the one-turn reading. Runs under
        _split_commands' lock: a rare abstain path, two cached decodes.
        """
        if os.environ.get("REBAR_DECODER") != "1":
            return [whole]
        try:
            import intent_decoder
        except Exception:
            return [whole]
        if not intent_decoder.available():
            return [whole]
        try:
            p1 = intent_decoder.decode(left)
            p2 = intent_decoder.decode(right)
        except Exception:
            return [whole]
        p1 = self._single_clause_prefix(p1, left)
        p2 = self._single_clause_prefix(p2, right)
        if not p1 or not p2 or p1 == "none" or p2 == "none":
            return [whole]
        t1, t2 = self.route(p1), self.route(p2)
        if isinstance(t1, dict):
            t1 = None
        if isinstance(t2, dict):
            t2 = None
        if t1 and t2 and t1 != t2:
            return [left, right]
        return [whole]
    _TRACE_WORDS = frozenset({
        "tool", "action", "step", "item", "who", "date", "time",
        "amount", "title", "value", "exclude", "create", "edit",
        "delete", "query", "shopping", "expenses", "meetings", "meds",
        "books", "facts"})
    def _conf_ok(self, env_name="REBAR_REASON_MINCONF", default=0.99):
        """Confidence floor for reason intercepts (argmax path).

        Measured separation on arm4b (2026-12-13): legitimate repairs
        decode at conf >= 0.998; the one battery precision leak
        (P188, "tell me the history...") hallucinated a canonical at
        0.984. Singles default 0.99 sits between. Compounds use a
        lower floor (REBAR_REASON_SPLIT_MINCONF, default 0.5): both
        routed halves + echo guard already constrain them, and the
        0.99 floor measurably blocked most compound intercepts
        (compound 27/55 -> 18/55) while precision stayed clean.
        """
        try:
            floor = float(os.environ.get(env_name, str(default)))
        except ValueError:
            floor = default
        if floor <= 0:
            return True
        try:
            import intent_decoder
            conf = intent_decoder.last_confidence()
        except Exception:
            return True
        return conf is None or conf >= floor
    def _trace_echo_ok(self, raw, text):
        """Process verifier: every field value IN the trace copies the
        user's words. A tail can execute correctly off a hallucinated
        trace field ("who Ravi" for user "Ana"); such traces lose the
        vote even when their tail survives the tail echo guard."""
        trace = raw.rsplit(" >> ", 1)[0] if " >> " in raw else raw
        # step numbers are structure, not values: "step 2" must not
        # fail the numeric echo rule against the user's text
        trace_clean = re.sub(r"step\s*\d+", "step", trace)
        if not self._echo_ok(trace_clean, text, extra=self._TRACE_WORDS):
            return False
        # cross-check: every field value the trace commits to must be
        # the value its own tail carries in the SAME clause (catches
        # swapped/stitched clauses that echo the text but bind the
        # wrong slot); falls back to whole-tail containment when the
        # step/clause counts do not line up
        if " >> " not in raw:
            return True
        tail = raw.rsplit(" >> ", 1)[1].lower()
        steps = trace.split(";")
        clauses = tail.split(" and ")
        for i, step in enumerate(steps):
            scope = clauses[i] if len(clauses) == len(steps) else tail
            for v in re.findall(r"\| (?:item|who|title|value) ([^|;]+)",
                                step):
                v = v.strip().lower()
                if v and v not in scope:
                    return False
        return True
    def _reason_vote(self, text):
        """Self-consistency (Wang et al. 2022): sample k traces, drop
        echo/routing failures, majority-vote the tail. Enabled by
        REBAR_REASON_SAMPLES>=2; None (argmax decode) otherwise."""
        try:
            k = int(os.environ.get("REBAR_REASON_SAMPLES", "0") or 0)
        except ValueError:
            return None
        if k < 2:
            return None
        k = min(k, 16)  # latency bound: voting is a fallback path, not a stall
        try:
            import intent_decoder
        except Exception:
            return None
        if not intent_decoder.available():
            return None
        try:
            temp = float(os.environ.get("REBAR_REASON_TEMP", "0.7"))
        except ValueError:
            temp = 0.7
        from collections import Counter
        tails = []

        def _collect(raws):
            for raw in raws:
                if " >> " not in raw:
                    continue
                tail = raw.rsplit(" >> ", 1)[1].strip()
                if not tail or tail == "none":
                    continue
                if not self._echo_ok(tail, text):
                    continue
                if not self._trace_echo_ok(raw, text):
                    continue
                tails.append(tail)

        # adaptive allocation (Snell et al.): sample in pairs until the
        # majority is decisive, cap at k - easy turns cost 3 samples,
        # contested ones spend the whole budget
        attempts = 0
        try:
            while attempts < k:
                _collect(intent_decoder.sample_decode(
                    text, k=min(2, k - attempts), temp=temp))
                attempts += 2
                if len(tails) >= 3:
                    top = Counter(tails).most_common(2)
                    if len(top) == 1 or top[0][1] - top[1][1] >= 2:
                        break
            if not tails and attempts < k:
                _collect(intent_decoder.sample_decode(
                    text, k=min(2, k - attempts), temp=temp + 0.2))
                attempts += 2
        except Exception:
            return None
        if not tails:
            return None
        return Counter(tails).most_common(1)[0][0]
    def _reason_split(self, text):
        """Whole-text reasoning attempt for compound turns (REBAR_REASON=1).

        The rules splitter cuts a compound into halves before the decoder
        sees it, which destroys exactly the context multi-step traces
        need: a dependent second clause ("mark it as bought") loses its
        binding, and a typo'd half routes nowhere. A trace-trained arm
        resolves all of that in one decode - its proposal tail is the
        compound canonical, already bound and corrected. When that tail
        is two routed commands for different tools, split INTO the
        canonical halves (the parts path then executes clean text);
        anything less falls through to the rules splitter unchanged.
        """
        if os.environ.get("REBAR_REASON") != "1" \
                or os.environ.get("REBAR_DECODER") != "1":
            return None
        try:
            import intent_decoder
        except Exception:
            return None
        if not intent_decoder.available():
            return None
        try:
            prop = intent_decoder.decode(
                text,
                constrain=os.environ.get("REBAR_CONSTRAIN_TAIL", "0") == "1")
            if prop and not self._conf_ok("REBAR_REASON_SPLIT_MINCONF", 0.5):
                return None
            voted = self._reason_vote(text)
            if voted is not None:
                prop = voted
        except Exception:
            return None
        raw_prop = prop
        prop = self._single_clause_prefix(prop, text)
        if prop and prop != "none" and " and " not in prop:
            filler_guard = prop != raw_prop
            if not filler_guard \
                    and os.environ.get("REBAR_CLAUSE_GUARD", "0") == "1":
                try:
                    import intent_decoder as _dec
                    tmpls = [t for t in _dec.battery_templates()
                             if t != "none"]
                    filler_guard = not self._text_has_real_and(
                        text.lower(), tmpls)
                except Exception:
                    filler_guard = False
            if filler_guard:
                if not self._conf_ok():
                    return None
                if not self._echo_ok(prop, text):
                    return None
                t = self.route(prop)
                if isinstance(t, dict) or not t:
                    return None
                return [prop]
        if not prop or prop == "none" or " and " not in prop:
            return None
        if not self._echo_ok(prop, text):
            return None
        left, right = prop.split(" and ", 1)
        t1, t2 = self.route(left), self.route(right)
        if isinstance(t1, dict):
            t1 = None
        if isinstance(t2, dict):
            t2 = None
        # both halves routed commands - same tool is fine here: the
        # trace already resolved bindings ("mark it" -> "mark milk"),
        # and each half is a complete canonical, unlike a fragment
        # half of one request ("add milk" + "eggs to my shopping list"
        # do not both route as complete commands)
        if t1 and t2:
            # different tools: execute the canonical halves as parts;
            # same tool (dependent bindings): keep the whole canonical
            # so the plan layer's confirm/binding semantics apply
            return [left.strip(), right.strip()] if t1 != t2 else [prop]
        return None
    @staticmethod
    def _lev_le(a, b, limit):
        """Damerau-Levenshtein (optimal string alignment) <= limit.

        Matches the production slip gates (core_py/shared.py,
        organ/hybrid.py): an adjacent transposition is ONE slip
        ("mlik" -> "milk"), where classic Levenshtein counts it two
        and would reject the commonest typo shape at the echo gate.
        """
        if abs(len(a) - len(b)) > limit:
            return False
        la, lb = len(a), len(b)
        d = [[0] * (lb + 1) for _ in range(la + 1)]
        for i in range(la + 1):
            d[i][0] = i
        for j in range(lb + 1):
            d[0][j] = j
        for i in range(1, la + 1):
            for j in range(1, lb + 1):
                cost = 0 if a[i - 1] == b[j - 1] else 1
                d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1,
                              d[i - 1][j - 1] + cost)
                if (i > 1 and j > 1 and a[i - 1] == b[j - 2]
                        and a[i - 2] == b[j - 1]):
                    d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
        return d[la][lb] <= limit
    def _echo_ok(self, tail, text, extra=frozenset()):
        """Every value token in a reasoned tail copies the user's words.

        Mirrors the fallback copy gate (numbers exact; alpha within
        edit distance 1 below six letters, 2 at or above; template
        literals exempt) so a reasoned canonical executed directly as
        a clause cannot invent values the replay path would refuse.
        """
        try:
            import intent_decoder
            tmpls = intent_decoder.battery_templates()
        except Exception:
            return False
        slots = set(re.findall(r"\{(\w+)\}", " ".join(tmpls)))
        literals = set()
        for t in tmpls:
            literals.update(w for w in re.findall(r"[a-z]+", t.lower())
                            if w not in slots)
        literals.add("none")
        literals.add("and")   # structural clause join, not a value copy
        literals.update(extra)
        text_words = re.findall(r"[a-zà-ÿ]+", text.lower())
        text_nums = set(re.findall(r"\d+(?:\.\d+)?", text))
        for tok in re.findall(r"[A-Za-zÀ-ÿ]+|\d+(?:\.\d+)?", tail):
            low = tok.lower()
            if tok[0].isdigit():
                if tok not in text_nums:
                    return False
            elif low in literals:
                continue
            elif not any(self._lev_le(low, w, 1 if len(low) < 6 else 2)
                         for w in text_words):
                return False
        return True
    _FILLER_AND_STARTS = (
        "thanks", "thank you", "i appreciate", "i really appreciate",
        "i truly appreciate", "appreciate", "hope", "when you", "whenever",
        "when i", "if that", "if you", "if possible", "no rush", "no hurry",
        "no pressure", "i know you are busy", "i know you're busy",
        "your time", "your help", "very much", "a lot", "so much",
        "patience", "really", "cheers", "sorry", "help very much",
        "all good", "no worries", "take your time", "please",
    )
    _FILLER_WORDS = frozenset((
        "thanks", "thank", "you", "a", "lot", "so", "much", "for", "all",
        "your", "kind", "help", "patience", "time", "really", "appreciate",
        "truly", "it", "very", "i", "we", "again", "in", "advance", "when",
        "whenever", "get", "the", "chance", "sorting", "this", "out", "that",
        "of", "thing", "taking", "care", "with", "no", "rush", "hurry",
        "pressure", "busy", "know", "are", "today", "works", "me", "please",
        "kindly", "if", "can", "possible", "good", "okay", "cheers", "sorry",
        "worries", "take", "soon", "too", "and", "is", "would", "be", "great",
        "appreciated", "free", "moment", "day", "going", "fine", "hope",
        "well", "second", "quick", "one", "have", "gives", "soon",
    ))
    _EXTRA_REQUEST_WORDS = frozenset((
        "check", "tell", "explain", "write", "give", "find", "get", "keep",
        "save", "note", "jot", "buy", "purchase",
    ))
    def _and_starts_request(self, right, tmpls):
        """True when the words after an 'and' begin a request clause."""
        rest = right.lower().strip()
        rest = re.sub(
            r"^(?:(?:please|kindly|also|then|just|"
            r"can you|could you|would you|and)\s+)+", "", rest)
        toks = re.findall(r"[a-zà-ÿ]+", rest)
        if not toks:
            return False
        first = toks[0]
        second = toks[1] if len(toks) > 1 else ""

        def near(word, target):
            target = target.lower()
            if word == target:
                return True
            if len(target) <= 4 or len(word) <= 4:
                return False
            return self._lev_le(word, target,
                                1 if len(target) < 6 else 2)

        for t in tmpls:
            head = t.split("{", 1)[0].strip().lower().split()
            if not head:
                continue
            if head[0] in ("what", "how", "i"):
                if len(head) > 1 and near(first, head[0]) \
                        and near(second, head[1]):
                    return True
            elif near(first, head[0]):
                return True
        for verbs in (CREATE_VERBS, DELETE_VERBS, EDIT_VERBS, QUERY_VERBS):
            for v in verbs:
                if near(first, v):
                    return True
        for v in self._EXTRA_REQUEST_WORDS:
            if near(first, v):
                return True
        return False
    def _pure_filler(self, rest):
        toks = re.findall(r"[a-zà-ÿ0-9]+", rest.lower())
        return all(t in self._FILLER_WORDS for t in toks)
    def _left_has_request(self, left, tmpls):
        """Lexical request evidence on the left of an ' and ' (no route)."""
        if not left or not left.strip():
            return False
        toks = re.findall(r"[a-zà-ÿ]+", left.lower())
        if not toks:
            return False

        def near(word, target):
            target = target.lower()
            if word == target:
                return True
            if len(target) <= 4 or len(word) <= 4:
                return False
            return self._lev_le(word, target,
                                1 if len(target) < 6 else 2)

        literals = set()
        for t in tmpls:
            literals.update(w for w in re.findall(r"[a-zà-ÿ]+", t.lower())
                            if len(w) >= 4)

        for tok in toks:
            if len(tok) >= 4:
                for lit in literals:
                    if near(tok, lit):
                        return True
            for verbs in (CREATE_VERBS, DELETE_VERBS, EDIT_VERBS,
                          QUERY_VERBS):
                for v in verbs:
                    if v.isalpha() and near(tok, v):
                        return True
            for v in self._EXTRA_REQUEST_WORDS:
                if near(tok, v):
                    return True
        for t in tmpls:
            head = t.split("{", 1)[0].strip().lower().split()
            if head and near(toks[0], head[0]):
                return True
        return False
    def _and_is_real_clause(self, right, tmpls, left=""):
        """Conservative decision on one ' and ' occurrence.

        A request starter after it is certainly a second clause. Known
        politeness continuations are filler when the text after the courtesy
        lead is pure filler; if a courtesy lead is followed by more content,
        it is a real second clause only when the left side already carries a
        request. Anything else is treated as a real clause (fail closed).
        """
        if self._and_starts_request(right, tmpls):
            return True
        low = right.lower().lstrip(" ,;:.-")
        for phrase in self._FILLER_AND_STARTS:
            if low.startswith(phrase):
                rest = low[len(phrase):]
                if not rest or rest[0] in " ,.;:!?-)":
                    if self._pure_filler(rest):
                        return False
                    return self._left_has_request(left, tmpls)
        return True
    def _text_has_real_and(self, low_text, tmpls):
        for m in re.finditer(r"\band\b", low_text):
            if self._and_is_real_clause(low_text[m.end():], tmpls,
                                        low_text[:m.start()]):
                return True
        return False
    def _find_clause_and(self, text):
        """Index of the first ' and ' that separates a real request clause."""
        try:
            import intent_decoder
            tmpls = [t for t in intent_decoder.battery_templates()
                     if t != "none"]
        except Exception:
            return text.lower().find(" and ")
        low = text.lower()
        for m in re.finditer(r" and ", low):
            if self._and_is_real_clause(low[m.end():], tmpls,
                                        low[:m.start()]):
                return m.start()
        return -1
    def _find_clause_separator(self, text):
        """First real clause separator: (index, length) or None.

        Besides ' and ', comma/semicolon/'then'/period split only when both
        sides route as complete commands, so lists, dates, decimals and
        polite commas are left whole.
        """
        try:
            import intent_decoder
            tmpls = [t for t in intent_decoder.battery_templates()
                     if t != "none"]
        except Exception:
            return None
        low = text.lower()
        candidates = []
        for m in re.finditer(r" and ", low):
            if self._and_is_real_clause(low[m.end():], tmpls,
                                        low[:m.start()]):
                candidates.append((m.start(), len(m.group(0))))
                break
        for m in re.finditer(r"(?:,|;|\bthen\b|\.)\s+", low):
            left = text[:m.start()].strip()
            right = text[m.end():].strip()
            if not left or not right:
                continue
            if not self._and_starts_request(right, tmpls):
                continue
            lt = self.route(left)
            rt = self.route(right)
            if lt is not None and not isinstance(lt, dict) \
                    and rt is not None and not isinstance(rt, dict):
                candidates.append((m.start(), len(m.group(0))))
                break
        if not candidates:
            return None
        return min(candidates)
    def _single_clause_prefix(self, prop, text):
        """Trim a hallucinated trailing clause from a single-request tail.

        The trace arm often emits the right canonical followed by a
        hallucinated second command ("add iliad ... and add iliad ...")
        on long single requests. When the user text carries no compound
        cue, walk clause boundaries from the start and accept the first
        prefix that is a complete canonical template, still contains no
        conjunction, AND passes the echo guard. Anything else keeps the
        original proposal for the normal split/abstain path. Compound
        requests (" and ", comma/semicolon/then followed by a request
        verb), negated turns and gate REBAR_SINGLE_TAIL=0 are untouched.
        """
        if os.environ.get("REBAR_SINGLE_TAIL", "1") == "0":
            return prop
        if not isinstance(prop, str) or not isinstance(text, str) \
                or " and " not in prop.lower():
            return prop
        low_text = text.lower()
        if re.search(r"\bnot\b|\bcannot\b|n't|\bnever\b", low_text):
            return prop
        try:
            import intent_decoder
            tmpls = [t for t in intent_decoder.battery_templates()
                     if t != "none"]
        except Exception:
            return prop
        if os.environ.get("REBAR_CLAUSE_GUARD", "0") == "1":
            if self._text_has_real_and(low_text, tmpls):
                return prop
        elif " and " in low_text:
            return prop
        starts = set()
        for t in tmpls:
            words = t.split("{", 1)[0].strip().lower().split()
            if words:
                starts.add(" ".join(words[:2]))
        for m in re.finditer(r"(?:[,;]|\bthen\b)\s*", low_text):
            rest = low_text[m.end():]
            rest = re.sub(r"^(?:(?:please|kindly|also|then|"
                          r"can you|could you|would you)\s+)+", "",
                          rest)
            if any(rest == s or rest.startswith(s + " ") for s in starts):
                return prop
        rx = getattr(self, "_single_clause_rx", None)
        if rx is None or rx[0] != tuple(tmpls):
            rx = (tuple(tmpls),
                  [re.compile("^" + "".join(
                      ".+?" if re.fullmatch(r"\{[a-z0-9]+\}", part)
                      else re.escape(part)
                      for part in re.split(r"(\{[a-z0-9]+\})", t)) + "$")
                   for t in tmpls])
            try:
                self._single_clause_rx = rx
            except Exception:
                pass
        segs = prop.split(" and ")
        prefix = ""
        for i, seg in enumerate(segs):
            prefix = seg if i == 0 else prefix + " and " + seg
            if i == len(segs) - 1:
                break
            p = prefix.strip()
            if " and " in p.lower():
                continue
            if any(r.match(p) for r in rx[1]) \
                    and self._echo_ok(p, text):
                return p
        return prop
    def _intent_evidence(self, text):
        """Lexical evidence this text is a (possibly misspelt) request:
        some token within one slip of a canonical-template literal.
        Fluent no-intent prose ("tell me the history of the printing
        press") has none; messy requests ("takke pasta off the lsit")
        carry several. This is what lets routed-None singles intercept
        without reopening the precision leak."""
        try:
            import intent_decoder
            tmpls = intent_decoder.battery_templates()
        except Exception:
            return False
        slots = set(re.findall(r"\{(\w+)\}", " ".join(tmpls)))
        literals = set()
        for t in tmpls:
            literals.update(w for w in re.findall(r"[a-zà-ÿ]+", t.lower())
                            if w not in slots)
        trivial = {"a", "am", "an", "as", "at", "be", "by", "do", "i",
                   "in", "is", "it", "me", "my", "no", "of", "on", "or",
                   "so", "to", "up", "we"}
        for tok in re.findall(r"[a-zà-ÿ]+", text.lower()):
            if len(tok) <= 2 or tok in trivial:
                continue
            for lit in literals:
                if len(lit) <= 2 or lit in trivial:
                    continue
                if self._lev_le(tok, lit, 1 if len(lit) < 6 else 2):
                    return True
        return False
