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
    DEFAULT_ROLE,
    OrgError,
    ROLE_RANK,
    _file_lock,
    _now,
    _read_json,
    org_workspace,
)

from rebar_mcp_server.orgs_profile import (
    _budget_payload,
)

class OrgStoreSyncMixin:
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
