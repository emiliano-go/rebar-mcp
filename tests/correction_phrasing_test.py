"""A correction phrased the way a person corrects is still a correction.

"No, my home town is salto since 2022" is the most ordinary correction there
is, and it used to be dropped. The doorman routed the sentence to exactly the
right store and then found no action in it, because the shape that turns a
plainly stated fact into something to keep is anchored at the possessive: the
marker in front of it was the whole difference between a value that replaces the
old one and a sentence that did nothing at all. The person did the correcting
right and was told nothing.

These gates hold both halves. Only the marker goes, and only when something is
behind it - a bare "no" is a decline, "no thanks" is neither, and "no milk in the
fridge" is a determiner rather than a correction. And a correction that lands
keeps its own date: the sentence decides when the new value began, and the
replaced value stops exactly there.
"""
import datetime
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
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:170]))
    if not cond:
        fails += 1


def scratch():
    store = tempfile.mkdtemp(prefix="corr_store_")
    os.environ["REBAR_TOTEM"] = "1"
    os.environ["REBAR_TOTEM_PROJECT"] = store
    client = TotemClient(project=store)
    ctl = tool_ctl.ToolCtl(user="probe",
                           data=tempfile.mkdtemp(prefix="corr_data_"))
    ctl._totem = lambda: client
    return ctl, client


def instant(text):
    if not text:
        return None
    got = datetime.datetime.fromisoformat(str(text))
    return got if got.tzinfo else got.astimezone()


def facts(client):
    return client.memory_search(query="", tags=["rebar", "memory:factual"],
                                limit=20, include_expired=True,
                                include_stale=True) or []


# 1. the marker goes, and nothing else does
strip = tool_ctl.corrected_statement
gate("a 'no,' before a statement is not part of the statement",
     strip("No, my home town is salto") == "my home town is salto", strip("No, my home town is salto"))
gate("nor is a 'nope,' or an 'actually'",
     strip("nope, the gate is 1234") == "the gate is 1234"
     and strip("actually the gate is 1234") == "the gate is 1234"
     and strip("actually, the gate is 1234") == "the gate is 1234")
gate("nor a 'correction:' or a 'sorry,'",
     strip("correction: my gate is 9") == "my gate is 9"
     and strip("sorry, my gate is 9") == "my gate is 9")
gate("a bare refusal is left alone, because it is not a statement",
     strip("no") == "no", strip("no"))
gate("a marker with one word behind it is left alone",
     strip("no thanks") == "no thanks", strip("no thanks"))
gate("and a determiner is not a marker at all",
     strip("no milk in the fridge") == "no milk in the fridge",
     strip("no milk in the fridge"))
gate("a sentence with no marker is untouched",
     strip("my home town is salto") == "my home town is salto")
gate("a correction that names a request keeps the request",
     strip("no, add milk to my shopping list") == "add milk to my shopping list")

# 2. a dated correction lands and replaces, with the date it named
ctl, client = scratch()
ctl.handle("Remember that my home town is montevideo since 2019")
got = ctl.handle("No, my home town is salto since 2022")
rec = got.get("record") or {}
gate("a correction phrased as one now lands", got.get("status") == "done",
     (got.get("status"), got.get("reason")))
gate("and carries the value it corrected", rec.get("value") == "salto",
     rec.get("value"))
gate("dated by its own sentence, not the one it replaced",
     str(rec.get("stated_since", "")).startswith("2022-01-01"),
     rec.get("stated_since"))
rows = facts(client)
current = [r for r in rows if r.get("validTo") is None]
replaced = [r for r in rows if r.get("validTo") is not None]
gate("the store holds one current value and keeps the other",
     len(current) == 1 and len(replaced) == 1,
     [(r.get("validFrom"), r.get("validTo")) for r in rows])
if len(current) == 1 and len(replaced) == 1:
    opens = instant(current[0].get("validFrom"))
    closes = instant(replaced[0].get("validTo"))
    gate("which opens in 2022 and meets the window it replaced",
         opens is not None and opens == closes and opens.year == 2022,
         (closes, opens))

# 3. an undated correction begins now rather than inheriting the old year
ctl, client = scratch()
ctl.handle("Remember that my home town is montevideo since 2019")
got = ctl.handle("nope, my home town is salto")
rec = got.get("record") or {}
gate("an undated correction lands too", got.get("status") == "done",
     got.get("status"))
gate("and carries no date it was never given",
     not rec.get("stated_since"), rec.get("stated_since"))
rows = facts(client)
current = [r for r in rows if r.get("validTo") is None]
replaced = [r for r in rows if r.get("validTo") is not None]
if len(current) == 1 and len(replaced) == 1:
    opens = instant(current[0].get("validFrom"))
    closes = instant(replaced[0].get("validTo"))
    gate("so it begins now and the replaced window meets it there",
         opens is not None and opens == closes and opens.year >= 2026,
         (closes, opens))
else:
    gate("so it begins now and the replaced window meets it there", False, rows)

# 4. the control: a determiner-led sentence is still not a correction
ctl, client = scratch()
before = len(facts(client))
got = ctl.handle("no milk in the fridge")
after = len(facts(client))
gate("a determiner-led sentence still does not become a fact",
     after == before and got.get("status") != "done",
     (got.get("status"), got.get("reason"), before, after))

print("CORRECTION-PHRASING-DONE fails=%d" % fails)
sys.exit(0 if fails == 0 else 1)
