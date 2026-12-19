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

from tools.docs_business import (
    _conversion_target,
)

from tools.docs_business_block import (
    _EXPORT_LABEL,
    _EXPORT_MAX_ROWS,
    _EXPORT_METRIC_RE,
    _EXPORT_RE,
    _convert_summary,
    _export_format,
    _summary_export,
)

from tools.docs_patterns import (
    DOCS_ALL_RE,
    DOCS_ANSWER_RE,
    DOCS_BARE_RE,
    DOCS_FORGET_ONE_RE,
    DOCS_FORGET_RE,
    DOCS_RE,
    DOCS_READ_FILE_RE,
    DOCS_SAVE_RE,
)

class DocsCommandsMixin:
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
        truncated = len(rows) > _export_row_cap()
        if truncated:
            rows = rows[:_export_row_cap()]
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
                      % _export_row_cap())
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

def _export_row_cap():
    # the historical patch point is tools.docs_layer._EXPORT_MAX_ROWS
    module = sys.modules.get("tools.docs_layer")
    return getattr(module, "_EXPORT_MAX_ROWS", _EXPORT_MAX_ROWS)
