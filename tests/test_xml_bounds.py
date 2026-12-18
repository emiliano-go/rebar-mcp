#!/usr/bin/env python3
"""Bounded XML intake: valid documents read the same, hostile ones stop.

Two things are pinned here:

  1. behaviour - for every valid XML shape the docs layer reads (records,
     namespaces, attributes, nested fields, a root that is one record,
     CDATA, comments, internal entities) the bounded streaming reader
     returns exactly what the old ET.parse implementation returned.
  2. bounds - a document that is too large, too deep, too wide, too
     expanding or too slow is refused with XmlLimitError before it is
     materialised, and a malformed document still fails as malformed.

Run: python3 tests/test_xml_bounds.py
"""
import os
import shutil
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
REBAR_HOME = os.environ.get("REBAR_HOME")
if REBAR_HOME:
    sys.path.insert(0, REBAR_HOME)
os.environ["REBAR_TOTEM"] = "0"

from tools import docs_layer  # noqa: E402
from tools.xml_bounds import (XmlBudget, XmlLimitError, XmlLimits,  # noqa: E402
                              iterparse_bounded)

ROOT = os.path.join(os.environ.get("TMPDIR") or tempfile.gettempdir(),
                    "rebar_xml_bounds_test")
shutil.rmtree(ROOT, ignore_errors=True)
os.makedirs(ROOT)

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-52s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:120]))
    if not cond:
        FAIL += 1


def write(name, text):
    path = os.path.join(ROOT, name)
    mode = "wb" if isinstance(text, bytes) else "w"
    with open(path, mode) as fh:
        fh.write(text)
    return path


def reference_records(path):
    """The pre-change implementation, kept as the oracle for valid files."""
    root = ET.parse(path).getroot()
    root_tag = docs_layer._xml_local(root.tag)
    kids = [k for k in root if isinstance(k.tag, str)]
    if not kids:
        return root_tag, "", [], []
    counts = {}
    for k in kids:
        counts[k.tag] = counts.get(k.tag, 0) + 1
    record_key, best = "", 0
    for k in kids:
        if counts[k.tag] > best:
            best, record_key = counts[k.tag], k.tag
    if best <= 1 and all(len(k) == 0 for k in kids):
        row = docs_layer._xml_row(root)
        return root_tag, root_tag, [row] if row else [], list(row)
    rows = []
    for el in root.iter(record_key):
        row = docs_layer._xml_row(el)
        if row:
            rows.append(row)
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    return root_tag, docs_layer._xml_local(record_key), rows, fields


ROWS = "".join(
    "<order><order_id>SO-%d</order_id><quantity>%d</quantity>"
    "<unit_price>%d.50</unit_price><currency>USD</currency></order>"
    % (i, i, i) for i in range(1, 4))

VALID = {
    "simple.xml": "<orders>%s</orders>" % ROWS,
    "namespaced.xml": '<orders xmlns="http://example.com/o" '
                      'xmlns:x="http://example.com/x">'
                      "<order><x:id>1</x:id><unit_price>2</unit_price>"
                      "</order><order><x:id>2</x:id><unit_price>3</unit_price>"
                      "</order></orders>",
    "attrs.xml": '<orders><order id="1" currency="USD"/>'
                 '<order id="2" currency="EUR"/></orders>',
    "nested.xml": "<orders><order><customer><name>Acme</name>"
                  "<city>Springfield</city></customer>"
                  "<quantity>2</quantity></order></orders>",
    "single.xml": "<order><order_id>SO-7</order_id><quantity>2</quantity>"
                  "</order>",
    "empty-root.xml": "<orders/>",
    "root-text.xml": "<orders>hello</orders>",
    "duplicate.xml": "<orders><order><id>1</id><id>2</id></order></orders>",
    "cdata.xml": "<orders><order><note><![CDATA[a < b & c]]></note>"
                 "</order></orders>",
    "comments.xml": "<?xml version='1.0'?><!-- top --><orders>"
                    "<order><id>1</id><?pi x?></order></orders>",
    "entity.xml": '<!DOCTYPE orders [<!ENTITY who "World">]>'
                  "<orders><order><customer>Tom &amp; &who; "
                  "&#105;dget</customer></order></orders>",
    "mixed-case.xml": "<ORDERS><ORDER><Id>1</Id></ORDER></ORDERS>",
    "whitespace.xml": "<orders>\n  <order>\n    <id> 1 </id>\n"
                      "  </order>\n</orders>",
    "nested-record.xml": "<orders><group><order><id>1</id></order>"
                         "<order><id>2</id></order></group>"
                         "<order><id>3</id></order></orders>",
}
for name, text in VALID.items():
    path = write(name, text)
    try:
        got = docs_layer._xml_records(path)
    except Exception as exc:  # noqa: BLE001
        got = "raised %s: %s" % (type(exc).__name__, exc)
    want = reference_records(path)
    gate("valid XML unchanged: %s" % name, got == want,
         "" if got == want else "%r != %r" % (got, want))


def refused(name, text, limits):
    path = write(name, text)
    try:
        budget = XmlBudget(limits)
        for _event in iterparse_bounded(path, limits, budget=budget):
            pass
        return False, "allowed"
    except XmlLimitError as exc:
        return True, str(exc)


# --- size -----------------------------------------------------------------
big = "<orders>" + "".join("<order><id>%d</id><pad>%s</pad></order>"
                          % (i, "x" * 100) for i in range(3000)) + "</orders>"
ok, why = refused("big.xml", big, XmlLimits(max_bytes=64 * 1024))
gate("a document over the byte cap is refused", ok, why)
ok, why = refused("big-ok.xml", big, XmlLimits(max_bytes=200 * 1024 * 1024))
gate("the same document under the cap is read", not ok, why)

# two passes over one document share a deadline but not a byte budget
path = write("two-pass.xml", big)
limits = XmlLimits(max_bytes=len(big.encode()) + 10)
budget = XmlBudget(limits)
try:
    for _pass in range(2):
        for _event in iterparse_bounded(path, limits, budget=budget):
            pass
    two_pass = "ok"
except XmlLimitError as exc:
    two_pass = str(exc)
gate("a second pass does not re-spend the byte budget", two_pass == "ok",
     two_pass)

# --- depth ----------------------------------------------------------------
deep = "<a>" * 400 + "x" + "</a>" * 400
ok, why = refused("deep.xml", deep, XmlLimits(max_depth=64))
gate("a document deeper than the cap is refused", ok and "deeper" in why,
     why)
ok, why = refused("deep-ok.xml", deep, XmlLimits(max_depth=512))
gate("the same document under the depth cap is read", not ok, why)

# --- element count --------------------------------------------------------
wide = "<r>" + "<i/>" * 500 + "</r>"
ok, why = refused("wide.xml", wide, XmlLimits(max_elements=100))
gate("a document with too many elements is refused", ok, why)

# --- entity expansion -----------------------------------------------------
laughs = ['<!DOCTYPE r [', '<!ENTITY e0 "aaaaaaaaaa">']
for i in range(1, 9):
    laughs.append('<!ENTITY e%d "%s">' % (i, ("&e%d;" % (i - 1)) * 10))
laughs.append("]><r>&e8;</r>")
ok, why = refused("laughs.xml", "".join(laughs), XmlLimits())
gate("an entity-expansion bomb is refused", ok and "expansion" in why, why)

modest = ('<!DOCTYPE r [<!ENTITY e "0123456789">]><r>'
          + "&e;" * 10000 + "</r>")
ok, why = refused("modest.xml", modest,
                  XmlLimits(max_expansion_ratio=2, expansion_floor=1024))
gate("expansion over the configured ratio is refused",
     ok and "expansion" in why, why)

many = ['<!DOCTYPE r ['] + ['<!ENTITY e%d "x">' % i for i in range(400)] \
    + ["]><r/>"]
ok, why = refused("many-entities.xml", "".join(many),
                  XmlLimits(max_entity_decls=64))
gate("too many entity declarations are refused",
     ok and "entities" in why, why)

external = ('<!DOCTYPE r [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
            "<r>&x;</r>")
ok, why = refused("external.xml", external, XmlLimits())
gate("an external entity is never read", ok and "external" in why, why)

# --- time -----------------------------------------------------------------
slow = "<r>" + "".join("<i><j>%d</j></i>" % i for i in range(20000)) + "</r>"
path = write("slow.xml", slow)
started = time.monotonic()
try:
    budget = XmlBudget(XmlLimits(time_budget=1e-6))
    for _event in iterparse_bounded(path, budget=budget):
        pass
    timed = False
except XmlLimitError:
    timed = True
gate("a parse past its time budget stops", timed,
     "%.3fs" % (time.monotonic() - started))

# --- pruning detaches, so a wide branch cannot accumulate empty nodes -----
wide_branch = "<r><junk>" + "<x/>" * 5000 + "</junk></r>"
path = write("prune.xml", wide_branch)
junk = None
for event, elem in iterparse_bounded(path, XmlLimits(),
                                    prune=lambda el, d: d > 2):
    if event == "start" and elem.tag == "junk":
        junk = elem
gate("a pruned subtree is detached, not merely cleared",
     junk is not None and len(junk) == 0, len(junk) if junk is not None else "?")

# --- the docs layer uses the bounds by default ----------------------------
try:
    docs_layer._xml_records(write("deep-default.xml", deep))
    deep_default = "allowed"
except XmlLimitError as exc:
    deep_default = str(exc)
except Exception as exc:  # noqa: BLE001
    deep_default = "%s: %s" % (type(exc).__name__, exc)
gate("the docs layer refuses a too-deep XML by default",
     "deeper" in deep_default, deep_default)

# --- malformed is still malformed, not a limit ----------------------------
path = write("broken.xml", "<orders><order></orders>")
try:
    docs_layer._xml_records(path)
    broken = "allowed"
except XmlLimitError as exc:
    broken = "limit: %s" % exc
except Exception as exc:  # noqa: BLE001
    broken = type(exc).__name__
gate("malformed XML still fails as malformed", broken not in
     ("allowed",) and not broken.startswith("limit"), broken)

# --- a record element is kept while an outer record still needs it --------
nested = ("<r><rec><id>1</id><rec><id>2</id><inner>keep</inner></rec>"
          "</rec></r>")
path = write("nested-records.xml", nested)
got = docs_layer._xml_records(path)
want = reference_records(path)
gate("nested records flatten like ET.parse did", got == want,
     "%r != %r" % (got, want))

print("\n%s: %d" % ("XML-BOUNDS-DONE" if not FAIL else "XML-BOUNDS-FAIL",
                   FAIL))
sys.exit(1 if FAIL else 0)
