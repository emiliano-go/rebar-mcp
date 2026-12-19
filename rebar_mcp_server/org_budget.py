"""Durable reserve/commit budgets for an organisation and its members.

A budget is a named unit (turns, proactive runs, LLM units, cost, storage)
with a limit per scope and per period. The scope is a string such as
``org:acme`` or ``member:acme:alice``; a reservation always names every scope
it must satisfy, so one member's turn is checked against both the member's
allowance and the organisation's.

The ledger is one SQLite database per organisation (``orgs/<org>/budget.db``).
SQLite gives the two properties a counter cache cannot:

* one writer at a time across processes (``BEGIN IMMEDIATE``), so two server
  processes can never both see "one left";
* a reservation survives a crash as a lease with an expiry. A crashed worker
  never loses its hold early, and a dead hold is reclaimed once the lease
  expires instead of leaking forever.

The invariant every operation preserves is::

    used(scope, unit, period) + reserved(scope, unit, period) <= limit

``reserved`` is the sum of live (unexpired) leases. A lease is reserved with
:meth:`BudgetStore.reserve`, then either :meth:`BudgetStore.commit` (with the
amount actually spent, never more than reserved) or
:meth:`BudgetStore.release`. :meth:`BudgetStore.spend` is reserve+commit for a
caller that has nothing to hold across work, and :meth:`BudgetStore.hold` is a
context manager for a caller that does.
"""
import contextlib
import os
import sqlite3
import threading
import time
import uuid

#: Units the organisation layer knows how to name. Any other non-empty unit
#: still works; the list is what settings validate and reports label.
BUDGET_UNITS = ("turns", "proactive_runs", "llm_units", "cost_micros",
                "storage_bytes")
#: Periods a limit may use. ``total`` never resets; the rest are UTC windows.
BUDGET_PERIODS = ("total", "minute", "hour", "day")
DEFAULT_PERIOD = "total"
DEFAULT_LEASE_SECONDS = 60
MAX_LEASE_SECONDS = 86400
MAX_AMOUNT = 10 ** 12

_SCHEMA = """
CREATE TABLE IF NOT EXISTS limits(
  scope TEXT NOT NULL, unit TEXT NOT NULL, period TEXT NOT NULL,
  limit_value INTEGER NOT NULL,
  PRIMARY KEY(scope, unit, period));
CREATE TABLE IF NOT EXISTS usage(
  scope TEXT NOT NULL, unit TEXT NOT NULL, period_key TEXT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(scope, unit, period_key));
CREATE TABLE IF NOT EXISTS leases(
  id TEXT PRIMARY KEY, unit TEXT NOT NULL, amount INTEGER NOT NULL,
  committed INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL,
  actor TEXT, request_id TEXT, created REAL NOT NULL,
  expires REAL NOT NULL, finished REAL);
CREATE UNIQUE INDEX IF NOT EXISTS lease_request
  ON leases(request_id) WHERE request_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS lease_scopes(
  lease_id TEXT NOT NULL, scope TEXT NOT NULL,
  PRIMARY KEY(lease_id, scope));
CREATE TABLE IF NOT EXISTS lease_periods(
  lease_id TEXT NOT NULL, scope TEXT NOT NULL, unit TEXT NOT NULL,
  period_key TEXT NOT NULL, amount INTEGER NOT NULL,
  PRIMARY KEY(lease_id, scope, unit, period_key));
CREATE TABLE IF NOT EXISTS events(
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, kind TEXT NOT NULL,
  scopes TEXT, unit TEXT, amount INTEGER, lease TEXT, actor TEXT,
  detail TEXT);
"""

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
_INITIALISED = set()


class BudgetError(Exception):
    """A refused budget operation, with a machine-readable code."""

    code = "budget_error"

    def __init__(self, message, **extra):
        super().__init__(message)
        self.message = message
        self.extra = extra

    def payload(self):
        out = {"ok": False, "code": self.code, "error": self.message}
        out.update(self.extra)
        return out


class BudgetExceeded(BudgetError):
    """A reservation would push one scope past its limit."""

    code = "budget_exceeded"


def _local_lock(path):
    """The process-local lock for one ledger path.

    SQLite already serialises writers across processes; this lock keeps threads
    of one process from queueing on its busy timeout.
    """
    key = os.path.abspath(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.RLock()
        return lock


def _as_int(value, name, low=0, high=MAX_AMOUNT):
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise BudgetError("%s must be a whole number" % name,
                          field=name) from None
    if number < low or number > high:
        raise BudgetError("%s is out of range" % name, field=name)
    return number


def _valid_scope(scope):
    """A colon-separated scope with no empty or dot segments, or None."""
    text = str(scope or "")
    if not text or len(text) > 200 or "\x00" in text:
        return None
    if any(part in ("", ".", "..") for part in text.split(":")):
        return None
    return text


def _valid_unit(unit):
    text = str(unit or "").strip()
    if not text or len(text) > 40:
        return None
    if any(ch not in "abcdefghijklmnopqrstuvwxyz0123456789_-" for ch in text):
        return None
    return text


def org_scope(org):
    return "org:%s" % org


def member_scope(org, uid):
    return "member:%s:%s" % (org, uid)


def period_key(period, when=None):
    """The bucket a limit of this period applies to, in UTC."""
    now = time.time() if when is None else float(when)
    if period == "total":
        return "total"
    if period == "minute":
        return "m%d" % int(now // 60)
    if period == "hour":
        return "h%d" % int(now // 3600)
    if period == "day":
        return time.strftime("%Y-%m-%d", time.gmtime(now))
    raise BudgetError("unknown period: %s" % period, period=period)


def _retry_after(period, when=None):
    now = time.time() if when is None else float(when)
    if period == "minute":
        return max(1, 60 - int(now) % 60)
    if period == "hour":
        return max(1, 3600 - int(now) % 3600)
    if period == "day":
        return max(1, 86400 - int(now) % 86400)
    return None


class BudgetStore:
    """One organisation's durable budget ledger.

    Every public method is safe to call from several threads and several
    processes at once. It returns JSON-ready dicts and raises
    :class:`BudgetError` (a refusal with a code) rather than returning a
    half-written ledger.
    """

    def __init__(self, path):
        if not path:
            raise ValueError("a budget store needs a database path")
        self.path = os.path.abspath(path)

    # -- connection and transactions -----------------------------------
    def _connect(self):
        directory = os.path.dirname(self.path) or "."
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fresh = not os.path.exists(self.path)
        conn = sqlite3.connect(self.path, timeout=30.0,
                               isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        # Schema and journal mode are per database, not per operation: doing
        # them on every call would take a write lock for nothing.
        if fresh or self.path not in _INITIALISED:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            conn.executescript(_SCHEMA)
            _INITIALISED.add(self.path)
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @contextlib.contextmanager
    def _write(self):
        """One serialised write transaction, across threads and processes."""
        with _local_lock(self.path):
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
                conn.execute("COMMIT")
            finally:
                conn.close()

    @contextlib.contextmanager
    def _read(self):
        with _local_lock(self.path):
            conn = self._connect()
            try:
                yield conn
            finally:
                conn.close()

    # -- limits --------------------------------------------------------
    def set_limit(self, scope, unit, period=DEFAULT_PERIOD, limit=None):
        """Set (or, with ``limit=None``, remove) one scope's limit."""
        scope, unit = _valid_scope(scope), _valid_unit(unit)
        if scope is None or unit is None:
            raise BudgetError("invalid scope or unit")
        period = str(period or DEFAULT_PERIOD)
        if period not in BUDGET_PERIODS:
            raise BudgetError("period must be one of %s"
                              % ", ".join(BUDGET_PERIODS), period=period)
        with self._write() as conn:
            if limit is None:
                conn.execute("DELETE FROM limits WHERE scope=? AND unit=? "
                             "AND period=?", (scope, unit, period))
            else:
                value = _as_int(limit, "limit")
                conn.execute(
                    "INSERT INTO limits(scope, unit, period, limit_value) "
                    "VALUES (?,?,?,?) ON CONFLICT(scope, unit, period) "
                    "DO UPDATE SET limit_value=excluded.limit_value",
                    (scope, unit, period, value))
        return {"ok": True, "scope": scope, "unit": unit, "period": period,
                "limit": None if limit is None else int(limit)}

    def limits(self, scope=None, unit=None):
        sql = "SELECT scope, unit, period, limit_value FROM limits"
        where, args = [], []
        if scope is not None:
            where.append("scope=?")
            args.append(str(scope))
        if unit is not None:
            where.append("unit=?")
            args.append(str(unit))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY scope, unit, period"
        with self._read() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def lease(self, lease_id):
        """One lease as it was written, or None: who holds it, what it covers.

        The ledger is the authority on a hold's owner; a caller checking that
        a commit or release comes from the person who made it reads here
        instead of trusting the request.
        """
        with self._read() as conn:
            return self._lease_dict(conn, str(lease_id or ""))

    # -- leases --------------------------------------------------------
    def _reclaim(self, conn, now):
        rows = conn.execute(
            "SELECT id FROM leases WHERE state='active' AND expires<=?",
            (now,)).fetchall()
        for row in rows:
            conn.execute("UPDATE leases SET state='expired', finished=? "
                         "WHERE id=?", (now, row["id"]))
        if rows:
            conn.execute(
                "INSERT INTO events(ts, kind, detail) VALUES (?,?,?)",
                (now, "reclaim", "%d expired lease(s)" % len(rows)))
        return len(rows)

    def _lease_dict(self, conn, lease_id):
        row = conn.execute("SELECT * FROM leases WHERE id=?",
                           (lease_id,)).fetchone()
        if row is None:
            return None
        scopes = [r["scope"] for r in conn.execute(
            "SELECT scope FROM lease_scopes WHERE lease_id=? ORDER BY scope",
            (lease_id,))]
        return {"ok": True, "lease": row["id"], "unit": row["unit"],
                "amount": int(row["amount"]),
                "committed": int(row["committed"]),
                "state": row["state"], "scopes": scopes,
                "actor": row["actor"], "request_id": row["request_id"],
                "created": row["created"], "expires": row["expires"]}

    def _admit(self, conn, scopes, unit, amount, now):
        """The (scope, period_key) rows a reservation of ``amount`` consumes.

        Raises :class:`BudgetExceeded` if any one of them would pass its
        limit. Must run inside the write transaction that inserts the lease,
        so the read of used and reserved cannot go stale.
        """
        admitted = []
        for scope in scopes:
            rows = conn.execute(
                "SELECT period, limit_value FROM limits WHERE scope=? AND unit=?",
                (scope, unit)).fetchall()
            for row in rows:
                key = period_key(row["period"], now)
                used = conn.execute(
                    "SELECT used FROM usage WHERE scope=? AND unit=? "
                    "AND period_key=?", (scope, unit, key)).fetchone()
                used = int(used["used"]) if used else 0
                reserved = conn.execute(
                    "SELECT COALESCE(SUM(lp.amount),0) AS n FROM lease_periods lp "
                    "JOIN leases l ON l.id=lp.lease_id AND l.state='active' "
                    "WHERE lp.scope=? AND lp.unit=? AND lp.period_key=?",
                    (scope, unit, key)).fetchone()["n"]
                reserved = int(reserved)
                limit = int(row["limit_value"])
                if used + reserved + amount > limit:
                    remaining = max(0, limit - used - reserved)
                    raise BudgetExceeded(
                        "%s is out of %s for %s (%s)" % (
                            scope, unit, row["period"], key),
                        scope=scope, unit=unit, period=row["period"],
                        period_key=key, limit=limit, used=used,
                        reserved=reserved, remaining=remaining,
                        retry_after=_retry_after(row["period"], now))
                admitted.append((scope, key, row["period"]))
        return admitted

    def reserve(self, scopes, unit, amount=1, lease_seconds=None,
                actor=None, request_id=None):
        """Hold ``amount`` of ``unit`` across every scope until commit/release.

        The hold is all-or-nothing: if any scope would pass its limit, nothing
        is written. With ``request_id`` the call is idempotent - a retry
        returns the existing lease instead of double-charging.
        """
        if isinstance(scopes, str):
            scopes = [scopes]
        clean = sorted({s for s in (_valid_scope(x) for x in scopes or []) if s})
        if not clean:
            raise BudgetError("at least one scope is required")
        unit = _valid_unit(unit)
        if unit is None:
            raise BudgetError("invalid unit")
        amount = _as_int(amount, "amount", low=1)
        lease_seconds = _as_int(
            DEFAULT_LEASE_SECONDS if lease_seconds is None else lease_seconds,
            "lease_seconds", low=1, high=MAX_LEASE_SECONDS)
        request_id = None if request_id is None else str(request_id)[:200]
        now = time.time()
        with self._write() as conn:
            self._reclaim(conn, now)
            if request_id is not None:
                row = conn.execute("SELECT id FROM leases WHERE request_id=?",
                                   (request_id,)).fetchone()
                if row is not None:
                    got = self._lease_dict(conn, row["id"])
                    if got["state"] == "expired":
                        # The first attempt died before it could commit or
                        # release. A retry with the same request id re-arms
                        # the row after a fresh admission check, so a crash
                        # costs one lease duration and never a lost request.
                        admitted = self._admit(conn, clean, unit, amount, now)
                        conn.execute("DELETE FROM lease_periods WHERE lease_id=?",
                                     (row["id"],))
                        conn.execute("DELETE FROM lease_scopes WHERE lease_id=?",
                                     (row["id"],))
                        conn.execute(
                            "UPDATE leases SET unit=?, amount=?, state='active', "
                            "created=?, expires=?, finished=NULL WHERE id=?",
                            (unit, amount, now, now + lease_seconds, row["id"]))
                        conn.executemany(
                            "INSERT INTO lease_scopes(lease_id, scope) "
                            "VALUES (?,?)",
                            [(row["id"], scope) for scope in clean])
                        conn.executemany(
                            "INSERT INTO lease_periods(lease_id, scope, unit, "
                            "period_key, amount) VALUES (?,?,?,?,?)",
                            [(row["id"], scope, unit, key, amount)
                             for scope, key, _period in admitted])
                        got = self._lease_dict(conn, row["id"])
                        got["rearmed"] = True
                        return got
                    got["idempotent"] = True
                    return got
            admitted = self._admit(conn, clean, unit, amount, now)
            lease_id = "ls_" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO leases(id, unit, amount, committed, state, actor, "
                "request_id, created, expires) VALUES (?,?,?,0,'active',?,?,?,?)",
                (lease_id, unit, amount, actor, request_id, now,
                 now + lease_seconds))
            conn.executemany(
                "INSERT INTO lease_scopes(lease_id, scope) VALUES (?,?)",
                [(lease_id, scope) for scope in clean])
            conn.executemany(
                "INSERT INTO lease_periods(lease_id, scope, unit, period_key, "
                "amount) VALUES (?,?,?,?,?)",
                [(lease_id, scope, unit, key, amount)
                 for scope, key, _period in admitted])
            conn.execute(
                "INSERT INTO events(ts, kind, scopes, unit, amount, lease, "
                "actor) VALUES (?,?,?,?,?,?,?)",
                (now, "reserve", ",".join(clean), unit, amount, lease_id,
                 actor))
            out = self._lease_dict(conn, lease_id)
            out["periods"] = [{"scope": s, "period": p, "period_key": k}
                              for s, k, p in admitted]
            return out

    def commit(self, lease_id, amount=None, actor=None):
        """Turn a hold into used budget; ``amount`` may not exceed the hold."""
        lease_id = str(lease_id or "")
        now = time.time()
        with self._write() as conn:
            self._reclaim(conn, now)
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None:
                raise BudgetError("no such lease", lease=lease_id)
            if row["state"] == "committed":
                out = self._lease_dict(conn, lease_id)
                out["idempotent"] = True
                return out
            if row["state"] != "active":
                raise BudgetError("lease is %s" % row["state"],
                                  lease=lease_id, state=row["state"])
            reserved = int(row["amount"])
            actual = reserved if amount is None else _as_int(amount, "amount")
            if actual > reserved:
                raise BudgetExceeded(
                    "cannot commit more than was reserved",
                    lease=lease_id, reserved=reserved, amount=actual)
            for period in conn.execute(
                    "SELECT scope, unit, period_key FROM lease_periods "
                    "WHERE lease_id=?", (lease_id,)).fetchall():
                conn.execute(
                    "INSERT INTO usage(scope, unit, period_key, used) "
                    "VALUES (?,?,?,?) ON CONFLICT(scope, unit, period_key) "
                    "DO UPDATE SET used=used+excluded.used",
                    (period["scope"], period["unit"], period["period_key"],
                     actual))
            conn.execute(
                "UPDATE leases SET state='committed', committed=?, finished=? "
                "WHERE id=?", (actual, now, lease_id))
            conn.execute(
                "INSERT INTO events(ts, kind, unit, amount, lease, actor) "
                "VALUES (?,?,?,?,?,?)",
                (now, "commit", row["unit"], actual, lease_id, actor))
            return self._lease_dict(conn, lease_id)

    def release(self, lease_id, reason=None, actor=None):
        """Give a hold back without spending it."""
        lease_id = str(lease_id or "")
        now = time.time()
        with self._write() as conn:
            row = conn.execute("SELECT * FROM leases WHERE id=?",
                               (lease_id,)).fetchone()
            if row is None:
                raise BudgetError("no such lease", lease=lease_id)
            if row["state"] == "released":
                out = self._lease_dict(conn, lease_id)
                out["idempotent"] = True
                return out
            if row["state"] != "active":
                raise BudgetError("lease is %s" % row["state"],
                                  lease=lease_id, state=row["state"])
            conn.execute(
                "UPDATE leases SET state='released', finished=? WHERE id=?",
                (now, lease_id))
            conn.execute(
                "INSERT INTO events(ts, kind, unit, amount, lease, actor, "
                "detail) VALUES (?,?,?,?,?,?,?)",
                (now, "release", row["unit"], int(row["amount"]), lease_id,
                 actor, reason))
            return self._lease_dict(conn, lease_id)

    def spend(self, scopes, unit, amount=1, actor=None):
        """Reserve and commit in one transaction (nothing is held after)."""
        if isinstance(scopes, str):
            scopes = [scopes]
        clean = sorted({s for s in (_valid_scope(x) for x in scopes or []) if s})
        if not clean:
            raise BudgetError("at least one scope is required")
        unit = _valid_unit(unit)
        if unit is None:
            raise BudgetError("invalid unit")
        amount = _as_int(amount, "amount", low=1)
        now = time.time()
        with self._write() as conn:
            self._reclaim(conn, now)
            admitted = self._admit(conn, clean, unit, amount, now)
            for scope, key, _period in admitted:
                conn.execute(
                    "INSERT INTO usage(scope, unit, period_key, used) "
                    "VALUES (?,?,?,?) ON CONFLICT(scope, unit, period_key) "
                    "DO UPDATE SET used=used+excluded.used",
                    (scope, unit, key, amount))
            conn.execute(
                "INSERT INTO events(ts, kind, scopes, unit, amount, actor) "
                "VALUES (?,?,?,?,?,?)",
                (now, "spend", ",".join(clean), unit, amount, actor))
            return {"ok": True, "unit": unit, "amount": amount,
                    "scopes": clean}

    @contextlib.contextmanager
    def hold(self, scopes, unit, amount=1, lease_seconds=None, actor=None,
             request_id=None):
        """Reserve for the duration of a block, commit on success.

        A failing block releases the hold before re-raising, so nothing is
        left reserved for work that did not finish.
        """
        lease = self.reserve(scopes, unit, amount=amount,
                             lease_seconds=lease_seconds, actor=actor,
                             request_id=request_id)
        try:
            yield lease
        except BaseException:
            with contextlib.suppress(BudgetError):
                self.release(lease["lease"], reason="caller failed",
                             actor=actor)
            raise
        else:
            self.commit(lease["lease"], actor=actor)

    # -- reporting -----------------------------------------------------
    def reclaim_expired(self):
        now = time.time()
        with self._write() as conn:
            return {"ok": True, "reclaimed": self._reclaim(conn, now)}

    def usage(self, scope=None, unit=None):
        sql = ("SELECT scope, unit, period_key, used FROM usage")
        where, args = [], []
        if scope is not None:
            where.append("scope=?")
            args.append(str(scope))
        if unit is not None:
            where.append("unit=?")
            args.append(str(unit))
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY scope, unit, period_key"
        with self._read() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def active_leases(self, scope=None):
        sql = ("SELECT l.id, l.unit, l.amount, l.actor, l.expires FROM leases l")
        args = []
        if scope is not None:
            sql += " JOIN lease_scopes s ON s.lease_id=l.id AND s.scope=?"
            args.append(str(scope))
        sql += " WHERE l.state='active' ORDER BY l.expires"
        with self._read() as conn:
            return [dict(row) for row in conn.execute(sql, args)]

    def report(self, scope=None, now=None):
        """Limits, used and reserved for every scope, with what is left.

        Reserved is computed for the current period bucket only, so an
        expired or previous-minute hold never hides availability.
        """
        now = time.time() if now is None else float(now)
        with self._read() as conn:
            sql = "SELECT scope, unit, period, limit_value FROM limits"
            args = []
            if scope is not None:
                sql += " WHERE scope=?"
                args.append(str(scope))
            sql += " ORDER BY scope, unit, period"
            rows = []
            for row in conn.execute(sql, args):
                key = period_key(row["period"], now)
                used = conn.execute(
                    "SELECT used FROM usage WHERE scope=? AND unit=? "
                    "AND period_key=?",
                    (row["scope"], row["unit"], key)).fetchone()
                reserved = conn.execute(
                    "SELECT COALESCE(SUM(lp.amount),0) AS n FROM lease_periods lp "
                    "JOIN leases l ON l.id=lp.lease_id AND l.state='active' "
                    "AND l.expires > ? "
                    "WHERE lp.scope=? AND lp.unit=? AND lp.period_key=?",
                    (now, row["scope"], row["unit"], key)).fetchone()["n"]
                limit = int(row["limit_value"])
                used, reserved = int(used["used"]) if used else 0, int(reserved)
                rows.append({
                    "scope": row["scope"], "unit": row["unit"],
                    "period": row["period"], "period_key": key,
                    "limit": limit, "used": used, "reserved": reserved,
                    "remaining": max(0, limit - used - reserved)})
            active = conn.execute(
                "SELECT COUNT(*) AS n FROM leases WHERE state='active' "
                "AND expires > ?", (now,)).fetchone()["n"]
            return {"ok": True, "now": now, "rows": rows,
                    "active_leases": int(active)}
