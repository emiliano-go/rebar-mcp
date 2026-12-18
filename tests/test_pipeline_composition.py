#!/usr/bin/env python3
"""Pipeline composition across the record catalog.

A single record tool answers one sentence at a time. A real workflow chains
them: a project is created, a task points at it, a reminder points at the
task, an approval names the person who asked, a document is filed under that
person, and a draft is addressed to them. Then the same rows are read back
through their relations, grouped by a joined field, projected, exported,
edited by a relation value, and deleted behind the preview token.

This gate drives that chain in-process (the documented testing seam) because
it asserts record contents and relation ids, not the wire - the wire itself
is covered by test_record_ops. Two users share one data root, and every read,
write and export is checked against the other's workspace.

Run: python3 tests/test_pipeline_composition.py
Needs the rebar checkout for the core_py rules layer: REBAR_HOME, else the
sibling ../rebar. Hermetic: temp data roots, REBAR_TOTEM=0.
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"

from rebar_mcp_server import testing  # noqa: E402
from tools import record_ops  # noqa: E402

FAIL = 0
REQUESTS = {"writes": 0, "ops": 0}


def gate(name, cond, detail=""):
    global FAIL
    print("%-58s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:160]), flush=True)
    if not cond:
        FAIL += 1


def act(ctl, tool, **args):
    """One structured record operation, as the MCP layer would dispatch it."""
    REQUESTS["ops"] += 1
    result = record_ops.call(ctl, ctl.tools[tool], args)
    text = (result.get("content") or [{}])[0].get("text", "")
    try:
        body = json.loads(text)
    except ValueError:
        body = text
    return body, bool(result.get("isError"))


BASE = tempfile.mkdtemp(prefix="pipeline_")
owner = testing.engine_ctl(user="owner", data=BASE)
other = testing.engine_ctl(user="intruder", data=BASE)


def make(ctl, tool, **fields):
    REQUESTS["writes"] += 1
    return ctl.do_create(tool, fields)


# --- the chain: every link points at an earlier record ----------------------
ana = make(owner, "contacts", title="Ana")
project = make(owner, "projects", title="website", owner="Ana",
               due="2026-12-20", done=False)
task_a = make(owner, "tasks", title="homepage", project="website",
              assignee="Ana", due="2026-12-10", done=False, priority="high")
task_b = make(owner, "tasks", title="copy", project="website",
              assignee="Ana", due="2026-12-11", done=True, priority="low")
reminder = make(owner, "reminders", title="review copy", about="copy",
                due="2026-12-12", time="09:30", done=False)
approval = make(owner, "approvals", title="launch budget", requester="Ana",
                amount=1500, due="2026-12-15", done=False)
document = make(owner, "documents", title="contract", contact="Ana",
                kind="contract", body="signed", date="2026-12-01")
draft = make(owner, "outbox", title="launch note", recipient="Ana",
             body="ready", done=False)

gate("a task stores the project id and the assignee id",
     task_a.get("project_id") == project["id"]
     and task_a.get("assignee_id") == ana["id"], task_a)
gate("a reminder stores the task it is about",
     reminder.get("about_id") == task_b["id"], reminder)
gate("an approval, a document and a draft all reach the same person",
     approval.get("requester_id") == ana["id"]
     and document.get("contact_id") == ana["id"]
     and draft.get("recipient_id") == ana["id"],
     (approval, document, draft))


# --- read back through the relations ---------------------------------------
rows, err = act(owner, "tasks", action="query", ops={
    "join": ["project", "assignee"],
    "fields": ["title", "project.title", "assignee.title", "due"],
    "sort": "title", "limit": 10})
gate("a join resolves two relations and a projection keeps three fields",
     not err and rows.get("count") == 2
     and [r.get("project.title") for r in rows["records"]]
     == ["website", "website"]
     and all(r.get("assignee.title") == "Ana" for r in rows["records"])
     and all(set(r) == {"title", "project.title", "assignee.title", "due"}
             for r in rows["records"]), rows)

groups, err = act(owner, "tasks", action="query", ops={
    "join": ["project"], "group_by": "project.title",
    "aggregate": [{"op": "count", "as": "n"},
                  {"op": "count_distinct", "field": "assignee", "as": "people"},
                  {"op": "max", "field": "due", "as": "last_due"}],
    "having": {"n": {"min": 2}}})
gate("an aggregate reads the joined project and having keeps the group",
     not err and groups.get("groupCount") == 1
     and groups["groups"][0]["key"] == "website"
     and groups["groups"][0]["n"] == 2
     and groups["groups"][0]["people"] == 1
     and groups["groups"][0]["last_due"] == "2026-12-11", groups.get("groups"))

reminders, err = act(owner, "reminders", action="query", ops={
    "join": ["about"], "fields": ["title", "about.title", "about.done"]})
gate("a reminder joins the task it is about",
     not err and reminders["records"][0].get("about.title") == "copy"
     and reminders["records"][0].get("about.done") is True,
     reminders.get("records"))


# --- the same pipeline as an export ----------------------------------------
out = os.path.join(owner.data, "exports", "tasks-by-project.csv")
exported, err = act(owner, "tasks", action="query", ops={
    "join": ["project"], "fields": ["title", "project.title"],
    "format": "csv", "path": out})
with open(out, encoding="utf-8") as fh:
    body = fh.read()
gate("a joined projection exports the resolved values",
     not err and exported.get("count") == 2
     and "website" in body and "project.title" in body, body[:120])


# --- update by a relation value, then delete behind the token --------------
preview, err = act(owner, "tasks", action="edit", ops={
    "filter": {"project": "website"}, "changes": {"done": True}})
applied, err2 = act(owner, "tasks", action="edit", ops={
    "filter": {"project": "website"}, "changes": {"done": True},
    "confirm_token": preview.get("confirm_token")})
still_open, _ = act(owner, "tasks", action="query", ops={
    "filter": {"done": False}})
gate("a bulk edit selects by relation value and applies after the preview",
     not err and not err2 and preview.get("count") == 2
     and applied.get("count") == 2 and still_open.get("count") == 0,
     (preview, applied, still_open))

preview, _ = act(owner, "tasks", action="delete", ops={"ids": [task_a["id"]]})
removed, err = act(owner, "tasks", action="delete", ops={
    "ids": [task_a["id"]], "confirm_token": preview.get("confirm_token")})
gone, _ = act(owner, "tasks", action="query", ops={"ids": [task_a["id"]]})
gate("a previewed delete removes exactly the selected row",
     not err and removed.get("count") == 1 and gone.get("count") == 0,
     (removed, gone))


# --- isolation: one data root, two owners ----------------------------------
mine, _ = act(other, "tasks", action="query", ops={"limit": 50})
gate("a second owner in the same data root sees none of the rows",
     mine.get("count") == 0, mine)

theirs, err = act(other, "tasks", action="query", ops={
    "format": "csv", "path": out})
gate("a second owner cannot export into the first owner's workspace", err,
     theirs)

shared, _ = act(other, "tasks", action="query", ops={
    "join": ["project"], "group_by": "project.title",
    "aggregate": [{"op": "count", "as": "n"}]})
gate("a join in the other workspace has nothing to resolve",
     shared.get("groupCount") == 0, shared)

# The measurement, not a gate: what this pipeline cost and what the catalog
# it drew from holds. A request is one MCP tool call; the chain above is the
# unit a real workflow is read in.
specs = owner.registry["tools"]
print("\ncatalog: %d tools, %d relations, %d person fields, "
      "%d on-hand contracts, %d unique-topic tools"
      % (len(specs),
         sum(len(t.get("relations") or {}) for t in specs),
         sum(len(t.get("person_fields") or []) for t in specs),
         sum(1 for t in specs if t.get("on_hand")),
         sum(1 for t in specs if t.get("unique_topic"))))
print("requests: %(writes)d record writes, %(ops)d structured ops" % REQUESTS)

print("\nPIPELINE-COMPOSITION-DONE fails=%d" % FAIL)
sys.exit(0 if FAIL == 0 else 1)
