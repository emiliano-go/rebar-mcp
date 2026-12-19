"""The organisation commands on the engine's surface.

Thin on purpose: :mod:`rebar_mcp_server.orgs` owns the model and the checks,
and every method here names one of its operations. Keeping it a mixin means
the same calls are reachable from a turn, the MCP wire (``rebar_engine_call``),
the HTTP API, the CLI and :class:`model_api.ModelAPI` without a second copy of
the rules anywhere.

The actor is always ``self.user`` - the workspace this controller was opened
for - never a name from message text. An organisation's shared workspace
(``org-<id>``) is not a person, so these methods refuse there; the shared
workspace runs turns, it does not manage its own membership.
"""


class OrgsMixin:
    # -- stores --------------------------------------------------------
    def _org_store(self):
        from rebar_mcp_server.orgs import OrgStore
        return OrgStore(self.root)

    def _profile_store(self):
        from rebar_mcp_server.orgs import ProfileStore
        return ProfileStore(self.root)

    # -- account profile and onboarding --------------------------------
    def profile(self):
        """This person's account profile (provisioned with sane defaults)."""
        return self._profile_store().get(self.user)

    def profile_set(self, display_name=None, email=None, locale=None,
                    timezone=None, onboarded=None):
        """Update the caller's own profile; no field of another account."""
        return self._profile_store().set(
            self.user, display_name=display_name, email=email,
            locale=locale, timezone=timezone, onboarded=onboarded)

    def onboarding(self):
        """The steps a new account still has to finish."""
        return self._profile_store().onboarding(self.user)

    def onboarding_step(self, step, value=None):
        """Record one onboarding answer (profile, org, scope)."""
        return self._profile_store().complete_step(self.user, step, value)

    # -- organisations -------------------------------------------------
    def org_create(self, name, slug=None):
        """Create an organisation; the caller is its owner."""
        return self._org_store().create(name, self.user, slug=slug)

    def org_list(self, all_orgs=False):
        """The organisations this person belongs to (all: platform admin)."""
        return self._org_store().list_for(self.user, all_orgs=bool(all_orgs))

    def org_get(self, org):
        """One organisation, if the caller is a member."""
        return self._org_store().get(org, self.user)

    def org_update(self, org, name=None, join_mode=None):
        """Rename an organisation or change how people may join it."""
        return self._org_store().update(org, self.user, name=name,
                                        join_mode=join_mode)

    def org_delete(self, org):
        """Soft-delete an organisation (owner only; the data stays for audit)."""
        return self._org_store().delete(org, self.user)

    def org_members(self, org):
        return self._org_store().members(org, self.user)

    def org_member_add(self, org, user, role="member"):
        return self._org_store().add_member(org, self.user, user, role=role)

    def org_member_set_role(self, org, user, role):
        return self._org_store().set_role(org, self.user, user, role)

    def org_member_remove(self, org, user):
        return self._org_store().remove_member(org, self.user, user)

    def org_leave(self, org):
        return self._org_store().leave(org, self.user)

    # -- invites and join ----------------------------------------------
    def org_invite_create(self, org, role="member", email=None,
                          expires_days=7, max_uses=1):
        """Mint one invite; the code is returned once and stored only hashed."""
        return self._org_store().create_invite(
            org, self.user, role=role, email=email,
            expires_days=expires_days, max_uses=max_uses)

    def org_invites(self, org):
        return self._org_store().invites(org, self.user)

    def org_invite_revoke(self, org, invite):
        return self._org_store().revoke_invite(org, self.user, invite)

    def org_invite_accept(self, code):
        return self._org_store().accept_invite(code, self.user)

    def org_join(self, org, code=None):
        """Join an open organisation, or redeem an invite code."""
        return self._org_store().join(org, self.user, code=code)

    # -- settings, caps, secrets ---------------------------------------
    def org_settings(self, org):
        """Join mode, defaults, quota, and the harness caps in force."""
        return self._org_store().settings(org, self.user)

    def org_settings_set(self, org, patch):
        """Admin change to settings; caps are validated by harness_caps."""
        return self._org_store().set_settings(org, self.user, patch)

    def org_spaces(self, org):
        """The spaces inside the organisation's tenant and where it lives."""
        return self._org_store().spaces(org, self.user)

    def org_space_set(self, org, space, **fields):
        """Admin change to one space's metadata (name, visibility, ...)."""
        return self._org_store().set_space(org, self.user, space, **fields)

    def org_tenant(self, org):
        """Where the organisation's shared workspace lives and its migration."""
        return self._org_store().tenant(org, self.user)

    def org_tenant_rollback(self, org):
        """Owner-only: serve the legacy workspace again (reversible, audited)."""
        return self._org_store().rollback_tenant(org, self.user)

    def org_secrets(self, org):
        """Secret names and whether they are set; values are never returned."""
        return self._org_store().secrets_list(org, self.user)

    def org_secret_set(self, org, name, value):
        return self._org_store().secret_set(org, self.user, name, value)

    def org_secret_delete(self, org, name):
        return self._org_store().secret_delete(org, self.user, name)

    # -- audit, activity, quota ---------------------------------------
    def org_audit(self, org, limit=50):
        """Admin view of the organisation's audit trail."""
        return self._org_store().audit(org, self.user, limit=limit)

    def org_audit_verify(self, org):
        """Recompute the audit chain and compare it with its anchor."""
        return self._org_store().verify_audit(org, self.user)

    def org_audit_prune(self, org, days=None):
        """Apply audit retention (admin only), keeping a verifiable base."""
        return self._org_store().prune_audit(org, self.user, days=days)

    def org_activity(self, org, limit=50):
        """Member view: the shape of activity, details only for admins."""
        return self._org_store().activity(org, self.user, limit=limit)

    def org_quota(self, org):
        return self._org_store().quota(org, self.user)

    def user_directory(self):
        """Every account on the install, as a platform admin sees it."""
        return self._org_store().directory(self.user)

    def org_consume_turn(self, org):
        """Count one org-scoped turn against the organisation's quota."""
        return self._org_store().consume_turn(org, self.user)

    def org_note_turn(self, org, tool=None, status=None):
        """Audit one org-scoped turn without recording its text."""
        return self._org_store().note_turn(org, self.user,
                                           tool=tool, status=status)

    def org_scope(self, org, for_turn=True):
        """Where an org-scoped turn may run, after membership is checked."""
        return self._org_store().scope(org, self.user, for_turn=for_turn)

    # -- shared learning ----------------------------------------------
    def org_learning(self, org, include_revoked=True):
        """The shared learning layer with provenance, for members."""
        return self._org_store().learning_summary(
            org, self.user, include_revoked=bool(include_revoked))

    def org_learning_migrate(self, org):
        """Backfill the versioned layer from legacy files (admin)."""
        return self._org_store().learning_migrate(org, self.user)
    # -- durable budgets and the offline outbox ------------------------
    def org_budget(self, org):
        """Limits, spend and live holds for the organisation's budgets."""
        return self._org_store().budget(org, self.user)

    def org_budget_member(self, org, member):
        """The same budget report for one member's scope."""
        return self._org_store().budget_member(org, self.user, member)

    def org_budget_set(self, org, limits, member=None):
        """Admin: set ``{unit: {period: limit}}`` for the org or one member."""
        return self._org_store().budget_set(org, self.user, limits,
                                            member=member)

    def org_budget_reserve(self, org, unit, amount=1, lease_seconds=60,
                           request_id=None):
        """Hold budget for a unit of work; commit or release it afterwards."""
        return self._org_store().budget_reserve(
            org, self.user, unit, amount=amount, lease_seconds=lease_seconds,
            request_id=request_id)

    def org_budget_commit(self, org, lease, amount=None):
        """Turn a hold into spend (never more than was reserved)."""
        return self._org_store().budget_commit(org, self.user, lease,
                                               amount=amount)

    def org_budget_release(self, org, lease, reason=None):
        """Give a hold back without spending it."""
        return self._org_store().budget_release(org, self.user, lease,
                                                reason=reason)

    def org_sync(self, org):
        """This replica's outbox, epoch and ACL state."""
        return self._org_store().sync(org, self.user)

    def org_sync_outbox(self, org, state=None, limit=200):
        """Admin: operations waiting to reach another replica."""
        return self._org_store().sync_outbox(org, self.user, state=state,
                                             limit=limit)

    def org_sync_ack(self, org, op_ids):
        """Admin: mark delivered operations as acknowledged."""
        return self._org_store().sync_ack(org, self.user, op_ids)

    def org_sync_merge(self, org, ops):
        """Admin: merge operations from another replica, no resurrection."""
        return self._org_store().sync_merge(org, self.user, ops)

    def org_sync_conflicts(self, org, include_resolved=False):
        """Admin: operations the merge refused, with their reasons."""
        return self._org_store().sync_conflicts(
            org, self.user, include_resolved=include_resolved)

    def org_sync_resolve(self, org, conflict):
        """Admin: mark one merge conflict as reviewed."""
        return self._org_store().sync_resolve(org, self.user, conflict)

    def org_sync_configure(self, org, origin=None, epoch=None):
        """Admin: name the tenant's home region, raise the revocation floor."""
        return self._org_store().sync_configure(org, self.user, origin=origin,
                                                epoch=epoch)

    def org_sync_reconcile(self, org):
        """Admin: repair members.json from the merged ACL state."""
        return self._org_store().sync_reconcile(org, self.user)
