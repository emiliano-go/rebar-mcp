"""One structured list, one record per item.

The record tools are one record per call on the wire. A person who writes
"add these notes to Pablo:" and then three bullets asked for three notes on
Pablo's contact, not one note called "these notes". This module expands that
request in the tool layer: it parses the list with ``tools.item_list``,
resolves the named target against the related record tool, and calls the
ordinary ``do_create`` once per item so every write keeps the id, journal,
dedupe and relation behaviour of a single create.

It is deliberately generic. A tool participates by having a name field
(``title``/``item``), optionally a free-form body field and a person field;
nothing here names a particular dataset. A batch that is large, names a
target that does not exist, or names one ambiguously is answered with a
pending-confirm card and writes nothing until the caller says confirm.
"""

import json
import re

from tools import item_list


BULK_LIMIT = 5

_MISSING = {"state": "missing"}


def _norm(name):
    s = str(name or "").strip()
    s = re.sub(r"^(?:my|the|our)\s+", "", s, flags=re.I)
    s = re.sub(r"(?:'s|\u2019s)$", "", s)
    return re.sub(r"[^a-z0-9]+", " ", s.casefold()).strip()


def _fields(spec):
    return spec.get("fields") or {}


def _person_field(spec):
    return next((f for f, t in _fields(spec).items()
                 if str(t).split("@")[0] == "person"), None)


def _body_field(spec):
    """The free-text field an item's words belong in, if the tool has one.

    Only a plain `value` is a body. A qualified value type is a vocabulary
    slot, not prose: shopping declares `unit` as `value@unit`, and reading
    that as the body wrote "milk" as the UNIT of a milk item.
    """
    fields = _fields(spec)
    for f, t in fields.items():
        if str(t) == "value":
            return f
    for f in ("body", "content", "detail", "note_text", "description"):
        if f in fields:
            return f
    return None


def _name_field(spec):
    fields = _fields(spec)
    return next((f for f in ("title", "item") if f in fields), None)


def _names_tool(spec, header):
    low = (header or "").casefold()
    words = [spec.get("name", "")] + list(spec.get("keywords") or [])
    for word in words:
        word = str(word).strip().casefold()
        if word and re.search(r"(?<![a-z0-9])%s(?![a-z0-9])"
                              % re.escape(word), low):
            return True
    return False


def _wants_batch(spec, args, plan, raw_items):
    if isinstance(raw_items, list) and raw_items:
        return True
    text = args.get("text") if isinstance(args.get("text"), str) else ""
    body = _body_field(spec)
    # set-like and unique-topic tools fold or supersede by subject; a list
    # path must not decide that for them without an explicit marker.
    owns_own_shape = spec.get("unique_topic") or spec.get("set_like")
    if not plan.get("items"):
        # a list-shaped request with nothing usable in it is an error the
        # caller has to see, not an ordinary sentence to route again
        return bool(plan.get("has_markers")
                    or (plan.get("target") and text.strip()
                        and _person_field(spec) and body
                        and not owns_own_shape))
    if plan.get("has_markers"):
        return True
    if args.get("target"):
        return True
    if "\n" in text.strip() and plan.get("header") is not None:
        return True
    if plan.get("target") and _person_field(spec) and body \
            and not owns_own_shape:
        return True
    if plan.get("header") is not None and body and not owns_own_shape \
            and _names_tool(spec, plan["header"]):
        return True
    return False


def _from_raw(raw_items, fallback_target):
    items, rejected = [], []
    for index, entry in enumerate(raw_items or []):
        target = fallback_target
        checked = False
        if isinstance(entry, dict):
            text = entry.get("text") or entry.get("title") \
                or entry.get("item") or ""
            target = entry.get("target") or target
            checked = bool(entry.get("checked") or entry.get("done"))
        else:
            text = entry
        # A list is text. Coercing an entry to str turned 1 into a record
        # called "1" and {} into an empty one, so a caller who sent the wrong
        # shape got records instead of the refusal that would have told them.
        if not isinstance(text, str):
            rejected.append({"text": text, "reason": "not_a_string",
                             "target": target, "source_index": index})
            continue
        if target is not None and not isinstance(target, str):
            rejected.append({"text": text, "reason": "bad_target",
                             "target": target, "source_index": index})
            continue
        if item_list.looks_like_list(text):
            sub = item_list.parse(text)
            for one in sub["items"]:
                one = dict(one)
                one["target"] = one.get("target") or target
                items.append(one)
            rejected.extend(sub["rejected"])
            continue
        if not text.strip():
            rejected.append({"text": text, "reason": "empty",
                             "target": target, "source_index": index})
            continue
        items.append({"text": text.strip(), "target": target,
                      "checked": checked, "source_index": index})
    return items, rejected


def _dedupe(items):
    seen, kept, duplicates = set(), [], []
    for one in items:
        key = (_norm(one["text"]), _norm(one.get("target")))
        if key in seen:
            duplicates.append(one)
            continue
        seen.add(key)
        kept.append(one)
    return kept, duplicates


def _contact_title(rec):
    return str(rec.get("title") or rec.get("name") or rec.get("full_name")
               or "").strip()


def _resolve_contact(ctrl, target):
    if "contacts" not in (getattr(ctrl, "tools", None) or {}):
        return {"state": "plain"}
    records = ctrl._read("contacts")
    key = _norm(target)
    if not key:
        return _MISSING
    exact = [r for r in records if _norm(_contact_title(r)) == key]
    if len(exact) == 1:
        return {"state": "found", "record": exact[0]}
    if len(exact) > 1:
        return {"state": "ambiguous", "candidates": exact}
    tokens = key.split()
    partial = [r for r in records
               if all(tok in _norm(_contact_title(r)).split()
                      for tok in tokens)]
    if len(partial) == 1:
        return {"state": "found", "record": partial[0]}
    if len(partial) > 1:
        return {"state": "ambiguous", "candidates": partial}
    return _MISSING


def _fields_for(spec, one, contact_title):
    declared = _fields(spec)
    out = {}
    name_field = _name_field(spec)
    body_field = _body_field(spec)
    person_field = _person_field(spec)
    boolean_field = next((f for f, t in declared.items()
                          if str(t).split("@")[0] == "boolean"), None)
    lines = one["text"].split("\n")
    first = next((line.strip() for line in lines if line.strip()), "")
    if name_field:
        if body_field:
            out[name_field] = first
        else:
            out[name_field] = " ".join(line.strip() for line in lines
                                       if line.strip())
    if body_field:
        out[body_field] = ("[x] " + one["text"]
                           if one.get("checked") and not boolean_field
                           else one["text"])
    if person_field and contact_title:
        out[person_field] = contact_title
    if boolean_field and one.get("checked"):
        out[boolean_field] = True
    return out


def _content(payload, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(payload)}],
            "isError": bool(is_error)}


def _preview(items, limit=20):
    return [{"text": one["text"], "target": one.get("target")}
            for one in items[:limit]]


def _pending(spec, items, rejected, duplicates, reasons, targets):
    return _content({
        "status": "pending_confirm",
        "tool": spec.get("name"),
        "reasons": reasons,
        "counts": {"items": len(items), "rejected": len(rejected),
                   "duplicates": len(duplicates)},
        "items": _preview(items),
        "targets": targets,
        "note": ("nothing was written: call again with confirm: true"
                 if "target_ambiguous" not in reasons else
                 "nothing was written: the target names more than one "
                 "record; pass the exact name in target"),
    })


def _error(spec, rejected, note):
    return _content({
        "status": "error",
        "tool": spec.get("name"),
        "note": note,
        "counts": {"items": 0, "rejected": len(rejected)},
        "rejected": rejected,
    }, is_error=True)


def maybe_handle(ctrl, spec, args):
    """Expand a structured create, or return None when it is an ordinary turn."""
    if (args.get("action") or "") != "create":
        return None
    text = args.get("text") if isinstance(args.get("text"), str) else ""
    raw_items = args.get("items")
    if raw_items is not None and not isinstance(raw_items, list):
        raise ValueError("items must be a list of strings, got %s"
                         % type(raw_items).__name__)
    target_arg = args.get("target")
    if target_arg is not None and not isinstance(target_arg, str):
        raise ValueError("target must be a string naming the record the "
                         "items belong to, got %s"
                         % type(target_arg).__name__)
    override = (target_arg or "").strip() or None
    # A structured call that names one person, one free-form body and no list
    # is the same shape with one item: it takes this path too, so the contact
    # relation and the line breaks are handled like every other note instead
    # of depending on how a sentence happens to parse.
    name_field = _name_field(spec)
    body_field = _body_field(spec)
    person_field = _person_field(spec)
    if (not text.strip() and not (isinstance(raw_items, list) and raw_items)
            and name_field and body_field and person_field):
        target = args.get(person_field) or override
        title = args.get(name_field)
        body = args.get(body_field)
        if target and (title or body):
            head = str(title or "").strip()
            rest = str(body or "").strip()
            if head and rest and rest != head:
                text = rest if rest.startswith(head) else head + "\n" + rest
            else:
                text = head or rest
            raw_items = [text]
            override = str(target)
    plan = item_list.parse(text) if text.strip() else {
        "header": None, "target": None, "items": [], "rejected": [],
        "duplicates": [], "has_markers": False}
    if not _wants_batch(spec, args, plan, raw_items):
        return None

    if isinstance(raw_items, list) and raw_items:
        items, rejected = _from_raw(raw_items, override or plan.get("target"))
    else:
        items = [dict(one) for one in plan["items"]]
        rejected = list(plan["rejected"])
    known_targets = {one.get("target") for one in items if one.get("target")}
    fallback_target = plan.get("target") if len(known_targets) <= 1 else None
    for one in items:
        one["target"] = override or one.get("target") or fallback_target
    items, duplicates = _dedupe(items)
    if plan.get("duplicates") and not (
            isinstance(raw_items, list) and raw_items):
        duplicates.extend(plan["duplicates"])
    if not items:
        return _error(spec, rejected,
                      "no items were found in the list; separators and "
                      "empty lines are not items")

    targets = {}
    person_field = _person_field(spec)
    for name in sorted({one["target"] for one in items if one["target"]}):
        targets[name] = (_resolve_contact(ctrl, name) if person_field
                         else {"state": "plain"})

    reasons = []
    if len(items) > BULK_LIMIT:
        reasons.append("bulk")
    if any(t.get("state") == "ambiguous" for t in targets.values()):
        reasons.append("target_ambiguous")
    if any(t.get("state") == "missing" for t in targets.values()):
        reasons.append("target_not_found")
    if spec.get("confirm_create"):
        reasons.append("tool_confirm")
    # A boolean, and only a boolean: bool("no") is True, so a caller who
    # wrote confirm: "no" used to confirm the very batch they declined.
    confirm_arg = args.get("confirm")
    if confirm_arg is not None and not isinstance(confirm_arg, bool):
        raise ValueError("confirm must be true or false, got %s"
                         % type(confirm_arg).__name__)
    confirm = confirm_arg is True
    if reasons and (not confirm or "target_ambiguous" in reasons):
        shown = {}
        for name, state in targets.items():
            if state.get("state") == "ambiguous":
                shown[name] = {
                    "state": "ambiguous",
                    "candidates": [_contact_title(r) or r.get("id")
                                   for r in state.get("candidates") or []]}
            else:
                shown[name] = {"state": state.get("state")}
        return _pending(spec, items, rejected, duplicates, reasons, shown)

    for name, state in list(targets.items()):
        if state.get("state") == "missing":
            try:
                rec = ctrl.do_create("contacts", {"title": name})
                targets[name] = {"state": "found", "record": rec,
                                 "created": True}
            except Exception as exc:
                targets[name] = {"state": "failed", "error": str(exc)}

    created, repeated, failed = [], [], []
    for one in items:
        name = one.get("target")
        contact_title = None
        if name:
            state = targets.get(name) or _MISSING
            if state.get("state") == "ambiguous":
                failed.append({"text": one["text"], "target": name,
                               "error": "ambiguous target"})
                continue
            if state.get("state") == "missing":
                failed.append({"text": one["text"], "target": name,
                               "error": "no such target"})
                continue
            if state.get("state") == "failed":
                failed.append({"text": one["text"], "target": name,
                               "error": state.get("error") or "target failed"})
                continue
            if state.get("state") == "found":
                contact_title = _contact_title(state["record"]) or name
        fields = _fields_for(spec, one, contact_title)
        if "source" in _fields(spec):
            fields["source"] = "user:" + str(getattr(ctrl, "user", "") or "")
        try:
            rec = ctrl.do_create(spec["name"], fields)
        except Exception as exc:
            failed.append({"text": one["text"], "target": name,
                           "error": str(exc)})
            continue
        entry = {"id": rec.get("id"),
                 "title": rec.get(_name_field(spec) or "title"),
                 "target": contact_title or name}
        if getattr(ctrl, "_last_create_duplicate", None) is not None:
            repeated.append(entry)
        else:
            created.append(entry)

    if failed and (created or repeated):
        status = "partial"
    elif failed:
        status = "failed"
    else:
        status = "done"
    payload = {
        "status": status,
        "tool": spec.get("name"),
        "counts": {"items": len(items), "created": len(created),
                   "duplicates": len(repeated) + len(duplicates),
                   "failed": len(failed), "rejected": len(rejected)},
        "created": created,
        "duplicates": [{"title": one.get("text"), "target": one.get("target")}
                       for one in duplicates] + repeated,
        "failed": failed,
        "rejected": rejected,
        "targets": {name: ("created" if state.get("created")
                           else state.get("state"))
                    for name, state in targets.items()},
    }
    return _content(payload, is_error=(status == "failed"))
