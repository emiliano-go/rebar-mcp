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

from tools.docs_data import (
    _md_table,
    _num,
    _number,
)

from tools.docs_patterns import (
    _phrase,
)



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
