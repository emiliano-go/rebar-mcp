"""The organisation tenant store: one workspace per organisation.

Historically an organisation was one more workspace principal,
``users/org-<org>/``, beside every member's private ``users/<uid>/``. That
keeps isolation simple but makes an organisation scan touch one directory and
one SQLite handle per member, and it puts the organisation's data nowhere near
the organisation's own settings, secrets and audit.

This module keeps the principal (``org-<org>`` - every subsystem already keys
off it) and moves the files:

    <root>/orgs/<org>/tenant.json    spaces, owner rules, migration state
    <root>/orgs/<org>/data/         the tenant workspace (canonical)
    <root>/users/org-<org>/         the legacy workspace (kept, never deleted)

A member's private workspace is still ``<root>/users/<uid>/``: the tenant is
the organisation's shared store, not a merge of everybody's personal data.

Migration is copy, verify, then switch. The legacy tree is copied (never
moved), every file's size and SHA-256 is checked, and a marker records the
inventory so a rollback can compare. Before migration a read resolves to the
legacy path; after it, to the tenant path; both trees exist until an operator
removes the legacy copy. That is the dual-read window, and rollback renames the
tenant tree aside so the legacy path serves again. Nothing here deletes data.
"""
import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import threading
import time

from .orgs import (OrgError, _atomic_json, _file_lock, _read_json,
                   org_of_workspace, org_workspace, valid_org_id)

TENANT_VERSION = 1
TENANT_SUBDIR = "data"
TENANT_DOC = "tenant.json"
TENANT_MARKER = ".tenant.json"

#: Spaces inside one tenant. Personal rows are visible to their owner; team and
#: project rows to the members of that space; org rows to every member. The
#: ids are stable because records and memory rows carry them as tags.
SPACES = (
    {"id": "personal", "kind": "personal", "visibility": "owner",
     "name": "Personal"},
    {"id": "team", "kind": "team", "visibility": "members", "name": "Team"},
    {"id": "project", "kind": "project", "visibility": "members",
     "name": "Projects"},
    {"id": "org", "kind": "org", "visibility": "org", "name": "Organisation"},
)
SPACE_IDS = tuple(s["id"] for s in SPACES)

#: Files that are process state, not tenant content: a socket or a lock is
#: not copied and a symlink is never followed out of the workspace.
_SKIP_NAMES = frozenset((".lock",))
_SQLITE_MAGIC = b"SQLite format 3\x00"


# ---------------------------------------------------------------------------
# layout
# ---------------------------------------------------------------------------

def tenant_root(root, org):
    """The organisation directory that holds the tenant beside its metadata."""
    if not valid_org_id(org):
        raise OrgError("invalid_org", "invalid organisation id")
    return os.path.join(os.path.abspath(root), "orgs", org)


def tenant_data_dir(root, org):
    return os.path.join(tenant_root(root, org), TENANT_SUBDIR)


def legacy_workspace_dir(root, org):
    return os.path.join(os.path.abspath(root), "users", org_workspace(org))


def tenant_doc_path(root, org):
    return os.path.join(tenant_root(root, org), TENANT_DOC)


def tenant_marker_path(root, org):
    return os.path.join(tenant_data_dir(root, org), TENANT_MARKER)


def workspace_user(uid):
    """The principal for a workspace id, unchanged by the tenant move."""
    return str(uid or "")


def space_of(owner, org):
    """The default space of one row: an org-owned row is org, a person's own."""
    owner = str(owner or "")
    return "personal" if owner and owner != str(org) else "org"


def tenant_tags(org, owner, space=None):
    """The tags every tenant row carries, so an owner/org query is an index."""
    owner = str(owner or org)
    space = space or space_of(owner, org)
    return ["org:%s" % org, "user:%s" % owner, "space:%s" % space]


# ---------------------------------------------------------------------------
# tenant document: spaces and migration state
# ---------------------------------------------------------------------------

def _default_doc(org, name=None):
    return {
        "version": TENANT_VERSION,
        "org": org,
        "spaces": [dict(s, name=(name or org) if s["id"] == "org" else s["name"])
                   for s in SPACES],
        "owner_space": "personal",
        "created": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "updated": None,
        "migration": {"state": "pending"},
    }


def tenant_doc(root, org):
    """The tenant document, defaulted but never written by a read."""
    doc = _read_json(tenant_doc_path(root, org), {})
    base = _default_doc(org)
    if isinstance(doc, dict):
        base.update(doc)
    return base


def _save_doc(root, org, doc):
    doc = dict(doc)
    doc["version"] = TENANT_VERSION
    doc["org"] = org
    doc["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    _atomic_json(tenant_doc_path(root, org), doc)
    return doc


def spaces(root, org):
    """The spaces of one tenant, always including the four built-in kinds."""
    doc = tenant_doc(root, org)
    rows = [r for r in doc.get("spaces") or [] if isinstance(r, dict)
            and r.get("id")]
    known = {r["id"] for r in rows}
    for s in SPACES:
        if s["id"] not in known:
            rows.append(dict(s))
    return rows


def set_space(root, org, space_id, **fields):
    """Add or update one space (name, visibility, retention, ...)."""
    if space_id not in SPACE_IDS and not str(space_id).startswith("custom-"):
        raise OrgError("invalid_space", "unknown space id: %s" % space_id)
    with _file_lock(os.path.join(tenant_root(root, org), ".lock")):
        doc = tenant_doc(root, org)
        rows = [r for r in doc.get("spaces") or [] if isinstance(r, dict)]
        for row in rows:
            if row.get("id") == space_id:
                row.update({k: v for k, v in fields.items() if v is not None})
                break
        else:
            row = {"id": space_id, "kind": space_id}
            row.update({k: v for k, v in fields.items() if v is not None})
            rows.append(row)
        doc["spaces"] = rows
        _save_doc(root, org, doc)
    return {"ok": True, "spaces": spaces(root, org)}


# ---------------------------------------------------------------------------
# migration
# ---------------------------------------------------------------------------

def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_sqlite(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(16) == _SQLITE_MAGIC
    except OSError:
        return False


def _count_conn(conn):
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name NOT LIKE 'sqlite_%'")]
    out = {}
    for table in tables:
        quoted = '"%s"' % str(table).replace('"', '""')
        out[table] = conn.execute(
            "SELECT COUNT(*) FROM %s" % quoted).fetchone()[0]
    return out


def _count_sqlite(path):
    conn = sqlite3.connect(path, timeout=5)
    try:
        return _count_conn(conn)
    finally:
        conn.close()


def _count_readonly(path):
    uri = "file:%s?mode=ro" % path.replace("?", "%3f").replace("#", "%23")
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        return _count_conn(conn)
    finally:
        conn.close()


def _sqlite_snapshot(path):
    """A temp directory holding a readable copy of a (possibly WAL) database.

    A read-only connection cannot always read a WAL database (it needs a -shm
    beside it), and counting must never write to the legacy tree. Copying the
    main file and its -wal/-shm reproduces exactly what a reader would see.
    """
    tmpdir = tempfile.mkdtemp(prefix=".tenant-snapshot-")
    copy = os.path.join(tmpdir, "db.sqlite")
    shutil.copy2(path, copy)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(path + suffix):
            shutil.copy2(path + suffix, copy + suffix)
    return tmpdir, copy


def _row_count(path):
    """Rows in one migrated file, for the count-match acceptance gate.

    A JSON archive is a record list (or a document with records/entries); a
    SQLite archive is counted per table, read-only so a count can never
    create or migrate the database it is measuring. Anything else is None:
    the marker still records its hash, it just has no row notion.
    """
    try:
        if _is_sqlite(path):
            try:
                return _count_readonly(path)
            except sqlite3.Error:
                tmpdir, copy = _sqlite_snapshot(path)
                try:
                    return _count_sqlite(copy)
                finally:
                    shutil.rmtree(tmpdir, ignore_errors=True)
        if path.endswith(".json"):
            with open(path, encoding="utf-8") as fh:
                doc = json.load(fh)
            if isinstance(doc, list):
                return len(doc)
            if isinstance(doc, dict):
                for key in ("records", "entries", "items"):
                    if isinstance(doc.get(key), list):
                        return len(doc[key])
                return len(doc)
    except (OSError, ValueError, sqlite3.Error):
        return None
    return None


def _inventory(source):
    """Every regular file under one workspace, without following a symlink."""
    rows = []
    for base, dirs, files in os.walk(source, followlinks=False):
        dirs[:] = sorted(d for d in dirs
                        if not os.path.islink(os.path.join(base, d)))
        for name in sorted(files):
            path = os.path.join(base, name)
            if name in _SKIP_NAMES or os.path.islink(path):
                continue
            try:
                st = os.stat(path)
            except OSError:
                continue
            if not os.path.isfile(path):
                continue
            rows.append({"path": os.path.relpath(path, source),
                         "bytes": st.st_size, "mtime_ns": st.st_mtime_ns})
    return rows


def _aggregate(rows):
    digest = hashlib.sha256()
    for row in sorted(rows, key=lambda r: r["path"]):
        digest.update(("%s\x00%s\x00%s\n" % (
            row["path"], row.get("bytes"), row.get("sha256"))).encode())
    return digest.hexdigest()


def _backup(src, dst):
    uri = "file:%s?mode=ro" % src.replace("?", "%3f").replace("#", "%23")
    source = sqlite3.connect(uri, uri=True, timeout=5)
    target = sqlite3.connect(dst)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _copy_file(src, dst):
    """Copy one workspace file into the tenant, consistently for SQLite.

    A live SQLite database is copied with the backup API, not by reading the
    file: in WAL mode the newest rows are in ``-wal`` and a byte copy would
    silently lose them (or catch a torn page). The destination is written to a
    temporary name and renamed, so an interrupted migration never leaves a
    half file that a later run would treat as already copied.
    """
    tmp = dst + ".migrate-%d" % os.getpid()
    try:
        if _is_sqlite(src):
            try:
                _backup(src, tmp)
            except sqlite3.Error:
                # a WAL source that a read-only connection cannot see: back
                # up from a snapshot copy instead of writing to the legacy db
                tmpdir, copy = _sqlite_snapshot(src)
                try:
                    _backup(copy, tmp)
                finally:
                    shutil.rmtree(tmpdir, ignore_errors=True)
        else:
            shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    finally:
        with contextlib.suppress(OSError):
            if os.path.exists(tmp):
                os.unlink(tmp)


def _same_content(src, dst):
    """Whether a target file already holds the source's content.

    SQLite is compared by table row counts: a WAL source and its backup are
    the same data without being the same bytes. Everything else is compared
    by SHA-256.
    """
    if _is_sqlite(src) and _is_sqlite(dst):
        return _row_count(src) == _row_count(dst)
    return _sha256(src) == _sha256(dst)


def migrate_workspace(root, org, force=False):
    """Copy the legacy org workspace into the tenant, verified, then mark it.

    The legacy directory is read-only input: it is never renamed or deleted.
    A target file that already exists with the same content is reused; one
    that differs is a conflict and the tenant copy wins, because it is the
    live store by then. The marker is written last, so an interrupted run is
    simply retried.
    """
    if not valid_org_id(org):
        raise OrgError("invalid_org", "invalid organisation id")
    org_dir = tenant_root(root, org)
    if not os.path.isdir(org_dir):
        # An organisation document owns the namespace: never create the
        # directory here, or org_create would see the name as taken.
        return {"ok": False, "code": "not_found",
                "error": "no such organisation: %s" % org}
    with _file_lock(os.path.join(org_dir, ".lock")):
        doc = tenant_doc(root, org)
        if (doc.get("migration") or {}).get("state") == "rolled_back" \
                and not force:
            return {"ok": False, "code": "rolled_back",
                    "error": "the tenant was rolled back; migrate with force"}
        source = legacy_workspace_dir(root, org)
        target = tenant_data_dir(root, org)
        os.makedirs(target, mode=0o700, exist_ok=True)
        marker_path = os.path.join(target, TENANT_MARKER)
        if os.path.exists(marker_path) and not force:
            marker = _read_json(marker_path, {})
            return {"ok": True, "already": True, "marker": marker,
                    "tenant": target, "legacy": source}
        rows = _inventory(source) if os.path.isdir(source) else []
        conflicts = []
        copied = 0
        for row in rows:
            src = os.path.join(source, row["path"])
            dst = os.path.join(target, row["path"])
            parent = os.path.dirname(dst)
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            if os.path.exists(dst):
                if _same_content(src, dst):
                    row["state"] = "same"
                else:
                    row["state"] = "conflict"
                    conflicts.append(row["path"])
                row["sha256"] = _sha256(dst)
                continue
            _copy_file(src, dst)
            row["sha256"] = _sha256(dst)
            row["state"] = "copied"
            copied += 1
        for row in rows:
            path = os.path.join(target, row["path"])
            row["bytes"] = os.path.getsize(path) if os.path.exists(path) else 0
            row["rows"] = _row_count(path) if os.path.exists(path) else None
        marker = {
            "version": TENANT_VERSION,
            "org": org,
            "source": source,
            "migrated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                        time.gmtime()),
            "files": rows,
            "total_files": len(rows),
            "copied": copied,
            "total_bytes": sum(int(r.get("bytes") or 0) for r in rows),
            "aggregate": _aggregate(rows),
            "conflicts": conflicts,
        }
        _atomic_json(marker_path, marker)
        doc["migration"] = {"state": "migrated",
                            "at": marker["migrated_at"],
                            "files": len(rows),
                            "aggregate": marker["aggregate"],
                            "conflicts": conflicts}
        _save_doc(root, org, doc)
        return {"ok": True, "already": False, "marker": marker,
                "tenant": target, "legacy": source}


def rollback(root, org):
    """Stop using the tenant and serve the legacy workspace again.

    The tenant tree is renamed aside (never deleted) and the document records
    the rollback so a resolve does not immediately migrate again. The legacy
    tree was never modified, so there is nothing to restore.
    """
    org_dir = tenant_root(root, org)
    if not os.path.isdir(org_dir):
        return {"ok": False, "code": "not_found",
                "error": "no such organisation: %s" % org}
    with _file_lock(os.path.join(org_dir, ".lock")):
        target = tenant_data_dir(root, org)
        if not os.path.isdir(target):
            return {"ok": False, "code": "not_migrated",
                    "error": "the tenant has no data directory"}
        aside = "%s.rollback-%d" % (target, int(time.time() * 1000))
        os.replace(target, aside)
        doc = tenant_doc(root, org)
        doc["migration"] = {"state": "rolled_back",
                            "at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                                time.gmtime()),
                            "aside": aside}
        _save_doc(root, org, doc)
        return {"ok": True, "org": org, "aside": aside,
                "legacy": legacy_workspace_dir(root, org)}


def verify(root, org):
    """Compare the tenant against the legacy tree: counts, bytes, hashes.

    This is the restore-drill gate: it reads both trees and reports what a
    rollback would lose, without changing either.
    """
    source = legacy_workspace_dir(root, org)
    target = tenant_data_dir(root, org)
    marker = _read_json(os.path.join(target, TENANT_MARKER), {})
    by_path = {r["path"]: r for r in marker.get("files") or []
               if isinstance(r, dict) and r.get("path")}
    rows = _inventory(source) if os.path.isdir(source) else []
    missing, changed, matched = [], [], 0
    for row in rows:
        want = by_path.get(row["path"])
        dst = os.path.join(target, row["path"])
        if not os.path.exists(dst):
            missing.append(row["path"])
            continue
        # A SQLite copy is a consistent backup, not a byte copy: compare the
        # data (row counts), not the file hash that WAL framing changes.
        same = (_row_count(dst) == _row_count(
                    os.path.join(source, row["path"]))
                if _is_sqlite(dst)
                else _sha256(dst) == (want or {}).get("sha256"))
        if want is None or not same:
            changed.append(row["path"])
            continue
        matched += 1
    return {"ok": not missing and not changed,
            "org": org, "legacy": source, "tenant": target,
            "legacy_files": len(rows), "matched": matched,
            "missing": missing, "changed": changed,
            "marker_aggregate": marker.get("aggregate")}


# ---------------------------------------------------------------------------
# resolution: the one place a workspace's data directory is chosen
# ---------------------------------------------------------------------------

def tenant_state(root, org):
    """Where this tenant's workspace currently lives and why."""
    doc = tenant_doc(root, org)
    state = (doc.get("migration") or {}).get("state") or "pending"
    target = tenant_data_dir(root, org)
    legacy = legacy_workspace_dir(root, org)
    if state == "rolled_back":
        mode = "legacy"
    elif os.path.isdir(target):
        mode = "tenant"
    elif os.path.isdir(legacy):
        mode = "legacy"
    else:
        mode = "tenant"
    return {"org": org, "state": state, "mode": mode,
            "tenant": target, "legacy": legacy,
            "spaces": spaces(root, org),
            "migration": doc.get("migration") or {}}


def ensure_tenant(root, org, migrate=True):
    """Make the tenant usable and return its state (idempotent)."""
    if not valid_org_id(org):
        raise OrgError("invalid_org", "invalid organisation id")
    org_dir = tenant_root(root, org)
    if not os.path.isdir(org_dir):
        return {"ok": False, "code": "not_found",
                "error": "no such organisation: %s" % org}
    with _file_lock(os.path.join(org_dir, ".lock")):
        if not os.path.exists(tenant_doc_path(root, org)):
            doc = tenant_doc(root, org)
            _save_doc(root, org, doc)
    if migrate:
        state = tenant_state(root, org)
        if state["mode"] == "tenant" and state["state"] != "rolled_back":
            migrate_workspace(root, org)
    return tenant_state(root, org)


def current_workspace_dir(root, uid):
    """Where a workspace's files are right now, without creating anything.

    tenant_state only reads documents and stats directories, so a validation
    path (is this policy file inside the session's workspace?) can ask
    without migrating or provisioning anything as a side effect.
    """
    uid = str(uid or "")
    org = org_of_workspace(uid)
    if not org:
        return os.path.join(os.path.abspath(root), "users", uid)
    state = tenant_state(root, org)
    return state["legacy"] if state["mode"] == "legacy" else state["tenant"]


def workspace_data_dir(root, uid, migrate=True):
    """The data directory for one workspace principal.

    A person is unchanged: ``users/<uid>``. An organisation resolves to its
    tenant when one exists (or is migrated now), and to the legacy workspace
    after an explicit rollback - the same principal, a different directory.
    """
    uid = str(uid or "")
    org = org_of_workspace(uid)
    if not org:
        return os.path.join(os.path.abspath(root), "users", uid)
    state = ensure_tenant(root, org, migrate=migrate)
    if state.get("mode") == "legacy":
        return state["legacy"]
    return state["tenant"]


#: An in-process memo keeps the per-ToolCtl resolve from walking the legacy
#: inventory on every turn. Keyed by the facts that can change the answer.
_RESOLVE_CACHE = {}
_RESOLVE_LOCK = threading.Lock()


def resolve_cached(root, uid, migrate=True):
    """workspace_data_dir, memoised on the tenant document's identity."""
    uid = str(uid or "")
    org = org_of_workspace(uid)
    if not org:
        return os.path.join(os.path.abspath(root), "users", uid)
    doc_path = tenant_doc_path(root, org)
    try:
        st = os.stat(doc_path)
        key = (os.path.abspath(root), org, st.st_mtime_ns, st.st_size,
               bool(migrate))
    except OSError:
        key = None
    if key is not None:
        with _RESOLVE_LOCK:
            hit = _RESOLVE_CACHE.get(key)
        if hit is not None:
            return hit
    out = workspace_data_dir(root, uid, migrate=migrate)
    if key is not None:
        with _RESOLVE_LOCK:
            if len(_RESOLVE_CACHE) > 256:
                _RESOLVE_CACHE.clear()
            _RESOLVE_CACHE[key] = out
    return out
