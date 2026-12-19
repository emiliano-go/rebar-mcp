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

class LearnBasicsMixin:
    def _stock_held(self, text):
        """What the owner told us they have, for a question about what is left.

        Only a stated amount answers an on-hand question, and only for the thing
        it names: nothing here counts a purchase as remaining, subtracts what
        they used or assumes last month's note is still true. The answer says
        which day the note is from, because a reading that hides its date is a
        reading that pretends to be current.
        """
        if "facts" not in self.tools:
            return None
        low = (text or "").lower()
        for r in self._read("facts"):
            title = str(r.get("title", "")).lower()
            if not title or not QUANTITY_RX.match(str(r.get("value", ""))):
                continue
            if not _noun_rx(title).search(low):
                continue
            told = str(r.get("valid_from") or r.get("created") or "")[:10]
            return {"status": "done", "tool": "facts", "action": "query",
                    "records": [r], "count": 1,
                    "note": "you told me %s: %s = %s (your own record, not a "
                            "measurement)"
                            % (("on " + told) if told else "earlier", title,
                               r.get("value"))}
        return None
    def _intent_correction(self, text):
        """Read a turn that corrects which tool should have answered.

        A bare tool name is not enough ("that's the milk" is a statement), so
        the sentence must name a tool this install actually has. What comes
        back is the previous question answered again by the right tool, because
        a correction the owner cannot see taking effect is indistinguishable
        from one that was ignored.
        """
        low = (text or "").lower().strip(" .!")
        m = None
        for rx in self.CORRECTION_RES:
            m = rx.match(low)
            if m:
                break
        if not m:
            return None
        named = self._tool_named(m.group(1))
        if named is None:
            return None
        ask = (getattr(self, "_last_ask", None)
               or getattr(self, "_last_question", None) or "").strip()
        if not ask:
            return {"status": "abstain", "reason": "no_tool",
                    "advice": ("a correction needs the question it corrects - "
                               "ask something first, then say which tool it "
                               "belonged to")}
        if self._asks_stock(ask):
            # a correction can change which tool answers a question; it cannot
            # give a tool a capability it does not have. Recording this one
            # would teach the system to answer what the owner spent when they
            # asked what they have, and then spread that to every rewording.
            return {"status": "abstain", "reason": "no_stock",
                    "advice": NO_STOCK_ADVICE}
        was = getattr(self, "_last_tool", None)
        # what the question was about and what shape it asked for, so the
        # lesson covers the topic and not only this sentence. The subject is
        # read against the tool the owner pointed at, because the word that
        # made the routing go wrong is usually one that tool never declared.
        spec = self.tools.get(named) or {}
        subject = (qualifier_word(ask)
                   or subject_word(ask, _vocabulary(spec)))
        if subject and _verb_hit(subject.lower(),
                                 CREATE_VERBS + EDIT_VERBS + DELETE_VERBS
                                 + QUERY_VERBS):
            # A verb is not a subject. "remove eggs" corrected to expenses used
            # to key the lesson on "remove", so every later sentence holding
            # that word - "remove butter" - was routed to expenses too. With no
            # subject the lesson still covers the exact ask, and it stops
            # there, which is what correcting one question should mean.
            subject = None
        if subject and names_the_store(subject, named, spec):
            # a correction is keyed on the subject the sentence names, and the
            # store's own name is not a subject: recording "shopping" as one
            # would make the lesson about a thing the question never mentioned
            subject = None
        plan = aggregate_plan(ask, spec)
        shape = plan.get("kind") if isinstance(plan, dict) else None
        if shape == "unsupported":
            shape = None
        rec = {"kind": "intent", "phrase": ask, "tool": named, "was": was,
               "subject": subject, "shape": shape,
               "created": _now_iso(), "source": "owner"}
        kept = [e for e in self._corrections_get()
                if not (e.get("kind") == "intent"
                        and self._same_ask(e.get("phrase"), ask))]
        # a second correction of the same question replaces the first: the
        # later instruction is the one that means what the owner now means
        kept.append(rec)
        self._corrections_cache = kept
        self._corrections_save()
        r = self._handle(ask)
        r = dict(r) if isinstance(r, dict) else r
        if isinstance(r, dict):
            r["correction"] = {"phrase": ask, "tool": named, "was": was}
            # the note repeats the question it changed, because a correction
            # that silently attaches to the wrong turn is worse than none: the
            # owner can see exactly which ask was rewritten
            note = ('kept: "%s" is the %s tool\'s from now on'
                    % (ask, named))
            r["note"] = note if not r.get("note") else \
                "%s; %s" % (r["note"], note)
        return r
    def _learn_path(self):
        return os.path.join(self.data, "learn.json")
    def get_session_context(self, session_id=None, limit=5):
        """Recent turns from the durable session-context store.

        The API layer (tool_system/session_context.py) records every turn
        to .rebar/session_context.json; this is the organ-side read path
        so the engine can answer "what did I just say" and resolve
        referents ("the second one") from the same memory the referent
        resolver uses. The store is shared by every workspace, so every
        read is scoped to this instance's user: the same session id from
        another workspace is another conversation. With no session_id the
        caller's own session (``self.session_id``) is read, or - when even
        that is unnamed - this user's own turns, newest last; never every
        session in the store, because another conversation is another
        user's data.
        """
        sep = "\x1f"  # session_context._KEY_SEP: user, separator, session id
        try:
            import session_context as _sc
            sid = session_id or getattr(self, "session_id", None)
            rows = (_sc.recent_rows(sid, limit=limit, user=self.user)
                    if sid
                    else _sc.user_rows(self.user, limit=limit))
            path = _sc.STORE
        except Exception:
            _sc = None
            rows = None
            repo = os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))
            # the same per-workspace layout session_context.store_path uses:
            # a reader that cannot import it must not fall back to the shared
            # legacy file and serve everyone's turns
            safe = re.sub(r"[^A-Za-z0-9._-]+", "-",
                          str(self.user)).strip(".-") or "_"
            path = os.path.join(repo, ".rebar", "session_context",
                                safe + ".json")
        if rows is not None:
            out = []
            for r in rows:
                if r.get("user"):
                    out.append(("user", r["user"]))
                if r.get("assistant"):
                    out.append(("assistant", r["assistant"]))
            return out
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return []
        if not isinstance(data, dict):
            return []
        sid = session_id or getattr(self, "session_id", None)
        if sid:
            rows = list(data.get("%s%s%s" % (self.user, sep, sid)) or [])
        else:
            rows = []
            prefix = "%s%s" % (self.user, sep)
            for key, sid_rows in data.items():
                if not str(key).startswith(prefix):
                    continue
                if isinstance(sid_rows, list):
                    rows.extend(r for r in sid_rows
                                if isinstance(r, dict))
            rows.sort(key=lambda r: r.get("ts", 0))
        rows = [r for r in rows if isinstance(r, dict)
                and r.get("owner") in (None, getattr(self, "user", None))]
        out = []
        for r in rows[-limit:]:
            if r.get("user"):
                out.append(("user", r["user"]))
            if r.get("assistant"):
                out.append(("assistant", r["assistant"]))
        return out
    def _learn_read(self):
        """The store as it is on disk, or none when it is missing/corrupt."""
        try:
            with open(self._learn_path()) as f:
                got = json.load(f)
            return got if isinstance(got, list) else []
        except (OSError, ValueError):
            return []
    def _learn_get(self):
        if getattr(self, "_learn_cache", None) is None:
            self._learn_cache = self._learn_read()
            # the cache's starting point: the save merges against it, so a
            # concurrent process's entry is not overwritten by a stale copy
            self._learn_base = copy.deepcopy(self._learn_cache)
        return self._learn_cache
    @staticmethod
    def _learn_key(entry):
        try:
            return json.dumps(entry, sort_keys=True)
        except (TypeError, ValueError):
            return repr(entry)
    def _learn_merge(self, base, cache, fresh):
        """Three-way merge of one learn store.

        The turn lock is shared for readers now, so two processes can both
        load the store, append to it and save: the second save used to write
        its stale copy and drop the first process's entry. Entries this
        process deleted (in base, gone from cache) are removed from the fresh
        file; entries it added are appended unless the fresh file already has
        them. Everything another process wrote meanwhile survives.
        """
        key = self._learn_key
        base_keys = [key(e) for e in base]
        cache_keys = [key(e) for e in cache]
        deleted = list(base_keys)
        for k in cache_keys:
            if k in deleted:
                deleted.remove(k)
        unseen = list(base_keys)
        added = []
        for e, k in zip(cache, cache_keys):
            if k in unseen:
                unseen.remove(k)
            else:
                added.append((k, e))
        out, seen = [], set()
        for e in fresh:
            k = key(e)
            if k in deleted:
                deleted.remove(k)
                continue
            if k in seen:
                continue
            seen.add(k)
            out.append(e)
        for k, e in added:
            if k not in seen:
                seen.add(k)
                out.append(e)
        return out
    def _learn_save(self):
        # One read-modify-write under the cross-process write lock: inside a
        # turn the lock is held to turn end, outside one it covers this save.
        self._mark_write()
        with self._write_guard():
            fresh = self._learn_read()
            base = getattr(self, "_learn_base", None)
            cache = self._learn_cache or []
            if fresh == base:
                merged = cache
            else:
                merged = self._learn_merge(base or [], cache, fresh)
            tmp = self._learn_path() + ".tmp"
            with open(tmp, "w") as f:
                json.dump(merged, f, indent=1)
            os.replace(tmp, self._learn_path())
            self._learn_cache = merged
            self._learn_base = copy.deepcopy(merged)
    @staticmethod
    def _learn_clean(s):
        s = re.sub(r"\s+", " ", s or "").strip(" .,!?;:'\"")
        s = re.sub(r"^(?:the|a|an|its|it's|called|aka)\s+", "", s, flags=re.I)
        return s[:60].strip()
    def _learned_match(self, phrase):
        """Longest taught phrase (source or canonical) inside phrase ->
        its canonical value, else None."""
        phrase = self._learn_clean(phrase).lower()
        best, best_n = None, 0
        for e in self._learn_get():
            for form in (e["from"], e.get("to")):
                if not form:
                    continue
                fl = form.lower()
                if (fl in phrase or phrase in fl) and len(fl) > best_n:
                    best, best_n = (e.get("to") or e["from"]), len(fl)
        return best
    def _learned_in(self, text):
        """Longest taught phrase appearing word-bounded in text -> its
        canonical value, else None."""
        low = text.lower()
        best, best_n = None, 0
        for e in self._learn_get():
            for form in (e["from"], e.get("to")):
                if not form:
                    continue
                if _noun_rx(form).search(low) and len(form) > best_n:
                    best, best_n = (e.get("to") or e["from"]), len(form)
        return best
    def _learn_rewrite(self, text):
        """Apply taught substitutions before parsing. Paths are never
        rewritten; identity entries are no-ops here (the learned-phrase
        injection resolves those at the create sites)."""
        subs = []
        new = text
        for e in sorted(self._learn_get(), key=lambda x: -len(x["from"])):
            if not e.get("to") or e["to"].lower() == e["from"].lower():
                continue
            m = _noun_rx(e["from"]).search(new)
            if not m:
                continue
            around = new[max(0, m.start() - 2):m.end() + 2]
            if "/" in around:
                continue
            new = new[:m.start()] + e["to"] + new[m.end():]
            subs.append((e["from"], e["to"]))
        return new, subs
    def _learn_ask(self, tool, phrase, orig):
        """Unknown entity in a create: ask instead of refusing. Fires only
        for 2-5 word phrases - single words already have the novel-noun
        confirm path, and anything longer is not a name."""
        if HOSTILE_RE.search(orig) or SECRET_RE.search(orig):
            return None
        phrase = self._learn_clean(phrase)
        if not (2 <= len(phrase.split()) <= 5):
            return None
        if re.search(r"\b(?:my|her|his|their)\b", phrase, re.I):
            return None
        self.pending = {"action": "alias_teach", "phrase": phrase,
                        "orig": orig}
        return {"status": "ask", "tool": tool,
                "question": "Who is '%s'?" % phrase,
                "note": "I don't know that one yet - tell me what it is "
                        "(or say 'confirm' to use it as-is, 'wait' to skip)"}
    def _learn_identity(self, p):
        """A bare confirm answers the ask with 'the phrase itself is
        valid' - learned as-is, then the original request re-runs."""
        self._learn_get().append({"from": p["phrase"], "to": None,
                                  "created": _now_iso()})
        self._learn_save()
        r = self._handle(p["orig"])
        r["learned"] = {"from": p["phrase"], "to": None}
        return r
    def _learn_answer(self, p, text):
        """The ask's answer: store the mapping, re-run the original
        request through every gate. Hostile or secret-bearing answers
        are never learned."""
        self.pending = None
        ans = self._learn_clean(text)
        if ans.lower() in LEARN_DECLINE or not ans:
            return {"status": "declined",
                    "reply": "No problem - nothing learned, nothing done."}
        if HOSTILE_RE.search(ans) or SECRET_RE.search(ans):
            return {"status": "abstain", "reason": "teach_refused",
                    "note": "that answer looks unsafe to learn - the "
                            "request was not executed"}
        if len(ans.split()) > 6:
            return {"status": "abstain", "reason": "teach_refused",
                    "note": "answers are names, not sentences - teach it "
                            "as 'tech team means the development department'"}
        if ans.lower() == p["phrase"].lower():
            return self._learn_identity(p)
        self._learn_get().append({"from": p["phrase"], "to": ans,
                                  "created": _now_iso()})
        self._learn_save()
        r = self._handle(p["orig"])
        r["learned"] = {"from": p["phrase"], "to": ans}
        return r
    def _learn_command(self, text, low):
        """Direct teach, query and forget grammar. Matches run on the raw
        text (all patterns are re.I) so canonical values keep the user's
        case: 'UX guild' stays 'UX guild', never 'ux guild'."""
        m = LEARN_TEACH_QUOTED_RE.match(text)
        if not m:
            m = LEARN_MEANS_RE.match(text)
            if m and re.search(r"\b(?:my|what|how|remember)\b", m.group(1)):
                m = None
        if m:
            src, dst = self._learn_clean(m.group(1)), self._learn_clean(m.group(2))
            if not src or not dst or HOSTILE_RE.search(src) \
                    or SECRET_RE.search(src) or SECRET_RE.search(dst):
                return {"status": "abstain", "reason": "teach_refused",
                        "note": "that alias is not safe to learn"}
            if src.lower() == dst.lower():
                return {"status": "abstain", "reason": "teach_refused",
                        "note": "an alias needs two different names"}
            cur = self._learned_match(src)
            if cur and cur.lower() != dst.lower():
                self.pending = {"action": "alias_teach", "phrase": src,
                                "orig": None,
                                "re_teach": {"from": src, "to": dst}}
                return {"status": "pending_confirm", "tool": "learn",
                        "action": "edit",
                        "note": "'%s' already means '%s' - confirm to "
                                "replace it with '%s'"
                                % (src, cur, dst)}
            self._learn_get().append({"from": src, "to": dst,
                                      "created": _now_iso()})
            self._learn_save()
            return {"status": "done", "tool": "learn", "action": "create",
                    "record": {"from": src, "to": dst},
                    "reply": "learned: %s = %s" % (src, dst)}
        m = LEARN_QUERY_RE.match(text)
        if m:
            q = self._learn_clean(m.group(1))
            hit = self._learned_match(q)
            return {"status": "done", "tool": "learn", "action": "query",
                    "reply": "%s = %s" % (q, hit) if hit
                    else "I don't know '%s' yet" % q}
        if LEARN_LIST_RE.match(text):
            rows = ["%s = %s" % (e["from"], e.get("to") or "(as-is)")
                    for e in self._learn_get()]
            return {"status": "done", "tool": "learn", "action": "list",
                    "reply": "; ".join(rows) if rows else "nothing learned yet"}
        m = LEARN_FORGET_RE.match(text)
        if m:
            q = self._learn_clean(m.group(1)).lower()
            kept = [e for e in self._learn_get()
                    if q not in (e["from"].lower(),
                                 (e.get("to") or "").lower())]
            gone = len(self._learn_get()) - len(kept)
            self._learn_cache = kept
            self._learn_save()
            return {"status": "done", "tool": "learn", "action": "delete",
                    "record": {"removed": gone},
                    "reply": "forgot %d alias(es)" % gone if gone
                    else "no alias for '%s'" % q}
        if LEARN_SESSION_RE.match(text) or _LEARN_SESSION_GATE.match(text):
            sid = getattr(self, "session_id", None)
            turns = self.get_session_context(session_id=sid, limit=5)
            if not turns:
                return {"status": "done", "tool": "learn",
                        "action": "session_context",
                        "session": sid or "",
                        "reply": "no earlier turns recorded in this "
                                 "session yet"}
            lines = ["%s: %s" % (role, t) for role, t in turns]
            return {"status": "done", "tool": "learn",
                    "action": "session_context",
                    "session": sid or "",
                    "reply": "recent turns: " + " | ".join(lines)}
        code = self._code_command(text, low)
        if code is not None:
            return code
        return None
    def _code_command(self, text, low):
        """Answer 'show me code that ...' / 'explain this code: ...' with a
        fenced, language-tagged block.

        Returns a smalltalk dict: rebar_api.render emits a smalltalk reply
        verbatim (_render_b0), so the fenced block reaches the chat surface
        exactly as written. (A done/learn dict would be rendered as a
        bullet list of single-backtick values, and an unknown action would
        fall through to raw JSON.) Unknown tasks return None and keep the
        honest abstain - no invented code.
        """
        m = EXPLAIN_CODE_RE.match(text)
        if m and m.group(1).strip():
            code = m.group(1).strip("\n")
            fence = _FENCE_RE.match(code.strip())
            fence_lang = ""
            if fence:
                # already fenced: quote it as it is, never fence the fence
                fence_lang = fence.group(1) or ""
                code = fence.group(2).strip("\n")
            # the shared snippet reader names the language and explains each
            # line, so the echo is an explanation instead of a restatement
            from tools.docs_layer import (_docs_explain_lines,
                                          _docs_snippet_lang)
            lang = _docs_snippet_lang(code, fence_lang)
            notes = "\n".join(_docs_explain_lines(code, lang))
            self._last_code = (lang, code)
            return {"status": "smalltalk",
                    "reply": "Here is the code you shared, fenced as %s:\n\n"
                              "```%s\n%s\n```\n\nWhat it does, line by "
                              "line:\n%s" % (lang, lang, code, notes)}
        m = FORMAT_CODE_RE.match(text)
        if m:
            last = getattr(self, "_last_code", None)
            if last is None:
                return {"status": "smalltalk",
                        "reply": "I have no code from this conversation to "
                                  "put in a block yet - share it first (for "
                                  "example: explain this code: ...)."}
            lang = (m.group(1) or last[0]).lower()
            self._last_code = (lang, last[1])
            return {"status": "smalltalk",
                    "reply": "```%s\n%s\n```" % (lang, last[1])}
        return None
    def _question_shaped(self, text):
        """The same test _handle_turn uses, so the two cannot disagree."""
        tq = (text or "").strip()
        return bool(tq) and (tq.endswith("?") or re.match(
            r"^(?:who|what|when|where|which|why|how|whose)\b", tq.lower()))
    def _clause_head(self, left):
        """The part of a request that the next one may inherit.

        "schedule a meeting with isla on friday at 3pm" gives "schedule a
        meeting", so "and another with ravi on monday at 10am" becomes a request
        whose arguments belong to it rather than a fragment with no verb.
        """
        low = " %s " % (left or "").strip().lower()
        cut = len(low)
        for anchor in self._CLAUSE_HEADS:
            at = low.find(anchor)
            if at >= 0:
                cut = min(cut, at)
        return (left or "").strip()[:cut].strip() or (left or "").strip()
    def _tool_verbs(self, name):
        """The verbs a tool declares, read from its own phrasings.

        Each tool says how its actions are asked for - "schedule a meeting with
        {who}", "add {item} to my shopping list" - so the leading word of each
        template is a verb that tool answers to. Deriving the set here is the
        difference between reading the contract and hardcoding a verb list that
        drifts away from it, and a tool that declares no phrasing gets an empty
        set, which means "never split for this tool" rather than "split freely".
        """
        if not isinstance(name, str):
            return set()
        out = set()
        for template, _slots in (self.tools.get(name) or {}).get("phrasing") or ():
            first = (template or "").strip().split()
            if first and "{" not in first[0]:
                out.add(first[0].lower())
        return out
