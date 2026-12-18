"""The docs layer: folder -> archive -> consumer QA (ToolCtl mixin)."""
import datetime
import json
import os
import re
import sys

from core_py.shared import BUILTIN_SPECS, _ABSENT, _MODEL_DIR
from tools.xml_bounds import (XmlBudget, XmlLimitError, XmlLimits,
                              iterparse_bounded)
from tools.lexicon import DOC_EXT
from tools.currency_cmd import (RATE_DATE, RATE_SOURCE, _find_currency,
                                convert_amount, rate_text)

try:
    # the house voice lives in the rebar checkout this server imports from;
    # the rotation is per user, seeded by the turn's own words
    from core_py.voice import choose as _voice_choose
except Exception:                                    # pragma: no cover
    # a standalone tools package still answers: same determinism, no
    # rotation against recent turns
    def _voice_choose(lane, options, *context):
        import hashlib
        options = tuple(o for o in options if o)
        if not options:
            return ""
        digest = hashlib.sha256(
            "\x1f".join(str(c) for c in context).encode("utf-8")).digest()
        return options[int.from_bytes(digest[:8], "big") % len(options)]


def _phrase(lane, options, *context):
    """One wording for this fact, in the house voice (docs lane)."""
    return _voice_choose("docs." + lane, options, *context)

HERE = os.path.dirname(os.path.abspath(__file__))
PARENT = os.path.dirname(_MODEL_DIR) if _MODEL_DIR else os.path.dirname(HERE)

DOCS_MAX_FILES = 8000

def _docs_cap():
    # tool_ctl.DOCS_MAX_FILES is the historical patch point (suites set the
    # cap there); read through it so the override reaches this mixin
    tc = sys.modules.get("rebartools.tool_ctl")
    return getattr(tc, "DOCS_MAX_FILES", DOCS_MAX_FILES) if tc else DOCS_MAX_FILES

DOCS_MAX_BYTES = 200 * 1024 * 1024
DOCS_DOC_EXT = DOC_EXT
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

# A received upload asked back by deixis ("read that file", "Read that",
# "what's in that file"): the sentence carries no path, so the newest file
# in the documents inbox is the one meant. The file noun is optional after
# that/this because a harness strips the attachment handle and can leave the
# bare "Read that".
_READ_NOUN = r"(?:file|upload|attachment|document|xml|csv|data)"
_READ_THING = (r"(?:that|this|it)(?:\s+(?:uploaded\s+|received\s+|new\s+)?"
               + _READ_NOUN + r")?")
DOCS_READ_FILE_RE = re.compile(
    r"^\s*(?:please\s+)?(?:"
    r"(?:read|open|show(?:\s+me)?|display|list|summari[sz]e|"
    r"tell\s+me\s+about)\s+"
    + r"(?:" + _READ_THING
    + r"|(?:the|my|your)\s+(?:uploaded\s+|received\s+|new\s+)?"
    + _READ_NOUN + r")"
    + r"|what(?:'s|\s+is)\s+in\s+(?:" + _READ_THING
    + r"|(?:the|my|your)\s+(?:uploaded\s+|received\s+|new\s+)?"
    + _READ_NOUN + r")"
    + r"|what\s+(?:does|did)\s+(?:that|this|it)\s+" + _READ_NOUN
    + r"\s+(?:say|contain|hold)"
    + r")\s*(?:again\s*)?(?:please\s*)?[?.!]*\s*$", re.I)

# The archive holds data files as text too, but only these are parsed back into
# records for a numeric question: an average over prose is not an average.
DOCS_DATA_EXT = (".xml", ".csv", ".json")
DOCS_AVERAGE_RE = re.compile(r"\b(?:average|avg)\b|\bmean\b(?!\s+by\b)", re.I)
# Business questions a received data file can own. They are routed before the
# generic record/database layer, so a connected table never answers a question
# the freshly uploaded file already covers.
_BUSINESS_INTENT_RE = re.compile(
    r"\b(?:average|avg|mean|total|sum|revenue|sales?|quantity|units?|sold|"
    r"orders?|records?|rows?|count|how many|number of|min|max|minimum|"
    r"maximum|cheapest|most expensive|highest|lowest|top|best|"
    r"group(?:ed)? by|per|profit|margin|cost|tax|discount|markup|overdue|"
    r"due\s+date|days\s+late|quarter|year[- ]over[- ]year|yoy|q[1-4]|"
    r"(?:this|last|previous)\s+year)\b"
    r"|\.(?:xml|csv)\b", re.I)
# A spending question about the owner's own ledger is the expenses tool's,
# even while a received data file is loaded: "how much did i spend in total"
# asks about the ledger, not about the orders file. A question that names the
# file or one of its business dimensions (sales, orders, revenue, quantity)
# still belongs to the file, which is what keeps "Average sales?" there.
_LEDGER_SPEND_RE = re.compile(
    r"\b(?:spen[dt]|spending|expenses?|paid)\b", re.I)
_FILE_DIMENSION_RE = re.compile(
    r"\b(?:file|xml|csv|uploaded|received|orders?|sales?|revenue|"
    r"customers?|products?|quantity|units?|invoices?|per currency|"
    r"by currency|order value)\b", re.I)


def _ledger_spend_owns(text):
    """True when the sentence asks about the owner's spending records."""
    return bool(_LEDGER_SPEND_RE.search(text or "")) \
        and not _FILE_DIMENSION_RE.search(text or "")

_MONEY = r"[$€£¥₹₽₩₪₺₴]"
_NUM_VALUE_RE = re.compile(
    r"^\s*(?:[A-Z]{3}\s*)?(?P<s1>[-+])?\s*" + _MONEY + r"?\s*"
    r"(?P<s2>[-+])?\s*(?P<num>\d(?:[\d.,]*\d)?)\s*"
    r"(?P<s3>[-+])?\s*" + _MONEY + r"?\s*(?:[A-Z]{3})?\s*$")

# Routing guard: turns that obviously belong to the code lane or the
# research lane must never be answered from the documents archive. With an
# archive loaded, every utterance reaches _docs_answer through the
# handle_gates gate, so code/research prompts were answered with archive
# prose or "nothing on record". Returning None from _docs_answer/_docs_diagram
# defers to the code/research lanes instead.
_CODE_INTENT_RE = re.compile(
    r"\b(?:python|javascript|typescript|golang|rust|java|c\+\+|ruby|php|"
    r"swift|kotlin|haskell|sql|bash|shell|perl|lua|regex|stack ?trace|"
    r"compiler|debug(?:ging)?|refactor|unit test|codebase|bug|error)\b"
    r"|\b(?:write|create|generate|build|implement|fix|debug|refactor)"
    r"\s+(?:me\s+|us\s+)?(?:a\s+|an\s+|the\s+)?(?:\w+\s+){0,3}?"
    r"(?:code|function|script|program|algorithm|class|method|app|cli|api|"
    r"component|module|sort|filter|parse|compute|convert|validate|merge|"
    r"split|query)\b"
    r"|\b(?:function|script|program|algorithm|code)\b", re.I)
_RESEARCH_INTENT_RE = re.compile(
    r"\b(?:research|investigate|investigation|survey|compare|comparison|"
    r"analys[ey]|analysing|latest|news|trend|statistic|statistics|"
    r"history of|what happened|current events|research papers?|papers?|"
    r"search the web|search online|web search)\b", re.I)
# The language names inside _CODE_INTENT_RE, on their own: naming a language
# is not by itself asking for code (see _docs_non_doc_intent).
_LANG_NAME_RE = re.compile(
    r"\b(?:python|javascript|typescript|golang|rust|java|c\+\+|ruby|php|"
    r"swift|kotlin|haskell|sql|bash|shell|perl|lua|regex)\b", re.I)
_KNOWLEDGE_LEAD_RE = re.compile(
    r"\s*(?:what|why|how|when|where|who|which|whose|does|do|did|is|are|"
    r"was|were|can|could|should|would|explain|describe|tell\s+me)\b", re.I)

# "what does `cat` do" / "what does echo do" / "what is cat": a question about
# one command, where a quoted name counts as the subject. Without this the
# door staff asked WHICH command even though the person named it in quotes.
COMMAND_QUESTION_RE = re.compile(
    # a bare "what is X" is NOT this shape: it is the general definition
    # question the consumer already answers. This is only the command form:
    # "what does X do", "what does X mean", "how does X work", with a quoted
    # or bare single-word name.
    r"^\s*(?:what\s+does|how\s+does)\s+(?:the\s+|a\s+)?[\"'`\u201c]?"
    r"([a-z][\w.-]{0,20})[\"'`\u201d]?\s*"
    r"(?:command\s+)?(?:do|work|mean)\s*\??\s*$", re.I)


# A question asking for code over the archive ("example of a case statement
# in bash", "how do I redirect output to a file", "show me the code in
# sample.py", "what does the manual show for ..."). These match the
# code-lane veto too, but the archive answers them with a real, cited
# code block instead of handing the turn away silent (16/12/2026).
_DOC_CODE_RE = re.compile(
    r"\b(?:example|examples|snippet|snippets|code|sample|syntax)\b"
    r"|\bhow\s+(?:do|can|to|does)\s+(?:i\s+|you\s+|we\s+)?\w+"
    r"|\b(?:show|give|display|print)\s+(?:me\s+|us\s+)?\w*\s*"
    r"(?:code|example|script)\b"
    r"|\bthe\s+(?:bash\s+)?(?:manual|document|archive|docs|notes)\b"
    r"|\b(?:from|in)\s+the\s+(?:bash\s+)?file\b"
    r"|\bin\s+([\w][\w .\-]{0,60}?\.[\w]{1,5})\b", re.I)
# the two shapes that are unambiguously asking to SEE code / a way of
# doing something: for those, no example means an honest refusal; the
# weaker "the manual" shape only wins when the archive really bears on
# the question (span score >= 2), else the prose consumer keeps the turn
_DOC_CODE_STRONG_RE = re.compile(
    r"\b(?:example|examples|snippet|snippets|code|sample|syntax)\b"
    r"|\bhow\s+(?:do|can|to|does)\s+(?:i\s+|you\s+|we\s+)?\w+", re.I)
_DOC_WORD_RE = re.compile(r"[a-z0-9]{3,}")
_DOC_CODE_TOPIC_RE = re.compile(
    r"\b(?:examples?|code|snippets?|syntax|samples?)\s+of\s+"
    r"(?:a\s+|an\s+|the\s+)?([^.?!]{2,60})", re.I)
# A document-locator question ("find the document that talks about the
# warranty") asks WHICH document covers a topic; the prose consumer
# already answers those with the bare filename, so the code path must
# not hijack them just for saying "the document" (regression pinned by
# docs_test "doc question", 16/12/2026).
_DOC_LOCATOR_RE = re.compile(
    r"\b(?:find|which|locate|identify)\b[^.?!]{0,60}?\b(?:document|file|doc)\b"
    r"|\b(?:document|file|doc)\s+that\s+"
    r"(?:talks|discusses|covers|mentions|describes)\b", re.I)
_PRE_RE = re.compile(r"<pre\b[^>]*>(.*?)</pre>", re.S | re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_DOC_CODE_LANG = {".py": "python", ".sh": "bash", ".bash": "bash",
                  ".html": "bash", ".htm": "bash", ".js": "javascript",
                  ".rb": "ruby", ".pl": "perl", ".md": "text",
                  ".txt": "text", ".csv": "text"}


def _docs_non_doc_intent(text):
    """True when the turn clearly belongs to the code or research lane.

    A language NAME alone is not a code request. With Python docs ingested,
    "why are mutable default arguments dangerous in python" is a knowledge
    question the archive can answer, and vetoing it on the word "python"
    made it abstain. An imperative ask ("write a python function") still
    carries a code shape after the language names are set aside, and a turn
    with no question lead ("python sort list") stays with the code lane.
    """
    if not text:
        return False
    low = text.lower()
    if _RESEARCH_INTENT_RE.search(low):
        return True
    if not _CODE_INTENT_RE.search(low):
        return False
    without_langs = _LANG_NAME_RE.sub(" ", low)
    if _CODE_INTENT_RE.search(without_langs):
        return True
    return not _KNOWLEDGE_LEAD_RE.match(low)



JOIN_STOP = set("what which where when why how who whose does did doing is "
                "are was were be been the this that these those a an of for "
                "and or but to in on at by with from about into over under "
                "my your our their his her its i you he she it we they me "
                "him her them us please tell explain describe show list "
                "mean means work works working".split())

from core_py.shared_words import DOCS_NO, DOCS_YES  # noqa: F401  (vocab lives in system/)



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

# the language word may sit between "this" and "code" ("explain this python
# code: ..."), and the snippet is what follows the colon
_DOC_OWN_EXPLAIN_RE = re.compile(
    r"^\s*explain\s+(?:me\s+)?(?:this\s+|the\s+)?"
    r"(?:(?:python|bash|shell|sh|javascript|js|ruby|perl|java|rust|go|"
    r"c|c\+\+)\s+)?"
    r"(?:code|snippet|script|program|function|loop|command)"
    r"\b\s*:?\s*(.*)$", re.I | re.S)
_DOC_OWN_FENCE_RE = re.compile(r"```(\w*)\n(.*?)```", re.S)
_DOC_WANTED_LANG_RE = re.compile(
    r"\b(python|javascript|js|ruby|perl|java|rust|golang|php|swift|kotlin|"
    r"c\+\+|c#|bash|shell|sh)\b", re.I)


def _docs_snippet_lang(snippet, fence_lang=""):
    lang = (fence_lang or "").lower()
    if lang in ("py", "python"):
        return "python"
    if lang in ("sh", "bash", "shell"):
        return "bash"
    if lang:
        return lang
    s = snippet
    if re.search(r"(^|\n)\s*(def\s+\w+\s*\(|class\s+\w+|import\s+\w|"
                 r"from\s+\w+\s+import|print\s*\(|for\s+\w+\s+in\s+range\()",
                 s):
        return "python"
    if re.search(r"(^|\n)\s*#!.*\b(bash|sh)\b|^\s*(echo|ls|cat|grep|cd|"
                 r"mkdir|cp|mv|rm|chmod|for\s+\w+\s+in|case\s+\w+\s+in|"
                 r"if\s+\[|trap\s+)", s, re.M):
        return "bash"
    if "console.log" in s or re.search(r"\b(function\s+\w+\s*\(|const\s+\w+\s*=|"
                                       r"let\s+\w+\s*=|=>)", s):
        return "javascript"
    return "text"


def _docs_explain_lines(snippet, lang):
    out = []
    for line in snippet.splitlines():
        t = line.strip()
        if not t or t.startswith("#") and lang in ("bash", "text"):
            if t.startswith("#") and len(t) > 1:
                out.append("- `%s` — a comment." % t)
            continue
        if re.match(r"for\s+\w+\s+in\s+range\s*\(", t):
            var = re.match(r"for\s+(\w+)", t)
            out.append("- `%s` — loop over `range(...)`, binding `%s` to "
                       "each successive number." % (t, var.group(1) if var else "?"))
        elif re.match(r"for\s+\w+\s+in\b", t):
            out.append("- `%s` — loop over each item in the list that "
                       "follows `in`." % t)
        elif re.match(r"def\s+\w+\s*\(", t):
            # before the generic block branch: a def line ends in ":" too,
            # but "opens a block" is not what a reader needs to hear about
            # a function definition
            out.append("- `%s` — defines a function you can call later." % t)
        elif t.endswith((":", "then", "do")) and re.match(r"(for|if|while|def|case)\b", t):
            out.append("- `%s` — opens a block that runs the indented "
                       "lines beneath it." % t)
        elif re.match(r"(print|echo)\b", t):
            out.append("- `%s` — writes its text to the output." % t)
        elif re.match(r"return\b", t):
            out.append("- `%s` — sends this value back to the caller." % t)
        elif re.match(r"if\b", t):
            out.append("- `%s` — runs the block below only when the "
                       "condition is true." % t)
        elif re.match(r"(case|esac|done|fi|else|elif)\b", t):
            out.append("- `%s` — part of the case/conditional structure." % t)
        elif re.match(r"\w+\s*=", t):
            out.append("- `%s` — stores a value in a variable." % t)
        elif re.match(r"(ls|cat|grep|cd|mkdir|cp|mv|rm|chmod|trap)\b", t):
            out.append("- `%s` — runs that command." % t)
        else:
            out.append("- `%s` — runs as written, in order." % t)
    if not out:
        out.append("- This is the code you shared, quoted above as written.")
    return out


def _docs_own_snippet_explanation(text):
    """`explain this code: <snippet>` (or a fenced block under an explain
    verb): quote the person's own snippet and explain it line by line.

    Returns ("answer", value, [("", "")]) or None. The archive is never
    consulted here: the snippet IS the source, in whatever language it
    is written. This fixes the defect where the manual's Bash example
    answered a Python snippet (16/12/2026).
    """
    if not text:
        return None
    snippet = None
    fence_lang = ""
    m = _DOC_OWN_FENCE_RE.search(text)
    head = text[:m.start()] if m else text
    if m and re.search(r"\bexplain\b", head, re.I):
        fence_lang = m.group(1) or ""
        snippet = m.group(2).strip()
    else:
        m2 = _DOC_OWN_EXPLAIN_RE.match(text)
        if m2:
            tail = (m2.group(1) or "").strip().strip("`").strip()
            # a lone word after "explain this code" is a topic, not a
            # snippet ("explain this code" alone belongs to learn_cmd)
            if tail and (len(tail) >= 4 and
                         (any(c in tail for c in "():;=[]{}<>|&%$#\n")
                          or len(tail.split()) >= 2)):
                snippet = tail
    if not snippet:
        return None
    lang = _docs_snippet_lang(snippet, fence_lang)
    notes = "\n".join(_docs_explain_lines(snippet, lang))
    value = ("Here is the code you shared:\n\n```%s\n%s\n```\n\n"
             "What it does, line by line:\n%s" % (lang, snippet, notes))
    return ("answer", value, [("", "")])


def _number(value):
    """A numeric cell as a float, or None.

    Only a whole value counts: "19.99", "$1,234.50", "USD 18", "-$50.00",
    "(50.00)". An order id ("SO-1001") and a date ("2026-11-02") merely
    contain digits, and averaging them would be arithmetic over the wrong
    thing.
    """
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value or "").strip()
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1].strip()
    m = _NUM_VALUE_RE.match(text)
    if not m:
        return None
    got = _decimal(m.group("num"))
    if got is None:
        return None
    if "-" in ((m.group("s1") or "") + (m.group("s2") or "")
               + (m.group("s3") or "")):
        negative = not negative
    return -got if negative else got


def _decimal(body):
    """A number body as a float, reading the separators by their position.

    With both a comma and a dot the last one is the decimal separator
    ("1,234.50", "1.234,50"); a lone comma with two digits after it is a
    decimal comma ("12,50"), and every other comma groups thousands
    ("1,234").
    """
    if "," in body and "." in body:
        if body.rfind(",") > body.rfind("."):
            body = body.replace(".", "").replace(",", ".")
        else:
            body = body.replace(",", "")
    elif "," in body:
        head, _, tail = body.rpartition(",")
        if head and "," not in head and len(tail) == 2:
            body = head + "." + tail
        else:
            body = body.replace(",", "")
    try:
        return float(body)
    except ValueError:
        return None


def _num(amount):
    """A money figure with thousands separators, two decimals."""
    return "{:,.2f}".format(amount)


def _md_cell(value):
    """One markdown table cell: a pipe or a newline would break the row."""
    return str(value).replace("|", "\\|").replace("\n", " ").strip()


def _month_label(value):
    """The YYYY-MM of a date cell, or the cell as written when it is not ISO.

    Slicing every value to seven characters turned "01/11/2026" into
    "01/11/2", a month nobody can read.
    """
    text = str(value or "").strip()
    m = re.match(r"(\d{4})-(\d{2})", text)
    return "-".join(m.groups()) if m else (text or "(none)")


def _year_month(value):
    """(year, month) from a date cell, or None.

    ISO dates are trusted first, then the unambiguous written forms
    (2026/11/01, 12 Nov 2026, Nov 12, 2026, 20261101). "01/11/2026" stays
    unplaced: it is day-first in one country and month-first in another, so
    a slash date is only read when one number is above 12 and settles it.
    Unplaced rows are counted and said, not silently dropped.
    """
    day = _day_date(value)
    return (day.year, day.month) if day else None


_MONTH_NAMES = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
                "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11,
                "dec": 12}


def _month_number(word):
    """1-12 for a month name or abbreviation, else None."""
    return _MONTH_NAMES.get(str(word or "").strip().lower()[:3])


def _day_date(value):
    """A calendar date from a cell, or None when it is absent or ambiguous.

    One reader for every date the tools see (periods, due dates, "as of"),
    so a date is never placed by one rule in a quarter and another rule in
    an overdue count.
    """
    text = str(value or "").strip()
    if not text:
        return None
    year = month = day = None
    m = re.match(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})", text)
    if m:
        year, month, day = (int(x) for x in m.groups())
    if year is None:
        m = re.match(r"(\d{4})(\d{2})(\d{2})(?!\d)", text)
        if m:
            year, month, day = (int(x) for x in m.groups())
    if year is None:
        m = re.match(r"(\d{1,2})[\s-]+([A-Za-z]{3,9})\.?[\s,-]+(\d{4})",
                     text)
        if m:
            day, month, year = (int(m.group(1)),
                                _month_number(m.group(2)),
                                int(m.group(3)))
    if year is None:
        m = re.match(r"([A-Za-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})", text)
        if m:
            month, day, year = (_month_number(m.group(1)),
                                int(m.group(2)), int(m.group(3)))
    if year is None:
        m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})(?!\d)", text)
        if m:
            a, b, y = (int(x) for x in m.groups())
            # day-first or month-first? only a number above 12 decides it;
            # with both at most 12 the reading would be a guess.
            if a > 12 and b <= 12:
                day, month, year = a, b, y
            elif b > 12 and a <= 12:
                day, month, year = b, a, y
    if month is None or year is None or day is None:
        return None
    try:
        return datetime.date(year, month, day)
    except ValueError:
        return None


_DATE_IN_TEXT = (r"(\d{4}[-/.]\d{1,2}[-/.]\d{1,2}"
                 r"|\d{1,2}[\s-]+[A-Za-z]{3,9}\.?[\s,-]+\d{4}"
                 r"|[A-Za-z]{3,9}\.?\s+\d{1,2},?\s+\d{4})")


def _as_of_date(question):
    """The reference day for an overdue count: "as of <date>", else today."""
    m = re.search(r"\bas\s+of\s+" + _DATE_IN_TEXT, question or "", re.I)
    if m:
        day = _day_date(m.group(1))
        if day:
            return day
    return datetime.date.today()


def _period_label(value, word):
    """The period a date cell falls in: "2026-Q3", "2026" or "2026-07"."""
    ym = _year_month(value)
    if ym is None:
        return None
    year, month = ym
    if word == "year":
        return str(year)
    if word == "quarter":
        return "%d-Q%d" % (year, (month - 1) // 3 + 1)
    return "%d-%02d" % (year, month)


def _sort_request(headers, numeric, question):
    """An explicit sort the owner asked for: ("alpha"|"metric", column)."""
    q = (question or "").lower()
    if re.search(r"\balphabetical(?:ly)?\b", q):
        return "alpha", 0
    m = re.search(r"\bsort(?:ed)?\s+by\s+([a-z][a-z ]{0,24})", q)
    if not m:
        return None
    said = m.group(1).strip()
    for i, h in enumerate(headers):
        hl = str(h).lower()
        if hl and re.search(r"\b%s\b" % re.escape(hl), said):
            return ("metric" if i in numeric else "alpha"), i
    return None


def _ordered_rows(headers, rows, numeric, question="", primary=None):
    """Rows in a meaningful order: the primary metric highest first.

    The owner's complaint was a table "ordered" by currency, where the
    biggest figure could be anywhere. An explicit "sort by X" or
    "alphabetical" wins; a month/date column is chronological; otherwise
    the first numeric column ranks descending, and equal values keep a
    stable tie-break on the remaining text columns (currency first).
    `primary` names the ranking column when a computed one (a converted
    value) is the point of the table rather than the first number.
    """
    numeric = set(numeric)
    text_cols = [i for i in range(len(headers)) if i not in numeric]

    def num(row, i):
        v = _number(row[i])
        return v if v is not None else float("-inf")

    req = _sort_request(headers, numeric, question)
    if req:
        kind, col = req
        if kind == "alpha":
            return sorted(rows, key=lambda r: (str(r[col]).lower(),
                          ) + tuple(str(r[i]).lower() for i in text_cols))
        return sorted(rows, key=lambda r: (-num(r, col),
                      ) + tuple(str(r[i]).lower() for i in text_cols))
    date_col = next((i for i, h in enumerate(headers)
                     if re.search(r"\b(?:month|date|year|day|period)\b",
                                  str(h), re.I)), None)
    if date_col is not None and date_col not in numeric:
        return sorted(rows, key=lambda r: (str(r[date_col]),
                      ) + tuple(-num(r, i) for i in sorted(numeric))
                      + tuple(str(r[i]).lower() for i in text_cols
                              if i != date_col))
    if primary is None:
        primary = next(iter(sorted(numeric)), None)
    if primary is None:
        return sorted(rows, key=lambda r: tuple(str(c).lower() for c in r))
    return sorted(rows, key=lambda r: (-num(r, primary),
                  ) + tuple(str(r[i]).lower() for i in text_cols)
                  + tuple(-num(r, i) for i in sorted(numeric)
                          if i != primary))


def _md_table(headers, rows, numeric=(), question="", preserve=False,
              primary=None):
    """A markdown table; the columns in `numeric` are right-aligned.

    Rows are ordered by their primary metric unless `preserve` says the
    builder already ranked them (a per-currency ranking keeps its blocks).
    """
    if not preserve:
        rows = _ordered_rows(headers, rows, set(numeric), question, primary)
    out = ["| " + " | ".join(_md_cell(h) for h in headers) + " |",
           "|" + "|".join("---:" if i in numeric else "---"
                          for i in range(len(headers))) + "|"]
    for row in rows:
        out.append("| " + " | ".join(_md_cell(c) for c in row) + " |")
    return "\n".join(out)


def _per_currency(rows, currency, amount):
    """{currency: [amount, ...]} for every record the amount is defined on."""
    per = {}
    for row in rows:
        value = amount(row)
        if value is None:
            continue
        per.setdefault(currency(row), []).append(value)
    return per


def _xml_local(tag):
    """A tag or attribute name without its XML namespace."""
    tag = str(tag)
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _xml_row(el):
    """One record's fields: attributes and child tags, nested as parent.child."""
    row = {}
    for key, val in el.attrib.items():
        val = str(val or "").strip()
        if val:
            row[_xml_local(key)] = val
    for ch in el:
        if not isinstance(ch.tag, str):
            continue
        tag = _xml_local(ch.tag)
        if len(ch):
            for g in ch.iter():
                if isinstance(g.tag, str) and (g.text or "").strip():
                    row["%s.%s" % (tag, _xml_local(g.tag))] = g.text.strip()
        else:
            row[tag] = (ch.text or "").strip()
    return row


def _xml_shape(path, limits, budget):
    """One streaming pass: root name, direct-child tag counts, root row.

    Returns (root_tag, order, counts, all_leaf, root_row). The pass clears
    every subtree as soon as it can no longer matter, so a document with a
    huge non-record branch costs one branch, not the whole tree.
    """
    root_tag = ""
    counts, order = {}, []
    root_attrs, child_row = {}, {}
    all_leaf = True
    direct_has_kids = False
    depth = 0
    # keep only the root and the open path: a cleared element left in its
    # parent's child list is still memory, so ended subtrees are detached
    for event, elem in iterparse_bounded(path, limits, budget=budget,
                                        keep=lambda el, d, recs: d <= 1,
                                        prune=lambda el, d: d > 1):
        if event == "start":
            depth += 1
            if depth == 1:
                root_tag = _xml_local(elem.tag)
                root_attrs = dict(elem.attrib)
            elif depth == 2:
                direct_has_kids = False
            elif depth == 3:
                direct_has_kids = True
            continue
        if depth == 2:
            tag = elem.tag
            if tag not in counts:
                counts[tag] = 0
                order.append(tag)
            counts[tag] += 1
            if direct_has_kids or len(elem):
                all_leaf = False
            else:
                child_row[_xml_local(tag)] = (elem.text or "").strip()
        depth -= 1
    root_row = {}
    for key, val in root_attrs.items():
        val = str(val or "").strip()
        if val:
            root_row[_xml_local(key)] = val
    root_row.update(child_row)
    return root_tag, order, counts, all_leaf, root_row


def _xml_rows(path, record_key, limits, budget):
    """Second streaming pass: every <record_key> row, in document order.

    A record's end event fires before its ancestors', but ET's
    root.iter() reported the outer record first: rows are collected with the
    start-order number of their element and sorted at the end.
    """
    pending = []
    open_records = 0
    order = 0
    open_order = []
    # keep a record's subtree while an outer record still needs to flatten
    # it; anything else is detached once its end event has been handled
    for event, elem in iterparse_bounded(
            path, limits, budget=budget,
            keep=lambda el, d, recs: recs > 0 or el.tag == record_key,
            record_tag=record_key,
            prune=lambda el, d: open_records <= 0):
        if event == "start":
            if elem.tag == record_key:
                open_records += 1
                order += 1
                open_order.append(order)
            continue
        if elem.tag == record_key:
            open_records -= 1
            seq = open_order.pop()
            row = _xml_row(elem)
            if row:
                pending.append((seq, row))
    pending.sort(key=lambda item: item[0])
    rows = [row for _seq, row in pending]
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    return rows, fields


def _xml_records(path):
    """-> (root, record_tag, rows, fields) for an XML data file.

    The record element is the most repeated child of the root, so
    <orders><order>...</order>...</orders> reads as eight order rows with the
    child tags as fields. Namespaces are dropped from the names (a document
    under xmlns="..." still holds <order> rows with <unit_price> fields),
    attributes count as fields, and a root whose children are all leaves is
    itself the one record. Raises on malformed XML: the caller reports that
    instead of pretending the file held no records.

    The document is read with bounded streaming (tools/xml_bounds): size,
    depth, element count, entity expansion and elapsed time are capped, and
    non-record subtrees are cleared as they end instead of being kept.
    """
    limits = XmlLimits()
    budget = XmlBudget(limits)
    root_tag, order, counts, all_leaf, root_row = _xml_shape(
        path, limits, budget)
    if not counts:
        return root_tag, "", [], []
    record_key, best = "", 0
    for tag in order:
        if counts[tag] > best:
            best, record_key = counts[tag], tag
    if best <= 1 and all_leaf:
        return (root_tag, root_tag, [root_row] if root_row else [],
                list(root_row))
    rows, fields = _xml_rows(path, record_key, limits, budget)
    return root_tag, _xml_local(record_key), rows, fields


def _xml_summary(name, root, record_tag, rows, fields):
    if not rows:
        return ("%s is an XML document <%s> with no repeated records."
                % (name, root))
    head = ("%s holds %d <%s> record%s under <%s>, with fields: %s."
            % (name, len(rows), record_tag, "" if len(rows) == 1 else "s",
               root, ", ".join(fields)))
    first = rows[0]
    shown = ", ".join("%s=%s" % (k, first[k]) for k in fields
                      if first.get(k))[:400]
    return head + "\nFirst record: " + shown + "."


def _avg_target(question, rows, fields):
    """What "average" refers to in this data file: (label, row -> value).

    An explicitly named field wins. "Average sale" is the average order
    value (quantity x unit_price), not the average price of one unit: a sale
    is the whole order. A bare average over a file with exactly one numeric
    field uses that field.
    """
    q = re.sub(r"[_\-]+", " ", (question or "").lower())
    q = re.sub(r"\b(?:averages|avgs|means)\b", "average", q)
    named = [(f, f.lower().replace("_", " ")) for f in fields]
    hits = [(f, label) for f, label in named
            if label and re.search(r"\b%s\b" % re.escape(label), q)
            # a named column is only a target when it holds numbers: "average
            # per country" names country, and averaging a text column would
            # silently produce nothing
            and any(_number(row.get(f)) is not None for row in rows)]
    if hits:
        f, label = max(hits, key=lambda pair: len(pair[1]))
        return label, lambda row, f=f: _number(row.get(f))

    qty, price, price_is_unit = _value_fields(fields)

    def order_value(row):
        a, b = (_number(row.get(qty)) if qty else None,
                _number(row.get(price)) if price else None)
        if b is None:
            return None
        if price_is_unit and a is not None:
            return a * b
        return b

    if re.search(r"\b(?:sale|sales|order value|revenue|order total|"
                 r"ticket|basket)\b", q):
        if qty and price:
            return "order value (quantity x unit_price)", order_value
        if price:
            return "unit price", lambda row: _number(row.get(price))
    if re.search(r"\b(?:price|cost|rate|unit)\b", q) and price:
        return "unit price", lambda row: _number(row.get(price))
    if re.search(r"\b(?:quantity|units|items)\b", q) and qty:
        return "quantity", lambda row: _number(row.get(qty))
    # a bare "average?" with nothing else named: the order value is the one
    # figure the file can give without inventing a subject
    filler = {"what", "which", "is", "are", "was", "were", "the", "a", "an",
              "of", "in", "from", "for", "on", "at", "to", "me", "my",
              "average", "mean", "avg", "value", "values", "number",
              "record", "records", "data", "file", "files", "order",
              "orders", "please", "over", "all", "per"}
    rest = [w for w in re.findall(r"[a-z0-9]+", q) if w not in filler]
    if qty and price and not rest:
        return "order value (quantity x unit_price)", order_value
    numeric = [f for f in fields
               if any(_number(row.get(f)) is not None for row in rows)]
    # an id is a number, not a measure: "average per country" over
    # id, amount, country means the amount, not a refusal between two
    if len(numeric) > 1:
        measures = [f for f in numeric
                    if f.lower() not in ("id", "rowid", "index")
                    and not f.lower().endswith("_id")]
        if measures:
            numeric = measures
    # A question that names a subject this file has no number for is a
    # refusal, not an invitation to average whichever column is numeric:
    # "average sales" over a file with only quantity is not average quantity.
    if len(numeric) == 1 and (
            not rest or all(
                w in " ".join(fields).lower()
                for w in rest)):
        return (numeric[0].replace("_", " "),
                lambda row, f=numeric[0]: _number(row.get(f)))
    return None


def _average_table(rows, fields, question, dims=None):
    """The average as a table, or None when the question names no field this
    file can average.

    Currencies stay apart. A named dimension the file holds ("average sales
    by region") splits each currency's average by that dimension instead of
    answering a per-currency average the question did not ask for.
    """
    target = _avg_target(question, rows, fields)
    if target is None:
        return None
    label, value_of = target
    extra = [(w, f) for w, f in (dims or [])
             if f and w not in ("currency", "curr")]
    label_of = [_dim_label_of(w, f) for w, f in extra]
    currency_field = next((f for f in fields
                           if f.lower() in ("currency", "curr")), None)
    groups = {}
    for row in rows:
        value = value_of(row)
        if value is None:
            continue
        cur = ((row.get(currency_field) or "").strip().upper()
               if currency_field else "")
        key = (cur,) + tuple(fn(row) for fn in label_of)
        groups.setdefault(key, []).append(value)
    if not groups:
        return None
    note = "Averaged: %s, the mean of the per-record values." % label
    currencies = {key[0] for key in groups}
    if len(currencies) > 1:
        note += (" Currencies are reported separately and never added "
                 "together, so there is no single combined average.")
    elif next(iter(currencies)):
        note += " All records are in %s." % next(iter(currencies))
    if extra:
        note += (" Grouped by %s; the average is per group."
                 % " and ".join(w for w, _f in extra))
    avg_col = 1 + len(extra)
    return {"title": "Average %s" % label,
            "headers": (["Currency"] + [w.title() for w, _f in extra]
                        + ["Average %s" % label, "Orders"]),
            "rows": [[key[0] or "(none)"] + list(key[1:])
                     + [_num(sum(vals) / len(vals)), len(vals)]
                     for key, vals in sorted(groups.items())],
            "numeric": (avg_col, avg_col + 1), "note": note}


def _csv_records(path):
    """-> (stem, "row", rows, fields, issues) for a CSV data file.

    The encoding strips a UTF-8 BOM (Excel writes one, and it would otherwise
    become part of the first column's name), and the delimiter is sniffed from
    the header so a semicolon- or tab-separated export reads as columns
    instead of one long name. Ragged rows are counted and reported: the
    extra values are dropped by the reader, and saying so is the difference
    between a total over the file and a total over part of it.
    """
    import csv
    with open(path, newline="", encoding="utf-8-sig", errors="replace") as fh:
        sample = fh.read(4096)
        fh.seek(0)
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
            # Only the delimiter is taken from the sniff: a header line rarely
            # carries quoted cells, so the sniffer cannot judge quoting and
            # would otherwise leave the outer quotes inside the values.
            reader = csv.DictReader(fh, delimiter=dialect.delimiter)
        except csv.Error:
            reader = csv.DictReader(fh)
        # read the header while the file is open: after the with block an
        # unread empty file would raise "I/O operation on closed file"
        header = list(reader.fieldnames or [])
        rows, short, long = [], 0, 0
        for raw in reader:
            row = {}
            if None in raw:
                long += 1
            if any(v is None for k, v in raw.items() if k is not None):
                short += 1
            for k, v in raw.items():
                if k is None:
                    continue
                row[str(k).strip()] = ("" if v is None else str(v)).strip()
            if row:
                rows.append(row)
    # the header is a field even when no record follows it: an empty table
    # still has columns, and an export of it should say which
    fields = []
    for key in header:
        key = str(key or "").strip()
        if key and key not in fields:
            fields.append(key)
    for row in rows:
        for key in row:
            if key and key not in fields:
                fields.append(key)
    stem = os.path.splitext(os.path.basename(path))[0]
    issues = []
    if long:
        issues.append("%d row%s had more values than the header, so the "
                      "extra values were dropped."
                      % (long, "" if long == 1 else "s"))
    if short:
        issues.append("%d row%s had fewer values than the header, so the "
                      "missing cells are empty."
                      % (short, "" if short == 1 else "s"))
    dupes = [h for h in dict.fromkeys(header)
             if header.count(h) > 1]
    if dupes:
        issues.append("The header repeats %s; only the last column of each "
                      "name is kept." % ", ".join(dupes))
    return stem, "row", rows, fields, issues


def _data_records(path):
    """Records from an uploaded data file: XML, CSV, JSON or a text table.

    -> (stem, record_tag, rows, fields, issues); issues are the parse
    problems worth saying out loud (ragged CSV rows), never silently lost.
    """
    ext = os.path.splitext(path)[1].lower()
    if ext == ".csv":
        return _csv_records(path)
    if ext == ".json":
        return _json_records(path)
    if ext in _TEXT_DATA_EXT:
        return _text_records(path)
    root, record_tag, rows, fields = _xml_records(path)
    return root, record_tag, rows, fields, []


_TEXT_DATA_EXT = (".txt", ".md", ".markdown")


def _md_row(line):
    """The cells of one Markdown table line, unescaping \\| inside a cell."""
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [c.replace("\\|", "|").strip()
            for c in re.split(r"(?<!\\)\|", line)]


def _md_table_records(text):
    """(header, rows) of the largest Markdown pipe table, or None."""
    lines = text.splitlines()
    best = None
    i = 0
    while i + 1 < len(lines):
        head, rule = lines[i].strip(), lines[i + 1].strip()
        if "|" in head and re.match(r"^\|?\s*:?-{2,}", rule):
            header = _md_row(head)
            body, j = [], i + 2
            while j < len(lines):
                line = lines[j].strip()
                if not line or "|" not in line:
                    break
                cells = _md_row(line)
                cells += [""] * (len(header) - len(cells))
                body.append(dict(zip(header, cells[:len(header)])))
                j += 1
            if body and (best is None or len(body) > len(best[1])):
                best = (header, body)
            i = j
        else:
            i += 1
    return best


_KV_LINE_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9 _/.-]{0,40}?)\s*:\s*(.+?)\s*$")


def _kv_records(text, stem):
    """Records from "Label: value" blocks (a plain-text invoice), or None.

    A block separated by blank lines is one record: a single invoice is one
    record, and a file of invoices separated by blank lines is many. Two
    labelled lines are the floor for a record, so ordinary prose with one
    colon is not read as data.
    """
    rows = []
    for block in re.split(r"\n\s*\n", text.strip()):
        row = {}
        for line in block.splitlines():
            m = _KV_LINE_RE.match(line)
            if not m:
                continue
            key = m.group(1).strip().lower().replace(" ", "_")
            row.setdefault(key, m.group(2))
        # a figure somewhere is what makes labelled lines data rather than
        # prose that happens to use a colon
        if len(row) >= 2 and any(re.search(r"\d", v) for v in row.values()):
            rows.append(row)
    if not rows:
        return None
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    return stem, "record", rows, fields, []


def _text_records(path):
    """Records from a .txt/.md file that holds a table or labelled figures.

    Markdown is tried as a pipe table first, then as labelled figures. A
    .txt file is a delimited table when its first line looks like a header,
    else labelled figures. Raises ValueError when the text is prose, so the
    caller can fall back to reading it as a document instead of pretending
    it is data.
    """
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        text = fh.read()
    stem = os.path.splitext(os.path.basename(path))[0]
    ext = os.path.splitext(path)[1].lower()
    if ext in (".md", ".markdown"):
        table = _md_table_records(text)
        if table:
            header, rows = table
            return stem, "row", rows, header, []
        got = _kv_records(text, stem)
        if got:
            return got
        raise ValueError("holds no Markdown table or labelled figures")
    lines = [line for line in text.splitlines() if line.strip()]
    first = lines[0] if lines else ""
    delim = next((d for d in ",;\t|" if first.count(d)), "")
    if delim:
        # a header and its rows must agree on the column count: prose with
        # one comma in its first line is not a table. The header must also
        # name every column once: "Dear Acme," followed by one prose line
        # splits into the same two cells as a real table, and the empty
        # second header is what tells the two apart.
        import csv
        probe = list(csv.reader(lines[:5], delimiter=delim))
        widths = {len(row) for row in probe if row}
        header = probe[0] if probe else []
        labels = [cell.strip().lower() for cell in header]
        if (len(probe) >= 2 and len(widths) == 1
                and next(iter(widths)) >= 2
                and all(labels)
                and len(set(labels)) == len(labels)):
            return _csv_records(path)
    got = _kv_records(text, stem)
    if got:
        return got
    raise ValueError("holds no delimited table or labelled figures")


def _is_data_file(path):
    """Whether a file can be read as records (text only when it holds data)."""
    ext = os.path.splitext(path)[1].lower()
    if ext in DOCS_DATA_EXT:
        return True
    if ext not in _TEXT_DATA_EXT or not os.path.isfile(path):
        return False
    try:
        _text_records(path)
        return True
    except Exception:
        return False


def _json_records(path):
    """-> (stem, "record", rows, fields) for a JSON data file.

    A top-level list of objects is the record set; an object holding one
    list ({"orders": [...]}) uses that list, so an API export reads as
    records instead of one wide row. A nested object or list stays in its
    cell as compact JSON rather than being dropped.
    """
    import json
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        obj = json.load(fh)
    if isinstance(obj, list):
        items = obj
    elif isinstance(obj, dict):
        lists = [v for v in obj.values() if isinstance(v, list)]
        items = max(lists, key=len) if lists else [obj]
    else:
        items = [obj]
    rows = []
    for item in items:
        if isinstance(item, dict):
            row = {}
            for key, value in item.items():
                if isinstance(value, (dict, list)):
                    value = json.dumps(value, ensure_ascii=False,
                                       separators=(",", ":"))
                row[str(key)] = "" if value is None else str(value)
            rows.append(row)
        else:
            rows.append({"value": "" if item is None else str(item)})
    fields = []
    for row in rows:
        for key in row:
            if key not in fields:
                fields.append(key)
    return (os.path.splitext(os.path.basename(path))[0], "record", rows,
            fields, [])


def _field_name(fields, *names):
    """The first field whose underscored/dashed name is one of names."""
    wanted = {n.lower().replace("_", " ") for n in names}
    for f in fields:
        if f.lower().replace("_", " ").strip() in wanted:
            return f
    return None


def _value_fields(fields):
    """-> (quantity, price, price_is_per_unit) for a data file.

    A per-unit price and a line amount are different figures: with both
    columns present, multiplying quantity by the line amount counts the
    money twice ("2 x 500" for a 500 line), so unit_price wins and amount is
    only read as the line total it is. An explicit price column outranks a
    bare "amount", which an export often uses for the whole line.
    """
    qty = _field_name(fields, "quantity", "qty", "units", "count")
    unit = _field_name(fields, "unit_price", "unit price", "price", "cost")
    if unit:
        return qty, unit, True
    line = _field_name(fields, "amount", "line_total", "line total",
                       "total", "extended_price", "extended price")
    if line:
        return qty, line, False
    return qty, None, True


def _rate_or_amount(values):
    """How to read a discount/tax column: "rate" or "amount".

    A column whose every value is at most 1 is a rate (0.05 = 5%); a column
    with a value above 1 is money (a 5.00 tax on a small order). The whole
    column is judged at once so a single 0.5 rate cannot flip the reading of
    a column that is otherwise money.
    """
    if not values:
        return None
    return "rate" if all(abs(v) <= 1 for v in values) else "amount"


_DATE_FIELD_NAMES = ("ordered_at", "order_date", "invoice_date",
                     "created_at", "date", "period", "day")
_GROUP_DIM_WORDS = {"customer", "client", "product", "item", "month",
                    "quarter", "year", "region", "country", "category",
                    "currency", "seller", "salesperson", "rep", "channel",
                    "segment", "status", "city", "state", "department",
                    "employee", "supplier", "vendor", "source"}

# "average price per item" names the unit one average is measured over;
# "average sales by item" (or "per region") asks for a breakdown. These
# words after "per" are read the first way unless a "by" says otherwise.
_AVERAGE_UNIT_WORDS = {"item", "items", "unit", "units", "order", "orders",
                       "record", "records", "row", "rows", "line", "lines",
                       "transaction", "transactions", "invoice", "invoices",
                       "entry", "entries"}


def _dim_field(fields, word):
    """The column a group-by word names, or None.

    A time word ("month", "quarter", "year") is the date column; the
    customer/product/currency roles keep their synonyms; anything else is
    matched against the file's own field names, so "by region" works on a
    file that has a region column.
    """
    word = (word or "").strip().lower()
    if not word:
        return None
    if word in ("month", "quarter", "year", "period", "date", "day"):
        return _field_name(fields, *_DATE_FIELD_NAMES)
    if word in ("customer", "client", "buyer"):
        return _field_name(fields, "customer", "client", "buyer")
    if word in ("product", "item"):
        return _field_name(fields, "product", "item", "sku")
    if word in ("currency", "curr"):
        return _field_name(fields, "currency", "curr")
    return _field_name(fields, word)


_GROUP_WORD_RE = (
    r"\b(?:by|per|for\s+each|group(?:ed)?\s+by)\s+"
    r"([a-z][a-z_ ]{0,24}?)"
    r"(?=\?|$|[,;]|\s+and\s+|\s+in\s+|\s+for\s+|\s+as\s+|\s+with\s+)")


def _group_words(question):
    """Every dimension word in "by X and Y" / "per X", in the order asked.

    One "by" used to be all a question could name, so "revenue by region and
    product" quietly answered only the first half. Each word is kept once.
    """
    q = question or ""
    words = []
    for m in re.finditer(_GROUP_WORD_RE, q):
        word = re.split(r"\s+", m.group(1).strip())[0]
        if word and word not in words:
            words.append(word)
        # one "by" can govern a list: "by region and product", "by region,
        # product". The extra words are only used when the data has them.
        rest = q[m.end():]
        while True:
            more = re.match(r"^\s*(?:,\s*|\s+and\s+)"
                            r"([a-z][a-z_]{1,20})\b", rest)
            if not more:
                break
            word = more.group(1)
            if word not in words:
                words.append(word)
            rest = rest[more.end():]
    return words


def _group_word(question):
    """The first dimension word in "by X" / "per X" / "for each X", or None."""
    words = _group_words(question)
    return words[0] if words else None


def _dim_label_of(word, field):
    """row -> the cell for one grouping dimension (periods read as periods)."""
    if word in ("month", "quarter", "year", "period", "date", "day"):
        return lambda row, d=field, w=word: (
            _period_label(row.get(d), w) or _month_label(row.get(d)))
    return lambda row, d=field: (row.get(d) or "(none)").strip()


def _record_noun(record_tag, n):
    kind = record_tag or "record"
    base = "record" if kind in ("", "record", "row") else "%s record" % kind
    return base if n == 1 else base + "s"


def _record_line(row, fields, limit=10):
    return ", ".join("%s=%s" % (f, row[f]) for f in fields
                     if row.get(f))[:600]


def _data_summary(name, record_tag, rows, fields):
    if not rows:
        return "%s holds no records." % name
    return ("%s holds %d %s with fields: %s.\nFirst record: %s"
            % (name, len(rows), _record_noun(record_tag, len(rows)),
               ", ".join(fields), _record_line(rows[0], fields, 6)))


def _join_candidates(data):
    """File pairs that can be joined, as (label, path, tag, rows, fields).

    A lookup file enriches a fact file on a shared key column (orders get
    their customer's region). The lookup side must be unique on the key -
    joining customers to a multi-order file would keep one arbitrary order
    per customer and quietly change every total - and the pair must bring
    at least one new column. The caller still has to get an answer from the
    merged records; a join that answers nothing is discarded.
    """
    out = []
    for i, (f, tag, rows, fields, _issues) in enumerate(data):
        for j, (g, _tag2, rows2, fields2, _issues2) in enumerate(data):
            if i == j or not rows or not rows2:
                continue
            lower2 = {x.lower(): x for x in fields2}
            shared = [x for x in fields if x.lower() in lower2]
            if not shared:
                continue
            key = next((x for x in shared if x.lower() in (
                "customer", "client", "account", "email", "id", "order_id",
                "product", "sku", "region")), shared[0])
            other_key = lower2[key.lower()]
            have = {x.lower() for x in fields}
            extra = [y for y in fields2 if y.lower() not in have]
            if not extra:
                continue
            lookup, unique = {}, True
            for r in rows2:
                k = str(r.get(other_key, "")).strip().lower()
                if not k:
                    continue
                if k in lookup:
                    unique = False
                    break
                lookup[k] = r
            if not unique or not lookup:
                continue
            merged, matched = [], 0
            for r in rows:
                m = dict(r)
                o = lookup.get(str(r.get(key, "")).strip().lower())
                if o:
                    matched += 1
                    for y in extra:
                        m[y] = o.get(y, "")
                merged.append(m)
            if not matched:
                continue
            label = "%s + %s" % (os.path.basename(f), os.path.basename(g))
            out.append((len(rows), label, f, tag, merged,
                        list(fields) + extra))
    # the fact table is the file with the rows to enrich
    out.sort(key=lambda c: -c[0])
    return [(label, f, tag, rows, fields)
            for _n, label, f, tag, rows, fields in out]


def _ranked_table(rows, dim, currency, amount, limit):
    """Top entities by order value, ranked inside each currency."""
    per_cur = {}
    for row in rows:
        value = amount(row)
        if value is None:
            continue
        key = (row.get(dim) or "(none)").strip()
        per_cur.setdefault(currency(row), {}).setdefault(key, []).append(value)
    body = []
    for cur in sorted(per_cur):
        ranked = sorted(per_cur[cur].items(),
                        key=lambda kv: -sum(kv[1]))
        for key, values in ranked[:limit]:
            body.append([cur or "(none)", key, _num(sum(values)),
                         len(values)])
    if not body:
        return None
    return {"title": "Top %s by order value" % dim,
            "headers": ["Currency", dim.title(), "Order value", "Orders"],
            "rows": body, "numeric": (2, 3)}


def _grouped_table(rows, dim_label, label_of, currency, amount):
    """Totals per entity, kept inside each currency."""
    groups = {}
    for row in rows:
        value = amount(row)
        if value is None:
            continue
        key = label_of(row)
        groups.setdefault(key, {}).setdefault(currency(row), []).append(value)
    body = []
    for key in sorted(groups):
        for cur in sorted(groups[key]):
            vals = groups[key][cur]
            body.append([cur or "(none)", key, _num(sum(vals)), len(vals)])
    if not body:
        return None
    return {"title": "Totals by %s" % dim_label,
            "headers": ["Currency", dim_label.title(),
                        "Total order value", "Orders"],
            "rows": body, "numeric": (2, 3)}


def _grouped_table_multi(rows, dims, currency, amount):
    """Totals per combination of dimensions, kept inside each currency.

    `dims` is [(word, row -> label)] so "revenue by region and product" is one
    table with both columns: a two-key group, not two answers where only the
    first key was honoured.
    """
    groups = {}
    for row in rows:
        value = amount(row)
        if value is None:
            continue
        key = tuple(label_of(row) for _word, label_of in dims)
        groups.setdefault(key, {}).setdefault(currency(row), []).append(value)
    body = []
    for key in sorted(groups):
        for cur in sorted(groups[key]):
            vals = groups[key][cur]
            body.append([cur or "(none)"] + list(key)
                        + [_num(sum(vals)), len(vals)])
    if not body:
        return None
    return {"title": "Totals by %s" % " and ".join(w for w, _f in dims),
            "headers": (["Currency"] + [w.title() for w, _f in dims]
                        + ["Total order value", "Orders"]),
            "rows": body, "numeric": (len(dims) + 1, len(dims) + 2)}


_METRIC_WORDS = ("profit", "margin", "cost", "tax", "discount", "markup")


def _missing_amount(qn, qty, price):
    """The money columns a question names but the records do not hold."""
    absent = []
    if re.search(r"\b(?:sales?|revenue|turnover|order\s+value|price|amount)\b",
                 qn) and price is None:
        absent.append("unit_price")
    if re.search(r"\b(?:quantity|units)\b", qn) and qty is None:
        absent.append("quantity")
    return absent


def _missing_amount_text(absent, fields, verb):
    return ("This data has no %s field, so I can't %s %s from it. It holds: "
            "%s. I won't guess a figure or ask another tool for one."
            % (" or ".join(absent), verb, " or ".join(absent),
               ", ".join(fields)))


# "Where did you get that", "cite the source", "which file": the owner asked
# for the provenance, so it is shown only then. A business answer is normally
# about its figures, not about the file they were read from.
_CITE_ASK_RE = re.compile(
    r"\b(?:where\s+did\s+(?:you|that|this|it)\s+(?:get|come\s+from)|"
    r"cite|citation|cited|(?:the|a|its|your)\s+sources?|"
    r"which\s+file|what\s+file|from\s+which|"
    r"show\s+(?:me\s+)?(?:the\s+)?sources?)\b", re.I)


def _cite_line(name, total, noun):
    # the source name, the record count and the noun are the fact and never
    # vary; only the frame that introduces them does
    return _phrase("cite",
                   ("Source: %s (%d %s).",
                    "From %s (%d %s).",
                    "Read in %s (%d %s)."),
                   name, total, noun) % (name, total, noun)


def _units_text(units, total, noun, question=""):
    return _phrase("units",
                   ("{u:g} units across {n} {noun}.",
                    "{n} {noun} hold {u:g} units in all.",
                    "{u:g} units in the {n} {noun} on file."),
                   question).format(u=units, n=total, noun=noun)


def _block_text(block, name="", total=0, noun="", cite=False):
    """A computed table, its short definition note, and the source only
    when the question asked for it."""
    text = _md_table(block["headers"], block["rows"],
                     block.get("numeric") or (),
                     question=block.get("question", ""),
                     preserve=block.get("order") == "preserve",
                     primary=block.get("primary"))
    if block.get("note"):
        text += "\n\n" + block["note"]
    if cite and name:
        text += "\n\n" + _cite_line(name, total, noun)
    return text


def _most_sold_table(rows, product_field, currency, quantity, amount,
                     limit=3):
    """Top products by units sold, ranked inside each currency."""
    per = {}
    for row in rows:
        units = _number(row.get(quantity)) if quantity else None
        if units is None:
            continue
        cur = currency(row)
        prod = (row.get(product_field) or "(none)").strip()
        slot = per.setdefault(cur, {}).setdefault(prod, [0.0, 0.0, 0])
        slot[0] += units
        slot[1] += amount(row) or 0.0
        slot[2] += 1
    body = []
    for cur in sorted(per, key=lambda c: (-sum(v[0] for v in per[c].values()),
                                         c)):
        ranked = sorted(per[cur].items(),
                        key=lambda kv: (-kv[1][0], -kv[1][1], kv[0]))
        for prod, (units, value, _n) in ranked[:limit]:
            body.append([cur or "(none)", prod, "%g" % units, _num(value)])
    if not body:
        return None
    return {"title": "Most sold product per currency",
            "headers": ["Currency", "Product", "Units sold", "Order value"],
            "rows": body, "numeric": (2, 3), "order": "preserve",
            "note": ("Ranked by units sold within each currency (highest "
                     "first); ties go to the higher order value, then the "
                     "product name. Currencies are never added together.")}


_CONVERT_CUE_RE = re.compile(
    r"\b(?:in|to|into|converted\s+to|as)\s+"
    r"([A-Za-z$\u20ac\u00a3\u00a5\u20b9\u20a9\u20ba\u20bd]{1,12}"
    r"(?:\s+[A-Za-z]+){0,2})", re.I)


def _conversion_target(question):
    """The currency a business answer should be converted to, or None.

    The phrase after the cue is read by the same currency vocabulary as the
    conversion tool, so a symbol ("in $") and a multi-word name ("in
    Uruguay pesos") mean the same thing here as there.
    """
    for m in _CONVERT_CUE_RE.finditer(question or ""):
        code = _find_currency(m.group(1))
        if code:
            return code
    return None


def _converted_block(block, target, col=1):
    """Add converted-value and rate columns, keeping the original figures.

    A row whose currency has no bundled rate says so instead of borrowing
    another row's rate; the original amount is never silently replaced.
    """
    if not target:
        return block
    headers = list(block["headers"]) + ["In %s" % target, "Rate"]
    rows = []
    no_rate = []
    for raw in block["rows"]:
        row = list(raw)
        label = str(row[0] or "").strip()
        cur = _find_currency(label) or label.upper()
        amount = _number(row[col]) if col < len(row) else None
        if not cur or cur == "(NONE)":
            rows.append(row + ["no currency on record", "-"])
            continue
        got = (convert_amount(amount, cur, target)
               if amount is not None else None)
        if got is None:
            no_rate.append(cur)
            rows.append(row + ["no rate for %s" % cur, "-"])
        else:
            rows.append(row + [_num(got[0]),
                               rate_text(cur, target, got[1])])
    block = dict(block)
    block["headers"] = headers
    block["rows"] = rows
    block["numeric"] = (tuple(block.get("numeric") or ())
                        + (len(headers) - 2,))
    # the converted value is what the owner asked to see, so it ranks the
    # table; a month/date table still stays chronological (the order rule
    # checks the date column first)
    block["primary"] = len(headers) - 2
    note = ("Converted at the rate shown in each row; the original amounts "
            "stay in their own currency. Rates: %s, dated %s."
            % (RATE_SOURCE, RATE_DATE))
    if no_rate:
        note += (" No bundled rate for %s, so those rows are marked and left "
                 "unconverted." % ", ".join(sorted(set(no_rate))))
    # a total converted to one currency IS a combined figure: the "never
    # added together" warning would contradict the request it just served
    old = (block.get("note") or "").replace(
        " Currencies are grouped and never added together.", "")
    if (not no_rate
            and str(block.get("title") or "").lower().startswith("total")):
        converted = [_number(row[-2]) for row in rows]
        if rows and all(v is not None for v in converted):
            note += (" Total in %s: %s (the converted rows summed)."
                     % (target, _num(sum(converted))))
    block["note"] = ((old + " ") if old else "") + note
    return block


def _business_block(name, record_tag, rows, fields, question):
    """One cited business paragraph for a data file, or None.

    Every figure is computed from the parsed records with plain arithmetic;
    money is never added across currencies. A metric the file does not hold
    is refused by name instead of being guessed or sent to another tool.
    """
    if not rows:
        return None
    q = question or ""
    qn = re.sub(r"[_\-]+", " ", q.lower())
    total = len(rows)
    noun = _record_noun(record_tag, total)
    cite = bool(_CITE_ASK_RE.search(q))
    qty, price, price_is_unit = _value_fields(fields)
    cur = _field_name(fields, "currency", "curr")
    oid = _field_name(fields, "order_id", "order id", "invoice_id",
                      "invoice id", "id", "number", "ref", "reference")
    cust = _field_name(fields, "customer", "client", "buyer")
    prod = _field_name(fields, "product", "item", "sku")
    when = _field_name(fields, "ordered_at", "order_date", "date",
                       "created_at")
    tax = _field_name(fields, "tax", "vat", "gst")
    disc = _field_name(fields, "discount", "disc", "rebate")
    cost = _field_name(fields, "cost", "unit_cost", "unit cost", "cogs")
    due = _field_name(fields, "due_date", "due date", "due",
                      "payment_due", "payment due")

    def currency(row):
        return (row.get(cur) or "").strip().upper() if cur else ""

    def amount(row):
        a = _number(row.get(qty)) if qty else None
        b = _number(row.get(price)) if price else None
        if b is None:
            return None
        if price_is_unit and a is not None:
            return a * b
        return b

    def column_values(field):
        return [v for v in (_number(row.get(field)) for row in rows)
                if v is not None]

    tax_mode = _rate_or_amount(column_values(tax)) if tax else None
    disc_mode = _rate_or_amount(column_values(disc)) if disc else None
    names_tax = bool(re.search(r"\b(?:tax|vat|gst)\b", qn))
    names_disc = bool(re.search(r"\b(?:discount|disc|rebate)\b", qn))
    names_net = bool(re.search(r"\b(?:net|after|payable|due|grand\s+total)\b",
                               qn))
    names_profit = bool(re.search(r"\b(?:margin|profit)\b", qn))
    include_disc = bool(disc) and (names_disc or names_net)
    include_tax = bool(tax) and (names_tax or names_net)

    def discount_of(row, gross):
        value = _number(row.get(disc)) if disc else None
        if value is None:
            return 0.0
        return gross * value if disc_mode == "rate" else value

    def tax_of(row, base):
        value = _number(row.get(tax)) if tax else None
        if value is None:
            return 0.0
        return base * value if tax_mode == "rate" else value

    target = _conversion_target(q)   # "average sales in USD", or None

    def show(block):
        """An answer: its text, the refusal flag, and the table it built."""
        block["question"] = q
        if block.get("order") != "preserve":
            # the rows are ordered once, here, so the table the owner reads
            # and the table "export that" writes are the same order
            block["rows"] = _ordered_rows(
                block["headers"], block["rows"],
                set(block.get("numeric") or ()), question=q,
                primary=block.get("primary"))
        return _block_text(block, name, total, noun, cite), False, block

    def refuse(text):
        """A named refusal: honest, but another file may still answer."""
        return text, True, None

    # 0. a record named by its id is that record, not an aggregate
    if oid:
        lowq = q.lower()
        hits = []
        for row in rows:
            ident = str(row.get(oid) or "").strip()
            # whole-token match: "SO-100" must not claim the SO-1001 record
            if ident and re.search(r"(?<![\w-])%s(?![\w-])"
                                   % re.escape(ident.lower()), lowq):
                hits.append((ident, row))
        if hits:
            ident, row = hits[0]
            line = _phrase("one-record",
                           ("Record %s%s:\n%s",
                            "The %s row%s:\n%s",
                            "Here is %s%s:\n%s"),
                           ident, oid, len(hits)) % (
                ident, "" if len(hits) == 1
                else " (first of %d with that id)" % len(hits),
                _record_line(row, fields))
            if cite:
                line += "\n\n" + _cite_line(name, total, noun)
            return line, False, None

    # 1. a metric the file does not hold: refuse by name, never guess
    missing = [m for m in _METRIC_WORDS
               if re.search(r"\b%s\b" % m, qn)
               and _field_name(fields, m) is None
               # a margin is computed from cost when the file holds one
               and not (m in ("margin", "profit") and cost)]
    if missing:
        text = ("This data has no %s field, so I can't compute %s from it. "
                "It holds: %s. I won't guess a figure or ask another tool "
                "for one." % (", ".join(missing), " or ".join(missing),
                               ", ".join(fields)))
        if cite:
            text += "\n\n" + _cite_line(name, total, noun)
        return refuse(text)

    # 1.5 a dimension the question splits by: refuse by name when the data
    #     has no such column, instead of silently answering a different
    #     question (a "by month" total without dates is not a monthly total)
    dim_words = _group_words(qn)
    dim_pairs = [(w, _dim_field(fields, w)) for w in dim_words]
    dims = [(w, f) for w, f in dim_pairs if f]
    missing_dims = [w for w, f in dim_pairs
                    if w in _GROUP_DIM_WORDS and f is None]
    # an average that the file can actually compute still answers: the
    # average table is per currency, so "average sales per country" over a
    # file without countries is the currency average, not a dead end
    if (missing_dims
            and not (DOCS_AVERAGE_RE.search(q)
                     and _avg_target(q, rows, fields) is not None)):
        text = ("This data has no %s column to group by, so I can't "
                "answer that as asked. It holds: %s."
                % (missing_dims[0], ", ".join(fields)))
        if cite:
            text += "\n\n" + _cite_line(name, total, noun)
        return refuse(text)

    # 2. average: the per-currency paragraph, with its count and definition
    if DOCS_AVERAGE_RE.search(q):
        avg_dims = []
        for word, field in dims:
            if (word in _AVERAGE_UNIT_WORDS
                    and re.search(r"\bper\s+%s\b" % re.escape(word), qn)
                    and not re.search(r"\bby\s+%s\b" % re.escape(word), qn)):
                continue
            avg_dims.append((word, field))
        block = _average_table(rows, fields, q, avg_dims)
        if block is not None:
            extra = [d for d in avg_dims
                     if d[0] not in ("currency", "curr")]
            return show(_converted_block(block, target,
                                         col=1 + len(extra)))
        # the subject was named but the file has no number for it: say which
        # column is missing instead of averaging an unrelated one
        absent = _missing_amount(qn, qty, price)
        if absent:
            text = _missing_amount_text(absent, fields, "average")
            if cite:
                text += "\n\n" + _cite_line(name, total, noun)
            return refuse(text)

    # 3. counts, including a count per currency
    if re.search(r"\b(?:count|how many|number of)\b", qn):
        if re.search(r"\bcurrenc(?:y|ies)\b", qn) and cur:
            counts = {}
            for row in rows:
                counts[currency(row)] = counts.get(currency(row), 0) + 1
            block = {"title": "Count by currency",
                     "headers": ["Currency", "Orders"],
                     "rows": [[c or "(none)", n]
                              for c, n in counts.items()],
                     "numeric": (1,)}
            return show(block)
        if re.search(r"\b(?:orders?|records?|rows?|entries)\b", qn):
            text = _phrase("holds",
                           ("This data holds %d %s.",
                            "%d %s are on file here.",
                            "The file carries %d %s."),
                           q) % (total, noun)
            if cite:
                text += "\n\n" + _cite_line(name, total, noun)
            return text, False, None

    # 4. quantity sold
    if qty and re.search(r"\b(?:quantity|units?|items?|pieces?)\b", qn) \
            and re.search(r"\b(?:sold|total|sum|how many|count)\b", qn):
        values = [_number(row.get(qty)) for row in rows]
        values = [v for v in values if v is not None]
        text = _units_text(sum(values), total, noun, q)
        if cite:
            text += "\n\n" + _cite_line(name, total, noun)
        return text, False, None

    # 5. top customer / product
    m_top = re.search(r"\b(?:top|best|highest)\s+(?:(\d+)\s+)?"
                      r"(customers?|products?|clients?|items?)\b", qn)
    if m_top:
        word = m_top.group(2)
        dim = cust if word.startswith(("customer", "client")) else prod
        if dim:
            block = _ranked_table(rows, dim, currency, amount,
                                  int(m_top.group(1) or 3))
            if block is not None:
                return show(_converted_block(block, target, col=2))

    # 5.5 most sold: the top-selling product(s) by units inside each
    #     currency. "Most sold per currency" is a ranking question, not a
    #     currency total - answering it with totals answered a question
    #     nobody asked.
    m_most = re.search(r"\b(?:most|top|best|highest)[- ]+sell(?:ing|s)?\b"
                       r"|\bmost\s+sold\b|\bbest[- ]?sellers?\b"
                       r"|\bmost\s+popular\b", qn)
    if m_most and prod and qty:
        block = _most_sold_table(rows, prod, currency, qty, amount)
        if block is not None:
            return show(_converted_block(block, target, col=3))

    # 5.8 a named period comparison: "Q3 vs Q4", "this year vs last year"
    m_periods = re.findall(r"\bq([1-4])\b", qn)
    wants_yoy = bool(re.search(r"\b(?:year[- ]over[- ]year|yoy)\b"
                               r"|\b(?:this|last|previous)\s+year\b", qn))
    if when and price and (m_periods or wants_yoy):
        wanted = sorted({int(n) for n in m_periods})
        per, years = {}, set()
        skipped_no_date = 0
        skipped_unreadable = 0
        for row in rows:
            raw = str(row.get(when) or "").strip()
            if not raw:
                skipped_no_date += 1
                continue
            ym = _year_month(raw)
            if ym is None:
                skipped_unreadable += 1
                continue
            year, month = ym
            years.add(year)
            value = amount(row)
            if value is None:
                continue
            labels = []
            if wants_yoy:
                labels.append(str(year))
            quarter = (month - 1) // 3 + 1
            if wanted and quarter in wanted:
                labels.append("%d-Q%d" % (year, quarter))
            for label in labels:
                slot = per.setdefault((currency(row), label), [0.0, 0])
                slot[0] += value
                slot[1] += 1
        # a requested period with no rows is a zero, never an absent row:
        # "Q3 vs Q4" must show both sides of the comparison
        for cur in {c for c, _ in per} or {""}:
            for year in sorted(years):
                for quarter in wanted:
                    per.setdefault((cur, "%d-Q%d" % (year, quarter)),
                                   [0.0, 0])
                if wants_yoy:
                    per.setdefault((cur, str(year)), [0.0, 0])
        if per:
            body = [[c or "(none)", label, _num(v), n]
                    for (c, label), (v, n) in per.items()]
            note = "Periods come from the %s column." % when
            if wanted:
                note += (" Q3 is July-September and Q4 is October-December.")
            if wants_yoy:
                note += (" Each year is its own row for the year comparison;"
                         " the data covers %s."
                         % ", ".join(str(y) for y in sorted(years)))
            if skipped_no_date:
                note += (" %d record%s had no date and %s not counted."
                         % (skipped_no_date,
                            "" if skipped_no_date == 1 else "s",
                            "is" if skipped_no_date == 1 else "are"))
            if skipped_unreadable:
                note += (" %d record%s had a date I could not place (write "
                         "it as YYYY-MM-DD, 12 Nov 2026 or Nov 12, 2026) "
                         "and %s not counted."
                         % (skipped_unreadable,
                            "" if skipped_unreadable == 1 else "s",
                            "is" if skipped_unreadable == 1 else "are"))
            block = {"title": ("Revenue by period"
                               if not wanted else "Revenue by quarter"),
                     "headers": ["Currency", "Period",
                                 "Total order value", "Orders"],
                     "rows": body, "numeric": (2, 3), "note": note}
            return show(_converted_block(block, target, col=2))

    # 6. grouped totals by the named dimension(s) (any column, not a list)
    if dims:
        if len(dims) == 1 and dims[0][0] == "currency" and cur:
            per = _per_currency(rows, currency, amount)
            if per:
                block = {"title": "Totals by currency",
                         "headers": ["Currency", "Total order value",
                                     "Orders"],
                         "rows": [[c or "(none)", _num(sum(v)), len(v)]
                                  for c, v in per.items()],
                         "numeric": (1, 2)}
                return show(_converted_block(block, target))
        labelled = [(w, _dim_label_of(w, f)) for w, f in dims]
        if len(labelled) == 1:
            word, label_of = labelled[0]
            block = _grouped_table(rows, word, label_of, currency, amount)
        else:
            block = _grouped_table_multi(rows, labelled, currency, amount)
        if block is not None:
            return show(_converted_block(block, target,
                                         col=len(labelled) + 1))

    # 6.5 due dates: how overdue a record is, counted from a stated day
    if due and re.search(r"\b(?:overdue|due|late)\b", qn):
        today = _as_of_date(q)
        body, unread = [], 0
        for row in rows:
            day = _day_date(row.get(due))
            if day is None:
                unread += 1
                continue
            days = (today - day).days
            if days <= 0 and re.search(r"\boverdue\b", qn):
                continue
            ident = str(row.get(oid) or row.get(cust) or row.get(prod) or "")
            value = amount(row)
            body.append([ident, day.isoformat(),
                         ("%d" % days) if days > 0 else "not yet due",
                         _num(value) if value is not None else "-"])
        if body:
            note = ("Days overdue counts from %s (%s) past the due date; "
                    "'not yet due' means the date is still ahead."
                    % ("the day you asked about"
                       if re.search(r"\bas\s+of\b", qn) else "today",
                       today.isoformat()))
            if unread:
                note += (" %d record%s had no readable due date and %s not "
                         "shown." % (unread, "" if unread == 1 else "s",
                                     "is" if unread == 1 else "are"))
            block = {"title": "Records by due date",
                     "headers": ["Record", "Due date", "Days overdue",
                                 "Order value"],
                     "rows": body, "numeric": (3,), "note": note}
            return show(block)
        if unread < total:
            return ("No record is overdue as of %s." % today.isoformat(),
                    False, None)

    # 7. extremes
    m_ext = re.search(r"\b(min|minimum|lowest|cheapest|max|maximum|highest|"
                      r"most expensive)\b", qn)
    if m_ext:
        want_max = m_ext.group(1) in ("max", "maximum", "highest",
                                      "most expensive")
        best = {}
        for row in rows:
            value = amount(row)
            if value is None:
                continue
            c = currency(row)
            if c not in best or ((value > best[c][0]) if want_max
                                 else (value < best[c][0])):
                best[c] = (value, row)
        if best:
            label = "Highest" if want_max else "Lowest"
            block = {"title": "%s order value" % label,
                     "headers": ["Currency", "%s order value" % label,
                                 "Record"],
                     "rows": [[c or "(none)", _num(value),
                               "%s: %s" % (
                                   row.get(oid) or row.get(cust)
                                   or row.get(prod) or "",
                                   _record_line(row, fields, 4))]
                              for c, (value, row) in best.items()],
                     "numeric": (1,)}
            return show(_converted_block(block, target))

    # 8. totals / revenue, including the adjusted figures (discount, tax,
    #    margin): a column the question names is applied, never ignored
    if (re.search(r"\b(?:total|sum|revenue|sales?|turned over)\b", qn)
            or names_tax or names_disc or names_profit):
        metric = "gross"
        if names_profit and cost:
            metric = "margin"
        elif names_tax and not re.search(
                r"\b(?:after|including|with|net|payable|due|grand)\b", qn):
            metric = "tax"
        elif names_disc and not names_tax and not re.search(
                r"\b(?:after|net|payable|due|final)\b", qn):
            metric = "discount"
        elif include_tax or include_disc:
            metric = "net"

        def figure(row):
            gross = amount(row)
            if gross is None:
                return None
            # a tax, margin or net figure is on the discounted line value:
            # the discount column is applied whenever one of those is asked
            # for, not only when the sentence repeats "after discount"
            d = (discount_of(row, gross)
                 if disc and metric != "gross" else 0.0)
            base = gross - d
            t = (tax_of(row, base)
                 if tax and (include_tax or metric == "tax") else 0.0)
            if metric == "tax":
                return t
            if metric == "discount":
                return d
            if metric == "margin":
                c = _number(row.get(cost)) if cost else None
                if c is None:
                    return None
                if qty and price_is_unit:
                    c = c * (_number(row.get(qty)) or 0.0)
                return base - c
            return base + t

        per = _per_currency(rows, currency, figure) if price else {}
        if per:
            title, head = {
                "tax": ("Total tax", "Tax"),
                "discount": ("Total discount", "Discount"),
                "margin": ("Total margin", "Margin"),
                "net": ("Net total", "Net total"),
                "gross": ("Total order value", "Total order value"),
            }[metric]
            note = {
                "gross": (
                    "Summed as quantity x %s per record." % price
                    if price_is_unit and qty and price else
                    "Summed the %s column per record." % (price or "amount")),
                "net": ("Net = %s, minus discount, plus tax per record."
                        % ("quantity x unit_price" if price_is_unit and qty
                           else (price or "line amount"))),
                "tax": ("Tax summed per record, on the discounted line "
                        "value."),
                "discount": "Discount summed per record.",
                "margin": ("Margin = the discounted line value minus cost, "
                           "summed per record."),
            }[metric]
            if metric in ("net", "tax", "discount", "margin"):
                note += (" A discount/tax column whose values are all at "
                         "most 1 is read as a rate, a larger value as "
                         "money.")
            if metric == "margin":
                note += (" Cost is read per record; it is multiplied by "
                         "quantity only when it is a per-unit price column.")
            if metric == "gross" and (disc or tax):
                note += (" Discount and tax are not applied to this figure; "
                         "ask for the net total to include them.")
            block = {"title": title,
                     "headers": ["Currency", head, "Orders"],
                     "rows": [[c or "(none)", _num(sum(v)), len(v)]
                              for c, v in per.items()],
                     "numeric": (1, 2), "note": note}
            if len(per) > 1:
                block["note"] += (" Currencies are grouped and never "
                                  "added together.")
            return show(_converted_block(block, target))
        absent = _missing_amount(qn, qty, price)
        if absent:
            text = _missing_amount_text(absent, fields, "total")
            if cite:
                text += "\n\n" + _cite_line(name, total, noun)
            return refuse(text)

    # 9. read-back: "what is in orders.xml" is a summary, not a search hit
    names_file = (re.search(r"\.(?:xml|csv|json)\b", qn)
                  or re.search(r"\b(?:that|this|the|uploaded|received)\s+"
                               r"(?:data\s+)?file\b", qn))
    if names_file and re.search(r"\b(?:what(?:'s| is)?\s+in|contents?|show|"
                                r"open|read|summar|tell me about)\b", qn):
        return _data_summary(name, record_tag, rows, fields), False, None
    return None


# ---------- data export: "export all" vs "export the average" --------------
_EXPORT_RE = re.compile(
    r"^\s*(?:please\s+)?(?:can\s+you\s+|could\s+you\s+|would\s+you\s+)?"
    r"(?:export|download)\b", re.I)
_EXPORT_FORMATS = (
    (("xlsx", "excel", "spreadsheet"), "xlsx"),
    (("csv", "comma"), "csv"),
    (("pdf",), "pdf"),
    (("docx", "word", "doc"), "docx"),
    (("pages", "paged", "printable"), "pdf"),
    (("markdown", "md"), "md"),
    (("json",), "json"),
)
_EXPORT_METRIC_RE = re.compile(
    r"\b(?:averages?|avgs?|means?|totals?|sums?|counts?|how\s+many|"
    r"number\s+of|min|max|minimum|maximum|lowest|highest|cheapest|"
    r"most\s+expensive|top|best|group(?:ed)?\s+by|per|by)\b", re.I)
_EXPORT_LABEL = {"xlsx": "an Excel spreadsheet (XLSX)", "csv": "a CSV file",
                 "pdf": "a PDF", "docx": "a Word document (DOCX)",
                 "md": "a Markdown document", "json": "a JSON file"}
_EXPORT_MAX_ROWS = 50000


# words that name a file rather than a format: "export all as a file" still
# means the default spreadsheet, while "export all as tsv" is a format we do
# not have and must not be answered with a quietly different one
_EXPORT_GENERIC_FORMAT = {"file", "data", "table", "document", "attachment",
                          "download", "sheet", "export"}


def _export_format(body):
    """-> (format, word said, mapped from pages/printable, content).

    format is None when the sentence names a format this engine cannot
    write; the caller refuses it by name instead of substituting XLSX.
    """
    m_as = re.search(r"\s+as\s+(?:an?\s+)?([^,;]+?)\s*$", body, re.I)
    said = m_as.group(1) if m_as else body
    content = body[:m_as.start()] if m_as else body
    for words, fmt in _EXPORT_FORMATS:
        for w in words:
            if re.search(r"\b%s\b" % re.escape(w), said, re.I):
                return fmt, w, w in ("pages", "paged", "printable"), \
                    content.strip(" .?!")
    if m_as:
        named = set(re.findall(r"[a-z0-9]+", said.lower()))
        if named - _EXPORT_GENERIC_FORMAT:
            return None, said.strip(), False, content.strip(" .?!")
    return "xlsx", "spreadsheet", False, content.strip(" .?!")


def _export_amount(row, fields):
    """Order value when the file has quantity and price, else the price."""
    qty, price, price_is_unit = _value_fields(fields)
    a = _number(row.get(qty)) if qty else None
    b = _number(row.get(price)) if price else None
    if price_is_unit and a is not None and b is not None:
        return a * b
    return b


def _summary_part(rows, fields, part):
    """One requested metric as summary rows: (metric, group, value, count).

    A dimension the data does not hold is one refusal row naming the missing
    field - never a value borrowed from the nearest column.
    """
    qn = re.sub(r"[_\-]+", " ", (part or "").lower())
    # "export averages as csv" asks for the same table as "average": the
    # metric test above accepts the plural, so the parser below must too
    qn = re.sub(r"\b(?:averages|avgs|means)\b", "average", qn)
    qn = re.sub(r"\b(?:totals|sums)\b", "total", qn)
    qn = re.sub(r"\bcounts\b", "count", qn)
    cur = _field_name(fields, "currency", "curr")
    dim_word = ""
    m_dim = re.search(r"\b(?:per|by|for\s+each|group(?:ed)?\s+by)\s+"
                      r"([a-z][a-z ]{0,24})", qn)
    if m_dim:
        dim_word = re.split(r"\b(?:as|in|of|for|with|and)\b",
                            m_dim.group(1))[0].strip()
    dim = _field_name(fields, dim_word) if dim_word else None
    if dim_word and not dim:
        return [["Summary", dim_word,
                 "not available: no %s field" % dim_word, "-"]]
    if dim:
        group = lambda row: (row.get(dim) or "(none)").strip()
    elif cur:
        group = lambda row: ((row.get(cur) or "").strip().upper()
                             or "(none)")
    else:
        group = lambda row: "All"

    def money_group(row):
        """The group a money figure belongs to: a dimension never mixes
        currencies, so the currency is part of the group's identity."""
        label = group(row)
        code = ((row.get(cur) or "").strip().upper() if cur else "")
        if dim and code:
            return "%s (%s)" % (label, code)
        return label
    per_dim = (" per %s" % dim_word) if dim else ""
    m_top = re.search(r"\b(?:top|best|highest)\s+(?:(\d+)\s+)?"
                      r"(customers?|products?|clients?|items?)\b", qn)
    if m_top:
        word = m_top.group(2)
        dimf = _field_name(fields, "customer" if word.startswith(
            ("customer", "client")) else "product")
        if not dimf:
            return [["Top %s" % word, word,
                     "not available: no %s field" % word, "-"]]
        limit = int(m_top.group(1) or 3)
        ranked = {}
        for row in rows:
            value = _export_amount(row, fields)
            if value is None:
                continue
            key = (row.get(dimf) or "(none)").strip()
            code = ((row.get(cur) or "").strip().upper() if cur else "")
            if code:
                key = "%s (%s)" % (key, code)
            ranked.setdefault(key, []).append(value)
        out = [["Top %s%s" % (word, per_dim), k, _num(sum(v)), len(v)]
               for k, v in sorted(ranked.items(),
                                  key=lambda kv: -sum(kv[1]))[:limit]]
        return out
    if re.search(r"\b(?:average|avg|mean)\b", qn):
        target = _avg_target(part, rows, fields)
        if target is None:
            return [["Average%s" % per_dim, dim_word or "All",
                     "not available: no numeric field to average", "-"]]
        label, value_of = target
        groups = {}
        for row in rows:
            value = value_of(row)
            if value is None:
                continue
            groups.setdefault(money_group(row), []).append(value)
        if not groups:
            return [["Average %s%s" % (label, per_dim),
                     dim_word or "All", "not available: no numeric value", "-"]]
        return [["Average %s%s" % (label, per_dim), k,
                 _num(sum(v) / len(v)), len(v)]
                for k, v in sorted(groups.items())]
    if re.search(r"\b(?:count|how\s+many|number\s+of)\b", qn):
        if dim:
            counts = {}
            for row in rows:
                key = group(row)
                counts[key] = counts.get(key, 0) + 1
            return [["Count%s" % per_dim, k, n, n]
                    for k, n in sorted(counts.items())]
        return [["Count", "All", len(rows), len(rows)]]
    m_ext = re.search(r"\b(min|minimum|lowest|cheapest|max|maximum|highest|"
                      r"most\s+expensive)\b", qn)
    if m_ext:
        want_max = m_ext.group(1) in ("max", "maximum", "highest",
                                      "most expensive")
        best = {}
        for row in rows:
            value = _export_amount(row, fields)
            if value is None:
                continue
            key = money_group(row)
            if key not in best or ((value > best[key]) if want_max
                                   else (value < best[key])):
                best[key] = value
        label = "Max" if want_max else "Min"
        return [["%s order value%s" % (label, per_dim), k, _num(v), 1]
                for k, v in sorted(best.items())]
    if re.search(r"\b(?:total|sum|revenue|sales?)\b", qn):
        groups = {}
        for row in rows:
            value = _export_amount(row, fields)
            if value is None:
                continue
            groups.setdefault(money_group(row), []).append(value)
        if not groups:
            return [["Total order value%s" % per_dim,
                     dim_word or "All", "not available: no numeric value",
                     "-"]]
        return [["Total order value%s" % per_dim, k, _num(sum(v)), len(v)]
                for k, v in sorted(groups.items())]
    return []


def _summary_export(rows, fields, text):
    """-> (headers, rows) for a requested summary, or None.

    Rows are grouped by metric in the order the owner asked for the metrics,
    and inside one metric the highest value comes first (a refusal row, which
    has no value, stays last): the same reading order as the on-screen
    business tables.
    """
    parts = [p.strip() for p in re.split(r"\s+and\s+", text or "")
             if p.strip()]
    body = []
    for part in parts or [text or ""]:
        body.extend(_summary_part(rows, fields, part))
    if not body:
        return None
    groups = {}
    for row in body:
        groups.setdefault(row[0], []).append(row)

    def key(row):
        v = _number(row[2])
        return (0, -v) if v is not None else (1, str(row[1]))

    ordered = []
    for metric in groups:      # the request's metric order is kept
        ordered.extend(sorted(groups[metric], key=key))
    return ["Metric", "Group", "Value", "Records"], ordered


def _summary_money(metric):
    """Whether a summary row's value is money (a count is not)."""
    m = str(metric or "").lower()
    return (m.startswith(("average", "total", "max", "min", "top"))
            and "count" not in m)


def _convert_summary(headers, rows, target):
    """Add converted-value and rate columns to a summary export.

    A row is converted only when its value is money and its group is a
    currency: a count is not money, and a group like a customer or a month
    carries no currency to convert from, so those rows are marked instead of
    being converted at a borrowed rate.
    """
    headers = list(headers) + ["In %s" % target, "Rate"]
    out = []
    for row in rows:
        metric, group, value = row[0], row[1], row[2]
        amount = _number(value)
        cur = _find_currency(group)
        if not _summary_money(metric) or amount is None:
            out.append(list(row) + ["-", "-"])
            continue
        if cur is None:
            label = str(group or "").strip()
            why = ("no currency on record" if label in ("", "(none)")
                   else "no rate for %s" % label
                   if re.fullmatch(r"[A-Za-z]{3}", label) else "-")
            out.append(list(row) + [why, "-"])
            continue
        got = convert_amount(amount, cur, target)
        if got is None:
            out.append(list(row) + ["no rate for %s" % cur, "-"])
        else:
            out.append(list(row) + [_num(got[0]),
                                    rate_text(cur, target, got[1])])
    return headers, out


def _canonical_answer(text):
    """The consumer's answer surface, or the text unchanged if unavailable.

    The renderer lives in the rules layer (core_py/answer_render.py): it
    knows what an answer looks like and nothing about this tool.  The import
    stays local so a tool server without an organ checkout still answers
    from its records.
    """
    try:
        from core_py.answer_render import canonical_answer
    except Exception:
        try:
            from answer_render import canonical_answer
        except Exception:
            return text
    return canonical_answer(text)


class DocsMixin:
    def _docs_manifest_path(self):
        return os.path.join(self.data, "docs_manifest.json")

    def _docs_drop(self):
        """Release the loaded archive, including its Rust organ process.

        Every path that discards ``self.docs`` (forget, re-ingest, archive
        reset) goes through here: dropping the dict alone leaves the organ
        daemon running with the archive open."""
        docs = getattr(self, "docs", None)
        self.docs = None
        if not isinstance(docs, dict):
            return
        ctx = docs.get("ctx")
        if not isinstance(ctx, dict):
            return
        rust = ctx.pop("rust", None)
        if rust is not None:
            try:
                rust.close()
            except Exception:
                pass

    def close(self):
        """Close the document archive and its Rust organ process."""
        self._docs_drop()

    def __del__(self):
        try:
            self._docs_drop()
        except Exception:
            pass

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

    @staticmethod
    def _span_evidence(span):
        """Exact organ provenance for one retrieved span, or None.

        ``ranked_spans`` returns ``(text, header)`` pairs; when the pair is a
        ``SpanHit`` it also carries the organ hit (doc_id/version/start/end/
        section/text).  Uncitted or non-organ spans carry no hit and stay
        evidence-less rather than inventing coordinates.
        """
        hit = getattr(span, "hit", None)
        if not isinstance(hit, dict):
            # the consumer rebuilds "(text, header)" pairs in several answer
            # branches; the text keeps the hit even when the pair is new
            text = span[0] if isinstance(span, (tuple, list)) and span else span
            hit = getattr(text, "hit", None)
        if not isinstance(hit, dict) or hit.get("doc_id") is None:
            return None
        return {"doc_id": hit.get("doc_id"),
                "version": hit.get("version"),
                "start": hit.get("start"),
                "end": hit.get("end"),
                "section": hit.get("section") or "",
                "text": hit.get("text") or ""}

    def _docs_evidence(self, q, ce, spans, src):
        """Exact organ spans behind a docs answer.

        The answer branches sometimes rebuild a plain ``(text, header)`` pair
        (or drop the span entirely) while keeping only the citation string.
        When that happens, ask retrieval once more - it is the same cached
        organ search the answer just ran - and match the answer/citation to a
        hit instead of reconstructing text from the archive folder. No match
        means no evidence, never a guessed span.
        """
        out = [e for e in (self._span_evidence(s) for s in spans) if e]
        if out:
            return out
        # the answer's own retrieval left the full package on ctx: use its
        # exact section bytes before running any search again
        ctx = (getattr(self, "docs", None) or {}).get("ctx") or {}
        pkg = ctx.get("_context_package") or {}
        filemap = ctx.get("rust_filemap") or {}
        srcs = (src if isinstance(src, list) else [src] if src else [])
        sources = " ".join(str(x) for x in srcs).lower()
        for e in pkg.get("evidence") or []:
            if not isinstance(e, dict):
                continue
            fname = str(filemap.get(e.get("doc_id"), e.get("doc_id") or ""))
            section = str(e.get("section") or "").lower()
            base = os.path.basename(fname).lower()
            if ((fname and fname.lower() in sources) or (base and base in sources)) \
                    or (section and section in sources):
                return [{"doc_id": e.get("doc_id"),
                         "version": e.get("version"),
                         "start": e.get("start"),
                         "end": e.get("end"),
                         "section": e.get("section") or "",
                         "text": e.get("excerpt") or ""}]
        # last exact route: the citation names a document, so search that
        # document in the same archive instead of guessing from the folder
        rust = ctx.get("rust")
        if rust is not None and sources:
            first = srcs[0] if srcs else ""
            want_sec = (str(first).split(">", 1)[1].strip().lower()
                        if ">" in str(first) else "")
            for did, fname in filemap.items():
                if (str(fname).lower() not in sources
                        and os.path.basename(str(fname)).lower() not in sources):
                    continue
                try:
                    hits = rust.search_hits(want_sec or q, k=5, doc_ids=[did])
                except Exception:
                    hits = []
                for h in hits:
                    if not isinstance(h, dict) or h.get("doc_id") != did:
                        continue
                    if want_sec and want_sec not in str(h.get("section") or "").lower():
                        continue
                    return [{"doc_id": h.get("doc_id"),
                             "version": h.get("version"),
                             "start": h.get("start"),
                             "end": h.get("end"),
                             "section": h.get("section") or "",
                             "text": h.get("text") or ""}]
                # the citation names the document even when its heading text
                # is indexed differently: the document's own top hit is the
                # exact span we can honestly pin
                if hits and isinstance(hits[0], dict):
                    h = hits[0]
                    return [{"doc_id": h.get("doc_id"),
                             "version": h.get("version"),
                             "start": h.get("start"),
                             "end": h.get("end"),
                             "section": h.get("section") or "",
                             "text": h.get("text") or ""}]
        get = getattr(ce, "ranked_spans", None)
        if get is None or not q:
            return []
        try:
            hits = get(q, self.docs["L"], self.docs["ctx"], k=8)
        except Exception:
            return []
        want = set(re.findall(r"[a-z0-9]{3,}", sources))
        best, best_score = None, 0.0
        for rank, s in enumerate(hits):
            e = self._span_evidence(s)
            if not e:
                continue
            header = str(s[1] if isinstance(s, (tuple, list)) and len(s) > 1
                         else "").lower()
            score = 0.0
            if header and (header in sources or
                           os.path.splitext(header)[0] in sources):
                score += 2.0
            hay = (e.get("text") or "").lower()
            score += sum(0.25 for w in want if w in hay)
            score += 0.1 / (rank + 1)
            if score > best_score:
                best, best_score = e, score
        return [best] if best is not None and best_score >= 0.5 else []

    def _docs_collect(self, path, everything=False):
        path = os.path.expanduser(path.strip().strip("'\"").rstrip(".,;:!?"))
        if os.path.isdir(path):
            out = []
            # A person can point this at "/" or a huge tree. Collecting every
            # name before the archive cap is checked would spend the process's
            # memory on a request that can only end in a refusal, so the walk
            # stops a little past the cap and the caller refuses it.
            hard = max(_docs_cap() * 4, 10000)
            stopped = False
            for root, dirs, files in os.walk(path):
                dirs[:] = sorted(d for d in dirs
                                  if not d.startswith(".")
                                  and d not in DOCS_SKIP_DIRS
                                  and not os.path.islink(os.path.join(root, d)))
                for f in sorted(files):
                    # a symlinked file can point outside the approved root
                    # (a downloaded repo's link into /etc or a home dir)
                    if not f.startswith(".") and \
                            not os.path.islink(os.path.join(root, f)):
                        out.append(os.path.join(root, f))
                        if len(out) >= hard:
                            stopped = True
                            break
                if stopped:
                    break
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
                if len(docs) > _docs_cap():
                    # a generated-site corpus (9k+ documents, node_modules
                    # included) still means its REAL docs: keep the
                    # shallowest files - the hand-written tree beats the
                    # vendored depth - and say exactly what was left out
                    docs.sort(key=lambda p: (p[len(path):].count("/"), p))
                    kept = docs[:_docs_cap()]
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
        if len(files) > _docs_cap():
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "docs folder exceeds %d files" % _docs_cap()}
        ingest, _ce = self._docs_modules()
        kept, skipped, total = [], [], 0
        for f in files:
            try:
                if os.path.getsize(f) > DOCS_MAX_BYTES:
                    skipped.append({"file": os.path.basename(f),
                                    "error": "larger than the archive cap"})
                    continue
            except OSError:
                pass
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
        # the view a second ingest builds on: the same workspace archive keeps
        # its earlier documents (see the assignment below)
        _prev = self.docs if isinstance(self.docs, dict) else None
        _prev_ctx = (_prev or {}).get("ctx") if _prev else None
        _prev_files = list((_prev or {}).get("files") or [])
        try:
            doc, L, ctx = ingest.ingest_files(kept, base_ctx=_prev_ctx)
        except Exception as exc:
            # The organ refusing its own archive (a truncated document whose
            # length disagrees with the manifest is one) is an answer, not a
            # crash: the caller gets a named refusal and the running archive
            # is left untouched, instead of a 500 that hides which step failed.
            _why = "%s: %s" % (type(exc).__name__, exc)
            if len(_why) > 400:
                _why = _why[:397] + "..."
            return {"status": "abstain", "reason": "no_tool",
                    "detail": "the document archive refused the ingest (%s). "
                              "Repair the archive (rebar-organ init into a "
                              "fresh directory) and try again." % _why}
        # The document context window and the retrieval count are harness
        # settings, and the organ is a layer below the harness: it takes them
        # as plain data on ctx (consumer_text.ranked_spans) instead of
        # importing core_py. A missing settings module leaves the organ's own
        # 16k/section defaults in place rather than failing an ingest.
        try:
            from core_py import harness_caps
            ctx["document_context_budget"] = harness_caps.document_window(
                self.data)
            ctx["retrieval_k"] = harness_caps.get("retrieval_k", self.data)
        except Exception:
            pass
        # A second ingest into the same workspace archive ADDS to it: the
        # organ archive is persistent, so replacing the loaded view would
        # make the documents read a moment ago unsearchable while they are
        # still on disk (the reported bug: ingest folder A, then folder B,
        # and only B answers). ingest_files merges into the previous context
        # when it belongs to the same archive and starts a fresh view when
        # the workspace changed; the organ process is only closed when the
        # view it served is really being dropped.
        _same_archive = (isinstance(ctx, dict) and isinstance(_prev_ctx, dict)
                         and ctx.get("rust") is _prev_ctx.get("rust"))
        if not _same_archive:
            self._docs_drop()
        _all_files = _prev_files + [f for f in kept if f not in _prev_files]
        self.docs = {"doc": doc, "L": L, "ctx": ctx, "files": _all_files,
                     "skipped": skipped, "source": src}
        # manifest: a fresh instance lazily re-ingests the same folders, so
        # the archive survives restarts (files are re-read, so edits are
        # picked up). Entries merge per path with their own mode and the
        # forgotten list survives (overwriting it resurrected forgotten
        # files on the next ingest of their folder).
        _mp = self._docs_manifest_path()
        _man = {}
        try:
            _old = json.load(open(_mp))
            if isinstance(_old, dict):
                _man = _old
        except Exception:
            pass
        _entries = []
        _seen_src = set()
        for _e in (_man.get("paths") or []):
            if isinstance(_e, (list, tuple)) and len(_e) == 2:
                _p, _ev = str(_e[0]), bool(_e[1])
            else:
                _p, _ev = str(_e), bool(_man.get("everything"))
            if _p not in _seen_src:
                _seen_src.add(_p)
                _entries.append([_p, _ev])
        if src not in _seen_src:
            _entries.append([src, bool(everything)])
        _tmp = _mp + ".tmp"
        with open(_tmp, "w") as _fh:
            json.dump({"paths": _entries,
                       "forgotten": _man.get("forgotten") or []}, _fh)
        os.replace(_tmp, _mp)
        try:
            remembered = self._documentary_memory(doc, ctx.get("sections"),
                                                 kept)
        except Exception as e:
            sys.stderr.write("rebar documentary mirror failed: %s\n" % e)
            remembered = {"written": 0, "reason": "failed"}
        # The distilled half of the same ingest: the documentary mirror keeps
        # each section verbatim, the imprint keeps the durable claims in it
        # (a fact, a preference, an event, a procedure) with the same file,
        # section and byte anchor as provenance. Opt-in, idempotent per file
        # digest, and never a reason for an ingest to fail.
        try:
            from core_py import memory_imprint as _imprint
            if _imprint.enabled():
                imprinted = _imprint.imprint_sections(
                    doc, ctx.get("sections"), kept, owner=self.user)
            else:
                imprinted = {"written": 0, "documents": 0, "reason": "off"}
        except Exception as e:
            sys.stderr.write("rebar memory imprint failed: %s\n" % e)
            imprinted = {"written": 0, "documents": 0, "reason": "failed"}
        r = {"status": "done", "tool": "docs", "action": "ingest",
             "files": len(kept), "bytes": len(doc), "source": src,
             "documents_only": docsonly, "skipped": skipped,
             "memory": remembered, "imprint": imprinted}
        if note:
            r["note"] = note
        return r

    def _docs_reload(self):
        if self.docs is not None or not os.path.exists(self._docs_manifest_path()):
            return
        try:
            man = json.load(open(self._docs_manifest_path()))
            for entry in man.get("paths", []):
                if isinstance(entry, (list, tuple)) and len(entry) == 2:
                    p, ev = str(entry[0]), bool(entry[1])
                else:  # legacy flat paths + one global mode
                    p, ev = str(entry), bool(man.get("everything"))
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
            self._docs_drop()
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
        self._docs_drop()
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
            # a link in the inbox is not a received file: saving or reading it
            # would act on whatever it points at, outside the documents tree
            if os.path.isfile(p) and not os.path.islink(p):
                out.append((n, p))
        out.sort(key=lambda np: os.path.getmtime(np[1]))
        return out

    def _docs_receive(self, files):
        """Copy received (name, path) uploads into documents/inbox and
        make the documents tree part of the searchable archive."""
        import shutil
        # the staged copies are read-only but readable; remembering them
        # means a read request can still answer when the inbox copy failed
        self._received_sources = [
            (os.path.basename(name or "file"), src)
            for name, src in (files or [])]
        inbox = os.path.join(self._docs_tree(), "inbox")
        os.makedirs(inbox, exist_ok=True)
        kept = []
        total = 0
        for name, src in files or []:
            try:
                if not os.path.isfile(src):
                    continue
                size = os.path.getsize(src)
                if size > DOCS_MAX_BYTES or total + size > DOCS_MAX_BYTES:
                    # the archive is one body: a turn cannot file more than
                    # it could ever hold, and a huge upload must not fill the
                    # disk before the ingest refuses it
                    continue
                leaf = os.path.basename(name or "file")
                dst = os.path.join(inbox, leaf)
                stem, ext = os.path.splitext(leaf)
                i = 2
                while os.path.lexists(dst):
                    dst = os.path.join(inbox, "%s-%d%s" % (stem, i, ext))
                    i += 1
                shutil.copy2(src, dst)
                total += size
                kept.append(leaf)
            except Exception:
                continue
        if kept:
            self._docs_cover_tree()
        return kept

    def _docs_read_received(self):
        """Read back the file just received, citing it by name.

        "Read that file" names no path, so the newest upload in the inbox is
        the one meant; when the inbox copy failed, the staged source path is
        read instead. A binary or malformed file is an honest refusal, never
        a made-up summary.
        """
        sources = getattr(self, "_received_sources", []) or []
        if sources:
            # this turn received a file: "that file" is exactly it, even when
            # the inbox copy failed - the staged path is still readable
            name, path = sources[-1]
            path = dict(self._docs_inbox_files()).get(name) or path
            if os.path.islink(path) or not os.path.isfile(path):
                return {"status": "abstain", "reason": "no_tool",
                        "tool": "docs", "action": "query",
                        "file_read": True,
                        "detail": "%s was received but its copy is gone (%s)"
                                  % (name, path)}
            candidates = [(name, path)]
        else:
            candidates = self._docs_inbox_files()
        if not candidates:
            return {"status": "abstain", "reason": "no_subject", "tool": "docs",
                    "action": "query",
                    "file_read": True,
                    "detail": "no readable received file - attach one first"}
        name, path = candidates[-1]
        try:
            with open(path, "rb") as fh:
                raw = fh.read(64 * 1024)
        except OSError as e:
            return {"status": "abstain", "reason": "no_tool", "tool": "docs",
                    "action": "query",
                    "file_read": True,
                    "detail": "%s could not be read: %s" % (name, e)}
        if b"\x00" in raw:
            return {"status": "abstain", "reason": "no_tool", "tool": "docs",
                    "action": "query",
                    "file_read": True,
                    "detail": "%s is a binary file, not readable text"
                              % name}
        ext = os.path.splitext(name)[1].lower()
        # A text file that parses as records is data here for the same reason
        # it is data in a numeric question: the read-back must not call it a
        # document while the arithmetic calls it a table. Prose still reads
        # as a document, because _is_data_file probes before anything is
        # summarized.
        if ext in DOCS_DATA_EXT or _is_data_file(path):
            try:
                root, record_tag, rows, fields, issues = _data_records(path)
            except Exception as e:
                if ext in DOCS_DATA_EXT:
                    if ext == ".xml" and isinstance(e, XmlLimitError):
                        what = "is too large or too complex to read safely"
                    else:
                        what = ("is not well-formed XML" if ext == ".xml"
                                else "could not be read as records")
                    return {"status": "abstain", "reason": "no_tool",
                            "tool": "docs", "action": "query",
                            "file_read": True,
                            "detail": "%s %s: %s" % (name, what, e)}
                # a text file that stopped parsing between the probe and the
                # read is a document after all, not a malformed data file
                rows = None
            if rows is not None:
                if ext == ".xml":
                    value = _xml_summary(name, root, record_tag, rows, fields)
                else:
                    value = _data_summary(name, record_tag, rows, fields)
                if issues:
                    value += "\n\nData quality: " + " ".join(issues)
                self._docs_last_data = {"name": name, "records": len(rows),
                                        "fields": fields,
                                        "record_tag": record_tag,
                                        "value": value}
                return {"status": "done", "tool": "docs", "action": "query",
                        "file_read": True, "value": value, "source": name}
        text = raw.decode("utf-8", "replace")
        lines = text.splitlines()
        value = ("%s holds %d line%s (%d bytes). First lines:\n```text\n"
                 "%s\n```" % (name, len(lines),
                              "" if len(lines) == 1 else "s", len(raw),
                              "\n".join(lines[:10])))
        return {"status": "done", "tool": "docs", "action": "query",
                "file_read": True, "value": value, "source": name}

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
            self._docs_drop()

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
            while os.path.lexists(dst):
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

    def _db_export_source(self, text):
        """A connected sqlite table as export rows, or None.

        The database or table is used only when it is named, unless exactly
        one of each is connected - with several, guessing would export
        somebody else's table.
        """
        layer = getattr(self, "databases", None)
        dbs = layer.dbs if layer is not None else {}
        if not dbs:
            return None
        low = (text or "").lower()
        dbname = next((n for n in sorted(dbs) if n.lower() in low), None)
        if dbname is None and len(dbs) == 1:
            dbname = next(iter(dbs))
        if dbname is None:
            return None
        tables = dbs[dbname].get("tables") or {}
        tname = next((t for t in sorted(tables) if t.lower() in low), None)
        if tname is None and len(tables) == 1:
            tname = next(iter(tables))
        if tname is None:
            return None
        import sqlite3
        from tools import db_tool
        conn = layer._connect(dbs[dbname]["path"])
        try:
            cur = conn.execute('SELECT * FROM "%s"'
                               % tname.replace('"', '""'))
            fields = [d[0] for d in cur.description]
            rows = [dict(zip(fields, r))
                    for r in cur.fetchmany(_EXPORT_MAX_ROWS + 1)]
        finally:
            conn.close()
        cut = len(rows) > _EXPORT_MAX_ROWS
        return {"kind": "db", "label": "%s.%s" % (dbname, tname),
                "record_tag": tname, "fields": fields,
                "rows": rows[:_EXPORT_MAX_ROWS], "truncated": cut}

    def _export_source(self, text, summary=False):
        """Pick the dataset an export names: list, database or data file."""
        low = (text or "").lower()
        last = getattr(self, "_last_list", None) \
            or getattr(self, "_last_export", None)
        wants_list = bool(re.search(r"\b(?:this|the|last)\s+(?:list|result|"
                                    r"query|answer)\b|\blist\b", low))
        if (not wants_list and last and re.search(r"\b(?:that|this)\b", low)
                and not re.search(r"\b(?:file|data|records?|rows?|"
                                  r"upload\w*)\b", low)):
            # "export that as CSV" right after a table means the table; a
            # sentence that names a file or the raw data still means those
            wants_list = True
        wants_db = bool(re.search(r"\b(?:database|table|sql)\b", low))

        def as_list(exp):
            headers = list(exp.get("headers") or [])
            return {"kind": "list", "label": exp.get("title") or "last list",
                    "record_tag": "row", "fields": headers,
                    "rows": [dict(zip(headers, row))
                             for row in (exp.get("rows") or [])],
                    "headers": headers, "raw_rows": list(exp.get("rows") or [])}

        if wants_list and last:
            return as_list(last)
        if wants_db:
            src = self._db_export_source(text)
            if src:
                return src
        files = self._docs_data_files()
        if files:
            f = files[0]
            _root, record_tag, rows, fields, _issues = _data_records(f)
            # the newest upload is the subject even when it holds no rows:
            # falling through here once replayed an older file's rows under a
            # prompt that named the empty one
            if fields:
                return {"kind": "file", "label": os.path.basename(f),
                        "record_tag": record_tag, "fields": fields,
                        "rows": rows}
            return {"kind": "empty-file", "label": os.path.basename(f)}
        # a raw "all" may replay the last list only when that list was raw
        # rows; a previous aggregate is never passed off as the full data
        if last and (summary or not last.get("summary")):
            return as_list(last)
        src = self._db_export_source(text)
        if src:
            return src
        if last:
            return {"kind": "summary-only",
                    "label": last.get("title") or "the last result"}
        return None

    def _export_command(self, text, low):
        """Natural-language export: all rows or a computed summary, in the
        format the sentence names, from the dataset it names."""
        if not _EXPORT_RE.match(text or ""):
            return None
        body = _EXPORT_RE.sub("", text, count=1).strip(" .?!")
        fmt, _word, mapped, content = _export_format(body)
        if fmt is None:
            return {"status": "abstain", "reason": "no_tool", "tool": "docs",
                    "action": "query",
                    "detail": "I don't write %s exports: the formats I can "
                              "write are XLSX, CSV, PDF, DOCX, Markdown and "
                              "JSON." % _word}
        summary = bool(_EXPORT_METRIC_RE.search(content or "")) and not \
            re.search(r"\b(?:all|everything)\b", content or "", re.I)
        try:
            src = self._export_source(text, summary)
        except Exception as e:
            return {"status": "abstain", "reason": "no_tool", "tool": "docs",
                    "action": "query",
                    "detail": "the data could not be read for export: %s" % e}
        if src and src.get("kind") == "empty-file":
            return {"status": "abstain", "reason": "no_record", "tool": "docs",
                    "action": "query",
                    "detail": "%s holds no records or header to export"
                              % src.get("label")}
        if src and src.get("kind") == "summary-only":
            return {"status": "abstain", "reason": "no_record", "tool": "docs",
                    "action": "query",
                    "detail": "the last result (%s) is a summary, not the "
                              "full data - say 'export this list' to export "
                              "it, or upload/connect the data"
                              % src.get("label")}
        if not src:
            wanted = bool(re.search(
                r"\b(?:csv|xlsx|excel|pdf|json|markdown|md|docx|word|"
                r"spreadsheet|pages|printable|all|everything|data|list|"
                r"average|total|count|summary)\b", body, re.I))
            if body and not wanted:
                return None   # "download the file from the web": not ours
            return {"status": "abstain", "reason": "no_record", "tool": "docs",
                    "action": "query",
                    "detail": "nothing to export yet: upload an XML, CSV or "
                              "JSON file, "
                              "connect a database, or ask for a list first"}
        target = None
        if summary:
            built = _summary_export(src["rows"], src["fields"], content)
            if built is None:
                return {"status": "abstain", "reason": "no_field",
                        "tool": "docs", "action": "query",
                        "detail": "nothing in %s matches that summary - it "
                                  "holds: %s"
                                  % (src["label"],
                                     ", ".join(src["fields"]))}
            headers, rows = built
            target = _conversion_target(content)
            if target:
                headers, rows = _convert_summary(headers, rows, target)
        elif src["kind"] == "list":
            headers, rows = src["headers"], src["raw_rows"]
        else:
            headers = src["fields"]
            rows = [[row.get(h, "") for h in headers] for row in src["rows"]]
        # the row cap is a property of the export, not of the database source:
        # a 60k-row file used to be written in full while a 60k-row table was cut
        truncated = len(rows) > _EXPORT_MAX_ROWS
        if truncated:
            rows = rows[:_EXPORT_MAX_ROWS]
        if summary:
            title = "%s - summary: %s" % (src["label"], content)
        elif src["kind"] == "list":
            # exporting the previous export must not stack "export of" twice
            title = "export of %s" % re.sub(r"^export of\s+", "",
                                           str(src["label"]), flags=re.I)
        else:
            title = "%s - all data" % src["label"]
        payload = {"title": title, "headers": headers,
                   "rows": rows, "summary": summary}
        self._last_export = payload
        self._last_list = payload
        made = self._write_export(fmt)
        counted = ("a summary of %d row%s"
                   % (len(rows), "" if len(rows) == 1 else "s")
                   if summary else
                   "%d record%s" % (len(rows), "" if len(rows) == 1 else "s"))
        value = ("Exported %s from %s as %s: %s."
                 % (counted, src["label"],
                    _EXPORT_LABEL.get(fmt, fmt.upper()),
                    os.path.basename(made["path"])))
        if mapped:
            value += (" A .pages file is not produced; the paginated "
                      "document is a PDF.")
        if src.get("truncated") or truncated:
            value += (" Only the first %d records were written."
                      % _EXPORT_MAX_ROWS)
        if summary and any(str(r[2]).startswith("not available")
                           for r in rows):
            value += (" A requested breakdown is refused in the table: the "
                      "data has no such field.")
        if target:
            value += (" The conversion to %s is applied per row only to a "
                      "money figure whose group is a currency; rates: %s, "
                      "dated %s." % (target, RATE_SOURCE, RATE_DATE))
        return {"status": "done", "tool": "docs", "action": "query",
                "value": value, "downloads": [made],
                "source": src["label"]}

    def _docs_command(self, text, low):
        exported = self._export_command(text, low)
        if exported is not None:
            return exported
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
            # "read that file" after an upload: no path is in the sentence,
            # so read the received file itself rather than routing the words
            # as a records query that finds nothing and lets the web answer.
            if DOCS_READ_FILE_RE.match(text.strip()):
                return self._docs_read_received()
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

    def _personal_memory_question(self, text):
        """A first-person question whose answer may live in the archive.

        Possessive tool questions ("show my reminders") are excluded by
        shape: this only names interrogative first-person turns, which
        the ordinary docs gate deliberately leaves to the tool pipeline.
        """
        low = (text or "").strip().lower()
        if not re.search(
                r"\b(?:i|i'm|i've|i'd|i'll|my|me|mine|we|we're|we've|"
                r"our|us)\b", low):
            return False
        return bool(re.match(
            r"^(?:what|which|who|whom|where|when|why|how|did|do|does|"
            r"is|are|was|were|can|could|would|should|have|has|had|"
            r"i|my|we|our)\b", low))

    def _docs_code_example(self, text):
        """A code question over the loaded archive: answer with a real,
        cited code block instead of handing the turn to the code lane.

        Two sources, in order: a named ingested file is quoted verbatim
        (the person's own material); otherwise the best <pre> example is
        lifted out of the ranked spans and cited to its section. When
        the archive holds no example that answers the question, the
        refusal is one sentence and names the closest construct with
        its citation - never an invented snippet. Returns
        (status, value, span) or None when the turn is not a
        code-over-the-archive question, so every other turn flows
        through the normal consumer path unchanged.

        16/12/2026: the intake veto sent every question containing
        "bash"/"function"/"script" to the code lane, so a person who
        had ingested the Bash manual got silence from it.
        """
        import html as _html
        own = _docs_own_snippet_explanation(text)
        if own is not None:
            return own
        if not text or not _DOC_CODE_RE.search(text):
            return None
        if HOW_WORKS_RE.match(text):
            return None   # "how does X work" belongs to the explain path
        strong = _DOC_CODE_STRONG_RE.search(text) is not None
        if not strong and _DOC_LOCATOR_RE.search(text):
            return None   # locator question: the consumer answers the
                          # bare filename (docs_test "doc question")
        if self.docs is None:
            self._docs_reload()
            if self.docs is None:
                return None
        try:
            _ingest, ce = self._docs_modules()
            spans = ce.ranked_spans(
                text, self.docs["L"], self.docs["ctx"], k=5)
        except Exception:
            return None
        qlow = text.lower()
        qwords = set(_DOC_WORD_RE.findall(qlow))

        def _src(tx, fname):
            # ranked_spans prepends "### <file> (text)" to the chunk, which
            # is not in the ingested document; _docs_source looks the
            # passage up by its position, so retry without the header
            s = self._docs_source(tx, fname)
            if ">" not in s and "\n" in tx:
                s2 = self._docs_source(tx.split("\n", 1)[1], fname)
                if ">" in s2:
                    return s2
            return s

        # the language the person asked for, normalized once: "py" and
        # "python" are the same request, and a request naming a language
        # must never be answered with a block in another one
        _want = _DOC_WANTED_LANG_RE.search(text or "")
        _want = _docs_snippet_lang("", _want.group(1)) if _want else ""

        def _cand_lang(fname, payload, tag=""):
            """The language of one candidate block: its fence tag when it
            has one, else what the content looks like, else the file type."""
            if tag:
                return _docs_snippet_lang(payload, tag)
            ext = os.path.splitext(str(fname))[1].lower()
            if ext == ".py":
                return "python"
            if ext in (".sh", ".bash"):
                return "bash"
            lang = _docs_snippet_lang(payload)
            if lang == "text":
                # a block with no tag and no recognizable code: the file's
                # own kind is the last honest signal (an HTML manual is a
                # shell manual, a Markdown note is prose)
                lang = _DOC_CODE_LANG.get(ext, lang)
            return lang

        # 1. a named ingested file: quote it verbatim
        for path in (self.docs.get("files") or []):
            base = os.path.basename(str(path))
            stem, ext = os.path.splitext(base)
            ext = ext.lower()
            if len(stem) < 3:
                continue
            stem_words = _DOC_WORD_RE.findall(stem.lower())
            named = stem.lower() in qlow or (
                stem_words and
                sum(1 for w in stem_words if w in qwords) >=
                max(1, -(-len(stem_words) * 3 // 5)))   # >=60% of stem
            if not named:
                continue
            if ext in (".html", ".htm", ".pdf", ".doc", ".docx", ".odt",
                       ".rtf", ".xlsx"):
                continue   # markup/binary: extraction below is the honest
                           # route for these (the manual lives here)
            if _want and _DOC_CODE_LANG.get(ext, "text") != _want:
                continue   # a text document is not the code language asked
            try:
                raw = open(path, encoding="utf-8", errors="replace").read()
            except OSError:
                continue
            raw = raw.strip()
            if not raw:
                continue
            note = "your ingested file"
            if len(raw) > 3000:
                raw = raw[:3000].rstrip()
                note = "your ingested file, first 3000 characters"
            block = "```%s\n%s\n```\n\nFrom %s (%s)." % (
                _DOC_CODE_LANG.get(ext, "text"), raw, base, note)
            return ("answer", block, [("", base)])

        # 2. lift the best example out of the WHOLE ingested archive.
        #    ranked spans chunk the corpus: a <pre> can straddle a chunk
        #    boundary and a span that merely mentions the word can supply
        #    an unrelated block, so instead scan every <pre>/fenced block
        #    in every document, keep the section heading that precedes it,
        #    and demand a query-term hit inside the block or its heading.
        # query words are scored by inverse document frequency, so words
        # the USER uses to ask ("example", "code", "give") must not compete
        # with the topic: they are rare in <pre> blocks and used to make
        # "cp example.pot es.po" answer case/trap questions. "for" is a
        # JOIN_STOP word but a construct head ("for loop"), so it stays.
        _INSTR = {"example", "examples", "code", "snippet", "snippets",
                  "give", "make", "write", "create", "get"}
        qw = [w for w in _DOC_WORD_RE.findall(qlow)
              if (w not in JOIN_STOP or w == "for")
              and w != "bash" and w not in _INSTR]

        def _hit(w, hay, toks):
            if w in hay:
                return True
            for t in toks:
                if len(w) >= 5 and t.startswith(w[:5]):
                    return True
                if len(t) >= 5 and w.startswith(t[:5]):
                    return True
            return False

        def _hits(lo, toks):
            return sum(1 for w in qw if _hit(w, lo, toks))

        top = None         # best ranked span: the refusal citation
        for tx, fname in (spans or []):
            if os.path.splitext(str(fname))[1].lower() in (".css", ".js"):
                continue
            body = tx.split("\n", 1)[1] if "\n" in tx else tx
            ss = _hits(body.lower(), _DOC_WORD_RE.findall(body.lower()))
            if top is None or ss > top[0]:
                top = (ss, tx, fname, body)

        best = None        # (score, order, text_block, fname, heading, lang)
        cands = []         # (order, text_block, fname, heading, blow, btoks,
                           #  lang)
        try:
            ctx = (self.docs or {}).get("ctx") or {}
            doc_raw = ctx.get("doc") or b""
            if isinstance(doc_raw, str):
                doc_raw = doc_raw.encode("utf-8", "ignore")
            doc = doc_raw.decode("utf-8", "ignore")
        except Exception:
            doc = ""
        if doc and qw:
            parts = []
            marks = [(m.start(), m.group(1)) for m in
                     re.finditer(r"(?m)^### (.+?) \(text\)", doc)]
            if marks:
                for i, (at, fname) in enumerate(marks):
                    end = marks[i + 1][0] if i + 1 < len(marks) else len(doc)
                    parts.append((fname.strip(), doc[at:end]))
            else:
                parts.append(("", doc))
            heading_re = re.compile(
                r"<h[1-4][^>]*>(.*?)</h[1-4]>|"
                r"^#{1,4}[ \t]+([^\n]+)", re.M | re.S)
            fence_re = re.compile(r"```(\w*)\n(.*?)```", re.S)
            order = 0
            for fname, part in parts:
                ext = os.path.splitext(fname)[1].lower()
                if ext in (".css", ".js", ".png", ".jpg", ".jpeg", ".gif",
                           ".ico", ".woff", ".woff2"):
                    continue
                events = []
                for m in heading_re.finditer(part):
                    h = _html.unescape(_TAG_RE.sub(
                        "", m.group(1) if m.group(1) is not None
                        else (m.group(2) or "")))
                    events.append((m.start(), "h", h.strip()))
                cand = []
                if ext in (".html", ".htm"):
                    for m in _PRE_RE.finditer(part):
                        payload = _html.unescape(
                            _TAG_RE.sub("", m.group(1)))
                        cand.append((m.start(), payload, ""))
                if ext in (".html", ".htm", ".md", ".txt"):
                    for m in fence_re.finditer(part):
                        cand.append((m.start(), m.group(2), m.group(1)))
                if ext in (".py", ".sh", ".bash"):
                    body = part.split("\n", 1)[1] if "\n" in part else part
                    cand.append((0, body, ""))
                events.extend((at, "b", raw) for at, raw, _tag in cand)
                events.sort(key=lambda e: e[0])
                heading = ""
                tags = {at: tag for at, _raw, tag in cand}
                for _at, kind, payload in events:
                    if kind == "h":
                        if payload:
                            heading = payload[:80]
                        continue
                    lang = _cand_lang(fname, payload, tags.get(_at, ""))
                    if _want and lang != _want:
                        continue   # never quote another language as the ask
                    order += 1
                    lines = [ln.rstrip() for ln in payload.splitlines()]
                    while lines and not lines[0].strip():
                        lines.pop(0)
                    while lines and not lines[-1].strip():
                        lines.pop()
                    text_block = "\n".join(lines)
                    if len(text_block) < 10:
                        continue
                    blow = text_block.lower()
                    cands.append((order, text_block, fname, heading, blow,
                                  _DOC_WORD_RE.findall(blow), lang))
        if _want and not any(c[6] == _want for c in cands):
            return None    # the archive has nothing in the language asked
        if cands and qw:
            # inverse-document-frequency scoring: a query word that shows
            # up in most blocks ("file", "script") says nothing about which
            # block answers the question; a rare one does
            df = {w: 0 for w in qw}
            for _o, _tb, _fn, _h, blow, btoks, _lang in cands:
                for w in qw:
                    if _hit(w, blow, btoks):
                        df[w] += 1
            weight = {w: (len(cands) + 1) / (df[w] + 1) for w in qw}
            for o, text_block, fname, heading, blow, btoks, lang in cands:
                hits = sum(weight[w] for w in qw if _hit(w, blow, btoks))
                hsum = 0.0
                if heading:
                    hlow = heading.lower()
                    htoks = _DOC_WORD_RE.findall(hlow)
                    hsum = sum(weight[w] for w in qw if _hit(w, hlow, htoks))
                if hits <= 0 and hsum <= 0:
                    continue
                score = hits + hsum
                if best is None or (score, -o) > best[:2]:
                    best = (score, -o, text_block, fname, heading, lang)
        if best is not None and (strong or best[0] >= 4.0):
            _score, _ord, text_block, fname, heading, lang = best
            lines = text_block.splitlines()
            note = ""
            if len(lines) > 25:
                text_block = "\n".join(lines[:25])
                note = " (first 25 lines)"
            src = "%s > %s" % (fname, heading) if heading else fname
            block = "```%s\n%s\n```\n\nFrom %s%s." % (
                lang, text_block, src, note)
            # the block just shown is the one a later "put that in a fenced
            # block" formats; the language travels with it
            self._last_code = (lang, text_block)
            return ("answer", block, [("", fname)])

        # 3. no example: one-sentence refusal, closest construct cited
        if not strong or not spans:
            return None
        topic = "that"
        mt = _DOC_CODE_TOPIC_RE.search(text)
        if mt and mt.group(1).strip(" .?!"):
            topic = mt.group(1).strip(" .?!")[:60]
        if top is not None and top[0] >= 1:
            _ss, tx, fname, body = top
            first = re.split(r"(?<=[.!?])\s+",
                             _TAG_RE.sub(" ", body).strip())
            first = " ".join((first[0] if first else "").split())[:240]
            return ("answer",
                    "The %s does not include a runnable example for %s — "
                    "the closest it covers is: %s From: %s." % (
                        fname, topic, first, _src(tx, fname)),
                    [(tx, fname)])
        tx, fname = spans[0]
        return ("answer",
                "Nothing in your ingested archive bears on %s, so I have "
                "no example to quote — From: %s." % (topic, _src(tx, fname)),
                [(tx, fname)])

    def _docs_data_files(self):
        """Data files newest-first: a fresh upload outranks an older copy.

        The inbox is read directly, so the file a question is about is
        found even when the archive has not been reloaded into this turn.
        """
        out, seen = [], set()
        # this turn's uploads first (newest first), then the inbox, then any
        # copy that only lives in the archive
        for _name, path in reversed(getattr(self, "_received_sources", [])
                                    or []):
            if (path not in seen
                    and _is_data_file(path)
                    and os.path.isfile(path)):
                out.append(path)
                seen.add(path)
        for _name, path in reversed(self._docs_inbox_files()):
            if (path not in seen
                    and _is_data_file(path)
                    and os.path.isfile(path)):
                out.append(path)
                seen.add(path)
        for f in ((self.docs or {}).get("files") or []):
            f = str(f)
            # the archive can hold thousands of prose pages: a text file is
            # only read as data while it is a received upload or in the
            # inbox, never by scanning every Markdown page for a table
            if (f not in seen
                    and os.path.splitext(f)[1].lower() in DOCS_DATA_EXT
                    and os.path.isfile(f)):
                out.append(f)
                seen.add(f)
        return out

    def _docs_business_answer(self, text):
        """Answer a business question from the newest uploaded data file.

        Records are parsed back from XML/CSV/JSON and from text files that
        hold a table or labelled figures, every figure is arithmetic over
        those records, money is grouped per currency, and the source file is
        cited. A metric the file lacks is a named refusal, so neither the
        databases tool nor the web can answer over data already on file.
        """
        files = self._docs_data_files()
        if not files:
            return None
        data, errors, empty = [], [], []
        for i, f in enumerate(files):
            try:
                root, record_tag, rows, fields, issues = _data_records(f)
            except Exception as e:
                if i == 0:
                    # the newest upload is the subject: a broken one is said
                    # out loud, never skipped in favour of an older file
                    return {"status": "abstain", "reason": "no_field",
                            "tool": "docs", "action": "query",
                            "detail": "%s could not be read: %s"
                                      % (os.path.basename(f), e)}
                errors.append("%s: %s" % (os.path.basename(f), e))
                continue
            if rows:
                data.append((f, record_tag, rows, fields, issues))
            else:
                if i == 0:
                    return {"status": "abstain", "reason": "no_record",
                            "tool": "docs", "action": "query",
                            "detail": "%s holds no records, so there is "
                                      "nothing to answer from."
                                      % os.path.basename(f)}
                empty.append(os.path.basename(f))
        if not data:
            if errors:
                return {"status": "abstain", "reason": "no_field",
                        "tool": "docs", "action": "query",
                        "detail": "the received data could not be read: %s"
                                  % "; ".join(errors[:3])}
            if empty:
                return {"status": "abstain", "reason": "no_record",
                        "tool": "docs", "action": "query",
                        "detail": "%s holds no records, so there is nothing "
                                  "to answer from." % empty[0]}
            return None
        return self._business_from_data(data, text)

    def _business_answer_out(self, name, rows, fields, record_tag, text,
                             block, source_cited, question=""):
        """Record the last data answer and shape the tool response."""
        self._docs_last_data = {"name": name, "records": len(rows),
                                "fields": fields,
                                "record_tag": record_tag,
                                "value": text, "question": question}
        if block is not None:
            # "export that as CSV" after a computed table means that table,
            # not every raw row of the file it was read from
            self._last_list = {"title": block.get("title") or "last answer",
                               "headers": list(block.get("headers") or []),
                               "rows": [list(r) for r in block.get("rows")
                                        or []],
                               "summary": True}
        out = {"status": "done", "tool": "docs", "action": "query",
               "value": text}
        if source_cited:
            # the answer already carries the source line; the field is for
            # the UI's citation card, and the renderer does not repeat a
            # source the text already names
            out["source"] = name
        return out

    def _business_from_data(self, data, text):
        """Answer from any of the parsed data files, newest first.

        The newest upload is the subject, so its refusal is kept as the
        answer of last resort - but it never preempts a figure an older file
        can compute (a customers list arriving after the orders must not
        turn "total sales" into a refusal). When no single file holds both
        sides of the question, files that share a key are joined and the
        merged records are tried before giving up.
        """
        refusal = None
        for i, (f, record_tag, rows, fields, issues) in enumerate(data):
            got = _business_block(os.path.basename(f), record_tag, rows,
                                  fields, text)
            if got is None:
                continue
            body, refused, block = got
            if issues:
                body += "\n\nData quality: " + " ".join(issues)
            if refused:
                if refusal is None:
                    refusal = body
                continue
            if i:
                # the answer comes from an older file than the newest
                # upload: say which one, never let it pass as the new one
                body += "\n\n" + _cite_line(os.path.basename(f), len(rows),
                                            _record_noun(record_tag,
                                                         len(rows)))
            return self._business_answer_out(
                os.path.basename(f), rows, fields, record_tag, body, block,
                bool(_CITE_ASK_RE.search(text or "")) or bool(i),
                question=text)
        for label, f, record_tag, rows, fields in _join_candidates(data):
            got = _business_block(label, record_tag, rows, fields, text)
            if got is None:
                continue
            body, refused, block = got
            if refused:
                continue
            return self._business_answer_out(
                label, rows, fields, record_tag, body, block, True,
                question=text)
        if refusal is not None:
            f = data[0][0]
            return {"status": "done", "tool": "docs", "action": "query",
                    "value": refusal, "source": os.path.basename(f)}
        return None

    def _docs_citation_answer(self, text):
        """The source of the last data answer, when the owner asks for it.

        "Where did you get that?" has no data words in it, so the business
        route cannot see it; this answers from what the previous data answer
        actually read, and stays silent when nothing was answered yet.
        """
        if not _CITE_ASK_RE.search(text or ""):
            return None
        line = self._last_data_citation()
        if not line:
            return None
        return {"status": "done", "tool": "docs", "action": "query",
                "value": line}

    def _last_data_citation(self):
        """The source line for the last data answer, or None.

        Shared by the citation request and the follow-up provenance intent
        ("source?" after a table), so both name the same file and count.
        """
        last = getattr(self, "_docs_last_data", None)
        if not last:
            return None
        noun = _record_noun(last.get("record_tag"), last["records"])
        return _cite_line(last["name"], last["records"], noun)

    def _docs_file_business(self, text):
        """Early route: a business question the received file can answer.

        Runs before record/database routing. None means no data file or no
        business shape, so the ordinary pipeline owns the turn.
        """
        if not _BUSINESS_INTENT_RE.search(text or ""):
            # "where did you get that" names no business words, so a pure
            # citation question is answered from the last data answer here;
            # a question that also asks for figures goes through the
            # business block below, which appends the source when asked
            follow = self._business_followup(text)
            if follow is not None:
                return self._docs_business_answer(follow)
            return self._docs_citation_answer(text)
        if _ledger_spend_owns(text):
            # the record layer owns the owner's own spending, even when a
            # data file is loaded; the file still answers questions about
            # itself (sales, orders, averages)
            return None
        # "compare" and "analysis" are research words, but a comparison of
        # the loaded data is business work: only a remainder that still reads
        # as research ("latest news") sends the turn to that lane.
        analysis = re.sub(r"\b(?:compare|comparison|analys[ey]|analysing)\b",
                          " ", text or "", flags=re.I)
        if (_docs_non_doc_intent(text)
                and not re.search(r"\.(?:xml|csv|json)\b", text or "", re.I)
                and _docs_non_doc_intent(analysis)):
            return None   # code/research lane owns the turn
        if self.docs is None:
            self._docs_reload()
        return self._docs_business_answer(text)

    def _business_followup(self, text):
        """A short follow-up rewritten onto the last business question.

        "and in EUR?", "now by region" and "top products?" carry no business
        noun of their own, so the previous question supplies the metric.
        None means the sentence does not lean on the last answer.
        """
        last = getattr(self, "_docs_last_data", None) or {}
        prev = last.get("question") or ""
        if not prev:
            return None
        t = (text or "").strip().rstrip("?.!").strip().lower()
        lead = r"^(?:and\s+|now\s+|also\s+|what\s+about\s+|what\s+of\s+)*"
        m = re.match(lead + r"(?:in|to)\s+(.+)$", t)
        if m and _conversion_target("in " + m.group(1)):
            base = re.sub(r"\b(?:in|to)\s+[a-z$\u20ac\u00a3\u00a5]{1,12}"
                          r"(?:\s+[a-z]+){0,2}\s*$", "", prev, flags=re.I)
            return ("%s in %s" % (base, m.group(1))).strip()
        m = re.match(lead + r"(?:by|per|grouped\s+by|for\s+each)\s+(.+)$", t)
        if m:
            return "%s by %s" % (prev, m.group(1))
        m = re.match(lead + r"(?:the\s+)?(top|best|highest)\s+(.+)$", t)
        if m:
            return "%s %s" % (m.group(1), m.group(2))
        return None

    def _docs_numeric_answer(self, text):
        """Answer an average question from a structured file in the archive.

        The archive holds the uploaded XML as text, but "average sale" shares
        no word with the tags, so retrieval abstains and (with auto-web on)
        the turn leaves for the open web. Parsing the records back gives the
        figure deterministically: field values are read per record, grouped by
        currency, and cited to the file. A question that cannot be averaged is
        a named refusal, so the web never answers over data already on file.
        """
        if not DOCS_AVERAGE_RE.search(text or ""):
            return None
        if (re.search(r"\bwhat does\b.*\bmean\b", text or "", re.I)
                and not re.search(r"\b(?:average|avg)\b", text or "", re.I)):
            return None   # "what does X mean": a definition, not a figure
        return self._docs_business_answer(text)

    def _docs_answer(self, text, depth=False, memory_only=False):
        """Consumer QA over the loaded archive. Answer/conflict -> response dict;
        abstain -> None with the reason stashed for the final no_tool note."""
        _doc_code = None if memory_only else self._docs_code_example(text)
        if _doc_code is None and _docs_non_doc_intent(text) and COMMAND_QUESTION_RE.match(text or "") is None:
            return None   # code/research lane owns this turn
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
        if not memory_only:
            numeric = self._docs_numeric_answer(text)
            if numeric is not None:
                return numeric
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
        mh = None if _doc_code is not None else HOW_WORKS_RE.match(q)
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
            if _doc_code is not None:
                status, value, span = _doc_code
            elif memory_only:
                status, value, span = ce.answer_memory(
                    q, self.docs.get("doc") or self.docs["ctx"].get("doc"))
            else:
                status, value, span = ce.answer(
                    q, self.docs["L"], self.docs["ctx"], depth=depth)
                if status == "abstain":
                    mstatus, mvalue, mspan = ce.answer_memory(
                        q, self.docs.get("doc") or self.docs["ctx"].get("doc"))
                    if mstatus == "answer":
                        status, value, span = mstatus, mvalue, mspan
        except Exception as e:
            sys.stderr.write("rebar docs answer failed: %s\n" % e)
            self._docs_note = "docs layer error: %s" % e
            return None
        if status == "abstain" and value == "unknown question type":
            # unrouted question shape: answer extractively from retrieved
            # spans (cited) instead of surfacing the routing failure
            status, value, span = self._docs_fallback(q, ce)
        # A command question ("what does `cat` do") is a definition request:
        # the consumer does not route it, and the extractive fallback misses
        # because the manual's defining sentence does not repeat the question's
        # words. Ask the definition engine for that one name instead.
        if status == "abstain":
            m = COMMAND_QUESTION_RE.match(q)
            if m is not None:
                name = m.group(1)
                try:
                    dstatus, dvalue, dspan = ce.answer(
                        "what is %s" % name, self.docs["L"], self.docs["ctx"],
                        depth=False)
                except Exception:
                    dstatus, dvalue, dspan = "abstain", "", None
                if dstatus != "abstain" and dvalue:
                    status, value, span = "answer", dvalue, dspan
        if status == "answer" and value:
            # A definition question is about its SUBJECT. Retrieval can
            # answer on the strength of the language name alone ("python"
            # appears in unittest.md), which is no evidence that the
            # document defines "zorblax". Require one content word of the
            # subject in the cited material; otherwise the definition path
            # (organ) keeps the turn and gives its honest refusal.
            try:
                from organ.consumer.consumer_answer import definition_subject
            except Exception:
                definition_subject = None
            _subj = definition_subject(q) if definition_subject else None
            if _subj:
                _sw = [w for w in re.findall(r"[a-z0-9]{3,}", _subj.lower())
                       if w not in JOIN_STOP
                       and not _LANG_NAME_RE.fullmatch(w)]
                if _sw:
                    _hay = " ".join((
                        str(value), str(span),
                        str(self.docs.get("source") or ""))).lower()
                    _htoks = re.findall(r"[a-z0-9]{3,}", _hay)

                    def _ident(w):
                        # Q12 and Q012 are the same identifier: the archive
                        # pads, the person does not (or the other way round)
                        return re.sub(r"(?<=[a-z])0+(\d)", r"\1", w)

                    def _shares(w):
                        nw = _ident(w)
                        if w in _hay or nw in _hay:
                            return True
                        return any(
                            _ident(t) == nw
                            or (len(w) >= 5 and (t.startswith(w[:5])
                                                 or w.startswith(t[:5])))
                            for t in _htoks)

                    if not any(_shares(w) for w in _sw):
                        status = "abstain"
                        value, span = "no subject match", None
        if status == "abstain" and not memory_only and "code" in q.lower():
            # A code question reaches this layer only because no record tool
            # matched it, and the archive is prose: quoting a manual passage
            # as the answer pretends the passage is the code asked for. The
            # pipeline's code lane owns these turns, so the layer hands the
            # turn back instead of letting the archive overrule it.
            self._docs_note = None
            return None
        if status == "abstain":
            self._docs_note = value
            # a list request ("list all Z series rules") is unambiguous - the
            # docs layer owns it; falling through to a "list" keyword of the
            # shopping tool would answer the wrong question
            # q_list lives in consumer_answer; the flat import path (this
            # layer imports consumer_extract as a bare module) does not
            # re-export it, so resolve it from either module instead of
            # silently dropping every list request to the tool layer
            q_list = getattr(ce, "q_list", None)
            if q_list is None:
                try:
                    from organ.consumer.consumer_answer import q_list
                except Exception:
                    q_list = None
            try:
                if q_list and q_list(q):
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
        # THE ANSWER BOUNDARY.  Everything below composes onto the answer:
        # a summary refusal, the knowledge join.  Render the consumer's
        # value canonically first, so an annotation can never become part of
        # the answer it annotates.  The CTA was read above, while it was
        # still in the value.
        value = _canonical_answer(value)
        note = None
        if want_note:
            note = ("I don't write summaries - this is the grounded "
                    "extract from the archive.")
        # the knowledge join: what the user personally put on record rides
        # along with the document answer, cited - never mixed into it.  It
        # is an annotation, so it travels in `note`, not in `value`.
        try:
            join = self._docs_join(q, value)
            if join:
                note = join if not note else note + "\n" + join
        except Exception as e:
            sys.stderr.write("rebar docs join failed: %s\n" % e)
        # keep the passages this answer was built from, exactly as retrieved:
        # the span text with the file/section its citation names, and nothing
        # the answer did not actually show
        _spans = (span if isinstance(span, list)
                  else [span] if isinstance(span, tuple) else [])
        try:
            import cited_material as _cited
            _srcs = (src if isinstance(src, list)
                     else [src] if src else [])
            _pairs, _cites = [], []
            for _i, _s in enumerate(_spans):
                if isinstance(_s, tuple) and len(_s) >= 2:
                    _pairs.append((_s[0], _s[1], "",
                                   self._span_evidence(_s) or {}))
                    _cites.append(_srcs[_i] if _i < len(_srcs) else "")
            _cited.note_archive(q, _pairs, _cites, answer_text=value)
        except Exception:
            pass
        out = {"status": "done" if status == "answer" else "conflict",
               "tool": "docs", "action": "query", "value": value,
               "source": src}
        # exact retrieved passage(s) behind the citation: the organ hit keeps
        # doc_id/version/start/end/section and the section text, so a verifier
        # reads the real source instead of reconstructing it from the folder.
        _evidence = self._docs_evidence(q, ce, _spans, src)
        if _evidence:
            out["source_text"] = _evidence[0]["text"]
            out["evidence"] = _evidence
        if note:
            out["note"] = note
        return out

    def _docs_fallback(self, q, ce):
        """Extractive fallback for question shapes consumer_extract does not
        route (it abstains "unknown question type", consumer_extract.py:213):
        retrieve the top spans and quote the sentences sharing content words
        with the question. Returns (status, value, span) in answer()'s
        shape, or a named abstention when retrieval yields nothing usable."""
        if getattr(ce, "ranked_spans", None) is None:
            return ("abstain",
                    "unknown question type (no retrieval path)", None)
        try:
            spans = ce.ranked_spans(q, self.docs["L"], self.docs["ctx"], k=5)
        except Exception:
            spans = []
        if not spans:
            return ("abstain",
                    "unknown question type: no document retrieved", None)
        stop = {"what", "which", "when", "where", "who", "with", "from",
                "that", "this", "about", "does", "have", "been", "were"}
        words = [w for w in re.findall(r"[a-z0-9]{4,}", q.lower())
                 if w not in stop]
        # Score every candidate sentence by how many question words it
        # shares before picking: the first span retrieved is not always the
        # one that answers ("what time does the harbour release train leave"
        # retrieved the Bash manual above the note that says it, and a lone
        # shared "time" beat four shared words). Ties keep retrieval order.
        cands = []
        for rank, span in enumerate(spans):
            tx, fname = span
            body = tx.split("\n", 1)[1] if "\n" in tx else tx
            for s in re.split(r"(?<=[.!?])\s+", body.replace("\n", " ")):
                s = s.strip()
                if not s:
                    continue
                low_s = s.lower()
                score = sum(1 for w in words if w in low_s)
                if score:
                    cands.append((score, -rank, s, span))
        cands.sort(key=lambda c: (c[0], c[1]), reverse=True)
        picked = [c[2] for c in cands[:3]]
        used = [c[3] for c in cands[:3]]
        if not picked:
            return ("abstain",
                    "unknown question type: retrieved spans share no "
                    "sentence with the question", None)
        return ("answer", " ".join(picked)[:600], used)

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
                    # whole rendered answer (markdown headers stripped:
                    # the scorer was trained on clean sentences)
                    _body = "\n".join(
                        ln for ln in value.strip().splitlines()
                        if not ln.startswith("#")
                        and not ln.startswith("*from"))
                    span = re.split(r"(?<=[.!?])\s", _body.strip())[0]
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

    def _docs_diagram(self, text):
        """A diagram request over the archive: the grounded extract for the
        subject becomes a mermaid outline (topic -> its sentences). An
        anaphor tail ("make a diagram explaining it") diagrams the last
        answered topic; no topic, no match, or a thin extract is an honest
        abstain - the model never invents diagram content."""
        if _docs_non_doc_intent(text) and COMMAND_QUESTION_RE.match(text or "") is None:
            return None   # code/research lane owns this turn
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
