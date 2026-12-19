"""Routines (ToolCtl mixin)."""
import hashlib
import json
import os
import re
import shutil
import tempfile
import threading
import time

from core_py import capture# noqa: F401
from core_py import sqlite_store
from core_py.reason_chain import facts_chain


from tools import db_tool# noqa: F401
from core_py.shared import (BUILTIN_SPECS, LEARN_STOP, WEB_RE, _ABSENT,
                     _lesson_subject_phrase, _noun_rx)

#: Serializes the server-side moment replay. It swaps a process-global env
#: var (REBAR_CAPTURE) for the duration, so two replays must not overlap; the
#: check is an operator command, not a hot path.
_MOMENT_REPLAY_LOCK = threading.RLock()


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

class RoutinesJobsMixin:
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
        # Volatile bookkeeping is not a decision. `valid_from` is stamped with
        # the microsecond of the write, so two replays of the same repair never
        # agreed while it was compared - the gate read that as a loss on every
        # correct moment. The set is named rather than pattern-matched so a new
        # timestamp field has to be added deliberately.
        volatile = {"id", "ts", "created", "updated", "updated_at",
                    "valid_from", "valid_to"}
        fields = tuple(sorted((str(k), str(v)) for k, v in rec.items()
                              if not str(k).startswith("_")
                              and str(k) not in volatile))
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
    def _moment_replay(self, text):
        """Replay one text in a throwaway copy of this workspace.

        The copy is the point: a replay executes the repaired turn, and
        executing it against the live workspace would write the very record
        the check is judging. Only ``users`` and ``orgs`` are copied - the
        rest of the data root is not this session's. Returns the decision key,
        or None when the turn could not be measured.
        """
        run = tempfile.mkdtemp(prefix="rebar_moment_")
        try:
            for sub in ("users", "orgs"):
                src = os.path.join(self.root, sub)
                if os.path.isdir(src):
                    shutil.copytree(src, os.path.join(run, sub))
            fresh = type(self)(user=self.user, data=run)
            return self.decision_key(fresh.handle(text))
        except Exception:
            return None
        finally:
            shutil.rmtree(run, ignore_errors=True)

    def moment_score(self, moments, replay=None):
        """Wins and losses for a candidate, judged by the record.

        `replay(text)` returns a decision key. For every moment the candidate
        is run on the raw request and the recorded proposal is run the same
        way. Landing on the recorded proposal is a win where the record says
        that landing was right, and a loss where the record says it was wrong
        and the candidate repeats it. Nothing is invented; a row the engine
        cannot measure is counted as skipped rather than guessed at.

        A Python callable cannot cross the MCP wire, so a caller that has no
        local engine (the CLI over the proxy) omits `replay`: the replay then
        runs here, server-side, in an isolated copy. That is the same
        comparison, not a weaker one - both texts go through the same engine.

        Refuses under CHECK_MIN_MOMENTS because a gate that decides on three
        moments is not a gate, and Songe reaches the same floor from the other
        direction.
        """
        if replay is None:
            # The whole scoring run holds the lock and hides the capture file:
            # a replay is not a turn, and a process-global env var is the only
            # switch capture has. A concurrent live turn is not captured for
            # the duration of an operator's check - a small loss, and better
            # than teaching the journal from its own replays.
            with _MOMENT_REPLAY_LOCK:
                saved_capture = os.environ.pop("REBAR_CAPTURE", None)
                try:
                    return self._moment_score(moments, self._moment_replay)
                finally:
                    if saved_capture is not None:
                        os.environ["REBAR_CAPTURE"] = saved_capture
        return self._moment_score(moments, replay)

    def _moment_score(self, moments, replay):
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
