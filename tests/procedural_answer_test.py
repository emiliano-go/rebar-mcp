
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "..", "rebar", "tool_system"))

from rebartools import tool_ctl  # noqa: E402
from totem_client import TotemClient  # noqa: E402

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:150]))
    if not cond:
        fails += 1


def scratch():
    store = tempfile.mkdtemp(prefix="procans_store_")
    os.environ["REBAR_TOTEM"] = "1"
    os.environ["REBAR_TOTEM_PROJECT"] = store
    client = TotemClient(project=store)
    ctl = tool_ctl.ToolCtl(user="probe",
                           data=tempfile.mkdtemp(prefix="procans_data_"))
    ctl._totem = lambda: client
    return ctl, client


ctl, client = scratch()
ctl._totem_note_procedure("olive oil", "separate")

got = ctl.handle("is olive oil its own line")
gate("a settled labelling rule answers the question it settles",
     got.get("status") == "done" and "own line" in str(got.get("answer") or ""),
     (got.get("status"), got.get("reason")))
ev = (got.get("evidence") or [{}])[0]
gate("and the answer says which rule it is, label and verdict",
     ev.get("label") == "olive oil" and ev.get("verdict") == "separate", ev)
gate("carrying a digest so the rule can be re-read rather than trusted",
     len(str(ev.get("digest") or "")) == 40, ev.get("digest"))

# The two refusals that keep this from being a guess. A label the store never
# learned is declined even though the rule's own words match, and a paraphrase
# sharing no content word is declined rather than reasoned about.
saffron = ctl.handle("is saffron its own line")
gate("a label the store never learned is refused, though the rule words match",
     saffron.get("status") == "abstain", (saffron.get("status"), saffron.get("reason")))
para = ctl.handle("how should olive oil be listed")
gate("and a paraphrase sharing no content word with the rule is refused",
     para.get("status") == "abstain", (para.get("status"), para.get("reason")))

# One document alongside one rule: each store answers its own question.
client.memory_create(
    "observation", "Harbour notes > Tides",
    "Harbour notes > Tides. The tidal range at the north quay is eleven feet.",
    ["rebar", "memory:documentary", "doc:harbour.md", "section:tides"],
    metadata={"rebar": True, "rebar_user": "probe", "kind": "documentary",
              "file": "harbour.md", "section": "Harbour notes > Tides",
              "anchor": [1024, 2048], "chars": 74,
              "observation": "a section of a document the owner ingested"},
    asserted_by="runtime")
doc = ctl.handle("what is the tidal range at the north quay")
gate("documentary memory still answers beside it",
     doc.get("status") == "done" and "eleven feet" in str(doc.get("answer") or ""),
     (doc.get("status"), doc.get("source")))
gate("and the source says which store answered",
     doc.get("source") == "documentary memory", doc.get("source"))

empty, _ = scratch()
nothing = empty.handle("is olive oil its own line")
gate("an install that settled no rule refuses the question",
     nothing.get("status") == "abstain", (nothing.get("status"), nothing.get("reason")))

print("PROCEDURAL-ANSWER-DONE fails=%d" % fails)
sys.exit(0 if fails == 0 else 1)

