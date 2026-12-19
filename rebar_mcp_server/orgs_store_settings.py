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

from rebar_mcp_server.orgs_learning_store import (
    LearningStore,
)

from rebar_mcp_server.orgs_model import (
    DEFAULT_ROLE,
    JOIN_MODES,
    OrgError,
    ROLE_RANK,
    SECRET_NAME_RE,
    _atomic_json,
    _file_lock,
    _now,
    _parse_when,
    _read_json,
    _today,
    org_workspace,
    valid_org_id,
    valid_uid,
)

from rebar_mcp_server.orgs_profile import (
    ProfileStore,
    _caps_report,
    _caps_set,
)

class OrgStoreSettingsMixin:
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
        the expiry is returned so a caller can refuse a stale one.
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
    def learning(self, org):
        """The versioned shared-learning document of one organisation."""
        return LearningStore(self.root, org)
