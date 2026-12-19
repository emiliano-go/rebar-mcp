"""CRUD actions over record tools (ToolCtl mixin)."""
import datetime
import hashlib
import json
import os
import re
import sys
import time

from core_py.shared import (ASK_STOP, DELETE_VERBS, EDIT_VERBS, LEARN_STOP,
                     NONAME_GEN, ReadOnlyWrite, _ABSENT, _verb_hit,
                     QUANTITY_RX, possessive_tail)

# set-like tools (declared per spec as "set_like": true) fold a create
# onto the existing same-name record instead of duplicating it.


def _aware(stamp):
    """A stamp from a record as an instant the store can compare.

    Records keep naive local times, and a store that orders instants refuses to
    compare one of those with anything. A naive stamp means this machine's own
    clock, so the offset it ends up carrying is this machine's.
    """
    if not stamp:
        return None
    try:
        got = datetime.datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if got.tzinfo is None:
        got = got.astimezone()
    return got.isoformat(timespec="microseconds")


def _now_aware():
    """Now with the machine's UTC offset, for a store that orders instants.

    The readable stamps here are naive local times, which is fine on disk and
    fatal in a store that compares instants: a naive value next to an aware one
    raises and takes the query with it. An event says when it happened in
    absolute time, so it carries the offset the machine runs in.
    """
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _now_stamp():
    """The instant a value became true, precise enough to order corrections.

    Whole-second timestamps collapsed a create and the correction that followed
    it into one instant, so the window a value was true for could not say it had
    ever changed. The journal and the `created` fields keep the readable stamp;
    validity windows take this one.
    """
    return datetime.datetime.now().isoformat(timespec="microseconds")


def _now_window():
    """Now with the offset and the microseconds, for a validity window's edge.

    A window closed at the instant it opened is not a window at all, and the
    store refuses one: it validates that the end is later than the start. Seconds
    are too coarse for that, because a correction made in the same second as the
    statement it replaces would ask the store to close a window of zero length
    and be told no, leaving the replaced value open-ended and answering questions
    about now.
    """
    return datetime.datetime.now().astimezone().isoformat(
        timespec="microseconds")


def _older(left, right):
    """Whether one stamp is strictly earlier than another, as instants.

    One side is usually naive local (a record's own clock) and the other aware
    (an edge that came back from the store), and comparing those two raises
    instead of answering. A missing stamp is not older than anything: unknown is
    not the same as ancient, and a window whose start nobody wrote down cannot be
    shown to open before a date.
    """

    def got(stamp):
        if not stamp:
            return None
        try:
            out = datetime.datetime.fromisoformat(str(stamp))
        except ValueError:
            return None
        return out if out.tzinfo else out.astimezone()

    one, other = got(left), got(right)
    return one is not None and other is not None and one < other


def _same_subject(left, right):
    """Do two records name the same thing? Case, spacing and articles do not matter."""
    def key(value):
        words = str(value or "").lower().replace("'s", "").split()
        return " ".join(w for w in words if w not in ("a", "an", "the"))
    return key(left) == key(right) and key(left) != ""


class CrudMixin:
    def _next_id(self, tool):
        # never reuse an id: scan live records AND the journal, take max+1
        records = self._load_raw(tool)
        prefix = self.tools[tool].get("id_prefix", "n")
        pat = re.compile(r"^%s(\d+)$" % re.escape(prefix))
        used = [int(m.group(1)) for r in records
               for m in [pat.match(str(r.get("id", "")))] if m]
        jpath = self._path(tool, "journal")
        if os.path.exists(jpath):
            for line in open(jpath):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                for part in (e.get("before"), e.get("after")):
                    if isinstance(part, dict):
                        m = pat.match(str(part.get("id", "")))
                        if m:
                            used.append(int(m.group(1)))
        return "%s%d" % (prefix, (max(used) if used else 0) + 1)

    def _content_key(self, rec):
        """What a record SAYS, without bookkeeping: for exact duplicates.

        Ids, write stamps, history and derived relations differ on every
        copy of the same record, so they are left out; two records with the
        same remaining fields and values are the same thing said twice.
        Numbers compare as numbers, so 25 and 25.0 are one amount.
        """
        # owner/tenant/space/acl are stamped by _acl_before_save after this
        # check, so without them here a record's first copy (already stamped)
        # and its restatement (not yet stamped) never compared equal and every
        # repeated create wrote a second row.
        ignore = {"id", "valid_from", "stated_since", "was", "created",
                  "uses", "owner", "tenant", "space", "acl"}
        parts = []
        for k, v in (rec or {}).items():
            # A relation's stored id is derived from the name beside it, so
            # it says nothing new about what the record IS - and it is absent
            # on the first copy (the person did not exist yet) and present on
            # the second, which made an exact duplicate look different.
            if k in ignore or str(k).endswith("_id") \
                    or str(k).startswith("_") or v in (None, "", [], {}):
                continue
            if isinstance(v, bool):
                norm = ("bool", v)
            elif isinstance(v, (int, float)):
                norm = ("num", float(v))
            else:
                norm = ("str", json.dumps(v, sort_keys=True, default=str))
            parts.append((k, norm))
        return tuple(sorted(parts))

    def _exact_duplicate(self, records, rec):
        key = self._content_key(rec)
        if not key:
            return None
        for old in records or []:
            if self._content_key(old) == key:
                return old
        return None

    def do_create(self, tool, fields):
        # THE write choke point: every create - chat dispatch, confirmed
        # pending, intent-decoder replay, plan step - passes this gate
        if getattr(self, "_read_only", False):
            raise ReadOnlyWrite(tool)
        self._authorize(tool, "create")
        self._last_create_duplicate = None
        records = self._load_raw(tool)
        visible = self._read(tool)
        nouns = fields.pop("_nouns", None)
        fields.pop("_persons", None)
        stated = fields.pop("_stated_since", None)
        rec = {"id": self._next_id(tool)}
        for f in self.tools[tool]["fields"]:
            if f in fields and fields[f] is not None:
                rec[f] = fields[f]
        name_field = "item" if "item" in self.tools[tool]["fields"] else \
            ("title" if "title" in self.tools[tool]["fields"] else None)
        if name_field and name_field not in rec:
            if nouns and nouns["specific"]:
                rec[name_field] = " ".join(nouns["specific"])
            elif nouns and nouns["generic"]:
                g = next((x for x in nouns["generic"]
                          if x not in NONAME_GEN), None)
                if g:
                    who = fields.get("who")
                    rec[name_field] = "%s with %s" % (g, who) if who \
                        else g
        # the dates go on before the fold, because a restated subject takes the
        # fold path and a fold can only carry dates it was handed. Set after it,
        # a restatement of a dated fact kept the replaced value's start date, and
        # the store was then asked to open a successor in 2019 beside a
        # predecessor it could only close today: both values true in between.
        # the moment a record became true is part of the record: without it a
        # correction cannot say when the old value stopped applying, and the
        # store could not answer "what was it before"
        rec.setdefault("valid_from", _now_stamp())
        if stated:
            # when the fact became true, kept apart from when it was written:
            # "since 2019" names a window that opened before this conversation,
            # and the mirror needs that edge to answer a question about 2019
            rec["stated_since"] = stated
        if (self.tools.get(tool) or {}).get("set_like") \
                and name_field and rec.get(name_field):
            folded = self._fold_set(
                tool, records, rec, name_field,
                visible_ids={str(r.get("id")) for r in visible})
            if folded is not None:
                return folded
        # A create whose fields are exactly a record already there is the
        # same thing said twice, not a second thing: it is not written
        # again. A changed field (another city, another time, another last
        # name) makes the key differ, so a real second record is still made.
        # A ledger row is an occurrence, not an identity: two identical
        # purchases are two purchases, and the totals and averages over them
        # have to count both, so the transaction ledgers are exempt. Every
        # other record tool treats an identical create as the same thing
        # said twice.
        ledger = tool in ("expenses", "payments")
        if not ledger:
            duplicate = self._exact_duplicate(visible, rec)
            if duplicate is not None:
                self._last_create_duplicate = duplicate
                self._remember(tool, duplicate)
                # nothing was written, so there is nothing for undo to take
                # back: undoing an older change after a no-op would reach
                # past what the person last asked for
                self._undo_entry = None
                return duplicate
        self._derive_relations(tool, rec)
        self._save(tool, records + [rec])
        self._journal(tool, "create", None, rec)
        self._undo_entry = {"kind": "create", "tool": tool,
                            "id": rec["id"], "after": dict(rec)}
        self._remember(tool, rec)
        return rec

    def _derive_relations(self, tool, rec):
        """A relation the declaration types, resolved against the registry.

        A procedure names the tools it calls on, and that naming is the useful
        part: it is what makes a procedure memory rather than a text blob. The
        relation is not trusted as written, though. It is resolved against the
        tools the registry actually declares, so a procedure that names
        something absent gets no relation to it instead of a dangling one.
        """
        relations = (self.tools.get(tool) or {}).get("relations") or {}
        rel = relations.get("uses")
        if rel:
            text = " ".join(str(rec.get(f, "") or "")
                            for f in ("title", "value")).lower()
            found = []
            for name in self.tools:
                if name == tool:
                    continue
                if re.search(r"\b%ss?\b" % re.escape(name), text):
                    found.append(name)
            rec["uses"] = sorted(found)
        # A field relation ("this note is about that contact") is resolved
        # against the records the target tool actually holds: the canonical
        # name and the id are stored, so a later query can join on either and
        # a renamed contact does not orphan what pointed at it.
        for field, decl in relations.items():
            if field == "uses":
                continue
            target = decl.get("target") if isinstance(decl, dict) else decl
            if not target or target not in self.tools:
                continue
            value = rec.get(field)
            if not isinstance(value, str) or not value.strip():
                continue
            for row in self._read(target):
                title = (row.get("title") or row.get("item")
                         or row.get("name"))
                if _same_subject(value, title):
                    rec[field] = title
                    rec[field + "_id"] = row.get("id")
                    break

    def _fold_set(self, tool, records, rec, name_field, visible_ids=None):
        """Fold a repeated subject into the record already there.

        A shopping list is a set: "add milk" said twice leaves one milk, not a
        list the gate cannot tell apart when it asks which one you meant. Only
        fields the caller actually supplied can change, so restating an item
        never clears a flag set earlier.

        A fold that changes a value is a correction, and it keeps the same
        bookkeeping an edit does: the replaced value moves into the history list
        with the window it held, the row's written stamp moves to now, and the
        start date comes from the sentence that supplied the value or from
        nowhere at all. Skipping that was how restating a dated fact produced a
        successor opening in 2019 beside a predecessor that could only be closed
        today - two values true for the years between - and left the mirror
        without the old start it needs to close the window where the new one
        opens.
        """
        for r in records:
            if visible_ids is not None and str(r.get("id")) not in visible_ids:
                continue
            if not _same_subject(r.get(name_field), rec.get(name_field)):
                continue
            # valid_from/stated_since are bookkeeping, not what the caller
            # said: a restatement of the same item carries a fresh write
            # stamp, and counting it as a change bumped the record's window
            # (and journalled an empty edit) for a sentence that changed
            # nothing. Only a value the caller actually supplied can grow a
            # set member; a real correction still reaches the value branch.
            grew = {k: v for k, v in rec.items()
                    if k not in ("id", "created", "valid_from",
                                 "stated_since") and v is not None
                    and r.get(k) != v}
            if grew:
                if "qty" in grew:
                    # A set is restated to mean "more of it", not "only
                    # this many": 10 g of eggs then 3 eggs is 10 g + 3,
                    # not 3 g. Only quantities in the same unit add;
                    # a number said in another measure ("3 eggs" after
                    # "10 g eggs") is a correction of both the quantity
                    # and the unit, because keeping grams on a count
                    # would make the row claim something never said.
                    try:
                        old_n = (float(r["qty"])
                                 if r.get("qty") is not None else None)
                        new_n = float(grew["qty"])
                    except (TypeError, ValueError):
                        old_n = new_n = None
                    if old_n is not None and new_n is not None:
                        old_unit = str(r.get("unit") or "").strip().lower()
                        # a sentence that states no unit counts things; it
                        # does not inherit the old measure ("3 eggs" is not
                        # 3 grams because the row said grams before)
                        new_unit = str(grew.get("unit") or "").strip().lower()
                        if old_unit == new_unit:
                            grew["qty"] = old_n + new_n
                        elif "unit" not in grew:
                            # an explicit new unit is itself the correction;
                            # without one the number is a count and the old
                            # measure no longer describes the row
                            grew["unit"] = ""
                before = dict(r)
                if "value" in grew:
                    now = _now_stamp()
                    was = list(r.get("was") or [])
                    was.append({"at": now, "valid_from": r.get("valid_from"),
                                "since": r.get("stated_since"),
                                "changed": {"value": r.get("value")}})
                    r["was"] = was
                    r["valid_from"] = now
                    if not rec.get("stated_since"):
                        # said now, and the sentence named no date: the value did
                        # not begin in the year the value it replaces began
                        r.pop("stated_since", None)
                    else:
                        # a dated correction moves the window's start too; the
                        # field is bookkeeping, so it is applied here with the
                        # value rather than riding in `grew`
                        r["stated_since"] = rec["stated_since"]
                r.update(grew)
                self._save(tool, records)
                self._journal(tool, "edit", before, r)
                self._undo_entry = {"kind": "edit", "tool": tool,
                                    "id": r["id"], "before": before,
                                    "after": dict(r)}
            self._remember(tool, r)
            return r
        return None

    def do_edit(self, tool, rec, changes):
        if getattr(self, "_read_only", False):
            raise ReadOnlyWrite(tool)
        self._authorize(tool, "edit")
        # a day the correcting sentence named is an edge, not a field. It is not
        # declared, so leaving it in `changes` would write a date into the record
        # as if it were a value and file the previous value into `was` as though
        # the person had changed two things instead of one
        changes = dict(changes or {})
        stated = changes.pop("_stated_since", None)
        records = self._load_raw(tool)
        for r in records:
            if r["id"] == rec["id"]:
                before = dict(r)
                now = _now_stamp()
                # A correction does not destroy what it corrects. Every field
                # whose value actually changes moves its old value into `was`
                # with the window it was true for, so the store can answer what
                # it used to be and that answer carries its own dates. A field
                # set to the value it already holds is not a change and leaves
                # no row, so saying the same thing twice does not grow history.
                moved = {k: r.get(k) for k, v in changes.items()
                         if k not in ("was", "valid_from") and r.get(k) != v}
                if moved:
                    was = list(r.get("was") or [])
                    # the window the replaced value occupied starts at the day it
                    # said it began, not at the day it was written down: a fact
                    # taught today as true since 2019 has been true since 2019,
                    # and closing its window on the day of the lesson would leave
                    # it current for the years its successor already covers
                    was.append({"at": now, "valid_from": r.get("valid_from"),
                                "since": r.get("stated_since"),
                                "changed": moved})
                    r["was"] = was
                    # written now either way: when a value was learned and when it
                    # became true are two facts about it, and collapsing them is
                    # what dated every correction to the moment of the correction
                    r["valid_from"] = now
                    if stated:
                        r["stated_since"] = stated
                    else:
                        # the new value was said now and the sentence gave it no
                        # date, so it did not begin in an earlier year merely
                        # because the value it replaces did
                        r.pop("stated_since", None)
                r.update({k: v for k, v in changes.items()
                          if k not in ("was", "valid_from")})
                self._derive_relations(tool, r)
                self._save(tool, records)
                self._journal(tool, "edit", before, r)
                self._undo_entry = {"kind": "edit", "tool": tool,
                                    "id": r["id"], "before": before,
                                    "after": dict(r)}
                self._remember(tool, r)
                return r
        return None

    def do_delete(self, tool, rec):
        if getattr(self, "_read_only", False):
            raise ReadOnlyWrite(tool)
        self._authorize(tool, "delete")
        records = self._load_raw(tool)
        gone = next((r for r in records if r["id"] == rec["id"]), None)
        kept = [r for r in records if r["id"] != rec["id"]]
        if gone is None or len(kept) == len(records):
            return False
        self._save(tool, kept)
        # Journal the row that was removed, not the words that named it. The
        # journal is a record of what happened, and the memory mirror needs what
        # only the stored row knows, such as which memory it was copied to;
        # handed the parsed fields instead, it left that memory behind and a
        # forgotten fact kept answering.
        self._journal(tool, "delete", gone, None)
        self._undo_entry = {"kind": "delete", "tool": tool,
                            "id": gone["id"], "before": dict(gone)}
        return True

    def _undo_label(self, rec):
        for name in ("item", "title", "who", "id"):
            if rec.get(name):
                return str(rec[name])
        return "record"

    def _undo_refusal(self, tool, entry, why):
        return {"status": "abstain", "reason": "no_record",
                "tool": tool, "action": "undo",
                "detail": "the %s %s %s, so I left it alone"
                          % (tool, entry.get("id"), why)}

    def undo_last(self):
        """Take back the last mutation this session made, once.

        Bounded on purpose: one step, only this user's own write, and only
        while the row still holds exactly what that write left. A later
        change - this session, another tool, another process - makes it a
        refusal instead of a silent overwrite, because the row is no longer
        the thing the person asked to take back. The slot is consumed by the
        attempt, so a second "undo" cannot walk further back in history.
        """
        if getattr(self, "_read_only", False):
            raise ReadOnlyWrite("undo")
        entry = getattr(self, "_undo_entry", None)
        self._undo_entry = None
        if not entry:
            return {"status": "abstain", "reason": "no_record",
                    "tool": "undo", "action": "undo",
                    "detail": "no change of mine to undo in this session"}
        tool = entry["tool"]
        records = self._load_raw(tool)
        cur = next((r for r in records if r.get("id") == entry["id"]), None)
        if entry["kind"] == "create":
            if cur is None:
                return self._undo_refusal(tool, entry, "is already gone")
            if self._content_key(cur) != self._content_key(entry["after"]):
                return self._undo_refusal(tool, entry, "changed since I saved it")
            self._authorize(tool, "delete")
            self._save(tool, [r for r in records
                              if r.get("id") != entry["id"]])
            self._journal(tool, "delete", cur, None)
            last = getattr(self, "_last_record", None)
            if last and last.get("id") == entry["id"]:
                self._last_record = None
            return {"status": "done", "tool": tool, "action": "undo",
                    "record": cur,
                    "value": "Undone: removed the %s I just saved (%s)."
                             % (tool, self._undo_label(cur))}
        if entry["kind"] == "edit":
            if cur is None:
                return self._undo_refusal(tool, entry, "is already gone")
            if self._content_key(cur) != self._content_key(entry["after"]):
                return self._undo_refusal(tool, entry, "changed since I edited it")
            self._authorize(tool, "edit")
            restored = dict(entry["before"])
            records[records.index(cur)] = restored
            self._save(tool, records)
            self._journal(tool, "edit", cur, restored)
            return {"status": "done", "tool": tool, "action": "undo",
                    "record": restored,
                    "value": "Undone: restored the %s '%s' I edited."
                             % (tool, self._undo_label(restored))}
        # a delete is undone by putting the same row back: same id, same
        # fields, so anything that referred to it still does
        if cur is not None:
            return self._undo_refusal(tool, entry, "is already back")
        self._authorize(tool, "create")
        restored = dict(entry["before"])
        self._save(tool, records + [restored])
        self._journal(tool, "create", None, restored)
        return {"status": "done", "tool": tool, "action": "undo",
                "record": restored,
                "value": "Undone: restored the %s I removed (%s)."
                         % (tool, self._undo_label(restored))}

    def _remember(self, tool, rec):
        """Note the record a turn just created or changed."""
        fields = self.tools.get(tool, {}).get("fields") or {}
        for name in ("item", "title", "who"):
            if name in fields and rec.get(name):
                label = str(rec[name])
                # a fact is addressed with its possessive: "update my wifi"
                # routes to facts, while a bare "update wifi" reaches a
                # different tool, so the standing label carries the "my"
                if name == "title" and "value" in fields:
                    label = "my " + label
                self._last_record = {"tool": tool, "id": rec.get("id"),
                                     "label": label}
                return

    def _resolve_anaphor(self, text):
        """Make 'move it to Monday' a sentence that stands alone.

        Only an edit/delete carrying a pronoun is rewritten: creates name
        their own subject, and ordinary prose ("what is that noise") must
        never be doctored.
        """
        rec = getattr(self, "_last_record", None)
        m = self.ANAPHOR_RE.search(text or "")
        if not rec or m is None:
            return text
        if self.ANAPHOR_DETERMINER_RE.match(text, m.start()):
            # the pronoun is a determiner, so the sentence already names what
            # it is about. Substituting the last record here rewrote "forget
            # that my milk is two litres" into "forget my milk my milk is two
            # litres", and that extra noun routed to the shopping list and
            # deleted its row instead of the fact that was asked about.
            return text
        if not _verb_hit(text.lower(), EDIT_VERBS + DELETE_VERBS):
            return text
        rewritten = self.ANAPHOR_RE.sub(rec["label"], text, count=1)
        if rewritten != text:
            # the label alone cannot identify the record (titles repeat), so
            # the subject itself is carried for extraction's tie-break
            self._anaphor_record = rec
        return rewritten

    def _quoted_absent(self, text, rec):
        """The value a destructive sentence asserts that the record lacks.

        "Forget that my milk is two litres" asserts two things: a thing and an
        amount. A list row that shares the thing holds no amount, so confirming
        it would destroy something the owner never described. Only an asserted
        quantity counts as a second part: "the meeting that is on friday"
        describes one record, not two, and must stay deletable.
        """
        m = re.search(r"\b(?:is|was)\s+([^,;]{2,40}?)\s*$",
                      str(text or "").strip().rstrip("?.!"), re.I)
        if not m:
            return None
        want = m.group(1).strip().lower()
        if not (QUANTITY_RX.match(want) or re.search(r"\d", want)):
            return None
        held = " ".join(str(v) for v in (rec or {}).values()).lower()
        return None if want in held else want

    def _totem(self):
        if os.environ.get("REBAR_TOTEM") != "1":
            return None
        try:
            try:
                import totem_client
            except ImportError:
                totem_client = _ABSENT
            return totem_client.shared_client()
        except Exception:
            return None

    def _totem_statement(self, rec):
        title = rec.get("title", rec.get("item", rec["id"]))
        return "%s's %s is %s" % (self.user, title, rec.get("value", ""))

    def _totem_mirror_event(self, tool, action, before, after):
        """One memory per mutation: what happened, when, to which record.

        Episodic memory is the journal in the store a person can search, so it
        is written where every mutation already passes. A tool that mirrors its
        records directly is skipped, because its record is already there and an
        event would be a second copy of the same fact. A Totem failure stays a
        note on stderr: the archive is still the truth.
        """
        if os.environ.get("REBAR_TOTEM_EPISODIC", "1") != "1":
            return None
        if (self.tools.get(tool) or {}).get("totem_mirror"):
            return None
        c = self._totem()
        if c is None:
            return None
        rec = after or before or {}
        rid = str(rec.get("id", "?"))
        named = [str(rec[k]) for k in ("title", "item", "name", "person")
                 if rec.get(k)]
        past = {"create": "added", "edit": "changed",
                "delete": "removed"}.get(action, action)
        # The event happened when the journal row was written: a create or an
        # edit is happening now, and a deletion certainly is. The record's own
        # stamps are naive local times and a store that orders instants refuses
        # to compare those, so the event carries the machine's offset instead of
        # copying a field.
        stamp = _now_aware()
        statement = "%s %s %s %s%s" % (
            self.user, past, tool.replace("_", " "),
            ", ".join(named) or rid,
            (" on " + str(stamp)) if stamp else "")
        try:
            return c.memory_create(
                "observation",
                "rebar event: %s %s %s" % (tool, action, rid),
                statement,
                self._memory_tags(
                    ["rebar", "memory:episodic", "tool:" + tool,
                     "action:" + action, "user:" + self.user]),
                metadata=self._memory_meta(
                    {"rebar": True, "rebar_user": self.user,
                     "kind": "episodic", "tool": tool,
                     "action": action, "record": rid,
                     "observation":
                     "an event in the owner's own tools, written by the "
                     "journal so it can be recalled by tool and moment"}),
                asserted_by="runtime",
                valid_from=stamp)
        except Exception as e:
            sys.stderr.write("rebar totem event mirror failed: %s\n" % e)
            return None

    @staticmethod
    def _doc_tags(name, key):
        """The two tags a document's sections carry, sized for the store.

        Totem refuses a tag longer than 100 characters, and a book's filename
        can be longer than that on its own: the Gallier volume's name is 208
        characters, so every one of its sections failed to mirror and the file
        was simply absent from documentary memory, with the only trace a line of
        stderr per section. A name that fits keeps the tag it has always had, so
        an existing archive is still recognised as already written; a name that
        does not is folded to a slug and a digest of the full name, which keeps
        two long names that share a prefix apart. The full name still rides in
        metadata, which has no length limit.
        """
        plain = "doc:%s" % name
        version = "%s:%s" % (plain, key)
        if len(version) <= 80:
            return plain, version
        stem = os.path.basename(str(name or ""))
        slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:40].strip("-")
        digest = hashlib.sha256(stem.encode("utf-8", "replace")).hexdigest()[:8]
        plain = "doc:%s:%s" % (slug or "document", digest)
        return plain, "%s:%s" % (plain, key)

    def _documentary_memory(self, doc, sections, kept):
        """One memory per document section, carrying the anchor it came from.

        Finding 2D asks documentary memory to keep the structure a document
        declared. A section is the unit a person quotes and the unit an answer
        points at, so each section becomes one memory naming its file, its
        section path and the byte range it was read from. A file that declared
        no heading stays one memory with an empty section, because an invented
        heading is a citation nobody wrote.

        Dedupe is per file and per content hash: re-ingesting an unchanged
        folder costs one search per file, not one write per section. A file
        that changed is written again as new memories, which is the honest
        result of a document changing underneath the store.
        """
        c = self._totem()
        if c is None:
            return {"written": 0, "files_skipped": 0, "failed": 0,
                    "deferred": 0, "reason": "totem off"}
        path_of = {}
        for p in kept:
            path_of[os.path.basename(p)] = p
        per_file = {}
        for s in sections or []:
            per_file.setdefault(s["file"], []).append(s)
        written = skipped = failed = deferred = 0
        deadline = time.monotonic() + self.DOC_MIRROR_SECONDS
        stopping = False
        for name in sorted(per_file):
            secs = per_file[name]
            key = hashlib.sha256(
                b"".join(doc[s["start"]:s["end"]] for s in secs)).hexdigest()[:12]
            file_tag, tag = self._doc_tags(name, key)
            try:
                if c.memory_search(name, tags=[tag], limit=1,
                                   require_all_tags=True):
                    skipped += 1
                    continue
            except Exception as e:
                sys.stderr.write("rebar documentary dedupe failed: %s\n" % e)
            try:
                stamp = datetime.datetime.fromtimestamp(
                    os.path.getmtime(path_of[name])).astimezone().isoformat(
                        timespec="seconds")
            except (KeyError, OSError):
                stamp = _now_aware()
            for s in secs:
                text = doc[s["start"]:s["end"]].decode("latin-1", "replace")
                text = re.sub(r"^###\s+.*?\(\w+\)\s*\n", "", text)
                # the document's own heading repeats the section this memory
                # already names in its title, and a one-line statement cannot
                # hold the source's paragraph breaks
                text = re.sub(r"\A\s*#{1,6}[^\n]*", "", text)
                text = " ".join(text.split())
                if not text:
                    continue
                where = s["section"] or ""
                title = "rebar document: %s%s" % (
                    name, (", " + where) if where else "")
                statement = "%s%s: %s" % (
                    name, (" section " + where) if where else "", text[:400])
                if stopping or time.monotonic() > deadline:
                    # the bucket is empty or the slice is spent. The section is
                    # not lost: the next ingest skips what is already written and
                    # carries on from here, which is why this is counted apart
                    # from a failure.
                    stopping = True
                    deferred += 1
                    continue
                for attempt in range(self.DOC_RETRIES):
                    try:
                        c.memory_create(
                            "observation", title, statement,
                            self._memory_tags(
                                ["rebar", "memory:documentary", file_tag,
                                 tag]),
                            metadata=self._memory_meta(
                                {"rebar": True, "rebar_user": self.user,
                                 "kind": "documentary", "file": name,
                                      "section": where,
                                      "anchor": [s["start"], s["end"]],
                                      "chars": len(text),
                                 "observation":
                                 "a section of a document the owner "
                                 "ingested, kept with the file and the "
                                 "byte range it was read from"}),
                            asserted_by="runtime", valid_from=stamp)
                        written += 1
                        break
                    except Exception as e:
                        rate = "rate limit" in str(e)
                        if rate and attempt + 1 < self.DOC_RETRIES:
                            # ten writes a second is the refill, so this is a
                            # wait and not a failure
                            time.sleep(0.12)
                            continue
                        if rate:
                            stopping = True
                            deferred += 1
                        else:
                            failed += 1
                            sys.stderr.write(
                                "rebar documentary mirror failed: %s\n" % e)
                        break
        return {"written": written, "files_skipped": skipped,
                "failed": failed, "deferred": deferred}

    def _tenant_scope(self):
        """(org, space) when this turn runs in an organisation workspace."""
        from rebar_mcp_server.orgs import org_of_workspace
        org = org_of_workspace(self.user)
        return (org, "org") if org else (None, None)

    def _memory_tags(self, tags):
        """Add the organisation and space tags an org turn's memory needs.

        The Totem store is shared by the whole OS account, so ownership is a
        tag convention. A row written in an org workspace already carries
        user:org-<id>; naming the org and the space beside it makes an
        owner/org query possible without parsing the workspace id.
        """
        out = list(tags or [])
        org, space = self._tenant_scope()
        if org:
            for tag in ("org:" + org, "space:" + space):
                if tag not in out:
                    out.append(tag)
        return out

    def _memory_meta(self, meta):
        out = dict(meta or {})
        org, space = self._tenant_scope()
        if org:
            out.setdefault("rebar_org", org)
            out.setdefault("rebar_space", space)
        return out

    def _totem_mirror_create(self, tool, rec):
        c = self._totem()
        if c is None:
            return None
        title = rec.get("title", rec.get("item", rec["id"]))
        since = _aware(rec.get("stated_since"))
        try:
            r = c.memory_create(
                "observation",
                "rebar fact: %s (user:%s)" % (title, self.user),
                self._totem_statement(rec),
                self._memory_tags(
                    ["rebar", "memory:factual", "fact", "user:" + self.user,
                     "topic:" + title]),
                metadata=self._memory_meta(
                    {"rebar": True, "rebar_user": self.user,
                     "topic": title, "value": rec.get("value", ""),
                     "observation":
                     "user-stated personal fact, taught via the "
                     "REBAR facts tool"}),
                asserted_by="user",
                # a fact the owner dated began when they said it did: without
                # this the store dated every fact from the moment it was taught,
                # so a sentence that said 2019 answered nothing about 2020
                **({"valid_from": since} if since else {}))
            mid = r.get("id") if isinstance(r, dict) else None
            if mid:
                records = self._load_raw(tool)
                for x in records:
                    if x["id"] == rec["id"]:
                        x["totem_id"] = mid
                self._save(tool, records)
                rec["totem_id"] = mid
            return mid
        except Exception as e:
            sys.stderr.write("rebar totem mirror create failed: %s\n" % e)
            return None

    def _totem_mirror_update(self, tool, rec):
        """A corrected fact becomes a successor, and the old one keeps its past.

        Overwriting the statement in place was simpler and destroyed exactly the
        thing a correction is about. The reason string said supersede while the
        earlier value was gone, so the only surviving history was this tool's own
        copy of the record, and the store could not answer "what did I say it was
        before" at all: the older value had stopped existing rather than stopped
        being true.
        """
        if not rec:
            return None
        c = self._totem()
        if c is None:
            return None
        old = rec.get("totem_id")
        title = rec.get("title", rec.get("item", rec["id"]))
        # the new value began when its sentence said, when it said anything. A
        # correction dated in the past is a statement about a time before this
        # turn, and dating the successor to this turn would leave both values
        # true for every year between the two
        stamp = _aware(rec.get("stated_since")) or _now_window()
        try:
            r = c.memory_create(
                "observation",
                "rebar fact: %s (user:%s)" % (title, self.user),
                self._totem_statement(rec),
                self._memory_tags(
                    ["rebar", "memory:factual", "fact", "user:" + self.user,
                     "topic:" + title]),
                metadata=self._memory_meta(
                    {"rebar": True, "rebar_user": self.user,
                     "topic": title, "value": rec.get("value", ""),
                     "observation":
                     "user-stated personal fact, taught via the "
                     "REBAR facts tool"}),
                asserted_by="user", valid_from=stamp, supersedes_id=old)
            mid = r.get("id") if isinstance(r, dict) else None
            if not mid:
                return None
            if old:
                # close the window the older value was true for, so a question
                # about now stops there while a question about before still
                # reaches it; without this the store would return both values as
                # current, which its own search does even for stale rows. It
                # closes where the successor opened rather than at this turn, so
                # the two windows meet instead of overlapping
                edge = stamp
                was = (rec.get("was") or [{}])[-1]
                held = was.get("since") or was.get("valid_from")
                if not _older(held, stamp):
                    # a window cannot close before it opens, and the store says
                    # so rather than accepting it. A successor dated earlier than
                    # the value it replaces, or one whose start nobody recorded,
                    # still has to stop the old value being current, so it stops
                    # now and the overlap is the person's own statement rather
                    # than an invention of this function
                    edge = _now_window()
                try:
                    c.memory_update(old, valid_to=edge,
                                    reason="rebar superseded by %s" % mid)
                except Exception as e:
                    sys.stderr.write("rebar totem close failed: %s\n" % e)
                records = self._load_raw(tool)
            for x in records:
                if x["id"] == rec["id"]:
                    x["totem_id"] = mid
            self._save(tool, records)
            rec["totem_id"] = mid
            return mid
        except Exception as e:
            sys.stderr.write("rebar totem mirror update failed: %s\n" % e)
            return None

    def _totem_mirror_delete(self, tool, rec):
        c = self._totem()
        if c is None:
            return None
        mid = (rec or {}).get("totem_id")
        if not mid:
            return None
        try:
            return c.memory_delete(mid,
                                   reason="rebar forget by user:%s" % self.user)
        except Exception as e:
            sys.stderr.write("rebar totem mirror delete failed: %s\n" % e)
            return None

    def _totem_forget_documentary(self, names=None):
        """Delete the memory of the documents this owner's archive held.

        Forgetting the archive used to stop at the index and the manifest. The
        sections written at ingest stayed in the store under their own ids and
        went on answering questions about a file the owner had just removed, so
        the action reported success over contents it had kept. A forget that
        leaves the memory behind is worse than no forget at all.

        One document can be forgotten on its own by naming it, which is the unit
        the review asks for: an archive cleared as a whole is a blunter tool than
        an owner needs when one file was wrong.

        Only this owner's items are removed. Documentary tags name the file a
        section came from, never the person it belongs to, so the filter is each
        item's own recorded author rather than the search that found it.
        """
        c = self._totem()
        if c is None:
            return {"forgotten": 0, "reason": "off"}
        wanted = {str(n).strip().lower() for n in (names or []) if str(n).strip()}
        gone, failed = 0, 0
        # Drain page by page: search has no offset, but deleting this
        # owner's items shrinks the owned set, so each fresh page slides
        # forward until a page holds none of them. One page of 1000 over
        # a 4492-section corpus used to report done with most kept.
        for _round in range(64):
            try:
                items = c.memory_search(query="", limit=1000,
                                        tags=["rebar", "memory:documentary"],
                                        require_all_tags=True) or []
            except Exception as e:
                sys.stderr.write("rebar totem docs forget failed: %s\n" % e)
                if _round == 0 and not gone:
                    return {"forgotten": 0, "reason": "failed"}
                failed += 1
                break
            owned = []
            for it in items:
                if not isinstance(it, dict):
                    continue
                meta = it.get("metadata") or {}
                if meta.get("rebar_user") != self.user:
                    continue
                if wanted and str(meta.get("file") or "").strip().lower() not in wanted:
                    continue
                if it.get("id"):
                    owned.append(it["id"])
            if not owned:
                break
            for mid in owned:
                try:
                    c.memory_delete(mid, reason="rebar docs forget by user:%s"
                                    % self.user)
                    gone += 1
                except Exception as e:
                    sys.stderr.write("rebar totem docs forget item failed: %s\n" % e)
                    failed += 1
        else:
            failed += 1  # rounds exhausted with owned items possibly left
        out = {"forgotten": gone}
        if failed:
            out["failed"] = failed
        return out

    def _totem_note_procedure(self, label, verdict):
        """Remember a rule the owner settled, as a procedure rather than data.

        A record mirror copies what is stored. This copies what was *learned*:
        the owner was asked about a label and answered, and that answer is how
        to act next time ("olive oil is its own line"). It is tagged procedural
        because it says what to do, not what is true, and the same label
        settled again supersedes the earlier statement instead of accumulating
        a second, contradicting rule.
        """
        c = self._totem()
        if c is None:
            return None
        lab = (label or "").strip().lower()
        if not lab or verdict not in ("separate", "same"):
            return None
        action = ("its own line" if verdict == "separate"
                  else "the same line as its kind")
        statement = ("%s settled that %s is %s on a list."
                     % (self.user, lab, action))
        title = "rebar procedure: %s is %s" % (lab, action)
        meta = self._memory_meta(
            {"rebar": True, "rebar_user": self.user,
             "memory": "procedural", "label": lab, "verdict": verdict,
             "observation":
             "a labelling rule the owner settled by answering a question"})
        tags = self._memory_tags(
            ["rebar", "memory:procedural", "procedure",
             "user:" + self.user, "label:" + lab])
        try:
            mid = None
            for it in (c.memory_search(query=lab, tags=["rebar", "procedure"],
                                       limit=8) or []):
                # the tag search is not owner-scoped (documentary and
                # procedural rows carry the owner in metadata), so a same
                # label from another workspace must not be updated here
                if ((it.get("metadata") or {}).get("rebar_user")
                        != self.user):
                    continue
                if str(it.get("title", "")).startswith(
                        "rebar procedure: %s is " % lab):
                    mid = it.get("id")
                    break
            if mid:
                return c.memory_update(
                    mid, statement=statement, title=title, metadata=meta,
                    reason="rebar procedure resettled by user:%s" % self.user)
            return c.memory_create(
                "observation", title, statement, tags, metadata=meta,
                asserted_by="user")
        except Exception as e:
            sys.stderr.write("rebar totem procedure note failed: %s\n" % e)
            return None

    def _facts_rescue(self, fields):
        """Noun-collision rescue: "dentist" is a keyword of both meetings and
        facts, so "what is my dentist" routes to meetings; when the routed
        tool finds nothing but the user taught a fact with that topic, the
        fact answers before the nonexistent abstain."""
        nouns = (fields.get("_nouns") or {}).get("specific") or []
        if not nouns:
            return None
        try:
            recs = self._read("facts")
        except Exception:
            return None
        hits = [r for r in recs
                if any(n in str(r.get("title", "")).lower() for n in nouns)]
        if not hits:
            return None
        return {"status": "done", "tool": "facts", "action": "query",
                "records": hits, "source": "fact-rescue"}

    def _recalled_answer(self, text, tags, source):
        """A memory the install wrote, if the question is about it.

        Both non-record systems end here. Documentary memory has kept one memory per
        declared section since the ingest writer landed, with the file, the section
        path and the byte range on it; procedural memory has kept the labelling rules
        the owner settled, which say what to do rather than what is true. Neither was
        readable: a question either one answers abstained as if the memory were not in
        the store, so both were write-only from the product's point of view.

        The rule is strict on purpose - every content word of the question has to
        appear in the memory - because free-text recall returns whatever ranked
        highest, and the top section of an unrelated manual, or the wrong labelling
        rule, is a wrong answer with a citation attached, which is worse than the
        refusal it replaced. It is a vocabulary match and not comprehension: a
        paraphrase sharing no content word declines, and so does a question naming a
        label the store never learned, even though the rule's own words match it.
        """
        c = self._totem()
        if c is None:
            return None
        asked = set(re.findall(r"[a-z0-9]{4,}", (text or "").lower()))
        words = sorted(asked - LEARN_STOP - ASK_STOP)
        if len(words) < 2:
            return None
        try:
            hits = c.memory_search(text, tags=tags, limit=10,
                                   require_all_tags=True)
        except Exception as e:
            sys.stderr.write("rebar documentary recall failed: %s\n" % e)
            return None
        for h in hits or []:
            body = ("%s %s" % (h.get("title") or "",
                               h.get("statement") or "")).lower()
            if not all(w in body for w in words):
                continue
            meta = h.get("metadata") or {}
            stated = str(h.get("statement") or "")
            return {
                "status": "done",
                "tool": ("documents" if "memory:documentary" in tags
                         else "procedures"),
                "action": "query",
                "answer": stated,
                "source": source,
                "evidence": [{
                    "tool": ("documents" if "memory:documentary" in tags
                             else "procedures"),
                    "memory": h.get("id"),
                    "file": meta.get("file"),
                    "section": meta.get("section") or h.get("title"),
                    "anchor": meta.get("anchor"),
                    "label": meta.get("label"),
                    "verdict": meta.get("verdict"),
                    "asserted_by": h.get("assertedBy") or "runtime",
                    "verified": "stored",
                    "digest": hashlib.sha1(stated.encode("utf-8")).hexdigest(),
                }],
            }
        return None

    def _totem_fallback(self, tool, text):
        """Query fallback: the local record is gone but Totem remembers.

        The mirror is a memory, not a search engine, so a hit only answers when
        it is about the subject that was asked about. Free-text recall used to
        hand back whatever ranked highest, so "what is my allergies" answered
        with the wifi, and the only thing that stopped that wrong value being
        read out loud was verification refusing a row it could not find. A
        topic the question never names is not an answer to the question, and it
        is dropped here rather than downstream.
        """
        if not self.tools[tool].get("totem_mirror"):
            return None
        c = self._totem()
        if c is None:
            return None
        asked = (text or "").lower()
        try:
            hits = c.memory_search(
                text, tags=["rebar", "fact", "user:" + self.user],
                limit=10, require_all_tags=True)
        except Exception as e:
            sys.stderr.write("rebar totem fallback search failed: %s\n" % e)
            return None
        if not hits:
            return None
        # one value per topic, newest first: the mirror keeps every version it
        # was ever told, and reading them all out repeats a correction's past as
        # if it were three facts that all still hold
        newest = {}
        for h in hits:
            meta = h.get("metadata", {}) or {}
            topic = str(meta.get("topic") or h.get("title") or "").strip()
            if not topic or topic.lower() not in asked:
                continue
            # The mirror keeps one topic per memory, and a question that names
            # that topic only as part of a longer phrase is about the phrase's
            # own subject. "what is my wifi kitchen" names a kitchen, and the
            # mirror answered it with the wifi after the local query had already
            # declined: the same wrong answer, reached by a second path.
            tail = possessive_tail(text)
            if tail and tail != topic.lower():
                continue
            at = str(h.get("updatedAt") or h.get("createdAt") or "")
            key = topic.lower()
            if key not in newest or at > newest[key][0]:
                newest[key] = (at, h)
        out = []
        for _at, h in sorted(newest.values(),
                             key=lambda pair: pair[0], reverse=True):
            meta = h.get("metadata", {}) or {}
            value = meta.get("value")
            if value is None:
                st = h.get("statement", "")
                m = re.search(r"\bis\s+(.+)$", st)
                value = m.group(1).strip() if m else st
            out.append({"id": "totem:" + str(h.get("id", "")),
                        "title": meta.get("topic", h.get("title", "")),
                        "value": value,
                        "source": "totem"})
        if not out:
            return None
        return {"status": "done", "tool": tool, "action": "query",
                "records": out, "source": "totem"}
