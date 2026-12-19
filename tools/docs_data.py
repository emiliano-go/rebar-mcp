"""The docs layer: folder -> archive -> consumer QA (ToolCtl mixin)."""
import datetime
import json
import os
import re
import sys

from core_py.shared import BUILTIN_SPECS, _ABSENT, _MODEL_DIR
from tools.xml_bounds import (XmlBudget, XmlLimitError, XmlLimits,
                              iterparse_bounded)
from tools.lexicon import DOC_EXT
from tools.currency_cmd import (RATE_DATE, RATE_SOURCE, _find_currency,
                                convert_amount, rate_text)

try:
    # the house voice lives in the rebar checkout this server imports from;
    # the rotation is per user, seeded by the turn's own words
    from core_py.voice import choose as _voice_choose
except Exception:                                    # pragma: no cover
    # a standalone tools package still answers: same determinism, no
    # rotation against recent turns
    def _voice_choose(lane, options, *context):
        import hashlib
        options = tuple(o for o in options if o)
        if not options:
            return ""
        digest = hashlib.sha256(
            "\x1f".join(str(c) for c in context).encode("utf-8")).digest()
        return options[int.from_bytes(digest[:8], "big") % len(options)]

from tools.docs_patterns import (
    DOCS_DATA_EXT,
    _NUM_VALUE_RE,
)



def _number(value):
    """A numeric cell as a float, or None.

    Only a whole value counts: "19.99", "$1,234.50", "USD 18", "-$50.00",
    "(50.00)". An order id ("SO-1001") and a date ("2026-11-02") merely
    contain digits, and averaging them would be arithmetic over the wrong
    thing.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1].strip()
    m = _NUM_VALUE_RE.match(text)
    if not m:
        return None
    got = _decimal(m.group("num"))
    if got is None:
        return None
    if "-" in ((m.group("s1") or "") + (m.group("s2") or "")
               + (m.group("s3") or "")):
        negative = not negative
    return -got if negative else got


def _decimal(body):
    """A number body as a float, reading the separators by their position.

    With both a comma and a dot the last one is the decimal separator
    ("1,234.50", "1.234,50"); a lone comma with two digits after it is a
    decimal comma ("12,50"), and every other comma groups thousands
    ("1,234").
    """
    if "," in body and "." in body:
        if body.rfind(",") > body.rfind("."):
            body = body.replace(".", "").replace(",", ".")
        else:
            body = body.replace(",", "")
    elif "," in body:
        head, _, tail = body.rpartition(",")
        if head and "," not in head and len(tail) == 2:
            body = head + "." + tail
        else:
            body = body.replace(",", "")
    try:
        return float(body)
    except ValueError:
        return None


def _num(amount):
    """A money figure with thousands separators, two decimals."""
    return "{:,.2f}".format(amount)


def _md_cell(value):
    """One markdown table cell: a pipe or a newline would break the row."""
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _month_label(value):
    """The YYYY-MM of a date cell, or the cell as written when it is not ISO.

    Slicing every value to seven characters turned "01/11/2026" into
    "01/11/2", a month nobody can read.
    """
    text = str(value or "").strip()
    m = re.match(r"(\d{4})-(\d{2})", text)
    return "-".join(m.groups()) if m else (text or "(none)")


def _year_month(value):
    """(year, month) from a date cell, or None.

    ISO dates are trusted first, then the unambiguous written forms
    (2026/11/01, 12 Nov 2026, Nov 12, 2026, 20261101). "01/11/2026" stays
    unplaced: it is day-first in one country and month-first in another, so
    a slash date is only read when one number is above 12 and settles it.
    Unplaced rows are counted and said, not silently dropped.
    """
    day = _day_date(value)
    return (day.year, day.month) if day else None


_MONTH_NAMES = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11,
                "dec": 12}


def _month_number(word):
    """1-12 for a month name or abbreviation, else None."""
    return _MONTH_NAMES.get(str(word or "").strip().lower()[:3])


def _day_date(value):
    """A calendar date from a cell, or None when it is absent or ambiguous.

    One reader for every date the tools see (periods, due dates, "as of"),
    so a date is never placed by one rule in a quarter and another rule in
    an overdue count.
    """
    text = str(value or "").strip()
    if not text:
        return None
    year = month = day = None
    m = re.match(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if m:
        year, month, day = (int(x) for x in m.groups())
    if year is None:
        m = re.match(r"(\d{4})(\d{2})(\d{2})(?!\d)", text)
        if m:
            year, month, day = (int(x) for x in m.groups())
    if year is None:
        m = re.match(r"(\d{1,2})[\s-]+([A-Za-z]{3,9})\.?[\s,-]+(\d{4})",
                     text)
        if m:
            day, month, year = (int(m.group(1)),
                                _month_number(m.group(2)),
                                int(m.group(3)))
    if year is None:
        m = re.match(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})", text)
        if m:
            month, day, year = (_month_number(m.group(1)),
                                int(m.group(2)), int(m.group(3)))
    if year is None:
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)", text)
        if m:
            a, b, y = (int(x) for x in m.groups())
            # day-first or month-first? only a number above 12 decides it;
            # with both at most 12 the reading would be a guess.
            if a > 12 and b <= 12:
                day, month, year = a, b, y
            elif b > 12 and a <= 12:
                day, month, year = b, a, y
    if month is None or year is None or day is None:
        return None
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


_DATE_IN_TEXT = (r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
                 r"|\d{1,2}[\s-]+[A-Za-z]{3,9}\.?[\s,-]+\d{4}"
                 r"|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})")


def _as_of_date(question):
    """The reference day for an overdue count: "as of <date>", else today."""
    m = re.search(r"\bas\s+of\s+" + _DATE_IN_TEXT, question or "", re.I)
    if m:
        day = _day_date(m.group(1))
        if day:
            return day
    return datetime.date.today()


def _period_label(value, word):
    """The period a date cell falls in: "2026-Q3", "2026" or "2026-07"."""
    ym = _year_month(value)
    if ym is None:
        return None
    year, month = ym
    if word == "year":
        return str(year)
    if word == "quarter":
        return "%d-Q%d" % (year, (month - 1) // 3 + 1)
    return "%d-%02d" % (year, month)


def _sort_request(headers, numeric, question):
    """An explicit sort the owner asked for: ("alpha"|"metric", column)."""
    q = (question or "").lower()
    if re.search(r"\balphabetical(?:ly)?\b", q):
        return "alpha", 0
    m = re.search(r"\bsort(?:ed)?\s+by\s+([a-z][a-z ]{0,24})", q)
    if not m:
        return None
    said = m.group(1).strip()
    for i, h in enumerate(headers):
        hl = str(h).lower()
        if hl and re.search(r"\b%s\b" % re.escape(hl), said):
            return ("metric" if i in numeric else "alpha"), i
    return None


def _ordered_rows(headers, rows, numeric, question="", primary=None):
    """Rows in a meaningful order: the primary metric highest first.

    The owner's complaint was a table "ordered" by currency, where the
    biggest figure could be anywhere. An explicit "sort by X" or
    "alphabetical" wins; a month/date column is chronological; otherwise
    the first numeric column ranks descending, and equal values keep a
    stable tie-break on the remaining text columns (currency first).
    `primary` names the ranking column when a computed one (a converted
    value) is the point of the table rather than the first number.
    """
    numeric = set(numeric)
    text_cols = [i for i in range(len(headers)) if i not in numeric]

    def num(row, i):
        v = _number(row[i])
        return v if v is not None else float("-inf")

    req = _sort_request(headers, numeric, question)
    if req:
        kind, col = req
        if kind == "alpha":
            return sorted(rows, key=lambda r: (str(r[col]).lower(),
                          ) + tuple(str(r[i]).lower() for i in text_cols))
        return sorted(rows, key=lambda r: (-num(r, col),
                      ) + tuple(str(r[i]).lower() for i in text_cols))
    date_col = next((i for i, h in enumerate(headers)
                     if re.search(r"\b(?:month|date|year|day|period)\b",
                                  str(h), re.I)), None)
    if date_col is not None and date_col not in numeric:
        return sorted(rows, key=lambda r: (str(r[date_col]),
                      ) + tuple(-num(r, i) for i in sorted(numeric))
                      + tuple(str(r[i]).lower() for i in text_cols
                              if i != date_col))
    if primary is None:
        primary = next(iter(sorted(numeric)), None)
    if primary is None:
        return sorted(rows, key=lambda r: tuple(str(c).lower() for c in r))
    return sorted(rows, key=lambda r: (-num(r, primary),
                  ) + tuple(str(r[i]).lower() for i in text_cols)
                  + tuple(-num(r, i) for i in sorted(numeric)
                          if i != primary))


def _md_table(headers, rows, numeric=(), question="", preserve=False,
              primary=None):
    """A markdown table; the columns in `numeric` are right-aligned.

    Rows are ordered by their primary metric unless `preserve` says the
    builder already ranked them (a per-currency ranking keeps its blocks).
    """
    if not preserve:
        rows = _ordered_rows(headers, rows, set(numeric), question, primary)
    out = ["| " + " | ".join(_md_cell(h) for h in headers) + " |",
           "|" + "|".join("---:" if i in numeric else "---"
                          for i in range(len(headers))) + "|"]
    for row in rows:
        out.append("| " + " | ".join(_md_cell(c) for c in row) + " |")
    return "\n".join(out)


def _per_currency(rows, currency, amount):
    """{currency: [amount, ...]} for every record the amount is defined on."""
    per = {}
    for row in rows:
        value = amount(row)
        if value is None:
            continue
        per.setdefault(currency(row), []).append(value)
    return per


def _xml_local(tag):
    """A tag or attribute name without its XML namespace."""
    tag = str(tag)
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_row(el):
    """One record's fields: attributes and child tags, nested as parent.child."""
    row = {}
    for key, val in el.attrib.items():
        val = str(val or "").strip()
        if val:
            row[_xml_local(key)] = val
    for ch in el:
        if not isinstance(ch.tag, str):
            continue
        tag = _xml_local(ch.tag)
        if len(ch):
            for g in ch.iter():
                if isinstance(g.tag, str) and (g.text or "").strip():
                    row["%s.%s" % (tag, _xml_local(g.tag))] = g.text.strip()
        else:
            row[tag] = (ch.text or "").strip()
    return row


def _xml_shape(path, limits, budget):
    """One streaming pass: root name, direct-child tag counts, root row.

    Returns (root_tag, order, counts, all_leaf, root_row). The pass clears
    every subtree as soon as it can no longer matter, so a document with a
    huge non-record branch costs one branch, not the whole tree.
    """
    root_tag = ""
    counts, order = {}, []
    root_attrs, child_row = {}, {}
    all_leaf = True
    direct_has_kids = False
    depth = 0
    # keep only the root and the open path: a cleared element left in its
    # parent's child list is still memory, so ended subtrees are detached
    for event, elem in iterparse_bounded(path, limits, budget=budget,
                                        keep=lambda el, d, recs: d <= 1,
                                        prune=lambda el, d: d > 1):
        if event == "start":
            depth += 1
            if depth == 1:
                root_tag = _xml_local(elem.tag)
                root_attrs = dict(elem.attrib)
            elif depth == 2:
                direct_has_kids = False
            elif depth == 3:
                direct_has_kids = True
            continue
        if depth == 2:
            tag = elem.tag
            if tag not in counts:
                counts[tag] = 0
                order.append(tag)
            counts[tag] += 1
            if direct_has_kids or len(elem):
                all_leaf = False
            else:
                child_row[_xml_local(tag)] = (elem.text or "").strip()
        depth -= 1
    root_row = {}
    for key, val in root_attrs.items():
        val = str(val or "").strip()
        if val:
            root_row[_xml_local(key)] = val
    root_row.update(child_row)
    return root_tag, order, counts, all_leaf, root_row


def _xml_rows(path, record_key, limits, budget):
    """Second streaming pass: every <record_key> row, in document order.

    A record's end event fires before its ancestors', but ET's
    root.iter() reported the outer record first: rows are collected with the
    start-order number of their element and sorted at the end.
    """
    pending = []
    open_records = 0
    order = 0
    open_order = []
    # keep a record's subtree while an outer record still needs to flatten
    # it; anything else is detached once its end event has been handled
    for event, elem in iterparse_bounded(
            path, limits, budget=budget,
            keep=lambda el, d, recs: recs > 0 or el.tag == record_key,
            record_tag=record_key,
            prune=lambda el, d: open_records <= 0):
        if event == "start":
            if elem.tag == record_key:
                open_records += 1
                order += 1
                open_order.append(order)
            continue
        if elem.tag == record_key:
            open_records -= 1
            seq = open_order.pop()
            row = _xml_row(elem)
            if row:
                pending.append((seq, row))
    pending.sort(key=lambda item: item[0])
    rows = [row for _seq, row in pending]
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    return rows, fields


def _xml_records(path):
    """-> (root, record_tag, rows, fields) for an XML data file.

    The record element is the most repeated child of the root, so
    <orders><order>...</order>...</orders> reads as eight order rows with the
    child tags as fields. Namespaces are dropped from the names (a document
    under xmlns="..." still holds <order> rows with <unit_price> fields),
    attributes count as fields, and a root whose children are all leaves is
    itself the one record. Raises on malformed XML: the caller reports that
    instead of pretending the file held no records.

    The document is read with bounded streaming (tools/xml_bounds): size,
    depth, element count, entity expansion and elapsed time are capped, and
    non-record subtrees are cleared as they end instead of being kept.
    """
    limits = XmlLimits()
    budget = XmlBudget(limits)
    root_tag, order, counts, all_leaf, root_row = _xml_shape(
        path, limits, budget)
    if not counts:
        return root_tag, "", [], []
    record_key, best = "", 0
    for tag in order:
        if counts[tag] > best:
            best, record_key = counts[tag], tag
    if best <= 1 and all_leaf:
        return (root_tag, root_tag, [root_row] if root_row else [],
                list(root_row))
    rows, fields = _xml_rows(path, record_key, limits, budget)
    return root_tag, _xml_local(record_key), rows, fields


def _xml_summary(name, root, record_tag, rows, fields):
    if not rows:
        return ("%s is an XML document <%s> with no repeated records."
                % (name, root))
    head = ("%s holds %d <%s> record%s under <%s>, with fields: %s."
            % (name, len(rows), record_tag, "" if len(rows) == 1 else "s",
               root, ", ".join(fields)))
    first = rows[0]
    shown = ", ".join("%s=%s" % (k, first[k]) for k in fields
                      if first.get(k))[:400]
    return head + "\nFirst record: " + shown + "."


def _avg_target(question, rows, fields):
    """What "average" refers to in this data file: (label, row -> value).

    An explicitly named field wins. "Average sale" is the average order
    value (quantity x unit_price), not the average price of one unit: a sale
    is the whole order. A bare average over a file with exactly one numeric
    field uses that field.
    """
    q = re.sub(r"[_\-]+", " ", (question or "").lower())
    q = re.sub(r"\b(?:averages|avgs|means)\b", "average", q)
    named = [(f, f.lower().replace("_", " ")) for f in fields]
    hits = [(f, label) for f, label in named
            if label and re.search(r"\b%s\b" % re.escape(label), q)
            # a named column is only a target when it holds numbers: "average
            # per country" names country, and averaging a text column would
            # silently produce nothing
            and any(_number(row.get(f)) is not None for row in rows)]
    if hits:
        f, label = max(hits, key=lambda pair: len(pair[1]))
        return label, lambda row, f=f: _number(row.get(f))

    qty, price, price_is_unit = _value_fields(fields)

    def order_value(row):
        a, b = (_number(row.get(qty)) if qty else None,
                _number(row.get(price)) if price else None)
        if b is None:
            return None
        if price_is_unit and a is not None:
            return a * b
        return b

    if re.search(r"\b(?:sale|sales|order value|revenue|order total|"
                 r"ticket|basket)\b", q):
        if qty and price:
            return "order value (quantity x unit_price)", order_value
        if price:
            return "unit price", lambda row: _number(row.get(price))
    if re.search(r"\b(?:price|cost|rate|unit)\b", q) and price:
        return "unit price", lambda row: _number(row.get(price))
    if re.search(r"\b(?:quantity|units|items)\b", q) and qty:
        return "quantity", lambda row: _number(row.get(qty))
    # a bare "average?" with nothing else named: the order value is the one
    # figure the file can give without inventing a subject
    filler = {"what", "which", "is", "are", "was", "were", "the", "a", "an",
              "of", "in", "from", "for", "on", "at", "to", "me", "my",
              "average", "mean", "avg", "value", "values", "number",
              "record", "records", "data", "file", "files", "order",
              "orders", "please", "over", "all", "per"}
    rest = [w for w in re.findall(r"[a-z0-9]+", q) if w not in filler]
    if qty and price and not rest:
        return "order value (quantity x unit_price)", order_value
    numeric = [f for f in fields
               if any(_number(row.get(f)) is not None for row in rows)]
    # an id is a number, not a measure: "average per country" over
    # id, amount, country means the amount, not a refusal between two
    if len(numeric) > 1:
        measures = [f for f in numeric
                    if f.lower() not in ("id", "rowid", "index")
                    and not f.lower().endswith("_id")]
        if measures:
            numeric = measures
    # A question that names a subject this file has no number for is a
    # refusal, not an invitation to average whichever column is numeric:
    # "average sales" over a file with only quantity is not average quantity.
    if len(numeric) == 1 and (
            not rest or all(
                w in " ".join(fields).lower()
                for w in rest)):
        return (numeric[0].replace("_", " "),
                lambda row, f=numeric[0]: _number(row.get(f)))
    return None


def _average_table(rows, fields, question, dims=None):
    """The average as a table, or None when the question names no field this
    file can average.

    Currencies stay apart. A named dimension the file holds ("average sales
    by region") splits each currency's average by that dimension instead of
    answering a per-currency average the question did not ask for.
    """
    target = _avg_target(question, rows, fields)
    if target is None:
        return None
    label, value_of = target
    extra = [(w, f) for w, f in (dims or [])
             if f and w not in ("currency", "curr")]
    label_of = [_dim_label_of(w, f) for w, f in extra]
    currency_field = next((f for f in fields
                           if f.lower() in ("currency", "curr")), None)
    groups = {}
    for row in rows:
        value = value_of(row)
        if value is None:
            continue
        cur = ((row.get(currency_field) or "").strip().upper()
               if currency_field else "")
        key = (cur,) + tuple(fn(row) for fn in label_of)
        groups.setdefault(key, []).append(value)
    if not groups:
        return None
    note = "Averaged: %s, the mean of the per-record values." % label
    currencies = {key[0] for key in groups}
    if len(currencies) > 1:
        note += (" Currencies are reported separately and never added "
                 "together, so there is no single combined average.")
    elif next(iter(currencies)):
        note += " All records are in %s." % next(iter(currencies))
    if extra:
        note += (" Grouped by %s; the average is per group."
                 % " and ".join(w for w, _f in extra))
    avg_col = 1 + len(extra)
    return {"title": "Average %s" % label,
            "headers": (["Currency"] + [w.title() for w, _f in extra]
                        + ["Average %s" % label, "Orders"]),
            "rows": [[key[0] or "(none)"] + list(key[1:])
                     + [_num(sum(vals) / len(vals)), len(vals)]
                     for key, vals in sorted(groups.items())],
            "numeric": (avg_col, avg_col + 1), "note": note}


def _csv_records(path):
    """-> (stem, "row", rows, fields, issues) for a CSV data file.

    The encoding strips a UTF-8 BOM (Excel writes one, and it would otherwise
    become part of the first column's name), and the delimiter is sniffed from
    the header so a semicolon- or tab-separated export reads as columns
    instead of one long name. Ragged rows are counted and reported: the
    extra values are dropped by the reader, and saying so is the difference
    between a total over the file and a total over part of it.
    """
    import csv
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
            # Only the delimiter is taken from the sniff: a header line rarely
            # carries quoted cells, so the sniffer cannot judge quoting and
            # would otherwise leave the outer quotes inside the values.
            reader = csv.DictReader(fh, delimiter=dialect.delimiter)
        except csv.Error:
            reader = csv.DictReader(fh)
        # read the header while the file is open: after the with block an
        # unread empty file would raise "I/O operation on closed file"
        header = list(reader.fieldnames or [])
        rows, short, long = [], 0, 0
        for raw in reader:
            row = {}
            if None in raw:
                long += 1
            if any(v is None for k, v in raw.items() if k is not None):
                short += 1
            for k, v in raw.items():
                if k is None:
                    continue
                row[str(k).strip()] = ("" if v is None else str(v)).strip()
            if row:
                rows.append(row)
    # the header is a field even when no record follows it: an empty table
    # still has columns, and an export of it should say which
    fields = []
    for key in header:
        key = str(key or "").strip()
        if key and key not in fields:
            fields.append(key)
    for row in rows:
        for key in row:
            if key and key not in fields:
                fields.append(key)
    stem = os.path.splitext(os.path.basename(path))[0]
    issues = []
    if long:
        issues.append("%d row%s had more values than the header, so the "
                      "extra values were dropped."
                      % (long, "" if long == 1 else "s"))
    if short:
        issues.append("%d row%s had fewer values than the header, so the "
                      "missing cells are empty."
                      % (short, "" if short == 1 else "s"))
    dupes = [h for h in dict.fromkeys(header)
             if header.count(h) > 1]
    if dupes:
        issues.append("The header repeats %s; only the last column of each "
                      "name is kept." % ", ".join(dupes))
    return stem, "row", rows, fields, issues


def _data_records(path):
    """Records from an uploaded data file: XML, CSV, JSON or a text table.

    -> (stem, record_tag, rows, fields, issues); issues are the parse
    problems worth saying out loud (ragged CSV rows), never silently lost.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        return _csv_records(path)
    if ext == ".json":
        return _json_records(path)
    if ext in _TEXT_DATA_EXT:
        return _text_records(path)
    root, record_tag, rows, fields = _xml_records(path)
    return root, record_tag, rows, fields, []


_TEXT_DATA_EXT = (".txt", ".md", ".markdown")


def _md_row(line):
    """The cells of one Markdown table line, unescaping \\| inside a cell."""
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.replace("\\|", "|").strip()
            for c in re.split(r"(?<!\\)\|", line)]


def _md_table_records(text):
    """(header, rows) of the largest Markdown pipe table, or None."""
    lines = text.splitlines()
    best = None
    i = 0
    while i + 1 < len(lines):
        head, rule = lines[i].strip(), lines[i + 1].strip()
        if "|" in head and re.match(r"^\|?\s*:?-{2,}", rule):
            header = _md_row(head)
            body, j = [], i + 2
            while j < len(lines):
                line = lines[j].strip()
                if not line or "|" not in line:
                    break
                cells = _md_row(line)
                cells += [""] * (len(header) - len(cells))
                body.append(dict(zip(header, cells[:len(header)])))
                j += 1
            if body and (best is None or len(body) > len(best[1])):
                best = (header, body)
            i = j
        else:
            i += 1
    return best


_KV_LINE_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9 _/.-]{0,40}?)\s*:\s*(.+?)\s*$")


def _kv_records(text, stem):
    """Records from "Label: value" blocks (a plain-text invoice), or None.

    A block separated by blank lines is one record: a single invoice is one
    record, and a file of invoices separated by blank lines is many. Two
    labelled lines are the floor for a record, so ordinary prose with one
    colon is not read as data.
    """
    rows = []
    for block in re.split(r"\n\s*\n", text.strip()):
        row = {}
        for line in block.splitlines():
            m = _KV_LINE_RE.match(line)
            if not m:
                continue
            key = m.group(1).strip().lower().replace(" ", "_")
            row.setdefault(key, m.group(2))
        # a figure somewhere is what makes labelled lines data rather than
        # prose that happens to use a colon
        if len(row) >= 2 and any(re.search(r"\d", v) for v in row.values()):
            rows.append(row)
    if not rows:
        return None
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    return stem, "record", rows, fields, []


def _text_records(path):
    """Records from a .txt/.md file that holds a table or labelled figures.

    Markdown is tried as a pipe table first, then as labelled figures. A
    .txt file is a delimited table when its first line looks like a header,
    else labelled figures. Raises ValueError when the text is prose, so the
    caller can fall back to reading it as a document instead of pretending
    it is data.
    """
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        text = fh.read()
    stem = os.path.splitext(os.path.basename(path))[0]
    ext = os.path.splitext(path)[1].lower()
    if ext in (".md", ".markdown"):
        table = _md_table_records(text)
        if table:
            header, rows = table
            return stem, "row", rows, header, []
        got = _kv_records(text, stem)
        if got:
            return got
        raise ValueError("holds no Markdown table or labelled figures")
    lines = [line for line in text.splitlines() if line.strip()]
    first = lines[0] if lines else ""
    delim = next((d for d in ",;\t|" if first.count(d)), "")
    if delim:
        # a header and its rows must agree on the column count: prose with
        # one comma in its first line is not a table. The header must also
        # name every column once: "Dear Acme," followed by one prose line
        # splits into the same two cells as a real table, and the empty
        # second header is what tells the two apart.
        import csv
        probe = list(csv.reader(lines[:5], delimiter=delim))
        widths = {len(row) for row in probe if row}
        header = probe[0] if probe else []
        labels = [cell.strip().lower() for cell in header]
        if (len(probe) >= 2 and len(widths) == 1
                and next(iter(widths)) >= 2
                and all(labels)
                and len(set(labels)) == len(labels)):
            return _csv_records(path)
    got = _kv_records(text, stem)
    if got:
        return got
    raise ValueError("holds no delimited table or labelled figures")


def _is_data_file(path):
    """Whether a file can be read as records (text only when it holds data)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in DOCS_DATA_EXT:
        return True
    if ext not in _TEXT_DATA_EXT or not os.path.isfile(path):
        return False
    try:
        _text_records(path)
        return True
    except Exception:
        return False


def _json_records(path):
    """-> (stem, "record", rows, fields) for a JSON data file.

    A top-level list of objects is the record set; an object holding one
    list ({"orders": [...]}) uses that list, so an API export reads as
    records instead of one wide row. A nested object or list stays in its
    cell as compact JSON rather than being dropped.
    """
    import json
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        obj = json.load(fh)
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        lists = [v for v in obj.values() if isinstance(v, list)]
        items = max(lists, key=len) if lists else [obj]
    else:
        items = [obj]
    rows = []
    for item in items:
        if isinstance(item, dict):
            row = {}
            for key, value in item.items():
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False,
                                       separators=(",", ":"))
                row[str(key)] = "" if value is None else str(value)
            rows.append(row)
        else:
            rows.append({"value": "" if item is None else str(item)})
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    return (os.path.splitext(os.path.basename(path))[0], "record", rows,
            fields, [])


def _field_name(fields, *names):
    """The first field whose underscored/dashed name is one of names."""
    wanted = {n.lower().replace("_", " ") for n in names}
    for f in fields:
        if f.lower().replace("_", " ").strip() in wanted:
            return f
    return None


def _value_fields(fields):
    """-> (quantity, price, price_is_per_unit) for a data file.

    A per-unit price and a line amount are different figures: with both
    columns present, multiplying quantity by the line amount counts the
    money twice ("2 x 500" for a 500 line), so unit_price wins and amount is
    only read as the line total it is. An explicit price column outranks a
    bare "amount", which an export often uses for the whole line.
    """
    qty = _field_name(fields, "quantity", "qty", "units", "count")
    unit = _field_name(fields, "unit_price", "unit price", "price", "cost")
    if unit:
        return qty, unit, True
    line = _field_name(fields, "amount", "line_total", "line total",
                       "total", "extended_price", "extended price")
    if line:
        return qty, line, False
    return qty, None, True


def _rate_or_amount(values):
    """How to read a discount/tax column: "rate" or "amount".

    A column whose every value is at most 1 is a rate (0.05 = 5%); a column
    with a value above 1 is money (a 5.00 tax on a small order). The whole
    column is judged at once so a single 0.5 rate cannot flip the reading of
    a column that is otherwise money.
    """
    if not values:
        return None
    return "rate" if all(abs(v) <= 1 for v in values) else "amount"


_DATE_FIELD_NAMES = ("ordered_at", "order_date", "invoice_date",
                     "created_at", "date", "period", "day")
_GROUP_DIM_WORDS = {"customer", "client", "product", "item", "month",
                    "quarter", "year", "region", "country", "category",
                    "currency", "seller", "salesperson", "rep", "channel",
                    "segment", "status", "city", "state", "department",
                    "employee", "supplier", "vendor", "source"}

# "average price per item" names the unit one average is measured over;
# "average sales by item" (or "per region") asks for a breakdown. These
# words after "per" are read the first way unless a "by" says otherwise.
_AVERAGE_UNIT_WORDS = {"item", "items", "unit", "units", "order", "orders",
                       "record", "records", "row", "rows", "line", "lines",
                       "transaction", "transactions", "invoice", "invoices",
                       "entry", "entries"}


def _dim_field(fields, word):
    """The column a group-by word names, or None.

    A time word ("month", "quarter", "year") is the date column; the
    customer/product/currency roles keep their synonyms; anything else is
    matched against the file's own field names, so "by region" works on a
    file that has a region column.
    """
    word = (word or "").strip().lower()
    if not word:
        return None
    if word in ("month", "quarter", "year", "period", "date", "day"):
        return _field_name(fields, *_DATE_FIELD_NAMES)
    if word in ("customer", "client", "buyer"):
        return _field_name(fields, "customer", "client", "buyer")
    if word in ("product", "item"):
        return _field_name(fields, "product", "item", "sku")
    if word in ("currency", "curr"):
        return _field_name(fields, "currency", "curr")
    return _field_name(fields, word)


_GROUP_WORD_RE = (
    r"\b(?:by|per|for\s+each|group(?:ed)?\s+by)\s+"
    r"([a-z][a-z_ ]{0,24}?)"
    r"(?=\?|$|[,;]|\s+and\s+|\s+in\s+|\s+for\s+|\s+as\s+|\s+with\s+)")


def _group_words(question):
    """Every dimension word in "by X and Y" / "per X", in the order asked.

    One "by" used to be all a question could name, so "revenue by region and
    product" quietly answered only the first half. Each word is kept once.
    """
    q = question or ""
    words = []
    for m in re.finditer(_GROUP_WORD_RE, q):
        word = re.split(r"\s+", m.group(1).strip())[0]
        if word and word not in words:
            words.append(word)
        # one "by" can govern a list: "by region and product", "by region,
        # product". The extra words are only used when the data has them.
        rest = q[m.end():]
        while True:
            more = re.match(r"^\s*(?:,\s*|\s+and\s+)"
                            r"([a-z][a-z_]{1,20})\b", rest)
            if not more:
                break
            word = more.group(1)
            if word not in words:
                words.append(word)
            rest = rest[more.end():]
    return words


def _group_word(question):
    """The first dimension word in "by X" / "per X" / "for each X", or None."""
    words = _group_words(question)
    return words[0] if words else None


def _dim_label_of(word, field):
    """row -> the cell for one grouping dimension (periods read as periods)."""
    if word in ("month", "quarter", "year", "period", "date", "day"):
        return lambda row, d=field, w=word: (
            _period_label(row.get(d), w) or _month_label(row.get(d)))
    return lambda row, d=field: (row.get(d) or "(none)").strip()


def _record_noun(record_tag, n):
    kind = record_tag or "record"
    base = "record" if kind in ("", "record", "row") else "%s record" % kind
    return base if n == 1 else base + "s"


def _record_line(row, fields, limit=10):
    return ", ".join("%s=%s" % (f, row[f]) for f in fields
                     if row.get(f))[:600]


def _data_summary(name, record_tag, rows, fields):
    if not rows:
        return "%s holds no records." % name
    return ("%s holds %d %s with fields: %s.\nFirst record: %s"
            % (name, len(rows), _record_noun(record_tag, len(rows)),
               ", ".join(fields), _record_line(rows[0], fields, 6)))
