"""The docs layer: folder -> archive -> consumer QA (ToolCtl mixin)."""
from tools.docs_patterns import *  # noqa: F401,F403
from tools.docs_data import *  # noqa: F401,F403
from tools.docs_business import *  # noqa: F401,F403
from tools.docs_business_block import *  # noqa: F401,F403
from tools.docs_mixin_ingest import *  # noqa: F401,F403
from tools.docs_mixin_commands import *  # noqa: F401,F403
from tools.docs_mixin_answer import *  # noqa: F401,F403
from tools.docs_mixin_more import *  # noqa: F401,F403

class DocsMixin(DocsIngestMixin, DocsCommandsMixin, DocsAnswerMixin, DocsMoreMixin):
    pass

from tools import docs_patterns as _m0_docs_patterns
from tools import docs_data as _m1_docs_data
from tools import docs_business as _m2_docs_business
from tools import docs_business_block as _m3_docs_business_block
from tools import docs_mixin_ingest as _m4_docs_mixin_ingest
from tools import docs_mixin_commands as _m5_docs_mixin_commands
from tools import docs_mixin_answer as _m6_docs_mixin_answer
from tools import docs_mixin_more as _m7_docs_mixin_more

_MODULES = (
    _m0_docs_patterns,
    _m1_docs_data,
    _m2_docs_business,
    _m3_docs_business_block,
    _m4_docs_mixin_ingest,
    _m5_docs_mixin_commands,
    _m6_docs_mixin_answer,
    _m7_docs_mixin_more,
)

def __getattr__(name):
    for module in _MODULES:
        try:
            return getattr(module, name)
        except AttributeError:
            pass
    raise AttributeError(name)
