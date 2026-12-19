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
    text = str(value).strip()
    if text.lower() in MISSING:
        return None
    neg = False
    if text.startswith("(") and text.endswith(")"):
        neg, text = True, text[1:-1].strip()
    pct = text.endswith("%")
    if pct:
        text = text[:-1].strip()
    if text and text[0] in _CURRENCY_CHARS:
        text = text[1:].strip()
    if text[:3].upper() in ("USD", "EUR", "GBP", "JPY", "ARS", "BRL", "CLP",
                           "MXN", "CAD", "AUD", "CHF", "INR", "CNY", "UYU",
                           "PEN", "COP"):
        text = text[3:].strip()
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
    return -out if neg else out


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
    style = style or _style(unit)
    if style == "percent":
        p = 1 if precision is None else int(precision)
        return ("%." + str(p) + "f%%") % value
    if style == "money":
        p = 2 if precision is None else int(precision)
        return ("{:,.%df}" % p).format(value)
    if style == "count":
        return "{:,.0f}".format(value)
    p = precision
    if p is None:
        p = 0 if float(value).is_integer() else 2
    text = ("{:,.%df}" % int(p)).format(value)
    if precision is None and "." in text:
        text = text.rstrip("0").rstrip(".")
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
    text = text.lstrip("\ufeff")
    if delimiter is None:
        first = text.splitlines()[0] if text.splitlines() else ""
        counts = {d: first.count(d) for d in (",", ";", "\t", "|")}
        delimiter = max(counts, key=counts.get) if max(counts.values()) else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows = [r for r in reader if any(str(c).strip() for c in r)]
    if not rows:
        return {"columns": [], "rows": []}
    header = [str(h).strip() or "col%d" % i for i, h in enumerate(rows[0])]
    seen = {}
    for i, name in enumerate(header):
        if name in seen:
            seen[name] += 1
            header[i] = "%s_%d" % (name, seen[name])
        else:
            seen[name] = 1
    out = []
    for raw in rows[1:]:
        row = {}
        for i, name in enumerate(header):
            row[name] = raw[i] if i < len(raw) else ""
        out.append(row)
    return {"columns": header, "rows": out}


def parse_json(text):
    """Rows from a JSON array, an object with a row array, or JSON Lines."""
    try:
        obj = json.loads(text)
    except ValueError:
        obj = None
        lines = [ln for ln in text.splitlines() if ln.strip()]
        if lines:
            try:
                obj = [json.loads(ln) for ln in lines]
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


def parse_inline(text, fmt=None):
    """Detect and parse inline CSV/TSV/JSON/XML text."""
    if not isinstance(text, str) or not text.strip():
        raise ChartError("inline source needs text")
    if len(text.encode("utf-8")) > MAX_INLINE:
        raise ChartError("inline data is larger than %d bytes" % MAX_INLINE)
    fmt = (fmt or "").lower().strip()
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
    conn = sqlite3.connect("file:%s?mode=ro"
                           % urllib.parse.quote(path, safe="/:"),
                           uri=True, timeout=5.0)
    conn.execute("PRAGMA query_only = ON")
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
    cur = conn.execute(sql, params)
    columns = [d[0] for d in (cur.description or ())]
    rows = cur.fetchmany(max_rows + 1)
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
    kind = (source.get("kind") or "inline").lower()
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


def infer_spec(rows, columns):
    """A sensible aggregate for a dataset nobody described.

    The measure is the first column that names money or counts (or the
    first numeric one); the dimension is a date column when there is one,
    else a low-cardinality categorical column.  With no numeric column the
    chart is a count by the first column, which is still a true statement
    about the data.
    """
    numeric = [c for c in columns
               if any(to_number(r.get(c)) is not None for r in rows[:200])]
    value = _pick(numeric,
                  ("amount", "total", "sales", "revenue", "value", "price",
                   "qty", "quantity", "count", "spend", "cost"),
                  lambda c: True)
    dates = [c for c in columns if _looks_date_column(rows, c)]
    group = None
    if dates:
        group = dates[0]
    else:
        categorical = [c for c in columns if c != value]
        distinct = {c: len({str(r.get(c)) for r in rows[:1000]})
                    for c in categorical}
        group = _pick(categorical,
                      ("region", "category", "product", "type", "status",
                       "customer", "month", "name"),
                      lambda c: 1 < distinct.get(c, 0) <= 50)
        if group is None and categorical:
            group = min(categorical, key=lambda c: distinct.get(c, 0))
    spec = {"agg": "sum" if value else "count"}
    if value:
        spec["value"] = value
    if group:
        if dates and group == dates[0]:
            spec["time"] = group
            spec["bucket"] = "month"
        else:
            spec["group_by"] = group
    return spec


def _norm_spec(spec, rows, columns):
    spec = dict(spec or {})
    agg = str(spec.get("agg") or "").lower() or None
    if agg == "avg":
        agg = "mean"
    if agg and agg not in AGGREGATES:
        raise ChartError("unknown aggregate %r (use %s)"
                         % (agg, ", ".join(AGGREGATES)))
    value = spec.get("value")
    if value is not None and value not in columns:
        raise ChartError("value column %r is not in the dataset (%s)"
                         % (value, ", ".join(columns[:12])))
    group_by = spec.get("group_by")
    if isinstance(group_by, str):
        group_by = [group_by]
    group_by = [str(g) for g in (group_by or [])]
    for g in group_by:
        if g not in columns:
            raise ChartError("group_by column %r is not in the dataset"
                             % g)
    time_col = spec.get("time")
    if time_col is not None and time_col not in columns:
        raise ChartError("time column %r is not in the dataset" % time_col)
    series = spec.get("series")
    if series is not None and series not in columns:
        raise ChartError("series column %r is not in the dataset" % series)
    bucket = str(spec.get("bucket") or "month").lower()
    if bucket not in BUCKETS:
        raise ChartError("unknown bucket %r (use %s)"
                         % (bucket, ", ".join(BUCKETS)))
    limit = spec.get("limit")
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError):
            raise ChartError("limit must be a whole number")
        if limit < 1:
            raise ChartError("limit must be at least 1")
        limit = min(limit, MAX_POINTS)
    sort = str(spec.get("sort") or "").lower() or None
    # A caller (or a model) saying "desc" means the obvious thing; refusing it
    # costs a turn and teaches nothing about the data.
    sort = {"desc": "value_desc", "descending": "value_desc",
            "asc": "value_asc", "ascending": "value_asc"}.get(sort, sort)
    if sort and sort not in SORTS:
        raise ChartError("unknown sort %r (use %s)"
                         % (sort, ", ".join(SORTS)))
    return {"agg": agg, "value": value, "group_by": group_by,
            "time": time_col, "bucket": bucket, "series": series,
            "limit": limit, "sort": sort}


def _label_of(row, fields):
    parts = []
    for field in fields:
        value = row.get(field)
        parts.append("" if value is None else str(value).strip())
    return " / ".join(p for p in parts if p) or "(blank)"


def _accumulate(rows, plan):
    """Group rows into {series: {label: stats}} plus the honesty counters."""
    agg = plan["agg"]
    value_col = plan["value"]
    fields = list(plan["group_by"])
    time_col = plan["time"]
    series_col = plan["series"]
    groups = {}
    order = []
    skipped = 0
    unparsed_dates = 0

    def stats():
        return {"sum": 0.0, "n": 0, "min": math.inf, "max": -math.inf,
                "values": []}

    for row in rows:
        label = None
        if time_col:
            bucket = bucket_date(row.get(time_col), plan["bucket"])
            if bucket is None:
                unparsed_dates += 1
                continue
            label = bucket
            if fields:
                label = "%s / %s" % (label, _label_of(row, fields))
        else:
            label = _label_of(row, fields) if fields else "Total"
        sname = None
        if series_col:
            sname = str(row.get(series_col))
            if sname in ("", "None"):
                sname = "(none)"
        if sname not in groups:
            groups[sname] = {}
            order.append(sname)
        bucket_stats = groups[sname].setdefault(label, stats())
        if agg == "count":
            bucket_stats["n"] += 1
            continue
        value = to_number(row.get(value_col)) if value_col else None
        if value is None:
            skipped += 1
            continue
        bucket_stats["sum"] += value
        bucket_stats["n"] += 1
        bucket_stats["min"] = min(bucket_stats["min"], value)
        bucket_stats["max"] = max(bucket_stats["max"], value)
        if agg == "median":
            bucket_stats["values"].append(value)
    return groups, order, skipped, unparsed_dates


def _fold(stats, agg):
    if agg == "count":
        return float(stats["n"])
    if not stats["n"]:
        return None
    if agg == "sum":
        return stats["sum"]
    if agg == "mean":
        return stats["sum"] / stats["n"]
    if agg == "min":
        return stats["min"]
    if agg == "max":
        return stats["max"]
    if agg == "median":
        return float(statistics.median(stats["values"]))
    return None


def _aggregate_once(rows, plan):
    groups, order, skipped, unparsed = _accumulate(rows, plan)
    labels = sorted({label for g in groups.values() for label in g})
    series = []
    for sname in order:
        values, counts = [], []
        for label in labels:
            st = groups[sname].get(label)
            values.append(_fold(st, plan["agg"]) if st else
                          (0.0 if plan["agg"] in ("sum", "count") else None))
            counts.append(st["n"] if st else 0)
        series.append({"name": sname, "values": values, "n": counts})
    return {"labels": labels, "series": series, "skipped": skipped,
            "unparsed_dates": unparsed}


def _drop_empty_groups(agg):
    """Remove labels no series has a value for; return (agg, dropped)."""
    keep = [i for i in range(len(agg["labels"]))
            if any(s["values"][i] is not None for s in agg["series"])]
    dropped = len(agg["labels"]) - len(keep)
    if not dropped:
        return agg, 0
    out = dict(agg)
    out["labels"] = [agg["labels"][i] for i in keep]
    out["series"] = [{"name": s["name"],
                      "values": [s["values"][i] for i in keep],
                      "n": [s["n"][i] for i in keep]}
                     for s in agg["series"]]
    return out, dropped


def _sort_and_limit(agg, plan, notes):
    labels = agg["labels"]
    series = agg["series"]
    if not labels:
        return agg
    if plan["time"]:
        order = sorted(range(len(labels)), key=lambda i: labels[i])
    elif plan["sort"] in (None, "value_desc", "value"):
        totals = [sum(abs(s["values"][i] or 0) for s in series)
                  for i in range(len(labels))]
        order = sorted(range(len(labels)),
                       key=lambda i: (-totals[i], labels[i]))
    elif plan["sort"] == "value_asc":
        totals = [sum(abs(s["values"][i] or 0) for s in series)
                  for i in range(len(labels))]
        order = sorted(range(len(labels)), key=lambda i: (totals[i],
                                                          labels[i]))
    else:
        order = sorted(range(len(labels)), key=lambda i: labels[i])
    labels = [labels[i] for i in order]
    series = [{"name": s["name"],
               "values": [s["values"][i] for i in order],
               "n": [s["n"][i] for i in order]} for s in series]
    limit = plan["limit"]
    if limit and len(labels) > limit:
        keep = max(1, limit - 1)
        rest = range(keep, len(labels))
        if plan["agg"] in ("sum", "count"):
            labels = labels[:keep] + ["Other"]
            for s in series:
                s["values"] = (s["values"][:keep]
                               + [sum(v or 0 for v in s["values"][keep:])])
                s["n"] = s["n"][:keep] + [sum(s["n"][keep:])]
        elif plan["agg"] in ("mean", "min", "max"):
            labels = labels[:keep] + ["Other"]
            for s in series:
                tail = [(v, n) for v, n in zip(s["values"][keep:],
                                              s["n"][keep:]) if n]
                if plan["agg"] == "mean":
                    tot = sum(v * n for v, n in tail)
                    cnt = sum(n for _v, n in tail)
                    other = tot / cnt if cnt else None
                elif plan["agg"] == "min":
                    other = min((v for v, _n in tail), default=None)
                else:
                    other = max((v for v, _n in tail), default=None)
                s["values"] = s["values"][:keep] + [other]
                s["n"] = s["n"][:keep] + [sum(n for _v, n in tail)]
        else:
            labels = labels[:keep]
            for s in series:
                s["values"] = s["values"][:keep]
                s["n"] = s["n"][:keep]
        if len(labels) > keep:
            notes.append("%d groups folded into Other" % len(rest))
        else:
            notes.append("%d groups beyond the limit were dropped"
                         % len(rest))
    return {"labels": labels, "series": series,
            "skipped": agg["skipped"],
            "unparsed_dates": agg["unparsed_dates"]}


def aggregate(rows, columns, spec):
    """Aggregate rows into labels + one or more series, with fallbacks.

    Time axes escalate their bucket (month -> quarter -> year) rather than
    folding January into "Other": a chronological axis must stay
    chronological.  Categorical axes keep the largest groups and fold the
    rest, which is a true total for additive folds and a labelled "Other"
    for the rest.
    """
    plan = _norm_spec(spec, rows, columns)
    if plan["agg"] is None or (plan["value"] is None and plan["agg"] != "count"):
        auto = infer_spec(rows, columns)
        merged = dict(auto)
        for key, value in spec.items():
            if value is not None:
                merged[key] = value
        # One dimension: asking to group by region must not keep the date
        # axis the inference happened to like (and the reverse).
        if spec.get("group_by") is not None:
            merged.pop("time", None)
            merged.pop("bucket", None)
        if spec.get("time") is not None:
            merged.pop("group_by", None)
        if spec.get("agg") == "count" and spec.get("value") is None:
            merged.pop("value", None)
        plan = _norm_spec(merged, rows, columns)
    notes = []
    got = _aggregate_once(rows, plan)
    if plan["time"]:
        cap = plan["limit"] or MAX_POINTS
        for bucket in BUCKETS[BUCKETS.index(plan["bucket"]) + 1:]:
            if len(got["labels"]) <= cap:
                break
            plan["bucket"] = bucket
            notes.append("time axis re-bucketed to %s to stay readable"
                         % bucket)
            got = _aggregate_once(rows, plan)
    agg = _sort_and_limit(got, plan, notes)
    agg["agg"] = plan["agg"]
    agg["value_column"] = None if plan["agg"] == "count" else plan["value"]
    agg["label_column"] = plan["time"] or ", ".join(plan["group_by"]) or None
    agg["series_column"] = plan["series"]
    agg["bucket"] = plan["bucket"] if plan["time"] else None
    agg["notes"] = notes
    return agg


def infer_unit(rows, column, requested=None):
    """(unit, style) for a measure: what the numbers are, not just their shape."""
    generic = {"currency", "money", "$", "cash"}
    if requested and str(requested).strip().lower() not in generic:
        return str(requested), _style(requested)
    for col in (rows[0].keys() if rows else ()):
        if "currency" in col.lower():
            vals = {str(r.get(col)).strip().upper() for r in rows
                    if r.get(col) not in (None, "")}
            vals.discard("")
            if len(vals) == 1:
                return vals.pop(), "money"
    if requested:
        return str(requested), _style(requested)
    if not column:
        return "", "number"
    low = column.lower()
    if re.search(r"amount|price|revenue|sales|cost|total|profit|income|fee|"
                 r"budget|spend|salary|balance", low):
        return "", "money"
    if re.search(r"pct|percent|rate|share|margin|ratio", low):
        return "%", "percent"
    if re.search(r"qty|quantity|count|units|orders|records|items", low):
        return "count", "count"
    for row in rows[:50]:
        value = str(row.get(column) or "")
        if "%" in value:
            return "%", "percent"
        head = value.strip()[:1]
        if head and head in _CURRENCY_CHARS:
            return head, "money"
    return "", "number"


# ---------------------------------------------------------------------------
# Mermaid
# ---------------------------------------------------------------------------

def _mtext(value, cap=MAX_LABEL):
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = text.replace('"', "'").replace("`", "'").strip()
    if len(text) > cap:
        text = text[:cap - 1] + "…"
    return text or "?"


def _axis_label(label):
    return _mtext(label, 28)


def _split_csv_line(body):
    """Split ``1 "a", 2 "b"`` on commas that are not inside quotes."""
    parts, buf, quoted = [], [], False
    for ch in body:
        if ch == '"':
            quoted = not quoted
            buf.append(ch)
        elif ch == "," and not quoted:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf))
    return [p.strip() for p in parts]


def _data_point(token):
    """(value, label) from ``120`` or ``120 "Jan"``; raises on bad syntax."""
    m = re.fullmatch(r'(-?\d+(?:\.\d+)?)\s*(?:"([^"]*)")?', token)
    if not m:
        raise ChartError("bad data point %r" % token)
    value = float(m.group(1))
    if not math.isfinite(value):
        raise ChartError("data point %r is not finite" % token)
    return value, m.group(2)


def _x_categories(body):
    body = body.strip()
    m = re.fullmatch(r"\[(.*)\]", body, re.S)
    if m:
        return [_mtext(t) for t in _split_csv_line(m.group(1))]
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*-->\s*(-?\d+(?:\.\d+)?)", body)
    if m:
        return None
    raise ChartError("x-axis needs [\"a\", \"b\"]")


def render_xychart(labels, values, kind="bar", title=None, axis_title=None,
                   data_labels=True, unit=None, style=None):
    """A Mermaid xychart-beta for one series.

    Mermaid has no per-point data labels by default. The ``xyChart`` init
    directive (``showDataLabel``, ``showDataLabelOutsideBar``) turns them on;
    a renderer that does not know the directive ignores it and still draws
    the chart. Values stay numeric: a quoted label after a value parses but
    the renderer drops it, which would be a label that lies.
    """
    if not labels:
        raise ChartError("a chart needs at least one label")
    if len(labels) != len(values):
        raise ChartError("x-axis has %d labels but the series has %d values"
                         % (len(labels), len(values)))
    clean = []
    for v in values:
        if v is None:
            clean.append(0.0)
        else:
            v = float(v)
            if not math.isfinite(v):
                raise ChartError("a data value is not finite")
            clean.append(v)
    lines = []
    if data_labels:
        # Mermaid reads xychart options from ``xyChart`` (the diagram id is
        # xychart, the config section is xyChart).  A wrong key is silently
        # ignored, which is why the rendered SVG is checked in the tests.
        lines.append('%%{init: {"xyChart": {"showDataLabel": true, '
                     '"showDataLabelOutsideBar": true}}}%%')
    lines.append("xychart-beta")
    if title:
        lines.append('    title "%s"' % _mtext(title, 100))
    lines.append("    x-axis [%s]" % ", ".join(
        '"%s"' % _axis_label(label) for label in labels))
    low = min(clean + [0.0])
    high = max(clean + [0.0])
    ymin = -_nice_max(abs(low)) if low < 0 else 0
    ymax = _nice_max(high if high > 0 else 1)
    if ymax <= ymin:
        ymax = ymin + 1
    if axis_title:
        lines.append('    y-axis "%s" %s --> %s'
                     % (_mtext(axis_title, 60), _num(ymin), _num(ymax)))
    else:
        lines.append("    y-axis %s --> %s" % (_num(ymin), _num(ymax)))
    # xychart values are numbers; a quoted label after a value parses but is
    # dropped by the renderer, so labels come from the init directive only.
    points = ", ".join(_num(v) for v in clean)
    lines.append("    %s [%s]" % (kind if kind in ("bar", "line") else "bar",
                                  points))
    return "\n".join(lines)


def _num(value):
    if value is None:
        return "0"
    value = float(value)
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return ("%.6f" % value).rstrip("0").rstrip(".")


def render_pie(labels, values, title=None, unit=None):
    if len(labels) != len(values):
        raise ChartError("pie labels and values differ in length")
    if not labels:
        raise ChartError("a pie needs at least one slice")
    for v in values:
        if v is None or float(v) < 0:
            raise ChartError("a pie slice cannot be negative or missing")
    if sum(float(v) for v in values) <= 0:
        raise ChartError("a pie needs a positive total")
    lines = ["pie showData"]
    if title:
        lines.append('    title "%s"' % _mtext(title, 100))
    for label, value in zip(labels, values):
        lines.append('    "%s" : %s' % (_mtext(label, 40), _num(value)))
    return "\n".join(lines)


def render_table(labels, series, unit=None, title=None, style=None):
    """A Markdown table: the fallback that is always true."""
    names = [s["name"] for s in series]
    head = ["Label"] + [(("%s" % n) if n else "Value") for n in names]
    lines = []
    if title:
        lines.append("**%s**" % title)
        lines.append("")
    lines.append("| " + " | ".join(head) + " |")
    lines.append("| --- |" + " ---: |" * len(names))
    for i, label in enumerate(labels):
        cells = [label]
        for s in series:
            cells.append(format_value(s["values"][i], unit, style=style))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def validate_mermaid(text):
    """Grammar errors for the xychart-beta / pie subset, [] when valid.

    This is not a general Mermaid parser: it checks exactly the two diagram
    kinds this tool emits, including the things Mermaid itself rejects - a
    series whose length differs from the x-axis, a pie slice that is negative,
    an unclosed bracket or quote - so a chart is never returned as valid just
    because it was produced here.
    """
    errors = []
    if not isinstance(text, str) or not text.strip():
        return ["empty diagram"]
    lines = [ln.rstrip() for ln in text.strip().splitlines()]
    content = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("%%{") and stripped.endswith("}%%"):
            continue
        if stripped.startswith("%%"):
            continue
        content.append(stripped)
    if not content:
        return ["no diagram after the directives"]
    head = content[0]
    if re.match(r"^xychart(?:-beta)?\b", head):
        errors.extend(_validate_xychart(content))
    elif re.match(r"^pie\b", head):
        errors.extend(_validate_pie(content))
    else:
        errors.append("unsupported diagram type %r" % head.split()[0])
    for line in content:
        if line.count('"') % 2:
            errors.append("unbalanced quote: %s" % line[:60])
        if line.count("[") != line.count("]"):
            errors.append("unbalanced brackets: %s" % line[:60])
    return errors


def _validate_xychart(lines):
    errors = []
    categories = None
    series = []
    yrange = None
    for line in lines[1:]:
        if line.startswith("title "):
            continue
        if line.startswith("x-axis"):
            body = line[len("x-axis"):].strip()
            try:
                categories = _x_categories(body)
            except ChartError as exc:
                errors.append(str(exc))
            if categories is not None and not categories:
                errors.append("x-axis has no categories")
        elif line.startswith("y-axis"):
            body = line[len("y-axis"):].strip()
            m = re.search(r"(-?\d+(?:\.\d+)?)\s*-->\s*(-?\d+(?:\.\d+)?)$",
                          body)
            if m:
                yrange = (float(m.group(1)), float(m.group(2)))
                if yrange[0] >= yrange[1]:
                    errors.append("y-axis range is empty (%s --> %s)"
                                  % yrange)
            elif body.startswith('"') and not body.endswith('"'):
                errors.append("unclosed y-axis title")
        elif re.match(r"^(bar|line)\b", line):
            kind, body = line.split(None, 1)
            body = body.strip()
            if not (body.startswith("[") and body.endswith("]")):
                errors.append("%s series needs [values]" % kind)
                continue
            try:
                points = [_data_point(t)
                          for t in _split_csv_line(body[1:-1])]
            except ChartError as exc:
                errors.append(str(exc))
                continue
            if not points:
                errors.append("%s series is empty" % kind)
            for value, _label in points:
                if yrange and not (yrange[0] <= value <= yrange[1]):
                    errors.append("value %s is outside the y-axis range"
                                  % _num(value))
            series.append(points)
        elif line.startswith(("accTitle", "accDescr")):
            continue
        else:
            errors.append("unknown xychart line: %s" % line[:60])
    if categories is None:
        errors.append("xychart has no x-axis")
    if not series:
        errors.append("xychart has no bar or line series")
    for points in series:
        if categories is not None and len(points) != len(categories):
            errors.append("x-axis has %d categories but a series has %d "
                          "values" % (len(categories), len(points)))
    return errors


def _validate_pie(lines):
    errors = []
    slices = []
    for line in lines[1:]:
        if line.startswith("title "):
            continue
        if line.startswith(("accTitle", "accDescr")):
            continue
        m = re.fullmatch(r'"([^"]*)"\s*:\s*(-?\d+(?:\.\d+)?)', line)
        if not m:
            errors.append("bad pie slice: %s" % line[:60])
            continue
        if not m.group(1).strip():
            errors.append("a pie slice has an empty label")
        value = float(m.group(2))
        if value < 0:
            errors.append("pie slice %r is negative" % m.group(1))
        slices.append(value)
    if not slices:
        errors.append("pie has no slices")
    elif sum(slices) <= 0:
        errors.append("pie total is not positive")
    return errors


# ---------------------------------------------------------------------------
# the composed product
# ---------------------------------------------------------------------------

def _chart_options(chart):
    chart = dict(chart or {})
    kind = str(chart.get("type") or chart.get("chart") or "auto").lower()
    if kind in ("", "auto"):
        kind = "auto"
    if kind not in ("auto", "bar", "line", "pie", "table"):
        raise ChartError("unknown chart type %r (auto, bar, line, pie, table)"
                         % kind)
    precision = chart.get("precision")
    if precision is not None:
        precision = max(0, min(6, int(precision)))
    return {"type": kind, "title": chart.get("title"),
            "unit": chart.get("unit") or chart.get("currency"),
            "precision": precision,
            "data_labels": chart.get("data_labels", True) is not False,
            "limit": chart.get("limit")}


def _choose_type(agg, wanted):
    labels, series = agg["labels"], agg["series"]
    values = [v for s in series for v in s["values"] if v is not None]
    if wanted != "auto":
        if wanted == "pie":
            if len(series) > 1:
                return "bar", "a pie needs one series; rendered one bar " \
                              "chart per series"
            if len(labels) > PIE_MAX:
                return "bar", "a pie with %d slices is unreadable; " \
                              "rendered bars" % len(labels)
            if any(v < 0 for v in values):
                return "bar", "a pie cannot show negative values; " \
                              "rendered bars"
            if not values or sum(values) <= 0:
                return "table", "a pie needs a positive total"
        return wanted, None
    if len(labels) <= 1:
        return "table", "one value is a number, not a chart"
    if agg.get("bucket"):
        return "line", None
    if (len(series) == 1 and len(labels) <= PIE_MAX
            and values and all(v >= 0 for v in values)
            and sum(values) > 0
            and agg["agg"] in ("sum", "count")):
        return "pie", None
    return "bar", None


def build_chart(agg, options, unit, style):
    """Choose, render, validate, and fall back; never return an invalid chart."""
    labels = agg["labels"]
    series = agg["series"]
    values = [v for s in series for v in s["values"] if v is not None]
    title = options.get("title")
    if not title:
        measure = (agg.get("value_column") or "records").replace("_", " ")
        by = agg.get("label_column")
        title = "%s by %s" % (measure.title(), by) if by else \
            measure.title()
        if agg.get("bucket"):
            title += " (%s)" % agg["bucket"]
    axis_title = title if not unit else "%s (%s)" % (
        measure_title(agg), unit)
    kind, fallback = _choose_type(agg, options["type"])
    if kind == "bar" and any(v < 0 for v in values):
        pass  # xychart-beta draws a negative y range; the validator checks it
    if kind == "line" and any(v < 0 for v in values):
        pass
    notes = list(agg.get("notes") or [])
    errors = []
    mermaid = ""
    if kind in ("bar", "line"):
        charts = []
        for s in series:
            if not any(v is not None for v in s["values"]):
                continue
            one_title = title if len(series) == 1 else (
                "%s - %s" % (title, s["name"]) if s["name"] else title)
            charts.append(render_xychart(
                labels, [v if v is not None else 0 for v in s["values"]],
                kind=kind, title=one_title, axis_title=axis_title,
                data_labels=options["data_labels"], unit=unit))
        if not charts:
            kind, fallback = "table", "no series has a value to draw"
        else:
            mermaid = charts[0]
            for extra in charts[1:]:
                errors.extend(validate_mermaid(extra))
            agg["extra_charts"] = charts[1:]
    if kind == "pie":
        mermaid = render_pie(labels, series[0]["values"], title=title,
                             unit=unit)
    if kind == "table":
        mermaid = ""
    if mermaid:
        got = validate_mermaid(mermaid)
        if got:
            errors.extend(got)
            fallback = ("the %s chart did not validate (%s); rendered a "
                        "table" % (kind, got[0]))
            kind = "table"
            mermaid = ""
    if kind == "table":
        table = render_table(labels, series, unit=unit, title=title)
    else:
        table = render_table(labels, series, unit=unit)
    out = {"type": kind, "mermaid": mermaid,
           "fenced": ("```mermaid\n%s\n```" % mermaid) if mermaid else "",
           "valid": not errors and (kind == "table" or not validate_mermaid(
               mermaid)),
           "errors": [e for e in errors if e],
           "title": title, "unit": unit, "style": style,
           "labels": labels,
           "series": [{"name": s["name"], "values": s["values"]} for s in series],
           "table": table, "fallback": fallback,
           "notes": notes}
    if agg.get("extra_charts"):
        out["charts"] = [mermaid] + agg["extra_charts"]
    return out


def measure_title(agg):
    column = agg.get("value_column")
    if not column:
        return "Records"
    return column.replace("_", " ").title()


def chart(source, aggregate_spec=None, chart_options=None, data_root=None,
          databases=None):
    """Run the whole pipeline for one request and return its envelope."""
    started = time.perf_counter()
    dataset = load_source(source, data_root=data_root, databases=databases)
    rows, columns = dataset["rows"], dataset["columns"]
    if not rows:
        return {"status": "abstain", "reason": "no_rows",
                "detail": "the source has no data rows", "source":
                dataset.get("source", {})}
    if not columns:
        columns = list(rows[0])
    agg_spec = dict(aggregate_spec or {})
    plan = _norm_spec(agg_spec, rows, columns)
    if plan["agg"] is None:
        agg_spec = {**infer_spec(rows, columns), **agg_spec}
        plan = _norm_spec(agg_spec, rows, columns)
    agg = aggregate(rows, columns, agg_spec)
    agg, empty_groups = _drop_empty_groups(agg)
    if not agg["labels"]:
        reason = "no_dates" if agg["unparsed_dates"] else "no_values"
        detail = ("no row had a date in %r" % agg_spec.get("time")
                  if reason == "no_dates" else
                  "no row had a numeric value in %r"
                  % (agg.get("value_column") or agg_spec.get("value")))
        return {"status": "abstain", "reason": reason, "detail": detail,
                "source": dataset.get("source", {})}
    options = _chart_options(chart_options)
    unit, style = infer_unit(rows, agg.get("value_column"),
                             options.get("unit"))
    if agg["agg"] == "count" and not options.get("unit"):
        # A count of rows is a count even when the rows carry a currency.
        unit, style = "count", "count"
    if options.get("limit") and not agg_spec.get("limit"):
        # the caller asked the chart, not the aggregate, for a cap
        plan["limit"] = max(1, int(options["limit"]))
        agg = _sort_and_limit(agg, {**plan, "time": agg.get("bucket")},
                              agg["notes"])
    built = build_chart(agg, options, unit, style)
    elapsed = (time.perf_counter() - started) * 1000.0
    notes = list(built["notes"])
    if empty_groups:
        notes.append("%d group(s) had no numeric value and were left out"
                     % empty_groups)
    if agg.get("skipped"):
        notes.append("%d row(s) had no numeric %s and were skipped"
                     % (agg["skipped"], agg.get("value_column")))
    if agg.get("unparsed_dates"):
        notes.append("%d row(s) had an unparseable date and were skipped"
                     % agg["unparsed_dates"])
    if dataset.get("source", {}).get("truncated"):
        notes.append("the query was capped at %d rows" % MAX_SQL_ROWS)
    if any((v or 0) < 0 for s in agg["series"] for v in s["values"]):
        notes.append("negative values need Mermaid 11 or newer for xychart")
    if built["mermaid"] and built["type"] in ("bar", "line"):
        notes.append("data labels render when the viewer honours the "
                     "xychart showDataLabel init directive")
    built["notes"] = notes
    built["elapsed_ms"] = round(elapsed, 3)
    return {"status": "done",
            "chart": built,
            "data": {"rows": len(rows), "groups": len(agg["labels"]),
                     "skipped": agg["skipped"],
                     "unparsed_dates": agg["unparsed_dates"],
                     "columns": columns},
            "aggregate": {"agg": agg["agg"],
                          "value": agg.get("value_column"),
                          "label": agg.get("label_column"),
                          "bucket": agg.get("bucket")},
            "source": dataset.get("source", {})}


# ---------------------------------------------------------------------------
# the MCP tool
# ---------------------------------------------------------------------------

def chart_for(ctl, args):
    """``rebar_chart`` against one session's workspace.

    The controller is the isolation boundary: file sources resolve inside
    ``ctl.data`` and database sources go through ``ctl.databases``, the
    per-owner manifest whose paths the access policy re-checks at open time.
    """
    args = args or {}
    source = args.get("source")
    if not isinstance(source, dict):
        raise ChartError("rebar_chart needs a source object")
    return chart(source,
                 aggregate_spec=args.get("aggregate"),
                 chart_options=args.get("chart"),
                 data_root=ctl.data,
                 databases=getattr(ctl, "databases", None))
