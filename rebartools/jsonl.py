"""Append-only JSONL with one generation of rotation.

The journals here are evidence, not data. Nothing on the hot path reads them:
a person opens one when something looks wrong, and the capture file becomes
training rows when a cycle runs. That is exactly why they cannot be allowed to
grow without limit. A workspace that answers a few hundred turns a day writes
a few hundred lines a day forever, and a debugger that cannot open the file is
not a debugger.

So a journal that outgrows its cap is renamed to `.1`, replacing the previous
`.1`, and starts again. One generation is deliberate: the point is a file you
can open and read to the end, not an archive. A real archive is what `rebar
backup` is for, and it keeps as many generations as you ask it to.

The cap is REBAR_JOURNAL_MAX bytes, 8 MiB by default, and 0 disables rotation.
"""

import json
import os

DEFAULT_CAP = 8 * 1024 * 1024


def cap():
    try:
        return int(os.environ.get("REBAR_JOURNAL_MAX", DEFAULT_CAP))
    except (TypeError, ValueError):
        return DEFAULT_CAP


def append(path, row, limit=None):
    """Append one row (a dict, or an already serialised line).

    Returns the path written. Rotation happens BEFORE the write, so the row
    that triggered it lands in the fresh file rather than in the rotated one.
    """
    limit = cap() if limit is None else limit
    if limit and limit > 0:
        try:
            if os.path.exists(path) and os.path.getsize(path) >= limit:
                os.replace(path, path + ".1")
        except OSError:
            pass                      # a failed rotate must not lose the row
    line = row if isinstance(row, str) else json.dumps(row, ensure_ascii=False)
    with open(path, "a") as fh:
        fh.write(line + "\n")
    return path


def read(path, tail=None):
    """Rows from a journal, oldest first. A torn last line is skipped: the
    alternative is losing everything to one half-written write."""
    rows = []
    if not os.path.exists(path):
        return rows
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    return rows[-tail:] if tail else rows
