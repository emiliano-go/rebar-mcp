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

from rebar_mcp_server.server_state import (
    CALLER_TOKEN,
    FILES_MAX_BYTES,
    FILES_MAX_COUNT,
    STRICT,
    _USER_NAME,
    _flag,
)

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
    if not _state.CALLER_TOKEN:
        return True
    given = caller_token if isinstance(caller_token, str) else ""
    try:
        return hmac.compare_digest(given, _state.CALLER_TOKEN)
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
    and use), bounds the turn by {@link _state.FILES_MAX_BYTES}, and leaves the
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
    roots = _allowed_roots() if _state.STRICT else None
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
            if size > _state.FILES_MAX_BYTES or total + size > _state.FILES_MAX_BYTES:
                raise ValueError(
                    "files exceed the %d byte cap for one turn"
                    % _state.FILES_MAX_BYTES)
            dest = os.path.join(directory, "%02d-%s" % (index, name))
            digest = hashlib.sha256()
            copied = 0
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as out, open(real, "rb") as src:
                for chunk in iter(lambda: src.read(1024 * 1024), b""):
                    copied += len(chunk)
                    if copied > _state.FILES_MAX_BYTES:
                        raise ValueError(
                            "files exceed the %d byte cap for one turn"
                            % _state.FILES_MAX_BYTES)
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
        cross_user_allowed=(not _state.STRICT
                            or _flag("REBAR_MCP_ALLOW_CROSS_USER")
                            or org_of_workspace(cfg.get("user") or "") is not None),
        settings_root=cfg.get("settings_root"),
        # Per-turn organisation, resolved from this session's own config and
        # re-checked against membership on every read. Absent means the
        # workspace principal (or the legacy env binding) decides.
        org=cfg.get("org"),
        actor=cfg.get("actor"),
    )

from . import server_state as _state
