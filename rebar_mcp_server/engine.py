"""Compatibility shim."""
from rebar_mcp_server.engine_base import *  # noqa: F401,F403
from rebar_mcp_server.engine_tool_ctl import *  # noqa: F401,F403

from rebar_mcp_server import engine_base as _m0_engine_base
from rebar_mcp_server import engine_tool_ctl as _m1_engine_tool_ctl

_MODULES = (
    _m0_engine_base,
    _m1_engine_tool_ctl,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
