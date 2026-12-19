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
    _looks_date_column,
    _pick,
    bucket_date,
    to_number,
)



def infer_spec(rows, columns):
    """A sensible aggregate for a dataset nobody described.

    The measure is the first column that names money or counts (or the
    first numeric one); the dimension is a date column when there is one,
    else a low-cardinality categorical column.  With no numeric column the
    chart is a count by the first column, which is still a true statement
    about the data.
    """
    numeric = [c for c in columns
               if any(to_number(r.get(c)) is not None for r in rows[:200])]
    value = _pick(numeric,
                  ("amount", "total", "sales", "revenue", "value", "price",
                   "qty", "quantity", "count", "spend", "cost"),
                  lambda c: True)
    dates = [c for c in columns if _looks_date_column(rows, c)]
    group = None
    if dates:
        group = dates[0]
    else:
        categorical = [c for c in columns if c != value]
        distinct = {c: len({str(r.get(c)) for r in rows[:1000]})
                    for c in categorical}
        group = _pick(categorical,
                      ("region", "category", "product", "type", "status",
                       "customer", "month", "name"),
                      lambda c: 1 < distinct.get(c, 0) <= 50)
        if group is None and categorical:
            group = min(categorical, key=lambda c: distinct.get(c, 0))
    spec = {"agg": "sum" if value else "count"}
    if value:
        spec["value"] = value
    if group:
        if dates and group == dates[0]:
            spec["time"] = group
            spec["bucket"] = "month"
        else:
            spec["group_by"] = group
    return spec


def _norm_spec(spec, rows, columns):
    spec = dict(spec or {})
    agg = str(spec.get("agg") or "").lower() or None
    if agg == "avg":
        agg = "mean"
    if agg and agg not in AGGREGATES:
        raise ChartError("unknown aggregate %r (use %s)"
                         % (agg, ", ".join(AGGREGATES)))
    value = spec.get("value")
    if value is not None and value not in columns:
        raise ChartError("value column %r is not in the dataset (%s)"
                         % (value, ", ".join(columns[:12])))
    group_by = spec.get("group_by")
    if group_by is None:
        group_by = []
    elif isinstance(group_by, str):
        group_by = [group_by]
    elif isinstance(group_by, (list, tuple)):
        group_by = list(group_by)
    else:
        raise ChartError("group_by must be a column name or a list of them")
    if any(not isinstance(g, (str, int)) for g in group_by):
        raise ChartError("group_by entries must be column names")
    group_by = [str(g) for g in group_by]
    for g in group_by:
        if g not in columns:
            raise ChartError("group_by column %r is not in the dataset"
                             % g)
    time_col = spec.get("time")
    if time_col is not None and time_col not in columns:
        raise ChartError("time column %r is not in the dataset" % time_col)
    series = spec.get("series")
    if series is not None and series not in columns:
        raise ChartError("series column %r is not in the dataset" % series)
    bucket = str(spec.get("bucket") or "month").lower()
    if bucket not in BUCKETS:
        raise ChartError("unknown bucket %r (use %s)"
                         % (bucket, ", ".join(BUCKETS)))
    limit = spec.get("limit")
    if limit is not None:
        try:
            limit = int(limit)
        except (TypeError, ValueError, OverflowError):
            raise ChartError("limit must be a whole number")
        if limit < 1:
            raise ChartError("limit must be at least 1")
        limit = min(limit, MAX_POINTS)
    sort = str(spec.get("sort") or "").lower() or None
    # A caller (or a model) saying "desc" means the obvious thing; refusing it
    # costs a turn and teaches nothing about the data.
    sort = {"desc": "value_desc", "descending": "value_desc",
            "asc": "value_asc", "ascending": "value_asc"}.get(sort, sort)
    if sort and sort not in SORTS:
        raise ChartError("unknown sort %r (use %s)"
                         % (sort, ", ".join(SORTS)))
    return {"agg": agg, "value": value, "group_by": group_by,
            "time": time_col, "bucket": bucket, "series": series,
            "limit": limit, "sort": sort}


def _label_of(row, fields):
    parts = []
    for field in fields:
        value = row.get(field)
        parts.append("" if value is None else str(value).strip())
    return " / ".join(p for p in parts if p) or "(blank)"


def _accumulate(rows, plan):
    """Group rows into {series: {label: stats}} plus the honesty counters."""
    agg = plan["agg"]
    value_col = plan["value"]
    fields = list(plan["group_by"])
    time_col = plan["time"]
    series_col = plan["series"]
    groups = {}
    order = []
    skipped = 0
    unparsed_dates = 0
    date_cache = {}

    def stats():
        return {"sum": 0.0, "n": 0, "min": math.inf, "max": -math.inf,
                "values": []}

    for row in rows:
        label = None
        if time_col:
            raw = row.get(time_col)
            key = raw if isinstance(raw, str) else str(raw)
            if key in date_cache:
                bucket = date_cache[key]
            else:
                bucket = date_cache[key] = bucket_date(raw, plan["bucket"])
            if bucket is None:
                unparsed_dates += 1
                continue
            label = bucket
            if fields:
                label = "%s / %s" % (label, _label_of(row, fields))
        else:
            label = _label_of(row, fields) if fields else "Total"
        sname = None
        if series_col:
            sname = str(row.get(series_col))
            if sname in ("", "None"):
                sname = "(none)"
        if sname not in groups:
            groups[sname] = {}
            order.append(sname)
        bucket_stats = groups[sname].setdefault(label, stats())
        if agg == "count":
            bucket_stats["n"] += 1
            continue
        value = to_number(row.get(value_col)) if value_col else None
        if value is None:
            skipped += 1
            continue
        bucket_stats["sum"] += value
        bucket_stats["n"] += 1
        bucket_stats["min"] = min(bucket_stats["min"], value)
        bucket_stats["max"] = max(bucket_stats["max"], value)
        if agg == "median":
            bucket_stats["values"].append(value)
    return groups, order, skipped, unparsed_dates


def _fold(stats, agg):
    if agg == "count":
        return float(stats["n"])
    if not stats["n"]:
        return None
    if agg == "sum":
        return stats["sum"]
    if agg == "mean":
        return stats["sum"] / stats["n"]
    if agg == "min":
        return stats["min"]
    if agg == "max":
        return stats["max"]
    if agg == "median":
        return float(statistics.median(stats["values"]))
    return None


def _aggregate_once(rows, plan):
    groups, order, skipped, unparsed = _accumulate(rows, plan)
    labels = sorted({label for g in groups.values() for label in g})
    series = []
    for sname in order:
        values, counts = [], []
        for label in labels:
            st = groups[sname].get(label)
            values.append(_fold(st, plan["agg"]) if st else
                          (0.0 if plan["agg"] in ("sum", "count") else None))
            counts.append(st["n"] if st else 0)
        series.append({"name": sname, "values": values, "n": counts})
    return {"labels": labels, "series": series, "skipped": skipped,
            "unparsed_dates": unparsed}


def _drop_empty_groups(agg):
    """Remove labels no series has a value for; return (agg, dropped)."""
    keep = [i for i in range(len(agg["labels"]))
            if any(s["values"][i] is not None for s in agg["series"])]
    dropped = len(agg["labels"]) - len(keep)
    if not dropped:
        return agg, 0
    out = dict(agg)
    out["labels"] = [agg["labels"][i] for i in keep]
    out["series"] = [{"name": s["name"],
                      "values": [s["values"][i] for i in keep],
                      "n": [s["n"][i] for i in keep]}
                     for s in agg["series"]]
    return out, dropped


def _sort_and_limit(agg, plan, notes):
    labels = agg["labels"]
    series = agg["series"]
    if not labels:
        return agg
    if plan["time"]:
        order = sorted(range(len(labels)), key=lambda i: labels[i])
    elif plan["sort"] in (None, "value_desc", "value"):
        totals = [sum(abs(s["values"][i] or 0) for s in series)
                  for i in range(len(labels))]
        order = sorted(range(len(labels)),
                       key=lambda i: (-totals[i], labels[i]))
    elif plan["sort"] == "value_asc":
        totals = [sum(abs(s["values"][i] or 0) for s in series)
                  for i in range(len(labels))]
        order = sorted(range(len(labels)), key=lambda i: (totals[i],
                                                          labels[i]))
    else:
        order = sorted(range(len(labels)), key=lambda i: labels[i])
    labels = [labels[i] for i in order]
    series = [{"name": s["name"],
               "values": [s["values"][i] for i in order],
               "n": [s["n"][i] for i in order]} for s in series]
    limit = plan["limit"]
    if limit and len(labels) > limit:
        if limit > 1 and plan["agg"] in ("sum", "count", "mean", "min", "max"):
            keep = limit - 1
            rest = range(keep, len(labels))
            labels = labels[:keep] + ["Other"]
            for s in series:
                if plan["agg"] in ("sum", "count"):
                    s["values"] = (s["values"][:keep]
                                   + [sum(v or 0 for v in s["values"][keep:])])
                    s["n"] = s["n"][:keep] + [sum(s["n"][keep:])]
                else:
                    tail = [(v, n) for v, n in zip(s["values"][keep:],
                                                  s["n"][keep:]) if n]
                    if plan["agg"] == "mean":
                        tot = sum(v * n for v, n in tail)
                        cnt = sum(n for _v, n in tail)
                        other = tot / cnt if cnt else None
                    elif plan["agg"] == "min":
                        other = min((v for v, _n in tail), default=None)
                    else:
                        other = max((v for v, _n in tail), default=None)
                    s["values"] = s["values"][:keep] + [other]
                    s["n"] = s["n"][:keep] + [sum(n for _v, n in tail)]
            notes.append("%d groups folded into Other" % len(rest))
        else:
            # One label plus "Other" would be over the limit, and a median
            # has no additive Other: drop the tail and say so.
            notes.append("%d groups beyond the limit were dropped"
                         % (len(labels) - limit))
            labels = labels[:limit]
            for s in series:
                s["values"] = s["values"][:limit]
                s["n"] = s["n"][:limit]
    return {"labels": labels, "series": series,
            "skipped": agg["skipped"],
            "unparsed_dates": agg["unparsed_dates"]}


def aggregate(rows, columns, spec):
    """Aggregate rows into labels + one or more series, with fallbacks.

    Time axes escalate their bucket (month -> quarter -> year) rather than
    folding January into "Other": a chronological axis must stay
    chronological.  Categorical axes keep the largest groups and fold the
    rest, which is a true total for additive folds and a labelled "Other"
    for the rest.
    """
    plan = _norm_spec(spec, rows, columns)
    if plan["agg"] is None or (plan["value"] is None and plan["agg"] != "count"):
        auto = infer_spec(rows, columns)
        merged = dict(auto)
        for key, value in spec.items():
            if value is not None:
                merged[key] = value
        # One dimension: asking to group by region must not keep the date
        # axis the inference happened to like (and the reverse).
        if spec.get("group_by") is not None:
            merged.pop("time", None)
            merged.pop("bucket", None)
        if spec.get("time") is not None:
            merged.pop("group_by", None)
        if spec.get("agg") == "count" and spec.get("value") is None:
            merged.pop("value", None)
        plan = _norm_spec(merged, rows, columns)
    notes = []
    got = _aggregate_once(rows, plan)
    if plan["time"]:
        cap = plan["limit"] or MAX_POINTS
        for bucket in BUCKETS[BUCKETS.index(plan["bucket"]) + 1:]:
            if len(got["labels"]) <= cap:
                break
            plan["bucket"] = bucket
            notes.append("time axis re-bucketed to %s to stay readable"
                         % bucket)
            got = _aggregate_once(rows, plan)
    agg = _sort_and_limit(got, plan, notes)
    agg["agg"] = plan["agg"]
    agg["value_column"] = None if plan["agg"] == "count" else plan["value"]
    agg["label_column"] = plan["time"] or ", ".join(plan["group_by"]) or None
    agg["series_column"] = plan["series"]
    agg["bucket"] = plan["bucket"] if plan["time"] else None
    agg["notes"] = notes
    return agg
