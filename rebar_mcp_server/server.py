"""The REBAR tools as an MCP server: the engine and the record tools over stdio.

The tool implementations, their registry and the archives they seed now live
in this repository (rebar-mcp). The model-facing turn engine is composed here
too, because a tool call is a turn: `rebar_handle` is one full turn
(`ToolCtl.handle`), and `rebar_engine_call` reaches the rest of the engine's
surface for clients that used to hold it in-process.

The rules layer (`core_py`) stays in the rebar repository and is imported as
a dependency, so this process needs rebar on PYTHONPATH (the rebar MCP client
sets that automatically; standalone use reads REBAR_HOME).

Wire: JSON-RPC 2.0 over newline-delimited JSON, MCP's stdio transport.

    python -m rebar_mcp_server.server            # MCP over stdio
    python -m rebar_mcp_server.server --list     # the tool list, for inspection
    python -m rebar_mcp_server.server --selftest # one record round trip
"""
import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
import threading
import uuid

from . import paths as _paths
from .orgs import org_of_workspace
from tools import chart_tool

# The server owns the shipped contract: point the rules layer at its registry
# and archives before anything imports core_py.shared (which reads them once).
os.environ.setdefault("REBAR_REGISTRY_FILE", _paths.registry_path())
os.environ.setdefault("REBAR_TOOL_DATA", _paths.data_root())

PROTOCOL = "2025-06-18"
SERVER_NAME = "rebar-tools"
SERVER_VERSION = "3.0.0"

_SESSIONS = {}
_ORDER = []
_MAX_SESSIONS = 256
# The table is shared by every request thread: a concurrent open/close must
# not leave _ORDER and _SESSIONS disagreeing, and a session must not be read
# half-registered.
_SESSIONS_LOCK = threading.RLock()

# One request line is read into memory before it is parsed, so a client that
# sends an unbounded line must not be able to take the process's RSS with it.
# Far above a real tool call (a document upload is the largest thing a client
# sends), and overridable for a deployment that ships bigger payloads.
MAX_LINE = int(os.environ.get("REBAR_MCP_MAX_LINE", str(16 * 1024 * 1024)))
# JSON depth a request may use. The engine's payloads are shallow (a call is
# an object of scalars and a few lists); this only exists so a hostile body
# cannot overflow the recursive walk and the serialiser that echo it.
MAX_DEPTH = 64
_SURROGATE_RE = re.compile("[\ud800-\udfff]")
# Inbound files are copied before the engine sees them: the copy is what the
# turn reads, so the path cannot be swapped between validation and use, and
# the bytes kept are exactly the bytes hashed. The cap bounds one turn's
# intake the way the HTTP upload path's REBAR_MAX_UPLOAD does.
FILES_MAX_BYTES = int(os.environ.get("REBAR_MAX_UPLOAD",
                                    str(64 * 1024 * 1024)))
FILES_MAX_COUNT = 20


def _flag(name):
    return os.environ.get(name, "").strip().lower() not in ("", "0", "false", "no")


# Strict mode is what the rebar engine's own MCP client turns on: a session is
# then a capability (unguessable id + token), opened by the process that holds
# the caller token, in a workspace this server was configured to serve. The
# defaults stay permissive for a lone local caller that spawned the server
# itself (tests, `--selftest`, a single-user tool run).
STRICT = _flag("REBAR_MCP_STRICT")
CALLER_TOKEN = os.environ.get("REBAR_MCP_CALLER_TOKEN", "")
_USER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._@-]{0,63}$")


def _allowed_roots():
    """Data roots a strict session may open, from the process's own config."""
    roots = []
    for name in ("REBAR_DATA_ROOT", "REBAR_TOOL_DATA"):
        value = os.environ.get(name)
        if value:
            roots.append(value)
    roots.append(_paths.data_root())
    # Scratch workspaces (a test, a bench) are normal local use; the layout
    # check below still keeps one user out of another's users/<name> tree.
    roots.append(tempfile.gettempdir())
    extra = os.environ.get("REBAR_MCP_ALLOWED_ROOTS", "")
    roots.extend(part for part in extra.split(os.pathsep) if part)
    out = []
    for root in roots:
        real = os.path.realpath(os.path.abspath(root))
        if real not in out:
            out.append(real)
    return out


def _users_roots():
    """The ``users/`` trees a data root may hold, for the layout check.

    Only the roots the process was configured with count. The scratch
    directory is deliberately left out: it is served so a test can open a
    throwaway workspace, not because everything under it is one deployment.
    """
    roots = [_paths.data_root()]
    for name in ("REBAR_DATA_ROOT", "REBAR_TOOL_DATA"):
        value = os.environ.get(name)
        if value:
            roots.append(value)
    roots.extend(part for part in
                 os.environ.get("REBAR_MCP_ALLOWED_ROOTS", "").split(os.pathsep)
                 if part)
    out = []
    for root in roots:
        real = os.path.realpath(os.path.join(os.path.abspath(root), "users"))
        if real not in out:
            out.append(real)
    return out


def _inside(path, roots):
    real = os.path.realpath(os.path.abspath(path))
    for root in roots:
        try:
            if os.path.commonpath([real, root]) == root:
                return real
        except ValueError:
            continue
    return None


def _check_caller(caller_token):
    """Whether the caller proved it is the process this server was started by."""
    if not CALLER_TOKEN:
        return True
    given = caller_token if isinstance(caller_token, str) else ""
    try:
        return hmac.compare_digest(given, CALLER_TOKEN)
    except TypeError:
        return False


def _check_open(cfg):
    """Validate one session's workspace before a controller is built for it."""
    user = cfg.get("user") or "default"
    if not isinstance(user, str) or not _USER_NAME.match(user) or user in (".", ".."):
        raise ValueError("user must be a plain workspace name")
    allowed_users = {part for part in os.environ.get(
        "REBAR_MCP_ALLOWED_USERS", "").split(",") if part}
    if allowed_users and user not in allowed_users:
        raise ValueError("user %r is not served by this process" % user)
    org = cfg.get("org")
    if org is not None:
        if not isinstance(org, str) or not org:
            raise ValueError("org must be an organisation id")
        shared = org_of_workspace(user)
        if shared is not None and shared != org:
            raise ValueError(
                "an organisation workspace may only name its own organisation")
    data = cfg.get("data")
    if data is not None:
        if not isinstance(data, str) or not data:
            raise ValueError("data must be a directory path")
        roots = _allowed_roots()
        real = _inside(data, roots)
        if real is None:
            raise ValueError(
                "data root is outside the roots this process serves")
        # The multi-user layout is <root>/users/<name>/: `data` is the root
        # that HOLDS users/, never a workspace inside it. Anything under a
        # users/ tree would make the session create its workspace (and read
        # the archives beside it) inside somebody else's directory; the old
        # check only caught the exact <root>/users/<other> shape, so
        # <root>/users/<other>/nested passed.
        inside_users = None
        for users_root in _users_roots():
            try:
                if os.path.commonpath([real, users_root]) == users_root:
                    inside_users = users_root
            except ValueError:
                continue
            if inside_users is not None:
                break
        if inside_users is not None:
            first = os.path.relpath(real, inside_users).split(os.sep)[0]
            if first != user:
                raise ValueError(
                    "data root belongs to another user than the session names")
            raise ValueError(
                "data root must be the root that holds users/, not a "
                "workspace inside it")
    if (org_of_workspace(user) is not None
            and cfg.get("settings_root") is None):
        raise ValueError(
            "an organisation workspace needs settings_root (orgs/<id>)")
    settings_root = cfg.get("settings_root")
    if settings_root is not None:
        # Only an organisation's shared workspace may point settings at a
        # directory outside itself, and only at its own orgs/<id>: the
        # session must not be able to read or write another organisation's
        # caps file.
        org = org_of_workspace(user)
        if org is None:
            raise ValueError(
                "settings_root is only for an organisation workspace")
        if not isinstance(settings_root, str) or not settings_root:
            raise ValueError("settings_root must be a directory path")
        target = _inside(settings_root, _allowed_roots())
        if target is None:
            raise ValueError(
                "settings_root is outside the roots this process serves")
        base = os.path.realpath(os.path.abspath(
            data or _paths.data_root()))
        # `data` is the workspace root (the directory holding users/ and
        # orgs/), though a caller may also name one workspace directly.
        root = (os.path.dirname(os.path.dirname(base))
                if os.path.basename(os.path.dirname(base)) == "users"
                else base)
        expected = os.path.join(root, "orgs", org)
        if target != os.path.realpath(expected):
            raise ValueError(
                "settings_root must be the organisation's own directory")
    reg_file = cfg.get("registry_file")
    if reg_file:
        if not isinstance(reg_file, str):
            raise ValueError("registry_file must be a path")
        allowed = (os.environ.get("REBAR_MCP_ALLOWED_REGISTRY", "")
                   .split(os.pathsep))
        startup = _STARTUP_REGISTRY or os.path.realpath(os.path.abspath(
            os.environ.get("REBAR_REGISTRY_FILE") or _paths.registry_path()))
        target = os.path.realpath(os.path.abspath(reg_file))
        if target != os.path.realpath(startup) and target not in {
                os.path.realpath(p) for p in allowed if p}:
            raise ValueError(
                "registry_file is not this process's registry")
    policy = cfg.get("policy")
    if isinstance(policy, dict):
        # A policy is code or a file the server then trusts. A session may
        # describe rules as data, but it may not make the server import a
        # module or read a policy file from outside its own workspace.
        if policy.get("module") is not None or policy.get("factory") is not None:
            raise ValueError(
                "a session may not load a policy module; set REBAR_POLICY "
                "in the deployment environment instead")
        if policy.get("file") is not None:
            target = os.path.realpath(os.path.abspath(str(policy["file"])))
            from . import tenant as _tenant
            root = real if data is not None else os.path.realpath(
                _paths.data_root())
            workspace = _tenant.current_workspace_dir(root, user)
            if _inside(target, [workspace]) is None:
                raise ValueError(
                    "policy file is outside this session's workspace")


def _stage_files(files, ctl=None):
    """Copy inbound (name, path) uploads into one private read-only directory.

    The MCP `files` argument names host paths directly, unlike the HTTP path
    whose handle text carries a sha256 capability. Copying while hashing makes
    the turn read exactly the bytes that were validated (no swap between check
    and use), bounds the turn by {@link FILES_MAX_BYTES}, and leaves the
    original path out of the engine's inbox. In strict mode every path must
    also be inside a root this process serves, which is the containment the
    HTTP path gets from its digest.
    @param files - validated [name, path] pairs.
    @param ctl - the session controller the turn belongs to. In strict mode
        an inbound path must be inside that session's own workspace: every
        served root includes the whole multi-user data root, so accepting any
        of them let one member stage another's file.
    @returns ([(name, staged_path)], directory) - the caller removes the
        directory after the turn.
    @throws ValueError when a path is outside the served roots, is not a
        regular file, or the turn exceeds the byte or count cap.
    """
    if not files:
        return [], None
    if len(files) > FILES_MAX_COUNT:
        raise ValueError("at most %d files are accepted per turn"
                         % FILES_MAX_COUNT)
    roots = _allowed_roots() if STRICT else None
    workspace = (os.path.realpath(os.path.abspath(ctl.data))
                 if ctl is not None else None)
    directory = tempfile.mkdtemp(prefix="rebar-mcp-files-")
    staged = []
    total = 0
    try:
        for index, (name, path) in enumerate(files):
            if (not isinstance(name, str) or not name
                    or name in (".", "..") or "\x00" in name
                    or "/" in name or "\\" in name):
                raise ValueError(
                    "file name %r must be one plain name" % (name,))
            if not isinstance(path, str) or not path or "\x00" in path:
                raise ValueError("file %r has no readable path" % (name,))
            if roots is not None:
                real = _inside(path, roots)
                if real is None:
                    raise ValueError(
                        "file %r is outside the roots this process serves"
                        % (name,))
                if workspace is not None:
                    # A served root is not a licence to read a colleague's
                    # workspace: the multi-user data root is one of them.
                    for users_root in _users_roots():
                        try:
                            shared = (os.path.commonpath([real, users_root])
                                      == users_root)
                        except ValueError:
                            shared = False
                        if shared and os.path.commonpath(
                                [real, workspace]) != workspace:
                            raise ValueError(
                                "file %r is in another user's workspace"
                                % (name,))
            else:
                real = os.path.realpath(path)
            if not os.path.exists(real):
                # Keep the missing path for the engine's honest abstain;
                # there are no bytes to stage or validate.
                staged.append((name, real))
                continue
            if not os.path.isfile(real):
                raise ValueError("file %r is not a regular file" % (name,))
            size = os.path.getsize(real)
            if size > FILES_MAX_BYTES or total + size > FILES_MAX_BYTES:
                raise ValueError(
                    "files exceed the %d byte cap for one turn"
                    % FILES_MAX_BYTES)
            dest = os.path.join(directory, "%02d-%s" % (index, name))
            digest = hashlib.sha256()
            copied = 0
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out, open(real, "rb") as src:
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    copied += len(chunk)
                    if copied > FILES_MAX_BYTES:
                        raise ValueError(
                            "files exceed the %d byte cap for one turn"
                            % FILES_MAX_BYTES)
                    digest.update(chunk)
                    out.write(chunk)
            if copied != size:
                raise ValueError(
                    "file %r changed while it was being read" % (name,))
            os.chmod(dest, 0o400)
            total += copied
            staged.append((name, dest))
        return staged, directory
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
# The registry this process started with. A session may name another file for
# its own engine, but must not redirect the registry every other session reads.
_STARTUP_REGISTRY = None


def _registry():
    with open(_paths.registry_path(), encoding="utf-8") as fh:
        return json.load(fh)


class _RegistryView:
    """What records.mcp_tools needs: the tools declared by a registry."""

    def __init__(self, registry):
        self.tools = {t["name"]: t for t in registry["tools"]}


def _controller(cfg):
    from . import engine
    from core_py import shared as _shared
    global _STARTUP_REGISTRY
    if _STARTUP_REGISTRY is None:
        _STARTUP_REGISTRY = os.path.abspath(_shared.REG)
    reg_file = cfg.get("registry_file")
    if reg_file and os.path.abspath(reg_file) != _STARTUP_REGISTRY:
        # The caller named a registry other than this process's own (tests,
        # benches). Load it as this session's document instead of assigning
        # the shared path: the assignment used to redirect every session in
        # the process, so one caller's registry answered another's tools/list.
        # An injected registry is read-only for runtime registration, which is
        # the contract such a registry already had.
        with open(reg_file, encoding="utf-8") as fh:
            cfg = {**cfg, "registry": json.load(fh), "registry_file": None}
    policy = cfg.get("policy")
    from core_py import rebar_access
    if os.environ.get("REBAR_POLICY") or os.environ.get("REBAR_POLICY_FILE"):
        # The deployment's policy is the floor. A session argument must not be
        # able to replace it with a looser one, so it is loaded from the
        # environment whenever that is configured - the caller's spec is only
        # used when the deployment has no policy of its own.
        policy = rebar_access.load_policy()
    elif cfg.get("policy_env"):
        # A policy object cannot cross the MCP wire; the server child inherits
        # the same REBAR_POLICY/REBAR_POLICY_FILE environment, so load it here
        # instead of letting SafePolicy fail closed on a repr string.
        policy = rebar_access.load_policy()
    elif policy is not None:
        # the client sent the policy's own JSON spec (AccessPolicy.to_spec)
        from core_py import rebar_access
        policy = rebar_access.policy_from_spec(policy)
    # turn hooks are callables too; REBAR_HOOKS is the one form both
    # processes can read, so the server loads its own copy from it
    from core_py.hooks import load_hooks
    return engine.ToolCtl(
        user=cfg.get("user") or "default",
        data=cfg.get("data"),
        registry=cfg.get("registry"),
        policy=policy,
        hooks=load_hooks(),
        hooks_raise=bool(cfg.get("hooks_raise", True)),
        # One strict session is one workspace; organisation-wide reads and
        # promotions need an explicit deployment switch (see _CROSS_USER_METHODS).
        cross_user_allowed=(not STRICT
                            or _flag("REBAR_MCP_ALLOW_CROSS_USER")
                            or org_of_workspace(cfg.get("user") or "") is not None),
        settings_root=cfg.get("settings_root"),
        # Per-turn organisation, resolved from this session's own config and
        # re-checked against membership on every read. Absent means the
        # workspace principal (or the legacy env binding) decides.
        org=cfg.get("org"),
        actor=cfg.get("actor"),
    )


def _open(cfg):
    if STRICT:
        _check_open(cfg)
    ctl = _controller(cfg or {})
    victims = []
    with _SESSIONS_LOCK:
        sid = uuid.uuid4().hex
        _SESSIONS[sid] = {"ctl": ctl, "token": secrets.token_urlsafe(32)}
        _ORDER.append(sid)
        while len(_ORDER) > _MAX_SESSIONS:
            old = _ORDER.pop(0)
            record = _SESSIONS.pop(old, None)
            if record is not None:
                victims.append(record.get("ctl"))
        reply = {"session": sid, "session_token": _SESSIONS[sid]["token"]}
    # A session may hold a loaded document archive and its Rust organ child.
    # Dropping the dict entry alone leaves that process running; close it
    # outside the lock so the next session is not made to wait for it.
    for gone in victims:
        if gone is not None:
            try:
                gone.close()
            except Exception:
                pass
    return reply


_DEFAULT = {}


def _workspace_root(ctl):
    """The data root a session's controller works in."""
    return os.path.dirname(os.path.dirname(os.path.abspath(ctl.data)))


def _default_is_ambiguous():
    """Whether a sessionless call could reach a workspace it does not name.

    _DEFAULT is the process's own default workspace. Once a session exists
    for another user or another data root, "no session" no longer means what
    the caller was just talking to, and guessing is the one answer that can
    cross a workspace boundary. In a single-workspace process every session
    agrees with the default and the fallback stays exactly as it was.
    """
    default_root = os.path.abspath(_paths.data_root())
    with _SESSIONS_LOCK:
        records = list(_SESSIONS.values())
    for record in records:
        ctl = record["ctl"]
        if (getattr(ctl, "user", "default") != "default"
                or _workspace_root(ctl) != default_root):
            return True
    return False


def _session(sid, token=None):
    if sid is None:
        if STRICT:
            raise KeyError("a session is required")
        if _default_is_ambiguous():
            raise KeyError(
                "no session given: this server holds sessions for other "
                "workspaces, so pass the session you mean")
        with _SESSIONS_LOCK:
            if "ctl" not in _DEFAULT:
                _DEFAULT["ctl"] = _controller({})
            return _DEFAULT["ctl"]
    with _SESSIONS_LOCK:
        record = _SESSIONS.get(sid) if isinstance(sid, str) else None
    if record is None:
        raise KeyError("unknown session %r (it was closed or evicted)" % sid)
    expected = record.get("token")
    given = token if isinstance(token, str) else ""
    if expected and STRICT:
        try:
            ok = hmac.compare_digest(given, expected)
        except TypeError:
            ok = False
        if not ok:
            raise KeyError("unknown session %r (it was closed or evicted)" % sid)
    return record["ctl"]


def _session_arg(args):
    """The controller a tool call names, with its capability token."""
    return _session(args.get("session"), args.get("session_token"))


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (set, frozenset)):
        # order is not part of a set's meaning; a stable list is what crosses
        return sorted((_jsonable(v) for v in value), key=repr)
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def _result(value):
    # the wire's own json.dumps(default=str) normalises on the way out; doing
    # it here too was a second encode+decode of every answer
    return value


# --- the engine surface -----------------------------------------------------

def tool_handle(args):
    ctl = _session_arg(args)
    kw = {k: v for k, v in args.items()
          if k not in ("text", "session", "session_token")}
    files = kw.get("files")
    if files is not None:
        if not isinstance(files, list):
            raise ValueError("files must be a list of [name, path] pairs")
        clean = []
        for f in files:
            if (not isinstance(f, (list, tuple)) or len(f) != 2
                    or not all(isinstance(x, str) and x for x in f)):
                raise ValueError("files entries must be [name, path] strings")
            clean.append((f[0], f[1]))
        staged, directory = _stage_files(clean, ctl)
        kw["files"] = staged
    else:
        directory = None
    try:
        return _result(ctl.handle(args.get("text") or "", **kw))
    finally:
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=True)


def tool_workflow(args):
    """One turn through the workflow layer (clarification, compounds, joins).

    Opt-in beside `rebar_handle`: the layer holds per-session state (a
    half-said create, clauses queued behind a confirmation), so the engine
    object it wraps is kept on the controller for the life of the session.
    Which mechanisms are active is a deployment flag (REBAR_WORKFLOW and
    REBAR_WORKFLOW_<MECHANISM>); with none set this is exactly rebar_handle.
    """
    ctl = _session_arg(args)
    wf = getattr(ctl, "_workflow_engine", None)
    if wf is None:
        from .workflow import WorkflowEngine
        wf = WorkflowEngine(ctl)
        ctl._workflow_engine = wf
    text = args.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("rebar_workflow needs non-empty text")
    return _result(wf.turn(text))


def tool_open(args):
    if not _check_caller(args.get("caller_token")):
        raise ValueError("this server was not started by the caller")
    return _open(args)


def tool_close(args):
    sid = args.get("session")
    _session(sid, args.get("session_token"))
    with _SESSIONS_LOCK:
        record = _SESSIONS.pop(sid, None)
        if sid in _ORDER:
            _ORDER.remove(sid)
    gone = (record or {}).get("ctl")
    if gone is not None:
        try:
            gone.close()
        except Exception:
            pass
    return {"closed": sid}


# In strict mode the generic engine surface is an allowlist, not "anything
# getattr finds": a shared caller must not be able to reach process-global
# state or another workspace through a method name. The lists are the names
# the rebar engine actually uses; a deployment extends them with the env
# variables instead of opening the whole class.
_METHOD_ALLOW = frozenset({
    "handle", "route", "do_create", "do_edit", "do_delete", "record_turn",
    "forget_learning", "reconcile_goal", "run_due_jobs", "ensure_record_hook",
    "capabilities", "pending", "get", "stats", "recent_rows", "feed",
    "last_route_info", "get_session_context", "register_tool",
    "unregister_tool",
    "resolve_referent", "subject_from_result", "compact_preamble",
    "merge_turns", "ex_date", "ex_time", "_load", "_save", "_read",
    # Organisation-wide reads/writes: reachable only when the deployment is an
    # org server (REBAR_MCP_ALLOW_CROSS_USER), checked before this allowlist.
    "consolidate", "consolidate_routines", "metrics", "promote_word",
    "revoke_word",
    "_mark_write", "_settings_load", "_settings_save", "_settings_path", "_learn_get",
    "_turn_scope", "_auto_web", "_mcp_host", "_mcp_host_delta", "_mcp_plan",
    "_authorize", "_host_execute", "_result_text",
    "_label_settle", "_label_verdict", "_kind_verdict",
    "_docs_ingest", "_docs_data_files", "_docs_excluded", "_docs_forget",
    "_docs_manifest_path", "_docs_modules", "_docs_code_example",
    "_database_command", "_slot_fill",
    # Account and organisation surface. Each of these checks membership itself
    # (rebar_mcp_server.orgs), so being reachable is not being authorised.
    "profile", "profile_set", "onboarding", "onboarding_step",
    "org_create", "org_list", "org_get", "org_update", "org_delete",
    "org_members", "org_member_add", "org_member_set_role",
    "org_member_remove", "org_leave",
    "org_invite_create", "org_invites", "org_invite_revoke",
    "org_invite_accept", "org_join",
    "org_settings", "org_settings_set",
    "org_spaces", "org_space_set", "org_tenant", "org_tenant_rollback",
    "org_secrets", "org_secret_set", "org_secret_delete",
    "org_audit", "org_audit_verify", "org_audit_prune",
    "org_activity", "org_quota", "org_consume_turn",
    "org_note_turn",
    "org_scope", "org_report", "set_org", "user_directory",
    "org_learning", "org_learning_migrate",
    "org_budget", "org_budget_member", "org_budget_set",
    "org_budget_reserve", "org_budget_commit", "org_budget_release",
    "org_sync", "org_sync_outbox", "org_sync_ack", "org_sync_merge",
    "org_sync_conflicts", "org_sync_resolve", "org_sync_configure",
    "org_sync_reconcile",
    # Spaces and record ACLs (Phase 2 of the org plane). Each method checks
    # the caller's own access; being reachable is not being authorised.
    "space_create", "space_list", "space_get", "space_member_add",
    "space_member_remove", "space_delete", "set_space", "active_space",
    "relation_add", "relation_remove", "relation_list", "access_check",
    "record_acl", "share_record", "unshare_record", "acl_report",
    "acl_migrate",
})
_ATTR_ALLOW = frozenset({
    "tools", "user", "data", "docs", "plan", "registry",
    "actor",
    "last_route_info", "learned_repairs", "REPAIR_LIMIT", "JOIN_STOP",
    "DOCS_MAX_FILES", "JOBS_MAX_PER_USER",
}) | _METHOD_ALLOW
_CLASS_ALLOW = frozenset({"decision_key"})

#: Names that reach process-wide state or every workspace. They stay off the
#: default strict surface: a deployment that needs one opts in by name
#: (REBAR_MCP_METHOD_ALLOW / REBAR_MCP_ATTR_ALLOW) or as a class
#: (REBAR_MCP_ALLOW_BROAD=1).
_BROAD_METHOD_ALLOW = frozenset({"register_tool", "unregister_tool"})
_BROAD_ATTR_ALLOW = frozenset({"REG"})

#: Methods that read every workspace under the data root. One session is one
#: workspace, so these are refused unless the deployment says it is an
#: organisation server (REBAR_MCP_ALLOW_CROSS_USER=1) and allowlists the name.
_CROSS_USER_METHODS = frozenset({
    "consolidate", "consolidate_routines", "metrics", "_all_value_words",
    "promote_word", "revoke_word",
})

#: Methods that write without passing a turn's confirmation gate. A model
#: holding a session token could otherwise delete a record the owner was still
#: being asked about. They stay reachable for the background proxy (jobs,
#: proactive pipelines) only when the deployment opts in explicitly.
_RAW_WRITE_METHODS = frozenset({
    "do_create", "do_edit", "do_delete", "_settings_save", "_mark_write",
    "_save",
})


def _allowed(name, builtin, env_name, broad=frozenset()):
    if not STRICT:
        return True
    extra = {part.strip() for part in os.environ.get(env_name, "").split(",")
             if part.strip()}
    if name in extra:
        return True
    if name in broad:
        return _flag("REBAR_MCP_ALLOW_BROAD")
    return name in builtin


def tool_call(args):
    ctl = _session_arg(args)
    method = args.get("method")
    if not isinstance(method, str) or not method or method.startswith("__"):
        raise ValueError("method must be a plain name")
    if (STRICT and method in _CROSS_USER_METHODS
            and not _flag("REBAR_MCP_ALLOW_CROSS_USER")):
        raise ValueError(
            "method %r aggregates every workspace and is not available to "
            "one session" % method)
    if (STRICT and method in _RAW_WRITE_METHODS
            and not _flag("REBAR_MCP_ALLOW_RAW_WRITES")):
        raise ValueError(
            "method %r writes without a confirmation turn; use rebar_handle "
            "so the owner is asked, or set REBAR_MCP_ALLOW_RAW_WRITES=1 for "
            "the background proxy" % method)
    if not _allowed(method, _METHOD_ALLOW, "REBAR_MCP_METHOD_ALLOW",
                    _BROAD_METHOD_ALLOW):
        raise ValueError("method %r is not on this server's allowlist" % method)
    fn = getattr(ctl, method)
    out = fn(*_args(args.get("args")), **_kwargs(args.get("kwargs")))
    return _result(out)


def tool_attr(args):
    ctl = _session_arg(args)
    name = args.get("name")
    if not isinstance(name, str) or not name or name.startswith("__"):
        raise ValueError("name must be a plain attribute")
    if not _allowed(name, _ATTR_ALLOW, "REBAR_MCP_ATTR_ALLOW",
                    _BROAD_ATTR_ALLOW):
        raise ValueError("attribute %r is not on this server's allowlist" % name)
    value = getattr(ctl, name)
    if callable(value):
        return {"kind": "method"}
    return {"kind": "value", "value": _jsonable(value)}


def tool_class(args):
    ctl = _session_arg(args)
    name = args.get("name")
    if not isinstance(name, str) or not name or name.startswith("__"):
        raise ValueError("name must be a plain class attribute")
    if not _allowed(name, _CLASS_ALLOW, "REBAR_MCP_CLASS_ALLOW"):
        raise ValueError("class attribute %r is not on this server's allowlist" % name)
    value = getattr(type(ctl), name)
    if callable(value):
        value = value(*_args(args.get("args")), **_kwargs(args.get("kwargs")))
    return _jsonable(value)


def tool_list_tools(args):
    ctl = _session_arg(args)
    return {"tools": _result(getattr(ctl, "tools", {}))}


def tool_chart(args):
    """Aggregate structured data and render a validated Mermaid chart."""
    ctl = _session_arg(args)
    return _result(chart_tool.chart_for(ctl, args))


def tool_acl(args):
    """One space/ACL action on the session's controller.

    The controller owns every permission check (core_py.space_acl); this
    handler only maps the tool's flat fields onto the method that implements
    the action, so the MCP tool, the HTTP org route and ModelAPI share one
    behaviour.
    """
    ctl = _session_arg(args)
    action = str(args.get("action") or "")
    if action == "spaces":
        return _result(ctl.space_list(org=args.get("org")))
    if action == "get":
        return _result(ctl.space_get(args.get("space")))
    if action == "create":
        return _result(ctl.space_create(args.get("kind"), args.get("name"),
                                        parent=args.get("parent"),
                                        org=args.get("org")))
    if action == "member_add":
        return _result(ctl.space_member_add(args.get("space"),
                                            args.get("user"),
                                            role=args.get("role") or "reader"))
    if action == "member_remove":
        return _result(ctl.space_member_remove(args.get("space"),
                                               args.get("user")))
    if action == "delete":
        return _result(ctl.space_delete(args.get("space")))
    if action == "set_space":
        return _result(ctl.set_space(args.get("space")))
    if action == "relations":
        return _result(ctl.relation_list(args.get("object")
                                         or args.get("space")))
    if action == "relation_add":
        return _result(ctl.relation_add(args.get("object"),
                                        args.get("relation"),
                                        args.get("subject")))
    if action == "relation_remove":
        return _result(ctl.relation_remove(args.get("object"),
                                           args.get("relation"),
                                           args.get("subject")))
    if action == "check":
        return _result(ctl.access_check(args.get("principal"),
                                        args.get("object"),
                                        args.get("relation")))
    if action == "record":
        return _result(ctl.record_acl(args.get("tool"), args.get("record")))
    if action == "share":
        return _result(ctl.share_record(args.get("tool"), args.get("record"),
                                        args.get("principal"),
                                        role=args.get("role") or "reader"))
    if action == "unshare":
        return _result(ctl.unshare_record(args.get("tool"),
                                          args.get("record"),
                                          args.get("principal")))
    if action == "report":
        return _result(ctl.acl_report())
    if action == "migrate":
        return _result(ctl.acl_migrate(write=bool(args.get("write"))))
    raise ValueError("unknown ACL action %r" % action)


def tool_code(args):
    """One code-fixing action over the session's repository root.

    The state (staged changes, approval tokens, applied changes) lives on the
    controller, so it follows the session and disappears when it closes. This
    handler owns the root check and the action table; the guarantees (atomic
    patches, exact rollback, parsed test output) live in code_session.
    """
    ctl = _session_arg(args)
    action = str(args.get("action") or "")
    from . import code_session as _code
    if action == "open":
        # The session's own workspace is the narrow default. The deployment
        # root is deliberately not used: it holds every user's workspace.
        workspace = os.path.abspath(ctl.data)
        root = args.get("root") or workspace
        if not isinstance(root, str) or not root:
            raise ValueError("root must be a directory path")
        if not os.path.isabs(root):
            root = os.path.join(workspace, root)
        allowed = _allowed_roots() + [workspace]
        real = _inside(root, allowed)
        if real is None:
            raise ValueError(
                "code root %r is outside the roots this process serves"
                % (root,))
        if not os.path.isdir(real):
            raise ValueError("code root %r is not a directory" % (root,))
        previous = getattr(ctl, "_code_session", None)
        if previous is not None:
            previous.close()
        session = _code.CodeSession(real,
                                    policy=args.get("policy") or "confirm")
        ctl._code_session = session
        return session.status()
    session = getattr(ctl, "_code_session", None)
    if session is None:
        raise ValueError(
            "no code session is open: call rebar_code with action=open first")
    if action == "status":
        return session.status()
    if action == "read":
        return session.read(args.get("path"), args.get("start"),
                            args.get("end"))
    if action == "search":
        return session.search(args.get("pattern"), args.get("glob"),
                              args.get("max_results") or 100)
    if action == "context":
        return session.context(args.get("path"), args.get("line"),
                               args.get("before", 3), args.get("after", 3))
    if action == "diff":
        return session.diff(args.get("change"))
    if action == "apply":
        return session.stage_patch(patch=args.get("patch"),
                                   edits=args.get("edits"))
    if action == "approve":
        return session.approve(args.get("change"))
    if action == "commit":
        return session.commit(args.get("change"),
                              args.get("approval_token"))
    if action == "rollback":
        return session.rollback(args.get("change"),
                                all_changes=bool(args.get("all")))
    if action == "test":
        return session.run_tests(args.get("runner") or "pytest",
                                 args.get("target") or "",
                                 args.get("args"),
                                 args.get("timeout") or 120)
    if action == "close":
        result = session.close(rollback=bool(args.get("rollback")))
        ctl._code_session = None
        return result
    raise ValueError("unknown code action %r" % action)


def _args(raw):
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("args must be a list")
    return tuple(raw)


def _kwargs(raw):
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("kwargs must be an object")
    return dict(raw)


_ENGINE_TOOLS = [
    {
        "name": "rebar_handle",
        "description": (
            "Send one conversational turn to the REBAR engine: small talk, "
            "record actions (meetings, expenses, shopping, contacts, facts, "
            "documents, databases...), fact teaching, queries, and honest "
            "abstentions. Destructive actions return pending_confirm - a "
            "second call with the bare text 'confirm' executes. Returns the "
            "engine response as JSON."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "the user's message"},
                "session": {"type": "string", "description": "an open session"},
                "session_token": {"type": "string",
                                  "description": "the capability returned when the session opened"},
                "files": {"type": "array", "items": {"type": "array",
                                                     "items": {"type": "string"}},
                           "description": "[[name, path], ...] uploaded files"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "rebar_open_session",
        "description": ("Open an engine session (user workspace, data root and "
                        "optional registry/policy). Sessions keep engine state "
                        "across calls; close one with rebar_close_session."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "user": {"type": "string"},
                "data": {"type": "string",
                         "description": "data root (defaults to tool_data/)"},
                "registry": {"type": "object",
                             "description": "an injected registry document"},
                "registry_file": {"type": "string",
                                  "description": "path to a registry file"},
                "policy": {"type": "object",
                           "description": ("a policy spec: RBAC rules, "
                                           "{rules}, {file} or "
                                           "{module, factory}")},
                "caller_token": {"type": "string",
                                 "description": "the token this server was started with"},
                "actor": {"type": "string",
                          "description": ("the person behind the workspace "
                                          "when it is an organisation's "
                                          "shared one")},
            },
        },
    },
    {
        "name": "rebar_close_session",
        "description": "Close an engine session opened with rebar_open_session.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "session_token": {"type": "string"}}, "required": ["session"]},
    },
    {
        "name": "rebar_engine_call",
        "description": ("Call one method on the engine (route, do_create, "
                        "do_query, ...). The method name and its JSON arguments "
                        "are given explicitly; the result is returned as JSON."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session": {"type": "string"},
                "session_token": {"type": "string"},
                "method": {"type": "string"},
                "args": {"type": "array"},
                "kwargs": {"type": "object"},
            },
            "required": ["method"],
        },
    },
    {
        "name": "rebar_engine_attr",
        "description": ("Read one engine attribute (tools, data, user, "
                        "registry...). Answers {kind: value, value} or "
                        "{kind: method} for a callable."),
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "session_token": {"type": "string"},
            "name": {"type": "string"}}, "required": ["name"]},
    },
    {
        "name": "rebar_engine_class",
        "description": "Read or call one class-level engine attribute.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "session_token": {"type": "string"},
            "name": {"type": "string"},
            "args": {"type": "array"},
            "kwargs": {"type": "object"}}, "required": ["name"]},
    },
    {
        "name": "rebar_list_tools",
        "description": "The registered record tools with keywords and nouns.",
        "inputSchema": {"type": "object", "properties": {
            "session": {"type": "string"},
            "session_token": {"type": "string"}}},
    },
    {
        "name": "rebar_chart",
        "description": (
            "Aggregate structured data and render a Mermaid chart with data "
            "labels. The source is inline CSV/TSV/JSON/XML, a row list, an "
            "owner-scoped file, or a read-only SQL query over a connected "
            "database. The aggregate picks a dimension or time bucket, a "
            "measure and a fold; the chart picks bar/line/pie/table, "
            "validates the Mermaid, and falls back to a labelled table when "
            "the requested chart cannot be drawn. Returns the Mermaid, the "
            "labels/series it was built from, a table, notes and timing."),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source": {
                    "type": "object",
                    "description": ("{kind: inline|rows|file|database, ...}. "
                                    "inline: data + format; rows: rows; "
                                    "file: path (inside the workspace) + "
                                    "format; database: name (a connected "
                                    "database) or path, plus sql or table "
                                    "and params"),
                    "properties": {
                        "kind": {"type": "string",
                                 "enum": ["inline", "rows", "file",
                                          "database"]},
                        "data": {"type": "string"},
                        "format": {"type": "string"},
                        "rows": {"type": "array", "items": {"type": "object"}},
                        "path": {"type": "string"},
                        "name": {"type": "string"},
                        "sql": {"type": "string"},
                        "table": {"type": "string"},
                        "params": {"type": "array"},
                    },
                },
                "aggregate": {
                    "type": "object",
                    "description": ("{group_by, time, bucket, series, "
                                    "value, agg, sort, limit}. agg is sum, "
                                    "count, mean, min, max or median; "
                                    "bucket is day, week, month, quarter or "
                                    "year; group_by is a column or list."),
                },
                "chart": {
                    "type": "object",
                    "description": ("{type: auto|bar|line|pie|table, title, "
                                    "unit, precision, data_labels, limit}."),
                },
                "session": {"type": "string"},
                "session_token": {"type": "string"},
            },
            "required": ["source"],
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
    {
        "name": "rebar_acl",
        "description": (
            "Spaces and record ACLs: list the spaces this principal can "
            "read, create a team/project space, add or remove members, "
            "share or unshare one record, inspect one record's ACL, check a "
            "relation, or report/migrate the ACL index. Every action checks "
            "the caller's own access; an organisation admin does not read "
            "content by being an admin."),
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "session": {"type": "string"},
                "session_token": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["spaces", "get", "create", "member_add",
                             "member_remove", "delete", "set_space",
                             "relations", "relation_add", "relation_remove",
                             "check", "record", "share", "unshare",
                             "report", "migrate"]},
                "space": {"type": "string"},
                "kind": {"type": "string", "enum": ["team", "project"]},
                "name": {"type": "string"},
                "parent": {"type": "string"},
                "org": {"type": "string"},
                "user": {"type": "string"},
                "role": {"type": "string"},
                "principal": {"type": "string"},
                "tool": {"type": "string"},
                "record": {"type": "string"},
                "object": {"type": "string"},
                "relation": {"type": "string"},
                "subject": {"type": "string"},
                "write": {"type": "boolean"},
            },
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": False, "openWorldHint": False},
    },
    {
        "name": "rebar_code",
        "description": (
            "Fix code in one repository root. open starts a session over "
            "root (default: this workspace) with policy auto, confirm or "
            "deny; read, search and context inspect files (context adds the "
            "enclosing function); apply stages a unified diff (patch) or "
            "exact old/new edits atomically and returns the diff; approve "
            "hands out the token commit requires (a harness can route "
            "approve to a person); test runs pytest or unittest and returns "
            "parsed failures with file:line; rollback restores the exact "
            "pre-image of one change or all of them; close ends the session. "
            "Nothing runs through a shell."),
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "session": {"type": "string"},
                "session_token": {"type": "string"},
                "action": {
                    "type": "string",
                    "enum": ["open", "status", "read", "search", "context",
                             "diff", "apply", "approve", "commit",
                             "rollback", "test", "close"]},
                "root": {"type": "string",
                         "description": "open: repository root (default: "
                                        "this session's data root)"},
                "policy": {"type": "string",
                           "enum": ["auto", "confirm", "deny"],
                           "description": "open: auto applies immediately, "
                                          "confirm needs approve+commit, "
                                          "deny is read-only"},
                "path": {"type": "string",
                         "description": "read/context: file under the root"},
                "start": {"type": "number"},
                "end": {"type": "number"},
                "line": {"type": "number",
                         "description": "context: the line to centre on"},
                "before": {"type": "number"},
                "after": {"type": "number"},
                "pattern": {"type": "string",
                            "description": "search: a regular expression"},
                "glob": {"type": "string"},
                "max_results": {"type": "number"},
                "patch": {"type": "string",
                          "description": "apply: a unified diff"},
                "edits": {"type": "array", "items": {"type": "object"},
                          "description": "apply: [{path, old, new}, ...]"},
                "change": {"type": "string",
                           "description": "a change id from apply"},
                "approval_token": {"type": "string",
                                   "description": "commit: the token approve returned"},
                "all": {"type": "boolean",
                        "description": "rollback: every applied change"},
                "runner": {"type": "string",
                           "enum": ["pytest", "unittest", "python"]},
                "target": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}},
                "timeout": {"type": "number"},
                "rollback": {"type": "boolean",
                             "description": "close: restore every applied change first"},
            },
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": True,
                        "idempotentHint": False, "openWorldHint": False},
    },
]

_ENGINE_DISPATCH = {
    "rebar_handle": tool_handle,
    "rebar_open_session": tool_open,
    "rebar_close_session": tool_close,
    "rebar_engine_call": tool_call,
    "rebar_engine_attr": tool_attr,
    "rebar_engine_class": tool_class,
    "rebar_list_tools": tool_list_tools,
    "rebar_chart": tool_chart,
    "rebar_acl": tool_acl,
    "rebar_code": tool_code,
}

# The workflow layer is opt-in as a tool as well as per mechanism: a
# deployment that enables none of it sees exactly the tool list it saw
# before, and rebar_handle keeps its behaviour either way.
_WORKFLOW_TOOL = {
    "name": "rebar_workflow",
    "description": (
        "One conversational turn through the workflow layer: it asks for a "
        "missing field instead of dropping an incomplete request, runs mixed "
        "compound turns clause by clause (a destructive clause waits for "
        "'confirm' while the rest is queued), joins across record tools "
        "('which contacts have meetings next week', 'everything about "
        "Acme'), compiles bulk requests ('mark all invoices due before "
        "December as paid'), keeps note payloads, remembers the last action, "
        "and refuses an external action ('book a flight') instead of "
        "misrouting it. Mechanisms are enabled by deployment flags; state "
        "persists per session. Returns the engine response as JSON."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "the user's message"},
            "session": {"type": "string", "description": "an open session"},
            "session_token": {"type": "string",
                              "description": "the capability returned when the session opened"},
        },
        "required": ["text"],
    },
}


def _workflow_enabled():
    # The default path imports nothing: the layer is only loaded when the
    # deployment actually set one of its flags.
    if not any(name == "REBAR_WORKFLOW" or name.startswith("REBAR_WORKFLOW_")
               for name in os.environ):
        return False
    from .workflow import WorkflowFlags
    return WorkflowFlags.from_env().any()


if _workflow_enabled():
    _ENGINE_TOOLS.append(_WORKFLOW_TOOL)
    _ENGINE_DISPATCH["rebar_workflow"] = tool_workflow


def mcp_tools(registry=None):
    reg = registry if registry is not None else _registry()
    return _ENGINE_TOOLS + _records().mcp_tools(_RegistryView(reg))


def _records():
    from . import records
    return records


# --- protocol ---------------------------------------------------------------

def _wire_safe(value):
    """A JSON value whose every string can be written to the UTF-8 wire.

    json.loads combines a valid surrogate pair but keeps an unpaired one as a
    lone surrogate (JSON syntax allows any \\uXXXX escape). Writing that back
    to stdout raised UnicodeEncodeError and ended the server, so one malformed
    request could kill every session. Replacing it with U+FFFD keeps the
    request answerable and the wire valid; the process surviving is the point.

    Iterative because the value it guards is attacker-shaped: a recursive
    rewrite would overflow on the same deep request it is meant to survive.
    """
    if isinstance(value, str):
        return _SURROGATE_RE.sub("\ufffd", value)
    if not isinstance(value, (dict, list, tuple)):
        return value
    root = [None]
    stack = [(value, root, 0)]
    while stack:
        item, parent, key = stack.pop()
        if isinstance(item, str):
            parent[key] = _SURROGATE_RE.sub("\ufffd", item)
        elif isinstance(item, dict):
            out = {}
            parent[key] = out
            for k, v in item.items():
                k2 = _SURROGATE_RE.sub("\ufffd", k) if isinstance(k, str) else k
                out[k2] = None
                stack.append((v, out, k2))
        elif isinstance(item, (list, tuple)):
            out = [None] * len(item)
            parent[key] = out
            for i, v in enumerate(item):
                stack.append((v, out, i))
        else:
            parent[key] = item
    return root[0]


def _reject_constant(name):
    """Refuse NaN/Infinity: Python's json accepts them, JSON-RPC does not."""
    raise ValueError("invalid JSON constant %s" % name)


def _too_deep(value, max_depth=MAX_DEPTH):
    """Whether this JSON value nests deeper than the protocol allows."""
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if depth > max_depth:
            return True
        if isinstance(item, dict):
            for k, v in item.items():
                stack.append((k, depth + 1))
                stack.append((v, depth + 1))
        elif isinstance(item, (list, tuple)):
            for v in item:
                stack.append((v, depth + 1))
    return False


def dispatch(req, default_registry=None):
    """One JSON-RPC request in, one response out (None for a notification)."""
    if not isinstance(req, dict):
        # JSON-RPC batches are arrays. MCP's 2025-06-18 revision has no
        # batching, and the old code indexed the array with .get and died.
        return {"jsonrpc": "2.0", "id": None,
                "error": {"code": -32600,
                          "message": "invalid request: expected a JSON object"}}
    # A lone surrogate cannot be encoded as UTF-8 anywhere downstream (the
    # engine's archives included), and a very deep value overflows the
    # serialiser that echoes it; both are normalised once, at the door.
    if _too_deep(req):
        return {"jsonrpc": "2.0", "id": req.get("id"),
                "error": {"code": -32600,
                          "message": "invalid request: nested more than %d "
                                     "levels deep" % MAX_DEPTH}}
    req = _wire_safe(req)
    method = req.get("method")
    rid = req.get("id")
    params = req.get("params")
    if params is None:
        params = {}

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code, msg):
        return {"jsonrpc": "2.0", "id": rid,
                "error": {"code": code, "message": msg}}

    if not isinstance(method, str) or not method:
        return err(-32600, "invalid request: method must be a string")
    if not isinstance(params, dict):
        return err(-32602, "invalid params: expected an object")

    if method == "initialize":
        return ok({"protocolVersion": PROTOCOL,
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": SERVER_NAME,
                                  "version": SERVER_VERSION}})
    if method in ("notifications/initialized", "initialized"):
        return None
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": mcp_tools()})
    if method == "resources/list":
        return ok({"resources": []})
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            return err(-32602, "arguments must be an object")
        try:
            if name in _ENGINE_DISPATCH:
                result = _ENGINE_DISPATCH[name](args)
                return ok({"content": [{"type": "text",
                                        "text": json.dumps(
                                            result, ensure_ascii=False,
                                            default=str)}],
                           "structuredContent": result,
                           "isError": False})
            ctl = _session_arg(args)
            call_args = {k: v for k, v in args.items()
                         if k not in ("session", "session_token")}
            return ok(_records().call(ctl, name, call_args))
        except Exception as exc:  # noqa: BLE001 - the wire never carries a traceback
            # Keep the exception's own name in the text: over the wire the
            # class is all a client has to tell a JSON parse failure in one
            # workspace from any other refusal, and a log that says only
            # "Expecting property name..." hides which.
            from core_py import rebar_access as _ra
            text = ("%s: %s" % (type(exc).__name__, exc)
                    if str(exc) else type(exc).__name__)
            # The proxy restores AccessDenied by its marker; the note is the
            # only part that names the capability, so it travels too.
            if isinstance(exc, _ra.AccessDenied) and exc.note:
                text += ": %s" % exc.note
            return ok({"content": [{"type": "text", "text": text}],
                       "isError": True})
    return err(-32601, "unknown method %r" % method)


def serve(stdin=None, stdout=None):
    src = stdin or sys.stdin
    dst = stdout or sys.stdout

    def write(obj):
        dst.write(json.dumps(_wire_safe(obj), ensure_ascii=False,
                             default=str) + "\n")
        dst.flush()

    while True:
        try:
            line = src.readline(MAX_LINE + 1)
        except UnicodeDecodeError:
            # An invalid UTF-8 line cannot be a request; the stream is in text
            # mode and may not resynchronise, so say so and stop reading it.
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700,
                             "message": "parse error: input is not UTF-8"}})
            return
        if not line:
            return
        if len(line) > MAX_LINE:
            # Drop the rest of this line rather than keeping it in memory.
            while line and not line.endswith("\n"):
                try:
                    line = src.readline(MAX_LINE + 1)
                except UnicodeDecodeError:
                    line = ""
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32600,
                             "message": "request line longer than %d "
                                        "characters" % MAX_LINE}})
            continue
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line, parse_constant=_reject_constant)
        except ValueError:
            write({"jsonrpc": "2.0", "id": None,
                   "error": {"code": -32700, "message": "parse error"}})
            continue
        try:
            res = dispatch(req)
        except Exception as exc:  # noqa: BLE001 - one request never ends the server
            res = {"jsonrpc": "2.0",
                   "id": req.get("id") if isinstance(req, dict) else None,
                   "error": {"code": -32603,
                             "message": "internal error: %s"
                                        % type(exc).__name__}}
        if res is None:
            continue
        # A notification is a *valid* request without an id: it never gets an
        # answer. An object with no method at all is an invalid request, and
        # JSON-RPC answers those with id null even though no id was sent.
        notification = (isinstance(req, dict) and "id" not in req
                        and isinstance(req.get("method"), str)
                        and bool(req.get("method")))
        if notification:
            continue
        write(res)


def _selftest():
    fails = 0
    for name, args in (("expenses", {"action": "create", "item": "coffee",
                                     "amount": 3.5}),
                       ("expenses", {"action": "query"}),
                       ("shopping", {"action": "create", "item": "milk"}),
                       ("facts", {"action": "create", "title": "wifi",
                                  "value": "net5"})):
        got = _records().call(_session(None), name, args)
        body = got["content"][0]["text"]
        flag = "ok " if not got["isError"] else "ERR"
        if got["isError"]:
            fails += 1
        print("%s %-9s %-28s %s" % (flag, name, json.dumps(args), body[:90]))
    turn = tool_handle({"text": "what is on my shopping list"})
    print("ok  turn      handle                         %s"
          % json.dumps(turn)[:90])
    print("\n%d failure(s)" % fails)
    return 1 if fails else 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="the rebar tools over MCP")
    ap.add_argument("--list", action="store_true",
                    help="print the MCP tool list and exit")
    ap.add_argument("--selftest", action="store_true",
                    help="round-trip a few records and one turn")
    ns = ap.parse_args(argv)
    if ns.list:
        print(json.dumps({"tools": mcp_tools()}, indent=2))
        return 0
    if ns.selftest:
        return _selftest()
    # stdout is the wire: anything the engine prints goes to stderr instead
    proto = os.fdopen(os.dup(1), "w", buffering=1)
    os.dup2(2, 1)
    # A byte that is not UTF-8 is a client bug, not a reason to end the
    # session: decode it to U+FFFD so the line fails as a JSON parse error and
    # the next line is still served.
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    serve(stdout=proto)
    return 0


if __name__ == "__main__":
    sys.exit(main())
