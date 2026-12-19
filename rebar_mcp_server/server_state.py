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

