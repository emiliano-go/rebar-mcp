"""The local seam for tests that cannot cross the MCP wire.

The shipped path is MCP: a client holds the proxy `ToolCtl` in the rebar
checkout and the engine runs in this repository's server process. That
boundary carries JSON only, so a test that needs to monkeypatch an engine
*instance* (a spy on `do_create`, a flag, a module clock) cannot use it.
Those tests construct the engine here, in-process, and patch the real
object: the seam is the engine itself, composed exactly as the server
composes it, with the same registry and archives.

This module is test support, not a second product path. Production code
must keep going through the MCP proxy; a test that can run over MCP should
still do so, and reach for this only for the assertions the wire cannot
express.

    from rebar_mcp_server import testing
    ctl = testing.engine(user="goal")
    with testing.patched(ctl, "do_create", fake):
        ...
    ms = testing.tool_module("multisource")
"""
import contextlib
import os
import tempfile

from . import paths

# Point the rules layer at this checkout's contract before core_py.shared
# is imported anywhere (same ordering the server needs).
os.environ.setdefault("REBAR_REGISTRY_FILE", paths.registry_path())
os.environ.setdefault("REBAR_TOOL_DATA", paths.data_root())

from . import engine  # noqa: E402


def engine_ctl(user="test", data=None, registry=None, **kwargs):
    """The real in-process engine, with a scratch archive unless one is given."""
    if data is None:
        data = tempfile.mkdtemp(prefix="rebar_mcp_test_")
    return engine.ToolCtl(user=user, data=data, registry=registry, **kwargs)


@contextlib.contextmanager
def patched(obj, name, value):
    """Set one attribute for the block, then restore what was there."""
    missing = object()
    old = getattr(obj, name, missing)
    setattr(obj, name, value)
    try:
        yield value
    finally:
        if old is missing:
            try:
                delattr(obj, name)
            except AttributeError:
                pass
        else:
            setattr(obj, name, old)


def tool_module(name):
    """Import a tools submodule (e.g. "multisource") so module state can be
    patched in-process."""
    import importlib
    return importlib.import_module("tools." + name)
