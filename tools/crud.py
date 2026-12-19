"""CRUD and memory mirroring (ToolCtl mixin)."""
from tools.crud_records import *  # noqa: F401,F403
from tools.crud_memory import *  # noqa: F401,F403

class CrudMixin(CrudRecordsMixin, CrudMemoryMixin):
    pass

from tools import crud_records as _m0_crud_records
from tools import crud_memory as _m1_crud_memory

_MODULES = (
    _m0_crud_records,
    _m1_crud_memory,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
