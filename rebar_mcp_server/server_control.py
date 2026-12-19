"""Session lifecycle and the controller a request resolves to.

One process serves several workspaces: sessions are evicted oldest-first at a
cap, and a sessionless call may only fall back to the process default while
that default is unambiguous. Strict mode requires a session and checks its
capability token.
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

from rebar_mcp_server.server_security import (
    _check_open,
    _controller,
)

from rebar_mcp_server.server_state import (
    STRICT,
    _MAX_SESSIONS,
    _ORDER,
    _SESSIONS,
    _SESSIONS_LOCK,
)

from . import server_state as _state

def _open(cfg):
    """Create a session for one workspace configuration.

    Evicts the oldest sessions beyond the cap and closes their controllers
    outside the lock, since closing may wait on a document archive or a Rust
    child process.
    """
    if _state.STRICT:
        _check_open(cfg)
    ctl = _controller(cfg or {})
    victims = []
    with _SESSIONS_LOCK:
        sid = uuid.uuid4().hex
        _SESSIONS[sid] = {"ctl": ctl, "token": secrets.token_urlsafe(32)}
        # Once this process has served a workspace other than its own
        # default, "no session" can never mean that default again - not even
        # after the session is closed or evicted. Otherwise a caller whose
        # session just ended would silently get the default workspace's data
        # in its next sessionless call.
        if (getattr(ctl, "user", "default") != "default"
                or _workspace_root(ctl)
                != os.path.abspath(_paths.data_root())):
            _DEFAULT["served_multi"] = True
        _ORDER.append(sid)
        while len(_ORDER) > _state._MAX_SESSIONS:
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
    if _DEFAULT.get("served_multi"):
        return True
    with _SESSIONS_LOCK:
        records = list(_SESSIONS.values())
    for record in records:
        ctl = record["ctl"]
        if (getattr(ctl, "user", "default") != "default"
                or _workspace_root(ctl) != default_root):
            return True
    return False


def _session(sid, token=None):
    """Resolve a session id to its controller.

    A missing id means the default workspace, but only while no other
    workspace has been served; a token is checked only in strict mode.
    """
    if sid is None:
        if _state.STRICT:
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
    if expected and _state.STRICT:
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
    """Normalise an arbitrary engine value into JSON-encodable containers.

    The wire encodes the result a second time, so both passes must agree on
    what a value JSON does not have becomes.
    """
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
