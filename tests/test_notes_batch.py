#!/usr/bin/env python3
"""The structured-list create path, through the record adapter and engine.

Covers the requested example, several bullets, multiple targets, malformed
lists, duplicates, partial failure, the confirm gate and a checklist on a
tool that has a boolean field.

Run: python3 tests/test_notes_batch.py
Needs the rebar checkout for the core rules layer: REBAR_HOME, else the
sibling ../rebar.
"""
import copy
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (os.path.join(REBAR_HOME, "tool_system"), REBAR_HOME):
    if os.path.isdir(_p) and _p not in sys.path:
        sys.path.insert(0, _p)

import rebar_mcp_server.engine as engine  # noqa: E402
import rebar_mcp_server.records as records  # noqa: E402

FAIL = 0
REG = json.load(open(engine.BUNDLED, encoding="utf-8"))


def gate(name, cond, detail=""):
    global FAIL
    print("%-58s %s %s" % (name, "PASS" if cond else "FAIL",
                          "" if cond else str(detail)[:180]))
    if not cond:
        FAIL += 1


def fresh(contacts=("Pablo", "Lucia")):
    ctl = engine.ToolCtl(user="default",
                         data=tempfile.mkdtemp(prefix="notes-batch-"),
                         registry=copy.deepcopy(REG))
    for name in contacts:
        ctl.do_create("contacts", {"title": name})
    return ctl


def call(ctl, tool, **args):
    res = records.call(ctl, tool, args)
    try:
        body = json.loads(res["content"][0]["text"])
    except ValueError:
        body = res["content"][0]["text"]
    return res, body


def notes(ctl):
    return ctl._read("notes")


# 1. The example: one note per item, attached to Pablo's contact, and the
# separator is not a note.
ctl = fresh()
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Pablo:\n- call him back\n- ---\n"
                      "- send invoice")
rows = notes(ctl)
gate("example: two notes written", len(rows) == 2, rows)
gate("example: no blob called 'these notes'",
     all(r.get("title") != "notes" for r in rows), rows)
gate("example: both attached to Pablo",
     all(r.get("contact") == "Pablo" and r.get("contact_id") for r in rows),
     rows)
gate("example: separator reported, not stored",
     body["counts"]["rejected"] == 1 and body["counts"]["created"] == 2,
     body["counts"])

# 2. Several bullets, including a continuation and a nested minus.
ctl = fresh()
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Pablo:\n"
                      "- first line\n  second line\n    - nested minus\n"
                      "- second\n- third")
rows = notes(ctl)
gate("multiple bullets: three notes", len(rows) == 3, rows)
gate("continuation kept in the body",
     rows[0].get("body") == "first line\nsecond line\n  - nested minus",
     rows[0].get("body"))

# 3. Multiple targets in one request.
ctl = fresh()
res, body = call(ctl, "notes", action="create",
                 text="notes:\nPablo:\n- call\n- invoice\nLucia:\n- email")
rows = notes(ctl)
by_target = {}
for row in rows:
    by_target.setdefault(row.get("contact"), []).append(row.get("title"))
gate("multi-target: each item on its own contact",
     by_target == {"Pablo": ["call", "invoice"], "Lucia": ["email"]},
     by_target)

# 4. Malformed lists are refused, not written as a blob.
ctl = fresh()
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Pablo:\n- \n- ---")
gate("malformed: an error is returned", res.get("isError") is True, body)
gate("malformed: nothing written", notes(ctl) == [], notes(ctl))
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Pablo:")
gate("header with no items: an error", res.get("isError") is True, body)

# 5. Duplicates collapse, and the count says so.
ctl = fresh()
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Pablo:\n- call\n- CALL\n- call")
gate("duplicates: one note", len(notes(ctl)) == 1, notes(ctl))
gate("duplicates: two reported", body["counts"]["duplicates"] == 2,
     body["counts"])

# 6. Bulk confirm gate: six items wait, then write with confirm.
ctl = fresh()
text = "add these notes to Pablo:\n" + "\n".join(
    "- item %d" % i for i in range(6))
res, body = call(ctl, "notes", action="create", text=text)
gate("bulk: pending confirm", body.get("status") == "pending_confirm", body)
gate("bulk: nothing written before confirm", notes(ctl) == [], notes(ctl))
res, body = call(ctl, "notes", action="create", text=text, confirm=True)
gate("bulk: confirm writes all six",
     body.get("status") == "done" and len(notes(ctl)) == 6,
     body.get("status"))

# 7. A new target is a gate too; confirm creates the contact and the note.
ctl = fresh()
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Ghost:\n- boo")
gate("unknown target: pending confirm",
     body.get("status") == "pending_confirm"
     and "target_not_found" in body.get("reasons", []), body)
gate("unknown target: nothing written",
     notes(ctl) == [] and not [r for r in ctl._read("contacts")
                               if r.get("title") == "Ghost"], "wrote early")
res, body = call(ctl, "notes", action="create", confirm=True,
                 text="add these notes to Ghost:\n- boo")
gate("unknown target: confirm creates contact and note",
     len(notes(ctl)) == 1
     and [r for r in ctl._read("contacts") if r.get("title") == "Ghost"],
     body)

# 8. An ambiguous target never writes, even with confirm.
ctl = fresh(contacts=("Pablo Gomez", "Pablo Neruda"))
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Pablo:\n- call")
gate("ambiguous target: pending with candidates",
     body.get("status") == "pending_confirm"
     and body["targets"]["Pablo"]["state"] == "ambiguous", body)
res, body = call(ctl, "notes", action="create", confirm=True,
                 text="add these notes to Pablo:\n- call")
gate("ambiguous target: confirm still does not guess",
     body.get("status") == "pending_confirm" and notes(ctl) == [], body)

# 9. A partial failure keeps the successful items and reports the rest.
ctl = fresh()
real = ctl.do_create


def flaky(tool, fields):
    if tool == "notes" and fields.get("title") == "bad":
        raise RuntimeError("boom")
    return real(tool, fields)


ctl.do_create = flaky
res, body = call(ctl, "notes", action="create",
                 text="add these notes to Pablo:\n- good one\n- bad\n"
                      "- good two")
gate("partial failure: status partial",
     body.get("status") == "partial", body.get("status"))
gate("partial failure: two kept, one reported",
     body["counts"]["created"] == 2 and body["counts"]["failed"] == 1
     and len(notes(ctl)) == 2, body["counts"])

# 10. A checklist reaches the boolean field of a tool that has one.
ctl = fresh()
call(ctl, "issues", action="create",
     text="add these issues:\n- [x] fix login\n- [ ] write docs")
rows = ctl._read("issues")
gate("checklist: checked item is done",
     [(r.get("title"), r.get("done")) for r in rows]
     == [("fix login", True), ("write docs", None)], rows)

# 11. A structured items array with one target works without any text.
ctl = fresh()
res, body = call(ctl, "notes", action="create", target="Pablo",
                 items=["one", "two"])
gate("items array + target: two notes on Pablo",
     len(notes(ctl)) == 2
     and all(r.get("contact") == "Pablo" for r in notes(ctl)), notes(ctl))

# 12. A structured single note keeps its body line breaks and contact.
ctl = fresh()
res, body = call(ctl, "notes", action="create", contact="Pablo",
                 title="call him", body="call him\nbring the invoice")
rows = notes(ctl)
gate("structured note: one record with contact and body",
     len(rows) == 1 and rows[0].get("contact") == "Pablo"
     and rows[0].get("body") == "call him\nbring the invoice", rows)

print("NOTES-BATCH-%s" % ("OK" if not FAIL else "FAILED"))
sys.exit(1 if FAIL else 0)
