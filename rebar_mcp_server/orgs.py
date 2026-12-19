"""The organisation model: accounts, memberships, roles, invites and settings.

One data root holds every person and every organisation:

    <root>/users/<uid>/            one person's private workspace
    <root>/orgs/<org>/data/         one organisation's tenant workspace
    <root>/users/org-<org>/         the legacy shared workspace (kept for
                                   rollback; see tenant.py)
    <root>/orgs/<org>/org.json      identity, join mode, settings, quota
    <root>/orgs/<org>/tenant.json   spaces, owner rules, migration state
    <root>/orgs/<org>/members.json  uid -> role
    <root>/orgs/<org>/invites.json  hashed invite codes
    <root>/orgs/<org>/settings.json harness caps (written by core_py.harness_caps)
    <root>/orgs/<org>/secrets.json  sealed organisation secrets, 0600
    <root>/orgs/<org>/audit.jsonl   hash-chained activity, no request text
    <root>/orgs/<org>/audit-base.json  retention checkpoint (seq + hash)
    <root>/orgs/<org>/usage.json    turn counters for quota enforcement
    <root>/audit-anchors/<org>.jsonl   audit head checkpoints (outside orgs/)
    <root>/keys/                   machine keys, 0600 in a 0700 directory
    <root>/orgs/<org>/budget.db     durable reserve/commit budget ledger
    <root>/orgs/<org>/sync.db       offline outbox, epochs and ACL tombstones

The organisation's shared workspace is an ordinary workspace principal named
``org-<org>``. That is what makes organisation scope real for every subsystem
at once - records, memory, retrieval and learning all already key off the
workspace - instead of a flag each tool would have to remember to honour. A
person reaches it only after this module checks that they are a member with a
role that may write; the workspace id itself is derived here, never taken from
a request.

Roles, strongest first: owner, admin, member, viewer. One owner exists (the
creator); ownership transfers explicitly. An invite is a capability: the code
is returned once, only its SHA-256 hash is stored, and it is single-use by
default. Every mutating call appends one audit row naming the actor and the
target but never a secret value or the text of a request.
"""
import calendar
import contextlib
import hashlib
import json
import os
import re
import secrets
import threading
import time

ORG_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
UID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")
SECRET_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")
ORG_WORKSPACE_PREFIX = "org-"

ROLES = ("viewer", "member", "admin", "owner")
ROLE_RANK = {name: i + 1 for i, name in enumerate(ROLES)}
DEFAULT_ROLE = "member"

JOIN_MODES = ("invite", "open", "closed")
DEFAULT_JOIN_MODE = "invite"

DEFAULT_QUOTA = {"max_members": 50, "turns_per_min": 0, "turns_per_day": 0}
DEFAULT_SETTINGS = {"default_scope": "personal"}

#: Keys an audit detail may never carry, and the shape of a value that is a
#: credential. Audit is append-only, so one leaked secret is forever.
_SECRET_KEY_RE = re.compile(r"secret|token|password|credential|api[_-]?key",
                            re.I)


class OrgError(Exception):
    """A refused organisation operation, with a machine-readable code."""

    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self):
        out = {"ok": False, "code": self.code, "error": self.message}
        out.update(self.extra)
        return out


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _today():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _parse_when(value):
    try:
        # The stored stamps are UTC (_now uses gmtime); mktime would read the
        # same text as local time and move every expiry by the zone offset.
        return calendar.timegm(time.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0.0


def valid_org_id(org):
    return isinstance(org, str) and bool(ORG_ID_RE.match(org))


def valid_uid(uid):
    """A person's workspace id: one plain component, not the org namespace."""
    return (isinstance(uid, str) and bool(UID_RE.match(uid))
            and uid not in (".", "..")
            and not uid.startswith(ORG_WORKSPACE_PREFIX))


def org_workspace(org):
    """The shared workspace principal of one organisation."""
    if not valid_org_id(org):
        raise OrgError("invalid_org", "invalid organisation id")
    return ORG_WORKSPACE_PREFIX + org


def org_of_workspace(uid):
    """The organisation a workspace id belongs to, or None for a person."""
    uid = str(uid or "")
    if uid.startswith(ORG_WORKSPACE_PREFIX):
        org = uid[len(ORG_WORKSPACE_PREFIX):]
        return org if valid_org_id(org) else None
    return None


def org_binding_allowed(root, uid, org):
    """Whether a person's workspace may bind to an organisation.

    A legacy deployment has an ``orgs/<id>`` directory but no organisation
    document: there is nobody to be a member of, and the old env-only binding
    keeps working. Once ``org.json`` exists the binding is a membership fact,
    so a stale REBAR_ORG (or a state file written before somebody left) can
    never put a person back into an organisation's shared layer.
    """
    if not valid_org_id(org):
        return False
    base = os.path.join(os.path.abspath(root), "orgs", org)
    doc = _read_json(os.path.join(base, "org.json"), {})
    if not doc or not doc.get("id"):
        return True
    if doc.get("deleted"):
        return False
    members = _read_json(os.path.join(base, "members.json"), {})
    rows = members.get("members") if isinstance(members, dict) else None
    return (isinstance(rows, dict) and str(uid) in rows) \
        or is_platform_admin(uid, root)


def slugify(name, fallback="org"):
    """A stable org id from a display name: lowercase, dashes, bounded."""
    raw = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower()).strip("-")
    raw = raw[:32].strip("-")
    if not raw or not raw[0].isalnum():
        raw = (fallback + ("-" + raw if raw else ""))[:32].strip("-")
    return raw if valid_org_id(raw) else fallback


def _atomic_json(path, obj, mode=0o600):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = path + ".tmp-%d-%d" % (os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=1, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        # A failed write must not leave a half document beside the real one.
        with contextlib.suppress(OSError):
            if os.path.exists(tmp):
                os.unlink(tmp)


def _read_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            value = json.load(fh)
    except (OSError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def _read_json_strict(path, default, what):
    """Like _read_json, but a document that exists and is unreadable refuses.

    Every caller is about to rewrite the document from what it read. Treating
    corruption as "empty" there would silently replace a whole members list or
    secret store with the one row being written, so a broken file is reported
    instead of overwritten.
    """
    try:
        with open(path, encoding="utf-8") as fh:
            value = json.load(fh)
    except FileNotFoundError:
        return default
    except OSError:
        return default
    except ValueError:
        raise OrgError("store_corrupt",
                       "%s is not readable JSON" % what) from None
    if not isinstance(value, type(default)):
        raise OrgError("store_corrupt", "%s has the wrong shape" % what)
    return value


def _inside(path, root):
    """The real path when it stays under root, else None (symlinks included)."""
    real = os.path.realpath(os.path.abspath(path))
    base = os.path.realpath(os.path.abspath(root))
    try:
        return real if os.path.commonpath([real, base]) == base else None
    except ValueError:
        return None


_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def _local_lock(key):
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.RLock()
        return lock


@contextlib.contextmanager
def _file_lock(path):
    """Serialise one organisation's read-modify-write across threads and processes.

    The in-process RLock is what makes two turns in one server safe; the
    ``flock`` is what makes two server processes safe. Locks are per
    organisation directory, so unrelated organisations never wait on one
    another.
    """
    local = _local_lock(path)
    with local:
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        fh = open(path, "a+")
        try:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except (ImportError, OSError):
                pass
            yield
        finally:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except (ImportError, OSError):
                pass
            fh.close()


def _clean_detail(detail):
    """An audit detail with credential-shaped values replaced by a marker."""
    if not isinstance(detail, dict):
        return detail
    out = {}
    for key, value in detail.items():
        if _SECRET_KEY_RE.search(str(key)):
            out[str(key)] = "<redacted>"
        elif isinstance(value, dict):
            out[str(key)] = _clean_detail(value)
        elif isinstance(value, (str, int, float, bool)) or value is None:
            out[str(key)] = value
        elif isinstance(value, (list, tuple)):
            out[str(key)] = [v for v in value
                             if isinstance(v, (str, int, float, bool))]
        else:
            out[str(key)] = repr(value)
    return out


# --------------------------------------------------------------- learning
#: The shared learning layer: one versioned document beside the organisation.
#: Each entry is keyed ``kind:key`` so a phrasing word and a routine word can
#: never overwrite each other, and each carries its evidence plus the
#: provenance of the last change (who, when, from what source).
LEARNING_FILE = "learning.json"
LEARNING_VERSION = 2
LEARNING_KINDS = ("phrasing", "routine")


def learning_key(kind, key):
    """The stable id of one shared entry, ``kind:key``."""
    return "%s:%s" % (kind, key)


def learning_parts(entry_key):
    """(kind, key) from one entry id; an id without a kind is ignored."""
    kind, _, key = str(entry_key or "").partition(":")
    return kind, key


def _learning_provenance(actor, source, at=None, reason=None, lineage=None):
    """Who changed one shared entry, when, and where the claim came from."""
    out = {"actor": str(actor or ""), "at": at or _now(),
           "source": str(source or "unknown")}
    if reason:
        out["reason"] = str(reason)
    if lineage:
        out["lineage"] = sorted(str(x) for x in lineage)
    return out


class LearningStore:
    """One organisation's shared learning, with provenance and tombstones.

    The store is per organisation (the tenant), not per process: every member
    of one organisation reads the same document, and two organisations never
    do. An entry is ``promoted`` (usable on a turn) or ``revoked`` (a
    tombstone). Revocation never deletes the row, because a legacy file
    written by an older process would otherwise bring the word back on the
    next dual-read; the tombstone is what makes "revoked" outlive a stale copy.

    Legacy ``phrasing.json`` and ``routines.json`` are still read first and the
    versioned document is layered on top. That dual-read is the migration:
    an upgraded installation keeps answering before any backfill runs, and
    the first write (or an explicit migrate) fills the new document.
    """

    def __init__(self, root, org):
        if not valid_org_id(org):
            raise OrgError("invalid_org", "invalid organisation id")
        self.root = os.path.abspath(root)
        self.org = org
        self.dir = os.path.join(self.root, "orgs", org)
        self.path = os.path.join(self.dir, LEARNING_FILE)
        self.lock_path = os.path.join(self.dir, ".learning.lock")
        self.phrasing_path = os.path.join(self.dir, "phrasing.json")
        self.routines_path = os.path.join(self.dir, "routines.json")

    # -- reading -------------------------------------------------------
    def _read_entries(self):
        doc = _read_json(self.path, {})
        entries = doc.get("entries") if isinstance(doc, dict) else None
        if not isinstance(entries, dict):
            return {}
        return {str(k): v for k, v in entries.items()
                if isinstance(v, dict) and learning_parts(k)[0]}

    def _read_for_write(self):
        """The entry map, or a refusal when an existing document is broken.

        Every caller is about to replace this document from what it read.
        Treating corruption as "empty" would silently drop every promoted
        word and every tombstone, so a broken file refuses instead.
        """
        doc = _read_json_strict(self.path, {},
                                "the organisation's learning file")
        entries = doc.get("entries") if isinstance(doc, dict) else None
        if entries is None:
            return {}
        if not isinstance(entries, dict) or any(
                not isinstance(v, dict) for v in entries.values()):
            raise OrgError(
                "store_corrupt",
                "the organisation's learning file is not an entry map")
        return {str(k): dict(v) for k, v in entries.items()}

    def legacy_phrasing(self):
        doc = _read_json(self.phrasing_path, {})
        words = doc.get("words") if isinstance(doc, dict) else None
        return words if isinstance(words, dict) else {}

    def legacy_routines(self):
        doc = _read_json(self.routines_path, {})
        rows = doc.get("routines") if isinstance(doc, dict) else None
        return rows if isinstance(rows, dict) else {}

    @staticmethod
    def _legacy_routine_last(tools):
        return max((str((v or {}).get("last") or "")
                    for v in (tools or {}).values()), default="")

    def entries(self, kind=None, include_revoked=False):
        """Every entry: legacy files first, the versioned store last.

        A stored entry always wins over a legacy one with the same id, which
        is what lets a revocation tombstone outlive a stale legacy file. A
        missing versioned document is not an error: it is an installation
        that has not been backfilled yet.
        """
        merged = {}
        for word, raw in self.legacy_phrasing().items():
            word = str(word or "").strip().lower()
            if not word:
                continue
            ent = raw if isinstance(raw, dict) else {}
            lineage = [str(x) for x in (ent.get("lineage") or [])]
            merged[learning_key("phrasing", word)] = {
                "kind": "phrasing", "key": word, "state": "promoted",
                "users": int(ent.get("users") or 0),
                "uses": int(ent.get("uses") or 0),
                "first": str(ent.get("first") or ""),
                "last": str(ent.get("last") or ""),
                "lineage": lineage,
                "provenance": _learning_provenance(
                    ent.get("by") or "legacy", "legacy:phrasing.json",
                    at=ent.get("at") or ent.get("last") or "",
                    lineage=lineage),
                "revision": 0, "legacy": True,
            }
        for word, raw in self.legacy_routines().items():
            word = str(word or "").strip().lower()
            tools = raw if isinstance(raw, dict) else {}
            if not word or not tools:
                continue
            last = self._legacy_routine_last(tools)
            merged[learning_key("routine", word)] = {
                "kind": "routine", "key": word, "state": "promoted",
                "tools": dict(tools), "last": last,
                "provenance": _learning_provenance(
                    "legacy", "legacy:routines.json", at=last),
                "revision": 0, "legacy": True,
            }
        for entry_id, raw in self._read_entries().items():
            row_kind, key = learning_parts(entry_id)
            if not row_kind or not key:
                continue
            ent = dict(raw)
            ent.setdefault("kind", row_kind)
            ent.setdefault("key", key)
            ent.setdefault("state", "promoted")
            ent.setdefault("provenance",
                           _learning_provenance("unknown", "unknown"))
            merged[entry_id] = ent
        if not include_revoked:
            merged = {k: v for k, v in merged.items()
                      if v.get("state") == "promoted"}
        if kind:
            merged = {k: v for k, v in merged.items()
                      if v.get("kind") == kind}
        return dict(sorted(merged.items()))

    def routines(self):
        """``{word: {tool: filing}}`` for the active shared routines."""
        out = {}
        for ent in self.entries(kind="routine").values():
            key = str(ent.get("key") or "")
            tools = ent.get("tools")
            if key and isinstance(tools, dict) and tools:
                out[key] = tools
        return dict(sorted(out.items()))

    def summary(self, include_revoked=True):
        """Entries with provenance, for an operator or a dashboard."""
        ents = self.entries(include_revoked=include_revoked)
        rows = []
        for entry_id, ent in ents.items():
            row = {"id": entry_id, "kind": ent.get("kind"),
                   "key": ent.get("key"), "state": ent.get("state"),
                   "provenance": ent.get("provenance") or {},
                   "revision": int(ent.get("revision") or 0),
                   "legacy": bool(ent.get("legacy"))}
            if ent.get("kind") == "routine":
                row["tools"] = ent.get("tools") or {}
            else:
                for name in ("users", "uses", "first", "last", "lineage"):
                    if ent.get(name) not in (None, "", []):
                        row[name] = ent[name]
            rows.append(row)
        return {"org": self.org, "path": self.path, "count": len(rows),
                "active": len([r for r in rows
                               if r["state"] == "promoted"]),
                "revoked": len([r for r in rows
                                if r["state"] == "revoked"]),
                "legacy_present": bool(self.legacy_phrasing()
                                       or self.legacy_routines()),
                "entries": rows}

    # -- writing -------------------------------------------------------
    def _write_entries(self, entries):
        _atomic_json(self.path, {"version": LEARNING_VERSION,
                                 "org": self.org,
                                 "entries": dict(sorted(entries.items()))})

    @staticmethod
    def _entry(kind, key, state, fields, provenance, revision):
        ent = {"kind": kind, "key": key, "state": state,
               "provenance": provenance,
               "revision": int(revision or 0)}
        for name in ("users", "uses", "first", "last", "lineage"):
            if fields.get(name) not in (None, "", []):
                ent[name] = fields[name]
        if isinstance(fields.get("tools"), dict):
            ent["tools"] = fields["tools"]
        return ent

    def upsert(self, kind, key, state, actor, source, evidence=None,
               tools=None, reason=None):
        """Promote or revoke one entry, serialised against every other writer."""
        key = str(key or "").strip().lower()
        if kind not in LEARNING_KINDS or not key:
            raise OrgError("invalid_key",
                           "a learning entry needs a known kind and a key")
        with _file_lock(self.lock_path):
            entries = self._read_for_write()
            entry_id = learning_key(kind, key)
            prev = entries.get(entry_id)
            prev = prev if isinstance(prev, dict) else {}
            fields = dict(prev)
            for name in ("users", "uses", "first", "last"):
                if evidence and evidence.get(name) not in (None, ""):
                    fields[name] = evidence[name]
            if evidence and evidence.get("lineage"):
                fields["lineage"] = [str(x) for x in evidence["lineage"]]
            if tools is not None:
                fields["tools"] = {str(t): dict(v)
                                   for t, v in tools.items()
                                   if isinstance(v, dict)}
            ent = self._entry(
                kind, key, state, fields,
                _learning_provenance(
                    actor, source, reason=reason,
                    lineage=(evidence or {}).get("lineage")
                    or fields.get("lineage")),
                int(prev.get("revision") or 0) + 1)
            entries[entry_id] = ent
            self._write_entries(entries)
            return dict(ent)

    def sync_phrasing(self):
        """Rewrite the legacy phrasing document from the active entries."""
        with _file_lock(self.lock_path):
            words = {}
            for entry_id, ent in self._read_for_write().items():
                kind, key = learning_parts(entry_id)
                if kind != "phrasing" or ent.get("state") != "promoted":
                    continue
                words[key] = {name: ent[name]
                              for name in ("users", "uses", "first",
                                           "last", "lineage")
                              if ent.get(name) not in (None, "", [])}
            _atomic_json(self.phrasing_path,
                         {"version": 1,
                          "words": dict(sorted(words.items()))})

    def sync_routines(self):
        """Rewrite the legacy routines document from the active entries."""
        with _file_lock(self.lock_path):
            rows = {}
            for entry_id, ent in self._read_for_write().items():
                kind, key = learning_parts(entry_id)
                if (kind == "routine" and ent.get("state") == "promoted"
                        and isinstance(ent.get("tools"), dict)):
                    rows[key] = ent["tools"]
            _atomic_json(self.routines_path,
                         {"version": 1, "derived": _now(),
                          "routines": dict(sorted(rows.items()))})

    def replace_phrasing(self, words, actor, source="save"):
        """Set the whole phrasing layer (the legacy ``_org_save`` contract).

        The legacy document stays the interchange format, so an older process
        reading the same organisation still sees the same words; the
        versioned document beside it keeps the provenance the old format
        cannot express.
        """
        clean = {}
        for word, raw in (words or {}).items():
            key = str(word or "").strip().lower()
            if key:
                clean[key] = dict(raw) if isinstance(raw, dict) else {}
        with _file_lock(self.lock_path):
            entries = self._read_for_write()
            for entry_id, ent in list(entries.items()):
                kind, key = learning_parts(entry_id)
                if (kind == "phrasing" and ent.get("state") == "promoted"
                        and key not in clean):
                    del entries[entry_id]
            for key, raw in clean.items():
                entry_id = learning_key("phrasing", key)
                prev = entries.get(entry_id)
                prev = prev if isinstance(prev, dict) else {}
                if prev.get("state") == "promoted":
                    for name in ("users", "uses", "first", "last", "lineage"):
                        if raw.get(name) not in (None, ""):
                            prev[name] = raw[name]
                    continue
                entries[entry_id] = self._entry(
                    "phrasing", key, "promoted", raw,
                    _learning_provenance(actor, source,
                                         lineage=raw.get("lineage")),
                    int(prev.get("revision") or 0) + 1)
            self._write_entries(entries)
            _atomic_json(self.phrasing_path,
                         {"version": 1,
                          "words": dict(sorted(
                              (k, {name: v[name]
                                   for name in ("users", "uses", "first",
                                                "last", "lineage")
                                   if v.get(name) not in (None, "", [])})
                              for k, v in clean.items()))})

    def replace_routines(self, routines, actor, source="consolidate"):
        """Set the whole routine layer, with provenance per word."""
        clean = {}
        for word, tools in (routines or {}).items():
            key = str(word or "").strip().lower()
            if not key or not isinstance(tools, dict):
                continue
            clean[key] = {str(t): dict(v) for t, v in tools.items()
                          if isinstance(v, dict)}
        with _file_lock(self.lock_path):
            entries = self._read_for_write()
            for entry_id, ent in list(entries.items()):
                kind, key = learning_parts(entry_id)
                if (kind == "routine" and ent.get("state") == "promoted"
                        and key not in clean):
                    del entries[entry_id]
            for key, tools in clean.items():
                entry_id = learning_key("routine", key)
                prev = entries.get(entry_id)
                prev = prev if isinstance(prev, dict) else {}
                entries[entry_id] = self._entry(
                    "routine", key, "promoted",
                    {"tools": tools,
                     "last": self._legacy_routine_last(tools)},
                    _learning_provenance(
                        actor, source,
                        lineage=sorted({u for t in tools.values()
                                        for u in (t.get("users") or [])})),
                    int(prev.get("revision") or 0) + 1)
            self._write_entries(entries)
            _atomic_json(self.routines_path,
                         {"version": 1, "derived": _now(),
                          "routines": dict(sorted(clean.items()))})

    def migrate(self, actor="migration"):
        """Backfill the versioned document from the legacy files, once.

        Idempotent: an id that already exists (promoted or revoked) is never
        overwritten, so a tombstone survives a re-run and a second run reports
        zero. The legacy files are left untouched as the rollback copy.
        """
        with _file_lock(self.lock_path):
            entries = self._read_for_write()
            added = {"phrasing": 0, "routine": 0}
            for kind, rows in (("phrasing", self.legacy_phrasing()),
                               ("routine", self.legacy_routines())):
                for key, raw in sorted(rows.items()):
                    key = str(key or "").strip().lower()
                    entry_id = learning_key(kind, key)
                    if not key or entry_id in entries:
                        continue
                    raw = raw if isinstance(raw, dict) else {}
                    if kind == "phrasing":
                        fields = {name: raw.get(name)
                                  for name in ("users", "uses", "first",
                                               "last", "lineage")}
                        at = str(raw.get("last") or "")
                    else:
                        fields = {"tools": dict(raw),
                                  "last": self._legacy_routine_last(raw)}
                        at = fields["last"]
                    ent = self._entry(
                        kind, key, "promoted", fields,
                        _learning_provenance(
                            actor, "legacy:%s.json" % kind, at=at,
                            lineage=fields.get("lineage")),
                        1)
                    ent["migrated"] = True
                    entries[entry_id] = ent
                    added[kind] += 1
            if added["phrasing"] or added["routine"]:
                self._write_entries(entries)
            return {"migrated": added["phrasing"] + added["routine"],
                    "phrasing": added["phrasing"],
                    "routine": added["routine"],
                    "total": len(entries), "path": self.path}


class OrgStore:
    """The organisation registry under one data root.

    Every public method returns a JSON-ready dict. A refusal is
    ``{"ok": False, "code": ..., "error": ...}`` rather than an exception, so
    the same answer crosses the MCP wire, the HTTP route and the CLI without
    each layer having to translate an exception type.
    """

    def __init__(self, root):
        if not root:
            raise ValueError("an organisation store needs a data root")
        self.root = os.path.abspath(root)
        self.orgs_root = os.path.join(self.root, "orgs")

    # -- paths ---------------------------------------------------------
    def org_dir(self, org):
        if not valid_org_id(org):
            raise OrgError("invalid_org", "invalid organisation id")
        path = os.path.join(self.orgs_root, org)
        if _inside(path, self.orgs_root) is None:
            raise OrgError("invalid_org", "organisation leaves the data root")
        return path

    def workspace_dir(self, org):
        """The organisation's shared workspace.

        The principal is unchanged (``org-<org>``); the directory is the
        tenant store under ``orgs/<org>/data`` once migrated, and the legacy
        ``users/org-<org>`` workspace after an explicit rollback. See
        tenant.py: the legacy tree is copied, verified and kept.
        """
        from . import tenant as _tenant
        return _tenant.workspace_data_dir(self.root, org_workspace(org))
    def _org_path(self, org, name):
        return os.path.join(self.org_dir(org), name)

    def _lock_path(self, org):
        return os.path.join(self.org_dir(org), ".lock")

    # -- raw documents (a caller holds the lock) ------------------------
    def _read_org(self, org, include_deleted=False):
        doc = _read_json(self._org_path(org, "org.json"), {})
        if not doc or not doc.get("id"):
            raise OrgError("not_found", "no such organisation: %s" % org)
        if doc.get("deleted") and not include_deleted:
            raise OrgError("not_found", "no such organisation: %s" % org)
        return doc

    def _read_members(self, org):
        doc = _read_json(self._org_path(org, "members.json"), {})
        members = doc.get("members") if isinstance(doc, dict) else None
        return members if isinstance(members, dict) else {}

    def _read_members_for_write(self, org):
        """The member map, or a refusal when the file cannot be trusted.

        A write is about to replace this document, so a corrupt file is never
        read as an empty organisation: that would drop every other member.
        """
        doc = _read_json_strict(self._org_path(org, "members.json"), {},
                                "the organisation's members file")
        members = doc.get("members")
        if not isinstance(members, dict) or any(
                not isinstance(entry, dict) for entry in members.values()):
            raise OrgError("store_corrupt",
                           "the organisation's members file is not a member map")
        return members

    def member_uids(self, org):
        """The people of one organisation, for bounded cross-workspace scans.

        No permission check: callers are engine internals that already decided
        the actor may run an organisation-wide operation. It reads one org's
        membership file and nothing else.
        """
        try:
            return sorted(self._read_members(org))
        except OrgError:
            return []
    def _read_invites(self, org):
        doc = _read_json(self._org_path(org, "invites.json"), {})
        invites = doc.get("invites") if isinstance(doc, dict) else None
        return invites if isinstance(invites, dict) else {}

    def _read_invites_for_write(self, org):
        doc = _read_json_strict(self._org_path(org, "invites.json"), {},
                                "the organisation's invites file")
        invites = doc.get("invites")
        if not isinstance(invites, dict):
            raise OrgError("store_corrupt",
                           "the organisation's invites file is not an invite map")
        return invites

    def _read_secrets_for_write(self, org):
        return _read_json_strict(self._org_path(org, "secrets.json"), {},
                                 "the organisation's secrets file")

    def _secrets_key(self, org):
        from . import org_secrets
        return org_secrets.load_key(self.root, org)

    def _load_secrets(self, org):
        """The organisation's secrets in the clear, migrating plaintext.

        The caller holds the organisation lock. A value that is already an
        envelope is authenticated and decrypted; a bare string is a legacy
        plaintext value and is sealed before this returns. Anything else is a
        corrupt store and refuses: there is no "treat it as plaintext" path.
        """
        from . import org_secrets
        try:
            raw = self._read_secrets_for_write(org)
            key = self._secrets_key(org)
            entries = [(str(name), value) for name, value in raw.items()
                       if SECRET_NAME_RE.match(str(name))]
            has_envelope = any(org_secrets.is_envelope(v)
                               for _n, v in entries)
            has_plaintext = any(isinstance(v, str) for _n, v in entries)
            if has_envelope and has_plaintext:
                # A mixed file means a partial migration or an edit by hand.
                # Guessing which half is real would turn an injected plaintext
                # value into a trusted secret; refuse both halves instead.
                raise OrgError("store_corrupt",
                               "the organisation's secrets file mixes "
                               "encrypted and plaintext entries")
            values, migrated = {}, 0
            for name, value in entries:
                if isinstance(value, str):
                    values[name] = value
                    migrated += 1
                elif org_secrets.is_envelope(value):
                    values[name] = org_secrets.unseal(
                        key, value, org_secrets.aad(org, name))
                else:
                    raise OrgError("store_corrupt",
                                   "the organisation's secrets file is not a "
                                   "secret map")
        except org_secrets.SecretError as exc:
            # One refusal shape for every caller: a key that cannot decrypt
            # is an error, never a value read as plaintext.
            raise OrgError(exc.code, exc.message) from None
        if migrated:
            self._write_secrets(org, values, key=key)
            self._audit(org, "secret.migrate", "system", None,
                        {"count": migrated})
        return values

    def _write_secrets(self, org, values, key=None):
        from . import org_secrets
        try:
            key = key or self._secrets_key(org)
            sealed = {}
            for name, value in values.items():
                sealed[name] = org_secrets.seal(
                    key, value, org_secrets.aad(org, name))
        except org_secrets.SecretError as exc:
            raise OrgError(exc.code, exc.message) from None
        _atomic_json(self._org_path(org, "secrets.json"), sealed, mode=0o600)

    def _read_usage_for_write(self, org):
        return _read_json_strict(self._org_path(org, "usage.json"), {},
                                 "the organisation's usage file")

    def _write_members(self, org, members):
        # The version is the membership epoch: every cache that resolves a
        # person's role keys on it, so a removal must never leave an old
        # answer readable. Bumping on every write is what makes that true
        # even when the writer forgot to pass an intent flag.
        path = self._org_path(org, "members.json")
        prev = _read_json(path, {})
        version = 1
        if isinstance(prev, dict):
            try:
                version = int(prev.get("version") or 0) + 1
            except (TypeError, ValueError):
                version = 1
        _atomic_json(path, {"version": version, "members": members,
                            "updated": _now()})

    def membership_epoch(self, org):
        """A value that changes whenever membership does, for cache keys.

        The stored version is authoritative for files written by this code;
        the stat fields cover a legacy members.json that predates it (a
        hand-edited file must also invalidate a cached role).
        """
        try:
            path = self._org_path(org, "members.json")
            st = os.stat(path)
        except (OSError, OrgError):
            return (0, 0, 0)
        doc = _read_json(path, {})
        raw = doc.get("version") if isinstance(doc, dict) else None
        try:
            version = int(raw or 0)
        except (TypeError, ValueError):
            version = 0
        return (version, st.st_mtime_ns, st.st_size)

    def _write_invites(self, org, invites):
        _atomic_json(self._org_path(org, "invites.json"),
                     {"version": 1, "invites": invites})

    def _write_org(self, org, doc):
        doc = dict(doc)
        doc["updated"] = _now()
        _atomic_json(self._org_path(org, "org.json"), doc)

    # -- roles ---------------------------------------------------------
    def _member_role(self, members, uid):
        ent = members.get(uid)
        return str(ent.get("role")) if isinstance(ent, dict) else None

    def role_of(self, org, uid):
        try:
            return self._member_role(self._read_members(org), str(uid))
        except OrgError:
            return None

    def _require(self, org, actor, need="viewer", members=None, doc=None):
        """The actor's role, or a refusal: membership is the whole boundary."""
        actor = str(actor or "")
        if not valid_uid(actor):
            raise OrgError("forbidden", "an authenticated person is required")
        doc = doc or self._read_org(org)
        members = members if members is not None else self._read_members(org)
        role = self._member_role(members, actor)
        platform = is_platform_admin(actor, self.root)
        if role is None and platform:
            return "owner"
        if role is None:
            raise OrgError("forbidden", "not a member of %s" % org)
        if ROLE_RANK.get(role, 0) < ROLE_RANK[need]:
            raise OrgError("forbidden", "%s requires the %s role (you are %s)"
                           % (org, need, role))
        return role

    # -- audit ---------------------------------------------------------
    def _audit(self, org, event, actor, target=None, detail=None):
        from . import org_audit
        row = {"ts": _now(), "event": str(event), "actor": str(actor or ""),
               "target": None if target is None else str(target),
               "detail": _clean_detail(detail or {})}
        path = self._org_path(org, "audit.jsonl")
        base_path = self._org_path(org, "audit-base.json")
        # The chain needs read-head-then-append to be one critical section.
        # A dedicated lock (not the organisation lock) keeps this safe even
        # when a caller already holds the latter.
        with _file_lock(self._org_path(org, ".audit.lock")):
            try:
                chained = org_audit.append(path, row,
                                           base=org_audit.read_base(base_path))
            except org_audit.AuditError as exc:
                raise OrgError("audit_unavailable", exc.message) from None
            try:
                org_audit.Anchor(self.root, org).append(
                    chained["seq"], chained["hash"], kind="head",
                    ts=chained.get("ts"))
            except org_audit.AuditError as exc:
                raise OrgError("audit_unavailable", exc.message) from None
        return chained

    def _audit_rows(self, org, limit=50):
        path = self._org_path(org, "audit.jsonl")
        rows = []
        try:
            with open(path, encoding="utf-8") as fh:
                for line in fh:
                    try:
                        row = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except OSError:
            return []
        return rows[-max(1, int(limit)):][::-1]

    def audit(self, org, actor, limit=50):
        try:
            self._require(org, actor, "admin")
            self._audit(org, "audit.read", actor, org, {"surface": "audit"})
            return {"ok": True, "org": org, "events": self._audit_rows(org, limit)}
        except OrgError as exc:
            return exc.payload()

    def activity(self, org, actor, limit=50):
        """What members may see: the shape of activity, details only for admins."""
        try:
            role = self._require(org, actor)
            self._audit(org, "audit.read", actor, org, {"surface": "activity"})
            rows = self._audit_rows(org, limit)
            if ROLE_RANK.get(role, 0) < ROLE_RANK["admin"]:
                rows = [{"ts": r.get("ts"), "event": r.get("event"),
                         "actor": r.get("actor"), "target": r.get("target")}
                        for r in rows]
            return {"ok": True, "org": org, "role": role, "events": rows}
        except OrgError as exc:
            return exc.payload()

    # -- audit integrity and retention ---------------------------------
    def verify_audit(self, org, actor):
        """Recompute the chain and compare it with the external anchor."""
        from . import org_audit
        try:
            self._require(org, actor, "admin")
            path = self._org_path(org, "audit.jsonl")
            base_path = self._org_path(org, "audit-base.json")
            with _file_lock(self._org_path(org, ".audit.lock")):
                got = org_audit.verify(path, org_audit.Anchor(self.root, org),
                                       base_path=base_path)
        except OrgError as exc:
            return exc.payload()
        except org_audit.AuditError as exc:
            return exc.payload()
        self._audit(org, "audit.verify", actor, org,
                    {"rows": got["rows"], "seq": got["seq"],
                     "head": str(got.get("head"))[:16]})
        return dict(got, org=org)

    def prune_audit(self, org, actor, days=None):
        """Apply the organisation's audit retention, keeping a verified base.

        Deleting audit rows is itself an administrative act: it is refused
        for non-admins, the base checkpoint is anchored before anything is
        deleted, and the prune leaves its own audit row on the new chain.
        """
        from . import org_audit
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                doc = self._read_org(org)
                if days is None:
                    days = ((doc.get("settings") or {}).get(
                        "audit_retention_days")
                        or os.environ.get(org_audit.RETENTION_ENV))
                try:
                    days = int(days)
                except (TypeError, ValueError):
                    return OrgError(
                        "invalid_retention",
                        "set audit_retention_days (or pass days) to a number "
                        "of days").payload()
                if days < 1 or days > 36500:
                    return OrgError("invalid_retention",
                                    "retention must be 1-36500 days").payload()
            path = self._org_path(org, "audit.jsonl")
            base_path = self._org_path(org, "audit-base.json")
            with _file_lock(self._org_path(org, ".audit.lock")):
                try:
                    anchor = org_audit.Anchor(self.root, org)
                    base = org_audit.prune(
                        path, base_path, days,
                        on_base=lambda row: anchor.append(
                            row["seq"], row["hash"], kind="base",
                            ts=row.get("ts")))
                except org_audit.AuditError as exc:
                    return exc.payload()
            if base is None:
                return {"ok": True, "org": org, "pruned": 0,
                        "retention_days": days}
        except OrgError as exc:
            return exc.payload()
        self._audit(org, "audit.prune", actor, org,
                    {"days": days, "base_seq": base["seq"]})
        return {"ok": True, "org": org, "retention_days": days,
                "base_seq": base["seq"], "base_hash": base["hash"]}

    def directory(self, actor):
        """Every workspace account this install knows, for a platform admin.

        The dashboard's operator directory is a read over what already exists:
        one row per ``users/<uid>`` workspace, plus anyone named only by a
        membership file, with the profile the person filled in and the
        organisations they belong to. It is an installation-wide view, so the
        same platform-admin check that guards ``orgs?all=1`` guards it here;
        a person's email is their own profile field and never another's guess.
        """
        if not is_platform_admin(actor, self.root):
            return OrgError("forbidden",
                            "only a platform admin may list every user"
                            ).payload()
        people = set()
        try:
            for name in os.listdir(os.path.join(self.root, "users")):
                if valid_uid(name):
                    people.add(name)
        except OSError:
            pass
        memberships = {}
        try:
            org_names = sorted(os.listdir(self.orgs_root))
        except OSError:
            org_names = []
        for org in org_names:
            if not valid_org_id(org):
                continue
            doc = _read_json(os.path.join(self.orgs_root, org, "org.json"), {})
            if doc.get("deleted"):
                continue
            for uid in self._read_members(org):
                if valid_uid(uid):
                    people.add(uid)
                    memberships.setdefault(uid, []).append(org)
        profiles = ProfileStore(self.root)
        rows = []
        for uid in sorted(people):
            prof = profiles.get(uid)
            rows.append({
                "id": uid,
                "name": (prof.get("display_name") if isinstance(prof, dict)
                         else None) or uid,
                "email": (prof.get("email") if isinstance(prof, dict)
                          else None) or "",
                "role": "admin" if is_platform_admin(uid, self.root) else "member",
                "status": "active",
                "orgs": sorted(memberships.get(uid, [])),
            })
        return {"ok": True, "users": rows, "count": len(rows)}

    # -- identity ------------------------------------------------------
    def create(self, name, owner, slug=None):
        owner = str(owner or "")
        if not valid_uid(owner):
            return OrgError("forbidden",
                            "an authenticated person is required").payload()
        display = str(name or "").strip()[:80]
        if not display:
            return OrgError("invalid_name", "an organisation needs a name").payload()
        wanted = slugify(slug or display)
        if slug and not valid_org_id(str(slug)):
            return OrgError("invalid_org",
                            "slug must be lowercase letters, digits or dashes"
                            ).payload()
        with _file_lock(os.path.join(self.orgs_root, ".create.lock")):
            org = wanted
            n = 2
            while True:
                try:
                    os.makedirs(self.org_dir(org), mode=0o700)
                    break
                except FileExistsError:
                    # A directory, a file or a leftover symlink all reserve
                    # the name; a plain file used to turn create into a 500.
                    org = "%s-%d" % (wanted[:30], n)
                    n += 1
                    if n > 1000:
                        return OrgError(
                            "org_exists",
                            "no free organisation id near %s" % wanted
                        ).payload()
            path = self.org_dir(org)
            doc = {"version": 1, "id": org, "name": display, "slug": org,
                   "owner": owner, "created": _now(), "updated": _now(),
                   "join_mode": DEFAULT_JOIN_MODE,
                   "settings": dict(DEFAULT_SETTINGS),
                   "quota": dict(DEFAULT_QUOTA), "deleted": False}
            self._write_org(org, doc)
            self._write_members(org, {owner: {"role": "owner",
                                              "joined": _now(),
                                              "invited_by": None}})
            self._write_invites(org, {})
            self._audit(org, "org.create", owner, org, {"name": display})
        return {"ok": True, "org": self.get(org, owner)["org"]}

    def get(self, org, actor=None, all_orgs=False):
        try:
            doc = self._read_org(org)
            if actor is None and not all_orgs:
                return {"ok": False, "code": "forbidden",
                        "error": "an authenticated person is required"}
            if all_orgs and is_platform_admin(actor, self.root):
                role = "platform_admin"
            else:
                members = self._read_members(org)
                role = self._member_role(members, actor)
                if role is None and is_platform_admin(actor, self.root):
                    role = "platform_admin"
                else:
                    role = self._require(org, actor, doc=doc,
                                         members=members)
            members = self._read_members(org)
            return {"ok": True, "org": _public_org(doc),
                    "role": role, "members": len(members)}
        except OrgError as exc:
            return exc.payload()

    def list_for(self, actor, all_orgs=False):
        actor = str(actor or "")
        if not valid_uid(actor):
            return {"ok": False, "code": "forbidden",
                    "error": "an authenticated person is required"}
        admin = all_orgs and is_platform_admin(actor, self.root)
        out = []
        try:
            names = sorted(os.listdir(self.orgs_root))
        except OSError:
            names = []
        for org in names:
            if not valid_org_id(org) or not os.path.isdir(
                    os.path.join(self.orgs_root, org)):
                continue
            try:
                doc = self._read_org(org)
            except OrgError:
                continue
            members = self._read_members(org)
            role = self._member_role(members, actor)
            if role is None and not admin:
                continue
            out.append({"id": org, "name": doc.get("name") or org,
                        "role": role, "join_mode": doc.get("join_mode"),
                        "members": len(members),
                        "created": doc.get("created")})
        return {"ok": True, "user": actor, "orgs": out,
                "all": bool(admin)}

    def update(self, org, actor, name=None, join_mode=None):
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "admin", doc=doc)
                if name is not None:
                    clean = str(name).strip()[:80]
                    if not clean:
                        return OrgError("invalid_name",
                                        "name cannot be empty").payload()
                    doc["name"] = clean
                if join_mode is not None:
                    mode = str(join_mode).strip().lower()
                    if mode not in JOIN_MODES:
                        return OrgError("invalid_join_mode",
                                        "join_mode must be invite, open or closed"
                                        ).payload()
                    doc["join_mode"] = mode
                self._write_org(org, doc)
                self._audit(org, "org.update", actor, org,
                            {"name": name, "join_mode": join_mode})
                return {"ok": True, "org": _public_org(doc)}
        except OrgError as exc:
            return exc.payload()

    def delete(self, org, actor):
        """Soft-delete: the owner's act, and the shared data is kept for audit."""
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "owner", doc=doc)
                doc["deleted"] = True
                doc["deleted_at"] = _now()
                doc["deleted_by"] = actor
                self._write_org(org, doc)
                self._audit(org, "org.delete", actor, org, {})
                return {"ok": True, "org": org, "deleted": True}
        except OrgError as exc:
            return exc.payload()

    # -- membership ----------------------------------------------------
    def members(self, org, actor):
        try:
            role = self._require(org, actor)
            members = self._read_members(org)
            rows = [{"user": uid, "role": ent.get("role"),
                     "joined": ent.get("joined"),
                     "invited_by": ent.get("invited_by")}
                    for uid, ent in sorted(members.items())
                    if isinstance(ent, dict)]
            return {"ok": True, "org": org, "role": role,
                    "members": rows, "count": len(rows)}
        except OrgError as exc:
            return exc.payload()

    def add_member(self, org, actor, uid, role=DEFAULT_ROLE):
        uid = str(uid or "")
        role = str(role or DEFAULT_ROLE)
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "admin", doc=doc)
                if role not in ROLES or role == "owner":
                    return OrgError("invalid_role",
                                    "role must be viewer, member or admin").payload()
                if not valid_uid(uid):
                    return OrgError("invalid_user",
                                    "user must be a plain workspace name").payload()
                members = self._read_members_for_write(org)
                if uid in members:
                    return OrgError("already_member",
                                    "%s is already a member" % uid).payload()
                cap = int((doc.get("quota") or {}).get("max_members") or 0)
                if cap > 0 and len(members) >= cap:
                    return OrgError("quota_exceeded",
                                    "organisation member limit reached").payload()
                members[uid] = {"role": role, "joined": _now(),
                                "invited_by": actor}
                self._write_members(org, members)
                self._audit(org, "member.add", actor, uid, {"role": role})
                self._sync_local(org, "local_grant", uid, role)
                return {"ok": True, "org": org, "member": uid, "role": role}
        except OrgError as exc:
            return exc.payload()

    def set_role(self, org, actor, uid, role):
        uid, role = str(uid or ""), str(role or "")
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                actor_role = self._require(org, actor, "admin", doc=doc)
                if role not in ROLES:
                    return OrgError("invalid_role",
                                    "role must be one of %s"
                                    % ", ".join(ROLES)).payload()
                members = self._read_members_for_write(org)
                if uid not in members:
                    return OrgError("not_member",
                                    "%s is not a member" % uid).payload()
                old_owner = None
                if role == "owner":
                    if actor_role != "owner":
                        return OrgError("forbidden",
                                        "only the owner can transfer ownership"
                                        ).payload()
                    old_owner = doc.get("owner")
                    old = self._member_role(members, old_owner)
                    if old and isinstance(members.get(old_owner), dict):
                        members[old_owner]["role"] = "admin"
                    doc["owner"] = uid
                    self._write_org(org, doc)
                elif uid == doc.get("owner"):
                    return OrgError("forbidden",
                                    "the owner cannot be demoted; transfer "
                                    "ownership first").payload()
                members[uid]["role"] = role
                self._write_members(org, members)
                self._audit(org, "member.role", actor, uid,
                            {"role": role})
                # Ownership is a document fact that stays local; the merge
                # ACL carries the strongest non-owner role so a replica can
                # never mint a second owner from an old operation.
                if role == "owner" and old_owner and old_owner != uid:
                    self._sync_local(org, "local_grant", old_owner, "admin")
                self._sync_local(org, "local_grant", uid,
                                 "admin" if role == "owner" else role)
                return {"ok": True, "org": org, "member": uid, "role": role}
        except OrgError as exc:
            return exc.payload()

    def remove_member(self, org, actor, uid):
        uid = str(uid or "")
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                actor_role = self._require(org, actor, "admin", doc=doc)
                members = self._read_members_for_write(org)
                if uid not in members:
                    return OrgError("not_member",
                                    "%s is not a member" % uid).payload()
                if uid == doc.get("owner"):
                    return OrgError("forbidden",
                                    "the owner cannot be removed; transfer "
                                    "ownership first").payload()
                target = self._member_role(members, uid)
                if (target == "admin" and actor_role != "owner"
                        and uid != actor):
                    return OrgError("forbidden",
                                    "only the owner can remove an admin"
                                    ).payload()
                del members[uid]
                self._write_members(org, members)
                self._audit(org, "member.remove", actor, uid,
                            {"role": target})
                self._sync_local(org, "local_revoke", uid)
                return {"ok": True, "org": org, "removed": uid}
        except OrgError as exc:
            return exc.payload()

    def leave(self, org, actor):
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, doc=doc)
                members = self._read_members_for_write(org)
                if actor == doc.get("owner"):
                    return OrgError("owner_must_transfer",
                                    "transfer ownership before leaving"
                                    ).payload()
                members.pop(actor, None)
                self._write_members(org, members)
                self._audit(org, "member.leave", actor, actor, {})
                self._sync_local(org, "local_revoke", actor)
                return {"ok": True, "org": org, "left": actor}
        except OrgError as exc:
            return exc.payload()

    # -- invites and join ---------------------------------------------
    def create_invite(self, org, actor, role=DEFAULT_ROLE, email=None,
                      expires_days=7, max_uses=1):
        role = str(role or DEFAULT_ROLE)
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "admin", doc=doc)
                if role not in ROLES or role == "owner":
                    return OrgError("invalid_role",
                                    "invite role must be viewer, member or admin"
                                    ).payload()
                try:
                    days = max(1, min(int(expires_days), 90))
                    uses = max(1, min(int(max_uses), 100))
                except (TypeError, ValueError):
                    return OrgError("invalid_invite",
                                    "expires_days and max_uses must be numbers"
                                    ).payload()
                mail = str(email or "").strip().lower() or None
                if mail and not _valid_email(mail):
                    return OrgError("invalid_email",
                                    "email is not an address").payload()
                code = secrets.token_urlsafe(24)
                inv_id = secrets.token_hex(8)
                invites = self._read_invites_for_write(org)
                invites[inv_id] = {
                    "id": inv_id,
                    "code_hash": hashlib.sha256(code.encode()).hexdigest(),
                    "prefix": code[:8], "role": role, "email": mail,
                    "created_by": actor, "created": _now(),
                    "expires": time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ",
                        time.gmtime(time.time() + days * 86400)),
                    "max_uses": uses, "uses": 0, "accepted_by": [],
                    "revoked": False}
                self._write_invites(org, invites)
                self._audit(org, "invite.create", actor, inv_id,
                            {"role": role, "email": mail})
                return {"ok": True, "org": org, "id": inv_id, "code": code,
                        "role": role, "email": mail,
                        "expires": invites[inv_id]["expires"],
                        "max_uses": uses,
                        "note": "the code is shown once; share it, do not store it"}
        except OrgError as exc:
            return exc.payload()

    def invites(self, org, actor):
        try:
            self._require(org, actor, "admin")
            rows = []
            for inv in self._read_invites(org).values():
                if not isinstance(inv, dict):
                    continue
                rows.append({k: inv.get(k) for k in
                             ("id", "prefix", "role", "email", "created_by",
                              "created", "expires", "max_uses", "uses",
                              "accepted_by", "revoked")})
            return {"ok": True, "org": org,
                    "invites": sorted(rows, key=lambda r: str(r.get("created")))}
        except OrgError as exc:
            return exc.payload()

    def revoke_invite(self, org, actor, invite):
        invite = str(invite or "")
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                invites = self._read_invites_for_write(org)
                hit = invites.get(invite)
                if not isinstance(hit, dict):
                    return OrgError("not_found", "no such invite").payload()
                hit["revoked"] = True
                self._write_invites(org, invites)
                self._audit(org, "invite.revoke", actor, invite, {})
                self._sync_local(org, "local_invite_revoke", invite)
                return {"ok": True, "org": org, "revoked": invite}
        except OrgError as exc:
            return exc.payload()

    def accept_invite(self, code, actor, org=None):
        """Redeem one invite code, optionally only inside one organisation.

        ``org`` is the organisation the request named. Without it the code is
        a capability that finds its own organisation (the accept endpoint);
        with it, a code minted elsewhere must not quietly join a different
        organisation than the one in the URL.
        """
        actor = str(actor or "")
        if not valid_uid(actor):
            return OrgError("forbidden",
                            "an authenticated person is required").payload()
        if org is not None and not valid_org_id(org):
            return OrgError("invalid_org", "invalid organisation id").payload()
        digest = hashlib.sha256(str(code or "").encode()).hexdigest()
        try:
            names = [org] if org is not None else sorted(
                os.listdir(self.orgs_root))
        except OSError:
            names = []
        for name in names:
            if not valid_org_id(name):
                continue
            try:
                with _file_lock(self._lock_path(name)):
                    doc = self._read_org(name)
                    invites = self._read_invites_for_write(name)
                    hit = next((inv for inv in invites.values()
                                if isinstance(inv, dict)
                                and inv.get("code_hash") == digest), None)
                    if hit is None:
                        continue
                    if hit.get("revoked"):
                        return OrgError("invite_revoked",
                                        "this invite was revoked").payload()
                    if _parse_when(hit.get("expires")) < time.time():
                        return OrgError("invite_expired",
                                        "this invite expired").payload()
                    if int(hit.get("uses") or 0) >= int(hit.get("max_uses") or 1):
                        return OrgError("invite_used",
                                        "this invite has no uses left").payload()
                    members = self._read_members_for_write(name)
                    if actor in members:
                        return OrgError("already_member",
                                        "you are already a member of %s"
                                        % name).payload()
                    cap = int((doc.get("quota") or {}).get("max_members") or 0)
                    if cap > 0 and len(members) >= cap:
                        return OrgError("quota_exceeded",
                                        "organisation member limit reached"
                                        ).payload()
                    mail = hit.get("email")
                    if mail:
                        prof = ProfileStore(self.root).get(actor)
                        if str(prof.get("email") or "").lower() != mail:
                            return OrgError(
                                "invite_email_mismatch",
                                "this invite is for another email address"
                            ).payload()
                    members[actor] = {"role": hit.get("role") or DEFAULT_ROLE,
                                      "joined": _now(),
                                      "invited_by": hit.get("created_by")}
                    hit["uses"] = int(hit.get("uses") or 0) + 1
                    accepted = hit.get("accepted_by")
                    if not isinstance(accepted, list):
                        accepted = []
                    accepted.append(actor)
                    hit["accepted_by"] = accepted
                    self._write_members(name, members)
                    self._write_invites(name, invites)
                    self._audit(name, "invite.accept", actor, hit.get("id"),
                                {"role": members[actor]["role"]})
                    self._sync_local(name, "local_grant", actor,
                                     members[actor]["role"])
                    return {"ok": True, "org": name, "user": actor,
                            "role": members[actor]["role"]}
            except OrgError as exc:
                if exc.code == "store_corrupt":
                    return exc.payload()
                continue
        return OrgError("invite_invalid",
                        "no invite matches that code").payload()

    def join(self, org, actor, code=None):
        actor = str(actor or "")
        if not valid_uid(actor):
            return OrgError("forbidden",
                            "an authenticated person is required").payload()
        if code:
            if not valid_org_id(org):
                return OrgError("invalid_org",
                                "invalid organisation id").payload()
            try:
                self._read_org(org)
            except OrgError as exc:
                return exc.payload()
            return self.accept_invite(code, actor, org=org)
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                if doc.get("join_mode") != "open":
                    return OrgError("invite_required",
                                    "%s does not accept open joins" % org
                                    ).payload()
                members = self._read_members_for_write(org)
                if actor in members:
                    return OrgError("already_member",
                                    "you are already a member of %s"
                                    % org).payload()
                cap = int((doc.get("quota") or {}).get("max_members") or 0)
                if cap > 0 and len(members) >= cap:
                    return OrgError("quota_exceeded",
                                    "organisation member limit reached").payload()
                members[actor] = {"role": DEFAULT_ROLE, "joined": _now(),
                                  "invited_by": None}
                self._write_members(org, members)
                self._audit(org, "member.join", actor, actor, {})
                self._sync_local(org, "local_grant", actor, DEFAULT_ROLE)
                return {"ok": True, "org": org, "user": actor,
                        "role": DEFAULT_ROLE}
        except OrgError as exc:
            return exc.payload()

    # -- settings, caps, secrets ---------------------------------------
    def settings(self, org, actor):
        try:
            role = self._require(org, actor)
            doc = self._read_org(org)
            caps = _caps_report(self.org_dir(org))
            return {"ok": True, "org": org, "role": role,
                    "join_mode": doc.get("join_mode"),
                    "settings": doc.get("settings") or {},
                    "quota": doc.get("quota") or {},
                    "caps": caps.get("caps") or {},
                    "windows": caps.get("windows") or {},
                    "defaults": caps.get("defaults") or {}}
        except OrgError as exc:
            return exc.payload()

    def set_settings(self, org, actor, patch):
        if not isinstance(patch, dict):
            return OrgError("invalid_settings",
                            "settings patch must be an object").payload()
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "admin", doc=doc)
                changed = []
                if "join_mode" in patch:
                    mode = str(patch.get("join_mode") or "").lower()
                    if mode not in JOIN_MODES:
                        return OrgError("invalid_join_mode",
                                        "join_mode must be invite, open or closed"
                                        ).payload()
                    doc["join_mode"] = mode
                    changed.append("join_mode")
                settings = dict(doc.get("settings") or {})
                for key in ("default_scope", "audit_retention_days"):
                    if key in patch:
                        value = patch.get(key)
                        if key == "default_scope":
                            value = str(value or "")
                        if key == "default_scope" and value not in (
                                "personal", "org"):
                            return OrgError("invalid_settings",
                                            "default_scope must be personal or org"
                                            ).payload()
                        if key == "audit_retention_days":
                            try:
                                days = int(value)
                            except (TypeError, ValueError):
                                return OrgError(
                                    "invalid_settings",
                                    "audit_retention_days must be a whole "
                                    "number").payload()
                            if days < 0 or days > 36500:
                                return OrgError(
                                    "invalid_settings",
                                    "audit_retention_days is out of range"
                                ).payload()
                            if days == 0:
                                settings.pop(key, None)
                                changed.append(key)
                                continue
                            value = days
                        settings[key] = value
                        changed.append(key)
                quota = dict(doc.get("quota") or {})
                if "quota" in patch:
                    if not isinstance(patch.get("quota"), dict):
                        return OrgError("invalid_quota",
                                        "quota must be an object").payload()
                    for key in ("max_members", "turns_per_min",
                                "turns_per_day"):
                        if key in patch["quota"]:
                            try:
                                value = int(patch["quota"][key])
                            except (TypeError, ValueError):
                                return OrgError(
                                    "invalid_quota",
                                    "%s must be a whole number" % key
                                ).payload()
                            if value < 0 or value > 1000000:
                                return OrgError("invalid_quota",
                                                "%s is out of range" % key
                                                ).payload()
                            quota[key] = value
                            changed.append("quota." + key)
                caps = patch.get("caps")
                caps_out = None
                if caps is not None:
                    if not isinstance(caps, dict):
                        return OrgError("invalid_caps",
                                        "caps must be an object").payload()
                    ok, caps_out = _caps_set(caps, self.org_dir(org))
                    if not ok:
                        return {"ok": False, "code": "invalid_caps",
                                "error": caps_out.get("error")
                                or "invalid caps", "caps": caps_out}
                    changed.append("caps")
                doc["settings"] = settings
                doc["quota"] = quota
                self._write_org(org, doc)
                self._audit(org, "org.settings", actor, org,
                            {"changed": changed})
                out = self.settings(org, actor)
                if caps_out is not None:
                    out["caps_result"] = caps_out
                return out
        except OrgError as exc:
            return exc.payload()

    # -- tenant spaces -------------------------------------------------
    def spaces(self, org, actor):
        """The spaces inside one organisation's tenant, for any member."""
        try:
            role = self._require(org, actor)
            from . import tenant as _tenant
            state = _tenant.tenant_state(self.root, org)
            return {"ok": True, "org": org, "role": role,
                    "spaces": _tenant.spaces(self.root, org),
                    "tenant": state["tenant"], "mode": state["mode"]}
        except OrgError as exc:
            return exc.payload()

    def set_space(self, org, actor, space, **fields):
        """Rename or constrain one space: an administrator's act, audited."""
        try:
            self._require(org, actor, "admin")
            from . import tenant as _tenant
            # tenant.set_space takes the organisation lock itself; taking it
            # here as well would deadlock on a second flock of the same file.
            out = _tenant.set_space(self.root, org, space, **fields)
            self._audit(org, "org.space", actor, space,
                        {k: v for k, v in fields.items() if v is not None})
            return out
        except OrgError as exc:
            return exc.payload()

    def tenant(self, org, actor):
        """Where the shared workspace lives and what migration recorded."""
        try:
            self._require(org, actor)
            from . import tenant as _tenant
            state = _tenant.tenant_state(self.root, org)
            marker = _read_json(
                os.path.join(state["tenant"], _tenant.TENANT_MARKER), {})
            return {"ok": True, "org": org, "mode": state["mode"],
                    "state": state["state"],
                    "tenant": state["tenant"], "legacy": state["legacy"],
                    "files": marker.get("total_files"),
                    "bytes": marker.get("total_bytes"),
                    "aggregate": marker.get("aggregate"),
                    "conflicts": marker.get("conflicts") or []}
        except OrgError as exc:
            return exc.payload()

    def rollback_tenant(self, org, actor):
        """Return the shared workspace to the legacy tree: the owner's call.

        The tenant is renamed aside, never deleted, so this is reversible
        (migrate with force). Audited without content.
        """
        try:
            self._require(org, actor, "owner")
            from . import tenant as _tenant
            out = _tenant.rollback(self.root, org)
            self._audit(org, "org.tenant.rollback", actor, org,
                        {"ok": bool(out.get("ok")),
                         "aside": os.path.basename(str(out.get("aside") or ""))})
            return out
        except OrgError as exc:
            return exc.payload()

    def secrets_list(self, org, actor):
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                data = self._load_secrets(org)
                rows = [{"name": name, "set": bool(value),
                         "length": len(str(value))}
                        for name, value in sorted(data.items())]
                return {"ok": True, "org": org, "secrets": rows,
                        "note": "values are write-only"}
        except OrgError as exc:
            return exc.payload()

    def secret_set(self, org, actor, name, value):
        name = str(name or "")
        if not SECRET_NAME_RE.match(name):
            return OrgError("invalid_secret_name",
                            "secret name must be letters, digits, dot, dash "
                            "or underscore").payload()
        if not isinstance(value, str) or not value:
            return OrgError("invalid_secret",
                            "secret value must be a non-empty string").payload()
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                data = self._load_secrets(org)
                data[name] = value
                self._write_secrets(org, data)
                self._audit(org, "secret.set", actor, name, {})
                return {"ok": True, "org": org, "name": name, "set": True}
        except OrgError as exc:
            return exc.payload()

    def secret_delete(self, org, actor, name):
        name = str(name or "")
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                data = self._load_secrets(org)
                if name not in data:
                    return OrgError("not_found",
                                    "no such secret").payload()
                del data[name]
                self._write_secrets(org, data)
                self._audit(org, "secret.delete", actor, name, {})
                return {"ok": True, "org": org, "name": name, "deleted": True}
        except OrgError as exc:
            return exc.payload()

    def secret_value(self, org, actor, name):
        """Read one secret in the clear for a trusted consumer.

        Never exposed on the model surface: a value is for a tool that needs
        it, and the access is an audit event like every other org action.
        """
        name = str(name or "")
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                data = self._load_secrets(org)
                if name not in data:
                    return OrgError("not_found", "no such secret").payload()
                value = data[name]
                self._audit(org, "secret.access", actor, name,
                            {"audience": "direct"})
                return {"ok": True, "org": org, "name": name, "value": value}
        except OrgError as exc:
            return exc.payload()

    def secret_lease(self, org, actor, name, audience="tool", ttl_s=60):
        """A short-lived value for the tool named by ``audience``.

        The audit row records who, what and for which audience - never the
        value. The lease is advisory in Phase 0 (the consumer is in-process);
        the expiry is returned so a caller can refuse a stale one. Handing a
        value to a caller is an administrator's act, exactly like reading it
        directly: a member or viewer must not be able to lease a secret.
        """
        name = str(name or "")
        try:
            ttl = max(1, min(int(ttl_s), 3600))
        except (TypeError, ValueError):
            return OrgError("invalid_lease", "ttl_s must be a number").payload()
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                data = self._load_secrets(org)
                if name not in data:
                    return OrgError("not_found", "no such secret").payload()
                value = data[name]
                self._audit(org, "secret.lease", actor, name,
                            {"audience": str(audience or "")[:64], "ttl_s": ttl})
                return {"ok": True, "org": org, "name": name,
                        "audience": str(audience or "")[:64],
                        "expires": int(time.time()) + ttl, "value": value}
        except OrgError as exc:
            return exc.payload()

    # -- quota ---------------------------------------------------------
    def quota(self, org, actor):
        try:
            self._require(org, actor)
            doc = self._read_org(org)
            usage = _read_json(self._org_path(org, "usage.json"), {})
            return {"ok": True, "org": org, "limits": doc.get("quota") or {},
                    "usage": usage}
        except OrgError as exc:
            return exc.payload()

    def consume_turn(self, org, actor):
        """Count one organisation-scoped turn against its quota.

        A viewer may read the organisation but not spend its turns as itself;
        the counters are a fixed one-minute and one-day window, written under
        the organisation lock so two server processes share one budget.
        """
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                role = self._require(org, actor, doc=doc)
                if ROLE_RANK.get(role, 0) < ROLE_RANK["member"]:
                    return OrgError("forbidden",
                                    "the viewer role cannot run org turns"
                                    ).payload()
                limits = doc.get("quota") or {}
                now = int(time.time())
                usage = self._read_usage_for_write(org)
                minute = usage.get("minute") if isinstance(
                    usage.get("minute"), dict) else {}
                day = usage.get("day") if isinstance(usage.get("day"),
                                                     dict) else {}
                if now - int(minute.get("start") or 0) >= 60:
                    minute = {"start": now, "count": 0}
                if day.get("key") != _today():
                    day = {"key": _today(), "count": 0}
                per_min = int(limits.get("turns_per_min") or 0)
                per_day = int(limits.get("turns_per_day") or 0)
                if per_min > 0 and int(minute.get("count") or 0) >= per_min:
                    return OrgError(
                        "rate_limited", "organisation turn rate exceeded",
                        retry_after=max(1, 60 - (now - int(minute["start"])))
                    ).payload()
                if per_day > 0 and int(day.get("count") or 0) >= per_day:
                    return OrgError(
                        "rate_limited", "organisation daily turn limit reached",
                        retry_after=3600).payload()
                # The file counters above stay the compatibility record; the
                # durable ledger is what makes the admission decision survive
                # a crash and what carries per-member and per-unit budgets.
                # It is checked before either counter is written, so the two
                # can only disagree in the conservative direction.
                from rebar_mcp_server import org_budget
                budget = self._budget(org)
                try:
                    self._sync_budget_turn_limits(budget, org, limits)
                    budget.spend(self._budget_scopes(org, actor), "turns", 1,
                                 actor=actor)
                except org_budget.BudgetExceeded as exc:
                    return OrgError(
                        "rate_limited", exc.message,
                        retry_after=exc.extra.get("retry_after") or 1
                    ).payload()
                except Exception:  # noqa: BLE001 - the file counters above
                    # already hold the same limit; an unreadable ledger must
                    # not turn a valid turn into a 500.
                    pass
                minute["count"] = int(minute.get("count") or 0) + 1
                day["count"] = int(day.get("count") or 0) + 1
                usage.update({"version": 1, "minute": minute, "day": day,
                              "total": int(usage.get("total") or 0) + 1})
                _atomic_json(self._org_path(org, "usage.json"), usage)
                return {"ok": True, "org": org, "role": role,
                        "remaining": {
                            "minute": (None if per_min <= 0
                                       else max(0, per_min - minute["count"])),
                            "day": (None if per_day <= 0
                                    else max(0, per_day - day["count"]))}}
        except OrgError as exc:
            return exc.payload()

    def note_turn(self, org, actor, tool=None, status=None):
        """One audit row for an org-scoped turn: which tool, which outcome.

        Never the request text: an organisation's audit says who did what
        kind of thing, and the records themselves already carry the content.
        """
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor)
                self._audit(org, "turn", actor, org,
                            {"tool": tool, "status": status})
                return {"ok": True, "org": org}
        except OrgError as exc:
            return exc.payload()

    def scope(self, org, actor, for_turn=True):
        """Where an org-scoped turn runs, after the membership check.

        The caller gets the workspace principal and the settings directory;
        it never gets to name either one itself. A viewer may read the shared
        workspace (``for_turn=False``) but may not spend a turn as itself.
        """
        try:
            role = self._require(org, actor)
            if for_turn and ROLE_RANK.get(role, 0) < ROLE_RANK["member"]:
                return OrgError("forbidden",
                                "the viewer role cannot run org turns"
                                ).payload()
            return {"ok": True, "org": org, "role": role,
                    "workspace_user": org_workspace(org),
                    "settings_root": self.org_dir(org),
                    "personal_user": str(actor), "for_turn": bool(for_turn)}
        except OrgError as exc:
            return exc.payload()

    # -- shared learning ----------------------------------------------
    def learning(self, org):
        """The versioned shared-learning document of one organisation."""
        return LearningStore(self.root, org)

    def has_membership(self, org):
        """Whether this organisation records who its members are.

        A legacy deployment has an ``orgs/<id>`` directory and no
        ``org.json``: there is no membership to check, so the old env-bound
        behaviour is kept. Once the document exists, membership is the only
        boundary and an unknown org name is not a workspace.
        """
        doc = _read_json(self._org_path(org, "org.json"), {})
        return bool(doc and doc.get("id") and not doc.get("deleted"))

    def _learning_role(self, org, actor, need="viewer"):
        """(role, legacy) after the shared-learning membership check.

        The organisation's own workspace is the tenant itself, not a person,
        so it runs without a member row. Everyone else is checked against the
        live member map on every call: a removed member's next turn is empty
        because nothing was cached in the first place.
        """
        doc = _read_json(self._org_path(org, "org.json"), {})
        if not doc or not doc.get("id"):
            return None, True
        if doc.get("deleted"):
            raise OrgError("not_found", "no such organisation: %s" % org)
        if str(actor or "") == org_workspace(org):
            return "workspace", False
        return self._require(org, actor, need, doc=doc), False

    def learning_access(self, org, actor, need="viewer"):
        """Whether one actor may touch the shared layer this turn."""
        try:
            role, legacy = self._learning_role(org, actor, need)
            return {"ok": True, "org": org, "role": role,
                    "legacy": legacy}
        except OrgError as exc:
            return exc.payload()

    def learning_entries(self, org, actor, kind=None):
        """Active shared entries one actor may read: membership is the filter."""
        try:
            self._learning_role(org, actor, "viewer")
        except OrgError:
            return {}
        return self.learning(org).entries(kind=kind)

    def learning_routines(self, org, actor):
        """Active shared routines one actor may read."""
        try:
            self._learning_role(org, actor, "viewer")
        except OrgError:
            return {}
        return self.learning(org).routines()

    def learning_summary(self, org, actor, include_revoked=True):
        """The layer with provenance, for an operator or a dashboard."""
        try:
            role, legacy = self._learning_role(org, actor, "viewer")
        except OrgError as exc:
            return exc.payload()
        out = self.learning(org).summary(include_revoked=include_revoked)
        out.update({"ok": True, "role": role, "legacy": legacy})
        return out

    def learning_promote(self, org, actor, kind, key, evidence=None,
                         source=None):
        """Promote one shared entry; a real organisation needs an admin."""
        try:
            role, legacy = self._learning_role(org, actor, "admin")
        except OrgError as exc:
            return exc.payload()
        store = self.learning(org)
        store.migrate(actor="backfill")
        ent = store.upsert(kind, key, "promoted", actor,
                           source or "promote", evidence=evidence)
        if kind == "routine":
            store.sync_routines()
        else:
            store.sync_phrasing()
        self._audit(org, "learning.promote", actor, str(key),
                    {"kind": kind, "source": source or "promote",
                     "role": role, "legacy": legacy,
                     "users": ent.get("users"), "uses": ent.get("uses")})
        return {"ok": True, "org": org, "kind": kind, "key": key,
                "role": role, "legacy": legacy, "entry": ent}

    def learning_revoke(self, org, actor, kind, key, reason=None):
        """Revoke one shared entry, keeping a tombstone with provenance."""
        try:
            role, legacy = self._learning_role(org, actor, "admin")
        except OrgError as exc:
            return exc.payload()
        store = self.learning(org)
        store.migrate(actor="backfill")
        ent = store.upsert(kind, key, "revoked", actor, "revoke",
                           reason=reason or "operator")
        if kind == "routine":
            store.sync_routines()
        else:
            store.sync_phrasing()
        self._audit(org, "learning.revoke", actor, str(key),
                    {"kind": kind, "reason": reason or "operator",
                     "role": role, "legacy": legacy})
        return {"ok": True, "org": org, "kind": kind, "key": key,
                "role": role, "legacy": legacy, "entry": ent,
                "remaining": len(store.entries(kind=kind))}

    def learning_migrate(self, org, actor):
        """Backfill the versioned layer from the legacy files, with an audit row."""
        try:
            role, legacy = self._learning_role(org, actor, "admin")
        except OrgError as exc:
            return exc.payload()
        out = self.learning(org).migrate(actor=actor)
        self._audit(org, "learning.migrate", actor, org,
                    {"migrated": out["migrated"], "total": out["total"],
                     "role": role, "legacy": legacy})
        out.update({"ok": True, "org": org, "role": role, "legacy": legacy})
        return out
    # -- durable budgets ----------------------------------------------
    def _budget(self, org):
        from rebar_mcp_server import org_budget
        return org_budget.BudgetStore(self._org_path(org, "budget.db"))

    def _budget_scopes(self, org, actor):
        from rebar_mcp_server import org_budget
        return [org_budget.org_scope(org),
                org_budget.member_scope(org, actor)]

    def _sync_budget_turn_limits(self, budget, org, limits):
        """Keep the ledger's turn limits equal to the document's quota."""
        from rebar_mcp_server import org_budget
        scope = org_budget.org_scope(org)
        current = {row["period"]: row["limit_value"]
                   for row in budget.limits(scope, "turns")}
        for period, key in (("minute", "turns_per_min"),
                            ("day", "turns_per_day")):
            value = int(limits.get(key) or 0)
            if current.get(period) != (value or None):
                budget.set_limit(scope, "turns", period, value or None)

    def budget(self, org, actor):
        """Limits, spend and live holds for the organisation and its members.

        A member sees the organisation's scopes and their own; only an admin
        sees every member's spend.
        """
        try:
            role = self._require(org, actor)
            from rebar_mcp_server import org_budget
            budget = self._budget(org)
            full = budget.report()
            if ROLE_RANK.get(role, 0) >= ROLE_RANK["admin"]:
                rows = full["rows"]
            else:
                allowed = {org_budget.org_scope(org),
                           org_budget.member_scope(org, actor)}
                rows = [row for row in full["rows"]
                        if row["scope"] in allowed]
            return {"ok": True, "org": org, "role": role, "rows": rows,
                    "active_leases": full["active_leases"],
                    "now": full["now"]}
        except OrgError as exc:
            return exc.payload()

    def budget_member(self, org, actor, member):
        """The same report narrowed to one member's scope.

        A person may always read their own; another member's spend is an
        admin view.
        """
        try:
            role = self._require(org, actor)
            if (str(member) != str(actor)
                    and ROLE_RANK.get(role, 0) < ROLE_RANK["admin"]):
                return OrgError("forbidden",
                                "only an admin may read another member's "
                                "budget").payload()
            from rebar_mcp_server import org_budget
            out = self._budget(org).report(org_budget.member_scope(org,
                                                                  member))
            out.update({"org": org, "member": member})
            return out
        except OrgError as exc:
            return exc.payload()

    def budget_set(self, org, actor, limits, member=None):
        """Set limits for one unit: ``{unit: {period: value}}`` or ``{unit: n}``.

        ``turns`` on the organisation scope is mirrored into the document's
        legacy quota, so the old counter path and the ledger never disagree
        about the same budget.
        """
        if not isinstance(limits, dict) or not limits:
            return OrgError("invalid_budget",
                            "limits must be a non-empty object").payload()
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "admin", doc=doc)
                from rebar_mcp_server import org_budget
                if member is not None:
                    member = str(member)
                    if member not in self._read_members(org):
                        return OrgError("not_member",
                                        "%s is not a member" % member).payload()
                prepared = []
                for unit, spec in limits.items():
                    entries = (spec if isinstance(spec, dict)
                               else {org_budget.DEFAULT_PERIOD: spec})
                    for period, value in entries.items():
                        period = str(period)
                        if period not in org_budget.BUDGET_PERIODS:
                            return OrgError(
                                "invalid_budget",
                                "period must be one of %s"
                                % ", ".join(org_budget.BUDGET_PERIODS)
                            ).payload()
                        if value is not None:
                            try:
                                value = int(value)
                            except (TypeError, ValueError):
                                return OrgError(
                                    "invalid_budget",
                                    "%s.%s must be a whole number"
                                    % (unit, period)).payload()
                            if value < 0 or value > 10 ** 12:
                                return OrgError("invalid_budget",
                                                "%s.%s is out of range"
                                                % (unit, period)).payload()
                        prepared.append((str(unit), period, value))
                scope = (org_budget.member_scope(org, member) if member
                         else org_budget.org_scope(org))
                budget = self._budget(org)
                for unit, period, value in prepared:
                    # The organisation contract reads a turn limit of zero
                    # as "unlimited"; the general ledger reads zero as "none".
                    if unit == "turns" and value == 0:
                        value = None
                    budget.set_limit(scope, unit, period, value)
                if member is None and "turns" in limits:
                    spec = limits["turns"]
                    spec = spec if isinstance(spec, dict) else {"total": spec}
                    quota = dict(doc.get("quota") or {})
                    for period, key in (("minute", "turns_per_min"),
                                        ("day", "turns_per_day")):
                        if period in spec:
                            quota[key] = int(spec[period] or 0)
                    doc["quota"] = quota
                    self._write_org(org, doc)
                self._audit(org, "budget.set", actor,
                            member or org, {"changed": [
                                "%s.%s=%s" % row for row in prepared]})
                return {"ok": True, "org": org, "scope": scope,
                        "changed": ["%s.%s" % (u, p) for u, p, _ in prepared],
                        "budget": budget.report(scope)}
        except OrgError as exc:
            return exc.payload()

    def budget_reserve(self, org, actor, unit, amount=1, lease_seconds=60,
                       request_id=None):
        """Hold budget before doing the work; commit or release afterwards."""
        try:
            self._require(org, actor, "member")
            out = self._budget(org).reserve(
                self._budget_scopes(org, actor), unit, amount=amount,
                lease_seconds=lease_seconds, actor=actor,
                request_id=request_id)
            out["org"] = org
            return out
        except OrgError as exc:
            return exc.payload()
        except Exception as exc:  # noqa: BLE001 - a ledger refusal is data
            return _budget_payload(exc)

    def budget_commit(self, org, actor, lease, amount=None):
        """Turn a hold into spend; the amount can never exceed the hold."""
        try:
            role = self._require(org, actor, "member")
            ledger = self._budget(org)
            held = ledger.lease(lease)
            if isinstance(held, dict) and held.get("actor") \
                    and held["actor"] != actor \
                    and ROLE_RANK.get(role, 0) < ROLE_RANK["admin"]:
                return OrgError(
                    "forbidden",
                    "only the holder or an organisation admin may commit "
                    "this lease").payload()
            out = ledger.commit(lease, amount=amount, actor=actor)
            out["org"] = org
            return out
        except OrgError as exc:
            return exc.payload()
        except Exception as exc:  # noqa: BLE001
            return _budget_payload(exc)

    def budget_release(self, org, actor, lease, reason=None):
        """Give a hold back unspent (a failed or cancelled unit of work)."""
        try:
            role = self._require(org, actor, "member")
            ledger = self._budget(org)
            held = ledger.lease(lease)
            if isinstance(held, dict) and held.get("actor") \
                    and held["actor"] != actor \
                    and ROLE_RANK.get(role, 0) < ROLE_RANK["admin"]:
                return OrgError(
                    "forbidden",
                    "only the holder or an organisation admin may release "
                    "this lease").payload()
            out = ledger.release(lease, reason=reason, actor=actor)
            out["org"] = org
            return out
        except OrgError as exc:
            return exc.payload()
        except Exception as exc:  # noqa: BLE001
            return _budget_payload(exc)

    # -- offline outbox and merge -------------------------------------
    def _sync(self, org):
        from rebar_mcp_server import org_sync
        return org_sync.OrgSyncStore(self._org_path(org, "sync.db"),
                                     origin="local")

    def _sync_local(self, org, action, *args):
        """Mirror a local membership change into the outbox.

        The outbox is a sidecar: a broken sync database is reported in the
        audit trail but never turns a successful membership change into a
        failure. The ACL itself is still repaired by ``sync_reconcile``.
        """
        try:
            return getattr(self._sync(org), action)(*args)
        except Exception as exc:  # noqa: BLE001 - sidecar
            try:
                self._audit(org, "sync.error", "system", action,
                            {"error": str(exc)[:200]})
            except Exception:  # noqa: BLE001 - audit is best effort here
                pass
            return None

    def sync(self, org, actor):
        """This replica's outbox, epoch and ACL state."""
        try:
            self._require(org, actor)
            store = self._sync(org)
            out = store.report()
            out.update({"org": org, "acl": store.acl_snapshot(),
                        "invite_tombstones": store.invite_tombstones()})
            return out
        except OrgError as exc:
            return exc.payload()

    def sync_outbox(self, org, actor, state=None, limit=200):
        """Operations waiting to reach another replica (admin only)."""
        try:
            self._require(org, actor, "admin")
            return {"ok": True, "org": org,
                    **self._sync(org).outbox(state=state, limit=limit)}
        except OrgError as exc:
            return exc.payload()

    def sync_ack(self, org, actor, op_ids):
        """Mark delivered operations as acknowledged."""
        if isinstance(op_ids, str):
            op_ids = [op_ids]
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                out = self._sync(org).ack(op_ids)
                self._audit(org, "sync.ack", actor, org,
                            {"acked": out.get("acked")})
                return {"ok": True, "org": org, **out}
        except OrgError as exc:
            return exc.payload()

    def sync_merge(self, org, actor, ops):
        """Merge operations from another replica into this one.

        The ACL merge rules (epoch, tombstone, origin) decide first, then the
        winning rows are written to the ordinary members and invites
        documents. A rejected operation is kept in the conflict inbox with
        its reason; it is never silently dropped.
        """
        if not isinstance(ops, list):
            return OrgError("invalid_sync",
                            "ops must be a list of operations").payload()
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "admin", doc=doc)
                members = self._read_members_for_write(org)
                invites = self._read_invites_for_write(org)
                store = self._sync(org)
                protected = [doc["owner"]] if doc.get("owner") else []
                # Ownership is transferred locally, never by a merged op:
                # rewrite the role before the merge so the ACL state itself
                # stays owner-free, then report the rewrite as a conflict.
                prepared = [dict(op) if isinstance(op, dict) else op
                            for op in ops]
                owner_ops = []
                for op in prepared:
                    if (isinstance(op, dict) and op.get("kind") == "grant"
                            and str(op.get("role")) == "owner"):
                        op["role"] = "admin"
                        owner_ops.append(str(op.get("op_id") or ""))
                results = store.merge(prepared, protected=protected)
                for op_id in owner_ops:
                    store.note_conflict(op_id,
                                        "owner_role_needs_local_transfer")
                changed_members = changed_invites = False
                for row in results["applied"]:
                    subject = row["subject"]
                    if row["kind"] == "grant":
                        role = row["role"] or DEFAULT_ROLE
                        members[subject] = {"role": role, "joined": _now(),
                                            "invited_by": "sync"}
                        changed_members = True
                    elif row["kind"] == "revoke":
                        if members.pop(subject, None) is not None:
                            changed_members = True
                    elif row["kind"] == "invite_revoke":
                        hit = invites.get(subject)
                        if isinstance(hit, dict) and not hit.get("revoked"):
                            hit["revoked"] = True
                            changed_invites = True
                if changed_members:
                    self._write_members(org, members)
                if changed_invites:
                    self._write_invites(org, invites)
                self._audit(org, "sync.merge", actor, org, {
                    "applied": len(results["applied"]),
                    "conflicts": len(results["conflicts"]),
                    "duplicates": results["duplicates"]})
                return {"ok": True, "org": org, "members": len(members),
                        **results}
        except OrgError as exc:
            return exc.payload()

    def sync_conflicts(self, org, actor, include_resolved=False):
        try:
            self._require(org, actor, "admin")
            return {"ok": True, "org": org,
                    "conflicts": self._sync(org).conflict_rows(
                        include_resolved=include_resolved)}
        except OrgError as exc:
            return exc.payload()

    def sync_resolve(self, org, actor, conflict):
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                out = self._sync(org).resolve_conflict(conflict)
                self._audit(org, "sync.resolve", actor, conflict, out)
                return {"ok": True, "org": org, **out}
        except OrgError as exc:
            return exc.payload()

    def sync_configure(self, org, actor, origin=None, epoch=None):
        """Name the tenant's home region and/or raise the revocation floor."""
        try:
            with _file_lock(self._lock_path(org)):
                doc = self._read_org(org)
                self._require(org, actor, "admin", doc=doc)
                out = self._sync(org).configure(origin=origin, epoch=epoch)
                if origin is not None:
                    doc["home_region"] = out["origin"]
                    self._write_org(org, doc)
                self._audit(org, "sync.configure", actor, org,
                            {"origin": origin, "epoch": epoch})
                return {"ok": True, "org": org, **out}
        except OrgError as exc:
            return exc.payload()
        except Exception as exc:  # noqa: BLE001
            return OrgError("sync_error", str(exc)).payload()

    def sync_reconcile(self, org, actor):
        """Repair members.json from the ACL state after an interrupted merge."""
        try:
            with _file_lock(self._lock_path(org)):
                self._require(org, actor, "admin")
                members = self._read_members_for_write(org)
                fixed = self._sync(org).reconcile(members)
                if fixed != members:
                    self._write_members(org, fixed)
                    self._audit(org, "sync.reconcile", actor, org,
                                {"members": len(fixed)})
                return {"ok": True, "org": org, "members": len(fixed),
                        "changed": fixed != members}
        except OrgError as exc:
            return exc.payload()


class ProfileStore:
    """A person's account profile and onboarding, under their own workspace."""

    STEPS = ("profile", "org", "scope")

    def __init__(self, root):
        self.root = os.path.abspath(root)

    def profile_path(self, uid):
        if not valid_uid(uid):
            raise OrgError("invalid_user", "invalid user id")
        path = os.path.join(self.root, "users", uid, "profile.json")
        if _inside(path, self.root) is None:
            raise OrgError("invalid_user", "profile leaves the data root")
        return path

    def get(self, uid):
        uid = str(uid or "")
        try:
            path = self.profile_path(uid)
        except OrgError as exc:
            return exc.payload()
        data = _read_json(path, {})
        if not data.get("id"):
            data = _default_profile(uid)
        return _public_profile(data)

    def set(self, uid, display_name=None, email=None, locale=None,
            timezone=None, onboarded=None):
        uid = str(uid or "")
        try:
            path = self.profile_path(uid)
        except OrgError as exc:
            return exc.payload()
        with _file_lock(path + ".lock"):
            data = _read_json(path, {})
            if not data.get("id"):
                data = _default_profile(uid)
            if display_name is not None:
                name = str(display_name).strip()[:80]
                if not name:
                    return OrgError("invalid_name",
                                    "display_name cannot be empty").payload()
                data["display_name"] = name
                data["onboarding"]["profile"] = True
            if email is not None:
                mail = str(email).strip().lower()
                if mail and not _valid_email(mail):
                    return OrgError("invalid_email",
                                    "email is not an address").payload()
                data["email"] = mail or None
            if locale is not None:
                data["locale"] = str(locale).strip()[:16] or None
            if timezone is not None:
                data["timezone"] = str(timezone).strip()[:64] or None
            if onboarded is not None:
                data["onboarded"] = bool(onboarded)
            data["updated"] = _now()
            _atomic_json(path, data)
            return {"ok": True, "profile": _public_profile(data)}

    def onboarding(self, uid):
        uid = str(uid or "")
        prof = self.get(uid)
        if not prof.get("id"):
            return prof
        steps = dict(prof.get("onboarding") or {})
        complete = bool(prof.get("onboarded")) or all(
            steps.get(step) for step in self.STEPS)
        return {"ok": True, "user": uid, "profile": prof,
                "steps": steps, "required": list(self.STEPS),
                "complete": complete}

    def complete_step(self, uid, step, value=None):
        step = str(step or "")
        if step not in self.STEPS:
            return OrgError("invalid_step",
                            "step must be one of %s"
                            % ", ".join(self.STEPS)).payload()
        out = self.set(uid, onboarded=None)
        if not out.get("ok"):
            return out
        path = self.profile_path(uid)
        with _file_lock(path + ".lock"):
            data = _read_json(path, {})
            if not data.get("id"):
                data = _default_profile(str(uid))
            if step == "profile":
                name = str(value or data.get("display_name") or "").strip()
                if not name or name == str(uid):
                    return OrgError("invalid_name",
                                    "a display name is required").payload()
                data["display_name"] = name[:80]
            elif step == "org":
                data["onboarding"]["org"] = True
                data["onboarding"]["org_choice"] = str(value or "skip")[:40]
            elif step == "scope":
                scope = str(value or "personal").lower()
                if scope not in ("personal", "org"):
                    return OrgError("invalid_scope",
                                    "scope must be personal or org").payload()
                data["default_scope"] = scope
                data["onboarding"]["scope"] = True
            data["onboarding"]["profile"] = True
            if all(data["onboarding"].get(s) for s in self.STEPS):
                data["onboarded"] = True
            data["updated"] = _now()
            _atomic_json(path, data)
        return {"ok": True, "profile": _public_profile(data),
                "complete": bool(data.get("onboarded"))}


def _default_profile(uid):
    now = _now()
    return {"version": 1, "id": uid, "display_name": uid, "email": None,
            "locale": None, "timezone": None, "created": now, "updated": now,
            "onboarded": False,
            "onboarding": {"profile": False, "org": False, "scope": False}}


def _public_profile(data):
    out = {k: data.get(k) for k in
           ("id", "display_name", "email", "locale", "timezone", "created",
            "updated", "onboarded", "default_scope", "onboarding")}
    return out


def _public_org(doc):
    return {k: doc.get(k) for k in
            ("id", "name", "slug", "owner", "created", "updated", "join_mode",
             "settings", "quota", "deleted")}


def _valid_email(value):
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", str(value or "")))


def _budget_payload(exc):
    """A budget refusal as the same JSON-ready dict every org method returns."""
    payload = getattr(exc, "payload", None)
    if callable(payload):
        return payload()
    return OrgError("budget_error", str(exc)).payload()


def platform_admin_users(root=None):
    """The installation's operators, explicitly configured or inferred once.

    ``REBAR_ADMIN_USERS`` is the whole answer when it is set. Without it there
    is no implicit operator in a multi-user deployment; only the single-user
    local install keeps the historical convenience that its one workspace
    owner is the operator. The inference is the same rule the HTTP surface
    uses (``core_py.rebar_access.multi_tenant_mode``), so the tool server and
    the API can never disagree about who an admin is.
    """
    raw = os.environ.get("REBAR_ADMIN_USERS") or ""
    names = {part.strip() for part in raw.split(",") if part.strip()}
    if names:
        return names
    try:
        from core_py.rebar_access import multi_tenant_mode
    except Exception:  # noqa: BLE001 - no rule means no implicit admin
        return set()
    if root is None:
        root = os.environ.get("REBAR_DATA_ROOT") or ""
        if not root:
            try:
                from core_py import paths as _paths
                root = _paths.DATA
            except Exception:  # noqa: BLE001
                root = ""
    users_root = os.path.join(os.path.abspath(root), "users") if root else None
    try:
        multi = multi_tenant_mode(api_keys=os.environ.get("REBAR_API_KEYS"),
                                  users_root=users_root)
    except ValueError:
        return set()
    if multi:
        return set()
    return {os.environ.get("REBAR_CHAT_USER") or "default"}


def is_platform_admin(uid, root=None):
    """Whether this person may administer the installation itself."""
    return str(uid or "") in platform_admin_users(root)


# -- harness caps ----------------------------------------------------------
def _caps():
    from core_py import harness_caps
    return harness_caps


def _caps_report(org_dir):
    try:
        caps = _caps()
    except Exception:
        return {}
    try:
        report = caps.report(org_dir)
        windows = caps.windows(org_dir)
        defaults = {cap.name: cap.spec()
                    for cap in caps.CAPS if cap.auto}
    except Exception:
        return {}
    return {"caps": report.get("caps") or {}, "windows": windows,
            "defaults": defaults}


def _caps_set(values, org_dir):
    try:
        caps = _caps()
    except Exception:
        return False, {"error": "the harness caps module is not available"}
    try:
        return caps.set_caps(values, org_dir)
    except Exception as exc:  # noqa: BLE001 - a refusal is data here
        return False, {"error": "%s: %s" % (type(exc).__name__, exc)}


def effective_org_caps(org_dir):
    """The caps a turn in this organisation runs with, defaults included."""
    got = _caps_report(org_dir)
    if not got:
        return {}
    return {"caps": got.get("caps") or {}, "windows": got.get("windows") or {}}
