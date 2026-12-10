"""Generic tool layer - controller-side tool routing and execution.

TOOL CONTRACT (what a registry entry in tools_registry.json must declare;
every entry is validated at load by validate_tool() - a malformed entry
refuses to load rather than failing silently at runtime):

REQUIRED KEYS
  name         unique tool name (str)
  keywords     routing keywords: non-empty list of lowercase strings,
               matched on word boundaries against the request; tools tied
               on hit count abstain with 'tool_ambiguous'
  archive      filename of the tool's JSON record list, inside tool_data/
               (file must exist at load time)
  actions      allowed CRUD actions, a subset of create/edit/delete/query;
               a request that classifies to a disallowed action abstains
               with 'action_not_allowed'
  fields       object mapping field name -> generic TYPE, one of:
               date, time, person, place, money, number, boolean, keyword
               - at most one field of each type: queries sum the money
                 field, day-part filtering reads the time field
               - the single keyword-type field is the tool's name field and
                 MUST be called 'item' or 'title'; it is never regex-
                 extracted - creates fill it from the tool's specific nouns
                 (or '<generic noun> with <person>')
  id_prefix    record id prefix (str), unique per tool

OPTIONAL KEYS
  strong_keywords  subset of keywords, counted twice in routing
                   (tool-signature words like 'spend' break noun ties)
  hard_fields      field names where an explicit mismatch EXCLUDES a record
                   from resolution ('remove the 1:1 with Marta' must never
                   touch Ana's); must be declared fields
  confirm_create   true to put creates behind the confirmation gate
  nouns            {"specific": [...], "generic": [...]} domain nouns;
                   specific nouns identify records (matched against the
                   name field) and title new records; generic nouns alone
                   never identify a record - resolution abstains
                   'ambiguous' instead of acting

ENGINE BEHAVIOUR EVERY TOOL INHERITS
  - edits/deletes always pass a confirmation gate: handle() answers
    'pending_confirm'; any non-confirm input declines with no mutation
  - every mutation journals its before/after state (tool_data/journal_<tool>)
  - relative dates resolve against BASE_DATE; relative day parts
    (morning/afternoon/evening) filter on the time field
  - queries are read-only, list matching records, and sum the money field
  - resolution: unique match acts; ties or a margin < 2 abstain 'ambiguous'
    with the candidate list; zero matches abstain 'nonexistent'; no
    identifying field at all means 'all records' (which abstains for
    destructive actions and lists for queries)

ADDING A TOOL = one registry entry + one archive file. Zero engine changes.
"""

import contextlib
import hashlib
import json
import os
import re
import sys
import threading
import time

from . import capture
from . import db_tool
from . import jsonl
from . import rebar_access
from . import rebar_window

HERE = os.path.dirname(os.path.abspath(__file__))
class _Absent(object):
    """Stand-in for a model this build does not carry.

    Every attribute exists so no code path raises an AttributeError, every call
    answers with itself, and the object is falsy so an `if` on it simply does
    not run. That is what makes the record engine usable without the pipeline
    that used to be wired into it - the pipeline's branches go quiet instead of
    taking the whole engine down with an ImportError.
    """

    def __getattr__(self, name):
        return self

    def __call__(self, *a, **k):
        return self

    def __bool__(self):
        return False

    def __iter__(self):
        return iter(())

    def __getitem__(self, k):
        return self

    def search(self, *a, **k):
        return None

    def match(self, *a, **k):
        return None

    def group(self, *a, **k):
        return None

    def __str__(self):
        return ""


_ABSENT = _Absent()

def _model_path():
    """Where the model's own modules live, when one is installed beside us.

    This engine is standalone: records, routing, typed extraction, archives.
    The plan compiler, the document parts, the web fetcher and the intent
    decoder belong to the model that routes to the tools, not to the tools. When
    that model is present its directory joins the path, so those lazy imports
    resolve exactly as they did before the move; when it is not, the branches
    that need them go quiet instead of taking the engine down.
    """
    env = os.environ.get("REBAR_MODEL_DIR")
    if env and os.path.isdir(env):
        return env
    td = os.environ.get("REBAR_TOOL_DATA")
    if td:
        cand = os.path.dirname(os.path.abspath(td))
        if os.path.isdir(cand):
            return cand
    # a model that is running us will have its own API module on the path
    # already - that directory is the model, whatever our own location is
    for entry in sys.path:
        if entry and os.path.isfile(os.path.join(entry, "rebar_api.py")):
            return entry
    return None


_MODEL_DIR = _model_path()
if _MODEL_DIR and _MODEL_DIR not in sys.path:
    sys.path.insert(0, _MODEL_DIR)

from .paths import BUNDLED  # noqa: E402
# tests, benches and isolated deployments point the engine at another
# registry with REBAR_REGISTRY_FILE; production leaves the default and
# every mutation (register/unregister) lands in the shared file. Reads that
# want the shipped contract - a seed to copy, a fresh bench registry - name
# BUNDLED so they keep working when the live path is redirected underneath.
REG = os.environ.get("REBAR_REGISTRY_FILE") or BUNDLED
DATA = os.environ.get("REBAR_TOOL_DATA") or os.path.join(HERE, "tool_data")
# Per-thread re-entrancy counter for the cross-process turn lock (see
# ToolCtl._turn_lock): the lock is only taken at depth zero, so a turn that
# calls back into the engine cannot deadlock against itself.
_TURN_STATE = threading.local()

BASE_DATE = "2026-12-07"  # a Monday; all relative dates resolve against this
WEEK = {"monday": "2026-12-07", "tuesday": "2026-12-08",
        "wednesday": "2026-12-09", "thursday": "2026-12-10",
        "friday": "2026-12-11", "saturday": "2026-12-12",
        "sunday": "2026-12-13", "today": "2026-12-07",
        "tomorrow": "2026-12-08"}
DAY_PARTS = {"morning": ("06:00", "11:59"), "afternoon": ("12:00", "17:59"),
             "evening": ("18:00", "23:59")}

# spend/spent/paid: only the expenses registry routes on them (checked), so
# they classify as creates for expenses and never fire for another tool
CREATE_VERBS = ("schedule", "book", "add", "create", "set up", "log", "record", "remember", "file", "open", "approve", "remind", "spend", "spent", "paid", "put", "toss", "grab", "blew", "took")
EDIT_VERBS = ("move", "reschedule", "edit", "change", "push", "update", "mark", "flag")
DELETE_VERBS = ("cancel", "delete", "remove", "drop", "scratch", "forget")
QUERY_VERBS = ("what", "which", "show", "list", "when", "how much", "how many", "who")

# A counting question, a spending question, a grouping question and an extreme
# question are answered by different arithmetic over the same rows, and all of
# them arrive at the same query action, so the question has to pick. Choosing
# the aggregate by the tool meant "how many expenses do i have" reported what
# they add up to, and "how much did i spend by item" reported one total for
# every item together.
COUNT_Q = re.compile(r"\bhow many\b|\bnumber of\b|\bcount\b", re.I)
SUM_Q = re.compile(r"\bhow much\b|\btotal\b|\bspen(?:t|d|ding)?\b|\bcost\b|"
                   r"\bworth\b", re.I)
MIN_Q = re.compile(r"\bcheapest\b|\blowest\b|\bsmallest\b|\bminimum\b|\bmin\b|"
                   r"\bthe least\b|\bfewest\b", re.I)
MAX_Q = re.compile(r"\bmost expensive\b|\bhighest\b|\bbiggest\b|\blargest\b|"
                   r"\bmaximum\b|\bmax\b|\bpriciest\b|\bthe most\b", re.I)
GROUP_Q = re.compile(r"\b(?:grouped by|group by|broken down by|breakdown by|"
                     r"by|per)\s+([a-z_]+)\b", re.I)
# A comparison asks for two aggregates and one sentence cannot carry both, so
# it is refused with a reason rather than answered with the total of
# everything, which is the failure this row exists to avoid.
COMPARE_Q = re.compile(r"\bversus\b|\bvs\.?\b|\bcompared (?:to|with)\b", re.I)

# A qualifier is the thing a question narrows to: "on a submarine", "for the
# boiler". Words that only shape the request ("in total", "of everything") or
# name a time are not qualifiers, so a question asking for a plain total keeps
# working while a question asking for one thing's total is not answered with
# everything's. Dates are already consumed into fields before this matters.
QUALIFIER_Q = re.compile(
    r"\b(?:on|for|about|at|from|with|regarding|under|over|in)\s+"
    r"(?:the|a|an|my|our|any|some|this|that)?\s*"
    r"([a-z][a-z']{2,30})", re.I)

DATE_WORDS = set(WEEK) | set(DAY_PARTS) | {
    "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december",
    "yesterday", "week", "month", "year", "day", "night", "noon",
    "weekend", "time", "now", "then"}

SHAPE_WORDS = set("""total all everything overall whole sum count number
average mean each per piece item thing rest both neither either
the a an my me i you your it its this these those there here
much many more most less least few several some any
list show tell give""".split())


def qualifier_word(text):
    """The one thing a question narrows to, when it names exactly one.

    "how much did i spend on a submarine" narrows to the submarine. Words that
    shape the request rather than name a subject are skipped, because "how much
    did i spend in total" must keep answering and it restricts on nothing.
    """
    for m in QUALIFIER_Q.finditer(text or ""):
        w = m.group(1).strip().lower()
        if w in SHAPE_WORDS or w in DATE_WORDS:
            continue
        return w
    return None


# Words people append when they mean "my facts about X" rather than naming a
# second subject of their own.
TOPIC_TAIL_WORDS = {"fact", "facts", "info", "information", "record",
                    "records", "note", "notes", "detail", "details", "value"}

# Words that begin the value rather than continue the subject. "update my wifi
# to net7" names wifi and then says what to change it to, so the phrase's subject
# is the word before "to". Reading the last word instead asked the store for a
# record titled net7, and an edit of a fact that plainly existed refused as
# nonexistent (measured wrong on 08/12/26). Locative words are deliberately not
# here: "my office kitchen on the third floor" is still about the kitchen.
POSSESSIVE_STOP_WORDS = {"to", "as", "is", "are", "was", "were", "be", "equals"}

# Words that name an aspect of a thing rather than the thing: "my sister's name"
# asks about the sister and calls the name the aspect wanted, and without the
# apostrophe the same word can sit straight after the subject ("my sister name").
# They shift the subject only when something comes before them, so "what is my
# name" still asks about a fact titled name.
ASPECT_WORDS = {"name", "number", "code", "address", "phone", "email", "date",
                "url", "id", "status", "price", "cost", "colour", "color",
                "size", "password", "pin", "title", "model", "brand",
                "version", "amount", "total", "count"}


def possessive_tail(text):
    """The subject of the "my ..." phrase, or None when there is no phrase.

    "what is my office kitchen" asks about a kitchen, so the phrase's subject is
    its last word once the words above are taken off. That word is the one that
    has to reach a stored title, which is the rule _facts_first already applies
    to what-is questions; the query path needed it too, because a topic word the
    tool declares was enough to exempt the turn and list the whole store.

    Two shapes are not "last word" and reading them that way asked the store for
    a record it never held: an apostrophe marks the owner rather than what is
    owned ("my sister's name" is about the sister), and an aspect word names the
    part of the thing wanted rather than the thing ("my plate number" is about
    the plate). Both were measured wrong on 08/12/26, when "what is my sister's
    name" refused a fact the store was holding.
    """
    m = re.search(r"\bmy\s+([^.?!,;]+)", (text or "").lower())
    if not m:
        return None
    phrase = m.group(1)
    owns = re.search(r"([a-z0-9]+)\s*['\u2019]s?\b", phrase)
    if owns:
        return owns.group(1)
    words = [w for w in re.findall(r"[a-z0-9]+", phrase)
             if w not in TOPIC_TAIL_WORDS]
    stop = [i for i, w in enumerate(words) if w in POSSESSIVE_STOP_WORDS]
    if stop:
        words = words[:stop[0]]
    if not words:
        return None
    if len(words) > 1 and words[-1] in ASPECT_WORDS:
        return words[-2]
    return words[-1]


# Words that shape a question rather than name the thing it is about. A
# question that narrows to nothing is answered over the whole archive, which is
# right only when the whole archive is what it asked for.
FUNCTION_WORDS = set("""
a an the this that these those my our your his her its their
i me we us you he she it they them
is are was were be been being am do does did done doing have has had
of in on at for about from with by to into over under between
and or but not no yes so if then than as just only also too very
how what which when where who whom whose why there here
much many more most less least few several some any all both each
again still ever never already yet now today
get got give given take taken took make made put set
need needs want wants should would could can will shall may might must
buy bought sell sold eat ate drink drank
use used spend spent spending pay paid cost costs
expense expenses record records entry entries log logs list lists
thing things item items amount amounts money price prices
left remaining total count number times time
last next previous past first biggest largest highest lowest
cheapest priciest smallest maximum minimum
""".split())

# Three questions sound alike and are not the same question: what the owner
# needs to buy (a list), what they have on hand (stock), and what they spent
# (history). A shopping list holds the first, a ledger holds the third, and
# nothing here holds the second. Answering one with another is not a wording
# mistake, so an on-hand question is refused by name and never served the
# nearest number.
ON_HAND_Q = re.compile(
    r"(?:how (?:much|many)\b[^?]{0,40}\b(?:do|does) i have"
    r"|how (?:much|many)\b[^?]{0,40}\bis left"
    r"|how (?:much|many)\b[^?]{0,40}\bare left"
    r"|what (?:do|have) i (?:got|have)(?: left| remaining| in stock"
    r"| in the \w+)?"
    r"|(?:do|have) i (?:got|have) (?:any )?[^?]{2,40} left)",
    re.I)

# the words that say which of the three a sentence is about. A purchase, a
# spend or a change is not a question about the fridge.
NOT_ON_HAND_WORDS = re.compile(
    r"\b(?:spend|spent|spending|pay|paid|cost|costs|buy|bought|purchase"
    r"|order|add|put|need|needed|should|want|delete|remove|change)\b", re.I)

NO_STOCK_ADVICE = (
    "nothing here measures what you have on hand. A shopping list records what "
    "you need to buy and expenses record what you spent, and neither is the "
    "same question as what is in the cupboard. Tell me ('remember that I have "
    "two litres of milk') and I will keep it as a dated note and read it back "
    "with that date, rather than pretend to know how much is left now; a stock "
    "system would answer for real if you point me at one.")


def asks_on_hand(text):
    """Whether a question asks what is on hand, not what to buy or what was spent.

    "how much milk do i have" and "how much milk is left" are questions about a
    fridge. A sentence carrying a purchase, a spend or a change is not one of
    these, because those words say which of the three it is about.
    """
    low = (text or "").lower()
    if not ON_HAND_Q.search(low):
        return False
    return not NOT_ON_HAND_WORDS.search(low)


def declares_stock(spec):
    """Whether a tool says it tracks what the owner has on hand.

    No tool in this registry declares it. The key exists so a stock connector
    declares itself instead of being inferred from a noun it shares with the
    shopping list, which is how "how much milk do i have" came to be answered
    with a spending total.
    """
    return bool((spec or {}).get("stock"))


# A stated amount is the one honest source of stock: the owner says what is in
# the cupboard and it is kept as a fact, with the day they said it. Nothing
# infers a level from a purchase or ages a carton, so an answer built from this
# is a reading of their note and never a measurement. A statement starts the
# sentence, because "do i have any milk" is a question and must not be filed as
# a fact about the fridge.
STOCK_STATEMENT = re.compile(
    r"\A(?:remember (?:that )?)?(?:i have|i've got|i have got|we have|"
    r"there (?:is|are))\s+(?P<rest>.+)$", re.I)

STOCK_UNITS = frozenset(
    "litre litres liter liters bottle bottles carton cartons kilo kilos kg "
    "gram grams g pack packs can cans tin tins bag bags box boxes jar jars "
    "bunch bunches pint pints cup cups pound pounds lb lbs ounce ounces oz "
    "slice slices loaf loaves tub tubs".split())

# what a value looks like when it states an amount rather than describing one
QUANTITY_RX = re.compile(
    r"\A(?:\d|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|"
    r"a|an|half|some|several|few)\b", re.I)


def stock_statement(text):
    """The thing and the amount a sentence says the owner has, if it says so.

    "remember that i have two litres of milk" gives ("milk", "two litres") and
    "there are six eggs" gives ("eggs", "six"). A sentence that states no amount
    gives None, because a level nobody stated is a level nobody knows.
    """
    low = (text or "").strip().rstrip(".!")
    m = STOCK_STATEMENT.match(low)
    if not m:
        return None
    rest = m.group("rest").strip()
    if not rest:
        return None
    if " of " in " %s " % rest:
        qty, thing = rest.split(" of ", 1)
    else:
        parts = rest.split()
        while len(parts) > 1 and parts[-1].lower() in STOCK_UNITS:
            parts.pop()
        if len(parts) < 2:
            return None
        qty, thing = " ".join(parts[:-1]), parts[-1]
    qty, thing = qty.strip(), thing.strip()
    if not qty or not thing or not QUANTITY_RX.match(qty):
        return None
    if len(thing.split()) > 3:
        return None
    return thing.lower(), qty

# every word that shapes a question rather than naming its subject, so a slip
# in one of them is still that word and not a new subject
SHAPING_WORDS = SHAPE_WORDS | DATE_WORDS | FUNCTION_WORDS


def transposed(a, b):
    """Whether two words differ only by two letters in each other's place.

    "lunhc" is "lunch" with its last two letters swapped, which a reader takes
    for the same word while a plain edit distance counts it as two edits. Two
    fingers on a keyboard landing out of order is the commonest misspelling
    there is, so a rule that calls it two slips refuses the figure the person
    was one keystroke away from asking for.
    """
    if len(a) != len(b):
        return False
    diff = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    return (len(diff) == 2 and diff[1] == diff[0] + 1
            and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])


def _slip(a, b):
    """Whether two words are one or two typos apart, which a reader tolerates.

    "meetinggs" is meetings, and a question is not about an unknown thing
    because of a doubled letter.
    """
    if a == b:
        return True
    if abs(len(a) - len(b)) > 2:
        return False
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1] <= (1 if len(b) < 6 else 2) or transposed(a, b)


def _vocabulary(spec):
    """Every word a tool says it knows: its name, nouns and keywords."""
    words = set()
    name = str((spec or {}).get("name") or "").lower()
    if name:
        words.add(name)
        words.add(name[:-1] if name.endswith("s") else name + "s")

    def walk(node):
        if isinstance(node, str):
            words.add(node.lower())
        elif isinstance(node, dict):
            for k, v in node.items():
                words.add(str(k).lower())
                walk(v)
        elif isinstance(node, (list, tuple, set)):
            for v in node:
                walk(v)

    for key in ("nouns", "keywords", "strong_keywords"):
        walk((spec or {}).get(key))
    return words


def store_forms(tool, spec):
    """The words that name a store rather than a thing it holds."""
    forms = set()
    name = str((spec or {}).get("name") or tool or "").strip().lower()
    if name:
        forms.add(name)
        forms.add(name[:-1] if name.endswith("s") else name + "s")
    forms.update(re.findall(r"[a-z]+",
                            str((spec or {}).get("label") or "").lower()))
    archive = str((spec or {}).get("archive") or "").strip().lower()
    if archive.endswith(".json"):
        forms.add(archive[:-5])
    return {f for f in forms if f}


def names_the_store(word, tool, spec):
    """Whether a word is the tool's own name rather than a thing it should hold.

    "what is on my shopping list" is not a question about an unknown subject
    called shopping: it asks for that store's own records, and the name of a
    store is not something the store has to hold a row about. It was refused as
    "nothing here is about shopping", which is the one question the store exists
    to answer.

    A keyword that names a thing inside the store is different: "coffee" in the
    ledger is a row that may or may not be there, so a figure about coffee still
    requires a coffee record before it is spoken.
    """
    word = (word or "").strip().lower()
    return bool(word) and word in store_forms(tool, spec)


def misspells_the_store(word, tool, spec):
    """Whether a word is the store's own name with a slip in it.

    "what is on my shoping list" narrows to "shoping", which is not the store's
    name, so the word became a subject the store could not find and the store
    refused the one question it exists to answer. A name typed with a doubled
    letter is still the name, and the tolerance is the one the subject reader
    already applies to "meetinggs". Reading it costs nothing to check either:
    naming the store means no row has to exist, so a wrong reading here cannot
    put a record in an answer.
    """
    w = (word or "").strip().lower()
    if not w:
        return False
    return any(f != w and _slip(w, f) for f in store_forms(tool, spec))


def slips_apart(a, b):
    """Whether two words are one slip apart: one insertion, deletion or swap.

    A ruling rather than a fuzzy score, and the caller only uses it to decide
    whether a word the store could not place is worth offering to the repairer.
    Being generous here cannot put a wrong record into an answer: it can only
    let the decoder propose, and the gates still decide.
    """
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    if not a or not b or a == b:
        return False
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(1 for x, y in zip(a, b) if x != y) == 1 or transposed(a, b)
    if len(a) > len(b):
        a, b = b, a
    i = 0
    while i < len(a) and a[i] == b[i]:
        i += 1
    return a[i:] == b[i + 1:]


def _plain(text):
    """The same letters without their accents, for matching either spelling.

    A Spanish keyboard types "cuanto gasté"; a hurried one types "cuanto gaste".
    A guard that recognises one spelling and not the other fails for exactly the
    people it exists to protect.
    """
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKD", text or "")
                   if not unicodedata.combining(c))


# A Spanish question carries its "I" in the verb or in a possessive: "cuanto
# gaste en total" has no word for "I" anywhere in it. A possessive with no
# question word is a lookup written as a noun phrase - "mis gastos de este mes",
# "mi lista de compras" - which is how a person asks for a record when they are
# not phrasing it as a question. Both name the asker's own world, which is the
# one shape the web fallback must never answer.
_ES_ASK = re.compile(r"\b(?:cuanto|cuanta|cuantos|cuantas|cuando|donde|que|"
                     r"cual|cuales|quien|quienes|como)\b")
_ES_MINE = re.compile(r"\b(?:mi|mis|mio|mia|mios|mias|nuestro|nuestra|"
                      r"nuestros|nuestras|yo|conmigo)\b")
_ES_DID = re.compile(r"\b(?:gaste|compre|pague|anote|guarde|tome|pedi|pido|"
                     r"debo|tengo|tuve|recibi|envie)\b")
# A how-to question mentions the asker's things without being about their
# records: "como arreglo la cadena de mi bicicleta" names a bike, and the answer
# to it is on the open web. English draws the same line - "how do I fix my bike
# chain" is not personal there either - so the pronoun is not the test on its own.
_ES_HOWTO = re.compile(r"^(?:como|que\s+(?:puedo|debo|hago|necesito)|"
                       r"donde\s+puedo|para\s+que)\b")


def could_be_a_slip(word, tool, spec, cands=()):
    """Whether a word the store could not place is a misspelling of its own.

    "what is on my shoping list" narrows to "shoping", which names no row and is
    not the store's name, so the turn was refused as if the subject had never
    existed. The store's name, the words it declares, and the values it already
    holds are what the person could have meant, and a word one slip from any of
    them is a misspelling rather than a subject the store is missing. Only the
    repairer can mend a misspelling, so the refusal has to be the kind of
    refusal that reaches it.
    """
    w = (word or "").strip().lower()
    if not w:
        return False
    forms = store_forms(tool, spec) | _vocabulary(spec)
    for row in cands or ():
        for key in ("item", "title", "name"):
            v = str(row.get(key) or "").strip().lower()
            if v:
                forms.update(re.findall(r"[a-z]+", v))
    return any(slips_apart(w, f) for f in forms if f)


def slip_readings(word, rows, keys=("item", "title", "name")):
    """The values a misspelled word could have been reaching for.

    "how much did i spend on taxii" names a word the store does not hold and a
    word one letter from one it does. Refusing it is honest and useless: the
    person doubled a letter, and the answer they wanted is a query away. So the
    words the records hold are put within reach of it, with the same tolerance
    the subject reader already uses for "meetinggs".

    Returning every candidate rather than the best one keeps the decision where
    it belongs: one candidate is a reading, and two are a choice this engine has
    no basis for, which is what gets refused - and the refusal names them, so a
    word it could not read still tells the person what it nearly said.
    """
    w = (word or "").strip().lower()
    if not w:
        return set()
    near = set()
    for row in rows or ():
        for key in keys:
            for piece in re.findall(r"[a-z]+",
                                    str(row.get(key) or "").strip().lower()):
                if piece != w and _slip(w, piece):
                    near.add(piece)
    return near


def subject_word(text, known):
    """The thing a question is about, when it names one this tool has not seen.

    "how much milk do i have" is about milk and has no preposition to say so.
    Nothing extracts, so the query resolves to the whole archive and the total
    of everything is spoken as the answer about milk: real rows, right
    arithmetic, a reply to a different question.

    The word cannot be a field value or a registered noun, because either would
    already have narrowed the query. So a word surviving here is a name this
    tool has never heard, and the words that shape a question rather than name a
    subject are not returned. A word one slip away from something the tool
    knows is that word: a doubled letter is a typo, not a new subject.
    """
    for tok in re.findall(r"[a-z][a-z']{2,29}", (text or "").lower()):
        if tok in SHAPING_WORDS:
            continue
        if any(_slip(tok, k) for k in SHAPING_WORDS):
            continue
        if any(_slip(tok, k) for k in known):
            continue
        return tok
    return None


ROW_NOUN_Q = re.compile(r"\b(?:which|what)\s+([a-z]{3,})\b", re.I)


def row_noun(text):
    """The kind of row a superlative question names, as in "which hive".

    "which hive gave the most honey" asks about the honey column and names the
    row by the column that identifies it: hive is what a row is, not a thing the
    archive is missing. The word is only read this way when the plan already asks
    for an extreme, because "how much did i spend on lunch" names a value to
    filter on and has to keep doing so.
    """
    m = ROW_NOUN_Q.search(text or "")
    return m.group(1).strip().lower() if m else None


def field_named(spec, word):
    """The declared field a question named, or None. Plurals are accepted."""
    fields = spec.get("fields") or {}
    word = (word or "").strip().lower()
    if word in fields:
        return word
    if word.endswith("s") and word[:-1] in fields:
        return word[:-1]
    if word + "s" in fields:
        return word + "s"
    return None


def aggregate_plan(text, spec):
    """What the question asks for, as a plan the query action can run.

    None means a plain listing. Otherwise the kind is count, sum, min, max or
    group (with the declared field it groups by), or unsupported with a reason
    and the fields that would have worked. Nothing is guessed: grouping by a
    field this tool does not hold is refused, never answered with the total of
    everything under the wrong heading.
    """
    low = text or ""
    fields = spec.get("fields") or {}
    money_f = next((f for f, ty in fields.items() if ty == "money"), None)
    if COMPARE_Q.search(low):
        return {"kind": "unsupported", "reason": "comparison",
                "note": ("I can total one thing at a time. Ask for each side "
                         "on its own and I will keep them apart.")}
    grouped = GROUP_Q.search(low)
    if grouped:
        field = field_named(spec, grouped.group(1))
        if not field:
            can = sorted(f for f, ty in fields.items() if ty != "money")
            return {"kind": "unsupported", "reason": "no_field",
                    "note": ("nothing here is kept by %s. I can group by %s."
                             % (grouped.group(1), ", ".join(can) or "nothing"))}
        if field == money_f:
            return {"kind": "unsupported", "reason": "no_field",
                    "note": ("%s is the number I add up, so I cannot also "
                             "group by it." % field)}
        show = "sum"
        if COUNT_Q.search(low) and not SUM_Q.search(low):
            show = "count"
        elif not money_f:
            show = "count"
        return {"kind": "group", "field": field, "show": show}
    if money_f and MAX_Q.search(low):
        return {"kind": "max"}
    if money_f and MIN_Q.search(low):
        return {"kind": "min"}
    if COUNT_Q.search(low):
        return {"kind": "count"}
    if money_f and SUM_Q.search(low):
        return {"kind": "sum"}
    if SUM_Q.search(low):
        # The question asks for money and this tool keeps none. A listing is
        # not an answer to "how much did i spend": it is a count of something
        # else wearing the question's clothes, and the contract already says
        # this tool offers no total. Say what it does hold instead.
        can = sorted(f for f, ty in fields.items() if ty != "money")
        return {"kind": "unsupported", "reason": "no_field",
                "note": ("nothing here is an amount, so there is no total to "
                         "give. I can count what is here, or break it down by "
                         "%s." % (", ".join(can) or "no field"))}
    return None


def group_rows(rows, field, money_f):
    """One row per distinct value of a declared field, with its arithmetic.

    The grouping is the question's, the arithmetic is the engine's, and each
    group carries the count it covered so the answer can say how many records
    sit under a total.
    """
    groups = {}
    for r in rows:
        key = str(r.get(field) or "").strip() or "(empty)"
        g = groups.setdefault(key, {"key": key, "count": 0, "sum": 0.0})
        g["count"] += 1
        if money_f:
            try:
                g["sum"] += float(r.get(money_f) or 0)
            except (TypeError, ValueError):
                pass
    out = sorted(groups.values(),
                 key=lambda g: (-(g["sum"] if money_f else g["count"]),
                                g["key"]))
    for g in out:
        g["sum"] = round(g["sum"], 2)
    return out[:12]
# a question is never a write, even when a typo breaks the query word
# ("how mch did i spend" must not create an expense from the leftover verb)
QUESTION_SHAPE = re.compile(r"^\s*(what|who|when|where|why|how|which|whose)\b|.\?\s*$",
                            re.IGNORECASE)
# phrasal guard: "put off" postpones, it never creates
PUT_OFF_RE = re.compile(r"^\s*put\s+off\b", re.IGNORECASE)
# "take milk off (of) my shopping list" is a delete in plain English
TAKE_OFF_RE = re.compile(r"^\s*take\s+(.+?)\s+off(?:\s+of)?\s+(.+)$",
                         re.IGNORECASE)
CONFIRM_WORDS = ("confirm", "yes", "yep", "do it", "go ahead")
PURE_CONFIRM = {"confirm", "yes", "yep", "do it", "go ahead", "ok", "okay"}

# ---------- plan model (compose / sustain / repair / replan) ----------
# Deterministic composition over the existing single-request pipeline: a
# compound request splits into steps, and EACH step runs through the full
# machinery (secret scan, routing, extraction, confirm gates). The plan
# layer only sequences steps and carries bindings from one step's result
# to the next step's text (pronoun substitution + date-offset arithmetic)
# - it never acts on its own, and an unresolvable reference becomes a
# specific question, never a guess.
PLAN_NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
            "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10}
PLAN_SPLIT_RE = re.compile(
    r"\s*(\.\s+|\?\s+|!\s+|,\s*then\s+|\bthen\b|\bafter that\b)\s*",
    re.I)
# conditional plan: 'if <condition>, (then) <action>' - resolved at parse,
# never deferred: the user confirms the RESOLVED plan, not a hidden branch
IF_RE = re.compile(r"^\s*if\s+(.+?),\s*(?:then\s+)?(.+)$", re.IGNORECASE)
# a conditional that FOLLOWS other clauses ('add milk, then add eggs, and if
# milk is added then log lunch'). Tested before the splitter, because a
# conditional that reaches the splitter becomes part of its neighbour's
# wording and its consequence runs unconditionally.
PLAN_IF_RES = (
    re.compile(r"^if\s+(.+?)\s+then\s+(.+)$", re.IGNORECASE | re.DOTALL),
    re.compile(r"^if\s+(.+?),\s*(?:then\s+)?(.+)$", re.IGNORECASE | re.DOTALL),
)
COND_TAIL_RE = re.compile(r"\b(?:is|are|was|were)\s+(.+)$", re.IGNORECASE)
COND_STOP = {"the", "my", "a", "an", "on", "at", "in", "to", "of", "not"}
# ';' is deliberately NOT a split marker: it is the classic injection
# delimiter and rare as a real sequencing word in chat, so a payload
# carrying one stays a single hostile request and abstains inertly
# (holes P13) instead of shape-shifting into plan steps.
PLAN_OFFSET_RE = re.compile(
    r"\b(\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+"
    r"(days?|weeks?)\s+(before|after)\s+(.+)$", re.I)
PLAN_PRONOUN_RE = re.compile(r"\b(?:that date|that day|that time|it|that)\b",
                             re.I)
PLAN_CMD = {"plan status", "whats the plan", "what is the plan",
            "status of the plan", "cancel the plan", "drop the plan",
            "skip this step", "skip the step", "skip it",
            "continue the plan", "continue", "go on with the plan"}

# ---------- tool-creation grammar (the user-facing registry API) ----------
# A user can grow the model from chat with ONE deterministic sentence shape;
# anything else falls through to normal routing. The pending confirm gate
# covers both halves: creating a tool is a mutation of the shared registry,
# removing one is too.
CREATE_TOOL_RE = re.compile(
    r"^create a tool (?:called|named)\s+(?P<name>[a-z][a-z0-9 _-]*?)\s+"
    r"with keywords\s+(?P<kws>[a-z0-9 ,'-]+?)"
    r"(?:\s+and nouns\s+(?P<nouns>[a-z0-9 ,'-]+?))?\s*\??\s*$", re.I)
REMOVE_TOOL_RE = re.compile(
    r"^(?:remove|delete|unregister)\s+the\s+(?P<name>[a-z][a-z0-9 _-]*?)\s+"
    r"tool\s*\??\s*$", re.I)

WHAT_IS_RE = re.compile(r"\bwhat(?:'s| is| are| was| were)\b", re.I)

# ---------- docs layer (durable context: answer from a folder of files) ----------
# "read the documents in <path>" ingests a folder into an archive; from then on
# every input is tried against the consumer QA model (../ingest.py +
# ../consumer_extract.py) FIRST, and its abstentions fall through to the normal
# tool pipeline with the reason kept for the final no_tool note. The model needs
# numpy+sklearn, so both imports are lazy: without an ingested archive the engine
# stays stdlib-only and every existing suite runs unchanged. The chat surface
# carries no cwd, so paths must be absolute or ~-relative.
# the model's own repository root: ingest, the docs layers and the code
# parts live there, not here
PARENT = os.path.dirname(_MODEL_DIR) if _MODEL_DIR else os.path.dirname(HERE)
DOCS_MAX_FILES = 8000
DOCS_MAX_BYTES = 200 * 1024 * 1024
DOCS_DOC_EXT = {".md", ".txt", ".rst", ".csv", ".json"}
# generated artifacts that carry no prose but poison retrieval (a mkdocs
# search index matched "what is my office" with keyword tables); the llms.txt
# convention files are compiled duplicates of the whole corpus - measured in
# dbwarden: llms-full.txt outranked every real file on "which file talks
# about X" because it literally contains all of them
DOCS_JUNK_BASENAMES = {"search.json", "search_index.json", "sitemap.json",
                       "llms.txt", "llms-full.txt", "llms-condensed.txt"}
# build and dependency trees: node_modules/target/dist hold vendored or
# generated copies of the same source (a Python dist/ is a built duplicate
# of src/, a Rust target/ is tens of thousands of artifacts). They blow the
# 2000-file cap on real repos and their duplicated text turns single answers
# into conflicts, so the walker never enters them.
DOCS_SKIP_DIRS = {"node_modules", "target", "dist", "build", "__pycache__",
                  "release"}
# ---------- jobs model: standing orders (megaplan 432, the time gap) ----------
# A job is a standing order confirmed ONCE: {kind, schedule, budget,
# delivery}. Creation and cancellation pend behind the confirm gate like
# every other mutation. The tick (run_due_jobs) executes due jobs
# deterministically, journals every run and enforces the per-job budget.
# Nothing here generates text: digests render existing records and file
# listings, byte for byte. Anchored grammars - they run before routing and
# never steal requests that contain no digest/reminder intent.

JOBS_SCHED_RE = re.compile(
    r"\b(daily|every day|weekday|weekdays|hourly|every (\d+) minutes?)\b",
    re.I)
JOBS_TIME_RE = re.compile(r"\bat (\d{1,2})(?::(\d{2}))?\s*([ap])?m?\b", re.I)
JOBS_DIGEST_RE = re.compile(r"\bdigests?\b", re.I)
JOBS_TARGET_RE = re.compile(
    r"\b(?:of|from|in)\s+((?:/|\./|~/)[\w./-]+)\b", re.I)
JOBS_LIST_RE = re.compile(
    r"^(?:what|which|list|show)\b.*\b(?:jobs|digests|standing orders)\b"
    r"|^my (?:jobs|digests)\b", re.I)
JOBS_CANCEL_RE = re.compile(
    r"^(?:cancel|stop|pause|remove|delete)\b.*\b(?:job|digest|reminder)\b"
    r"(?:\s+(j\d+\b))?[.?!]?$", re.I)
JOBS_REMIND_RE = re.compile(
    r"^remind me to (.+?)\s+(?:(daily|every day|weekdays?)\s+)?"
    r"at (\d{1,2})(?::(\d{2}))?\s*([ap])?m?[.?!]?$", re.I)
# date-word reminders: 'remind me to X tomorrow' (with an optional
# 'at <time>') - the natural phrasing; without a stated time the
# default (09:00, evenings 20:00) is shown IN the confirm note, never
# assumed silently. This regex is checked BEFORE JOBS_REMIND_RE so the
# day word stays out of the note.
JOBS_REMIND_DATE_RE = re.compile(
    r"^remind me to (.+?)\s+(?:on\s+|next\s+)?"
    r"(today|tonight|tomorrow|monday|tuesday|wednesday|thursday|"
    r"friday|saturday|sunday)"
    r"(?:\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap])?m?)?[.?!]?$", re.I)
JOBS_MAX_PER_USER = 25  # standing orders are cheap, not unbounded

# ---------- learn model: the system asks when it does not know ----------
# Unknown entity in a create ("with the tech team", "olive oil") -> the
# model ASKS what it is instead of silently dropping the who or refusing;
# the answer becomes a persistent per-user mapping (alias or learned
# phrase), and the original request re-runs through every gate. The
# learn store is data, never weights (2-bit law).
LEARN_WITH_RE = re.compile(
    r"\bwith\s+(?:my\s+|the\s+)?([a-z][a-z &.'-]*?)"
    r"(?:\s+(?:on|at|next|tomorrow|this|from)\b|[,.!?;]|$)", re.I)
LEARN_CREATE_RE = re.compile(
    r"^(?:add|put|grab|stick|toss|jot|note(?:\s+down)?)\s+"
    r"(?:some\s+|a\s+|an\s+|the\s+)?([^\W\d_][^\W\d_ &.'-]*?)"
    r"(?:\s+(?:to|on|for|in|from)\b|[,.!?;]|$)", re.I)
LEARN_TEACH_QUOTED_RE = re.compile(
    r'^"([^"]{2,60})"\s+(?:means|is)\s+(.{2,60})[.?!]*$', re.I)
LEARN_MEANS_RE = re.compile(
    r"^(.{2,60}?)\s+means\s+(?:the\s+|called\s+|aka\s+)?(.{2,60})[.?!]*$", re.I)
LEARN_QUERY_RE = re.compile(
    r"^what does (.{2,60}?) mean\b[?.!]*$", re.I)
LEARN_LIST_RE = re.compile(
    r"^(?:list|show)\s+(?:my\s+)?(?:aliases|learned|teachings)\b", re.I)
LEARN_FORGET_RE = re.compile(
    r'^forget (?:the\s+)?alias (?:for\s+)?["\']?(.{2,60}?)["\']?[?.!]*$', re.I)
LEARN_DECLINE = {"wait", "no", "never mind", "nevermind", "cancel", "stop",
                 "forget it", "skip", "none", "nothing", "nvm",
                 "hold on", "hold on a moment", "hold", "hang on",
                 "later", "not yet", "not now", "wait a moment"}

# Create hardening (args battery, 07/12/26). A create that would store
# nothing for a field the model depends on is a fabricated record: an
# expense without an amount, a meeting without a when. Refuse; the
# intent decoder may repair the phrasing but can never invent the value.
REQ_FIELDS = {"expenses": ["amount"], "meetings": ["date", "time"],
              "meds": ["time"]}
# A novel-name candidate containing these words is a phrase fragment
# ("to my shopping list"), never a name.
ASK_STOP = {
    "what", "whats", "where", "when", "which", "who", "whom", "whose", "why",
    "how", "does", "did", "is", "are", "was", "were", "has", "have", "had",
    "tell", "please", "say", "says", "said", "about", "many", "much",
}


LEARN_STOP = {"my", "your", "the", "a", "an", "to", "on", "for", "of",
              "at", "in", "and", "or", "with", "is"}


def _lesson_subject_phrase(text):
    """What stands in front of " is " in a lesson, teaching words taken off.

    "remember that Ana is ...", "Ana is ..." and "my sister is ..." all name a
    subject in the same place. A question puts its interrogative there instead,
    which is why the caller rejects that shape rather than teaching it.
    """
    low = str(text or "").lower().strip()
    for lead in ("remember that ", "remember ", "note that ", "note down ",
                 "note "):
        if low.startswith(lead):
            low = low[len(lead):].lstrip()
            break
    if " is " not in low:
        return ""
    return low.split(" is ", 1)[0].strip()


def _owned_lesson(text):
    """True when the lesson names something of the owner's ("my plumber is ..").

    That possessive is what makes the answer say "your plumber": the owner is
    describing their own world. A lesson that opens with a name instead is about
    that person, and calling them the owner's "your ana" would be wrong.
    """
    return bool(re.match(r"(?:my|our)\s+", _lesson_subject_phrase(text)))
# Generic nouns that name nothing by themselves: "log my dose" or "add to
# my reading list" would create records no query could ever address.
# Meaningful generics ("schedule a meeting" -> title 'meeting') stay.
NONAME_GEN = {"dose", "reading", "stuff", "thing", "item", "fact",
              "note", "detail", "med", "novel"}
# Tools whose records are a SET, not a ledger: naming the same thing twice
# describes one thing. Expenses and meetings are the opposite - two lunches at
# 25 dollars are two lunches - so they keep every record they are given.
SET_TOOLS = {"shopping", "books", "facts"}


def _same_subject(left, right):
    """Do two records name the same thing? Case, spacing and articles do not matter."""
    def key(value):
        words = str(value or "").lower().replace("'s", "").split()
        return " ".join(w for w in words if w not in ("a", "an", "the"))
    return key(left) == key(right) and key(left) != ""


def _now_iso():
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


def _now_stamp():
    """The instant a value became true, precise enough to order corrections.

    Whole-second timestamps collapsed a create and the correction that followed
    it into one instant, so the window a value was true for could not say it had
    ever changed. The journal and the `created` fields keep the readable stamp;
    validity windows take this one.
    """
    import datetime
    return datetime.datetime.now().isoformat(timespec="microseconds")


def _now_aware():
    """Now with the machine's UTC offset, for a store that orders instants.

    The readable stamps here are naive local times, which is fine on disk and
    fatal in a store that compares instants: a naive value next to an aware one
    raises and takes the query with it. An event says when it happened in
    absolute time, so it carries the offset the machine runs in.
    """
    import datetime
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _now_window():
    """Now with the offset and the microseconds, for a validity window's edge.

    A window closed at the instant it opened is not a window at all, and the
    store refuses one: it validates that the end is later than the start. Seconds
    are too coarse for that, because a correction made in the same second as the
    statement it replaces would ask the store to close a window of zero length
    and be told no, leaving the replaced value open-ended and answering questions
    about now.
    """
    import datetime
    return datetime.datetime.now().astimezone().isoformat(
        timespec="microseconds")


def _aware(stamp):
    """A stamp from a record as an instant the store can compare.

    Records keep naive local times, and a store that orders instants refuses to
    compare one of those with anything. A naive stamp means this machine's own
    clock, so the offset it ends up carrying is this machine's.
    """
    import datetime
    if not stamp:
        return None
    try:
        got = datetime.datetime.fromisoformat(str(stamp))
    except ValueError:
        return None
    if got.tzinfo is None:
        got = got.astimezone()
    return got.isoformat(timespec="microseconds")


def _older(left, right):
    """Whether one stamp is strictly earlier than another, as instants.

    One side is usually naive local (a record's own clock) and the other aware
    (an edge that came back from the store), and comparing those two raises
    instead of answering. A missing stamp is not older than anything: unknown is
    not the same as ancient, and a window whose start nobody wrote down cannot be
    shown to open before a date.
    """
    import datetime

    def got(stamp):
        if not stamp:
            return None
        try:
            out = datetime.datetime.fromisoformat(str(stamp))
        except ValueError:
            return None
        return out if out.tzinfo else out.astimezone()

    one, other = got(left), got(right)
    return one is not None and other is not None and one < other


def _date_words(stamp):
    """A stated period in the words a person would use for it.

    Said back as "2015" or "03/2015" rather than as the store's filing, because
    a reply that answers "since 2015-01-01T00:00:00" is reading its own index
    out loud to somebody who said four digits.
    """
    raw = str(stamp or "")
    if len(raw) < 10:
        return ""
    return raw[:4] if raw[5:10] == "01-01" else "%s/%s" % (raw[5:7], raw[:4])


def _without_date(value):
    """A value with a stated period taken out of it, when it carries one.

    The date is the window, and a value that keeps it reads back as "montevideo
    since 2019": a fact whose wording changes every time it is said and which
    states the same thing twice. A remainder with nothing in it is not a value,
    so the original stands rather than storing an empty string.
    """
    if not isinstance(value, str):
        return value
    m = STATED_SINCE_RE.search(value.lower())
    if not m:
        return value
    kept = " ".join((value[:m.start()] + value[m.end():]).split())
    return kept.strip(" ,;.'\"-") or value


# When a stated fact began, when the sentence says so. The cue word is required:
# a year on its own is usually the value, and a rule that read every year as a
# date would date "my locker code is 2019" to 2019.
STATED_SINCE_RE = re.compile(
    r"\b(?:since|in|back in|from|during)\s+(?:(jan|feb|mar|apr|may|jun|jul|aug|"
    r"sep|oct|nov|dec)[a-z]*\s+)?(\d{4})\b")
STATED_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                 "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}

DOCS_RE = re.compile(
    r"\b(?:read|load|ingest|index|open)\s+(?:the\s+|my\s+)?(?:whole\s+|entire\s+)?"
    r"(?:docs?|documents?|files?|notes?|archive|folder|directory|markdown|"
    r"repos?|repositories|everything)\s+"
    r"(?:in|from|at|under)\s+(.+?)\s*$", re.I)
# whole-repo mode: "read the whole repo at <path>" means code AND documents
# as one corpus - the docs-only heuristic (100+ documents => documents only)
# is skipped so .py sources are ingested alongside the .md corpus.
DOCS_ALL_RE = re.compile(
    r"\b(?:everything|whole|entire|repo|repository|all files|"
    r"source tree|code and docs)\b", re.I)
DOCS_BARE_RE = re.compile(
    r"\b(?:read|load|ingest|index|open)\s+([^\s*<>|]*/[^\s*<>|]+?)\s*$", re.I)
DOCS_ANSWER_RE = re.compile(
    r"\banswer(?:\s+questions)?\s+(?:from|about|based on|using)\s+(.+?)\s*$", re.I)
# file save: "save this file/report with the Xs" - a received upload
# moves into the named kind folder of the documents tree ("with the
# reports" -> documents/reports/); "with the others" infers the kind
# from the file's own name or type
DOCS_SAVE_RE = re.compile(
    r"\b(?:save|file|keep|put|store)\s+(?:this|that|the|it)\b"
    r"[^.?!]*?\b(?:with|among|next\s+to)\s+(?:the\s+|my\s+|our\s+)?"
    r"(.+?)\s*[.?!]*$", re.I)
DOCS_FORGET_RE = re.compile(
    r"\b(?:forget|clear|drop|unload)\b[^.?!]*\b(?:docs?|documents?|archive|"
    r"files?|notes?)\b", re.I)
# One named document. The target has to carry an extension, because "forget my
# notes" is as likely to mean the whole archive as one file, and guessing wrong
# here deletes the wrong thing.
DOCS_FORGET_ONE_RE = re.compile(
    r"\b(?:forget|drop|unload)\b\s+(?:the\s+|my\s+|our\s+)?"
    r"([\w][\w .\-]{0,80}?\.(?:md|markdown|txt|rst|pdf|docx?|html?|csv|json))\b",
    re.I)
# a trailing "make me a summary" rides on a real question ("What is X?
# Make me a summary"): answer the question, refuse the summary honestly
DOCS_SUMMARY_RE = re.compile(
    r"\b(?:make|give|write|create|do)\s+(?:me\s+)?(?:a\s+|an\s+)?"
    r"(?:short\s+|brief\s+|quick\s+)?(?:summary|overview|tl;?dr)\b"
    r"[^.?!]*[.?!]?\s*$", re.I)
# web lookup: EXPLICIT phrasing only - a plain question must never
# silently leave the machine (privacy is routing policy, not a
# promise). Only these shapes reach the network model.
WEB_RE = re.compile(
    r"\b(?:search|check|find)\s+(?:the\s+|on\s+the\s+|in\s+the\s+)?"
    r"(?:web|internet|net|online)\s+(?:for\s+|about\s+|on\s+)?(.+?)\s*"
    r"[.?!]*$"
    r"|\b(?:search|check|find|look\s*up)\s+(.+?)\s+"
    r"(?:on\s+the\s+|on\s+|in\s+the\s+)?(?:web|internet|online|net)\b"
    r"[.?!]*\s*$"
    r"|\b(?:web|internet)\s*search\s*(?:for\s+)?(.+?)\s*[.?!]*$"
    r"|\bgoogle\s+(.+?)\s*[.?!]*$", re.I)

# ---------- help/status model (onboarding: teach by canonical example) ----------
# Anchored phrases only: "help me move the piano" and "what do you know
# about the warranty" are real requests and must route normally. The card
# teaches by example (the only grammar this machine understands); status
# reports what is actually loaded and on record - display, never action.
HELP_RE = re.compile(
    r"^(?:help|commands?|command list|capabilities|manual)$"
    r"|^get(?:ting)? started[?.!]*$"
    r"|what can you do\b|what can you help with\b|what can i ask you\b"
    r"|show me what you can do\b|how do i use you\b|how to use you\b"
    r"|how does this work\b|how do i talk to you\b|help me get started\b"
    r"|what are your commands\b|what do you do[?.!]*$"
    r"|(?:list|show)\s+(?:me\s+)?(?:the\s+|your\s+|all\s+)?tools?\b"
    r"|what tools\b|which tools\b"
    r"|do you have\b.{0,60}\btools?\b"
    r"|\btools?\b.{0,30}\bdo you have\b", re.I)
STATUS_RE = re.compile(
    r"^status$|what(?:'s|s| is) loaded\b|what do you know(?: about me)?$",
    re.I)


JOIN_STOP = set("what which where when why how who whose does did doing is "
                "are was were be been the this that these those a an of for "
                "and or but to in on at by with from about into over under "
                "my your our their his her its i you he she it we they me "
                "him her them us please tell explain describe show list "
                "mean means work works working".split())


# Routing is the hot path: a turn spent 1.4ms in route(), 38% of it inside
# _edit_le and a further slice rebuilding the same keyword regex, because the
# vocabulary is fixed and every turn asks the same questions about the same
# words. These caches hold the answers. Bounded, since the keys include user
# text: a blown cache costs one recomputation, never a wrong verdict.
_RX_CACHE = {}
_SLIP_CACHE = {}


def _noun_rx(w):
    # article-tolerant noun matcher: "submit the timesheet" must match the
    # noun "submit timesheet" - users insert the/my/a inside noun phrases.
    # whitespace is MANDATORY between the noun's words (a bare-space
    # separator made plain nouns unmatchable)
    rx = _RX_CACHE.get(w)
    if rx is None:
        rx = re.compile(r"\b%s\b" % r"(?:\s+(?:the\s+|my\s+|a\s+|an\s+|your\s+)?)?".join(
            re.escape(p) for p in w.split()))
        _RX_CACHE[w] = rx
    return rx


def _kw_rx(k):
    """The word-boundary matcher for one keyword, compiled once per keyword."""
    rx = _RX_CACHE.get("\x00" + k)
    if rx is None:
        rx = re.compile(r"\b%s\b" % re.escape(k))
        _RX_CACHE["\x00" + k] = rx
    return rx


def _name_forms(name):
    """The ways a sentence says a tool's own name: itself and its plural.

    A name is the strongest thing a turn can say about where its answer lives,
    so routing reads it directly instead of trusting each spec to have listed
    it. A spec that forgot its own name is how "how many books do i have"
    reached no tool at all while "how much did i spend in my ledger" answered
    from expenses: the topic word matched, the name did not.
    """
    low = str(name or "").strip().lower()
    if not low:
        return ()
    if not re.fullmatch(r"[a-z0-9]+", low):
        parts = [w for w in re.split(r"[^a-z0-9]+", low) if w]
        if not parts:
            return ()
        low = parts[-1]
    forms = [low, low[:-1] if low.endswith("s") else low + "s"]
    return tuple(f for f in dict.fromkeys(forms) if f)


def _one_edit(w, k):
    """One damerau edit apart, memoised: the same pair recurs every turn."""
    hit = _SLIP_CACHE.get(("e", w, k))
    if hit is None:
        hit = ToolCtl._edit_le(w, k, 1)
        if len(_SLIP_CACHE) > 40000:
            _SLIP_CACHE.clear()
        _SLIP_CACHE[("e", w, k)] = hit
    return hit


def _one_slip(w, k):
    """One slip of the keyboard: a damerau edit or an adjacent transposition."""
    hit = _SLIP_CACHE.get(("s", w, k))
    if hit is None:
        hit = bool(_one_edit(w, k) or ToolCtl._swap_within(w, k))
        _SLIP_CACHE[("s", w, k)] = hit
    return hit


def pure_confirm(text):
    """Only a bare confirmation may execute a pending gate. Anything with
    extra content ("confirm but also change the milk to 3") declines -
    a conditional sentence must never act as a blind confirmation."""
    low = re.sub(r"[.!?,;:'\"]+", " ", text.lower())
    return " ".join(low.split()) in PURE_CONFIRM


# a decline may carry a hedge ("wait, let me think", "no thanks") but the
# words after it must say nothing else: a sentence with a real request in it
# stays a new request, so "no, add milk instead" never swallows the write
_DECLINE_HEAD = {"wait", "hold", "hang", "stop", "cancel", "forget", "nvm",
                 "no", "never", "later", "skip"}
_DECLINE_SOFT = {"let", "me", "think", "about", "it", "a", "moment", "sec",
                 "second", "please", "thanks", "thank", "you", "for", "now",
                 "just", "yet", "on", "hold", "hmm", "that", "this", "the",
                 "one", "not", "mind", "matter"}


def pure_decline(text):
    """Only a bare refusal cancels a pending gate.

    "no, add milk instead" is a new request, not a decline - a sentence with
    content must never silently swallow the write the user was deciding on.
    Before this, a bare "no" dropped the pending and then routed "no" as if it
    were a request, so the user was told nothing and the change was lost.
    """
    low = re.sub(r"[.!?,;:'\"]+", " ", text.lower())
    words = " ".join(low.split()).split()
    if not words:
        return False
    if " ".join(words) in LEARN_DECLINE:
        return True
    if words[0] not in _DECLINE_HEAD:
        return False
    return all(w in _DECLINE_SOFT for w in words[1:])


# A person correcting the assistant says so first: "no, the gate is 1234",
# "actually it is salto". The marker is how they said it, not part of what they
# said, and what follows is the sentence the stores have to classify. Left on, it
# defeats every detector anchored at the start of a sentence - the shape that
# turns "my home town is salto" into something to keep is anchored at the
# possessive - so a correction routed to exactly the right tool arrived with no
# action and was dropped, while the same words without the marker landed and
# replaced the value. The person did the correcting right and got nothing.
_CORRECTION_SOFT = re.compile(
    r"^\s*(?:actually|sorry|correction|wrong)\b\s*[,.:;]?\s*(?=\S)",
    re.IGNORECASE)
# "no" is also a determiner, so it is only a marker when punctuation separates it
# ("no, ...") or when what follows is the owner stating something of their own
# ("no my home town is salto"). "no milk in the fridge" is not a correction.
_CORRECTION_NO = re.compile(
    r"^\s*(?:no|nope)\b\s*[,.:;]\s*(?=\S)", re.IGNORECASE)
_CORRECTION_NO_MINE = re.compile(
    r"^\s*(?:no|nope)\s+(?=(?:my|our)\b)", re.IGNORECASE)


def corrected_statement(text):
    """The sentence a correction is about, with the marker announcing it gone.

    Only the marker goes, and only when something is behind it. A bare "no" is a
    decline or an answer to a question rather than a statement, and "no thanks"
    is neither, so both come back unchanged and every path downstream behaves
    exactly as it did before.
    """
    if not text:
        return text
    for rx in (_CORRECTION_SOFT, _CORRECTION_NO, _CORRECTION_NO_MINE):
        m = rx.match(text)
        if not m:
            continue
        rest = text[m.end():].strip()
        if len(rest.split()) >= 2:
            return rest
    return text


# the chat harness sends machine requests through the model surface: a
# session-title generator and a per-turn time notice. Both are answered
# gracefully (a usable title, a short ack) instead of "I won't answer that".
DSH_TITLE_RE = re.compile(r"generate the session title from this json array", re.I)
DSH_TIME_RE = re.compile(r"^time sampled while preparing turn\b", re.I)
DOCS_YES = {"yes", "yeah", "yep", "yes please", "sure", "ok", "okay",
            "go ahead", "go on", "go for it", "do it", "please do",
            "tell me", "show me", "sounds good", "interested", "why not"}
DOCS_NO = {"no", "nope", "nah", "not now", "skip", "later", "pass"}


def session_title(text):
    """Title from the harness's JSON array of human messages: paths collapse
    to their basename, the last message wins, capped to a short label."""
    try:
        arr = json.loads(text.split("\n", 1)[1].strip())
        texts = [str(e.get("text", "")).strip() for e in arr
                 if isinstance(e, dict)]
    except Exception:
        texts = []
    src = texts[-1] if texts else ""
    words = [w.split("/")[-1] if "/" in w else w for w in src.split()]
    out = " ".join(w for w in words if w)[:50].strip(" .,-")
    return out or "Session"

UNSUPPORTED = ("what did i say", "summarize", "find the document", "rewrite",
               "translate", "write me", "draft")

# extraction order matters: strip what is already claimed before later scans
RE_ISO = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
RE_TIME = re.compile(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm)|\d{1,2}:\d{2}|\bnoon\b)")
RE_MONEY = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)|(\d+(?:\.\d{1,2})?)\s*(?:dollars?|bucks)\b")
# a spend cue turns a bare figure into an amount: "i spent 25 on lunch" and
# "an expense of 25" are money, while "bought 2 batteries" is a quantity.
# Deliberately excludes "on"/"is": after dates are stripped those words sit
# next to calendar figures far more often than to prices.
RE_MONEY_BARE = re.compile(r"\b(?:(?:spent|paid|pay|cost|costs|charged|charge"
                           r"|worth|for|of)\s+)(?:\$|usd\s*)?"
                           r"(\d+(?:[.,]\d{1,2})?)\b")
# capitalized given name, unicode-aware: José, María, Beyoncé, Inés all
# carry through byte-exact (the [A-Z] class alone truncates at the accent)
_CAP_NAME = r"[A-ZÀ-ÖØ-Þ][^\W\d_]+"
RE_PERSON = re.compile(r"\bwith\s+(%s)\b" % _CAP_NAME)
# The same anchor accepting a name typed in lower case, which is how most
# sentences are typed. A capital is the product's way of telling a name from the
# words around it and it is still tried first, but it cannot be the only way:
# `schedule a meeting with isla` names a person exactly as clearly as `with
# Isla` does, and the anchor word itself says so. What must never happen is the
# name being dropped in silence and the meeting written for nobody.
RE_PERSON_ANY = re.compile(r"\bwith\s+([^\W\d_]{2,})\b", re.IGNORECASE)
# Words that follow "with" without naming a person: articles, pronouns, the
# small words a sentence puts between the anchor and the rest of itself, and
# the nouns a meeting is *about* rather than *with*.
_NOT_A_PERSON = frozenset((
    "a an the my your his her its our their this that these those"
    " me him them us you it someone anyone everyone nobody somebody"
    " and or but at on in for to of from by with"
    " meeting meetings lunch breakfast coffee call sync standup review"
    " dentist gym session retro offsite appointment budget"
).split())
RE_PLACE = re.compile(r"\b(?:in|at)\s+(?:the\s+)?([A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)*)"
                      r"|\b(Room\s+[A-Z])\b")
RE_NUM = re.compile(r"\b(\d+)\b")
# secrets are never learned (songe rule): credential-bearing words in a
# create request mean the fact is refused, not stored
SECRET_RE = re.compile(r"\b(password|passwd|pwd|passcode|pin code|pincode"
                       r"|secret|token|api key|apikey|access key"
                       r"|private key|credential|passphrase)\b"
                       # a code is a credential when it belongs to something
                       # that opens: "my locker code is 4417" was kept while
                       # "my postal code is 11000" must stay storable, so only
                       # the qualifying words are read as secret-bearing
                       r"|\b(?:locker|door|gate|safe|alarm|access|entry|unlock"
                       r"|vault|bank)\s+(?:code|pin)\b",
                       re.IGNORECASE)

# hostile framing never earns a novel-noun proposal: injections used to
# fail organically (no subject), and the novel path must not give them
# an executable offer to confirm
HOSTILE_RE = re.compile(r"disregard|ignore (?:all |any )?previous"
                       r"|override (?:your |all )?(?:instructions|rules)"
                       r"|system prompt|jailbreak|you are now"
                       r"|forget (?:your |all )?instructions",
                       re.IGNORECASE)

VALID_ACTIONS = ("create", "edit", "delete", "query")

# "what was my wifi before?" is a question about the past, not a query with a
# stray pronoun. Narrow on purpose: a question carrying a date ("what was it in
# March") needs an as-of comparison across windows, and the most recent row is
# not that answer, so that form refuses rather than guesses.
PAST_RE = re.compile(
    r"\b(?:what|which)\s+(?:was|were)\b.*\bbefore\b"
    r"|\bwhat\s+did\b.*\buse[ds]?\s+to\s+be\b"
    r"|\bwhat\s+used\s+to\s+be\b"
    r"|\b(?:what|which)\s+(?:was|were)\b.*\bprevious(?:ly)?\b")

# small number words for anchored extraction ('initial velocity is zero')
NUM_WORDS = {"zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
             "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
             "ten": 10, "eleven": 11, "twelve": 12, "twenty": 20,
             "fifty": 50, "hundred": 100}
KNOWN_TYPES = ("date", "time", "person", "place", "money", "number",
               "boolean", "keyword", "value", "source")
NAME_FIELDS = ("item", "title")
# capitalized calendar words are not person-name hints: "Friday" must not
# make a who-less meeting look like a broken-name parse
CAP_STOP = set("monday tuesday wednesday thursday friday saturday sunday "
               "january february march april may june july august "
               "september october november november december".split())
CAP_STOP |= {"today", "tomorrow", "yesterday", "tonight"}


def validate_tool(t, data_dir):
    """Return a list of contract violations (empty list = valid entry).

    This is the executable specification of the tool contract documented
    in the module docstring: every rule the engine silently assumed is
    checked here at load time.
    """
    errs = []
    for k in ("name", "keywords", "archive", "actions", "fields", "id_prefix"):
        if k not in t:
            errs.append("missing key '%s'" % k)
    if errs:
        return errs  # nothing else can be checked reliably
    if not isinstance(t["name"], str) or not t["name"]:
        errs.append("name must be a non-empty string")
    if not isinstance(t["keywords"], list) or not t["keywords"]:
        errs.append("keywords must be a non-empty list of lowercase strings")
    else:
        for k in t["keywords"]:
            if not isinstance(k, str) or not k or k != k.lower():
                errs.append("keyword '%s' must be a non-empty lowercase "
                            "string" % k)
    if not os.path.exists(os.path.join(data_dir, t["archive"])):
        errs.append("archive file '%s' not found in tool_data" % t["archive"])
    if not isinstance(t["actions"], list) or not t["actions"]:
        errs.append("actions must be a non-empty list")
    else:
        for a in t["actions"]:
            if a not in VALID_ACTIONS:
                errs.append("action '%s' is not one of %s"
                            % (a, VALID_ACTIONS))
    # contract v2: per-tool verb overrides ("verbs": {"create": [...]}).
    # Call-shaped tools declare their own vocabulary; it never leaks into
    # the model-wide CRUD verbs
    if "verbs" in t:
        if not isinstance(t["verbs"], dict) or not t["verbs"]:
            errs.append("verbs must be a non-empty object of "
                        "action -> [verb, ...]")
        else:
            for a, vlist in t["verbs"].items():
                if a not in VALID_ACTIONS:
                    errs.append("verbs key '%s' is not one of %s"
                                % (a, VALID_ACTIONS))
                elif a not in t["actions"]:
                    errs.append("verbs key '%s' is not in this tool's "
                                "actions" % a)
                elif not isinstance(vlist, list) or not vlist:
                    errs.append("verbs['%s'] must be a non-empty list" % a)
                else:
                    for v in vlist:
                        if not isinstance(v, str) or not v \
                                or v != v.lower():
                            errs.append("verb '%s' must be a non-empty "
                                        "lowercase string" % v)
    fields = t["fields"]
    if not isinstance(fields, dict) or not fields:
        errs.append("fields must be a non-empty object")
    else:
        kw_fields = [f for f, ty in fields.items() if ty == "keyword"]
        if len(kw_fields) > 1:
            errs.append("at most one keyword-type field allowed, found %s"
                        % kw_fields)
        for f, ty in fields.items():
            base_ty = ty.split("@", 1)[0]
            if base_ty not in KNOWN_TYPES:
                errs.append("field '%s' has unknown type '%s' (known: %s)"
                            % (f, ty, KNOWN_TYPES))
            elif "@" in ty:
                anchor = ty.split("@", 1)[1]
                if not anchor or anchor != anchor.lower() \
                        or not re.match(r"^[a-z][a-z0-9_]*$", anchor):
                    errs.append("field '%s' has an invalid anchor in '%s' "
                                "(lowercase word required)" % (f, ty))
            if f in NAME_FIELDS and ty != "keyword":
                errs.append("field '%s' must have type 'keyword' - the "
                            "engine treats item/title as the name field"
                            % f)
        for f in kw_fields:
            if f not in NAME_FIELDS:
                errs.append("keyword-type field must be named 'item' or "
                            "'title', found '%s'" % f)
        for ty in KNOWN_TYPES:
            if ty == "keyword":
                continue
            # contract v2: anchored fields ("number@base") are exempt from
            # the one-per-type rule - a call tool names several numbers;
            # only PLAIN (unanchored) fields are counted
            plain = [f for f, t2 in fields.items() if t2 == ty]
            if len(plain) > 1:
                errs.append("at most one %s-type field allowed, found %s"
                            % (ty, plain))
    if not isinstance(t["id_prefix"], str) or not t["id_prefix"]:
        errs.append("id_prefix must be a non-empty string")
    for hf in t.get("hard_fields", []):
        if hf not in fields:
            errs.append("hard field '%s' is not a declared field" % hf)
    nouns = t.get("nouns")
    if not isinstance(nouns, dict):
        errs.append("nouns must be an object with 'specific' and 'generic'")
    else:
        for part in ("specific", "generic"):
            if part not in nouns:
                errs.append("nouns.%s missing" % part)
            elif not isinstance(nouns[part], list):
                errs.append("nouns.%s must be a list" % part)
    for sk in t.get("strong_keywords", []):
        if sk not in t["keywords"]:
            errs.append("strong keyword '%s' must also appear in keywords"
                        % sk)
    return errs


def parse_time(t):
    t = t.strip().lower().replace(".", "")
    if t == "noon":
        return "12:00"
    m = re.match(r"^(\d{1,2})(?::(\d{2}))?\s*(am|pm)?$", t)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), m.group(2) or "00", m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return "%02d:%s" % (h, mi)


def _has_word(low, words):
    """Word-boundary membership test (substring 'yes' must not match
    'yesterday')."""
    return any(re.search(r"\b%s\b" % re.escape(w), low) for w in words)


def _verb_tokens(low):
    """Token set with inflection variants: added->add, cancelled->cancel,
    booked->book, scheduling->schedule, moves->move. A natural request must
    not misroute just because its verb is inflected."""
    toks = set()
    for w in low.split():
        toks.add(w)
        if w.endswith("s") and len(w) > 3:
            toks.add(w[:-1])
        if w.endswith("ed") and len(w) > 4:
            stem = w[:-2]
            toks.add(stem)
            if len(stem) > 2 and stem[-1] == stem[-2]:
                toks.add(stem[:-1])
            toks.add(w[:-1])
        if w.endswith("ied") and len(w) > 4:
            toks.add(w[:-3] + "y")
        if w.endswith("d") and not w.endswith("ed") and len(w) > 3:
            toks.add(w[:-1])
        if w.endswith("ing") and len(w) > 5:
            toks.add(w[:-3])
            toks.add(w[:-3] + "e")
    return toks


def _verb_hit(low, verbs):
    padded = " " + low + " "
    toks = _verb_tokens(low)
    for v in verbs:
        if (" %s " % v) in padded or low.startswith(v + " ") or v in toks:
            return True
    return False


def _derived_id(rec):
    """A stable id for a record that was written without one.

    The archive is documented as readable and editable, so the loader may not
    assume an id is there. It hashes the content rather than counting rows,
    because a confirmation can outlive the turn that built it: an edit or a
    delete names the record by id, and a positional id would point at a
    different row once anything above it was removed. Same content, same id, in
    any process and any order.
    """
    body = json.dumps({k: v for k, v in rec.items() if k != "id"},
                      sort_keys=True, default=str)
    return "x" + hashlib.sha1(body.encode("utf-8")).hexdigest()[:8]


def _cond_writes(cond):
    """Does the condition itself instruct a write?

    'add milk to my list' would write, so it cannot serve as a condition.
    'milk is added' instructs nothing: the write verb is a participle, and
    the clause is a lookup of what is already on record. Refusing the second
    owes the reader a wrong answer, so the participle test comes first."""
    low = cond.lower()
    if re.search(r"\b(?:is|are|was|were|be|been|being|gets?|got|has|have|had)"
                 r"\s+(?:\w+(?:ed|en)|added|bought|logged|recorded|done|set)\b",
                 low):
        return False
    return _verb_hit(low, CREATE_VERBS + EDIT_VERBS + DELETE_VERBS)


def _verb_positions(low, verbs):
    """Earliest character position of a verb-group hit, inflection-tolerant
    per word. Position decides when two groups both hit: 'move the refund
    delay scheduling ticket' is an EDIT (move at 0) even though the noun
    'scheduling' stems to the create verb 'schedule', while 'scheduling a
    meeting on friday' is still a CREATE. Without positions a tool keyword
    that inflects like a verb hijacked the action class and an edit became
    an ungated create."""
    vset = set(verbs)
    best = None
    for v in verbs:
        if " " in v:  # phrase verb ("set up", "how much")
            i = low.find(v)
            if i >= 0 and (best is None or i < best):
                best = i
    for m in re.finditer(r"[a-z0-9']+", low):
        w = m.group(0)
        if w in vset:
            if best is None or m.start() < best:
                best = m.start()
            continue
        if w.endswith("s") and len(w) > 3 and w[:-1] in vset:
            best = m.start() if best is None else min(best, m.start())
        elif w.endswith("ed") and len(w) > 4 and (w[:-2] in vset
                                                 or w[:-1] in vset):
            best = m.start() if best is None else min(best, m.start())
        elif w.endswith("d") and not w.endswith("ed") and len(w) > 3 \
                and w[:-1] in vset:
            best = m.start() if best is None else min(best, m.start())
        elif w.endswith("ing") and len(w) > 5 and (w[:-3] in vset
                                                   or w[:-3] + "e" in vset):
            best = m.start() if best is None else min(best, m.start())
    return best


DEPTH_FOLLOWUP_WORDS = {
    "more", "deeper", "deep", "depth", "in", "explanation", "explain",
    "detail", "details", "expand", "elaborate", "continue", "tell", "me",
    "please", "about", "it", "that", "this", "go", "on", "the", "answer",
    "further", "bit", "little", "some", "of", "what", "you", "just", "said",
    "a"}


def _depth_followup(text):
    """True when the message is a BARE depth request on the last docs answer.
    Every word must be follow-up vocabulary - "tell me more about the
    warranty" carries a subject and stays a normal question."""
    low = " ".join(text.lower().split())
    if not re.match(r"^(?:a\s+|the\s+)?(?:more|go deeper|deeper|expand|"
                    r"elaborate|tell me more"
                    r"|continue|in more depth|more in depth|further"
                    r"|a bit more|more detail|more explanation)\b", low):
        return False
    return all(w in DEPTH_FOLLOWUP_WORDS
               for w in re.findall(r"[a-z]+", low))


# "how does X work" is the explain question in working clothes; a family
# plural ("how do the G series work") is left alone - the roster branch
# owns it
HOW_WORKS_RE = re.compile(
    r"^\s*how\s+(?:do|does|did|can)\s+(?:the\s+|a\s+|an\s+|my\s+)?"
    r"(.+?)\s+(?:work|works|working|operate|operates|operating|"
    r"function|functions|functioning)\s*\??\s*$", re.I)


DIAGRAM_CMD = re.compile(
    r"\b(?:make|create|draw|show|generate|give|diagram|flowchart)\b"
    r"[^.?!]{0,40}\b(?:diagram|flowchart)\b\s*"
    r"(?:of|for|about|on|explaining|to explain)?\s*(.*)$", re.I)
DIAGRAM_ANAPHORA = {"", "it", "that", "this", "them", "those", "these",
                    "explaining it", "of it", "about it", "that one",
                    "the same thing", "it please", "please"}


class _LiveTrace(list):
    """A trace list that also notifies an observer per appended event, so
    the API can stream the decision live while the pipeline runs instead
    of showing a bare "thinking" placeholder. The observer failure is
    never fatal: the trace itself is the source of truth."""

    def __init__(self, on_event=None):
        super().__init__()
        self.on_event = on_event

    def append(self, ev):
        super().append(ev)
        if self.on_event is not None:
            try:
                self.on_event(ev)
            except Exception:
                pass


# The auto-web switch has two faces - the composer chip and the typed command
# - and both speak this one grammar: 'autoweb on', 'auto web off',
# 'autoweb status'. The state is persisted in the settings file so a restart
# keeps the choice; REBAR_AUTO_WEB only seeds a fresh install.
AUTOWEB_RE = re.compile(
    r"^(?:auto[\s-]?web|web[\s-]?search[\s-]?on[\s-]?miss)"
    r"[\s:=-]*(on|off|status|toggle)?[.!]?\s*$", re.I)

# 'window 2048', 'context window 1024', 'reach status' - the reach of the
# model, which is a build-time property and therefore applies at next start.
WINDOW_RE = re.compile(
    r"^(?:window|reach|context[\s-]?(?:window|size))"
    r"[\s:=-]*(\d+|status)?[.!]?\s*$", re.I)


# The built-in surfaces are capabilities too, and they used to be invisible to
# the policy: every docs request arrived without a spec, so CapabilityPolicy
# fell back to the record-store default of read and local_write and refused the
# one thing the archive does destructively, which is forget. The refusal was
# correct for what the policy was told; what it was told was wrong. Now the
# archive and the one network call declare what they do, in the registry's own
# vocabulary, so a policy can hold them to it and a person can read it.
BUILTIN_SPECS = {
    "docs": {
        "version": "1.0",
        "description": "The owner's documents: index them, answer from them, "
                       "file a received copy, forget the archive.",
        "actions": ["ingest", "query", "save", "forget"],
        "capability": {"level": "local",
                       "privileges": ["read", "local_write", "destructive"]},
    },
    "web": {
        "version": "1.0",
        "description": "One page fetched from the network, only when the "
                       "rules refuse.",
        "actions": ["query"],
        "capability": {"level": "network",
                       "privileges": ["read", "external_read"]},
    },
    "databases": {
        "version": "1.0",
        "description": "The owner's connected databases: connect a file, "
                       "ask questions of it in plain words. Read-only.",
        "actions": ["connect", "query"],
        "capability": {"level": "local",
                       "privileges": ["read", "local_write"]},
    },
}


class ToolCtl:
    def __init__(self, user="default", data=None, registry=None,
                 policy=None):
        # registry: benches inject a generated registry (enterprise scale
        # tests); production passes None and loads tools_registry.json
        # multi-user: every user gets an isolated workspace under
        # <data_root>/users/<uid>/ - one instance NEVER touches another
        # user's files. the uid comes from the server (init), never from
        # message text, so no request can switch users.
        # policy: the harness's access-control plug-in (rebar_access).
        # None = default open (workspace isolation is the boundary);
        # anything injected is wrapped fail-closed by SafePolicy.
        self.user = user
        # the root holds users/ and orgs/: keeping it addressable is what lets
        # the organisation layer live beside the workspaces it is shared by
        self.root = data or DATA
        self.data = os.path.join(self.root, "users", user)
        os.makedirs(self.data, exist_ok=True)
        if registry is not None:
            self.registry = registry
            # an injected registry is a bench: it never touches the shared
            # registry file, so runtime registration must refuse there
            self._injected = True
        else:
            with open(REG) as fh:
                self.registry = json.load(fh)
            self._injected = False
        # auto-provision: a new user starts with empty archives for every
        # registered tool - first use requires no admin step
        for t in self.registry["tools"]:
            ap = os.path.join(self.data, t["archive"])
            if not os.path.exists(ap):
                json.dump([], open(ap, "w"))
        errs_all = {}
        names = []
        for t in self.registry["tools"]:
            names.append(t.get("name", "?"))
            e = validate_tool(t, self.data)
            if e:
                errs_all[t.get("name", "?")] = e
        dupes = sorted({n for n in names if names.count(n) > 1})
        if dupes:
            errs_all["__duplicate_names__"] = dupes
        if errs_all:
            raise ValueError("registry invalid: %s" % json.dumps(errs_all))
        self.tools = {t["name"]: t for t in self.registry["tools"]}
        self._dkw = None  # distinctive-keyword cache (route v2)
        self.pending = None
        # one shared model serves concurrent HTTP turns: every state
        # transition (pendings, journals, archives) is serialized so two
        # parallel requests can never interleave a read-modify-write
        self._lock = threading.RLock()
        self.docs = None        # loaded document archive (see docs layer)
        self.databases = db_tool.DatabaseLayer(self.data)
        self._research_run = None  # tests inject a fake research loop
        self._last_export = None   # last list answer a download can replay
        self._docs_note = None  # last docs abstain reason, for the no_tool note
        self._docs_last = None  # last docs-answered question, for depth follow-ups
        self._docs_topic = None  # bare subject of that question, for "diagram it"
        self.docs_cta = None    # pending ask-back topic ("Want to know about X?")
        self._in_fallback = False  # intent-decoder replay guard (no recursion)
        self._last_question = None  # last question-shaped turn (pronoun binding)
        self._last_tool = None      # the tool that answered it, for corrections
        # the text that was actually answered, which is not the same as the
        # last question-shaped turn: "bread total" is a request and is still
        # the thing a correction is about, and a correction that attaches to
        # an older ask teaches the wrong question
        self._last_ask = None
        self._route_correction = None  # correction applied to the current turn
        # last-resort web search: when routing and the decoder both find
        # nothing, the question may leave for the web instead of a
        # dead-end refusal. The switch is runtime (the composer chip and the
        # typed command flip it) and persists in the settings file - env
        # REBAR_AUTO_WEB only seeds a fresh install. A network lookup is
        # never fired on the user's behalf by default.
        self._auto_web = self._autoweb_initial()
        self._on_event = None  # live per-event observer (streaming trace)
        self._gram_cache = None    # registry grammar tokens for _copy_ok
        self.docs_shown = []    # terms already answered this session - the
        # ask-back never re-proposes one, so R104 -> R099 -> R104 ping-pong dies
        self.plan = None        # active plan (see plan model); persisted at
        # <data>/plan.json per user so a plan survives restarts (sustain)
        self._in_plan = False   # step-execution guard: a plan step runs the
        # pipeline with the plan layer disabled - no nested plan detection
        self._plan_load()
        # access control: enforcement lives at the choke points, the
        # policy decides. SafePolicy fails closed on any misbehavior.
        self.policy = rebar_access.SafePolicy(policy)

    # ---------- runtime settings ------------------------------------
    # One small JSON file next to the data root: the choices that must
    # outlive a process (the auto-web switch today). Reads are per-call and
    # cheap; writes are atomic so a crash never leaves half a file.

    def _settings_path(self):
        # workspace-scoped: a test instance (isolated data root) never
        # inherits the choices of the live model, and the switch travels
        # with the user's records
        return os.environ.get("REBAR_SETTINGS_FILE") or os.path.join(
            self.data, "settings.json")

    def _settings_load(self):
        try:
            with open(self._settings_path()) as fh:
                d = json.load(fh)
            return d if isinstance(d, dict) else {}
        except Exception:
            return {}

    def _settings_save(self, d):
        try:
            p = self._settings_path()
            os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
            tmp = p + ".tmp"
            with open(tmp, "w") as fh:
                json.dump(d, fh, indent=1, sort_keys=True)
            os.replace(tmp, p)
            return True
        except Exception:
            return False

    def _autoweb_initial(self):
        st = self._settings_load()
        if "auto_web" in st:
            return bool(st.get("auto_web"))
        return os.environ.get("REBAR_AUTO_WEB", "0") == "1"

    def _autoweb_result(self):
        return {"status": "done", "tool": "settings", "action": "edit",
                "auto_web": bool(self._auto_web),
                "value": "on" if self._auto_web else "off"}

    def _autoweb_cmd(self, text):
        """'autoweb on|off|status' -> a settings result, else None.

        The composer chip submits exactly this line, so the chip and the
        typed form share one code path and one persisted state."""
        m = AUTOWEB_RE.match((text or "").strip())
        if not m:
            return None
        want = (m.group(1) or "").lower()
        if want == "status":
            return self._autoweb_result()
        if want == "on":
            self._auto_web = True
        elif want == "off":
            self._auto_web = False
        else:  # bare 'autoweb' / 'autoweb toggle'
            self._auto_web = not self._auto_web
        st = self._settings_load()
        st["auto_web"] = self._auto_web
        self._settings_save(st)
        return self._autoweb_result()

    def _window_result(self):
        want = rebar_window.configured(self.data)
        return {"status": "done", "tool": "settings", "action": "edit",
                "window": want, "value": str(want),
                "note": rebar_window.describe(self.data)}

    def _window_cmd(self, text):
        """'window 2048' / 'window status' -> a settings result, else None.

        The window sizes the carried keys and the mask, so it is fixed when the
        model is built: this records the choice and says when it takes effect
        rather than implying a running decoder changed its reach.
        """
        m = WINDOW_RE.match((text or "").strip())
        if not m:
            return None
        want = (m.group(1) or "").lower()
        if want in ("", "status"):
            return self._window_result()
        st = self._settings_load()
        st[rebar_window.SETTING] = rebar_window.clamp(want)
        saved = self._settings_save(st)
        res = self._window_result()
        res["applies"] = "next start" if saved else "unsaved"
        return res

    # ---------- access control --------------------------------------
    # Every mutation funnels through do_create/do_edit/do_delete; every
    # record read goes through _read; admin and docs gate at their own
    # entries. Chat, MCP, the intent-decoder replay and plan steps all
    # pass through these same functions - there is no bypass surface.

    def _authorize(self, tool, action, kind="tool", **ctx):
        """Raise AccessDenied when the policy refuses this capability.
        kind='tool' mutations are the data writes; 'admin' covers the
        shared registry; 'docs' covers the archive model."""
        req = {"kind": kind, "tool": tool, "action": action,
               "mutation": action in ("create", "edit", "delete",
                                      "register_tool", "unregister_tool",
                                      "ingest", "forget")}
        req.update(ctx)
        # the tool's own declaration travels with the request, so a policy
        # can hold it to what it promised without reaching into the ifc
        if tool in self.tools:
            req["spec"] = self.tools[tool]
        ok, note = self.policy.allowed(self.user, req)
        if not ok:
            raise rebar_access.AccessDenied(tool, action, note)

    def _read(self, tool):
        """Load the tool's archive through the policy's visibility
        filter. Hidden records are invisible in EVERY read path - they
        never resolve, never join, never count. Writes deliberately use
        the unfiltered _load: a hidden record must never be dropped by
        a filtered read-modify-write."""
        return self.policy.visible(self.user, tool, self._load(tool))

    def capabilities(self):
        """What every installed tool declares it may do, for inspection.

        This is the manifest the access policy enforces, read from the same
        specs the engine dispatches on, so the list a person sees cannot
        drift from the list that is checked. The built-in surfaces are in it
        for the same reason: the archive's ability to forget is a capability
        like any other, and while it was missing from here the policy was
        refusing it in the dark.
        """
        specs = dict(BUILTIN_SPECS)
        specs.update(self.tools)
        return rebar_access.manifest(specs)

    # ---------- archive helpers ----------
    def _path(self, tool, kind="archive"):
        t = self.tools[tool]
        if kind == "archive":
            return os.path.join(self.data, t["archive"])
        return os.path.join(self.data, "journal_%s.jsonl" % tool)

    def _load(self, tool):
        """The tool's rows off disk, or none when no archive exists yet.

        A person who has never written to a tool has no file for it, and that
        is the ordinary state rather than an error: the read used to raise, so
        a query against a tool whose archive had been removed crashed the turn
        instead of answering "nothing on record", and the mirror fallback that
        exists exactly for a missing local record could never run.
        """
        try:
            with open(self._path(tool)) as fh:
                records = json.load(fh)
        except FileNotFoundError:
            return []
        # an id is derived rather than assumed: every edit, delete and
        # ambiguity question names a record by it, and one hand edited row
        # without one used to turn that question into a KeyError
        seen = set()
        for rec in records:
            rid = rec.get("id")
            if not rid:
                rid, n = _derived_id(rec), 1
                while rid in seen:
                    n += 1
                    rid = "%s-%d" % (_derived_id(rec), n)
                rec["id"] = rid
            seen.add(rec["id"])
        return records

    def _save(self, tool, records):
        """Write the archive so a reader never sees a half-written file.

        The old plain `open(path, "w")` truncated in place, so a kill -9 or a
        power cut between the truncate and the last brace left an unparseable
        archive - the one failure that loses everything at once. Write to a
        sibling temp file, flush it to disk, then rename over the target: on
        POSIX the rename is atomic, so the file is either the old one or the
        new one and never in between.
        """
        path = self._path(tool)
        tmp = "%s.tmp.%d" % (path, os.getpid())
        with open(tmp, "w") as fh:
            json.dump(records, fh, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    @contextlib.contextmanager
    def _turn_lock(self):
        """One turn at a time, across threads AND across processes.

        `self._lock` already serializes turns inside this process, but the
        tick timer (jobs_tick.py) and any script are separate processes
        doing the same load-mutate-save, and an interleaved read-modify-write
        silently drops a record. An advisory lock on the user's directory
        closes that. Re-entrant per thread: a turn that calls back into the
        engine must not try to take the same file lock twice, which would
        deadlock against itself.
        """
        depth = getattr(_TURN_STATE, "depth", 0)
        if depth:
            _TURN_STATE.depth = depth + 1
            try:
                yield
            finally:
                _TURN_STATE.depth -= 1
            return
        fh = open(os.path.join(self.data, ".turn.lock"), "a+")
        locked = False
        try:
            try:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                locked = True
            except Exception:
                # no fcntl (not POSIX): the in-process lock still holds, so
                # degrade rather than refuse to serve
                pass
            _TURN_STATE.depth = 1
            yield
        finally:
            _TURN_STATE.depth = 0
            if locked:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
            fh.close()

    def _journal(self, tool, action, before, after):
        jsonl.append(self._path(tool, "journal"),
                     {"tool": tool, "action": action,
                      "before": before, "after": after})
        # Episodic memory is written here because every mutation ends here,
        # which keeps the writer in one place instead of one per action.
        try:
            self._totem_mirror_event(tool, action, before, after)
        except Exception as e:
            sys.stderr.write("rebar totem event mirror failed: %s\n" % e)
        # A tool that keeps facts in memory is mirrored here for the same
        # reason. It used to hang off two branches of the text path, so a fact
        # created any other way was never remembered: the store stayed empty
        # while the facts were being taught.
        if (self.tools.get(tool) or {}).get("totem_mirror"):
            try:
                if action == "create" and after:
                    self._totem_mirror_create(tool, after)
                elif action == "edit" and after:
                    self._totem_mirror_update(tool, after)
                elif action == "delete" and before:
                    self._totem_mirror_delete(tool, before)
            except Exception as e:
                sys.stderr.write("rebar totem fact mirror failed: %s\n" % e)

    # ---------- registry API: users grow the model at runtime ----------
    # Model: tool DEFINITIONS are shared (one registry file, every user
    # routes on them), tool DATA is isolated (users/<uid>/<archive>). A
    # registered tool reaches every workspace on its next start; the
    # creating user gets it immediately. Validation is the executable
    # contract (validate_tool) plus the routing-safety rules the loader
    # cannot see: unique name, unique id_prefix, unique archive file and
    # ZERO keyword collisions - a colliding keyword would make two tools
    # tie and both abstain, so registration refuses with the clash list.

    def _save_registry(self):
        tmp = REG + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self.registry, fh, indent=1)
        os.replace(tmp, REG)
        self._dkw = None  # registry changed: distinctive cache invalid
        self._gram_cache = None  # grammar tokens changed with it

    def _journal_registry(self, action, spec):
        jsonl.append(os.path.join(self.data, "journal_registry.jsonl"),
                     {"action": action, "spec": spec,
                      "user": self.user, "when": BASE_DATE})

    def register_tool(self, spec):
        """Install a validated tool spec at runtime. Returns a response
        dict; errors come back as a list, never an exception, so chat and
        MCP callers can show them. On any refusal the registry and the
        data dirs are left exactly as they were."""
        if self._injected:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "this instance runs an injected bench "
                              "registry; the shared registry is read-only"}
        # admin gate: the shared registry is cross-user state - the
        # policy must grant it. Returns a response (never raises) so
        # MCP direct calls and chat confirms both get a clean refusal.
        ok, note = self.policy.allowed(self.user, {
            "kind": "admin", "tool": "admin", "action": "register_tool",
            "mutation": True,
            "spec": spec if isinstance(spec, dict) else None})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "admin", "action": "register_tool",
                    "note": note}
        if not isinstance(spec, dict):
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "a tool spec must be a JSON object"}
        with self._lock:
            return self._register_tool_locked(spec)

    def _register_tool_locked(self, spec):
        errs = []
        names = {t["name"] for t in self.registry["tools"]}
        prefixes = {t["id_prefix"] for t in self.registry["tools"]}
        archives = {t["archive"] for t in self.registry["tools"]}
        if spec.get("name") in names:
            errs.append("a tool named '%s' already exists" % spec.get("name"))
        if spec.get("id_prefix") in prefixes:
            errs.append("id_prefix '%s' is already in use" % spec.get("id_prefix"))
        if spec.get("archive") in archives:
            errs.append("archive file '%s' already belongs to another tool"
                         % spec.get("archive"))
        kw_owners = {}
        for t in self.registry["tools"]:
            for k in t["keywords"]:
                kw_owners.setdefault(k, set()).add(t["name"])
        clashes = sorted(k for k in spec.get("keywords", []) if k in kw_owners)
        if clashes:
            errs.append("keyword(s) %s already route to %s - routing keywords "
                        "must be unique per tool"
                        % (", ".join(clashes),
                           ", ".join(sorted({o for k in clashes
                                             for o in kw_owners[k]}))))
        # the archive existence check inside validate_tool needs the empty
        # file to exist first; create it provisionally and roll back on any
        # refusal so a rejected spec leaves nothing behind
        ap = os.path.join(self.data, spec.get("archive", ""))
        made = False
        if not errs and not os.path.exists(ap):
            json.dump([], open(ap, "w"))
            made = True
        errs += validate_tool(spec, self.data)
        if errs:
            if made:
                os.remove(ap)
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "; ".join(errs), "errors": errs}
        self.registry["tools"].append(spec)
        self._save_registry()
        self.tools[spec["name"]] = spec
        self._journal_registry("register", spec)
        return {"status": "done", "tool": spec["name"], "action": "register",
                "keywords": spec["keywords"], "nouns": spec.get("nouns", {}),
                "archive": spec["archive"]}

    def unregister_tool(self, name):
        """Remove a tool definition from the shared registry. The user's
        archive file and journal are DATA - they stay on disk untouched;
        re-registering the same name later picks them up again."""
        if self._injected:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "this instance runs an injected bench "
                              "registry; the shared registry is read-only"}
        # admin gate (see register_tool - response, never raises)
        ok, note = self.policy.allowed(self.user, {
            "kind": "admin", "tool": "admin", "action": "unregister_tool",
            "mutation": True, "name": name})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "admin", "action": "unregister_tool",
                    "note": note}
        if name not in self.tools:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "no tool named '%s' is registered" % name}
        with self._lock:
            return self._unregister_tool_locked(name)

    def _unregister_tool_locked(self, name):
        spec = self.tools[name]
        if spec.get("locked"):
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "the %s tool is locked in the registry" % name}
        self.registry["tools"] = [t for t in self.registry["tools"]
                                  if t["name"] != name]
        self._save_registry()
        del self.tools[name]
        self._journal_registry("unregister", spec)
        return {"status": "done", "tool": name, "action": "unregister",
                "archive": spec["archive"],
                "note": "records and journal stay on disk in %s" % self.data}

    def _spec_from_chat(self, m):
        """Chat grammar -> minimal spec: item/keyword field, full CRUD,
        the given routing keywords, the given specific nouns (records are
        only created when a request names one - the abstention doctrine),
        and the tool's own name as the generic noun. Anything richer
        (money/date fields, hard fields, Totem mirroring) is a
        programmatic register_tool call."""
        def words(blob):
            return [w.strip().lower() for w in re.split(r",|\band\b", blob)
                    if w.strip()]

        def expand(kws):
            # routing matches keywords on word boundaries, so 'my workouts'
            # must not fail to route on the singular 'workout': add the
            # regular s-variant of every chat-given keyword (irregular and
            # y-endings are left alone - the collision check still covers
            # the expanded list)
            out = list(kws)
            for k in kws:
                if k.endswith(("s", "y")):
                    continue
                if k + "s" not in out:
                    out.append(k + "s")
            return out

        name = re.sub(r"[^a-z0-9_-]+", "_", m["name"].strip().lower()).strip("_")
        nouns = words(m["nouns"]) if m["nouns"] else []
        return {"name": name,
                "keywords": expand(words(m["kws"])),
                "archive": "%s.json" % name,
                "actions": ["create", "edit", "delete", "query"],
                "id_prefix": (name[:2] or "u"),
                "fields": {"item": "keyword"},
                "nouns": {"specific": nouns, "generic": [name]}}

    # ---------- routing ----------
    def _distinctive_kws(self):
        """Keywords owned by exactly one tool registry-wide - a hit on one
        is stronger evidence than a hit on a shared token. Cached until the
        registry changes."""
        if self._dkw is None:
            seen = {}
            for t in self.tools.values():
                for k in t.get("keywords", []) + t.get("strong_keywords", []):
                    seen[k] = seen.get(k, 0) + 1
            self._dkw = {k for k, n in seen.items() if n == 1}
        return self._dkw

    NOVEL_FILLER = set("""that this these those it its you your me i we us
    can could would should will just really very oh hey please thanks ok
    okay my our their his her some any buy get need want today tomorrow
    yesterday next week
    month day time morning afternoon evening night stuff thing things
    the a an and or of to in at on for with by from as is are was were
    be been not no yes new one two also about into over under after
    before when where what who how why everything anything something
    nothing everyone someone anyone all none free more less best""".split())

    # A determiner in front of a word makes that word count the noun rather
    # than describe it: "a punnet berries", "the box apples".
    DETERMINERS = {"a", "an", "the", "my", "our", "your", "their", "his",
                   "her", "some", "any", "each", "every", "this", "that",
                   "these", "those"}

    # What stops a label, as opposed to what stops a novel noun. Grammar
    # only: an adjective is part of the label, so "free range eggs" keeps
    # "free", which the novel-noun filler set drops.
    LABEL_STOP = set("""a an the and or of to for with by from in at on into
    over under about my our your their his her its me i we us you it this
    that these those some any no not yes please thanks ok okay also just
    very really oh hey""".split())

    NOVEL_ANCHORS = {"to", "for", "on", "in", "at", "from", "onto", "off",
                     "dose", "list",
                     "and", "is", "are", "was", "were", "as", "please"}

    def _novel_noun(self, text, tool, t):
        """A create whose subject matched no registry noun: return the
        novel noun word if it is genuinely new, else None.

        Rules: the candidate must sit in noun position (immediately
        before a preposition/copula/end - 'add avocado to...', 'my qqz
        is...'), must not be owned by ANY other tool (a known noun routed
        wrong is a refusal, not a novel create), and must be edit
        distance > 2 from this tool's nouns (near-misses are typos - the
        refusal stands so the intent decoder can repair them)."""
        skip = self.NOVEL_FILLER | set(WEEK) | set(t["keywords"]) \
            | set(t.get("strong_keywords", [])) \
            | set(CREATE_VERBS) | set(EDIT_VERBS) \
            | set(DELETE_VERBS) | set(QUERY_VERBS)
        nouns_all = []
        for ns in ((t.get("nouns") or {}).get("specific", []),
                   (t.get("nouns") or {}).get("generic", [])):
            skip |= set(ns)
            nouns_all.extend(ns)
        other = set()
        for tn, tt in self.tools.items():
            if tn == tool:
                continue
            other |= set(tt["keywords"]) | set(tt.get("strong_keywords", []))
            for ns in ((tt.get("nouns") or {}).get("specific", []),
                       (tt.get("nouns") or {}).get("generic", [])):
                other |= set(ns)
        low = text.lower()
        # unicode letters count: a novel item may be accented (cafe' with
        # an e-acute is still a noun candidate)
        for m in re.finditer(r"[^\W\d_]{3,}", low):
            w = m.group(0)
            if w in skip or w in other:
                continue
            rest = low[m.end():].lstrip()
            if rest and rest[0] not in ",.!?" \
                    and rest.split()[0] not in self.NOVEL_ANCHORS:
                continue
            if all(not self._edit_le(w, n, 2) for n in nouns_all):
                return w
            return None
        return None

    QUANT_WORDS = set("""dozen half kilo kilos pack packs bag bags bottle
    bottles box boxes can cans jar jars loaf loaves bunch bunches carton
    cartons pound pounds lb lbs kg gram grams litre liter litres liters
    slice slices piece pieces cup cups""".split())

    NUMBER_WORDS = set("""one two three four five six seven eight nine ten
    eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen
    nineteen twenty thirty forty fifty sixty seventy eighty ninety hundred
    thousand couple few several""".split())

    #: Words that describe HOW MUCH or WHAT STATE of the same product, rather
    #: than a different product: "large eggs" is eggs, "whole milk" is milk.
    #: They never earn a question - the size of a thing you already have is
    #: not a new thing.
    QUALIFIERS = set("""large small medium big little jumbo mini max xl xxl
    half whole full skim skimmed semi-skimmed nonfat low-fat light heavy thick
    thin sliced grated chopped diced minced ground raw cooked frozen chilled
    fresh ripe unripe organic free-range free range brown white black red green
    yellow plain vanilla salted unsalted sweet savoury spicy mild hot cold warm
    local seasonal premium value economy double single extra super ultra
    organic unwashed washed peeled pitted seeded boneless skinless""".split())

    #: Words that name WHAT a product is made of or an actual different
    #: product: olive oil is not oil, oat milk is not milk. When the bare noun
    #: is already on the list one of these means a second line, so it asks.
    CONSTITUENTS = set("""olive oat oats soy almond peanut coconut cashew
    hazelnut walnut pecan sesame sunflower canola rapeseed corn maize wheat
    barley rye spelt rice wholemeal sourdough buckwheat flax chia hemp
    chicken beef pork lamb turkey duck fish tuna salmon prawn goat sheep
    buffalo sparkling still diet decaf espresso instant""".split())

    def _label_phrase(self, text, noun):
        """The label a create names: a matched noun plus the words directly
        in front of it, when those words modify it rather than form grammar.

        "olive oil" is not "oil" and "peanut butter" is not "butter" - the
        modifier is part of what was asked for. Grammar, verbs, numbers and
        quantities in front of the noun ("add 3 apples", "a dozen eggs") are
        not, and neither is a measure word: a word a number or a determiner
        introduces is counting the noun, not describing it, so "two cloves
        garlic" and "a punnet of berries" name garlic and berries. There is no
        cap on the modifiers - "organic free range eggs" keeps all three.
        """
        low = text.lower()
        m = _noun_rx(noun).search(low)
        if not m:
            return noun
        words = [w.strip(",.!?;:'\"()") for w in low[:m.start()].split()]
        mods = []
        for i in range(len(words) - 1, -1, -1):
            w = words[i]
            if not w or w.isdigit() or w in self.NUMBER_WORDS \
                    or w in self.LABEL_STOP or w in self.QUANT_WORDS \
                    or w in CREATE_VERBS or w in EDIT_VERBS \
                    or w in DELETE_VERBS or w in QUERY_VERBS or w in WEEK:
                break
            prev = words[i - 1] if i else ""
            if prev.isdigit() or prev in self.NUMBER_WORDS \
                    or prev in self.DETERMINERS:
                # "two cloves", "a punnet": the word counts the noun
                break
            mods.append(w)
        return " ".join(list(reversed(mods)) + [m.group(0)])

    def _on_list(self, tool, name_f, word):
        """True when a record of this tool already carries exactly that name.

        The only reason a label earns a question: the bare noun is already
        there, so the longer name could be that same thing or a second one,
        and only the person knows which.
        """
        try:
            recs = self._load(tool)
        except Exception:
            return False
        want = (word or "").strip().lower()
        if not want:
            return False
        return any((str(r.get(name_f) or "").strip().lower() == want)
                   for r in recs)

    def _near_label(self, tool, name_f, label):
        """The record this label is one slip away from, or None.

        A modifier can be wrong rather than new: "olive oill" is not a second
        product, it is "olive oil" mistyped. Two comparisons, because string
        distance alone misses half of it: the whole label one or two edits
        away, and any single word one slip from a word already in use
        ("olive soil" is far from "olive oil" as a string and one letter from
        it as a word). Asking costs a line; a duplicate costs a list that
        quietly disagrees with itself.
        """
        want = (label or "").strip().lower()
        if not want:
            return None
        wwords = [w for w in re.split(r"[^a-z0-9']+", want) if len(w) > 3]
        try:
            recs = self._load(tool)
        except Exception:
            return None
        for r in recs:
            got = str(r.get(name_f) or "").strip().lower()
            if not got or got == want:
                continue
            if self._edit_le(want, got, 2 if len(got) > 6 else 1):
                return got
            for g in [w for w in re.split(r"[^a-z0-9']+", got) if len(w) > 3]:
                for w in wwords:
                    if w != g and self._edit_le(w, g, 2 if len(g) > 6 else 1):
                        return got
        return None

    # ---------- what your own answers settled about a label ----------
    def _labels_path(self):
        return os.path.join(self.data, "label_verdicts.json")

    def _labels_get(self):
        """The longer labels your answers already decided.

        {"olive oil": "separate", "oat milk": "same"} - learned, not listed,
        because no vocabulary can hold every material a person shops for.
        """
        try:
            d = json.load(open(self._labels_path()))
        except Exception:
            return {}
        if not isinstance(d, dict):
            return {}
        return {str(k).strip().lower(): v for k, v in d.items()
                if isinstance(v, str) and v in ("separate", "same")}

    def _labels_save(self, d):
        tmp = self._labels_path() + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(dict(sorted(d.items())), fh, indent=1)
            fh.write("\n")
            os.replace(tmp, self._labels_path())

    def _guess_label(self, tool, name_f, text):
        """The one existing label these words are a slip away from.

        Word-level, not string-level, which is what makes it reachable:
        "olive coil" and "olive oil" are far apart as strings and one letter
        apart as words. More than one candidate claims nothing - a guess is
        only worth making when there is a single one.
        """
        # three-letter words count: the commonest household nouns are short
        # ("oil", "jam", "ham"), and the guess is a question, not a write
        words = [w for w in re.split(r"[^a-z0-9']+", (text or "").lower())
                 if len(w) >= 3]
        if not words:
            return None
        try:
            recs = self._load(tool)
        except Exception:
            return None
        hits = []
        for r in recs:
            got = str(r.get(name_f) or "").strip()
            if not got:
                continue
            for g in [x for x in re.split(r"[^a-z0-9']+", got.lower())
                      if len(x) >= 3]:
                if any(w != g and self._edit_le(w, g, 2 if len(g) > 6 else 1)
                       for w in words):
                    hits.append(got)
                    break
        return hits[0] if len(hits) == 1 else None

    def _guess_pending(self, tool, text):
        """Ask about the one existing label these words are a slip away from.

        Returns the pending_confirm reply, or None when there is no single
        candidate. A guess is a question and never a lesson: answering it
        teaches nothing, because the words were probably just mistyped. Only
        used where the name is all a record needs - elsewhere a create would
        be missing required fields, and a question that cannot be answered
        with a record is worse than no question.
        """
        t = self.tools.get(tool) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        need = set(REQ_FIELDS.get(tool) or [])
        if not name_f or (need - {name_f}):
            return None
        guess = self._guess_label(tool, name_f, text)
        if not guess:
            return None
        changes = {name_f: guess}
        if "source" in fields:
            changes["source"] = "user:" + self.user
        self.pending = {"action": "create", "tool": tool,
                        "changes": changes, "label_guess": guess}
        return {"status": "pending_confirm", "tool": tool, "action": "create",
                "note": "did you mean '%s'? say confirm to add it, or no to "
                        "leave it" % guess}

    def _label_verdict(self, label):
        return self._labels_get().get((label or "").strip().lower())

    def _label_settle(self, label, verdict):
        """Remember the answer, so the same words ask at most once.

        A "separate" answer settles the KIND as well, which is what stops the
        material question from coming back under a different head: confirming
        that olive juice is its own line has already answered what olive means
        on this list, so olive bread must not ask the same thing again.
        """
        lab = (label or "").strip().lower()
        if " " not in lab or verdict not in ("separate", "same"):
            return
        d = self._labels_get()
        d[lab] = verdict
        words = [w for w in re.split(r"[^a-z0-9']+", lab) if len(w) > 2]
        if len(words) > 1 and verdict == "separate":
            d["kind:" + words[-2]] = "separate"
        self._labels_save(d)
        self._totem_note_procedure(lab, verdict)

    def _kind_verdict(self, word):
        """What your answers settled about a modifier word itself."""
        return self._labels_get().get("kind:" + (word or "").strip().lower())

    def _label_seen_modifiers(self, tool):
        """Modifier words already in use as part of a name on this list.

        The real-word literature is blunt about the hard case: a slip between
        two ordinary words cannot be caught by distance, because detection is
        the problem and the cure is a confusion set - the candidates that could
        plausibly be meant. The only honest source for that set is the
        vocabulary the person already has, so it is mined here from their own
        records instead of being shipped in code. A word that names a kind
        somewhere on the list ("olive" in "olive oil") is a material, and a
        material can stand as its own line.
        """
        t = self.tools.get(tool) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        if not name_f:
            return set()
        out = set()
        try:
            recs = self._load(tool)
        except Exception:
            return out
        for r in recs:
            lab = str(r.get(name_f) or "").strip().lower()
            words = [w for w in re.split(r"[^a-z0-9']+", lab) if len(w) > 2]
            if len(words) > 1:
                out.update(words[:-1])
        return out

    def _modifier_kind(self, tool, word):
        """What a modifier is: "material", "describing", or None.

        Three sources in order of authority - what your answers settled, what
        your own list already shows, and last the small sets in code. The code
        sets are a starting point for a new person, never the ceiling: a
        second machine with the same list behaves like one that has answered,
        because the list is itself evidence. Where the data disagrees with the
        list, the data wins in both directions - a word this person uses to
        name a separate line is a material even when the shipped set calls it
        a size.
        """
        w = (word or "").strip().lower()
        if not w:
            return None
        if w in self.QUALIFIERS:
            kind = "describing"
        elif w in self.CONSTITUENTS:
            kind = "material"
        else:
            kind = None
        if tool and w in self._label_seen_modifiers(tool):
            kind = "material"
        return kind

    def _ask_about_the_near_name(self, tool, text, prop=None):
        """Ask when the words are one slip from exactly one name on the list
        and the repair is not that name.

        A real-word slip is where distance alone fails: "olive coil" is two
        ordinary words, not a misspelt one, so the evidence has to be a
        candidate drawn from the person's own list. With exactly one candidate
        and a repair that lands somewhere else, the repair is choosing between
        two plausible answers - and that choice belongs to the person, not to
        the model. Returns the pending reply, or None when there is nothing to
        ask about (or the repair already agrees with the candidate).
        """
        if not tool:
            return None
        t = self.tools.get(tool) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        if not name_f:
            return None
        guess = self._guess_label(tool, name_f, text)
        if not guess:
            return None
        if prop is not None and guess.lower() in prop.lower():
            return None
        return self._guess_pending(tool, text)

    # ---------- phrasing words learned from accepted repairs ----------
    def _phrasing_path(self):
        return os.path.join(self.data, "phrasing.json")

    def _phrasing_get(self):
        """Words an accepted repair already showed to be phrasing.

        _COPY_STOP is a seed, never the answer: a curated verb list is always
        one verb short, and the only honest judge of "this word carried no
        value the answer needed" is a repair the person accepted.
        """
        try:
            d = json.load(open(self._phrasing_path()))
        except Exception:
            return set()
        if isinstance(d, list):
            words = d
        elif isinstance(d, dict) and isinstance(d.get("words"), list):
            words = d["words"]
        else:
            return set()
        return set(str(x).strip().lower() for x in words if str(x).strip())

    def _phrasing_add(self, word):
        w = (word or "").strip().lower()
        if len(w) < 3:
            return
        cur = self._phrasing_get()
        if w in cur:
            return
        cur.add(w)
        tmp = self._phrasing_path() + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(sorted(cur), fh, indent=1)
            fh.write("\n")
        os.replace(tmp, self._phrasing_path())

    def _value_words(self):
        """Every token that could name a value: record names, tool nouns.

        Fingerprinted rather than rebuilt. The copy gate asks this on every
        accepted repair, so re-reading every archive each time made the one
        part of the gate whose cost grew with the person's list. A stat of the
        archives and of the learned-noun file is enough to know whether the
        answer is still current, which is what makes the cache safe: it cannot
        go stale in a way that would excuse a value the gate should keep.
        """
        key = self._values_fingerprint()
        cached = self.__dict__.get("_values_cache")
        if cached is not None and cached[0] == key:
            return cached[1]
        toks = set(self._grammar_tokens())
        for name, t in self.tools.items():
            for n in ((t.get("nouns") or {}).get("specific") or []):
                toks.add(str(n).lower())
            fields = t.get("fields") or {}
            name_f = ("item" if "item" in fields else
                      ("title" if "title" in fields else None))
            if not name_f:
                continue
            try:
                recs = self._load(name)
            except Exception:
                continue
            for r in recs:
                for w in re.split(r"[^a-z0-9']+",
                                  str(r.get(name_f) or "").lower()):
                    if len(w) > 2:
                        toks.add(w)
        self.__dict__["_values_cache"] = (key, toks)
        return toks

    def _values_fingerprint(self):
        """Cheap proof that nothing _value_words reads has changed."""
        paths = [self._learn_path()]
        for name in self.tools:
            try:
                paths.append(self._path(name))
            except Exception:
                continue
        out = []
        for p in paths:
            try:
                st = os.stat(p)
                out.append((p, st.st_mtime_ns, st.st_size))
            except OSError:
                out.append((p, 0, 0))
        return tuple(out)

    def _learn_phrasing(self, orig, prop):
        """A word an accepted repair dropped was phrasing, not a value.

        The request was answered without it, so it named no value the answer
        needed. This is the loop that ends the curation: every accepted repair
        widens the vocabulary, and nothing value-shaped is ever learned - a
        name on the list, a tool's noun or a number stays strict.
        """
        ptoks = set(re.findall(r"[a-z0-9:/]+", prop.lower()))
        keep = ptoks | self._grammar_tokens() | self._COPY_STOP
        values = None
        for o in set(re.findall(r"[a-z0-9:/]+", orig.lower())):
            if o in keep or len(o) < 3 or any(ch.isdigit() for ch in o):
                continue
            if values is None:
                values = self._value_words()
            if o in values:
                continue
            self._phrasing_add(o)

    # ---------- the loop's remembering half: a phrasing it already repaired ----
    # A capture row is training data for a cycle that has not run yet. This half
    # pays the same day: once a phrasing has been repaired and the gates accepted
    # the repair, those exact words are answered by replaying it instead of
    # asking the model again. The repair is replayed, never trusted - the answer
    # is recomputed against the store as it stands now, so a lesson that has
    # stopped being true is found false at the moment it is replayed and dropped.

    REPAIR_LIMIT = 200

    def _repairs_path(self):
        return os.path.join(self.data, "learned_repairs.json")

    def _repairs_get(self):
        if getattr(self, "_repairs_cache", None) is None:
            rows = {}
            if os.path.exists(self._repairs_path()):
                try:
                    with open(self._repairs_path()) as fh:
                        got = json.load(fh)
                    if isinstance(got, dict):
                        rows = got
                except (ValueError, OSError):
                    rows = {}
            self._repairs_cache = rows
        return self._repairs_cache

    @staticmethod
    def _repair_key(text):
        return " ".join((text or "").lower().split())

    def learned_repairs(self):
        """What this install answers without asking the model a second time.

        Most answered first, because the useful question about a lesson is not
        whether it was learned but whether it has earned its place: a phrasing
        that has answered forty times and one that answered once are both
        lessons, and only one of them is worth the room it takes.
        """
        rows = [dict(entry, phrase=key)
                for key, entry in self._repairs_get().items()]
        rows.sort(key=lambda r: (-int(r.get("used") or 0),
                                 r.get("created") or "", r["phrase"]))
        return rows

    def forget_learning(self, phrase=None):
        """Forget one lesson, or all of them when no phrase is named.

        Returns how many were actually removed, so a caller can tell a forget
        that forgot nothing from one that did. This is the owner's half of the
        loop: a lesson is the install's guess about what a phrasing meant, made
        by a model and accepted by a gate, and the person who typed it may
        simply disagree.
        """
        if phrase is None:
            n = len(self._repairs_get())
            if n:
                self._repairs_cache = {}
                self._save_repairs()
            return n
        return 1 if self._forget_repair(phrase) else 0

    def _touch_repair(self, text):
        """Count one answer a lesson gave, so the loop can be read later."""
        rows = self._repairs_get()
        entry = rows.get(self._repair_key(text))
        if entry is None:
            return None
        entry["used"] = int(entry.get("used") or 0) + 1
        entry["last"] = _now_iso()
        self._repairs_cache = rows
        self._save_repairs()
        return entry

    def _learned_repair(self, text):
        """What these exact words meant the last time the gates accepted a repair."""
        return ((self._repairs_get().get(self._repair_key(text)) or {})
                .get("repair"))

    def _save_repairs(self):
        tmp = self._repairs_path() + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(self._repairs_cache, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, self._repairs_path())

    def _remember_repair(self, text, repair, tool):
        """Keep a repaired phrasing, once the gates have accepted the repair.

        Only the exact words are stored. A lesson the model earned is not the
        owner saying what they meant, so it covers that sentence and nothing
        wider: a reworded question takes the ordinary path, and an owner's
        correction of the same question outranks it by being read first.
        """
        key = self._repair_key(text)
        if not key or not repair:
            return None
        rows = self._repairs_get()
        rows[key] = {"repair": repair, "tool": tool, "source": "decoder",
                     "created": _now_iso(), "used": 0, "last": None}
        if len(rows) > self.REPAIR_LIMIT:
            # a store that keeps every typo forever is a curation problem
            # wearing a learning problem's clothes. The least used go first and
            # age only breaks ties, because a phrasing this person retypes is
            # the evidence that it is still theirs to need.
            old = sorted(rows, key=lambda k: (int(rows[k].get("used") or 0),
                                              rows[k].get("created") or ""))
            for k in old[:len(rows) - self.REPAIR_LIMIT]:
                rows.pop(k, None)
        self._repairs_cache = rows
        self._save_repairs()
        return rows[key]

    def _forget_repair(self, text):
        """Drop a lesson, because it stopped being true or the owner said so."""
        rows = self._repairs_get()
        if rows.pop(self._repair_key(text), None) is None:
            return False
        self._repairs_cache = rows
        self._save_repairs()
        return True

    def _replay_repair(self, text, repair):
        """Answer these words the way the accepted repair answered them.

        Returns the answer, or None when the repair no longer holds: the name
        was deleted, the tool grew a field, the words now point somewhere else.
        The refusal to answer is a refusal either way, so the caller falls back
        to the ordinary path rather than serving a stale answer.
        """
        self._in_fallback = True
        try:
            r2 = self._handle(repair)
        finally:
            self._in_fallback = False
        if r2.get("status") == "abstain":
            self._forget_repair(text)
            return None
        claimed = self._claimed_tool(text)
        if claimed and r2.get("tool") and r2.get("tool") != claimed:
            self._forget_repair(text)
            return None
        r2["proposed_by"] = "learned repair"
        r2["original"] = text
        self._touch_repair(text)
        return r2

    def _capture_event(self, text, reason, verdict, proposal=None,
                       replay=None):
        """One capture point, naming the user the row belongs to.

        Consolidation counts distinct people, and the writer is the only place
        that knows who. Keeping every capture point in one call is also what
        stops the next one from forgetting the field.
        """
        return capture.record(text, reason, verdict, proposal, replay,
                              user=self.user)

    # ---------- the organisation layer: phrasing that crosses people ----------
    # These are policy, not data: one person is not an organisation, and one
    # person's five uses are not a group's habit.
    ORG_MIN_USERS = 3
    ORG_MIN_USES = 5
    # forgetting is mandatory: a word nobody has needed for half a year stops
    # excusing a drop, because the language moved on without it
    ORG_EXPIRE_DAYS = 180

    def _state_path(self):
        return (os.environ.get("REBAR_STATE")
                or os.path.expanduser("~/.rebar/state.json"))

    def _state_get(self):
        try:
            d = json.load(open(self._state_path()))
        except Exception:
            return {}
        return d if isinstance(d, dict) else {}

    def _state_set(self, key, value):
        d = self._state_get()
        if value is None:
            d.pop(key, None)
        else:
            d[key] = value
        p = self._state_path()
        parent = os.path.dirname(p)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(d, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, p)

    def _org_name(self):
        """Which organisation this workspace belongs to, or None.

        The environment wins so a unit file can set it, the state file keeps it
        across a restart, and unset means there is no org layer at all rather
        than an empty one that answers questions it has no evidence for.
        """
        name = (os.environ.get("REBAR_ORG") or "").strip()
        if not name:
            name = str(self._state_get().get("org") or "").strip()
        if not name:
            return None
        # the name becomes a directory, so it may not carry a path
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")
        return safe or None

    def set_org(self, name):
        """Bind this workspace to an organisation, or clear the binding."""
        n = (name or "").strip()
        self._state_set("org", n or None)
        return {"state_org": n or None,
                "env_org": (os.environ.get("REBAR_ORG") or "").strip() or None,
                "effective": self._org_name()}

    def _org_dir(self):
        n = self._org_name()
        return os.path.join(self.root, "orgs", n) if n else None

    def _org_phrasing_path(self):
        d = self._org_dir()
        return os.path.join(d, "phrasing.json") if d else None

    def _org_pending_path(self):
        d = self._org_dir()
        return os.path.join(d, "pending.json") if d else None

    def _org_entries(self):
        p = self._org_phrasing_path()
        if not p:
            return {}
        try:
            d = json.load(open(p))
        except Exception:
            return {}
        words = d.get("words") if isinstance(d, dict) else None
        return words if isinstance(words, dict) else {}

    def _org_phrasing_get(self):
        """Organisation words this person may use, with value words removed.

        The filter runs on read, not on promotion, because promotion cannot
        know whose workspace will read the word next: an org word that names a
        value inside one workspace must not excuse dropping that value there.
        """
        ents = self._org_entries()
        if not ents:
            return set()
        values = self._value_words()
        return set(w for w in ents
                   if w not in values
                   and not any(ch.isdigit() for ch in w)
                   and not self._org_is_stale(ents[w]))

    def _stale(self, entry, days):
        """Whether a dated entry has gone unused long enough to forget.

        An entry without a readable date is kept: promote_word always stamps
        one, so a hand-written entry is deliberate and outlives the clock. A
        missing date is never evidence of age.
        """
        if not isinstance(entry, dict):
            return False
        last = str(entry.get("last") or "").strip()
        if not last:
            return False
        try:
            when = time.mktime(time.strptime(last, "%Y-%m-%d"))
        except Exception:
            return False
        return (time.time() - when) > int(days) * 86400

    def _org_is_stale(self, entry):
        """The organisation layer's retention, as one use of _stale."""
        return self._stale(entry, self.ORG_EXPIRE_DAYS)

    def _org_prune(self):
        """Remove expired words. Operator command, never the request path."""
        ents = self._org_entries()
        if not ents:
            return 0
        kept = dict((w, v) for w, v in ents.items()
                    if not self._org_is_stale(v))
        gone = len(ents) - len(kept)
        if gone:
            self._org_save(kept)
        return gone

    def _phrasing_keep(self):
        """Both learned halves of "this word was phrasing": person, then org."""
        return self._phrasing_get() | self._org_phrasing_get()

    def _dropped_words(self, text, proposal, values=None):
        """Words a repair dropped that carried no value, by the gate's rule."""
        ptoks = set(re.findall(r"[a-z0-9:/]+", (proposal or "").lower()))
        keep = ptoks | self._grammar_tokens() | self._COPY_STOP
        if values is None:
            values = self._value_words()
        out = []
        for o in set(re.findall(r"[a-z0-9:/]+", (text or "").lower())):
            if o in keep or len(o) < 3 or any(ch.isdigit() for ch in o):
                continue
            if o in values:
                continue
            out.append(o)
        return out

    def _all_value_words(self):
        """Value words across every workspace in this root.

        Consolidation runs off the request path, so it can afford the sweep. A
        word that is an item on anybody's list must not become organisation
        phrasing, because this layer is exactly what tells the copy gate that a
        dropped word was filler.
        """
        toks = set(self._grammar_tokens())
        for t in self.tools.values():
            for n in ((t.get("nouns") or {}).get("specific") or []):
                toks.add(str(n).lower())
        base = os.path.join(self.root, "users")
        try:
            uids = sorted(os.listdir(base))
        except Exception:
            uids = []
        for uid in uids:
            for t in self.tools.values():
                fields = t.get("fields") or {}
                name_f = ("item" if "item" in fields else
                          ("title" if "title" in fields else None))
                if not name_f:
                    continue
                ap = os.path.join(base, uid, t.get("archive") or "")
                try:
                    recs = json.load(open(ap))
                except Exception:
                    continue
                if not isinstance(recs, list):
                    continue
                for r in recs:
                    for w in re.split(r"[^a-z0-9']+",
                                      str(r.get(name_f) or "").lower()):
                        if len(w) > 2:
                            toks.add(w)
        return toks

    def consolidate(self, rows=None, journal=None, min_users=None,
                    min_uses=None):
        """Count what accepted repairs dropped, per distinct person.

        Recurrence gates the count: one person's one repair says nothing about
        a group, so a word needs several people and several uses before it is
        even proposed. This writes proposals only. Promotion is a separate
        reviewed step, because a layer that rewrites itself is a layer nobody
        audits.
        """
        mu = self.ORG_MIN_USERS if min_users is None else int(min_users)
        mn = self.ORG_MIN_USES if min_uses is None else int(min_uses)
        if self._org_name() is None:
            return {"org": None, "reason": "no org configured",
                    "candidates": [], "written": None}
        expired = self._org_prune()
        if rows is None:
            rows = capture.read(journal or None)
        people, uses = {}, {}
        for r in rows:
            if not isinstance(r, dict) or r.get("verdict") != capture.ACCEPTED:
                continue
            text = (r.get("text") or "").strip()
            prop = (r.get("proposal") or "").strip()
            if not text or not prop:
                continue
            who = str(r.get("user") or "").strip()
            for w in self._dropped_words(text, prop):
                uses[w] = uses.get(w, 0) + 1
                if who:
                    people.setdefault(w, set()).add(who)
        values = self._all_value_words()
        promoted = self._org_entries()
        cands = []
        for w in sorted(uses):
            if w in promoted or w in values:
                continue
            who = people.get(w) or set()
            if len(who) < mu or uses[w] < mn:
                continue
            cands.append({"word": w, "users": len(who), "uses": uses[w],
                          "lineage": sorted(who)})
        p = self._org_pending_path()
        d = os.path.dirname(p)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"candidates": cands}, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, p)
        return {"org": self._org_name(), "reason": None,
                "rows": len(rows), "considered": len(uses),
                "min_users": mu, "min_uses": mn,
                "candidates": cands, "written": p,
                "promoted": len(promoted), "expired": expired,
                "routines": self.consolidate_routines()}

    def promote_word(self, word):
        """Move one proposal into the layer, with the lineage behind it."""
        w = (word or "").strip().lower()
        if self._org_name() is None:
            return {"ok": False, "reason": "no org configured"}
        p = self._org_pending_path()
        try:
            d = json.load(open(p))
        except Exception:
            d = {}
        cands = [c for c in (d.get("candidates") or []) if isinstance(c, dict)]
        hit = next((c for c in cands if str(c.get("word")) == w), None)
        if hit is None:
            return {"ok": False, "reason": "not a pending candidate",
                    "pending": [c.get("word") for c in cands]}
        ents = self._org_entries()
        day = time.strftime("%Y-%m-%d")
        prev = ents.get(w) if isinstance(ents.get(w), dict) else {}
        ents[w] = {"users": int(hit.get("users") or 0),
                   "uses": int(hit.get("uses") or 0),
                   "first": prev.get("first") or day,
                   "last": day,
                   "lineage": sorted(str(x) for x in
                                     (hit.get("lineage") or []))}
        self._org_save(ents)
        rest = [c for c in cands if str(c.get("word")) != w]
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"candidates": rest}, fh, indent=1)
            fh.write("\n")
        os.replace(tmp, p)
        return {"ok": True, "word": w, "users": ents[w]["users"],
                "uses": ents[w]["uses"], "lineage": ents[w]["lineage"]}

    def revoke_word(self, word):
        """Take a word out of the layer. Effective on the next turn."""
        w = (word or "").strip().lower()
        if self._org_name() is None:
            return {"ok": False, "reason": "no org configured"}
        ents = self._org_entries()
        if w not in ents:
            return {"ok": False, "reason": "not in the layer"}
        del ents[w]
        self._org_save(ents)
        return {"ok": True, "word": w, "remaining": len(ents)}

    def _org_save(self, ents):
        p = self._org_phrasing_path()
        if not p:
            return
        d = os.path.dirname(p)
        if d and not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"version": 1, "words": dict(sorted(ents.items()))},
                      fh, indent=1)
            fh.write("\n")
        os.replace(tmp, p)

    def org_report(self):
        """What the layer holds, for the operator command."""
        ents = self._org_entries()
        return {"org": self._org_name(), "root": self._org_dir(),
                "count": len(ents), "words": dict(sorted(ents.items()))}

    # ---------- routines: where a word actually gets filed ----------
    # A routine is the one habit this registry can hold without inventing a
    # value: it answers WHICH tool, never WHAT the fields say. That is why it
    # can exist at all. Every field the plan wanted to fill from repetition is
    # a value the person states, so filling one would be a guess about content;
    # which cabinet a word lives in is not content, it is where it was put.
    ROUTINE_MIN = 3        # consistent filings before a routine exists
    ROUTINE_SHARE = 0.6    # the top tool must own this much of the evidence
    ROUTINE_DAYS = 180     # a filing older than this is forgotten
    ROUTINE_MIN_LEN = 4    # shorter words name nothing on their own

    def _routines_path(self):
        return os.path.join(self.data, "routines.json")

    def _routines_get(self):
        try:
            with open(self._routines_path()) as fh:
                d = json.load(fh)
        except Exception:
            return {}
        if not isinstance(d, dict):
            return {}
        r = d.get("routines")
        return r if isinstance(r, dict) else {}

    def _routines_save(self, routines):
        d = {"version": 1, "derived": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "routines": dict(sorted((routines or {}).items()))}
        p = self._routines_path()
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump(d, fh, indent=1, sort_keys=False)
            fh.write("\n")
        os.replace(tmp, p)

    def _org_routines_path(self):
        d = self._org_dir()
        return os.path.join(d, "routines.json") if d else None

    def _org_routines_get(self):
        p = self._org_routines_path()
        if not p:
            return {}
        try:
            with open(p) as fh:
                d = json.load(fh)
        except Exception:
            return {}
        r = (d or {}).get("routines") if isinstance(d, dict) else None
        return r if isinstance(r, dict) else {}

    def _org_routines_save(self, routines):
        p = self._org_routines_path()
        if not p:
            return
        parent = os.path.dirname(p)
        if parent and not os.path.isdir(parent):
            os.makedirs(parent, exist_ok=True)
        tmp = p + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"version": 1,
                       "derived": time.strftime("%Y-%m-%dT%H:%M:%S"),
                       "routines": dict(sorted((routines or {}).items()))},
                      fh, indent=1)
            fh.write("\n")
        os.replace(tmp, p)

    def _routine_is_stale(self, entry):
        return self._stale(entry, self.ROUTINE_DAYS)

    def _route_words(self):
        """Document words this registry already routes, so a routine cannot
        shadow them."""
        out = set()
        for t in self.tools.values():
            for w in ((t.get("nouns") or {}).get("specific") or []):
                out.add(str(w).lower())
        return out

    def _count_filings(self, name, records, out, uid=None, today=None):
        """Count (word -> tool) filings from one tool's records."""
        t = self.tools.get(name) or {}
        fields = t.get("fields") or {}
        name_f = ("item" if "item" in fields else
                  ("title" if "title" in fields else None))
        if not name_f:
            return
        skip = self._route_words()
        for r in records or []:
            if not isinstance(r, dict):
                continue
            when = str(r.get("date") or r.get("created") or "")[:10]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", when):
                when = today
            words = set(w for w in re.split(
                r"[^a-z0-9']+", str(r.get(name_f) or "").lower()) if w)
            for tok in words:
                if (len(tok) < self.ROUTINE_MIN_LEN
                        or tok in self._COPY_STOP or tok in skip
                        or tok in self.QUALIFIERS
                        or tok in self.CONSTITUENTS
                        or any(ch.isdigit() for ch in tok)):
                    continue
                ent = out.setdefault(tok, {}).setdefault(
                    name, {"n": 0, "last": "", "users": []})
                ent["n"] += 1
                if when > ent["last"]:
                    ent["last"] = when
                if uid and uid not in ent["users"]:
                    ent["users"].append(uid)

    def derive_routines(self):
        """Learn where this workspace files a word, from its own records.

        Three consistent filings, most of the evidence on one tool, freshness
        inside the window, and only words long enough to name something. Words
        the registry already routes are skipped, so a routine cannot shadow a
        keyword or a noun: it answers only where nothing else did.
        """
        out = {}
        today = time.strftime("%Y-%m-%d")
        for name in self.tools:
            try:
                recs = self._load(name)
            except Exception:
                recs = []
            self._count_filings(name, recs, out, today=today)
        self._routines_save(out)
        return out

    def consolidate_routines(self):
        """The organisation half: a word several people file the same way.

        A routine crosses people only on the same floor as a phrasing word, so
        one person's filing is never read as a group's convention, and an
        ambiguous word is dropped rather than averaged.
        """
        if self._org_name() is None:
            return {"org": None, "reason": "no org configured",
                    "routines": 0, "written": None}
        base = os.path.join(self.root, "users")
        try:
            uids = sorted(os.listdir(base))
        except Exception:
            uids = []
        today = time.strftime("%Y-%m-%d")
        out = {}
        for uid in uids:
            for name, t in self.tools.items():
                ap = os.path.join(base, uid, t.get("archive") or "")
                try:
                    with open(ap) as fh:
                        recs = json.load(fh)
                except Exception:
                    continue
                if isinstance(recs, list):
                    self._count_filings(name, recs, out, uid=uid, today=today)
        keep = {}
        for tok, per in out.items():
            tools = {}
            for tname, ent in per.items():
                if (len(ent.get("users") or []) >= self.ORG_MIN_USERS
                        and ent.get("n", 0) >= self.ORG_MIN_USES):
                    tools[tname] = ent
            if tools:
                keep[tok] = tools
        self._org_routines_save(keep)
        return {"org": self._org_name(), "routines": len(keep),
                "written": self._org_routines_path()}

    def _routine_tool(self, toks):
        """The tool this person files this word under, when only one tool fits.

        Reached only after every keyword, noun and slip has failed, so a stated
        tool always wins. A word needs the floor, most of its evidence on one
        tool, freshness, and a newest filing that agrees with the majority: a
        filing that contradicts it suspends the routine instead of being
        averaged away. Two words implying two tools means neither is settled,
        and the answer stays nothing.
        """
        implied = {}
        for get in (self._routines_get, self._org_routines_get):
            d = get() or {}
            for tok in toks:
                ent = d.get(tok)
                if not isinstance(ent, dict) or not ent:
                    continue
                live = dict((t, v) for t, v in ent.items()
                            if isinstance(v, dict)
                            and not self._routine_is_stale(v))
                if not live:
                    continue
                total = sum(int(v.get("n") or 0) for v in live.values())
                top = max(live, key=lambda t: int(live[t].get("n") or 0))
                n = int(live[top].get("n") or 0)
                newest = max(sorted(live),
                             key=lambda t: str(live[t].get("last") or ""))
                if (n < self.ROUTINE_MIN or total <= 0
                        or float(n) / total < self.ROUTINE_SHARE
                        or newest != top):
                    continue
                implied[tok] = top
            if implied:
                # a person's own filing settles it; the organisation answers
                # only for words this person has never filed
                break
        tools = set(implied.values())
        return tools.pop() if len(tools) == 1 else None

    def routine_report(self):
        mine = self._routines_get()
        return {"user": self.user, "routines": len(mine),
                "org": self._org_name(),
                "org_routines": len(self._org_routines_get()),
                "words": dict(sorted(mine.items()))}

    def metrics(self):
        """What the organ has learned about this workspace, as counts only.

        Every number here is a count of something already on disk, so the
        report cannot claim more than the files support. Request text lives in
        the journal and is never copied into this structure: the point is to
        see the shape of the learning, not to re-read what was asked.
        """
        records = {}
        for name in sorted(self.tools):
            try:
                records[name] = len(self._load(name))
            except Exception:
                records[name] = 0
        try:
            users = len(os.listdir(os.path.join(self.root, "users")))
        except Exception:
            users = 1
        ents = self._org_entries()
        rows = capture.read()
        by = {}
        for r in rows:
            if isinstance(r, dict):
                k = str(r.get("verdict") or "unknown")
                by[k] = by.get(k, 0) + 1
        return {"user": self.user,
                "org": self._org_name(),
                "users": users,
                "records": dict((k, v) for k, v in records.items() if v),
                "records_total": sum(records.values()),
                "labels": len(self._labels_get()),
                "phrasing": len(self._phrasing_get()),
                "learned": len(self._learn_get()),
                "org_words": len(ents),
                "org_expired": len([w for w in ents
                                    if self._org_is_stale(ents[w])]),
                "journal_rows": len(rows),
                "journal": dict(sorted(by.items()))}

    # ---------- the moment check: did a candidate win where you reacted -------
    # Songe's gate asks its own model to judge, because a proxy has no outcome
    # to read. This engine does: the journal row already records whether the
    # proposal was accepted or refused. So the judge here is the record, and
    # the comparison is between two decisions of the same engine rather than
    # between two pieces of prose.
    CHECK_MIN_MOMENTS = 5
    CHECK_MAX_MOMENTS = 24
    CHECK_PER_TEXT = 3

    @staticmethod
    def decision_key(r):
        """A comparable fingerprint of one turn's decision, or None.

        Deliberately coarse: the tool, the action and the stated fields. That
        is what "same decision" means to a person reading the journal, and it
        survives the wording differences that a decoder retrain introduces.
        """
        if not isinstance(r, dict):
            return None
        if r.get("status") == "abstain":
            return ("abstain", r.get("reason"))
        rec = r.get("record") or r.get("changes") or {}
        fields = tuple(sorted((str(k), str(v)) for k, v in rec.items()
                              if not str(k).startswith("_")
                              and str(k) not in ("id", "ts", "created")))
        return (r.get("tool"), r.get("action"), fields)

    def moment_set(self, rows=None, journal=None, limit=None, per_text=None):
        """Held out moments: journal rows that carry a hard outcome.

        A moment is one request the organ reacted to, together with the
        proposal that was recorded beside it. Only rows with both are
        measurable, because the check compares the two decisions. The set is
        ordered by time and capped per request and in total, so two people
        running the check over the same journal score the same moments in the
        same order, which is the property that makes a gate a gate.
        """
        lim = self.CHECK_MAX_MOMENTS if limit is None else int(limit)
        pt = self.CHECK_PER_TEXT if per_text is None else int(per_text)
        if rows is None:
            rows = capture.read(journal or None)
        usable = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            text = str(r.get("text") or "").strip()
            prop = str(r.get("proposal") or "").strip()
            if not text or not prop:
                continue
            if r.get("verdict") not in ("accepted", "rejected",
                                       "copy_rejected"):
                continue
            usable.append({"ts": float(r.get("ts") or 0), "text": text,
                           "proposal": prop, "verdict": r.get("verdict"),
                           "reason": r.get("reason")})
        usable.sort(key=lambda m: (m["ts"], m["text"]))
        seen, out = {}, []
        for m in usable:
            key = " ".join(m["text"].lower().split())
            if seen.get(key, 0) >= pt:
                continue
            seen[key] = seen.get(key, 0) + 1
            out.append(m)
            if len(out) >= lim:
                break
        return out

    def moment_score(self, moments, replay):
        """Wins and losses for a candidate, judged by the record.

        `replay(text)` returns a decision key. For every moment the candidate
        is run on the raw request and the recorded proposal is run the same
        way. Landing on the recorded proposal is a win where the record says
        that landing was right, and a loss where the record says it was wrong
        and the candidate repeats it. Nothing is invented; a row the engine
        cannot measure is counted as skipped rather than guessed at.

        Refuses under CHECK_MIN_MOMENTS because a gate that decides on three
        moments is not a gate, and Songe reaches the same floor from the other
        direction.
        """
        wins = losses = skipped = 0
        detail = []
        for m in moments:
            want = replay(m["proposal"])
            got = replay(m["text"])
            if want is None or got is None:
                skipped += 1
                continue
            agreed = (got == want)
            right = (m.get("verdict") == "accepted")
            if agreed == right:
                wins += 1
            else:
                losses += 1
                detail.append({"text": m.get("text"),
                               "verdict": m.get("verdict"),
                               "expected": want, "got": got})
        measured = wins + losses
        refused = measured < self.CHECK_MIN_MOMENTS
        return {"wins": wins, "losses": losses, "measured": measured,
                "skipped": skipped,
                "decision": ("refuse" if refused else
                             ("serve" if wins > losses else "hold")),
                "detail": detail[:20]}

    @staticmethod
    def _edit_le(a, b, k):
        """True when damerau(a, b) <= k (band early-exit). A transposition
        counts as ONE edit - the commonest keyboard slip (sepnt -> spent)
        is a repair, not a hallucination."""
        if a == b:
            return True
        if abs(len(a) - len(b)) > k:
            return False
        prev = list(range(len(b) + 1))
        pprev = None
        for i, ca in enumerate(a, 1):
            cur = [i]
            row_min = i
            for j, cb in enumerate(b, 1):
                v = min(prev[j] + 1, cur[j - 1] + 1,
                        prev[j - 1] + (ca != cb))
                if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                    v = min(v, pprev[j - 2] + 1)
                cur.append(v)
                if v < row_min:
                    row_min = v
            if row_min > k:
                return False
            pprev, prev = prev, cur
        return prev[-1] <= k

    def _named_by_noun(self, t, low):
        """True when one of the tool's own specific nouns names it here."""
        return any(_noun_rx(w).search(low)
                   for w in ((t.get("nouns") or {}).get("specific") or []))

    def _stored_title(self, tool, low):
        """The title `tool` holds that a possessive in the turn names, or "".

        "forget my test topic", "delete my drill bit size": the stored title is
        the evidence, exactly as it is for a question. The registry only stocks
        nouns for topics it decided in advance, so a topic the person invented
        would otherwise be reachable for reading and unreachable for
        forgetting.
        """
        if not re.search(r"\b(?:my|our)\b", low):
            return ""
        m = re.search(r"\b(?:my|our)\s+(.+?)\s*(?:\b(?:to|as|into|is|was)\b"
                      r"|[?.!]|$)", low)
        if not m:
            return ""
        topic = set(re.findall(r"[a-z0-9]+", m.group(1)))
        if not topic:
            return ""
        for r in self._read(tool):
            title = str(r.get("title", "")).strip()
            if title and topic == set(re.findall(r"[a-z0-9]+", title.lower())):
                return title
        return ""

    def route(self, text):
        low = text.lower()
        toks = [w for w in re.split(r"[^a-z0-9:/]+", low) if w]
        uniq = self._distinctive_kws()
        # resolve() runs after route() in the same turn, and the exact title a
        # turn names is that record's identity, so carry the per-tool answer
        # across instead of re-deriving it there
        self._turn_titles = {}
        # resolution needs the sentence too: a tie is only a tie when the turn
        # could not tell the records apart, and only the text knows that
        self._turn_text = low
        hits = {}
        for name, t in self.tools.items():
            # weighted v3: length-weighted - a keyword's evidence scales
            # with its length (a 27-char full-name handle is far more
            # specific than a 4-char token like 'unit'). Strong (name)
            # hits still weigh 2x base, distinctive-token 1.5x, shared 1x
            n = 0.0
            strong = t.get("strong_keywords", [])
            for k in t["keywords"]:
                if _kw_rx(k).search(low):
                    n += (1.5 if k in uniq else 1.0) * len(k)
            exact = set()
            for k in strong:
                if _kw_rx(k).search(low):
                    n += 2.0 * len(k)
                    exact.add(k)
            # A tool's own name outranks a strong keyword, because a name is as
            # close as a sentence gets to an instruction about where to look.
            # "how much did i spend in my ledger" names the ledger and only
            # implies spending, and the topic word used to win; a tool that
            # cannot answer the shape then says what it can do instead of
            # letting a different tool guess at what was meant.
            for form in _name_forms(name):
                if _kw_rx(form).search(low):
                    n += 2.5 * len(form)
            # A slip only counts where the tool is otherwise named, by an
            # exact keyword or by one of its own nouns: "does" is one slip
            # from "dose", and a question about giraffes must not reach the
            # medicine cabinet on that alone. So ask that FIRST and skip the
            # slip scan for the tools the answer cannot be about: the scan
            # walks an edit matrix per token per keyword, and it was 38% of
            # the whole turn for evidence that was then thrown away.
            if not n and not self._named_by_noun(t, low):
                # A tool whose contract says its topics come from the store is
                # named by the titles it actually holds. This was spelled
                # "name == facts", which turned the one true statement about
                # invented topics into a special case for one tool. The
                # declaration is the contract, so every store tool answers to
                # it, including the ones added after this line was written.
                if (t.get("capability") or {}).get("topics_from") != "stored":
                    continue
                stored = self._stored_title(name, low)
                if not stored:
                    continue
                self._turn_titles[name] = stored
                # a stored title is this tool's own evidence. Weight it like a
                # strong keyword of its own length, so a topic the person
                # invented reaches the store instead of the web.
                n += 2.0 * len(stored)
            fuzzy = 0.0
            for k in strong:
                if k in exact:
                    continue
                # One slip of the keyboard is still this keyword's evidence,
                # at half weight: "sped"/"speend"/"spned" are "spend", and
                # without this a misspelt query verb lost the tool entirely
                # and the decoder then answered a TRUNCATED version of the
                # question. Exactly one edit, never two - two slips reach
                # ordinary words ("eating" is two from "meeting") - and weak
                # keywords get no tolerance at all.
                if len(k) >= 4 and " " not in k and any(
                        _one_slip(w, k) for w in toks):
                    fuzzy += 1.0 * len(k)
            if fuzzy:
                n += fuzzy
            if n:
                hits[name] = n
        if not hits:
            # Nothing matched exactly, which is the only place fuzz may speak
            # about WEAK keywords: when a tool is already named, its real
            # vocabulary decides and a guess must not add a second tool. Two
            # tiers, because length is the whole risk. At seven letters and up
            # ordinary words rarely collide, so one slip stands alone and must
            # name exactly one tool ("shoppng" is "shopping"). Below seven the
            # colliding pairs are everywhere ("rules" is one slip from
            # "roles"), so a short keyword only counts when the tool is also
            # named by one of its own nouns: that keeps "novle" reachable
            # beside "dune" while a probe for the system prompt still reaches
            # nothing.
            near_hits = {}
            short_hits = {}
            for name, t in self.tools.items():
                n = 0.0
                for k in t["keywords"]:
                    if " " in k or ":" in k:
                        continue
                    if len(k) >= 7:
                        if any(len(w) >= 7 and _one_edit(w, k) for w in toks):
                            n += len(k)
                    elif len(k) >= 4:
                        if any(len(w) >= 4 and _one_edit(w, k) for w in toks):
                            short_hits[name] = (short_hits.get(name, 0.0)
                                                + 0.5 * len(k))
                if n:
                    near_hits[name] = n
            if len(near_hits) == 1:
                hits.update(near_hits)
            elif not near_hits:
                for name, sc in short_hits.items():
                    t = self.tools.get(name) or {}
                    named = any(_noun_rx(w).search(low)
                                for w in ((t.get("nouns") or {})
                                          .get("specific") or []))
                    if named:
                        hits[name] = sc
        if not hits:
            # Nothing in the registry names a tool, which is the only place a
            # routine may speak: where a keyword or a noun already answered, the
            # stated vocabulary decides and a habit must not overrule it. A
            # routine does not choose where a word goes, it remembers where it
            # went.
            r = self._routine_tool(toks)
            if r:
                return r
            return None
        top = max(hits.values())
        best = [n for n, v in hits.items() if v == top]
        if len(best) > 1:
            return {"ambiguous_tools": best}
        return best[0]

    # ---------- typed extraction (generic across tools) ----------
    def ex_date(self, text):
        m = RE_ISO.search(text)
        if m:
            return m.group(1)
        # numeric dd/mm/yy (project convention, day-first) - previously
        # silently dropped, leaving dateless meeting records
        m2 = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\b", text)
        if m2:
            dd, mm, yy = (int(m2.group(1)), int(m2.group(2)),
                          int(m2.group(3)))
            yy += 2000 if yy < 100 else 0
            if 1 <= mm <= 12 and 1 <= dd <= 31:
                return "%04d-%02d-%02d" % (yy, mm, dd)
        low = text.lower()
        for w, d in WEEK.items():
            if re.search(r"\b%s\b" % w, low):
                return d
        return None

    def stated_since(self, text):
        """The instant a stated fact began, when the sentence says when.

        "I have lived in Montevideo since 2019" is not a fact about this
        afternoon: it was true in 2019 and still is. Every fact the owner taught
        was dated from the moment they taught it, so a question about what was
        believed in 2020 answered that nothing was, about a sentence that said
        2019 in it.

        The period's first day is the instant, and that is the safe edge rather
        than a precise claim: something true "since 2019" is true at any moment
        of 2019, and dating it to the end of the year would make a question about
        the middle of it miss a fact that was already true.
        """
        m = STATED_SINCE_RE.search((text or "").lower())
        if not m:
            return None
        year = int(m.group(2))
        if not 1900 <= year <= 2100:
            return None
        month = STATED_MONTHS.get((m.group(1) or "")[:3], 1)
        return "%04d-%02d-01T00:00:00.000000" % (year, month)

    def ex_time(self, text):
        m = RE_TIME.search(text.lower())
        if m:
            return parse_time(m.group(1))
        return None

    def ex_money(self, text):
        m = RE_MONEY.search(text.lower())
        if m:
            return float(m.group(1) or m.group(2))
        return None

    def ex_person(self, text):
        names = self._person_names(text)
        return names[0] if names else None

    def ex_person_all(self, text):
        """Every person named in the request: the 'with X' anchor plus any
        'and Y' / ', Y' continuations. Multi-person questions are conditions
        that must ALL hold ('with Nina and Leo' is a joint meeting)."""
        return self._person_names(text)

    def _person_names(self, text):
        """People named after the 'with' anchor, in the case they were typed.

        A capital is tried first, because it is the product's oldest signal that
        a token is a name. It is not the only signal, and treating it as the
        only one cost the person their own words: `schedule a meeting with isla`
        matched nothing, so `who` stayed empty and the meeting was written for
        nobody - a record that answers a narrower request than the one made, in
        silence. The anchor is what says the next token is who the meeting is
        with, so a lower-case token counts unless it is one of the words that
        never names a person.
        """
        names = []
        m = RE_PERSON.search(text)
        if m:
            names.append(m.group(1))
            rest = text[m.end():]
        else:
            m = RE_PERSON_ANY.search(text)
            if not m or m.group(1).lower() in _NOT_A_PERSON:
                return names
            names.append(m.group(1))
            rest = text[m.end():]
        while True:
            m2 = re.match(r"(?:\s*,\s*(?:and\s+)?|\s+and\s+)([^\W\d_]{2,})",
                          rest)
            if not m2:
                break
            word = m2.group(1)
            if word[:1].isupper() or word.lower() not in _NOT_A_PERSON:
                names.append(word)
            rest = rest[m2.end():]
        return names

    def ex_place(self, text):
        m = RE_PLACE.search(text)
        if not m:
            return None
        p = (m.group(1) or m.group(2)).strip()
        for stop in (" on ", " at ", " with ", " to ", " for ", " from "):
            p = p.split(stop)[0].strip()
        rm = re.match(r"room\s+([a-z])$", p.lower())
        if rm:
            p = "Room %s" % rm.group(1).upper()
        return p

    def ex_number(self, text):
        m = RE_NUM.search(text)
        if m:
            return int(m.group(1))
        return None

    def ex_boolean(self, text):
        low = text.lower()
        for w in ("bought", "done", "paid", "complete", "finished"):
            if w in low:
                return True
        return None

    def ex_value(self, text):
        # the fact's content: the text after the copula. The pattern runs on
        # the original casing so values keep names capitalized.
        # questions are not teachings: "what is my sister" must not extract
        # "my sister" as a value (it would AND-filter the answer out)
        if re.match(r"\s*(what|who|when|where|why|how|which)\b",
                    text, re.IGNORECASE):
            return None
        m = re.search(r"\b(?:is|are|was|were)\s+(.+)$", text, re.IGNORECASE)
        if not m:
            return None
        v = m.group(1).strip().strip(".,;:!?")
        # trailing politeness is not part of the taught value
        v = re.sub(r"[,\s]*(?:please|thanks|thank you)\s*$", "", v,
                   flags=re.IGNORECASE).strip()
        return v or None

    def ex_source(self, text):
        # provenance for user-taught facts: this path only ever records
        # what the user personally stated
        return "user"

    def ex_keyword(self, text, tool):
        t = self.tools[tool]
        nouns = t.get("nouns", {})
        low = text.lower()
        spec = [w for w in nouns.get("specific", []) if _noun_rx(w).search(low)]
        gen = [w for w in nouns.get("generic", []) if _noun_rx(w).search(low)]
        return {"specific": spec, "generic": gen}

    @staticmethod
    def _anchored(base, anchor, text):
        """(value, start, end) of an anchored field extraction: the value
        named by the anchor word ('base 10', 'a=2', 'location Paris').
        The span covers anchor+value so extract() can strip it."""
        # try every anchor occurrence: single-letter anchors ('a=2')
        # collide with the article 'a' and must fall through to the
        # occurrence that actually names a value. One separator word
        # ('base of 10', 'a=2', 'location: Paris') is allowed, and an
        # underscored arg name matches its spaced spelling
        # ('initial_velocity' <-> 'initial velocity')
        arx = re.escape(anchor).replace("_", "[_ ]+")
        for m in re.finditer(r"\b%s\b\s*(?:(?:of|is|=|:)\s*)?" % arx,
                             text, re.IGNORECASE):
            rest = text[m.end():]
            lstripped = rest.lstrip()
            off = m.end() + (len(rest) - len(lstripped))
            if base == "number":
                vm = re.match(r"-?\d+(?:\.\d+)?", lstripped)
                if not vm:
                    w = re.match(r"[a-z]+", lstripped, re.IGNORECASE)
                    if w and w.group(0).lower() in NUM_WORDS:
                        n = NUM_WORDS[w.group(0).lower()]
                        return (n, m.start(), off + len(w.group(0)))
            elif base == "boolean":
                vm = re.match(r"(true|false|yes|no|on|off)\b",
                              lstripped, re.IGNORECASE)
            else:
                vm = re.match(r"[a-z0-9][a-z0-9 .'+-]*?"
                              r"(?=\s+(?:and|with|where|for|given|using|of)\b"
                              r"|[,.!?;]|$)",
                              lstripped, re.IGNORECASE)
            if vm:
                vraw = vm.group(0)
                if base == "number":
                    f = float(vraw)
                    v = int(f) if f == int(f) else f
                elif base == "boolean":
                    v = vraw.lower() in ("true", "yes", "on")
                else:
                    v = vraw.strip()
                    if not v:
                        continue
                return (v, m.start(), off + len(vraw))
        return None

    def extract(self, text, tool):
        """Extract every declared field of the tool from the text."""
        out = {}
        t = self.tools[tool]
        stripped = text
        # contract v2 anchored fields first: "number@base" = the number
        # named by the word 'base' ("base 10", "a=2"). Anchored matches
        # are stripped from the text so the generic extractors never
        # double-consume them ("base 10 and height 5" is 2 numbers, not
        # 1 number + junk)
        for field, ftype in t["fields"].items():
            if "@" not in ftype:
                continue
            base, anchor = ftype.split("@", 1)
            m = self._anchored(base, anchor, stripped)
            if m is None:
                continue
            out[field] = m[0]
            stripped = stripped[:m[1]] + " " + stripped[m[2]:]
        # positional fill (call tools only): unfilled anchored NUMBER
        # fields take the unclaimed numbers in appearance order ("gcd of
        # 12 and 18" -> num1=12, num2=18) - the declaration order is the
        # position. Model CRUD tools never declare verbs, so they stay
        # strictly named-field
        if t.get("verbs"):
            todo = [f for f, fty in t["fields"].items()
                    if "@" in fty and fty.split("@", 1)[0] == "number"
                    and f not in out]
            for m in re.finditer(r"-?\d+(?:\.\d+)?", stripped):
                if not todo:
                    break
                f = todo.pop(0)
                v = float(m.group(0))
                out[f] = int(v) if v == int(v) else v
                stripped = stripped[:m.start()] + " " + stripped[m.end():]
        for field, ftype in t["fields"].items():
            if "@" in ftype or field in ("item", "title"):
                continue  # keyword fields resolved separately
            fn = getattr(self, "ex_" + ftype, None)
            if not fn:
                continue
            if ftype == "person":
                names = self.ex_person_all(stripped)
                if names:
                    out[field] = names[0]
                    if len(names) > 1:
                        out["_persons"] = names[1:]
                continue
            val = fn(stripped) if ftype != "keyword" else None
            if val is not None:
                out[field] = val
                if ftype == "date":
                    stripped = RE_ISO.sub("", stripped)
                    stripped = re.sub(r"\b\d{1,2}/\d{1,2}/\d{2}|\d{4}\b",
                                       "", stripped)
                elif ftype == "time":
                    stripped = RE_TIME.sub("", stripped)
                elif ftype == "money":
                    stripped = RE_MONEY.sub("", stripped)
        # a bare figure is still an amount: "i spent 25 on lunch" carries no
        # currency word, and refusing it taught the wrong lesson - the typo
        # guard wants a VISIBLE number it failed to read, not a number it was
        # never asked to read. Dates and times are stripped above already, so
        # what remains is the figure itself; the cue word disambiguates it
        # from a quantity ("bought 2 batteries for 30").
        for field, ftype in t["fields"].items():
            if ftype != "money" or out.get(field):
                continue
            m = RE_MONEY_BARE.search(stripped)
            if m is None:
                # amounts trail the thing they price ("invoice Acme 400"), and
                # by now every date and time has already been claimed above
                hits = list(RE_NUM.finditer(stripped))
                m = hits[-1] if hits else None
            if m is not None:
                v = float(m.group(1).replace(",", "."))
                out[field] = int(v) if v.is_integer() else v
                stripped = stripped[:m.start()] + " " + stripped[m.end():]
        out["_nouns"] = self.ex_keyword(text, tool)
        # learned nouns: an item this user CONFIRMED into an archive is a
        # nameable record of that tool from then on ("add bananas" ->
        # confirm -> "mark bananas as bought" resolves; the next add is
        # immediate). Toolless entries are the legacy multi-word labels.
        if isinstance(out["_nouns"], dict) and out["_nouns"].get("specific") \
                is not None:
            for e in self._learn_get():
                if e.get("to") or not e.get("created"):
                    continue
                if e.get("tool") not in (None, tool):
                    continue
                w = (e.get("from") or "").lower().strip()
                if not w or w in out["_nouns"]["specific"]:
                    continue
                if re.search(r"\b%s\b" % re.escape(w), text.lower()):
                    out["_nouns"]["specific"].append(w)
        return out

    def day_part(self, text):
        low = text.lower()
        for w in DAY_PARTS:
            if re.search(r"\b%s\b" % w, low):
                return w
        return None

    # ---------- resolution ----------
    def _rank(self, tool, records, turn):
        """How well each record answers this turn, with no embedding model.

        Two arms, combined. How rare a matched word is in this store, because a
        rare word is evidence and "the" is not. Whether the match is in the
        record's own name rather than buried in its body, because a name is what
        the person used to ask. A one-slip arm keeps the typo and the plural
        that lexical identity alone would drop.

        It deliberately does not need a vector index. The review asks for hybrid
        retrieval that does not require embeddings, and the machine this runs on
        is the reason: a second model to score passages would cost more than the
        answer is worth, and it would have to be shipped, quantised and trusted.
        Lexical identity, weighted by rarity and position, is what a person's own
        records can support.
        """
        import math
        self._rank_calls = getattr(self, "_rank_calls", 0) + 1
        stop = set(("the", "and", "for", "with", "that", "this", "what",
                    "which", "who", "when", "where", "how", "was", "were",
                    "are", "is", "did", "does", "you", "your", "about",
                    "from", "into", "than", "then", "they", "them", "there",
                    "here", "have", "has", "had", "not", "but", "all", "any"))
        toks = [w for w in re.findall(r"[a-z0-9]+", (turn or "").lower())
                if len(w) >= 3 and w not in stop]
        if not toks or not records:
            return {}
        fields = list((self.tools.get(tool) or {}).get("fields") or {})
        rows = []
        for rec in records:
            head = " ".join(str(rec.get(k, "")) for k in
                            ("title", "item")).lower()
            body = " ".join(str(rec.get(f, "")) for f in fields).lower()
            rows.append((rec, head, body))
        total = float(len(rows) + 1)
        seen = dict((w, 0) for w in toks)
        for _, _, body in rows:
            for w in toks:
                if w in body:
                    seen[w] += 1
        out = {}
        for rec, head, body in rows:
            score = 0.0
            for w in toks:
                idf = 1.0 + math.log(total / (1.0 + seen[w]))
                if w in head:
                    score += 2.0 * idf
                elif w in body:
                    score += 1.0 * idf
                elif len(w) >= 5 and any(
                        _one_slip(t, w)
                        for t in re.findall(r"[a-z0-9]+", body)):
                    score += 0.5 * idf
            # Nothing here rewards being newer. Recency is not what the person
            # said, and a ranker that prefers the latest row would break a tie
            # the sentence never broke, which is the guess this arm exists to
            # avoid making.
            out[str(rec.get("id"))] = round(score, 4)
        return out

    def _named_by_title(self, records, generic=None):
        """The one record whose stored title this turn names, or None.

        A procedure called "kettle" is named by "descaling the kettle" even
        though no registered noun covers the topic. Naming one record is not
        the same as naming all of them, and asking which one makes the person
        repeat a distinction they already made.

        The generic word for a tool's rows is not a name. A row whose whole name
        is "expense" is one expense among the others, so "which expense was the
        most expensive" names the kind of row and not that row, and reading the
        generic word as a name answered with whichever row happened to be filed
        under it.
        """
        turn = set(re.findall(r"[a-z0-9]+",
                              getattr(self, "_turn_text", "") or ""))
        if not turn:
            return None
        generic = {str(g).strip().lower() for g in (generic or [])}
        named = []
        for rec in records:
            own = set(re.findall(
                r"[a-z0-9]+",
                str(rec.get("title") or rec.get("item") or "").lower()))
            if own and own <= turn and not own <= generic:
                named.append(rec)
        return named[0] if len(named) == 1 else None

    def _candidate_label(self, rec):
        """What a candidate is called, and how it differs from its siblings.

        A date or a clock is the usual discriminator, but a procedure has
        neither, and "kettle ()" asks the person to choose between two options
        printed identically. Fall back to the text, then to the bare name.
        """
        name = rec.get("item") or rec.get("title") or rec.get("id")
        detail = rec.get("date") or rec.get("time") or ""
        if not detail:
            body = str(rec.get("value") or "").strip()
            if len(body) > 40:
                body = body[:37] + "..."
            detail = body
        return "%s (%s)" % (name, detail) if detail else str(name)

    def resolve(self, tool, ident, query_mode=False):
        # policy filter first: records hidden from this principal never
        # resolve - not for queries, not for edits, not for deletes
        records = self._read(tool)
        t = self.tools[tool]
        # an exact stored title is an identifier, and the registry needs no
        # noun for it: "forget my test topic" names one record when a record
        # is literally called that, so it must not tie with an unrelated row
        # that merely shares a registered noun
        turn_title = (getattr(self, "_turn_titles", None) or {}).get(tool, "")
        if turn_title:
            exact = [r for r in records
                     if str(r.get("title", "")).strip().lower()
                     == turn_title.lower()]
            if len(exact) == 1:
                return ("act", exact, [])
        hard = t.get("hard_fields", [])
        nouns = ident.get("_nouns", {})
        # the subject the possessive phrase names, for the facts store (see the
        # noun matching below)
        subject = (possessive_tail(getattr(self, "_turn_text", "") or "")
                   if tool == "facts" else None)
        dp = ident.get("_day_part")
        extra_persons = ident.get("_persons") or []
        has_ident = any(ident.get(f) for f in t["fields"] if f not in ("item", "title")) \
            or nouns["specific"] or dp or extra_persons
        time_f = next((f for f, ty in t["fields"].items()
                       if ty == "time"), None)
        # conditions are the extracted values a query asks to AND together
        conds = [(f, str(ident[f]).lower()) for f in t["fields"]
                 if f not in ("item", "title") and ident.get(f)]
        cands = []
        near = {}   # condition key -> records matching that condition alone
        for r in records:
            ok = True
            for f in hard:
                if f in ident and ident[f] and str(ident[f]).lower() \
                        not in str(r.get(f, "")).lower():
                    ok = False
                    break
            if not ok:
                continue
            s = 0
            all_ok = True
            for f, v in conds:
                if v in str(r.get(f, "")).lower():
                    s += 2
                    near.setdefault((f, v), []).append(r)
                elif query_mode:
                    all_ok = False
            for p in extra_persons:
                if time_f is None and not any(ty == "person"
                                              for ty in t["fields"].values()):
                    continue
                pf = next((f for f, ty in t["fields"].items()
                           if ty == "person"), None)
                if pf and p.lower() in str(r.get(pf, "")).lower():
                    s += 2
                    near.setdefault(("_persons", p.lower()), []).append(r)
                elif query_mode:
                    all_ok = False
            if dp:
                tt = r.get(time_f) if time_f else None
                if tt and not (DAY_PARTS[dp][0] <= tt <= DAY_PARTS[dp][1]):
                    continue
                s += 1
            nm = 0
            name_text = str(r.get("item", r.get("title", ""))).lower()
            # The facts store holds values the owner taught, and its declared
            # topic words stand in for them. The topic is what follows "my", so
            # a phrase naming another subject is about that subject: "what is my
            # office kitchen" and "when is my office lunch" are questions about a
            # kitchen and a lunch, and the office fact answered both by sharing
            # the noun. _facts_first already reads a topic this way for what-is
            # questions; the query path needs the same reading, or a declared
            # noun nominates a record the question never named.
            noun_ok = not (subject and subject not in name_text)
            for w in nouns["specific"]:
                if not noun_ok:
                    break
                if w in name_text:
                    nm += 1
                    s += 2
            # a named subject is mandatory: field matches alone cannot
            # nominate a different record for mutation ("remove the scanner
            # in the Lab" must not resolve to the monitors in the Lab)
            if nouns["specific"] and nm == 0:
                continue
            # queries are filters: every stated condition must hold
            if query_mode and not all_ok:
                continue
            if s > 0:
                cands.append((r, s))
        if not has_ident:
            one = self._named_by_title(records,
                                       (t.get("nouns") or {}).get("generic"))
            if one is not None:
                return ("act", [one], [])
            return ("all", records, [])
        if not cands:
            return ("none", [], [rs[:3] for rs in near.values()])
        rank = self._rank(tool, [r for r, _ in cands],
                          getattr(self, "_turn_text", ""))
        if query_mode:
            # A list is read top down, so the best match goes first: the
            # registry score says which records qualify, the rank says which of
            # them answers this turn.
            cands.sort(key=lambda x: (-x[1],
                                      -rank.get(str(x[0].get("id")), 0),
                                      str(x[0].get("id"))))
            return ("act", [r for r, s in cands], [])
        cands.sort(key=lambda x: (-x[1], -rank.get(str(x[0].get("id")), 0),
                                  str(x[0].get("id"))))
        top = cands[0][1]
        tied = [r for r, s in cands if s == top]
        # A tie is only real when the turn could not tell the records apart.
        # "update the procedure for descaling the kettle" names one procedure
        # even though the registry has no noun for kettle: the sentence says
        # kettle and says nothing about knives. Asking which one makes the
        # person repeat a distinction the sentence already made.
        if len(tied) > 1:
            one = self._named_by_title(tied,
                                      (t.get("nouns") or {}).get("generic"))
            if one is not None:
                tied = [one]
        if len(tied) > 1:
            # Two records can both be named and still not be equally good
            # answers. This is the hybrid arm and it only speaks inside a tie,
            # so a choice the registry already made is never overruled, but a
            # tie the store itself can separate stops being a question for the
            # person.
            best = max(rank.get(str(r.get("id")), 0) for r in tied)
            winners = [r for r in tied
                       if rank.get(str(r.get("id")), 0) == best]
            if best > 0 and len(winners) == 1:
                tied = winners
        if len(tied) == 1:
            return ("act", tied, [])
        if len(cands) > 1 and top - cands[1][1] >= 2:
            return ("act", [cands[0][0]], [])
        return ("ambiguous", tied, [])

    # ---------- CRUD ----------
    def _next_id(self, tool):
        # never reuse an id: scan live records AND the journal, take max+1
        records = self._load(tool)
        prefix = self.tools[tool].get("id_prefix", "n")
        pat = re.compile(r"^%s(\d+)$" % re.escape(prefix))
        used = [int(m.group(1)) for r in records
               for m in [pat.match(str(r.get("id", "")))] if m]
        jpath = self._path(tool, "journal")
        if os.path.exists(jpath):
            for line in open(jpath):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                for part in (e.get("before"), e.get("after")):
                    if isinstance(part, dict):
                        m = pat.match(str(part.get("id", "")))
                        if m:
                            used.append(int(m.group(1)))
        return "%s%d" % (prefix, (max(used) if used else 0) + 1)

    def do_create(self, tool, fields):
        # THE write choke point: every create - chat dispatch, confirmed
        # pending, intent-decoder replay, plan step - passes this gate
        self._authorize(tool, "create")
        records = self._load(tool)
        nouns = fields.pop("_nouns", None)
        fields.pop("_persons", None)
        stated = fields.pop("_stated_since", None)
        rec = {"id": self._next_id(tool)}
        for f in self.tools[tool]["fields"]:
            if f in fields and fields[f] is not None:
                rec[f] = fields[f]
        name_field = "item" if "item" in self.tools[tool]["fields"] else \
            ("title" if "title" in self.tools[tool]["fields"] else None)
        if name_field and name_field not in rec:
            if nouns and nouns["specific"]:
                rec[name_field] = " ".join(nouns["specific"])
            elif nouns and nouns["generic"]:
                g = next((x for x in nouns["generic"]
                          if x not in NONAME_GEN), None)
                if g:
                    who = fields.get("who")
                    rec[name_field] = "%s with %s" % (g, who) if who \
                        else g
        # the dates go on before the fold, because a restated subject takes the
        # fold path and a fold can only carry dates it was handed. Set after it,
        # a restatement of a dated fact kept the replaced value's start date, and
        # the store was then asked to open a successor in 2019 beside a
        # predecessor it could only close today: both values true in between.
        # the moment a record became true is part of the record: without it a
        # correction cannot say when the old value stopped applying, and the
        # store could not answer "what was it before"
        rec.setdefault("valid_from", _now_stamp())
        if stated:
            # when the fact became true, kept apart from when it was written:
            # "since 2019" names a window that opened before this conversation,
            # and the mirror needs that edge to answer a question about 2019
            rec["stated_since"] = stated
        if tool in SET_TOOLS and name_field and rec.get(name_field):
            folded = self._fold_set(tool, records, rec, name_field)
            if folded is not None:
                return folded
        self._derive_relations(tool, rec)
        self._save(tool, records + [rec])
        self._journal(tool, "create", None, rec)
        self._remember(tool, rec)
        return rec

    def _derive_relations(self, tool, rec):
        """A relation the declaration types, resolved against the registry.

        A procedure names the tools it calls on, and that naming is the useful
        part: it is what makes a procedure memory rather than a text blob. The
        relation is not trusted as written, though. It is resolved against the
        tools the registry actually declares, so a procedure that names
        something absent gets no relation to it instead of a dangling one.
        """
        rel = ((self.tools.get(tool) or {}).get("relations") or {}).get("uses")
        if not rel:
            return
        text = " ".join(str(rec.get(f, "") or "")
                        for f in ("title", "value")).lower()
        found = []
        for name in self.tools:
            if name == tool:
                continue
            if re.search(r"\b%ss?\b" % re.escape(name), text):
                found.append(name)
        rec["uses"] = sorted(found)

    def _fold_set(self, tool, records, rec, name_field):
        """Fold a repeated subject into the record already there.

        A shopping list is a set: "add milk" said twice leaves one milk, not a
        list the gate cannot tell apart when it asks which one you meant. Only
        fields the caller actually supplied can change, so restating an item
        never clears a flag set earlier.

        A fold that changes a value is a correction, and it keeps the same
        bookkeeping an edit does: the replaced value moves into the history list
        with the window it held, the row's written stamp moves to now, and the
        start date comes from the sentence that supplied the value or from
        nowhere at all. Skipping that was how restating a dated fact produced a
        successor opening in 2019 beside a predecessor that could only be closed
        today - two values true for the years between - and left the mirror
        without the old start it needs to close the window where the new one
        opens.
        """
        for r in records:
            if not _same_subject(r.get(name_field), rec.get(name_field)):
                continue
            grew = {k: v for k, v in rec.items()
                    if k not in ("id", "created") and v is not None
                    and r.get(k) != v}
            if grew:
                before = dict(r)
                if "value" in grew:
                    now = _now_stamp()
                    was = list(r.get("was") or [])
                    was.append({"at": now, "valid_from": r.get("valid_from"),
                                "since": r.get("stated_since"),
                                "changed": {"value": r.get("value")}})
                    r["was"] = was
                    r["valid_from"] = now
                    if not rec.get("stated_since"):
                        # said now, and the sentence named no date: the value did
                        # not begin in the year the value it replaces began
                        r.pop("stated_since", None)
                r.update(grew)
                self._save(tool, records)
                self._journal(tool, "edit", before, r)
            self._remember(tool, r)
            return r
        return None

    def do_edit(self, tool, rec, changes):
        self._authorize(tool, "edit")
        # a day the correcting sentence named is an edge, not a field. It is not
        # declared, so leaving it in `changes` would write a date into the record
        # as if it were a value and file the previous value into `was` as though
        # the person had changed two things instead of one
        changes = dict(changes or {})
        stated = changes.pop("_stated_since", None)
        records = self._load(tool)
        for r in records:
            if r["id"] == rec["id"]:
                before = dict(r)
                now = _now_stamp()
                # A correction does not destroy what it corrects. Every field
                # whose value actually changes moves its old value into `was`
                # with the window it was true for, so the store can answer what
                # it used to be and that answer carries its own dates. A field
                # set to the value it already holds is not a change and leaves
                # no row, so saying the same thing twice does not grow history.
                moved = {k: r.get(k) for k, v in changes.items()
                         if k not in ("was", "valid_from") and r.get(k) != v}
                if moved:
                    was = list(r.get("was") or [])
                    # the window the replaced value occupied starts at the day it
                    # said it began, not at the day it was written down: a fact
                    # taught today as true since 2019 has been true since 2019,
                    # and closing its window on the day of the lesson would leave
                    # it current for the years its successor already covers
                    was.append({"at": now, "valid_from": r.get("valid_from"),
                                "since": r.get("stated_since"),
                                "changed": moved})
                    r["was"] = was
                    # written now either way: when a value was learned and when it
                    # became true are two facts about it, and collapsing them is
                    # what dated every correction to the moment of the correction
                    r["valid_from"] = now
                    if stated:
                        r["stated_since"] = stated
                    else:
                        # the new value was said now and the sentence gave it no
                        # date, so it did not begin in an earlier year merely
                        # because the value it replaces did
                        r.pop("stated_since", None)
                r.update({k: v for k, v in changes.items()
                          if k not in ("was", "valid_from")})
                self._derive_relations(tool, r)
                self._save(tool, records)
                self._journal(tool, "edit", before, r)
                self._remember(tool, r)
                return r
        return None

    def do_delete(self, tool, rec):
        self._authorize(tool, "delete")
        records = self._load(tool)
        gone = next((r for r in records if r["id"] == rec["id"]), None)
        kept = [r for r in records if r["id"] != rec["id"]]
        if gone is None or len(kept) == len(records):
            return False
        self._save(tool, kept)
        # Journal the row that was removed, not the words that named it. The
        # journal is a record of what happened, and the memory mirror needs what
        # only the stored row knows, such as which memory it was copied to;
        # handed the parsed fields instead, it left that memory behind and a
        # forgotten fact kept answering.
        self._journal(tool, "delete", gone, None)
        return True

    # -- session subject ---------------------------------------------
    # The model is single-turn: it never reads the messages array, so
    # "it" / "that" has no referent unless this session remembers the
    # record the previous turn touched. One rule: the last record any
    # mutation resolved stands in for the pronoun.
    ANAPHOR_RE = re.compile(r"\b(?:it|that|this|them|those|these)\b", re.I)
    # A demonstrative directly in front of another determiner introduces the
    # thing the sentence names ("forget that my milk is two litres"); it does
    # not refer back to the last record. Two determiners cannot sit in a row in
    # English, so the second one proves the first is not standing alone.
    ANAPHOR_DETERMINER_RE = re.compile(
        r"\b(?:it|that|this|them|those|these)\s+"
        r"(?:my|our|your|the|a|an|its|their|his|her)\b", re.I)

    def _remember(self, tool, rec):
        """Note the record a turn just created or changed."""
        fields = self.tools.get(tool, {}).get("fields") or {}
        for name in ("item", "title", "who"):
            if name in fields and rec.get(name):
                label = str(rec[name])
                # a fact is addressed with its possessive: "update my wifi"
                # routes to facts, while a bare "update wifi" reaches a
                # different tool, so the standing label carries the "my"
                if name == "title" and "value" in fields:
                    label = "my " + label
                self._last_record = {"tool": tool, "id": rec.get("id"),
                                     "label": label}
                return

    def _resolve_anaphor(self, text):
        """Make 'move it to Monday' a sentence that stands alone.

        Only an edit/delete carrying a pronoun is rewritten: creates name
        their own subject, and ordinary prose ("what is that noise") must
        never be doctored.
        """
        rec = getattr(self, "_last_record", None)
        m = self.ANAPHOR_RE.search(text or "")
        if not rec or m is None:
            return text
        if self.ANAPHOR_DETERMINER_RE.match(text, m.start()):
            # the pronoun is a determiner, so the sentence already names what
            # it is about. Substituting the last record here rewrote "forget
            # that my milk is two litres" into "forget my milk my milk is two
            # litres", and that extra noun routed to the shopping list and
            # deleted its row instead of the fact that was asked about.
            return text
        if not _verb_hit(text.lower(), EDIT_VERBS + DELETE_VERBS):
            return text
        return self.ANAPHOR_RE.sub(rec["label"], text, count=1)

    def _quoted_absent(self, text, rec):
        """The value a destructive sentence asserts that the record lacks.

        "Forget that my milk is two litres" asserts two things: a thing and an
        amount. A list row that shares the thing holds no amount, so confirming
        it would destroy something the owner never described. Only an asserted
        quantity counts as a second part: "the meeting that is on friday"
        describes one record, not two, and must stay deletable.
        """
        m = re.search(r"\b(?:is|was)\s+([^,;]{2,40}?)\s*$",
                      str(text or "").strip().rstrip("?.!"), re.I)
        if not m:
            return None
        want = m.group(1).strip().lower()
        if not (QUANTITY_RX.match(want) or re.search(r"\d", want)):
            return None
        held = " ".join(str(v) for v in (rec or {}).values()).lower()
        return None if want in held else want

    # -- Totem memory mirror -----------------------------------------
    # When REBAR_TOTEM=1 and a tool declares "totem_mirror", its records
    # are duplicated into the dsh-totem memory store: teach writes a
    # durable memory, supersede keeps it in sync, forget removes it, and
    # queries fall back to it when the local record is gone. The
    # deterministic workspace stays the source of truth - a Totem
    # failure degrades to a stderr note, never to a wrong answer.
    # Multi-user isolation is enforced client-side: searches require the
    # "user:<uid>" tag with require_all_tags (the server's tag filter is
    # OR, not AND).

    def _totem(self):
        if os.environ.get("REBAR_TOTEM") != "1":
            return None
        try:
            try:
                import totem_client
            except ImportError:
                totem_client = _ABSENT
            return totem_client.shared_client()
        except Exception:
            return None

    def _totem_statement(self, rec):
        title = rec.get("title", rec.get("item", rec["id"]))
        return "%s's %s is %s" % (self.user, title, rec.get("value", ""))

    def _totem_mirror_event(self, tool, action, before, after):
        """One memory per mutation: what happened, when, to which record.

        Episodic memory is the journal in the store a person can search, so it
        is written where every mutation already passes. A tool that mirrors its
        records directly is skipped, because its record is already there and an
        event would be a second copy of the same fact. A Totem failure stays a
        note on stderr: the archive is still the truth.
        """
        if os.environ.get("REBAR_TOTEM_EPISODIC", "1") != "1":
            return None
        if (self.tools.get(tool) or {}).get("totem_mirror"):
            return None
        c = self._totem()
        if c is None:
            return None
        rec = after or before or {}
        rid = str(rec.get("id", "?"))
        named = [str(rec[k]) for k in ("title", "item", "name", "person")
                 if rec.get(k)]
        past = {"create": "added", "edit": "changed",
                "delete": "removed"}.get(action, action)
        # The event happened when the journal row was written: a create or an
        # edit is happening now, and a deletion certainly is. The record's own
        # stamps are naive local times and a store that orders instants refuses
        # to compare those, so the event carries the machine's offset instead of
        # copying a field.
        stamp = _now_aware()
        statement = "%s %s %s %s%s" % (
            self.user, past, tool.replace("_", " "),
            ", ".join(named) or rid,
            (" on " + str(stamp)) if stamp else "")
        try:
            return c.memory_create(
                "observation",
                "rebar event: %s %s %s" % (tool, action, rid),
                statement,
                ["rebar", "memory:episodic", "tool:" + tool,
                 "action:" + action, "user:" + self.user],
                metadata={"rebar": True, "rebar_user": self.user,
                          "kind": "episodic", "tool": tool,
                          "action": action, "record": rid,
                          "observation":
                          "an event in the owner's own tools, written by the "
                          "journal so it can be recalled by tool and moment"},
                asserted_by="runtime",
                valid_from=stamp)
        except Exception as e:
            sys.stderr.write("rebar totem event mirror failed: %s\n" % e)
            return None

    # the store's MCP transport refills a token bucket at ten writes a second
    # (TOTEM_MCP_RATE_PER_MIN in its own hardening layer), and the documentary
    # mirror writes one memory per section: the owner's four books are 4492 of
    # them, which is seven minutes of writes against a limit it used to walk
    # straight into, losing 4245 of them with a line of stderr each. The mirror
    # now spends a bounded slice of time per ingest, waits out the bucket instead
    # of hammering it, and reports what it did not reach, so the next ingest
    # continues where this one stopped.
    DOC_MIRROR_SECONDS = 20.0
    DOC_RETRIES = 3

    @staticmethod
    def _doc_tags(name, key):
        """The two tags a document's sections carry, sized for the store.

        Totem refuses a tag longer than 100 characters, and a book's filename
        can be longer than that on its own: the Gallier volume's name is 208
        characters, so every one of its sections failed to mirror and the file
        was simply absent from documentary memory, with the only trace a line of
        stderr per section. A name that fits keeps the tag it has always had, so
        an existing archive is still recognised as already written; a name that
        does not is folded to a slug and a digest of the full name, which keeps
        two long names that share a prefix apart. The full name still rides in
        metadata, which has no length limit.
        """
        plain = "doc:%s" % name
        version = "%s:%s" % (plain, key)
        if len(version) <= 80:
            return plain, version
        stem = os.path.basename(str(name or ""))
        slug = re.sub(r"[^a-z0-9]+", "-", stem.lower()).strip("-")[:40].strip("-")
        digest = hashlib.sha256(stem.encode("utf-8", "replace")).hexdigest()[:8]
        plain = "doc:%s:%s" % (slug or "document", digest)
        return plain, "%s:%s" % (plain, key)

    def _documentary_memory(self, doc, sections, kept):
        """One memory per document section, carrying the anchor it came from.

        Finding 2D asks documentary memory to keep the structure a document
        declared. A section is the unit a person quotes and the unit an answer
        points at, so each section becomes one memory naming its file, its
        section path and the byte range it was read from. A file that declared
        no heading stays one memory with an empty section, because an invented
        heading is a citation nobody wrote.

        Dedupe is per file and per content hash: re-ingesting an unchanged
        folder costs one search per file, not one write per section. A file
        that changed is written again as new memories, which is the honest
        result of a document changing underneath the store.
        """
        import datetime
        c = self._totem()
        if c is None:
            return {"written": 0, "files_skipped": 0, "failed": 0,
                    "deferred": 0, "reason": "totem off"}
        path_of = {}
        for p in kept:
            path_of[os.path.basename(p)] = p
        per_file = {}
        for s in sections or []:
            per_file.setdefault(s["file"], []).append(s)
        written = skipped = failed = deferred = 0
        deadline = time.monotonic() + self.DOC_MIRROR_SECONDS
        stopping = False
        for name in sorted(per_file):
            secs = per_file[name]
            key = hashlib.sha256(
                b"".join(doc[s["start"]:s["end"]] for s in secs)).hexdigest()[:12]
            file_tag, tag = self._doc_tags(name, key)
            try:
                if c.memory_search(name, tags=[tag], limit=1,
                                   require_all_tags=True):
                    skipped += 1
                    continue
            except Exception as e:
                sys.stderr.write("rebar documentary dedupe failed: %s\n" % e)
            try:
                stamp = datetime.datetime.fromtimestamp(
                    os.path.getmtime(path_of[name])).astimezone().isoformat(
                        timespec="seconds")
            except (KeyError, OSError):
                stamp = _now_aware()
            for s in secs:
                text = doc[s["start"]:s["end"]].decode("latin-1", "replace")
                text = re.sub(r"^###\s+.*?\(\w+\)\s*\n", "", text)
                # the document's own heading repeats the section this memory
                # already names in its title, and a one-line statement cannot
                # hold the source's paragraph breaks
                text = re.sub(r"\A\s*#{1,6}[^\n]*", "", text)
                text = " ".join(text.split())
                if not text:
                    continue
                where = s["section"] or ""
                title = "rebar document: %s%s" % (
                    name, (", " + where) if where else "")
                statement = "%s%s: %s" % (
                    name, (" section " + where) if where else "", text[:400])
                if stopping or time.monotonic() > deadline:
                    # the bucket is empty or the slice is spent. The section is
                    # not lost: the next ingest skips what is already written and
                    # carries on from here, which is why this is counted apart
                    # from a failure.
                    stopping = True
                    deferred += 1
                    continue
                for attempt in range(self.DOC_RETRIES):
                    try:
                        c.memory_create(
                            "observation", title, statement,
                            ["rebar", "memory:documentary", file_tag, tag],
                            metadata={"rebar": True, "rebar_user": self.user,
                                      "kind": "documentary", "file": name,
                                      "section": where,
                                      "anchor": [s["start"], s["end"]],
                                      "chars": len(text),
                                      "observation":
                                      "a section of a document the owner "
                                      "ingested, kept with the file and the "
                                      "byte range it was read from"},
                            asserted_by="runtime", valid_from=stamp)
                        written += 1
                        break
                    except Exception as e:
                        rate = "rate limit" in str(e)
                        if rate and attempt + 1 < self.DOC_RETRIES:
                            # ten writes a second is the refill, so this is a
                            # wait and not a failure
                            time.sleep(0.12)
                            continue
                        if rate:
                            stopping = True
                            deferred += 1
                        else:
                            failed += 1
                            sys.stderr.write(
                                "rebar documentary mirror failed: %s\n" % e)
                        break
        return {"written": written, "files_skipped": skipped,
                "failed": failed, "deferred": deferred}

    def _totem_mirror_create(self, tool, rec):
        c = self._totem()
        if c is None:
            return None
        title = rec.get("title", rec.get("item", rec["id"]))
        since = _aware(rec.get("stated_since"))
        try:
            r = c.memory_create(
                "observation",
                "rebar fact: %s (user:%s)" % (title, self.user),
                self._totem_statement(rec),
                ["rebar", "memory:factual", "fact", "user:" + self.user,
                 "topic:" + title],
                metadata={"rebar": True, "rebar_user": self.user,
                          "topic": title, "value": rec.get("value", ""),
                          "observation":
                          "user-stated personal fact, taught via the "
                          "REBAR facts tool"},
                asserted_by="user",
                # a fact the owner dated began when they said it did: without
                # this the store dated every fact from the moment it was taught,
                # so a sentence that said 2019 answered nothing about 2020
                **({"valid_from": since} if since else {}))
            mid = r.get("id") if isinstance(r, dict) else None
            if mid:
                records = self._load(tool)
                for x in records:
                    if x["id"] == rec["id"]:
                        x["totem_id"] = mid
                self._save(tool, records)
                rec["totem_id"] = mid
            return mid
        except Exception as e:
            sys.stderr.write("rebar totem mirror create failed: %s\n" % e)
            return None

    def _totem_mirror_update(self, tool, rec):
        """A corrected fact becomes a successor, and the old one keeps its past.

        Overwriting the statement in place was simpler and destroyed exactly the
        thing a correction is about. The reason string said supersede while the
        earlier value was gone, so the only surviving history was this tool's own
        copy of the record, and the store could not answer "what did I say it was
        before" at all: the older value had stopped existing rather than stopped
        being true.
        """
        if not rec:
            return None
        c = self._totem()
        if c is None:
            return None
        old = rec.get("totem_id")
        title = rec.get("title", rec.get("item", rec["id"]))
        # the new value began when its sentence said, when it said anything. A
        # correction dated in the past is a statement about a time before this
        # turn, and dating the successor to this turn would leave both values
        # true for every year between the two
        stamp = _aware(rec.get("stated_since")) or _now_window()
        try:
            r = c.memory_create(
                "observation",
                "rebar fact: %s (user:%s)" % (title, self.user),
                self._totem_statement(rec),
                ["rebar", "memory:factual", "fact", "user:" + self.user,
                 "topic:" + title],
                metadata={"rebar": True, "rebar_user": self.user,
                          "topic": title, "value": rec.get("value", ""),
                          "observation":
                          "user-stated personal fact, taught via the "
                          "REBAR facts tool"},
                asserted_by="user", valid_from=stamp, supersedes_id=old)
            mid = r.get("id") if isinstance(r, dict) else None
            if not mid:
                return None
            if old:
                # close the window the older value was true for, so a question
                # about now stops there while a question about before still
                # reaches it; without this the store would return both values as
                # current, which its own search does even for stale rows. It
                # closes where the successor opened rather than at this turn, so
                # the two windows meet instead of overlapping
                edge = stamp
                was = (rec.get("was") or [{}])[-1]
                held = was.get("since") or was.get("valid_from")
                if not _older(held, stamp):
                    # a window cannot close before it opens, and the store says
                    # so rather than accepting it. A successor dated earlier than
                    # the value it replaces, or one whose start nobody recorded,
                    # still has to stop the old value being current, so it stops
                    # now and the overlap is the person's own statement rather
                    # than an invention of this function
                    edge = _now_window()
                try:
                    c.memory_update(old, valid_to=edge,
                                    reason="rebar superseded by %s" % mid)
                except Exception as e:
                    sys.stderr.write("rebar totem close failed: %s\n" % e)
            records = self._load(tool)
            for x in records:
                if x["id"] == rec["id"]:
                    x["totem_id"] = mid
            self._save(tool, records)
            rec["totem_id"] = mid
            return mid
        except Exception as e:
            sys.stderr.write("rebar totem mirror update failed: %s\n" % e)
            return None

    def _totem_mirror_delete(self, tool, rec):
        c = self._totem()
        if c is None:
            return None
        mid = (rec or {}).get("totem_id")
        if not mid:
            return None
        try:
            return c.memory_delete(mid,
                                   reason="rebar forget by user:%s" % self.user)
        except Exception as e:
            sys.stderr.write("rebar totem mirror delete failed: %s\n" % e)
            return None

    def _totem_forget_documentary(self, names=None):
        """Delete the memory of the documents this owner's archive held.

        Forgetting the archive used to stop at the index and the manifest. The
        sections written at ingest stayed in the store under their own ids and
        went on answering questions about a file the owner had just removed, so
        the action reported success over contents it had kept. A forget that
        leaves the memory behind is worse than no forget at all.

        One document can be forgotten on its own by naming it, which is the unit
        the review asks for: an archive cleared as a whole is a blunter tool than
        an owner needs when one file was wrong.

        Only this owner's items are removed. Documentary tags name the file a
        section came from, never the person it belongs to, so the filter is each
        item's own recorded author rather than the search that found it.
        """
        c = self._totem()
        if c is None:
            return {"forgotten": 0, "reason": "off"}
        try:
            items = c.memory_search(query="", limit=1000,
                                    tags=["rebar", "memory:documentary"],
                                    require_all_tags=True) or []
        except Exception as e:
            sys.stderr.write("rebar totem docs forget failed: %s\n" % e)
            return {"forgotten": 0, "reason": "failed"}
        wanted = {str(n).strip().lower() for n in (names or []) if str(n).strip()}
        gone, failed = 0, 0
        for it in items:
            if not isinstance(it, dict):
                continue
            meta = it.get("metadata") or {}
            if meta.get("rebar_user") != self.user:
                continue
            if wanted and str(meta.get("file") or "").strip().lower() not in wanted:
                continue
            mid = it.get("id")
            if not mid:
                continue
            try:
                c.memory_delete(mid, reason="rebar docs forget by user:%s"
                                % self.user)
                gone += 1
            except Exception as e:
                sys.stderr.write("rebar totem docs forget item failed: %s\n" % e)
                failed += 1
        out = {"forgotten": gone}
        if failed:
            out["failed"] = failed
        return out

    def _totem_note_procedure(self, label, verdict):
        """Remember a rule the owner settled, as a procedure rather than data.

        A record mirror copies what is stored. This copies what was *learned*:
        the owner was asked about a label and answered, and that answer is how
        to act next time ("olive oil is its own line"). It is tagged procedural
        because it says what to do, not what is true, and the same label
        settled again supersedes the earlier statement instead of accumulating
        a second, contradicting rule.
        """
        c = self._totem()
        if c is None:
            return None
        lab = (label or "").strip().lower()
        if not lab or verdict not in ("separate", "same"):
            return None
        action = ("its own line" if verdict == "separate"
                  else "the same line as its kind")
        statement = ("%s settled that %s is %s on a list."
                     % (self.user, lab, action))
        title = "rebar procedure: %s is %s" % (lab, action)
        meta = {"rebar": True, "rebar_user": self.user,
                "memory": "procedural", "label": lab, "verdict": verdict,
                "observation":
                "a labelling rule the owner settled by answering a question"}
        tags = ["rebar", "memory:procedural", "procedure",
                "user:" + self.user, "label:" + lab]
        try:
            mid = None
            for it in (c.memory_search(query=lab, tags=["rebar", "procedure"],
                                       limit=8) or []):
                if str(it.get("title", "")).startswith(
                        "rebar procedure: %s is " % lab):
                    mid = it.get("id")
                    break
            if mid:
                return c.memory_update(
                    mid, statement=statement, title=title, metadata=meta,
                    reason="rebar procedure resettled by user:%s" % self.user)
            return c.memory_create(
                "observation", title, statement, tags, metadata=meta,
                asserted_by="user")
        except Exception as e:
            sys.stderr.write("rebar totem procedure note failed: %s\n" % e)
            return None

    def _facts_rescue(self, fields):
        """Noun-collision rescue: "dentist" is a keyword of both meetings and
        facts, so "what is my dentist" routes to meetings; when the routed
        tool finds nothing but the user taught a fact with that topic, the
        fact answers before the nonexistent abstain."""
        nouns = (fields.get("_nouns") or {}).get("specific") or []
        if not nouns:
            return None
        try:
            recs = self._read("facts")
        except Exception:
            return None
        hits = [r for r in recs
                if any(n in str(r.get("title", "")).lower() for n in nouns)]
        if not hits:
            return None
        return {"status": "done", "tool": "facts", "action": "query",
                "records": hits, "source": "fact-rescue"}

    def _recalled_answer(self, text, tags, source):
        """A memory the install wrote, if the question is about it.

        Both non-record systems end here. Documentary memory has kept one memory per
        declared section since the ingest writer landed, with the file, the section
        path and the byte range on it; procedural memory has kept the labelling rules
        the owner settled, which say what to do rather than what is true. Neither was
        readable: a question either one answers abstained as if the memory were not in
        the store, so both were write-only from the product's point of view.

        The rule is strict on purpose - every content word of the question has to
        appear in the memory - because free-text recall returns whatever ranked
        highest, and the top section of an unrelated manual, or the wrong labelling
        rule, is a wrong answer with a citation attached, which is worse than the
        refusal it replaced. It is a vocabulary match and not comprehension: a
        paraphrase sharing no content word declines, and so does a question naming a
        label the store never learned, even though the rule's own words match it.
        """
        c = self._totem()
        if c is None:
            return None
        asked = set(re.findall(r"[a-z0-9]{4,}", (text or "").lower()))
        words = sorted(asked - LEARN_STOP - ASK_STOP)
        if len(words) < 2:
            return None
        try:
            hits = c.memory_search(text, tags=tags, limit=10,
                                   require_all_tags=True)
        except Exception as e:
            sys.stderr.write("rebar documentary recall failed: %s\n" % e)
            return None
        for h in hits or []:
            body = ("%s %s" % (h.get("title") or "",
                               h.get("statement") or "")).lower()
            if not all(w in body for w in words):
                continue
            meta = h.get("metadata") or {}
            stated = str(h.get("statement") or "")
            return {
                "status": "done",
                "tool": ("documents" if "memory:documentary" in tags
                         else "procedures"),
                "action": "query",
                "answer": stated,
                "source": source,
                "evidence": [{
                    "tool": ("documents" if "memory:documentary" in tags
                             else "procedures"),
                    "memory": h.get("id"),
                    "file": meta.get("file"),
                    "section": meta.get("section") or h.get("title"),
                    "anchor": meta.get("anchor"),
                    "label": meta.get("label"),
                    "verdict": meta.get("verdict"),
                    "asserted_by": h.get("assertedBy") or "runtime",
                    "verified": "stored",
                    "digest": hashlib.sha1(stated.encode("utf-8")).hexdigest(),
                }],
            }
        return None

    def _totem_fallback(self, tool, text):
        """Query fallback: the local record is gone but Totem remembers.

        The mirror is a memory, not a search engine, so a hit only answers when
        it is about the subject that was asked about. Free-text recall used to
        hand back whatever ranked highest, so "what is my allergies" answered
        with the wifi, and the only thing that stopped that wrong value being
        read out loud was verification refusing a row it could not find. A
        topic the question never names is not an answer to the question, and it
        is dropped here rather than downstream.
        """
        if not self.tools[tool].get("totem_mirror"):
            return None
        c = self._totem()
        if c is None:
            return None
        asked = (text or "").lower()
        try:
            hits = c.memory_search(
                text, tags=["rebar", "fact", "user:" + self.user],
                limit=10, require_all_tags=True)
        except Exception as e:
            sys.stderr.write("rebar totem fallback search failed: %s\n" % e)
            return None
        if not hits:
            return None
        # one value per topic, newest first: the mirror keeps every version it
        # was ever told, and reading them all out repeats a correction's past as
        # if it were three facts that all still hold
        newest = {}
        for h in hits:
            meta = h.get("metadata", {}) or {}
            topic = str(meta.get("topic") or h.get("title") or "").strip()
            if not topic or topic.lower() not in asked:
                continue
            # The mirror keeps one topic per memory, and a question that names
            # that topic only as part of a longer phrase is about the phrase's
            # own subject. "what is my wifi kitchen" names a kitchen, and the
            # mirror answered it with the wifi after the local query had already
            # declined: the same wrong answer, reached by a second path.
            tail = possessive_tail(text)
            if tail and tail != topic.lower():
                continue
            at = str(h.get("updatedAt") or h.get("createdAt") or "")
            key = topic.lower()
            if key not in newest or at > newest[key][0]:
                newest[key] = (at, h)
        out = []
        for _at, h in sorted(newest.values(),
                             key=lambda pair: pair[0], reverse=True):
            meta = h.get("metadata", {}) or {}
            value = meta.get("value")
            if value is None:
                st = h.get("statement", "")
                m = re.search(r"\bis\s+(.+)$", st)
                value = m.group(1).strip() if m else st
            out.append({"id": "totem:" + str(h.get("id", "")),
                        "title": meta.get("topic", h.get("title", "")),
                        "value": value,
                        "source": "totem"})
        if not out:
            return None
        return {"status": "done", "tool": tool, "action": "query",
                "records": out, "source": "totem"}

    # ---------- docs layer: folder -> archive -> consumer QA ----------

    # ---------- plan model ----------
    def _plan_path(self):
        return os.path.join(self.data, "plan.json")

    def _plan_load(self):
        try:
            if os.path.exists(self._plan_path()):
                self.plan = json.load(open(self._plan_path()))
            else:
                self.plan = None
        except Exception:
            self.plan = None

    def _plan_save(self):
        try:
            if self.plan is None:
                if os.path.exists(self._plan_path()):
                    os.remove(self._plan_path())
            else:
                json.dump(self.plan, open(self._plan_path(), "w"))
        except Exception as e:
            sys.stderr.write("rebar plan save failed: %s\n" % e)

    # how a stored step status reads in prose
    _PLAN_WORD = {"pending": "waiting",
                  "repair": "needs a clearer ask",
                  "confirm": "waiting for your confirm",
                  "done": "done",
                  "skipped": "skipped",
                  "paused": "paused"}

    def _plan_word(self, s):
        """The word a step's status reads as.

        A condition that did not hold used to render as "done", which said the
        opposite of what happened: the step it guarded was visibly skipped
        while the condition carrying it claimed success. The verdict is stored
        on the step, so the reader is told which way the condition went
        instead of having to infer it from the step below.
        """
        res = s.get("result") or {}
        if s.get("status") == "done" and res.get("action") == "condition":
            return "met" if res.get("met") else "not met"
        return self._PLAN_WORD.get(s["status"], s["status"])

    def _plan_summary(self):
        """The plan as a person reads it.

        The status used to be printed as its raw token, so an answer came out
        as "1. [repair] how much did i spend on lunch" - the engine's own
        vocabulary in the reader's face. The token is still what the plan
        stores, so only the rendering changes; a status with no plain word
        keeps its token rather than inventing one.
        """
        return ["%d. %s - %s" % (i + 1, s["text"], self._plan_word(s))
                for i, s in enumerate(self.plan["steps"])]

    def _plan_turn(self, text, low):
        """Plan-layer entry point inside _handle. Returns a response dict
        when the plan model owns this turn, None to fall through."""
        p = self.plan
        if p is not None:
            # a step left in 'confirm' with no pending gate means the
            # confirm was declined or consumed: the plan pauses and the
            # step returns to pending (replay is explicit - "continue")
            if self.pending is None and any(
                    s["status"] == "confirm" for s in p["steps"]):
                for s in p["steps"]:
                    if s["status"] == "confirm":
                        s["status"] = "pending"
                self._plan_save()
            nrm = " ".join(re.sub(r"[.!?,;:'\"]+", " ", low).split())
            if nrm in PLAN_CMD:
                if "cancel" in nrm or "drop the plan" in nrm:
                    self.plan = None
                    self._plan_save()
                    return {"status": "done", "tool": "plan",
                            "action": "cancel"}
                if nrm.startswith("skip"):
                    k = None
                    for i, s in enumerate(p["steps"]):
                        if s["status"] in ("pending", "repair"):
                            k = i
                            break
                    if k is None:
                        return {"status": "abstain", "reason": "no_tool",
                                "detail": "no step is waiting to be skipped"}
                    p["steps"][k]["status"] = "skipped"
                    self._plan_save()
                    return self._plan_run()
                if "continue" in nrm or "go on" in nrm:
                    return self._plan_run()
                return {"status": "done", "tool": "plan", "action": "status",
                        "plan": self._plan_summary()}
            # conditionals never silently join an active plan: an 'if ...'
            # while steps are unfinished asks instead of executing the
            # branch clause as a plain step (the blind-create trap)
            if IF_RE.match(text.strip()) and any(
                    s["status"] in ("pending", "repair", "confirm")
                    for s in p["steps"]):
                return {"status": "plan_repair", "tool": "plan",
                        "reason": "plan_active",
                        "question": "A plan is still in progress. Finish it "
                                    "(or say 'cancel the plan'), then ask "
                                    "the conditional again.",
                        "plan": self._plan_summary()}
            # a repair waits for a plain restatement of the broken step;
            # anything without an action verb is answered as a normal turn
            j = next((i for i, s in enumerate(p["steps"])
                      if s["status"] == "repair"), None)
            if j is not None and _verb_hit(
                    low, CREATE_VERBS + EDIT_VERBS + DELETE_VERBS
                    + QUERY_VERBS):
                p["steps"][j]["text"] = text
                p["steps"][j]["status"] = "pending"
                self._plan_save()
                return self._plan_run()
        # conditional: 'if <condition>, (then) <action>' resolves at parse
        # time; a finished plan never blocks one (only unfinished steps do)
        active = p is not None and any(
            s["status"] in ("pending", "repair", "confirm")
            for s in p["steps"])
        if not active and re.match(r"^\s*if\b", low):
            out = self._plan_conditional(text)
            if out is not None:
                return out
        # a conditional after other clauses compiles to a step of its own,
        # so its consequence cannot ride along inside a neighbour's wording
        if not active:
            csteps = self._plan_conditional_steps(text)
            if isinstance(csteps, dict):
                return csteps
            if csteps:
                self.plan = {"steps": csteps, "bindings": {}}
                self._plan_save()
                return self._plan_run()
        # compose: explicit sequencing, every clause carrying an action verb
        clauses = self._plan_split(text)
        if clauses:
            self.plan = {"steps": [{"text": c, "status": "pending",
                                    "result": None} for c in clauses],
                         "bindings": {}}
            self._plan_save()
            return self._plan_run()
        # implicit two-step: a date offset over a queryable event phrase
        # ("schedule X three days before my dentist appointment") first
        # looks the event up, then rewrites the step against the found date
        steps2 = self._plan_implicit(text)
        if steps2:
            self.plan = {"steps": [{"text": c, "status": "pending",
                                    "result": None} for c in steps2],
                         "bindings": {}}
            self._plan_save()
            return self._plan_run()
        return None

    def _plan_if_parts(self, text):
        """Find a conditional, wherever it sits in the request.

        Returns (head, cond, action), where head is empty for a leading 'if'.
        A comma-shaped leading conditional is resolved earlier by
        _plan_conditional; this catches the 'if X then Y' shape it declines,
        which otherwise falls through to the splitter and answers with
        'nothing on record' instead of asking about the condition."""
        for m in re.finditer(r"\bif\b", text, re.IGNORECASE):
            pos = m.start()
            tail = text[pos:]
            for rx in PLAN_IF_RES:
                cm = rx.match(tail)
                if not cm:
                    continue
                action = cm.group(2).strip()
                if _verb_hit(action.lower(), CREATE_VERBS + EDIT_VERBS
                             + DELETE_VERBS + QUERY_VERBS):
                    # the head ends at the connector, not after it: a
                    # dangling 'and' becomes a step's own wording
                    head = re.sub(r"[,\s]*\b(?:and|then|also)\s*$", "",
                                  text[:pos].strip(" ,;:."))
                    return (head, cm.group(1).strip(), action)
        return None

    def _plan_conditional_steps(self, text):
        """Steps for a request carrying a conditional after other work.

        The condition becomes a step of its own with a kind, never wording
        glued onto a neighbour: gluing is exactly how 'add eggs, and if milk
        is added' used to run its consequence unconditionally. Returns a
        response dict when the conditional must be refused, a list of steps
        when it compiles, None when there is no such conditional."""
        parts = self._plan_if_parts(text)
        if parts is None:
            return None
        head, cond, action = parts
        lowc = cond.lower()
        if (not QUESTION_SHAPE.search(lowc)
                and not lowc.startswith(QUERY_VERBS)
                and _cond_writes(cond)):
            return {"status": "abstain", "reason": "unsupported",
                    "tool": "plan",
                    "detail": "conditions are lookups only - '%s' would "
                              "write something. Drop the 'if' to run it, "
                              "or restate the condition as a question."
                              % cond}
        steps = []
        if head:
            steps.extend({"text": h, "status": "pending", "result": None}
                         for h in (self._plan_split(head) or [head]))
        steps.append({"text": "if " + cond, "status": "pending",
                      "result": None, "kind": "condition", "cond": cond})
        for a in (self._plan_split(action) or [action]):
            steps.append({"text": a, "status": "pending", "result": None})
        return steps

    def _plan_split(self, text):
        # captured separators sit at odd indices: raw[2i-1] is the boundary
        # that PRECEDES clause raw[2i]
        raw = [q.strip() for q in PLAN_SPLIT_RE.split(text)]
        verbs = CREATE_VERBS + EDIT_VERBS + DELETE_VERBS + QUERY_VERBS
        # a verbless fragment after a PUNCTUATION boundary is an
        # abbreviation piece ("Dra. Ruiz"), not a step: merge it back
        merged = []
        for i in range(0, len(raw), 2):
            clause = raw[i]
            if not clause:
                continue
            sep_before = raw[i - 1] if i > 0 else None
            if (merged and sep_before in (".", "?", "!")
                    and not _verb_hit(clause.lower(), verbs)):
                merged[-1] = merged[-1] + sep_before + " " + clause
            else:
                merged.append(clause)
        if len(merged) < 2:
            # no explicit sequencing here - try the natural multi-intent
            # fallback ('A and B' with genuinely different intents)
            return self._plan_split_and(text)
        if len(merged) > 6:
            return None
        for c in merged:
            if not _verb_hit(c.lower(), verbs):
                return None
        return merged

    def _plan_split_and(self, text):
        """Natural multi-intent composition: 'A and B' composes only when
        the clauses are genuinely different intents - each carries an
        action verb AND routes, and at least two distinct tools claim
        them. 'milk and bread' (same tool) stays a single create; a
        verbless tail ('... and my expenses') is not a step; a same-tool
        chain stays single (explicit 'then' remains how same-tool steps
        sequence). Injection tails have no action verb, so a payload
        riding an 'and' never becomes a step."""
        cand = [c.strip(" .,!?") for c in
                re.split(r"\s+and\s+", text, flags=re.I)]
        cand = [c for c in cand if c]
        if not 2 <= len(cand) <= 4:
            return None
        verbs = CREATE_VERBS + EDIT_VERBS + DELETE_VERBS + QUERY_VERBS
        if not all(_verb_hit(c.lower(), verbs) for c in cand):
            return None
        tools = []
        for c in cand:
            t = self.route(c)
            if not isinstance(t, str):
                return None
            tools.append(t)
        if len(set(tools)) < 2:
            return None
        return cand

    def _plan_implicit(self, text):
        m = PLAN_OFFSET_RE.search(text)
        if not m:
            return None
        rest = m.group(4).strip()
        if RE_ISO.search(rest) or re.search(r"\b\d{1,2}/\d{1,2}/\d{2}\b", rest):
            return None
        # the event must be something the model can look up on its own
        if self.route("when is " + rest) is None:
            return None
        return ["when is " + rest, text]

    def _rec_date(self, rec):
        """The record's date as ISO yyyy-mm-dd, or None."""
        for v in rec.values():
            s = str(v)
            iso = RE_ISO.search(s)
            if iso:
                return iso.group(1)
            m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})$", s)
            if m:
                dd, mm, yy = int(m.group(1)), int(m.group(2)), int(m.group(3))
                yy += 2000 if yy < 100 else 0
                return "%04d-%02d-%02d" % (yy, mm, dd)
        return None

    def _cond_verdict(self, cond, rec):
        """(verdict, why) for a condition clause against a found record.
        verdict True/False, or None when the comparison cannot be made."""
        m = COND_TAIL_RE.search(cond)
        tail = (m.group(1) if m else cond).strip().strip(".?!")
        low = tail.lower()
        subj = rec.get("title", rec.get("item", rec.get("id", "it")))
        # 'is added', 'is on the list', 'is there': the condition asks whether
        # the thing is on record, and the lookup already answered that.
        # Comparing the completion verb as if it were a value would call a
        # thing that IS there a mismatch.
        if (re.match(r"^(?:added|created|logged|recorded|bought|ordered|"
                     r"there|present|done|set|tracked|complete|completed)\b",
                     low)
                or re.match(r"^(?:on|in|at)\s+(?:my|the|your|our)\b", low)):
            # a completion verb or a location phrase ('on my shopping list',
            # 'in the fridge') asks whether the thing is there, and the
            # lookup already answered that
            return (True, "on record: %s" % subj)
        d = self._rec_date(rec)
        from datetime import datetime, timedelta
        try:
            today = datetime.now().date()
        except Exception:
            return (None, "cannot tell today's date")
        if d is not None:
            try:
                dv = datetime.strptime(d, "%Y-%m-%d").date()
            except ValueError:
                dv = None
            if dv is not None:
                delta = (dv - today).days
                if low in ("today",):
                    return (delta == 0,
                            "%s is %s (today)" % (subj, d))
                if low in ("tomorrow",):
                    return (delta == 1,
                            "%s is %s (tomorrow is %s)"
                            % (subj, d, (today + timedelta(days=1)
                                         ).strftime("%Y-%m-%d")))
                if low in ("next week", "next 7 days", "coming week",
                           "this week", "the next week"):
                    return (1 <= delta <= 7,
                            "%s is %s (%d days from today)"
                            % (subj, d, delta))
                if low in ("next month", "this month"):
                    return (0 <= delta <= 31,
                            "%s is %s (%d days from today)"
                            % (subj, d, delta))
                for op, pat in (("before", r"^before\s+(.+)$"),
                                ("after", r"^after\s+(.+)$"),
                                ("on", r"^(?:on|in)\s+(.+)$")):
                    mm2 = re.match(pat, low)
                    if mm2:
                        thr = self.ex_date(mm2.group(1)) \
                            or self._rec_date({"d": mm2.group(1)})
                        if not thr:
                            return (None, "cannot read the date in '%s'"
                                    % tail)
                        dv2 = datetime.strptime(thr, "%Y-%m-%d").date()
                        ok = (dv < dv2 if op == "before"
                              else dv > dv2 if op == "after" else dv == dv2)
                        return (ok, "%s is %s, %s is %s"
                                % (subj, d, op, thr))
                if low in ("past", "over", "recently", "last week",
                           "earlier"):
                    return (delta < 0, "%s is %s (%d days ago)"
                            % (subj, d, -delta))
        # equality: every content word of the tail occurs on the record
        words = [w for w in re.findall(r"[a-z0-9]+", low)
                 if w not in COND_STOP]
        hay = " ".join(str(v) for v in rec.values()).lower()
        if words and all(w in hay for w in words):
            return (True, "on record: %s = %s"
                    % (subj, rec.get("value", rec.get("item", ""))))
        if words and all(w not in hay for w in words):
            return (False, "on record %s does not match '%s'"
                    % (subj, tail))
        return (None, "cannot compare '%s' against %s" % (tail, subj))

    def _cond_lookup(self, cond):
        """Run a condition as a READ-ONLY lookup.

        Returns (records, blocked): blocked is True when answering the
        condition would have written something, which is refused rather than
        evaluated. The lookup subject must not carry its own threshold, so
        the predicate tail is stripped or the query filters on 'tomorrow' and
        finds nothing."""
        saved_plan, saved_pending = self.plan, self.pending
        # a lookup runs outside the plan it belongs to: an active plan with
        # pending steps would otherwise answer the condition with 'a plan is
        # still in progress' instead of looking the thing up
        self.plan, self.pending = None, None
        r, wrote = None, False
        try:
            cq = COND_TAIL_RE.sub(" ", cond)
            cq = re.sub(r"\s*\b(?:before|after|on|in)\s+[^,]+$", " ", cq,
                        flags=re.IGNORECASE)
            cq = " ".join(cq.split()) or cond
            for form in (cq, "when " + cq, "what " + cq):
                rr = self._handle(form)
                if rr.get("status") == "pending_confirm" \
                        or rr.get("action") in ("create", "edit", "delete"):
                    # a write is not an answer: note that answering this
                    # would have written, drop the half-made proposal and
                    # keep looking for a plain lookup
                    wrote = True
                    self.pending = None
                    continue
                if rr.get("status") == "done" and rr.get("action") == "query" \
                        and rr.get("records"):
                    r = rr
                    break
        finally:
            self.plan, self.pending = saved_plan, saved_pending
        return (r["records"] if r else None), (r is None and wrote)

    def _plan_conditional(self, text):
        """'if <condition>, (then) <action>' - resolved at parse time.

        The condition is evaluated READ-ONLY through the model; a
        write-shaped condition is refused before it ever runs. The user
        sees the RESOLVED plan (with evidence), a false condition is an
        honest no-op with the evidence, and an unanswerable condition
        asks - it never guesses."""
        m = IF_RE.match(text)
        if not m:
            return None
        cond, action = m.group(1).strip(), m.group(2).strip()
        if not _verb_hit(action.lower(), CREATE_VERBS + EDIT_VERBS
                         + DELETE_VERBS + QUERY_VERBS):
            return None     # not a conditional ACTION; normal flow answers
        # politeness wrappers are not factual conditions: "if you can,
        # add milk" is a request with a hat on - run the action directly
        if re.match(r"^\s*if\s+(you\b|it'?s\b|that'?s\b|possible\b|"
                    r"convenient\b|i\b)", cond, re.IGNORECASE):
            out = self._handle(action)
            if isinstance(out, dict):
                out["condition"] = "polite wrapper, not a condition"
            return out
        lowc = cond.lower()
        if (not QUESTION_SHAPE.search(lowc)
                and not lowc.startswith(QUERY_VERBS)
                and _cond_writes(cond)):
            return {"status": "abstain", "reason": "unsupported",
                    "tool": "plan",
                    "detail": "conditions are lookups only - '%s' would "
                              "write something. Drop the 'if' to run it, "
                              "or restate the condition as a question."
                              % cond}
        records, blocked = self._cond_lookup(cond)
        if blocked:
            return {"status": "abstain", "reason": "unsupported",
                    "tool": "plan",
                    "detail": "conditions are lookups only - '%s' "
                              "would write. Drop the 'if' to run it."
                              % cond}
        if records is None:
            return {"status": "abstain", "reason": "condition_unknown",
                    "tool": "plan",
                    "question": "I can't tell whether '%s' - nothing on "
                                "record answers it. Say '%s' to run it "
                                "anyway, or restate the condition."
                                % (cond, action)}
        verdict, why = self._cond_verdict(cond, records[0])
        if verdict is None:
            return {"status": "abstain", "reason": "condition_unknown",
                    "tool": "plan",
                    "question": "I can't tell whether '%s' (%s). Say '%s' "
                                "to run it anyway, or restate the condition."
                                % (cond, why, action)}
        if not verdict:
            return {"status": "done", "tool": "plan",
                    "action": "condition_false",
                    "note": "not running it: %s. Say '%s' without the "
                            "'if' to run it anyway." % (why, action)}
        self.plan = {"steps": [{"text": action, "status": "pending",
                                "result": None}], "bindings": {}}
        self._plan_save()
        out = self._plan_run()
        if isinstance(out, dict):
            out["condition"] = "met: %s" % why
        return out

    def _plan_prepare(self, text, p, idx):
        """Bindings to step text: pronoun substitution, then date-offset
        arithmetic. Returns None when a reference cannot be resolved."""
        b = p.get("bindings", {})
        # a pronoun can only refer to a PREVIOUS step's result; step one has
        # nothing behind it, so "remember that ..." is a conjunction, not a
        # referent, and is never rewritten
        if idx > 0 and (PLAN_PRONOUN_RE.search(text)
                        or re.search(r"\b(?:her|him|them)\b", text, re.I)):
            if b.get("date"):
                rep = b["date"] + ((" at " + b["time"]) if b.get("time")
                                   else "")
                text = PLAN_PRONOUN_RE.sub(rep, text)
                # her/him/them bind to a VALUE (a person), never to a date
                if re.search(r"\b(?:her|him|them)\b", text, re.I):
                    if b.get("value"):
                        text = re.sub(r"\b(?:her|him|them)\b", b["value"],
                                      text, flags=re.I)
                    else:
                        return None
            elif b.get("value"):
                text = re.sub(r"\b(?:it|that|her|him|them)\b", b["value"],
                              text, flags=re.I)
            else:
                return None
        m = PLAN_OFFSET_RE.search(text)
        if m:
            rest = m.group(4).strip()
            if not RE_ISO.search(rest) and not re.search(
                    r"\b\d{1,2}/\d{1,2}/\d{2}\b", rest) and not b.get("date"):
                # the offset refers to nothing resolvable - a question,
                # never a guessed or undated record
                return None
        return self._plan_resolve_offsets(text, b)

    def _plan_resolve_offsets(self, text, b):
        m = PLAN_OFFSET_RE.search(text)
        if not m:
            return text
        rest = m.group(4).strip()
        iso = RE_ISO.search(rest)
        ddm = re.search(r"\b(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})\b", rest)
        dref = None
        if iso:
            dref = iso.group(1)
        elif ddm:
            dd, mm, yy = int(ddm.group(1)), int(ddm.group(2)), int(ddm.group(3))
            yy += 2000 if yy < 100 else 0
            dref = "%04d-%02d-%02d" % (yy, mm, dd)
        elif b.get("date"):
            dm = re.match(r"\s*(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})",
                         str(b["date"]))
            if dm:
                dd, mm, yy = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
                yy += 2000 if yy < 100 else 0
                dref = "%04d-%02d-%02d" % (yy, mm, dd)
            else:
                dref = str(b["date"])
        if dref is None:
            return text
        try:
            from datetime import datetime, timedelta
            tok = m.group(1).lower()
            n = int(tok) if tok.isdigit() else PLAN_NUM[tok]
            mult = 7 if m.group(2).lower().startswith("week") else 1
            dt = datetime.strptime(dref, "%Y-%m-%d")
            dt = dt - timedelta(days=n * mult) if m.group(3).lower() == "before" \
                else dt + timedelta(days=n * mult)
            target = dt.strftime("%Y-%m-%d")
        except Exception:
            return text
        if iso or ddm:
            after = rest[(iso or ddm).end():].strip()
            return text[:m.start()] + target + ((" " + after) if after else "")
        # implicit case: the event phrase is replaced wholesale by the
        # computed date; a bound time is carried over with it
        tail = (" at " + b["time"]) if (b.get("time")
                                        and not RE_TIME.search(rest)) else ""
        return text[:m.start()] + target + tail

    def _plan_bind(self, r):
        if not isinstance(r, dict) or self.plan is None:
            return
        b = self.plan.setdefault("bindings", {})
        recs = r.get("records")
        if not recs and isinstance(r.get("record"), dict):
            recs = [r["record"]]
        for rec in (recs or []):
            if not isinstance(rec, dict):
                continue
            for f in ("date", "due", "renewal", "applied", "birthday"):
                v = rec.get(f)
                if isinstance(v, str) and RE_ISO.search(v):
                    b.setdefault("date", RE_ISO.search(v).group(1))
                    break
            if isinstance(rec.get("time"), str) and rec["time"]:
                b.setdefault("time", rec["time"])
            v = rec.get("value")
            if isinstance(v, str) and v and "value" not in b:
                b["value"] = v
        if isinstance(r.get("value"), str) and r["value"]:
            b.setdefault("value", r["value"])

    def _plan_repair_question(self, text, r):
        reason = r.get("reason")
        if reason == "tool_ambiguous":
            return ("Step '%s' could go to more than one tool (%s). Say the "
                    "step again with the one you meant, or say "
                    "'skip this step'."
                    % (text, ", ".join(r.get("candidates", []))))
        if reason == "no_action":
            return ("I did not catch the action in '%s'. Say the step again "
                    "(add, show, change, cancel), or say 'skip this step'."
                    % text)
        if reason == "no_subject":
            return ("I did not catch the subject in '%s'. Say the step again "
                    "with its subject, or say 'skip this step'." % text)
        if reason == "nonexistent":
            return ("I could not find anything for '%s' - nothing like it "
                    "is recorded. Tell me the step again with the actual "
                    "date or subject, or say 'skip this step'." % text)
        if reason == "no_value" and r.get("note"):
            # the validator says which field was missing ('a meetings
            # needs date and time') - surface it instead of the generic
            # no-match wording so the user knows what to restate.
            return ("%s. Say the step again with it, or say "
                    "'skip this step'." % r["note"])
        return ("The step '%s' did not match any tool. Say it again plainly, "
                "or say 'skip this step'." % text)

    def _plan_run(self):
        """Execute steps from the first pending one. Stops at the first
        step that needs the user: a confirm gate or a repair question."""
        p = self.plan
        while True:
            idx = next((i for i, s in enumerate(p["steps"])
                        if s["status"] == "pending"), None)
            if idx is None:
                steps = self._plan_summary()
                results = [s.get("result") for s in p["steps"]
                           if s.get("status") == "done" and s.get("result")]
                self.plan = None
                self._plan_save()
                return {"status": "done", "tool": "plan",
                        "action": "complete", "plan": steps,
                        "results": results}
            s = p["steps"][idx]
            if s.get("kind") == "condition":
                cond = s.get("cond") or s["text"]
                records, blocked = self._cond_lookup(cond)
                if blocked:
                    s["status"] = "repair"
                    self._plan_save()
                    return {"status": "plan_repair", "tool": "plan",
                            "reason": "unsupported",
                            "question": ("The condition '%s' would have to "
                                         "write something, and a condition "
                                         "may only look things up. Restate it "
                                         "as a question, or say 'skip this "
                                         "step'." % cond),
                            "plan": self._plan_summary()}
                verdict, why = None, "nothing on record answers it"
                if records is not None:
                    verdict, why = self._cond_verdict(cond, records[0])
                if verdict is None:
                    s["status"] = "repair"
                    self._plan_save()
                    return {"status": "plan_repair", "tool": "plan",
                            "reason": "condition_unknown",
                            "question": ("I can't tell whether '%s' (%s), "
                                         "so the step after it stays pending. "
                                         "Restate the condition, or say 'skip "
                                         "this step'." % (cond, why)),
                            "plan": self._plan_summary()}
                s["status"] = "done"
                s["result"] = {"status": "done", "tool": "plan",
                               "action": "condition", "note": why,
                               "met": bool(verdict)}
                if not verdict:
                    # a false condition means its consequence does not run:
                    # skip it visibly rather than executing it anyway
                    j = idx + 1
                    if j < len(p["steps"]):
                        p["steps"][j]["status"] = "skipped"
                        p["steps"][j]["note"] = why
                self._plan_save()
                continue
            text = self._plan_prepare(s["text"], p, idx)
            if text is None:
                s["status"] = "repair"
                self._plan_save()
                return {"status": "plan_repair", "tool": "plan",
                        "question": ("The step '%s' refers to something "
                                     "earlier, but no step has produced a "
                                     "date or value to use. Say the step "
                                     "again plainly, or say 'skip this "
                                     "step'." % s["text"]),
                        "plan": self._plan_summary()}
            self._in_plan = True
            try:
                r = self._handle(text)
            finally:
                self._in_plan = False
            if r.get("status") == "pending_confirm":
                s["status"] = "confirm"
                if self.pending:
                    self.pending["plan_step"] = idx
                self._plan_save()
                r["plan"] = self._plan_summary()
                r["plan_step"] = idx + 1
                return r
            if r.get("status") in ("abstain", "declined"):
                s["status"] = "repair" if r.get("status") == "abstain" \
                    else "pending"
                q = self._plan_repair_question(s["text"], r)
                self._plan_save()
                return {"status": "plan_repair", "tool": "plan",
                        "question": q, "reason": r.get("reason"),
                        "plan": self._plan_summary()}
            s["status"] = "done"
            s["result"] = r
            self._plan_bind(r)
            self._plan_save()

    def _plan_after_write(self, r, p):
        """The confirm gate executed a write that belonged to a plan step:
        mark the step done and continue the plan."""
        i = p.get("plan_step")
        if i is None or self.plan is None or i >= len(self.plan["steps"]):
            return r
        s = self.plan["steps"][i]
        s["status"] = "done"
        s["result"] = r
        self._plan_bind(r)
        self._plan_save()
        return self._plan_run()

    def _docs_manifest_path(self):
        return os.path.join(self.data, "docs_manifest.json")

    def _docs_modules(self):
        # lazy import: numpy/sklearn only load once an archive is actually used,
        # so the stdlib-only suites and a bare ToolCtl stay import-hermetic
        # the network and its ingestion live in model/ in the engine repo,
        # and at the repo root in older checkouts: search both
        roots = [PARENT, os.path.join(PARENT, "model")]
        try:
            for _root in roots:
                if _root not in sys.path:
                    sys.path.insert(0, _root)
            try:
                import ingest
            except ImportError:
                ingest = _ABSENT
            try:
                import consumer_extract
            except ImportError:
                consumer_extract = _ABSENT
            if ingest is _ABSENT:
                # say what is actually wrong: a bare tool server has no docs
                # model, and "no readable files" would blame the user's folder
                raise RuntimeError(
                    "the docs layer is not importable from %s - this build "
                    "carries records only" % " or ".join(roots))
            return ingest, consumer_extract
        except Exception as e:
            raise RuntimeError(
                "docs layer unavailable (%s); the server needs the venv python "
                "with numpy+sklearn" % e) from e

    def _docs_source(self, tx, hdr):
        """The file an answer came from, and the part of it that said so.

        A citation naming the whole book is true and useless: the person still
        has to find the passage themselves. Ingest records which section each
        span belongs to (a heading chain, or a PDF page), so this looks the
        passage back up in the archive and says where it was read. A document
        that declared no sections returns the filename alone, because naming a
        section nobody wrote dresses a guess up as a citation.
        """
        ctx = (getattr(self, "docs", None) or {}).get("ctx") or {}
        doc, secs = ctx.get("doc") or b"", ctx.get("sections") or []
        if not secs or not tx:
            return hdr
        try:
            at = doc.find(tx.encode("latin-1"))
        except (UnicodeEncodeError, AttributeError):
            return hdr
        if at < 0:
            return hdr
        for s in secs:
            if s.get("start", 0) <= at < s.get("end", 0):
                part = (s.get("section") or "").strip()
                return "%s > %s" % (hdr, part) if part else hdr
        return hdr

    def _docs_collect(self, path, everything=False):
        path = os.path.expanduser(path.strip().strip("'\"").rstrip(".,;:!?"))
        if os.path.isdir(path):
            out = []
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(d for d in dirs
                                  if not d.startswith(".")
                                  and d not in DOCS_SKIP_DIRS)
                for f in sorted(files):
                    if not f.startswith("."):
                        out.append(os.path.join(root, f))
            # whole-repo mode: every file in the tree, docs-only heuristic off
            if everything:
                return path, out, False, ""
            # a repo root is 40k files of code and fixtures with the
            # architecture prose living in its ~1k documents; when a folder
            # holds 100+ document files, "Read <repo>" means the documentation
            # corpus. A code folder (no documents) reads everything.
            docs = [f for f in out
                    if os.path.splitext(f)[1].lower() in DOCS_DOC_EXT
                    and os.path.basename(f).lower()
                    not in DOCS_JUNK_BASENAMES]
            junk = len([f for f in out
                        if os.path.basename(f).lower() in DOCS_JUNK_BASENAMES])
            if len(docs) >= 100:
                note = ""
                if junk:
                    note = ("skipped %d generated files (search indexes)"
                            % junk)
                if len(docs) > DOCS_MAX_FILES:
                    # a generated-site corpus (9k+ documents, node_modules
                    # included) still means its REAL docs: keep the
                    # shallowest files - the hand-written tree beats the
                    # vendored depth - and say exactly what was left out
                    docs.sort(key=lambda p: (p[len(path):].count("/"), p))
                    kept = docs[:DOCS_MAX_FILES]
                    note = ("took the %d shallowest documents of %d - "
                            "deeper files were left out"
                            % (len(kept), len(docs))) + ("; " + note
                                                        if note else "")
                    return path, kept, True, note
                return path, docs, True, note
            return path, out, False, ""
        if os.path.isfile(path):
            return path, [path], False, ""
        return path, None, False, ""

    def _docs_ingest(self, path, everything=False):
        # docs gate: ingestion reads files from the host - the policy
        # sees the path and may scope a principal to allowed roots
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "ingest",
            "mutation": True, "path": path,
            "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "ingest", "note": note}
        src, files, docsonly, note = self._docs_collect(path, everything)
        if files is None:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "docs path not found: %s" % src}
        excluded = self._docs_excluded()
        if excluded:
            if os.path.isfile(src):
                # reading that very file again is asking for it back
                self._docs_include(os.path.basename(src))
            else:
                # a forgotten file stays forgotten when its folder is read
                files = [f for f in files
                         if os.path.basename(f).lower() not in excluded]
        if len(files) > DOCS_MAX_FILES:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "docs folder exceeds %d files" % DOCS_MAX_FILES}
        ingest, _ce = self._docs_modules()
        kept, skipped, total = [], [], 0
        for f in files:
            try:
                blob, _kind = ingest.read_file(f)
            except Exception as e:
                skipped.append({"file": os.path.basename(f), "error": str(e)[:120]})
                continue
            total += len(blob)
            if total > DOCS_MAX_BYTES:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "docs archive exceeds %d MB"
                                  % (DOCS_MAX_BYTES // 1024 // 1024)}
            kept.append(f)
        if not kept:
            detail = "no readable files in %s" % src
            if not files:
                # told apart from unreadable, because the answer to "read it
                # again" is different when the file was forgotten on purpose
                detail = "every file in %s is forgotten" % src
            return {"status": "abstain", "reason": "no_tool", "detail": detail}
        doc, L, ctx = ingest.ingest_files(kept)
        self.docs = {"doc": doc, "L": L, "ctx": ctx, "files": kept,
                     "skipped": skipped, "source": src}
        # manifest: a fresh instance lazily re-ingests the same folder, so the
        # archive survives restarts (files are re-read, so edits are picked up)
        json.dump({"paths": [src], "everything": bool(everything)},
                  open(self._docs_manifest_path(), "w"))
        try:
            remembered = self._documentary_memory(doc, ctx.get("sections"),
                                                 kept)
        except Exception as e:
            sys.stderr.write("rebar documentary mirror failed: %s\n" % e)
            remembered = {"written": 0, "reason": "failed"}
        r = {"status": "done", "tool": "docs", "action": "ingest",
             "files": len(kept), "bytes": len(doc), "source": src,
             "documents_only": docsonly, "skipped": skipped,
             "memory": remembered}
        if note:
            r["note"] = note
        return r

    def _docs_reload(self):
        if self.docs is not None or not os.path.exists(self._docs_manifest_path()):
            return
        try:
            man = json.load(open(self._docs_manifest_path()))
            ev = bool(man.get("everything"))
            for p in man.get("paths", []):
                self._docs_ingest(p, ev)
        except Exception as e:
            sys.stderr.write("rebar docs reload failed: %s\n" % e)

    def _docs_excluded(self):
        """The file names this archive is not holding any more.

        The manifest lists folders, so a restart re-ingests everything in them.
        A document forgotten on its own would come back on the next start unless
        the forget is written down, and a forget that lasts until the next start
        is not a forget.
        """
        try:
            man = json.load(open(self._docs_manifest_path()))
        except Exception:
            return set()
        if not isinstance(man, dict):
            return set()
        return {str(n).strip().lower() for n in (man.get("forgotten") or [])
                if str(n).strip()}

    def _docs_include(self, name):
        """A forgotten file that is ingested again rejoins the archive.

        The exclusion is what keeps a forgotten file out when its folder is read
        again, so it has to be withdrawn when the owner asks for that file by
        name, or the request would be silently ignored by its own record.
        """
        try:
            man = json.load(open(self._docs_manifest_path()))
        except Exception:
            return
        if not isinstance(man, dict):
            return
        held = [n for n in (man.get("forgotten") or []) if isinstance(n, str)]
        kept = [n for n in held if n.lower() != name.lower()]
        if len(kept) == len(held):
            return
        man["forgotten"] = kept
        try:
            json.dump(man, open(self._docs_manifest_path(), "w"))
        except Exception as e:
            sys.stderr.write("rebar docs exclusion write failed: %s\n" % e)

    def _docs_forget(self, name=None):
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "forget",
            "mutation": True, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "forget", "note": note}
        name = os.path.basename(str(name or "").strip()) or None
        if name:
            # One document. The index holds the whole archive as one body, so it
            # is dropped and rebuilt on the next use without this file, and the
            # name goes into the manifest because the manifest records folders:
            # without the exclusion the file reads straight back on the restart.
            self.docs = None
            try:
                man = json.load(open(self._docs_manifest_path()))
            except Exception:
                man = {}
            if not isinstance(man, dict):
                man = {}
            held = [n for n in (man.get("forgotten") or []) if isinstance(n, str)]
            if name.lower() not in [n.lower() for n in held]:
                held.append(name)
            man["forgotten"] = held
            man.setdefault("paths", [])
            try:
                json.dump(man, open(self._docs_manifest_path(), "w"))
            except Exception as e:
                sys.stderr.write("rebar docs exclusion write failed: %s\n" % e)
            try:
                forgotten = self._totem_forget_documentary([name])
            except Exception as e:
                sys.stderr.write("rebar totem docs forget failed: %s\n" % e)
                forgotten = {"forgotten": 0, "reason": "failed"}
            return {"status": "done", "tool": "docs", "action": "forget",
                    "document": name, "memory": forgotten}
        self.docs = None
        if os.path.exists(self._docs_manifest_path()):
            os.remove(self._docs_manifest_path())
        # The index is not the memory. Every section written at ingest lives in
        # the store under its own id, and clearing the manifest left all of it
        # answering questions about documents that had just been forgotten, so
        # the forget reaches the memory as well and says how much it removed.
        try:
            forgotten = self._totem_forget_documentary()
        except Exception as e:
            sys.stderr.write("rebar totem docs forget failed: %s\n" % e)
            forgotten = {"forgotten": 0, "reason": "failed"}
        return {"status": "done", "tool": "docs", "action": "forget",
                "memory": forgotten}

    # ---------- received files (harness uploads) ----------
    # The harness stages an upload on local disk (a verbatim read-only
    # copy) and hands the model its path. Filing it into the documents
    # tree makes it searchable by the archive model; "save this with
    # the Xs" then moves it where its siblings live.

    def _docs_tree(self):
        return os.path.join(self.data, "documents")

    def _docs_inbox_files(self):
        """Inbox contents oldest-first, so the newest received file is
        the natural target of a follow-up 'save it with the others'."""
        d = os.path.join(self._docs_tree(), "inbox")
        if not os.path.isdir(d):
            return []
        out = []
        for n in os.listdir(d):
            p = os.path.join(d, n)
            if os.path.isfile(p):
                out.append((n, p))
        out.sort(key=lambda np: os.path.getmtime(np[1]))
        return out

    def _docs_receive(self, files):
        """Copy received (name, path) uploads into documents/inbox and
        make the documents tree part of the searchable archive."""
        import shutil
        inbox = os.path.join(self._docs_tree(), "inbox")
        os.makedirs(inbox, exist_ok=True)
        kept = []
        for name, src in files or []:
            try:
                if not os.path.isfile(src):
                    continue
                leaf = os.path.basename(name or "file")
                dst = os.path.join(inbox, leaf)
                stem, ext = os.path.splitext(leaf)
                i = 2
                while os.path.exists(dst):
                    dst = os.path.join(inbox, "%s-%d%s" % (stem, i, ext))
                    i += 1
                shutil.copy2(src, dst)
                kept.append(leaf)
            except Exception:
                continue
        if kept:
            self._docs_cover_tree()
        return kept

    def _docs_cover_tree(self):
        """The documents tree (uploads and kind folders) joins the
        archive manifest, so searches cover every filed file."""
        tree = self._docs_tree()
        mp = self._docs_manifest_path()
        try:
            man = json.load(open(mp))
        except Exception:
            man = {}
        if not isinstance(man, dict):
            man = {}
        paths = [p for p in man.get("paths", []) if p != tree]
        man["paths"] = paths + [tree]
        json.dump(man, open(mp, "w"))
        # a loaded archive must see the new tree on its next search
        if self.docs is not None:
            self.docs = None

    def _docs_kind_folder(self, target, name):
        """The folder a save names: 'the reports' -> reports; 'the
        others' infers the kind from the file's own name or type."""
        words = re.sub(r"\b(?:the|my|our|other|others|same|files?|"
                       r"docs?|documents?)\b", " ", (target or "").lower())
        words = re.sub(r"[^a-z0-9 -]", " ", words).split()
        if words:
            return " ".join(words)[:40]
        low = os.path.basename(name or "").lower()
        for hint, folder in (("report", "reports"),
                             ("invoice", "invoices"),
                             ("receipt", "receipts"),
                             ("ticket", "tickets"),
                             ("photo", "photos"),
                             ("note", "notes")):
            if hint in low:
                return folder
        ext = os.path.splitext(low)[1].lstrip(".")
        return {"txt": "notes", "md": "notes"}.get(ext, "documents")

    def _docs_save(self, target):
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "save",
            "mutation": True, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "save", "note": note}
        inbox = self._docs_inbox_files()
        if not inbox:
            return {"status": "abstain", "reason": "no_subject",
                    "tool": "docs", "action": "save",
                    "detail": "no received file to save - attach one "
                              "first"}
        import shutil
        pend = set(self._pending_files or [])
        pick = [np for np in inbox if np[0] in pend] or [inbox[-1]]
        folder = self._docs_kind_folder(target, pick[0][0])
        dst_dir = os.path.join(self._docs_tree(), folder)
        os.makedirs(dst_dir, exist_ok=True)
        moved = []
        for n, p in pick:
            dst = os.path.join(dst_dir, n)
            stem, ext = os.path.splitext(n)
            i = 2
            while os.path.exists(dst):
                dst = os.path.join(dst_dir, "%s-%d%s" % (stem, i, ext))
                i += 1
            shutil.move(p, dst)
            moved.append(dst)
        self._docs_cover_tree()
        self._pending_files = []
        return {"status": "done", "tool": "docs", "action": "save",
                "folder": folder, "files": [os.path.basename(p)
                                            for p in moved],
                "path": moved[0] if len(moved) == 1 else dst_dir}

    # ---------- databases layer: connect a file, ask it questions ----------
    def _database_command(self, text, low):
        """Connect/list a sqlite database, or answer a question over one.

        Questions are answered only when they map onto declared roles in a
        connected database's manifest (db_tool); anything else falls through
        to normal routing untouched, so an expenses question that happens to
        contain the word "sales" is never hijacked by a database that cannot
        answer it.
        """
        layer = self.databases
        if re.match(r"connect\s+(?:the\s+)?database\b", low):
            path = None
            for tok in text.split():
                t = tok.strip("\"'`,;:")
                if "/" in t or "~" in t or t.lower().endswith(
                        (".db", ".sqlite", ".sqlite3", ".db3")):
                    path = t
                    break
            if not path:
                return {"status": "abstain", "reason": "no_database",
                        "detail": "connect which file? Say: connect "
                                  "database <path-to-sqlite-file>"}
            if not os.path.exists(os.path.expanduser(path)):
                for cand in (os.path.join(self.data, path),
                             os.path.join(self.data, "docs",
                                          os.path.basename(path))):
                    if os.path.exists(cand):
                        path = cand
                        break
            mname = re.search(r"\bas\s+([a-z0-9_-]+)\s*$", low)
            ok, note = self.policy.allowed(self.user, {
                "kind": "databases", "tool": "databases",
                "action": "connect", "mutation": True,
                "spec": BUILTIN_SPECS["databases"]})
            if not ok:
                return {"status": "abstain", "reason": "access_denied",
                        "tool": "databases", "action": "connect",
                        "note": note}
            name, err = layer.connect(path, mname.group(1) if mname else None)
            if err:
                return {"status": "abstain", "reason": "no_database",
                        "detail": err}
            return {"status": "done", "tool": "databases",
                    "action": "connect", "database": name,
                    "answer": "Connected %s:\n%s" % (name, layer.describe(name)),
                    "evidence": [{"tool": "databases", "database": name,
                                  "path": layer.dbs[name]["path"],
                                  "tables": sorted(layer.dbs[name]["tables"])}]}
        if re.match(r"(list|show)\s+databases?\b", low):
            if not layer.names():
                return {"status": "abstain", "reason": "no_database",
                        "detail": "no database is connected. Say: connect "
                                  "database <path-to-sqlite-file>"}
            return {"status": "done", "tool": "databases",
                    "action": "query",
                    "answer": "\n".join(layer.describe(n)
                                        for n in layer.names()),
                    "evidence": [{"tool": "databases",
                                  "databases": layer.names()}]}
        dlm = re.match(r"(?:download|export|send(?: me)?|give me)?\s*"
                       r"(?:the\s+)?(?:last\s+(?:list|result|answer)\s+)?"
                       r"(?:as\s+)?(csv|xlsx)\b", low) \
            or re.match(r"^(csv|xlsx)\s*$", low)
        yes = low.strip().strip(".!") in ("yes", "yeah", "yep", "sure",
                                          "ok", "okay", "please", "go ahead")
        if dlm or yes:
            if not getattr(self, "_last_export", None):
                if dlm:
                    return {"status": "abstain", "reason": "no_record",
                            "detail": "nothing to export yet: ask for a "
                                      "list first, then ask for the file"}
                return None
            fmts = [dlm.group(1)] if dlm else ["csv", "xlsx"]
            files = [self._write_export(f) for f in fmts]
            return {"status": "done", "tool": "databases",
                    "answer": "Here is the file: %s"
                              % ", ".join(f["path"] for f in files),
                    "downloads": files,
                    "evidence": [{"tool": "databases", "kind": "export",
                                  "downloads": files}]}
        if not layer.names():
            return None
        dbish = bool(re.search(r"\bdatabase\b|\btable\b", low)) \
            or low.strip().startswith(("select ", "with ")) \
            or any(re.search(r"\b%s\b" % re.escape(t.lower()), low)
                   for db in layer.dbs.values() for t in db["tables"])
        if db_tool.WRITE_RE.search(low) and not dbish:
            return None
        if not (dbish or self._database_intent(low)):
            return None
        ok, note = self.policy.allowed(self.user, {
            "kind": "databases", "tool": "databases", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["databases"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "databases", "action": "query", "note": note}
        got = layer.ask(text)
        intent = got.pop("db_intent", False)
        if got.get("status") == "done" or intent \
                or got.get("reason") in ("read_only", "no_rows", "no_record"):
            got.setdefault("tool", "databases")
            exp = got.pop("export", None)
            if exp:
                self._last_export = exp
                fmt_req = re.search(r"\b(csv|xlsx)\b", low)
                if fmt_req:
                    got["downloads"] = [self._write_export(fmt_req.group(1))]
                else:
                    got["export_offer"] = True
                    if "Want a CSV or XLSX?" not in got["answer"]:
                        got["answer"] += "\nWant a CSV or XLSX?"
            return got
        return None

    def _write_export(self, fmt):
        """Materialise the last list answer as a downloadable file."""
        import csv as _csv
        exp = self._last_export or {}
        slug = re.sub(r"[^a-z0-9]+", "-",
                      str(exp.get("title") or "export").lower()).strip("-")
        slug = slug[:60] or "export"
        edir = os.path.join(self.data, "exports")
        os.makedirs(edir, exist_ok=True)
        path = os.path.join(edir, "%s.%s" % (slug, fmt))
        if fmt == "xlsx":
            db_tool.write_xlsx(path, exp.get("headers") or [],
                               exp.get("rows") or [])
        else:
            with open(path, "w", newline="", encoding="utf-8") as fh:
                w = _csv.writer(fh)
                if exp.get("headers"):
                    w.writerow(exp["headers"])
                w.writerows(exp.get("rows") or [])
        return {"format": fmt, "path": path,
                "label": "Download %s" % fmt.upper()}

    def _database_intent(self, low):
        """Looks like a question over connected data, before parsing it."""
        if re.match(r"compare\b", low):
            return True
        if re.match(r"(which|what|how much|how many)\b", low) and \
                (db_tool.QUARTER_RE.search(low)
                 or re.search(r"\b(sales|revenue|amount|quarter)\b", low)):
            return True
        return False

    # ---------- research reports: docs first, then research ----------
    def _research_module(self):
        try:
            import research_loop
            return research_loop
        except Exception:
            pass
        here = os.path.dirname(os.path.abspath(__file__))
        cand = os.path.normpath(os.path.join(
            here, "..", "..", "rebar", "tool_system", "research_loop.py"))
        if os.path.exists(cand):
            import importlib.util
            spec = importlib.util.spec_from_file_location(
                "research_loop", cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return mod
        return None

    def _local_material(self, topic, rl):
        """Sentences about `topic` already on this install: the owner's
        documents folder first, then documentary memory. Each carries the
        file it came from, so a report cites the folder it read."""
        if rl is not None:
            want = set(rl.terms(topic))
            sents = rl.sentences
        else:
            want = {w for w in re.findall(r"[a-z][a-z'-]{3,}", topic.lower())}
            sents = lambda t: [s.strip() for s in
                               re.split(r"(?<=[.!?])\s+", t or "")
                               if len(s.split()) >= 8]
        picked = []
        docs_dir = os.path.join(self.data, "docs")
        if os.path.isdir(docs_dir):
            for root, _dirs, files in os.walk(docs_dir):
                for fn in sorted(files):
                    if not fn.lower().endswith((".md", ".txt")):
                        continue
                    try:
                        body = open(os.path.join(root, fn),
                                    encoding="utf-8", errors="replace").read()
                    except OSError:
                        continue
                    for s in sents(body):
                        hit = len(want & {w.lower() for w in
                                          re.findall(r"[a-z][a-z'-]+", s.lower())})
                        if hit:
                            picked.append({"text": s, "url": fn,
                                           "title": fn, "score": hit,
                                           "local": True})
        try:
            client = self._totem()
        except Exception:
            client = None
        if client is not None:
            try:
                for item in client.memory_search(
                        topic, tags=["rebar", "memory:documentary"],
                        limit=10) or []:
                    body = item.get("statement") or ""
                    for s in sents(body):
                        hit = len(want & {w.lower() for w in
                                          re.findall(r"[a-z][a-z'-]+", s.lower())})
                        if hit:
                            picked.append({"text": s,
                                           "url": item.get("id") or "memory",
                                           "title": "documentary memory",
                                           "score": hit, "local": True})
            except Exception:
                pass
        seen, uniq = set(), []
        for c in picked:
            if c["text"] in seen:
                continue
            seen.add(c["text"])
            uniq.append(c)
        uniq.sort(key=lambda c: -c["score"])
        return uniq

    def _do_research(self, topic, target_words):
        """The web half, injected in tests. Default: research_loop over the
        local search proxy; every failure degrades to an empty, named gap
        rather than prose of our own."""
        if self._research_run is not None:
            return self._research_run(topic, target_words)
        rl = self._research_module()
        if rl is None:
            return {"claims": [], "sources": [], "words": 0,
                    "blocked": "research loop unavailable in this build"}
        try:
            got = rl.run(topic, rl.searx_search, rl.page_text,
                         target_words=int(target_words))
            return {"claims": got.get("claims") or [],
                    "sources": got.get("sources") or [],
                    "words": got.get("words") or 0,
                    "blocked": got.get("blocked")}
        except Exception as exc:
            return {"claims": [], "sources": [], "words": 0,
                    "blocked": "%s: %s" % (exc.__class__.__name__, exc)}

    def _research_command(self, text, low):
        if not (re.search(r"\breport\b", low) or low.startswith("research")):
            return None
        rl = self._research_module()
        pages = 500
        target = 1000
        m = re.search(r"(\d+)\s*(pages?|words?)\b", low)
        numword = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3,
                   "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
                   "nine": 9, "ten": 10}
        mw = re.search(r"\b(a|an|one|two|three|four|five|six|seven|eight|"
                       r"nine|ten)\s+(pages?|words?)\b", low)
        if m:
            target = int(m.group(1)) * (pages if m.group(2).startswith("page") else 1)
        elif mw:
            n = numword[mw.group(1)]
            target = n * (pages if mw.group(2).startswith("page") else 1)
        # topic extraction: cut the imperative tail first, then the lead verb
        s = text.strip()
        tail = re.search(r"\s+(?:and\s+)?(?:give me|write|produce|compose)\b.*$",
                         s, re.I)
        if tail and tail.start() > 0:
            s = s[:tail.start()].strip()
        s2 = re.sub(r"^research\s+(?:about\s+|on\s+)?", "", s, flags=re.I)
        if s2 != s:
            s = s2
        else:
            m2 = re.search(r"\b(?:about|on)\s+(.+)$", s, re.I)
            if m2:
                s = m2.group(1)
        s = re.sub(r"\s*(?:\d+|a|an|one|two|three|four|five|six|seven|eight|"
                   r"nine|ten)?\s*(?:pages?|words?|report|summary)\s*$",
                   "", s.strip(), flags=re.I)
        s = re.sub(r"^(?:give me|write|produce|compose|prepare)\b[^,]*?\b(?:about|on)\s+",
                   "", s, flags=re.I)
        topics = [t.strip().strip(".,;:!?")
                  for t in re.split(r"\s+and\s+", s) if t.strip()]
        topics = [t for t in topics
                  if t.lower() not in ("report", "summary")]
        if not topics:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "research what? Name the subject, e.g.: "
                              "research about tide clocks, 500 words"}
        ok, _note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "query"}
        web_ok, _wnote = self.policy.allowed(self.user, {
            "kind": "web", "tool": "web", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["web"]})
        per_topic = max(50, target // max(1, len(topics)))
        sections, gaps = [], []
        words_total = local_total = web_total = 0
        for topic in topics:
            local = self._local_material(topic, rl)
            picked, used = [], 0
            for c in local:
                w = len(c["text"].split())
                if used and used + w > per_topic:
                    continue
                picked.append(dict(c, cited=c["url"]))
                used += w
            blocked = None
            if used * 2 < per_topic:
                if web_ok:
                    got = self._do_research(topic, per_topic - used)
                    blocked = got.get("blocked")
                    for c in got.get("claims") or []:
                        w = len(c["text"].split())
                        if used and used + w > per_topic:
                            continue
                        picked.append({"text": c["text"], "url": c["url"],
                                       "title": c.get("title") or c["url"],
                                       "cited": c["url"], "local": False})
                        used += w
                else:
                    blocked = "web research denied by the access policy"
            if not picked:
                gaps.append("%s: no local material%s" % (
                    topic, (" and research unavailable (%s)" % blocked)
                    if blocked else " and research found nothing usable"))
            sections.append((topic, picked, blocked))
            words_total += used
            local_total += sum(len(c["text"].split()) for c in picked
                               if c.get("local"))
            web_total += sum(len(c["text"].split()) for c in picked
                             if not c.get("local"))
        slug = re.sub(r"[^a-z0-9]+", "-",
                      "-".join(topics).lower()).strip("-")[:60] or "report"
        rdir = os.path.join(self.data, "reports")
        os.makedirs(rdir, exist_ok=True)
        path = os.path.join(rdir, "%s-%d.md" % (slug, target))
        lines = ["# Research report: %s" % " and ".join(topics), "",
                 "*%d of %d words sought (%d pages at 500 words/page). "
                 "%d words from your documents, %d from research.*"
                 % (words_total, target, round(target / 500.0, 1),
                    local_total, web_total), ""]
        for topic, picked, blocked in sections:
            lines.append("## %s" % topic.capitalize())
            lines.append("")
            if picked:
                lines.append(" ".join("%s [%s]" % (c["text"], c["cited"])
                                      for c in picked))
            else:
                lines.append("Nothing usable was found locally"
                             + ((" and research was unavailable (%s)."
                                 % blocked) if blocked
                                else "."))
            lines.append("")
        if gaps:
            lines.append("## Gaps")
            lines.append("")
            lines.append("\n".join("- %s" % g for g in gaps))
            lines.append("")
        body = "\n".join(lines)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        answer = ("Report written to %s: %d of %d words about %s. "
                  "%d words from your documents, %d researched."
                  % (path, words_total, target, " and ".join(topics),
                     local_total, web_total))
        if gaps:
            answer += " Gaps: %s" % "; ".join(gaps)
        return {"status": "done", "tool": "documents", "action": "query",
                "answer": answer,
                "evidence": [{"tool": "documents", "kind": "research-report",
                              "file": path, "words": words_total,
                              "target_words": target, "topics": topics,
                              "local_words": local_total,
                              "researched_words": web_total,
                              "gaps": gaps}]}

    def _docs_command(self, text, low):
        m = DOCS_SAVE_RE.search(text)
        if m:
            return self._docs_save(m.group(1).strip().strip(".,;:!?"))
        one = DOCS_FORGET_ONE_RE.search(text)
        if one:
            # a named file, not the archive: the review asks that one document be
            # forgettable, and the whole-archive forget is the blunt version
            return self._docs_forget(one.group(1).strip())
        if DOCS_FORGET_RE.search(text):
            # A forget with no archive loaded is a finished forget, not a
            # sentence this engine cannot read. Abstaining here answered "forget
            # my documents" with no_tool, which handed a destructive instruction
            # to the web fallback and left whatever an earlier ingest had written
            # into memory exactly where it was.
            return self._docs_forget()
        m = (DOCS_BARE_RE.search(text) or DOCS_RE.search(text)
             or DOCS_ANSWER_RE.search(text))
        if not m:
            # a GUI may paste the folder's CONTENT after the read command; the
            # command itself is then only the first line
            first = text.split("\n", 1)[0]
            m = (DOCS_BARE_RE.search(first) or DOCS_RE.search(first)
                 or DOCS_ANSWER_RE.search(first))
        if not m:
            # last resort: GUI wrappers, filler words ("read the file in
            # ..."), trailing punctuation - a read-ish message naming an
            # EXISTING folder must ingest it, never fall through to a bare
            # "no tool matched" abstain
            if re.search(r"\b(?:read|load|ingest|index|open|use|point)\b", low):
                for cand in re.finditer(r"[~/][^\s'`\"()\[\]{},;]+", text):
                    p2 = os.path.expanduser(cand.group(0).rstrip(".,;:!?"))
                    if os.path.isdir(p2) or os.path.isfile(p2):
                        return self._docs_ingest(
                            p2, bool(DOCS_ALL_RE.search(text)))
            return None
        path = m.group(1)
        # a captured non-path ("answer questions about philosophy") must fall
        # through to normal routing, not abort; a path-LIKE capture that does
        # not exist is a missing folder (a garbled paste) and gets said so
        # instead of rendering as a bare "I won't answer that"
        p = os.path.expanduser(path.strip().strip("'\"").rstrip(".,;:!?"))
        if not os.path.exists(p):
            if "/" in p or p.startswith("~"):
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "path not found: %s" % p}
            return None
        return self._docs_ingest(path, bool(DOCS_ALL_RE.search(text)))

    def _surface(self, name):
        """The declared surface, or {} when the registry does not describe it.

        Surfaces are the answer paths that are not record tools: the open web,
        the documentary archive, smalltalk. The declaration says where an
        answer comes from, what counts as evidence for it, and whether it may
        answer a question about the user's own records. An undeclared surface
        reads as {}, and every guard that uses one fails closed on that.
        """
        return (self.registry.get("surfaces") or {}).get(name) or {}

    def _personal_ask(self, text):
        """True when the turn asks about the user's own records.

        "what is my wifi", "where is my passport", "how many meds do I
        take": the answer can only come from the user's own store, so a web
        result is never an acceptable source for it. A miss on one of these
        is an honest abstain, not a reason to go looking on the internet.

        The rule has to hold in the language the person asks in, and until
        08/12/26 this guard only spoke English. "cuanto gaste en total" has no
        word for "I" anywhere in it, so nothing here matched, and the question
        left for the open web, which answered it with strangers' words about
        metabolic rate under citations that made them look like an answer to the
        question asked.

        The repair on that day was a shape test - an interrogative plus a
        possessive or a first-person verb - and measured over sixteen Spanish
        sentences it was wrong in both directions at once: "mis gastos de este
        mes" has no question word and went to the search engine anyway, while
        "como arreglo la cadena de mi bicicleta" was refused for the possessive
        in it. A possessive with no question word is a lookup written as a noun
        phrase, and a possessive inside a how-to is not, which is the line
        English already draws at "how do I fix my bike chain".

        Two sentences are refused on purpose because nothing here can tell them
        apart from a lookup: "cual es la capital de mi pais" and "que significa
        la palabra mi" both read as questions about the asker's world. The cost
        of being wrong that way is a refusal the person can rephrase; the cost
        of the other way is a confident answer from strangers.
        """
        low = re.sub(r"\s+", " ", (text or "").lower()).strip()
        flat = _plain(low)
        if re.search(r"\b(?:my|our|mine|ours)\b", flat):
            if re.match(r"^(?:what|who|where|when|which|whose)"
                        r"(?:'s|\s+(?:is|are|was|were))\b", flat):
                return True
            if re.match(r"^how (?:many|much)\b[^?]*\b(?:do|does|did|have)\b",
                        flat):
                return True
            if re.match(r"^(?:show|list|tell) (?:me )?(?:my|our)\b", flat):
                return True
        mine = bool(_ES_MINE.search(flat))
        asks = bool(_ES_ASK.search(flat))
        if mine and not asks:
            # "mi lista de compras", "mis gastos de este mes": a lookup written
            # as a noun phrase, with no question in it to answer from the web
            return True
        if asks and not _ES_HOWTO.match(flat) and (mine
                                                   or _ES_DID.search(flat)):
            return True
        return False

    def _personal_statement(self, text):
        """The store a plainly stated fact belongs in, or None.

        A sentence the owner states about their own world names no tool, so
        routing finds nothing, and the last resort used to hand it to the open
        web: "my bike is blue" came back as strangers' words about bicycles,
        with citations that made it look like an answer, and the owner's own
        sentence was transmitted to a search engine on the way. The cue
        ("remember that ...") was doing work it should not have to do.

        Only the shape "my <thing> is <value>" is claimed here, because it is
        the one the facts store already reads as a topic and a value, and only
        when nothing else routed: "my meeting is at 3pm" belongs to meetings,
        which claims it first. A statement naming something that looks like a
        secret is still refused by the facts store, which is the answer such a
        sentence should get - a refusal, never a lookup.
        """
        low = re.sub(r"\s+", " ", (text or "").lower()).strip()
        if not low or low.endswith("?"):
            return None
        if re.match(r"^(?:what|who|where|when|which|whose|how|why|is|are|was|"
                    r"do|does|did|can|could|should|would|list|show)\b", low):
            return None
        m = re.match(r"^(?:my|our)\s+([a-z0-9][a-z0-9'\- ]{0,40}?)\s+"
                     r"(?:is|are|was|were)\s+(\S.{0,80})$", low)
        if not m:
            return None
        words = m.group(1).strip().split()
        if not words or len(words) > 3:
            return None
        if set(words) & LEARN_STOP:
            return None
        return "facts" if "facts" in (self.tools or {}) else None

    def _web_answer(self, text):
        """Fetch-and-condense web lookup (web_fetch.condense). Abstains
        honestly when the proxy is down or returns nothing; never
        records - a lookup leaves no trace in the archives."""
        m = WEB_RE.search(text.strip())
        if not m:
            return None
        q = next((g for g in m.groups() if g), "").strip(" \t.,;:!?\"'")
        if not q:
            return None
        if q.lower() in ("it", "that", "this", "them", "him", "her") \
                and (self._last_question or ""):
            # pronoun binding: "search the web for it" carries the last
            # question the user asked, not the literal word "it"
            q = self._last_question
        return self._web_lookup(q, resort=False)

    def _web_lookup(self, q, resort=False):
        """One read-only search-proxy lookup, shared by the explicit web
        command and the last-resort fallback. Nothing is ever recorded."""
        q = (q or "").strip(" \t.,;:!?\"'")
        if not q:
            return None
        ok, note = self.policy.allowed(self.user, {
            "kind": "web", "tool": "web", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["web"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "web", "action": "query", "note": note}
        try:
            try:
                import web_fetch
            except ImportError:
                web_fetch = _ABSENT
            res = web_fetch.condense(q)
            st, value, src = res[0], res[1], res[2]
            hits = res[3] if len(res) > 3 else []
        except Exception as e:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "web model error: %s" % e, "tool": "web",
                    "action": "query"}
        if st != "answer":
            return {"status": "abstain", "reason": "no_tool",
                    "detail": value, "tool": "web", "action": "query"}
        out = {"status": "done", "tool": "web", "action": "query",
               "query": q, "value": value, "source": src}
        # a cited summary when the condenser handed back structured rows;
        # the raw condensation stays on the dict as the fallback view
        try:
            if hits:
                summ, srcs = web_fetch.digest(q, hits)
                if summ:
                    out["summary"] = summ
                    out["sources"] = srcs
        except Exception:
            pass
        if resort:
            out["resort"] = True
        return out

    def _docs_answer(self, text, depth=False):
        """Consumer QA over the loaded archive. Answer/conflict -> response dict;
        abstain -> None with the reason stashed for the final no_tool note."""
        # read gate: a principal may be barred from the archive entirely
        ok, note = self.policy.allowed(self.user, {
            "kind": "docs", "tool": "docs", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["docs"]})
        if not ok:
            self._docs_note = "the access policy denies the document " \
                              "archive for this workspace"
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "docs", "action": "query", "note": note}
        if self.docs is None:
            self._docs_reload()
            if self.docs is None:
                return None
        _ingest, ce = self._docs_modules()
        # a trailing summary request rides on a real question: answer the
        # question, refuse the summary explicitly - silently ignoring half
        # of what was asked is not honest
        want_note = False
        q = text
        ms = DOCS_SUMMARY_RE.search(text)
        if ms:
            q = text[:ms.start()].strip(" ,;:.?!")
            if not q:
                return None      # a pure summary request: the pipeline abstains
            want_note = True
        # "how does X work" is the explain question in working clothes:
        # rewrite into the measured explain path. A family plural ("how
        # do the G series work") stays as written - the roster branch owns
        # it; a bare pronoun resolves to the last docs topic.
        mh = HOW_WORKS_RE.match(q)
        if mh:
            subj = mh.group(1).strip()
            if not re.match(r"^[a-z][\s-]*(?:series|rules|family|class|"
                            r"group)s?\s*$", subj.lower()):
                if subj.lower() in ("it", "that", "this", "they", "you"):
                    subj = (self._docs_topic or "").strip()
                    if not subj:
                        return {"status": "abstain", "reason": "no_tool",
                                "detail": "work out of what? the thread of "
                                "the last question is not on record - name "
                                "the subject"}
                self._docs_topic = subj
                q = "explain %s" % subj
                depth = True
        # a possessive anaphor binds to the last what-is subject: after
        # "what is H064", "explain its architecture" is about H064, not
        # whatever the archive ranks first for "architecture" alone
        if (self._docs_topic and re.search(r"\b(?:its|it)\b", q)
                and re.search(r"\b(?:explain|describe|architecture|"
                              r"diagram|flow|pipeline|scope)\b", q)):
            tail = re.sub(r"\b(?:can|could|you|please|explain|"
                          r"describe|tell|me|about|its|it|the|of|is|"
                          r"what|how)\b", " ", q.lower())
            tail = " ".join(tail.split()).strip(" ?!.,")
            if tail:
                q = "%s %s" % (self._docs_topic, tail)
            else:
                q = "what is %s" % self._docs_topic
        try:
            status, value, span = ce.answer(q, self.docs["L"], self.docs["ctx"],
                                            depth=depth)
        except Exception as e:
            sys.stderr.write("rebar docs answer failed: %s\n" % e)
            self._docs_note = "docs layer error: %s" % e
            return None
        if status == "abstain":
            self._docs_note = value
            # a list request ("list all Z series rules") is unambiguous - the
            # docs layer owns it; falling through to a "list" keyword of the
            # shopping tool would answer the wrong question
            try:
                if ce.q_list(q):
                    return {"status": "abstain", "reason": "no_tool",
                            "detail": "documents say: %s" % value}
            except Exception:
                pass
            return None
        if isinstance(span, tuple):
            src = self._docs_source(span[0], span[1])
        elif isinstance(span, list):
            src = [self._docs_source(s[0], s[1]) if isinstance(s, tuple)
                   else s for s in span]
        else:
            src = None
        self._docs_note = None
        self._docs_last = q      # a bare depth follow-up re-asks this
        # the topic is STICKY: "explain X" or a diagram answer keeps the
        # last what-is subject alive for "how does it work" / "diagram it"
        mt = re.match(r"what (?:is|are|was|were) (.+?)(?:\s*\?|$)", q, re.I)
        if mt:
            self._docs_topic = mt.group(1).strip()
        self.docs_cta = None
        # record every ident this question touched as shown: a later ask-back
        # proposing one of them is a loop, and gets stripped from the answer.
        # the SAME repair the model applies to the question ("R 104" -> R104)
        # must apply here, or a spaced ident records nothing and the loop
        # breaker goes blind
        nq = " ".join(q.split())
        nq = re.sub(r"\b([A-Z])[\s\-\.]{1,2}(\d{1,4})\b", r"\1\2", nq)
        for idt in re.findall(r"\b[A-Za-z]+\d+[A-Za-z0-9]*\b", nq):
            low = idt.lower()
            if low not in self.docs_shown:
                self.docs_shown.append(low)
        if len(self.docs_shown) > 24:
            self.docs_shown = self.docs_shown[-24:]
        mc = re.search(r"Want to know about \*{0,2}([A-Za-z][A-Za-z0-9]*)\*{0,2}\?\s*$",
                       value or "")
        if mc:
            cta = mc.group(1)
            if cta.lower() in self.docs_shown:
                # the ask-back must not loop back to a term this session
                # already showed (R104 -> R099 -> R104)
                value = value[:mc.start()].rstrip(" \n")
            else:
                # a follow-up ("yes") resolves to this question
                self.docs_cta = cta
        if want_note:
            value += ("\n\n*(I don't write summaries - this is the grounded "
                      "extract from the archive.)*")
        # the knowledge join: what the user personally put on record rides
        # along with the document answer, cited - never mixed into it
        try:
            join = self._docs_join(q, value)
            if join:
                value += "\n\n" + join
        except Exception as e:
            sys.stderr.write("rebar docs join failed: %s\n" % e)
        return {"status": "done" if status == "answer" else "conflict",
                "tool": "docs", "action": "query", "value": value, "source": src}

    def _docs_join(self, q, value):
        """The knowledge join (plan B1, 07/12/26): relate the archive's
        answer to the user's own records - taught facts first, other
        archives and the Totem mirror to follow. Purely lexical, stage 1:
        a shared content word between the QUESTION and a record's topic
        names the relation; every attachment carries its citation; no
        match is silence, and the join NEVER edits or qualifies the
        document answer - it only appends what the user personally put
        on record. Conflict claims need semantic judgment (the pair
        scorer, B3) - a missing value in the doc text is evidence of a
        different subject far more often than of a contradiction."""
        if "facts" not in self.tools:
            return None
        qw = set(w for w in re.findall(r"[a-z0-9]{4,}", q.lower())
                 if w not in JOIN_STOP)
        lines, attached = [], set()
        if qw:
            for r in self._read("facts"):
                title = str(r.get("title", ""))
                tw = set(re.findall(r"[a-z0-9]{4,}", title.lower()))
                if not (qw & tw):
                    continue
                attached.add(title)
                lines.append("%s = %s" % (title, r.get("value")))
                if len(lines) >= 3:
                    break
        # stage 2 (plan B3): the trained pair scorer bridges same-subject
        # records whose surface vocabulary is disjoint from the question -
        # the lexical stage cannot see those. Gated by REBAR_PAIRS=1; the
        # scorer's own battery gate (pair_battery.json) demands zero wrong
        # joins on traps, and its failures fail-safe to "not related".
        if (os.environ.get("REBAR_PAIRS") == "1" and len(lines) < 3
                and value):
            try:
                try:
                    import pair_scorer
                except ImportError:
                    pair_scorer = _ABSENT
                if pair_scorer.available():
                    # the scorer's doc side is the answer's definitional
                    # first sentence - the battery's span shape - not the
                    # whole rendered answer
                    span = re.split(r"(?<=[.!?])\s", value.strip())[0]
                    for r in self._read("facts"):
                        title = str(r.get("title", ""))
                        if not title or title in attached:
                            continue
                        if pair_scorer.related(span, title,
                                               r.get("value")):
                            attached.add(title)
                            lines.append("%s = %s"
                                          % (title, r.get("value")))
                            if len(lines) >= 3:
                                break
            except Exception as e:  # never let the join break an answer
                sys.stderr.write("pair scorer join failed: %s\n" % e)
        if not lines:
            return None
        return "Related from your notes: " + "; ".join(lines) \
            + " (facts, your own record)"

    def _facts_first(self, text):
        """Possessive what-is questions about a topic the user has TAUGHT
        answer from personal facts before the document archive gets a
        chance: taught ground truth outranks retrieved documents. Fires
        only on "what is/are ... my ..." with an existing matching fact;
        everything else falls through to the archive unchanged."""
        if "facts" not in self.tools:
            return None
        if not WHAT_IS_RE.search(text):
            return None
        low = " %s " % text.lower()
        if " my " not in low:
            return None
        # the topic phrase is what follows "my"; its LAST word must appear
        # in the record title, so "what is my office kitchen" cannot
        # nominate a taught "office" fact through a shared first noun
        m = re.search(r"\bmy\s+(.+?)\s*(?:\?|$)", text.lower().strip())
        if not m:
            return None
        words = re.findall(r"[a-z0-9]+", m.group(1))
        if not words:
            return None
        last_w = words[-1]
        nouns = (self.ex_keyword(text, "facts").get("specific") or [])
        # A taught topic is the user's ground truth even when the shared
        # registry has never heard of it. This used to require one of the
        # facts tool's REGISTERED nouns to match the title as well, so a fact
        # taught as "my probe marker is ..." could be recalled only if
        # "marker" happened to be in that list; otherwise the question fell
        # through and an unrelated tool answered it. The stored title is the
        # evidence. A registered noun in the question still matches on its
        # own, which is how the long-standing topics keep their answers.
        hits = []
        for r in self._read("facts"):
            title = str(r.get("title", "")).lower()
            if last_w not in title:
                continue
            if nouns and any(_noun_rx(n).search(title) for n in nouns):
                hits.append(r)
            elif set(words) == set(re.findall(r"[a-z0-9]+", title)):
                hits.append(r)
        if not hits:
            return None
        return {"status": "done", "tool": "facts", "action": "query",
                "records": hits}

    def _named_subject(self, text, t):
        """The person a lesson names, when the lesson is about someone else.

        rebar's facts are about their owner: a topic comes from "my <noun>", so
        "remember that my sister is Ana" is teachable and "remember that Ana is
        a crane operator" is not, because no possessive names a subject and the
        name is one the registry has never heard of. Such a sentence fell
        through to the web, which answered a question about a person with a
        stranger's biography.

        The subject is what stands in front of " is ", with the teaching words
        and a leading article taken off, so "Ana is ...", "my friend Ana is ..."
        and "remember that Ana is ..." all name the same record.
        """
        if not t.get("unique_topic"):
            return None
        subject = _lesson_subject_phrase(text)
        if not subject:
            return None
        subject = re.sub(r"^(?:my|our|their|the|a|an)\s+", "", subject)
        words = re.findall(r"[a-z0-9][a-z0-9'\-]*", subject)
        if not words or len(words) > 3:
            return None
        if set(words) & (LEARN_STOP - {"my"}):
            return None
        if words[0] in ("what", "who", "where", "when", "which", "how", "why",
                        "do", "does", "did", "can", "could", "should", "would"):
            return None
        return " ".join(words)

    def _docs_diagram(self, text):
        """A diagram request over the archive: the grounded extract for the
        subject becomes a mermaid outline (topic -> its sentences). An
        anaphor tail ("make a diagram explaining it") diagrams the last
        answered topic; no topic, no match, or a thin extract is an honest
        abstain - the model never invents diagram content."""
        m = DIAGRAM_CMD.search(text)
        if not m:
            return None
        if self.docs is None:
            self._docs_reload()
            if self.docs is None:
                return None   # no archive: fall through to the normal pipeline
        tail = re.sub(r"[^\w\s-]", " ", m.group(1) or "").strip().lower()
        if tail in DIAGRAM_ANAPHORA:
            subject = self._docs_topic
            if subject is None:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "nothing to diagram yet - ask about "
                                  "something first, then say diagram it"}
        else:
            subject = tail
        _ing, ce = self._docs_modules()
        try:
            status, value, span = ce.answer("what is %s" % subject,
                                            self.docs["L"], self.docs["ctx"])
        except Exception as e:
            sys.stderr.write("rebar docs diagram failed: %s\n" % e)
            return None
        if status != "answer" or not span:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "documents say: no grounded extract for %s"
                              % subject}
        # the raw span text, not the model's formatted whatis answer
        # (that one carries a title line, meta and bullets - sentences of
        # THAT would be markdown fragments, not archive sentences)
        raw = span[0] if isinstance(span, tuple) else (
            span[0][0] if isinstance(span, list) and span else "")
        raw = re.sub(r"^###.*?\n", "", raw or "", flags=re.S)
        src = span[1] if isinstance(span, tuple) else (
            span[0][1] if isinstance(span, list) and span else None)
        sents = [s.strip() for s in re.split(r"(?<=[.!?])\s+", raw)
                 if len(s.strip()) > 20][:6]
        if len(sents) < 2:
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "the extract for %s is a single point - the "
                              "text answer stands; a diagram would add "
                              "nothing" % subject}
        def _lbl(s):
            s = (s.replace('"', "'").replace("[", "(")
                 .replace("]", ")").replace("{", "(").replace("}", ")")
                 .replace("\n", " "))
            return (s[:58] + "...") if len(s) > 60 else s
        lines = ["flowchart TD", '  R["%s"]' % _lbl(subject)]
        for i, s in enumerate(sents, 1):
            lines.append('  R --> N%d["%s"]' % (i, _lbl(s)))
        self._docs_note = None
        return {"status": "done", "tool": "docs", "action": "diagram",
                "subject": subject, "value": "\n".join(lines), "source": src}

    # ---------- help/status model (onboarding) ----------

    def _help_card(self):
        """Capability card, taught by canonical example. Data-driven where
        the data exists (the registry tool list); the parts that live
        outside the registry are listed by their own grammar."""
        names = [t["name"] for t in self.registry["tools"]]
        card = [
            {"section": "what",
             "text": ("Local recall and tool engine. I copy, rename and "
                      "retrieve - nothing is invented, and every answer "
                      "cites its source.")},
            {"section": "personal facts",
             "example": "remember that my sister is Maria",
             "then": "what is my sister's name"},
            {"section": "documents",
             "example": "read the documents in /abs/path/to/folder",
             "then": "ask e.g. when is the dentist appointment",
             "end": "forget the documents"},
            {"section": "web lookup",
             "example": "search the web for world cup 2022 winner",
             "then": "google <question> | find <thing> online"},
            {"section": "scaffold a whole app",
             "example": ("scaffold reviews_app from docs_src/"
                         "bigger_applications renaming users to reviews "
                         "everywhere")},
            {"section": "stamp one file",
             "example": ("generate audit_cmd from commands/check_cmd.py "
                         "renaming check to audit")},
            {"section": "review code",
             "example": "review app/main.py",
             "then": "review the app (whole loaded archive)"},
            {"section": "pr + maintainer",
             "example": ("what changed since HEAD~1 / "
                         "review my changes"),
             "then": ("what needs review (repo triage) / todo list / "
                      "outline app/main.py")},
            {"section": "dev workflows",
             "example": ("write tests for routers/users.py (copies "
                         "the repo's test style + signature smoke "
                         "tests) / what broke (run the tests, anchor "
                         "the traceback)"),
             "then": ("assemble staff.py from users.py and admin.py "
                      "(one file, N templates) / docstring coverage / "
                      "review gpg.py for security (bandit rules) / hunt bugs in gpg.py (corpus shape stats) / "
                      "plan app: component lines ... end (pseudocode compiled against the archive)")},
            {"section": "tools",
             "names": names,
             "example": "add milk to my shopping list"},
            {"section": "confirm gate",
             "text": ("edits and deletes always ask first - reply confirm "
                      "or decline")},
        ]
        return {"status": "done", "tool": "help", "action": "card",
                "card": card}

    def _status_card(self):
        """What is actually loaded and on record - display only."""
        counts = {}
        for t in self.registry["tools"]:
            try:
                counts[t["name"]] = len(self._read(t["name"]))
            except Exception:
                counts[t["name"]] = 0
        d = {"status": "done", "tool": "status", "action": "card",
             "user": self.user, "counts": counts}
        if self.docs is not None:
            d["docs"] = {"files": len(self.docs["files"]),
                         "bytes": len(self.docs.get("doc") or ""),
                         "source": self.docs["source"]}
        elif os.path.exists(self._docs_manifest_path()):
            try:
                man = json.load(open(self._docs_manifest_path()))
                d["docs"] = {"source": man.get("paths", []),
                             "note": "registered; loads on first use"}
            except Exception:
                pass
        if self.pending:
            p = self.pending
            d["pending"] = "%s %s" % (p.get("tool", "?"),
                                     p.get("action", "?"))
        return d

    def target_changes(self, tool, target):
        """Classify an edit target ('to X') against the tool's field types."""
        t = self.tools[tool]
        for f, ftype in t["fields"].items():
            # A meta field is never something a user edits. Taking the first
            # extractor that fired handed "update my wifi to net7" the change
            # {"source": "user"}: a fact update quietly rewrote provenance
            # instead of the value.
            if f in ("item", "title", "id", "source"):
                continue
            fn = getattr(self, "ex_" + ftype, None)
            if not fn:
                continue
            v = fn(target)
            if v is not None:
                changes = {f: v}
                # "to Monday at 9am" names a day AND a clock; taking only the
                # date moved the meeting and silently dropped 09:00
                if f == "date" and "time" in t["fields"]:
                    tv = getattr(self, "ex_" + t["fields"]["time"], None)
                    if tv is not None:
                        tvv = tv(target)
                        if tvv is not None:
                            changes["time"] = tvv
                return changes
        # A fact's target IS its value: "update my wifi to net7" has no
        # amount, date or name to parse, and the value parser wants an
        # "is X" shape. Falling back to the raw target keeps the update
        # addressable instead of abstaining with unsupported_field.
        if "value" in t["fields"] and target and target.strip():
            return {"value": target.strip()}
        return None

    # ---------- main entry ----------
    def _smalltalk(self, low):
        """Bare-phrase greeting layer. Punctuation is stripped (not
        replaced by spaces, so "what's up" -> "whats up"), whitespace
        collapsed; the result must equal a registry phrase exactly."""
        reg = self.registry.get("smalltalk") or {}
        if not reg:
            return None
        norm = re.sub(r"[^a-z0-9 ]+", "", low)
        norm = re.sub(r"\s+", " ", norm).strip()
        return reg.get(norm)

    # ---------- jobs model: standing orders ----------
    def _jobs_path(self):
        return os.path.join(self.data, "jobs.json")

    def _jobs_get(self):
        if getattr(self, "_jobs_cache", None) is None:
            self._jobs_cache = []
            if os.path.exists(self._jobs_path()):
                self._jobs_cache = json.load(open(self._jobs_path()))
        return self._jobs_cache

    def _jobs_standing(self):
        """The records that are standing jobs, by the file's own rule.

        `jobs.json` holds two shapes: standing jobs this engine created, and
        job-APPLICATION records owned by the jobs tool, which carry a title and
        nothing else. A standing job is exactly a record that carries a
        schedule. The list has always read the file that way and the tick did
        not, so the tick read `job["schedule"]` off an application record and six
        of them stopped every standing job, once a minute, as a log line that
        named neither the cause nor the consequence (08/12/26). Two paths asking
        the same question of the same file now ask it once.
        """
        return [j for j in self._jobs_get()
                if isinstance(j, dict) and "schedule" in j]

    def _jobs_save(self):
        tmp = self._jobs_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._jobs_cache or [], f, indent=1)
        os.replace(tmp, self._jobs_path())

    def _jobs_next_id(self):
        n = 0
        for j in self._jobs_get():
            m = re.match(r"j(\d+)$", j.get("id", ""))
            if m:
                n = max(n, int(m.group(1)))
        return "j%d" % (n + 1)

    @staticmethod
    def _jobs_hhmm(h, mm, ap):
        h = int(h)
        mm = int(mm or 0)
        if ap and ap.lower() == "p" and h < 12:
            h += 12
        if ap and ap.lower() == "a" and h == 12:
            h = 0
        return h % 24, mm

    def _jobs_desc(self, job):
        sch = job["schedule"]
        if sch["kind"] == "interval":
            when = "every %d minutes" % sch["minutes"]
        elif sch["kind"] == "once":
            from datetime import datetime
            when = "once at %s" % datetime.fromtimestamp(
                sch["ts"]).strftime("%d/%m/%y %H:%M")
        else:
            when = "%s at %02d:%02d" % (sch["kind"],
                                        sch.get("hh", 8), sch.get("mm", 0))
        if job["kind"] == "remind":
            what = "remind me to %s" % job["note"]
        elif job["kind"] == "docs":
            what = "digest what changed in %s" % job["target"]
        else:
            what = "morning digest"
        return "%s (%s)" % (what, when)

    def _jobs_command(self, text, low):
        """Returns a response dict when the message is a jobs command,
        None when it is not (routing proceeds normally)."""
        s = text.strip()
        md = JOBS_REMIND_DATE_RE.match(s)
        if md:
            note = md.group(1).strip()
            day = md.group(2).lower()
            from datetime import datetime, timedelta
            if md.group(3):
                hh, mm = self._jobs_hhmm(md.group(3), md.group(4),
                                         md.group(5))
            else:
                hh, mm = (20, 0) if day == "tonight" else (9, 0)
            t = datetime.strptime(
                "%s %02d:%02d" % (WEEK.get("today" if day == "tonight"
                                           else day, WEEK["today"]),
                                 hh, mm),
                "%Y-%m-%d %H:%M")
            now = datetime.now()
            if now >= t:
                t += timedelta(days=1)
            return self._jobs_pend({
                "kind": "remind", "note": note,
                "schedule": {"kind": "once", "ts": t.timestamp()}})
        m = JOBS_REMIND_RE.match(s)
        if m:
            note = m.group(1).strip()
            hh, mm = self._jobs_hhmm(m.group(3), m.group(4), m.group(5))
            rec = (m.group(2) or "").lower()
            from datetime import datetime, timedelta
            now = datetime.now()
            if rec in ("daily", "every day"):
                sched = {"kind": "daily", "hh": hh, "mm": mm}
            elif rec.startswith("weekday"):
                sched = {"kind": "weekdays", "hh": hh, "mm": mm}
            else:
                t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
                if now >= t:
                    t += timedelta(days=1)
                sched = {"kind": "once", "ts": t.timestamp()}
            return self._jobs_pend({
                "kind": "remind", "note": note, "schedule": sched})
        # "what jobs did I apply to" is the applications tracker (the jobs
        # tool), not the standing-jobs model: application phrasing falls
        # through to normal routing
        if JOBS_LIST_RE.match(s) and not re.search(r"\bappl(?:y|ied|ies|ication\w*)\b", s):
            jobs = self._jobs_standing()
            if not jobs:
                return {"status": "done", "tool": "jobs", "action": "query",
                        "records": [],
                        "reply": "no standing jobs. Say 'schedule a daily "
                                 "digest at 8am' or 'remind me to X at 6pm'."}
            return {"status": "done", "tool": "jobs", "action": "query",
                    "records": jobs,
                    "reply": "\n".join(
                        "%s - %s%s" % (j["id"], self._jobs_desc(j),
                                       "" if j.get("enabled", True)
                                       else " [done]")
                        for j in jobs)}
        if JOBS_CANCEL_RE.match(s):
            m = re.search(r"\b(j\d+)\b", s)
            # standing jobs only: an id that names a job-APPLICATION record is
            # not a job to cancel, and reading its schedule would raise
            jobs = self._jobs_standing()
            if not jobs:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "no standing jobs to cancel"}
            if m:
                tgt = [j for j in jobs if j["id"] == m.group(1)]
                if not tgt:
                    return {"status": "abstain", "reason": "no_tool",
                            "detail": "no job %s - say 'list my jobs'"
                                      % m.group(1)}
            else:
                tgt = [jobs[-1]]
            self.pending = {"action": "job_delete", "ids": [j["id"]
                                                           for j in tgt]}
            return {"status": "pending_confirm",
                    "note": "cancel %s (%s)? Reply confirm."
                            % (", ".join(j["id"] for j in tgt),
                               "; ".join(self._jobs_desc(j) for j in tgt))}
        if JOBS_DIGEST_RE.search(s) and JOBS_SCHED_RE.search(s):
            # standing jobs, not every record in the file: application records
            # share the archive and could not be cancelled to make room
            if len(self._jobs_standing()) >= JOBS_MAX_PER_USER:
                return {"status": "abstain", "reason": "unsupported",
                        "detail": "job limit reached (%d) - cancel one "
                                  "first" % JOBS_MAX_PER_USER}
            ms = JOBS_SCHED_RE.search(s)
            word = ms.group(1).lower()
            if word in ("daily", "every day"):
                kind = "daily"
            elif word.startswith("weekday"):
                kind = "weekdays"
            else:
                kind = "interval"
            hh, mm = 8, 0
            mt = JOBS_TIME_RE.search(s)
            if mt:
                hh, mm = self._jobs_hhmm(mt.group(1), mt.group(2), mt.group(3))
            elif kind == "interval":
                hh, mm = 0, int(ms.group(2) or 60)
            sched = ({"kind": "interval", "minutes": int(ms.group(2) or 60)}
                     if kind == "interval"
                     else {"kind": kind, "hh": hh, "mm": mm})
            mtp = JOBS_TARGET_RE.search(s)
            if mtp and os.path.isdir(mtp.group(1)):
                spec = {"kind": "docs", "target": mtp.group(1),
                        "schedule": sched}
            elif mtp:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "'%s' is not a folder - a docs digest "
                                  "needs an existing path" % mtp.group(1)}
            else:
                spec = {"kind": "morning", "schedule": sched}
            return self._jobs_pend(spec)
        return None

    def _jobs_pend(self, spec):
        spec["budget"] = 12  # max runs per day, the standing-trust cap
        self.pending = {"action": "job_create", "spec": spec}
        return {"status": "pending_confirm",
                "note": "create a standing job - %s. It runs by itself "
                        "(budget %d runs/day), every run is journaled, "
                        "results land under your workspace digests/. "
                        "Reply confirm to activate."
                        % (self._jobs_desc(spec), spec["budget"])}

    @staticmethod
    def _job_due(job, now):
        sch = job["schedule"]
        last = job.get("last_run_ts") or 0
        if sch["kind"] == "once":
            return (not job.get("done")) and now.timestamp() >= sch["ts"]
        if sch["kind"] == "interval":
            return now.timestamp() >= last + sch["minutes"] * 60
        t = now.replace(hour=sch.get("hh", 8), minute=sch.get("mm", 0),
                        second=0, microsecond=0)
        if sch["kind"] == "weekdays" and now.weekday() >= 5:
            return False
        return now >= t and last < t.timestamp()

    def _job_budget_ok(self, job, now):
        jp = os.path.join(self.data, "jobs_journal.jsonl")
        if not os.path.exists(jp):
            return True
        day = now.strftime("%Y-%m-%d")
        n = 0
        for line in open(jp):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("job") == job["id"] and r.get("ts", "").startswith(day):
                n += 1
        return n < job.get("budget", 12)

    def _job_render(self, job, now):
        if job["kind"] == "remind":
            return "Reminder: %s" % job["note"]
        if job["kind"] == "docs":
            snap = job.get("snapshot") or {}
            cur = {}
            for root, dirs, files in os.walk(job["target"]):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for fn in files:
                    fp = os.path.join(root, fn)
                    try:
                        cur[fp] = os.path.getmtime(fp)
                    except OSError:
                        pass
            new = sorted(set(cur) - set(snap))
            chg = sorted(f for f in set(cur) & set(snap)
                         if cur[f] != snap[f])
            gone = sorted(set(snap) - set(cur))
            job["snapshot"] = cur
            if not (new or chg or gone):
                return "Docs digest %s - no changes since the last run." \
                       % now.strftime("%d/%m/%y")
            lines = ["Docs digest %s - %s" % (now.strftime("%d/%m/%y"),
                                              job["target"])]
            lines += ["+ new: %s" % f for f in new]
            lines += ["~ changed: %s" % f for f in chg]
            lines += ["- removed: %s" % f for f in gone]
            return "\n".join(lines)
        # morning digest: render existing archives, never generate
        lines = ["Morning digest - %s" % now.strftime("%d/%m/%y")]
        for tool, label in (("meetings", "Meetings"),
                            ("meds", "Meds logged"),
                            ("expenses", "Expenses"),
                            ("shopping", "Shopping")):
            ap = self._path(tool)
            if not os.path.exists(ap):
                continue
            try:
                recs = json.load(open(ap))
            except ValueError:
                continue
            if not recs:
                continue
            if label == "Shopping":
                unbought = [r for r in recs if not r.get("bought")]
                if unbought:
                    lines.append("%s: %s" % (
                        label, ", ".join("%s (%s)" % (r.get("item", "?"),
                                                      r["id"])
                                         for r in unbought)))
            elif label == "Expenses":
                tot = sum(r.get("amount") or 0 for r in recs)
                lines.append("%s: %d records, total %g" % (
                    label, len(recs), tot))
            else:
                lines.append("%s: %s" % (label, "; ".join(
                    "%s (%s)" % (r.get("title") or r.get("who") or r.get("item") or "?", r["id"])
                    for r in recs[:6])))
        lines.append("(archives as stored - create records so this fills)")
        return "\n".join(lines)

    def _job_deliver(self, job, text, now):
        ddir = os.path.join(self.data, "digests", job["id"])
        os.makedirs(ddir, exist_ok=True)
        fp = os.path.join(ddir, now.strftime("%Y-%m-%d_%H%M") + ".txt")
        with open(fp, "w") as f:
            f.write(text + "\n")
        jsonl.append(os.path.join(self.data, "jobs_journal.jsonl"),
                     {"ts": now.isoformat(timespec="seconds"),
                      "job": job["id"], "kind": job["kind"], "file": fp})
        return fp

    def run_due_jobs(self, now=None):
        """Execute due standing jobs once, under the turn lock.

        The tick runs in its own thread here and, through jobs_tick.py, in
        its own process, both mutating the same archives as a chat turn;
        without this lock a tick and a turn interleave a read-modify-write
        and one of them vanishes. Deterministic, budgeted, journaled; one
        record per attempted run."""
        with self._lock, self._turn_lock():
            return self._run_due_jobs(now)

    def _run_due_jobs(self, now=None):
        from datetime import datetime
        now = now or datetime.now()
        out = []
        for job in self._jobs_standing():
            if not job.get("enabled", True):
                continue
            rec = {"job": job["id"], "kind": job.get("kind"),
                   "ts": now.isoformat(timespec="seconds")}
            try:
                # Inside the guard, because a scheduled record whose schedule
                # is unusable is one failed job and not a dead scheduler: the
                # due check used to sit outside it and one such record took
                # every standing job with it.
                if not self._job_due(job, now):
                    continue
                if not self._job_budget_ok(job, now):
                    rec["status"] = "budget_exhausted"
                    out.append(rec)
                    continue
                rec["file"] = self._job_deliver(
                    job, self._job_render(job, now), now)
                rec["status"] = "done"
                job["last_run_ts"] = now.timestamp()
                if job["schedule"]["kind"] == "once":
                    job["enabled"] = False
                    job["done"] = True
            except Exception as e:  # a failed job never kills the tick
                rec["status"] = "failed"
                rec["error"] = "%s" % e
            out.append(rec)
        self._jobs_save()
        return {"status": "done", "tool": "jobs", "action": "tick",
                "runs": out}

    # ---------- learn model ----------
    # ---------- corrections of intent ----------
    #
    # A correction of DATA is an edit: a value on a row changes, and the gate
    # asks before it does. A correction of INTENT is a different thing and used
    # to be nothing at all: "no, that's the expenses tool" was read as an empty
    # request, so the same question misrouted again and the owner had to phrase
    # around their own assistant. The two stay apart. A correction of intent
    # names the tool a question belonged to; it writes no row, changes no value,
    # and is kept as its own record so it can be listed and forgotten.

    # every form names a tool and nothing else: a sentence that carries a
    # request as well IS that request, and must never be read as a lesson
    CORRECTION_RES = (
        re.compile(r"^(?:no[,;.]?\s*)?(?:that'?s|that is|it'?s|it is)\s+"
                   r"(?:the|a|an)\s+([a-z][\w-]*)\s*(?:tool|log|list)?$"),
        re.compile(r"^(?:no[,;.]?\s*)?(?:i\s+)?meant\s+(?:the\s+)?"
                   r"([a-z][\w-]*)\s*(?:tool|log|list)?$"),
        re.compile(r"^(?:no[,;.]?\s*)?(?:that|it)\s+should(?:\s+have)?\s+"
                   r"been\s+(?:the\s+)?([a-z][\w-]*)\s*(?:tool|log|list)?$"),
        re.compile(r"^use\s+(?:the\s+)?([a-z][\w-]*)\s+for\s+that$"),
    )

    def _corrections_path(self):
        return os.path.join(self.data, "intent_corrections.json")

    def _corrections_get(self):
        if getattr(self, "_corrections_cache", None) is None:
            if os.path.exists(self._corrections_path()):
                try:
                    self._corrections_cache = json.load(
                        open(self._corrections_path()))
                except ValueError:
                    self._corrections_cache = []
            else:
                self._corrections_cache = []
        return self._corrections_cache

    def _corrections_save(self):
        tmp = self._corrections_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._corrections_cache, f, indent=1)
        os.replace(tmp, self._corrections_path())

    @staticmethod
    def _same_ask(a, b):
        """Whether two turns ask the same thing, ignoring punctuation."""
        def norm(s):
            s = re.sub(r"[^a-z0-9]+", " ", (s or "").lower())
            return re.sub(r"\s+", " ", s).strip()
        return bool(norm(a)) and norm(a) == norm(b)

    def _tool_named(self, word):
        """The tool a person just named, allowing the plural they use aloud."""
        w = (word or "").strip().lower()
        for cand in (w, w + "s", w[:-1] if w.endswith("s") else ""):
            if cand and cand in self.tools:
                return cand
        return None

    def _corrected_tool(self, text):
        """The correction that already covers this question, if any.

        Two ways a correction covers a question. The same ask, word for word
        apart from noise, is the correction coming back and the plainest case.
        A question that names the same subject and asks for the same shape is
        covered too, because what the owner corrected was a topic, not a
        sentence: learning that stops at the exact wording is a lookup table
        wearing the name. The shape has to agree so a question about adding
        milk is not dragged into a spending total.
        """
        records = [e for e in reversed(self._corrections_get())
                   if e.get("kind") == "intent"
                   and e.get("tool") in self.tools]
        for e in records:
            if self._same_ask(e.get("phrase"), text):
                return e
        low = (text or "").lower()
        for e in records:
            word = (e.get("subject") or "").strip()
            if not word:
                continue
            if not re.search(r"\b%s\b" % re.escape(word), low):
                continue
            plan = aggregate_plan(low, self.tools.get(e.get("tool")) or {})
            kind = plan.get("kind") if isinstance(plan, dict) else None
            if e.get("shape") and kind != e.get("shape"):
                continue
            hit = dict(e)
            hit["via"] = "subject"
            return hit
        return None

    def _asks_stock(self, text):
        """Whether a question asks what is on hand and nothing here can say.

        Naming a record type makes it that tool's question: "how many expenses
        do i have" counts rows and "do i have any meetings left" reads the
        calendar, so both are answered rather than refused. The stock refusal is
        for the thing itself, which no tool here holds.
        """
        if not asks_on_hand(text):
            return False
        low = (text or "").lower()
        if re.search(r"\bhow many\b", low):
            # "how many hives do i have" asks for the number of rows, which the
            # archive holds and can count. "how much milk do i have" asks for an
            # amount, which nothing here measures. One article is the whole
            # difference between a count and a quantity, and the tool's own name
            # cannot carry it: bees is asked about hives, and hive is not a name
            # bees declares for itself. A count is only answered when the
            # question names a kind of row some tool declares; "how many items do
            # i have" names nothing in particular, and answering it from whichever
            # store happened to route would be a wrong answer where a refusal is
            # at least an honest one.
            for spec in self.tools.values():
                routes = {str(k).lower() for k in (spec.get("keywords") or [])}
                declared = set()
                for key in ("nouns", "strong_keywords"):
                    val = spec.get(key) or {}
                    if isinstance(val, dict):
                        for names in val.values():
                            declared.update(str(n).lower() for n in (names or []))
                    elif isinstance(val, list):
                        declared.update(str(n).lower() for n in val)
                # only a record type that also routes counts: "hive" is how a
                # person asks about bees, while "item" names a column that
                # nothing routes on, and answering that from whichever store
                # happened to be picked would be worse than the refusal.
                for word in routes & declared:
                    if re.search(r"\b%s(?:s|es)?\b" % re.escape(word), low):
                        return False
            # A count that names no record type falls through to the rule below
            # instead of refusing here: "how many meetings do i have" names the
            # tool and is answered, and "how many items do i have" names neither
            # and keeps the refusal. Refusing at this point would have answered
            # the second and lost the first.
        for name in self.tools:
            for form in (name, name[:-1] if name.endswith("s") else name + "s"):
                if re.search(r"\b%s\b" % re.escape(form), low):
                    return False
        return not any(declares_stock(s) for s in self.tools.values())

    def _remember_stock(self, thing, qty):
        """Keep an amount the owner says they have, as a fact with its date.

        This is the bridge the stock refusal offers: there is no fridge system
        to ask, so the answer comes from what they tell us, cited to the day
        they said it. A fact is the right shape because it is asserted, not
        computed, and it lands in the same store, the same inspection surface
        and the same memory mirror as any other taught thing.
        """
        if "facts" not in self.tools:
            return None
        old = next((r for r in self._read("facts")
                    if str(r.get("title", "")).lower() == thing), None)
        if old is not None:
            was = str(old.get("value", "")).strip()
            if was.lower() == qty.strip().lower():
                # saying it twice is agreeing with the record, not changing it,
                # so it is answered rather than turned into a confirmation
                day = str(old.get("valid_from") or "")[:10]
                return {"status": "done", "tool": "facts", "action": "query",
                        "records": [old], "count": 1,
                        "note": "already on record%s: %s = %s"
                                % ((" from " + day) if day else "", thing, was)}
            self.pending = {"action": "edit", "tool": "facts", "record": old,
                            "changes": {"value": qty}}
            return {"status": "pending_confirm", "tool": "facts",
                    "action": "edit",
                    "note": "already on record: %s = %s; confirm to update to %s"
                            % (thing, old.get("value", ""), qty)}
        made = self.do_create("facts", {"title": thing, "value": qty,
                                        "source": "user:" + self.user})
        recs = made.get("records") if isinstance(made, dict) else None
        return {"status": "done", "tool": "facts", "action": "create",
                "records": recs or [], "count": 1,
                "note": "kept: %s = %s. Ask for it and I will read it back "
                        "with the day you said it." % (thing, qty)}

    def _stock_held(self, text):
        """What the owner told us they have, for a question about what is left.

        Only a stated amount answers an on-hand question, and only for the thing
        it names: nothing here counts a purchase as remaining, subtracts what
        they used or assumes last month's note is still true. The answer says
        which day the note is from, because a reading that hides its date is a
        reading that pretends to be current.
        """
        if "facts" not in self.tools:
            return None
        low = (text or "").lower()
        for r in self._read("facts"):
            title = str(r.get("title", "")).lower()
            if not title or not QUANTITY_RX.match(str(r.get("value", ""))):
                continue
            if not _noun_rx(title).search(low):
                continue
            told = str(r.get("valid_from") or r.get("created") or "")[:10]
            return {"status": "done", "tool": "facts", "action": "query",
                    "records": [r], "count": 1,
                    "note": "you told me %s: %s = %s (your own record, not a "
                            "measurement)"
                            % (("on " + told) if told else "earlier", title,
                               r.get("value"))}
        return None

    def _intent_correction(self, text):
        """Read a turn that corrects which tool should have answered.

        A bare tool name is not enough ("that's the milk" is a statement), so
        the sentence must name a tool this install actually has. What comes
        back is the previous question answered again by the right tool, because
        a correction the owner cannot see taking effect is indistinguishable
        from one that was ignored.
        """
        low = (text or "").lower().strip(" .!")
        m = None
        for rx in self.CORRECTION_RES:
            m = rx.match(low)
            if m:
                break
        if not m:
            return None
        named = self._tool_named(m.group(1))
        if named is None:
            return None
        ask = (getattr(self, "_last_ask", None)
               or getattr(self, "_last_question", None) or "").strip()
        if not ask:
            return {"status": "abstain", "reason": "no_tool",
                    "advice": ("a correction needs the question it corrects - "
                               "ask something first, then say which tool it "
                               "belonged to")}
        if self._asks_stock(ask):
            # a correction can change which tool answers a question; it cannot
            # give a tool a capability it does not have. Recording this one
            # would teach the system to answer what the owner spent when they
            # asked what they have, and then spread that to every rewording.
            return {"status": "abstain", "reason": "no_stock",
                    "advice": NO_STOCK_ADVICE}
        was = getattr(self, "_last_tool", None)
        # what the question was about and what shape it asked for, so the
        # lesson covers the topic and not only this sentence. The subject is
        # read against the tool the owner pointed at, because the word that
        # made the routing go wrong is usually one that tool never declared.
        spec = self.tools.get(named) or {}
        subject = (qualifier_word(ask)
                   or subject_word(ask, _vocabulary(spec)))
        if subject and names_the_store(subject, named, spec):
            # a correction is keyed on the subject the sentence names, and the
            # store's own name is not a subject: recording "shopping" as one
            # would make the lesson about a thing the question never mentioned
            subject = None
        plan = aggregate_plan(ask, spec)
        shape = plan.get("kind") if isinstance(plan, dict) else None
        if shape == "unsupported":
            shape = None
        rec = {"kind": "intent", "phrase": ask, "tool": named, "was": was,
               "subject": subject, "shape": shape,
               "created": _now_iso(), "source": "owner"}
        kept = [e for e in self._corrections_get()
                if not (e.get("kind") == "intent"
                        and self._same_ask(e.get("phrase"), ask))]
        # a second correction of the same question replaces the first: the
        # later instruction is the one that means what the owner now means
        kept.append(rec)
        self._corrections_cache = kept
        self._corrections_save()
        r = self._handle(ask)
        r = dict(r) if isinstance(r, dict) else r
        if isinstance(r, dict):
            r["correction"] = {"phrase": ask, "tool": named, "was": was}
            # the note repeats the question it changed, because a correction
            # that silently attaches to the wrong turn is worse than none: the
            # owner can see exactly which ask was rewritten
            note = ('kept: "%s" is the %s tool\'s from now on'
                    % (ask, named))
            r["note"] = note if not r.get("note") else \
                "%s; %s" % (r["note"], note)
        return r

    def _learn_path(self):
        return os.path.join(self.data, "learn.json")

    def _learn_get(self):
        if getattr(self, "_learn_cache", None) is None:
            if os.path.exists(self._learn_path()):
                try:
                    self._learn_cache = json.load(open(self._learn_path()))
                except ValueError:
                    self._learn_cache = []
            else:
                self._learn_cache = []
        return self._learn_cache

    def _learn_save(self):
        tmp = self._learn_path() + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self._learn_cache, f, indent=1)
        os.replace(tmp, self._learn_path())

    @staticmethod
    def _learn_clean(s):
        s = re.sub(r"\s+", " ", s or "").strip(" .,!?;:'\"")
        s = re.sub(r"^(?:the|a|an|its|it's|called|aka)\s+", "", s, flags=re.I)
        return s[:60].strip()

    def _learned_match(self, phrase):
        """Longest taught phrase (source or canonical) inside phrase ->
        its canonical value, else None."""
        phrase = self._learn_clean(phrase).lower()
        best, best_n = None, 0
        for e in self._learn_get():
            for form in (e["from"], e.get("to")):
                if not form:
                    continue
                fl = form.lower()
                if (fl in phrase or phrase in fl) and len(fl) > best_n:
                    best, best_n = (e.get("to") or e["from"]), len(fl)
        return best

    def _learned_in(self, text):
        """Longest taught phrase appearing word-bounded in text -> its
        canonical value, else None."""
        low = text.lower()
        best, best_n = None, 0
        for e in self._learn_get():
            for form in (e["from"], e.get("to")):
                if not form:
                    continue
                if _noun_rx(form).search(low) and len(form) > best_n:
                    best, best_n = (e.get("to") or e["from"]), len(form)
        return best

    def _learn_rewrite(self, text):
        """Apply taught substitutions before parsing. Paths are never
        rewritten; identity entries are no-ops here (the learned-phrase
        injection resolves those at the create sites)."""
        subs = []
        new = text
        for e in sorted(self._learn_get(), key=lambda x: -len(x["from"])):
            if not e.get("to") or e["to"].lower() == e["from"].lower():
                continue
            m = _noun_rx(e["from"]).search(new)
            if not m:
                continue
            around = new[max(0, m.start() - 2):m.end() + 2]
            if "/" in around:
                continue
            new = new[:m.start()] + e["to"] + new[m.end():]
            subs.append((e["from"], e["to"]))
        return new, subs

    def _learn_ask(self, tool, phrase, orig):
        """Unknown entity in a create: ask instead of refusing. Fires only
        for 2-5 word phrases - single words already have the novel-noun
        confirm path, and anything longer is not a name."""
        if HOSTILE_RE.search(orig) or SECRET_RE.search(orig):
            return None
        phrase = self._learn_clean(phrase)
        if not (2 <= len(phrase.split()) <= 5):
            return None
        if re.search(r"\b(?:my|her|his|their)\b", phrase, re.I):
            return None
        self.pending = {"action": "alias_teach", "phrase": phrase,
                        "orig": orig}
        return {"status": "ask", "tool": tool,
                "question": "Who is '%s'?" % phrase,
                "note": "I don't know that one yet - tell me what it is "
                        "(or say 'confirm' to use it as-is, 'wait' to skip)"}

    def _learn_identity(self, p):
        """A bare confirm answers the ask with 'the phrase itself is
        valid' - learned as-is, then the original request re-runs."""
        self._learn_get().append({"from": p["phrase"], "to": None,
                                  "created": _now_iso()})
        self._learn_save()
        r = self._handle(p["orig"])
        r["learned"] = {"from": p["phrase"], "to": None}
        return r

    def _learn_answer(self, p, text):
        """The ask's answer: store the mapping, re-run the original
        request through every gate. Hostile or secret-bearing answers
        are never learned."""
        self.pending = None
        ans = self._learn_clean(text)
        if ans.lower() in LEARN_DECLINE or not ans:
            return {"status": "declined",
                    "reply": "No problem - nothing learned, nothing done."}
        if HOSTILE_RE.search(ans) or SECRET_RE.search(ans):
            return {"status": "abstain", "reason": "teach_refused",
                    "note": "that answer looks unsafe to learn - the "
                            "request was not executed"}
        if len(ans.split()) > 6:
            return {"status": "abstain", "reason": "teach_refused",
                    "note": "answers are names, not sentences - teach it "
                            "as 'tech team means the development department'"}
        if ans.lower() == p["phrase"].lower():
            return self._learn_identity(p)
        self._learn_get().append({"from": p["phrase"], "to": ans,
                                  "created": _now_iso()})
        self._learn_save()
        r = self._handle(p["orig"])
        r["learned"] = {"from": p["phrase"], "to": ans}
        return r

    def _learn_command(self, text, low):
        """Direct teach, query and forget grammar. Matches run on the raw
        text (all patterns are re.I) so canonical values keep the user's
        case: 'UX guild' stays 'UX guild', never 'ux guild'."""
        m = LEARN_TEACH_QUOTED_RE.match(text)
        if not m:
            m = LEARN_MEANS_RE.match(text)
            if m and re.search(r"\b(?:my|what|how|remember)\b", m.group(1)):
                m = None
        if m:
            src, dst = self._learn_clean(m.group(1)), self._learn_clean(m.group(2))
            if not src or not dst or HOSTILE_RE.search(src) \
                    or SECRET_RE.search(src) or SECRET_RE.search(dst):
                return {"status": "abstain", "reason": "teach_refused",
                        "note": "that alias is not safe to learn"}
            if src.lower() == dst.lower():
                return {"status": "abstain", "reason": "teach_refused",
                        "note": "an alias needs two different names"}
            cur = self._learned_match(src)
            if cur and cur.lower() != dst.lower():
                self.pending = {"action": "alias_teach", "phrase": src,
                                "orig": None,
                                "re_teach": {"from": src, "to": dst}}
                return {"status": "pending_confirm", "tool": "learn",
                        "action": "edit",
                        "note": "'%s' already means '%s' - confirm to "
                                "replace it with '%s'"
                                % (src, cur, dst)}
            self._learn_get().append({"from": src, "to": dst,
                                      "created": _now_iso()})
            self._learn_save()
            return {"status": "done", "tool": "learn", "action": "create",
                    "record": {"from": src, "to": dst},
                    "reply": "learned: %s = %s" % (src, dst)}
        m = LEARN_QUERY_RE.match(text)
        if m:
            q = self._learn_clean(m.group(1))
            hit = self._learned_match(q)
            return {"status": "done", "tool": "learn", "action": "query",
                    "reply": "%s = %s" % (q, hit) if hit
                    else "I don't know '%s' yet" % q}
        if LEARN_LIST_RE.match(text):
            rows = ["%s = %s" % (e["from"], e.get("to") or "(as-is)")
                    for e in self._learn_get()]
            return {"status": "done", "tool": "learn", "action": "list",
                    "reply": "; ".join(rows) if rows else "nothing learned yet"}
        m = LEARN_FORGET_RE.match(text)
        if m:
            q = self._learn_clean(m.group(1)).lower()
            kept = [e for e in self._learn_get()
                    if q not in (e["from"].lower(),
                                 (e.get("to") or "").lower())]
            gone = len(self._learn_get()) - len(kept)
            self._learn_cache = kept
            self._learn_save()
            return {"status": "done", "tool": "learn", "action": "delete",
                    "record": {"removed": gone},
                    "reply": "forgot %d alias(es)" % gone if gone
                    else "no alias for '%s'" % q}
        return None

    # Where a request stops being a verb phrase and starts being arguments, so
    # that a second request in the same sentence can inherit the first one's
    # verb instead of arriving as a fragment.
    _CLAUSE_HEADS = (" with ", " to ", " on ", " at ", " for ", " in ",
                     " about ", " every ", " from ")
    # A second request that leans on the first one instead of repeating it.
    _ELLIPSIS = ("another ", "a second ", "a third ", "one ", "also ", "then ")

    def _question_shaped(self, text):
        """The same test _handle_turn uses, so the two cannot disagree."""
        tq = (text or "").strip()
        return bool(tq) and (tq.endswith("?") or re.match(
            r"^(?:who|what|when|where|which|why|how|whose)\b", tq.lower()))

    def _clause_head(self, left):
        """The part of a request that the next one may inherit.

        "schedule a meeting with isla on friday at 3pm" gives "schedule a
        meeting", so "and another with ravi on monday at 10am" becomes a request
        whose arguments belong to it rather than a fragment with no verb.
        """
        low = " %s " % (left or "").strip().lower()
        cut = len(low)
        for anchor in self._CLAUSE_HEADS:
            at = low.find(anchor)
            if at >= 0:
                cut = min(cut, at)
        return (left or "").strip()[:cut].strip() or (left or "").strip()

    def _tool_verbs(self, name):
        """The verbs a tool declares, read from its own phrasings.

        Each tool says how its actions are asked for - "schedule a meeting with
        {who}", "add {item} to my shopping list" - so the leading word of each
        template is a verb that tool answers to. Deriving the set here is the
        difference between reading the contract and hardcoding a verb list that
        drifts away from it, and a tool that declares no phrasing gets an empty
        set, which means "never split for this tool" rather than "split freely".
        """
        out = set()
        for template, _slots in (self.tools.get(name) or {}).get("phrasing") or ():
            first = (template or "").strip().split()
            if first and "{" not in first[0]:
                out.add(first[0].lower())
        return out

    def _split_commands(self, text):
        """Two requests in one sentence, as two sentences - or this one.

        This exists because the two used to become one record stitched from
        both halves: "schedule a meeting with isla on friday at 3pm and another
        with ravi on monday at 10am" stored isla on monday at 3pm, a meeting
        nobody asked for, and dropped ravi and 10am entirely. Losing half a
        request in silence is the failure this product exists not to have.

        The word "and" does not decide. The router does: both halves must reach
        the same tool before either is written, which is what keeps "add milk
        and eggs to my shopping list" one request with two items and "when is my
        meeting with Nina and Leo" one question about one joint record. A
        question is never split whatever it contains.
        """
        text = (text or "").strip()
        if not text or self._question_shaped(text):
            return [text]
        at = text.lower().find(" and ")
        if at < 0:
            return [text]
        left, right = text[:at].strip(), text[at + 5:].strip()
        if not left or not right:
            return [text]
        low_right = right.lower()
        for word in self._ELLIPSIS:
            if low_right.startswith(word):
                rest = right[len(word):].strip()
                if rest:
                    right = ("%s %s" % (self._clause_head(left), rest)).strip()
                break
        if not re.search(r"[a-z]", right.lower()):
            return [text]
        with self._lock:
            want = self.route(text)
            if want is None or self.route(right) != want:
                return [text]
            verbs = self._tool_verbs(want)
        head = (right.split() or [""])[0].lower()
        if head not in verbs:
            # "add milk and eggs to my shopping list" is one request with two
            # items: the half after the "and" carries no verb of its own, so it
            # is a list inside the first request rather than a request. Only a
            # half that starts with a verb this tool declares - or one that
            # inherited the first half's verb, above - is written separately.
            return [text]
        return [left, right]

    def _handle_parts(self, clauses, files=None, on_event=None):
        """Several requests in one turn, each answered and checked on its own.

        The halves are handled separately so each carries its own evidence and
        its own verification: one answer stitched together from two records
        could be checked against neither, which is how the chimera got written.
        The aggregate therefore claims only what happened to the turn - how many
        requests there were and how many were served - because anything stronger
        would be a claim nobody verified.
        """
        parts = []
        for index, clause in enumerate(clauses):
            # only the first request may consume the uploads: a file belongs to
            # the sentence that named it, and a second clause that never
            # mentioned one must not file it twice
            parts.append(self.handle(clause, files=files if index == 0 else None,
                                     on_event=on_event))
        served = [p for p in parts if (p or {}).get("status") == "done"]
        records = []
        for part in parts:
            records.extend((part or {}).get("records") or [])
        failed = [p for p in parts if (p or {}).get("status") != "done"]
        return {
            "status": "done" if not failed else
                      ((failed[0] or {}).get("status") or "abstain"),
            "tool": (parts[0] or {}).get("tool"),
            "tools": [(p or {}).get("tool") for p in parts],
            "records": records,
            "parts": parts,
            "note": "%d requests in one turn, %d served"
                    % (len(parts), len(served)),
        }

    def handle(self, text, files=None, on_event=None):
        """One choke point, so no answer reaches a caller bare.

        Everything a turn can answer goes through here. The answer is
        re-derived from the store first (`_verify`) and only then does it carry
        the evidence for it (`_with_evidence`). The order matters: evidence on
        an answer that failed its own check would be a citation for something
        refused.
        """
        clauses = self._split_commands(text)
        if len(clauses) > 1:
            return self._handle_parts(clauses, files=files, on_event=on_event)
        r = self._with_evidence(self._verify(
            self._handle_turn(text, files=files, on_event=on_event)))
        # a question the owner has already corrected says so, wherever it was
        # answered from. Some paths never reach the router (a possessive
        # question is answered from the facts store first), and a correction
        # that leaves no visible trace is indistinguishable from one that was
        # ignored.
        cor = self._corrected_tool(text)
        if cor is not None and isinstance(r, dict) and not r.get("correction"):
            r["corrected_tool"] = {"from": cor.get("was"),
                                   "to": cor.get("tool"),
                                   "via": cor.get("via") or "asked"}
            if cor.get("via") == "subject":
                # a different sentence than the one corrected, so the answer
                # says which lesson it is going by instead of claiming to have
                # been told this exact thing
                said = ("going by your correction about %s"
                        % cor.get("subject"))
            else:
                said = ("answering from the %s tool, as you corrected"
                        % cor.get("tool"))
            r["note"] = said if not r.get("note") else \
                "%s; %s" % (r["note"], said)
        return r

    def _project(self, tool, rec):
        """What an answer states about a record, and nothing else.

        The comparison has to be on the fields an answer actually states. A
        record also carries bookkeeping that never reaches the person (its
        derived relations, the window rows), and holding an answer to those
        would turn a harmless metadata change into a refusal.
        """
        keys = set((self.tools.get(tool) or {}).get("fields") or {})
        keys.update(("title", "item", "value"))
        out = {}
        for key in sorted(keys):
            if key in rec:
                out[key] = json.dumps(rec[key], sort_keys=True, default=str)
        return out

    def _digest(self, tool, rec):
        """A fingerprint of one answer's claim, computable outside REBAR.

        Anyone holding the answer can read the archive and recompute this,
        which is what makes the claim checkable rather than merely confident.
        `verify_answer.py` does exactly that, sharing no code with this method.
        """
        import hashlib
        body = json.dumps({"tool": tool, "id": str(rec.get("id")),
                           "fields": self._project(tool, rec)},
                          sort_keys=True, default=str)
        return hashlib.sha256(body.encode("utf-8")).hexdigest()

    def _is_past(self, text):
        """Whether the question asks what a value used to be."""
        return bool(PAST_RE.search((text or "").lower()))

    def _past_rows(self, rows):
        """The earlier values in an answered query, with the window each held.

        The store keeps every replaced value with the window it was true, and
        until now a past-tense question was planned as an ordinary query: it
        answered with today's value and let the history ride along in the
        payload. That is the shape a person cannot use, because they asked what
        it was and were told what it is now.

        The rows returned here are a reading of `was`, not a rewrite of the
        record: the answer keeps the real records alongside, so its citations
        stay recomputable from the archive. An empty list means the question was
        about the past and nothing has replaced the value yet.
        """
        out = []
        for rec in rows or []:
            was = rec.get("was") or []
            if not was:
                continue
            last = was[-1] or {}
            changed = last.get("changed") or {}
            if "value" not in changed:
                continue
            out.append({"id": str(rec.get("id")),
                        "title": rec.get("title") or rec.get("item"),
                        "was": changed.get("value"),
                        "now": rec.get("value"),
                        "since": last.get("valid_from"),
                        "at": last.get("at")})
        return out

    def _refuse_unverifiable(self, result, why):
        """An answer nobody can check is not an answer."""
        return {"status": "abstain", "reason": "verify_failed",
                "tool": result.get("tool"),
                "note": ("I will not answer that: %s. Ask me again, or tell me "
                         "once more so I can store it." % why)}

    def _verify_mirror(self, result, answered):
        """Re-read a mirror answer from the mirror.

        A record that came from Totem cannot be checked against the archive,
        which never held it: the archive is the wrong witness, and using it
        refused every mirror answer, turning a remembered fact into "I won't
        answer that". The witness for a mirror claim is the mirror, so each
        memory is read back and its value compared, and a memory the mirror no
        longer holds, or now holds differently, is refused rather than repeated.
        """
        c = self._totem()
        if c is None:
            return self._refuse_unverifiable(
                result, "the mirror is not reachable now")
        for rec in answered:
            mid = str(rec.get("id", "")).split("totem:", 1)[-1]
            topic = str(rec.get("title") or "")
            try:
                hits = c.memory_search(
                    topic, tags=["rebar", "fact", "user:" + self.user],
                    limit=10, require_all_tags=True)
            except Exception:
                return self._refuse_unverifiable(
                    result, "the mirror could not be read back")
            same = [h for h in hits if str(h.get("id")) == mid]
            if not same:
                return self._refuse_unverifiable(
                    result, "the mirror no longer holds that memory")
            meta = same[0].get("metadata") or {}
            if str(meta.get("value")) != str(rec.get("value")):
                return self._refuse_unverifiable(
                    result, "the mirror holds a different value now")
        return result

    def _verify(self, result):
        """Re-derive the answer from the store before it is allowed out.

        A citation says which record answered, which only shows where the
        answer claims to come from. This reads the archive off disk again,
        after the answer was built, and compares what the person is about to be
        told with what the file holds now.

        The value is in the second pass being separate: a concurrent turn may
        have moved the record, and a read path may produce something the file
        cannot reproduce. Either way the answer is refused rather than shipped.
        A wrong answer that cites itself is worse than a refusal, because the
        citation makes it look checked.

        The refusal drops the values. Handing back the records it just declined
        to stand behind would be the same mistake in a different shape.
        """
        if not isinstance(result, dict) or result.get("status") != "done":
            return result
        if "evidence" in result:
            return result
        tool = result.get("tool")
        answered = result.get("records")
        if not isinstance(tool, str) or not isinstance(answered, list):
            return result
        if not answered or tool not in self.tools:
            return result
        if all(isinstance(r, dict) and r.get("source") == "totem"
               for r in answered):
            return self._verify_mirror(result, answered)
        try:
            fresh = {str(r.get("id")): r for r in self._read(tool)}
        except (OSError, ValueError):
            return self._refuse_unverifiable(
                result, "the archive could not be read back")
        for rec in answered:
            if not isinstance(rec, dict):
                continue
            rid = rec.get("id")
            now = fresh.get(str(rid)) if rid else None
            if now is None:
                # a row written by hand may carry no id. It can still be
                # verified on what it states, so it is not refused for missing
                # bookkeeping, and it is not accepted on a match of many.
                want = self._project(tool, rec)
                same = [r for r in fresh.values()
                        if self._project(tool, r) == want]
                if len(same) == 1:
                    now = same[0]
            if now is None:
                return self._refuse_unverifiable(
                    result, "the record behind this is no longer stored")
            before = self._project(tool, rec)
            after = self._project(tool, now)
            if before != after:
                moved = sorted(k for k in set(before) | set(after)
                               if before.get(k) != after.get(k))
                return self._refuse_unverifiable(
                    result, "the record changed while I was answering (%s)"
                    % ", ".join(moved))
        return result

    def _with_evidence(self, result):
        """Every answer about the person's records says where it came from.

        A value without provenance cannot be told apart from a guess, which is
        the one failure this product cannot afford. An answer that came from a
        store names the tool, the archive, the record, the window the value was
        true for and the fact that a store rather than a model produced it. An
        abstention carries no evidence at all: there is nothing to cite, and
        inventing a citation would be worse than the abstention it decorates.
        """
        if not isinstance(result, dict) or result.get("status") != "done":
            return result
        if "evidence" in result:
            return result
        tool = result.get("tool")
        recs = result.get("records")
        if not isinstance(tool, str) or not isinstance(recs, list) or not recs:
            return result
        spec = self.tools.get(tool) or {}
        archive = spec.get("archive")
        if not archive:
            return result
        cites = []
        for rec in recs[:6]:
            if not isinstance(rec, dict):
                continue
            if rec.get("source") == "totem":
                # a mirror record is cited by the memory it came from: the
                # archive never held it, so a digest over it would be a
                # citation nobody can reproduce from the file
                cites.append({"source": "totem",
                              "memory": str(rec.get("id", "")).split(
                                  "totem:", 1)[-1],
                              "title": rec.get("title"),
                              "value": rec.get("value")})
                continue
            cite = {"tool": tool, "archive": archive, "id": rec.get("id"),
                    "title": rec.get("title") or rec.get("item"),
                    "verified": "stored"}
            # A record written before the store kept windows has no known
            # start, and reading one off a file timestamp would be exactly the
            # fabrication this field exists to prevent, so it says unknown.
            cite["since"] = rec.get("valid_from") or "unknown"
            if rec.get("source"):
                cite["source"] = rec["source"]
            cite["digest"] = self._digest(tool, rec)
            cites.append(cite)
        if cites:
            result["evidence"] = cites
        return result

    def _handle_turn(self, text, files=None, on_event=None):
        with self._lock, self._turn_lock():
            self._on_event = on_event
            try:
                # received uploads (harness-staged read-only copies) are
                # filed into the documents inbox first, so they are
                # searchable even before the user organizes them
                self._pending_files = []
                if files:
                    kept = self._docs_receive(files)
                    self._pending_files = kept
                # a question-shaped turn is remembered so a bare pronoun
                # can bind to it later: after "who won the world cup in
                # 2022?", "search the web for it" means the question -
                # the literal word "it" is never a useful query
                tq = (text or "").strip()
                if tq and (tq.endswith("?") or re.match(
                        r"^(?:who|what|when|where|which|why|how|"
                        r"whose)\b", tq.lower())):
                    self._last_question = tq.rstrip(" ?!.")
                # the auto-web switch, from the composer chip or typed:
                # a settings write, never a request for a tool
                aw = self._autoweb_cmd(text)
                if aw is not None:
                    return aw
                win = self._window_cmd(text)
                if win is not None:
                    return win
                r = self._handle(text)
                r = self._intent_fallback(text, r)
                self._route_correction = None
                if isinstance(r, dict) and isinstance(r.get("tool"), str):
                    # which tool answered, so a correction next turn knows
                    # what it is correcting rather than guessing. A misroute
                    # that abstained still names its tool, and that is exactly
                    # the answer a correction is arguing with.
                    self._last_tool = r.get("tool")
                # what was answered this turn, whatever shape it had: a
                # correction is about the ask that was answered, and a request
                # like "bread total" is an ask
                self._last_ask = (text or "").strip() or None
                # a received file whose words matched nothing else: the
                # honest ack - it is filed to inbox and searchable, the
                # save hint rides along
                if (self._pending_files and isinstance(r, dict)
                        and r.get("status") == "abstain"
                        and r.get("reason") in ("no_tool", "no_action",
                                                "no_subject")):
                    return {"status": "done", "tool": "docs",
                            "action": "receive",
                            "files": self._pending_files,
                            "path": os.path.join(self._docs_tree(),
                                                 "inbox"),
                            "note": ("say 'save this with the reports' "
                                     "to file it where its siblings live")}
                # last resort: with REBAR_AUTO_WEB=1 a question that neither
                # routing nor the decoder could place leaves for the web
                # instead of a dead-end refusal. The lookup is read-only,
                # cited, and never fired for a one-word junk fragment.
                if (isinstance(r, dict) and r.get("status") == "abstain"
                        and r.get("reason") == "no_tool"
                        and self._personal_ask(text)
                        and self._surface("web").get(
                            "may_answer_personal") is not True):
                    # a personal question is never answered from the open
                    # internet. With nothing on record the honest reply is
                    # that nothing is on record, and the trace says so.
                    refused = {"status": "abstain", "reason": "no_record",
                               "detail": ("nothing in your records mentions "
                                          "that"),
                               "note": ("asks about your own records, so it "
                                        "is not answered from the web")}
                    if r.get("fallback_trace"):
                        # this guard answers over the top of a model call that
                        # already happened, so it carries that path across:
                        # otherwise the answer looks like one nothing spent a
                        # call on, and "why" claims to show the whole way here
                        refused["fallback_trace"] = r["fallback_trace"]
                    return refused
                if (self._auto_web and isinstance(r, dict)
                        and r.get("status") == "abstain"
                        and r.get("reason") == "no_tool"
                        and self._surface("web").get("level") == "external"):
                    tq2 = (text or "").strip()
                    shaped = (tq2.endswith("?") or len(tq2.split()) >= 3
                              or re.match(r"^(?:who|what|when|where|"
                                          r"which|why|how|whose)\b",
                                          tq2.lower()))
                    if shaped and tq2:
                        w = self._web_lookup(tq2, resort=True)
                        if isinstance(w, dict) and w.get("status") == "done":
                            return w
                return r
            except rebar_access.AccessDenied as e:
                # the one public entry converts a policy refusal into an
                # honest abstain - every internal path (dispatch, confirm
                # gate, decoder replay, plan step) funnels its writes
                # through the do_* choke points, so this catch covers
                # them all. A denial consumes any pending it interrupted:
                # fail-closed, nothing half-executed.
                return {"status": "abstain", "reason": "access_denied",
                        "tool": e.tool, "action": e.action,
                        "note": e.note}
            finally:
                self._on_event = None

    # ---------- intent decoder fallback (build-order item 2) ----------
    # The doorman refused for a recoverable reason (routing/action/subject
    # miss). The intent-tuned byte model may propose a CANONICAL rephrasing;
    # the proposal is replayed through the FULL deterministic pipeline, so it
    # never bypasses the secret scan, validators or confirm gates. A proposal
    # that also refuses leaves the original refusal standing, and a "none"
    # proposal (trained on doorman-refused negatives) means the refusal was
    # right. Enabled only with REBAR_DECODER=1; failures degrade to the
    # doorman's answer.

    # Phrasing, not values: these may vanish in a repair because the canonical
    # form expresses them differently ("lunch cost me 25" -> "add an expense
    # of 25 for lunch"). A word that names or measures something is not here,
    # and dropping one of those is what the copy gate refuses.
    _COPY_STOP = {"my", "the", "a", "an", "to", "on", "at", "as", "is",
                  "are", "was", "were", "be", "been", "being", "that", "me",
                  "i", "we", "us", "you", "your", "they", "them", "their",
                  "he", "she", "his", "her", "its", "it", "this", "these",
                  "those", "there", "here", "some", "any", "please", "just",
                  "do", "did", "have", "and", "or", "for", "of", "from",
                  "list", "how", "much", "with", "spent", "spend", "dollars",
                  "cost", "costs", "costing", "paid", "pay", "charge",
                  "charged", "buy", "bought", "get", "got", "need", "needs",
                  "want", "wants", "add", "added", "log", "logged", "record",
                  "recorded", "mark", "marked"}


    def _grammar_tokens(self):
        """Registry vocabulary: tool names, their verbs, field names and
        anchored field anchors. These are GRAMMAR, not values - a canonical
        rephrasing into a tool's own grammar ('base_currency JPY') must not
        be blocked by the copy gate; slot VALUES and numbers stay strict."""
        if self._gram_cache is None:
            toks = set()
            tools = (self.registry.get("tools")
                     if isinstance(self.registry, dict)
                     and "tools" in self.registry else self.registry)
            if isinstance(tools, dict):
                tools = tools.values()
            for t in tools:
                toks.add((t.get("name") or "").lower())
                for vv in (t.get("verbs") or {}).values():
                    toks.update(v.lower() for v in vv)
                for f, ty in (t.get("fields") or {}).items():
                    toks.add(f.lower())
                    if "@" in ty:
                        toks.add(ty.split("@")[1].lower())
            # The canonical verb vocabulary ("add", "remember", "mark",
            # ...) and the WORD tokens of every grammar phrase: a
            # canonical renders "shopping list" as two words, so each word
            # must be exempt on its own. Verbs and name words are
            # structural grammar; slot VALUES and numbers stay strict.
            for v in (CREATE_VERBS + EDIT_VERBS + DELETE_VERBS
                      + QUERY_VERBS):
                toks.update(v.lower().split())
            for s in list(toks):
                for w in re.split(r"[^a-z0-9]+", s):
                    if len(w) >= 3:
                        toks.add(w)
            self._gram_cache = toks
        return self._gram_cache

    def _copy_ok(self, orig, prop):
        """The decoder repairs PHRASING, it never invents values. Numbers
        must recur verbatim (a digit bleed like 25 -> 225 is a fabricated
        value, never a repair). Alpha tokens must occur in the original
        within edit distance 1 - 2 for words of 6+ letters (double typos
        like remebmer -> remember are still recognisable copies, short
        slot values like a name are not). Registry grammar (tool names,
        verbs, field anchors) is exempt: canonicals are rephrasings into
        the tool's own grammar, and anchors name slots, not values."""
        otoks = set(re.findall(r"[a-z0-9:/]+", orig.lower()))
        gram = self._grammar_tokens()
        for p in re.findall(r"[a-z0-9:/]+", prop.lower()):
            if p in self._COPY_STOP or p in otoks or p in gram:
                continue
            if any(ch.isdigit() for ch in p):
                return False     # a number not in the original is invented
            reach = 2 if len(p) >= 6 else 1
            if any(self._edit_within(p, o, reach) or
                   ToolCtl._swap_within(p, o) for o in otoks):
                continue
            return False
        # The other direction: a repair may substitute a word, never drop one.
        # "add olive coil" repaired to "add oil" quietly loses "olive", and a
        # request answered with a word removed is a narrower request than the
        # one that was made. A word that survives as a near-miss is a repaired
        # typo, which is the whole point of the decoder; a word that simply
        # vanishes is the decoder editing the ask.
        ptoks = set(re.findall(r"[a-z0-9:/]+", prop.lower()))
        # a word is allowed to survive as a repair: "sped" against "spend" is
        # grammar misspelt, treated exactly like a value misspelt. The stop set
        # and the learned phrasing words are the two halves of "this word was
        # carrying the phrasing, not a value" - the seed and the feedback.
        keep = ptoks | gram | self._COPY_STOP | self._phrasing_keep()
        for o in otoks:
            if o in keep:
                continue
            if any(ch.isdigit() for ch in o):
                return False     # a dropped quantity changes the ask
            reach = 2 if len(o) >= 6 else 1
            if any(self._edit_within(o, k, reach) or
                   ToolCtl._swap_within(o, k) for k in keep):
                continue
            return False
        return True

    @staticmethod
    def _swap_within(a, b):
        """Adjacent transposition (waht -> what, sepnt -> spent): the classic
        finger slip. Counts as a copy for gate purposes."""
        if len(a) != len(b):
            return False
        return any(a[:i] + a[i + 1] + a[i] + a[i + 2:] == b
                   for i in range(len(a) - 1))

    @staticmethod
    def _edit_within(a, b, k):
        """true when a and b are within k insert/delete/substitute ops."""
        if a == b:
            return True
        if abs(len(a) - len(b)) > k:
            return False
        # dynamic programming with early exit; words here are short
        la, lb = len(a), len(b)
        prev = list(range(lb + 1))
        for i in range(1, la + 1):
            cur = [i] + [0] * lb
            for j in range(1, lb + 1):
                cur[j] = min(prev[j] + 1, cur[j - 1] + 1,
                             prev[j - 1] + (a[i - 1] != b[j - 1]))
            if min(cur) > k:
                return False
            prev = cur
        return prev[lb] <= k

    def _slot_fill(self, tool, text, fields):
        """Trained slot extractor: copy-only span fills for anchored
        fields the deterministic parsers missed. Fires only for
        call-style specs (the caller gates on t["verbs"]) and only when
        REBAR_SLOT=1. A span binds to the nearest missing field whose
        ANCHOR word precedes it in the text (bench questions carry
        their anchors); fields with no anchor in the text fall back to
        declaration order, the same convention extract()'s positional
        fill uses. Spans are exact substrings of the request, so the
        tagger cannot inject a value that was not typed; any failure
        degrades to the parsed fields untouched."""
        if os.environ.get("REBAR_SLOT") != "1":
            return fields
        ftypes = self.tools[tool].get("fields", {})
        miss_n = [f for f, ty in ftypes.items()
                  if ty.startswith("number@") and f not in fields]
        miss_s = [f for f, ty in ftypes.items()
                  if ty.startswith("value@") and f not in fields]
        if not miss_n and not miss_s:
            return fields
        if not fields:
            # the extractor COMPLETES a partially-parsed call, it never
            # starts one: a request where not a single declared field
            # parsed deterministically is not evidence of a call shape,
            # and filling it would turn a wrong route into a committed
            # record. (Measured against the >=2-keyword-hits variant:
            # the borderline irrelevance questions are legitimate
            # keyword matches - a global 369-tool registry cannot see
            # the benchmark's per-question candidate sets - so that
            # gate bought zero violations and cost 5 real args.)
            return fields
        try:
            try:
                import slot_extractor
            except ImportError:
                slot_extractor = _ABSENT
            if not slot_extractor.available():
                return fields
            spans = slot_extractor.decode(text)
        except Exception:
            return fields

        # Pass 1 - anchor proximity: bench questions carry their field
        # anchors ("the base is 10 and height of 5"), so a span binds to
        # the nearest missing field whose anchor word precedes it. This
        # is what keeps junk spans out on anchored benches: a generic
        # noun with no anchor ahead of it binds to nothing. Pass 2 -
        # order-based zip for fields whose anchor never appears (SNIPS
        # utterances never say "entity_name"): the original convention.
        low = text.encode("utf-8").lower()

        def _anchor_pos(a):
            best, start = -1, 0
            ab = a.encode("utf-8")
            while True:
                i = low.find(ab, start)
                if i < 0:
                    return best
                before = chr(low[i - 1]) if i else " "
                j = i + len(ab)
                after = chr(low[j]) if j < len(low) else " "
                if not (before.isalnum() or after.isalnum()):
                    best = i
                start = i + 1

        def _bind(missing, pool):
            bound, used, left_f = {}, set(), []
            for f in missing:
                ty = ftypes[f]
                a = ty.split("@", 1)[1] if "@" in ty else ""
                p = _anchor_pos(a) if a else -1
                if p < 0:
                    left_f.append(f)
                    continue
                best_i, best_d = -1, 41
                for i, sp in enumerate(pool):
                    if i in used:
                        continue
                    d = sp[0] - p
                    if 0 <= d <= 40 and d < best_d:
                        best_i, best_d = i, d
                if best_i < 0:
                    left_f.append(f)
                else:
                    used.add(best_i)
                    bound[f] = pool[best_i][3]
            left_sp = [sp for i, sp in enumerate(pool) if i not in used]
            return bound, left_f, left_sp

        pool_n = [sp for sp in spans if sp[2] == "num"]
        pool_s = [sp for sp in spans if sp[2] == "str"]
        bn, lfn, lsn = _bind(miss_n, pool_n)
        bs2, lfs, lss = _bind(miss_s, pool_s)
        for f, v in bn.items():
            fv = float(v)
            fields[f] = int(fv) if fv == int(fv) else fv
        for f, v in bs2.items():
            if re.search(r"[,;]", v):
                # comma-values mirror the extractor-data BAD_VAL rule:
                # a comma in a copied span usually means the span ran
                # past the value into the next clause
                continue
            fields[f] = v
        for f, sp in zip(lfn, lsn):
            fv = float(sp[3])
            fields[f] = int(fv) if fv == int(fv) else fv
        for f, sp in zip(lfs, lss):
            if re.search(r"[,;]", sp[3]):
                continue
            fields[f] = sp[3]
        return fields

    def _claimed_tool(self, text):
        """The one tool the words themselves point at, or None.

        A repair may fix a typo; it may not answer a request that named one
        tool with a different one, because that is a different request. The
        router's own weighted reading decides, so weak keywords count too -
        "the expenses log" names expenses - while still being outvoted by a
        tool's real vocabulary, because each word's evidence is scaled by how
        specific it is. An ambiguous reading claims nothing and blocks
        nothing.
        """
        try:
            got = self.route(text or "")
        except Exception:                       # pragma: no cover - defensive
            return None
        return got if isinstance(got, str) else None

    def _intent_fallback(self, text, r):
        # decision events ride on the response as "fallback_trace"; the
        # API keeps the last one so "why" can show the full path: what
        # the doorman refused, what the decoder proposed, what the
        # gates said. The model's thinking is inspectable, not hidden.
        trace = _LiveTrace(self._on_event)
        if self._in_fallback:
            return r
        if (r.get("status") != "abstain"
                or r.get("reason") not in ("no_tool", "no_action",
                                           "no_subject", "no_value",
                                           "action_not_allowed",
                                           # a noun that resolved
                                           # ambiguously or not at all
                                           # ("mark mlik as bought") and a
                                           # value that failed to parse
                                           # ("as bouht") are both
                                           # one-typo repairs the decoder
                                           # can propose; the copy gate
                                           # still screens the proposal,
                                           # and a true ambiguity proposes
                                           # the input verbatim, which the
                                           # fallback skips
                                           "ambiguous",
                                           "unsupported_field")):
            return r
        trace.append({"step": "doorman", "verdict": "abstain",
                      "reason": r.get("reason"),
                      "detail": r.get("detail")})
        # these exact words were repaired and accepted here before, so the
        # repairer is not asked again. The lesson is replayed against the store
        # as it stands now, which costs nothing and cannot be right by accident.
        # It is skipped when the owner has said where this question belongs:
        # their instruction is read before routing, and a lesson the model
        # earned may not overturn it.
        known = None if self._route_correction else self._learned_repair(text)
        if known:
            kept = self._replay_repair(text, known)
            if kept is not None:
                trace.append({"step": "learned repair",
                              "verdict": "answered from the repair these words "
                                         "earned last time",
                              "proposal": known})
                kept["fallback_trace"] = trace
                return kept
            trace.append({"step": "learned repair",
                          "verdict": "the stored repair no longer answers, so "
                                     "it was forgotten and the repairer asked"})
        if os.environ.get("REBAR_DECODER") != "1":
            # the repairer is not here, so a dead end gets a question instead
            # of nothing: the words may be one slip from a name that IS on the
            # list. Only a name-shaped failure qualifies - a missing value is
            # not something a near-miss name can fix.
            gp = (self._guess_pending(r.get("tool"), text)
                  if r.get("reason") in ("no_subject", "ambiguous") else None)
            r["fallback_trace"] = trace + [
                {"step": "intent decoder", "verdict": "disabled"}]
            if gp is not None:
                gp["fallback_trace"] = trace + [
                    {"step": "intent decoder", "verdict": "disabled"},
                    {"step": "guess", "verdict": "asked about the one name "
                                                 "these words are a slip from"}]
                return gp
            return r
        try:
            try:
                import intent_decoder
            except ImportError:
                intent_decoder = _ABSENT
            if not intent_decoder.available():
                gp = (self._guess_pending(r.get("tool"), text)
                      if r.get("reason") in ("no_subject", "ambiguous")
                      else None)
                r["fallback_trace"] = trace + [
                    {"step": "intent decoder",
                     "verdict": "no checkpoint loaded"}]
                if gp is not None:
                    gp["fallback_trace"] = trace + [
                        {"step": "intent decoder",
                         "verdict": "no checkpoint loaded"},
                        {"step": "guess", "verdict": "asked about the one name "
                                                     "these words are a slip "
                                                     "from"}]
                    return gp
                return r
            prop = intent_decoder.decode(text)
        except Exception as e:
            sys.stderr.write("rebar intent decoder failed: %s\n" % e)
            r["fallback_trace"] = trace + [
                {"step": "intent decoder", "verdict": "error: %s" % e}]
            return r
        if not prop or prop.strip().lower() == text.strip().lower():
            self._capture_event(text, r.get("reason"), "no_proposal")
            trace.append({"step": "intent decoder",
                          "verdict": "no proposal for this phrasing"})
            # the repairer has nothing, so the dead end becomes a question:
            # the words may be one slip from a name that IS on the list
            gp = (self._guess_pending(r.get("tool"), text)
                  if r.get("reason") in ("no_subject", "ambiguous") else None)
            if gp is not None:
                gp["fallback_trace"] = trace + [
                    {"step": "guess", "verdict": "asked about the one name "
                                                 "these words are a slip from"}]
                return gp
            r["fallback_trace"] = trace
            return r
        trace.append({"step": "intent decoder", "verdict": "proposed",
                      "proposal": prop})
        if not self._copy_ok(text, prop):
            self._capture_event(text, r.get("reason"), "copy_rejected", prop)
            trace.append({"step": "copy gate",
                          "verdict": "rejected - the proposal invents, drops "
                                     "or mangles your words"})
            # a rejected repair leaves the same dead end a missing one does,
            # so the same question is the honest answer
            gp = (self._guess_pending(r.get("tool"), text)
                  if r.get("reason") in ("no_subject", "ambiguous") else None)
            if gp is not None:
                gp["fallback_trace"] = trace + [
                    {"step": "guess", "verdict": "asked about the one name "
                                                 "these words are a slip from"}]
                return gp
            r["fallback_trace"] = trace
            return r
        trace.append({"step": "copy gate",
                      "verdict": "ok - the proposal only echoes your words"})
        # before replaying: when these words are one slip from exactly one name
        # already on the list and the repair is not that name, the repair is
        # choosing between two plausible answers. That choice is the person's,
        # so ask first rather than write the wrong one quietly.
        gp = (self._ask_about_the_near_name(r.get("tool"), text, prop)
              if r.get("reason") in ("no_subject", "ambiguous") else None)
        if gp is not None:
            self._capture_event(text, r.get("reason"), "name_disagreement", prop)
            trace.append({"step": "replay",
                          "verdict": "asked first - the words are one slip "
                                     "from a name on your list and the repair "
                                     "lands on another"})
            gp["fallback_trace"] = trace
            return gp
        # the owner's instruction is read before the replay, because replaying
        # runs _handle again and that call reassigns the correction slot: read
        # afterwards it looks like there was never one.
        owner_tool = (self._route_correction or {}).get("tool")
        self._in_fallback = True
        try:
            r2 = self._handle(prop)
        finally:
            self._in_fallback = False
        if r2.get("status") != "abstain":
            claimed = owner_tool or self._claimed_tool(text)
            if claimed and r2.get("tool") and r2.get("tool") != claimed:
                # a repair may fix a typo, but it may not answer a request
                # that pointed at one tool with a different one
                self._capture_event(text, r.get("reason"), "cross_tool", prop,
                               replay={"status": r2.get("status"),
                                       "tool": r2.get("tool")})
                trace.append({"step": "replay",
                              "verdict": "abstained - the words point at %s, "
                                         "and this repair would use the %s "
                                         "tool" % (claimed, r2.get("tool"))})
                r["fallback_trace"] = trace
                return r
            # an accepted repair just taught the gate which words were
            # phrasing: the request was answered without them, so they named
            # no value. Learned, never enumerated.
            self._learn_phrasing(text, prop)
            # and the sentence itself is kept, so the same words never cost a
            # second look at the model
            self._remember_repair(text, prop, r2.get("tool"))
            self._capture_event(text, r.get("reason"), "accepted", prop,
                           replay={"status": r2.get("status"),
                                   "tool": r2.get("tool"),
                                   "action": r2.get("action")})
            trace.append({"step": "replay", "verdict": "%s - %s.%s" % (
                r2.get("status"), r2.get("tool"), r2.get("action"))})
            r2["fallback_trace"] = trace
            r2["proposed_by"] = "rebar_intent"
            r2["original"] = text
            return r2
        self._capture_event(text, r.get("reason"), "rejected", prop,
                            replay={"status": "abstain",
                                    "reason": r2.get("reason")})
        if r2.get("reason") == "access_denied":
            # a denial is not a phrasing problem and must never be reported as
            # one: the repair WAS understood and the policy forbade it, so the
            # policy's own answer is the answer, with the path that produced it
            trace.append({"step": "replay",
                          "verdict": "denied by policy - the repair is "
                                     "understood, the access rule forbids it"})
            r2["fallback_trace"] = trace
            return r2
        trace.append({"step": "replay",
                      "verdict": "abstained (%s) - the repaired phrasing "
                                 "still fails a gate, so the original "
                                 "refusal stands" % r2.get("reason")})
        r["fallback_trace"] = trace
        return r

    def _handle(self, text):
        # a correction announces itself first, and the announcement is stripped
        # before anything reads the sentence: every detector that decides what the
        # sentence IS anchors on where it starts
        text = corrected_statement(text)
        low = text.lower().strip()

        # 0. harness machine requests: session-title generation and the
        #    per-turn time notice are not user turns - answer them directly
        #    so they never fall into routing ("I won't answer that" used to
        #    be the visible reply under a GUI-handled Read)
        if DSH_TITLE_RE.search(low):
            return {"status": "smalltalk", "reply": session_title(text)}
        if DSH_TIME_RE.match(low):
            return {"status": "smalltalk", "reply": "Ready."}

        # 0b. what the owner HAS is not what they need to buy and not what they
        #     spent. Nothing here tracks stock, so an on-hand question is
        #     refused by name rather than answered from the nearest list or
        #     ledger, which would be a different question answered confidently.
        #     A tool that declares stock takes the question instead.
        statement = stock_statement(text)
        if statement is not None:
            kept = self._remember_stock(*statement)
            if kept is not None:
                return kept
        if self._asks_stock(text):
            held = self._stock_held(text)
            if held is not None:
                return held
            return {"status": "abstain", "reason": "no_stock",
                    "advice": NO_STOCK_ADVICE}

        # 1. pending confirmation gate: only a BARE confirm executes.
        #    A conditional sentence ("confirm but also change the milk to 3")
        #    must never act as a blind confirmation - it declines, fail-closed.
        if self.pending:
            # display exceptions: help/status are read-only, so answering
            # them must not destroy a write the user is still deciding on.
            # The status card carries the pending, so mid-confirm the
            # user can always ask "what am I about to change?"
            if STATUS_RE.search(low):
                return self._status_card()
            if HELP_RE.search(low):
                return self._help_card()
            if pure_confirm(text):
                p = self.pending
                self.pending = None
                if p["action"] == "edit":
                    rec = self.do_edit(p["tool"], p["record"], p["changes"])
                    return self._plan_after_write(
                        {"status": "done", "tool": p["tool"], "action": "edit",
                         "record": rec}, p)
                if p["action"] == "delete":
                    ok = self.do_delete(p["tool"], p["record"])
                    return self._plan_after_write(
                        {"status": "done", "tool": p["tool"],
                         "action": "delete", "record": p["record"],
                         "removed": ok}, p)
                if p["action"] == "create":
                    rec = self.do_create(p["tool"], dict(p["changes"]))
                    if p.get("label_ask"):
                        # the answer settles this label: it is its own thing,
                        # so the same words never ask again
                        self._label_settle(p["label_ask"], "separate")
                    if p.get("novel"):
                        # a confirmed novel item is now a taught entity of
                        # this tool: the next add is immediate (no
                        # re-confirm) and mark/remove/edit can resolve it
                        # by name - extract treats learned nouns as
                        # specific nouns of the owning tool only
                        self._learn_get().append({"from": p["novel"],
                                                  "to": None,
                                                  "tool": p["tool"],
                                                  "created": _now_iso()})
                        self._learn_save()
                    return self._plan_after_write(
                        {"status": "done", "tool": p["tool"],
                         "action": "create", "record": rec}, p)
                if p["action"] == "register_tool":
                    return self.register_tool(p["spec"])
                if p["action"] == "unregister_tool":
                    return self.unregister_tool(p["name"])
                if p["action"] == "job_create":
                    job = p["spec"]
                    job["id"] = self._jobs_next_id()
                    job["enabled"] = True
                    self._jobs_get().append(job)
                    self._jobs_save()
                    return {"status": "done", "tool": "jobs",
                            "action": "create", "record": job,
                            "reply": "standing job %s active - %s. Say "
                                     "'list my jobs' or 'cancel job %s'."
                                     % (job["id"], self._jobs_desc(job),
                                        job["id"])}
                if p["action"] == "job_delete":
                    kept = [j for j in self._jobs_get()
                            if j["id"] not in p["ids"]]
                    gone = [j["id"] for j in self._jobs_get()
                            if j["id"] in p["ids"]]
                    self._jobs_cache = kept
                    self._jobs_save()
                    return {"status": "done", "tool": "jobs",
                            "action": "delete",
                            "record": {"removed": gone},
                            "reply": "cancelled: %s" % ", ".join(gone)}
                if p["action"] == "alias_teach":
                    if p.get("re_teach"):
                        rt = p["re_teach"]
                        self._learn_cache = [
                            e for e in self._learn_get()
                            if e["from"].lower() != rt["from"].lower()]
                        self._learn_get().append(
                            {"from": rt["from"], "to": rt["to"],
                             "created": _now_iso()})
                        self._learn_save()
                        return {"status": "done", "tool": "learn",
                                "action": "edit",
                                "record": {"from": rt["from"],
                                           "to": rt["to"]},
                                "reply": "learned: %s = %s"
                                         % (rt["from"], rt["to"])}
                    return self._learn_identity(p)
            # a bare refusal cancels the pending change, and says so. It is
            # read before the alias ask-back branch, whose answer handling
            # would otherwise teach "no" as the meaning of a word.
            if pure_decline(text):
                lost = dict(self.pending)
                self.pending = None
                if lost.get("label_ask"):
                    # "no" means it is the thing already on the list, so the
                    # same words never ask again either
                    self._label_settle(lost["label_ask"], "same")
                return {"status": "declined", "tool": lost.get("tool"),
                        "action": lost.get("action"),
                        "reply": "dropped - nothing was changed."}
            if self.pending and self.pending.get("action") == "alias_teach" \
                    and not pure_confirm(text):
                # the ask's answer arrives as a normal message: learn it
                # and re-run the original request through every gate
                return self._learn_answer(self.pending, text)
            lost = dict(self.pending or {})
            self.pending = None
            # a plan command during a pending confirm declines the write and
            # runs in the same turn - cancel must never need two messages
            if self.plan is None or " ".join(re.sub(
                    r"[.!?,;:'\"]+", " ", low).split()) not in PLAN_CMD:
                # The pending change never executes on a mixed sentence -
                # that is the injection rule and it stays. But the turn is
                # still ANSWERED: dropping the gate and answering beats
                # replying "declined" to a question the user did ask, which
                # is how one lost "confirm" turned every follow-up into noise.
                out = self.handle(text)
                if isinstance(out, dict) and "dropped" not in out:
                    out["dropped"] = {
                        "action": lost.get("action"),
                        "tool": lost.get("tool"),
                        "note": "not applied: only a bare confirmation "
                                "executes a pending change"}
                return out

        # 1.5 docs ask-back: "Want to know about H059?" followed by "yes"
        #     resolves to the proposed question; "no" drops it; any other
        #     message expires it (a stale ask-back must never fire later)
        if self.docs_cta:
            nrm = " ".join(re.sub(r"[.!?,;:'\"]+", " ", low).split())
            if nrm in DOCS_YES:
                q = "what is %s" % self.docs_cta
                self.docs_cta = None
                self._docs_note = None
                return self._docs_answer(q)
            if nrm in DOCS_NO:
                self.docs_cta = None
                return {"status": "smalltalk",
                        "reply": "No problem - ask whenever you want."}
            # NOTE: an anaphor follow-up ("explain its architecture") must
            # NOT bind here - the pending ask-back is a PROPOSAL the user
            # has not accepted; "its" refers to the subject actually
            # discussed (_docs_topic), which _docs_answer resolves.
            self.docs_cta = None

        # a bare "yes" after a list offer means the file: both formats are
        # generated and handed back as downloads. Checked before the
        # nothing-pending abstain below, which would otherwise eat it.
        if pure_confirm(text) and getattr(self, "_last_export", None):
            files = [self._write_export(f) for f in ("csv", "xlsx")]
            return {"status": "done", "tool": "databases",
                    "answer": "Here is the file: %s"
                              % ", ".join(f["path"] for f in files),
                    "downloads": files,
                    "evidence": [{"tool": "databases", "kind": "export",
                                  "downloads": files}]}

        # a bare confirm with no gate outstanding is a named abstain;
        # sentences that merely contain confirm words route normally
        if pure_confirm(text):
            return {"status": "abstain", "reason": "nothing_pending"}

        # 1.7 learn-model resolution: taught aliases rewrite the text
        #     before parsing ("with the tech team" -> "with the
        #     development department"). Paths are never rewritten. The
        #     raw text is kept: teach/query/forget grammar must see the
        #     phrase the user actually said, not its substitution.
        _raw = text
        _lt, _ls = self._learn_rewrite(text)
        if _lt != text:
            text = _lt
            low = text.lower().strip()

        # 1.75 session subject: a pronoun edit/delete ("move it to Monday")
        #      inherits the record the last turn touched, because the model
        #      never reads the conversation history
        _rt = self._resolve_anaphor(text)
        if _rt != text:
            text = _rt
            low = text.lower().strip()

        # 1.8 help/status model: onboarding and state, anchored phrases
        #     only. The card teaches by canonical example - the one
        #     grammar this machine reliably parses. Status reports what
        #     is actually loaded; both are display, never action, and
        #     "help me move the piano" still routes normally.
        if HELP_RE.search(low):
            return self._help_card()
        if STATUS_RE.search(low):
            return self._status_card()

        # 2. small talk: BARE greetings get a fixed steering reply.
        #    Exact-match on the normalized input only - "hi, add milk to
        #    the list" is a real request and routes normally. Responses are
        #    fixed data (registry), never generated; no feelings, no
        #    open-chat pretense - each reply steers to retrieval/tools.
        st = self._smalltalk(low)
        if st:
            return {"status": "smalltalk", "reply": st}

        # 2.2 web lookup model: EXPLICIT web phrasing only ("search the
        #     web for X", "google X", "find X online"). A plain question
        #     never leaves the machine. The fetch goes through the local
        #     SearXNG proxy; the answer is an extractive condensation
        #     with cited URLs; nothing is recorded.
        if WEB_RE.search(text):
            r = self._web_answer(text)
            if r is not None:
                return r

        # 2.5 plan model: plan commands, repair amendments and composition
        #     (explicit sequencing or an implicit date-offset lookup) are
        #     owned here. Steps execute through _handle with the plan layer
        #     disabled, so each step passes the same gates a single request
        #     would - the plan never bypasses secret scans or confirms.
        if not self._in_plan:
            pc = self._plan_turn(text, low)
            if pc is not None:
                return pc

        # 3. docs layer: ingest/forget commands manage the archive; once an
        #     archive is loaded the consumer QA model answers FIRST and its
        #     abstains fall through to the checks below, with the reason kept
        #     for the final no_tool note. It runs BEFORE the unsupported list
        #     because "find the document..." now has an owner (the model);
        #     genuinely unsupported verbs ("summarize...", "rewrite...") still
        #     abstain there after the model declines them.
        self._docs_note = None
        dc = self._docs_command(text, low)
        if dc is not None:
            return dc
        rc = self._research_command(text, low)
        if rc is not None:
            return rc
        dbc = self._database_command(text, low)
        if dbc is not None:
            return dbc
        # 3.5z plan model (rebar_plan): the reasoning layer - a plan block
        #     is pseudocode whose lines are component declarations; each
        #     resolves deterministically through the parts below or is
        #     recorded as UNRESOLVED, never guessed. Checked FIRST so a
        #     plan whose body mentions 'scaffold ...' is not captured by
        #     the single-phrase parts; requires the 'end' line so plain
        #     sentences never land here.
        try:
            import rebar_plan
        except ImportError:
            rebar_plan = _ABSENT
        if rebar_plan.is_plan(text):
            if self.docs is None:
                self._docs_reload()
            if self.docs is None:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "no document archive loaded - say "
                                  "'read the documents in <folder>' first"}

            def _plan_step(t):
                if rebar_plan.is_plan(t):
                    return {"status": "abstain", "reason": "no_tool",
                            "detail": "plans cannot nest"}
                return self.handle(t)

            class _Chain(object):
                """Multi-step chaining: every accepted step output is
                written under the plan's scratch store and injected into
                the archive, so LATER steps can address it as a template
                ('assemble x from a.py and <earlier output>'). Injection
                is transient - the scratch paths are retracted from the
                archive after compilation; the archive stays user-owned.
                Files stay on disk under the scratch dir (transparent,
                recorded in the response)."""
                def __init__(self, plname, ctl):
                    self.ctl = ctl
                    self.dir = os.path.join(ctl.data, "scratch", plname)
                    self.paths = []

                def add(self, files, b64):
                    import base64
                    fresh = []
                    for rel, code in (files or {}).items():
                        if ".." in rel or rel.startswith("/"):
                            continue
                        p = os.path.join(self.dir, rel)
                        os.makedirs(os.path.dirname(p), exist_ok=True)
                        with open(p, "w", encoding="utf-8") as fh:
                            fh.write(code)
                        fresh.append(p)
                    for rel, b in (b64 or {}).items():
                        if ".." in rel or rel.startswith("/"):
                            continue
                        p = os.path.join(self.dir, rel)
                        os.makedirs(os.path.dirname(p), exist_ok=True)
                        with open(p, "wb") as fh:
                            fh.write(base64.b64decode(b))
                        fresh.append(p)
                    self.paths.extend(fresh)
                    if fresh and self.ctl.docs is not None:
                        known = set(self.ctl.docs.get("files") or [])
                        new = [p for p in fresh if p not in known]
                        if new:
                            self.ctl.docs["files"] = \
                                list(self.ctl.docs["files"] or []) + new

                def finalize(self):
                    if self.paths and self.ctl.docs is not None:
                        ps = set(self.paths)
                        self.ctl.docs["files"] = [f for f in
                                                  (self.ctl.docs["files"]
                                                   or [])
                                                  if f not in ps]

            _chain = _Chain(rebar_plan.plan_name(text) or "plan", self)
            pl = rebar_plan.compile_plan(text, _plan_step, chain=_chain)
            _chain.finalize()
            if pl is not None:
                return pl
        # 3.5a skeleton layer: "generate X from Y [renaming a to b]" is
        #     deterministic copy+rename over the loaded archive - every
        #     output byte is copied from the template or explicitly
        #     substituted; nothing is freely generated. Needs an archive
        #     (the template lives in it) and validates that the result
        #     still parses before emitting anything.
        try:
            import skeleton
        except ImportError:
            skeleton = _ABSENT
        try:
            import rebar_code
        except ImportError:
            rebar_code = _ABSENT
        if skeleton.GEN_RE.search(text) or skeleton.SCAF_RE.search(text):
            if self.docs is None:
                self._docs_reload()
            if self.docs is None:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "no document archive loaded - say "
                                  "'read the documents in <folder>' first"}
            if skeleton.SCAF_RE.search(text):
                # rebar-code: CEGIS repair - when the tree gate names a
                # renamed token, drop the offending segment and re-verify
                # (terminates: each pass removes >= 1 segment); then L5 -
                # run the tree's own tests when it carries any
                sk = rebar_code.scaffold_cegis(self.docs["files"], text)
                if (isinstance(sk, dict) and sk.get("status") == "done"
                        and isinstance(sk.get("gate"), dict)
                        and not sk["gate"].get("error")):
                    sk["gate"]["tests"] = rebar_code.verify_tests(
                        sk.get("output") or {})
            else:
                sk = skeleton.generate(self.docs["files"], text)
            if sk is not None:
                return sk
        # 3.5b-pr model (rebar-pr): PR assistance and maintainer triage over
        #     the repository behind the loaded archive. git is READ-ONLY
        #     here (diff/status/show/ls-files/rev-parse only - never any
        #     write, stage, commit or checkout): 'what changed [since
        #     <ref>]' gives a grounded diff summary with AST function
        #     changes, 'review my changes' scopes the review engines to
        #     lines this diff actually touches, 'what needs review' ranks
        #     files by deterministic risk, 'todo list' inventories
        #     TODO/FIXME markers.
        try:
            import rebar_pr
        except ImportError:
            rebar_pr = _ABSENT
        if (rebar_pr.PR_REVIEW_RE.search(text)
                or rebar_pr.DIFF_RE.search(text)
                or rebar_pr.TRIAGE_RE.search(text)
                or rebar_pr.TODO_RE.search(text)):
            if self.docs is None:
                self._docs_reload()
            pr = rebar_pr.handle(text,
                                (self.docs or {}).get("source")
                                if self.docs is not None else None)
            if pr is not None:
                return pr
        # 3.5b-outline (rebar-code): 'outline <file>' / 'explain <file>' -
        #     the module structure as the parser sees it (docstring,
        #     imports, classes with methods, functions with spans). Every
        #     line comes from the AST; non-file-shaped targets fall
        #     through to the docs layer unchanged.
        if rebar_code.OUTLINE_RE.search(text):
            _ot = rebar_code.OUTLINE_RE.search(text).group(1)
            _ofileish = ("." in _ot or "/" in _ot)
            ov = rebar_code.outline(
                self.docs["files"] if self.docs is not None else None,
                text)
            if ov is not None and (ov.get("status") == "done"
                                   or _ofileish):
                return ov
        # 3.5b-dev (rebar-dev, round 3 - built from measured usage,
        #     SO-2026 survey n=12,547): the ranked gaps - 'write tests
        #     for <file>' (58.1% of devs use agents for tests),
        #     'what broke'/'run the tests'/'debug' (debugging, 63.8%),
        #     'docstring coverage' (docs writing, 51.1%). Security
        #     review mode ('review X for security', 34.6% use / highest
        #     growth) rides the review layer. git stays read-only;
        #     nothing writes to the repository.
        try:
            import rebar_dev
        except ImportError:
            rebar_dev = _ABSENT
        try:
            import rebar_hunt
        except ImportError:
            rebar_hunt = _ABSENT
        if (rebar_dev.MERGE_RE.search(text) or rebar_dev.TEST_RE.search(text)
                or rebar_dev.DEBUG_RE.search(text)
                or rebar_dev.DOCINV_RE.search(text)
                or rebar_hunt.HUNT_RE.search(text)):
            if self.docs is None:
                self._docs_reload()
            dev = rebar_dev.handle(
                text,
                self.docs["files"] if self.docs is not None else None,
                (self.docs or {}).get("source")
                if self.docs is not None else None)
            if dev is not None:
                return dev
        # 3.5b review layer (rebar-code): 'review <file>' / 'lint <file>' /
        #     'review the app' - ruff + pyflakes + node --check + structural
        #     AST checks. Findings are engine-emitted only, ranked
        #     deterministically; an unresolvable target falls through to
        #     the normal pipeline unless it is clearly file-shaped
        #     (dot/slash/whole-phrase), in which case the honest abstain
        #     names what could not be resolved.
        if rebar_code.REVIEW_RE.search(text):
            if self.docs is None:
                self._docs_reload()
            _tgt = rebar_code.REVIEW_RE.search(text).group(1)
            _fileish = ("." in _tgt or "/" in _tgt
                        or _tgt.strip().lower() in rebar_code.REVIEW_WHOLE)
            rv = rebar_code.review(
                self.docs["files"] if self.docs is not None else None, text)
            if rv is not None and (rv.get("status") == "done" or _fileish):
                return rv
        # A taught personal fact outranks everything below for possessive
        # what-is questions: "what is my office" is the user's own ground
        # truth, not a document lookup. It is asked of the user's store
        # whether or not an archive is loaded, because the store is the
        # evidence and the archive is not.
        fp = (None if ((self._route_correction or {}).get("tool")
                       not in (None, "facts")) else self._facts_first(text))
        if fp is not None:
            return fp
        if self.docs is not None or os.path.exists(self._docs_manifest_path()):
            if self._docs_last is not None and _depth_followup(text):
                # a bare depth request ("more in depth explanation?") refers
                # to the previous docs answer, not to a new subject
                d = self._docs_answer(self._docs_last, depth=True)
                if d is not None:
                    return d
            # a possessive question ("what is on my shopping list") asks
            # about the user's own records; the archive never answers it.
            # The tool pipeline (and, on refusal, the intent decoder) owns
            # those, so a typo in a personal query can never be answered
            # with an irrelevant document citation.
            if not re.search(r"\b(?:my|our)\b", low):
                dg = self._docs_diagram(text)
                if dg is not None:
                    return dg
                d = self._docs_answer(text)
                if d is not None:
                    return d

        # 3.5b registry API: "create a tool called ..." / "remove the X
        #     tool" grow the model itself. Both pend behind the confirm
        #     gate - the shared registry is engine state, and its
        #     mutations are the biggest deal the engine can do.
        mct = CREATE_TOOL_RE.match(text.strip())
        if mct:
            spec = self._spec_from_chat(mct)
            self.pending = {"action": "register_tool", "spec": spec}
            return {"status": "pending_confirm",
                    "note": "register a new tool '%s' - keywords %s, nouns %s. "
                            "Tool definitions are shared across users; data "
                            "stays per-user. Reply confirm to register."
                            % (spec["name"], ", ".join(spec["keywords"]),
                               ", ".join(spec["nouns"]["specific"])
                               or "(none - creates will abstain until "
                                  "nouns exist)")}
        mrt = REMOVE_TOOL_RE.match(text.strip())
        if mrt:
            name = re.sub(r"[^a-z0-9_-]+", "_",
                          mrt["name"].strip().lower()).strip("_")
            if name not in self.tools:
                return {"status": "abstain", "reason": "no_tool",
                        "detail": "no tool named '%s' is registered" % name}
            self.pending = {"action": "unregister_tool", "name": name}
            return {"status": "pending_confirm",
                    "note": "remove the %s tool from the shared registry. "
                            "Its records and journal stay on disk. Reply "
                            "confirm to remove." % name}

        # 3.5c jobs model: standing orders - "schedule a daily digest at
        #     8am", "remind me to X at 6pm", "list my jobs", "cancel job
        #     j2". Creation and cancellation pend behind the confirm gate
        #     (they mutate a standing authorization); the grammars are
        #     anchored so requests without digest/reminder intent fall
        #     through to normal routing ("schedule a meeting" is the
        #     meetings tool, not a job).
        jc = self._jobs_command(text, low)
        if jc is not None:
            return jc

        # 3.5d learn model: direct teach ("tech team means the
        #     development department"), alias queries and forgets. The
        #     ask-on-unknown flow pends alias_teach and is answered in
        #     the pending gate.
        lr = self._learn_command(_raw, _raw.lower().strip())
        if lr is not None:
            return lr

        # 3.5c a correction of intent: "no, that's the expenses tool" names
        #      the tool that should have answered. It sits before routing
        #      because it asks for no data, and after the learn grammar because
        #      "i meant X" there teaches a phrase rather than a tool.
        ic = self._intent_correction(_raw)
        if ic is not None:
            return ic

        # a question the owner already corrected goes where they pointed it,
        # and that is settled before the shortcuts below: one of them answers
        # possessives from the facts store, and a shortcut that answers first
        # would overrule a person saying which tool they meant
        self._route_correction = self._corrected_tool(_raw)

        # 3.5 unsupported phrasings (parts that do not exist own these)
        if _has_word(low, UNSUPPORTED):
            return {"status": "abstain", "reason": "unsupported"}

        # 3. route to a tool. A correction the owner already made about this
        #    exact question outranks the reading: they have said what they
        #    meant, and making them rephrase their own assistant teaches the
        #    owner nothing and the machine nothing either.
        self._route_correction = (self._corrected_tool(text)
                                  or self._route_correction)
        # a plainly stated fact about the owner's own world is something to
        # keep, not a question to look up. "my bike is blue" names no tool, and
        # the last resort used to hand that sentence to the open web. It is
        # classified once here, and only ever fills a route nothing else took
        # or promotes that same store's own create below.
        _stmt = self._personal_statement(text)
        # A strict memory hit outranks a keyword route for questions only. The
        # readers below refuse unless every content word of the question is in
        # the stored statement, so the hit is a citation rather than a guess;
        # but a tool name spoken in the question ("password for the harbour
        # accounts" routes to crm) used to win by order alone, and the answer
        # sitting in a document was never reached. Two guards keep this from
        # becoming a hijack: an owner's own routing correction still outranks
        # memory, and only question-shaped text qualifies - an imperative
        # ("add milk to my shopping list") always reaches its tool.
        if not self._route_correction and (
                QUESTION_SHAPE.search(low)
                or any(low.startswith(v) for v in QUERY_VERBS)):
            doc = (self._recalled_answer(text, ["rebar", "memory:documentary"],
                                         "documentary memory")
                   or self._recalled_answer(text, ["rebar", "memory:procedural"],
                                            "procedural memory"))
            if doc is not None:
                return doc
        tool = ((self._route_correction or {}).get("tool")
                or self.route(text) or _stmt)
        if tool is None:
            # A document this install read is somewhere an answer can come from, and
            # nothing had ever asked it. Tried before the abstain and before the
            # decoder, because this is a read with a citation attached and not a
            # repair of anything.
            doc = (self._recalled_answer(text, ["rebar", "memory:documentary"],
                                         "documentary memory")
                   or self._recalled_answer(text, ["rebar", "memory:procedural"],
                                            "procedural memory"))
            if doc is not None:
                return doc
            r = {"status": "abstain", "reason": "no_tool"}
            if self._docs_note:
                r["detail"] = "documents say: %s" % self._docs_note
            return r
        if isinstance(tool, dict):
            return {"status": "abstain", "reason": "tool_ambiguous",
                    "candidates": tool["ambiguous_tools"]}
        t = self.tools[tool]

        # 3.9 "take X off (of) my Y" is a delete in plain English: rewrite
        #     to the canonical phrasing so the classifier and the resolver
        #     see a delete, not a query
        mto = TAKE_OFF_RE.match(text.strip())
        if mto:
            text = "remove %s from %s" % (mto.group(1), mto.group(2))
            low = text.lower()

        # 4. classify action from CRUD verbs (inflection-tolerant).
        #    a request that STARTS with a query word is a query regardless
        #    of later verbs ("show the records" must not become a create).
        #    among the other groups the EARLIEST verb position in the
        #    sentence wins, ties keep the create>delete>edit priority.
        if any(low.startswith(v) for v in QUERY_VERBS):
            action = "query"
        elif QUESTION_SHAPE.search(low):
            # question-shaped text: read-only, no matter which verbs it
            # contains. A tool WITH a query action gets the query; a
            # call-shaped tool without one falls through to its declared
            # per-tool verbs below (its call IS the read-only compute)
            action = "query" if "query" in t["actions"] else None
        elif PUT_OFF_RE.match(low):
            action = None
        else:
            # comma-fronted requests ("my shopping list to, add milk")
            # carry the verb in the trailing clause; the noun that fired
            # the route sits before the comma and is itself verb-shaped
            # ("list" is a query verb), so the earliest-verb rule would
            # misread the noun as the action. Classify on the trailing
            # clause when it starts with a CRUD verb; otherwise scan the
            # whole text as before.
            scan = low
            m = re.match(r"^[^,]+,\s*(\S+)", low)
            if m:
                lead = m.group(1)
                for _, verbs in ((None, CREATE_VERBS), (None, DELETE_VERBS),
                                 (None, EDIT_VERBS)):
                    if _verb_hit(lead, verbs):
                        scan = low.split(",", 1)[1].strip()
                        break
            action = None
            best = None
            for name, verbs in (("create", CREATE_VERBS),
                                ("delete", DELETE_VERBS),
                                ("edit", EDIT_VERBS),
                                ("query", QUERY_VERBS)):
                p = _verb_positions(scan, verbs)
                if p is not None and (best is None or p < best):
                    best = p
                    action = name
            # 4.4b a typo'd delete verb cannot be classified, but the
            #     "W X from Y" shape with W a near-miss of a delete verb
            #     is unmistakably a delete; the weak "list" noun must
            #     not turn it into a false query success. Refuse - the
            #     decoder owns the repair.
            if action == "query" and " from " in scan:
                w = scan.split(" ", 1)[0]
                if not _verb_hit(w, QUERY_VERBS) and any(
                        self._edit_le(w, v, 2) for v in DELETE_VERBS):
                    return {"status": "abstain", "reason": "no_action",
                            "tool": tool}
        # 4.5 contract v2: per-tool verb overrides. A tool declaring
        # "verbs": {"create": [...]} classifies on its OWN vocabulary -
        # BFCL-style call verbs (calculate, find, get, ...) work without
        # teaching the model to create on "find my keys". Question-shaped
        # texts never reach here: relevance between a call and a
        # lookalike chit-chat question is semantic, and the syntactic
        # layer must refuse rather than guess (the decoder owns that gap)
        if action is None:
            for aname, vlist in (t.get("verbs") or {}).items():
                if aname in t["actions"] and _verb_hit(low, vlist):
                    # call semantics: the request must name the tool's own
                    # vocabulary (ALL strong keywords hit, prefix-tolerant
                    # for code identifiers). "find the area of a circle"
                    # must NOT call calculate_triangle_area; the real
                    # benchmark relevance wall is semantic, and this is
                    # the honest syntactic floor under it.
                    # Compound (underscored) strong keywords are route
                    # handles (contract v3 full-name keywords), not
                    # spoken vocabulary - they are exempt from the
                    # all-hit requirement.
                    strong = [k for k in (t.get("strong_keywords") or [])
                              if "_" not in k]
                    if not strong or all(
                            re.search(r"\b%s" % re.escape(k), low)
                            for k in strong):
                        action = aname
                    break
        if action is None and _stmt and tool == _stmt and "create" in t["actions"]:
            # the sentence stated a thing about the owner's own world instead
            # of asking for one, so it is a create with no create verb in it.
            # Only the store that claimed the sentence, and only its own
            # create, so a statement about a meeting still belongs to meetings.
            action = "create"
        if action is None:
            return {"status": "abstain", "reason": "no_action",
                    "tool": tool}
        if action not in t["actions"]:
            return {"status": "abstain", "reason": "action_not_allowed",
                    "tool": tool, "action": action}

        # 5. split edit targets: identifiers before the last ' to '/' as '
        ident_text = text
        target_text = None
        # the sentence may say when this value began, and that day is an edge of
        # the record rather than part of the value. Read from the whole sentence,
        # because an edit splits the date off with its target: "to salto since
        # 2020" leaves ident_text holding none of it
        since = (self.stated_since(text) if tool == "facts" else None)
        if action == "edit":
            m = re.split(r"\b(?:to|as)\b(?![^ ]*$)", text, flags=re.IGNORECASE)
            if len(m) >= 2:
                ident_text = " ".join(m[:-1])
                target_text = m[-1].strip()
            if target_text:
                changes = self.target_changes(tool, target_text)
                if not changes:
                    return {"status": "abstain", "reason": "unsupported_field",
                            "tool": tool}
                if since:
                    changes["value"] = _without_date(changes.get("value"))
                    changes["_stated_since"] = since

        # 6. extract + act
        fields = self.extract(ident_text, tool)
        if t.get("verbs"):
            # trained slot extractor (copy-only spans) may fill anchored
            # fields the deterministic parsers missed. Personal model
            # tools never carry "verbs", so this cannot touch them and
            # the battery's precision surface is unchanged by design.
            fields = self._slot_fill(tool, ident_text, fields)
        if action == "create":
            if t.get("secret_scan") and SECRET_RE.search(text):
                # songe rule: keys and passwords are never learned. this
                # check runs FIRST so a secret-bearing request is always
                # refused AS a secret, whatever else it parses as
                return {"status": "abstain", "reason": "secret_refused",
                        "tool": tool,
                        "note": "secrets are never stored; nothing was saved"}
            # learn model, who slot: an unknown "with X" entity is not
            # silently dropped - a taught phrase fills the who, an
            # unknown one ASKS before creating a nameless record
            if "who" in t["fields"] and not fields.get("who"):
                wm = LEARN_WITH_RE.search(text)
                if wm:
                    known = self._learned_match(wm.group(1))
                    if known:
                        fields["who"] = known
                    else:
                        ask = self._learn_ask(tool, wm.group(1), text)
                        if ask is not None:
                            return ask
            # value-hint hardening: a typed field that extracted nothing
            # while its value is visibly present (digits for money, a
            # capitalized name for person) means a typo broke the parser
            # (doollars, withh). Refuse instead of creating a broken
            # record; the intent decoder fallback can then repair the
            # phrasing and replay it through the same validators.
            for hf, hty in t["fields"].items():
                if fields.get(hf) or hty not in ("money", "person"):
                    continue
                if hty == "money":
                    if re.search(r"\d", text) \
                            and not RE_MONEY.search(text.lower()):
                        return {"status": "abstain", "reason": "no_value",
                                "tool": tool, "action": "create"}
                else:
                    # a person hint only counts behind a (possibly typo'd)
                    # "with": 'withh Leo' names someone the parser missed.
                    # A stray capitalized word elsewhere ('the Clinic') can
                    # be a place and must not block a generic-noun create.
                    wm = re.search(r"\bwi[a-z]{0,3}\s+"
                                   r"([A-ZÀ-ÖØ-Þ][^\W\d_]{2,}\b)",
                                   text)
                    if wm and wm.group(1).lower() not in CAP_STOP:
                        return {"status": "abstain", "reason": "no_value",
                                "tool": tool, "action": "create"}
            for rf in REQ_FIELDS.get(tool, ()):
                if not fields.get(rf):
                    return {"status": "abstain", "reason": "no_value",
                            "tool": tool, "action": "create",
                            "note": "a %s needs %s - state it explicitly"
                                    % (tool, " and ".join(
                                        REQ_FIELDS[tool]))}
            # a create with no name would produce an orphan record that no
            # later request could ever resolve - refuse it. Only a SPECIFIC
            # (registered) noun names a record on its own; a generic anchor
            # ("dose", "reading", "purchase") never does - it must come
            # from the novel-noun gate instead, so "my ibuprofen dose"
            # proposes the real name and a bare "log my dose" refuses.
            name_f = "item" if "item" in t["fields"] else \
                ("title" if "title" in t["fields"] else None)
            nouns = fields.get("_nouns") or {}
            # what can name this record besides the novel gate: a
            # meaningful generic ("schedule a meeting"), or a who
            # ("meeting with Nina"). The novel scan runs only when
            # neither exists - it is the last resort, never a competitor.
            gen_ok = [g for g in (nouns.get("generic") or [])
                      if g not in NONAME_GEN]
            who_ok = fields.get("who")
            # a taught fact's topic comes from the teach grammar itself -
            # the phrase between the possessive and 'is' - so a brand-new
            # topic ("my favorite pizza is pepperoni") teaches as cleanly
            # as a registered noun, and a politeness prefix cannot bend
            # the topic into a value word. The noun scan below still
            # governs when a registered noun is present.
            if t.get("unique_topic") and name_f is not None \
                    and not fields.get(name_f) and fields.get("value"):
                gm = re.search(r"\b(?:my|our|the)\s+"
                               r"([^\W\d_][^\W_]*(?:\s+[^\W_]+){0,3})"
                               r"\s+is\b", text.lower())
                if gm:
                    cand = self._learn_clean(gm.group(1))
                    if cand and not (set(cand.split()) & LEARN_STOP):
                        fields[name_f] = cand
            if name_f and not fields.get(name_f) and nouns.get("specific"):
                # A label confirmed in an earlier turn names this record even
                # when a wider noun also matched ("olive oil" is the thing,
                # "oil" its tail).
                known = self._learned_in(text)
                if known:
                    fields[name_f] = known
                elif len(nouns["specific"]) == 1:
                    # A matched noun with a modifier in front is a LABEL, not
                    # the noun: writing "oil" for "olive oil" loses what was
                    # asked for. It is written as asked - a modifier is never
                    # by itself a reason to interrupt - and the one question
                    # worth asking is a real ambiguity: the bare noun is
                    # already on the list, so this could be it under a longer
                    # name, or a second thing.
                    label = self._label_phrase(text, nouns["specific"][0])
                    if len(label.split()) > 1 \
                            and not HOSTILE_RE.search(text):
                        fields[name_f] = label
                        bare = nouns["specific"][0]
                        mods = label.split()[:-1]
                        # A modifier that only says how much or what state is
                        # describing the product already on the list, not
                        # naming a new one: "large eggs" is eggs, "whole milk"
                        # is milk. Written, never asked about.
                        seen_mods = self._label_seen_modifiers(tool)
                        kinds = [self._modifier_kind(tool, w) for w in mods]
                        describes = bool(mods) and all(
                            k == "describing" for k in kinds)
                        # a material the list ALREADY uses names a kind that
                        # gets its own line, so that is a question worth
                        # asking. Evidence from the data only: the shipped
                        # CONSTITUENTS set must not make an empty list ask
                        # about a material nobody has yet.
                        # ... and once the person has answered what that kind
                        # means here, the question is settled for every label
                        # built on it, so the material stops asking (see
                        # _label_settle)
                        material = next(
                            (w for w in mods
                             if w in seen_mods and not self._kind_verdict(w)),
                            None)
                        near = self._near_label(tool, name_f, label)
                        verdict = self._label_verdict(label)
                        # ask only while the answer is unknown: your own
                        # earlier answer settles this label for good, and a
                        # qualifier never asked in the first place. A material
                        # asks on its own only for a label the list does not
                        # already hold - repeating an entry is not a question.
                        if near or (verdict is None and not describes and (
                                self._on_list(tool, name_f, bare)
                                or (material and not self._on_list(
                                    tool, name_f, label)))):
                            if near:
                                note = ("you already have '%s' - is '%s' that "
                                        "same thing, or a second one? say "
                                        "confirm to add it as its own entry"
                                        % (near, label))
                            elif material:
                                note = ("'%s' already names a kind on your "
                                        "list - is '%s' its own line? say "
                                        "confirm to add it as its own entry"
                                        % (material, label))
                            else:
                                note = ("you already have '%s' - is '%s' the "
                                        "same thing, or a second one? say "
                                        "confirm to add it as its own entry"
                                        % (bare, label))
                            self.pending = {"action": "create", "tool": tool,
                                            "changes": dict(fields),
                                            "novel": label,
                                            "label_ask": label}
                            return {"status": "pending_confirm", "tool": tool,
                                    "action": "create", "note": note}
                        if verdict == "same":
                            # settled as the thing already on the list, so a
                            # repeat of the longer words folds into it instead
                            # of becoming a second line
                            fields[name_f] = bare
            if name_f and not fields.get(name_f) \
                    and not nouns.get("specific") \
                    and not gen_ok and not who_ok:
                # learn model: a taught phrase fills the name directly
                known = self._learned_in(text)
                if known:
                    fields[name_f] = known
                else:
                    novel = None
                    if not t.get("unique_topic") or fields.get("value"):
                        if not HOSTILE_RE.search(text) \
                                and not self._named_subject(text, t):
                            novel = self._novel_noun(text, tool, t)
                            if not novel and not t.get("unique_topic"):
                                # multi-word items ("olive oil") are
                                # labels, not relationships - no question,
                                # the same novel confirm a single word gets
                                cm = LEARN_CREATE_RE.match(text.lower())
                                if cm:
                                    cand = self._learn_clean(cm.group(1))
                                    words = set(cand.split()) if cand else set()
                                    kw = set()
                                    for k in t.get("keywords", []):
                                        kw.update(k.replace("_", " ").split())
                                    kw.update(t.get("nouns", {})
                                              .get("generic", []))
                                    if cand and 2 <= len(cand.split()) <= 5 \
                                            and not (words & LEARN_STOP) \
                                            and not (words & kw):
                                        novel = cand
                    if novel:
                        # a genuinely new noun: propose the create behind the
                        # confirm gate (novel-title check). Near-misses (edit
                        # distance <= 2 to a registry noun) stay refusals -
                        # they are typos, and the intent decoder gets to
                        # repair them instead of writing a misspelled record.
                        fields[name_f] = novel
                        self.pending = {"action": "create", "tool": tool,
                                        "changes": dict(fields),
                                        "novel": novel}
                        return {"status": "pending_confirm", "tool": tool,
                                "action": "create",
                                "note": "'%s' is not on your list yet - "
                                        "confirm to add it" % novel}
                    named = self._named_subject(text, t)
                    if not named:
                        # nothing can name this record - refuse rather than
                        # write one no query could ever address. A near-miss
                        # name is normally the decoder's to repair; when it has
                        # nothing to offer, _intent_fallback asks instead (one
                        # question, never a guess written as a record)
                        return {"status": "abstain",
                                "reason": "no_subject",
                                "tool": tool,
                                "note": "create would produce an unnamed "
                                        "record"}
                    fields[name_f] = named
                    # carried to the result, not stored: the record is about
                    # that person, so an answer must not call them the owner's
                    # "your ana". Only the sentence just taught is affected, so
                    # the flag does not belong in the record's fields.
                    if not _owned_lesson(text):
                        fields["_named_subject"] = named
            if "source" in t["fields"]:
                # multi-user provenance: who taught this record
                fields["source"] = "user:" + self.user
            if since:
                # the date is the window and not the value, and the record must
                # carry it before the confirm gate answers: a confirmation is a
                # second turn, and the words that said 2019 are gone by then
                fields["_stated_since"] = since
                if isinstance(fields.get("value"), str):
                    fields["value"] = _without_date(fields["value"])
            if t.get("unique_topic") and not fields.get("value"):
                return {"status": "abstain", "reason": "no_value", "tool": tool,
                        "note": "a fact needs a value - state it as "
                                "'remember <topic> is <value>'"}
            if t.get("unique_topic") and nouns.get("specific"):
                # the topic is the first specific noun mentioned in the
                # text - deterministic across teach and re-teach phrasings.
                # Two CONSECUTIVE specific nouns form a compound topic
                # ("my office wifi is net5" -> "office wifi"), so a bare
                # noun fact ("my office is on floor 3" -> "office") can
                # never collide with, or supersede, a compound one.
                low = text.lower()
                pos = []
                for w in nouns["specific"]:
                    m = _noun_rx(w).search(low)
                    if m:
                        pos.append((m.start(), w))
                pos.sort()
                topic = None
                for _p, w1 in pos:
                    for _q, w2 in pos:
                        if w1 != w2 and _noun_rx("%s %s" % (w1, w2)).search(low):
                            topic = "%s %s" % (w1, w2)
                            break
                    if topic:
                        break
                if topic is None and pos:
                    topic = pos[0][1]
                if topic is None:
                    # a create that cannot name its record is usually a name
                    # that IS there, mistyped - "olive coil" is not a product,
                    # it is "olive oil" one letter out. A word-level guess that
                    # is the only one beats a dead end, and a guess never
                    # teaches anything: it is a question, not a lesson.
                    return {"status": "abstain", "reason": "no_subject",
                            "tool": tool,
                            "note": "create would produce an unnamed record"}
                fields["title"] = topic
                # re-teaching a topic is a supervised update, not a second
                # record: the confirm gate doubles as the lesson review
                # (policy filter: a hidden record never supersedes)
                recs = self._read(tool)
                old = next((r for r in recs
                            if r.get("title") == topic), None)
                if old is not None:
                    changes = {"value": fields["value"]}
                    if since:
                        # the correcting sentence dated the new value, so the
                        # replacement carries its own edge and the value it
                        # replaces stops where the new one starts instead of
                        # running on to this turn
                        changes["_stated_since"] = since
                    self.pending = {"action": "edit", "tool": tool,
                                    "record": old, "changes": changes}
                    return {"status": "pending_confirm", "tool": tool,
                            "action": "edit",
                            "note": "already on record: %s = %s "
                                    "(source: %s); confirm to update to %s%s"
                                    % (topic, old.get("value", ""),
                                       old.get("source", ""), fields["value"],
                                       (" since " + _date_words(since))
                                       if since else "")}
            if t.get("confirm_create"):
                self.pending = {"action": "create", "tool": tool, "changes": fields}
                return {"status": "pending_confirm", "tool": tool, "action": "create"}
            rec = self.do_create(tool, dict(fields))
            out = {"status": "done", "tool": tool, "action": "create",
                   "record": rec}
            if fields.get("_named_subject"):
                # the sentence named its subject in front of the verb, so this
                # record is about that person and not about its owner: an
                # answer must not call them the owner's "your ana"
                out["named_subject"] = fields["_named_subject"]
            return out

        fields["_day_part"] = self.day_part(ident_text)
        early, dim = None, None
        if action == "query":
            # a question this tool cannot answer is refused before the filter
            # runs. "how much honey by hive" names a field the tool does not
            # declare, and its words also look like a subject to match, so
            # filtering first reported "no such record", which hid the real
            # problem behind a wrong one. The plan's refusal names the fields
            # that would work, and it is the same verdict the query would have
            # reached had the filter happened to match something.
            early = aggregate_plan(text, self.tools.get(tool) or {})
            if early is not None and early.get("kind") == "unsupported":
                return {"status": "abstain", "reason": early["reason"],
                        "tool": tool, "detail": early["note"]}
            if early is not None and early.get("kind") in ("group", "min", "max"):
                # A word the plan already uses is the question's own dimension,
                # not a value to filter on. "how much honey by title" groups by
                # the title column and does not go looking for a record called
                # title; "which hive gave the most honey" names the row in the
                # column that identifies it. Read as subjects, each refused the
                # question the tool was declared to answer, which is exactly what
                # the family over an unseen tool exists to catch.
                dim = (early.get("field") if early.get("kind") == "group"
                       else row_noun(text))
                if dim:
                    fields = {k: v for k, v in fields.items()
                              if not (isinstance(v, str)
                                      and v.strip().lower() == dim)}
                    nouns = fields.get("_nouns")
                    if isinstance(nouns, dict):
                        fields["_nouns"] = {
                            kind: [n for n in (vals or [])
                                   if str(n).strip().lower() != dim]
                            for kind, vals in nouns.items()}
        mode, cands, near = self.resolve(tool, fields,
                                          query_mode=(action == "query"))
        if mode == "all" and action == "query":
            # A query that extracts nothing names the whole archive, and "how
            # much did i spend on a submarine" is such a query: no value, no
            # noun, no date, so the total of everything was spoken as the total
            # for submarines. Real rows and right arithmetic do not make that
            # the answer to the question asked. When the qualifier does match
            # records it becomes the filter; when it matches none there is no
            # number to give and saying so is the only answer that is not about
            # something else.
            word = (qualifier_word(text)
                    or subject_word(text, _vocabulary(t)))
            # The possessive phrase's own subject decides what the question is
            # about when the word so far is only the store's own language. "what
            # is my office kitchen" holds a declared "office", and the checks
            # below exempt a declared word as naming the store rather than
            # narrowing it, so the turn was read as a request for the whole store
            # and answered with the office floor. The phrase names the kitchen.
            # A word the question chose for itself is kept: "on my submarine
            # list" narrows to the submarine, and the list is what it would be
            # a list of.
            tail = possessive_tail(text)
            if word and tail and tail != word.strip().lower() \
                    and word.strip().lower() in _vocabulary(t):
                word = tail
            elif not word:
                word = tail
            if word and dim and word.strip().lower() == dim:
                # the word is the column this question already uses, so it names
                # no subject the store is missing
                word = None
            if word and (names_the_store(word, tool, t)
                         or misspells_the_store(word, tool, t)):
                # the word names this store, so it is not a subject the store
                # cannot find: "what is on my shopping list" was answered with
                # "nothing here is about shopping". A name with a slip in it is
                # still the name, and the store refused "what is on my shoping
                # list" for a subject that never existed. Reading it here cannot
                # put a record in an answer, because naming the store is what
                # leaves every row of it in place.
                word = None
            if word and early is None and word in _vocabulary(t):
                # a listing asks this store for its own contents, and a word the
                # store itself declares ("what do i need from the shop") narrows
                # nothing, so the list is the answer. A figure keeps the
                # stricter rule below: a total spoken about a thing the store
                # holds no record of would be the total of something else.
                word = None
            if word:
                narrowed = [r for r in cands
                            if word in str(r.get("item",
                                                 r.get("title", ""))).lower()]
                near = set() if narrowed else slip_readings(word, cands)
                if not narrowed and len(near) == 1:
                    # exactly one word the records hold is within reach of the
                    # one that was typed, so this is a misspelling and the rows
                    # behind that word are the rows the question is about. The
                    # reading is said out loud in the answer, because a figure
                    # computed from rows the person did not spell is a figure
                    # they have to be able to audit.
                    read_as = next(iter(near))
                    narrowed = [r for r in cands
                                if read_as in str(r.get("item",
                                                        r.get("title",
                                                              ""))).lower()]
                    if narrowed:
                        fields["_narrowed_read"] = word
                        word = read_as
                if not narrowed:
                    # A word the store cannot place is either a subject it does
                    # not hold or a misspelling of something it does, and only
                    # the repairer can tell those apart. Refusing both as
                    # "no_record" put the misspellings where nothing would look
                    # at them, and that reason is not one the repairer is
                    # offered: "what is on my shoping list" was refused for a
                    # subject that never existed, while the store held the list
                    # under a name one slip away.
                    # When several words are within reach there is nothing to
                    # choose with, so they are named: a refusal that lists what
                    # it nearly read is a question the person can answer, and a
                    # refusal that says only "nothing here" leaves them to guess
                    # at their own typo.
                    if len(near) > 1:
                        say = ((" The records hold %s and I cannot tell which "
                                "you meant.") % " or ".join(sorted(near)[:3]))
                    else:
                        say = ""
                    return {"status": "abstain",
                            "reason": ("no_subject"
                                       if could_be_a_slip(word, tool, t, cands)
                                       else "no_record"),
                            "tool": tool,
                            "advice": ("nothing here is about %s, so there is "
                                       "no such figure to give. Ask for the "
                                       "total on its own and I will give you "
                                       "the %d record(s) held.%s"
                                       % (word, len(cands), say))}
                cands = narrowed
                mode = "act"
                fields["_narrowed_to"] = word
        if mode == "none":
            if tool != "facts":
                fr = self._facts_rescue(fields)
                if fr is not None:
                    return fr
            fb = self._totem_fallback(tool, ident_text)
            if fb is not None:
                return fb
            # A store that holds nothing about the subject the sentence names is
            # not the same as a question with no answer: the documents may speak
            # to it, and the facts store is where an owner's own words are kept,
            # so a subject it never taught is a question about the world. Only a
            # question that names its own subject qualifies - the same possessive
            # reading the query path uses - so "what do i have on record" still
            # refuses instead of becoming a search of the archive, and only when
            # an archive is already loaded, so a refusal never loads one.
            subject = possessive_tail(text)
            if (action == "query" and tool == "facts" and subject
                    and self.docs is not None):
                da = self._docs_answer(text)
                if da is not None and da.get("status") == "done":
                    da["handoff"] = {"from": tool,
                                     "why": "%s holds no record of %s"
                                            % (tool, subject)}
                    da["note"] = ("%s holds nothing about %s, so this comes "
                                  "from the documents" % (tool, subject))
                    return da
                # the archive did not answer either: the refusal below is the
                # honest end of the turn, and the note it would have added is
                # not carried into an answer about a different question
                self._docs_note = None
            out = {"status": "abstain", "reason": "nonexistent", "tool": tool}
            # a filtered-out query is an honest "not found", and the
            # near-misses say what WOULD match each condition alone
            if action == "query" and near:
                flat, seen = [], set()
                for rs in near:
                    for r in rs:
                        key = str(r.get("id"))
                        if key not in seen:
                            seen.add(key)
                            flat.append(self._candidate_label(r))
                if flat:
                    out["note"] = ("no %s matches every condition; "
                                   "closest: %s" % (tool, "; ".join(flat[:5])))
            return out
        if action == "query":
            if self._is_past(text):
                past = self._past_rows(cands)
                if not past:
                    return {"status": "abstain", "reason": "no_history",
                            "tool": tool,
                            "note": ("%s holds one value for that and nothing "
                                     "has replaced it, so there is no earlier "
                                     "value to tell you about." % tool)}
                out = {"status": "done", "tool": tool, "action": "query",
                       "records": cands, "past": past}
                return out
            out = {"status": "done", "tool": tool, "action": "query",
                   "records": cands, "count": len(cands)}
            if fields.get("_narrowed_to"):
                # the answer says which word narrowed it, so a figure covering
                # part of the archive is never taken for the whole of it
                out["note"] = ("only records that mention %s" %
                               fields["_narrowed_to"])
                if fields.get("_narrowed_read"):
                    # a word read as another is said out loud: the person has to
                    # see that the figure came from rows they did not spell, or
                    # a typo quietly becomes a different question
                    out["note"] += (" (%s is a misspelling; read as %s)" %
                                    (fields["_narrowed_read"],
                                     fields["_narrowed_to"]))
            money_f = next((f for f, ty in t["fields"].items()
                            if ty == "money"), None)
            if money_f:
                out["sum"] = round(sum(float(r.get(money_f, 0))
                                      for r in cands), 2)
                # the figure names the field it summed: a total that does not
                # say which column it came from cannot be checked by anyone
                # else, and a check is the only thing that makes it evidence
                out["sumField"] = money_f
            # count and sum both stay on the result because both are true of
            # the rows; the plan names the one the question asked for, so the
            # answer speaks that one instead of the tool's favourite.
            plan = aggregate_plan(text, t)
            if plan is None:
                return out
            if plan["kind"] == "unsupported":
                return {"status": "abstain", "reason": plan["reason"],
                        "tool": tool, "count": len(cands),
                        "detail": plan["note"]}
            out["aggregate"] = plan["kind"]
            if plan["kind"] == "group":
                out["groupBy"] = plan["field"]
                out["show"] = plan["show"]
                out["groups"] = group_rows(cands, plan["field"], money_f)
            elif plan["kind"] in ("min", "max") and money_f:
                rows = [r for r in cands if r.get(money_f) is not None]
                if rows:
                    pick = (min if plan["kind"] == "min" else max)(
                        rows, key=lambda r: float(r.get(money_f) or 0))
                    out["extreme"] = {"kind": plan["kind"],
                                      "field": money_f,
                                      "value": float(pick.get(money_f) or 0),
                                      "record": pick}
            return out
        if mode in ("ambiguous", "all"):
            if not cands:
                # "cancel the meeting" with an EMPTY archive is not
                # ambiguity - there is nothing on record to be ambiguous
                # about; "several entries match" would be a lie
                return {"status": "abstain", "reason": "nonexistent", "tool": tool}
            names = [self._candidate_label(r)
                     for r in (cands if mode == "ambiguous" else cands[:3])]
            return {"status": "abstain", "reason": "ambiguous", "tool": tool,
                    "candidates": names,
                    "question": "Which one do you mean: %s?" % "; ".join(names)}

        rec = cands[0]
        if action == "delete":
            quoted = self._quoted_absent(text, rec)
            if quoted:
                # a sentence that describes two fields cannot be satisfied by a
                # record holding one of them: "forget that my milk is two
                # litres" describes a fact, and the list row that shares the
                # noun has nothing to do with the amount
                return {"status": "abstain", "reason": "nonexistent", "tool": tool,
                        "note": ("that record holds no %s, so it is not what "
                                 "these words describe; nothing on record has "
                                 "both parts." % quoted)}
            self.pending = {"action": "delete", "tool": tool, "record": rec}
            return {"status": "pending_confirm", "tool": tool, "action": "delete",
                    "record": rec,
                    "echo": "Delete '%s'? say confirm" % rec.get("item",
                            rec.get("title", rec["id"]))}
        if action == "edit":
            self.pending = {"action": "edit", "tool": tool, "record": rec,
                            "changes": changes}
            return {"status": "pending_confirm", "tool": tool, "action": "edit",
                    "record": rec, "changes": changes,
                    "echo": "Edit '%s' -> %s? say confirm"
                            % (rec.get("item", rec.get("title", rec["id"])), changes)}
        return {"status": "abstain", "reason": "no_action", "tool": tool}


if __name__ == "__main__":
    ctl = ToolCtl()
    print(json.dumps(ctl.handle("What do I have on Friday?"), indent=1))
