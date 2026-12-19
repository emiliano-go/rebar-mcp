"""Routines (ToolCtl mixin)."""
import hashlib
import json
import os
import re
import time

from core_py import capture# noqa: F401
from core_py import sqlite_store
from core_py.reason_chain import facts_chain


from tools import db_tool# noqa: F401
from core_py.shared import (BUILTIN_SPECS, LEARN_STOP, WEB_RE, _ABSENT,
                     _lesson_subject_phrase, _noun_rx)


def _plain(text):
    """The same letters without their accents, for matching either spelling.

    A Spanish keyboard types "cuanto gasté"; a hurried one types "cuanto gaste".
    A guard that recognises one spelling and not the other fails for exactly the
    people it exists to protect.
    """
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", text or "")
                   if not unicodedata.combining(c))


_ES_ASK = re.compile(r"\b(?:cuanto|cuanta|cuantos|cuantas|cuando|donde|que|"
                     r"cual|cuales|quien|quienes|como)\b")


_ES_MINE = re.compile(r"\b(?:mi|mis|mio|mia|mios|mias|nuestro|nuestra|"
                      r"nuestros|nuestras|yo|conmigo)\b")


_ES_DID = re.compile(r"\b(?:gaste|compre|pague|anote|guarde|tome|pedi|pido|"
                     r"debo|tengo|tuve|recibi|envie)\b")


_ES_HOWTO = re.compile(r"^(?:como|que\s+(?:puedo|debo|hago|necesito)|"
                       r"donde\s+puedo|para\s+que)\b")


# English opens a question the same way the Spanish battery does. The
# how-to arm is what keeps "how do I fix my bike chain" a searchable
# question: it is a request for instructions, not for something the
# owner's own store holds. "where do I live" is the opposite shape and
# has to read as personal even though it carries no possessive.
_EN_ASK = re.compile(r"^(?:what|who|where|when|which|whose|how|why|am|did|"
                     r"do|does|is|are|was|were|have|has|had)\b")

_EN_HOWTO = re.compile(r"^(?:how\s+(?:do|can|could|should|would|must)\b"
                       r"|(?:what|where|which)\s+(?:can|could|should|"
                       r"would)\s+i\b)")


WHAT_IS_RE = re.compile(r"\bwhat(?:'s| is| are| was| were)\b", re.I)


JOBS_SCHED_RE = re.compile(
    r"\b(daily|every day|weekday|weekdays|hourly|every (\d+) minutes?)\b",
    re.I)


JOBS_TIME_RE = re.compile(r"\bat (\d{1,2})(?::(\d{2}))?\s*([ap])?m?\b", re.I)


JOBS_DIGEST_RE = re.compile(r"\bdigests?\b", re.I)


JOBS_TARGET_RE = re.compile(
    r"\b(?:of|from|in)\s+((?:/|\./|~/)[\w./-]+)\b", re.I)


JOBS_LIST_RE = re.compile(
    r"^(?:what|which|list|show)\b.*\b(?:jobs|digests|standing orders)\b"
    r"|^my (?:jobs|digests)\b", re.I)


JOBS_CANCEL_RE = re.compile(
    r"^(?:cancel|stop|pause|remove|delete)\b.*\b(?:job|digest|reminder)\b"
    r"(?:\s+(j\d+\b))?[.?!]?$", re.I)


JOBS_REMIND_RE = re.compile(
    r"^remind me to (.+?)\s+(?:(daily|every day|weekdays?)\s+)?"
    r"at (\d{1,2})(?::(\d{2}))?\s*([ap])?m?[.?!]?$", re.I)


JOBS_REMIND_DATE_RE = re.compile(
    r"^remind me to (.+?)\s+(?:on\s+|next\s+)?"
    r"(today|tonight|tomorrow|monday|tuesday|wednesday|thursday|"
    r"friday|saturday|sunday)"
    r"(?:\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap])?m?)?[.?!]?$", re.I)

# A reminder with an absolute date ("on 2026-12-20 at 9am" or "20/12/2026").
# Checked before the day-word grammar: "on 2026-12-20" carries no day word, so
# the older pattern would keep the date inside the note and schedule the
# reminder for the next time that clock time comes round instead.
JOBS_REMIND_ABS_RE = re.compile(
    r"^remind me to (.+?)\s+(?:on\s+|for\s+)?"
    r"(\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4})"
    r"(?:\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap])?m?)?[.?!]?$", re.I)

# "schedule a reminder to follow up with Acme ..." is the same standing job
# with a different opening. Normalised to the remind-me grammar so every
# reminder pattern keeps one meaning; an explicit meeting still says meeting.
JOBS_REMIND_OPEN_RE = re.compile(
    r"^(?:schedule|set|create|add)\s+(?:a|the)?\s*reminder\s+to\s+", re.I)


JOBS_MAX_PER_USER = 25  # standing orders are cheap, not unbounded


class RoutinesMixin:
    def _write_export(self, fmt):
        """Materialise the last export payload as a downloadable file."""
        from tools import export_files
        exp = self._last_export or {}
        # a source name may carry a newline (a filename can): in a markdown
        # heading or a PDF text line it would split the title in two
        title = " ".join(str(exp.get("title") or "").splitlines())
        slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
        # two long titles that agree for the first 60 characters used to share
        # one path, so the second export silently replaced the first; the hash
        # keeps them apart while the same title stays idempotent
        if len(slug) > 60:
            slug = "%s-%s" % (slug[:51],
                              hashlib.sha1(title.encode("utf-8")).hexdigest()[:8])
        slug = slug or "export"
        edir = os.path.join(self.data, "exports")
        os.makedirs(edir, exist_ok=True)
        path = os.path.join(edir, "%s.%s" % (slug, fmt))
        if os.path.islink(path):
            # a link planted at the export's own name would make the writer
            # truncate whatever it points at; the export is a fresh file
            os.unlink(path)
        export_files.write_any(path, fmt, title,
                               exp.get("headers") or [],
                               exp.get("rows") or [])
        label = {"xlsx": "XLSX", "csv": "CSV", "pdf": "PDF",
                 "docx": "DOCX", "md": "Markdown", "json": "JSON"}.get(
                     fmt, fmt.upper())
        return {"format": fmt, "path": path,
                "label": "Download %s" % label}

    def _surface(self, name):
        """The declared surface, or {} when the registry does not describe it.

        Surfaces are the answer paths that are not record tools: the open web,
        the documentary archive, smalltalk. The declaration says where an
        answer comes from, what counts as evidence for it, and whether it may
        answer a question about the user's own records. An undeclared surface
        reads as {}, and every guard that uses one fails closed on that.
        """
        return (self.registry.get("surfaces") or {}).get(name) or {}

    def _personal_ask(self, text):
        """True when the turn asks about the user's own records.

        "what is my wifi", "where is my passport", "how many meds do I
        take": the answer can only come from the user's own store, so a web
        result is never an acceptable source for it. A miss on one of these
        is an honest abstain, not a reason to go looking on the internet.

        The rule has to hold in the language the person asks in, and until
        08/12/26 this guard only spoke English. "cuanto gaste en total" has no
        word for "I" anywhere in it, so nothing here matched, and the question
        left for the open web, which answered it with strangers' words about
        metabolic rate under citations that made them look like an answer to the
        question asked.

        The repair on that day was a shape test - an interrogative plus a
        possessive or a first-person verb - and measured over sixteen Spanish
        sentences it was wrong in both directions at once: "mis gastos de este
        mes" has no question word and went to the search engine anyway, while
        "como arreglo la cadena de mi bicicleta" was refused for the possessive
        in it. A possessive with no question word is a lookup written as a noun
        phrase, and a possessive inside a how-to is not, which is the line
        English already draws at "how do I fix my bike chain".

        Two sentences are refused on purpose because nothing here can tell them
        apart from a lookup: "cual es la capital de mi pais" and "que significa
        la palabra mi" both read as questions about the asker's world. The cost
        of being wrong that way is a refusal the person can rephrase; the cost
        of the other way is a confident answer from strangers.
        """
        low = re.sub(r"\s+", " ", (text or "").lower()).strip()
        flat = _plain(low)
        if re.search(r"\b(?:my|our|mine|ours)\b", flat):
            if re.match(r"^(?:what|who|where|when|which|whose)"
                        r"(?:'s|\s+(?:is|are|was|were))\b", flat):
                return True
            if re.match(r"^how (?:many|much)\b[^?]*\b(?:do|does|did|have)\b",
                        flat):
                return True
            if re.match(r"^(?:show|list|tell) (?:me )?(?:my|our)\b", flat):
                return True
        if (_EN_ASK.match(flat) and re.search(r"\bi\b", flat)
                and not _EN_HOWTO.match(flat)):
            # "where do I live", "what do I have": the first person is a
            # pronoun rather than a possessive, and the answer can only
            # come from the owner's own store. The Spanish half always
            # read "yo" this way; English did not, so the same question
            # was refused in one language and searched in the other.
            return True
        mine = bool(_ES_MINE.search(flat))
        asks = bool(_ES_ASK.search(flat))
        if mine and not asks:
            # "mi lista de compras", "mis gastos de este mes": a lookup written
            # as a noun phrase, with no question in it to answer from the web
            return True
        if asks and not _ES_HOWTO.match(flat) and (mine
                                                   or _ES_DID.search(flat)):
            return True
        return False

    def _personal_statement(self, text):
        """The store a plainly stated fact belongs in, or None.

        A sentence the owner states about their own world names no tool, so
        routing finds nothing, and the last resort used to hand it to the open
        web: "my bike is blue" came back as strangers' words about bicycles,
        with citations that made it look like an answer, and the owner's own
        sentence was transmitted to a search engine on the way. The cue
        ("remember that ...") was doing work it should not have to do.

        Only the shape "my <thing> is <value>" is claimed here, because it is
        the one the facts store already reads as a topic and a value, and only
        when nothing else routed: "my meeting is at 3pm" belongs to meetings,
        which claims it first. A statement naming something that looks like a
        secret is still refused by the facts store, which is the answer such a
        sentence should get - a refusal, never a lookup.
        """
        low = re.sub(r"\s+", " ", (text or "").lower()).strip()
        if not low or low.endswith("?"):
            return None
        if re.match(r"^(?:what|who|where|when|which|whose|how|why|is|are|was|"
                    r"do|does|did|can|could|should|would|list|show)\b", low):
            return None
        m = re.match(r"^(?:my|our)\s+([a-z0-9][a-z0-9'\- ]{0,40}?)\s+"
                     r"(?:is|are|was|were)\s+(\S.{0,80})$", low)
        if not m:
            return None
        words = m.group(1).strip().split()
        if not words or len(words) > 3:
            return None
        if set(words) & LEARN_STOP:
            return None
        return "facts" if "facts" in (self.tools or {}) else None

    def _web_answer(self, text):
        """Fetch-and-condense web lookup (web_fetch.condense). Abstains
        honestly when the proxy is down or returns nothing; never
        records - a lookup leaves no trace in the archives."""
        m = WEB_RE.search(text.strip())
        if not m:
            return None
        q = next((g for g in m.groups() if g), "").strip(" \t.,;:!?\"'")
        if not q:
            return None
        if q.lower() in ("it", "that", "this", "them", "him", "her") \
                and (self._last_question or ""):
            # pronoun binding: "search the web for it" carries the last
            # question the user asked, not the literal word "it"
            q = self._last_question
        return self._web_lookup(q, resort=False)

    def _web_lookup(self, q, resort=False):
        """One read-only search-proxy lookup, shared by the explicit web
        command and the last-resort fallback. Nothing is ever recorded."""
        q = (q or "").strip(" \t.,;:!?\"'")
        if not q:
            return None
        ok, note = self.policy.allowed(self.user, {
            "kind": "web", "tool": "web", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["web"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "web", "action": "query", "note": note}
        try:
            try:
                import web_fetch
            except ImportError:
                web_fetch = _ABSENT
            res = web_fetch.condense(q)
            st, value, src = res[0], res[1], res[2]
            hits = res[3] if len(res) > 3 else []
        except Exception as e:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "web model error: %s" % e, "tool": "web",
                    "action": "query"}
        if st != "answer":
            return {"status": "abstain", "reason": "no_tool",
                    "detail": value, "tool": "web", "action": "query"}
        out = {"status": "done", "tool": "web", "action": "query",
               "query": q, "value": value, "source": src}
        # a cited summary when the condenser handed back structured rows;
        # the raw condensation stays on the dict as the fallback view
        try:
            if hits:
                summ, srcs = web_fetch.digest(q, hits)
                if summ:
                    out["summary"] = summ
                    out["sources"] = srcs
        except Exception:
            pass
        # the hits the answer actually showed, with the source lines it
        # printed, kept for a follow-up to elaborate on
        try:
            import cited_material as _cited
            _cites = ([ln for ln in (out.get("sources") or "").splitlines()
                       if ln.strip()]
                      or ([out["source"]] if out.get("source") else []))
            _cited.note_web(q, hits, _cites)
        except Exception:
            pass
        if resort:
            out["resort"] = True
        return out

    def _facts_first(self, text):
        """Possessive what-is questions about a topic the user has TAUGHT
        answer from personal facts before the document archive gets a
        chance: taught ground         truth outranks retrieved documents. Fires on possessive
        what-is questions with a matching fact, and as a fallback on
        any interrogative naming a taught topic or value word;
        everything else falls through to the archive unchanged."""
        if "facts" not in self.tools:
            return None
        low_t = text.lower()

        def _ordered(hits):
            hits = sorted(hits, key=lambda r: str(r.get("valid_from", "")))
            if not re.search(r"\b(first|earliest|oldest)\b", low_t):
                hits.reverse()
            return hits

        def _done(hits):
            return {"status": "done", "tool": "facts", "action": "query",
                    "records": _ordered(hits)}

        _pref = re.search(
            r"what (?:do|did) i (like|love|prefer|enjoy|hate|dislike)", low_t)
        if _pref:
            _want = ("dislike" if _pref.group(1) in ("hate", "dislike")
                     else "preference")
            _hits = [r for r in self._read("facts")
                     if _want in str(r.get("title", "")).lower()]
            return _done(_hits) if _hits else None
        _loc = re.search(r"where do i (live|work)", low_t)
        if _loc:
            _want = "city" if _loc.group(1) == "live" else "workplace"
            _hits = [r for r in self._read("facts")
                     if _want in str(r.get("title", "")).lower()]
            return _done(_hits) if _hits else None
        hits = []
        if WHAT_IS_RE.search(text) and " my " in " %s " % low_t:
            m = re.search(r"\bmy\s+(.+?)\s*(?:\?|$)", low_t.strip())
            if m:
                words = re.findall(r"[a-z0-9]+", m.group(1))
                if words:
                    last_w = words[-1]
                    nouns = (self.ex_keyword(text, "facts").get("specific") or [])
                    for r in self._read("facts"):
                        title = str(r.get("title", "")).lower()
                        if last_w not in title:
                            continue
                        if nouns and any(_noun_rx(n).search(title) for n in nouns):
                            hits.append(r)
                        elif set(words) == set(re.findall(r"[a-z0-9]+", title)):
                            hits.append(r)
        if hits:
            return _done(hits)
        # A possessive chain ("Solar's provider's provider") is several reads
        # of the facts store. The flat matcher below only ever sees the first
        # hop, because that is the record sharing its words; walking the chain
        # here answers the question that was asked, and a chain that cannot be
        # finished refuses with the hops it did read instead of returning an
        # earlier hop as if it were the end.
        _chain = (facts_chain(self._read("facts"), text)
                  if os.environ.get("REBAR_FACTS_CHAIN", "1") == "1"
                  else None)
        if _chain is not None:
            if _chain["mode"] == "act":
                return {"status": "done", "tool": "facts",
                        "action": "query", "records": _chain["records"],
                        "rationale": _chain["steps"],
                        "note": "resolved: " + "; ".join(_chain["steps"])}
            if _chain.get("started"):
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "facts",
                        "note": ("the chain stopped at: %s"
                                 % "; ".join(_chain["steps"]))}
        if not re.search(r"\b(what|which|who|where|when|how)\b", low_t):
            return None
        # Bare what-is questions belong to the archive (with the facts
        # join attached downstream); this fallback exists for
        # temporal/comparative questions the archive cannot order.
        if self.docs is not None and not re.search(
                r"\b(first|earliest|oldest|earlier|later|before|after|when|how many|how long)\b",
                low_t):
            return None
        # Bare subjects belong to the archive (which appends any joined
        # fact itself); this broad fallback only speaks for temporal /
        # comparative questions, or when no archive is loaded at all.
        if not re.search(r"\b(first|earliest|latest|earlier|later|before|after|when|how many|how long)\b", low_t) \
                and getattr(self, "docs", None) is not None:
            return None
        _stop = {"what", "which", "who", "where", "when", "how", "many",
                 "much", "did", "got", "get", "was", "were", "are", "have",
                 "has", "had", "with", "from", "that", "this", "about",
                 "into", "over", "under", "first", "last", "new", "the",
                 "your", "you"}
        _qw = {w for w in re.findall(r"[a-z0-9]+", low_t)
               if len(w) >= 4 and w not in _stop}
        if not _qw:
            return None
        _hits = []
        for r in self._read("facts"):
            _title = str(r.get("title", "")).lower()
            _tw = set(re.findall(r"[a-z0-9]+", _title))
            _vw = set(re.findall(r"[a-z0-9]+", str(r.get("value", "")).lower()))
            _vstrong = {w.lower()
                        for w in re.findall(r"[A-Za-z0-9]+", str(r.get("value", "")))
                        if w[:1].isupper() or any(ch.isdigit() for ch in w)}
            # A single head-word overlap is not evidence: bare subjects
            # ("what is the office") and different subjects ("my office
            # kitchen") must fall through to the archive / refusal, not
            # be answered with a stored fact about a neighbour topic.
            # Two title tokens, two value tokens, or one strong
            # (proper/digit, len>=4) value token are required.
            _vstrong4 = {w for w in (_qw & _vstrong) if len(w) >= 4}
            if (len(_qw & _tw) >= 2 or len(_qw & _vw) >= 2
                    or _vstrong4):
                _hits.append(r)
        return _done(_hits) if _hits else None

    def _named_subject(self, text, t):
        """The person a lesson names, when the lesson is about someone else.

        rebar's facts are about their owner: a topic comes from "my <noun>", so
        "remember that my sister is Ana" is teachable and "remember that Ana is
        a crane operator" is not, because no possessive names a subject and the
        name is one the registry has never heard of. Such a sentence fell
        through to the web, which answered a question about a person with a
        stranger's biography.

        The subject is what stands in front of " is ", with the teaching words
        and a leading article taken off, so "Ana is ...", "my friend Ana is ..."
        and "remember that Ana is ..." all name the same record.
        """
        if not t.get("unique_topic"):
            return None
        subject = _lesson_subject_phrase(text)
        if not subject:
            return None
        subject = re.sub(r"^(?:my|our|their|the|a|an)\s+", "", subject)
        words = re.findall(r"[a-z0-9][a-z0-9'\-]*", subject)
        if not words or len(words) > 3:
            return None
        if set(words) & (LEARN_STOP - {"my"}):
            return None
        if words[0] in ("what", "who", "where", "when", "which", "how", "why",
                        "do", "does", "did", "can", "could", "should", "would"):
            return None
        return " ".join(words)

    def _help_card(self):
        """Capability card, taught by canonical example. Data-driven where
        the data exists (the registry tool list); the parts that live
        outside the registry are listed by their own grammar."""
        names = [t["name"] for t in self.registry["tools"]]
        card = [
            {"section": "what",
             "text": ("Local recall and tool engine. I copy, rename and "
                      "retrieve - nothing is invented, and every answer "
                      "cites its source.")},
            {"section": "personal facts",
             "example": "remember that my sister is Maria",
             "then": "what is my sister's name"},
            {"section": "documents",
             "example": "read the documents in /abs/path/to/folder",
             "then": "ask e.g. when is the dentist appointment",
             "end": "forget the documents"},
            {"section": "web lookup",
             "example": "search the web for world cup 2022 winner",
             "then": "google <question> | find <thing> online"},
            {"section": "scaffold a whole app",
             "example": ("scaffold reviews_app from docs_src/"
                         "bigger_applications renaming users to reviews "
                         "everywhere")},
            {"section": "stamp one file",
             "example": ("generate audit_cmd from commands/check_cmd.py "
                         "renaming check to audit")},
            {"section": "review code",
             "example": "review app/main.py",
             "then": "review the app (whole loaded archive)"},
            {"section": "pr + maintainer",
             "example": ("what changed since HEAD~1 / "
                         "review my changes"),
             "then": ("what needs review (repo triage) / todo list / "
                      "outline app/main.py")},
            {"section": "dev workflows",
             "example": ("write tests for routers/users.py (copies "
                         "the repo's test style + signature smoke "
                         "tests) / what broke (run the tests, anchor "
                         "the traceback)"),
             "then": ("assemble staff.py from users.py and admin.py "
                      "(one file, N templates) / docstring coverage / "
                      "review gpg.py for security (bandit rules) / hunt bugs in gpg.py (corpus shape stats) / "
                      "plan app: component lines ... end (pseudocode compiled against the archive)")},
            {"section": "tools",
             "names": names,
             "example": "add milk to my shopping list"},
            {"section": "confirm gate",
             "text": ("edits and deletes always ask first - reply confirm "
                      "or decline")},
        ]
        return {"status": "done", "tool": "help", "action": "card",
                "card": card}

    def _status_card(self):
        """What is actually loaded and on record - display only."""
        counts = {}
        for t in self.registry["tools"]:
            try:
                counts[t["name"]] = len(self._read(t["name"]))
            except Exception:
                counts[t["name"]] = 0
        d = {"status": "done", "tool": "status", "action": "card",
             "user": self.user, "counts": counts}
        if self.docs is not None:
            d["docs"] = {"files": len(self.docs["files"]),
                         "bytes": len(self.docs.get("doc") or ""),
                         "source": self.docs["source"]}
        elif os.path.exists(self._docs_manifest_path()):
            try:
                man = json.load(open(self._docs_manifest_path()))
                d["docs"] = {"source": man.get("paths", []),
                             "note": "registered; loads on first use"}
            except Exception:
                pass
        if self.pending:
            p = self.pending
            d["pending"] = "%s %s" % (p.get("tool", "?"),
                                     p.get("action", "?"))
        return d

    def target_changes(self, tool, target):
        """Classify an edit target ('to X') against the tool's field types."""
        t = self.tools[tool]
        for f, ftype in t["fields"].items():
            # A meta field is never something a user edits. Taking the first
            # extractor that fired handed "update my wifi to net7" the change
            # {"source": "user"}: a fact update quietly rewrote provenance
            # instead of the value.
            if f in ("item", "title", "id", "source"):
                continue
            fn = getattr(self, "ex_" + ftype, None)
            if not fn:
                continue
            v = fn(target)
            if v is None and ftype == "person" \
                    and getattr(self, "_assign_target", False):
                # "assign the login issue to Pablo": the target is already
                # the person, with no "with" anchor for the extractor
                v = self._snap_person(target.strip())
            if v is None and ftype == "place":
                # a place extractor wants its preposition ("in Berlin"), but
                # an edit target is already the value: "move Ana to Berlin"
                # named the city and nothing else. Adding the frame here
                # keeps create extraction unchanged.
                v = fn("in " + target)
            if v is not None:
                changes = {f: v}
                # "to Monday at 9am" names a day AND a clock; taking only the
                # date moved the meeting and silently dropped 09:00
                if f == "date" and "time" in t["fields"]:
                    tv = getattr(self, "ex_" + t["fields"]["time"], None)
                    if tv is not None:
                        tvv = tv(target)
                        if tvv is not None:
                            changes["time"] = tvv
                return changes
        # A fact's target IS its value: "update my wifi to net7" has no
        # amount, date or name to parse, and the value parser wants an
        # "is X" shape. Falling back to the raw target keeps the update
        # addressable instead of abstaining with unsupported_field.
        if t["fields"].get("value") == "value" and target and target.strip():
            return {"value": target.strip()}
        return None

    def _smalltalk(self, low):
        """Bare-phrase greeting layer. Punctuation is stripped (not
        replaced by spaces, so "what's up" -> "whats up"), whitespace
        collapsed; the result must equal a registry phrase exactly."""
        # Code intent is never smalltalk: "write a function to sort a
        # list in python" must fall through to the code lane even if a
        # registry phrase ever overlaps. The doorman stays a doorman.
        from tools.docs_layer import _CODE_INTENT_RE
        if _CODE_INTENT_RE.search(low or ""):
            return None
        reg = self.registry.get("smalltalk") or {}
        if not reg:
            return None
        norm = re.sub(r"[^a-z0-9 ]+", "", low)
        norm = re.sub(r"\s+", " ", norm).strip()
        reply = reg.get(norm)
        if not reply:
            return None
        # the assistant's name is deployment configuration, not prose: the
        # registry phrase carries {name} and this fills it. Default Rebar.
        return reply.replace("{name}", os.environ.get("REBAR_NAME", "Rebar"))

    def _jobs_get(self):
        """All records of the jobs archive, applications and standing jobs.

        Storage is SQLite, so the jobs tool's archive is the one place both
        shapes live: reading jobs.json directly left the list answer citing
        records the verifier could not find in the store, and every tick
        rewrote a file nothing else read.
        """
        if getattr(self, "_jobs_cache", None) is None:
            self._jobs_cache = self._load_raw("jobs")
            self._jobs_seen_ids = {j.get("id") for j in self._jobs_cache
                                    if isinstance(j, dict) and "schedule" in j}
        return self._jobs_cache

    def _jobs_standing(self):
        """The records that are standing jobs, by the file's own rule.

        The jobs archive holds two shapes: standing jobs this engine created, and
        job-APPLICATION records owned by the jobs tool, which carry a title and
        nothing else. A standing job is exactly a record that carries a
        schedule. The list has always read the file that way and the tick did
        not, so the tick read `job["schedule"]` off an application record and six
        of them stopped every standing job, once a minute, as a log line that
        named neither the cause nor the consequence (08/12/26). Two paths asking
        the same question of the same file now ask it once.
        """
        return [j for j in self._jobs_get()
                if isinstance(j, dict) and "schedule" in j]

    def _jobs_save(self):
        # Merge with whatever the archive holds now: CRUD creates append
        # job-application records through _load/_save, bypassing this
        # cache, and dumping the cache wholesale silently deleted them
        # on the next tick save. Standing jobs deleted from the cache
        # stay deleted (their ids are in _jobs_seen_ids); standing
        # records created outside the cache since the load are kept.
        if getattr(self, "_jobs_cache", None) is None:
            self._jobs_get()
        try:
            fresh = self._load_raw("jobs")
        except Exception:
            fresh = []
        cache = self._jobs_cache or []
        cache_ids = {j.get("id") for j in cache if isinstance(j, dict)}
        seen = getattr(self, "_jobs_seen_ids", set())
        # Partition, never union wholesale: the cache holds the whole
        # archive as loaded (applications included), so merging fresh
        # applications PLUS the whole cache duplicates them on every
        # save (the 10/12/26 doubling: 6 records -> 4.2 GB).
        # Applications come from the fresh archive only; standing jobs
        # come from the cache, plus externally-created ones (ids the
        # cache never saw). Deletions: seen-but-not-in-cache stays out.
        apps = [r for r in fresh
                if not (isinstance(r, dict) and "schedule" in r)]
        external = [r for r in fresh
                    if isinstance(r, dict) and "schedule" in r
                    and r.get("id") not in seen
                    and r.get("id") not in cache_ids]
        standing = [j for j in cache
                    if isinstance(j, dict) and "schedule" in j]
        merged = apps + external + standing
        self._save("jobs", merged)
        self._jobs_cache = merged
        self._jobs_seen_ids = {j.get("id") for j in merged
                                if isinstance(j, dict) and "schedule" in j}

    def _jobs_next_id(self):
        n = 0
        for j in self._jobs_get():
            m = re.match(r"j(\d+)$", j.get("id", ""))
            if m:
                n = max(n, int(m.group(1)))
        return "j%d" % (n + 1)

    @staticmethod
    def _jobs_hhmm(h, mm, ap):
        h = int(h)
        mm = int(mm or 0)
        if ap and ap.lower() == "p" and h < 12:
            h += 12
        if ap and ap.lower() == "a" and h == 12:
            h = 0
        return h % 24, mm

    def _jobs_desc(self, job):
        sch = job["schedule"]
        if sch["kind"] == "interval":
            when = "every %d minutes" % sch["minutes"]
        elif sch["kind"] == "once":
            from datetime import datetime
            when = "once at %s" % datetime.fromtimestamp(
                sch["ts"]).strftime("%d/%m/%y %H:%M")
        else:
            when = "%s at %02d:%02d" % (sch["kind"],
                                        sch.get("hh", 8), sch.get("mm", 0))
        if job["kind"] == "remind":
            what = "remind me to %s" % job["note"]
        elif job["kind"] == "docs":
            what = "digest what changed in %s" % job["target"]
        else:
            what = "morning digest"
        return "%s (%s)" % (what, when)

    def _jobs_command(self, text, low):
        """Returns a response dict when the message is a jobs command,
        None when it is not (routing proceeds normally)."""
        s = JOBS_REMIND_OPEN_RE.sub("remind me to ", text.strip())
        ma = JOBS_REMIND_ABS_RE.match(s)
        if ma:
            note = ma.group(1).strip()
            from datetime import datetime
            if ma.group(3):
                hh, mm = self._jobs_hhmm(ma.group(3), ma.group(4),
                                         ma.group(5))
            else:
                hh, mm = 9, 0
            day = ma.group(2)
            if "/" in day:
                d, mth, yr = (int(p) for p in day.split("/"))
                day = "%04d-%02d-%02d" % (yr, mth, d)
            t = datetime.strptime("%s %02d:%02d" % (day, hh, mm),
                                  "%Y-%m-%d %H:%M")
            return self._jobs_pend({
                "kind": "remind", "note": note,
                "schedule": {"kind": "once", "ts": t.timestamp()}})
        md = JOBS_REMIND_DATE_RE.match(s)
        if md:
            note = md.group(1).strip()
            day = md.group(2).lower()
            from datetime import datetime, timedelta
            if md.group(3):
                hh, mm = self._jobs_hhmm(md.group(3), md.group(4),
                                         md.group(5))
            else:
                hh, mm = (20, 0) if day == "tonight" else (9, 0)
            from core_py.shared_words import _base_week, base_date
            _base = base_date()
            _week = _base_week()[1]
            t = datetime.strptime(
                "%s %02d:%02d" % (_week.get("today" if day == "tonight"
                                            else day, _base.isoformat()),
                                 hh, mm),
                "%Y-%m-%d %H:%M")
            now = datetime.now()
            if day == "tonight":
                if now >= t:
                    t += timedelta(days=1)
            else:
                # a named weekday recurs weekly: roll by weeks to the
                # next occurrence strictly after now, not one day
                while now >= t:
                    t += timedelta(days=7)
            return self._jobs_pend({
                "kind": "remind", "note": note,
                "schedule": {"kind": "once", "ts": t.timestamp()}})
        m = JOBS_REMIND_RE.match(s)
        if m:
            note = m.group(1).strip()
            hh, mm = self._jobs_hhmm(m.group(3), m.group(4), m.group(5))
            rec = (m.group(2) or "").lower()
            from datetime import datetime, timedelta
            now = datetime.now()
            if rec in ("daily", "every day"):
                sched = {"kind": "daily", "hh": hh, "mm": mm}
            elif rec.startswith("weekday"):
                sched = {"kind": "weekdays", "hh": hh, "mm": mm}
            else:
                t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if now >= t:
                    t += timedelta(days=1)
                sched = {"kind": "once", "ts": t.timestamp()}
            return self._jobs_pend({
                "kind": "remind", "note": note, "schedule": sched})
        # "what jobs did I apply to" is the applications tracker (the jobs
        # tool), not the standing-jobs model: application phrasing falls
        # through to normal routing
        if JOBS_LIST_RE.match(s) and not re.search(r"\bappl(?:y|ied|ies|ication\w*)\b", s):
            jobs = self._jobs_standing()
            if not jobs:
                return {"status": "done", "tool": "jobs", "action": "query",
                        "records": [],
                        "reply": "no standing jobs. Say 'schedule a daily "
                                 "digest at 8am' or 'remind me to X at 6pm'."}
            return {"status": "done", "tool": "jobs", "action": "query",
                    "records": jobs,
                    "reply": "\n".join(
                        "%s - %s%s" % (j["id"], self._jobs_desc(j),
                                       "" if j.get("enabled", True)
                                       else " [done]")
                        for j in jobs)}
        if JOBS_CANCEL_RE.match(s):
            m = re.search(r"\b(j\d+)\b", s)
            # standing jobs only: an id that names a job-APPLICATION record is
            # not a job to cancel, and reading its schedule would raise
            jobs = self._jobs_standing()
            if not jobs:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "no standing jobs to cancel"}
            if m:
                tgt = [j for j in jobs if j["id"] == m.group(1)]
                if not tgt:
                    return {"status": "abstain", "reason": "no_tool",
                            "detail": "no job %s - say 'list my jobs'"
                                      % m.group(1)}
            else:
                tgt = [jobs[-1]]
            self.pending = {"action": "job_delete", "ids": [j["id"]
                                                           for j in tgt]}
            return {"status": "pending_confirm",
                    "note": "cancel %s (%s)? Reply confirm."
                            % (", ".join(j["id"] for j in tgt),
                               "; ".join(self._jobs_desc(j) for j in tgt))}
        if JOBS_DIGEST_RE.search(s) and JOBS_SCHED_RE.search(s):
            # standing jobs, not every record in the file: application records
            # share the archive and could not be cancelled to make room
            if len(self._jobs_standing()) >= JOBS_MAX_PER_USER:
                return {"status": "abstain", "reason": "unsupported",
                        "detail": "job limit reached (%d) - cancel one "
                                  "first" % JOBS_MAX_PER_USER}
            ms = JOBS_SCHED_RE.search(s)
            word = ms.group(1).lower()
            if word in ("daily", "every day"):
                kind = "daily"
            elif word.startswith("weekday"):
                kind = "weekdays"
            else:
                kind = "interval"
            hh, mm = 8, 0
            mt = JOBS_TIME_RE.search(s)
            if mt:
                hh, mm = self._jobs_hhmm(mt.group(1), mt.group(2), mt.group(3))
            elif kind == "interval":
                hh, mm = 0, int(ms.group(2) or 60)
            sched = ({"kind": "interval", "minutes": int(ms.group(2) or 60)}
                     if kind == "interval"
                     else {"kind": kind, "hh": hh, "mm": mm})
            mtp = JOBS_TARGET_RE.search(s)
            if mtp and os.path.isdir(mtp.group(1)):
                ok, note = self.policy.allowed(self.user, {
                    "kind": "docs", "tool": "docs", "action": "ingest",
                    "mutation": True, "path": mtp.group(1),
                    "spec": BUILTIN_SPECS["docs"]})
                if not ok:
                    return {"status": "abstain", "reason": "access_denied",
                            "tool": "jobs", "action": "create",
                            "note": note}
                spec = {"kind": "docs", "target": mtp.group(1),
                        "schedule": sched}
            elif mtp:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "'%s' is not a folder - a docs digest "
                                  "needs an existing path" % mtp.group(1)}
            else:
                spec = {"kind": "morning", "schedule": sched}
            return self._jobs_pend(spec)
        return None


    def consolidate_routines(self):
        """The organisation half: a word several people file the same way.

        A routine crosses people only on the same floor as a phrasing word, so
        one person's filing is never read as a group's convention, and an
        ambiguous word is dropped rather than averaged.
        """
        denied = self._cross_user_refusal("routine consolidation")
        if denied is not None:
            return denied
        org = self._org_name()
        if org is None:
            return {"org": None, "reason": "no org configured",
                    "routines": 0, "written": None}
        refused = self._org_learning_refusal("member")
        if refused is not None:
            refused.update({"routines": 0, "written": None})
            return refused
        denied = self._org_learning_denied("routines")
        if denied is not None:
            return denied
        base = os.path.join(self.root, "users")
        uids = self._org_member_uids()
        if uids is None:
            try:
                uids = sorted(os.listdir(base))
            except Exception:
                uids = []
        today = time.strftime("%Y-%m-%d")
        out = {}
        for uid in uids:
            user_dir = self._member_workspace(base, uid)
            if user_dir is None:
                continue
            for name in self.tools:
                try:
                    loaded = sqlite_store.load_records(user_dir, name)
                except Exception:
                    continue
                recs = loaded[1] if loaded else None
                if isinstance(recs, list):
                    self._count_filings(name, recs, out, uid=uid, today=today)
        keep = {}
        for tok, per in out.items():
            tools = {}
            for tname, ent in per.items():
                if (len(ent.get("users") or []) >= self.ORG_MIN_USERS
                        and ent.get("n", 0) >= self.ORG_MIN_USES):
                    tools[tname] = ent
            if tools:
                keep[tok] = tools
        self._org_routines_save(keep)
        self._org_learning_audit(self._org_name(), "learning.routines", None,
                                 {"routines": len(keep)})
        return {"org": org, "routines": len(keep),
                "written": self._org_routines_path(),
                "scope": ("legacy_all_workspaces"
                          if self._org_member_uids() is None
                          else "membership")}

    def _routine_tool(self, toks):
        """The tool this person files this word under, when only one tool fits.

        Reached only after every keyword, noun and slip has failed, so a stated
        tool always wins. A word needs the floor, most of its evidence on one
        tool, freshness, and a newest filing that agrees with the majority: a
        filing that contradicts it suspends the routine instead of being
        averaged away. Two words implying two tools means neither is settled,
        and the answer stays nothing.
        """
        implied = {}
        for get in (self._routines_get, self._org_routines_get):
            d = get() or {}
            for tok in toks:
                ent = d.get(tok)
                if not isinstance(ent, dict) or not ent:
                    continue
                live = dict((t, v) for t, v in ent.items()
                            if isinstance(v, dict)
                            and not self._routine_is_stale(v))
                if not live:
                    continue
                total = sum(int(v.get("n") or 0) for v in live.values())
                top = max(live, key=lambda t: int(live[t].get("n") or 0))
                n = int(live[top].get("n") or 0)
                newest = max(sorted(live),
                             key=lambda t: str(live[t].get("last") or ""))
                if (n < self.ROUTINE_MIN or total <= 0
                        or float(n) / total < self.ROUTINE_SHARE
                        or newest != top):
                    continue
                implied[tok] = top
            if implied:
                # a person's own filing settles it; the organisation answers
                # only for words this person has never filed
                break
        tools = set(implied.values())
        return tools.pop() if len(tools) == 1 else None

    def routine_report(self):
        mine = self._routines_get()
        return {"user": self.user, "routines": len(mine),
                "org": self._org_name(),
                "org_routines": len(self._org_routines_get()),
                "words": dict(sorted(mine.items()))}

    def metrics(self):
        """What the organ has learned about this workspace, as counts only.

        Every number here is a count of something already on disk, so the
        report cannot claim more than the files support. Request text lives in
        the journal and is never copied into this structure: the point is to
        see the shape of the learning, not to re-read what was asked.
        """
        denied = self._cross_user_refusal("workspace metrics")
        if denied is not None:
            return denied
        records = {}
        for name in sorted(self.tools):
            try:
                records[name] = len(self._read(name))
            except Exception:
                records[name] = 0
        try:
            users = len(os.listdir(os.path.join(self.root, "users")))
        except Exception:
            users = 1
        ents = self._org_entries()
        rows = capture.read(user=self.user)
        by = {}
        for r in rows:
            if isinstance(r, dict):
                k = str(r.get("verdict") or "unknown")
                by[k] = by.get(k, 0) + 1
        return {"user": self.user,
                "org": self._org_name(),
                "users": users,
                "records": dict((k, v) for k, v in records.items() if v),
                "records_total": sum(records.values()),
                "labels": len(self._labels_get()),
                "phrasing": len(self._phrasing_get()),
                "learned": len(self._learn_get()),
                "org_words": len(ents),
                "org_expired": len([w for w in ents
                                    if self._org_is_stale(ents[w])]),
                "journal_rows": len(rows),
                "journal": dict(sorted(by.items()))}

    @staticmethod
    def decision_key(r):
        """A comparable fingerprint of one turn's decision, or None.

        Deliberately coarse: the tool, the action and the stated fields. That
        is what "same decision" means to a person reading the journal, and it
        survives the wording differences that a decoder retrain introduces.
        """
        if not isinstance(r, dict):
            return None
        if r.get("status") == "abstain":
            return ("abstain", r.get("reason"))
        rec = r.get("record") or r.get("changes") or {}
        fields = tuple(sorted((str(k), str(v)) for k, v in rec.items()
                              if not str(k).startswith("_")
                              and str(k) not in ("id", "ts", "created")))
        return (r.get("tool"), r.get("action"), fields)

    def moment_set(self, rows=None, journal=None, limit=None, per_text=None):
        """Held out moments: journal rows that carry a hard outcome.

        A moment is one request the organ reacted to, together with the
        proposal that was recorded beside it. Only rows with both are
        measurable, because the check compares the two decisions. The set is
        ordered by time and capped per request and in total, so two people
        running the check over the same journal score the same moments in the
        same order, which is the property that makes a gate a gate.
        """
        lim = self.CHECK_MAX_MOMENTS if limit is None else int(limit)
        pt = self.CHECK_PER_TEXT if per_text is None else int(per_text)
        if rows is None:
            rows = capture.read(journal or None, user=self.user)
        usable = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            text = str(r.get("text") or "").strip()
            prop = str(r.get("proposal") or "").strip()
            if not text or not prop:
                continue
            if r.get("verdict") not in ("accepted", "rejected",
                                       "copy_rejected"):
                continue
            usable.append({"ts": float(r.get("ts") or 0), "text": text,
                           "proposal": prop, "verdict": r.get("verdict"),
                           "reason": r.get("reason")})
        usable.sort(key=lambda m: (m["ts"], m["text"]))
        seen, out = {}, []
        for m in usable:
            key = " ".join(m["text"].lower().split())
            if seen.get(key, 0) >= pt:
                continue
            seen[key] = seen.get(key, 0) + 1
            out.append(m)
            if len(out) >= lim:
                break
        return out

    def moment_score(self, moments, replay):
        """Wins and losses for a candidate, judged by the record.

        `replay(text)` returns a decision key. For every moment the candidate
        is run on the raw request and the recorded proposal is run the same
        way. Landing on the recorded proposal is a win where the record says
        that landing was right, and a loss where the record says it was wrong
        and the candidate repeats it. Nothing is invented; a row the engine
        cannot measure is counted as skipped rather than guessed at.

        Refuses under CHECK_MIN_MOMENTS because a gate that decides on three
        moments is not a gate, and Songe reaches the same floor from the other
        direction.
        """
        wins = losses = skipped = 0
        detail = []
        for m in moments:
            want = replay(m["proposal"])
            got = replay(m["text"])
            if want is None or got is None:
                skipped += 1
                continue
            agreed = (got == want)
            right = (m.get("verdict") == "accepted")
            if agreed == right:
                wins += 1
            else:
                losses += 1
                detail.append({"text": m.get("text"),
                               "verdict": m.get("verdict"),
                               "expected": want, "got": got})
        measured = wins + losses
        refused = measured < self.CHECK_MIN_MOMENTS
        return {"wins": wins, "losses": losses, "measured": measured,
                "skipped": skipped,
                "decision": ("refuse" if refused else
                             ("serve" if wins > losses else "hold")),
                "detail": detail[:20]}
