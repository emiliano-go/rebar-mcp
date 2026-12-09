
"""A correction replaces a value without leaving both values true.

The store keeps windows, so a replaced value stops being current where its
successor starts rather than being deleted. That only holds if the successor
knows when it began and the predecessor's window can be closed there, and both
of those failed for the most ordinary correction there is: restating a fact.

A restated subject takes the fold path, which used to copy the new value and
nothing else, so the successor inherited the replaced value's start date, opened
in the same year, and left the store unable to close the older window before the
newer one opened. Every dated restatement therefore produced two true values for
the years between them. This suite holds the arithmetic from the outside, through
the real tools and a real store.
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
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:180]))
    if not cond:
        fails += 1


def scratch():
    """A tool and a real store, both in scratch directories."""
    store = tempfile.mkdtemp(prefix="fact_window_store_")
    os.environ["REBAR_TOTEM"] = "1"
    os.environ["REBAR_TOTEM_PROJECT"] = store
    client = TotemClient(project=store)
    ctl = tool_ctl.ToolCtl(user="probe", data=tempfile.mkdtemp(prefix="fact_window_data_"))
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


# 1. a correction that names a date opens where it says, not where the old one opened
ctl, client = scratch()
ctl.handle("Remember that my home town is montevideo since 2019")
rec = ctl.handle("My home town is salto since 2022").get("record") or {}
gate("a restated fact carries the date its own sentence named",
     str(rec.get("stated_since", "")).startswith("2022-01-01"),
     rec.get("stated_since"))
gate("and the value it replaced carries the year the old one began",
     ((rec.get("was") or [{}])[-1].get("since") or "").startswith("2019-01-01"),
     (rec.get("was") or [{}])[-1])

rows = facts(client)
current = [r for r in rows if r.get("validTo") is None]
replaced = [r for r in rows if r.get("validTo") is not None]
gate("the store holds the new value and keeps the old one",
     len(current) == 1 and len(replaced) == 1,
     [(str(r.get("statement"))[:18], r.get("validFrom"), r.get("validTo")) for r in rows])
if len(current) == 1 and len(replaced) == 1:
    opens = instant(current[0].get("validFrom"))
    closes = instant(replaced[0].get("validTo"))
    gate("the new value is current and opens in 2022",
         opens is not None and opens.year == 2022, current[0].get("validFrom"))
    gate("the replaced value stops exactly where the new one starts, so neither "
         "year between holds both", opens is not None and closes is not None
         and opens == closes, (closes, opens))
    gate("and it is not closed today, which would leave both true until now",
         closes is not None and closes.year == 2022, closes)

# 2. a correction that names no date begins now rather than inheriting the old year
ctl, client = scratch()
ctl.handle("Remember that my home town is montevideo since 2019")
rec = ctl.handle("My home town is salto").get("record") or {}
gate("a restatement with no date drops the replaced value's date",
     not rec.get("stated_since"), rec.get("stated_since"))
rows = facts(client)
current = [r for r in rows if r.get("validTo") is None]
replaced = [r for r in rows if r.get("validTo") is not None]
if len(current) == 1 and len(replaced) == 1:
    opens = instant(current[0].get("validFrom"))
    closes = instant(replaced[0].get("validTo"))
    gate("so the undated value opens now and the replaced window meets it",
         opens is not None and closes is not None and opens == closes,
         (closes, opens))
    gate("which is today, not 2019",
         opens is not None and opens.year >= 2026, opens)
else:
    gate("so the undated value opens now and the replaced window meets it", False, rows)

# 3. saying the same thing twice is not a correction and grows no history
ctl, client = scratch()
ctl.handle("Remember that my home town is montevideo since 2019")
before = len(facts(client))
rec = ctl.handle("My home town is montevideo since 2019").get("record") or {}
gate("restating the value already held adds no history row",
     not (rec.get("was") or []) and len(facts(client)) == before,
     (rec.get("was"), len(facts(client)), before))

print("FACT-WINDOW-DONE fails=%d" % fails)
sys.exit(0 if fails == 0 else 1)

