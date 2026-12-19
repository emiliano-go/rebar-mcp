"""The plan model: pseudocode turns resolved step by step (ToolCtl mixin)."""
import copy
import json
import os
import re
import sys

from core_py.shared import (CREATE_VERBS, DELETE_VERBS, EDIT_VERBS, QUERY_VERBS,
                     QUESTION_SHAPE, RE_ISO, RE_TIME, _cond_writes,
                     _noun_rx, _verb_hit)
from tools.lexicon import NUMBER_WORD_ALT, NUMBER_WORD_VALUES

# to the next step's text (pronoun substitution + date-offset arithmetic)
# - it never acts on its own, and an unresolvable reference becomes a
# specific question, never a guess.
PLAN_NUM = NUMBER_WORD_VALUES
PLAN_SPLIT_RE = re.compile(
    r"\s*(\.\s+|\?\s+|!\s+|,\s*then\s+|\bthen\b|\bafter that\b)\s*",
    re.I)
# A fragment that begins with a preposition is the rest of the clause before
# it, never a step of its own: "add milk! to my shopping list" split at the
# bang into "add milk" and "to my shopping list", and the second half ran as a
# subject-less step that asked for repair after the milk was already written.
_FRAGMENT_LEAD = re.compile(
    r"^\s*(?:to|for|with|from|on|in|at|of|about|by|into)\b", re.I)
# conditional plan: 'if <condition>, (then) <action>' - resolved at parse,
# never deferred: the user confirms the RESOLVED plan, not a hidden branch
IF_RE = re.compile(r"^\s*if\s+(.+?),\s*(?:then\s+)?(.+)$", re.IGNORECASE)
# a conditional that FOLLOWS other clauses ('add milk, then add eggs, and if
# milk is added then log lunch'). Tested before the splitter, because a
# conditional that reaches the splitter becomes part of its neighbour's
# wording and its consequence runs unconditionally.
PLAN_IF_RES = (
    re.compile(r"^if\s+(.+?)\s+then\s+(.+)$", re.IGNORECASE | re.DOTALL),
    re.compile(r"^if\s+(.+?),\s*(?:then\s+)?(.+)$", re.IGNORECASE | re.DOTALL),
)
from core_py.shared_words import COND_STOP, COND_TAIL_RE, PLAN_CMD  # noqa: F401
# ';' is deliberately NOT a split marker: it is the classic injection
# delimiter and rare as a real sequencing word in chat, so a payload
# carrying one stays a single hostile request and abstains inertly
# (holes P13) instead of shape-shifting into plan steps.
PLAN_OFFSET_RE = re.compile(
    r"\b(\d+|%s)\s+(days?|weeks?)\s+(before|after)\s+(.+)$" % NUMBER_WORD_ALT,
    re.I)
PLAN_PRONOUN_RE = re.compile(r"\b(?:that date|that day|that time|it|that)\b",
                             re.I)
# Taking a plan back. "cancel the plan" keeps what already ran (the long-
# standing meaning); these phrases also undo the steps that wrote something,
# newest first, each only while its row still holds what the step left.
PLAN_ABORT = frozenset((
    "undo the plan", "undo plan", "rollback the plan", "roll back the plan",
    "abort the plan", "cancel the plan and undo", "undo the plan changes"))
PLAN_STATUS = frozenset((
    "plan status", "whats the plan", "what is the plan",
    "status of the plan"))



class PlanMixin:
    def _plan_path(self):
        """The plan file of the person this turn belongs to.

        A plan is the owner's: its steps quote their requests and its
        confirmations act on their records. An organisation's workspace is
        shared by every member, so one plan.json there let one member read,
        continue or cancel another's plan. A member gets their own file; a
        person's own workspace keeps plan.json because it holds one person,
        and a service turn with no actor keeps it too.
        """
        user = str(getattr(self, "user", "") or "")
        actor = str(getattr(self, "actor", None) or "")
        if not actor or actor == user:
            return os.path.join(self.data, "plan.json")
        safe = re.sub(r"[^A-Za-z0-9._@-]+", "-", actor).strip(".-")[:64]
        return os.path.join(self.data, "plans", (safe or "member") + ".json")

    def _plan_undo_path(self):
        return os.path.join(self.data, "plan_undo.json")

    _PLAN_STATUS = ("pending", "done", "skipped", "repair", "confirm")

    def _plan_valid(self, got):
        """True when a stored plan has the shape the executor iterates.

        plan.json is a file in the workspace, so it can be truncated, edited
        or written by an older version. The executor assumes a list of step
        objects; handing it anything else raised on every following turn.
        """
        if not isinstance(got, dict):
            return False
        steps = got.get("steps")
        if not isinstance(steps, list):
            return False
        for step in steps:
            if not isinstance(step, dict):
                return False
            if not isinstance(step.get("text"), str) or not step["text"].strip():
                return False
            if step.get("status") not in self._PLAN_STATUS:
                return False
            if "if_idx" in step and not isinstance(step["if_idx"], int):
                return False
        bindings = got.get("bindings")
        if bindings is not None:
            if not isinstance(bindings, dict):
                return False
            if any(not isinstance(v, str) for v in bindings.values()):
                return False
        return True

    def _plan_read(self):
        try:
            if os.path.exists(self._plan_path()):
                with open(self._plan_path()) as fh:
                    got = json.load(fh)
                return got if self._plan_valid(got) else None
        except Exception:
            pass
        return None

    def _plan_load(self):
        self.plan = self._plan_read()
        # the base is what the file held when this copy was taken: a save
        # merges against it to keep another session's advancement
        self._plan_base = copy.deepcopy(self.plan)
        # the state the in-memory plan started from; a save merges against it
        # so another process's steps are not dropped by a stale copy
        self._plan_base = copy.deepcopy(self.plan)

    @staticmethod
    def _plan_step_key(step):
        if isinstance(step, dict):
            return step.get("text", repr(step))
        return repr(step)

    @staticmethod
    def _plan_merge_map(base, cache, fresh):
        out = dict(fresh)
        for k in base:
            if k not in cache:
                out.pop(k, None)
        for k, v in cache.items():
            if base.get(k) != v:
                out[k] = v
        return out

    def _plan_merge(self, base, cache, fresh):
        """Three-way merge of one plan store.

        The turn lock is shared for readers now, so two processes can hold a
        plan copy, change it and save. Steps are matched by their text: a
        step this process removed is dropped, a step it edited (status,
        result) wins over the fresh copy, a step it added is appended, and
        steps another process added meanwhile survive. Bindings merge like a
        small map. With no external change the caller writes the cache as-is.
        """
        base = base if isinstance(base, dict) else {}
        fresh = fresh if isinstance(fresh, dict) else {}
        key = self._plan_step_key
        base_steps = base.get("steps") or []
        cache_steps = cache.get("steps") or []
        fresh_steps = fresh.get("steps") or []
        base_map = {key(s): s for s in base_steps}
        cache_map = {key(s): s for s in cache_steps}
        deleted = {k for k in base_map if k not in cache_map}
        out, seen = [], set()
        for s in fresh_steps:
            k = key(s)
            if k in deleted or k in seen:
                continue
            seen.add(k)
            if k in cache_map and k in base_map \
                    and cache_map[k] != base_map[k]:
                out.append(cache_map[k])
            else:
                out.append(s)
        for s in cache_steps:
            k = key(s)
            if k in base_map or k in seen:
                continue
            seen.add(k)
            out.append(s)
        merged = dict(fresh)
        merged["steps"] = out
        merged["bindings"] = self._plan_merge_map(
            base.get("bindings") or {}, cache.get("bindings") or {},
            fresh.get("bindings") or {})
        # the undo trail is append-only while a plan runs: keep the longest
        # copy so a step another process completed is still reversible
        base_undo = base.get("undo") or []
        cache_undo = cache.get("undo") or []
        fresh_undo = fresh.get("undo") or []
        pick = cache_undo if len(cache_undo) >= len(fresh_undo) else fresh_undo
        merged["undo"] = pick if len(pick) >= len(base_undo) else base_undo
        return merged

    def _plan_save(self):
        try:
            # One read-modify-write under the cross-process write lock:
            # inside a turn the lock is held to turn end, outside one it
            # covers this save.
            self._mark_write()
            with self._write_guard():
                fresh = self._plan_read()
                base = getattr(self, "_plan_base", None)
                cache = self.plan
                if cache is None or fresh == base:
                    merged = cache
                else:
                    merged = self._plan_merge(base, cache, fresh)
                p = self._plan_path()
                if merged is None:
                    if os.path.exists(p):
                        os.remove(p)
                else:
                    parent = os.path.dirname(p)
                    if parent:
                        os.makedirs(parent, mode=0o700, exist_ok=True)
                    tmp = p + ".tmp"
                    with open(tmp, "w") as fh:
                        json.dump(merged, fh)
                    os.replace(tmp, p)
                self.plan = merged
                self._plan_base = copy.deepcopy(merged)
        except Exception as e:
            sys.stderr.write("rebar plan save failed: %s\n" % e)

    def _plan_word(self, s):
        """The word a step's status reads as.

        A condition that did not hold used to render as "done", which said the
        opposite of what happened: the step it guarded was visibly skipped
        while the condition carrying it claimed success. The verdict is stored
        on the step, so the reader is told which way the condition went
        instead of having to infer it from the step below.
        """
        res = s.get("result") or {}
        if s.get("status") == "done" and res.get("action") == "condition":
            return "met" if res.get("met") else "not met"
        return self._PLAN_WORD.get(s["status"], s["status"])

    def _plan_summary(self):
        """The plan as a person reads it.

        The status used to be printed as its raw token, so an answer came out
        as "1. [repair] how much did i spend on lunch" - the engine's own
        vocabulary in the reader's face. The token is still what the plan
        stores, so only the rendering changes; a status with no plain word
        keeps its token rather than inventing one.
        """
        return ["%d. %s - %s" % (i + 1, s["text"], self._plan_word(s))
                for i, s in enumerate(self.plan["steps"])]

    def _plan_refresh(self):
        """Take the plan another session may have advanced in the meantime.

        A plan is stored per owner, but each session holds its own copy: the
        session that confirms a pending step writes the plan and continues it,
        and a second session would otherwise replay the step it already did
        from a stale copy. Reading before deciding the turn makes the file the
        shared state it already is for `pending.json`."""
        fresh = self._plan_read()
        if fresh != self.plan:
            self.plan = fresh
            self._plan_base = copy.deepcopy(fresh)

    def _plan_awaits_answer(self):
        """Whether a repaired condition is waiting for a yes/no answer.

        The bare-confirm gate runs before the plan layer, so without this
        check a "yes" answering 'I can't tell whether ...' was consumed as
        a confirm with nothing pending, and the plan stayed stuck.
        """
        self._plan_refresh()
        p = self.plan
        return bool(p and any(
            s.get("status") == "repair" and s.get("kind") == "condition"
            for s in p.get("steps") or []))

    def _plan_begin(self, steps):
        """Start a plan.

        An undo entry left from an earlier turn belongs to that turn, not to
        this plan's first step, so it is dropped before the plan runs.
        """
        self._undo_entry = None
        self._plan_undo_write([])
        self.plan = {"steps": steps, "bindings": {}}

    def _plan_undo_read(self):
        """The undo trail of the last plan that ran, if it is still there."""
        try:
            with open(self._plan_undo_path()) as fh:
                got = json.load(fh)
            return got if isinstance(got, list) else []
        except Exception:
            return []

    def _plan_undo_write(self, entries):
        """Keep (or clear) the trail outside plan.json, which a finished
        plan deletes; a completed plan stays reversible until the next one."""
        if getattr(self, "_read_only", False):
            return
        path = self._plan_undo_path()
        try:
            if not entries:
                if os.path.exists(path):
                    os.remove(path)
                return
            tmp = path + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(entries, fh)
            os.replace(tmp, path)
        except Exception as e:
            sys.stderr.write("rebar plan undo save failed: %s\n" % e)

    def _plan_capture(self, p):
        """Keep the inverse of a step's write on the plan, for rollback.

        The single-step slot is left alone: a plain "undo" right after a plan
        keeps its old meaning (take back the last write). If that already
        happened, a later "undo the plan" refuses the entry instead of
        undoing it twice, because the row no longer holds what the step left.
        """
        entry = getattr(self, "_undo_entry", None)
        if not entry:
            return False
        entries = p.setdefault("undo", [])
        # A step that did not write leaves the slot holding the previous
        # step's entry; the same inverse twice would undo one change twice.
        if entries and (entries[-1] is entry or entries[-1] == entry):
            return False
        entries.append(entry)
        return True

    def _plan_undo_entries(self, entries):
        """Apply inverses newest first. Returns (done, refused) results."""
        done, refused = [], []
        for entry in reversed(entries):
            try:
                out = self._undo_apply(entry)
            except Exception as e:  # a rollback never crashes the turn
                out = {"status": "abstain", "reason": "error",
                       "tool": entry.get("tool"), "action": "undo",
                       "detail": str(e)}
            (done if out.get("status") == "done" else refused).append(out)
        return done, refused

    @staticmethod
    def _plan_undo_result(done, refused):
        return {"status": "done", "tool": "plan", "action": "undo",
                "undone": len(done), "refused": len(refused),
                "results": done + refused,
                "value": "Undid %d change(s) from this plan%s."
                         % (len(done),
                            "" if not refused else
                            "; left %d alone because the row changed"
                            % len(refused))}

    def _plan_rollback(self):
        """Undo the writes a plan completed, newest first, then drop it.

        Best effort by design: every entry is applied only while its row
        still holds what that step left, so a row changed by someone else is
        left alone and reported instead of being overwritten.
        """
        entries = list((self.plan or {}).get("undo") or [])
        if not entries:
            self.plan = None
            self._plan_save()
            return {"status": "abstain", "reason": "no_record",
                    "tool": "plan", "action": "undo",
                    "detail": "this plan made no change I can take back"}
        done, refused = self._plan_undo_entries(entries)
        self.plan = None
        self._plan_save()
        self._plan_undo_write([])
        return self._plan_undo_result(done, refused)

    def _plan_rollback_last(self):
        """Undo the plan that ran last, after it completed or was cancelled."""
        entries = self._plan_undo_read()
        if not entries:
            return {"status": "abstain", "reason": "no_record",
                    "tool": "plan", "action": "undo",
                    "detail": "no recent plan change to take back"}
        done, refused = self._plan_undo_entries(entries)
        self._plan_undo_write([])
        return self._plan_undo_result(done, refused)

    def _plan_turn(self, text, low):
        """Plan-layer entry point inside _handle. Returns a response dict
        when the plan model owns this turn, None to fall through."""
        self._plan_refresh()
        p = self.plan
        nrm = " ".join(re.sub(r"[.!?,;:'\"]+", " ", low).split())
        if p is None:
            if nrm in PLAN_ABORT:
                return self._plan_rollback_last()
            if nrm in PLAN_STATUS:
                entries = self._plan_undo_read()
                if entries:
                    return {"status": "done", "tool": "plan",
                            "action": "status", "plan": [], "undoable":
                            len(entries),
                            "note": "%d change(s) from the last plan can be "
                                    "undone: say 'undo the plan'."
                                    % len(entries)}
        if p is not None:
            # a step left in 'confirm' with no pending gate means the
            # confirm was declined or consumed: the plan pauses and the
            # step returns to pending (replay is explicit - "continue")
            if self.pending is None and any(
                    s["status"] == "confirm" for s in p["steps"]):
                for s in p["steps"]:
                    if s["status"] == "confirm":
                        s["status"] = "pending"
                self._plan_save()
            if nrm in PLAN_ABORT:
                return self._plan_rollback()
            if nrm in PLAN_CMD:
                if "cancel" in nrm or "drop the plan" in nrm:
                    kept = len(p.get("undo") or [])
                    if kept:
                        self._plan_undo_write(p.get("undo") or [])
                    self.plan = None
                    self._plan_save()
                    out = {"status": "done", "tool": "plan",
                           "action": "cancel"}
                    if kept:
                        out["note"] = ("%d change(s) already made were kept."
                                       " Say 'undo the plan' to take them "
                                       "back." % kept)
                    return out
                if nrm.startswith("skip"):
                    k = None
                    for i, s in enumerate(p["steps"]):
                        if s["status"] in ("pending", "repair"):
                            k = i
                            break
                    if k is None:
                        return {"status": "abstain", "reason": "no_tool",
                                "detail": "no step is waiting to be skipped"}
                    p["steps"][k]["status"] = "skipped"
                    self._plan_save()
                    return self._plan_run()
                if "continue" in nrm or "go on" in nrm:
                    return self._plan_run()
                return {"status": "done", "tool": "plan", "action": "status",
                        "plan": self._plan_summary(),
                        "undoable": len(p.get("undo") or [])}
            # conditionals never silently join an active plan: an 'if ...'
            # while steps are unfinished asks instead of executing the
            # branch clause as a plain step (the blind-create trap)
            if IF_RE.match(text.strip()) and any(
                    s["status"] in ("pending", "repair", "confirm")
                    for s in p["steps"]):
                return {"status": "plan_repair", "tool": "plan",
                        "reason": "plan_active",
                        "question": "A plan is still in progress. Finish it "
                                    "(or say 'cancel the plan'), then ask "
                                    "the conditional again.",
                        "plan": self._plan_summary()}
            # A repair owns the next turn only when that turn is an answer
            # to it: a restatement of the same step, or for a condition a
            # yes/no or a new 'if ...'. Any other request is the person
            # changing their mind; the unfinished plan is dropped (finished
            # steps are kept) and the request runs instead of being
            # swallowed behind the repair forever.
            j = next((i for i, s in enumerate(p["steps"])
                      if s["status"] == "repair"), None)
            if j is not None:
                step = p["steps"][j]
                has_verb = bool(_verb_hit(
                    low, CREATE_VERBS + EDIT_VERBS + DELETE_VERBS
                    + QUERY_VERBS)) or bool(QUESTION_SHAPE.search(low))
                if step.get("kind") == "condition":
                    answered = self._plan_condition_answer(text, low, step, p)
                    if answered is not None:
                        return answered
                elif has_verb and self._plan_is_restatement(
                        text, step.get("text")):
                    step["text"] = text
                    step["status"] = "pending"
                    self._plan_save()
                    return self._plan_run()
                elif has_verb and self._plan_matches_later_step(text, p, j):
                    # The person moved on to a later step instead of fixing
                    # the broken one ("add jam" while the delete of a
                    # nonexistent row waits). Skip the broken step and let
                    # the plan continue - dropping it would throw away the
                    # step they just named.
                    step["status"] = "skipped"
                    step["note"] = "skipped: the next request restated " \
                                   "another step"
                    self._plan_save()
                    return self._plan_run()
                elif has_verb:
                    return self._plan_drop_and_handle(text, p)
                # anything else is not a request (a side question, an
                # observation): answer it normally and keep the plan
                # paused, exactly as before
        # conditional: 'if <condition>, (then) <action>' resolves at parse
        # time; a finished plan never blocks one (only unfinished steps do)
        active = p is not None and any(
            s["status"] in ("pending", "repair", "confirm")
            for s in p["steps"])
        if not active and re.match(r"^\s*if\b", low):
            out = self._plan_conditional(text)
            if out is not None:
                return out
        # a conditional after other clauses compiles to a step of its own,
        # so its consequence cannot ride along inside a neighbour's wording
        if not active:
            csteps = self._plan_conditional_steps(text)
            if isinstance(csteps, dict):
                return csteps
            if csteps:
                self._plan_begin(csteps)
                self._plan_save()
                return self._plan_run()
        # compose: explicit sequencing, every clause carrying an action verb
        clauses = self._plan_split(text)
        if clauses:
            self._plan_begin([{"text": c, "status": "pending",
                               "result": None} for c in clauses])
            self._plan_save()
            return self._plan_run()
        # implicit two-step: a date offset over a queryable event phrase
        # ("schedule X three days before my dentist appointment") first
        # looks the event up, then rewrites the step against the found date
        steps2 = self._plan_implicit(text)
        if steps2:
            self._plan_begin([{"text": c, "status": "pending",
                               "result": None} for c in steps2])
            self._plan_save()
            return self._plan_run()
        return None

    def _plan_if_parts(self, text):
        """Find a conditional, wherever it sits in the request.

        Returns (head, cond, action), where head is empty for a leading 'if'.
        A comma-shaped leading conditional is resolved earlier by
        _plan_conditional; this catches the 'if X then Y' shape it declines,
        which otherwise falls through to the splitter and answers with
        'nothing on record' instead of asking about the condition."""
        for m in re.finditer(r"\bif\b", text, re.IGNORECASE):
            pos = m.start()
            tail = text[pos:]
            for rx in PLAN_IF_RES:
                cm = rx.match(tail)
                if not cm:
                    continue
                action = cm.group(2).strip()
                if _verb_hit(action.lower(), CREATE_VERBS + EDIT_VERBS
                             + DELETE_VERBS + QUERY_VERBS):
                    # the head ends at the connector, not after it: a
                    # dangling 'and' becomes a step's own wording
                    head = re.sub(r"[,\s]*\b(?:and|then|also)\s*$", "",
                                  text[:pos].strip(" ,;:."))
                    return (head, cm.group(1).strip(), action)
        return None

    def _plan_conditional_steps(self, text):
        """Steps for a request carrying a conditional after other work.

        The condition becomes a step of its own with a kind, never wording
        glued onto a neighbour: gluing is exactly how 'add eggs, and if milk
        is added' used to run its consequence unconditionally. Returns a
        response dict when the conditional must be refused, a list of steps
        when it compiles, None when there is no such conditional."""
        parts = self._plan_if_parts(text)
        if parts is None:
            return None
        head, cond, action = parts
        lowc = cond.lower()
        if (not QUESTION_SHAPE.search(lowc)
                and not lowc.startswith(QUERY_VERBS)
                and _cond_writes(cond)):
            return {"status": "abstain", "reason": "unsupported",
                    "tool": "plan",
                    "detail": "conditions are lookups only - '%s' would "
                              "write something. Drop the 'if' to run it, "
                              "or restate the condition as a question."
                              % cond}
        steps = []
        if head:
            steps.extend({"text": h, "status": "pending", "result": None}
                         for h in (self._plan_split(head) or [head]))
        cond_idx = len(steps)
        steps.append({"text": "if " + cond, "status": "pending",
                      "result": None, "kind": "condition", "cond": cond})
        for a in (self._plan_split(action) or [action]):
            steps.append({"text": a, "status": "pending", "result": None,
                          "if_idx": cond_idx})
        return steps

    def _plan_split(self, text):
        # captured separators sit at odd indices: raw[2i-1] is the boundary
        # that PRECEDES clause raw[2i]
        raw = [q.strip() for q in PLAN_SPLIT_RE.split(text)]
        verbs = CREATE_VERBS + EDIT_VERBS + DELETE_VERBS + QUERY_VERBS
        # a verbless fragment after a PUNCTUATION boundary is an
        # abbreviation piece ("Dra. Ruiz"), not a step: merge it back
        merged = []
        for i in range(0, len(raw), 2):
            clause = raw[i]
            if not clause:
                continue
            sep_before = raw[i - 1] if i > 0 else None
            if (merged and sep_before in (".", "?", "!")
                    and (_FRAGMENT_LEAD.match(clause)
                         or not _verb_hit(clause.lower(), verbs))):
                merged[-1] = merged[-1] + sep_before + " " + clause
            elif (merged and sep_before
                  and sep_before.strip().lower() == "after that"
                  and not _verb_hit(clause.lower(), verbs)):
                # 'three days after that at 16:00' is one clause with a
                # reference in it, not a boundary: splitting there cut the
                # time off the step and the whole plan was rejected.
                merged[-1] = merged[-1] + " after that " + clause
            else:
                merged.append(clause)
        if len(merged) < 2:
            # no explicit sequencing here - try the natural multi-intent
            # fallback ('A and B' with genuinely different intents)
            return self._plan_split_and(text)
        if len(merged) > 6:
            return None
        for c in merged:
            if not _verb_hit(c.lower(), verbs):
                return None
        return merged

    def _plan_clause_kind(self, clause):
        """The action a clause asks for, or None when it asks for nothing.

        A query only counts when the clause LEADS with it (a query verb or a
        question word). "bread to my shopping list" contains the noun
        "list", which is also a query verb, but it is the tail of the
        previous create - reading it as its own query turned "add milk and
        bread to my shopping list" from one multi-item create into a plan.
        """
        low = clause.lower()
        for name, verbs in (("delete", DELETE_VERBS), ("edit", EDIT_VERBS),
                            ("create", CREATE_VERBS)):
            if _verb_hit(low, verbs):
                return name
        if QUESTION_SHAPE.search(low) \
                or any(low.startswith(v) for v in QUERY_VERBS):
            return "query"
        return None

    def _plan_names_record(self, clause, tool):
        """Whether a destructive clause names what it would touch."""
        spec = (((self.tools.get(tool) or {}).get("nouns") or {})
                .get("specific") or [])
        low = clause.lower()
        if any(_noun_rx(n).search(low) for n in spec):
            return True
        # a pronoun refers to the record the previous step just made
        return bool(re.search(r"\b(it|that|this|them|those)\b", low))

    def _plan_split_and(self, text):
        """Natural multi-intent composition: 'A and B' composes when each
        clause carries an intent AND routes.

        Different tools always compose ('add milk and schedule a meeting').
        One tool composes only when the clauses ask different actions -
        'add milk and delete bread' is a chain, while 'add milk and eggs'
        stays one multi-item create. A verbless tail after a read-only
        clause inherits its action ('show my list and my tasks'), and a
        destructive tail must name a record, so an injection's 'delete all
        my records' never becomes an executable step by splitting.
        """
        cand = [c.strip(" .,!?") for c in
                re.split(r"\s+and\s+", text, flags=re.I)]
        cand = [c for c in cand if c]
        if not 2 <= len(cand) <= 4:
            return None
        kinds = []
        for i, c in enumerate(cand):
            kind = self._plan_clause_kind(c)
            if kind is None and kinds and kinds[-1] == "query" \
                    and self.route(c) is not None:
                # "show my shopping list and my tasks": the tail is the
                # same read-only request, just without a repeated verb
                cand[i] = c = "show " + c
                kind = "query"
            if kind is None:
                return None
            kinds.append(kind)
        tools = []
        for c in cand:
            t = self.route(c)
            if not isinstance(t, str):
                return None
            tools.append(t)
        if len(set(tools)) >= 2:
            return cand
        if len(set(kinds)) >= 2:
            for c, kind, tool in zip(cand, kinds, tools):
                if kind in ("delete", "edit") \
                        and not self._plan_names_record(c, tool):
                    return None
            return cand
        return None

    @staticmethod
    def _plan_content_words(text):
        """Words that say WHAT a step is about: no function words, no verbs."""
        words = set(re.findall(r"[^\W\d_]{3,}", (text or "").lower()))
        verbs = {w for v in (CREATE_VERBS + EDIT_VERBS + DELETE_VERBS
                             + QUERY_VERBS)
                 for w in re.findall(r"[^\W\d_]{2,}", v.lower())}
        return words - verbs - {
            "the", "and", "for", "with", "from", "this", "that", "these",
            "those", "your", "please", "into", "about", "then", "also"}

    def _plan_is_restatement(self, text, broken):
        """Whether a reply is trying to fix the broken step, not replacing it."""
        if re.search(r"\b(i mean|i meant|instead|actually|sorry|correction)\b",
                     text, re.I):
            return True
        return bool(self._plan_content_words(text)
                    & self._plan_content_words(broken))

    def _plan_matches_later_step(self, text, p, broken_idx):
        """Whether a reply names work a later pending step already holds."""
        mine = self._plan_content_words(text)
        if not mine:
            return False
        return any(s.get("status") in ("pending", "repair")
                   and mine & self._plan_content_words(s.get("text"))
                   for s in p["steps"][broken_idx + 1:])

    def _plan_condition_answer(self, text, low, step, p):
        """Resolve a repaired condition: yes/no, or a new 'if ...' statement.

        Returns a response when the turn was an answer, None when it was not
        (the caller then drops the plan and runs the request normally).
        """
        yes = re.match(r"^(?:yes|yeah|yep|true|i do|i have|correct|right)\b",
                       low)
        no = re.match(r"^(?:no|nope|false|i don'?t|i do not|not really)\b",
                      low)
        if not (yes or no):
            c = re.match(r"^\s*if\s+(.+?)(?:\s+then\s+.+)?$", text,
                         re.I | re.S)
            if not c:
                return None
            step["text"] = "if " + c.group(1).strip()
            step["cond"] = c.group(1).strip()
            step["status"] = "pending"
            self._plan_save()
            return self._plan_run()
        met = bool(yes)
        step["status"] = "done"
        step["result"] = {"status": "done", "tool": "plan",
                          "action": "condition",
                          "note": "the person answered %s"
                                  % ("yes" if met else "no"),
                          "met": met}
        if not met:
            # the same false-branch rule _plan_run applies when it can
            # evaluate a condition: tagged consequences are skipped
            idx = p["steps"].index(step)
            tagged = [s for s in p["steps"][idx + 1:]
                      if s.get("if_idx") == idx
                      and s["status"] in ("pending", "repair")]
            for s2 in tagged:
                s2["status"] = "skipped"
                s2["note"] = "condition answered no"
            if not tagged and idx + 1 < len(p["steps"]):
                p["steps"][idx + 1]["status"] = "skipped"
        self._plan_save()
        return self._plan_run()

    def _plan_drop_and_handle(self, text, p):
        """Drop an unfinished plan and run the request that interrupted it.

        Finished steps are kept, and their undo trail is written outside the
        plan file, so 'undo the plan' still works after the drop. The
        alternative - treating any next sentence as a restatement of the
        broken step - swallowed every later request behind one repair.
        """
        self._plan_undo_write(p.get("undo") or [])
        self.plan = None
        self._plan_save()
        r = self._handle(text)
        if isinstance(r, dict):
            r.setdefault("note", "dropped the unfinished plan; finished "
                                 "steps were kept")
        return r

    def _plan_implicit(self, text):
        m = PLAN_OFFSET_RE.search(text)
        if not m:
            return None
        rest = m.group(4).strip()
        if RE_ISO.search(rest) or re.search(r"\b\d{1,2}/\d{1,2}/\d{2}\b", rest):
            return None
        # the event must be something the model can look up on its own
        if self.route("when is " + rest) is None:
            return None
        return ["when is " + rest, text]

    def _plan_conditional(self, text):
        """'if <condition>, (then) <action>' - resolved at parse time.

        The condition is evaluated READ-ONLY through the model; a
        write-shaped condition is refused before it ever runs. The user
        sees the RESOLVED plan (with evidence), a false condition is an
        honest no-op with the evidence, and an unanswerable condition
        asks - it never guesses."""
        m = IF_RE.match(text)
        if not m:
            return None
        cond, action = m.group(1).strip(), m.group(2).strip()
        if not _verb_hit(action.lower(), CREATE_VERBS + EDIT_VERBS
                         + DELETE_VERBS + QUERY_VERBS):
            return None     # not a conditional ACTION; normal flow answers
        # politeness wrappers are not factual conditions: "if you can,
        # add milk" is a request with a hat on - run the action directly
        if re.match(r"^\s*if\s+(you\b|it'?s\b|that'?s\b|possible\b|"
                    r"convenient\b|i\b)", cond, re.IGNORECASE):
            out = self._handle(action)
            if isinstance(out, dict):
                out["condition"] = "polite wrapper, not a condition"
            return out
        lowc = cond.lower()
        if (not QUESTION_SHAPE.search(lowc)
                and not lowc.startswith(QUERY_VERBS)
                and _cond_writes(cond)):
            return {"status": "abstain", "reason": "unsupported",
                    "tool": "plan",
                    "detail": "conditions are lookups only - '%s' would "
                              "write something. Drop the 'if' to run it, "
                              "or restate the condition as a question."
                              % cond}
        records, blocked = self._cond_lookup(cond)
        if blocked:
            return {"status": "abstain", "reason": "unsupported",
                    "tool": "plan",
                    "detail": "conditions are lookups only - '%s' "
                              "would write. Drop the 'if' to run it."
                              % cond}
        if records is None:
            return {"status": "abstain", "reason": "condition_unknown",
                    "tool": "plan",
                    "question": "I can't tell whether '%s' - nothing on "
                                "record answers it. Say '%s' to run it "
                                "anyway, or restate the condition."
                                % (cond, action)}
        verdict, why = (self._cond_verdict(cond, records[0]) if records
                        else (False, "nothing on record"))
        if verdict is None:
            return {"status": "abstain", "reason": "condition_unknown",
                    "tool": "plan",
                    "question": "I can't tell whether '%s' (%s). Say '%s' "
                                "to run it anyway, or restate the condition."
                                % (cond, why, action)}
        if not verdict:
            return {"status": "done", "tool": "plan",
                    "action": "condition_false",
                    "note": "not running it: %s. Say '%s' without the "
                            "'if' to run it anyway." % (why, action)}
        self._plan_begin([{"text": action, "status": "pending",
                           "result": None}])
        self._plan_save()
        out = self._plan_run()
        if isinstance(out, dict):
            out["condition"] = "met: %s" % why
        return out

    def _plan_prepare(self, text, p, idx):
        """Bindings to step text: pronoun substitution, then date-offset
        arithmetic. Returns None when a reference cannot be resolved."""
        b = p.get("bindings", {})
        # a pronoun can only refer to a PREVIOUS step's result; step one has
        # nothing behind it, so "remember that ..." is a conjunction, not a
        # referent, and is never rewritten
        if idx > 0 and (PLAN_PRONOUN_RE.search(text)
                        or re.search(r"\b(?:her|him|them)\b", text, re.I)):
            if b.get("date"):
                rep = b["date"] + ((" at " + b["time"]) if b.get("time")
                                   else "")
                text = PLAN_PRONOUN_RE.sub(rep, text)
                # her/him/them bind to a VALUE (a person), never to a date
                if re.search(r"\b(?:her|him|them)\b", text, re.I):
                    if b.get("value"):
                        text = re.sub(r"\b(?:her|him|them)\b", b["value"],
                                      text, flags=re.I)
                    else:
                        return None
            elif b.get("value"):
                text = re.sub(r"\b(?:it|that|her|him|them)\b", b["value"],
                              text, flags=re.I)
            else:
                return None
        m = PLAN_OFFSET_RE.search(text)
        if m:
            rest = m.group(4).strip()
            if not RE_ISO.search(rest) and not re.search(
                    r"\b\d{1,2}/\d{1,2}/\d{2}\b", rest) and not b.get("date"):
                # the offset refers to nothing resolvable - a question,
                # never a guessed or undated record
                return None
        return self._plan_resolve_offsets(text, b)

    def _plan_resolve_offsets(self, text, b):
        m = PLAN_OFFSET_RE.search(text)
        if not m:
            return text
        rest = m.group(4).strip()
        iso = RE_ISO.search(rest)
        ddm = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\b", rest)
        dref = None
        if iso:
            dref = iso.group(1)
        elif ddm:
            dd, mm, yy = int(ddm.group(1)), int(ddm.group(2)), int(ddm.group(3))
            yy += 2000 if yy < 100 else 0
            dref = "%04d-%02d-%02d" % (yy, mm, dd)
        elif b.get("date"):
            dm = re.match(r"\s*(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})",
                         str(b["date"]))
            if dm:
                dd, mm, yy = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
                yy += 2000 if yy < 100 else 0
                dref = "%04d-%02d-%02d" % (yy, mm, dd)
            else:
                dref = str(b["date"])
        if dref is None:
            return text
        try:
            from datetime import datetime, timedelta
            tok = m.group(1).lower()
            n = int(tok) if tok.isdigit() else PLAN_NUM[tok]
            mult = 7 if m.group(2).lower().startswith("week") else 1
            dt = datetime.strptime(dref, "%Y-%m-%d")
            dt = dt - timedelta(days=n * mult) if m.group(3).lower() == "before" \
                else dt + timedelta(days=n * mult)
            target = dt.strftime("%Y-%m-%d")
        except Exception:
            return text
        if iso or ddm:
            after = rest[(iso or ddm).end():].strip()
            return text[:m.start()] + target + ((" " + after) if after else "")
        # implicit case: the event phrase is replaced wholesale by the
        # computed date; a bound time is carried over with it
        tail = (" at " + b["time"]) if (b.get("time")
                                        and not RE_TIME.search(rest)) else ""
        return text[:m.start()] + target + tail

    def _plan_bind(self, r):
        if not isinstance(r, dict) or self.plan is None:
            return
        b = self.plan.setdefault("bindings", {})
        recs = r.get("records")
        if not recs and isinstance(r.get("record"), dict):
            recs = [r["record"]]
        # The binding is what the LATEST step produced, not the first one ever
        # seen: a plan that books a meeting, then another one, then asks for
        # "three days after that" means the second date. setdefault kept the
        # oldest value for the rest of the plan.
        rec = recs[0] if recs and isinstance(recs[0], dict) else {}
        for f in ("date", "due", "renewal", "applied", "birthday"):
            v = rec.get(f)
            if isinstance(v, str) and RE_ISO.search(v):
                b["date"] = RE_ISO.search(v).group(1)
                break
        if isinstance(rec.get("time"), str) and rec["time"]:
            b["time"] = rec["time"]
        v = rec.get("value")
        if isinstance(v, str) and v:
            b["value"] = v
        else:
            # a record with no value field is still referable by its name:
            # 'add a contact for Ann, then add a note for her' has no date and
            # no value to substitute unless the created row's label is bound.
            label = rec.get("title") or rec.get("item") or rec.get("who")
            if isinstance(label, str) and label:
                b["value"] = label
        if isinstance(r.get("value"), str) and r["value"]:
            b["value"] = r["value"]

    def _plan_repair_question(self, text, r):
        reason = r.get("reason")
        if reason == "tool_ambiguous":
            return ("Step '%s' could go to more than one tool (%s). Say the "
                    "step again with the one you meant, or say "
                    "'skip this step'."
                    % (text, ", ".join(r.get("candidates", []))))
        if reason == "no_action":
            return ("I did not catch the action in '%s'. Say the step again "
                    "(add, show, change, cancel), or say 'skip this step'."
                    % text)
        if reason == "no_subject":
            return ("I did not catch the subject in '%s'. Say the step again "
                    "with its subject, or say 'skip this step'." % text)
        if reason == "nonexistent":
            return ("I could not find anything for '%s' - nothing like it "
                    "is recorded. Tell me the step again with the actual "
                    "date or subject, or say 'skip this step'." % text)
        if reason == "no_value" and r.get("note"):
            # the validator says which field was missing ('a meetings
            # needs date and time') - surface it instead of the generic
            # no-match wording so the user knows what to restate.
            return ("%s. Say the step again with it, or say "
                    "'skip this step'." % r["note"])
        return ("The step '%s' did not match any tool. Say it again plainly, "
                "or say 'skip this step'." % text)

    def _plan_run(self):
        """Execute steps from the first pending one. Stops at the first
        step that needs the user: a confirm gate or a repair question."""
        p = self.plan
        while True:
            idx = next((i for i, s in enumerate(p["steps"])
                        if s["status"] == "pending"), None)
            if idx is None:
                steps = self._plan_summary()
                results = [s.get("result") for s in p["steps"]
                           if s.get("status") == "done" and s.get("result")]
                self._plan_undo_write(p.get("undo") or [])
                self.plan = None
                self._plan_save()
                return {"status": "done", "tool": "plan",
                        "action": "complete", "plan": steps,
                        "results": results}
            s = p["steps"][idx]
            if s.get("kind") == "condition":
                cond = s.get("cond") or s["text"]
                records, blocked = self._cond_lookup(cond)
                if blocked:
                    s["status"] = "repair"
                    self._plan_save()
                    return {"status": "plan_repair", "tool": "plan",
                            "reason": "unsupported",
                            "question": ("The condition '%s' would have to "
                                         "write something, and a condition "
                                         "may only look things up. Restate it "
                                         "as a question, or say 'skip this "
                                         "step'." % cond),
                            "plan": self._plan_summary()}
                verdict, why = None, "nothing on record answers it"
                if records is not None:
                    verdict, why = (self._cond_verdict(cond, records[0])
                                    if records else (False, "nothing on record"))
                if verdict is None:
                    s["status"] = "repair"
                    self._plan_save()
                    return {"status": "plan_repair", "tool": "plan",
                            "reason": "condition_unknown",
                            "question": ("I can't tell whether '%s' (%s), "
                                         "so the step after it stays pending. "
                                         "Restate the condition, or say 'skip "
                                         "this step'." % (cond, why)),
                            "plan": self._plan_summary()}
                s["status"] = "done"
                s["result"] = {"status": "done", "tool": "plan",
                               "action": "condition", "note": why,
                               "met": bool(verdict)}
                if not verdict:
                    # a false condition means its consequences do not run:
                    # skip every step tagged to this condition (legacy
                    # plans without tags skip only the next step)
                    tagged = [s2 for s2 in p["steps"][idx + 1:]
                              if s2.get("if_idx") == idx
                              and s2["status"] == "pending"]
                    if tagged:
                        for s2 in tagged:
                            s2["status"] = "skipped"
                            s2["note"] = why
                    elif idx + 1 < len(p["steps"]):
                        p["steps"][idx + 1]["status"] = "skipped"
                        p["steps"][idx + 1]["note"] = why
                self._plan_save()
                continue
            text = self._plan_prepare(s["text"], p, idx)
            if text is None:
                s["status"] = "repair"
                self._plan_save()
                return {"status": "plan_repair", "tool": "plan",
                        "question": ("The step '%s' refers to something "
                                     "earlier, but no step has produced a "
                                     "date or value to use. Say the step "
                                     "again plainly, or say 'skip this "
                                     "step'." % s["text"]),
                        "plan": self._plan_summary()}
            self._in_plan = True
            try:
                r = self._handle(text)
            finally:
                self._in_plan = False
            if r.get("status") == "pending_confirm":
                s["status"] = "confirm"
                if self.pending:
                    self.pending["plan_step"] = idx
                self._plan_save()
                r["plan"] = self._plan_summary()
                r["plan_step"] = idx + 1
                return r
            if r.get("status") in ("abstain", "declined"):
                s["status"] = "repair" if r.get("status") == "abstain" \
                    else "pending"
                q = self._plan_repair_question(s["text"], r)
                self._plan_save()
                return {"status": "plan_repair", "tool": "plan",
                        "question": q, "reason": r.get("reason"),
                        "plan": self._plan_summary()}
            s["status"] = "done"
            s["result"] = r
            self._plan_capture(p)
            self._plan_bind(r)
            self._plan_save()

    def _plan_after_write(self, r, p):
        """The confirm gate executed a write that belonged to a plan step:
        mark the step done and continue the plan."""
        # this path runs inside the pending gate, before the plan layer's own
        # turn, so the shared plan is read here as well
        self._plan_refresh()
        i = p.get("plan_step")
        if i is None or self.plan is None or i >= len(self.plan["steps"]):
            return r
        s = self.plan["steps"][i]
        s["status"] = "done"
        s["result"] = r
        self._plan_capture(self.plan)
        self._plan_bind(r)
        self._plan_save()
        return self._plan_run()
