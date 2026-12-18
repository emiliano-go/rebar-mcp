#!/usr/bin/env python3
"""Unit tests for the structured-list reader.

Run: python3 tests/test_item_list.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from tools import item_list  # noqa: E402

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-58s %s %s" % (name, "PASS" if cond else "FAIL",
                          "" if cond else str(detail)[:160]))
    if not cond:
        FAIL += 1


# The example from the request: a header and three marker lines, one of
# which is only a separator.
plan = item_list.parse(
    "add these notes to Pablo:\n- call him back\n- ---\n- send invoice")
gate("example: target read from the header", plan["target"] == "Pablo",
     plan["target"])
gate("example: two real items",
     [one["text"] for one in plan["items"]] == ["call him back",
                                               "send invoice"],
     plan["items"])
gate("example: separator rejected, not stored",
     [(r["text"], r["reason"]) for r in plan["rejected"]]
     == [("---", "separator")], plan["rejected"])
gate("example: every item inherits the target",
     all(one["target"] == "Pablo" for one in plan["items"]), plan["items"])

# Bullets, numbers, checklists and quoted headers.
plan = item_list.parse('"remember for Pablo:"\n* one\n1. two\n3) three')
gate("mixed markers all become items",
     [one["text"] for one in plan["items"]] == ["one", "two", "three"],
     plan["items"])
gate("quoted header is unwrapped", plan["target"] == "Pablo", plan["target"])
gate("numbered markers stripped",
     all(not one["text"][:1].isdigit() for one in plan["items"]),
     plan["items"])

plan = item_list.parse("todo for Pablo:\n- [ ] open\n- [x] closed")
gate("checklist box stripped",
     [one["text"] for one in plan["items"]] == ["open", "closed"],
     plan["items"])
gate("checklist state kept",
     [one["checked"] for one in plan["items"]] == [False, True],
     plan["items"])

# Indented continuation keeps line breaks and a nested minus.
plan = item_list.parse(
    "- first line\n  second line\n    - nested minus\n- next")
gate("continuation kept with its line breaks",
     plan["items"][0]["text"] == "first line\nsecond line\n  - nested minus",
     plan["items"][0]["text"])
gate("nested marker is not a second item", len(plan["items"]) == 2,
     plan["items"])

# Multi-target sections.
plan = item_list.parse("notes:\nPablo:\n- call\nLucia:\n- email")
gate("multi-target: one item per section target",
     [(one["target"], one["text"]) for one in plan["items"]]
     == [("Pablo", "call"), ("Lucia", "email")], plan["items"])

# Malformed shapes.
plan = item_list.parse("add these notes to Pablo:\n- \n- ....\n- ---")
gate("empty and separator-only lines rejected",
     [one["text"] for one in plan["items"]] == ["...."]
     and len(plan["rejected"]) == 2, plan)
plan = item_list.parse("add these notes to Pablo:\n---\n___")
gate("a list of separators has no items", not plan["items"], plan["items"])

# Dedupe is per target: the same note to two people is two notes.
plan = item_list.parse("- call\n- CALL\n- call")
gate("duplicates dropped, first kept",
     [one["text"] for one in plan["items"]] == ["call"]
     and len(plan["duplicates"]) == 2, plan)
plan = item_list.parse("Pablo:\n- call\nLucia:\n- call")
gate("same text for different targets is kept",
     len(plan["items"]) == 2, plan["items"])

# A hyphen that is a sign or part of a word is not a marker.
plan = item_list.parse("- -5 degrees\n- well-known thing")
gate("a signed number is not a marker",
     plan["items"][0]["text"] == "-5 degrees", plan["items"])
gate("a hyphen inside a word is kept",
     plan["items"][1]["text"] == "well-known thing", plan["items"])

print("ITEM-LIST-%s" % ("OK" if not FAIL else "FAILED"))
sys.exit(1 if FAIL else 0)
