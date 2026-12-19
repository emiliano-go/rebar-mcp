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

from rebar_mcp_server.orgs_model import (
    LEARNING_FILE,
    LEARNING_KINDS,
    LEARNING_VERSION,
    OrgError,
    _atomic_json,
    _file_lock,
    _learning_provenance,
    _now,
    _read_json,
    _read_json_strict,
    learning_key,
    learning_parts,
    valid_org_id,
)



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

