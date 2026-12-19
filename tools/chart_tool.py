"""Compatibility shim."""
from tools.chart_parse import *  # noqa: F401,F403
from tools.chart_spec import *  # noqa: F401,F403
from tools.chart_render import *  # noqa: F401,F403

from tools import chart_parse as _m0_chart_parse
from tools import chart_spec as _m1_chart_spec
from tools import chart_render as _m2_chart_render

_MODULES = (
    _m0_chart_parse,
    _m1_chart_spec,
    _m2_chart_render,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
