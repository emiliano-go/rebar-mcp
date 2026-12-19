"""The MCP tool handlers and the tool list the server advertises.

Every handler resolves a session first and then delegates to the controller:
the controller owns permission checks, and the generic engine entry points are
restricted here by explicit allowlists when the server runs in strict mode.
The schema text in `_ENGINE_TOOLS` is model-visible, so editing it is a
contract change, not a comment change.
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

from . import code_nav

# The server owns the shipped contract: point the rules layer at its registry

from rebar_mcp_server.server_control import (
    _jsonable,
    _open,
    _result,
    _session,
    _session_arg,
)

from rebar_mcp_server.server_security import (
    _allowed_roots,
    _check_caller,
    _inside,
    _stage_files,
)

from rebar_mcp_server.server_state import (
    STRICT,
    _ORDER,
    _SESSIONS,
    _SESSIONS_LOCK,
    _flag,
)

from . import server_state as _state

def tool_handle(args):
    """One conversational turn, after staging any uploaded files.

    File paths come from the client, so `_stage_files` copies them into the
    session workspace under the roots this process serves; the staged
    directory is removed even when the turn raises.
    """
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
    """Open a session, but only for the caller that started this server."""
    if not _check_caller(args.get("caller_token")):
        raise ValueError("this server was not started by the caller")
    return _open(args)


def tool_close(args):
    """Close one session and release the controller outside the registry lock."""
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
    # The moments gate (`rebar check`): reads the journal and replays each
    # moment in an isolated copy. Both are per-session reads of this
    # workspace's own journal, not cross-workspace aggregation.
    "moment_set", "moment_score",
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
    "tools", "user", "data", "root", "docs", "plan", "registry",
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
    """Whether a name is on the strict allowlist, or explicitly extended by env."""
    if not _state.STRICT:
        return True
    extra = {part.strip() for part in os.environ.get(env_name, "").split(",")
             if part.strip()}
    if name in extra:
        return True
    if name in broad:
        return _flag("REBAR_MCP_ALLOW_BROAD")
    return name in builtin


def tool_call(args):
    """Call one allowlisted controller method with JSON arguments.

    Strict mode checks in order: cross-workspace aggregation, raw writes that
    bypass the confirmation turn, then the name allowlist.
    """
    ctl = _session_arg(args)
    method = args.get("method")
    if not isinstance(method, str) or not method or method.startswith("__"):
        raise ValueError("method must be a plain name")
    if (_state.STRICT and method in _CROSS_USER_METHODS
            and not _flag("REBAR_MCP_ALLOW_CROSS_USER")):
        raise ValueError(
            "method %r aggregates every workspace and is not available to "
            "one session" % method)
    if (_state.STRICT and method in _RAW_WRITE_METHODS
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
    """Read one allowlisted controller attribute; a callable is reported, not run."""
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
    """Read or call one allowlisted class-level attribute."""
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


def tool_code_nav(args):
    """Symbol/reference/caller search and context packing over a repository."""
    ctl = _session_arg(args)
    return _result(code_nav.run(ctl, args))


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
                                    policy=args.get("policy") or "confirm",
                                    extra_roots=allowed)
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
                                   edits=args.get("edits"),
                                   search_replace=args.get("search_replace"))
    if action == "approve":
        return session.approve(args.get("change"))
    if action == "commit":
        return session.commit(args.get("change"),
                              args.get("approval_token"))
    if action == "rollback":
        return session.rollback(args.get("change"),
                                all_changes=bool(args.get("all")),
                                checkpoint=args.get("checkpoint"))
    if action == "checkpoint":
        return session.checkpoint(args.get("name"))
    if action == "history":
        return session.history()
    if action == "git":
        fields = ("ref", "staged", "stat", "path", "limit", "branch_action",
                  "name", "start", "end", "worktree_action", "branch",
                  "stash_action", "message", "index", "paths", "all",
                  "no_verify", "abort", "no_commit", "bisect_action",
                  "tag_action", "force")
        return session.git(args.get("sub"),
                           **{k: args[k] for k in fields if k in args})
    if action == "rename":
        return session.rename_file(args.get("path"), args.get("to"),
                                   bool(args.get("update_imports", True)))
    if action == "rename_symbol":
        return session.rename_symbol(args.get("old"), args.get("new"),
                                     args.get("scope") or "*.py",
                                     bool(args.get("dry_run")))
    if action == "apply_review":
        return session.apply_review(args.get("path"), args.get("line"),
                                    args.get("end_line"),
                                    args.get("body") or "",
                                    args.get("replacement"))
    if action == "import_patch":
        return session.import_patch(args.get("path"))
    if action == "export_patch":
        return session.export_patch(args.get("path"), args.get("change"))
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


# The advertised MCP tool list. Its descriptions and schemas reach the model,
# so wording here is part of the server contract.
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
                        "registry...). Answers {kind: 'value', value} or "
                        "{kind: 'method'} for a callable."),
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
            "enclosing function); apply stages a unified diff (patch), exact "
            "old/new edits (also create/delete/rename ops) or SEARCH/REPLACE "
            "blocks atomically and returns the diff; approve hands out the "
            "token commit requires (a harness can route approve to a "
            "person); test runs pytest or unittest and returns parsed "
            "failures with file:line; rollback restores the exact pre-image "
            "of one change, all of them, or every change after a checkpoint; "
            "checkpoint names the current point and history lists every "
            "change; git runs bounded local git operations (status, diff, "
            "log, show, blame, branch, worktree, stash, add, commit, merge, "
            "bisect, hooks, remote, tag, rev) with no push or fetch; rename "
            "moves a file and updates Python imports, rename_symbol renames "
            "an identifier across files, apply_review applies a review "
            "comment's suggestion, import_patch/export_patch read and write "
            "patch files; close ends the session. No free-form git args and "
            "nothing runs through a shell."),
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
                             "rollback", "checkpoint", "history", "git",
                             "rename", "rename_symbol", "apply_review",
                             "import_patch", "export_patch", "test",
                             "close"]},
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
                          "description": "apply: [{path, old, new}, ...] or "
                                         "{op: create|delete|rename, path, "
                                         "content|to}, chained in one change"},
                "search_replace": {
                    "type": "string",
                    "description": "apply: SEARCH/REPLACE blocks (path line, "
                                   "<<<<<<< SEARCH, =======, >>>>>>> REPLACE)"},
                "change": {"type": "string",
                           "description": "a change id from apply"},
                "approval_token": {"type": "string",
                                   "description": "commit: the token approve returned"},
                "all": {"type": "boolean",
                        "description": "rollback: every applied change; "
                                       "git add/commit: include every path"},
                "checkpoint": {"type": "string",
                               "description": "rollback: undo every change "
                                              "after this checkpoint"},
                "name": {"type": "string",
                         "description": "checkpoint: its name; git "
                                        "branch/tag: the branch or tag"},
                "sub": {"type": "string",
                        "description": "git: the operation",
                        "enum": ["status", "diff", "log", "show", "blame",
                                 "branch", "worktree", "stash", "add",
                                 "commit", "merge", "bisect", "hooks",
                                 "remote", "tag", "rev"]},
                "ref": {"type": "string",
                        "description": "git: a commit-ish, branch or tag"},
                "staged": {"type": "boolean",
                           "description": "git diff: the index, not the "
                                          "working tree"},
                "stat": {"type": "boolean",
                         "description": "git diff/show: a stat summary"},
                "limit": {"type": "number",
                          "description": "git log: how many commits (1-200)"},
                "branch_action": {"type": "string",
                                  "enum": ["list", "create", "switch",
                                           "delete"]},
                "worktree_action": {"type": "string",
                                    "enum": ["list", "add", "remove",
                                             "prune"]},
                "stash_action": {"type": "string",
                                 "enum": ["list", "push", "pop", "apply",
                                          "show"]},
                "bisect_action": {"type": "string",
                                  "enum": ["start", "good", "bad", "reset",
                                           "log"]},
                "tag_action": {"type": "string",
                               "enum": ["list", "create", "delete"]},
                "branch": {"type": "string",
                           "description": "git worktree add: the branch to "
                                          "check out"},
                "message": {"type": "string",
                            "description": "git commit/stash: the message"},
                "index": {"type": "number",
                          "description": "git stash: which entry (default 0)"},
                "paths": {"type": "array", "items": {"type": "string"},
                          "description": "git add/commit: the paths"},
                "no_verify": {"type": "boolean",
                              "description": "git commit: skip the hooks"},
                "abort": {"type": "boolean",
                          "description": "git merge: abort the merge in "
                                         "progress"},
                "no_commit": {"type": "boolean",
                              "description": "git merge: leave the result "
                                             "uncommitted"},
                "force": {"type": "boolean",
                          "description": "git: proceed even though this "
                                         "session has applied changes"},
                "to": {"type": "string",
                       "description": "rename: the destination path"},
                "update_imports": {"type": "boolean",
                                   "description": "rename: rewrite python "
                                                  "imports (default true)"},
                "old": {"type": "string",
                        "description": "rename_symbol: the identifier to "
                                       "rename"},
                "new": {"type": "string",
                        "description": "rename_symbol: the new identifier"},
                "scope": {"type": "string",
                          "description": "rename_symbol: a glob (default "
                                         "*.py)"},
                "dry_run": {"type": "boolean",
                            "description": "rename_symbol: preview only"},
                "body": {"type": "string",
                         "description": "apply_review: the review comment; "
                                        "its suggestion block is applied"},
                "replacement": {"type": "string",
                                "description": "apply_review: the new lines, "
                                               "when the comment has no "
                                               "suggestion block"},
                "end_line": {"type": "number",
                             "description": "apply_review: last line of the "
                                            "range"},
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
    {
        "name": "rebar_code_nav",
        "description": (
            "Code navigation over a local repository: build or update an "
            "incremental code index, then search symbols, find a definition, "
            "list references or callers, pack multi-file context under a "
            "token budget, outline a file, or follow its import graph. Every "
            "hit carries a file:line citation. Read-only apart from the "
            "index cached in the session workspace."),
        "inputSchema": {
            "type": "object",
            "required": ["action", "root"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["index", "search", "definition", "references",
                             "callers", "context", "outline", "imports",
                             "stats"],
                },
                "root": {"type": "string",
                         "description": "repository root (inside the roots this server serves)"},
                "query": {"type": "string",
                          "description": "search text for search/context"},
                "name": {"type": "string",
                         "description": "symbol name for definition/references/callers"},
                "path": {"type": "string",
                         "description": "repo-relative file for outline/imports"},
                "k": {"type": "integer",
                      "description": "maximum hits (1-500, default 20)"},
                "budget": {"type": "integer",
                           "description": "context token budget (256-64000, default 12000)"},
                "rebuild": {"type": "boolean",
                            "description": "index: reparse every file instead of updating"},
                "session": {"type": "string"},
                "session_token": {"type": "string"},
            },
        },
        "annotations": {"readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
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
    "rebar_code_nav": tool_code_nav,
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
