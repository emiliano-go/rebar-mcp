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
    _CITE_ASK_RE,
    _METRIC_WORDS,
    _block_text,
    _cite_line,
    _conversion_target,
    _converted_block,
    _grouped_table,
    _grouped_table_multi,
    _missing_amount,
    _missing_amount_text,
    _most_sold_table,
    _ranked_table,
    _units_text,
)

from tools.docs_data import (
    _AVERAGE_UNIT_WORDS,
    _GROUP_DIM_WORDS,
    _as_of_date,
    _average_table,
    _avg_target,
    _data_summary,
    _day_date,
    _dim_field,
    _dim_label_of,
    _field_name,
    _group_words,
    _num,
    _number,
    _ordered_rows,
    _per_currency,
    _rate_or_amount,
    _record_line,
    _record_noun,
    _value_fields,
    _year_month,
)

from tools.docs_patterns import (
    DOCS_AVERAGE_RE,
    _phrase,
)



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
