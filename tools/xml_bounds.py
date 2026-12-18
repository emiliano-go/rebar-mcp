"""Bounded XML intake for uploaded data files.

`xml.etree.ElementTree.parse` relies on expat's own amplification limits,
which stop entity bombs but not a large, deeply nested or element-dense
document: a 200 MB upload is still 200 MB of work and can build a tree far
larger than the file. This module drives expat directly and enforces the
budgets the caller cares about while the bytes stream in:

  * size        - bytes fed to expat never exceed `max_bytes`
  * depth       - nesting never exceeds `max_depth`
  * elements    - total start tags never exceed `max_elements`
  * expansion   - expanded character data stays within `max_expansion_ratio`
                  times the bytes read (with `expansion_floor`), and under
                  `max_text_chars`; entity declarations are capped too
  * time        - a monotonic deadline aborts a parse that is merely slow

Everything is counted at the expat handler, before ElementTree has built a
node, so a document that busts a budget is refused early instead of after it
has been materialised. Valid documents within the budgets parse exactly as
they did with ET.parse: namespaces become `{uri}local`, adjacent character
data is merged, internal entities expand, and external entities are never
read.

`iterparse_bounded` yields `(event, elem)` like `ET.iterparse`, so a caller
can process a record and clear it instead of holding the whole document.
"""
import os
import time
import xml.etree.ElementTree as ET
from xml.parsers import expat

_MB = 1024 * 1024


class XmlLimitError(ValueError):
    """An XML document exceeded a resource budget."""


def _env_int(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _env_float(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


class XmlLimits:
    """The budgets one XML read may spend. Defaults are permissive for real
    data files and tight against amplification, nesting and unbounded time."""

    def __init__(self, max_bytes=None, max_depth=None, max_elements=None,
                 max_text_chars=None, max_entity_decls=None,
                 max_expansion_ratio=None, expansion_floor=None,
                 time_budget=None):
        self.max_bytes = max_bytes or _env_int(
            "REBAR_XML_MAX_BYTES", 200 * _MB)
        self.max_depth = max_depth or _env_int("REBAR_XML_MAX_DEPTH", 128)
        self.max_elements = max_elements or _env_int(
            "REBAR_XML_MAX_ELEMENTS", 20_000_000)
        self.max_text_chars = max_text_chars or _env_int(
            "REBAR_XML_MAX_TEXT", 1000 * _MB)
        self.max_entity_decls = max_entity_decls or _env_int(
            "REBAR_XML_MAX_ENTITY_DECLS", 256)
        self.max_expansion_ratio = max_expansion_ratio or _env_float(
            "REBAR_XML_MAX_EXPANSION_RATIO", 8.0)
        self.expansion_floor = expansion_floor or _env_int(
            "REBAR_XML_EXPANSION_FLOOR", 1 * _MB)
        self.time_budget = time_budget or _env_float(
            "REBAR_XML_TIME_BUDGET", 120.0)


class XmlBudget:
    """Counters shared by every pass over one document."""

    def __init__(self, limits):
        self.limits = limits
        self.deadline = time.monotonic() + limits.time_budget
        self.bytes = 0
        self.text = 0
        self.elements = 0
        self.entities = 0
        self._ticks = 0

    def begin_pass(self):
        """Reset the per-document counters for another pass over the file.

        The deadline is NOT reset: two passes share one wall-clock budget.
        Byte and text budgets are per pass, so a document that fits the size
        cap is not refused merely because it was read twice.
        """
        self.bytes = 0
        self.text = 0
        self.elements = 0
        self.entities = 0

    def check_time(self):
        self._ticks += 1
        if self._ticks & 0x3FF == 0 and time.monotonic() > self.deadline:
            raise XmlLimitError(
                "XML document took longer than %gs to read"
                % self.limits.time_budget)

    def add_bytes(self, count):
        self.bytes += count
        self.check_time()
        if self.bytes > self.limits.max_bytes:
            raise XmlLimitError(
                "XML document is larger than %d bytes"
                % self.limits.max_bytes)
        self._check_expansion()

    def add_text(self, count):
        self.text += count
        self.check_time()
        if self.text > self.limits.max_text_chars:
            raise XmlLimitError("XML document expands to too much text")
        self._check_expansion()

    def _check_expansion(self):
        allowed = max(self.limits.expansion_floor,
                      int(self.bytes * self.limits.max_expansion_ratio))
        if self.text > allowed:
            raise XmlLimitError(
                "XML entity expansion exceeds %gx the document size"
                % self.limits.max_expansion_ratio)

    def add_element(self):
        self.elements += 1
        self.check_time()
        if self.elements > self.limits.max_elements:
            raise XmlLimitError("XML document has too many elements")

    def add_entity_decl(self):
        self.entities += 1
        if self.entities > self.limits.max_entity_decls:
            raise XmlLimitError("XML document declares too many entities")


def _parse(parser, data, final):
    """Feed expat, naming its own amplification stop as our limit."""
    try:
        parser.Parse(data, final)
    except expat.ExpatError as exc:
        if "amplification" in str(exc):
            raise XmlLimitError(
                "XML entity expansion is too large") from exc
        raise


def _tag(name):
    """expat's ``uri}local`` to ElementTree's ``{uri}local``."""
    name = str(name)
    return "{" + name if "}" in name else name


def iterparse_bounded(path, limits=None, events=("start", "end"), budget=None,
                      keep=None, prune=None, record_tag=None):
    """Yield ``(event, elem)`` while enforcing `limits` on the parse.

    A shared `budget` lets several passes over one document count against
    one deadline and one expansion budget.

    `keep(elem, depth, open_records)` is asked at the ``start`` of every
    element except the root; false means the element is still tracked on the
    open-element stack (so its text and descendants parse) but is never
    appended to its parent. `open_records` counts the currently open elements
    named by `record_tag`, so a caller can keep exactly a record's subtree
    without depending on when the consumer processed earlier events.
    `prune(elem, depth)` is asked after the caller has handled an ``end``
    event; true detaches that element from its parent and clears it.
    Together they are what actually frees memory: Element.clear() alone
    leaves an empty element in the parent's child list, so a wide hostile
    branch would still accumulate one object per element. The caller decides
    what it no longer needs, exactly as with ET.iterparse.
    """
    limits = limits or XmlLimits()
    budget = budget or XmlBudget(limits)
    budget.begin_pass()
    want_start = "start" in events
    want_end = "end" in events

    parser = expat.ParserCreate(namespace_separator="}")
    parser.buffer_text = True
    parser.ordered_attributes = False
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)

    stack = []
    attached_stack = []
    open_records = [0]
    queue = []

    def start(name, attrs):
        budget.add_element()
        depth = len(stack) + 1
        if depth > limits.max_depth:
            raise XmlLimitError(
                "XML document nests deeper than %d levels"
                % limits.max_depth)
        elem = ET.Element(_tag(name),
                          {_tag(k): v for k, v in (attrs or {}).items()})
        parent = stack[-1] if stack else None
        attached = (parent is not None
                    and (keep is None
                         or keep(elem, depth, open_records[0])))
        if attached:
            parent.append(elem)
        stack.append(elem)
        attached_stack.append(attached)
        if record_tag is not None and elem.tag == record_tag:
            open_records[0] += 1
        if want_start:
            queue.append(("start", elem, None, depth, False))

    def end(name):
        elem = stack.pop()
        attached = attached_stack.pop()
        parent = stack[-1] if stack else None
        if record_tag is not None and elem.tag == record_tag:
            open_records[0] -= 1
        if want_end:
            queue.append(("end", elem, parent, len(stack) + 1, attached))
        budget.check_time()

    def data(text):
        if text:
            budget.add_text(len(text))
            if stack:
                parent = stack[-1]
                if len(parent):
                    parent[-1].tail = (parent[-1].tail or "") + text
                else:
                    parent.text = (parent.text or "") + text

    def entity_decl(*args):
        budget.add_entity_decl()

    def external_entity(context, base, system_id, public_id):
        # never read a file or a URL named by the document; the external DTD
        # subset is not requested at all (parameter parsing is NEVER)
        raise XmlLimitError(
            "XML external entity %r is not read" % (context or system_id,))

    parser.StartElementHandler = start
    parser.EndElementHandler = end
    parser.CharacterDataHandler = data
    parser.EntityDeclHandler = entity_decl
    parser.ExternalEntityRefHandler = external_entity

    def _drain():
        while queue:
            event, elem, parent, elem_depth, attached = queue.pop(0)
            yield event, elem
            if (prune is not None and event == "end"
                    and prune(elem, elem_depth)):
                if attached and parent is not None:
                    parent.remove(elem)
                elem.clear()

    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(64 * 1024)
            if not chunk:
                break
            budget.add_bytes(len(chunk))
            _parse(parser, chunk, False)
            while queue:
                yield from _drain()
        _parse(parser, b"", True)
    while queue:
        yield from _drain()
