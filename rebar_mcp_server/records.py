"""The record-tool half of the REBAR MCP surface.

One MCP tool per registry entry: the declared actions become the `action`
enum and the declared fields become typed properties, and a structured call
is rendered back into the engine's text contract (_sentence) rather than
reaching around it. Nothing here imports the model.
"""
import json
import re

from .declarations import OPS_SCHEMA, _TYPE_SCHEMA
from tools import batch_create, record_ops

PROTOCOL = "2025-06-18"

def mcp_tools(ctrl):
    """One MCP tool per model tool: an action plus that tool's typed fields."""
    out = []
    for name in sorted(getattr(ctrl, "tools", {})):
        spec = ctrl.tools[name]
        props = {"text": {"type": "string",
                          "description": "the request in your own words; "
                                         "overrides the structured fields"},
                 "action": {"type": "string",
                            "enum": spec.get("actions") or ["create"],
                            "description": "what to do with this record"},
                 "items": {"type": "array", "items": {"type": "string"},
                           "description": "a structured list: one record is "
                                          "created per entry"},
                 "target": {"type": "string",
                            "description": "the contact/record every item "
                                           "belongs to, when the list names "
                                           "one once"},
                 "confirm": {"type": "boolean",
                             "description": "confirm a batch the tool asked "
                                            "about (bulk, or a new target)"},
                 "ops": dict(OPS_SCHEMA)}
        for field, typ in (spec.get("fields") or {}).items():
            props[field] = dict(_TYPE_SCHEMA.get(typ, {"type": "string"}))
        actions = ", ".join(spec.get("actions") or ["create"])
        name_field = next((f for f, t in (spec.get("fields") or {}).items()
                           if t == "keyword"), "its name")
        # the tool says what it is for; the fallback only fills in for a spec
        # written before descriptions were declared
        head = spec.get("description") or name.replace("_", " ")
        out.append({
            "name": name,
            "description": "%s Actions: %s. A create needs %s."
                           % (head, actions, name_field),
            "inputSchema": {"type": "object", "required": ["action"],
                            "properties": props},
        })
    return out


# Fallback phrasings for a registry that predates the move into each tool's
# spec. A tool now declares its own sentence under `phrasing`, and one that
# declares fields but no sentence is rendered from those fields, so adding a
# tool no longer means editing this file. This table stays so an older or a
# generated registry still renders; a tool with neither fields nor phrasing
# refuses rather than guesses.
# The lead is the sentence's skeleton: every placeholder in it is required, and
# a missing one is a refusal. The tail is detail - appended only when the caller
# actually supplied that field, so a partial call still renders.
PHRASING = {
    "meetings": ("schedule a meeting with {who}",
                 {"date": "on {v}", "time": "at {v}", "location": "in {v}"}),
    "expenses": ("i spent {amount} on {item}", {"date": "on {v}"}),
    "shopping": ("add {item} to my shopping list", {}),
    "contacts": ("add contact {title}",
                 {"birthday": "birthday {v}", "city": "in {v}"}),
    "issues": ("add an issue: {title}",
               {"assignee": "assign to {v}", "due": "due {v}"}),
    "invoices": ("create an invoice for {title}",
                 {"amount": "amount {v}", "due": "due {v}"}),
    "crm": ("add a deal: {title}",
            {"contact": "with {v}", "value": "worth {v}"}),
    "inventory": ("add {qty} {item} to inventory", {"location": "in {v}"}),
    "books": ("add {title} to my books", {"due": "due {v}"}),
    "meds": ("i took my {title}", {"time": "at {v}"}),
    "subscriptions": ("add a subscription: {title}",
                      {"amount": "{v} a month", "renewal": "renewing {v}"}),
    # a trip is named by its city or by its title: whichever the caller gave
    "travel": [("add a trip to {city}",
                {"date": "on {v}", "title": "for {v}"}),
               ("add a trip: {title}",
                {"city": "to {v}", "date": "on {v}"})],
    "jobs": ("log a job: {title}", {"applied": "applied {v}"}),
    "messages": ("add a message: {title}", {"recipient": "to {v}"}),
    "facts": ("remember that my {title} is {value}", {}),
}


def _generic(spec):
    """A sentence for a tool that declares fields but no phrase shape.

    The point of the move: a tool somebody adds should be usable without
    editing this file. Its first declared field names it and the rest become
    detail, so the result is a sentence the engine can validate rather than a
    JSON blob. A tool with no fields at all still refuses, because there is
    nothing to say.
    """
    fields = list((spec.get("fields") or {}))
    if not fields:
        return None
    tail = {f: "%s {v}" % f for f in fields[1:]}
    return [["add a %s {%s}" % (spec["name"].replace("_", " "), fields[0]), tail]]


def _sentence(spec, action, args):
    """The canonical sentence for one structured call.

    The engine is a text contract - that is the guarantee it makes - so a
    structured call is rendered back into that contract rather than reaching
    around it. Anything this cannot render is a refusal, never a guess.
    """
    if isinstance(args.get("text"), str) and args["text"].strip():
        # the caller said it in words: that is the contract itself
        return args["text"].strip()
    if action == "query":
        return "what is in my %s" % spec["name"].replace("_", " ")
    if action != "create":
        # The shapes above are sentences for a new record. Edit and delete are
        # different sentences and no tool declares one yet, so this refuses.
        # Rendering the create shape here would carry out the wrong action on
        # a caller who asked to change or remove something, which is worse
        # than a refusal however loudly it is worded. The structured `ops`
        # path is the supported way to change a set of rows.
        raise ValueError("no declared phrase expresses a %s of %s, and the "
                         "create shape would do the wrong thing. Use the "
                         "structured `ops` (filter/ids + changes) or say it "
                         "in words with `text`" % (action, spec["name"]))
    name = spec["name"]
    # The sentence belongs to the tool that accepts it: a registry entry may
    # declare one, a generated entry is rendered from its own fields, and the
    # table above only serves a registry written before either was possible.
    phrasing = spec.get("phrasing") or PHRASING.get(name) or _generic(spec)
    if phrasing is None:
        raise ValueError("%s declares no fields and no phrasing, so there is "
                         "no sentence to render; say it in words with `text` "
                         "instead" % name)
    fields = spec.get("fields") or {}
    slots = {}
    for field, typ in fields.items():
        if field in args and args[field] not in (None, ""):
            slots[field] = args[field]
    # A tool may have more than one natural shape ("a trip to Rome", "a trip:
    # Rome"), so the first skeleton whose placeholders are all supplied wins
    # and a partial call degrades into the shape it can fill.
    variants = phrasing if isinstance(phrasing, list) else [phrasing]
    missing = None
    for lead, tail in variants:
        try:
            text = lead.format(**slots)
        except KeyError as e:
            missing = missing or e
            continue
        used = set(re.findall(r"{(\w+)}", lead))
        parts = [text]
        for field, clause in tail.items():
            if field in slots and field not in used:
                parts.append(clause.format(v=slots[field]))
        return " ".join(" ".join(parts).split())
    raise ValueError("%s needs %s for a %s; say it in words with `text` "
                     "instead" % (name, missing, action))


def call(ctrl, name, args):
    """Run one MCP tool call. Returns an MCP result, never raises."""
    spec = getattr(ctrl, "tools", {}).get(name)
    if spec is None:
        return {"content": [{"type": "text",
                             "text": "There is no tool called %r." % name}],
                "isError": True}
    want = args.get("action")
    allowed = spec.get("actions") or []
    if want not in allowed:
        return {"content": [{"type": "text",
                             "text": "%s does not support %r; it supports %s."
                                     % (name, want, ", ".join(allowed))}],
                "isError": True}
    try:
        structured = record_ops.call(ctrl, spec, args)
        if structured is not None:
            return structured
        if want == "create":
            try:
                expanded = batch_create.maybe_handle(ctrl, spec, args)
            except ValueError as e:
                # a shape error in the caller's arguments, said in its own
                # words; the generic line below is for the unexpected
                return {"content": [{"type": "text", "text": str(e)}],
                        "isError": True}
            except Exception as e:             # pragma: no cover - defensive
                return {"content": [{"type": "text",
                                     "text": "the list could not be read: %s"
                                             % e}], "isError": True}
            if expanded is not None:
                return expanded
        text = _sentence(spec, want, args)
    except ValueError as e:
        return {"content": [{"type": "text", "text": str(e)}], "isError": True}
    try:
        got = ctrl.handle(text)
    except Exception as e:                      # pragma: no cover - defensive
        return {"content": [{"type": "text",
                             "text": "the engine failed: %s" % e}],
                "isError": True}
    # A note annotates a result, it never replaces it: when a tool returns
    # both a value and a note, the value is what was asked for and the note
    # is metadata a client reads beside it.  Preferring the note here hid
    # the answer (a docs answer with a knowledge-join note rendered as only
    # the join) and dropped the structured result the client parses back.
    if got.get("reply"):
        body = got["reply"]
    elif got.get("value"):
        body = json.dumps(got, default=str)
    else:
        body = got.get("note") or json.dumps(got, default=str)
    return {"content": [{"type": "text", "text": body}],
            "isError": got.get("status") not in (None, "ok", "done")}
