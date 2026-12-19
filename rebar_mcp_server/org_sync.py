"""Offline outbox and monotonic ACL merge for an organisation.

Organisation membership is an ACL, and a person may be offline for a long
time. Two replicas that edit a members list and merge it back must not let a
stale copy undo a revocation: the measured failure of last-writer-wins is
that the offline writer's wall clock is newer than the revocation, so the
revoked member is granted again by their own stale grant.

This store keeps three things per organisation in ``orgs/<org>/sync.db``:

* an **ACL state** per subject with a per-subject ``epoch``, a per-origin
  ``seq`` and a ``tombstone`` flag;
* an **outbox** of local operations waiting to reach the other replica;
* an **applied** log and a **conflicts** inbox for operations that arrived
  and were either merged or refused, with the reason.

The merge rule is monotonic, not clock-based:

* a revocation is a tombstone at ``epoch + 1``; a grant whose epoch is not
  greater than the tombstone's is refused forever (no resurrection);
* a later explicit re-grant bumps the epoch again, so only an administrator
  who saw the revocation can restore the member;
* concurrent grants at the same epoch are ordered by ``(epoch, seq, origin)``
  and the losing value is reported as a conflict instead of vanishing.

Ops are plain JSON objects, so the transport is whatever the deployment has
(file drop, HTTP, queue)::

    {"op_id": "laptop-7", "origin": "laptop", "seq": 7, "epoch": 2,
     "kind": "revoke", "subject": "bob", "role": null}
"""
import os
import sqlite3
import threading
import time

SYNC_KINDS = ("grant", "revoke", "invite_revoke")
SYNC_ROLES = ("viewer", "member", "admin", "owner")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS acl(
  subject TEXT PRIMARY KEY, role TEXT, epoch INTEGER NOT NULL,
  seq INTEGER NOT NULL, origin TEXT NOT NULL, tombstone INTEGER NOT NULL
  DEFAULT 0, updated TEXT);
CREATE TABLE IF NOT EXISTS invite_tombstones(
  invite TEXT PRIMARY KEY, epoch INTEGER NOT NULL, seq INTEGER NOT NULL,
  origin TEXT NOT NULL, updated TEXT);
CREATE TABLE IF NOT EXISTS outbox(
  op_id TEXT PRIMARY KEY, kind TEXT NOT NULL, subject TEXT NOT NULL,
  role TEXT, epoch INTEGER NOT NULL, seq INTEGER NOT NULL,
  origin TEXT NOT NULL, created TEXT NOT NULL, state TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS applied(
  op_id TEXT PRIMARY KEY, origin TEXT, seq INTEGER, kind TEXT,
  subject TEXT, epoch INTEGER, outcome TEXT NOT NULL, reason TEXT,
  received TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS conflicts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, op_id TEXT, reason TEXT NOT NULL,
  detail TEXT, created TEXT NOT NULL, resolved INTEGER NOT NULL DEFAULT 0);
"""

_LOCKS = {}
_LOCKS_GUARD = threading.Lock()
_INITIALISED = set()


def _local_lock(path):
    key = os.path.abspath(path)
    with _LOCKS_GUARD:
        lock = _LOCKS.get(key)
        if lock is None:
            lock = _LOCKS[key] = threading.RLock()
        return lock


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _valid_subject(subject):
    text = str(subject or "")
    if not text or len(text) > 200 or "\x00" in text:
        return None
    if any(part in ("", ".", "..") for part in text.split("/")):
        return None
    return text


class SyncError(Exception):
    """A refused sync operation, with a machine-readable code."""

    def __init__(self, code, message, **extra):
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra

    def payload(self):
        out = {"ok": False, "code": self.code, "error": self.message}
        out.update(self.extra)
        return out


class OrgSyncStore:
    """One organisation's outbox and merge state."""

    def __init__(self, path, origin=None):
        if not path:
            raise ValueError("a sync store needs a database path")
        self.path = os.path.abspath(path)
        self.origin = origin

    # -- connection ----------------------------------------------------
    def _connect(self):
        os.makedirs(os.path.dirname(self.path) or ".", mode=0o700,
                    exist_ok=True)
        fresh = not os.path.exists(self.path)
        conn = sqlite3.connect(self.path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        if fresh or self.path not in _INITIALISED:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
            except sqlite3.DatabaseError:
                pass
            conn.executescript(_SCHEMA)
            _INITIALISED.add(self.path)
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    class _Txn:
        def __init__(self, store):
            self.store = store

        def __enter__(self):
            self.lock = _local_lock(self.store.path)
            self.lock.acquire()
            self.conn = self.store._connect()
            self.conn.execute("BEGIN IMMEDIATE")
            return self.conn

        def __exit__(self, exc_type, exc, tb):
            try:
                if exc_type is None:
                    self.conn.execute("COMMIT")
                else:
                    self.conn.execute("ROLLBACK")
            finally:
                self.conn.close()
                self.lock.release()
            return False

    def _write(self):
        return self._Txn(self)

    # -- meta ----------------------------------------------------------
    @staticmethod
    def _meta(conn):
        rows = {row["key"]: row["value"]
                for row in conn.execute("SELECT key, value FROM meta")}
        return {"origin": rows.get("origin") or "",
                "epoch": int(rows.get("epoch") or 0),
                "seq": int(rows.get("seq") or 0)}

    @staticmethod
    def _set_meta(conn, **values):
        for key, value in values.items():
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)))

    def configure(self, origin=None, epoch=None):
        """Name this replica and/or raise the tenant-wide revocation floor.

        The epoch only ever moves forward: a caller cannot lower it and make
        an old grant current again.
        """
        with self._write() as conn:
            meta = self._meta(conn)
            if origin is not None:
                text = str(origin).strip()[:64]
                if not text or "/" in text or "\x00" in text:
                    raise SyncError("invalid_origin", "invalid origin name")
                self._set_meta(conn, origin=text)
            if epoch is not None:
                try:
                    wanted = int(epoch)
                except (TypeError, ValueError):
                    raise SyncError("invalid_epoch",
                                    "epoch must be a whole number") from None
                if wanted < meta["epoch"]:
                    raise SyncError(
                        "epoch_regression",
                        "epoch cannot go backwards (%d < %d)"
                        % (wanted, meta["epoch"]))
                self._set_meta(conn, epoch=wanted)
            new = self._meta(conn)
            return {"ok": True, "origin": new["origin"],
                    "epoch": new["epoch"], "seq": new["seq"]}

    # -- local operations ---------------------------------------------
    def _enqueue(self, conn, meta, kind, subject, role, epoch, seq, origin):
        op_id = "%s:%d" % (origin, seq)
        conn.execute(
            "INSERT OR IGNORE INTO outbox(op_id, kind, subject, role, epoch, "
            "seq, origin, created, state) VALUES (?,?,?,?,?,?,?,?,'pending')",
            (op_id, kind, subject, role, epoch, seq, origin, _now()))
        # The local op is already applied here; remembering it makes a merge
        # of our own exported ops a duplicate instead of a second write.
        conn.execute(
            "INSERT OR IGNORE INTO applied(op_id, origin, seq, kind, subject, "
            "epoch, outcome, reason, received) VALUES (?,?,?,?,?,?,?,?,?)",
            (op_id, origin, seq, kind, subject, epoch, "local", None, _now()))
        return {"op_id": op_id, "kind": kind, "subject": subject,
                "role": role, "epoch": epoch, "seq": seq, "origin": origin}

    def _origin(self, conn):
        meta = self._meta(conn)
        origin = meta["origin"] or self.origin or ""
        if not origin:
            raise SyncError(
                "origin_required",
                "configure the replica's origin before recording operations")
        return meta, origin

    def local_grant(self, subject, role):
        subject = _valid_subject(subject)
        if subject is None:
            raise SyncError("invalid_subject", "invalid subject")
        role = str(role or "member")
        if role not in SYNC_ROLES:
            raise SyncError("invalid_role", "role must be one of %s"
                            % ", ".join(SYNC_ROLES))
        with self._write() as conn:
            meta, origin = self._origin(conn)
            row = conn.execute("SELECT * FROM acl WHERE subject=?",
                               (subject,)).fetchone()
            epoch = max(int(row["epoch"]) if row else 0, meta["epoch"])
            if row is not None and int(row["tombstone"]):
                epoch = max(epoch, int(row["epoch"]) + 1)
            seq = meta["seq"] + 1
            # A per-subject revocation raises that subject's epoch only.
            # Raising the tenant-wide floor here would make every unrelated
            # offline grant look stale after one member was removed.
            self._set_meta(conn, seq=seq)
            conn.execute(
                "INSERT INTO acl(subject, role, epoch, seq, origin, tombstone, "
                "updated) VALUES (?,?,?,?,?,0,?) ON CONFLICT(subject) DO "
                "UPDATE SET role=excluded.role, epoch=excluded.epoch, "
                "seq=excluded.seq, origin=excluded.origin, tombstone=0, "
                "updated=excluded.updated",
                (subject, role, epoch, seq, origin, _now()))
            return {"ok": True,
                    "op": self._enqueue(conn, meta, "grant", subject, role,
                                        epoch, seq, origin)}

    def local_revoke(self, subject):
        subject = _valid_subject(subject)
        if subject is None:
            raise SyncError("invalid_subject", "invalid subject")
        with self._write() as conn:
            meta, origin = self._origin(conn)
            row = conn.execute("SELECT * FROM acl WHERE subject=?",
                               (subject,)).fetchone()
            epoch = max(int(row["epoch"]) if row else 0, meta["epoch"]) + 1
            seq = meta["seq"] + 1
            # A per-subject revocation raises that subject's epoch only.
            # Raising the tenant-wide floor here would make every unrelated
            # offline grant look stale after one member was removed.
            self._set_meta(conn, seq=seq)
            conn.execute(
                "INSERT INTO acl(subject, role, epoch, seq, origin, tombstone, "
                "updated) VALUES (?,NULL,?,?,?,1,?) ON CONFLICT(subject) DO "
                "UPDATE SET role=NULL, epoch=excluded.epoch, seq=excluded.seq, "
                "origin=excluded.origin, tombstone=1, updated=excluded.updated",
                (subject, epoch, seq, origin, _now()))
            return {"ok": True,
                    "op": self._enqueue(conn, meta, "revoke", subject, None,
                                        epoch, seq, origin)}

    def local_invite_revoke(self, invite):
        invite = _valid_subject(invite)
        if invite is None:
            raise SyncError("invalid_subject", "invalid invite id")
        with self._write() as conn:
            meta, origin = self._origin(conn)
            row = conn.execute(
                "SELECT * FROM invite_tombstones WHERE invite=?",
                (invite,)).fetchone()
            epoch = max(int(row["epoch"]) if row else 0, meta["epoch"]) + 1
            seq = meta["seq"] + 1
            # A per-subject revocation raises that subject's epoch only.
            # Raising the tenant-wide floor here would make every unrelated
            # offline grant look stale after one member was removed.
            self._set_meta(conn, seq=seq)
            conn.execute(
                "INSERT INTO invite_tombstones(invite, epoch, seq, origin, "
                "updated) VALUES (?,?,?,?,?) ON CONFLICT(invite) DO UPDATE SET "
                "epoch=excluded.epoch, seq=excluded.seq, "
                "origin=excluded.origin, updated=excluded.updated",
                (invite, epoch, seq, origin, _now()))
            return {"ok": True,
                    "op": self._enqueue(conn, meta, "invite_revoke", invite,
                                        None, epoch, seq, origin)}

    # -- outbox --------------------------------------------------------
    def pending(self, limit=50):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT op_id, kind, subject, role, epoch, seq, origin, "
                "created, state FROM outbox WHERE state='pending' "
                "ORDER BY origin, seq LIMIT ?", (max(1, int(limit)),)).fetchall()
            return {"ok": True, "ops": [dict(row) for row in rows],
                    "count": len(rows)}

    def ack(self, op_ids):
        ids = [str(x) for x in (op_ids or []) if str(x)]
        with self._write() as conn:
            changed = 0
            for op_id in ids:
                cur = conn.execute(
                    "UPDATE outbox SET state='acked' WHERE op_id=? "
                    "AND state='pending'", (op_id,))
                changed += cur.rowcount
            return {"ok": True, "acked": changed,
                    "unknown": max(0, len(ids) - changed)}

    def outbox(self, state=None, limit=200):
        sql = ("SELECT op_id, kind, subject, role, epoch, seq, origin, "
               "created, state FROM outbox")
        args = []
        if state is not None:
            sql += " WHERE state=?"
            args.append(str(state))
        sql += " ORDER BY origin, seq LIMIT ?"
        args.append(max(1, int(limit)))
        with self._connect() as conn:
            rows = conn.execute(sql, args).fetchall()
            return {"ok": True, "ops": [dict(row) for row in rows],
                    "count": len(rows)}

    # -- merge ---------------------------------------------------------
    def _record(self, conn, op, outcome, reason=None):
        conn.execute(
            "INSERT OR REPLACE INTO applied(op_id, origin, seq, kind, subject, "
            "epoch, outcome, reason, received) VALUES (?,?,?,?,?,?,?,?,?)",
            (op["op_id"], op["origin"], op["seq"], op["kind"], op["subject"],
             op["epoch"], outcome, reason, _now()))
        if outcome == "conflict":
            conn.execute(
                "INSERT INTO conflicts(op_id, reason, detail, created) "
                "VALUES (?,?,?,?)",
                (op["op_id"], reason,
                 "%s %s epoch=%s seq=%s origin=%s" % (
                     op["kind"], op["subject"], op["epoch"], op["seq"],
                     op["origin"]), _now()))

    @staticmethod
    def _normalise(op):
        if not isinstance(op, dict):
            return None
        try:
            out = {"op_id": str(op.get("op_id") or ""),
                   "origin": str(op.get("origin") or ""),
                   "seq": int(op.get("seq") or 0),
                   "epoch": int(op.get("epoch") or 0),
                   "kind": str(op.get("kind") or ""),
                   "subject": str(op.get("subject") or ""),
                   "role": None if op.get("role") is None else str(op["role"])}
        except (TypeError, ValueError):
            return None
        if (not out["op_id"] or not out["origin"] or out["seq"] < 1
                or out["epoch"] < 0 or out["kind"] not in SYNC_KINDS
                or _valid_subject(out["subject"]) is None):
            return None
        if out["kind"] == "grant" and out["role"] not in SYNC_ROLES:
            return None
        return out

    def merge(self, ops, protected=()):
        """Merge remote ops; returns what applied and what conflicted.

        ``protected`` names subjects a merge may never remove (an owner, say);
        an op touching one is reported as a conflict and changes nothing.
        """
        protected = {str(x) for x in protected or ()}
        results = {"applied": [], "conflicts": [], "duplicates": 0,
                   "invalid": 0}
        with self._write() as conn:
            meta = self._meta(conn)
            for raw in ops or []:
                op = self._normalise(raw)
                if op is None:
                    results["invalid"] += 1
                    continue
                seen = conn.execute("SELECT op_id FROM applied WHERE op_id=?",
                                    (op["op_id"],)).fetchone()
                if seen is not None:
                    results["duplicates"] += 1
                    continue
                if op["subject"] in protected:
                    self._record(conn, op, "conflict", "protected")
                    results["conflicts"].append(
                        {"op_id": op["op_id"], "subject": op["subject"],
                         "reason": "protected"})
                    continue
                if op["kind"] == "invite_revoke":
                    row = conn.execute(
                        "SELECT * FROM invite_tombstones WHERE invite=?",
                        (op["subject"],)).fetchone()
                    cur = (int(row["epoch"]) if row else 0,
                           int(row["seq"]) if row else 0,
                           row["origin"] if row else "")
                    if op["epoch"] < cur[0]:
                        self._record(conn, op, "conflict", "stale_epoch")
                        results["conflicts"].append(
                            {"op_id": op["op_id"], "subject": op["subject"],
                             "reason": "stale_epoch"})
                        continue
                    conn.execute(
                        "INSERT INTO invite_tombstones(invite, epoch, seq, "
                        "origin, updated) VALUES (?,?,?,?,?) ON CONFLICT(invite) "
                        "DO UPDATE SET epoch=excluded.epoch, seq=excluded.seq, "
                        "origin=excluded.origin, updated=excluded.updated",
                        (op["subject"], op["epoch"], op["seq"], op["origin"],
                         _now()))
                    self._record(conn, op, "applied")
                    results["applied"].append(
                        {"op_id": op["op_id"], "kind": op["kind"],
                         "subject": op["subject"], "role": None})
                    continue
                row = conn.execute("SELECT * FROM acl WHERE subject=?",
                                   (op["subject"],)).fetchone()
                cur = {"epoch": int(row["epoch"]) if row else 0,
                       "seq": int(row["seq"]) if row else 0,
                       "origin": row["origin"] if row else "",
                       "tombstone": int(row["tombstone"]) if row else 0,
                       "role": row["role"] if row else None}
                reason = None
                if op["kind"] == "revoke":
                    if op["epoch"] < max(cur["epoch"], meta["epoch"]):
                        reason = "stale_epoch"
                    else:
                        conn.execute(
                            "INSERT INTO acl(subject, role, epoch, seq, origin, "
                            "tombstone, updated) VALUES (?,NULL,?,?,?,1,?) "
                            "ON CONFLICT(subject) DO UPDATE SET role=NULL, "
                            "epoch=excluded.epoch, seq=excluded.seq, "
                            "origin=excluded.origin, tombstone=1, "
                            "updated=excluded.updated",
                            (op["subject"], op["epoch"], op["seq"],
                             op["origin"], _now()))
                else:
                    if cur["tombstone"] and op["epoch"] <= cur["epoch"]:
                        reason = "revoked"
                    elif op["epoch"] < max(cur["epoch"], meta["epoch"]):
                        reason = "stale_epoch"
                    elif (op["epoch"], op["seq"], op["origin"]) <= (
                            cur["epoch"], cur["seq"], cur["origin"]):
                        reason = "stale"
                    else:
                        conn.execute(
                            "INSERT INTO acl(subject, role, epoch, seq, origin, "
                            "tombstone, updated) VALUES (?,?,?,?,?,0,?) "
                            "ON CONFLICT(subject) DO UPDATE SET role=excluded.role, "
                            "epoch=excluded.epoch, seq=excluded.seq, "
                            "origin=excluded.origin, tombstone=0, "
                            "updated=excluded.updated",
                            (op["subject"], op["role"], op["epoch"], op["seq"],
                             op["origin"], _now()))
                if reason:
                    self._record(conn, op, "conflict", reason)
                    results["conflicts"].append(
                        {"op_id": op["op_id"], "subject": op["subject"],
                         "reason": reason})
                else:
                    self._record(conn, op, "applied")
                    results["applied"].append(
                        {"op_id": op["op_id"], "kind": op["kind"],
                         "subject": op["subject"], "role": op["role"]})
        results["ok"] = True
        return results

    # -- reporting -----------------------------------------------------
    def acl_snapshot(self):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT subject, role, epoch, seq, origin, tombstone, updated "
                "FROM acl ORDER BY subject").fetchall()
            return [dict(row) for row in rows]

    def invite_tombstones(self):
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT invite, epoch, seq, origin, updated FROM "
                "invite_tombstones ORDER BY invite").fetchall()
            return [dict(row) for row in rows]

    def conflict_rows(self, include_resolved=False):
        sql = ("SELECT id, op_id, reason, detail, created, resolved FROM "
               "conflicts")
        if not include_resolved:
            sql += " WHERE resolved=0"
        sql += " ORDER BY id"
        with self._connect() as conn:
            return [dict(row) for row in conn.execute(sql)]

    def resolve_conflict(self, conflict_id):
        with self._write() as conn:
            cur = conn.execute(
                "UPDATE conflicts SET resolved=1 WHERE id=? AND resolved=0",
                (int(conflict_id),))
            return {"ok": True, "resolved": cur.rowcount}

    def note_conflict(self, op_id, reason, detail=None):
        """Record a conflict a caller found outside the merge rules."""
        with self._write() as conn:
            conn.execute(
                "INSERT INTO conflicts(op_id, reason, detail, created) "
                "VALUES (?,?,?,?)",
                (str(op_id or ""), str(reason or "conflict"),
                 None if detail is None else str(detail), _now()))
            return {"ok": True}

    def report(self):
        with self._connect() as conn:
            meta = self._meta(conn)
            pending = conn.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE state='pending'"
            ).fetchone()["n"]
            acked = conn.execute(
                "SELECT COUNT(*) AS n FROM outbox WHERE state='acked'"
            ).fetchone()["n"]
            conflicts = conn.execute(
                "SELECT COUNT(*) AS n FROM conflicts WHERE resolved=0"
            ).fetchone()["n"]
            revoked = conn.execute(
                "SELECT COUNT(*) AS n FROM acl WHERE tombstone=1"
            ).fetchone()["n"]
            return {"ok": True, "origin": meta["origin"],
                    "epoch": meta["epoch"], "seq": meta["seq"],
                    "pending": int(pending), "acked": int(acked),
                    "open_conflicts": int(conflicts),
                    "revoked_subjects": int(revoked)}

    def reconcile(self, members):
        """Apply the ACL state over a members map (repair after a crash).

        A tombstoned subject is removed; a granted subject gets its stored
        role. Subjects the ACL never touched are left exactly as they are.
        """
        out = {str(uid): dict(entry) if isinstance(entry, dict) else entry
               for uid, entry in (members or {}).items()}
        for row in self.acl_snapshot():
            subject = row["subject"]
            if row["tombstone"]:
                out.pop(subject, None)
            else:
                entry = out.get(subject) if isinstance(out.get(subject),
                                                      dict) else {}
                entry["role"] = row["role"]
                entry.setdefault("joined", row["updated"])
                out[subject] = entry
        return out
