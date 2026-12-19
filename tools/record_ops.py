"""Structured operations over the record tools: filter, aggregate, export,
import, tag and bounded bulk edit/delete.

A record tool already answers one sentence at a time. A person working a real
list needs the same rows by a selector rather than by prose: every contact in
Berlin, the expenses grouped by category, the shopping list as a CSV, a
corrected import, one tag added to a set of notes, and a delete of the rows
that matched a filter. Those are one generic capability, so they live here and
every registry entry gets them from its own declaration - no tool is named in
this file.

Safety is the shape of the API, not a promise in a comment:

  * a read is policy-filtered (`_read`), so a row hidden from this principal is
    never listed, exported or selected;
  * a write goes through `do_create`/`do_edit`/`do_delete`, the same choke
    points as a sentence, so the policy, the journal and the undo entry are
    the ones a single-record write already gets;
  * a bulk edit or delete needs a selector and a `confirm_token` computed from
    the exact rows it selected. Without the token the call only previews and
    writes nothing; with a stale token it refuses, because the rows changed
    between what the person saw and what they would have changed;
  * every bulk call is capped (`MAX_BULK`), so one typo cannot rewrite an
    archive;
  * an argument that names a path is held inside the session workspace.
"""
import csv
import datetime
import hashlib
import json
import os
import re

from tools import export_files

#: One bulk edit/delete call touches at most this many rows. A larger match is
#: a selector that needs narrowing, not a bigger transaction.
MAX_BULK = 100
#: An export or a structured query pages through at most this many rows.
MAX_EXPORT = 10000
#: One import file carries at most this many records.
MAX_IMPORT = 100
#: A plain query returns this many rows unless the caller asks for another page.
DEFAULT_LIMIT = 50
MAX_LIMIT = 500

#: Extra record keys the structured layer understands besides the declared
#: fields: `tags` is an annotation list, `id` addresses one row, and a relation
#: field stores its canonical value plus `<field>_id`.
EXTRA_KEYS = ("id", "tags")

_FORMATS = ("csv", "json", "md", "xlsx", "pdf", "docx")

#: Aggregate expressions ops.aggregate may name. They are the reductions a
#: pipeline composes after a filter or a join, so each one is defined over the
#: values of one field (or over the rows, for count).
_AGG_OPS = ("count", "sum", "avg", "min", "max", "count_distinct")

# --- small helpers ---------------------------------------------------------

def _text(payload):
    return json.dumps(payload, ensure_ascii=False, default=str)


def _ok(payload):
    return {"content": [{"type": "text", "text": _text(payload)}],
            "isError": False}


def _err(message):
    return {"content": [{"type": "text", "text": str(message)}],
            "isError": True}


def _digest(payload):
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()[:16]


def _ops(args):
    """The structured options, or None when the call did not carry any.

    A present but non-object `ops` is refused rather than ignored: a client
    that sent a string or a list made a mistake, and dropping it silently ran
    the call as if no options had been asked for at all - a query with no
    filter looks like a working filter that matched everything.
    """
    if "ops" not in args or args.get("ops") is None:
        return None
    ops = args["ops"]
    if not isinstance(ops, dict):
        raise ValueError("ops must be an object, got %s"
                         % type(ops).__name__)
    # An explicit empty object is still a structured request: it means "this
    # tool's rows, no selector". Returning None here fell back to the sentence
    # path, so a caller who asked for data got prose - and for a tool whose
    # name is also an engine command (jobs) the prose was a different
    # subsystem's answer entirely.
    return ops


def _workspace_path(ctl, path, what):
    """A path inside this session's workspace, or a refusal.

    The record tools serve one workspace, and an import or export that could
    name any path on the host would read or write outside it. The check is on
    the resolved path, so a symlink inside the workspace cannot point out.
    """
    base = os.path.realpath(ctl.data)
    given = str(path)
    if not os.path.isabs(given):
        given = os.path.join(base, given)
    real = os.path.realpath(os.path.abspath(given))
    try:
        inside = os.path.commonpath([real, base]) == base
    except ValueError:
        inside = False
    if not inside:
        raise ValueError("%s must be inside this session's workspace (%s)"
                         % (what, ctl.data))
    return real


def _norm_key(key):
    return re.sub(r"[^a-z0-9]+", "_", str(key).strip().lower()).strip("_")


def _field_types(spec):
    return {str(k): str(v) for k, v in (spec.get("fields") or {}).items()}


def _relation_fields(spec):
    """field -> target tool, for every declared field relation.

    `uses` is a derived list of tool names on a procedure, not a record
    pointer, so it is not joinable.
    """
    out = {}
    for field, decl in (spec.get("relations") or {}).items():
        target = decl.get("target") if isinstance(decl, dict) else decl
        if field != "uses" and target:
            out[str(field)] = str(target)
    return out


def _path_value(rec, path):
    """One value by name, following a joined relation for a dotted path.

    `project.title` reads the title of the record `project` resolved to; a
    row without that join (or without the relation) answers nothing rather
    than reading a same-named key off the wrong object.
    """
    if not isinstance(rec, dict):
        return None
    head, _sep, rest = str(path).partition(".")
    value = rec.get(head)
    if not rest:
        return value
    if isinstance(value, dict):
        return _path_value(value, rest)
    joined = rec.get(head + "_record")
    if isinstance(joined, dict):
        return _path_value(joined, rest)
    return None


def _allowed_keys(spec):
    """Keys a selector or a change may name: the fields, tags, id, and the
    stored id of every declared relation."""
    keys = set(_field_types(spec)) | set(EXTRA_KEYS)
    for field, decl in (spec.get("relations") or {}).items():
        target = decl.get("target") if isinstance(decl, dict) else decl
        if target and field != "uses":
            keys.add(field + "_id")
    return keys


def _check_keys(spec, keys, what):
    allowed = _allowed_keys(spec)
    unknown = sorted(set(keys) - allowed)
    if unknown:
        raise ValueError(
            "%s names %s, which %s does not declare (it has: %s)"
            % (what, ", ".join(unknown), spec["name"],
               ", ".join(sorted(allowed))))


def _check_path(spec, path, joined, what):
    """A field name, or `<relation>.<field>` when that relation was joined."""
    text = str(path)
    head, _sep, rest = text.partition(".")
    _check_keys(spec, [head], what)
    if rest:
        if not rest or head not in joined:
            raise ValueError(
                "%s names %r, but ops.join did not include %r"
                % (what, text, head))


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value]
    return [part.strip() for part in str(value).split(",") if part.strip()]


def _has_value(value):
    return value not in (None, "", [], {})


def _matches(rec, flt):
    """One record against a filter: substring for text, value for numbers,
    membership for a list-valued field such as tags."""
    for key, want in flt.items():
        got = rec.get(key)
        if isinstance(want, list):
            held = got if isinstance(got, list) else _as_list(got)
            if not any(str(w).casefold() in str(h).casefold()
                       for w in want for h in held):
                return False
        elif isinstance(want, bool):
            if bool(got) is not want:
                return False
        elif isinstance(want, (int, float)):
            try:
                if abs(float(got) - float(want)) > 1e-9:
                    return False
            except (TypeError, ValueError):
                return False
        elif want is None:
            if _has_value(got):
                return False
        elif isinstance(got, list):
            if not any(str(want).casefold() in str(h).casefold() for h in got):
                return False
        elif str(want).casefold() not in str(got or "").casefold():
            return False
    return True


def _select(ctl, spec, ops, what):
    """The rows a selector names, policy-filtered and bounded."""
    flt = ops.get("filter")
    ids = ops.get("ids")
    if not flt and not ids:
        raise ValueError("%s needs ops.filter or ops.ids; it never acts on "
                         "the whole archive" % what)
    return _rows(ctl, spec, ops)


def _sort(rows, key):
    field = str(key)
    reverse = field.startswith("-")
    if reverse:
        field = field[1:]

    def val(rec):
        got = _path_value(rec, field)
        if isinstance(got, bool):
            return (0, int(got))
        try:
            return (0, float(got))
        except (TypeError, ValueError):
            return (1, str(got or "").casefold())

    return sorted(rows, key=val, reverse=reverse)


def _join(ctl, spec, rows, fields):
    """Resolve declared relation fields on every row, in place.

    The stored `<field>_id` is the join key; the target record is read through
    the same policy-filtered path as any other read, so a row the principal
    cannot see is never joined into an answer. Returns the set of fields that
    were joined, which is what a dotted path is allowed to follow.
    """
    if fields is None:
        return set()
    if not isinstance(fields, list):
        raise ValueError("ops.join must be a list of relation fields")
    rels = _relation_fields(spec)
    joined = set()
    for raw in fields:
        field = str(raw)
        if field not in rels:
            raise ValueError(
                "%s declares no field relation %r (it has: %s)"
                % (spec["name"], field,
                   ", ".join(sorted(rels)) or "none"))
        target = rels[field]
        if target not in getattr(ctl, "tools", {}):
            raise ValueError("ops.join target %r is not a registered tool"
                             % target)
        index = {str(r.get("id")): r for r in ctl._read(target)}
        for rec in rows:
            rid = rec.get(field + "_id")
            rec[field + "_record"] = index.get(str(rid)) if rid else None
        joined.add(field)
    return joined


def _project(rows, spec, fields, joined):
    """Keep only the named fields (a dotted name reads through a join)."""
    if not isinstance(fields, list) or not fields:
        raise ValueError("ops.fields must be a non-empty list")
    for name in fields:
        _check_path(spec, name, joined, "ops.fields")
    return [{str(name): _path_value(rec, name) for name in fields}
            for rec in rows]


def _label(rec):
    for name in ("title", "item", "who", "id"):
        if rec.get(name):
            return str(rec[name])
    return str(rec.get("id", "record"))


# --- reads -----------------------------------------------------------------

def _rows(ctl, spec, ops):
    """The rows a read selector names, with the selector's shape checked."""
    flt = ops.get("filter")
    ids = ops.get("ids")
    if flt is not None and not isinstance(flt, dict):
        raise ValueError("ops.filter must be an object of field -> value")
    if ids is not None and not isinstance(ids, list):
        raise ValueError("ops.ids must be a list of record ids")
    if flt:
        _check_keys(spec, flt, "ops.filter")
    rows = list(ctl._read(spec["name"]))
    if ids:
        wanted = {str(i) for i in ids}
        rows = [r for r in rows if str(r.get("id")) in wanted]
    if flt:
        rows = [r for r in rows if _matches(r, flt)]
    return rows


def _reduce(op, values):
    """One aggregate over one group's values."""
    if op == "count":
        return len(values)
    if op == "count_distinct":
        return len({str(v) for v in values if _has_value(v)})
    kept = [v for v in values if _has_value(v)]
    if not kept:
        return None
    if op in ("sum", "avg"):
        nums = []
        for value in kept:
            try:
                nums.append(float(value))
            except (TypeError, ValueError):
                continue
        if not nums:
            return None
        total = sum(nums)
        return round(total if op == "sum" else total / len(nums), 6)
    nums = []
    for value in kept:
        try:
            nums.append(float(value))
        except (TypeError, ValueError):
            nums = None
            break
    if nums is not None:
        return min(nums) if op == "min" else max(nums)
    text = [str(v) for v in kept]
    return min(text) if op == "min" else max(text)


def _having_ok(value, want):
    """One `ops.having` condition against a group's aggregate value."""
    if isinstance(want, dict):
        for key, bound in want.items():
            if key == "eq" and value != bound:
                return False
            if key in ("min", "max"):
                try:
                    if key == "min" and value < bound:
                        return False
                    if key == "max" and value > bound:
                        return False
                except TypeError:
                    if key == "min" and str(value) < str(bound):
                        return False
                    if key == "max" and str(value) > str(bound):
                        return False
            elif key not in ("eq", "min", "max"):
                raise ValueError(
                    "ops.having conditions are eq/min/max, not %r" % key)
        return True
    return value == want


def _group(rows, group):
    buckets = {}
    for rec in rows:
        key = _path_value(rec, group) if group else None
        buckets.setdefault(str(key), {"key": key, "rows": []})
        buckets[str(key)]["rows"].append(rec)
    return list(buckets.values())


def _aggregate(rows, spec, ops, joined):
    """Group and reduce, from either the legacy keys or aggregate expressions."""
    group = ops.get("group_by")
    if group:
        _check_path(spec, group, joined, "ops.group_by")
    exprs = ops.get("aggregate")
    if exprs is None:
        # the original shape: group_by counts, sum_field sums one column
        total = ops.get("sum_field")
        if total:
            _check_path(spec, total, joined, "ops.sum_field")
        groups = []
        for bucket in _group(rows, group):
            got = {"key": bucket["key"], "count": len(bucket["rows"])}
            if total:
                got["sum"] = round(sum(
                    float(_path_value(r, total) or 0)
                    for r in bucket["rows"]
                    if _path_value(r, total) not in (None, "")), 6)
            groups.append(got)
        groups.sort(key=lambda g: (-g["count"], str(g["key"])))
        out = {"status": "done", "tool": spec["name"], "action": "query",
               "groups": groups, "count": len(rows)}
        if total:
            out["sumField"] = total
            out["sum"] = round(sum(g["sum"] for g in groups), 6)
        return _ok(out)
    if not isinstance(exprs, list) or not exprs:
        raise ValueError("ops.aggregate must be a non-empty list")
    norm = []
    for index, expr in enumerate(exprs):
        if not isinstance(expr, dict):
            raise ValueError("ops.aggregate[%d] must be an object" % index)
        op = str(expr.get("op") or "").lower()
        if op not in _AGG_OPS:
            raise ValueError("ops.aggregate[%d].op must be one of %s"
                             % (index, ", ".join(_AGG_OPS)))
        field = expr.get("field")
        if field:
            _check_path(spec, field, joined, "ops.aggregate[%d].field" % index)
        elif op != "count":
            raise ValueError("ops.aggregate[%d] needs a field for %s"
                             % (index, op))
        alias = str(expr.get("as")
                    or ("%s_%s" % (op, field) if field else op))
        norm.append((op, field, alias))
    groups = []
    for bucket in _group(rows, group):
        got = {"key": bucket["key"], "count": len(bucket["rows"])}
        for op, field, alias in norm:
            values = ([_path_value(r, field) for r in bucket["rows"]]
                      if field else bucket["rows"])
            got[alias] = _reduce(op, values)
        groups.append(got)
    having = ops.get("having")
    if having is not None:
        if not isinstance(having, dict):
            raise ValueError("ops.having must be an object of aggregate -> "
                             "value")
        aliases = {alias for _op, _field, alias in norm}
        unknown = sorted(set(having) - aliases)
        if unknown:
            raise ValueError("ops.having names %s, which ops.aggregate does "
                             "not produce (it has: %s)"
                             % (", ".join(unknown), ", ".join(sorted(aliases))))
        groups = [g for g in groups
                  if all(_having_ok(g.get(key), want)
                         for key, want in having.items())]
    groups.sort(key=lambda g: (-g["count"], str(g["key"])))
    return _ok({"status": "done", "tool": spec["name"], "action": "query",
                "groups": groups, "groupCount": len(groups),
                "count": len(rows)})


def _query(ctl, spec, ops):
    rows = _rows(ctl, spec, ops)
    joined = _join(ctl, spec, rows, ops.get("join"))
    if ops.get("sort"):
        _check_path(spec, str(ops["sort"]).lstrip("-"), joined, "ops.sort")
        rows = _sort(rows, ops["sort"])
    if ops.get("aggregate") is not None or ops.get("group_by") \
            or ops.get("sum_field") or ops.get("having") is not None:
        return _aggregate(rows, spec, ops, joined)
    if ops.get("fields"):
        rows = _project(rows, spec, ops["fields"], joined)
    try:
        limit = int(ops.get("limit", DEFAULT_LIMIT))
        offset = int(ops.get("offset", 0))
    except (TypeError, ValueError):
        raise ValueError("ops.limit and ops.offset must be integers")
    if limit < 1:
        raise ValueError("ops.limit must be at least 1")
    limit = min(limit, MAX_LIMIT)
    if offset < 0:
        raise ValueError("ops.offset must not be negative")
    page = rows[offset:offset + limit]
    out = {"status": "done", "tool": spec["name"], "action": "query",
           "records": page, "count": len(rows), "returned": len(page)}
    if len(page) != len(rows):
        out["truncated"] = True
    return _ok(out)


def _headers(rows):
    heads = []
    for rec in rows:
        for key in rec:
            if str(key).startswith("_") or key in heads:
                continue
            heads.append(key)
    return heads


def _cell(value):
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


def _export(ctl, spec, ops):
    fmt = str(ops.get("format") or "").lower().lstrip(".")
    path = ops.get("path")
    if path and not fmt:
        fmt = os.path.splitext(str(path))[1].lower().lstrip(".")
    fmt = fmt or "csv"
    if fmt not in _FORMATS:
        raise ValueError("ops.format must be one of %s" % ", ".join(_FORMATS))
    rows = _rows(ctl, spec, ops)
    joined = _join(ctl, spec, rows, ops.get("join"))
    if ops.get("sort"):
        _check_path(spec, str(ops["sort"]).lstrip("-"), joined, "ops.sort")
        rows = _sort(rows, ops["sort"])
    if ops.get("fields"):
        rows = _project(rows, spec, ops["fields"], joined)
    try:
        limit = int(ops.get("limit", MAX_EXPORT))
    except (TypeError, ValueError):
        raise ValueError("ops.limit must be an integer")
    rows = rows[:min(max(limit, 1), MAX_EXPORT)]
    if path:
        target = _workspace_path(ctl, path, "ops.path")
        os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    else:
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        folder = os.path.join(ctl.data, "exports")
        os.makedirs(folder, exist_ok=True)
        target = os.path.join(folder,
                              "%s-%s.%s" % (spec["name"], stamp, fmt))
    headers = _headers(rows)
    table = [[_cell(rec.get(h, "")) for h in headers] for rec in rows]
    export_files.write_any(target, fmt, "%s list" % spec["name"],
                           headers, table)
    return _ok({"status": "done", "tool": spec["name"], "action": "query",
                "export": target, "format": fmt, "count": len(rows),
                "headers": headers})


# --- writes -----------------------------------------------------------------

def _coerce(field, ftype, value):
    base = str(ftype).split("@", 1)[0]
    if field == "tags":
        return _as_list(value)
    if base == "boolean":
        if isinstance(value, bool):
            return value
        low = str(value).strip().lower()
        if low in ("true", "yes", "1", "done", "x", "on"):
            return True
        if low in ("false", "no", "0", "", "off", "none"):
            return False
        raise ValueError("field %s is a boolean; got %r" % (field, value))
    if base in ("money", "number"):
        try:
            return float(value)
        except (TypeError, ValueError):
            raise ValueError("field %s is a number; got %r" % (field, value))
    if value is None:
        return None
    if isinstance(value, (list, dict)):
        raise ValueError("field %s takes one value; got %r" % (field, value))
    return str(value)


def _clean_changes(spec, changes):
    if not isinstance(changes, dict) or not changes:
        raise ValueError("ops.changes must be a non-empty object")
    _check_keys(spec, changes, "ops.changes")
    types = _field_types(spec)
    out = {}
    for field, value in changes.items():
        if field in types:
            out[field] = _coerce(field, types[field], value)
        elif field == "tags":
            out[field] = _as_list(value)
        else:
            out[field] = value
    return out


def _tag_changes(rec, ops, changes):
    add = _as_list(ops.get("tags_add"))
    remove = _as_list(ops.get("tags_remove"))
    if not add and not remove:
        return changes
    held = rec.get("tags")
    held = held if isinstance(held, list) else _as_list(held)
    tags = [t for t in held if t.casefold() not in {r.casefold()
                                                   for r in remove}]
    for tag in add:
        if tag.casefold() not in {t.casefold() for t in tags}:
            tags.append(tag)
    merged = dict(changes)
    merged["tags"] = tags
    return merged


def _bulk(ctl, spec, ops, action):
    rows = _select(ctl, spec, ops, "a bulk %s" % action)
    if not rows:
        raise ValueError("no %s record matches that selector"
                         % spec["name"])
    if len(rows) > MAX_BULK:
        raise ValueError(
            "that selector matches %d records; a bulk %s is capped at %d. "
            "Narrow it with more filter fields" % (len(rows), action, MAX_BULK))
    if action == "edit":
        # A tag change is a change: a bulk edit that only adds or removes tags
        # needs no `changes` object, and demanding one made the call
        # impossible to express.
        changes = _clean_changes(spec, ops.get("changes")) \
            if ops.get("changes") else {}
        if not changes and not (_as_list(ops.get("tags_add"))
                                or _as_list(ops.get("tags_remove"))):
            raise ValueError(
                "a bulk edit needs ops.changes or ops.tags_add/tags_remove")
    else:
        changes = None
    keyed = [[str(r.get("id")), repr(ctl._content_key(r))] for r in rows]
    # The token stands for what the person saw AND what they asked to do with
    # it: a different change set over the same rows is a different request.
    signed = {"rows": keyed}
    if action == "edit":
        signed["changes"] = changes
        signed["tags_add"] = _as_list(ops.get("tags_add"))
        signed["tags_remove"] = _as_list(ops.get("tags_remove"))
    token = _digest(signed)
    given = str(ops.get("confirm_token") or "")
    if given != token:
        if given:
            raise ValueError(
                "the selection changed since that preview: %d %s record(s) "
                "now match, not the ones the token was made from. Preview it "
                "again" % (len(rows), spec["name"]))
        preview = {"status": "pending_confirm", "tool": spec["name"],
                   "action": action, "count": len(rows),
                   "ids": [r.get("id") for r in rows],
                   "labels": [_label(r) for r in rows][:10],
                   "confirm_token": token,
                   "note": "nothing was written: repeat the call with "
                           "ops.confirm_token to apply it"}
        if changes is not None:
            preview["changes"] = changes
        for key in ("tags_add", "tags_remove"):
            if ops.get(key):
                preview[key] = _as_list(ops[key])
        return _ok(preview)
    done, skipped = [], []
    for rec in rows:
        current = next((r for r in ctl._load(spec["name"])
                        if r.get("id") == rec.get("id")), None)
        if current is None:
            skipped.append({"id": rec.get("id"), "why": "gone"})
            continue
        try:
            if action == "edit":
                got = ctl.do_edit(spec["name"], current,
                                  _tag_changes(current, ops, changes))
            else:
                got = ctl.do_delete(spec["name"], current)
        except Exception as e:  # policy refusal: report, keep the rest
            skipped.append({"id": rec.get("id"), "why": str(e)})
            continue
        if got is None or got is False:
            skipped.append({"id": rec.get("id"), "why": "not written"})
        else:
            done.append(rec.get("id"))
    return _ok({"status": "done", "tool": spec["name"], "action": action,
                "updated": done if action == "edit" else None,
                "removed": done if action == "delete" else None,
                "skipped": skipped, "count": len(done)})


def _read_rows(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".json":
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            rows = data.get("rows") or data.get("records") or []
            heads = data.get("headers")
            if heads and rows and isinstance(rows[0], list):
                # the shape this layer exports: headers plus one list per row
                rows = [dict(zip(heads, row)) for row in rows]
            data = rows
        if not isinstance(data, list):
            raise ValueError("a JSON import must be a list of records")
        return data
    if ext in (".csv", ".tsv"):
        delim = "\t" if ext == ".tsv" else ","
        with open(path, newline="", encoding="utf-8") as fh:
            return list(csv.DictReader(fh, delimiter=delim))
    raise ValueError("an import reads .csv, .tsv or .json; got %r" % ext)


def _map_rows(spec, rows):
    types = _field_types(spec)
    lookup = {_norm_key(k): k for k in list(types) + ["tags"]}
    # Bookkeeping an export carries back is not a column to import: the store
    # assigns ids and history itself, so a round trip keeps the values.
    # owner/tenant/space/acl are the store's bookkeeping, not content: an
    # export carries them, so a round trip used to be refused field by field
    # instead of importing the values it had just written.
    ignored = {"id", "valid_from", "stated_since", "was", "created", "uses",
               "owner", "tenant", "space", "acl"}
    out, bad = [], []
    for index, raw in enumerate(rows):
        if not isinstance(raw, dict):
            bad.append({"row": index + 1, "why": "not an object"})
            continue
        row, unknown = {}, []
        for key, value in raw.items():
            if key is None or str(key).strip() == "":
                continue
            field = lookup.get(_norm_key(key))
            if field is None:
                if _norm_key(key) not in ignored \
                        and not _norm_key(key).endswith("_id"):
                    unknown.append(str(key))
                continue
            if value in (None, ""):
                continue
            try:
                row[field] = _coerce(field, types.get(field, "value"), value)
            except ValueError as e:
                unknown.append(str(e))
        if unknown:
            bad.append({"row": index + 1, "why": "; ".join(unknown)})
        elif row:
            out.append(row)
    return out, bad


def _import(ctl, spec, ops):
    path = ops.get("file")
    if not path:
        raise ValueError("ops.file is needed to import records")
    target = _workspace_path(ctl, path, "ops.file")
    if not os.path.isfile(target):
        raise ValueError("no import file at %s" % target)
    rows, bad = _map_rows(spec, _read_rows(target))
    if bad:
        raise ValueError("the import was refused: %s"
                         % json.dumps(bad[:5], default=str))
    if not rows:
        raise ValueError("the import file holds no usable records")
    if len(rows) > MAX_IMPORT:
        raise ValueError("the import holds %d records; one import is capped "
                         "at %d" % (len(rows), MAX_IMPORT))
    token = _digest(rows)
    given = str(ops.get("confirm_token") or "")
    if given != token:
        if given:
            raise ValueError(
                "the import file changed since that preview; read it again "
                "and confirm the new token")
        return _ok({"status": "pending_confirm", "tool": spec["name"],
                    "action": "create", "count": len(rows),
                    "sample": rows[:3], "confirm_token": token,
                    "note": "nothing was written: repeat the call with "
                            "ops.confirm_token to import"})
    made, folded = [], []
    held = {str(r.get("id")) for r in ctl._load_raw(spec["name"])}
    for row in rows:
        got = ctl.do_create(spec["name"], dict(row))
        if str(got.get("id")) in held:
            folded.append(got.get("id"))
        else:
            made.append(got.get("id"))
            held.add(str(got.get("id")))
    return _ok({"status": "done", "tool": spec["name"], "action": "create",
                "created": made, "folded": folded, "count": len(made)})


# --- the seam ---------------------------------------------------------------

def call(ctl, spec, args):
    """Run one structured record operation, or None when this is a plain call.

    A plain call keeps the sentence path exactly as it was; only a call that
    carries `ops` enters here, and then it is answered as data rather than as
    a sentence so nothing is silently reinterpreted.
    """
    try:
        ops = _ops(args)
    except ValueError as e:
        return _err(e)
    if ops is None:
        return None
    action = args.get("action")
    if isinstance(args.get("text"), str) and args["text"].strip():
        return _err("give either text or ops, not both: ops is already a "
                    "complete structured request")
    try:
        if action == "create":
            return _import(ctl, spec, ops)
        if action == "query":
            if ops.get("format") or ops.get("path"):
                return _export(ctl, spec, ops)
            return _query(ctl, spec, ops)
        if action in ("edit", "delete"):
            return _bulk(ctl, spec, ops, action)
        return _err("%s does not support ops for action %r"
                    % (spec["name"], action))
    except ValueError as e:
        return _err(e)
