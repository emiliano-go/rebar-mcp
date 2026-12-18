"""One resolver over every place evidence can live.

The multihop walk should not care whether a provider relation or a
sales figure sits in the facts store, an invoices archive, a CSV, a
JSON export, a Markdown table, a prose note, a PDF, or a SQLite
database in the documents tree. This module normalizes all of those
into the three things the walk consumes:

  edges   (entity_lower, relation, value, citation) provider-like hops
  sales   {"cite", "texts", "amount"} priced rows mentioning an entity
  names   entity strings for similarity resolution

Citations always name the file (and table for databases), so a
rationale step can say WHERE a hop was read. Structured rows
(CSV/JSON/SQLite/Markdown tables) classify columns by the same
header roles everywhere: entity columns (company/entity/client/
name/customer/account), relation columns (provider/vendor/supplier/
seller/parent/owner), money columns (revenue/sales/amount/gains/
income/turnover/total). Prose (txt/md/pdf text) contributes only
explicit relation lines ("X's provider is Y", "X provider: Y") and
explicit priced lines ("X sales was 70") - never free inference.

Caps are deliberate: 200 files, 5 MB per file, 10k rows per table.
Anything unreadable is skipped silently here; the caller abstains
when the resulting graph has no answer.
"""
import csv
import json
import os
import re

try:
    from tools.lexicon import RELATION_CANONICAL, SCAN_EXT
except ImportError:  # imported flat: tools/ itself is on sys.path
    from lexicon import RELATION_CANONICAL, SCAN_EXT
import sqlite3
import subprocess
import time


def _now():
    """Clock seam for scan deadlines (tests substitute a fake)."""
    return time.time()

MAX_FILES = 200
MAX_BYTES = 5_000_000
MAX_ROWS = 10_000
EXTS = SCAN_EXT
ENTITY_COLS = ("company", "entity", "client", "name", "customer",
               "account")
REL_COLS = tuple(RELATION_CANONICAL)
MONEY_COLS = ("revenue", "sales", "amount", "gains", "income",
              "turnover", "total")
_REL_LINE = re.compile(
    r"^(.+?)'s\s+(provider|vendor|supplier|seller|parent|owner)"
    r"\s+is\s+(.+)$", re.I)
_REL_KV = re.compile(
    r"^(.+?)\s+(provider|vendor|supplier|parent|owner)\s*[:=]\s*(.+)$",
    re.I)
_SALES_LINE = re.compile(
    r"^(.+?)\s+(?:sales|revenue)\s+(?:was|is|of|were|are)?\s*\$?\s*"
    r"([\d,]+(?:\.\d+)?)\s*$", re.I)
# sentence-level variants for paragraph prose (relations buried
# mid-text after paragraph reconstruction in _text_rows)
_REL_SENT = re.compile(
    r"(?:^|[.;]\s*)([A-Za-z][A-Za-z0-9 ]{1,60}?)'s\s+"
    r"(provider|vendor|supplier|seller|parent|owner)\s+is\s+"
    r"([A-Za-z][A-Za-z0-9 ]{1,60}?)(?:[.;]|$)", re.I)
_KV_SENT = re.compile(
    r"(?:^|[.;]\s*)([A-Za-z][A-Za-z0-9 ]{1,60}?)\s+"
    r"(provider|vendor|supplier|parent|owner)\s*[:=]\s*"
    r"([A-Za-z][A-Za-z0-9 ]{1,60}?)(?:[.;]|$)", re.I)
_SALES_SENT = re.compile(
    r"(?:^|[.;]\s*)([A-Za-z][A-Za-z0-9 ]{1,60}?)\s+"
    r"(?:sales|revenue)\s+(?:was|is|of|were|are)?\s*\$?\s*"
    r"([\d,]+(?:\.\d+)?)", re.I)


def _money(value):
    try:
        return float(str(value).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return None


def _norm_text(s):
    # pdftotext and office exports use curly apostrophes; the relation
    # patterns are written against ASCII ("Solaris LTD's provider")
    return (s.replace("’", "'").replace("‘", "'")
             .replace("“", '"').replace("”", '"'))


def _pdf_text(path):
    try:
        p = subprocess.run(["pdftotext", "-layout", "-q", path, "-"],
                           capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return []
    if p.returncode != 0:
        return []
    return [{"_text": _norm_text(ln), "_cite": os.path.basename(path)}
            for ln in p.stdout.splitlines() if ln.strip()]


def _text_rows(path, cite):
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as fh:
            lines = fh.read().splitlines()
    except OSError:
        return []
    rows, table, para = [], [], []

    def _flush_para():
        if para:
            rows.append({"_text": _norm_text(" ".join(para)),
                         "_cite": cite})
            para.clear()

    def _flush_table():
        if table:
            rows.extend(_table_to_rows(table, cite))
            table.clear()

    for ln in lines:
        s = _norm_text(ln).strip()
        if s.startswith("|") and s.endswith("|") and s.count("|") >= 3:
            _flush_para()
            cells = [c.strip() for c in s.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue  # separator row
            table.append(cells)
        elif not s:
            _flush_para()
            _flush_table()
        elif table:
            _flush_table()
            para.append(s)
        else:
            para.append(s)
    _flush_para()
    _flush_table()
    return rows


def _table_to_rows(table, cite):
    if len(table) < 2:
        return []
    headers = [h.strip().lower() for h in table[0]]
    out = []
    for cells in table[1:]:
        row = {headers[i]: cells[i] for i in range(min(len(headers),
                                                       len(cells)))}
        row["_cite"] = cite
        out.append(row)
    return out


_CACHE = {}


def load_rows(path):
    """Cached wrapper: rows keyed by (realpath, mtime, size), so a
    re-scan after an edit re-reads, and an unchanged PDF is the
    expensive parse paid once per process, not once per turn."""
    try:
        key = (os.path.realpath(path), os.path.getmtime(path),
               os.path.getsize(path))
    except OSError:
        key = None
    if key is not None and key in _CACHE:
        return [dict(r) for r in _CACHE[key]]
    rows = _load_rows_uncached(path)
    if key is not None:
        if len(_CACHE) > 512:
            _CACHE.clear()
        _CACHE[key] = [dict(r) for r in rows]
    return rows


def _load_rows_uncached(path):
    """All rows of one file as dicts with a `_cite` source label."""
    cite = os.path.basename(path)
    ext = os.path.splitext(path)[1].lower()
    try:
        if os.path.getsize(path) > MAX_BYTES:
            return []
    except OSError:
        return []
    if ext == ".csv":
        try:
            return _read_csv(path, cite)
        except Exception:
            return []
    if ext == ".json":
        try:
            with open(path, encoding="utf-8-sig") as fh:
                d = json.load(fh)
        except Exception:
            return []
        items = d if isinstance(d, list) else [d]
        return [{**{str(k).strip().lower(): v
                    for k, v in r.items() if isinstance(r, dict)},
                 "_cite": cite}
                for r in items if isinstance(r, dict)][:MAX_ROWS]
    if ext in (".md", ".markdown", ".txt", ".rst"):
        return _text_rows(path, cite)
    if ext == ".pdf":
        return _pdf_text(path)
    if ext in (".db", ".sqlite", ".sqlite3"):
        return _read_sqlite(path, cite)
    return []


def _read_csv(path, cite):
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        return [{**{str(k).strip().lower(): v
                    for k, v in r.items() if k}, "_cite": cite}
                for r in list(reader)[:MAX_ROWS]]


def _read_sqlite(path, cite):
    rows = []
    try:
        conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%'").fetchall()]
            for t in tables:
                cur = conn.execute('SELECT * FROM "%s" LIMIT %d'
                                     % (t.replace('"', '""'), MAX_ROWS))
                cols = [d[0].strip().lower() for d in cur.description]
                for rec in cur.fetchall():
                    row = dict(zip(cols, rec))
                    row["_cite"] = "%s#%s" % (cite, t)
                    rows.append(row)
        finally:
            conn.close()
    except Exception:
        return []
    return rows


def _db_entries(databases):
    """Normalize harness-provided databases to [(label, path)].

    The harness owns connections and paths (setup-time); the model
    side only consumes descriptors. Accepted forms: a
    DatabaseLayer-like object with a `.dbs` manifest dict
    {name: {"path": ...}}, a plain {name: path-or-spec} dict, or an
    iterable of (name, path) pairs / {"name", "path"} dicts.
    """
    out = []  # (label, ("path", abspath) | ("conn", connection, tables|None))
    if databases is None:
        return out
    dbs = getattr(databases, "dbs", databases)
    if isinstance(dbs, dict):
        items = [(k, (v.get("path") if isinstance(v, dict) else v))
                 for k, v in dbs.items()]
    else:
        items = []
        for e in dbs:
            if isinstance(e, dict):
                items.append((e.get("name") or e.get("path"),
                              e))
            elif isinstance(e, (tuple, list)) and len(e) >= 2:
                items.append((e[0], e[1]))
            else:
                items.append((str(e), str(e)))
    for name, spec in items:
        if isinstance(spec, dict):
            conn = spec.get("connection")
            if conn is not None:
                out.append((str(name),
                            ("conn", conn, spec.get("tables"))))
            elif spec.get("path"):
                out.append((str(name),
                            ("path", os.path.abspath(str(spec["path"])))))
        elif hasattr(spec, "cursor"):
            out.append((str(name), ("conn", spec, None)))
        elif spec:
            out.append((str(name),
                        ("path", os.path.abspath(str(spec)))))
    return out


def _rows_from_connection(conn, label, tables=None):
    """Rows from any DB-API connection the harness injected.

    Table discovery tries sqlite_master first, then falls back to the
    harness-declared table list. Column names come from
    cursor.description, lowercased like every other source.
    """
    rows = []
    try:
        cur = conn.cursor()
        if not tables:
            try:
                cur.execute("SELECT name FROM sqlite_master "
                            "WHERE type='table' "
                            "AND name NOT LIKE 'sqlite_%'")
                tables = [r[0] for r in cur.fetchall()]
            except Exception:
                tables = []
        for t in tables:
            try:
                cur.execute('SELECT * FROM "%s" LIMIT %d'
                            % (str(t).replace('"', '""'), MAX_ROWS))
                cols = [str(d[0]).strip().lower()
                        for d in (cur.description or [])]
                for rec in cur.fetchall():
                    row = dict(zip(cols, rec))
                    row["_cite"] = "%s#%s" % (label, t)
                    rows.append(row)
            except Exception:
                continue
    except Exception:
        return []
    return rows


def scan(data_dir, databases=None, meta=None, deadline_s=None):
    """(edges, sales, names) over every readable file under
    <data_dir>/documents plus harness-provided databases. Edges are
    (entity_lower, relation_word, value, citation); sales entries are
    {"cite", "texts", "amount"}; names are entity strings. A database
    already scanned as a file (same realpath) is not read twice.
    `meta`, when a dict is passed, collects skipped files
    ({"skipped": [(cite, reason)]}, non-empty files with no readable
    rows), per-citation mtimes ({"cite_mtime": {cite: epoch}}), and a
    "timed_out" flag when the per-scan deadline (REBAR_SOURCE_
    DEADLINE_S, default 10s) cuts the walk short."""
    edges, sales, names = [], [], []
    if meta is not None:
        meta.setdefault("skipped", [])
        meta.setdefault("cite_mtime", {})
    if deadline_s is None:
        try:
            deadline_s = float(os.environ.get("REBAR_SOURCE_DEADLINE_S",
                                              "10"))
        except ValueError:
            deadline_s = 10.0
    budget = float(deadline_s)
    t0 = _now()

    def _over_budget():
        if budget > 0 and _now() - t0 > budget:
            if meta is not None:
                meta["timed_out"] = True
            return True
        return False

    root = os.path.join(data_dir or "", "documents")
    files = []
    for dp, _dn, fns in os.walk(root):
        for fn in sorted(fns):
            if os.path.splitext(fn)[1].lower() in EXTS:
                files.append(os.path.join(dp, fn))
    seen = set()
    for path in files[:MAX_FILES]:
        if _over_budget():
            break
        seen.add(os.path.realpath(path))
        cite0 = os.path.basename(path)
        if meta is not None:
            try:
                meta["cite_mtime"][cite0] = os.path.getmtime(path)
            except OSError:
                pass
        try:
            frows = load_rows(path)
        except Exception as e:
            frows = []
            if meta is not None:
                meta["skipped"].append((cite0, str(e)[:80]))
        if meta is not None and not frows:
            try:
                if os.path.getsize(path) > 0:
                    meta["skipped"].append((cite0, "no readable rows"))
            except OSError:
                pass
        for row in frows:
            cite = row.get("_cite") or cite0
            sales.extend(_sales_entries(row, cite))
            edges.extend(_edge_entries(row, cite))
            names.extend(_names_in(row))
    for label, spec in _db_entries(databases):
        if _over_budget():
            break
        kind = spec[0]
        if kind == "path":
            if os.path.realpath(spec[1]) in seen:
                continue
            seen.add(os.path.realpath(spec[1]))
            if meta is not None:
                try:
                    meta["cite_mtime"][label] = os.path.getmtime(spec[1])
                except OSError:
                    pass
            db_rows = _read_sqlite(spec[1], label)
        else:
            db_rows = _rows_from_connection(spec[1], label, spec[2])
        for row in db_rows:
            cite = row.get("_cite") or label
            sales.extend(_sales_entries(row, cite))
            edges.extend(_edge_entries(row, cite))
            names.extend(_names_in(row))
    return edges, sales, names


def _headers(row):
    return {str(k).strip().lower() for k in row.keys()
            if not str(k).startswith("_")}


def _edge_entries(row, cite):
    out = []
    heads = _headers(row)
    ent = next((h for h in ENTITY_COLS if h in heads), None)
    if ent:
        ev = str(row.get(ent) or "").strip()
        if ev:
            for pc in REL_COLS:
                if pc in heads:
                    pv = str(row.get(pc) or "").strip()
                    if pv:
                        out.append((ev, pc, pv,
                                    "%s row: %s | %s=%s"
                                    % (cite, ev, pc, pv)))
            return out
    text = str(row.get("_text") or "").strip()
    if text:
        m = _REL_LINE.match(text) or _REL_KV.match(text)
        if m:
            out.append((m.group(1).strip(), m.group(2).lower(),
                        m.group(3).strip().strip("."), cite))
        else:
            for m in _REL_SENT.finditer(text):
                out.append((m.group(1).strip(), m.group(2).lower(),
                            m.group(3).strip().strip("."), cite))
            for m in _KV_SENT.finditer(text):
                out.append((m.group(1).strip(), m.group(2).lower(),
                            m.group(3).strip().strip("."), cite))
    return out


def _sales_entries(row, cite):
    out = []
    heads = _headers(row)
    ent = next((h for h in ENTITY_COLS if h in heads), None)
    money = next((h for h in MONEY_COLS if h in heads), None)
    if ent and money:
        amt = _money(row.get(money))
        ev = str(row.get(ent) or "").strip()
        if amt is not None and ev:
            texts = [str(v) for v in row.values() if isinstance(v, str)]
            _date = next((str(row.get(h)).strip()
                          for h in ("date", "due", "day", "period",
                                    "issued")
                          if h in heads
                          and str(row.get(h) or "").strip()),
                         None)
            _ref = next((str(row.get(h)).strip()
                         for h in ("id", "invoice", "invoice_no",
                                   "order", "ref", "number", "no")
                         if h in heads
                         and str(row.get(h) or "").strip()),
                        None)
            out.append({"cite": cite, "texts": texts, "amount": amt,
                        "entity": ev, "date": _date, "ref": _ref})
        return out
    text = str(row.get("_text") or "").strip()
    if text:
        m = _SALES_LINE.match(text)
        if m:
            amt = _money(m.group(2))
            if amt is not None:
                out.append({"cite": cite, "texts": [text],
                            "amount": amt,
                            "entity": m.group(1).strip()})
        else:
            for m in _SALES_SENT.finditer(text):
                amt = _money(m.group(2))
                if amt is not None:
                    out.append({"cite": cite, "texts": [text],
                                "amount": amt,
                                "entity": m.group(1).strip()})
    return out


def _names_in(row):
    out = []
    heads = _headers(row)
    for col in ENTITY_COLS + REL_COLS:
        if col in heads:
            v = str(row.get(col) or "").strip()
            if v:
                out.append(v)
    text = str(row.get("_text") or "").strip()
    if text:
        m = _REL_LINE.match(text) or _REL_KV.match(text)
        if m:
            out += [m.group(1).strip(), m.group(3).strip().strip(".")]
        else:
            for m in _REL_SENT.finditer(text):
                out += [m.group(1).strip(),
                        m.group(3).strip().strip(".")]
            for m in _KV_SENT.finditer(text):
                out += [m.group(1).strip(),
                        m.group(3).strip().strip(".")]
    return out
