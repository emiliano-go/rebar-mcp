"""Small shared lexicons for the tool layer.

The docs reader, the multisource scanner, the relation normaliser and the
number-word parsers each used to spell their own copy of the same list. One
copy here is what keeps a format or a synonym from being added on one side
only. This module imports nothing from the engine: it is data.
"""

#: Formats the docs reader accepts as prose or records.
DOC_EXT = {".md", ".txt", ".rst", ".csv", ".json"}

#: Formats the multisource scanner walks: everything docs reads plus data
#: files (a scan that cannot open what the reader can is a silent gap).
SCAN_EXT = DOC_EXT | {".markdown", ".pdf", ".db", ".sqlite", ".sqlite3"}

#: Relation words in a table or fact, folded to the one edge name stored.
RELATION_CANONICAL = {
    "provider": "provider", "vendor": "provider", "supplier": "provider",
    "seller": "provider", "parent": "parent", "owner": "parent",
}

#: Number words a count can be written with, and the alternation the
#: parsers build their patterns from. Order is match-significant.
NUMBER_WORD_VALUES = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6,
    "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}
NUMBER_WORD_ALT = "|".join(NUMBER_WORD_VALUES)
