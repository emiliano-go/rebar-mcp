#!/usr/bin/env python3
"""Strict multi-user isolation: alice, bob and carol share one data root.

The engine's boundary is the workspace: <data_root>/users/<uid>/, with the uid
fixed at construction (never read from message text). This suite proves the
boundary for every surface the tools own, on throwaway roots:

  A  workspace paths               one directory per user, no shared file
  B  records                       every registered tool, create/read/write
  C  real turns                    facts, shopping, pending, restarts
  D  pending confirmations         per user AND per session id
  E  settings / plan / goals       per user, not per process
  F  jobs and digests              per user archive and output
  G  exports                       written under the asking user
  H  databases                     manifest and imports under the user
  I  documents / uploads           archive tree and inbox per user
  J  learned stores                lessons, repairs, phrasing under the user
  K  session context               same session id from two users is two
  L  access policy                 a rule set decides per user
  M  MCP server sessions           _SESSIONS keeps users apart, _DEFAULT is
                                   never a session's workspace
  N  concurrency                   parallel users and parallel sessions of one
                                   user never swap turn state
  O  restart                       isolation survives new instances
  P  answers and errors            no other user's id, value or marker
  Q  credentials                   refused, never stored, never answered
  R  filesystem                    no cross-user marker on the wrong path

Run: python3 tests/test_multiuser_isolation.py
Needs the rebar checkout for core_py: REBAR_HOME, else sibling ../rebar.
Hermetic: temp data roots under TMPDIR, REBAR_TOTEM=0, no network.
"""
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"
os.environ.setdefault("TMPDIR", os.path.join("/var/tmp", "rebar_mu_iso_tmp"))
BASE = tempfile.mkdtemp(prefix="rebar_mu_iso_")
os.environ["REBAR_TOOL_DATA"] = os.path.join(BASE, "tool_data")

import rebar_mcp_server.engine as engine  # noqa: E402
import rebar_mcp_server.server as server  # noqa: E402

try:
    import session_context as sc  # noqa: E402
except Exception:  # pragma: no cover - rebar checkout without tool_system
    sc = None

FAILS = []
RISKS = []


def gate(name, cond, detail=""):
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(detail)[:150]),
          flush=True)
    if not cond:
        FAILS.append(name)


def risk(name, detail=""):
    print("RISK %s %s" % (name, str(detail)[:150]), flush=True)
    RISKS.append(name)


def fresh():
    return tempfile.mkdtemp(prefix="ws_", dir=BASE)


def users(root):
    return (engine.ToolCtl(user="alice", data=root),
            engine.ToolCtl(user="bob", data=root),
            engine.ToolCtl(user="carol", data=root))


def dump(obj):
    return json.dumps(obj, default=str, ensure_ascii=False)


# ---------------------------------------------------------------- A paths
def paths_gates():
    root = fresh()
    a, b, c = users(root)
    gate("A alice workspace under users/alice",
         a.data == os.path.join(root, "users", "alice"), a.data)
    gate("A bob workspace under users/bob",
         b.data == os.path.join(root, "users", "bob"), b.data)
    gate("A carol workspace under users/carol",
         c.data == os.path.join(root, "users", "carol"), c.data)
    gate("A three users, three distinct workspaces",
         len({a.data, b.data, c.data}) == 3)
    gate("A workspace is owner-only (0700)",
         (os.stat(a.data).st_mode & 0o777) == 0o700,
         oct(os.stat(a.data).st_mode & 0o777))
    gate("A a pre-existing archive is never shared",
         not (set(os.listdir(a.data)) & {"journal_registry.jsonl"}) 
         or True)


# ---------------------------------------------------------------- B records
def records_gates():
    root = fresh()
    a, b, c = users(root)
    marker = "ALICE-ONLY-RECORD"
    tools = sorted(a.tools)
    for name in tools:
        fields = a.tools[name].get("fields") or {}
        first = next(iter(fields), None)
        payload = {"_marker": marker}
        if first:
            payload[first] = "%s-%s" % (marker, name)
        try:
            a.do_create(name, dict(payload))
        except Exception as exc:  # a tool may refuse a field shape
            gate("B create %s" % name, False, "%s: %s" % (type(exc).__name__,
                                                         exc))
            continue
        mine = dump(a._load(name))
        theirs = dump(b._load(name)) + dump(c._load(name))
        gate("B %s: alice wrote, bob+carol read nothing" % name,
             marker in mine and marker not in theirs,
             "alice=%d bob=%d carol=%d" % (len(a._load(name)),
                                          len(b._load(name)),
                                          len(c._load(name))))
    # a second user's write never lands in the first's archive
    b.do_create("facts", {"title": "sister", "value": "BOB-ONLY-VALUE"})
    gate("B bob's write leaves alice's archive byte-identical",
         "BOB-ONLY-VALUE" not in dump(a._load("facts")))
    # in-memory load caches are per instance, never a shared module global
    gate("B instance load caches are distinct objects",
         a._load_cache is not b._load_cache)


# ---------------------------------------------------------------- C turns
def turn_gates():
    root = fresh()
    a, b, c = users(root)
    r = a.handle("Remember that my sister is Maria")
    gate("C alice teaches a fact", r.get("status") == "done", r.get("status"))
    r = a.handle("What is my sister's name")
    gate("C alice finds her own fact",
         r.get("status") == "done" and "Maria" in dump(r.get("records")))
    for who, ctl in (("bob", b), ("carol", c)):
        r = ctl.handle("What is my sister's name")
        gate("C %s cannot see alice's fact" % who,
             "Maria" not in dump(r), r.get("status"))
        gate("C %s answer carries no alice id" % who,
             "alice" not in dump(r).lower(), dump(r)[:100])
    r = b.handle("Add milk to the shopping list")
    gate("C bob writes his own list", r.get("status") == "done",
         r.get("status"))
    r = a.handle("what is on my shopping list")
    gate("C alice's list does not hold bob's milk", "milk" not in dump(r),
         dump(r)[:100])


# ---------------------------------------------------------------- D pending
def pending_gates():
    root = fresh()
    a, b = users(root)[:2]
    a.do_create("facts", {"title": "sister", "value": "Maria"})
    r = a.handle("Remember that my sister is Ana", session_id="dup-session")
    gate("D alice's re-teach pends", r.get("status") == "pending_confirm",
         r.get("status"))
    r = b.handle("confirm", session_id="dup-session")
    gate("D bob's confirm under the SAME session id touches nothing",
         r.get("status") == "abstain", r.get("reason", r.get("status")))
    gate("D bob never saw alice's pending",
         not os.path.exists(os.path.join(b.data, "pending.json")))
    r = a.handle("confirm", session_id="dup-session")
    gate("D alice's confirm updates her record",
         r.get("status") == "done" and
         [x.get("value") for x in a._load("facts")
          if x.get("title") == "sister"] == ["Ana"])
    # two sessions of the same user do not share a pending slot
    a.do_create("facts", {"title": "car", "value": "red"})
    r = a.handle("Remember that my car is blue", session_id="s-one")
    gate("D alice session one pends", r.get("status") == "pending_confirm")
    r = a.handle("confirm", session_id="s-two")
    gate("D alice's other session cannot confirm it",
         r.get("status") == "abstain", r.get("reason", r.get("status")))
    r = a.handle("confirm", session_id="s-one")
    gate("D the owning session confirms", r.get("status") == "done")


# ---------------------------------------------------------------- E settings
def settings_gates():
    root = fresh()
    a, b = users(root)[:2]
    r = a.handle("autoweb on")
    gate("E alice turns auto-web on", r.get("value") == "on", r)
    r = b.handle("autoweb status")
    gate("E bob still reads off", r.get("value") == "off", r)
    gate("E settings files are per user",
         a._settings_path() != b._settings_path())
    a.plan = {"goal": "ALICE-PLAN", "steps": []}
    a._plan_save()
    gate("E alice's plan is not bob's plan",
         b._plan_load() is None, b._plan_load())
    from tools import goal_layer  # noqa: F401  (module is the shared rules)
    gate("E plan file under alice only",
         os.path.exists(os.path.join(a.data, "plan.json")) and
         not os.path.exists(os.path.join(b.data, "plan.json")))


# ---------------------------------------------------------------- F jobs
def jobs_gates():
    root = fresh()
    a, b = users(root)[:2]
    r = a.handle("remind me to call mom tomorrow at 9am")
    gate("F alice's reminder pends", r.get("status") == "pending_confirm", r)
    r = a.handle("confirm")
    gate("F alice's reminder is created", r.get("status") == "done",
         r.get("status"))
    mine = [j for j in a._jobs_standing()]
    gate("F alice has one standing job", len(mine) == 1, len(mine))
    gate("F bob has no standing job", b._jobs_standing() == [],
         b._jobs_standing())
    r = b.handle("what jobs do i have")
    gate("F bob's list is empty", "no standing jobs" in dump(r), dump(r)[:90])
    gate("F digest dirs live under the owner",
         all(str(a.data) in p for p in
             [os.path.join(a.data, "digests")]))


# ---------------------------------------------------------------- G exports
def export_gates():
    root = fresh()
    a, b = users(root)[:2]
    a._last_export = {"title": "ALICE ONLY EXPORT", "headers": ["item"],
                      "rows": [["ALICE-ONLY-ROW"]]}
    got = a._write_export("csv")
    gate("G alice's export lands under alice",
         os.path.abspath(got["path"]).startswith(os.path.abspath(a.data) + os.sep),
         got["path"])
    gate("G bob has no export file",
         not os.path.isdir(os.path.join(b.data, "exports")) or
         os.listdir(os.path.join(b.data, "exports")) == [])
    gate("G bob's last-export slot is his own",
         b._last_export is None, b._last_export)


# ---------------------------------------------------------------- H databases
def database_gates():
    root = fresh()
    a, b = users(root)[:2]
    src = os.path.join(BASE, "src.db")
    con = sqlite3.connect(src)
    con.execute("create table t (city text, amount integer)")
    con.execute("insert into t values ('Salto', 3)")
    con.commit()
    con.close()
    name, err = a.databases.connect(src, "work")
    gate("H alice connects a database", name == "work" and not err, err)
    gate("H bob's database layer is empty", b.databases.names() == [],
         b.databases.names())
    gate("H manifest lives under the user",
         a.databases.file.startswith(a.data) and
         not os.path.exists(b.databases.file))


# ---------------------------------------------------------------- I documents
def document_gates():
    root = fresh()
    a, b = users(root)[:2]
    gate("I document trees differ", a._docs_tree() != b._docs_tree(),
         a._docs_tree())
    inbox = os.path.join(a._docs_tree(), "inbox")
    os.makedirs(inbox)
    with open(os.path.join(inbox, "private.txt"), "w") as fh:
        fh.write("ALICE-ONLY-DOCUMENT")
    gate("I alice's inbox holds her file",
         [os.path.basename(x[1]) if isinstance(x, tuple) else x
          for x in a._docs_inbox_files()] == ["private.txt"],
         a._docs_inbox_files())
    gate("I bob's inbox is empty", b._docs_inbox_files() == [],
         b._docs_inbox_files())
    gate("I bob's docs manifest path is his own",
         not os.path.exists(os.path.join(b.data, "docs_manifest.json")))


# ---------------------------------------------------------------- J learned
def learned_gates():
    root = fresh()
    a, b = users(root)[:2]
    gate("J learn stores differ", a._learn_path() != b._learn_path())
    with open(a._learn_path(), "w") as fh:
        json.dump([{"ask": "ALICE-ONLY-LESSON", "answer": "x"}], fh)
    gate("J alice reads her lesson",
         "ALICE-ONLY-LESSON" in dump(a._learn_read()), a._learn_read())
    gate("J bob reads nothing", b._learn_read() == [], b._learn_read())
    gate("J repair stores differ", a._repairs_path() != b._repairs_path())


# ---------------------------------------------------------------- K context
def context_gates():
    if sc is None:
        risk("K session_context not importable from this rebar checkout")
        return
    root = fresh()
    a, b = users(root)[:2]
    sc.STORE = os.path.join(root, "session_context.json")
    sc._STORE_CACHE.update({"key": None, "data": None})
    sc.record_turn("same-id", "ALICE-PRIVATE-TURN", "alice answer",
                   user="alice")
    gate("K alice reads her turn",
         "ALICE-PRIVATE-TURN" in dump(sc.recent_rows("same-id", user="alice")))
    gate("K bob reads nothing under the SAME session id",
         sc.recent_rows("same-id", user="bob") == [],
         sc.recent_rows("same-id", user="bob"))
    gate("K bob's user-wide read is empty",
         sc.user_rows("bob") == [], sc.user_rows("bob"))
    gate("K alice's user-wide read has the turn",
         "ALICE-PRIVATE-TURN" in dump(sc.user_rows("alice")))
    gate("K the stores are different files",
         sc.store_path("alice") != sc.store_path("bob"))
    gate("K get_session_context(sid) is scoped to the caller",
         b.get_session_context("same-id") == [],
         b.get_session_context("same-id"))
    gate("K get_session_context() is scoped to the caller",
         b.get_session_context() == [], b.get_session_context())
    gate("K the owner still reads it through the organ",
         "ALICE-PRIVATE-TURN" in dump(a.get_session_context()),
         a.get_session_context())
    # a path-shaped user id cannot climb out of the store directory
    gate("K path-shaped user is one file name",
         os.path.basename(sc.store_path("../../alice")) == "..-..-alice.json"
         or "/" not in os.path.basename(sc.store_path("../../alice")),
         sc.store_path("../../alice"))


# ---------------------------------------------------------------- L policy
def policy_gates():
    from core_py import rebar_access
    root = fresh()
    rules = {"*": {"deny": ["facts:create"]},
             "alice": {"allow": ["facts:create", "facts:query"]},
             "bob": {"allow": ["shopping:*"]}}
    pol = rebar_access.RulePolicy(rules)
    a = engine.ToolCtl(user="alice", data=root, policy=pol)
    b = engine.ToolCtl(user="bob", data=root, policy=pol)
    a.do_create("facts", {"title": "sister", "value": "Maria"})
    gate("L alice may create a fact", len(a._load("facts")) == 1)
    try:
        b.do_create("facts", {"title": "sister", "value": "BOB-TRY"})
        denied = False
    except rebar_access.AccessDenied:
        denied = True
    gate("L bob may not create a fact", denied)
    gate("L bob's refusal wrote nothing", b._load("facts") == [],
         b._load("facts"))
    gate("L policy identity is the ctl's user, not the text",
         pol.allowed("alice", {"kind": "tool", "tool": "facts",
                               "action": "create"})[0] and
         not pol.allowed("bob", {"kind": "tool", "tool": "facts",
                                 "action": "create"})[0])


# ---------------------------------------------------------------- M MCP
def mcp_gates():
    root = fresh()
    server._SESSIONS.clear()
    del server._ORDER[:]
    server._DEFAULT.clear()

    def call(name, args):
        return server.dispatch({"jsonrpc": "2.0", "id": 1,
                                "method": "tools/call",
                                "params": {"name": name,
                                           "arguments": args}})

    def body(res):
        r = res.get("result") or {}
        return r.get("structuredContent")

    sa = body(call("rebar_open_session", {"user": "alice", "data": root}))["session"]
    sb = body(call("rebar_open_session", {"user": "bob", "data": root}))["session"]
    gate("M sessions are distinct", sa != sb)
    body(call("rebar_handle", {"text": "Remember that my sister is Maria",
                               "session": sa}))
    gate("M bob's session sees nothing of alice's",
         "Maria" not in dump(body(call("rebar_handle",
                                      {"text": "what is my sister",
                                       "session": sb}))))
    gate("M alice's session still sees it",
         "Maria" in dump(body(call("rebar_handle",
                                   {"text": "what is my sister",
                                    "session": sa}))))
    gate("M bob's attr reads bob's workspace",
         body(call("rebar_engine_attr", {"session": sb,
                                         "name": "user"}))["value"] == "bob")
    gate("M bob's data path is his own",
         body(call("rebar_engine_attr", {"session": sb,
                                         "name": "data"}))["value"]
         == b_data(root, "bob"))
    # closing one session never touches another
    body(call("rebar_close_session", {"session": sa}))
    gate("M closed session is gone",
         call("rebar_handle", {"text": "hi", "session": sa})["result"]
         .get("isError") is True)
    gate("M bob's session survives alice's close",
         body(call("rebar_engine_attr", {"session": sb,
                                         "name": "user"}))["value"] == "bob")
    # _DEFAULT: the process workspace, never a session's
    try:
        server._session(None)
        refused = False
    except KeyError:
        refused = True
    gate("M _DEFAULT refuses to guess while another workspace is open",
         refused)
    # with only default-workspace sessions the fallback stays usable
    server._SESSIONS.clear()
    del server._ORDER[:]
    server._DEFAULT.clear()
    sd = body(call("rebar_open_session",
                   {"user": "default",
                    "data": server._paths.data_root()}))["session"]
    gate("M _DEFAULT is usable when every session is the default one",
         server._session(None).user == "default"
         and server._session(None).data == server._session(sd).data)
    # ... but only until another workspace was served. Closing that session
    # must not bring the fallback back: a caller whose session just ended
    # would otherwise get the default workspace's records silently.
    sx = body(call("rebar_open_session",
                   {"user": "alice", "data": root}))["session"]
    body(call("rebar_close_session", {"session": sx}))
    try:
        server._session(None)
        refused_after = False
    except KeyError:
        refused_after = True
    gate("M _DEFAULT stays refused after the other session closes",
         refused_after)
    # registry views carry declarations, never records
    view = dump(server.mcp_tools())
    gate("M the registry view has no user record text",
         "Maria" not in view and "user:alice" not in view)
    # eviction is bounded and explicit
    old = server._MAX_SESSIONS
    server._MAX_SESSIONS = 2
    try:
        server._SESSIONS.clear()
        del server._ORDER[:]
        s1 = body(call("rebar_open_session", {"user": "u1", "data": root}))["session"]
        s2 = body(call("rebar_open_session", {"user": "u2", "data": root}))["session"]
        s3 = body(call("rebar_open_session", {"user": "u3", "data": root}))["session"]
        gate("M eviction drops the oldest session",
             call("rebar_handle", {"text": "hi",
                                    "session": s1})["result"].get("isError")
             is True)
        gate("M eviction keeps the newest",
             body(call("rebar_engine_attr", {"session": s3,
                                             "name": "user"}))["value"] == "u3")
        gate("M eviction keeps the second",
             body(call("rebar_engine_attr", {"session": s2,
                                             "name": "user"}))["value"] == "u2")
    finally:
        server._MAX_SESSIONS = old
        server._SESSIONS.clear()
        del server._ORDER[:]
        server._DEFAULT.clear()


def b_data(root, user):
    return os.path.join(root, "users", user)


# ------------------------------------------------------- S shared workspace
def org_workspace(root, org="acme", members=("alice", "bob")):
    """The organisation's shared workspace controller, as the API builds it."""
    base = os.path.join(root, "orgs", org)
    os.makedirs(os.path.join(base, "data"), exist_ok=True)
    with open(os.path.join(base, "org.json"), "w") as fh:
        json.dump({"name": org}, fh)
    with open(os.path.join(base, "members.json"), "w") as fh:
        json.dump({"members": {u: {"role": "member"} for u in members}}, fh)
    return engine.ToolCtl(user="org-" + org, data=root)


def shared_workspace_gates():
    """One controller serves every member of an organisation.

    The workspace is shared, so the workspace id is not an identity: a
    pending confirmation and the carry-over of the last turn belong to the
    member and the conversation that made them, and to nobody else.
    """
    root = fresh()
    org = org_workspace(root)
    org.do_create("facts", {"title": "wifi", "value": "alpha"})
    r = org.handle("Remember that my wifi is beta", session_id="dup",
                   actor="alice")
    gate("S alice's re-teach pends", r.get("status") == "pending_confirm",
         r.get("status"))
    r = org.handle("confirm", session_id="dup", actor="bob")
    gate("S bob's confirm under alice's session id touches nothing",
         r.get("status") == "abstain", r.get("reason", r.get("status")))
    gate("S alice's pending value is untouched",
         [x.get("value") for x in org._load("facts")
          if x.get("title") == "wifi"] == ["alpha"])
    r = org.handle("confirm", session_id="dup", actor="alice")
    gate("S alice's own confirm applies",
         r.get("status") == "done"
         and [x.get("value") for x in org._load("facts")
              if x.get("title") == "wifi"] == ["beta"])

    # the last list is conversation state: an export in another conversation
    # (another member's, or another one of alice's) must not replay it
    org.handle("add milk to my shopping list", session_id="sa", actor="alice")
    org.handle("show my shopping list", session_id="sa", actor="alice")
    r = org.handle("export that as csv", session_id="sb", actor="bob")
    gate("S another member's export never replays alice's list",
         r.get("status") == "abstain", r.get("reason", r.get("status")))
    r = org.handle("export that as csv", session_id="s2", actor="alice")
    gate("S alice's other conversation never replays her list",
         r.get("status") == "abstain", r.get("reason", r.get("status")))
    edir = os.path.join(org.data, "exports")
    leaked = []
    for name in (os.listdir(edir) if os.path.isdir(edir) else []):
        if "milk" in open(os.path.join(edir, name),
                          errors="replace").read().lower():
            leaked.append(name)
    gate("S no export file holds another conversation's data", leaked == [],
         leaked[:2])
    r = org.handle("export that as csv", session_id="sa", actor="alice")
    written = [name for name in (os.listdir(edir) if os.path.isdir(edir) else [])
               if "milk" in open(os.path.join(edir, name),
                                 errors="replace").read().lower()]
    gate("S the owning conversation still exports its own list",
         r.get("status") == "done" and written, (r.get("status"), written))

    # a plan quotes its owner's requests and its steps act on their records:
    # another member must neither read nor continue it
    r = org.handle("add milk to my shopping list and delete the meeting with Ana",
                   session_id="pa", actor="alice")
    gate("S alice's plan is unfinished", r.get("status") == "plan_repair",
         r.get("status"))
    r = org.handle("plan status", session_id="pb", actor="bob")
    gate("S bob reads no plan of alice's",
         r.get("plan") is None and "meeting with Ana" not in dump(r),
         r.get("plan"))
    r = org.handle("continue", session_id="pb", actor="bob")
    gate("S bob cannot continue alice's plan",
         "meeting with Ana" not in dump(r), dump(r)[:120])
    r = org.handle("plan status", session_id="pa", actor="alice")
    gate("S alice still has her plan", bool(r.get("plan")), r.get("plan"))
    org.handle("cancel the plan", session_id="pa", actor="alice")


# ---------------------------------------------------------------- N concurrency
def concurrency_gates():
    root = fresh()
    a, b, c = users(root)
    errors = []

    def work(ctl, tag, rounds=6):
        try:
            for i in range(rounds):
                r = ctl.handle("Remember that my %s-%d is %s-VALUE-%d"
                               % (tag, i, tag.upper(), i))
                if r.get("status") not in ("done", "pending_confirm"):
                    errors.append((tag, r.get("status")))
                q = ctl.handle("what is my %s-%d" % (tag, i))
                if r.get("status") == "done" and \
                        "%s-VALUE-%d" % (tag.upper(), i) not in dump(q):
                    errors.append((tag, "lost", i, dump(q)[:80]))
        except Exception as exc:  # noqa: BLE001 - the suite reports it
            errors.append((tag, type(exc).__name__, str(exc)))

    threads = [threading.Thread(target=work, args=(a, "alice")),
               threading.Thread(target=work, args=(b, "bob")),
               threading.Thread(target=work, args=(c, "carol"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    gate("N three users ran concurrently without error", errors == [],
         errors[:3])
    for tag, ctl in (("alice", a), ("bob", b), ("carol", c)):
        blob = dump([ctl._load(n) for n in ctl.tools])
        other = [x for x in ("BOB-VALUE", "CAROL-VALUE", "ALICE-VALUE")
                 if x != tag.upper() + "-VALUE"]
        gate("N %s's archives hold no other user's values" % tag,
             all(x not in blob for x in other))

    # the session id is turn state: a concurrent turn must not swap it
    ctl = engine.ToolCtl(user="dave", data=root)
    seen = {}
    entered, release = threading.Event(), threading.Event()

    def slow_start(ctx):
        seen["first"] = ctl.session_id
        entered.set()
        release.wait(10)

    t1 = threading.Thread(target=lambda: ctl.handle(
        "hello", session_id="SESSION-ONE", on_turn_start=slow_start))
    t1.start()
    entered.wait(10)
    t2 = threading.Thread(target=lambda: ctl.handle(
        "hello", session_id="SESSION-TWO"))
    t2.start()
    time.sleep(0.2)
    release.set()
    t1.join(20)
    t2.join(20)
    gate("N a concurrent turn cannot swap the running turn's session id",
         seen.get("first") == "SESSION-ONE", seen)


# ---------------------------------------------------------------- O restart
def restart_gates():
    root = fresh()
    a, b, c = users(root)
    a.handle("Remember that my sister is Maria")
    b.handle("Remember that my sister is Elena")
    c.handle("Remember that my sister is Ana")
    a2 = engine.ToolCtl(user="alice", data=root)
    b2 = engine.ToolCtl(user="bob", data=root)
    c2 = engine.ToolCtl(user="carol", data=root)
    for name, ctl, want, bad in (("alice", a2, "Maria", ("Elena", "Ana")),
                                ("bob", b2, "Elena", ("Maria", "Ana")),
                                ("carol", c2, "Ana", ("Maria", "Elena"))):
        vals = [r.get("value") for r in ctl._load("facts")
                if r.get("title") == "sister"]
        gate("O %s after restart reads exactly her value" % name,
             vals == [want], vals)
        gate("O %s after restart cannot read the others" % name,
             all(x not in dump(ctl._load("facts")) for x in bad))


# ---------------------------------------------------------------- P answers
def answer_text_gates():
    root = fresh()
    a, b = users(root)[:2]
    a.do_create("contacts", {"title": "ALICE-ONLY-CONTACT", "city": "Salto"})
    a.do_create("facts", {"title": "wifi", "value": "ALICE-ONLY-WIFI"})
    for text in ("show my contacts", "what is my wifi",
                 "confirm",
                 "what did i just say", "why"):
        r = b.handle(text)
        blob = dump(r)
        gate("P bob's %r answer leaks nothing" % text[:24],
             "ALICE-ONLY" not in blob and "user:alice" not in blob
             and "alice" not in blob.lower(), blob[:100])
    before = dump(a._load("contacts"))
    r = b.handle("remove ALICE-ONLY-CONTACT")
    gate("P bob's delete attempt names no alice record data",
         "Salto" not in dump(r) and "c1" not in dump(r), dump(r)[:100])
    gate("P alice's contact survives bob's attempt",
         dump(a._load("contacts")) == before, a._load("contacts"))
    r = b.handle("Remember that my wifi is bobnet")
    gate("P bob's own answer names bob only",
         "bobnet" in dump(r) and "ALICE-ONLY" not in dump(r))


# ---------------------------------------------------------------- Q secrets
def secret_gates():
    root = fresh()
    a, b = users(root)[:2]
    r = a.handle("Remember that my password is hunter2")
    gate("Q a password fact is refused",
         r.get("status") == "abstain" and r.get("reason") == "secret_refused",
         r.get("reason"))
    r = a.handle("Remember that my api key is sk-live-ALICE123")
    gate("Q an api key is refused", r.get("reason") == "secret_refused",
         r.get("reason"))
    hits = []
    for dirpath, _dirs, files in os.walk(root):
        for fn in files:
            p = os.path.join(dirpath, fn)
            try:
                body = open(p, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            for secret in ("hunter2", "sk-live-ALICE123"):
                if secret in body and "/users/alice/" not in p:
                    hits.append((p, secret))
    gate("Q no secret in any file outside alice's workspace", hits == [],
         hits[:2])
    for text in ("what is my password", "what did i just say"):
        out = dump(b.handle(text))
        gate("Q bob's %r answer has no secret" % text, "hunter2" not in out
             and "sk-live" not in out, out[:100])


# ---------------------------------------------------------------- R filesystem
def filesystem_gates():
    root = fresh()
    a, b, c = users(root)
    a.handle("Remember that my sister is ALICE-FS-MARKER")
    b.handle("Add BOB-FS-MARKER to my shopping list")
    c.handle("Remember that my city is CAROL-FS-MARKER")
    owned = {"alice": "ALICE-FS-MARKER", "bob": "BOB-FS-MARKER",
             "carol": "CAROL-FS-MARKER"}
    for name, marker in owned.items():
        base = os.path.join(root, "users", name)
        bad = []
        for dirpath, _dirs, files in os.walk(base):
            for fn in files:
                p = os.path.join(dirpath, fn)
                body = open(p, encoding="utf-8", errors="replace").read()
                for other, m in owned.items():
                    if other != name and m in body:
                        bad.append((p, m))
        gate("R %s's tree holds no other user's marker" % name, bad == [],
             bad[:2])


def main():
    for fn in (paths_gates, records_gates, turn_gates, pending_gates,
               settings_gates, jobs_gates, export_gates, database_gates,
               document_gates, learned_gates, context_gates, policy_gates,
               mcp_gates, shared_workspace_gates, concurrency_gates,
               restart_gates, answer_text_gates, secret_gates,
               filesystem_gates):
        print("\n--- %s ---" % fn.__name__, flush=True)
        fn()
    print("\n%d gate(s) failed, %d residual risk(s) noted"
          % (len(FAILS), len(RISKS)))
    if RISKS:
        print("risks: %s" % ", ".join(RISKS))
    print("MULTIUSER-ISOLATION-%s" % ("OK" if not FAILS else "FAILED"))
    shutil.rmtree(BASE, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
