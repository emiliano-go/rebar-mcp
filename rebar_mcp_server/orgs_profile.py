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
    OrgError,
    _atomic_json,
    _file_lock,
    _inside,
    _now,
    _read_json,
    valid_uid,
)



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
