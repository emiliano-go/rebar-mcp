"""A thing stated plainly is kept, and a sentence never leaves for the web.

The claim is not that a new pattern exists. It is that telling the machine
something about your own world is enough, without the word "remember", and that
a sentence nothing could place is never transmitted to a search engine to be
answered with strangers' words. Both halves are gates here: what is kept, what
is refused, and what is left alone.

That promise holds in the language the person asks in. That it did not was found
on 08/12/26: a Spanish question carries its "I" inside the verb, so a guard
looking for "my" saw nothing personal in "cuanto gaste en total" and the
question went out for a web answer. The gates now hold both languages, and hold
a general question in each of them open, because a guard that refuses to search
anything is not the same guard as one that refuses to search you.

A possessive with no question word is the other half of that: "mis gastos de
este mes" asks for a record without asking a question, and it went to the search
engine while a how-to that merely mentions a bike was refused. Both are gated,
because a guard that reads the possessive but not the shape is wrong in both
directions at once.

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

# The same promise in the language the person asks in. Spanish carries its "I"
# inside the verb, so a guard that looks for "my" saw nothing personal in
# "cuanto gaste en total" and the question left for the search engine, which
# answered it with strangers' words about metabolic rate. Both halves of the test
# are needed, so a general Spanish question is still searched.
before = len(calls)
sp = ctl2.handle("cuanto gaste en total")
gate("a Spanish question about the owner's own records is not searched",
     len(calls) == before and sp.get("status") == "abstain",
     (calls[before:], sp))
gate("and it says why it was not looked up",
     "web" in str(sp.get("note") or ""), sp.get("note"))

before = len(calls)
acc = ctl2.handle("\u00bfCu\u00e1nto gast\u00e9 en total?")
gate("the accented spelling is the same question",
     len(calls) == before and acc.get("status") == "abstain",
     (calls[before:], acc))

before = len(calls)
mine = ctl2.handle("cual es el nombre de mi veterinario")
gate("a Spanish possessive marks the same thing",
     len(calls) == before and mine.get("status") == "abstain",
     (calls[before:], mine))

before = len(calls)
ctl2.handle("quien pinto el techo de la capilla sixtina")
gate("control: a general Spanish question is still searched",
     len(calls) > before, calls[before:])

# A possessive with no question word is a lookup written as a noun phrase, and
# it is the shape a person actually reaches for when they are not phrasing a
# question. These four went to the search engine until 08/12/26.
for phrase in ("mis gastos de este mes", "mi lista de compras",
               "mi documento de identidad", "muestrame mis gastos"):
    before = len(calls)
    out = ctl2.handle(phrase)
    gate("a Spanish lookup written as a phrase is not searched: %s" % phrase,
         len(calls) == before and out.get("status") == "abstain",
         (calls[before:], out.get("status"), out.get("reason")))

before = len(calls)
howto = ctl2.handle("como arreglo la cadena de mi bicicleta")
gate("control: a Spanish how-to with a possessive is still searched",
     len(calls) > before, (calls[before:], howto.get("status")))

print("STATEMENT-%s" % ("OK" if fails == 0 else "FAILED"))
sys.exit(1 if fails else 0)
