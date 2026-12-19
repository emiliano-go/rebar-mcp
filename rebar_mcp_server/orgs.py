"""The organisation model: accounts, memberships, roles, invites and settings."""
from rebar_mcp_server.orgs_model import *  # noqa: F401,F403
from rebar_mcp_server.orgs_learning_store import *  # noqa: F401,F403
from rebar_mcp_server.orgs_profile import *  # noqa: F401,F403
from rebar_mcp_server.orgs_store_core import *  # noqa: F401,F403
from rebar_mcp_server.orgs_store_settings import *  # noqa: F401,F403
from rebar_mcp_server.orgs_store_sync import *  # noqa: F401,F403

class OrgStore(OrgStoreCoreMixin, OrgStoreSettingsMixin, OrgStoreSyncMixin):
    pass

from rebar_mcp_server import orgs_model as _m0_orgs_model
from rebar_mcp_server import orgs_learning_store as _m1_orgs_learning_store
from rebar_mcp_server import orgs_profile as _m2_orgs_profile
from rebar_mcp_server import orgs_store_core as _m3_orgs_store_core
from rebar_mcp_server import orgs_store_settings as _m4_orgs_store_settings
from rebar_mcp_server import orgs_store_sync as _m5_orgs_store_sync

_MODULES = (
    _m0_orgs_model,
    _m1_orgs_learning_store,
    _m2_orgs_profile,
    _m3_orgs_store_core,
    _m4_orgs_store_settings,
    _m5_orgs_store_sync,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
