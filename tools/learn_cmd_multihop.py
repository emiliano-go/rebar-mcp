"""Learn Cmd (ToolCtl mixin)."""
import copy
import json
import os
import re

from core_py.shared import (CREATE_VERBS, DELETE_VERBS, EDIT_VERBS,
                     QUANTITY_RX, QUERY_VERBS, _ABSENT, _noun_rx, _now_iso,
                     pure_confirm, pure_decline)
from core_py import rebar_access# noqa: F401

from core_py.shared import (HOSTILE_RE, LEARN_DECLINE, NO_STOCK_ADVICE, SECRET_RE, _verb_hit, _vocabulary, aggregate_plan, names_the_store, qualifier_word, subject_word)
from organ import grounding


LEARN_TEACH_QUOTED_RE = re.compile(
    r'^"([^"]{2,60})"\s+(?:means|is)\s+(.{2,60})[.?!]*$', re.I)


LEARN_MEANS_RE = re.compile(
    r"^(.{2,60}?)\s+means\s+(?:the\s+|called\s+|aka\s+)?(.{2,60})[.?!]*$", re.I)


LEARN_QUERY_RE = re.compile(
    r"^what does (.{2,60}?) mean\b[?.!]*$", re.I)


LEARN_LIST_RE = re.compile(
    r"^(?:list|show)\s+(?:my\s+)?(?:aliases|learned|teachings)\b", re.I)


# A comma followed by an explicit request verb starts a second request. The
# verb is what makes it safe: "add milk, eggs and bread" is still one list of
# items, while "add milk, remove eggs" is two requests and used to be read as
# one delete, which removed the milk. Longest verb first so "how much" wins
# over "how".
_COMPOUND_COMMA_RE = re.compile(
    r",\s+(?=(?:%s)\b)" % "|".join(
        re.escape(v) for v in sorted(
            set(CREATE_VERBS + DELETE_VERBS + EDIT_VERBS + QUERY_VERBS),
            key=len, reverse=True)),
    re.I)

# A half that opens with one of these is a fronted context phrase, not a
# request: "to my shopping list, add milk" and "with Ana at 2pm, schedule a
# meeting" modify the request that follows. Routing alone sees a tool in them
# (and "list" even reads as a query verb), so the splitter has to look at the
# shape, not the score.
_CONTEXT_LEAD_RE = re.compile(
    r"^(?:to|with|for|on|in|at|from|about|by|of|regarding|as for|"
    r"when|after|before|during|under|over)\b", re.I)


LEARN_FORGET_RE = re.compile(
    r'^forget (?:the\s+)?alias (?:for\s+)?["\']?(.{2,60}?)["\']?[?.!]*$', re.I)

# Same intent across the inflections the strict pattern misses ("what did we
# just talk about"): the strict one keeps owning the canonical phrasings.
_LEARN_SESSION_GATE = re.compile(
    r"^(?:what did |what have )(?:we|i|you)(?: just)?(?: talk| talked| discuss|"
    r" discussed| say| said| ask| asked)(?: about)?\b", re.I)

LEARN_SESSION_RE = re.compile(
    r"^(?:what did i (?:just )?say|what did i ask|what did we (?:just )?"
    r"(?:talk about|discuss|say)|what have we (?:talked about|discussed|said)|"
    r"session context|(?:what did )?we (?:just )?(?:talked|discussed) about|what did you just say|"
    r"what was (?:the )?last thing(?: i said)?|chat history)\b[?.!]*$",
    re.I)


PAST_RE = re.compile(
    r"\b(?:what|which)\s+(?:was|were)\b.*\bbefore\b"
    r"|\bwhat\s+did\b.*\buse[ds]?\s+to\s+be\b"
    r"|\bwhat\s+used\s+to\s+be\b"
    r"|\b(?:what|which)\s+(?:was|were)\b.*\bprevious(?:ly)?\b")


# The language word may sit between "this" and "code": "explain this python
# code: ..." is the same request as "explain this code: ...".
EXPLAIN_CODE_RE = re.compile(
    r"^\s*explain\s+(?:me\s+)?(?:this\s+|the\s+)?"
    r"(?:(?:python|bash|shell|sh|javascript|js|ruby|perl|java|rust|go|"
    r"c|c\+\+)\s+)?"
    r"(?:code|snippet|script|program|function|loop)\b\s*:?\s*(.*)$",
    re.I | re.S)

# "put the code in a fenced block tagged python" is a formatting instruction
# about the code already in the conversation, not a request for new code.
FORMAT_CODE_RE = re.compile(
    r"^\s*(?:put|wrap|format|render|show)\s+(?:the|that|this|my)?\s*"
    r"code\b[^.]{0,40}?\b(?:fenced|fence|code\s+block|block)\b"
    r"(?:[^.]{0,20}?\b(?:tagged|as|in|with)\s+"
    r"(python|bash|sh|shell|javascript|js|text))?\s*[.!?]*\s*$", re.I)

# A snippet that is already fenced is quoted as it is: wrapping it again
# produced a block inside a block (```` ```python ```` around ```` ```python ````).
_FENCE_RE = re.compile(r"^```(\w*)\n(.*?)```\s*$", re.S)

class LearnMultihopMixin:
    def _multihop_answer(self, text):
        """Context-dependent sales queries resolved through the facts graph.

        "Give me the sales of Solar's provider" needs two reads the
        single-step paths cannot make: Solar's provider is Solaris LTD
        (a taught relation), and Solaris LTD's sales are the sum over
        its invoice records. This walks the facts store as a graph
        (alias edges from plain titles, relation edges from possessive
        titles), resolving each hop - with alias expansion when a
        direct edge is missing - then sums invoices for the final
        entity. Every hop is returned in `rationale` citing the record
        it came from; a missing, ambiguous, or cyclic link abstains
        naming the step that stopped, never guessing the entity.
        Query shape only: "the sales|revenue|turnover|income of <chain>".
        Returns None when the text is not that shape.
        """
        _text0 = (text or "").strip()
        _cmp = re.match(r"^which (?:has|had) more (?:sales|revenue|"
                        r"turnover|income),?\s+(.+?)\s+or\s+(.+?)\s*\??$",
                        _text0, re.I)
        if _cmp:
            _ra = self._multihop_answer("sales of " + _cmp.group(1).strip())
            _rb = self._multihop_answer("sales of " + _cmp.group(2).strip())
            _both = ((_ra or {}).get("rationale") or []) \
                + ((_rb or {}).get("rationale") or [])
            if not _ra or not _rb or _ra.get("status") != "done" \
                    or _rb.get("status") != "done":
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _both,
                        "note": "could not resolve both sides of the "
                                "comparison"}
            _sa, _sb = _ra["records"][0]["sales"], _rb["records"][0]["sales"]
            _win = _ra if _sa >= _sb else _rb
            _lose = _sb if _win is _ra else _sa
            _ent = _win["records"][0]["entity"]
            _tx = lambda s: str(s).replace("\\", " ") \
                .replace("_", "\\_").replace("&", "\\&") \
                .replace("$", "\\$")
            _ans = ("Of the two, $\\text{%s}$ is higher: $\\$%s$ "
                    "against $\\$%s$." % (_tx(_ent),
                                         _win["records"][0]["sales"],
                                         _lose))
            _warns = (_ra.get("warnings") or []) + (_rb.get("warnings") or [])
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            return {"status": "done", "tool": "invoices",
                    "action": "compare",
                    "records": [_ra["records"][0], _rb["records"][0]],
                    "rationale": _both, "source": "multihop",
                    "evidence": {"source": "multihop",
                                 "archives":
                                     (_ra.get("evidence") or {})
                                     .get("archives", [])
                                     + (_rb.get("evidence") or {})
                                     .get("archives", []),
                                 "entity": _ent},
                    "note": "comparison", "answer": _ans}
        _diff = re.match(r"^how much more (?:sales|revenue|turnover|"
                         r"income) of (.+?)\s+than\s+(.+?)\s*\??$",
                         _text0, re.I) or re.match(
            r"^how much more (?:sales|revenue|turnover|income) "
            r"(?:do|does) (.+?) have than (.+?)\s*\??$", _text0, re.I)
        if _diff:
            _ra = self._multihop_answer("sales of "
                                        + _diff.group(1).strip())
            _rb = self._multihop_answer("sales of "
                                        + _diff.group(2).strip())
            _both = ((_ra or {}).get("rationale") or []) \
                + ((_rb or {}).get("rationale") or [])
            if not _ra or not _rb or _ra.get("status") != "done" \
                    or _rb.get("status") != "done":
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _both,
                        "note": "could not resolve both sides of the "
                                "difference"}
            _sa = _ra["records"][0]["sales"]
            _sb = _rb["records"][0]["sales"]
            _ea, _eb = (_ra["records"][0]["entity"],
                        _rb["records"][0]["entity"])
            _tx = lambda s: str(s).replace("\\", " ") \
                .replace("_", "\\_").replace("&", "\\&") \
                .replace("$", "\\$")
            _ans = ("$\\text{%s}$ exceeds $\\text{%s}$ by $\\$%s$ "
                    "($\\$%s$ against $\\$%s$)."
                    % (_tx(_ea), _tx(_eb), abs(_sa - _sb),
                       _sa, _sb))
            _warns = (_ra.get("warnings") or []) \
                + (_rb.get("warnings") or [])
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            _res = {"status": "done", "tool": "invoices",
                    "action": "compare",
                    "records": [_ra["records"][0], _rb["records"][0]],
                    "rationale": _both, "source": "multihop",
                    "evidence": {"source": "multihop",
                                 "archives":
                                     (_ra.get("evidence") or {})
                                     .get("archives", [])
                                     + (_rb.get("evidence") or {})
                                     .get("archives", []),
                                 "entity": _ea},
                    "note": "difference", "answer": _ans}
            if _warns:
                _res["warnings"] = _warns
            return _res
        _ratio = re.match(
            r"^(?:sales|revenue) of (.+?)\s+as a percentage of\s+"
            r"(?:sales|revenue) of (.+?)\s*\??$", _text0, re.I) \
            or re.match(r"^what is the share of (.+?) in (.+?)\s*\??$",
                        _text0, re.I)
        if _ratio:
            _ra = self._multihop_answer("sales of "
                                        + _ratio.group(1).strip())
            _rb = self._multihop_answer("sales of "
                                        + _ratio.group(2).strip())
            _both = ((_ra or {}).get("rationale") or []) \
                + ((_rb or {}).get("rationale") or [])
            if not _ra or not _rb or _ra.get("status") != "done" \
                    or _rb.get("status") != "done":
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _both,
                        "note": "could not resolve both sides of the "
                                "ratio"}
            _sa, _sb = _ra["records"][0]["sales"], _rb["records"][0]["sales"]
            _ea, _eb = (_ra["records"][0]["entity"],
                        _rb["records"][0]["entity"])
            _tx = lambda s: str(s).replace("\\", " ") \
                .replace("_", "\\_").replace("&", "\\&") \
                .replace("$", "\\$")
            _pct = (100.0 * _sa / _sb) if _sb else 0.0
            _ans = ("$\\text{%s}$ is $%.1f\\%%$ of $\\text{%s}$ "
                    "($\\$%s$ of $\\$%s$)."
                    % (_tx(_ea), _pct, _tx(_eb), _sa, _sb))
            _warns = (_ra.get("warnings") or []) \
                + (_rb.get("warnings") or [])
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            _res = {"status": "done", "tool": "invoices",
                    "action": "compare",
                    "records": [_ra["records"][0], _rb["records"][0]],
                    "rationale": _both, "source": "multihop",
                    "evidence": {"source": "multihop",
                                 "archives":
                                     (_ra.get("evidence") or {})
                                     .get("archives", [])
                                     + (_rb.get("evidence") or {})
                                     .get("archives", []),
                                 "entity": _ea},
                    "note": "ratio", "answer": _ans}
            if _warns:
                _res["warnings"] = _warns
            return _res
        _setm = re.match(r"^(?:what are the |give me the |show me the |"
                         r"tell me the )?total\s+(?:sales|revenue|"
                         r"turnover|income)\s+of\s+(.+?)\s*\??$",
                         _text0, re.I)
        if _setm and " and " in _setm.group(1):
            _sides = [s.strip() for s in _setm.group(1).split(" and ")
                      if s.strip()]
            _res = [self._multihop_answer("sales of " + s) for s in _sides]
            _steps = []
            for _r in _res:
                _steps += ((_r or {}).get("rationale") or [])
            if not all(_r and _r.get("status") == "done" for _r in _res):
                return {"status": "abstain", "reason": "nonexistent",
                        "tool": "invoices", "rationale": _steps,
                        "note": "could not resolve every side of the "
                                "total"}
            _tot = sum(_r["records"][0]["sales"] for _r in _res)
            _n = sum(_r["records"][0].get("invoices", 0) for _r in _res)
            _ents = " + ".join(_r["records"][0]["entity"] for _r in _res)
            _warns = []
            for _r in _res:
                _warns += (_r.get("warnings") or [])
            _ans = ("The combined sales total $\\$%s$ across %d "
                    "record(s) (%s). %s"
                    % (_tot, _n, _ents, " ".join(_steps)))
            if _warns:
                _ans += "\n" + "\n".join(
                    "Warning: %s" % w.get("detail", "") for w in _warns)
            _result = {"status": "done", "tool": "invoices",
                       "action": "query",
                       "records": [{"entity": _ents, "sales": _tot,
                                    "invoices": _n}],
                       "rationale": _steps, "source": "multihop",
                       "evidence": {"source": "multihop",
                                    "archives": ["facts.json",
                                                 "invoices.json"],
                                    "entity": _ents},
                       "note": "%d record(s) combined" % _n,
                       "answer": _ans}
            if _warns:
                _result["warnings"] = _warns
            return _result
        m = re.match(r"^(?:give me|show me|tell me|what are|what is|"
                     r"how much are|how much is)?\s*the\s+"
                     r"(sales|revenue|turnover|income)\s+of\s+(.+?)\s*\??$",
                     (text or "").strip(), re.I)
        if not m:
            m = re.match(r"^(sales|revenue|turnover|income)\s+of\s+"
                         r"(.+?)\s*\??$", (text or "").strip(), re.I)
        if not m:
            return None
        rhs = m.group(2).strip()
        _win = None
        _MONTHS = ["january", "february", "march", "april", "may",
                   "june", "july", "august", "september", "october",
                   "november", "december"]
        _MN = ("january|february|march|april|may|june|july|august|"
               "september|october|november|december")

        def _range_win(lo_y, lo_m, hi_y, hi_m, label):
            return {"month": None, "year": None,
                    "lo": "%04d-%02d-01" % (lo_y, lo_m),
                    "hi": "%04d-%02d-01" % (hi_y, hi_m), "label": label}

        _bet = re.search(r"\s+between\s+(%s)(?:\s+(\d{4}))?\s+and\s+"
                         r"(%s)(?:\s+(\d{4}))?\s*\??$"
                         % (_MN, _MN), rhs, re.I)
        _sin = re.search(r"\s+since\s+(%s)(?:\s+(\d{4}))?\s*\??$"
                         % _MN, rhs, re.I)
        _qtr = re.search(r"\s+in\s+q([1-4])(?:\s+(\d{4}))?\s*\??$",
                         rhs, re.I)
        _rel = re.search(r"\s+(last month|this month|this year|"
                         r"in\s+(\d{4}))\s*\??$", rhs, re.I)
        _wm = re.search(r"\s+in\s+(%s)(?:\s+(\d{4}))?\s*\??$" % _MN,
                        rhs, re.I)
        if _bet:
            import datetime as _dt
            _y1 = int(_bet.group(2) or _dt.date.today().year)
            _y2 = int(_bet.group(4) or _y1)
            _m1 = _MONTHS.index(_bet.group(1).lower()) + 1
            _m2 = _MONTHS.index(_bet.group(3).lower()) + 1
            _hy, _hm = (_y2 + 1, 1) if _m2 == 12 else (_y2, _m2 + 1)
            _win = _range_win(_y1, _m1, _hy, _hm,
                              "between %s and %s"
                              % (_bet.group(1).title(),
                                 _bet.group(3).title()))
            rhs = rhs[:_bet.start()].strip()
        elif _sin:
            import datetime as _dt
            _y = int(_sin.group(2) or _dt.date.today().year)
            _m = _MONTHS.index(_sin.group(1).lower()) + 1
            _win = {"month": None, "year": None,
                    "lo": "%04d-%02d-01" % (_y, _m), "hi": None,
                    "label": "since %s %d" % (_sin.group(1).title(), _y)}
            rhs = rhs[:_sin.start()].strip()
        elif _qtr:
            import datetime as _dt
            _y = int(_qtr.group(2) or _dt.date.today().year)
            _q = int(_qtr.group(1))
            _lm = 3 * _q - 2
            _hy, _hm = ((_y + 1, 1) if _q == 4 else (_y, _lm + 3))
            _win = _range_win(_y, _lm, _hy, _hm,
                              "Q%d %d" % (_q, _y))
            rhs = rhs[:_qtr.start()].strip()
        elif _rel:
            import datetime as _dt
            _today = _dt.date.today()
            _kind = _rel.group(1).lower()
            if _kind == "last month":
                _y, _m = ((_today.year - 1, 12) if _today.month == 1
                          else (_today.year, _today.month - 1))
                _win = {"month": _m, "year": str(_y),
                        "label": "last month (%s %d)"
                                 % (_MONTHS[_m - 1].title(), _y)}
            elif _kind == "this month":
                _win = {"month": _today.month, "year": str(_today.year),
                        "label": "this month (%s %d)"
                                 % (_MONTHS[_today.month - 1].title(),
                                    _today.year)}
            elif _kind == "this year":
                _win = {"month": None, "year": str(_today.year),
                        "label": "this year"}
            else:
                _win = {"month": None, "year": _rel.group(2),
                        "label": "in " + _rel.group(2)}
            rhs = rhs[:_rel.start()].strip()
        elif _wm:
            _win = {"month": _MONTHS.index(_wm.group(1).lower()) + 1,
                    "year": _wm.group(2),
                    "label": _wm.group(1).title()
                             + ((" " + _wm.group(2)) if _wm.group(2)
                                else "")}
            rhs = rhs[:_wm.start()].strip()
        segs = [s.strip() for s in rhs.split("'s ") if s.strip()]
        if not segs:
            return None
        subject, relations = segs[0], segs[1:]
        if len(relations) > 4:
            relations = relations[:8]
        try:
            facts = self._read("facts")
        except Exception:
            return None
        # relation synonyms fold to one canonical edge name, both when
        # the fact is stored and when the question asks ("vendor" taught,
        # "provider" asked must still resolve)
        try:
            from tools.multisource import RELATION_CANONICAL as rel_norm
        except Exception:
            from multisource import RELATION_CANONICAL as rel_norm
        rel_norm = dict(rel_norm, **{"parent company": "parent"})

        def _rel(w):
            w = w.strip().lower()
            return rel_norm.get(w, w)

        edges, alias = {}, {}
        for r in facts or []:
            title = str(r.get("title", "")).strip()
            value = str(r.get("value", "")).strip()
            if not title or not value:
                continue
            pm = re.match(r"^(.+?)'s\s+(.+)$", title, re.I)
            if pm:
                key = (pm.group(1).strip().lower(),
                       _rel(pm.group(2)))
                edges.setdefault(key, []).append((value, title))
            else:
                alias.setdefault(title.lower(), []).append((value, title))

        # File evidence via the unified source reader (CSV/JSON/
        # Markdown/text/PDF/SQLite under documents/): provider edges
        # merge into the same edge list as taught facts - a fact and
        # a file disagreeing is ambiguous, not a coin flip - and
        # sales rows sum alongside invoice records, each source's
        # count and cited files stated in the rationale.
        csv_sales = []   # {"cite", "texts", "amount"} from multisource
        csv_names = []
        try:
            try:
                from tools.multisource import scan as _scan_sources
            except Exception:
                from multisource import scan as _scan_sources
            _src_meta = {}
            _edges, csv_sales, csv_names = _scan_sources(
                getattr(self, "data", "") or "",
                databases=getattr(self, "databases", None),
                meta=_src_meta)
            for ev, pc, pv, cite in _edges:
                edges.setdefault((ev.lower(), _rel(pc)),
                                 []).append((pv, cite))
        except Exception:
            csv_sales = []

        def uniq(pairs):
            seen, out = set(), []
            for v, t in pairs:
                if v.lower() not in seen:
                    seen.add(v.lower())
                    out.append((v, t))
            return out

        def abstain(reason, steps, note, warnings=None, actions=None):
            r = {"status": "abstain", "reason": reason,
                 "tool": "invoices", "rationale": steps, "note": note}
            if warnings:
                r["warnings"] = warnings
            if actions:
                r["actions"] = actions
            if warnings or actions:
                ans = note
                if actions:
                    ans += (". Which did you mean? Tap an option "
                            "below, or tell me by name.")
                if warnings:
                    ans += "\n" + _warn_section(warnings)
                r["answer"] = ans
            return r

        def _conflict(detail, values, sources):
            return [{"kind": "conflict", "detail": detail,
                     "values": list(values), "sources": list(sources)}]

        def _tex(s):
            return (str(s).replace("\\", " ").replace("_", "\\_")
                    .replace("&", "\\&").replace("$", "\\$"))

        def _warn_section(ws):
            """Human-visible mismatch block for the answer text:
            one line per disagreeing source, values in LaTeX."""
            lines = []
            for w in ws or []:
                if w.get("kind") in ("conflict", "duplicate-amount"):
                    lines.append("Warning: your records mismatch:")
                    vals = w.get("values") or []
                    srcs = w.get("sources") or []
                    paired = len(srcs) == len(vals)
                    for i in range(max(len(srcs), len(vals))):
                        v = vals[i] if i < len(vals) else "?"
                        if isinstance(v, (int, float)):
                            vs = "\\$%s" % (format(int(v), ",")
                                            if float(v).is_integer()
                                            else v)
                        else:
                            vs = "$\\text{%s}$" % _tex(v)
                        if paired:
                            lines.append("- $\\text{%s}$ says %s"
                                         % (_tex(srcs[i]), vs))
                        else:
                            lines.append("- %s" % vs)
                    if not srcs:
                        lines.append("- %s" % w.get("detail", ""))
                else:
                    lines.append("Warning: %s" % w.get("detail", ""))
            return "\n".join(lines)

        def _win_suffix():
            if not _win:
                return ""
            lab = _win.get("label", "")
            if lab.startswith(("last month", "this month", "this year",
                               "since ", "between ")):
                return " " + lab.split(" (")[0]
            if lab.startswith("in "):
                return " " + lab
            return " in " + lab

        def _ambig_actions(values, make_text):
            """Choice buttons for an ambiguous resolution: each carries
            the full resolved query as its text, so a chat surface
            renders them as tappable options and sending one simply
            re-asks that resolved question."""
            return [{"id": "ambig-%d" % i,
                     "label": "Use $\\text{%s}$" % _tex(v),
                     "action": "resolve_choice", "text": make_text(v)}
                    for i, v in enumerate(values)]

        # Similarity resolution for untaught names ("Solar" ~ "Solaris
        # LTD"): candidates from fact subjects/values and invoice
        # titles; a distinctive token that is a prefix of, or within
        # one slip of, a candidate token scores a match. Only a unique
        # best candidate resolves - ties abstain naming the rivals.
        # Inferred hops are labelled as inference, never as records.
        try:
            invoices = self._read("invoices") or []
        except Exception:
            invoices = []
        universe = []
        for r in facts or []:
            title = str(r.get("title", "")).strip()
            pm = re.match(r"^(.+?)'s\s+.+$", title, re.I)
            universe.append(pm.group(1).strip() if pm else title)
            if r.get("value"):
                universe.append(str(r["value"]))
        for r in invoices:
            t = re.sub(r"\s+(invoice|inv|bill)\b.*$", "",
                       str(r.get("title") or ""), flags=re.I).strip()
            t = re.sub(r"(?:\s+[A-Z])+$", "", t).strip()
            if t:
                universe.append(t)
        # one display form per lowercase name: "Solaris LTD" (invoice
        # title) and "solaris ltd" (fact subject) are the same entity,
        # not two ambiguous candidates
        universe.extend(csv_names)
        universe = list({u.lower(): u for u in universe if u}.values())
        _SUFFIX = {"ltd", "limited", "group", "holdings", "inc", "corp",
                   "llc", "company", "co", "the"}

        def _distinct(s):
            return [w for w in re.findall(r"[a-zà-ÿ]+", s.lower())
                    if w not in _SUFFIX]

        def _fuzzy(name):
            qtoks = _distinct(name)
            if not qtoks:
                return []
            scored = {}
            for cand in set(universe):
                if cand.lower() == name.lower():
                    continue
                sc = 0
                for q in qtoks:
                    for c in _distinct(cand):
                        if len(q) >= 4 and (c.startswith(q)
                                            or q.startswith(c)):
                            sc = max(sc, 3)
                        elif self._lev_le(q, c, 1 if len(c) < 6 else 2):
                            sc = max(sc, 2)
                if len(name) >= 4 \
                        and cand.lower().startswith(name.lower()):
                    sc = max(sc, 3)
                if sc:
                    scored[cand] = sc
            if not scored:
                return []
            top = max(scored.values())
            return sorted(e for e, s in scored.items() if s == top)

        steps = []
        current = subject
        visited = {current.lower()}
        for _ri, rel in enumerate(relations):
            rel = _rel(rel)
            cands = uniq(edges.get((current.lower(), rel), []))
            if not cands:
                avails = uniq(alias.get(current.lower(), []))
                if len(avails) == 1 \
                        and avails[0][0].lower() != current.lower():
                    steps.append("%s is %s (your record: '%s')"
                                 % (current, avails[0][0], avails[0][1]))
                    current = avails[0][0]
                    cands = uniq(edges.get((current.lower(),
                                            rel), []))
            if not cands:
                fw = _fuzzy(current)
                if len(fw) == 1 and fw[0].lower() != current.lower() \
                        and fw[0].lower() not in visited:
                    steps.append("inferred: %s ≈ %s (name similarity; "
                                 "no taught record)" % (current, fw[0]))
                    current = fw[0]
                    visited.add(current.lower())
                    cands = uniq(edges.get((current.lower(), rel), []))
                elif len(fw) > 1:
                    steps.append("%s matches several names: %s"
                                 % (current, ", ".join(fw)))
                    return abstain(
                        "nonexistent", steps,
                        "%s is ambiguous" % current,
                        warnings=_conflict(
                            "%s matches several entities by similarity"
                            % current, fw, ["inferred (no taught record)"]),
                        actions=_ambig_actions(
                            fw, lambda v: "sales of %s%s%s" % (
                                v, "".join("'s " + r
                                           for r in relations[_ri + 1:]),
                                _win_suffix())))
            if not cands:
                steps.append("no record of %s's %s" % (current, rel))
                return abstain("nonexistent", steps,
                               "no record of %s's %s" % (current, rel))
            if len(cands) > 1:
                steps.append("%s's %s is recorded two ways: %s"
                             % (current, rel,
                                ", ".join(v for v, _ in cands)))
                return abstain(
                    "nonexistent", steps,
                    "%s's %s is ambiguous" % (current, rel),
                    warnings=_conflict(
                        "%s's %s disagrees across sources"
                        % (current, rel),
                        [v for v, _ in cands], [t for _, t in cands]),
                    actions=_ambig_actions(
                        [v for v, _ in cands],
                        lambda v: "sales of %s%s%s" % (
                            v, "".join("'s " + r
                                       for r in relations[_ri + 1:]),
                            _win_suffix())))
            nxt, title = cands[0]
            steps.append("%s's %s is %s (your record: '%s')"
                         % (current, rel, nxt, title))
            current = nxt
            if current.lower() in visited:
                steps.append("the chain cycles back to %s" % current)
                return abstain("nonexistent", steps,
                               "the reference chain cycles at %s" % current)
            visited.add(current.lower())
        # alias-resolve the final entity ("sales of Solar"): taught
        # edges first, then a unique similarity inference
        for _ in range(8):
            avails = uniq(alias.get(current.lower(), []))
            if not avails:
                fw = _fuzzy(current)
                if len(fw) == 1 and fw[0].lower() != current.lower() \
                        and fw[0].lower() not in visited:
                    steps.append("inferred: %s ≈ %s (name similarity; "
                                 "no taught record)" % (current, fw[0]))
                    visited.add(fw[0].lower())
                    current = fw[0]
                    continue
                if len(fw) > 1:
                    steps.append("%s matches several names: %s"
                                 % (current, ", ".join(fw)))
                    return abstain(
                        "nonexistent", steps,
                        "%s is ambiguous" % current,
                        warnings=_conflict(
                            "%s matches several entities by similarity"
                            % current, fw,
                            ["inferred (no taught record)"]),
                        actions=_ambig_actions(
                            fw, lambda v: "sales of %s%s"
                            % (v, _win_suffix())))
                break
            if len(avails) > 1:
                steps.append("%s is recorded two ways: %s"
                             % (current, ", ".join(v for v, _ in avails)))
                return abstain(
                    "nonexistent", steps,
                    "%s is ambiguous" % current,
                    warnings=_conflict(
                        "%s is recorded two ways" % current,
                        [v for v, _ in avails], [t for _, t in avails]),
                    actions=_ambig_actions(
                        [v for v, _ in avails],
                        lambda v: "sales of %s%s" % (v, _win_suffix())))
            nxt, title = avails[0]
            if nxt.lower() == current.lower() \
                    or nxt.lower() in visited:
                steps.append("the alias chain cycles at %s" % current)
                return abstain("nonexistent", steps,
                               "the alias chain cycles at %s" % current)
            steps.append("%s is %s (your record: '%s')"
                         % (current, nxt, title))
            visited.add(nxt.lower())
            current = nxt
        # invoices were read above (the fuzzy universe needs them)
        # invoices carry no dedicated entity field (registry: title/
        # amount/due/done), so match the entity against every string
        # field of the record - a record that names the resolved
        # entity anywhere is evidence for it, and the rationale step
        # below states the count so a stray mention is visible
        matched = [r for r in invoices
                   if any(current.lower() in str(v).lower()
                          for v in r.values() if isinstance(v, str))]

        def _in_win(dv):
            _s = str(dv or "")
            _mm = re.match(r"(\d{4})-(\d{2})", _s)
            if not _mm:
                return False
            if _win.get("month") and int(_mm.group(2)) != _win["month"]:
                return False
            if _win.get("year") and _mm.group(1) != _win["year"]:
                return False
            if _win.get("lo") and _s[:10] < _win["lo"]:
                return False
            if _win.get("hi") and _s[:10] >= _win["hi"]:
                return False
            return True

        if _win:
            matched = [r for r in matched
                       if _in_win(r.get("due") or r.get("date"))]
            steps.append("window %s: %d invoice record(s) in window"
                         % (_win["label"], len(matched)))
        total = 0.0
        for r in matched:
            try:
                total += float(str(r.get("amount")).replace(",", "").replace("$", "").strip())
            except (TypeError, ValueError):
                continue
        # File-source sales sum alongside invoice records, grouped by
        # cited source so the rationale shows exactly what was added
        # from where. The same sale exported to two sources (same
        # invoice title) counts once - invoices win - and the same
        # title at a different amount warns instead of summing both
        # figures. Distinct records sum across sources as before.
        inv_sigs = {}
        for r in matched:
            try:
                _amt = float(str(r.get("amount")).replace(",", "").replace("$", "").strip())
            except (TypeError, ValueError):
                continue
            _sig = str(r.get("title") or "").strip().lower()
            if _sig:
                inv_sigs.setdefault(_sig, []).append(_amt)
        # record identities for cross-source dedupe: document ref,
        # then (entity, date), then the shared-title signature.
        # Same identity + same amount counts once; same identity at
        # a different amount keeps the invoice figure and warns.
        inv_keys = []
        for r in matched:
            try:
                _amt = float(str(r.get("amount")).replace(",", "").replace("$", "").strip())
            except (TypeError, ValueError):
                continue
            inv_keys.append({
                "title": str(r.get("title") or "").strip().lower(),
                "amt": _amt,
                "ref": str(r.get("id") or r.get("invoice")
                           or r.get("ref") or "").strip().lower() or None,
                "date": str(r.get("due") or r.get("date")
                            or "").strip().lower() or None})
        warnings = []
        csv_files, csv_n = [], 0
        _per_cite = {}
        _seen_file_sigs = set()
        for entry in csv_sales:
            if any(current.lower() in t.lower()
                   for t in entry.get("texts", [])):
                amt = entry.get("amount")
                if amt is None:
                    continue
                if _win and not _in_win(entry.get("date")):
                    continue
                _texts_low = [t.lower() for t in entry.get("texts", [])]
                _ent = str(entry.get("entity") or "").strip().lower()
                _hit, _hit_amt, _hit_label = None, None, None
                for _k in inv_keys:
                    if entry.get("ref") and _k["ref"] \
                            and str(entry["ref"]).lower() == _k["ref"]:
                        _hit, _hit_amt = _k, _k["amt"]
                        _hit_label = str(entry["ref"])
                        break
                    if entry.get("date") and _k["date"] \
                            and str(entry["date"]).lower() == _k["date"] \
                            and _ent and _ent in _k["title"]:
                        _hit, _hit_amt = _k, _k["amt"]
                        _hit_label = _k["title"]
                        break
                if _hit is None:
                    _sig_hit = next((s for s in inv_sigs
                                     if s in _texts_low
                                     or any(s in t
                                            for t in _texts_low)), None)
                    if _sig_hit is not None:
                        _hit_amt = inv_sigs[_sig_hit][0]
                        _hit_label = _sig_hit
                if _hit_amt is not None:
                    if amt == _hit_amt:
                        steps.append(
                            "duplicate export in %s counted once "
                            "(invoices)" % entry["cite"])
                    else:
                        steps.append(
                            "amount mismatch for '%s': invoices %s vs "
                            "%s %s - counted the invoice figure"
                            % (_hit_label, _hit_amt, entry["cite"], amt))
                        warnings.append({
                            "kind": "duplicate-amount",
                            "detail": "'%s' differs across sources"
                                      % _hit_label,
                            "values": [_hit_amt, amt],
                            "sources": ["invoices.json", entry["cite"]]})
                    continue
                _fsig = tuple(sorted(_texts_low))
                if _fsig in _seen_file_sigs:
                    continue
                _seen_file_sigs.add(_fsig)
                total += amt
                csv_n += 1
                slot = _per_cite.setdefault(entry["cite"], [0, 0.0])
                slot[0] += 1
                slot[1] += amt
                if entry["cite"] not in csv_files:
                    csv_files.append(entry["cite"])
        if float(total).is_integer():
            total = int(total)
        if matched:
            inv_total = float(total) - sum(v[1] for v in _per_cite.values())
            steps.append("invoices for %s: %d record(s) in your files, "
                         "summed = %s"
                         % (current, len(matched),
                            int(inv_total) if float(inv_total).is_integer()
                            else inv_total))
        for cite in sorted(_per_cite):
            n_c, amt_c = _per_cite[cite]
            steps.append("%s: %d record(s) for %s, summed = %s"
                         % (cite, n_c, current,
                            int(amt_c) if float(amt_c).is_integer()
                            else amt_c))
        if not matched and not csv_n:
            steps.append("invoices for %s: 0 record(s) in your files, "
                         "summed = 0" % current)
        # source-health warnings: stale contributors, unreadable
        # files the scan skipped, and a cut-short scan - surfaced,
        # never silently absorbed into a clean-looking total
        try:
            _mt = _src_meta.get("cite_mtime", {})
            _contrib = [c for c in csv_files
                        if _mt.get(c) is not None
                        or _mt.get(c.split("#")[0]) is not None]
            _times = [_mt.get(c, _mt.get(c.split("#")[0]))
                      for c in _contrib]
            _times = [t for t in _times if t is not None]
            if len(_times) >= 2:
                _newest = max(_times)
                _old = [c for c in _contrib
                        if _newest - (_mt.get(c)
                                      or _mt.get(c.split("#")[0])) \
                        > 90 * 86400]
                if _old:
                    warnings.append({
                        "kind": "stale",
                        "detail": "older source(s) contributed: %s"
                                  % ", ".join(sorted(set(_old))),
                        "sources": sorted(set(_old))})
            if _src_meta.get("skipped"):
                _sk = sorted({c for c, _r in _src_meta["skipped"]})
                warnings.append({
                    "kind": "unreadable",
                    "detail": "could not read: %s" % ", ".join(_sk),
                    "sources": _sk})
            if _src_meta.get("timed_out"):
                warnings.append({
                    "kind": "timeout",
                    "detail": "source scan hit its deadline; results "
                              "may be partial",
                    "sources": []})
        except Exception:
            pass
        result = {"status": "done", "tool": "invoices", "action": "query",
                  "records": [{"entity": current, "sales": total,
                               "invoices": len(matched) + csv_n}],
                  "rationale": steps, "source": "multihop",
                  # aggregate over archives, not an archive row: carry
                  # provenance so _verify's record check stands aside
                  "evidence": {"source": "multihop",
                               "archives": ["facts.json", "invoices.json"]
                               + csv_files,
                               "entity": current},
                  "note": "%d record(s) for %s"
                          % (len(matched) + csv_n, current)}
        # Presentation: a full-sentence answer in LaTeX (money and
        # entity names in math mode) ahead of the structured record,
        # plus one-tap actions to persist inferred aliases - the
        # chat surface renders `answer`, buttons carry `actions`.
        def _tex(s):
            return (str(s).replace("\\", " ").replace("_", "\\_")
                    .replace("&", "\\&").replace("$", "\\$"))
        _amt = "\\$%s" % (format(total, ",") if isinstance(total, int)
                          else total)
        result["answer"] = (
            "The sales of $\\text{%s}$ total $%s$ across %d record(s). %s"
            % (_tex(current), _amt, len(matched) + csv_n,
               " ".join(steps)))
        _actions = []
        for _i, _st in enumerate(steps):
            _m = re.match(r"inferred: (.+?) ≈ (.+?) \(", _st)
            if _m:
                _actions.append({
                    "id": "persist-alias-%d" % _i,
                    "label": "Save $\\text{%s} = \\text{%s}$ permanently"
                             % (_tex(_m.group(1)), _tex(_m.group(2))),
                    "action": "persist_alias",
                    "from": _m.group(1), "to": _m.group(2)})
        if _actions:
            result["actions"] = _actions
        if warnings:
            result["warnings"] = warnings
            result["answer"] += "\n" + _warn_section(warnings)
        return result
