"""The rebar record tools, outside the model that routes to them.

`ToolCtl` is the engine: it validates a registry, routes a request to a tool,
extracts typed values from the words, and writes the archives. `server` exposes
the same contract over MCP.
"""
from . import tool_ctl

ToolCtl = tool_ctl.ToolCtl

__all__ = ["ToolCtl", "tool_ctl"]
__version__ = "1.0.0"
