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

class CrudMemoryMixin:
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
