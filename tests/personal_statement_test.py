"""A thing stated plainly is kept, and a sentence never leaves for the web.

The claim is not that a new pattern exists. It is that telling the machine
something about your own world is enough, without the word "remember", and that
a sentence nothing could place is never transmitted to a search engine to be
answered with strangers' words. Both halves are gates here: what is kept, what
is refused, and what is left alone.

A credential in this shape is refused rather than kept, because the product says
it does not store secrets and that promise should be true of "my locker code is
4417" as much as of "my password is hunter2". A postal code is not a credential,
so the refusal has to be narrow enough to leave it storable.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

DATA = tempfile.mkdtemp(prefix="statement_data_")
os.environ["REBAR_TOTEM"] = "0"

from rebartools import tool_ctl  # noqa: E402

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:220]))
    if not cond:
        fails += 1


ctl = tool_ctl.ToolCtl(user="probe", data=DATA)

kept = ctl.handle("my bike is blue")
gate("a plainly stated fact is kept without a cue",
     kept.get("status") == "done" and kept.get("tool") == "facts", kept)
record = kept.get("record") or {}
gate("and it is kept as the topic and the value it names",
     (record.get("title"), record.get("value")) == ("bike", "blue"), record)

back = ctl.handle("what is my bike")
gate("the same thing can be asked back", back.get("status") == "done",
     back)
gate("and the answer is the value that was stated",
     "blue" in str(back.get("reply") or back.get("records") or ""),
     back.get("reply") or str(back.get("records"))[:120])

secret = ctl.handle("my locker code is 4417")
gate("a credential stated plainly is refused as a secret",
     secret.get("status") == "abstain"
     and secret.get("reason") == "secret_refused", secret)
gate("and the refusal says nothing was saved",
     "nothing was saved" in (secret.get("note") or ""), secret.get("note"))

cued = ctl.handle("remember that my door code is 9911")
gate("the cue does not make a credential storable either",
     cued.get("reason") == "secret_refused", cued)

postal = ctl.handle("my postal code is 11000")
gate("a postal code is not a credential and is kept",
     postal.get("status") == "done"
     and (postal.get("record") or {}).get("value") == "11000", postal)

claimed = ctl.handle("my meeting is at 3pm")
gate("a statement another store owns is left to that store",
     claimed.get("tool") == "meetings", claimed)

junk = ctl.handle("my god it's hot")
gate("words that are neither a fact nor a question are not kept",
     junk.get("status") == "abstain" and junk.get("tool") is None, junk)

asking = ctl.handle("what is my bike?")
gate("a question is not read as a statement",
     ctl._personal_statement("what is my bike?") is None, asking.get("status"))

loud = ctl.handle("My Bike is Blue")
gate("case does not change what is kept",
     loud.get("status") == "done"
     and (loud.get("record") or {}).get("title") == "bike", loud)

# The harm this closes: with the automatic web fallback switched on, a sentence
# stated about the owner's world must not be looked up. The searcher is stubbed
# so the gate can see the call it forbids, and a control sentence proves the
# guard is narrow rather than a blanket refusal to search anything.
calls = []


def _no_search(q, resort=False):
    calls.append(q)
    return {"status": "done", "tool": "web", "action": "query",
            "reply": "stub answer"}


ctl2 = tool_ctl.ToolCtl(user="probe", data=DATA)
ctl2._auto_web = True
ctl2._web_lookup = _no_search
ctl2.handle("my bike is blue")
gate("a stated fact is never sent to the web", calls == [], calls)
before = len(calls)
ctl2.handle("who painted the ceiling of the sistine chapel")
gate("control: an unplaceable question still may be searched",
     len(calls) > before, calls)

print("STATEMENT-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
