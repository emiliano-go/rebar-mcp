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
    # cap there); read the module's own attribute map rather than getattr().
    # In the MCP server process `rebartools.tool_ctl` is the proxy module:
    # getattr() would issue a sessionless rebar_engine_attr call back into
    # this very server and fail with "a session is required".
    tc = sys.modules.get("rebartools.tool_ctl")
    cap = vars(tc).get("DOCS_MAX_FILES") if tc is not None else None
    return cap if isinstance(cap, int) else DOCS_MAX_FILES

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
