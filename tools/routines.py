"""Routines and jobs (ToolCtl mixin)."""
from tools.routines_answers import *  # noqa: F401,F403
from tools.routines_jobs import *  # noqa: F401,F403

class RoutinesMixin(RoutinesAnswersMixin, RoutinesJobsMixin):
    pass

from tools import routines_answers as _m0_routines_answers
from tools import routines_jobs as _m1_routines_jobs

_MODULES = (
    _m0_routines_answers,
    _m1_routines_jobs,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
