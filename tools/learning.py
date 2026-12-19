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


class LearningMixin:
    def _private_json(self, path, doc, dir_mode=0o700):
        """Replace one JSON document atomically, readable only by its owner.

        The organisation layer is shared by every member of one OS account,
        so a file mode from the process umask is still a disclosure to every
        other local user when that umask is 022. A unique temporary file is
        used instead of a fixed `.tmp`: two members consolidating at the same
        moment used to write into the same temporary file and one of them
        replaced a half-written document.
        """
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, mode=dir_mode or 0o700, exist_ok=True)
            if dir_mode is not None:
                try:
                    os.chmod(parent, dir_mode)
                except OSError:
                    pass
        fd, tmp = tempfile.mkstemp(prefix=".org-", suffix=".tmp",
                                  dir=parent or ".")
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(doc, fh, indent=1)
                fh.write("\n")
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _modifier_kind(self, tool, word):
        """What a modifier is: "material", "describing", or None.

        Three sources in order of authority - what your answers settled, what
        your own list already shows, and last the small sets in code. The code
        sets are a starting point for a new person, never the ceiling: a
        second machine with the same list behaves like one that has answered,
        because the list is itself evidence. Where the data disagrees with the
        list, the data wins in both directions - a word this person uses to
        name a separate line is a material even when the shipped set calls it
        a size.
        """
        w = (word or "").strip().lower()
        if not w:
            return None
        if w in self.QUALIFIERS:
            kind = "describing"
        elif w in self.CONSTITUENTS:
            kind = "material"
        else:
            kind = None
        if tool and w in self._label_seen_modifiers(tool):
            kind = "material"
        return kind

    def _ask_about_the_near_name(self, tool, text, prop=None):
        """Ask when the words are one slip from exactly one name on the list
        and the repair is not that name.

        A real-word slip is where distance alone fails: "olive coil" is two
        ordinary words, not a misspelt one, so the evidence has to be a
        candidate drawn from the person's own list. With exactly one candidate
        and a repair that lands somewhere else, the repair is choosing between
        two plausible answers - and that choice belongs to the person, not to
        the model. Returns the pending reply, or None when there is nothing to
        ask about (or the repair already agrees with the candidate).
        """
        if not tool:
            return None
        t = self.tools.get(tool) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        if not name_f:
            return None
        guess = self._guess_label(tool, name_f, text)
        if not guess:
            return None
        if prop is not None and guess.lower() in prop.lower():
            return None
        return self._guess_pending(tool, text)

    def _phrasing_path(self):
        return os.path.join(self.data, "phrasing.json")

    def _phrasing_get(self):
        """Words an accepted repair already showed to be phrasing.

        _COPY_STOP is a seed, never the answer: a curated verb list is always
        one verb short, and the only honest judge of "this word carried no
        value the answer needed" is a repair the person accepted.
        """
        try:
            d = json.load(open(self._phrasing_path()))
        except Exception:
            return set()
        if isinstance(d, list):
            words = d
        elif isinstance(d, dict) and isinstance(d.get("words"), list):
            words = d["words"]
        else:
            return set()
        return set(str(x).strip().lower() for x in words if str(x).strip())

    def _phrasing_add(self, word):
        w = (word or "").strip().lower()
        if len(w) < 3:
            return
        cur = self._phrasing_get()
        if w in cur:
            return
        cur.add(w)
        tmp = self._phrasing_path() + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(sorted(cur), fh, indent=1)
            fh.write("\n")
        os.replace(tmp, self._phrasing_path())

    def _value_words(self):
        """Every token that could name a value: record names, tool nouns.

        Fingerprinted rather than rebuilt. The copy gate asks this on every
        accepted repair, so re-reading every archive each time made the one
        part of the gate whose cost grew with the person's list. A stat of the
        archives and of the learned-noun file is enough to know whether the
        answer is still current, which is what makes the cache safe: it cannot
        go stale in a way that would excuse a value the gate should keep.
        """
        key = self._values_fingerprint()
        cached = self.__dict__.get("_values_cache")
        if cached is not None and cached[0] == key:
            return cached[1]
        toks = set(self._grammar_tokens())
        for name, t in self.tools.items():
            for n in ((t.get("nouns") or {}).get("specific") or []):
                toks.add(str(n).lower())
            fields = t.get("fields") or {}
            name_f = ("item" if "item" in fields else
                      ("title" if "title" in fields else None))
            if not name_f:
                continue
            try:
                recs = self._read(name)
            except Exception:
                continue
            for r in recs:
                for w in re.split(r"[^a-z0-9']+",
                                  str(r.get(name_f) or "").lower()):
                    if len(w) > 2:
                        toks.add(w)
        self.__dict__["_values_cache"] = (key, toks)
        return toks

    def _values_fingerprint(self):
        """Cheap proof that nothing _value_words reads has changed.

        Archives are SQLite now, so a <tool>.json stat no longer moves when
        a record is written: each tool contributes its stored version, and
        the learn file still contributes its stat.
        """
        lp = self._learn_path()
        try:
            st = os.stat(lp)
            out = [(lp, st.st_mtime_ns, st.st_size)]
        except OSError:
            out = [(lp, 0, 0)]
        for name in self.tools:
            try:
                ver = sqlite_store.get_version(self.data, name)
            except Exception:
                ver = None
            out.append((name, ver, 0))
        return tuple(out)

    def _learn_phrasing(self, orig, prop):
        """A word an accepted repair dropped was phrasing, not a value.

        The request was answered without it, so it named no value the answer
        needed. This is the loop that ends the curation: every accepted repair
        widens the vocabulary, and nothing value-shaped is ever learned - a
        name on the list, a tool's noun or a number stays strict.
        """
        ptoks = set(re.findall(r"[a-z0-9:/]+", prop.lower()))
        keep = ptoks | self._grammar_tokens() | self._COPY_STOP
        values = None
        for o in set(re.findall(r"[a-z0-9:/]+", orig.lower())):
            if o in keep or len(o) < 3 or any(ch.isdigit() for ch in o):
                continue
            if values is None:
                values = self._value_words()
            if o in values:
                continue
            self._phrasing_add(o)

    def _repairs_path(self):
        return os.path.join(self.data, "learned_repairs.json")

    def _repairs_read(self):
        rows = {}
        try:
            with open(self._repairs_path()) as fh:
                got = json.load(fh)
            if isinstance(got, dict):
                rows = got
        except (OSError, ValueError):
            rows = {}
        return rows

    def _repairs_get(self):
        if getattr(self, "_repairs_cache", None) is None:
            self._repairs_cache = self._repairs_read()
            self._repairs_base = copy.deepcopy(self._repairs_cache)
        return self._repairs_cache

    @staticmethod
    def _repair_key(text):
        return " ".join((text or "").lower().split())

    def learned_repairs(self):
        """What this install answers without asking the model a second time.

        Most answered first, because the useful question about a lesson is not
        whether it was learned but whether it has earned its place: a phrasing
        that has answered forty times and one that answered once are both
        lessons, and only one of them is worth the room it takes.
        """
        rows = [dict(entry, phrase=key)
                for key, entry in self._repairs_get().items()]
        rows.sort(key=lambda r: (-int(r.get("used") or 0),
                                 r.get("created") or "", r["phrase"]))
        return rows

    def forget_learning(self, phrase=None):
        """Forget one lesson, or all of them when no phrase is named.

        Returns how many were actually removed, so a caller can tell a forget
        that forgot nothing from one that did. This is the owner's half of the
        loop: a lesson is the install's guess about what a phrasing meant, made
        by a model and accepted by a gate, and the person who typed it may
        simply disagree.
        """
        if phrase is None:
            n = len(self._repairs_get())
            if n:
                self._repairs_cache = {}
                self._save_repairs()
            return n
        return 1 if self._forget_repair(phrase) else 0

    def _touch_repair(self, text):
        """Count one answer a lesson gave, so the loop can be read later."""
        rows = self._repairs_get()
        entry = rows.get(self._repair_key(text))
        if entry is None:
            return None
        entry["used"] = int(entry.get("used") or 0) + 1
        entry["last"] = _now_iso()
        self._repairs_cache = rows
        self._save_repairs()
        return entry

    def _learned_repair(self, text):
        """What these exact words meant the last time the gates accepted a repair."""
        return ((self._repairs_get().get(self._repair_key(text)) or {})
                .get("repair"))

    def _save_repairs(self):
        # One read-modify-write under the cross-process write lock: inside a
        # turn the lock is held to turn end, outside one it covers this save.
        self._mark_write()
        with self._write_guard():
            fresh = self._repairs_read()
            base = getattr(self, "_repairs_base", None)
            cache = self._repairs_cache or {}
            if fresh == base:
                merged = cache
            else:
                base = base or {}
                # keys this process forgot stay gone; keys it added or
                # changed win over the fresh copy, everything else survives
                merged = dict(fresh)
                for k in base:
                    if k not in cache:
                        merged.pop(k, None)
                for k, v in cache.items():
                    if base.get(k) != v:
                        merged[k] = v
            tmp = self._repairs_path() + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(merged, fh, indent=1, sort_keys=True)
                fh.write("\n")
            os.replace(tmp, self._repairs_path())
            self._repairs_cache = merged
            self._repairs_base = copy.deepcopy(merged)

    def _remember_repair(self, text, repair, tool):
        """Keep a repaired phrasing, once the gates have accepted the repair.

        Only the exact words are stored. A lesson the model earned is not the
        owner saying what they meant, so it covers that sentence and nothing
        wider: a reworded question takes the ordinary path, and an owner's
        correction of the same question outranks it by being read first.
        """
        key = self._repair_key(text)
        if not key or not repair:
            return None
        rows = self._repairs_get()
        rows[key] = {"repair": repair, "tool": tool, "source": "decoder",
                     "created": _now_iso(), "used": 0, "last": None}
        if len(rows) > self.REPAIR_LIMIT:
            # a store that keeps every typo forever is a curation problem
            # wearing a learning problem's clothes. The least used go first and
            # age only breaks ties, because a phrasing this person retypes is
            # the evidence that it is still theirs to need.
            old = sorted(rows, key=lambda k: (int(rows[k].get("used") or 0),
                                              rows[k].get("created") or ""))
            for k in old[:len(rows) - self.REPAIR_LIMIT]:
                rows.pop(k, None)
        self._repairs_cache = rows
        self._save_repairs()
        return rows[key]

    def _forget_repair(self, text):
        """Drop a lesson, because it stopped being true or the owner said so."""
        rows = self._repairs_get()
        if rows.pop(self._repair_key(text), None) is None:
            return False
        self._repairs_cache = rows
        self._save_repairs()
        return True

    def _replay_repair(self, text, repair):
        """Answer these words the way the accepted repair answered them.

        Returns the answer, or None when the repair no longer holds: the name
        was deleted, the tool grew a field, the words now point somewhere else.
        The refusal to answer is a refusal either way, so the caller falls back
        to the ordinary path rather than serving a stale answer.
        """
        self._in_fallback = True
        try:
            r2 = self._handle(repair)
        finally:
            self._in_fallback = False
        if r2.get("status") == "abstain":
            self._forget_repair(text)
            return None
        claimed = self._claimed_tool(text)
        if claimed and r2.get("tool") and r2.get("tool") != claimed:
            self._forget_repair(text)
            return None
        r2["proposed_by"] = "learned repair"
        r2["original"] = text
        self._touch_repair(text)
        return r2

    def _capture_event(self, text, reason, verdict, proposal=None,
                       replay=None):
        """One capture point, naming the user the row belongs to.

        Consolidation counts distinct people, and the writer is the only place
        that knows who. Keeping every capture point in one call is also what
        stops the next one from forgetting the field.
        """
        return capture.record(text, reason, verdict, proposal, replay,
                              user=self.user)

    def _state_path(self):
        """The legacy process-wide binding file (read only, single-user)."""
        return (os.environ.get("REBAR_STATE")
                or os.path.expanduser("~/.rebar/state.json"))

    def _state_get(self):
        try:
            d = json.load(open(self._state_path()))
        except Exception:
            return {}
        return d if isinstance(d, dict) else {}

    def _binding_path(self):
        """This workspace's own organisation binding."""
        return os.path.join(self.data, "org.json")

    def _binding_get(self):
        try:
            d = json.load(open(self._binding_path()))
        except Exception:
            return {}
        return d if isinstance(d, dict) else {}

    def _binding_set(self, org):
        self._private_json(self._binding_path(),
                           {"version": 1, "org": org or None,
                            "updated": _now_iso()})

    def _multi_tenant(self):
        """Whether a process-wide legacy binding would cross people here."""
        try:
            from core_py.rebar_access import multi_tenant_mode
            return bool(multi_tenant_mode(
                users_root=os.path.join(self.root, "users")))
        except Exception:
            # cannot prove this is the one-person case: never trust a
            # process-wide binding for a workspace
            return True

    def _org_binding(self):
        """(organisation name, where it came from) for this turn.

        Resolution is per call, never a process-global fact: the workspace's
        own org principal wins, then an explicit turn binding, then the legacy
        environment/state file. The first two are authoritative - a turn that
        names an organisation never silently falls back to another one -
        while the legacy pair exists only for installations with no
        membership document yet.
        """
        workspace = str(getattr(self, "_org_scope", None) or "").strip()
        if workspace:
            return workspace, "workspace"
        turn = str(getattr(self, "_turn_org", None) or "").strip()
        if turn:
            return turn, "turn"
        env = str(os.environ.get("REBAR_ORG") or "").strip()
        if env:
            return env, "env"
        state = str(self._state_get().get("org") or "").strip()
        if state:
            return state, "state"
        return None, None

    def _org_name(self):
        """Which organisation this workspace belongs to, or None.

        Resolution is per workspace and per turn, strongest first: a shared
        org workspace (``org-<id>``) is bound by its own name; a person by the
        ``org.json`` in their own workspace; then the legacy REBAR_ORG
        environment (a unit file, a single-user install); and only in a
        provably single-user deployment the old process-wide state file.
        That last one is read, never written: one person's binding must not
        become every person's binding. Unset means there is no org layer at
        all rather than an empty one that answers questions it has no
        evidence for.
        """
        name = str(getattr(self, "_org_scope", None) or "").strip()
        if not name:
            name = str(getattr(self, "_turn_org", None) or "").strip()
        if not name:
            name = str(self._binding_get().get("org") or "").strip()
        if not name:
            name = str(os.environ.get("REBAR_ORG") or "").strip()
        if not name and not self._multi_tenant():
            name = str(self._state_get().get("org") or "").strip()
        if not name:
            return None
        # the name becomes a directory, so it may not carry a path
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")
        if not safe:
            return None
        # A shared org workspace is the organisation itself; a person is bound
        # only while they are a member (a legacy org with no org.json has no
        # membership to check and keeps the old env-only behaviour).
        if self.user == "org-" + safe:
            return safe
        return safe if self._org_binding_allowed(safe) else None

    def _org_binding_allowed(self, org):
        """Membership check cached by (workspace, org, membership epoch).

        A removal bumps the epoch, so the cache can never outlive the fact
        it caches; a legacy members file without a version is keyed by its
        stat fields instead.
        """
        try:
            from rebar_mcp_server.orgs import OrgStore, org_binding_allowed
        except Exception:
            return True
        try:
            epoch = OrgStore(self.root).membership_epoch(org)
        except Exception:
            epoch = None
        key = (org, self.user, epoch)
        cached = getattr(self, "_org_bind_cache", None)
        if isinstance(cached, tuple) and cached[0] == key:
            return cached[1]
        try:
            allowed = bool(org_binding_allowed(self.root, self.user, org))
        except Exception:
            allowed = False
        # A turn-named organisation must be backed by real membership: an
        # untrusted name never reaches the legacy all-workspace sweep.
        if allowed and str(getattr(self, "_turn_org", "") or "").strip() == org:
            try:
                if not OrgStore(self.root).has_membership(org):
                    allowed = False
            except Exception:
                allowed = False
        self._org_bind_cache = (key, allowed)
        return allowed

    def set_turn_org(self, org):
        """Bind (or clear) the organisation for this controller's turns."""
        name = str(org or "").strip()
        self._turn_org = name or None
        bound, source = self._org_binding()
        return {"turn_org": self._turn_org, "org": self._org_name(),
                "source": source, "requested": bound}

    def _org_role(self, org=None):
        """The caller's role in the organisation, or None without a model.

        None means "no membership model to enforce" (a legacy org with only
        an orgs/<id> directory), never "unknown member": a real organisation
        document that refuses the caller is already filtered out by
        _org_name.
        """
        org = org or self._org_name()
        if not org:
            return None
        if self.user == "org-" + org:
            # the shared workspace itself is the organisation's own turn,
            # already authorised by org_scope before it was opened
            return "owner"
        try:
            from rebar_mcp_server.orgs import OrgStore
            store = OrgStore(self.root)
            if not os.path.exists(os.path.join(store.org_dir(org),
                                              "org.json")):
                return None
            return store.role_of(org, self.user)
        except Exception:
            return None

    def _org_admin(self, org=None):
        """Whether the caller may change the organisation's shared learning."""
        org = org or self._org_name()
        if not org:
            return False
        if self.user == "org-" + org:
            return True
        try:
            from rebar_mcp_server.orgs import OrgStore, ROLE_RANK
            store = OrgStore(self.root)
            if not os.path.exists(os.path.join(store.org_dir(org),
                                              "org.json")):
                return True  # legacy, single-user organisation layer
            role = store.role_of(org, self.user)
            # a failed or missing lookup is a denial, never an implicit admin
            return (role is not None
                    and ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"])
        except Exception:
            return False

    def _org_learning_audit(self, org, event, target=None, detail=None):
        try:
            from rebar_mcp_server.orgs import OrgStore
            OrgStore(self.root)._audit(org, event, self.user, target,
                                       detail or {})
        except Exception:
            pass

    def _org_learning_denied(self, action, target=None):
        """A refusal when this person may not change shared learning."""
        org = self._org_name()
        if not org:
            return None
        role = self._org_role(org)
        if role is None or self._org_admin(org):
            return None
        self._org_learning_audit(org, "learning.%s.denied" % action, target,
                                 {"role": role})
        return {"ok": False, "code": "forbidden",
                "reason": "forbidden", "org": org, "role": role,
                "detail": ("the %s role cannot change shared learning; an "
                           "admin or owner must" % role)}

    def _member_workspace(self, base, uid):
        """One member's workspace, only when it really is under users/.

        The id comes from a members file or a directory listing, so it is
        untrusted input: a symlink called like a member must not make an
        organisation-wide scan read a directory outside the data root.
        """
        try:
            from rebar_mcp_server.orgs import valid_uid
        except Exception:
            valid_uid = lambda u: (bool(u) and u not in (".", "..")
                                   and "/" not in u and "\\" not in u)
        if not valid_uid(str(uid)):
            return None
        real_base = os.path.realpath(base)
        path = os.path.realpath(os.path.join(real_base, str(uid)))
        try:
            if os.path.commonpath([path, real_base]) != real_base:
                return None
        except ValueError:
            return None
        return path if os.path.isdir(path) else None

    def _org_member_uids(self):
        """The workspaces an organisation-wide scan may read, or None.

        None means "no organisation membership is recorded" (a legacy org), so
        the caller keeps its old sweep of every workspace. A recorded
        organisation bounds the sweep to its own people - and an empty member
        list means nobody, never everybody: one organisation's consolidation
        never reads another's records.
        """
        org = self._org_name()
        if not org:
            return None
        try:
            from rebar_mcp_server.orgs import OrgStore
            store = OrgStore(self.root)
            if not os.path.exists(os.path.join(store.org_dir(org),
                                              "org.json")):
                return None  # legacy: no membership file to bound the sweep
            return store.member_uids(org)
        except Exception:
            # A real organisation whose members cannot be read must scan
            # nobody, never everybody.
            return []

    def set_org(self, name):
        """Bind this workspace to an organisation, or clear the binding.

        The binding belongs to the workspace, not to the process: two people
        served by one server keep their own organisation. The legacy
        process-wide state file is only cleared in a provably single-user
        install, where it cannot affect anybody else.
        """
        n = (name or "").strip()
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", n).strip(".-") or None
        self._binding_set(safe)
        if not self._multi_tenant():
            legacy = self._state_get()
            if legacy.get("org") is not None:
                legacy.pop("org", None)
                self._private_json(self._state_path(),
                                   dict(sorted(legacy.items())),
                                   dir_mode=None)
        return {"state_org": safe,
                "env_org": (os.environ.get("REBAR_ORG") or "").strip() or None,
                "effective": self._org_name(), "scope": "workspace"}

    def _org_dir(self):
        n = self._org_name()
        return os.path.join(self.root, "orgs", n) if n else None

    def _org_phrasing_path(self):
        d = self._org_dir()
        return os.path.join(d, "phrasing.json") if d else None

    def _org_pending_path(self):
        d = self._org_dir()
        return os.path.join(d, "pending.json") if d else None

    def _org_entries(self):
        """Active phrasing entries this turn's actor may read.

        Membership is re-checked on every read (no cache to expire), so a
        removed member's next turn is empty; revoked tombstones are filtered
        by the store, so a stale legacy file cannot resurrect a word.
        """
        org = self._org_name()
        if not org:
            return {}
        try:
            from rebar_mcp_server.orgs import OrgStore
            rows = OrgStore(self.root).learning_entries(
                org, self.user, kind="phrasing")
        except Exception:
            return {}
        # The engine's contract is word -> entry; the store's ids carry the
        # kind so one document can hold phrasing and routines together.
        return {str(e.get("key")): e for e in rows.values() if e.get("key")}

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
