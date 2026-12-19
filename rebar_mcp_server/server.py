"""The historical ``rebar_mcp_server.server`` surface.

The implementation is split across server_state, server_security,
server_control, server_tools, server_wire and server_dispatch. This module
re-exports them so existing imports keep working, and forwards the tunables
that tests and deployments still assign here to server_state.
"""
from rebar_mcp_server.server_state import *  # noqa: F401,F403
from rebar_mcp_server.server_security import *  # noqa: F401,F403
from rebar_mcp_server.server_control import *  # noqa: F401,F403
from rebar_mcp_server.server_tools import *  # noqa: F401,F403
from rebar_mcp_server.server_wire import *  # noqa: F401,F403
from rebar_mcp_server.server_dispatch import *  # noqa: F401,F403

from rebar_mcp_server import server_state as _m0_server_state
from rebar_mcp_server import server_security as _m1_server_security
from rebar_mcp_server import server_control as _m2_server_control
from rebar_mcp_server import server_tools as _m3_server_tools
from rebar_mcp_server import server_wire as _m4_server_wire
from rebar_mcp_server import server_dispatch as _m5_server_dispatch

_MODULES = (
    _m0_server_state,
    _m1_server_security,
    _m2_server_control,
    _m3_server_tools,
    _m4_server_wire,
    _m5_server_dispatch,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)

# Tests and deployments tune these through the historical module attributes
# (``server.STRICT``, ``server._MAX_SESSIONS``). The values live in
# server_state and are read dynamically, so an assignment here must reach it.
import sys as _sys
import types as _types

from . import server_state as _server_state


class _Shim(_types.ModuleType):
    """A module type whose tunable assignments also reach server_state."""
    _FORWARDED = ("STRICT", "CALLER_TOKEN", "FILES_MAX_BYTES", "_MAX_SESSIONS")

    def __setattr__(self, name, value):
        if name in self._FORWARDED:
            setattr(_server_state, name, value)
        super().__setattr__(name, value)


_sys.modules[__name__].__class__ = _Shim

if __name__ == "__main__":
    sys.exit(main())
