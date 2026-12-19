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
    DEFAULT_JOIN_MODE,
    DEFAULT_QUOTA,
    DEFAULT_ROLE,
    DEFAULT_SETTINGS,
    JOIN_MODES,
    OrgError,
    ROLES,
    ROLE_RANK,
    SECRET_NAME_RE,
    _atomic_json,
    _clean_detail,
    _file_lock,
    _inside,
    _now,
    _read_json,
    _read_json_strict,
    is_platform_admin,
    org_workspace,
    slugify,
    valid_org_id,
    valid_uid,
)

from rebar_mcp_server.orgs_profile import (
    ProfileStore,
    _public_org,
    _valid_email,
)

class OrgStoreCoreMixin:
    def __init__(self, root):
        if not root:
            raise ValueError("an organisation store needs a data root")
        self.root = os.path.abspath(root)
        self.orgs_root = os.path.join(self.root, "orgs")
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
