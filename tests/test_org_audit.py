#!/usr/bin/env python3
"""Organisation audit integrity: chain, anchor, verification and retention.

Gates:
  A chain + anchor   rows are chained, the head is anchored outside the org
                     directory, and the store verifies
  B tampering        edit, delete, reorder, truncate, forged append and an
                     edited anchor are each detected
  C migration        legacy unchained rows are adopted, not discarded
  D read events      reading the audit (or activity) is itself audited
  E retention        pruning keeps a verifiable, anchored base; only an admin
                     may prune or verify
  F WORM hook        a configured external anchor receives every checkpoint

Run: python3 tests/test_org_audit.py
Needs the rebar checkout for core_py (REBAR_HOME, else sibling ../rebar).
Hermetic: temp data root under TMPDIR, no network.
"""
import json
import os
import sys
import tempfile
import types

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ["REBAR_TOTEM"] = "0"
BASE = tempfile.mkdtemp(prefix="rebar_org_audit_")

from rebar_mcp_server import org_audit  # noqa: E402
from rebar_mcp_server import orgs as orgs_mod  # noqa: E402
from rebar_mcp_server.orgs import OrgStore  # noqa: E402

FAILS = []


def gate(name, cond, detail=""):
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(detail)[:220]),
          flush=True)
    if not cond:
        FAILS.append(name)


def fresh(tag):
    root = os.path.join(BASE, tag)
    os.makedirs(root)
    store = OrgStore(root)
    org = store.create("Audit Org", "owner")["org"]["id"]
    return store, root, org


def paths(root, org):
    base = os.path.join(root, "orgs", org)
    return (os.path.join(base, "audit.jsonl"),
            os.path.join(base, "audit-base.json"),
            os.path.join(root, "audit-anchors", org + ".jsonl"))


def exercise(tag, n=3):
    store, root, org = fresh(tag)
    for i in range(n):
        store.secret_set(org, "owner", "K%d" % i, "value-%d" % i)
    return store, root, org


def test_chain_and_anchor():
    store, root, org = exercise("chain")
    audit_path, _base, anchor_path = paths(root, org)
    rows = list(reversed(store._audit_rows(org, 100)))
    gate("A every row carries a position and a hash",
         all(r.get("seq") and r.get("hash") and "prev" in r for r in rows),
         rows[:1])
    prev = org_audit.GENESIS
    ok = True
    for row in rows:
        ok = ok and row.get("prev") == prev \
            and row.get("hash") == org_audit.row_hash(prev, row)
        prev = row.get("hash")
    gate("A the chain links every row to the one before", ok)
    gate("A the anchor is outside the organisation directory",
         os.path.exists(anchor_path)
         and os.path.commonpath([os.path.abspath(anchor_path),
                                 os.path.join(root, "orgs")])
         != os.path.join(root, "orgs"), anchor_path)
    gate("A the anchor MACs verify",
         len(org_audit.Anchor(root, org).verify()) == len(rows))
    out = store.verify_audit(org, "owner")
    gate("A the store verifies the chain against its anchor",
         out.get("ok") is True and out.get("rows") == len(rows), out)
    raw = open(audit_path, encoding="utf-8").read()
    gate("A no secret value reached the audit",
         "value-0" not in raw and "value-1" not in raw)


def test_tampering():
    cases = {}

    def edit(store, root, org):
        path = paths(root, org)[0]
        lines = open(path, encoding="utf-8").read().splitlines()
        row = json.loads(lines[1])
        row["actor"] = "somebody-else"
        lines[1] = json.dumps(row, sort_keys=True)
        open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")

    def delete(store, root, org):
        path = paths(root, org)[0]
        lines = open(path, encoding="utf-8").read().splitlines()
        open(path, "w", encoding="utf-8").write(
            "\n".join(lines[:1] + lines[2:]) + "\n")

    def reorder(store, root, org):
        path = paths(root, org)[0]
        lines = open(path, encoding="utf-8").read().splitlines()
        lines[1], lines[2] = lines[2], lines[1]
        open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")

    def truncate(store, root, org):
        path = paths(root, org)[0]
        lines = open(path, encoding="utf-8").read().splitlines()
        open(path, "w", encoding="utf-8").write("\n".join(lines[:-1]) + "\n")

    def forged_append(store, root, org):
        path = paths(root, org)[0]
        lines = open(path, encoding="utf-8").read().splitlines()
        last = json.loads(lines[-1])
        row = {"ts": "2026-12-18T00:00:00Z", "event": "forged",
               "actor": "mallory", "target": None, "detail": {},
               "seq": int(last["seq"]) + 1, "prev": last["hash"]}
        row["hash"] = org_audit.row_hash(last["hash"], row)
        lines.append(json.dumps(row, sort_keys=True))
        open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")

    def edit_anchor(store, root, org):
        path = paths(root, org)[2]
        lines = open(path, encoding="utf-8").read().splitlines()
        row = json.loads(lines[-1])
        row["hash"] = "0" * 64
        lines[-1] = json.dumps(row, sort_keys=True)
        open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")

    cases = [("an edited row", edit, "audit_tampered"),
             ("a deleted row", delete, "audit_tampered"),
             ("reordered rows", reorder, "audit_tampered"),
             ("a truncated tail", truncate, "audit_tampered"),
             ("a forged append", forged_append, "audit_tampered"),
             ("an edited anchor", edit_anchor, "audit_anchor_tampered")]
    for i, (label, mutate, want) in enumerate(cases):
        store, root, org = exercise("tamper-%d" % i)
        mutate(store, root, org)
        out = store.verify_audit(org, "owner")
        gate("B %s is detected" % label,
             out.get("ok") is False and out.get("code") == want, out)


def test_migration():
    store, root, org = fresh("migration")
    audit_path = paths(root, org)[0]
    legacy = [{"ts": "2026-01-01T00:00:00Z", "event": "old.one",
               "actor": "owner", "target": None, "detail": {}},
              {"ts": "2026-01-02T00:00:00Z", "event": "old.two",
               "actor": "owner", "target": None, "detail": {}}]
    with open(audit_path, "w", encoding="utf-8") as fh:
        for row in legacy:
            fh.write(json.dumps(row) + "\n")
    # a legacy file predates anchoring; an anchor left from a later chain
    # would (correctly) make the rewritten history fail verification
    try:
        os.unlink(paths(root, org)[2])
    except OSError:
        pass
    store._audit(org, "new.event", "owner")
    rows = list(reversed(store._audit_rows(org, 10)))
    gate("C legacy rows are kept",
         [r.get("event") for r in rows[:2]] == ["old.one", "old.two"],
         [r.get("event") for r in rows])
    gate("C legacy rows were adopted into the chain",
         all(r.get("hash") for r in rows))
    gate("C the migrated chain verifies",
         store.verify_audit(org, "owner").get("ok") is True)


def test_read_events():
    store, root, org = fresh("reads")
    store.audit(org, "owner")
    events = [r.get("event") for r in store._audit_rows(org, 20)]
    gate("D reading the audit is an audit event", "audit.read" in events,
         events)
    store.activity(org, "owner")
    rows = store._audit_rows(org, 20)
    surfaces = [((r.get("detail") or {}).get("surface")) for r in rows
                if r.get("event") == "audit.read"]
    gate("D activity reads are distinguished from audit reads",
         "activity" in surfaces, surfaces)
    store.verify_audit(org, "owner")
    gate("D verifying is audited",
         "audit.verify" in [r.get("event")
                            for r in store._audit_rows(org, 20)])


def test_retention():
    store, root, org = exercise("retention")
    _audit, base_path, _anchor = paths(root, org)
    store.add_member(org, "owner", "bob", role="member")
    out = store.verify_audit(org, "bob")
    gate("E a member cannot verify the audit",
         out.get("ok") is False and out.get("code") == "forbidden", out)
    out = store.prune_audit(org, "bob", days=30)
    gate("E a member cannot prune the audit",
         out.get("ok") is False and out.get("code") == "forbidden", out)
    out = store.set_settings(org, "owner",
                             {"audit_retention_days": "not-a-number"})
    gate("E an invalid retention is refused",
         out.get("ok") is False, out)
    gate("E a retention setting is stored",
         store.set_settings(org, "owner",
                            {"audit_retention_days": 30}).get("ok") is True)
    out = store.prune_audit(org, "owner")
    gate("E nothing old is pruned", out.get("ok") is True
         and out.get("pruned") == 0, out)
    # age the whole history: rewrite the chain with old timestamps and
    # re-anchor its head (a deployment whose rows are simply old)
    audit_path = paths(root, org)[0]
    rows = org_audit._read_rows(audit_path)
    prev, aged = org_audit.GENESIS, []
    for i, row in enumerate(rows, 1):
        row = dict(row, ts="2020-01-01T00:00:00Z", seq=i, prev=prev)
        row["hash"] = org_audit.row_hash(prev, row)
        prev = row["hash"]
        aged.append(row)
    org_audit._atomic_lines(audit_path, aged)
    try:
        os.unlink(paths(root, org)[2])
    except OSError:
        pass
    org_audit.Anchor(root, org).append(len(aged), prev)
    before = len(store._audit_rows(org, 500))
    out = store.prune_audit(org, "owner")
    gate("E pruning reports its base", out.get("ok") is True
         and out.get("base_seq"), out)
    gate("E the old rows are gone", len(store._audit_rows(org, 500)) < before,
         (before, len(store._audit_rows(org, 500))))
    gate("E the retention base exists", os.path.exists(base_path))
    out = store.verify_audit(org, "owner")
    gate("E the pruned chain still verifies", out.get("ok") is True, out)
    gate("E pruning was itself audited", "audit.prune" in
         [r.get("event") for r in store._audit_rows(org, 500)])
    newest = store._audit_rows(org, 1)[0]
    gate("E the new chain is anchored again",
         org_audit.Anchor(root, org).last().get("hash")
         == newest.get("hash"), newest.get("seq"))


def test_worm_hook():
    saved = os.environ.get("REBAR_AUDIT_ANCHOR_HOOK")
    mod = types.ModuleType("phase0_fake_worm")
    seen = []
    mod.anchor = lambda checkpoint: seen.append(checkpoint)
    sys.modules["phase0_fake_worm"] = mod
    os.environ["REBAR_AUDIT_ANCHOR_HOOK"] = "phase0_fake_worm:anchor"
    try:
        store, root, org = fresh("worm")
        store.secret_set(org, "owner", "K", "v")
        gate("F every checkpoint reached the external anchor",
             len(seen) >= 2 and all(c.get("seq") and c.get("hash")
                                    for c in seen), seen[-2:])
        gate("F the chain verifies with the external anchor in place",
             store.verify_audit(org, "owner").get("ok") is True)
    finally:
        sys.modules.pop("phase0_fake_worm", None)
        if saved is None:
            os.environ.pop("REBAR_AUDIT_ANCHOR_HOOK", None)
        else:
            os.environ["REBAR_AUDIT_ANCHOR_HOOK"] = saved


def main():
    for fn in (test_chain_and_anchor, test_tampering, test_migration,
               test_read_events, test_retention, test_worm_hook):
        print("\n--- %s ---" % fn.__name__, flush=True)
        fn()
    print("\n%d gate(s) failed" % len(FAILS))
    print("ORG-AUDIT-%s" % ("OK" if not FAILS else "FAILED"))
    import shutil
    shutil.rmtree(BASE, ignore_errors=True)
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
