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
import datetime
import csv as csvmod
from decimal import Decimal
import json
import os
import re
import sqlite3
import urllib.parse
import zipfile

WRITE_RE = re.compile(r"\b(delete|drop|update|insert|alter|truncate|"
                      r"create\s+table|replace\s+into)\b", re.I)


def _ro_uri(path):
    """Read-only sqlite URI with the path percent-quoted: an unquoted
    ? or # in a filename silently pointed the URI at another file."""
    return "file:%s?mode=ro" % urllib.parse.quote(path, safe="/:")
QUARTER_RE = re.compile(
    r"\b(first|second|third|fourth|1st|2nd|3rd|4th)\s+quarter\b|\bq([1-4])\b")
MONTHS = {m: i + 1 for i, m in enumerate(
    "january february march april may june july august september "
    "october november december".split())}
QNUM = {"first": 1, "second": 2, "third": 3, "fourth": 4,
        "1st": 1, "2nd": 2, "3rd": 3, "4th": 4}
# words a person says for a measure -> column-name tokens that satisfy them
MEASURE_SYNONYMS = {
    "money": ("amount", "sales", "revenue", "total"),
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
    conn = sqlite3.connect(_ro_uri(path), uri=True)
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

    def __init__(self, data_dir, path_check=None):
        self.dir = data_dir
        self.data_dir = data_dir
        self.file = os.path.join(data_dir, "databases.json")
        # The manifest is a file the process did not write this turn: a row
        # edited or imported into it can name any sqlite file. The check runs
        # again at open time, so a stored path is never a standing grant.
        self.path_check = path_check
        self.dbs = {}
        if os.path.exists(self.file):
            try:
                raw = json.load(open(self.file)) or {}
            except Exception:
                raw = {}
            if isinstance(raw, dict):
                for name, db in raw.items():
                    if not isinstance(db, dict):
                        continue
                    path = db.get("path")
                    if not isinstance(path, str) or not path:
                        continue
                    db = dict(db)
                    db["path"] = os.path.abspath(os.path.expanduser(path))
                    if not isinstance(db.get("tables"), dict):
                        db["tables"] = {}
                    self.dbs[str(name)] = db

    def _check(self, path, action="query"):
        """(ok, note) from the active policy for one concrete file."""
        if self.path_check is None:
            return True, None
        try:
            ok, note = self.path_check(path, action)
            return bool(ok), note
        except Exception as exc:      # a broken policy check fails closed
            return False, "the access check failed (%s)" % (
                type(exc).__name__,)

    def _connect(self, path, action="query"):
        """A read-only connection, after the stored path is authorised again."""
        ok, note = self._check(path, action)
        if not ok:
            raise PermissionError(note or "access denied")
        return sqlite3.connect(_ro_uri(path), uri=True)

    def _save(self):
        os.makedirs(self.dir, exist_ok=True)
        with open(self.file, "w", encoding="utf-8") as fh:
            json.dump(self.dbs, fh, indent=1, sort_keys=True)

    def connect_csv(self, path, name=None):
        """Import a CSV file as a table in a generated sqlite database.

        The owner's data arrives as files as often as databases; connecting
        either should land in the same manifest. Column roles are inferred
        from the values (ISO dates are dates, all-numeric columns are
        measures, the rest dimensions) and stored like any other manifest,
        so the question engine never treats a file differently.
        """
        ok, note = self._check(path, "connect")
        if not ok:
            return None, "access denied: %s" % (note or "not allowed")
        name = name or os.path.splitext(os.path.basename(path))[0]
        safe = re.sub(r"[^a-z0-9_]+", "_", name.lower()).strip("_") or "data"
        idir = os.path.join(self.data_dir, "dbimports")
        os.makedirs(idir, exist_ok=True)
        dbpath = os.path.join(idir, safe + ".db")
        with open(path, newline="", encoding="utf-8", errors="replace") as fh:
            rows = [r for r in csvmod.reader(fh) if r]
        if len(rows) < 2:
            return None, "%s has no data rows" % path
        header = [re.sub(r"[^a-z0-9_]+", "_", h.strip().lower()).strip("_")
                  or "col%d" % i for i, h in enumerate(rows[0])]
        _seen = {}
        for _i, _h in enumerate(header):
            if _h in _seen:
                _seen[_h] += 1
                header[_i] = "%s_%d" % (_h, _seen[_h])
            else:
                _seen[_h] = 1
        body = rows[1:]
        roles, types = {}, {}
        for j, col in enumerate(header):
            vals = [r[j] for r in body if j < len(r) and r[j] != ""]
            if vals and all(re.match(r"\d{4}-\d{2}-\d{2}", v) for v in vals):
                roles[col] = "date"
                types[col] = "TEXT"
            elif vals and all(re.match(r"-?\d+(\.\d+)?$", v.strip())
                              for v in vals):
                roles[col] = "measure"
                types[col] = "REAL" if any("." in v for v in vals) else "INTEGER"
            else:
                roles[col] = "dimension"
                types[col] = "TEXT"
        tmppath = dbpath + ".tmp%d" % os.getpid()
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(tmppath + suffix)
            except OSError:
                pass
        conn = sqlite3.connect(tmppath)
        try:
            conn.execute("CREATE TABLE %s (%s)" % (
                _qident(safe),
                ", ".join("%s %s" % (_qident(c), types[c]) for c in header)))
            ph = ", ".join("?" * len(header))
            conv = []
            for r in body:
                row = []
                for j, col in enumerate(header):
                    v = r[j] if j < len(r) else ""
                    if types[col] == "INTEGER" and v != "":
                        v = int(float(v))
                    elif types[col] == "REAL" and v != "":
                        v = float(v)
                    row.append(v if v != "" else None)
                conv.append(row)
            conn.executemany("INSERT INTO %s VALUES (%s)"
                             % (_qident(safe), ph), conv)
            conn.commit()
        except sqlite3.Error as exc:
            conn.close()
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.remove(tmppath + suffix)
                except OSError:
                    pass
            return None, "cannot import %s (%s)" % (path, exc)
        finally:
            conn.close()
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(dbpath + suffix)
            except OSError:
                pass
        os.replace(tmppath, dbpath)
        self.dbs[safe] = {"path": dbpath,
                          "tables": {safe: {"columns": roles}},
                          "source_csv": path}
        self._save()
        return safe, None

    def connect(self, path, name=None):
        path = os.path.abspath(os.path.expanduser(path))
        if not os.path.exists(path):
            return None, "no file at %s" % path
        ok, note = self._check(path, "connect")
        if not ok:
            return None, "access denied: %s" % (note or "not allowed")
        if path.lower().endswith(".csv"):
            return self.connect_csv(path, name)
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
        # listing is a read path too: a manifest entry whose stored path no
        # longer passes the policy is not shown as if it were usable
        return sorted(n for n, db in self.dbs.items()
                      if self._check(db["path"])[0])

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
        import datetime as _dt
        today = _dt.date.today()
        cur_q = (today.month - 1) // 3 + 1
        rel_year = None
        if "last quarter" in low or "previous quarter" in low:
            q = cur_q - 1
            rel_year = today.year
            if q == 0:
                q, rel_year = 4, today.year - 1
            m = None
            where.append("CAST(strftime('%m', {c}) AS INTEGER) BETWEEN ? AND ?")
            params += [(q - 1) * 3 + 1, q * 3]
            label = "Q%d" % q
        elif "this quarter" in low or "current quarter" in low:
            q = cur_q
            rel_year = today.year
            where.append("CAST(strftime('%m', {c}) AS INTEGER) BETWEEN ? AND ?")
            params += [(q - 1) * 3 + 1, q * 3]
            label = "Q%d" % q
        elif "last month" in low or "previous month" in low:
            mo = today.month - 1
            rel_year = today.year
            if mo == 0:
                mo, rel_year = 12, today.year - 1
            where.append("CAST(strftime('%m', {c}) AS INTEGER) = ?")
            params.append(mo)
            label = _dt.date(2000, mo, 1).strftime("%B")
        m = QUARTER_RE.search(low) if label is None else None
        if m:
            q = QNUM[m.group(1)] if m.group(1) else int(m.group(2))
            lo, hi = (q - 1) * 3 + 1, q * 3
            label = "Q%d" % q
            where.append(("CAST(strftime('%m', {c}) AS INTEGER) "
                          "BETWEEN ? AND ?"))
            params += [lo, hi]
        elif label is None:
            for name, num in MONTHS.items():
                if re.search(r"\b%s\b" % name, low):
                    label = name.capitalize()
                    where.append("CAST(strftime('%m', {c}) AS INTEGER) = ?")
                    params.append(num)
                    break
        my = re.search(r"\b(19|20)\d{2}\b", low)
        year = int(my.group(0)) if my else rel_year
        if year:
            where.append("CAST(strftime('%Y', {c}) AS INTEGER) = ?")
            params.append(year)
            label = ("%s %s" % (label, year)) if label else str(year)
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


    def _ask_compare(self, conn, dbname, tname, dim, measure, label, where_sql, params, compare, measure_word):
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

    def _ask_total(self, conn, dbname, tname, measure, label, where_sql, params, agg, measure_word):
            expr = "COUNT(*)" if agg == "COUNT" else \
                "%s(%s)" % (agg, _qident(measure))
            sql = "SELECT %s AS v FROM %s%s" % (
                expr, _qident(tname), where_sql)
            val = conn.execute(sql, params).fetchone()[0]
            wa = measure_word or measure
            word = {"SUM": "total", "AVG": "average",
                    "COUNT": "count"}[agg]
            answer = "%s %s%s: %s" % (
                word.capitalize(), wa,
                (" in " + label.lower()) if label else "", _fmt(val))
            return {"status": "done", "answer": answer,
                    "evidence": [{"tool": "databases", "database": dbname,
                                  "table": tname, "dimension": None,
                                  "measure": measure, "period": label,
                                  "agg": agg, "sql": sql, "value": val}]}

    def _ask_growth(self, conn, dbname, tname, dim, measure, datecol, quarters, low, measure_word):
            per_q = []
            my = re.search(r"\b(19|20)\d{2}\b", low)
            for q in quarters[:2]:
                lo, hi = (q - 1) * 3 + 1, q * 3
                wsql = (" WHERE CAST(strftime('%%m', %s) AS INTEGER) "
                        "BETWEEN ? AND ?" % _qident(datecol))
                wparams = [lo, hi]
                if my:
                    wsql += " AND CAST(strftime('%%Y', %s) AS INTEGER) = ?" \
                        % _qident(datecol)
                    wparams.append(int(my.group(0)))
                qsql = ("SELECT %s AS k, SUM(%s) AS v FROM %s%s GROUP BY %s"
                        % (_qident(dim), _qident(measure),
                           _qident(tname), wsql, _qident(dim)))
                per_q.append(("Q%d" % q,
                              {str(k): v for k, v in
                               conn.execute(qsql, wparams)}))
            (la, da), (lb, db_) = per_q[0], per_q[1]
            grows = []
            for k in sorted(set(da) | set(db_)):
                a, b = da.get(k, 0) or 0, db_.get(k, 0) or 0
                pct = ((b - a) / a * 100.0) if a else None
                grows.append([k, a, b, None if pct is None
                              else round(pct, 1)])
            grows.sort(key=lambda r: (r[3] is None,
                                      -(r[3] or 0)))
            wa = measure_word or measure
            answer = ("%s growth by %s from %s to %s:\n%s" % (
                wa.capitalize(), dim, la, lb,
                "\n".join("- %s: %s -> %s (%s)"
                          % (k, _fmt(a), _fmt(b),
                             "new" if p is None else
                             ("%+.1f%%" % p))
                          for k, a, b, p in grows)))
            return {"status": "done", "answer": answer,
                    "export": {"title": "%s growth by %s %s to %s"
                               % (wa, dim, la, lb),
                               "headers": [dim, la, lb,
                                           "change_%"],
                               "rows": grows},
                    "evidence": [{"tool": "databases",
                                  "database": dbname, "table": tname,
                                  "dimension": dim, "measure": measure,
                                  "mode": "growth", "from": la, "to": lb,
                                  "rows": grows}]}

    def _ask_single(self, conn, dbname, tname, dim, measure, datecol, label, where_sql, params, measure_word):
            sql = ("SELECT %s AS k, %s AS d, %s AS v FROM %s%s "
                   "ORDER BY v DESC LIMIT 1"
                   % (_qident(dim), _qident(datecol), _qident(measure),
                      _qident(tname), where_sql))
            hit = conn.execute(sql, params).fetchone()
            if not hit:
                return {"status": "abstain", "reason": "no_rows",
                        "detail": "no rows in %s%s match" % (
                            tname, (" for " + label) if label else "")}
            wa = measure_word or measure
            answer = "The largest single %s%s is %s on %s: %s" % (
                wa, (" in " + label.lower()) if label else "",
                hit[0], hit[1], _fmt(hit[2]))
            return {"status": "done", "answer": answer,
                    "evidence": [{"tool": "databases", "database": dbname,
                                  "table": tname, "dimension": dim,
                                  "measure": measure, "period": label,
                                  "mode": "single", "sql": sql,
                                  "row": list(hit)}]}

    def _candidates(self, low, measure_word, compare, share):
        candidates = []
        for dbname, db in self.dbs.items():
            if not self._check(db["path"])[0]:
                continue
            for tname, table in db["tables"].items():
                dims = self._find_role(low, table, "dimension")
                if share and not dims and not compare:
                    # "what share ... did Globex have" names a value, not the
                    # column: the dimension is the declared one holding it.
                    try:
                        conn = self._connect(db["path"])
                        try:
                            for col, role in table["columns"].items():
                                if role != "dimension":
                                    continue
                                vals = [str(v[0]) for v in conn.execute(
                                    "SELECT DISTINCT %s FROM %s"
                                    % (_qident(col), _qident(tname)))]
                                if any(v.lower() in low for v in vals):
                                    dims = [col]
                                    break
                        finally:
                            conn.close()
                    except Exception:
                        dims = []
                if compare and compare.group(2) and not dims:
                    # "compare Acme and Beta sales..." names values, not the
                    # column: the dimension is the declared one whose values
                    # actually contain both names.
                    names = {compare.group(1).strip(), compare.group(2).strip()}
                    try:
                        conn = self._connect(db["path"])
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
                elif meas and dates and (measure_word or "total" in low) \
                        and not re.search(r"\bwhich\s+[a-z]+", low):
                    candidates.append((dbname, db, tname, table,
                                       None, meas[0], dates[0]))
        return candidates

    def _calc(self):
        """The calc catalogue (calc/business.py), loaded by path: the same
        reader spend/tool turns use, so a named metric means one thing in
        the CLI and in a connected database."""
        mod = getattr(self, "_calc_mod", None)
        if mod is not None:
            return mod
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__))), "calc", "business.py")
        spec = importlib.util.spec_from_file_location("rebar_calc_business", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self._calc_mod = mod
        return mod

    def _named_col(self, table, role, cb):
        """The measure column playing a calc role (gains/expenses/spend)."""
        want = {cb.norm_header(a) for a in cb.ROLES[role]}
        cols = [c for c, r in table["columns"].items() if r == "measure"]
        for c in cols:
            if cb.norm_header(c) in want:
                return c
        for c in cols:
            ctoks = set(cb.norm_header(c).split())
            for a in cb.ROLES[role]:
                if set(cb.norm_header(a).split()) <= ctoks:
                    return c
        return None

    def _dim_col(self, table, role, cb):
        """The dimension column a calc group role names, or the only one."""
        want = {cb.norm_header(a) for a in cb.ROLES[role]}
        dims = [c for c, r in table["columns"].items() if r == "dimension"]
        for c in dims:
            if cb.norm_header(c) in want:
                return c
        for c in dims:
            if cb.norm_header(role) in cb.norm_header(c).split():
                return c
        return dims[0] if len(dims) == 1 else None

    def _ask_named(self, q, text, low):
        """Named calc metrics over a connected table, computed by calc itself.

        Rows are fetched (bounded) into calc's table shape and the whole
        computation — resolve, windows, cohorts, exact-decimal sums — runs
        through calc.answer, so a named metric means one thing in the CLI
        and inside a turn. Returns a done/abstain dict, or None to fall
        through to the generic ask shapes (share/growth keep their older
        paths when no table here can serve the named metric)."""
        cb = self._calc()
        metric = q["metric"]
        failures = []
        for dbname in sorted(self.dbs):
            db = self.dbs[dbname]
            if not self._check(db["path"])[0]:
                continue
            for tname in sorted(db["tables"]):
                table = db["tables"][tname]
                cols = {}
                for role in ("gains", "expenses", "spend", "visitors",
                             "conversions", "leads", "units", "received",
                             "inventory"):
                    c = self._named_col(table, role, cb)
                    if c:
                        cols[role] = c
                group_cols = {}
                for role in cb.GROUPS:
                    c = self._dim_col(table, role, cb)
                    if c and c not in group_cols.values():
                        group_cols[role] = c
                status_col = next(
                    (c for c in table["columns"]
                     if cb.norm_header(c) in
                     {cb.norm_header(a) for a in cb.ROLES.get("status", ())}),
                    None)
                score_col = next(
                    (c for c, r in table["columns"].items() if r == "measure"
                     and cb.norm_header(c) in
                     {cb.norm_header(a) for a in cb.ROLES.get("score", ())}),
                    None)
                datecol = next((c for c, r in table["columns"].items()
                                if r == "date"), None)
                if datecol is None:
                    failures.append("%s.%s has no date column" % (dbname, tname))
                    continue
                # a named group/filter role with no matching dimension column
                # is this table's ruled-out reason, not a silent fallback
                _want_role = q.get("group") or (q.get("filter") or {}).get("role")
                if _want_role and _want_role not in group_cols:
                    failures.append("%s.%s has no %s column" % (dbname, tname, _want_role))
                    continue
                conn = self._connect(db["path"])
                try:
                    want = ["%s AS _d" % _qident(datecol)]
                    keys = []
                    for role, c in cols.items():
                        want.append("%s AS %s" % (_qident(c), _qident("m_" + role)))
                        keys.append(("m_" + role, role))
                    for role, c in group_cols.items():
                        want.append("%s AS %s" % (_qident(c), _qident("g_" + role)))
                        keys.append(("g_" + role, role))
                    if status_col:
                        want.append("%s AS _status" % _qident(status_col))
                    if score_col:
                        want.append("%s AS _score" % _qident(score_col))
                    cur = conn.execute(
                        "SELECT %s FROM %s ORDER BY %s LIMIT 500001"
                        % (", ".join(want), _qident(tname), _qident(datecol)))
                    names_list = [d[0] for d in cur.description]
                    raw = cur.fetchall()
                finally:
                    conn.close()
                if len(raw) > 500000:
                    failures.append("%s.%s exceeds the 500,000-row cap for named metrics"
                                    % (dbname, tname))
                    continue
                rows = []
                for tup in raw:
                    rec = dict(zip(names_list, tup))
                    try:
                        dval = datetime.date.fromisoformat(str(rec["_d"])[:10])
                    except Exception:
                        continue
                    row = {"date": dval, "groups": {}}
                    for alias, role in keys:
                        v = rec.get(alias)
                        if alias.startswith("m_"):
                            try:
                                row[role] = Decimal(str(v or 0))
                            except Exception:
                                row[role] = Decimal(0)
                        else:
                            row["groups"][role] = "" if v is None else str(v)
                    if status_col:
                        row["status"] = ("" if rec.get("_status") is None
                                         else str(rec["_status"]))
                    if score_col:
                        try:
                            row["score"] = Decimal(str(rec.get("_score") or 0))
                        except Exception:
                            pass
                    rows.append(row)
                if not rows:
                    failures.append("%s.%s has no dated rows" % (dbname, tname))
                    continue
                synth_named = dict(cols)
                synth_named["date"] = datecol
                if status_col:
                    synth_named["status"] = status_col
                if score_col:
                    synth_named["score"] = score_col
                synth = {"rows": rows,
                         "header": [c.lower() for c in table["columns"]],
                         "named": synth_named,
                         "groups": list(group_cols.keys()),
                         "has_spend": "spend" in cols,
                         "name": tname, "path": db["path"]}
                fixed, why = cb.resolve(q, synth)
                if why:
                    failures.append("%s.%s: %s" % (dbname, tname, why))
                    continue
                payload = cb.answer(synth, fixed)
                ev_rows = [{"key": ln["group"],
                            "value": (None if ln["value"] is None
                                      else float(ln["value"])),
                            "numerator": str(ln["numerator"]),
                            "denominator": (None if ln["denominator"] is None
                                            else str(ln["denominator"]))}
                           for ln in payload["lines"]]
                out = {"status": "done", "answer": cb.text(payload),
                       "evidence": [{"tool": "databases", "database": dbname,
                                     "table": tname,
                                     "dimension": (group_cols.get(q.get("group"))
                                                   if q.get("group") else None),
                                     "metric": metric,
                                     "cost_base": fixed.get("cost_base"),
                                     "period": payload["label"],
                                     "mode": "named_metric",
                                     "rows": ev_rows}]}
                if payload.get("group"):
                    out["export"] = {
                        "title": "%s by %s" % (metric, payload["group"]),
                        "headers": [payload["group"], metric],
                        "rows": [[ln["group"],
                                  (None if ln["value"] is None
                                   else float(ln["value"]))]
                                 for ln in payload["lines"]]}
                return out
        if metric in ("share", "growth"):
            return None
        return {"status": "abstain", "reason": "no_dimension", "db_intent": True,
                "detail": "the named metric needs columns this catalogue lacks: "
                          + "; ".join(failures[:3])}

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
        try:
            _cq, _cref = self._calc().read(text)
        except Exception:
            _cq = None
        if _cq and _cq.get("metric") in ("roi", "margin", "roas", "profit", "share", "growth"):
            _got = self._ask_named(_cq, text, low)
            if _got is not None:
                return _got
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
        # business-math shape of the question, stated before any SQL exists
        agg = "SUM"
        if re.search(r"\b(average|mean|avg)\b", low):
            agg = "AVG"
        elif re.search(r"\bhow many\b", low):
            agg = "COUNT"
        topn = None
        mt = re.search(r"\btop\s+(\d+)|(\d+)\s+top\b", low)
        if mt:
            topn = int(mt.group(1) or mt.group(2))
        bottom = bool(re.search(r"\b(bottom|lowest|least|fewest|smallest)\b", low))
        mb = re.search(r"\b(?:bottom|lowest|fewest)\s+(\d+)|(\d+)\s+bottom\b", low)
        if mb:
            topn = int(mb.group(1) or mb.group(2))
        elif bottom:
            topn = 1
        by_month = bool(re.search(r"\bby month\b", low))
        quarters = []
        for mq in QUARTER_RE.finditer(low):
            q = QNUM[mq.group(1)] if mq.group(1) else int(mq.group(2))
            if q not in quarters:
                quarters.append(q)
        growth = len(quarters) >= 2 and bool(re.search(
            r"\b(growth|change|vs|versus|compared|from)\b", low))
        share = bool(re.search(r"\bshare\b", low))
        single = bool(re.search(r"\bsingle\b|\blargest (sale|order|row)\b", low))
        candidates = self._candidates(low, measure_word, compare, share)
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
        if by_month and dim is None:
            dim = "__month__"
        label, where, params = self._period(low)
        where_sql = ""
        if where:
            where_sql = " WHERE " + " AND ".join(
                w.replace("{c}", _qident(datecol)) for w in where)
        conn = self._connect(db["path"])
        try:
            if compare and compare.group(2):
                return self._ask_compare(conn, dbname, tname, dim, measure, label, where_sql, params, compare, measure_word)
            if dim is None:
                return self._ask_total(conn, dbname, tname, measure, label, where_sql, params, agg, measure_word)
            if growth:
                return self._ask_growth(conn, dbname, tname, dim, measure, datecol, quarters, low, measure_word)
            if single:
                return self._ask_single(conn, dbname, tname, dim, measure, datecol, label, where_sql, params, measure_word)
            expr = "COUNT(*)" if agg == "COUNT" else \
                "%s(%s)" % (agg, _qident(measure))
            dim_expr = ("strftime('%%Y-%%m', %s)" % _qident(datecol)) \
                if dim == "__month__" else _qident(dim)
            sql = ("SELECT %s AS k, %s AS v FROM %s%s "
                   "GROUP BY %s ORDER BY v %s"
                   % (dim_expr, expr, _qident(tname),
                      where_sql, dim_expr,
                      "ASC" if bottom else "DESC"))
            if topn:
                sql += " LIMIT %d" % int(topn)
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
        if share:
            total = sum(v for _k, v in rows)
            named, _best = None, -1
            for k, _v in rows:
                if k and len(k) > _best and re.search(
                        r"\b%s\b" % re.escape(k.lower()), low):
                    named, _best = k, len(k)
            if named is None:
                return {"status": "abstain", "reason": "no_dimension",
                        "detail": "no %s named in the question; the groups "
                                  "are %s" % (dim, ", ".join(
                                      k for k, _v in rows[:5]))}
            val = dict(rows)[named]
            pct = (val / total * 100.0) if total else 0.0
            answer = "%s had %.1f%% of %s%s (%s of %s)" % (
                named, pct, wa, when, _fmt(val), _fmt(total))
            return {"status": "done", "answer": answer,
                    "evidence": [{"tool": "databases", "database": dbname,
                                  "table": tname, "dimension": dim,
                                  "measure": measure, "period": label,
                                  "mode": "share", "sql": sql,
                                  "key": named, "value": val,
                                  "total": total, "pct": round(pct, 1)}]}
        dim_label = "month" if dim == "__month__" else dim
        grouped = bool(topn and (topn > 1 or mt or mb)) or by_month \
            or agg != "SUM" \
            or bool(re.search(r"\bby\s+%s\b" % re.escape(dim_label.lower()), low)) \
            or "how much" in low or "how many" in low
        aggword = {"SUM": wa, "AVG": "average " + wa,
                   "COUNT": "count"}[agg]
        if grouped:
            head = ("%s by %s%s" % (aggword.capitalize(), dim_label, when)) \
                if not topn else ("%s %d %s by %s%s"
                                  % ("Bottom" if bottom else "Top",
                                     len(rows), dim_label, aggword, when))
            answer = "%s:\n%s" % (
                head,
                "\n".join("- %s: %s" % (k, _fmt(v)) for k, v in rows))
            export = {"title": head,
                      "headers": [dim_label, aggword],
                      "rows": [[k, v] for k, v in rows]}
        else:
            answer = "%s had the %s %s%s: %s" % (
                rows[0][0], "least" if bottom else "most", wa, when,
                _fmt(rows[0][1]))
            if len(rows) > 1:
                answer += " (next: %s %s)" % (rows[1][0], _fmt(rows[1][1]))
            export = None
        out = {"status": "done", "answer": answer,
               "evidence": [{"tool": "databases", "database": dbname,
                             "table": tname, "dimension": dim,
                             "measure": measure, "period": label,
                             "agg": agg, "sql": sql,
                              "rows": [{"key": k, "value": v}
                                       for k, v in rows]}]}
        if export:
            out["export"] = export
        return out


# XML 1.0 cannot carry most C0 controls; one in a cell would make sheet1.xml
# unparseable and the whole workbook unopenable.
_XML_ILLEGAL = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def _xml(s):
    return (_XML_ILLEGAL.sub("", str(s))
            .replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def write_xlsx(path, headers, rows):
    """A minimal valid .xlsx from the standard library alone.

    One worksheet, inline strings for text and bare numbers for numerics -
    enough for Excel, LibreOffice and every reader in between, without a
    spreadsheet dependency in a product that otherwise runs on the stdlib.
    """
    def cell(ref, v):
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return '<c r="%s"><v>%s</v></c>' % (ref, v)
        return ('<c r="%s" t="inlineStr"><is><t>%s</t></is></c>'
                % (ref, _xml(v)))

    def colname(i):
        s = ""
        i += 1
        while i:
            i, r = divmod(i - 1, 26)
            s = chr(65 + r) + s
        return s

    sheet_rows = []
    for ri, row in enumerate([list(headers)] + [list(r) for r in rows], 1):
        cells = "".join(cell("%s%d" % (colname(ci), ri), v)
                        for ci, v in enumerate(row))
        sheet_rows.append('<row r="%d">%s</row>' % (ri, cells))
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/'
             'spreadsheetml/2006/main"><sheetData>%s</sheetData>'
             '</worksheet>' % "".join(sheet_rows))
    parts = {
        "[Content_Types].xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/'
            '2006/content-types"><Default Extension="rels" ContentType='
            '"application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/'
            'vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType='
            '"application/vnd.openxmlformats-officedocument.spreadsheetml.'
            'worksheet+xml"/></Types>',
        "_rels/.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/officeDocument" Target="xl/workbook.xml"/>'
            '</Relationships>',
        "xl/workbook.xml":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/'
            'spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.'
            'org/officeDocument/2006/relationships"><sheets><sheet name="Sheet1" '
            'sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels":
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/'
            'package/2006/relationships"><Relationship Id="rId1" Type='
            '"http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>',
        "xl/worksheets/sheet1.xml": sheet,
    }
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, body in parts.items():
            zf.writestr(name, body)


def _fmt(v):
    if isinstance(v, float) and v == int(v):
        return str(int(v))
    return str(v)
