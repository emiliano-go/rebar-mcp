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
