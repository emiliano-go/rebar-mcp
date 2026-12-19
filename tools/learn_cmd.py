"""Learn Cmd (ToolCtl mixin)."""
from tools.learn_cmd_basics import *  # noqa: F401,F403
from tools.learn_cmd_multihop import *  # noqa: F401,F403
from tools.learn_cmd_reason import *  # noqa: F401,F403
from tools.learn_cmd_split import *  # noqa: F401,F403
from tools.learn_cmd_misc import *  # noqa: F401,F403

class LearnCmdMixin(LearnBasicsMixin, LearnMultihopMixin, LearnReasonMixin, LearnSplitMixin, LearnMiscMixin):
    pass

from tools import learn_cmd_basics as _m0_learn_cmd_basics
from tools import learn_cmd_multihop as _m1_learn_cmd_multihop
from tools import learn_cmd_reason as _m2_learn_cmd_reason
from tools import learn_cmd_split as _m3_learn_cmd_split
from tools import learn_cmd_misc as _m4_learn_cmd_misc

_MODULES = (
    _m0_learn_cmd_basics,
    _m1_learn_cmd_multihop,
    _m2_learn_cmd_reason,
    _m3_learn_cmd_split,
    _m4_learn_cmd_misc,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
