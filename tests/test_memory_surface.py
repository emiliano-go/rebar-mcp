"""What the model remembers is inspectable, and the four systems share one name.

The claim under test is not that an endpoint returns JSON. It is that a person
can see everything the model kept, sorted into the system it came from, with the
files it rests on, and that the four writers agree on one tag spelling so the
sorting is a fact rather than a guess. Every gate here runs through the real
functions the HTTP handler calls, against a real totem store in a scratch
directory, written by the real mirror and the real label settling.

Two things this deliberately does not do: it never touches the owner's store,
because REBAR_TOTEM_PROJECT is redirected before the first client is built, and
it never claims an empty answer means an empty memory, because the mirror being
off and the person having taught nothing are different answers.
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "..", "rebar",
                                "tool_system"))

DATA = tempfile.mkdtemp(prefix="memory_surface_data_")
STORE = tempfile.mkdtemp(prefix="memory_surface_store_")
os.environ["REBAR_TOTEM"] = "1"
os.environ["REBAR_TOTEM_PROJECT"] = STORE

from rebartools import tool_ctl  # noqa: E402
import rebar_api  # noqa: E402
from totem_client import TotemClient  # noqa: E402

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:200]))
    if not cond:
        fails += 1


def as_ctl(client):
    """Stand in for the organ's ctl() so the payload reads a scratch store."""

    class _Ctl:
        user = "probe"

        def _totem(self):
            return client

    return lambda: _Ctl()


client = TotemClient(project=STORE)
rebar_api.ctl = as_ctl(client)

# Written by the writers themselves, not by hand, because the tags are the
# thing under test.
ctl = tool_ctl.ToolCtl(user="probe", data=DATA)
taught = ctl.handle("Remember that my wifi is net5")
gate("a taught fact is written at all", taught.get("status") == "done",
     taught.get("status"))
ctl._label_settle("olive oil", "separate")

stored = client.memory_search(query="", tags=["rebar"], limit=20) or []
tags_of = {str(i.get("title", "")): [str(t) for t in (i.get("tags") or [])]
           for i in stored}
fact_tags = [t for title, t in tags_of.items() if "fact" in t]
proc_tags = [t for title, t in tags_of.items() if "procedure" in t]
gate("the factual writer names its system", fact_tags and all(
    "memory:factual" in t for t in fact_tags), fact_tags)
gate("the procedural writer names its system", proc_tags and all(
    "memory:procedural" in t for t in proc_tags), proc_tags)

payload = rebar_api._memory_payload()
gate("the payload says which store it read", payload["store"] == STORE,
     payload["store"])
gate("a taught fact is counted as factual",
     payload["classes"]["factual"] == 1, payload["classes"])
gate("a settled rule is counted as procedural",
     payload["classes"]["procedural"] == 1, payload["classes"])
gate("every item says its class and its claim",
     all(i["class"] and i["title"] is not None for i in payload["items"]),
     [(i["class"], i["title"]) for i in payload["items"]])
gate("the total is what was actually listed",
     payload["total"] == len(payload["items"]) == 2, payload["total"])
gate("nothing is invented for a system with no items",
     payload["classes"]["episodic"] == 0 and payload["classes"]["documentary"] == 0,
     payload["classes"])

export = rebar_api._memory_export()
gate("an export names its format", export["format"] == "rebar.memory/v1",
     export["format"])
gate("an export is timestamped", bool(export["exportedAt"]), export["exportedAt"])
gate("an export carries every item, not a page of them",
     export["count"] == payload["total"], export["count"])
gate("an export can be kept as plain json",
     isinstance(json.loads(json.dumps(export)), dict))

# Written before the writers agreed, so the reader has to understand both
# spellings; this is the only reason the tag names are checked twice.
client.memory_create("observation", "old style fact",
                     "written before the four writers agreed on a tag",
                     ["rebar", "fact", "user:probe"],
                     metadata={"observation": "legacy probe"},
                     asserted_by="user")
payload = rebar_api._memory_payload()
gate("an item written before the agreement is still sorted",
     payload["classes"]["factual"] == 2, payload["classes"])


class _OffCtl:
    user = "probe"

    def _totem(self):
        return None


rebar_api.ctl = lambda: _OffCtl()
off = rebar_api._memory_payload()
gate("with the mirror off it says so rather than claiming an empty memory",
     bool(off["error"]) and off["total"] == 0, off["error"])
gate("and the error names the mirror, not the person",
     "mirror" in str(off["error"]), off["error"])

print("%d gate(s) failed" % fails)
print("MEMORY-SURFACE-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
