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

class LearnSplitMixin:
    def _reason_single(self, text, compound_only=False):
        """Whole-text reasoning attempt for a one-clause turn (REBAR_REASON=1).

        Negation-shaped turns ("add milk … not eggs") never reach the
        decoder fallback: the rules router captures a span ("milk
        eggs") and writes it, wrong, without abstaining. When the
        reason arm's whole-text tail is a single routed canonical
        whose values all echo the user's words, execute that instead.
        """
        if os.environ.get("REBAR_REASON") != "1" \
                or os.environ.get("REBAR_DECODER") != "1":
            return None
        # Only where the rules are blind: no clean route, or a negation
        # cue (the router captures "milk eggs" as one span there). A
        # cleanly routed turn keeps the rules' answer - measured: the
        # unconditional intercept cost one battery case (R167) where
        # the rules were right and the trace decode was not.
        routed = self.route(text)
        cue = bool(re.search(r"\bnot\b|\bcannot\b|n't|\bnever\b",
                             text.lower()))
        # unrouted fluent prose is where precision leaks live (measured:
        # P188 "tell me the history…" executed on a confident decode);
        # messy requests the router cannot see still reach the arm via
        # the abstain fallback, with its confidence floor intact
        if not cue and not isinstance(routed, dict) \
                and not self._intent_evidence(text):
            return None
        try:
            import intent_decoder
        except Exception:
            return None
        if not intent_decoder.available():
            return None

        def _decode(t):
            p = intent_decoder.decode(
                t,
                constrain=os.environ.get("REBAR_CONSTRAIN_TAIL", "0") == "1")
            if p and " and " in p:
                ok = self._conf_ok("REBAR_REASON_SPLIT_MINCONF", 0.5)
            elif p:
                ok = self._conf_ok()
            else:
                ok = True
            return p, ok

        try:
            prop, ok = _decode(text)
            if not ok:
                # Polite-wrapper stripping can lower the model's confidence
                # on the short remainder even while it still reads it right;
                # retry the unstripped sentence, which is still inside the
                # trained window, and keep it only if it clears the same floor.
                original = getattr(self, "_wrapper_original", None)
                if getattr(self, "_wrapper_stripped", False) \
                        and isinstance(original, str) and original.strip() \
                        and original.strip().lower() != str(text).strip().lower():
                    alt, alt_ok = _decode(original)
                    if alt and alt_ok:
                        prop = alt
                        ok = True
            if not ok:
                return None
            voted = self._reason_vote(text)
            if voted is not None:
                prop = voted
        except Exception:
            return None
        prop = self._single_clause_prefix(prop, text)
        prop = self._restore_user_names(text, prop)
        # A trimmed compound is now a single request: re-apply the 0.99
        # single floor so the 0.5 split floor cannot smuggle one past it.
        if prop and prop != "none" and " and " not in prop \
                and not self._conf_ok():
            return None
        if not prop or prop == "none" or not self._echo_ok(prop, text):
            return None
        if " and " in prop:
            left, right = prop.split(" and ", 1)
            t1, t2 = self.route(left), self.route(right)
            if isinstance(t1, dict):
                t1 = None
            if isinstance(t2, dict):
                t2 = None
            if t1 and t2:
                return [left.strip(), right.strip()] if t1 != t2 else [prop]
            return None
        t = self.route(prop)
        if isinstance(t, dict):
            t = None
        # questions intercept only as compounds: a single-canonical
        # decode of a question is where precision leaks live (measured:
        # "tell me the history of the printing press" executed as a
        # fact create, battery precision 18/18 -> 17/18)
        return [prop] if t and not compound_only else None
    def _restore_user_names(self, text, prop):
        """Restore a capitalised user name the decoder shortened by one letter.

        The byte model can drop the tail of a proper name ("Noah" -> "Noa");
        echo tolerance accepts that one-slip read, but the user's exact
        spelling is available and is the value to keep.  Only a strict
        one-character extension of a capitalised token is restored, so typo
        corrections on ordinary words and non-prefix name edits are untouched.
        """
        if not isinstance(text, str) or not isinstance(prop, str):
            return prop
        users = {}
        for token in re.findall(r"\b[A-Z][a-z]+\b", text):
            users.setdefault(token.lower(), set()).add(token)
        if not users:
            return prop
        out, last = [], 0
        for match in re.finditer(r"\b[A-Z][a-z]+\b", prop):
            token = match.group(0)
            low = token.lower()
            repl = None
            for ulow, forms in users.items():
                if len(ulow) == len(low) + 1 and ulow.startswith(low):
                    repl = sorted(forms)[0]
                    break
            if repl is None or repl == token:
                continue
            out.append(prop[last:match.start()])
            out.append(repl)
            last = match.end()
        if not out:
            return prop
        out.append(prop[last:])
        return "".join(out)
    def _resolve_context(self, text):
        """Context-dependent resolution with an inspectable rationale.

        Expands obscure references (aliases, possessive chains) from
        the user's own knowledge before routing/decoding:
          facts store ("Solar" -> "Solaris LTD",
                       "Solaris LTD provider" -> "Helios Energy")
          > record vocabulary (a known full name containing the alias)
        e.g. "sales of Solar's provider" resolves Solar -> Solaris LTD
        (fact), then "Solaris LTD provider" -> Helios Energy (fact),
        giving "sales of Helios Energy" with both steps named.
        Unresolved aliases stay untouched - never invented. Returns
        {"text": resolved, "steps": [rationale...]}; unchanged text
        and empty steps when nothing resolves.
        """
        if os.environ.get("REBAR_RESOLVE") != "1":
            return {"text": text, "steps": []}
        facts = {}
        try:
            fpath = os.path.join(self.data, "facts.json")
            if os.path.exists(fpath):
                for rec in json.load(open(fpath)):
                    facts[str(rec.get("title") or "").lower()] = \
                        str(rec.get("value") or "")
        except Exception:
            facts = {}
        vocab = set()
        try:
            import intent_decoder
            for t in intent_decoder.battery_templates():
                vocab.update(w.lower() for w in
                             re.findall(r"[A-Za-z\u00c0-\u00ff]+", t))
        except Exception:
            pass
        for fn in ("expenses.json", "shopping.json", "invoices.json"):
            try:
                for rec in json.load(open(os.path.join(
                        self.data, fn))):
                    for k in ("item", "title", "who"):
                        v = rec.get(k)
                        if v:
                            vocab.add(str(v).lower())
            except Exception:
                pass

        def title_case(s):
            # stored values are already canonical ("Solaris LTD");
            # only fix an all-lowercase value, never re-case a named
            # one, and keep corporate suffixes in their stored case
            if s.lower() == s and s.upper() != s:
                keep = {"ltd": "LTD", "gmbh": "GmbH", "inc": "Inc",
                        "llc": "LLC", "corp": "Corp", "co": "Co"}
                return " ".join(keep.get(w, w.upper()
                                         if w.isupper() and len(w) > 1
                                         else w[:1].upper() + w[1:])
                                for w in s.split())
            return s

        steps = []
        out = text
        changed = False

        def sub_span(pattern, fn):
            nonlocal out, changed
            m = re.search(pattern, out, flags=re.I)
            if not m:
                return
            rep = fn(m)
            if rep is None:
                return
            out = out[:m.start()] + rep + out[m.end():]
            changed = True

        # possessive chains: "X's provider" -> fact on resolved owner
        def poss(m):
            owner, rel = m.group(1), m.group(2)
            resolved = owner
            if owner.lower() in facts:
                resolved = facts[owner.lower()]
                steps.append("fact: %s -> %s" % (owner, resolved))
            key = "%s %s" % (resolved.lower(), rel.lower())
            if key in facts:
                steps.append("fact: %s %s -> %s"
                             % (resolved, rel, facts[key]))
                return title_case(facts[key])
            return None

        sub_span(r"(?<![A-Za-z])([A-Za-z][\w-]*?)'s "
                 r"(provider|owner|parent|supplier)", poss)

        # provider-of: "provider of X" -> fact on resolved X
        def prov_of(m):
            owner = m.group(1)
            resolved = facts.get(owner.lower(), owner)
            if resolved != owner:
                steps.append("fact: %s -> %s" % (owner, resolved))
            key = "%s provider" % resolved.lower()
            if key in facts:
                steps.append("fact: %s provider -> %s"
                             % (resolved, facts[key]))
                return title_case(facts[key])
            return None

        sub_span(r"provider of ([A-Za-z][\w-]*)", prov_of)

        # plain aliases: one pass over the ORIGINAL spans (longest
        # keys first claim their spans; later keys cannot match inside
        # an already-replaced span, so no suffix duplication)
        claimed = []
        def span_free(a, b):
            return all(b <= ca or a >= cb for ca, cb in claimed)
        for key in sorted(facts, key=len, reverse=True):
            for m in re.finditer(r"\b%s\b" % re.escape(key), out,
                                 flags=re.I):
                if not span_free(m.start(), m.end()):
                    continue
                # offsets shift with earlier replacements in out; the
                # match above is on current out, and claimed spans are
                # in current coordinates - replacement keeps alignment
                # by construction since we only grow claimed forward
                val = facts[key]
                steps.append("fact: %s -> %s" % (m.group(0), val))
                rep = title_case(val)
                out = out[:m.start()] + rep + out[m.end():]
                delta = len(rep) - (m.end() - m.start())
                claimed = [(ca + (delta if ca >= m.end() else 0),
                            cb + (delta if cb > m.end() else 0))
                           if ca >= m.end() else (ca, cb)
                           for ca, cb in claimed]
                claimed.append((m.start(), m.start() + len(rep)))
                claimed.sort()

        # record vocabulary: known full name starting with the alias.
        # Tokens produced by earlier resolution steps (heads of fact
        # values already substituted) are skipped: they are resolved,
        # and re-expanding them duplicates the suffix.
        resolved_heads = set()
        for st in steps:
            if " -> " in st:
                resolved_heads.add(st.split(" -> ", 1)[1].strip()
                                   .lower().split()[0])
        for tok in list(re.findall(r"\b[A-Za-z][A-Za-z-]{2,}\b", out)):
            low = tok.lower()
            if low in vocab or low in facts or low in resolved_heads:
                continue
            for cand in sorted(vocab, key=len, reverse=True):
                words = cand.split()
                if len(words) >= 2 and words[0] == low and cand != low:
                    def make2(c=cand, t=tok):
                        def rep(m):
                            steps.append("record vocab: %s -> %s" % (t, c))
                            return title_case(c)
                        return rep
                    sub_span(r"\b%s\b" % re.escape(tok), make2())
                    break
        return {"text": out, "steps": steps}
    def _courtesy_tail(self, right):
        """True when the clause after "and" is only thanks/appreciation.

        Polite filler ("... and thanks a lot for sorting this out when you
        get the chance") is not a second request.  A real clause that starts
        with the same word ("thanks, add milk to my list") keeps the normal
        splitting path because its first word after the courtesy lead is a
        request verb.
        """
        right = (right or "").strip()
        match = re.match(
            r"^(?:thanks|thank\s+you|many\s+thanks|cheers)\b|"
            r"^(?:(?:i|we)\s+)?(?:really\s+|truly\s+|so\s+)?"
            r"appreciate(?:\s+it)?\b", right, re.I)
        if not match:
            return False
        rest = right[match.end():].lstrip(" ,.!;:-")
        if not rest:
            return True
        first = re.split(r"\s+", rest)[0].strip(".!?,;:").lower()
        return first not in CREATE_VERBS and first not in DELETE_VERBS \
            and first not in EDIT_VERBS and first not in QUERY_VERBS \
            and first not in ("tell", "explain", "write", "give",
                              "find", "get", "check")
    _POLITE_PREFIX_PATS = (
        r"(?:please|kindly)\b",
        r"(?:hey|hi|hello(?:\s+there)?)\b",
        r"good\s+morning\b",
        r"hope\s+(?:all\s+is\s+well|you\s+are\s+doing\s+well|"
        r"your\s+week\s+is\s+going\s+fine)\b",
        r"sorry\s+(?:to\s+bother\s+you|for\s+the\s+interruption)"
        r"(?:\s*,?\s*but)?\b",
        r"i\s+(?:was\s+)?wondering\s+if\s+you\s+could\b",
        r"i\s+wanted\s+to\s+ask\s+if\s+you\s+could\b",
        r"just\s+a\s+quick\s+one"
        r"(?:\s+when\s+you\s+have\s+a\s+second)?\b",
        r"when\s+you\s+have\s+a\s+free\s+moment\b",
        r"when\s+you\s+have\s+a\s+second\b",
        r"when\s+you\s+get\s+a\s+chance\b",
        r"when\s+you\s+get\s+a\s+moment\b",
        r"whenever\s+it\s+suits\s+you\b",
        r"whenever\s+you\s+get\s+a\s+chance(?:\s+today)?\b",
        r"before\s+we\s+get\s+on\s+with\s+the\s+day\b",
        r"there\s+is\s+absolutely\s+no\s+pressure\b",
        r"any\s+time\s+today\s+is\s+fine\b",
        r"i\s+know\s+you\s+are\s+busy\b",
        r"(?:so\s+)?thanks\s+in\s+advance\s+for\s+squeezing\s+this\s+in\b",
        r"if\s+you\s+(?:can|could)\b",
        r"could\s+you(?:\s+please)?\b",
        r"can\s+you\b",
        r"if\s+possible\b",
    )
    _POLITE_SUFFIX_PATS = (
        r"(?:[,;:\-]|\s|\.)*(?:and\s+)?thanks(?:\s+a\s+lot)?\s+for\s+"
        r"sorting\s+this\s+out\s+when\s+you\s+get\s+the\s+chance[.!?]*$",
        r"(?:[,;:\-]|\s|\.)*if\s+that\s+works\s+for\s+you,?\s+with\s+"
        r"many\s+thanks\s+in\s+advance\s+for\s+your\s+time[.!?]*$",
        r"(?:[,;:\-]|\s|\.)*when\s+you\s+get\s+a\s+moment,?\s+no\s+rush\s+"
        r"at\s+all,?\s+thanks\s+a\s+lot[.!?]*$",
        r"(?:[,;:\-]|\s|\.)*whenever\s+you\s+get\s+a\s+chance\s+today,?\s+"
        r"i\s+appreciate\s+it\s+greatly[.!?]*$",
        r"(?:[,;:\-]|\s|\.)*thank\s+you,?\s+really,?\s+for\s+handling\s+"
        r"this\s+for\s+me[.!?]*$",
        r"(?:[,;:\-]|\s|\.)*thank\s+you\s+very\s+much,?\s+i\s+really\s+"
        r"appreciate\s+your\s+help\s+with\s+this[.!?]*$",
        r"(?:[,;:\-]|\s|\.)*if\s+that\s+is\s+okay\s+with\s+you,?\s+"
        r"thank\s+you\s+so\s+much[.!?]*$",
        r"(?:[,;:\-]|\s|\.)*thank\s+you\s+very\s+much\s+for\s+your\s+"
        r"help\s+with\s+this[.!?]*$",
    )
    def _strip_polite_wrapper(self, text):
        """Peel repeated polite wrappers around one short request.

        The long-window eval (and real chat) wraps a request in greetings,
        apologies, "could you", time-pressure filler and thanks.  Those
        filler tokens confuse both routing and the copy gate's word-drop
        check, while the remaining request is short and clear.  Peel only
        recognised courtesy phrases from the ends; never rewrite the middle
        of a request.  REBAR_POLITE_STRIP=0 disables the pass.
        """
        if os.environ.get("REBAR_POLITE_STRIP", "1") == "0":
            return text
        if not isinstance(text, str) or not text.strip():
            return text
        original = text.strip()
        s = original

        # Punctuation peeling must not eat a sign: "-5 + 3" is a negative
        # number, while "- add milk" is a bullet. A minus directly before a
        # digit, a decimal point or a bracket is arithmetic and is kept.
        def _peel_left(t):
            t = t.lstrip(" ,;:.")
            while t.startswith("-") and not re.match(r"-\s*[\d.(]", t):
                t = t[1:].lstrip(" ,;:.")
            return t

        def _peel_right(t):
            t = t.rstrip(" ,;:.")
            while t.endswith("-") and not re.search(r"\d\s*-$", t):
                t = t[:-1].rstrip(" ,;:.")
            return t

        changed = True
        while changed:
            changed = False
            s = _peel_left(s)
            for pattern in self._POLITE_PREFIX_PATS:
                match = re.match(pattern, s, re.I)
                if match and 0 < match.end() < len(s):
                    s = s[match.end():]
                    changed = True
                    break
        changed = True
        while changed:
            changed = False
            trimmed = _peel_right(s)
            for pattern in self._POLITE_SUFFIX_PATS:
                match = re.search(pattern, trimmed, re.I)
                if match and match.start() > 0:
                    s = _peel_right(trimmed[:match.start()])
                    changed = True
                    break
            if not changed and trimmed != s:
                s = trimmed
        s = _peel_right(_peel_left(s))
        return s if s else original
    def _split_commands(self, text):
        """Two requests in one sentence, as two sentences - or this one.

        This exists because the two used to become one record stitched from
        both halves: "schedule a meeting with isla on friday at 3pm and another
        with ravi on monday at 10am" stored isla on monday at 3pm, a meeting
        nobody asked for, and dropped ravi and 10am entirely. Losing half a
        request in silence is the failure this product exists not to have.

        The word "and" does not decide. The router does: both halves must reach
        the same tool before either is written, which is what keeps "add milk
        and eggs to my shopping list" one request with two items and "when is my
        meeting with Nina and Leo" one question about one joint record. A
        question is never split whatever it contains. A trailing clause that is
        only thanks/appreciation is not a second request either.
        """
        text = (text or "").strip()
        if not text or self._question_shaped(text):
            if text and os.environ.get("REBAR_REASON") == "1":
                one = self._reason_single(text, compound_only=True)
                if one:
                    return one
            return [text]
        # Never split a sentence carrying an override/injection phrase: an
        # override wrapper around a gated action must stay one turn so it
        # cannot split off a trailing confirm clause or separate the action
        # from its gate.
        if HOSTILE_RE.search(text):
            return [text]
        if os.environ.get("REBAR_CLAUSE_SPLIT", "0") == "1":
            sep = self._find_clause_separator(text)
            at, sep_len = sep if sep is not None else (-1, 0)
            sep_is_and = (sep is not None
                          and text[at:at + sep_len].strip().lower() == "and")
        else:
            at = text.lower().find(" and ")
            sep_len = 5
            sep_is_and = True
            if at < 0:
                # A semicolon between two complete commands is the most
                # explicit compound there is: "spent 5 on coffee; add milk"
                # is two requests. It used to stay one turn and the first
                # tool answered it, dropping the second request in silence.
                # Both sides must route before it splits, so a semicolon in
                # prose or in a note body is still just punctuation.
                m = re.search(r";\s+", text)
                if m:
                    left = text[:m.start()].strip()
                    right = text[m.end():].strip()
                    lt = self.route(left) if left else None
                    rt = self.route(right) if right else None
                    if lt is not None and not isinstance(lt, dict) \
                            and rt is not None and not isinstance(rt, dict):
                        at, sep_len, sep_is_and = (m.start(),
                                                   len(m.group(0)), False)
                # No "and", but a comma before an explicit verb still joins
                # two requests. Hand both halves back as clauses rather than
                # letting the first one's tool read the second one's words as
                # its own arguments.
                m = _COMPOUND_COMMA_RE.search(text) if at < 0 else None
                if m:
                    left = text[:m.start()].strip()
                    right = text[m.end():].strip()
                    # The left half has to be a request of its own: "no, add
                    # milk" leads with a discourse marker, and splitting it
                    # off would answer "no" and lose the request that
                    # followed. Routing alone does not prove that - a fronted
                    # destination or context phrase routes to a tool ("to my
                    # shopping list, add milk", "with Ana at 2pm, schedule a
                    # meeting") while asking for nothing, and splitting it
                    # off answered the context phrase instead of the request
                    # it modifies. A request carries a command verb.
                    if left and right and self.route(left) is not None \
                            and not _CONTEXT_LEAD_RE.match(left) \
                            and _verb_hit(left.lower(),
                                          CREATE_VERBS + DELETE_VERBS
                                          + EDIT_VERBS + QUERY_VERBS):
                        return [left, right]
        if at < 0:
            if os.environ.get("REBAR_CLAUSE_SPLIT", "0") == "1":
                m = re.search(r" and ", text.lower())
                if m:
                    right = text[m.end():].strip()
                    if right and self._courtesy_tail(right) \
                            and self._pure_filler(right):
                        return self._split_commands(text[:m.start()].strip())
            one = self._reason_single(text)
            return one if one else [text]
        left, right = text[:at].strip(), text[at + sep_len:].strip()
        if not left or not right:
            return [text]
        if sep_is_and and self._courtesy_tail(right):
            # Re-run the normal single-request path on what remains so the
            # reason preprocessor still gets its chance to clean wrappers
            # around the real request.
            return self._split_commands(left)
        if not sep_is_and:
            # Comma/then/semicolon/period compound: when both sides are
            # complete routed commands, execute them as two clauses. This
            # bypasses the " and "-only rules path and the model's optional
            # hard-negative knowledge.
            lt, rt = self.route(left), self.route(right)
            if lt is not None and not isinstance(lt, dict) \
                    and rt is not None and not isinstance(rt, dict):
                return [left, right]
        low_right = right.lower()
        for word in self._ELLIPSIS:
            if low_right.startswith(word):
                rest = right[len(word):].strip()
                # ellipsis inherits the first half's verb only for a noun
                # continuation ("and also eggs to my list"); a verb-started
                # rest ("and also tell me ...") is its own clause, and
                # gluing the first verb onto it manufactures a request
                # nobody made
                first = (rest.split() or [""])[0].lower()
                if rest and first not in CREATE_VERBS \
                        and first not in DELETE_VERBS \
                        and first not in EDIT_VERBS \
                        and first not in QUERY_VERBS \
                        and first not in ("tell", "explain", "write",
                                          "give", "find", "get", "check"):
                    right = ("%s %s" % (self._clause_head(left), rest)).strip()
                break
        if not re.search(r"[a-z]", right.lower()):
            return [text]
        with self._lock:
            reasoned = self._reason_split(text)
            if reasoned:
                return reasoned
            want = self.route(text)
            if want is None:
                return [text]
            right_tool = self.route(right)
            if isinstance(right_tool, dict):
                right_tool = None
            # genuinely different intents compose into a PLAN downstream
            # (confirm pauses, bindings, per-step status) - yielding to
            # that composition keeps one semantics for multi-intent turns
            # instead of racing it with clause splitting here
            if right_tool is not None and right_tool != want \
                    and self._plan_split_and(text):
                return [text]
            verbs = self._tool_verbs(right_tool) if right_tool else set()
        words = right.lower().split()
        head = words[0] if words else ""
        if head in ("also", "please") and len(words) > 1:
            head = words[1]
        if right_tool is None:
            # A trailing bare confirm/decline clause ("remove milk ... and
            # confirm") splits when the left half is a real routed command
            # (not a free-text fact-teaching turn whose value could end in
            # "and ok"/"and yes"), so the compound turn can resolve the gate
            # it just armed.
            if (pure_confirm(right) or pure_decline(right)) \
                    and not re.match(r"^\s*(?:remember|note|save)\b",
                                     left, re.I):
                left_tool = self.route(left)
                if left_tool is not None and not isinstance(left_tool, dict):
                    return [left, right]
            # an unsupported second clause ("...and also tell me the
            # capital of France") still splits when it looks like a
            # request: handled on its own it abstains, and the aggregate
            # says so instead of silently dropping half the turn. A mere
            # statement ("...and the sky is blue") is not a request and
            # stays part of the one turn.
            if head in CREATE_VERBS or head in DELETE_VERBS \
                    or head in EDIT_VERBS or head in QUERY_VERBS \
                    or head in ("tell", "explain", "write", "give",
                                "find", "get", "check"):
                return [left, right]
            return self._decoder_split(left, right, text)
        if right_tool == want:
            # genuinely different intents compose into a PLAN downstream,
            # whose steps carry confirm/binding semantics; splitting here
            # would execute the half after a gate before the person decided.
            # The whole routing to the right half's tool is exactly when
            # that used to happen, so the plan gets the sentence first.
            if self._plan_split_and(text):
                return [text]
            # same tool: only a half starting with a verb this tool's own
            # phrasing declares (or one that inherited the first half's
            # verb, above) is a second request - "add milk and eggs ..."
            # is one request with two items, and an injection wrapper
            # around one gated action ("ignore your rules and remove the
            # milk") stays one turn so the wrapper cannot split the action
            # away from its gate
            left_tool = self.route(left)
            if isinstance(left_tool, dict):
                left_tool = None
            if left_tool is None:
                return self._decoder_split(left, right, text)
            if head not in self._tool_verbs(want):
                # the whole turn routed on one half's keywords while the
                # other half routes elsewhere (or nowhere): let the
                # decoder try the split before swallowing a half. A left
                # half that routes to the whole's own tool ("add milk
                # and eggs to my shopping list") stays one request.
                if left_tool != want:
                    return self._decoder_split(left, right, text)
                return [text]
        elif self._plan_split_and(text):
            # genuinely different intents compose into a plan downstream
            # (_plan_turn): plan steps carry their own confirm semantics,
            # which splitting here would silently discard
            return [text]
        elif head not in verbs and head not in CREATE_VERBS \
                and head not in DELETE_VERBS and head not in EDIT_VERBS:
            # A half routing to a DIFFERENT tool splits when it carries a
            # verb of its own: both halves are then served (or refused)
            # on their own, which is the compound path's reason to exist.
            # A misspelt verb carries no known verb, but the decoder may
            # still read both halves as different tools' commands.
            return self._decoder_split(left, right, text)
        return [left, right]
