"""The access-control abstraction for the REBAR tool layer (07/12/26).

The model ENFORCES; the harness DECIDES. A policy is any object with:

    allowed(user, req) -> (ok, note)
        req = {"kind", "tool", "action", "mutation",
               "path"?, "spec"?}
        kind: "tool" | "admin" | "docs"
        The note names the capability, never other users' content.

    visible(user, tool, records) -> records
        The data-level hook: return only the records this principal may
        see. Invisible records never resolve, never join into answers,
        never appear in queries or counts - to that user they do not
        exist. The filter NEVER touches what gets saved: writes see the
        full archive, so a hidden record can never be dropped by a
        filtered read-modify-write.

Safety doctrine:
- fail closed: a policy that raises, returns None, or returns anything
  but a clear (True, ...) DENIES.
- default open: no policy injected = today's single-user behavior
  (workspaces are already per-user isolated; every suite tests it).
- deny wins: in the declarative policy, deny beats allow, and a user
  who has any allow rule needs an explicit allow for everything else.
- enforcement lives at the model's choke points - do_create/do_edit/
  do_delete, resolve() and every read path, the registry admin, the
  docs layer - so chat, MCP, the intent-decoder replay and plan steps
  all pass the same gate. No surface bypasses the policy.
- a denial never leaks: responses name the capability, not the data.
"""

import json
import os
import re
import sys


class AccessDenied(Exception):
    """A mutation was refused by the access policy. Raised from the
    do_* choke points and converted to an abstain response at the one
    public entry (handle) - internal callers never see it."""

    def __init__(self, tool, action, note=None):
        super().__init__("%s:%s denied" % (tool, action))
        self.tool = tool
        self.action = action
        self.note = note


class AccessPolicy:
    """Base policy: allow everything, hide nothing. Subclass or wrap."""

    def allowed(self, user, req):
        return True, None

    def visible(self, user, tool, records):
        return records


class OpenPolicy(AccessPolicy):
    """The default: single-user back-compat. Workspace isolation (one
    directory per uid, uid fixed at construction) is the only boundary."""
    pass


def _match(cap, pat):
    """'meetings:create' vs patterns like 'meetings:*', '*:create',
    'admin:register_tool'. Exact caps only - no substring surprises."""
    return (pat == "*" or pat == cap
            or (":*" in pat and cap.startswith(pat.split(":*")[0] + ":"))
            or ("*:" in pat and cap.endswith(":" + pat.split("*:")[1])))


class RulePolicy(AccessPolicy):
    """Declarative policy from a JSON-able dict, so the harness can wire
    access control without writing code:

        {
          "*":     {"deny": ["admin:*"]},          # everyone: no admin
          "alice": {"allow": ["shopping:*",
                              "expenses:query",
                              "docs:*"],
                    "hide": {"facts": ["wifi"]}},  # record filter
          "bob":   {"deny": ["meetings:create"]}
        }

    Semantics (fail-closed):
    - "*" is the baseline; a user's own entry overrides it. Precedence:
      user deny > user allow > base deny > base allow > default.
      (An explicit user allow grants what "*" denies - otherwise a
      baseline deny could never be delegated per user.)
    - a user with at least one allow rule needs an explicit allow for
      every capability (default deny); a user with none inherits the
      baseline (default open when "*" has no allow either).
    - hide maps tool -> list of keys matched against a record's id or
      its item/title (case-insensitive substring) - hidden records are
      invisible to that user in every read path.
    Construction validates the shape and raises ValueError - the
    harness learns a bad config at boot, not at the first denial.
    """

    def __init__(self, rules=None):
        self.rules = {}
        if not isinstance(rules, dict):
            raise ValueError("RulePolicy: rules must be a dict")
        for user, r in rules.items():
            if not isinstance(r, dict):
                raise ValueError("RulePolicy: rules[%r] must be a dict"
                                 % user)
            bad = set(r) - {"allow", "deny", "hide"}
            if bad:
                raise ValueError("RulePolicy: unknown keys %s in %r"
                                 % (sorted(bad), user))
            for key in ("allow", "deny"):
                if key in r and (not isinstance(r[key], list)
                                or not all(isinstance(x, str)
                                           for x in r[key])):
                    raise ValueError("RulePolicy: rules[%r].%s must be a "
                                    "list of strings" % (user, key))
            if "hide" in r:
                h = r["hide"]
                if not isinstance(h, dict) or not all(
                        isinstance(v, list)
                        and all(isinstance(x, str) for x in v)
                        for v in h.values()):
                    raise ValueError("RulePolicy: rules[%r].hide must map"
                                     " tool -> list of keys" % user)
        self.rules = json.loads(json.dumps(rules))  # private copy

    def allowed(self, user, req):
        base = self.rules.get("*", {})
        mine = self.rules.get(user, {})
        cap = "%s:%s" % (req.get("tool"), req.get("action"))
        if any(_match(cap, p) for p in mine.get("deny", [])):
            return False, "the access policy denies %s" % cap
        if any(_match(cap, p) for p in mine.get("allow", [])):
            return True, None
        if any(_match(cap, p) for p in base.get("deny", [])):
            return False, "the access policy denies %s" % cap
        if any(_match(cap, p) for p in base.get("allow", [])):
            return True, None
        if mine.get("allow"):
            return False, "the access policy does not grant %s" % cap
        return True, None

    def visible(self, user, tool, records):
        hide = {}
        for src in (self.rules.get("*", {}).get("hide", {}),
                    self.rules.get(user, {}).get("hide", {})):
            for t, keys in src.items():
                hide.setdefault(t, [])
                for k in keys:
                    if k not in hide[t]:
                        hide[t].append(k)
        keys = [k.lower() for k in hide.get(tool, [])]
        if not keys:
            return records
        out = []
        for r in records:
            rid = str(r.get("id", "")).lower()
            name = str(r.get("item", r.get("title", ""))).lower()
            if any(k in rid or k in name for k in keys):
                continue
            out.append(r)
        return out


PRIVILEGES = ("read", "local_write", "external_read", "external_write",
              "destructive", "administrative")

_DESTRUCTIVE_ACTIONS = ("delete", "forget")
_WRITE_ACTIONS = ("create", "edit", "ingest")
_ADMIN_ACTIONS = ("register_tool", "unregister_tool")


def required_privilege(req):
    """The one capability a request needs, from its kind and its action."""
    if (req.get("kind") or "tool") == "admin":
        return "administrative"
    action = str(req.get("action") or "")
    if action in _DESTRUCTIVE_ACTIONS:
        return "destructive"
    if action in _ADMIN_ACTIONS:
        return "administrative"
    if action in _WRITE_ACTIONS:
        return "local_write"
    return "read"


def declared_privileges(spec):
    """What a tool spec promises, and nothing beyond it.

    A spec with no capability block at all is an old or generated one; it
    gets read and writes to its own archive, which is what a record store
    does, and never delete or anything off the machine. A spec that has a
    capability block but no privileges list is held to read alone, so a
    tool written against the newer contract cannot silently keep writes.
    """
    cap = (spec or {}).get("capability")
    if not isinstance(cap, dict):
        return ("read", "local_write")
    got = cap.get("privileges")
    if not isinstance(got, list):
        return ("read",)
    return tuple(p for p in got if isinstance(p, str))


class CapabilityPolicy(AccessPolicy):
    """Declared capabilities, conservative by default.

    Each tool declares the privileges it needs in its registry entry, and a
    request needing one the tool did not declare is refused. Deleting needs
    'destructive' and touching the registry needs 'administrative', so
    neither arrives by implication: installing a tool grants exactly what
    its manifest names and no more.

    It wraps another policy rather than replacing it, so a harness's rules
    still run first: their denial wins and this layer can only narrow. The
    spec travels on the request (req["spec"]), so the policy needs no view
    of the registry and a bench's injected registry is held to the same
    rule as the shipped one.
    """

    def __init__(self, inner=None, specs=None):
        self.inner = inner if inner is not None else OpenPolicy()
        self.specs = specs or {}

    def allowed(self, user, req):
        ok, note = self.inner.allowed(user, req)
        if not ok:
            return False, note
        tool = req.get("tool")
        spec = req.get("spec")
        if spec is None:
            spec = self.specs.get(tool)
        need = required_privilege(req)
        if need in declared_privileges(spec):
            return True, None
        return False, ("the tool %s does not declare the %s capability"
                       % (tool, need))

    def visible(self, user, tool, records):
        return self.inner.visible(user, tool, records)


def answer_contract(spec):
    """The question shapes one tool's declarations let it answer.

    The engine totals the first declared money field, sorts by a declared date
    and breaks down by a declared field. Those are the rules read here, so a
    manifest cannot offer a shape the tool will then refuse, and a shape that
    needs a field the tool does not declare is absent rather than promised.

    Absent is the honest answer for another reason: while a controller had to
    discover shapes by trying them, every tool needed an adapter of its own on
    the other side. A shape that is simply not in this list needs no adapter,
    because there is nothing to guess about it.
    """
    fields = dict(spec.get("fields") or {})
    kinds = {}
    for name, ty in fields.items():
        kinds.setdefault(str(ty), []).append(name)
    money = kinds.get("money") or []
    dates = kinds.get("date") or []
    actions = [str(a) for a in (spec.get("actions") or [])]
    declared = list(declared_privileges(spec))
    return {"lookup": True,
            "count": True,
            "sum": money[0] if money else None,
            "extreme": money[0] if money else None,
            "breakdown": sorted(fields),
            "when": dates[0] if dates else None,
            "write": ("local_write" in declared) or ("create" in actions),
            "forget": "destructive" in declared}


def manifest(specs):
    """Every tool's declared capabilities, in a shape a person can read.

    'declared' tells an entry apart from one that only inherited the
    built-in default, which is the difference between a promise the tool
    author made and one this module assumed.

    Version, description, keywords and the field contract travel with the
    privileges so a controller can validate, advertise and generate from one
    answer instead of keeping a hand-written adapter per tool. A spec that
    omits version or description reports an empty string: a visible gap is
    worth more than a plausible invention.
    """
    out = []
    for name in sorted(specs or {}):
        spec = specs[name]
        cap = spec.get("capability") or {}
        out.append({"tool": name,
                    "version": spec.get("version") or "",
                    "description": spec.get("description") or "",
                    "keywords": list(spec.get("keywords") or []),
                    "fields": dict(spec.get("fields") or {}),
                    "answers": answer_contract(spec),
                    "privileges": list(declared_privileges(spec)),
                    "declared": isinstance(cap.get("privileges"), list),
                    "actions": list(spec.get("actions") or []),
                    "level": cap.get("level"),
                    "locked": bool(spec.get("locked"))})
    return out


def capability_policy():
    """Factory for REBAR_POLICY=rebartools.rebar_access:capability_policy."""
    return CapabilityPolicy()


class SafePolicy(AccessPolicy):
    """Fail-closed wrapper around whatever the harness plugs in. Any
    exception, None, or malformed return value denies; every denial is
    logged to stderr so a misbehaving policy is loud, never silent."""

    def __init__(self, inner=None):
        self.inner = inner if inner is not None else OpenPolicy()

    def allowed(self, user, req):
        try:
            out = self.inner.allowed(user, req)
            if isinstance(out, tuple) and len(out) == 2 and \
                    out[0] is True:
                return True, (out[1] if isinstance(out[1], str) else None)
            if isinstance(out, tuple) and len(out) == 2 and \
                    out[0] is False:
                return False, (out[1] if isinstance(out[1], str)
                              else "denied by the access policy")
            if out is True:
                return True, None
            sys.stderr.write("rebar-access: malformed policy result for "
                             "%s:%s - denying\n"
                             % (user, req.get("tool")))
            return False, "the access policy denied this"
        except Exception as e:
            sys.stderr.write("rebar-access: policy raised %r for %s:%s -"
                             " denying\n" % (e, user, req.get("tool")))
            return False, "the access policy denied this"

    def visible(self, user, tool, records):
        try:
            out = self.inner.visible(user, tool, records)
            if isinstance(out, list):
                return out
        except Exception as e:
            sys.stderr.write("rebar-access: visible() raised %r for %s:%s"
                             " - hiding everything\n"
                             % (e, user, tool))
        # a broken read filter fails closed: the user sees nothing from
        # this tool rather than something they should not
        return []


def load_policy(env=None):
    """REBAR_POLICY='module:factory' -> import module, call factory().
    Returns None when the env is unset (default open). A factory that
    raises propagates - a configured policy that cannot load must not
    silently downgrade to open."""
    env = env if env is not None else os.environ.get("REBAR_POLICY")
    if not env:
        return None
    mod, _, attr = env.rpartition(":")
    if not mod or not attr:
        raise ValueError("REBAR_POLICY must be 'module:factory', got %r"
                         % env)
    import importlib
    m = importlib.import_module(mod)
    f = getattr(m, attr)
    p = f()
    if not hasattr(p, "allowed") or not hasattr(p, "visible"):
        raise ValueError("policy factory %s produced an object without "
                         "allowed()/visible()" % env)
    return p
