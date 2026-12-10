"""Databases as a product surface: connect once, ask in plain words.

A connection is a manifest the owner can read: the database path plus, per
table, which columns play which role (dimension, measure, date). Roles are
guessed from the schema at connect time and stored, so the question parser
never invents a mapping at query time - it asks only what the manifest
declares, on identifiers from that same manifest, with values bound as
parameters, over a read-only connection. There is no path from a question
to a write: write verbs are refused before parsing, and the connection
itself is opened mode=ro so even a bug cannot mutate the owner's data.

Questions this layer answers deterministically:
  which <dimension> had more <measure> in the third quarter
  which <dimension> had the most <measure> in q3 2026
  how much <measure> by <dimension> in the second quarter
  compare <valueA> and <valueB> <measure> in the third quarter
A question it cannot map to declared roles is refused naming what is
declared, never guessed at the nearest column.
"""
import json
import os
import re
import sqlite3

WRITE_RE = re.compile(r"\b(delete|drop|update|insert|alter|truncate|"
                      r"create\s+table|replace\s+into)\b", re.I)
QUARTER_RE = re.compile(
    r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter\b|\bq([1-4])\b")
MONTHS = {m: i + 1 for i, m in enumerate(
    "january february march april may june july august september "
    "october november december".split())}
QNUM = {"first": 1, "second": 2, "third": 3, "fourth": 4,
        "1st": 1, "2nd": 2, "3rd": 3, "4th": 4}
# words a person says for a measure -> column-name tokens that satisfy them
MEASURE_SYNONYMS = {
    "sales": ("sales", "revenue", "amount", "total"),
    "revenue": ("revenue", "sales", "amount", "total"),
    "amount": ("amount", "sales", "revenue", "total"),
    "total": ("total", "amount", "sales", "revenue"),
    "cost": ("cost", "amount", "total"),
    "quantity": ("quantity", "qty", "count"),
    "qty": ("qty", "quantity", "count"),
}
NUMERIC = ("INT", "REAL", "FLOA", "DOUB", "DEC", "NUM")


def _stem(word):
    return word[:-1] if word.endswith("s") and len(word) > 3 else word


def _tokens(name):
    return {_stem(t) for t in re.split(r"[^a-z0-9]+", name.lower()) if t}


def guess_role(colname, decl):
    low = colname.lower()
    if "date" in low or low.endswith("_at") or low in ("day", "month", "year"):
        return "date"
    if any(t in (decl or "").upper() for t in NUMERIC):
        return "measure"
    return "dimension"


def introspect(path):
    conn = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    try:
        tables = {}
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()
        for (tname,) in rows:
            cols = {}
            for _cid, cname, ctype, _notnull, _dflt, pk in conn.execute(
                    "PRAGMA table_info(%s)" % _qident(tname)):
                cols[cname] = "id" if pk else guess_role(cname, ctype)
            tables[tname] = {"columns": cols}
        return tables
    finally:
        conn.close()


def _qident(name):
    return '"' + str(name).replace('"', '""') + '"'


class DatabaseLayer:
    """Connected databases for one owner, persisted as a manifest file."""

    def __init__(self, data_dir):
        self.dir = data_dir
        self.file = os.path.join(data_dir, "databases.json")
        self.dbs = {}
        if os.path.exists(self.file):
            try:
                self.dbs = json.load(open(self.file)) or {}
            except Exception:
                self.dbs = {}

    def _save(self):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.file, "w", encoding="utf-8") as fh:
            json.dump(self.dbs, fh, indent=1, sort_keys=True)

    def connect(self, path, name=None):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(path):
            return None, "no file at %s" % path
        try:
            tables = introspect(path)
        except Exception as exc:
            return None, "cannot read %s as a database (%s)" % (path, exc)
        if not tables:
            return None, "%s has no tables" % path
        name = name or os.path.splitext(os.path.basename(path))[0]
        self.dbs[name] = {"path": path, "tables": tables}
        self._save()
        return name, None

    def names(self):
        return sorted(self.dbs)

    def describe(self, name):
        db = self.dbs[name]
        lines = ["%s (%s)" % (name, db["path"])]
        for tname, t in sorted(db["tables"].items()):
            cols = ", ".join("%s:%s" % (c, r) for c, r in t["columns"].items())
            lines.append("  %s - %s" % (tname, cols))
        return "\n".join(lines)

    # ---- question parsing -------------------------------------------------
    def _period(self, low):
        """(label, where_sql, params) for the period a question names."""
        where, params, label = [], [], None
        m = QUARTER_RE.search(low)
        if m:
            q = QNUM[m.group(1)] if m.group(1) else int(m.group(2))
            lo, hi = (q - 1) * 3 + 1, q * 3
            label = "Q%d" % q
            where.append(("CAST(strftime('%m', {c}) AS INTEGER) "
                          "BETWEEN ? AND ?"))
            params += [lo, hi]
        else:
            for name, num in MONTHS.items():
                if re.search(r"\b%s\b" % name, low):
                    label = name.capitalize()
                    where.append("CAST(strftime('%m', {c}) AS INTEGER) = ?")
                    params.append(num)
                    break
        my = re.search(r"\b(19|20)\d{2}\b", low)
        if my:
            where.append("CAST(strftime('%Y', {c}) AS INTEGER) = ?")
            params.append(int(my.group(0)))
            label = ("%s %s" % (label, my.group(0))) if label else my.group(0)
        return label, where, params

    def _find_role(self, low, table, role, wanted=None):
        """Declared columns playing `role` that this question names."""
        words = {_stem(w) for w in re.findall(r"[a-z0-9]+", low)}
        hits = []
        for col, r in table["columns"].items():
            if r != role:
                continue
            toks = _tokens(col)
            if wanted:
                want = MEASURE_SYNONYMS.get(wanted, (wanted,))
                if any(_stem(w) in toks or w in toks for w in want):
                    hits.append(col)
            elif toks & words:
                hits.append(col)
        return hits

    def ask(self, text):
        low = text.lower()
        if WRITE_RE.search(low) or low.strip().startswith(("select ", "with ")):
            return {"status": "abstain", "reason": "read_only",
                    "detail": "databases are read-only here: ask a question "
                              "about the data and it is answered from a "
                              "connection that cannot write"}
        if not self.dbs:
            return {"status": "abstain", "reason": "no_database",
                    "detail": "no database is connected. Say: connect "
                              "database <path-to-sqlite-file>"}
        # measure word the question actually used, if any
        measure_word = None
        for w in MEASURE_SYNONYMS:
            if re.search(r"\b%s\b" % w, low):
                measure_word = w
                break
        compare = re.match(
            r"compare\s+(.+?)\s+(?:and\s+(.+?)\s+)?"
            r"(?:for\s+|in\s+)?(sales|revenue|amount|total|cost|quantity|qty)\b",
            low)
        candidates = []
        for dbname, db in self.dbs.items():
            for tname, table in db["tables"].items():
                dims = self._find_role(low, table, "dimension")
                if compare and compare.group(2) and not dims:
                    # "compare Acme and Beta sales..." names values, not the
                    # column: the dimension is the declared one whose values
                    # actually contain both names.
                    names = {compare.group(1).strip(), compare.group(2).strip()}
                    try:
                        conn = sqlite3.connect(
                            "file:%s?mode=ro" % db["path"], uri=True)
                        try:
                            for col, role in table["columns"].items():
                                if role != "dimension":
                                    continue
                                vals = {str(v[0]).lower() for v in conn.execute(
                                    "SELECT DISTINCT %s FROM %s"
                                    % (_qident(col), _qident(tname)))}
                                if names <= vals:
                                    dims = [col]
                                    break
                        finally:
                            conn.close()
                    except Exception:
                        dims = []
                meas = self._find_role(low, table, "measure", measure_word) \
                    if measure_word else \
                    [c for c, r in table["columns"].items() if r == "measure"]
                dates = [c for c, r in table["columns"].items() if r == "date"]
                if dims and meas and dates:
                    candidates.append((dbname, db, tname, table,
                                       dims[0], meas[0], dates[0]))
        if not candidates:
            declared = sorted({c for db in self.dbs.values()
                                 for t in db["tables"].values()
                                 for c, r in t["columns"].items()
                                 if r == "dimension"})
            return {"status": "abstain", "reason": "no_dimension",
                    "db_intent": bool(QUARTER_RE.search(low) or compare
                                      or re.search(r"\bwhich\b[^.]*\b(more|most|highest|largest)\b", low)),
                    "detail": "no connected table has both a dimension and a "
                              "measure this question names. Declared "
                              "dimensions: %s" % (", ".join(declared) or "none")}
        dbname, db, tname, table, dim, measure, datecol = candidates[0]
        label, where, params = self._period(low)
        where_sql = ""
        if where:
            where_sql = " WHERE " + " AND ".join(
                w.replace("{c}", _qident(datecol)) for w in where)
        conn = sqlite3.connect("file:%s?mode=ro" % db["path"], uri=True)
        try:
            if compare and compare.group(2):
                a_name, b_name = compare.group(1).strip(), \
                    compare.group(2).strip()
                sql = ("SELECT %s, SUM(%s) FROM %s%s GROUP BY %s"
                       % (_qident(dim), _qident(measure), _qident(tname),
                          where_sql, _qident(dim)))
                rows = {str(k): v for k, v in conn.execute(sql, params)}
                got = {}
                shown = {}
                for want in (a_name, b_name):
                    hit = next((k for k in rows
                                if k.lower() == want), None)
                    if hit is None:
                        return {"status": "abstain", "reason": "no_record",
                                "detail": "no %s named '%s' in %s%s"
                                          % (dim, want, tname,
                                             (" in " + label) if label else "")}
                    got[want] = rows[hit]
                    shown[want] = hit
                wa = (measure_word or measure)
                when = (" in " + label.lower()) if label else ""
                verdict = ("%s had more %s%s by %s"
                           % (shown[a_name], wa, when,
                              _fmt(got[a_name] - got[b_name]))
                           if got[a_name] > got[b_name] else
                           "%s had more %s%s by %s"
                           % (shown[b_name], wa, when,
                              _fmt(got[b_name] - got[a_name]))
                           if got[b_name] > got[a_name] else
                           "they are tied on %s%s" % (wa, when))
                answer = ("%s: %s %s. %s: %s %s. %s."
                          % (shown[a_name], _fmt(got[a_name]), wa,
                             shown[b_name], _fmt(got[b_name]), wa, verdict))
                return {"status": "done", "answer": answer,
                        "evidence": [{"tool": "databases", "database": dbname,
                                      "table": tname, "dimension": dim,
                                      "measure": measure, "period": label,
                                      "sql": sql, "values": got}]}
            sql = ("SELECT %s AS k, SUM(%s) AS v FROM %s%s "
                   "GROUP BY %s ORDER BY v DESC"
                   % (_qident(dim), _qident(measure), _qident(tname),
                      where_sql, _qident(dim)))
            rows = [(str(k), v) for k, v in conn.execute(sql, params)]
        finally:
            conn.close()
        if not rows:
            return {"status": "abstain", "reason": "no_rows",
                    "detail": "no rows in %s%s match%s" % (
                        tname, (" for " + label) if label else "",
                        "" if not label else " that period")}
        when = (" in " + label.lower()) if label else ""
        wa = measure_word or measure
        grouped = bool(re.search(r"\bby\s+%s\b" % re.escape(dim.lower()), low)) \
            or "how much" in low or "how many" in low
        if grouped:
            answer = "%s by %s%s:\n%s" % (
                wa.capitalize(), dim, when,
                "\n".join("- %s: %s" % (k, _fmt(v)) for k, v in rows))
        else:
            answer = "%s had the most %s%s: %s" % (
                rows[0][0], wa, when, _fmt(rows[0][1]))
            if len(rows) > 1:
                answer += " (next: %s %s)" % (rows[1][0], _fmt(rows[1][1]))
        return {"status": "done", "answer": answer,
                "evidence": [{"tool": "databases", "database": dbname,
                              "table": tname, "dimension": dim,
                              "measure": measure, "period": label,
                              "sql": sql,
                               "rows": [{"key": k, "value": v}
                                        for k, v in rows]}]}


def _fmt(v):
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)
