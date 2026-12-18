"""Read a structured list into items a record tool can create one by one.

The record tools are one record per call on the wire, but people write a
header and a list: "add these notes to Pablo:" followed by bullets. This
module is only the shape reader - it knows nothing about tools, contacts or
archives - so the same parse serves notes, reminders, shopping items or any
other record tool that accepts a list.

A marker starts an item; an indented line continues it, keeping its line
breaks and a nested minus; a blank line survives only when more indented text
follows it. A line that is nothing but dashes, underscores or equals is a
separator, not an item, and is reported as rejected rather than stored as a
note called "---".
"""

import re


_MARKER = re.compile(
    r"^(?P<indent>[ \t]*)"
    r"(?P<marker>[-*+\u2022]|\d{1,3}[.)])"
    r"(?P<gap>[ \t]+|$)"
    r"(?P<rest>.*)$")
_CHECK = re.compile(r"^\[(?P<state>[ xX])\][ \t]*(?P<body>.*)$")
_SEPARATOR = re.compile(r"^(?:[-*_=][ \t]*){3,}$|^[\u2014\u2013]+$")
_QUOTES = "\"'\u201c\u201d\u2018\u2019"

# A bare line ending in a colon is a group header only when it reads like a
# name, not like one of the headings a note itself may contain.
_SECTION_WORDS = frozenset({
    "steps", "step", "todo", "todos", "notes", "note", "items", "item",
    "list", "checklist", "summary", "details", "detail", "context",
    "background", "next", "next steps", "agenda", "minutes", "actions",
    "action items", "follow up", "follow-up", "reminders", "reminder",
})
_INSTRUCTION_WORDS = re.compile(
    r"\b(?:add|remember|note|notes|jot|save|keep|create|log|store|put|"
    r"record|make|write|these|this|following|here|are|is)\b", re.I)


def _strip_quotes(text):
    s = (text or "").strip()
    while len(s) >= 2 and s[0] in _QUOTES and s[-1] in _QUOTES:
        s = s[1:-1].strip()
    return s


def _indent_width(text):
    width = 0
    for ch in text:
        if ch == " ":
            width += 1
        elif ch == "\t":
            width += 4
        else:
            break
    return width


def _dedent(text, width):
    """Remove up to `width` columns of leading indentation, keeping the rest."""
    i = 0
    seen = 0
    while i < len(text) and seen < width and text[i] in " \t":
        seen += 4 if text[i] == "\t" else 1
        i += 1
    return text[i:]


def _clean_target(target):
    t = _strip_quotes(target).strip(" .,:;")
    t = re.sub(r"^(?:my|the|our)\s+", "", t, flags=re.I)
    t = re.sub(r"(?:'s|\u2019s)$", "", t)
    return t.strip()


def header_target(line):
    """The record/person a header line names, or None.

    "add these notes to Pablo:", "remember for Pablo:" and a bare "Pablo:"
    all name Pablo; "add these notes:" and "Steps:" name nothing.
    """
    s = _strip_quotes((line or "").strip())
    s = re.sub(r"^[>#]+\s*", "", s).rstrip()
    if not s:
        return None
    if s.endswith(":"):
        s = s[:-1].rstrip()
    # "Pablo's notes:" / "Pablo notes:"
    m = re.match(
        r"^(?P<name>[A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*)?)"
        r"(?:'s|\u2019s)?\s+(?:notes?|items?|todos?|list|checklist)$", s)
    if m:
        return _clean_target(m.group("name"))
    m = re.search(
        r"\b(?:to|for|about|on|regarding|with)\s+(?P<target>.+)$", s, re.I)
    if m:
        cand = _clean_target(m.group("target"))
        return cand or None
    words = s.split()
    if (1 <= len(words) <= 4 and not _INSTRUCTION_WORDS.search(s)
            and s.casefold() not in _SECTION_WORDS
            and words[0].casefold() not in _SECTION_WORDS):
        return _clean_target(s) or None
    return None


def looks_like_list(text):
    """True when the text carries a marker line or a header followed by text."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if any(_MARKER.match(line) for line in lines):
        return True
    return any(":" in line and line.strip() for line in lines)


def parse(text):
    """Parse one structured list request.

    Returns a dict with:
      header      the first header line, or None
      target      the last header target, or None (every item also carries one)
      items       [{text, target, checked, source_index}]
      rejected    [{text, reason, target, source_index}] (empty/separator)
      duplicates  [{text, target, kept_index, source_index}]
      has_markers whether any bullet/number marker was seen
    """
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    items, rejected, duplicates = [], [], []
    seen = {}
    header = None
    target = None
    current = None
    pending_blank = False
    has_markers = False

    def flush():
        nonlocal current, pending_blank
        if current is None:
            return
        body = list(current["lines"])
        while body and not body[-1].strip():
            body.pop()
        while body and not body[0].strip():
            body.pop(0)
        raw = "\n".join(body).strip("\n")
        stripped = raw.strip()
        info = {"target": current["target"], "source_index": current["index"]}
        if not stripped:
            rejected.append(dict(info, text=raw, reason="empty"))
        elif _SEPARATOR.match(stripped):
            rejected.append(dict(info, text=stripped, reason="separator"))
        else:
            key = ((current["target"] or "").casefold(),
                   re.sub(r"\s+", " ", raw).strip().casefold())
            if key in seen:
                duplicates.append(dict(info, text=raw,
                                       kept_index=seen[key]))
            else:
                seen[key] = len(items)
                items.append({"text": raw, "target": current["target"],
                              "checked": current["checked"],
                              "source_index": current["index"]})
        current = None
        pending_blank = False

    def start(lines_, index, plain=False, checked=False, indent=0,
              marker_indent=0):
        nonlocal current, pending_blank
        current = {"lines": lines_, "target": target, "checked": checked,
                   "index": index, "plain": plain, "content_indent": indent,
                   "marker_indent": marker_indent}
        pending_blank = False

    for index, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            if current is not None:
                pending_blank = True
            continue
        marker = _MARKER.match(line)
        if marker:
            marker_indent = _indent_width(marker.group("indent"))
            if current is not None and marker_indent > current["marker_indent"]:
                # a nested marker under an open item is part of that item:
                # a note may itself hold a minus-headed sub-list
                if pending_blank and current["lines"]:
                    current["lines"].append("")
                pending_blank = False
                current["lines"].append(
                    _dedent(line, current["content_indent"]).rstrip())
                continue
            flush()
            has_markers = True
            rest = marker.group("rest")
            checked = False
            check = _CHECK.match(rest)
            if check:
                checked = check.group("state").lower() == "x"
                rest = check.group("body")
            indent = (marker_indent
                      + len(marker.group("marker"))
                      + _indent_width(marker.group("gap")))
            start([rest.rstrip()] if rest.strip() else [], index,
                  checked=checked, indent=indent,
                  marker_indent=marker_indent)
            continue
        if _SEPARATOR.match(stripped):
            flush()
            rejected.append({"text": stripped, "reason": "separator",
                             "target": target, "source_index": index})
            continue
        width = _indent_width(line)
        if current is not None and width > 0:
            if pending_blank and current["lines"]:
                current["lines"].append("")
            pending_blank = False
            current["lines"].append(
                _dedent(line, current["content_indent"]).rstrip())
            continue
        if current is not None:
            named = (header_target(_strip_quotes(line.strip()))
                     if line.rstrip().endswith(":") else None)
            if named:
                flush()
                target = named
                continue
            if current["plain"] and not pending_blank:
                # plain lines with no marker are separate items
                flush()
                start([line.rstrip()], index, plain=True)
                continue
            if pending_blank and current["lines"]:
                current["lines"].append("")
            pending_blank = False
            current["lines"].append(line.rstrip())
            continue
        # no open item: a header, or the first plain item
        clean = _strip_quotes(line.strip())
        left, sep, right = clean.partition(":")
        named = header_target(left if sep else clean) if sep else None
        if named:
            target = named
        if header is None and (sep or named):
            header = clean
        if right.strip():
            start([right.strip()], index, plain=True)
        elif not clean.rstrip().endswith(":"):
            start([line.rstrip()], index, plain=True)
    flush()
    return {"header": header, "target": target, "items": items,
            "rejected": rejected, "duplicates": duplicates,
            "has_markers": has_markers}
