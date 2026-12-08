"""What a tool declares it may do, and that the policy holds it to that.

The claim under test is not that a manifest exists. It is that the engine
refuses a capability the manifest does not name: a read-only tool cannot
write, a writable tool cannot delete, and a delete cannot touch the registry.
Each gate drives the real ToolCtl through its real choke point with the real
CapabilityPolicy, so a passing run means the refusal happened in the engine
rather than in this file.

Privileges are a closed set (read, local_write, external_read, external_write,
destructive, administrative). The conservative default matters more than the
happy path: a spec that declares nothing is held to read alone, and an old
spec with no capability block at all keeps only the two things a record store
does, read and write its own archive.
"""
import copy
import json
import os
import re
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from rebartools import rebar_access, tool_ctl

DATA = "/tmp/capability_probe"
shutil.rmtree(DATA, ignore_errors=True)

fails = 0


def gate(name, ok, note=""):
    global fails
    print("%s %s%s" % ("PASS" if ok else "FAIL", name,
                       ("  [%s]" % note) if not ok and note else ""))
    if not ok:
        fails += 1


def denied(fn):
    """Run fn and report whether the access policy refused it."""
    try:
        fn()
    except rebar_access.AccessDenied as e:
        return True, str(e.note or "")
    return False, ""


bundled = json.load(open(tool_ctl.BUNDLED))
specs = {t["name"]: t for t in bundled["tools"]}

# ---------- the shipped registry declares, and says something ----------
bad = []
for name, t in specs.items():
    p = (t.get("capability") or {}).get("privileges")
    if not isinstance(p, list) or not p:
        bad.append(name)
        continue
    if any(x not in rebar_access.PRIVILEGES for x in p):
        bad.append(name)
    if len(set(p)) != len(p):
        bad.append(name)
gate("every shipped tool declares privileges from the closed set",
     not bad, ",".join(sorted(set(bad))))

mismatch = []
for name, t in specs.items():
    p = set(t["capability"]["privileges"])
    deletes = "delete" in (t.get("actions") or [])
    if deletes != ("destructive" in p):
        mismatch.append(name)
gate("delete is destructive and nothing else is", not mismatch,
     ",".join(mismatch))

man = rebar_access.manifest(specs)
gate("the manifest covers every shipped tool and marks it declared",
     len(man) == len(specs) and all(m["declared"] for m in man),
     "%d of %d" % (len(man), len(specs)))

# Finding 1A: the manifest is the contract a controller generates from, so the
# parts a generator needs are declared rather than inferred per tool.
thin = [m["tool"] for m in man
        if not m["version"] or not m["description"] or not m["keywords"]
        or not m["fields"]]
gate("every manifest row carries version, description, keywords and fields",
     not thin, ",".join(thin))

shapeless = [m["tool"] for m in man
             if m["version"] and not re.match(r"^\d+\.\d+$", m["version"])]
gate("every declared version looks like one", not shapeless,
     ",".join(shapeless))

# A spec that declares nothing still yields a row, with the gap visible rather
# than filled in with something plausible.
sparse = rebar_access.manifest({"sparse": {"name": "sparse"}})
gate("a sparse spec reports its gaps instead of inventing them",
     bool(sparse) and sparse[0]["version"] == ""
     and sparse[0]["description"] == ""
     and sparse[0]["privileges"] == ["read", "local_write"],
     sparse[:1])

# ---------- behaviour: specs that promise different things ----------
template = copy.deepcopy(specs["meetings"])


def spec(name, privileges, actions=("create", "edit", "delete", "query")):
    t = copy.deepcopy(template)
    t["name"] = name
    t["keywords"] = [name]
    t["strong_keywords"] = [name]
    t["archive"] = "archive_%s.json" % name
    t["actions"] = list(actions)
    cap = t.setdefault("capability", {})
    if privileges is None:
        cap.pop("privileges", None)
    else:
        cap["privileges"] = list(privileges)
    return t


readonly = spec("readonly", ["read"])
writer = spec("writer", ["read", "local_write"], ("create", "edit", "query"))
eraser = spec("eraser", ["read", "local_write", "destructive"])
undeclared = spec("undeclared", None, ("create", "edit", "query"))
bare = spec("bare", None, ("create", "edit", "query"))
bare.pop("capability")

reg = {"tools": [readonly, writer, eraser, undeclared, bare]}
pol = rebar_access.CapabilityPolicy()
ctl = tool_ctl.ToolCtl(user="default", data=DATA, registry=reg, policy=pol)

VALUE = {"money": 25, "number": 2, "date": "2026-12-09", "time": "15:00",
         "person": "Ana", "place": "Rome", "boolean": True, "value": "probe",
         "source": "user"}


def make(tool):
    name, typ = next(iter(ctl.tools[tool]["fields"].items()))
    return ctl.do_create(tool, {name: VALUE.get(typ, "probe")})


ok, note = denied(lambda: make("readonly"))
gate("a tool that declares only reads cannot write", ok, note)
gate("the refusal names the capability it wanted", "local_write" in note, note)

allowed, _ = pol.allowed("default", {"kind": "tool", "tool": "readonly",
                                     "action": "query", "spec": readonly})
gate("reading needs nothing but read", allowed is True)

ok, note = denied(lambda: make("writer"))
gate("a tool that declares local_write can write", not ok, note)
gate("the write landed", len(ctl._load("writer")) == 1)

rec = ctl._load("writer")[0]
ok, note = denied(lambda: ctl.do_delete("writer", rec))
gate("a writable tool cannot delete without declaring destructive", ok, note)

make("eraser")
ok = ctl.do_delete("eraser", ctl._load("eraser")[0])
gate("a tool that declares destructive can delete", ok is True)

ok, note = denied(lambda: make("undeclared"))
gate("a capability block without a privileges list keeps no writes", ok, note)

ok, note = denied(lambda: make("bare"))
gate("an old spec with no capability block still writes its own archive",
     not ok, note)
ok, note = denied(lambda: ctl.do_delete("bare", ctl._load("bare")[0]))
gate("...but still cannot delete", ok, note)

ok, note = denied(lambda: ctl._authorize("notes", "register_tool",
                                        kind="admin"))
gate("touching the registry needs administrative", ok, note)

rules = rebar_access.RulePolicy({"*": {"deny": ["eraser:*"]}})
narrowed = rebar_access.CapabilityPolicy(inner=rules)
allowed, note = narrowed.allowed("default", {"kind": "tool", "tool": "eraser",
                                            "action": "delete", "spec": eraser})
gate("a harness deny wins over a declared capability",
     allowed is False and "denies" in note, note)

# ---------- the built-in surfaces declare too ----------
#
# Found on the served organ 08/12/26: "forget the documents" answered
# access_denied while ingesting and answering worked. Every docs request
# arrived with no spec, so CapabilityPolicy fell back to the record-store
# default, which holds read and local_write and no destructive. The refusal
# was correct for what the policy had been told. The surface now declares, and
# both halves are held here: the declaration exists, and the same action is
# still refused without it.
docs = tool_ctl.BUILTIN_SPECS["docs"]
web = tool_ctl.BUILTIN_SPECS["web"]

gate("the archive declares the privilege it needs to forget",
     set(rebar_access.declared_privileges(docs))
     >= {"read", "local_write", "destructive"},
     str(rebar_access.declared_privileges(docs)))
gate("the built-in surfaces declare privileges from the closed set",
     all(p in rebar_access.PRIVILEGES
         for s in (docs, web) for p in s["capability"]["privileges"]),
     str([docs["capability"]["privileges"], web["capability"]["privileges"]]))

allowed, note = pol.allowed("default", {"kind": "docs", "tool": "docs",
                                        "action": "forget", "mutation": True,
                                        "spec": docs})
gate("the archive may forget its own documents", allowed is True, note)

allowed, note = pol.allowed("default", {"kind": "docs", "tool": "docs",
                                        "action": "forget", "mutation": True})
gate("...and is refused without the declaration, which was the defect",
     allowed is False and "destructive" in note, note)

allowed, note = pol.allowed("default", {"kind": "docs", "tool": "docs",
                                        "action": "ingest", "mutation": True,
                                        "spec": docs})
gate("ingesting needs only a write and was never the problem",
     allowed is True, note)

rows = {r["tool"]: r for r in ctl.capabilities()}
gate("the manifest names the archive and what it may do",
     "docs" in rows and "destructive" in rows["docs"]["privileges"],
     sorted(rows).__str__()[:120])
gate("the manifest names the one network call", "web" in rows)
gate("the manifest still covers every installed tool",
     all(n in rows for n in ctl.tools))

print("\n%d gate(s) failed" % fails)
print("CAPABILITY-DONE" if not fails else "CAPABILITY-FAILED")
sys.exit(1 if fails else 0)
