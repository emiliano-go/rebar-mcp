"""A document this install read can answer a question about itself.

Documentary memory has held one memory per declared section since the ingest writer
landed, with the file, the section path and the byte range on it, and no question had
ever reached it: the manual's own subject abstained as if the manual were absent. The
reader is strict - every content word of the question must appear in the section - so
a question that mixes two documents' vocabulary is refused here rather than answered
from whichever ranked highest, which is a wrong answer wearing a citation.
"""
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
    store = tempfile.mkdtemp(prefix="docans_store_")
    os.environ["REBAR_TOTEM"] = "1"
    os.environ["REBAR_TOTEM_PROJECT"] = store
    client = TotemClient(project=store)
    ctl = tool_ctl.ToolCtl(user="probe",
                           data=tempfile.mkdtemp(prefix="docans_data_"))
    ctl._totem = lambda: client
    return ctl, client


TIDES = ("Harbour notes > Tides. The tidal range at the north quay is eleven feet, "
         "measured against the ordnance datum in 1998.")
BAKE = ("Kitchen handbook > Bread. Prove the dough for ninety minutes at "
        "twenty-two degrees before shaping it.")

ctl, client = scratch()
for title, body, name, span in (
        ("Harbour notes > Tides", TIDES, "harbour.md", [1024, 2048]),
        ("Kitchen handbook > Bread", BAKE, "kitchen.md", [64, 512])):
    client.memory_create(
        "observation", title, body,
        ["rebar", "memory:documentary", "doc:" + name, "section:" + title.split(" > ")[-1].lower()],
        metadata={"rebar": True, "rebar_user": "probe", "kind": "documentary",
                  "file": name, "section": title, "anchor": span,
                  "chars": len(body),
                  "observation": "a section of a document the owner ingested, "
                                 "kept with the file and the byte range it came "
                                 "from"},
        asserted_by="runtime")

# 1. the question the document answers, asked the ordinary way
got = ctl.handle("what is the tidal range at the north quay")
gate("a document's own subject answers through the normal answer path",
     got.get("status") == "done" and "eleven feet" in str(got.get("answer") or ""),
     (got.get("status"), got.get("reason")))
ev = (got.get("evidence") or [{}])[0]
gate("and the answer carries where it came from, not just the words",
     ev.get("file") == "harbour.md" and ev.get("anchor") == [1024, 2048]
     and ev.get("section") == "Harbour notes > Tides",
     ev)
gate("with a digest, so the claim can be re-read rather than trusted",
     len(str(ev.get("digest") or "")) == 40, ev.get("digest"))
gate("and it says it was stored rather than inferred",
     ev.get("verified") == "stored" and ev.get("asserted_by") == "runtime", ev)

# 2. the second document answers its own question
bake = ctl.handle("prove the dough for how many minutes")
gate("a second document answers a question phrased in its own words",
     bake.get("status") == "done" and "ninety minutes" in str(bake.get("answer") or ""),
     (bake.get("status"), str(bake.get("answer"))[:60]))

# The boundary, stated rather than hidden: this is a vocabulary match, not
# comprehension. A paraphrase that shares no content word with the section is
# declined, and that is the same rule that keeps it from answering a question the
# document does not cover.
para = ctl.handle("how long do i prove the dough")
gate("and declines a paraphrase sharing no content word with it",
     para.get("status") == "abstain", (para.get("status"), para.get("reason")))

# 3. the refusals, which are the point
south = ctl.handle("what is the tidal range at the south quay")
gate("a question naming a place no document mentions is refused, not answered",
     south.get("status") == "abstain" and south.get("reason") == "no_tool",
     (south.get("status"), south.get("reason")))
wifi = ctl.handle("what is the wifi password")
gate("and an unrelated question is refused rather than given the nearest section",
     wifi.get("status") == "abstain", (wifi.get("status"), wifi.get("reason")))
one = ctl.handle("tides")
gate("a one-word question is not enough to reach a section",
     one.get("status") == "abstain", (one.get("status"), one.get("reason")))
empty, _ = scratch()
nothing = empty.handle("what is the tidal range at the north quay")
gate("an install with no documents read refuses the same question",
     nothing.get("status") == "abstain", (nothing.get("status"), nothing.get("reason")))

print("DOCUMENTARY-ANSWER-DONE fails=%d" % fails)
sys.exit(0 if fails == 0 else 1)

