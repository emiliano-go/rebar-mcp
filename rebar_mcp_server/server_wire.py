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

from rebar_mcp_server.server_security import (
    _RegistryView,
    _registry,
)

from rebar_mcp_server.server_state import (
    MAX_DEPTH,
    _SURROGATE_RE,
)

from rebar_mcp_server.server_tools import (
    _ENGINE_DISPATCH,
    _ENGINE_TOOLS,
    _WORKFLOW_TOOL,
    tool_workflow,
)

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
