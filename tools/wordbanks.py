"""Class-level word banks for the ToolCtl mixins.

These were ToolCtl class attributes; as a mixin they keep resolving
through `self.ATTR` in every surface module exactly as before.
"""
import re


class WordbanksMixin:
        NOVEL_FILLER = set("""that this these those it its you your me i we us
        can could would should will just really very oh hey please thanks ok
        okay my our their his her some any buy get need want today tomorrow
        yesterday next week
        down up off out over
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
        very really oh hey
        titled called named saying
        is are was were am be been being""".split())

        NOVEL_ANCHORS = {"to", "for", "on", "in", "at", "from", "onto", "off",
                         "dose", "list",
                         "and", "is", "are", "was", "were", "as", "please"}


        QUANT_WORDS = set("""dozen half kilo kilos pack packs bag bags bottle
        bottles box boxes can cans jar jars loaf loaves bunch bunches carton
        cartons pound pounds lb lbs kg gram grams litre liter litres liters
        slice slices piece pieces cup cups""".split())

        NUMBER_WORDS = set("""zero one two three four five six seven eight nine ten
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




        # ---------- what your own answers settled about a label ----------











        # ---------- phrasing words learned from accepted repairs ----------






        # ---------- the loop's remembering half: a phrasing it already repaired ----
        # A capture row is training data for a cycle that has not run yet. This half
        # pays the same day: once a phrasing has been repaired and the gates accepted
        # the repair, those exact words are answered by replaying it instead of
        # asking the model again. The repair is replayed, never trusted - the answer
        # is recomputed against the store as it stands now, so a lesson that has
        # stopped being true is found false at the moment it is replayed and dropped.

        REPAIR_LIMIT = 200













        # ---------- the organisation layer: phrasing that crosses people ----------
        # These are policy, not data: one person is not an organisation, and one
        # person's five uses are not a group's habit.
        ORG_MIN_USERS = 3
        ORG_MIN_USES = 5
        # forgetting is mandatory: a word nobody has needed for half a year stops
        # excusing a drop, because the language moved on without it
        ORG_EXPIRE_DAYS = 180






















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















        # ---------- the moment check: did a candidate win where you reacted -------
        # Songe's gate asks its own model to judge, because a proxy has no outcome
        # to read. This engine does: the journal row already records whether the
        # proposal was accepted or refused. So the judge here is the record, and
        # the comparison is between two decisions of the same engine rather than
        # between two pieces of prose.
        CHECK_MIN_MOMENTS = 5
        CHECK_MAX_MOMENTS = 24
        CHECK_PER_TEXT = 3








        # ---------- typed extraction (generic across tools) ----------
















        # ---------- resolution ----------




        # ---------- CRUD ----------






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











        # ---------- docs layer: folder -> archive -> consumer QA ----------

        # ---------- plan model ----------



        # how a stored step status reads in prose
        _PLAN_WORD = {"pending": "waiting",
                      "repair": "needs a clearer ask",
                      "confirm": "waiting for your confirm",
                      "done": "done",
                      "skipped": "skipped",
                      "paused": "paused"}




























        # ---------- received files (harness uploads) ----------
        # The harness stages an upload on local disk (a verbatim read-only
        # copy) and hands the model its path. Filing it into the documents
        # tree makes it searchable by the archive model; "save this with
        # the Xs" then moves it where its siblings live.







        # ---------- databases layer: connect a file, ask it questions ----------



        # ---------- research reports: docs first, then research ----------















        # ---------- help/status model (onboarding) ----------




        # ---------- main entry ----------

        # ---------- jobs model: standing orders ----------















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






















        # Where a request stops being a verb phrase and starts being arguments, so
        # that a second request in the same sentence can inherit the first one's
        # verb instead of arriving as a fragment.
        _CLAUSE_HEADS = (" with ", " to ", " on ", " at ", " for ", " in ",
                         " about ", " every ", " from ")
        # A second request that leans on the first one instead of repeating it.
        _ELLIPSIS = ("another ", "a second ", "a third ", "one ", "also ", "then ")
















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
                      "recorded", "mark", "marked", "queue", "queued",
                      "queueing", "queues", "shell", "shelled", "shelling",
                      "out", "bucks", "like", "total", "store", "stored",
                      "storing", "stores"}
