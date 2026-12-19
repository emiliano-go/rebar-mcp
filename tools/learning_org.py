"""Learning (ToolCtl mixin)."""
import copy
import json
import os
import re
import tempfile
import time


from core_py import capture# noqa: F401
from core_py import sqlite_store
from core_py.shared import REQ_FIELDS, _now_iso

class LearningOrgMixin:
    def _org_phrasing_get(self):
        """Organisation words this person may use, with value words removed.

        The filter runs on read, not on promotion, because promotion cannot
        know whose workspace will read the word next: an org word that names a
        value inside one workspace must not excuse dropping that value there.
        """
        ents = self._org_entries()
        if not ents:
            return set()
        values = self._value_words()
        return set(w for w in ents
                   if w not in values
                   and not any(ch.isdigit() for ch in w)
                   and not self._org_is_stale(ents[w]))
    def _stale(self, entry, days):
        """Whether a dated entry has gone unused long enough to forget.

        An entry without a readable date is kept: promote_word always stamps
        one, so a hand-written entry is deliberate and outlives the clock. A
        missing date is never evidence of age.
        """
        if not isinstance(entry, dict):
            return False
        last = str(entry.get("last") or "").strip()
        if not last:
            return False
        try:
            when = time.mktime(time.strptime(last, "%Y-%m-%d"))
        except Exception:
            return False
        return (time.time() - when) > int(days) * 86400
    def _org_is_stale(self, entry):
        """The organisation layer's retention, as one use of _stale."""
        return self._stale(entry, self.ORG_EXPIRE_DAYS)
    def _org_prune(self):
        """Remove expired words. Operator command, never the request path."""
        ents = self._org_entries()
        if not ents:
            return 0
        kept = dict((w, v) for w, v in ents.items()
                    if not self._org_is_stale(v))
        gone = len(ents) - len(kept)
        if gone:
            self._org_save(kept)
        return gone
    def _phrasing_keep(self):
        """Both learned halves of "this word was phrasing": person, then org."""
        return self._phrasing_get() | self._org_phrasing_get()
    def _dropped_words(self, text, proposal, values=None):
        """Words a repair dropped that carried no value, by the gate's rule."""
        ptoks = set(re.findall(r"[a-z0-9:/]+", (proposal or "").lower()))
        keep = ptoks | self._grammar_tokens() | self._COPY_STOP
        if values is None:
            values = self._value_words()
        out = []
        for o in set(re.findall(r"[a-z0-9:/]+", (text or "").lower())):
            if o in keep or len(o) < 3 or any(ch.isdigit() for ch in o):
                continue
            if o in values:
                continue
            out.append(o)
        return out
    def _all_value_words(self):
        """Value words across every workspace in this root.

        Consolidation runs off the request path, so it can afford the sweep. A
        word that is an item on anybody's list must not become organisation
        phrasing, because this layer is exactly what tells the copy gate that a
        dropped word was filler.
        """
        toks = set(self._grammar_tokens())
        for t in self.tools.values():
            for n in ((t.get("nouns") or {}).get("specific") or []):
                toks.add(str(n).lower())
        base = os.path.join(self.root, "users")
        uids = self._org_member_uids()
        if uids is None:
            try:
                uids = sorted(os.listdir(base))
            except Exception:
                uids = []
        for uid in uids:
            user_dir = self._member_workspace(base, uid)
            if user_dir is None:
                continue
            for tname, t in self.tools.items():
                fields = t.get("fields") or {}
                name_f = ("item" if "item" in fields else
                          ("title" if "title" in fields else None))
                if not name_f:
                    continue
                try:
                    loaded = sqlite_store.load_records(user_dir, tname)
                except Exception:
                    continue
                recs = loaded[1] if loaded else None
                if not isinstance(recs, list):
                    continue
                for r in recs:
                    for w in re.split(r"[^a-z0-9']+",
                                      str(r.get(name_f) or "").lower()):
                        if len(w) > 2:
                            toks.add(w)
        return toks
    def consolidate(self, rows=None, journal=None, min_users=None,
                    min_uses=None):
        """Count what accepted repairs dropped, per distinct person.

        Recurrence gates the count: one person's one repair says nothing about
        a group, so a word needs several people and several uses before it is
        even proposed. This writes proposals only. Promotion is a separate
        reviewed step, because a layer that rewrites itself is a layer nobody
        audits.
        """
        denied = self._cross_user_refusal("learning consolidation")
        if denied is not None:
            return denied
        mu = self.ORG_MIN_USERS if min_users is None else int(min_users)
        mn = self.ORG_MIN_USES if min_uses is None else int(min_uses)
        org = self._org_name()
        if org is None:
            return {"org": None, "reason": "no org configured",
                    "candidates": [], "written": None}
        refused = self._org_learning_refusal("member")
        if refused is not None:
            refused.update({"candidates": [], "written": None})
            return refused
        expired = self._org_prune() if self._org_admin() else 0
        if rows is None:
            rows = capture.read(journal or None)
        # A recorded organisation reads only its own people's rows: a journal
        # line attributed to an outsider is not evidence about this group.
        uids = self._org_member_uids()
        allowed = None if uids is None else set(uids)
        people, uses = {}, {}
        for r in rows:
            if not isinstance(r, dict) or r.get("verdict") != capture.ACCEPTED:
                continue
            text = (r.get("text") or "").strip()
            prop = (r.get("proposal") or "").strip()
            if not text or not prop:
                continue
            who = str(r.get("user") or "").strip()
            if allowed is not None and who not in allowed:
                continue
            for w in self._dropped_words(text, prop):
                uses[w] = uses.get(w, 0) + 1
                if who:
                    people.setdefault(w, set()).add(who)
        values = self._all_value_words()
        promoted = self._org_entries()
        cands = []
        for w in sorted(uses):
            if w in promoted or w in values:
                continue
            who = people.get(w) or set()
            if len(who) < mu or uses[w] < mn:
                continue
            cands.append({"word": w, "users": len(who), "uses": uses[w],
                          "lineage": sorted(who), "source": "journal"})
        p = self._org_pending_path()
        self._private_json(p, {"candidates": cands})
        return {"org": org, "reason": None,
                "rows": len(rows), "considered": len(uses),
                "min_users": mu, "min_uses": mn,
                "candidates": cands, "written": p,
                "promoted": len(promoted), "expired": expired,
                "scope": ("legacy_all_workspaces" if allowed is None
                          else "membership"),
                "routines": self.consolidate_routines()}
    def _org_learning_refusal(self, need="member"):
        """A refusal when this actor may not touch the shared layer now."""
        org = self._org_name()
        if not org:
            return None
        from rebar_mcp_server.orgs import OrgStore
        got = OrgStore(self.root).learning_access(org, self.user, need=need)
        if got.get("ok"):
            return None
        return {"org": org, "code": got.get("code"),
                "reason": got.get("error") or "forbidden"}
    def promote_word(self, word):
        """Move one proposal into the layer, with the lineage behind it.

        Promotion is a shared write: a real organisation requires the admin
        role (the store audits who promoted what, when and from which
        proposal), while a legacy deployment with no membership document
        keeps its old env-bound behaviour.
        """
        denied = self._cross_user_refusal("word promotion")
        if denied is not None:
            return denied
        w = (word or "").strip().lower()
        org = self._org_name()
        if org is None:
            return {"ok": False, "reason": "no org configured"}
        denied = self._org_learning_denied("promote", w)
        if denied is not None:
            return denied
        p = self._org_pending_path()
        try:
            d = json.load(open(p))
        except Exception:
            d = {}
        cands = [c for c in (d.get("candidates") or []) if isinstance(c, dict)]
        hit = next((c for c in cands if str(c.get("word")) == w), None)
        if hit is None:
            return {"ok": False, "reason": "not a pending candidate",
                    "pending": [c.get("word") for c in cands]}
        ents = self._org_entries()
        day = time.strftime("%Y-%m-%d")
        prev = ents.get(w) if isinstance(ents.get(w), dict) else {}
        out = self._org_store().learning_promote(
            org, self.user, "phrasing", w,
            evidence={"users": int(hit.get("users") or 0),
                      "uses": int(hit.get("uses") or 0),
                      "first": prev.get("first") or day,
                      "last": day,
                      "lineage": sorted(str(x) for x in
                                        (hit.get("lineage") or []))},
            source="consolidate")
        if not out.get("ok"):
            return out
        rest = [c for c in cands if str(c.get("word")) != w]
        self._private_json(p, {"candidates": rest})
        ent = out.get("entry") or {}
        return {"ok": True, "word": w, "users": ent.get("users"),
                "uses": ent.get("uses"), "lineage": ent.get("lineage"),
                "provenance": ent.get("provenance"),
                "role": out.get("role")}
    def revoke_word(self, word):
        """Take a word out of the layer. Effective on the next turn.

        The entry becomes a tombstone with provenance instead of vanishing,
        so an old process still holding the legacy file cannot bring it back.
        """
        denied = self._cross_user_refusal("word revocation")
        if denied is not None:
            return denied
        w = (word or "").strip().lower()
        org = self._org_name()
        if org is None:
            return {"ok": False, "reason": "no org configured"}
        denied = self._org_learning_denied("revoke", w)
        if denied is not None:
            return denied
        ents = self._org_entries()
        if w not in ents:
            return {"ok": False, "reason": "not in the layer"}
        out = self._org_store().learning_revoke(
            org, self.user, "phrasing", w, reason="operator")
        if not out.get("ok"):
            return out
        return {"ok": True, "word": w, "remaining": out.get("remaining"),
                "provenance": (out.get("entry") or {}).get("provenance"),
                "role": out.get("role")}
    def _org_save(self, ents):
        """Replace the shared phrasing layer (the legacy operator contract).

        Writes the legacy document and the versioned one under one lock, so a
        concurrent save can never leave a torn document or lose a tombstone.
        """
        org = self._org_name()
        if not org:
            return
        self._org_store().learning(org).replace_phrasing(
            ents or {}, actor=self.user)
    def org_report(self):
        """What the layer holds, for the operator command.

        ``binding`` names where this turn's organisation came from, so an
        operator can see when a legacy env/state binding is in force instead
        of a workspace or turn binding.
        """
        ents = self._org_entries()
        _name, source = self._org_binding()
        return {"org": self._org_name(), "binding": source,
                "legacy_binding": source in ("env", "state"),
                "root": self._org_dir(), "count": len(ents),
                "words": dict(sorted(ents.items())),
                "provenance": {w: (e.get("provenance") or {})
                               for w, e in sorted(ents.items())}}
    def _routines_path(self):
        return os.path.join(self.data, "routines.json")
    def _routines_get(self):
        try:
            with open(self._routines_path()) as fh:
                d = json.load(fh)
        except Exception:
            return {}
        if not isinstance(d, dict):
            return {}
        r = d.get("routines")
        return r if isinstance(r, dict) else {}
    def _routines_save(self, routines):
        d = {"version": 1, "derived": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "routines": dict(sorted((routines or {}).items()))}
        p = self._routines_path()
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(d, fh, indent=1, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, p)
    def _org_routines_path(self):
        d = self._org_dir()
        return os.path.join(d, "routines.json") if d else None
    def _org_routines_get(self):
        """Active shared routines this turn's actor may read.

        Membership is re-checked on every read, exactly like phrasing: a
        removed member reads nothing on the next turn, and a revoked routine
        stays revoked even if a legacy file still lists it.
        """
        org = self._org_name()
        if not org:
            return {}
        try:
            from rebar_mcp_server.orgs import OrgStore
            return OrgStore(self.root).learning_routines(org, self.user)
        except Exception:
            return {}
    def _org_routines_save(self, routines):
        org = self._org_name()
        if not org:
            return
        self._org_store().learning(org).replace_routines(
            routines or {}, actor=self.user)
    def _routine_is_stale(self, entry):
        return self._stale(entry, self.ROUTINE_DAYS)
    def _route_words(self):
        """Document words this registry already routes, so a routine cannot
        shadow them."""
        out = set()
        for t in self.tools.values():
            for w in ((t.get("nouns") or {}).get("specific") or []):
                out.add(str(w).lower())
        return out
    def _count_filings(self, name, records, out, uid=None, today=None):
        """Count (word -> tool) filings from one tool's records."""
        t = self.tools.get(name) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        if not name_f:
            return
        skip = self._route_words()
        for r in records or []:
            if not isinstance(r, dict):
                continue
            when = str(r.get("date") or r.get("created") or "")[:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", when):
                when = today
            words = set(w for w in re.split(
                r"[^a-z0-9']+", str(r.get(name_f) or "").lower()) if w)
            for tok in words:
                if (len(tok) < self.ROUTINE_MIN_LEN
                        or tok in self._COPY_STOP or tok in skip
                        or tok in self.QUALIFIERS
                        or tok in self.CONSTITUENTS
                        or any(ch.isdigit() for ch in tok)):
                    continue
                ent = out.setdefault(tok, {}).setdefault(
                    name, {"n": 0, "last": "", "users": []})
                ent["n"] += 1
                if when > ent["last"]:
                    ent["last"] = when
                if uid and uid not in ent["users"]:
                    ent["users"].append(uid)
    def derive_routines(self):
        """Learn where this workspace files a word, from its own records.

        Three consistent filings, most of the evidence on one tool, freshness
        inside the window, and only words long enough to name something. Words
        the registry already routes are skipped, so a routine cannot shadow a
        keyword or a noun: it answers only where nothing else did.
        """
        out = {}
        today = time.strftime("%Y-%m-%d")
        for name in self.tools:
            try:
                recs = self._read(name)
            except Exception:
                recs = []
            self._count_filings(name, recs, out, today=today)
        self._routines_save(out)
        return out
    def _labels_path(self):
        return os.path.join(self.data, "label_verdicts.json")
    def _labels_get(self):
        """The longer labels your answers already decided.

        {"olive oil": "separate", "oat milk": "same"} - learned, not listed,
        because no vocabulary can hold every material a person shops for.
        """
        try:
            d = json.load(open(self._labels_path()))
        except Exception:
            return {}
        if not isinstance(d, dict):
            return {}
        return {str(k).strip().lower(): v for k, v in d.items()
                if isinstance(v, str) and v in ("separate", "same")}
    def _labels_save(self, d):
        tmp = self._labels_path() + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(dict(sorted(d.items())), fh, indent=1)
            fh.write("\n")
            os.replace(tmp, self._labels_path())
    def _guess_label(self, tool, name_f, text):
        """The one existing label these words are a slip away from.

        Word-level, not string-level, which is what makes it reachable:
        "olive coil" and "olive oil" are far apart as strings and one letter
        apart as words. More than one candidate claims nothing - a guess is
        only worth making when there is a single one.
        """
        # three-letter words count: the commonest household nouns are short
        # ("oil", "jam", "ham"), and the guess is a question, not a write
        words = [w for w in re.split(r"[^a-z0-9']+", (text or "").lower())
                 if len(w) >= 3]
        if not words:
            return None
        try:
            recs = self._read(tool)
        except Exception:
            return None
        hits = []
        for r in recs:
            got = str(r.get(name_f) or "").strip()
            if not got:
                continue
            for g in [x for x in re.split(r"[^a-z0-9']+", got.lower())
                      if len(x) >= 3]:
                if any(w != g and self._edit_le(w, g, 2 if len(g) > 6 else 1)
                       for w in words):
                    hits.append(got)
                    break
        return hits[0] if len(hits) == 1 else None
    def _guess_pending(self, tool, text):
        """Ask about the one existing label these words are a slip away from.

        Returns the pending_confirm reply, or None when there is no single
        candidate. A guess is a question and never a lesson: answering it
        teaches nothing, because the words were probably just mistyped. Only
        used where the name is all a record needs - elsewhere a create would
        be missing required fields, and a question that cannot be answered
        with a record is worse than no question.
        """
        t = self.tools.get(tool) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        need = set(REQ_FIELDS.get(tool) or [])
        if not name_f or (need - {name_f}):
            return None
        guess = self._guess_label(tool, name_f, text)
        if not guess:
            return None
        changes = {name_f: guess}
        if "source" in fields:
            changes["source"] = "user:" + self.user
        self.pending = {"action": "create", "tool": tool,
                        "changes": changes, "label_guess": guess}
        return {"status": "pending_confirm", "tool": tool, "action": "create",
                "note": "did you mean '%s'? say confirm to add it, or no to "
                        "leave it" % guess}
    def _label_verdict(self, label):
        return self._labels_get().get((label or "").strip().lower())
    def _label_settle(self, label, verdict):
        """Remember the answer, so the same words ask at most once.

        A "separate" answer settles the KIND as well, which is what stops the
        material question from coming back under a different head: confirming
        that olive juice is its own line has already answered what olive means
        on this list, so olive bread must not ask the same thing again.
        """
        lab = (label or "").strip().lower()
        if " " not in lab or verdict not in ("separate", "same"):
            return
        d = self._labels_get()
        d[lab] = verdict
        words = [w for w in re.split(r"[^a-z0-9']+", lab) if len(w) > 2]
        if len(words) > 1 and verdict == "separate":
            d["kind:" + words[-2]] = "separate"
        self._labels_save(d)
        self._totem_note_procedure(lab, verdict)
    def _kind_verdict(self, word):
        """What your answers settled about a modifier word itself."""
        return self._labels_get().get("kind:" + (word or "").strip().lower())
    def _label_seen_modifiers(self, tool):
        """Modifier words already in use as part of a name on this list.

        The real-word literature is blunt about the hard case: a slip between
        two ordinary words cannot be caught by distance, because detection is
        the problem and the cure is a confusion set - the candidates that could
        plausibly be meant. The only honest source for that set is the
        vocabulary the person already has, so it is mined here from their own
        records instead of being shipped in code. A word that names a kind
        somewhere on the list ("olive" in "olive oil") is a material, and a
        material can stand as its own line.
        """
        t = self.tools.get(tool) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        if not name_f:
            return set()
        out = set()
        try:
            recs = self._read(tool)
        except Exception:
            return out
        for r in recs:
            lab = str(r.get(name_f) or "").strip().lower()
            words = [w for w in re.split(r"[^a-z0-9']+", lab) if len(w) > 2]
            if len(words) > 1:
                out.update(words[:-1])
        return out
