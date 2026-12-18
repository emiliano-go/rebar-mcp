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

class LearnCmdMixin:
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

    def _multihop_answer(self, text):
        """Context-dependent sales queries resolved through the facts graph.

        "Give me the sales of Solar's provider" needs two reads the
        single-step paths cannot make: Solar's provider is Solaris LTD
        (a taught relation), and Solaris LTD's sales are the sum over
        its invoice records. This walks the facts store as a graph
        (alias edges from plain titles, relation edges from possessive
        titles), resolving each hop - with alias expansion when a
        direct edge is missing - then sums invoices for the final
        entity. Every hop is returned in `rationale` citing the record
        it came from; a missing, ambiguous, or cyclic link abstains
        naming the step that stopped, never guessing the entity.
        Query shape only: "the sales|revenue|turnover|income of <chain>".
        Returns None when the text is not that shape.
        """
        _text0 = (text or "").strip()
        _cmp = re.match(r"^which (?:has|had) more (?:sales|revenue|"
                        r"turnover|income),?\s+(.+?)\s+or\s+(.+?)\s*\??$",
                        _text0, re.I)
        if _cmp:
            _ra = self._multihop_answer("sales of " + _cmp.group(1).strip())
            _rb = self._multihop_answer("sales of " + _cmp.group(2).strip())
            _both = ((_ra or {}).get("rationale") or []) \
                + ((_rb or {}).get("rationale") or [])
            if not _ra or not _rb or _ra.get("status") != "done" \
                    or _rb.get("status") != "done":
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _both,
                        "note": "could not resolve both sides of the "
                                "comparison"}
            _sa, _sb = _ra["records"][0]["sales"], _rb["records"][0]["sales"]
            _win = _ra if _sa >= _sb else _rb
            _lose = _sb if _win is _ra else _sa
            _ent = _win["records"][0]["entity"]
            _tx = lambda s: str(s).replace("\\", " ") \
                .replace("_", "\\_").replace("&", "\\&") \
                .replace("$", "\\$")
            _ans = ("Of the two, $\\text{%s}$ is higher: $\\$%s$ "
                    "against $\\$%s$." % (_tx(_ent),
                                         _win["records"][0]["sales"],
                                         _lose))
            _warns = (_ra.get("warnings") or []) + (_rb.get("warnings") or [])
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            return {"status": "done", "tool": "invoices",
                    "action": "compare",
                    "records": [_ra["records"][0], _rb["records"][0]],
                    "rationale": _both, "source": "multihop",
                    "evidence": {"source": "multihop",
                                 "archives":
                                     (_ra.get("evidence") or {})
                                     .get("archives", [])
                                     + (_rb.get("evidence") or {})
                                     .get("archives", []),
                                 "entity": _ent},
                    "note": "comparison", "answer": _ans}
        _diff = re.match(r"^how much more (?:sales|revenue|turnover|"
                         r"income) of (.+?)\s+than\s+(.+?)\s*\??$",
                         _text0, re.I) or re.match(
            r"^how much more (?:sales|revenue|turnover|income) "
            r"(?:do|does) (.+?) have than (.+?)\s*\??$", _text0, re.I)
        if _diff:
            _ra = self._multihop_answer("sales of "
                                        + _diff.group(1).strip())
            _rb = self._multihop_answer("sales of "
                                        + _diff.group(2).strip())
            _both = ((_ra or {}).get("rationale") or []) \
                + ((_rb or {}).get("rationale") or [])
            if not _ra or not _rb or _ra.get("status") != "done" \
                    or _rb.get("status") != "done":
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _both,
                        "note": "could not resolve both sides of the "
                                "difference"}
            _sa = _ra["records"][0]["sales"]
            _sb = _rb["records"][0]["sales"]
            _ea, _eb = (_ra["records"][0]["entity"],
                        _rb["records"][0]["entity"])
            _tx = lambda s: str(s).replace("\\", " ") \
                .replace("_", "\\_").replace("&", "\\&") \
                .replace("$", "\\$")
            _ans = ("$\\text{%s}$ exceeds $\\text{%s}$ by $\\$%s$ "
                    "($\\$%s$ against $\\$%s$)."
                    % (_tx(_ea), _tx(_eb), abs(_sa - _sb),
                       _sa, _sb))
            _warns = (_ra.get("warnings") or []) \
                + (_rb.get("warnings") or [])
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            _res = {"status": "done", "tool": "invoices",
                    "action": "compare",
                    "records": [_ra["records"][0], _rb["records"][0]],
                    "rationale": _both, "source": "multihop",
                    "evidence": {"source": "multihop",
                                 "archives":
                                     (_ra.get("evidence") or {})
                                     .get("archives", [])
                                     + (_rb.get("evidence") or {})
                                     .get("archives", []),
                                 "entity": _ea},
                    "note": "difference", "answer": _ans}
            if _warns:
                _res["warnings"] = _warns
            return _res
        _ratio = re.match(
            r"^(?:sales|revenue) of (.+?)\s+as a percentage of\s+"
            r"(?:sales|revenue) of (.+?)\s*\??$", _text0, re.I) \
            or re.match(r"^what is the share of (.+?) in (.+?)\s*\??$",
                        _text0, re.I)
        if _ratio:
            _ra = self._multihop_answer("sales of "
                                        + _ratio.group(1).strip())
            _rb = self._multihop_answer("sales of "
                                        + _ratio.group(2).strip())
            _both = ((_ra or {}).get("rationale") or []) \
                + ((_rb or {}).get("rationale") or [])
            if not _ra or not _rb or _ra.get("status") != "done" \
                    or _rb.get("status") != "done":
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _both,
                        "note": "could not resolve both sides of the "
                                "ratio"}
            _sa, _sb = _ra["records"][0]["sales"], _rb["records"][0]["sales"]
            _ea, _eb = (_ra["records"][0]["entity"],
                        _rb["records"][0]["entity"])
            _tx = lambda s: str(s).replace("\\", " ") \
                .replace("_", "\\_").replace("&", "\\&") \
                .replace("$", "\\$")
            _pct = (100.0 * _sa / _sb) if _sb else 0.0
            _ans = ("$\\text{%s}$ is $%.1f\\%%$ of $\\text{%s}$ "
                    "($\\$%s$ of $\\$%s$)."
                    % (_tx(_ea), _pct, _tx(_eb), _sa, _sb))
            _warns = (_ra.get("warnings") or []) \
                + (_rb.get("warnings") or [])
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            _res = {"status": "done", "tool": "invoices",
                    "action": "compare",
                    "records": [_ra["records"][0], _rb["records"][0]],
                    "rationale": _both, "source": "multihop",
                    "evidence": {"source": "multihop",
                                 "archives":
                                     (_ra.get("evidence") or {})
                                     .get("archives", [])
                                     + (_rb.get("evidence") or {})
                                     .get("archives", []),
                                 "entity": _ea},
                    "note": "ratio", "answer": _ans}
            if _warns:
                _res["warnings"] = _warns
            return _res
        _setm = re.match(r"^(?:what are the |give me the |show me the |"
                         r"tell me the )?total\s+(?:sales|revenue|"
                         r"turnover|income)\s+of\s+(.+?)\s*\??$",
                         _text0, re.I)
        if _setm and " and " in _setm.group(1):
            _sides = [s.strip() for s in _setm.group(1).split(" and ")
                      if s.strip()]
            _res = [self._multihop_answer("sales of " + s) for s in _sides]
            _steps = []
            for _r in _res:
                _steps += ((_r or {}).get("rationale") or [])
            if not all(_r and _r.get("status") == "done" for _r in _res):
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _steps,
                        "note": "could not resolve every side of the "
                                "total"}
            _tot = sum(_r["records"][0]["sales"] for _r in _res)
            _n = sum(_r["records"][0].get("invoices", 0) for _r in _res)
            _ents = " + ".join(_r["records"][0]["entity"] for _r in _res)
            _warns = []
            for _r in _res:
                _warns += (_r.get("warnings") or [])
            _ans = ("The combined sales total $\\$%s$ across %d "
                    "record(s) (%s). %s"
                    % (_tot, _n, _ents, " ".join(_steps)))
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            _result = {"status": "done", "tool": "invoices",
                       "action": "query",
                       "records": [{"entity": _ents, "sales": _tot,
                                    "invoices": _n}],
                       "rationale": _steps, "source": "multihop",
                       "evidence": {"source": "multihop",
                                    "archives": ["facts.json",
                                                 "invoices.json"],
                                    "entity": _ents},
                       "note": "%d record(s) combined" % _n,
                       "answer": _ans}
            if _warns:
                _result["warnings"] = _warns
            return _result
        m = re.match(r"^(?:give me|show me|tell me|what are|what is|"
                     r"how much are|how much is)?\s*the\s+"
                     r"(sales|revenue|turnover|income)\s+of\s+(.+?)\s*\??$",
                     (text or "").strip(), re.I)
        if not m:
            m = re.match(r"^(sales|revenue|turnover|income)\s+of\s+"
                         r"(.+?)\s*\??$", (text or "").strip(), re.I)
        if not m:
            return None
        rhs = m.group(2).strip()
        _win = None
        _MONTHS = ["january", "february", "march", "april", "may",
                   "june", "july", "august", "september", "october",
                   "november", "december"]
        _MN = ("january|february|march|april|may|june|july|august|"
               "september|october|november|december")

        def _range_win(lo_y, lo_m, hi_y, hi_m, label):
            return {"month": None, "year": None,
                    "lo": "%04d-%02d-01" % (lo_y, lo_m),
                    "hi": "%04d-%02d-01" % (hi_y, hi_m), "label": label}

        _bet = re.search(r"\s+between\s+(%s)(?:\s+(\d{4}))?\s+and\s+"
                         r"(%s)(?:\s+(\d{4}))?\s*\??$"
                         % (_MN, _MN), rhs, re.I)
        _sin = re.search(r"\s+since\s+(%s)(?:\s+(\d{4}))?\s*\??$"
                         % _MN, rhs, re.I)
        _qtr = re.search(r"\s+in\s+q([1-4])(?:\s+(\d{4}))?\s*\??$",
                         rhs, re.I)
        _rel = re.search(r"\s+(last month|this month|this year|"
                         r"in\s+(\d{4}))\s*\??$", rhs, re.I)
        _wm = re.search(r"\s+in\s+(%s)(?:\s+(\d{4}))?\s*\??$" % _MN,
                        rhs, re.I)
        if _bet:
            import datetime as _dt
            _y1 = int(_bet.group(2) or _dt.date.today().year)
            _y2 = int(_bet.group(4) or _y1)
            _m1 = _MONTHS.index(_bet.group(1).lower()) + 1
            _m2 = _MONTHS.index(_bet.group(3).lower()) + 1
            _hy, _hm = (_y2 + 1, 1) if _m2 == 12 else (_y2, _m2 + 1)
            _win = _range_win(_y1, _m1, _hy, _hm,
                              "between %s and %s"
                              % (_bet.group(1).title(),
                                 _bet.group(3).title()))
            rhs = rhs[:_bet.start()].strip()
        elif _sin:
            import datetime as _dt
            _y = int(_sin.group(2) or _dt.date.today().year)
            _m = _MONTHS.index(_sin.group(1).lower()) + 1
            _win = {"month": None, "year": None,
                    "lo": "%04d-%02d-01" % (_y, _m), "hi": None,
                    "label": "since %s %d" % (_sin.group(1).title(), _y)}
            rhs = rhs[:_sin.start()].strip()
        elif _qtr:
            import datetime as _dt
            _y = int(_qtr.group(2) or _dt.date.today().year)
            _q = int(_qtr.group(1))
            _lm = 3 * _q - 2
            _hy, _hm = ((_y + 1, 1) if _q == 4 else (_y, _lm + 3))
            _win = _range_win(_y, _lm, _hy, _hm,
                              "Q%d %d" % (_q, _y))
            rhs = rhs[:_qtr.start()].strip()
        elif _rel:
            import datetime as _dt
            _today = _dt.date.today()
            _kind = _rel.group(1).lower()
            if _kind == "last month":
                _y, _m = ((_today.year - 1, 12) if _today.month == 1
                          else (_today.year, _today.month - 1))
                _win = {"month": _m, "year": str(_y),
                        "label": "last month (%s %d)"
                                 % (_MONTHS[_m - 1].title(), _y)}
            elif _kind == "this month":
                _win = {"month": _today.month, "year": str(_today.year),
                        "label": "this month (%s %d)"
                                 % (_MONTHS[_today.month - 1].title(),
                                    _today.year)}
            elif _kind == "this year":
                _win = {"month": None, "year": str(_today.year),
                        "label": "this year"}
            else:
                _win = {"month": None, "year": _rel.group(2),
                        "label": "in " + _rel.group(2)}
            rhs = rhs[:_rel.start()].strip()
        elif _wm:
            _win = {"month": _MONTHS.index(_wm.group(1).lower()) + 1,
                    "year": _wm.group(2),
                    "label": _wm.group(1).title()
                             + ((" " + _wm.group(2)) if _wm.group(2)
                                else "")}
            rhs = rhs[:_wm.start()].strip()
        segs = [s.strip() for s in rhs.split("'s ") if s.strip()]
        if not segs:
            return None
        subject, relations = segs[0], segs[1:]
        if len(relations) > 4:
            relations = relations[:8]
        try:
            facts = self._read("facts")
        except Exception:
            return None
        # relation synonyms fold to one canonical edge name, both when
        # the fact is stored and when the question asks ("vendor" taught,
        # "provider" asked must still resolve)
        try:
            from tools.multisource import RELATION_CANONICAL as rel_norm
        except Exception:
            from multisource import RELATION_CANONICAL as rel_norm
        rel_norm = dict(rel_norm, **{"parent company": "parent"})

        def _rel(w):
            w = w.strip().lower()
            return rel_norm.get(w, w)

        edges, alias = {}, {}
        for r in facts or []:
            title = str(r.get("title", "")).strip()
            value = str(r.get("value", "")).strip()
            if not title or not value:
                continue
            pm = re.match(r"^(.+?)'s\s+(.+)$", title, re.I)
            if pm:
                key = (pm.group(1).strip().lower(),
                       _rel(pm.group(2)))
                edges.setdefault(key, []).append((value, title))
            else:
                alias.setdefault(title.lower(), []).append((value, title))

        # File evidence via the unified source reader (CSV/JSON/
        # Markdown/text/PDF/SQLite under documents/): provider edges
        # merge into the same edge list as taught facts - a fact and
        # a file disagreeing is ambiguous, not a coin flip - and
        # sales rows sum alongside invoice records, each source's
        # count and cited files stated in the rationale.
        csv_sales = []   # {"cite", "texts", "amount"} from multisource
        csv_names = []
        try:
            try:
                from tools.multisource import scan as _scan_sources
            except Exception:
                from multisource import scan as _scan_sources
            _src_meta = {}
            _edges, csv_sales, csv_names = _scan_sources(
                getattr(self, "data", "") or "",
                databases=getattr(self, "databases", None),
                meta=_src_meta)
            for ev, pc, pv, cite in _edges:
                edges.setdefault((ev.lower(), _rel(pc)),
                                 []).append((pv, cite))
        except Exception:
            csv_sales = []

        def uniq(pairs):
            seen, out = set(), []
            for v, t in pairs:
                if v.lower() not in seen:
                    seen.add(v.lower())
                    out.append((v, t))
            return out

        def abstain(reason, steps, note, warnings=None, actions=None):
            r = {"status": "abstain", "reason": reason,
                 "tool": "invoices", "rationale": steps, "note": note}
            if warnings:
                r["warnings"] = warnings
            if actions:
                r["actions"] = actions
            if warnings or actions:
                ans = note
                if actions:
                    ans += (". Which did you mean? Tap an option "
                            "below, or tell me by name.")
                if warnings:
                    ans += "\n" + _warn_section(warnings)
                r["answer"] = ans
            return r

        def _conflict(detail, values, sources):
            return [{"kind": "conflict", "detail": detail,
                     "values": list(values), "sources": list(sources)}]

        def _tex(s):
            return (str(s).replace("\\", " ").replace("_", "\\_")
                    .replace("&", "\\&").replace("$", "\\$"))

        def _warn_section(ws):
            """Human-visible mismatch block for the answer text:
            one line per disagreeing source, values in LaTeX."""
            lines = []
            for w in ws or []:
                if w.get("kind") in ("conflict", "duplicate-amount"):
                    lines.append("Warning: your records mismatch:")
                    vals = w.get("values") or []
                    srcs = w.get("sources") or []
                    paired = len(srcs) == len(vals)
                    for i in range(max(len(srcs), len(vals))):
                        v = vals[i] if i < len(vals) else "?"
                        if isinstance(v, (int, float)):
                            vs = "\\$%s" % (format(int(v), ",")
                                            if float(v).is_integer()
                                            else v)
                        else:
                            vs = "$\\text{%s}$" % _tex(v)
                        if paired:
                            lines.append("- $\\text{%s}$ says %s"
                                         % (_tex(srcs[i]), vs))
                        else:
                            lines.append("- %s" % vs)
                    if not srcs:
                        lines.append("- %s" % w.get("detail", ""))
                else:
                    lines.append("Warning: %s" % w.get("detail", ""))
            return "\n".join(lines)

        def _win_suffix():
            if not _win:
                return ""
            lab = _win.get("label", "")
            if lab.startswith(("last month", "this month", "this year",
                               "since ", "between ")):
                return " " + lab.split(" (")[0]
            if lab.startswith("in "):
                return " " + lab
            return " in " + lab

        def _ambig_actions(values, make_text):
            """Choice buttons for an ambiguous resolution: each carries
            the full resolved query as its text, so a chat surface
            renders them as tappable options and sending one simply
            re-asks that resolved question."""
            return [{"id": "ambig-%d" % i,
                     "label": "Use $\\text{%s}$" % _tex(v),
                     "action": "resolve_choice", "text": make_text(v)}
                    for i, v in enumerate(values)]

        # Similarity resolution for untaught names ("Solar" ~ "Solaris
        # LTD"): candidates from fact subjects/values and invoice
        # titles; a distinctive token that is a prefix of, or within
        # one slip of, a candidate token scores a match. Only a unique
        # best candidate resolves - ties abstain naming the rivals.
        # Inferred hops are labelled as inference, never as records.
        try:
            invoices = self._read("invoices") or []
        except Exception:
            invoices = []
        universe = []
        for r in facts or []:
            title = str(r.get("title", "")).strip()
            pm = re.match(r"^(.+?)'s\s+.+$", title, re.I)
            universe.append(pm.group(1).strip() if pm else title)
            if r.get("value"):
                universe.append(str(r["value"]))
        for r in invoices:
            t = re.sub(r"\s+(invoice|inv|bill)\b.*$", "",
                       str(r.get("title") or ""), flags=re.I).strip()
            t = re.sub(r"(?:\s+[A-Z])+$", "", t).strip()
            if t:
                universe.append(t)
        # one display form per lowercase name: "Solaris LTD" (invoice
        # title) and "solaris ltd" (fact subject) are the same entity,
        # not two ambiguous candidates
        universe.extend(csv_names)
        universe = list({u.lower(): u for u in universe if u}.values())
        _SUFFIX = {"ltd", "limited", "group", "holdings", "inc", "corp",
                   "llc", "company", "co", "the"}

        def _distinct(s):
            return [w for w in re.findall(r"[a-zà-ÿ]+", s.lower())
                    if w not in _SUFFIX]

        def _fuzzy(name):
            qtoks = _distinct(name)
            if not qtoks:
                return []
            scored = {}
            for cand in set(universe):
                if cand.lower() == name.lower():
                    continue
                sc = 0
                for q in qtoks:
                    for c in _distinct(cand):
                        if len(q) >= 4 and (c.startswith(q)
                                            or q.startswith(c)):
                            sc = max(sc, 3)
                        elif self._lev_le(q, c, 1 if len(c) < 6 else 2):
                            sc = max(sc, 2)
                if len(name) >= 4 \
                        and cand.lower().startswith(name.lower()):
                    sc = max(sc, 3)
                if sc:
                    scored[cand] = sc
            if not scored:
                return []
            top = max(scored.values())
            return sorted(e for e, s in scored.items() if s == top)

        steps = []
        current = subject
        visited = {current.lower()}
        for _ri, rel in enumerate(relations):
            rel = _rel(rel)
            cands = uniq(edges.get((current.lower(), rel), []))
            if not cands:
                avails = uniq(alias.get(current.lower(), []))
                if len(avails) == 1 \
                        and avails[0][0].lower() != current.lower():
                    steps.append("%s is %s (your record: '%s')"
                                 % (current, avails[0][0], avails[0][1]))
                    current = avails[0][0]
                    cands = uniq(edges.get((current.lower(),
                                            rel), []))
            if not cands:
                fw = _fuzzy(current)
                if len(fw) == 1 and fw[0].lower() != current.lower() \
                        and fw[0].lower() not in visited:
                    steps.append("inferred: %s ≈ %s (name similarity; "
                                 "no taught record)" % (current, fw[0]))
                    current = fw[0]
                    visited.add(current.lower())
                    cands = uniq(edges.get((current.lower(), rel), []))
                elif len(fw) > 1:
                    steps.append("%s matches several names: %s"
                                 % (current, ", ".join(fw)))
                    return abstain(
                        "nonexistent", steps,
                        "%s is ambiguous" % current,
                        warnings=_conflict(
                            "%s matches several entities by similarity"
                            % current, fw, ["inferred (no taught record)"]),
                        actions=_ambig_actions(
                            fw, lambda v: "sales of %s%s%s" % (
                                v, "".join("'s " + r
                                           for r in relations[_ri + 1:]),
                                _win_suffix())))
            if not cands:
                steps.append("no record of %s's %s" % (current, rel))
                return abstain("nonexistent", steps,
                               "no record of %s's %s" % (current, rel))
            if len(cands) > 1:
                steps.append("%s's %s is recorded two ways: %s"
                             % (current, rel,
                                ", ".join(v for v, _ in cands)))
                return abstain(
                    "nonexistent", steps,
                    "%s's %s is ambiguous" % (current, rel),
                    warnings=_conflict(
                        "%s's %s disagrees across sources"
                        % (current, rel),
                        [v for v, _ in cands], [t for _, t in cands]),
                    actions=_ambig_actions(
                        [v for v, _ in cands],
                        lambda v: "sales of %s%s%s" % (
                            v, "".join("'s " + r
                                       for r in relations[_ri + 1:]),
                            _win_suffix())))
            nxt, title = cands[0]
            steps.append("%s's %s is %s (your record: '%s')"
                         % (current, rel, nxt, title))
            current = nxt
            if current.lower() in visited:
                steps.append("the chain cycles back to %s" % current)
                return abstain("nonexistent", steps,
                               "the reference chain cycles at %s" % current)
            visited.add(current.lower())
        # alias-resolve the final entity ("sales of Solar"): taught
        # edges first, then a unique similarity inference
        for _ in range(8):
            avails = uniq(alias.get(current.lower(), []))
            if not avails:
                fw = _fuzzy(current)
                if len(fw) == 1 and fw[0].lower() != current.lower() \
                        and fw[0].lower() not in visited:
                    steps.append("inferred: %s ≈ %s (name similarity; "
                                 "no taught record)" % (current, fw[0]))
                    visited.add(fw[0].lower())
                    current = fw[0]
                    continue
                if len(fw) > 1:
                    steps.append("%s matches several names: %s"
                                 % (current, ", ".join(fw)))
                    return abstain(
                        "nonexistent", steps,
                        "%s is ambiguous" % current,
                        warnings=_conflict(
                            "%s matches several entities by similarity"
                            % current, fw,
                            ["inferred (no taught record)"]),
                        actions=_ambig_actions(
                            fw, lambda v: "sales of %s%s"
                            % (v, _win_suffix())))
                break
            if len(avails) > 1:
                steps.append("%s is recorded two ways: %s"
                             % (current, ", ".join(v for v, _ in avails)))
                return abstain(
                    "nonexistent", steps,
                    "%s is ambiguous" % current,
                    warnings=_conflict(
                        "%s is recorded two ways" % current,
                        [v for v, _ in avails], [t for _, t in avails]),
                    actions=_ambig_actions(
                        [v for v, _ in avails],
                        lambda v: "sales of %s%s" % (v, _win_suffix())))
            nxt, title = avails[0]
            if nxt.lower() == current.lower() \
                    or nxt.lower() in visited:
                steps.append("the alias chain cycles at %s" % current)
                return abstain("nonexistent", steps,
                               "the alias chain cycles at %s" % current)
            steps.append("%s is %s (your record: '%s')"
                         % (current, nxt, title))
            visited.add(nxt.lower())
            current = nxt
        # invoices were read above (the fuzzy universe needs them)
        # invoices carry no dedicated entity field (registry: title/
        # amount/due/done), so match the entity against every string
        # field of the record - a record that names the resolved
        # entity anywhere is evidence for it, and the rationale step
        # below states the count so a stray mention is visible
        matched = [r for r in invoices
                   if any(current.lower() in str(v).lower()
                          for v in r.values() if isinstance(v, str))]

        def _in_win(dv):
            _s = str(dv or "")
            _mm = re.match(r"(\d{4})-(\d{2})", _s)
            if not _mm:
                return False
            if _win.get("month") and int(_mm.group(2)) != _win["month"]:
                return False
            if _win.get("year") and _mm.group(1) != _win["year"]:
                return False
            if _win.get("lo") and _s[:10] < _win["lo"]:
                return False
            if _win.get("hi") and _s[:10] >= _win["hi"]:
                return False
            return True

        if _win:
            matched = [r for r in matched
                       if _in_win(r.get("due") or r.get("date"))]
            steps.append("window %s: %d invoice record(s) in window"
                         % (_win["label"], len(matched)))
        total = 0.0
        for r in matched:
            try:
                total += float(str(r.get("amount")).replace(",", "").replace("$", "").strip())
            except (TypeError, ValueError):
                continue
        # File-source sales sum alongside invoice records, grouped by
        # cited source so the rationale shows exactly what was added
        # from where. The same sale exported to two sources (same
        # invoice title) counts once - invoices win - and the same
        # title at a different amount warns instead of summing both
        # figures. Distinct records sum across sources as before.
        inv_sigs = {}
        for r in matched:
            try:
                _amt = float(str(r.get("amount")).replace(",", "").replace("$", "").strip())
            except (TypeError, ValueError):
                continue
            _sig = str(r.get("title") or "").strip().lower()
            if _sig:
                inv_sigs.setdefault(_sig, []).append(_amt)
        # record identities for cross-source dedupe: document ref,
        # then (entity, date), then the shared-title signature.
        # Same identity + same amount counts once; same identity at
        # a different amount keeps the invoice figure and warns.
        inv_keys = []
        for r in matched:
            try:
                _amt = float(str(r.get("amount")).replace(",", "").replace("$", "").strip())
            except (TypeError, ValueError):
                continue
            inv_keys.append({
                "title": str(r.get("title") or "").strip().lower(),
                "amt": _amt,
                "ref": str(r.get("id") or r.get("invoice")
                           or r.get("ref") or "").strip().lower() or None,
                "date": str(r.get("due") or r.get("date")
                            or "").strip().lower() or None})
        warnings = []
        csv_files, csv_n = [], 0
        _per_cite = {}
        _seen_file_sigs = set()
        for entry in csv_sales:
            if any(current.lower() in t.lower()
                   for t in entry.get("texts", [])):
                amt = entry.get("amount")
                if amt is None:
                    continue
                if _win and not _in_win(entry.get("date")):
                    continue
                _texts_low = [t.lower() for t in entry.get("texts", [])]
                _ent = str(entry.get("entity") or "").strip().lower()
                _hit, _hit_amt, _hit_label = None, None, None
                for _k in inv_keys:
                    if entry.get("ref") and _k["ref"] \
                            and str(entry["ref"]).lower() == _k["ref"]:
                        _hit, _hit_amt = _k, _k["amt"]
                        _hit_label = str(entry["ref"])
                        break
                    if entry.get("date") and _k["date"] \
                            and str(entry["date"]).lower() == _k["date"] \
                            and _ent and _ent in _k["title"]:
                        _hit, _hit_amt = _k, _k["amt"]
                        _hit_label = _k["title"]
                        break
                if _hit is None:
                    _sig_hit = next((s for s in inv_sigs
                                     if s in _texts_low
                                     or any(s in t
                                            for t in _texts_low)), None)
                    if _sig_hit is not None:
                        _hit_amt = inv_sigs[_sig_hit][0]
                        _hit_label = _sig_hit
                if _hit_amt is not None:
                    if amt == _hit_amt:
                        steps.append(
                            "duplicate export in %s counted once "
                            "(invoices)" % entry["cite"])
                    else:
                        steps.append(
                            "amount mismatch for '%s': invoices %s vs "
                            "%s %s - counted the invoice figure"
                            % (_hit_label, _hit_amt, entry["cite"], amt))
                        warnings.append({
                            "kind": "duplicate-amount",
                            "detail": "'%s' differs across sources"
                                      % _hit_label,
                            "values": [_hit_amt, amt],
                            "sources": ["invoices.json", entry["cite"]]})
                    continue
                _fsig = tuple(sorted(_texts_low))
                if _fsig in _seen_file_sigs:
                    continue
                _seen_file_sigs.add(_fsig)
                total += amt
                csv_n += 1
                slot = _per_cite.setdefault(entry["cite"], [0, 0.0])
                slot[0] += 1
                slot[1] += amt
                if entry["cite"] not in csv_files:
                    csv_files.append(entry["cite"])
        if float(total).is_integer():
            total = int(total)
        if matched:
            inv_total = float(total) - sum(v[1] for v in _per_cite.values())
            steps.append("invoices for %s: %d record(s) in your files, "
                         "summed = %s"
                         % (current, len(matched),
                            int(inv_total) if float(inv_total).is_integer()
                            else inv_total))
        for cite in sorted(_per_cite):
            n_c, amt_c = _per_cite[cite]
            steps.append("%s: %d record(s) for %s, summed = %s"
                         % (cite, n_c, current,
                            int(amt_c) if float(amt_c).is_integer()
                            else amt_c))
        if not matched and not csv_n:
            steps.append("invoices for %s: 0 record(s) in your files, "
                         "summed = 0" % current)
        # source-health warnings: stale contributors, unreadable
        # files the scan skipped, and a cut-short scan - surfaced,
        # never silently absorbed into a clean-looking total
        try:
            _mt = _src_meta.get("cite_mtime", {})
            _contrib = [c for c in csv_files
                        if _mt.get(c) is not None
                        or _mt.get(c.split("#")[0]) is not None]
            _times = [_mt.get(c, _mt.get(c.split("#")[0]))
                      for c in _contrib]
            _times = [t for t in _times if t is not None]
            if len(_times) >= 2:
                _newest = max(_times)
                _old = [c for c in _contrib
                        if _newest - (_mt.get(c)
                                      or _mt.get(c.split("#")[0])) \
                        > 90 * 86400]
                if _old:
                    warnings.append({
                        "kind": "stale",
                        "detail": "older source(s) contributed: %s"
                                  % ", ".join(sorted(set(_old))),
                        "sources": sorted(set(_old))})
            if _src_meta.get("skipped"):
                _sk = sorted({c for c, _r in _src_meta["skipped"]})
                warnings.append({
                    "kind": "unreadable",
                    "detail": "could not read: %s" % ", ".join(_sk),
                    "sources": _sk})
            if _src_meta.get("timed_out"):
                warnings.append({
                    "kind": "timeout",
                    "detail": "source scan hit its deadline; results "
                              "may be partial",
                    "sources": []})
        except Exception:
            pass
        result = {"status": "done", "tool": "invoices", "action": "query",
                  "records": [{"entity": current, "sales": total,
                               "invoices": len(matched) + csv_n}],
                  "rationale": steps, "source": "multihop",
                  # aggregate over archives, not an archive row: carry
                  # provenance so _verify's record check stands aside
                  "evidence": {"source": "multihop",
                               "archives": ["facts.json", "invoices.json"]
                               + csv_files,
                               "entity": current},
                  "note": "%d record(s) for %s"
                          % (len(matched) + csv_n, current)}
        # Presentation: a full-sentence answer in LaTeX (money and
        # entity names in math mode) ahead of the structured record,
        # plus one-tap actions to persist inferred aliases - the
        # chat surface renders `answer`, buttons carry `actions`.
        def _tex(s):
            return (str(s).replace("\\", " ").replace("_", "\\_")
                    .replace("&", "\\&").replace("$", "\\$"))
        _amt = "\\$%s" % (format(total, ",") if isinstance(total, int)
                          else total)
        result["answer"] = (
            "The sales of $\\text{%s}$ total $%s$ across %d record(s). %s"
            % (_tex(current), _amt, len(matched) + csv_n,
               " ".join(steps)))
        _actions = []
        for _i, _st in enumerate(steps):
            _m = re.match(r"inferred: (.+?) ≈ (.+?) \(", _st)
            if _m:
                _actions.append({
                    "id": "persist-alias-%d" % _i,
                    "label": "Save $\\text{%s} = \\text{%s}$ permanently"
                             % (_tex(_m.group(1)), _tex(_m.group(2))),
                    "action": "persist_alias",
                    "from": _m.group(1), "to": _m.group(2)})
        if _actions:
            result["actions"] = _actions
        if warnings:
            result["warnings"] = warnings
            result["answer"] += "\n" + _warn_section(warnings)
        return result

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
        """A fingerprint of one answer's claim, computable outside REBAR.

        Anyone holding the answer can read the archive and recompute this,
        which is what makes the claim checkable rather than merely confident.
        `verify_answer.py` does exactly that, sharing no code with this method.
        """
        import hashlib
        body = json.dumps({"tool": tool, "id": str(rec.get("id")),
                           "fields": self._project(tool, rec)},
                          sort_keys=True, default=str)
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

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
