"""Relation and identity graph over one workspace's record archives.

The record tools store rows; the links between them are ad hoc: a few
``*_id`` fields resolved at create time, and whatever string a person field
happens to hold. A question that spans tools ("which contacts have
meetings", "everything about Acme", "how much do I owe Acme") needs the
links to be readable, not only writable.

This graph is derived, never stored: it reads the same archives the engine
reads (through ``ctl._read``, so the policy filter and the workspace
boundary still apply) and builds

  - entities: a normalised key per person/organisation mention, with every
    record that mentions it. The fields are the ones the tool contract
    already declares: ``person_fields``, ``person``-typed fields, and the
    ``relations`` of kind ``record``.
  - record links: a declared relation field whose value is another row's id
    (``meeting.who_id -> contacts``), made symmetric.

A record is related to another when they share an entity or an id link.
The graph is a snapshot; the workflow layer rebuilds it after a mutation.
"""
import re

_PREPOSITION = re.compile(r"^(?:to|for|with|from|by|at|about)\s+", re.I)
_NOT_A_NAME = re.compile(r"^[\d\s:./+-]+$")
_STOP_NAMES = frozenset({"true", "false", "none", "null", "yes", "no"})


def entity_key(value):
    """The normalised identity of one field value, or None.

    "to Ana", "Ana" and "ana" are one person: the extraction layer sometimes
    keeps the preposition that introduced a recipient, and casing is not
    identity. Numbers, dates and booleans are values, not entities.
    """
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    text = _PREPOSITION.sub("", text).lower()
    text = re.sub(r"[^a-z0-9@._ -]", " ", text)
    text = " ".join(text.split())
    if not text or _NOT_A_NAME.match(text) or text in _STOP_NAMES:
        return None
    return text


def _entity_fields(spec):
    """The fields of one tool contract that name another entity."""
    fields = {f for f in (spec.get("person_fields") or []) if isinstance(f, str)}
    for field, kind in (spec.get("fields") or {}).items():
        if kind == "person":
            fields.add(field)
    for field, relation in (spec.get("relations") or {}).items():
        if isinstance(relation, dict) and relation.get("kind") == "record":
            fields.add(field)
    return sorted(fields)


class RelationGraph:
    """One workspace's records as entities and links."""

    def __init__(self, ctl):
        self.ctl = ctl
        self.rows = {}             # tool -> [record]
        self.by_id = {}            # id -> (tool, record)
        self.entity_records = {}   # key -> [(tool, record)]
        self.entity_display = {}   # key -> the mention as it was written
        self.record_entities = {}  # (tool, id) -> {key}
        self.record_links = {}     # (tool, id) -> {(tool, id)}
        self._build()

    # ------------------------------------------------------------- building
    def _build(self):
        specs = self.ctl.tools or {}
        for tool in sorted(specs):
            try:
                rows = self.ctl._read(tool) or []
            except Exception:  # noqa: BLE001 - one unreadable archive is not the graph
                rows = []
            self.rows[tool] = [r for r in rows if isinstance(r, dict)]
            for rec in self.rows[tool]:
                if rec.get("id") is not None:
                    self.by_id.setdefault(str(rec["id"]), (tool, rec))
        for tool, rows in self.rows.items():
            fields = _entity_fields(specs.get(tool) or {})
            for rec in rows:
                node = (tool, rec.get("id"))
                keys = self.record_entities.setdefault(node, set())
                for field in fields:
                    key = entity_key(rec.get(field))
                    if not key:
                        continue
                    keys.add(key)
                    bucket = self.entity_records.setdefault(key, [])
                    if (tool, rec) not in bucket:
                        bucket.append((tool, rec))
                    self.entity_display.setdefault(key, str(rec.get(field)).strip())
        for tool, rows in self.rows.items():
            relations = (specs.get(tool) or {}).get("relations") or {}
            for rec in rows:
                node = (tool, rec.get("id"))
                links = self.record_links.setdefault(node, set())
                for field, value in rec.items():
                    if not field.endswith("_id") or not isinstance(value, str):
                        continue
                    hit = self.by_id.get(value)
                    if hit is None:
                        continue
                    target = (relations.get(field[:-3]) or {}).get("target")
                    if target and hit[0] != target:
                        # The id names a row of another tool than the one the
                        # relation declares. The declaration is the meaning;
                        # do not guess a link from a coincident id.
                        continue
                    links.add((hit[0], hit[1].get("id")))
        for node, links in list(self.record_links.items()):
            for other in links:
                self.record_links.setdefault(other, set()).add(node)

    # -------------------------------------------------------------- reading
    def keys_for(self, query):
        """Entity keys a query string names (exact, or one token either way)."""
        want = entity_key(query)
        if not want:
            return []
        words = set(want.split())
        return [key for key in sorted(self.entity_records)
                if key == want or key in words or want in key.split()]

    def entities_of(self, tool, record):
        return set(self.record_entities.get((tool, record.get("id"))) or ())

    def related(self, left_tool, left, right_tool, right):
        lk = (left_tool, left.get("id"))
        rk = (right_tool, right.get("id"))
        if rk in (self.record_links.get(lk) or ()):
            return True
        return bool((self.record_entities.get(lk) or set())
                    & (self.record_entities.get(rk) or set()))

    def dossier(self, query):
        """tool -> records that mention the entity, across every archive.

        Identity links come first (the declared fields), then a plain mention
        in any text field: an invoice titled after the customer is about the
        customer even though its contract has no person field for it.
        """
        groups = {}
        seen = set()

        def add(tool, rec):
            key = (tool, rec.get("id"))
            if key in seen:
                return
            seen.add(key)
            groups.setdefault(tool, []).append(rec)

        for key in self.keys_for(query):
            for tool, rec in self.entity_records.get(key, []):
                add(tool, rec)
        for tool, rows in self.rows.items():
            for rec in rows:
                if self._mentions(rec, query):
                    add(tool, rec)
        return groups

    def _mentions(self, record, query):
        want = entity_key(query)
        if not want:
            return False
        words = set(want.split())
        for field, value in record.items():
            if field in ("valid_from", "stated_since", "id", "was"):
                continue
            if not isinstance(value, str):
                continue
            have = entity_key(value)
            if not have:
                continue
            if have == want or have in words or set(have.split()) & words:
                return True
        return False

    def money_total(self, query):
        """Sum every money field of the records the entity is linked to."""
        groups = self.dossier(query)
        total = 0.0
        for tool, rows in groups.items():
            spec = self.ctl.tools.get(tool) or {}
            money = [f for f, kind in (spec.get("fields") or {}).items()
                     if kind == "money"]
            for rec in rows:
                for field in money:
                    try:
                        total += float(rec.get(field) or 0)
                    except (TypeError, ValueError):
                        pass
        return total, groups
