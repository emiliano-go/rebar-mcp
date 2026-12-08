"""Where the package's own files live, safe to import before any env is read.

The engine reads REBAR_REGISTRY_FILE and REBAR_TOOL_DATA once, at import time,
so a suite that redirects them has to seed its copy *before* importing the
engine. Importing this module instead is free of side effects, which keeps that
ordering trap out of the suites entirely.
"""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
BUNDLED = os.path.join(HERE, "tools_registry.json")
DATA = os.path.join(HERE, "tool_data")
