"""Data-driven charts: structured data in, an aggregated Mermaid chart out.

One pipeline, three stages:

  load       a dataset from inline CSV/TSV/JSON/XML, a JSON row list, an
             owner-scoped file, or a read-only query over one of the owner's
             connected databases (``DatabaseLayer`` authorises the path and
             opens sqlite ``mode=ro``).
  aggregate  group by a dimension or a time bucket, fold a measure with
             sum/count/mean/min/max/median, pivot an optional series, sort,
             limit (an "Other" row for additive folds), and keep the counts a
             caller needs to see what was skipped.
  chart      choose bar/line/pie/table, render Mermaid, validate the syntax,
             and fall back honestly (a pie with negatives becomes a bar,
             anything that will not validate becomes a labelled table).

Values are formatted once, in :func:`format_value`, for the table and the
axis title. xychart data labels are Mermaid's own rendering of the numeric
values, turned on by the ``xyChart`` init directive; a viewer that does not
know the directive draws the chart without labels instead of wrong ones.

The Mermaid subset is deliberate: ``xychart-beta`` for bar/line and ``pie``
for parts of a whole.  Both are parsed by Mermaid itself; the validator here
re-implements the grammar of exactly those two so a malformed chart is caught
without a browser or a network.
"""
import csv
import datetime
import io
import json
import math
import os
import re
import sqlite3
import statistics
import time
import urllib.parse
import xml.etree.ElementTree as ET

# A tool call is not an upload: inline data is bounded well below the MCP
# line limit so one chart cannot hold the process's memory.
MAX_INLINE = 8 * 1024 * 1024
MAX_ROWS = 200_000
MAX_POINTS = 60          # more than this and a line chart stops being readable
PIE_MAX = 8
MAX_COLUMNS = 200
MAX_SQL_ROWS = 50_000
MAX_LABEL = 80

MISSING = frozenset({"", "-", "--", "na", "n/a", "null", "none", "nan",
                     "nil", "undefined"})

AGGREGATES = ("sum", "count", "mean", "avg", "min", "max", "median")
BUCKETS = ("day", "week", "month", "quarter", "year")
SORTS = ("label", "value", "value_desc", "value_asc")

from tools.chart_parse import (
    ChartError,
    _CURRENCY_CHARS,
    _nice_max,
    _style,
    format_value,
    load_source,
)

from tools.chart_spec import (
    _drop_empty_groups,
    _norm_spec,
    _sort_and_limit,
    aggregate,
    infer_spec,
)



def infer_unit(rows, column, requested=None):
    """(unit, style) for a measure: what the numbers are, not just their shape."""
    generic = {"currency", "money", "$", "cash"}
    if requested and str(requested).strip().lower() not in generic:
        return str(requested), _style(requested)
    for col in (rows[0].keys() if rows else ()):
        if "currency" in col.lower():
            vals = {str(r.get(col)).strip().upper() for r in rows
                    if r.get(col) not in (None, "")}
            vals.discard("")
            if len(vals) == 1:
                return vals.pop(), "money"
    if requested:
        return str(requested), _style(requested)
    if not column:
        return "", "number"
    low = column.lower()
    if re.search(r"amount|price|revenue|sales|cost|total|profit|income|fee|"
                 r"budget|spend|salary|balance", low):
        return "", "money"
    if re.search(r"pct|percent|rate|share|margin|ratio", low):
        return "%", "percent"
    if re.search(r"qty|quantity|count|units|orders|records|items", low):
        return "count", "count"
    for row in rows[:50]:
        value = str(row.get(column) or "")
        if "%" in value:
            return "%", "percent"
        head = value.strip()[:1]
        if head and head in _CURRENCY_CHARS:
            return head, "money"
    return "", "number"


# ---------------------------------------------------------------------------
# Mermaid
# ---------------------------------------------------------------------------

def _mtext(value, cap=MAX_LABEL):
    text = str(value).replace("\r", " ").replace("\n", " ")
    text = text.replace('"', "'").replace("`", "'").strip()
    text = re.sub(r"%%+", "%", text)   # %% starts a Mermaid comment
    if text.endswith("\\"):
        # a trailing backslash escapes the closing quote in Mermaid's lexer
        text = text[:-1] + "/"
    if len(text) > cap:
        text = text[:cap - 1] + "…"
    return text or "?"


def _axis_label(label):
    return _mtext(label, 28)


def _split_csv_line(body):
    """Split ``1 "a", 2 "b"`` on commas that are not inside quotes."""
    parts, buf, quoted = [], [], False
    for ch in body:
        if ch == '"':
            quoted = not quoted
            buf.append(ch)
        elif ch == "," and not quoted:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if "".join(buf).strip():
        parts.append("".join(buf))
    return [p.strip() for p in parts]


def _data_point(token):
    """(value, label) from ``120`` or ``120 "Jan"``; raises on bad syntax."""
    m = re.fullmatch(r'(-?\d+(?:\.\d+)?)\s*(?:"([^"]*)")?', token)
    if not m:
        raise ChartError("bad data point %r" % token)
    value = float(m.group(1))
    if not math.isfinite(value):
        raise ChartError("data point %r is not finite" % token)
    return value, m.group(2)


def _x_categories(body):
    body = body.strip()
    m = re.fullmatch(r"\[(.*)\]", body, re.S)
    if m:
        return [_mtext(t) for t in _split_csv_line(m.group(1))]
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*-->\s*(-?\d+(?:\.\d+)?)", body)
    if m:
        return None
    raise ChartError("x-axis needs [\"a\", \"b\"]")


def render_xychart(labels, values, kind="bar", title=None, axis_title=None,
                   data_labels=True, unit=None, style=None):
    """A Mermaid xychart-beta for one series.

    Mermaid has no per-point data labels by default. The ``xyChart`` init
    directive (``showDataLabel``, ``showDataLabelOutsideBar``) turns them on;
    a renderer that does not know the directive ignores it and still draws
    the chart. Values stay numeric: a quoted label after a value parses but
    the renderer drops it, which would be a label that lies.
    """
    if not labels:
        raise ChartError("a chart needs at least one label")
    if len(labels) != len(values):
        raise ChartError("x-axis has %d labels but the series has %d values"
                         % (len(labels), len(values)))
    clean = []
    for v in values:
        if v is None:
            clean.append(0.0)
        else:
            v = float(v)
            if not math.isfinite(v):
                raise ChartError("a data value is not finite")
            clean.append(v)
    lines = []
    if data_labels:
        # Mermaid reads xychart options from ``xyChart`` (the diagram id is
        # xychart, the config section is xyChart).  A wrong key is silently
        # ignored, which is why the rendered SVG is checked in the tests.
        lines.append('%%{init: {"xyChart": {"showDataLabel": true, '
                     '"showDataLabelOutsideBar": true}}}%%')
    lines.append("xychart-beta")
    if title:
        lines.append('    title "%s"' % _mtext(title, 100))
    lines.append("    x-axis [%s]" % ", ".join(
        '"%s"' % _axis_label(label) for label in labels))
    low = min(clean + [0.0])
    high = max(clean + [0.0])
    ymin = -_nice_max(abs(low)) if low < 0 else 0
    ymax = _nice_max(high if high > 0 else 1)
    if ymax <= ymin:
        ymax = ymin + 1
    if axis_title:
        lines.append('    y-axis "%s" %s --> %s'
                     % (_mtext(axis_title, 60), _num(ymin), _num(ymax)))
    else:
        lines.append("    y-axis %s --> %s" % (_num(ymin), _num(ymax)))
    # xychart values are numbers; a quoted label after a value parses but is
    # dropped by the renderer, so labels come from the init directive only.
    points = ", ".join(_num(v) for v in clean)
    lines.append("    %s [%s]" % (kind if kind in ("bar", "line") else "bar",
                                  points))
    return "\n".join(lines)


def _plain(value):
    """A float as plain decimal text (no exponent Mermaid cannot parse)."""
    text = repr(float(value))
    if "e" not in text and "E" not in text:
        return text
    mant, _e, exp = text.lower().partition("e")
    exp = int(exp)
    sign = ""
    if mant.startswith("-"):
        sign, mant = "-", mant[1:]
    ip, _dot, fp = mant.partition(".")
    digits = ip + fp
    point = len(ip) + exp
    if point <= 0:
        out = "0." + "0" * (-point) + digits
    elif point >= len(digits):
        out = digits + "0" * (point - len(digits))
    else:
        out = digits[:point] + "." + digits[point:]
    if "." in out:
        out = out.rstrip("0").rstrip(".")
    return sign + out


def _num(value):
    if value is None:
        return "0"
    value = float(value)
    if not math.isfinite(value) or value == 0:
        return "0"
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    if abs(value) < 1e-6:
        # "%.6f" would print a real value as 0; keep it as plain decimals
        return _plain(value)
    return ("%.6f" % value).rstrip("0").rstrip(".")


def render_pie(labels, values, title=None, unit=None):
    if len(labels) != len(values):
        raise ChartError("pie labels and values differ in length")
    if not labels:
        raise ChartError("a pie needs at least one slice")
    for v in values:
        if v is None or float(v) < 0:
            raise ChartError("a pie slice cannot be negative or missing")
    if sum(float(v) for v in values) <= 0:
        raise ChartError("a pie needs a positive total")
    lines = ["pie showData"]
    if title:
        lines.append('    title "%s"' % _mtext(title, 100))
    for label, value in zip(labels, values):
        lines.append('    "%s" : %s' % (_mtext(label, 40), _num(value)))
    return "\n".join(lines)


def _cell(value):
    """One Markdown table cell: a pipe or a newline must not split the row."""
    text = str(value).replace("\r", " ").replace("\n", "<br>")
    return text.replace("|", "\\|")


def render_table(labels, series, unit=None, title=None, style=None):
    """A Markdown table: the fallback that is always true."""
    names = [s["name"] for s in series]
    head = ["Label"] + [(("%s" % n) if n else "Value") for n in names]
    lines = []
    if title:
        lines.append("**%s**" % title)
        lines.append("")
    lines.append("| " + " | ".join(_cell(h) for h in head) + " |")
    lines.append("| --- |" + " ---: |" * len(names))
    for i, label in enumerate(labels):
        cells = [_cell(label)]
        for s in series:
            cells.append(_cell(format_value(s["values"][i], unit,
                                            style=style)))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def validate_mermaid(text):
    """Grammar errors for the xychart-beta / pie subset, [] when valid.

    This is not a general Mermaid parser: it checks exactly the two diagram
    kinds this tool emits, including the things Mermaid itself rejects - a
    series whose length differs from the x-axis, a pie slice that is negative,
    an unclosed bracket or quote - so a chart is never returned as valid just
    because it was produced here.
    """
    errors = []
    if not isinstance(text, str) or not text.strip():
        return ["empty diagram"]
    lines = [ln.rstrip() for ln in text.strip().splitlines()]
    content = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("%%{") and stripped.endswith("}%%"):
            continue
        if stripped.startswith("%%"):
            continue
        content.append(stripped)
    if not content:
        return ["no diagram after the directives"]
    head = content[0]
    if re.match(r"^xychart(?:-beta)?\b", head):
        errors.extend(_validate_xychart(content))
    elif re.match(r"^pie\b", head):
        errors.extend(_validate_pie(content))
    else:
        errors.append("unsupported diagram type %r" % head.split()[0])
    for line in content:
        if line.count('"') % 2:
            errors.append("unbalanced quote: %s" % line[:60])
        if not _brackets_outside_quotes(line):
            errors.append("unbalanced brackets: %s" % line[:60])
    return errors


def _brackets_outside_quotes(line):
    """Brackets balance, ignoring anything inside a quoted label.

    Mermaid reads ``["a[b"]`` as one quoted category: the bracket in the text
    is data, not syntax, so counting it would reject a chart the renderer draws.
    """
    stack, quote = [], None
    pairs = {"]": "[", ")": "(", "}": "{"}
    for ch in line:
        if quote:
            if ch == quote:
                quote = None
        elif ch == '"':
            quote = ch
        elif ch in "[({":
            stack.append(ch)
        elif ch in "])}":
            if not stack or stack[-1] != pairs[ch]:
                return False
            stack.pop()
    return not stack and quote is None


def _validate_xychart(lines):
    errors = []
    categories = None
    series = []
    yrange = None
    for line in lines[1:]:
        if line.startswith("title "):
            continue
        if line.startswith("x-axis"):
            body = line[len("x-axis"):].strip()
            try:
                categories = _x_categories(body)
            except ChartError as exc:
                errors.append(str(exc))
            if categories is not None and not categories:
                errors.append("x-axis has no categories")
        elif line.startswith("y-axis"):
            body = line[len("y-axis"):].strip()
            m = re.search(r"(-?\d+(?:\.\d+)?)\s*-->\s*(-?\d+(?:\.\d+)?)$",
                          body)
            if m:
                yrange = (float(m.group(1)), float(m.group(2)))
                if yrange[0] >= yrange[1]:
                    errors.append("y-axis range is empty (%s --> %s)"
                                  % yrange)
            elif body.startswith('"') and not body.endswith('"'):
                errors.append("unclosed y-axis title")
        elif re.match(r"^(bar|line)\b", line):
            parts = line.split(None, 1)
            kind = parts[0]
            body = (parts[1] if len(parts) > 1 else "").strip()
            if not (body.startswith("[") and body.endswith("]")):
                errors.append("%s series needs [values]" % kind)
                continue
            try:
                points = [_data_point(t)
                          for t in _split_csv_line(body[1:-1])]
            except ChartError as exc:
                errors.append(str(exc))
                continue
            if not points:
                errors.append("%s series is empty" % kind)
            for value, _label in points:
                if yrange and not (yrange[0] <= value <= yrange[1]):
                    errors.append("value %s is outside the y-axis range"
                                  % _num(value))
            series.append(points)
        elif line.startswith(("accTitle", "accDescr")):
            continue
        else:
            errors.append("unknown xychart line: %s" % line[:60])
    if categories is None:
        errors.append("xychart has no x-axis")
    if not series:
        errors.append("xychart has no bar or line series")
    for points in series:
        if categories is not None and len(points) != len(categories):
            errors.append("x-axis has %d categories but a series has %d "
                          "values" % (len(categories), len(points)))
    return errors


def _validate_pie(lines):
    errors = []
    slices = []
    for line in lines[1:]:
        if line.startswith("title "):
            continue
        if line.startswith(("accTitle", "accDescr")):
            continue
        m = re.fullmatch(r'"([^"]*)"\s*:\s*(-?\d+(?:\.\d+)?)', line)
        if not m:
            errors.append("bad pie slice: %s" % line[:60])
            continue
        if not m.group(1).strip():
            errors.append("a pie slice has an empty label")
        if m.group(1).endswith("\\"):
            errors.append("pie slice %r ends with a backslash" % m.group(1))
        value = float(m.group(2))
        if value < 0:
            errors.append("pie slice %r is negative" % m.group(1))
        slices.append(value)
    if not slices:
        errors.append("pie has no slices")
    elif sum(slices) <= 0:
        errors.append("pie total is not positive")
    return errors


# ---------------------------------------------------------------------------
# the composed product
# ---------------------------------------------------------------------------

def _chart_options(chart):
    chart = dict(chart or {})
    kind = str(chart.get("type") or chart.get("chart") or "auto").lower()
    if kind in ("", "auto"):
        kind = "auto"
    if kind not in ("auto", "bar", "line", "pie", "table"):
        raise ChartError("unknown chart type %r (auto, bar, line, pie, table)"
                         % kind)
    precision = chart.get("precision")
    if precision is not None:
        try:
            precision = max(0, min(6, int(precision)))
        except (TypeError, ValueError, OverflowError):
            raise ChartError("precision must be a whole number")
    limit = chart.get("limit")
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError, OverflowError):
            raise ChartError("chart limit must be a whole number")
    return {"type": kind, "title": chart.get("title"),
            "unit": chart.get("unit") or chart.get("currency"),
            "precision": precision,
            "data_labels": chart.get("data_labels", True) is not False,
            "limit": limit}


def _choose_type(agg, wanted):
    labels, series = agg["labels"], agg["series"]
    values = [v for s in series for v in s["values"] if v is not None]
    if wanted != "auto":
        if wanted == "pie":
            if len(series) > 1:
                return "bar", "a pie needs one series; rendered one bar " \
                              "chart per series"
            if len(labels) > PIE_MAX:
                return "bar", "a pie with %d slices is unreadable; " \
                              "rendered bars" % len(labels)
            if any(v < 0 for v in values):
                return "bar", "a pie cannot show negative values; " \
                              "rendered bars"
            if not values or sum(values) <= 0:
                return "table", "a pie needs a positive total"
        return wanted, None
    if len(labels) <= 1:
        return "table", "one value is a number, not a chart"
    if agg.get("bucket"):
        return "line", None
    if (len(series) == 1 and len(labels) <= PIE_MAX
            and values and all(v >= 0 for v in values)
            and sum(values) > 0
            and agg["agg"] in ("sum", "count")):
        return "pie", None
    return "bar", None


def build_chart(agg, options, unit, style):
    """Choose, render, validate, and fall back; never return an invalid chart."""
    labels = agg["labels"]
    series = agg["series"]
    values = [v for s in series for v in s["values"] if v is not None]
    title = options.get("title")
    if not title:
        measure = (agg.get("value_column") or "records").replace("_", " ")
        by = agg.get("label_column")
        title = "%s by %s" % (measure.title(), by) if by else \
            measure.title()
        if agg.get("bucket"):
            title += " (%s)" % agg["bucket"]
    axis_title = title if not unit else "%s (%s)" % (
        measure_title(agg), unit)
    kind, fallback = _choose_type(agg, options["type"])
    if kind == "bar" and any(v < 0 for v in values):
        pass  # xychart-beta draws a negative y range; the validator checks it
    if kind == "line" and any(v < 0 for v in values):
        pass
    notes = list(agg.get("notes") or [])
    errors = []
    mermaid = ""
    if kind in ("bar", "line"):
        charts = []
        for s in series:
            if not any(v is not None for v in s["values"]):
                continue
            one_title = title if len(series) == 1 else (
                "%s - %s" % (title, s["name"]) if s["name"] else title)
            charts.append(render_xychart(
                labels, [v if v is not None else 0 for v in s["values"]],
                kind=kind, title=one_title, axis_title=axis_title,
                data_labels=options["data_labels"], unit=unit))
        if not charts:
            kind, fallback = "table", "no series has a value to draw"
        else:
            mermaid = charts[0]
            for extra in charts[1:]:
                errors.extend(validate_mermaid(extra))
            agg["extra_charts"] = charts[1:]
    if kind == "pie":
        mermaid = render_pie(labels, series[0]["values"], title=title,
                             unit=unit)
    if kind == "table":
        mermaid = ""
    if mermaid:
        got = validate_mermaid(mermaid)
        if got:
            errors.extend(got)
            fallback = ("the %s chart did not validate (%s); rendered a "
                        "table" % (kind, got[0]))
            kind = "table"
            mermaid = ""
    if kind == "table":
        table = render_table(labels, series, unit=unit, title=title)
    else:
        table = render_table(labels, series, unit=unit)
    out = {"type": kind, "mermaid": mermaid,
           "fenced": ("```mermaid\n%s\n```" % mermaid) if mermaid else "",
           "valid": not errors and (kind == "table" or not validate_mermaid(
               mermaid)),
           "errors": [e for e in errors if e],
           "title": title, "unit": unit, "style": style,
           "labels": labels,
           "series": [{"name": s["name"], "values": s["values"]} for s in series],
           "table": table, "fallback": fallback,
           "notes": notes}
    if agg.get("extra_charts"):
        out["charts"] = [mermaid] + agg["extra_charts"]
    return out


def measure_title(agg):
    column = agg.get("value_column")
    if not column:
        return "Records"
    return column.replace("_", " ").title()


def chart(source, aggregate_spec=None, chart_options=None, data_root=None,
          databases=None):
    """Run the whole pipeline for one request and return its envelope."""
    started = time.perf_counter()
    dataset = load_source(source, data_root=data_root, databases=databases)
    rows, columns = dataset["rows"], dataset["columns"]
    if not rows:
        return {"status": "abstain", "reason": "no_rows",
                "detail": "the source has no data rows", "source":
                dataset.get("source", {})}
    if not columns:
        columns = list(rows[0])
    agg_spec = dict(aggregate_spec or {})
    plan = _norm_spec(agg_spec, rows, columns)
    if plan["agg"] is None:
        agg_spec = {**infer_spec(rows, columns), **agg_spec}
        plan = _norm_spec(agg_spec, rows, columns)
    agg = aggregate(rows, columns, agg_spec)
    agg, empty_groups = _drop_empty_groups(agg)
    if not agg["labels"]:
        reason = "no_dates" if agg["unparsed_dates"] else "no_values"
        detail = ("no row had a date in %r" % agg_spec.get("time")
                  if reason == "no_dates" else
                  "no row had a numeric value in %r"
                  % (agg.get("value_column") or agg_spec.get("value")))
        return {"status": "abstain", "reason": reason, "detail": detail,
                "source": dataset.get("source", {})}
    options = _chart_options(chart_options)
    unit, style = infer_unit(rows, agg.get("value_column"),
                             options.get("unit"))
    if agg["agg"] == "count" and not options.get("unit"):
        # A count of rows is a count even when the rows carry a currency.
        unit, style = "count", "count"
    if options.get("limit") and not agg_spec.get("limit"):
        # the caller asked the chart, not the aggregate, for a cap
        plan["limit"] = max(1, min(int(options["limit"]), MAX_POINTS))
        limited = _sort_and_limit(agg, {**plan, "time": agg.get("bucket")},
                                  agg["notes"])
        # keep the aggregate's metadata (agg, value column, ...): the chart
        # chooser still reads it after a limit is applied
        agg = {**agg, **limited}
    built = build_chart(agg, options, unit, style)
    elapsed = (time.perf_counter() - started) * 1000.0
    notes = list(built["notes"])
    if empty_groups:
        notes.append("%d group(s) had no numeric value and were left out"
                     % empty_groups)
    if agg.get("skipped"):
        notes.append("%d row(s) had no numeric %s and were skipped"
                     % (agg["skipped"], agg.get("value_column")))
    if agg.get("unparsed_dates"):
        notes.append("%d row(s) had an unparseable date and were skipped"
                     % agg["unparsed_dates"])
    if dataset.get("source", {}).get("truncated"):
        notes.append("the query was capped at %d rows" % MAX_SQL_ROWS)
    if any((v or 0) < 0 for s in agg["series"] for v in s["values"]):
        notes.append("negative values need Mermaid 11 or newer for xychart")
    if built["mermaid"] and built["type"] in ("bar", "line"):
        notes.append("data labels render when the viewer honours the "
                     "xychart showDataLabel init directive")
    built["notes"] = notes
    built["elapsed_ms"] = round(elapsed, 3)
    return {"status": "done",
            "chart": built,
            "data": {"rows": len(rows), "groups": len(agg["labels"]),
                     "skipped": agg["skipped"],
                     "unparsed_dates": agg["unparsed_dates"],
                     "columns": columns},
            "aggregate": {"agg": agg["agg"],
                          "value": agg.get("value_column"),
                          "label": agg.get("label_column"),
                          "bucket": agg.get("bucket")},
            "source": dataset.get("source", {})}


# ---------------------------------------------------------------------------
# the MCP tool
# ---------------------------------------------------------------------------

def chart_for(ctl, args):
    """``rebar_chart`` against one session's workspace.

    The controller is the isolation boundary: file sources resolve inside
    ``ctl.data`` and database sources go through ``ctl.databases``, the
    per-owner manifest whose paths the access policy re-checks at open time.
    """
    args = args or {}
    source = args.get("source")
    if not isinstance(source, dict):
        raise ChartError("rebar_chart needs a source object")
    return chart(source,
                 aggregate_spec=args.get("aggregate"),
                 chart_options=args.get("chart"),
                 data_root=ctl.data,
                 databases=getattr(ctl, "databases", None))
