"""Data-driven charts: structured data in, an aggregated Mermaid chart out.

One pipeline, three stages:

  load       a dataset from inline CSV/TSV/JSON/XML, a JSON row list, an
             owner-scoped file, or a read-only query over one of the owner's
             connected databases (``DatabaseLayer`` authorises the path and
             opens sqlite ``mode=ro``).
  aggregate  group by a dimension or a time bucket, fold a measure with
             sum/count/mean/min/max/median, pivot an optional series, sort,
             limit (an "Other" row for additive folds), and keep the counts a
             caller needs to see what was skipped.
  chart      choose bar/line/pie/table, render Mermaid, validate the syntax,
             and fall back honestly (a pie with negatives becomes a bar,
             anything that will not validate becomes a labelled table).

Values are formatted once, in :func:`format_value`, for the table and the
axis title. xychart data labels are Mermaid's own rendering of the numeric
values, turned on by the ``xyChart`` init directive; a viewer that does not
know the directive draws the chart without labels instead of wrong ones.

The Mermaid subset is deliberate: ``xychart-beta`` for bar/line and ``pie``
for parts of a whole.  Both are parsed by Mermaid itself; the validator here
re-implements the grammar of exactly those two so a malformed chart is caught
without a browser or a network.
"""
import csv
import datetime
import io
import json
import math
import os
import re
import sqlite3
import statistics
import time
import urllib.parse
import xml.etree.ElementTree as ET

# A tool call is not an upload: inline data is bounded well below the MCP
# line limit so one chart cannot hold the process's memory.
MAX_INLINE = 8 * 1024 * 1024
MAX_ROWS = 200_000
MAX_POINTS = 60          # more than this and a line chart stops being readable
PIE_MAX = 8
MAX_COLUMNS = 200
MAX_SQL_ROWS = 50_000
MAX_LABEL = 80

MISSING = frozenset({"", "-", "--", "na", "n/a", "null", "none", "nan",
                     "nil", "undefined"})

AGGREGATES = ("sum", "count", "mean", "avg", "min", "max", "median")
BUCKETS = ("day", "week", "month", "quarter", "year")
SORTS = ("label", "value", "value_desc", "value_asc")

class ChartError(ValueError):
    """A request that cannot be honoured, with the reason in the message."""


# ---------------------------------------------------------------------------
# values
# ---------------------------------------------------------------------------

_CURRENCY_CHARS = "$€£¥₹₽₩"


def to_number(value):
    """A finite float from a cell, or None when the cell is not a number.

    Handles the shapes real exports carry: thousands separators, a currency
    symbol, a trailing percent, accounting parentheses for negatives, and
    the usual missing markers.  A value that parses partly is not a number
    (``"12 apples"`` stays None) - silently reading 12 would corrupt a total.
    """
    if value is None or isinstance(value, bool):
        return None if value is None else float(value)
    if isinstance(value, (int, float)):
        out = float(value)
        return out if math.isfinite(out) else None
    if isinstance(value, bytes):
        try:
            value = value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    text = str(value).strip().replace("\u2212", "-")
    if text.lower() in MISSING:
        return None
    neg = False
    if text.startswith("(") and text.endswith(")"):
        neg, text = True, text[1:-1].strip()
    sign = ""
    if text and text[0] in "+-":
        sign, text = text[0], text[1:].strip()
    pct = text.endswith("%")
    if pct:
        text = text[:-1].strip()
    if text and text[0] in _CURRENCY_CHARS:
        text = text[1:].strip()
    if text[:3].upper() in ("USD", "EUR", "GBP", "JPY", "ARS", "BRL", "CLP",
                           "MXN", "CAD", "AUD", "CHF", "INR", "CNY", "UYU",
                           "PEN", "COP"):
        text = text[3:].strip()
    if text and text[0] in "+-":              # "-$5" kept the sign inside
        if sign:
            return None
        sign, text = text[0], text[1:].strip()
    # Both separators present: the rightmost one is the decimal separator and
    # the other groups thousands ("1,234.56" and "1.234,56" both read right).
    if "." in text and "," in text:
        decimal = "." if text.rfind(".") > text.rfind(",") else ","
        grouping = "," if decimal == "." else "."
        text = text.replace(grouping, "")
        if decimal == ",":
            text = text.replace(",", ".")
    text = text.replace(",", "").replace("_", "").replace(" ", "")
    if not text or not re.fullmatch(r"[+-]?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?",
                                    text):
        return None
    try:
        out = float(text)
    except ValueError:
        return None
    if not math.isfinite(out):
        return None
    return -out if (neg or sign == "-") else out


_DATE_RES = (
    re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})"),
    re.compile(r"^(\d{4})/(\d{1,2})/(\d{1,2})"),
    re.compile(r"^(\d{4})-(\d{1,2})$"),
)


def to_date(value):
    """A date for an ISO-ish cell (YYYY-MM-DD, YYYY/MM/DD, YYYY-MM)."""
    if isinstance(value, (datetime.date, datetime.datetime)):
        return value if isinstance(value, datetime.date) else value.date()
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for rx in _DATE_RES:
        m = rx.match(text)
        if not m:
            continue
        parts = [int(g) for g in m.groups()]
        try:
            if len(parts) == 2:
                return datetime.date(parts[0], parts[1], 1)
            return datetime.date(parts[0], parts[1], parts[2])
        except ValueError:
            return None
    # Day-first and month-first exports both look like 03/04/2026. Only the
    # unambiguous ones are dates; the rest stay text rather than being
    # silently read the wrong way round.
    m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", text)
    if m:
        a, b, year = (int(g) for g in m.groups())
        if a > 12 and b <= 12:
            day, month = a, b
        elif b > 12 and a <= 12:
            month, day = a, b
        else:
            return None
        try:
            return datetime.date(year, month, day)
        except ValueError:
            return None
    return None


def _looks_date_column(rows, column):
    seen = 0
    for row in rows[:200]:
        value = row.get(column)
        if value in (None, ""):
            continue
        seen += 1
        if to_date(value) is None:
            return False
    return seen > 0


def bucket_date(value, bucket):
    """The bucket label for a date cell, or None when it does not parse.

    Labels are ISO-shaped so plain lexicographic order is chronological
    (``2026-01 < 2026-Q2 < 2026 < 2027`` is only true within one bucket kind,
    which is why one chart always uses one kind).
    """
    day = to_date(value)
    if day is None:
        return None
    bucket = (bucket or "month").lower()
    if bucket == "day":
        return day.isoformat()
    if bucket == "week":
        iso = day.isocalendar()
        return "%04d-W%02d" % (iso[0], iso[1])
    if bucket == "month":
        return "%04d-%02d" % (day.year, day.month)
    if bucket == "quarter":
        return "%04d-Q%d" % (day.year, (day.month - 1) // 3 + 1)
    if bucket == "year":
        return "%04d" % day.year
    raise ChartError("unknown time bucket %r (use %s)"
                     % (bucket, ", ".join(BUCKETS)))


def _style(unit):
    if not unit:
        return "number"
    text = str(unit).strip()
    if text.endswith("%") or text.lower() in ("percent", "pct"):
        return "percent"
    if text.upper() in ("USD", "EUR", "GBP", "JPY", "ARS", "BRL", "CLP",
                       "MXN", "CAD", "AUD", "CHF", "INR", "CNY", "UYU",
                       "PEN", "COP") or text in _CURRENCY_CHARS:
        return "money"
    if text.lower() in ("count", "counts", "items", "units", "rows",
                        "orders", "records"):
        return "count"
    return "number"


def _keep_nonzero(text, value, suffix=""):
    """Never show a real value as zero: fall back to significant digits."""
    if not value:
        return text
    body = text[:-len(suffix)] if suffix and text.endswith(suffix) else text
    try:
        shown = float(body.replace(",", ""))
    except ValueError:
        return text
    return text if shown else ("%.6g" % value) + suffix


def format_value(value, unit=None, precision=None, style=None):
    """One number, formatted once, for every place it appears."""
    if value is None:
        return "-"
    try:
        value = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(value):
        return "-"
    if value == 0:
        value = 0.0                      # -0.0 is not a different quantity
    style = style or _style(unit)
    if style == "percent":
        p = 1 if precision is None else int(precision)
        return _keep_nonzero(("%." + str(p) + "f%%") % value, value, "%")
    if style == "money":
        p = 2 if precision is None else int(precision)
        return _keep_nonzero(("{:,.%df}" % p).format(value), value)
    if style == "count":
        if value.is_integer():
            return _keep_nonzero("{:,.0f}".format(value), value)
        p = 2 if precision is None else int(precision)
        return _keep_nonzero(("{:,.%df}" % p).format(value), value)
    p = precision
    if p is None:
        if value and abs(value) < 1e-4:
            return "%.6g" % value
        p = 0 if value.is_integer() else 2
    text = ("{:,.%df}" % int(p)).format(value)
    if precision is None and "." in text:
        text = _keep_nonzero(text.rstrip("0").rstrip("."), value)
    return text


def _nice_max(value):
    """A round axis top at or above value (1, 2, 5 x 10**k)."""
    if value is None or not math.isfinite(value) or value <= 0:
        return 1.0
    exp = math.floor(math.log10(value))
    base = 10.0 ** exp
    for step in (1, 2, 5, 10):
        if step * base >= value:
            return step * base
    return 10 * base


# ---------------------------------------------------------------------------
# loading
# ---------------------------------------------------------------------------

def parse_csv(text, delimiter=None):
    """Header row + typed cells from CSV/TSV text (delimiter sniffed)."""
    if not isinstance(text, str):
        raise ChartError("CSV data must be text")
    text = text.lstrip("\ufeff")
    if delimiter is None:
        first = text.splitlines()[0] if text.splitlines() else ""
        counts = {d: first.count(d) for d in (",", ";", "\t", "|")}
        delimiter = max(counts, key=counts.get) if max(counts.values()) else ","
    try:
        reader = csv.reader(io.StringIO(text), delimiter=delimiter)
        rows = [r for r in reader if any(str(c).strip() for c in r)]
    except csv.Error as exc:
        # a pasted cell over the field limit is bad data, not a server error
        raise ChartError("CSV does not parse: %s" % exc)
    if not rows:
        return {"columns": [], "rows": []}
    header = [str(h).strip() or "col%d" % i for i, h in enumerate(rows[0])]
    if len(header) > MAX_COLUMNS:
        raise ChartError("dataset has %d columns (max %d)"
                         % (len(header), MAX_COLUMNS))
    seen = {}
    for i, name in enumerate(header):
        if name in seen:
            seen[name] += 1
            header[i] = "%s_%d" % (name, seen[name])
        else:
            seen[name] = 1
    out = []
    for raw in rows[1:]:
        if len(out) >= MAX_ROWS:
            raise ChartError("dataset has more than %d rows" % MAX_ROWS)
        row = {}
        for i, name in enumerate(header):
            row[name] = raw[i] if i < len(raw) else ""
        out.append(row)
    return {"columns": header, "rows": out}


def parse_json(text):
    """Rows from a JSON array, an object with a row array, or JSON Lines."""
    try:
        obj = json.loads(text)
    except RecursionError:
        raise ChartError("inline JSON is nested too deeply")
    except ValueError:
        obj = None
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if lines:
            try:
                obj = [json.loads(ln) for ln in lines]
            except RecursionError:
                raise ChartError("inline JSON is nested too deeply")
            except ValueError:
                raise ChartError("inline data is neither JSON nor JSON Lines")
    return _json_rows(obj)


def _json_rows(obj):
    if isinstance(obj, list):
        if obj and all(isinstance(x, dict) for x in obj):
            return _rows_from_dicts(obj)
        if obj and all(isinstance(x, list) for x in obj):
            header = ([str(h) for h in obj[0]]
                      if all(isinstance(h, str) for h in obj[0]) else None)
            body = obj[1:] if header else obj
            if header:
                return _rows_from_dicts([dict(zip(header, r)) for r in body])
            width = max((len(r) for r in body), default=0)
            header = ["col%d" % i for i in range(width)]
            return _rows_from_dicts([dict(zip(header, r)) for r in body])
        return _rows_from_dicts([{"value": x} for x in obj])
    if isinstance(obj, dict):
        lists = [(k, v) for k, v in obj.items()
                 if isinstance(v, list) and v
                 and all(isinstance(x, dict) for x in v)]
        if lists:
            key, rows = max(lists, key=lambda kv: len(kv[1]))
            out = [dict(r) for r in rows]
            for k, v in obj.items():
                if k != key and not isinstance(v, (dict, list)):
                    for r in out:
                        r.setdefault(k, v)
            return _rows_from_dicts(out)
        return _rows_from_dicts([obj])
    raise ChartError("JSON data is not a row list")


def _rows_from_dicts(rows):
    for row in rows:
        if not isinstance(row, dict):
            raise ChartError("a row must be an object, not %s"
                             % type(row).__name__)
    columns = []
    for row in rows:
        for key in row:
            if key not in columns:
                columns.append(key)
    if len(columns) > MAX_COLUMNS:
        raise ChartError("dataset has %d columns (max %d)"
                         % (len(columns), MAX_COLUMNS))
    out = []
    for row in rows:
        out.append({c: row.get(c) for c in columns})
    if len(out) > MAX_ROWS:
        raise ChartError("dataset has %d rows (max %d)" % (len(out), MAX_ROWS))
    return {"columns": columns, "rows": out}


def _tag_name(tag):
    return str(tag).split("}")[-1]


def _xml_scalar(el, depth=0):
    if len(el) == 0:
        text = (el.text or "").strip()
        if el.attrib and not text:
            return dict(el.attrib)
        return text
    if depth >= 3:
        return (el.text or "").strip()
    out = {}
    for child in el:
        name = _tag_name(child.tag)
        value = _xml_scalar(child, depth + 1)
        key = name
        n = 2
        while key in out:
            key = "%s_%d" % (name, n)
            n += 1
        out[key] = value
    for k, v in el.attrib.items():
        out.setdefault("@" + k, v)
    return out


def _flatten(prefix, value, out):
    if isinstance(value, dict) and prefix.count(".") < 2:
        for k, v in value.items():
            _flatten("%s.%s" % (prefix, k) if prefix else k, v, out)
    else:
        out[prefix] = (json.dumps(value, sort_keys=True)
                       if isinstance(value, (dict, list)) else value)


def parse_xml(text):
    """Records from an XML document: repeated children become rows.

    ``<orders><order>..</order>..</orders>`` yields one row per ``order``;
    attributes and nested children are flattened to dotted columns.  A
    DOCTYPE/ENTITY declaration is refused instead of expanded: a chart of a
    few rows has no reason to accept an entity bomb.
    """
    head = text[:4096].lower()
    if "<!doctype" in head or "<!entity" in head:
        raise ChartError("XML with a DOCTYPE/ENTITY declaration is refused")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ChartError("XML does not parse: %s" % exc)
    children = list(root)
    records = []
    if children:
        counts = {}
        for child in children:
            counts[_tag_name(child.tag)] = counts.get(
                _tag_name(child.tag), 0) + 1
        tag = max(counts, key=counts.get)
        if counts[tag] >= 2:
            records = [c for c in children if _tag_name(c.tag) == tag]
        else:
            records = [root]
    else:
        records = [root]
    rows = []
    for rec in records:
        flat = {}
        for k, v in rec.attrib.items():
            flat["@" + k] = v
        for child in rec:
            _flatten(_tag_name(child.tag), _xml_scalar(child), flat)
        if not flat:
            flat["value"] = (rec.text or "").strip()
        rows.append(flat)
    return _rows_from_dicts(rows)


def _strip_fence(text):
    """A pasted Markdown fence is packaging around the data, not data."""
    s = text.strip()
    m = re.match(r"^(?:```|~~~)[\w+-]*[ \t]*\r?\n(.*?)(?:\r?\n)?(?:```|~~~)\s*$",
                 s, re.S)
    return m.group(1) if m else text


def parse_inline(text, fmt=None):
    """Detect and parse inline CSV/TSV/JSON/XML text."""
    if not isinstance(text, str) or not text.strip():
        raise ChartError("inline source needs text")
    if len(text.encode("utf-8")) > MAX_INLINE:
        raise ChartError("inline data is larger than %d bytes" % MAX_INLINE)
    text = _strip_fence(text)
    fmt = str(fmt or "").lower().strip()
    stripped = text.lstrip()
    if fmt in ("", "auto"):
        if stripped[:1] in "[{":
            fmt = "json"
        elif stripped.startswith("<"):
            fmt = "xml"
        elif "\t" in text.splitlines()[0]:
            fmt = "tsv"
        else:
            fmt = "csv"
    if fmt in ("csv", "tsv"):
        return parse_csv(text, "\t" if fmt == "tsv" else None)
    if fmt in ("json", "jsonl"):
        return parse_json(text)
    if fmt == "xml":
        return parse_xml(text)
    raise ChartError("unknown inline format %r (csv, tsv, json, jsonl, xml)"
                     % fmt)


def _safe_path(path, root):
    """Resolve a path under root, or refuse the traversal/escape."""
    if not isinstance(path, str) or not path.strip():
        raise ChartError("a file source needs a path")
    root = os.path.realpath(os.path.abspath(root))
    raw = os.path.expanduser(path.strip())
    candidate = raw if os.path.isabs(raw) else os.path.join(root, raw)
    real = os.path.realpath(os.path.abspath(candidate))
    if real != root and not real.startswith(root + os.sep):
        raise PermissionError("path %r is outside this workspace" % path)
    return real


def parse_file(path, fmt=None):
    ext = os.path.splitext(path)[1].lower()
    if fmt is None:
        fmt = {".csv": "csv", ".tsv": "tsv", ".json": "json",
               ".jsonl": "jsonl", ".xml": "xml"}.get(ext)
    with open(path, "rb") as fh:
        raw = fh.read(MAX_INLINE + 1)
    if len(raw) > MAX_INLINE:
        raise ChartError("file is larger than %d bytes" % MAX_INLINE)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ChartError("%s is not UTF-8 text" % os.path.basename(path))
    if fmt is None:
        raise ChartError("cannot tell the format of %s; say csv, tsv, json "
                         "or xml" % os.path.basename(path))
    return parse_inline(text, fmt)


def _sql_error(sql):
    """Why this text is not one read-only SELECT, or None.

    The database connection is already ``mode=ro`` and carries an authorizer;
    this check exists so the caller gets a sentence instead of an sqlite
    error, and so a write buried in a CTE is named before it runs.
    """
    if not isinstance(sql, str) or not sql.strip():
        return "SQL is empty"
    body = _strip_sql_literals(sql)
    if ";" in body.rstrip().rstrip(";"):
        return "only one SQL statement is allowed"
    if not re.match(r"^\s*(select|with)\b", body, re.I):
        return "only SELECT (or WITH ... SELECT) is allowed"
    banned = re.search(
        r"\b(insert|update|delete|replace|drop|alter|create|truncate|attach|"
        r"detach|pragma|vacuum|reindex|analyze|begin|commit|rollback|"
        r"savepoint|release|load_extension)\b", body, re.I)
    if banned:
        return "%s is not allowed in a chart query" % banned.group(0).upper()
    return None


def _strip_sql_literals(sql):
    """SQL with strings and comments blanked, so keywords inside them do not
    count and keywords outside them cannot hide."""
    out = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            while i < n:
                if sql[i] == quote:
                    if i + 1 < n and sql[i + 1] == quote:
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            out.append(" ")
        elif ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            i = n if j < 0 else j
            out.append(" ")
        elif ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            out.append(" ")
        else:
            out.append(ch)
            i += 1
    return "".join(out)


_READ_DENIED = frozenset({
    sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
    sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_INDEX, sqlite3.SQLITE_CREATE_TEMP_TABLE,
    sqlite3.SQLITE_CREATE_TEMP_TRIGGER, sqlite3.SQLITE_CREATE_TEMP_VIEW,
    sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
    sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_INDEX, sqlite3.SQLITE_DROP_TEMP_TABLE,
    sqlite3.SQLITE_DROP_TEMP_TRIGGER, sqlite3.SQLITE_DROP_TEMP_VIEW,
    sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
    sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_REINDEX,
    sqlite3.SQLITE_ANALYZE, sqlite3.SQLITE_ATTACH, sqlite3.SQLITE_DETACH,
    sqlite3.SQLITE_PRAGMA, sqlite3.SQLITE_TRANSACTION,
    sqlite3.SQLITE_SAVEPOINT,
})


def _authorizer(action, arg1, arg2, dbname, trigger):
    if action in _READ_DENIED:
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def _read_connection(path, timeout_ms=2000):
    conn = None
    try:
        conn = sqlite3.connect("file:%s?mode=ro"
                               % urllib.parse.quote(path, safe="/:"),
                               uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only = ON")
    except sqlite3.Error as exc:
        if conn is not None:
            conn.close()
        raise ChartError("%s is not a readable database: %s"
                         % (os.path.basename(path), exc))
    deadline = time.monotonic() + max(1.0, timeout_ms / 1000.0)
    conn.set_progress_handler(
        lambda: 1 if time.monotonic() > deadline else 0, 10_000)
    conn.set_authorizer(_authorizer)
    return conn


def _query_conn(conn, sql, params=(), max_rows=MAX_SQL_ROWS):
    params = tuple(params or ())
    if len(params) > 100 or not all(
            isinstance(p, (str, int, float)) or p is None for p in params):
        raise ChartError("SQL parameters must be at most 100 JSON scalars")
    try:
        cur = conn.execute(sql, params)
        columns = [d[0] for d in (cur.description or ())]
        rows = cur.fetchmany(max_rows + 1)
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            raise ChartError("the query was interrupted (too slow or too "
                             "large for a chart)")
        raise ChartError("SQL failed: %s" % exc)
    except sqlite3.Error as exc:
        raise ChartError("SQL failed: %s" % exc)
    truncated = len(rows) > max_rows
    rows = rows[:max_rows]
    out = []
    for row in rows:
        rec = {}
        for i, col in enumerate(columns):
            value = row[i]
            if isinstance(value, bytes):
                value = value.decode("utf-8", "replace")
            rec[col] = value
        out.append(rec)
    return {"columns": columns, "rows": out, "truncated": truncated}


def load_source(source, data_root=None, databases=None):
    """A dataset from one declared source; paths stay inside the workspace."""
    if not isinstance(source, dict):
        raise ChartError("source must be an object")
    kind = str(source.get("kind") or "inline").lower()
    if kind in ("inline", "text"):
        parsed = parse_inline(source.get("data"), source.get("format"))
        parsed["source"] = {"kind": "inline",
                            "format": source.get("format") or "auto"}
        return parsed
    if kind in ("rows", "records"):
        rows = source.get("rows")
        if not isinstance(rows, list):
            raise ChartError("rows source needs a rows list")
        parsed = _rows_from_dicts(rows)
        parsed["source"] = {"kind": "rows"}
        return parsed
    if kind == "file":
        if data_root is None:
            raise PermissionError("file sources need a workspace root")
        path = _safe_path(source.get("path"), data_root)
        if not os.path.isfile(path):
            raise ChartError("no file at %s" % source.get("path"))
        parsed = parse_file(path, source.get("format"))
        parsed["source"] = {"kind": "file", "name": os.path.basename(path)}
        return parsed
    if kind in ("database", "db", "sqlite"):
        return _load_database(source, data_root, databases)
    raise ChartError("unknown source kind %r (inline, rows, file, database)"
                     % kind)


def _load_database(source, data_root, databases):
    sql = source.get("sql")
    params = source.get("params") or []
    if source.get("table") and not sql:
        table = str(source["table"])
        if not re.fullmatch(r"[A-Za-z0-9_ .@-]{1,128}", table):
            raise ChartError("table name %r has characters a table cannot"
                             % table)
        q = '"' + table.replace('"', '""') + '"'
        sql = "SELECT * FROM %s" % q
    if not sql:
        raise ChartError("a database source needs sql or table")
    problem = _sql_error(sql)
    if problem:
        raise ChartError(problem)
    if databases is not None and source.get("name"):
        name = str(source["name"])
        if name not in databases.names():
            raise PermissionError("database %r is not connected for this "
                                  "workspace" % name)
        path = databases.dbs[name]["path"]
        # The manifest is owner data, not a standing grant: the access policy
        # checks the concrete file again, exactly as it does for db questions.
        ok, note = databases._check(path, "query")
        if not ok:
            raise PermissionError(note or "access denied")
        conn = _read_connection(path)
        try:
            got = _query_conn(conn, sql, params)
        finally:
            conn.close()
    else:
        if data_root is None:
            raise PermissionError("database path sources need a workspace")
        path = _safe_path(source.get("path"), data_root)
        if not os.path.isfile(path):
            raise ChartError("no database at %s" % source.get("path"))
        conn = _read_connection(path)
        try:
            got = _query_conn(conn, sql, params)
        finally:
            conn.close()
    parsed = _rows_from_dicts(got["rows"])
    parsed["source"] = {"kind": "database",
                        "name": source.get("name")
                        or os.path.basename(source.get("path") or ""),
                        "sql": sql,
                        "truncated": bool(got.get("truncated"))}
    if not parsed["columns"] and got["columns"]:
        parsed["columns"] = got["columns"]
    return parsed


# ---------------------------------------------------------------------------
# aggregation
# ---------------------------------------------------------------------------

def _pick(columns, prefer, fallback_test):
    low = {c: c.lower() for c in columns}
    for want in prefer:
        for col in columns:
            if want in low[col]:
                return col
    return next((c for c in columns if fallback_test(c)), None)
