"""Parity between vocabulary that is split across the two repositories.

The tool layer owns the served word banks (WordbanksMixin) while the rules
layer owns its routing tables; the MCP schema table is generated in one
module and served by another; the docs reader accepts a subset of the
formats the multisource scanner walks. None of these pairs can import the
other's owner everywhere, so this gate holds each pair to the same answer.

Run: python tests/test_contract_parity.py (from this checkout, with the
rebar checkout on PYTHONPATH - see README).
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:140]))
    if not cond:
        fails += 1


# One field-type table: the manifest generator owns it, the server serves it.
from rebar_mcp_server import declarations, records  # noqa: E402

gate("records serves the declarations field-type table",
     records._TYPE_SCHEMA is declarations._TYPE_SCHEMA)

with open(os.path.join(ROOT, "tools_registry.json"), encoding="utf-8") as fh:
    import json
    registry = json.load(fh)
declared_types = {t for tool in registry["tools"]
                  for t in (tool.get("fields") or {}).values()}
# Free-form slots (and their "value@role" annotations) intentionally fall
# back to the string schema; every other type must be named in the table.
GENERIC_FIELD_TYPES = {"value", "source"}
unknown = sorted(
    ty for ty in declared_types
    if ty not in declarations._TYPE_SCHEMA
    and ty.partition("@")[0] not in GENERIC_FIELD_TYPES)
gate("every registry field type is schematized or a documented generic",
     not unknown, unknown)

# The rules layer's number table must be a subset of the served word bank:
# routing reads both, and a word missing from the bank stopped a quantity
# from being recognised.
from core_py import shared  # noqa: E402
from tools.wordbanks import WordbanksMixin  # noqa: E402

missing = sorted(set(shared.NUM_WORDS) - set(WordbanksMixin.NUMBER_WORDS))
gate("served number bank covers the rules layer's numbers", not missing, missing)

# A file the docs reader accepts must also be a file the scanner walks.
from tools.docs_layer import DOCS_DOC_EXT  # noqa: E402
from tools.multisource import EXTS  # noqa: E402

unscanned = sorted(DOCS_DOC_EXT - EXTS)
gate("multisource scans every format docs reads", not unscanned, unscanned)

print("CONTRACT-PARITY-%s" % ("OK" if not fails else "FAILED"))
sys.exit(1 if fails else 0)
