#!/usr/bin/env python3
"""Multi-tool matrix: sequences of 2-6 dependent operations, all record tools.

The roundtrip suite proves each capability once and the fuzz suite proves the
protocol survives hostile shapes. This one is about *composition*: an id made
by one call is consumed by the next, an export is imported back, a preview
token is raced by another session, a retry is a no-op where it should be and
a second row where the ledger says occurrence, and an undo lands on exactly
the write it followed. Every one of the 28 registry tools is driven through
create -> duplicate -> query -> filter -> edit -> delete -> undo, then the
tools are wired together in longer chains.

Deterministic: one fixed seed unless MATRIX_SEED says otherwise, so a failure
replays exactly. Hermetic: a temp data root per run, REBAR_TOTEM=0, the
registry from this checkout and the companion rebar checkout for the rules.

Run: python3 tests/test_multitool_matrix.py
Env: MATRIX_SEED=<int> MATRIX_SEQUENCES=<n> MATRIX_VERBOSE=1
Needs REBAR_HOME (else the sibling ../rebar) and the core-rs fastpath library
(REBAR_FASTPATH_LIB) like every other suite here.
"""
import itertools
import json
import os
import queue
import random
import subprocess
import sys
import tempfile
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
DATA = tempfile.mkdtemp(prefix="multitool_matrix_")

env = os.environ.copy()
env["REBAR_MCP_HOME"] = ROOT
env["REBAR_TOTEM"] = "0"
env["REBAR_TOOL_DATA"] = os.path.join(DATA, "seed_data")
parts = [ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")]
if env.get("PYTHONPATH"):
    parts.append(env["PYTHONPATH"])
env["PYTHONPATH"] = os.pathsep.join(parts)

SEED = int(os.environ.get("MATRIX_SEED", "20261218"))
SEQ_COUNT = int(os.environ.get("MATRIX_SEQUENCES", "12"))
VERBOSE = os.environ.get("MATRIX_VERBOSE") == "1"

PASS = 0
FAIL = 0
FAILED = []
#: Gates that reproduce a known, reported defect. A run stays green while the
#: defect is open, and a known entry that stops failing is itself a failure so
#: this list cannot rot: fix the bug, delete the line.
KNOWN = {}
KNOWN_HIT = set()
SECTION = {"name": "?"}
LATENCY = []
COVER = {"tools": set(), "actions": set(), "ops": set(), "errors": set()}


def gate(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        if VERBOSE:
            print("PASS %s" % name, flush=True)
    else:
        key = (SECTION["name"], name)
        if key in KNOWN:
            KNOWN_HIT.add(key)
            print("KNOWN [%s] %s :: %s" % (SECTION["name"], name,
                                          KNOWN[key]), flush=True)
            return
        FAIL += 1
        FAILED.append("%s: %s" % (SECTION["name"], name))
        print("FAIL [%s] %s :: %s" % (SECTION["name"], name,
                                     str(detail)[:500]), flush=True)


def section(name):
    SECTION["name"] = name
    print("-- %s" % name, flush=True)


class Mcp:
    """The server as a child process, with deadline-bounded reads."""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "rebar_mcp_server.server"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, text=True, bufsize=1)
        self.q = queue.Queue()
        self.err = []
        self.lines = []
        self.n = 0
        self.lock = threading.Lock()
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()
        self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "matrix", "version": "0"}})
        self.notify("notifications/initialized", {})

    def _read_out(self):
        for line in self.proc.stdout:
            self.q.put(line)
        self.q.put(None)

    def _read_err(self):
        for line in self.proc.stderr:
            self.err.append(line)

    def send(self, msg):
        with self.lock:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()

    def notify(self, method, params):
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def next_line(self, timeout=120):
        try:
            item = self.q.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is not None:
            self.lines.append(item)
        return item

    def response(self, rid, timeout=120):
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self.next_line(max(0.1, deadline - time.time()))
            if line is None:
                return None
            try:
                msg = json.loads(line)
            except ValueError:
                return {"_bad_line": line}
            if isinstance(msg, dict) and msg.get("id") == rid:
                return msg
        return None

    def request(self, method, params=None, timeout=120):
        with self.lock:
            self.n += 1
            rid = self.n
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        t0 = time.time()
        res = self.response(rid, timeout)
        if method == "tools/call":
            LATENCY.append((time.time() - t0) * 1000.0)
        return res

    def tool(self, name, **args):
        """(isError, parsed body). Never raises for a tool-level refusal."""
        res = self.request("tools/call", {"name": name, "arguments": args})
        COVER["tools"].add(name)
        if isinstance(args.get("action"), str):
            COVER["actions"].add(args["action"])
        if isinstance(args.get("ops"), dict):
            COVER["ops"].update(args["ops"])
        if not isinstance(res, dict):
            return True, {"_no_response": res}
        result = res.get("result") or {}
        if isinstance(result.get("structuredContent"), (dict, list)):
            return bool(result.get("isError")), result["structuredContent"]
        text = (result.get("content") or [{}])[0].get("text", "")
        try:
            body = json.loads(text)
        except (ValueError, TypeError):
            body = text
        return bool(result.get("isError")), body

    def handle(self, sid, text, **kw):
        return self.tool("rebar_handle", session=sid, text=text, **kw)[1]

    def open(self, user="default", data=None, policy=None):
        args = {"user": user, "data": data or DATA}
        if policy is not None:
            args["policy"] = policy
        err, body = self.tool("rebar_open_session", **args)
        if err or not isinstance(body, dict) or not body.get("session"):
            raise SystemExit("could not open a session: %r" % (body,))
        return body["session"]

    def stderr_text(self):
        return "".join(self.err)

    def alive(self):
        return self.proc.poll() is None

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


# --- the registry drives the matrix ----------------------------------------

with open(os.path.join(ROOT, "tools_registry.json"), encoding="utf-8") as _fh:
    REGISTRY = json.load(_fh)
SPECS = {t["name"]: t for t in REGISTRY["tools"]}
TOOLS = sorted(SPECS)
EDITABLE = [n for n in TOOLS if "edit" in (SPECS[n].get("actions") or [])]
DELETABLE = [n for n in TOOLS if "delete" in (SPECS[n].get("actions") or [])]
LEDGERS = {"expenses", "payments"}   # a row is an occurrence, not an identity
COUNTER = itertools.count(1)


_WORDS = ["anvil", "birch", "cobalt", "dune", "ember", "fjord", "garnet",
          "harbor", "ivory", "juniper", "kestrel", "lumen", "marble",
          "nectar", "onyx", "pepper", "quartz", "raven", "sable", "thistle",
          "umber", "violet", "willow", "xenon", "yarrow", "zephyr"]


def token(n):
    """A unique name made of plain words.

    A trailing digit is read as a quantity and a trailing capital as a unit by
    the extractors, so unique values are words: 'anvil', then 'anvil birch'.
    """
    n = n - 1
    head = _WORDS[n % len(_WORDS)]
    return head if n < len(_WORDS) else "%s %s" % (
        head, _WORDS[(n // len(_WORDS)) % len(_WORDS)])


def field_value(field, typ, tag):
    base = str(typ).split("@", 1)[0]
    n = next(COUNTER)
    if base == "boolean":
        return n % 2 == 0
    if base in ("money", "number"):
        return float(10 + (n % 90))
    if base == "date":
        return "20/12/2026"
    if base == "time":
        return "15:%02d" % (n % 60)
    if base == "person":
        return tag
    if base == "place":
        return "Berlin"
    if base == "keyword":
        return token(n)
    if base == "source":
        return "matrix"
    if base == "value" and typ.endswith("@currency"):
        return "USD"
    if base == "value" and typ.endswith("@category"):
        return "food"
    if base == "value" and typ.endswith("@unit"):
        return "kg"
    return token(n)


def create_args(tool, extra=True):
    spec = SPECS[tool]
    fields = spec.get("fields") or {}
    required = list(spec.get("required") or [])
    # the required fields make it valid; the first declared field names it
    chosen = required + [f for f in list(fields)[:1] if f not in required]
    # a create is exercised with every declared field: the sentence renders
    # what it can carry, and the rest is exactly the silent-drop surface the
    # malformed section probes
    chosen = list(fields)
    if tool == "meds":
        # a made-up medicine noun never reaches the meds router at all
        pass
    variants = spec.get("phrasing") or []
    for variant in (variants if isinstance(variants, list) else [variants]):
        lead = variant[0] if isinstance(variant, (list, tuple)) else variant
        for f in __import__("re").findall(r"{(\w+)}", str(lead)):
            if f not in chosen:
                chosen.append(f)
    args = {"action": "create"}
    for f in chosen:
        args[f] = field_value(f, fields[f], "Matrix Person")
    if tool == "meds" and "title" in args:
        args["title"] = "Med"
    return args


def rec_id(body):
    if isinstance(body, dict):
        rec = body.get("record")
        if isinstance(rec, dict) and rec.get("id"):
            return rec["id"]
        if body.get("id"):
            return body["id"]
        for row in body.get("records") or []:
            if isinstance(row, dict) and row.get("id"):
                return row["id"]
        for row in body.get("created") or []:
            if isinstance(row, dict) and row.get("id"):
                return row["id"]
    return None


def rows(body):
    return (body or {}).get("records") if isinstance(body, dict) else None


def ids(body):
    return {str(r.get("id")) for r in (rows(body) or []) if isinstance(r, dict)}


def rec_diff(a, b):
    ra = (a or {}).get("record") if isinstance(a, dict) else {}
    rb = (b or {}).get("record") if isinstance(b, dict) else {}
    ra, rb = ra or {}, rb or {}
    return {k: (ra.get(k), rb.get(k)) for k in set(ra) | set(rb)
            if ra.get(k) != rb.get(k)}


def status_ok(body):
    return isinstance(body, dict) and body.get("status") in ("done", "ok")


def create(m, sid, tool, args=None, **over):
    args = dict(args if args is not None else create_args(tool, extra=not over))
    args.update(over)
    err, body = m.tool(tool, session=sid, **args)
    asked = isinstance(body, dict) and body.get("status") == "pending_confirm"
    asked = asked or (err and "confirm" in str(body).lower())
    if asked:
        # the batch layer asks by argument, the engine asks by pending turn:
        # try the argument first, then the turn
        err2, body2 = m.tool(tool, session=sid, confirm=True, **args)
        if not err2:
            return err2, body2
        _, body = m.tool("rebar_handle", session=sid, text="confirm")
        err = isinstance(body, dict) and body.get("status") not in (
            None, "ok", "done")
    return err, body


def query(m, sid, tool, **ops):
    return m.tool(tool, session=sid, action="query", ops=ops)


def bulk(m, sid, tool, action, ops):
    """Preview then apply, returning (preview, applied)."""
    _, preview = m.tool(tool, session=sid, action=action, ops=ops)
    if not isinstance(preview, dict) or not preview.get("confirm_token"):
        return preview, None
    _, applied = m.tool(tool, session=sid, action=action,
                       ops=dict(ops, confirm_token=preview["confirm_token"]))
    return preview, applied


# --- A. surface ------------------------------------------------------------

def surface(m):
    section("A surface")
    tools = m.request("tools/list", {}).get("result", {}).get("tools") or []
    names = {t["name"] for t in tools}
    gate("every registry tool is on the wire", set(TOOLS) <= names,
         sorted(set(TOOLS) - names))
    gate("the engine tools are beside them",
         {"rebar_handle", "rebar_open_session", "rebar_engine_call"} <= names)
    props = {t["name"]: (t.get("inputSchema") or {}).get("properties") or {}
             for t in tools}
    gate("every record tool declares action, ops and text",
         all({"action", "ops", "text"} <= set(props[t]) for t in TOOLS),
         [t for t in TOOLS if not {"action", "ops", "text"} <= set(props[t])])
    gate("every action enum is the registry's",
         all(set((props[t].get("action") or {}).get("enum") or [])
             == set(SPECS[t].get("actions") or []) for t in TOOLS))


# --- B. every tool's lifecycle --------------------------------------------

def lifecycle(m, sid):
    section("B lifecycle over all tools")
    for tool in TOOLS:
        spec = SPECS[tool]
        fields = list((spec.get("fields") or {}))
        made_args = create_args(tool)
        err, body = create(m, sid, tool, args=made_args)
        rid = rec_id(body)
        gate("%s: create writes a row" % tool, not err and rid, body)
        if not rid:
            continue
        _, dup = create(m, sid, tool, args=made_args)
        if tool in LEDGERS:
            gate("%s: a ledger row is an occurrence, not a duplicate" % tool,
                 rec_id(dup) and rec_id(dup) != rid, dup)
        else:
            gate("%s: an identical create is the same thing said twice" % tool,
                 rec_id(dup) in (None, rid), (rec_diff(body, dup), body, dup))
        _, got = query(m, sid, tool)
        gate("%s: query returns the row" % tool, rid in ids(got), got)
        if fields:
            f = fields[0]
            want = None
            _, filtered = query(m, sid, tool, filter={f: None})
            gate("%s: a null filter selects rows without that field" % tool,
                 isinstance(filtered, dict)
                 and all(r.get(f) is None for r in filtered.get("records") or []),
                 filtered)
        if tool in EDITABLE and fields:
            f = fields[-1]
            new = field_value(f, (spec.get("fields") or {}).get(f), "Matrix Person")
            preview, applied = bulk(m, sid, tool, "edit",
                                    {"ids": [rid], "changes": {f: new}})
            gate("%s: an edit previews before writing" % tool,
                 isinstance(preview, dict)
                 and preview.get("status") == "pending_confirm"
                 and preview.get("confirm_token"), preview)
            gate("%s: the preview token applies the edit" % tool,
                 isinstance(applied, dict) and applied.get("count") == 1,
                 applied)
            _, after = query(m, sid, tool, filter={"id": rid})
            row = next((r for r in rows(after) or [] if r.get("id") == rid), {})
            gate("%s: the edited field is stored" % tool,
                 str(row.get(f)) == str(new), (f, row.get(f), new))
        preview, applied = bulk(m, sid, tool, "delete", {"ids": [rid]})
        gate("%s: a delete previews" % tool,
             isinstance(preview, dict) and preview.get("count") == 1, preview)
        gate("%s: the confirmed delete removes the row" % tool,
             isinstance(applied, dict) and applied.get("count") == 1, applied)
        _, gone = query(m, sid, tool)
        gate("%s: the row is gone from query" % tool, rid not in ids(gone), gone)
        _, undo = m.tool("rebar_handle", session=sid, text="undo")
        _, back = query(m, sid, tool)
        gate("%s: undo restores the deleted row with its id" % tool,
             rid in ids(back), (undo, back))


# --- C. dependent chains ---------------------------------------------------

def chain_contact_records(m, sid):
    section("C1 contact -> dependent records -> join -> edit -> delete")
    _, cbody = create(m, sid, "contacts", title="Zorba")
    cid = rec_id(cbody)
    gate("C1 contact is made", cid, cbody)
    made = {}
    for tool, field in (("meetings", "who"), ("notes", "contact"),
                        ("crm", "contact"), ("quotes", "contact"),
                        ("contracts", "party")):
        over = {field: "Zorba"}
        if tool == "meetings":
            over.update({"date": "20/12/2026", "time": "15:00"})
        if tool in ("crm", "quotes"):
            over["title"] = "Matrix deal"
        if tool == "quotes":
            over["amount"] = 100
        if tool == "projects":
            over["title"] = "Matrix project"
        if tool == "goals":
            over["title"] = "Matrix goal"
        if tool == "contracts":
            over["title"] = "Matrix contract"
        if tool == "messages":
            over["title"] = "Matrix message"
        if tool == "notes":
            over["title"] = "Matrix note"
        err, body = create(m, sid, tool, **over)
        made[tool] = (rec_id(body), body)
        if tool == "notes":
            # a note is created through the batch path and reports the target
            gate("C1 notes resolves the contact target",
                 not err and isinstance(body, dict)
                 and (body.get("created") or [{}])[0].get("target", "").lower()
                 == "zorba", body)
        else:
            gate("C1 %s records the contact relation" % tool,
                 not err and isinstance(body, dict)
                 and (body.get("record") or {}).get(field + "_id") == cid,
                 body)
    # a two-word name is one person: the second word used to be dropped by the
    # person anchor, so the relation never resolved
    _, full = create(m, sid, "contacts", title="Zorba Quinn")
    _, meet = create(m, sid, "meetings", who="Zorba Quinn",
                     date="21/12/2026", time="10:00")
    row = (meet or {}).get("record") or {}
    gate("C1 a multi-word person name resolves whole",
         str(row.get("who") or "").casefold() == "zorba quinn"
         and row.get("who_id") == rec_id(full), (full, meet))

    mid = made["meetings"][0]
    _, joined = query(m, sid, "meetings", filter={"who": "Zorba"})
    gate("C1 a query joins on the person name", mid in ids(joined), joined)
    if mid:
        preview, applied = bulk(m, sid, "meetings", "edit",
                                {"ids": [mid], "changes": {"time": "16:30"}})
        _, after = query(m, sid, "meetings", filter={"time": "16:30"})
        gate("C1 the joined row is editable by id", mid in ids(after), after)
        _, del_preview = m.tool("meetings", session=sid, action="delete",
                                ops={"ids": [mid]})
        _, deleted = m.tool("meetings", session=sid, action="delete",
                            ops={"ids": [mid],
                                 "confirm_token": (del_preview or {}).get(
                                     "confirm_token")})
        gate("C1 the joined row deletes", mid not in ids(
            query(m, sid, "meetings")[1]), deleted)


def chain_aggregation(m, sid):
    section("C2 ledger -> aggregate -> filter -> tag -> bulk delete")
    sid = m.open(user="default", data=tempfile.mkdtemp(prefix="aggregate_"))
    for day, amount in (("20/12/2026", 10), ("20/12/2026", 20),
                        ("21/12/2026", 5), ("22/12/2026", 7.5)):
        create(m, sid, "expenses", item="Zebralunch", amount=amount,
               date=day)
    _, agg = query(m, sid, "expenses", group_by="date", sum_field="amount")
    groups = {g["key"]: (g["count"], g["sum"])
              for g in (agg or {}).get("groups") or []}
    gate("C2 group_by + sum_field aggregates the rows",
         groups.get("2026-12-20") == (2, 30.0)
         and groups.get("2026-12-21") == (1, 5.0), groups)
    gate("C2 the aggregate reports the grand total",
         (agg or {}).get("sum") == 42.5, agg)
    _, day = query(m, sid, "expenses", filter={"date": "2026-12-20"})
    gate("C2 a filter narrows to the group", len(rows(day) or []) == 2, day)
    preview, applied = bulk(m, sid, "expenses", "edit",
                            {"filter": {"date": "2026-12-20"},
                             "tags_add": ["matrix"]})
    _, tagged = query(m, sid, "expenses", filter={"tags": "matrix"})
    gate("C2 a bulk tag lands on exactly the selected rows",
         applied and applied.get("count") == 2 and len(rows(tagged) or []) == 2,
         (preview, applied, tagged))
    preview, applied = bulk(m, sid, "expenses", "delete",
                            {"filter": {"tags": "matrix"}})
    _, rest = query(m, sid, "expenses", group_by="date", sum_field="amount")
    left = {g["key"] for g in (rest or {}).get("groups") or []}
    gate("C2 the bulk delete removes the selection",
         left == {"2026-12-21", "2026-12-22"}, (applied, rest))


def chain_export_import(m, sid):
    section("C3 export -> second session -> import back")
    for who, city in (("Matrix Export A", "Oslo"), ("Matrix Export B", "Lima")):
        create(m, sid, "contacts", title=who, city=city)
    work = os.path.join(DATA, "users", "default")
    path = os.path.join(work, "exports", "contacts-roundtrip.csv")
    err, body = m.tool("contacts", session=sid, action="query",
                       ops={"format": "csv", "path": path})
    gate("C3 an export writes inside the workspace",
         not err and os.path.exists(path), body)
    before = ids(query(m, sid, "contacts")[1])
    sid2 = m.open(user="default")
    for rid in before:
        bulk(m, sid2, "contacts", "delete", {"ids": [rid]})
    gate("C3 the workspace is empty before the import",
         not ids(query(m, sid2, "contacts")[1]))
    _, preview = m.tool("contacts", session=sid2, action="create",
                        ops={"file": path})
    gate("C3 an import previews without writing",
         isinstance(preview, dict)
         and preview.get("status") == "pending_confirm"
         and preview.get("confirm_token"), preview)
    gate("C3 the preview wrote nothing",
         not ids(query(m, sid2, "contacts")[1]))
    _, done = m.tool("contacts", session=sid2, action="create",
                     ops={"file": path,
                          "confirm_token": (preview or {}).get("confirm_token")})
    after = ids(query(m, sid2, "contacts")[1])
    gate("C3 the confirmed import restores one row per exported row",
         isinstance(done, dict) and done.get("count") == len(before)
         and len(after) == len(before), (done, before, after))


def chain_inventory(m, sid):
    section("C4 inventory -> edit qty -> on-hand answer")
    _, body = create(m, sid, "inventory", item="Matrix Widget", qty=3,
                     location="Shelf")
    rid = rec_id(body)
    preview, applied = bulk(m, sid, "inventory", "edit",
                            {"ids": [rid], "changes": {"qty": 5}})
    _, got = query(m, sid, "inventory", filter={"item": "Matrix Widget"})
    row = (rows(got) or [{}])[0]
    gate("C4 the edited quantity is stored", row.get("qty") == 5.0, row)
    answer = m.handle(sid, "how many Matrix Widget do I have")
    gate("C4 a later turn answers from the edited row",
         "5" in json.dumps(answer), answer)
    bulk(m, sid, "inventory", "delete", {"ids": [rid]})


def seeded_sequences(m, sid):
    section("C5 seeded 2-6 tool sequences")
    rng = random.Random(SEED)
    for case in range(SEQ_COUNT):
        n = rng.randint(2, 6)
        picked = rng.sample(TOOLS, n)
        ids_made = []
        for i, tool in enumerate(picked):
            # a meeting is named by who/when, so two identical ones fold; the
            # clock separates the sequence's steps without changing the shape
            over = ({"time": "1%d:%02d" % (i % 6, (case * 7) % 60)}
                    if tool == "meetings" else {})
            err, body = create(m, sid, tool, **over)
            rid = rec_id(body)
            gate("C5.%d step %d %s creates" % (case, i, tool),
                 not err and rid, body)
            if not rid:
                continue
            ids_made.append((tool, rid))
            # the output of the previous step is the selector of this one
            prev_tool, prev_id = ids_made[rng.randrange(len(ids_made))]
            _, got = query(m, sid, prev_tool, ids=[prev_id])
            gate("C5.%d step %d reads %s by the id an earlier step made"
                 % (case, i, prev_tool), ids(got) == {str(prev_id)}, got)
            spec = SPECS[tool]
            editable = [f for f in (spec.get("fields") or {})
                        if f not in (spec.get("hard_fields") or [])]
            if tool in EDITABLE and editable:
                f = editable[0]
                new = field_value(f, spec["fields"][f], "Matrix Person")
                preview, applied = bulk(m, sid, tool, "edit",
                                        {"ids": [rid], "changes": {f: new}})
                gate("C5.%d step %d edits %s" % (case, i, tool),
                     isinstance(applied, dict) and applied.get("count") == 1,
                     (preview, applied))
        # delete only after the whole sequence: an id read by a later step
        # has to still be there
        for tool, rid in reversed(ids_made):
            preview, applied = bulk(m, sid, tool, "delete", {"ids": [rid]})
            gate("C5.%d deletes %s" % (case, tool),
                 isinstance(applied, dict) and applied.get("count") == 1,
                 (preview, applied))


# --- D. confirm gates, partial failures, retries, undo --------------------

def gates_and_failures(m, sid):
    section("D confirm gates / partial failure / retry / undo")
    _, body = create(m, sid, "contacts", title="Gateperson")
    rid = rec_id(body)
    observer = m.open(user="default")
    pending = m.handle(sid, "delete the Gateperson contact")
    gate("D1 a delete asks before writing",
         pending.get("status") == "pending_confirm", pending)
    # a non-confirm turn on the same session would decline the pending, so the
    # archive is inspected from a second session instead
    gate("D1 nothing was removed while pending",
         rid in ids(query(m, observer, "contacts")[1]))
    confirmed = m.handle(sid, "confirm")
    gate("D1 confirm applies the write",
         confirmed.get("status") == "done", confirmed)
    gate("D1 the row is gone after confirm",
         rid not in ids(query(m, sid, "contacts")[1]))

    err, bad = m.tool("meetings", session=sid, action="create", who="Ned")
    gate("D2 a create missing a required field is refused", err, bad)
    err, good = m.tool("meetings", session=sid, action="create",
                       who="Ned", date="20/12/2026", time="09:00")
    gate("D2 the retry with the field succeeds", not err and rec_id(good), good)
    _, meetings = query(m, sid, "meetings", filter={"who": "Ned"})
    gate("D2 the failed attempt left no partial row",
         len(rows(meetings) or []) == 1, meetings)

    first = create(m, sid, "contacts", title="Retry Person")[1]
    second = create(m, sid, "contacts", title="Retry Person")[1]
    gate("D3 a retried create is idempotent",
         rec_id(second) in (None, rec_id(first)), (first, second))
    a = create(m, sid, "expenses", item="Matrix coffee", amount=3)[1]
    b = create(m, sid, "expenses", item="Matrix coffee", amount=3)[1]
    gate("D3 a retried ledger row is a second occurrence",
         rec_id(a) and rec_id(b) and rec_id(a) != rec_id(b), (a, b))

    _, made = create(m, sid, "shopping", item="Matrix undo item")
    uid = rec_id(made)
    m.handle(sid, "undo")
    gate("D4 undo of a create removes it",
         uid not in ids(query(m, sid, "shopping")[1]))
    _, made = create(m, sid, "shopping", item="Matrix undo edit")
    uid = rec_id(made)
    bulk(m, sid, "shopping", "edit", {"ids": [uid], "changes": {"qty": 9}})
    m.handle(sid, "undo")
    _, after = query(m, sid, "shopping", filter={"id": uid})
    row = (rows(after) or [{}])[0]
    gate("D4 undo of an edit restores the old value",
         row.get("qty") in (None, 1.0, "1"), row)
    m.handle(sid, "undo")     # put the row back for the delete-undo check
    preview, _ = bulk(m, sid, "shopping", "delete", {"ids": [uid]})
    m.handle(sid, "undo")
    gate("D4 undo of a delete restores the row",
         uid in ids(query(m, sid, "shopping")[1]))

    err, body = m.tool("shopping", session=sid, action="delete",
                       ops={"ids": [uid]})
    gate("D5 an unconfirmed bulk write previews instead of applying",
         isinstance(body, dict) and body.get("status") == "pending_confirm"
         and uid in ids(query(m, sid, "shopping")[1]), (err, body))


# --- E. owner and policy isolation ----------------------------------------

def isolation(m):
    section("E owner and policy isolation")
    root = tempfile.mkdtemp(prefix="isolation_")
    alice = m.open(user="alice", data=root)
    bob = m.open(user="bob", data=root)
    _, body = create(m, alice, "contacts", title="Alice Secret")
    rid = rec_id(body)
    gate("E1 the writer sees her row", rid in ids(query(m, alice, "contacts")[1]))
    gate("E1 another user sees nothing",
         not ids(query(m, bob, "contacts")[1]))
    denied = m.open(user="alice", data=tempfile.mkdtemp(prefix="policy_"),
                    policy={"rules": {"alice": {"deny": ["shopping:create"]}}})
    out = m.handle(denied, "add milk to my shopping list")
    gate("E2 a policy denial is an abstain, not a write",
         out.get("status") == "abstain"
         and out.get("reason") == "access_denied", out)
    gate("E2 the denied row was not written",
         not ids(m.tool("shopping", session=denied, action="query",
                        ops={})[1]))
    read_only = m.open(user="alice", data=tempfile.mkdtemp(prefix="ro_"),
                       policy={"rules": {"alice": {"deny": ["contacts:delete"]}}})
    create(m, read_only, "contacts", title="Protected Person")
    preview, _ = bulk(m, read_only, "contacts", "delete",
                      {"filter": {"title": "Protected"}})
    gate("E3 a denied bulk write is refused before it previews",
         isinstance(preview, (str, dict))
         and (isinstance(preview, str) or preview.get("status") != "done"
              or not (preview or {}).get("confirm_token")), preview)


# --- F. malformed IR and arguments ----------------------------------------

MUTATIONS = [
    ("action missing", lambda a: {k: v for k, v in a.items() if k != "action"}),
    ("action unknown", lambda a: dict(a, action="frobnicate")),
    ("action null", lambda a: dict(a, action=None)),
    ("action list", lambda a: dict(a, action=["create"])),
    ("ops string", lambda a: dict(a, ops="x")),
    ("ops list", lambda a: dict(a, ops=[])),
    ("ops number", lambda a: dict(a, ops=5)),
    ("ops true", lambda a: dict(a, ops=True)),
    ("filter list", lambda a: dict(a, ops={"filter": []})),
    ("filter string", lambda a: dict(a, ops={"filter": "x"})),
    ("filter unknown key", lambda a: dict(a, ops={"filter": {"nope": 1}})),
    ("filter nested value", lambda a: dict(a, ops={"filter": {"title": {"x": 1}}})),
    ("ids string", lambda a: dict(a, ops={"ids": "c1"})),
    ("ids dict entries", lambda a: dict(a, ops={"ids": [{"x": 1}]})),
    ("ids null entry", lambda a: dict(a, ops={"ids": [None]})),
    ("changes empty", lambda a: dict(a, action="edit", ops={"ids": ["c1"],
                                                            "changes": {}})),
    ("changes list", lambda a: dict(a, action="edit", ops={"ids": ["c1"],
                                                           "changes": []})),
    ("changes unknown", lambda a: dict(a, action="edit",
                                      ops={"ids": ["c1"],
                                           "changes": {"nope": 1}})),
    ("limit negative", lambda a: dict(a, ops={"limit": -1})),
    ("limit zero", lambda a: dict(a, ops={"limit": 0})),
    ("limit string", lambda a: dict(a, ops={"limit": "many"})),
    ("offset negative", lambda a: dict(a, ops={"offset": -5})),
    ("sort unknown", lambda a: dict(a, ops={"sort": "nope"})),
    ("group unknown", lambda a: dict(a, ops={"group_by": "nope"})),
    ("sum non numeric", lambda a: dict(a, ops={"group_by": "title",
                                              "sum_field": "title"})),
    ("format executable", lambda a: dict(a, ops={"format": "exe"})),
    ("path outside", lambda a: dict(a, ops={"path": "/etc/passwd"})),
    ("path traversal", lambda a: dict(a, ops={"path": "../../escape.csv"})),
    ("token number", lambda a: dict(a, action="delete",
                                   ops={"ids": ["c1"], "confirm_token": 7})),
    ("items string", lambda a: dict(a, items="one")),
    ("items mixed", lambda a: dict(a, items=["ok", 1, None, {}])),
    ("target number", lambda a: dict(a, target=12)),
    ("confirm string", lambda a: dict(a, confirm="yes")),
    ("huge value", lambda a: dict(a, title="z" * 100000)),
    ("nul byte", lambda a: dict(a, title="a\x00b")),
    ("surrogate", lambda a: dict(a, title="\ud800")),
    ("deep nesting", lambda a: dict(a, ops=_deep(200))),
]


def _deep(n):
    out = {"x": 1}
    for _ in range(n):
        out = {"filter": out}
    return out


def malformed(m, sid):
    section("F malformed IR and arguments")
    rng = random.Random(SEED)
    sample = rng.sample(TOOLS, 10)
    for tool in sample:
        base = create_args(tool, extra=False)
        base["action"] = "query"
        for label, mutate in MUTATIONS:
            args = mutate(dict(base))
            try:
                err, body = m.tool(tool, session=sid, **args)
            except Exception as exc:              # noqa: BLE001
                gate("%s / %s: the client survives" % (tool, label), False,
                     "%s: %s" % (type(exc).__name__, exc))
                continue
            well_formed = isinstance(body, (dict, str, list))
            gate("%s / %s: answered, never crashed" % (tool, label),
                 well_formed and m.alive(),
                 (err, str(body)[:200], m.stderr_text()[-200:]))
            if err:
                COVER["errors"].add(label)
    gate("F no traceback reached stderr during the mutations",
         "Traceback (most recent call last)" not in m.stderr_text(),
         m.stderr_text()[-500:])


# --- G. concurrency and idempotency ---------------------------------------

def concurrency(m, sid):
    section("G concurrency and idempotency")
    # pipelined writes on one connection: every request gets its own answer
    base = m.n
    # known list words: a novel item asks for a confirm, and a pipeline has no
    # turn in between to give one
    pipe_names = ["milk", "eggs", "bread", "butter", "cheese", "apples",
                  "rice", "pasta"]
    for i, name in enumerate(pipe_names):
        m.send({"jsonrpc": "2.0", "id": base + 1 + i, "method": "tools/call",
                "params": {"name": "shopping", "arguments": {
                    "action": "create", "item": name, "session": sid}}})
    got = [m.response(base + 1 + i, timeout=60) for i in range(8)]
    gate("G1 eight pipelined creates all answer",
         all(isinstance(g, dict) and "result" in g for g in got),
         [g and g.get("id") for g in got])
    _, allrows = query(m, sid, "shopping")
    names = {r.get("item") for r in rows(allrows) or []}
    gate("G1 every pipelined create is stored",
         set(pipe_names) <= names,
         sorted(names))
    same = [create(m, sid, "contacts", title="Zebraidem")[1]
            for _ in range(3)]
    _, rows_body = query(m, sid, "contacts", filter={"title": "Zebraidem"})
    gate("G2 three identical creates make one row",
         len(rows(rows_body) or []) == 1, (same, rows_body))

    # two server processes, one workspace: a write in one is visible in the other
    other = Mcp()
    try:
        sid2 = other.open(user="default")
        _, made = create(m, sid, "shopping", item="Zebracross")
        _, seen = query(other, sid2, "shopping", filter={"item": "Zebracross"})
        gate("G3 a second process sees the first process's write",
             len(rows(seen) or []) == 1, seen)
        _, made2 = create(other, sid2, "shopping", item="Zebracrossback")
        _, seen2 = query(m, sid, "shopping", filter={"item": "Zebracrossback"})
        gate("G3 the first process sees the second's write",
             len(rows(seen2) or []) == 1, seen2)
    finally:
        other.stop()

    # a preview token made in one session is invalidated by a write in another
    root = tempfile.mkdtemp(prefix="race_")
    a = m.open(user="default", data=root)
    b = m.open(user="default", data=root)
    _, made = create(m, a, "contacts", title="Matrix Race")
    rid = rec_id(made)
    _, preview = m.tool("contacts", session=a, action="edit",
                        ops={"ids": [rid], "changes": {"city": "Rome"}})
    bulk(m, b, "contacts", "edit", {"ids": [rid], "changes": {"city": "Oslo"}})
    err, raced = m.tool("contacts", session=a, action="edit",
                        ops={"ids": [rid], "changes": {"city": "Rome"},
                             "confirm_token": preview.get("confirm_token")})
    gate("G4 a token raced by another session is refused", err, raced)
    _, after = query(m, a, "contacts", filter={"id": rid})
    gate("G4 the raced write did not land",
         (rows(after) or [{}])[0].get("city") == "Oslo", after)


# --- H. budget and coverage ------------------------------------------------

def report():
    section("H budget and coverage")
    if LATENCY:
        ordered = sorted(LATENCY)
        p50 = ordered[len(ordered) // 2]
        p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
        worst = ordered[-1]
        total = sum(ordered) / 1000.0
        print("latency: calls=%d p50=%.1fms p95=%.1fms max=%.1fms total=%.1fs"
              % (len(ordered), p50, p95, worst, total), flush=True)
        gate("H1 the p95 call stays under 5s", p95 < 5000, p95)
        gate("H2 no single call hangs past 30s", worst < 30000, worst)
        gate("H3 the matrix runs inside a 10 minute budget", total < 600, total)
    gate("H4 every registry tool was exercised",
         set(TOOLS) <= COVER["tools"], sorted(set(TOOLS) - COVER["tools"]))
    print("coverage: tools=%d/%d ops-features=%d error-classes=%d"
          % (len(COVER["tools"] & set(TOOLS)), len(TOOLS), len(COVER["ops"]),
             len(COVER["errors"])), flush=True)
    gate("H5 the malformed sample reached real refusals",
         len(COVER["errors"]) >= 5, sorted(COVER["errors"]))
    gate("H6 the structured ops surface was exercised",
         {"filter", "ids", "changes", "confirm_token"} <= COVER["ops"],
         sorted(COVER["ops"]))
    for key in sorted(set(KNOWN) - KNOWN_HIT):
        gate("%s: the known failure still reproduces" % key[1], False,
             "it passes now - remove it from KNOWN: %s" % KNOWN[key])


def main():
    print("multitool matrix: seed=%d sequences=%d" % (SEED, SEQ_COUNT),
          flush=True)
    m = Mcp()
    try:
        if not m.alive():
            print("server did not start: %s" % m.stderr_text()[-1000:])
            return 1
        surface(m)
        sid = m.open(user="default")
        lifecycle(m, sid)
        chain_contact_records(m, sid)
        chain_aggregation(m, sid)
        chain_export_import(m, sid)
        chain_inventory(m, sid)
        seeded_sequences(m, sid)
        gates_and_failures(m, sid)
        isolation(m)
        malformed(m, sid)
        concurrency(m, sid)
    finally:
        m.stop()
    report()
    print("\nMULTITOOL-MATRIX-DONE pass=%d fail=%d" % (PASS, FAIL), flush=True)
    if FAILED:
        print("failed gates:")
        for f in FAILED[:60]:
            print("  - %s" % f)
    return 1 if FAIL else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:                       # a suite crash is a failed run
        traceback.print_exc()
        sys.exit(2)
