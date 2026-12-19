"""Learning layer (ToolCtl mixin)."""
from tools.learning_words import *  # noqa: F401,F403
from tools.learning_org import *  # noqa: F401,F403

class LearningMixin(LearningWordsMixin, LearningOrgMixin):
    pass

from tools import learning_words as _m0_learning_words
from tools import learning_org as _m1_learning_org

_MODULES = (
    _m0_learning_words,
    _m1_learning_org,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
