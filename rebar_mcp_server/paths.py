"""Where the server's own files live, from a checkout or an installed wheel."""
import os
import sysconfig

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


def registry_path():
    local = os.path.join(REPO, "tools_registry.json")
    if os.path.exists(local):
        return local
    share = os.path.join(sysconfig.get_path("data"), "share", "rebar-tools",
                         "tools_registry.json")
    return share if os.path.exists(share) else local


def data_root():
    env = os.environ.get("REBAR_TOOL_DATA")
    if env:
        return env
    local = os.path.join(REPO, "tool_data")
    if os.path.isdir(local):
        return local
    return os.path.join(os.path.expanduser("~"), ".local", "share",
                        "rebar-tools", "tool_data")
