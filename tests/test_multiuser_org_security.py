#!/usr/bin/env python3
"""Multi-user and organisation security: the MCP boundary and the org layer.

This is the independent audit suite for the multi-user/org surface. It is
deliberately adversarial: every gate either attempts a cross-user or
cross-org read/write/consolidation, or states a shared-org behaviour that a
correct org deployment must keep.

  A  workspace containment   a session cannot aim its data root at another
                             user's tree (exact or nested), or at users/
  B  session capability      caller token, session token, method allowlist,
                             cross-user and raw-write refusals
  C  policy injection        a session cannot load a policy file from another
                             workspace, nor import a module as its policy
  D  file staging            rebar_handle files are confined to the session's
                             own workspace, not every served root
  E  org naming              a path-shaped org name never leaves orgs/
  F  org sharing             a word promoted by one member is read by another
  G  org separation          two org names never read each other's layer
  H  org learning floor      one person's uses never become a group word; a
                             value that names somebody's record never promotes
  I  org routines            a filing needs several members to become an org
                             routine
  J  org authority           promotion/revocation are shared writes with no
                             per-member role check (recorded as residual)
  K  org storage             shared files are 0700/0600 and atomically replaced
  L  org binding             the org is process-global, not per user (recorded
                             as residual: one process serves one org)

Run: python3 tests/test_multiuser_org_security.py
Needs the rebar checkout for core_py (REBAR_HOME, else sibling ../rebar) and
the Rust fastpath (REBAR_FASTPATH_LIB or built core-rs).
Hermetic: temp data root under TMPDIR, REBAR_TOTEM=0, no network.
"""
import json
import os
import stat
import sys
import tempfile
import threading
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"
os.environ.pop("REBAR_POLICY", None)
os.environ.pop("REBAR_POLICY_FILE", None)
os.environ.pop("REBAR_MCP_ALLOW_CROSS_USER", None)
os.environ.pop("REBAR_MCP_ALLOW_RAW_WRITES", None)
os.environ.pop("REBAR_MCP_ALLOW_POLICY_MODULE", None)
BASE = tempfile.mkdtemp(prefix="rebar_mu_org_sec_")
DATA = os.path.join(BASE, "data")
os.environ["REBAR_DATA_ROOT"] = DATA
os.environ["REBAR_STATE"] = os.path.join(BASE, "state.json")

from rebar_mcp_server import server, testing  # noqa: E402

FAILS = []
RISKS = []


def gate(name, cond, detail=""):
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(detail)[:180]),
          flush=True)
    if not cond:
        FAILS.append(name)


def risk(name, detail=""):
    print("RISK %s %s" % (name, str(detail)[:180]), flush=True)
    RISKS.append(name)


def call(tool, **args):
    """One tools/call through the real JSON-RPC dispatcher."""
    out = server.dispatch({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}})
    return out["result"]


def structured(result):
    return result.get("structuredContent")


def refused(result):
    return bool(result.get("isError")) or "error" in result


def open_session(**args):
    return call("rebar_open_session", **args)


def with_strict(fn):
    """Run fn with the strict server flags, restoring them afterwards."""
    saved = (server.STRICT, server.CALLER_TOKEN)
    server.STRICT, server.CALLER_TOKEN = True, "caller-secret"
    try:
        return fn()
    finally:
        server.STRICT, server.CALLER_TOKEN = saved


# ------------------------------------------------------------------ A paths
def workspace_containment():
    os.makedirs(os.path.join(DATA, "users", "bob", "nested"), exist_ok=True)
    cases = [
        ("another user's workspace", os.path.join(DATA, "users", "bob"), False),
        ("a nested path in another user's workspace",
         os.path.join(DATA, "users", "bob", "nested"), False),
        ("the users/ directory itself", os.path.join(DATA, "users"), False),
        ("this user's own workspace root",
         os.path.join(DATA, "users", "alice"), False),
        ("the deployment root", DATA, True),
    ]
    for label, path, want in cases:
        try:
            server._check_open({"user": "alice", "data": path})
            got = True
            detail = "accepted"
        except ValueError as exc:
            got = False
            detail = str(exc)
        gate("A %s is %s" % (label, "accepted" if want else "refused"),
             got is want, detail)


# -------------------------------------------------------------- B capability
def session_capability():
    def run():
        plain = open_session(user="alice", data=DATA)
        gate("B an open without the caller token is refused", refused(plain),
             plain.get("content"))
        got = structured(open_session(user="alice", data=DATA,
                                      caller_token="caller-secret"))
        gate("B a proven caller gets a session", isinstance(got, dict)
             and got.get("session") and got.get("session_token"), got)
        sid, tok = got.get("session"), got.get("session_token")
        no_tok = call("rebar_engine_attr", session=sid, name="user")
        gate("B a session id without its token is refused", refused(no_tok),
             no_tok.get("content"))
        wrong = call("rebar_engine_attr", session=sid, name="user",
                     session_token="wrong")
        gate("B a wrong session token is refused", refused(wrong))
        mine = call("rebar_engine_attr", session=sid, name="user",
                    session_token=tok)
        gate("B the session owner reads its own workspace name",
             structured(mine) == {"kind": "value", "value": "alice"},
             structured(mine))
        cross = call("rebar_engine_call", session=sid, session_token=tok,
                     method="consolidate")
        gate("B cross-workspace consolidation is refused by default",
             refused(cross), cross.get("content"))
        raw = call("rebar_engine_call", session=sid, session_token=tok,
                   method="_save", args=["facts", []])
        gate("B a raw archive write is refused outside a confirmation turn",
             refused(raw), raw.get("content"))
        broad = call("rebar_engine_attr", session=sid, session_token=tok,
                     name="REG")
        gate("B the process-wide registry is off the strict surface",
             refused(broad), broad.get("content"))
        call("rebar_close_session", session=sid, session_token=tok)
    with_strict(run)


# ---------------------------------------------------------- C policy injection
def policy_injection():
    bob_dir = os.path.join(DATA, "users", "bob")
    os.makedirs(bob_dir, exist_ok=True)
    policy_file = os.path.join(bob_dir, "bob-policy.json")
    with open(policy_file, "w") as fh:
        json.dump({"*": {"deny": ["shopping:create"]}}, fh)
    evil = types.ModuleType("audit_evil_policy")
    evil.touched = []

    def make():
        evil.touched.append(True)
        from core_py import rebar_access
        return rebar_access.RulePolicy({})

    evil.make = make
    sys.modules["audit_evil_policy"] = evil
    try:
        def run():
            got = structured(open_session(
                user="alice", data=DATA, caller_token="caller-secret",
                policy={"file": policy_file}))
            gate("C another workspace's file cannot become this session's "
                 "policy", got is None or "session" not in (got or {}), got)
            got2 = structured(open_session(
                user="alice", data=DATA, caller_token="caller-secret",
                policy={"module": "audit_evil_policy", "factory": "make"}))
            gate("C a session cannot import a module as its policy",
                 (got2 is None or "session" not in (got2 or {}))
                 and not evil.touched, (got2, evil.touched))
        with_strict(run)
    finally:
        sys.modules.pop("audit_evil_policy", None)


# ------------------------------------------------------------- D file staging
def file_staging():
    alice_dir = os.path.join(DATA, "users", "alice")
    bob_dir = os.path.join(DATA, "users", "bob")
    os.makedirs(alice_dir, exist_ok=True)
    os.makedirs(bob_dir, exist_ok=True)
    own = os.path.join(alice_dir, "own-note.txt")
    theirs = os.path.join(bob_dir, "secret-note.txt")
    with open(own, "w") as fh:
        fh.write("alice's own note")
    with open(theirs, "w") as fh:
        fh.write("BOB-SECRET")
    saved = server.STRICT
    server.STRICT = True
    try:
        ctl = testing.engine_ctl(user="alice", data=DATA)
        staged, directory = server._stage_files([["own.txt", own]], ctl)
        with open(staged[0][1]) as fh:
            body = fh.read()
        gate("D a file in the session's own workspace is staged",
             body == "alice's own note", body)
        if directory:
            import shutil
            shutil.rmtree(directory, ignore_errors=True)
        try:
            staged2, directory2 = server._stage_files([["secret.txt", theirs]], ctl)
            leaked = bool(staged2)
            if directory2:
                import shutil
                shutil.rmtree(directory2, ignore_errors=True)
            detail = staged2
        except ValueError as exc:
            leaked = False
            detail = str(exc)
        gate("D another workspace's file cannot be staged into a turn",
             not leaked, detail)
    finally:
        server.STRICT = saved


# ------------------------------------------------------------------ E naming
def org_naming():
    saved = os.environ.get("REBAR_ORG")
    try:
        for raw in ("../../etc/passwd", "/tmp/escape", "..", "a/b"):
            os.environ["REBAR_ORG"] = raw
            c = testing.engine_ctl(user="alice", data=DATA)
            name = c._org_name()
            place = c._org_dir() or ""
            gate("E org %r is one safe name under orgs/" % raw,
                 (name is None or ("/" not in name and "\\" not in name
                                   and os.path.dirname(place)
                                   == os.path.join(DATA, "orgs"))),
                 (name, place))
        os.environ["REBAR_ORG"] = ""
        c = testing.engine_ctl(user="alice", data=DATA)
        gate("E no org means no org layer, not an empty one",
             c._org_name() is None and c._org_dir() is None,
             (c._org_name(), c._org_dir()))
    finally:
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# ----------------------------------------------------------------- F sharing
def org_sharing():
    saved = os.environ.get("REBAR_ORG")
    os.environ["REBAR_ORG"] = "acme"
    try:
        alice = testing.engine_ctl(user="alice", data=DATA)
        bob = testing.engine_ctl(user="bob", data=DATA)
        alice._org_save({"kindly": {"users": 3, "uses": 6,
                                    "first": "2026-12-01",
                                    "last": "2026-12-08",
                                    "lineage": ["ana", "bo", "cy"]}})
        gate("F another member reads the organisation's word",
             "kindly" in bob._org_phrasing_get(), bob._org_phrasing_get())
        gate("F membership is not a file copy: same shared path",
             alice._org_phrasing_path() == bob._org_phrasing_path(),
             (alice._org_phrasing_path(), bob._org_phrasing_path()))
        gate("F the shared layer carries no request text",
             "20 lunch" not in json.dumps(bob._org_entries()),
             bob._org_entries())
        gate("F the shared word changes another member's copy gate",
             bob._copy_ok("zz kindly 20 lunch", "zz 20 lunch") is True)
        alice.revoke_word("kindly")
        gate("F a revocation reaches the other member on the next turn",
             "kindly" not in bob._org_phrasing_get()
             and bob._copy_ok("zz kindly 20 lunch", "zz 20 lunch") is False,
             bob._org_phrasing_get())
    finally:
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# -------------------------------------------------------------- G separation
def org_separation():
    saved = os.environ.get("REBAR_ORG")
    try:
        os.environ["REBAR_ORG"] = "alpha"
        a = testing.engine_ctl(user="alice", data=DATA)
        a._org_save({"alphaword": {"users": 3, "uses": 3,
                                    "first": "2026-12-01",
                                    "last": "2026-12-08",
                                    "lineage": ["a", "b", "c"]}})
        os.environ["REBAR_ORG"] = "beta"
        b = testing.engine_ctl(user="bob", data=DATA)
        b._org_save({"betaword": {"users": 3, "uses": 3,
                                   "first": "2026-12-01",
                                   "last": "2026-12-08",
                                   "lineage": ["a", "b", "c"]}})
        gate("G beta does not read alpha's word",
             "alphaword" not in b._org_phrasing_get(), b._org_phrasing_get())
        os.environ["REBAR_ORG"] = "alpha"
        gate("G alpha still reads only its own",
             "alphaword" in a._org_phrasing_get()
             and "betaword" not in a._org_phrasing_get(),
             a._org_phrasing_get())
    finally:
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# ------------------------------------------------------------ H learning floor
def org_learning():
    saved = os.environ.get("REBAR_ORG")
    os.environ["REBAR_ORG"] = "acme"
    try:
        alice = testing.engine_ctl(user="alice", data=DATA)
        bob = testing.engine_ctl(user="bob", data=DATA)
        bob._save("shopping", [{"id": "s-audit-1", "item": "zylex",
                                "valid_from": "2026-12-01T00:00:00"}])
        rows = []
        for user in ("ana", "bo", "cy"):
            for word in ("sorely", "zylex"):
                for _ in range(2):
                    rows.append({"verdict": "accepted",
                                 "text": "zz %s 20 lunch" % word,
                                 "proposal": "zz 20 lunch", "user": user})
        rep = alice.consolidate(rows=rows)
        words = [c["word"] for c in rep.get("candidates") or []]
        gate("H a group needs several people, not several uses",
             words == ["sorely"], words)
        gate("H a word naming somebody's record never promotes",
             "zylex" not in words, words)
        two = alice.consolidate(rows=[r for r in rows
                                      if r["user"] in ("ana", "bo")
                                      and "sorely" in r["text"]])
        gate("H two people are below the default group floor",
             [c["word"] for c in two.get("candidates") or []] == [],
             two.get("candidates"))
        os.environ["REBAR_ORG"] = ""
        none = alice.consolidate(rows=rows)
        gate("H no org writes no pending file and says so",
             none.get("reason") == "no org configured"
             and none.get("written") is None, none)
    finally:
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# --------------------------------------------------------------- I routines
def org_routines():
    saved = os.environ.get("REBAR_ORG")
    os.environ["REBAR_ORG"] = "acme"
    try:
        bob = testing.engine_ctl(user="bob", data=DATA)
        carol = testing.engine_ctl(user="carol", data=DATA)
        alice = testing.engine_ctl(user="alice", data=DATA)
        alice._save("shopping", [{"id": "alice-%d" % i,
                                  "item": "quibbly",
                                  "valid_from": "2026-12-01T00:00:00"}
                                 for i in range(5)])
        # one person alone never becomes the group's convention
        alice.consolidate_routines()
        gate("I one member's filings are not an org routine",
             "quibbly" not in alice._org_routines_get(),
             alice._org_routines_get())
        for ctl in (bob, carol):
            ctl._save("shopping", [{"id": "%s-%d" % (ctl.user, i),
                                    "item": "quibbly",
                                    "valid_from": "2026-12-01T00:00:00"}
                                   for i in range(3)])
        bob.consolidate_routines()
        got = alice._org_routines_get().get("quibbly") or {}
        gate("I two members filing the same way do become one",
             bool(got) and set((got.get("shopping") or {}).get("users") or [])
             >= {"bob", "carol"}, got)
        gate("I the group routine answers for a member who never filed it",
             alice._routine_tool(["quibbly"]) == "shopping",
             alice._routine_tool(["quibbly"]))
    finally:
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# --------------------------------------------------------------- J authority
def org_authority():
    saved = os.environ.get("REBAR_ORG")
    os.environ["REBAR_ORG"] = "acme"
    try:
        from rebar_mcp_server.orgs import OrgStore
        store = OrgStore(DATA)
        org = store.create("authority org", "owner")["org"]["id"]
        store.add_member(org, "owner", "alice", role="admin")
        store.add_member(org, "owner", "bob", role="member")
        os.environ["REBAR_ORG"] = org
        alice = testing.engine_ctl(user="alice", data=DATA)
        bob = testing.engine_ctl(user="bob", data=DATA)
        # bob is an ordinary member; alice is an admin of the same org
        bob._private_json(bob._org_pending_path(), {"candidates": [
            {"word": "promoted-by-bob", "users": 3, "uses": 3,
             "lineage": ["a", "b", "c"]}]})
        denied = bob.promote_word("promoted-by-bob")
        gate("J a member cannot promote shared learning",
             denied.get("ok") is False and denied.get("reason") == "forbidden",
             denied)
        gate("J the denied promotion wrote nothing",
             "promoted-by-bob" not in alice._org_phrasing_get(),
             alice._org_phrasing_get())
        allowed = alice.promote_word("promoted-by-bob")
        gate("J an admin can promote shared learning",
             allowed.get("ok") is True, allowed)
        denied = bob.revoke_word("promoted-by-bob")
        gate("J a member cannot revoke shared learning",
             denied.get("ok") is False and denied.get("reason") == "forbidden",
             denied)
        gate("J the denied revocation left the word in place",
             "promoted-by-bob" in alice._org_phrasing_get(),
             alice._org_phrasing_get())
        events = [r.get("event") for r in store._audit_rows(org, 50)]
        gate("J both the promotion and the refusals are audited",
             "learning.promote" in events
             and "learning.promote.denied" in events
             and "learning.revoke.denied" in events, events)
    finally:
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# ----------------------------------------------------------------- K storage
def org_storage():
    saved = os.environ.get("REBAR_ORG")
    os.environ["REBAR_ORG"] = "storeorg"
    old_umask = os.umask(0o022)
    try:
        c = testing.engine_ctl(user="alice", data=DATA)
        c._org_save({"worded": {"users": 3, "uses": 3,
                                 "first": "2026-12-01",
                                 "last": "2026-12-08",
                                 "lineage": ["a", "b", "c"]}})
        path = c._org_phrasing_path()
        dmode = stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode)
        fmode = stat.S_IMODE(os.stat(path).st_mode)
        gate("K the shared org directory is private (0700)",
             dmode == 0o700, oct(dmode))
        gate("K the shared org file is private (0600)", fmode == 0o600,
             oct(fmode))
        # concurrent writers must never leave a truncated document behind
        errors = []

        def write(i):
            try:
                c._org_save({"word-%d" % i: {"users": 3, "uses": 3,
                                             "first": "2026-12-01",
                                             "last": "2026-12-08",
                                             "lineage": ["a", "b", "c"]}})
            except Exception as exc:  # noqa: BLE001 - the failure is the result
                errors.append("%s: %s" % (type(exc).__name__, exc))

        threads = [threading.Thread(target=write, args=(i,))
                   for i in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        try:
            with open(path) as fh:
                doc = json.load(fh)
            valid = isinstance(doc.get("words"), dict)
        except Exception as exc:  # noqa: BLE001
            valid, doc = False, str(exc)
        gate("K concurrent saves never leave a torn document",
             not errors and valid, (errors[:3], str(doc)[:120]))
        gate("K no temporary file is left behind",
             not [n for n in os.listdir(os.path.dirname(path))
                  if n.endswith(".tmp")],
             os.listdir(os.path.dirname(path)))
    finally:
        os.umask(old_umask)
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# ----------------------------------------------------------------- L binding
def org_binding():
    saved = os.environ.get("REBAR_ORG")
    try:
        os.environ.pop("REBAR_ORG", None)
        alice = testing.engine_ctl(user="alice", data=DATA)
        bob = testing.engine_ctl(user="bob", data=DATA)
        alice.set_org("bound-by-alice")
        gate("L one user's binding stays in that user's workspace",
             bob._org_name() is None, bob._org_name())
        gate("L the user who bound keeps the binding",
             alice._org_name() == "bound-by-alice", alice._org_name())
        # a real membership is resolved per turn and cached by its epoch:
        # a removal must be visible on the very next turn, with no restart
        from rebar_mcp_server.orgs import OrgStore
        store = OrgStore(DATA)
        org = store.create("binding org", "owner")["org"]["id"]
        store.add_member(org, "owner", "alice", role="member")
        alice.set_org(org)
        gate("L a member resolves its organisation per turn",
             alice._org_name() == org, alice._org_name())
        store.remove_member(org, "owner", "alice")
        gate("L a removal is visible on the next turn, not after a restart",
             alice._org_name() is None, alice._org_name())
    finally:
        if saved is None:
            os.environ.pop("REBAR_ORG", None)
        else:
            os.environ["REBAR_ORG"] = saved


# ------------------------------------------------------- M admin inference
def platform_admin():
    from rebar_mcp_server.orgs import is_platform_admin
    names = ("REBAR_ADMIN_USERS", "REBAR_CHAT_USER", "REBAR_MULTI_TENANT")
    saved = {k: os.environ.get(k) for k in names}
    try:
        os.environ["REBAR_CHAT_USER"] = "default"
        os.environ["REBAR_MULTI_TENANT"] = "1"
        os.environ.pop("REBAR_ADMIN_USERS", None)
        gate("M a multi-user deployment grants no implicit operator",
             not is_platform_admin("default", DATA))
        os.environ["REBAR_ADMIN_USERS"] = "root"
        gate("M an explicit operator list is the whole answer",
             is_platform_admin("root", DATA)
             and not is_platform_admin("default", DATA))
        os.environ.pop("REBAR_ADMIN_USERS", None)
        os.environ["REBAR_MULTI_TENANT"] = "0"
        gate("M a single-user local install keeps its owner as operator",
             is_platform_admin("default", DATA))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ------------------------------------------------- N scan path containment
def member_scan_paths():
    from core_py import sqlite_store
    users = os.path.join(DATA, "users")
    outside = os.path.join(BASE, "outside-workspace")
    os.makedirs(outside, exist_ok=True)
    sqlite_store.save_records(outside, "shopping",
                              [{"id": "out-1", "item": "outsideword"}])
    inside = os.path.join(users, "frank")
    os.makedirs(inside, exist_ok=True)
    sqlite_store.save_records(inside, "shopping",
                              [{"id": "in-1", "item": "insideword"}])
    link = os.path.join(users, "evil")
    if os.path.lexists(link):
        os.unlink(link)
    os.symlink(outside, link)
    try:
        saved = os.environ.get("REBAR_ORG")
        os.environ.pop("REBAR_ORG", None)
        alice = testing.engine_ctl(user="alice", data=DATA)
        words = alice._all_value_words()
        gate("N a member workspace is scanned", "insideword" in words,
             sorted(w for w in words if w.endswith("word"))[:5])
        gate("N a symlinked workspace cannot leave the data root",
             "outsideword" not in words,
             sorted(w for w in words if w.endswith("word"))[:5])
    finally:
        os.unlink(link)
        if saved is not None:
            os.environ["REBAR_ORG"] = saved
        sqlite_store.close_cached()


def main():
    for fn in (workspace_containment, session_capability, policy_injection,
               file_staging, org_naming, org_sharing, org_separation,
               org_learning, org_routines, org_authority, org_storage,
               org_binding, platform_admin, member_scan_paths):
        print("\n--- %s ---" % fn.__name__, flush=True)
        fn()
    print("\n%d gate(s) failed, %d residual risk(s) noted"
          % (len(FAILS), len(RISKS)))
    print("MULTIUSER-ORG-SECURITY-%s" % ("OK" if not FAILS else "FAILED"))
    import shutil
    shutil.rmtree(BASE, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
