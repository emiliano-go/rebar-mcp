"""Tamper-evident organisation audit: a hash chain plus an external anchor.

``audit.jsonl`` used to be append-only by convention only: anybody who could
write the file could edit, reorder, delete or truncate rows and nothing would
notice. Every row is now part of a chain:

    seq     one-based position
    prev    the previous row's hash (GENESIS for the first row)
    hash    SHA-256(prev || canonical(row without hash))

A chain alone catches edits, deletions, reordering and forged appends, but not
tail truncation: the shortened file is a perfectly valid shorter chain. So the
head is also written to an anchor outside the organisation directory, MACed
with a key separate from the one protecting secrets, and optionally handed to
an external WORM sink:

    REBAR_AUDIT_ANCHOR_HOOK=module:function   fn(checkpoint) -> None
    REBAR_AUDIT_ANCHOR_KEY=hex:...            or a key file (default
    REBAR_AUDIT_ANCHOR_KEY_FILE=...            <root>/keys/audit-anchor.key)

The local anchor is the floor, not the ceiling: an attacker who can write both
the log and the anchor file (and read the key) can rewrite both. The hook is
how a deployment puts the checkpoint in a separate trust domain - a WORM
bucket, a signed checkpoint with an offline key, or an external audit service.

Retention keeps the chain verifiable after old rows are removed: the prune
writes ``audit-base.json`` (seq + hash of the last removed row) and anchors it,
so verification starts from a checkpoint instead of from row one.
"""
import hashlib
import hmac
import importlib
import json
import os
import time

from . import org_secrets

GENESIS = "0" * 64
ANCHOR_ENV = "REBAR_AUDIT_ANCHOR_HOOK"
ANCHOR_KEY_ENV = "REBAR_AUDIT_ANCHOR_KEY"
ANCHOR_KEY_FILE_ENV = "REBAR_AUDIT_ANCHOR_KEY_FILE"
DEFAULT_ANCHOR_KEY_REL = os.path.join("keys", "audit-anchor.key")
RETENTION_ENV = "REBAR_AUDIT_RETENTION_DAYS"


class AuditError(Exception):
    """A refused or failed audit operation, with a machine-readable code."""

    def __init__(self, code, message, **detail):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def payload(self):
        out = {"ok": False, "code": self.code, "error": self.message}
        out.update(self.detail)
        return out


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def row_hash(prev, row):
    """The hash of one row, over its body plus seq/prev but never itself."""
    body = {k: v for k, v in row.items() if k != "hash"}
    return hashlib.sha256(str(prev).encode("ascii") + b"\n"
                         + _canon(body)).hexdigest()


def _read_rows(path):
    rows = []
    try:
        fh = open(path, encoding="utf-8")
    except FileNotFoundError:
        return rows
    with fh:
        for number, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise AuditError("audit_corrupt",
                                 "audit line %d is not JSON" % number) from None
            if not isinstance(row, dict):
                raise AuditError("audit_corrupt",
                                 "audit line %d is not a row" % number)
            rows.append(row)
    return rows


def _atomic_lines(path, rows):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            for row in rows:
                fh.write(json.dumps(row, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _append_line(path, row):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    line = json.dumps(row, sort_keys=True) + "\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def _last_row(path):
    """The last complete row, read from the tail instead of the whole file."""
    try:
        fh = open(path, "rb")
    except FileNotFoundError:
        return None
    with fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        if size == 0:
            return None
        step = min(size, 65536)
        while True:
            fh.seek(size - step)
            tail = fh.read()
            lines = [line for line in tail.splitlines() if line.strip()]
            # one line with the file not fully read: it may be a fragment of a
            # longer row, so widen the window instead of parsing it
            if len(lines) > 1 or step >= size:
                break
            step = min(size, step * 2)
    if not lines:
        return None
    try:
        row = json.loads(lines[-1])
    except ValueError:
        raise AuditError("audit_corrupt",
                         "the last audit row is not JSON") from None
    if not isinstance(row, dict):
        raise AuditError("audit_corrupt", "the last audit row is not a row")
    return row


def _first_row(path):
    """The first row, read without loading a possibly huge file."""
    try:
        fh = open(path, encoding="utf-8")
    except FileNotFoundError:
        return None
    with fh:
        for number, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                raise AuditError("audit_corrupt",
                                 "audit line %d is not JSON" % number) from None
            if not isinstance(row, dict):
                raise AuditError("audit_corrupt",
                                 "audit line %d is not a row" % number)
            return row
    return None


def _walk(rows, base_seq=0, base_hash=GENESIS):
    """Verify one chain slice; returns (head hash, last seq)."""
    prev, expect = base_hash, int(base_seq) + 1
    for row in rows:
        if int(row.get("seq") or 0) != expect:
            raise AuditError("audit_tampered",
                             "audit row out of sequence",
                             expected=expect, found=row.get("seq"))
        if row.get("prev") != prev:
            raise AuditError("audit_tampered", "audit row breaks the chain",
                             seq=expect)
        if row.get("hash") != row_hash(prev, row):
            raise AuditError("audit_tampered", "audit row was modified",
                             seq=expect)
        prev, expect = row["hash"], expect + 1
    return prev, expect - 1


def ensure_chain(path):
    """Adopt legacy unchained rows, and validate a chain that exists.

    Returns True when the file was migrated. A file that mixes chained and
    unchained rows is refused: there is no honest way to guess where the old
    rows ended, and a guess would launder a tampered file into a valid chain.
    """
    first = _first_row(path)
    if first is None:
        return False
    last = _last_row(path)
    if "hash" in first:
        # The common case: the file is already chained. A full walk happens in
        # verify, not on every append - otherwise appending would be O(n^2).
        if last is not None and "hash" not in last:
            raise AuditError("audit_corrupt",
                             "the audit mixes chained and unchained rows")
        return False
    rows = _read_rows(path)
    if any("hash" in r or "prev" in r for r in rows):
        raise AuditError("audit_corrupt",
                         "the audit mixes chained and unchained rows")
    prev = GENESIS
    out = []
    for seq, row in enumerate(rows, 1):
        new = dict(row)
        new["seq"] = seq
        new["prev"] = prev
        new["hash"] = row_hash(prev, new)
        prev = new["hash"]
        out.append(new)
    _atomic_lines(path, out)
    return True


def append(path, body, base=None):
    """Append one chained row; the caller holds the audit lock."""
    ensure_chain(path)
    last = _last_row(path)
    if last is not None:
        prev, seq = last.get("hash"), int(last.get("seq") or 0) + 1
    elif base:
        prev, seq = base.get("hash"), int(base.get("seq") or 0) + 1
    else:
        prev, seq = GENESIS, 1
    row = dict(body)
    row["seq"], row["prev"] = seq, prev
    row["hash"] = row_hash(prev, row)
    _append_line(path, row)
    return row


# -- anchoring -------------------------------------------------------------
def _anchor_hook():
    spec = str(os.environ.get(ANCHOR_ENV) or "").strip()
    if not spec:
        return None
    mod_name, _, attr = spec.partition(":")
    if not mod_name or not attr:
        raise AuditError("anchor_invalid", "%s must be module:function"
                         % ANCHOR_ENV)
    try:
        return getattr(importlib.import_module(mod_name), attr)
    except Exception as exc:  # noqa: BLE001 - a configured sink must not vanish
        raise AuditError("anchor_unavailable",
                         "the audit anchor hook could not be loaded (%s)"
                         % type(exc).__name__) from None


class Anchor:
    """The head checkpoint, outside the organisation directory."""

    def __init__(self, root, org):
        self.root = os.path.abspath(root)
        self.org = str(org)
        self.path = os.path.join(self.root, "audit-anchors", self.org + ".jsonl")

    def _key(self):
        if getattr(self, "_key_cache", None) is None:
            self._key_cache = org_secrets.load_machine_key(
                self.root, ANCHOR_KEY_ENV, ANCHOR_KEY_FILE_ENV,
                DEFAULT_ANCHOR_KEY_REL)
        return self._key_cache

    def rows(self):
        return _read_rows(self.path)

    def last(self):
        return _last_row(self.path)

    def append(self, seq, hash_, kind="head", ts=None):
        prev = self.last()
        row = {"org": self.org, "seq": int(seq), "hash": str(hash_),
               "kind": str(kind), "ts": ts or time.strftime(
                   "%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "prev": (prev or {}).get("mac") or GENESIS}
        row["mac"] = hmac.new(self._key(), _canon(row),
                             hashlib.sha256).hexdigest()
        _append_line(self.path, row)
        hook = _anchor_hook()
        if hook is not None:
            try:
                hook(dict(row))
            except Exception as exc:  # noqa: BLE001 - a WORM write is not optional
                raise AuditError("anchor_unavailable",
                                 "the external audit anchor failed (%s)"
                                 % type(exc).__name__) from None
        return row

    def verify(self):
        """The verified anchor rows; a break is a refusal."""
        prev, out = GENESIS, []
        key = self._key()
        for row in self.rows():
            if row.get("prev") != prev:
                raise AuditError("audit_anchor_tampered",
                                 "the anchor chain is broken",
                                 seq=row.get("seq"))
            want = hmac.new(key, _canon({k: v for k, v in row.items()
                                        if k != "mac"}),
                            hashlib.sha256).hexdigest()
            if not hmac.compare_digest(str(row.get("mac") or ""), want):
                raise AuditError("audit_anchor_tampered",
                                 "an anchor row was modified",
                                 seq=row.get("seq"))
            prev = row["mac"]
            out.append(row)
        return out


# -- retention -------------------------------------------------------------
def read_base(path):
    if not path:
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(doc, dict) or "hash" not in doc or "seq" not in doc:
        return None
    return doc


def write_base(path, row):
    doc = {"seq": int(row.get("seq") or 0), "hash": str(row.get("hash")),
           "ts": row.get("ts"), "pruned": time.strftime(
               "%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, mode=0o700, exist_ok=True)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
    return doc


def _row_time(row):
    raw = str(row.get("ts") or "")
    try:
        import calendar
        return calendar.timegm(time.strptime(raw, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return None


def prune(path, base_path, keep_days, now=None, on_base=None):
    """Drop rows older than keep_days, preserving a verifiable base.

    Returns the new base row (already written) or None when nothing was old
    enough. The caller holds the audit lock. ``on_base`` runs after the base is
    computed but before anything is written: a caller anchors it there, so a
    failed anchor leaves the log untouched instead of deleting rows whose
    checkpoint was never recorded.
    """
    rows = _read_rows(path)
    if not rows:
        return None
    now = time.time() if now is None else float(now)
    cutoff = now - max(1, int(keep_days)) * 86400
    keep_from = len(rows)
    for i, row in enumerate(rows):
        when = _row_time(row)
        # an unreadable timestamp is kept: never destroy what cannot be aged
        if when is not None and when >= cutoff:
            keep_from = i
            break
    if keep_from == 0:
        return None
    removed = rows[:keep_from]
    kept = rows[keep_from:]
    last = removed[-1]
    base = {"seq": int(last.get("seq") or 0), "hash": str(last.get("hash")),
            "ts": last.get("ts")}
    if on_base is not None:
        on_base(base)
    write_base(base_path, base)
    _atomic_lines(path, kept)
    return base


# -- verification ----------------------------------------------------------
def verify(path, anchor, base_path=None):
    """Verify the chain from its base to the anchored head.

    Detects an edited, deleted, reordered or forged row, a truncated tail, and
    a head the anchor does not know. A full rewrite of both the log and the
    local anchor is only detectable when the anchor hook keeps a copy in
    another trust domain - that is what the hook is for.
    """
    rows = _read_rows(path)
    anchors = anchor.verify()
    base = read_base(base_path)
    base_seq = int(base.get("seq") or 0) if base else 0
    base_hash = base.get("hash") or GENESIS if base else GENESIS
    if base:
        if not any(int(a.get("seq") or 0) == base_seq
                   and a.get("hash") == base_hash for a in anchors):
            raise AuditError("audit_unanchored_base",
                             "the retention base has no anchor",
                             seq=base_seq)
    head, last_seq = _walk(rows, base_seq, base_hash)
    if not rows and base:
        head, last_seq = base_hash, base_seq
    if not anchors:
        raise AuditError("audit_unanchored",
                         "the audit has no anchor to verify against")
    by_seq = {int(r.get("seq") or 0): r.get("hash") for r in rows}
    for row in anchors:
        seq = int(row.get("seq") or 0)
        if seq == 0:
            continue
        if base and seq < base_seq:
            # below the retention base: the base checkpoint vouches for it
            continue
        if seq > last_seq:
            raise AuditError("audit_tampered",
                             "the audit is shorter than its anchor",
                             anchored=seq, present=last_seq)
        known = by_seq.get(seq)
        if known is None:
            if not (base and seq == base_seq):
                raise AuditError("audit_tampered",
                                 "an anchored row is missing", seq=seq)
            known = base_hash
        if known != row.get("hash"):
            raise AuditError("audit_tampered",
                             "an anchored row does not match", seq=seq)
    last = anchors[-1]
    if int(last.get("seq") or 0) != last_seq or last.get("hash") != head:
        raise AuditError("audit_tampered",
                         "the audit head does not match its anchor",
                         anchored=last.get("seq"), present=last_seq)
    return {"ok": True, "rows": len(rows), "head": head, "seq": last_seq,
            "anchors": len(anchors), "base": base_seq}
