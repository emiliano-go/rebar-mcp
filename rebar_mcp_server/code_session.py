"""A code-fixing session over one repository root.

The record tools change archives. Fixing code needs a different set of
guarantees, and this module is the smallest surface that has them:

* a *pre-image* for every write, so a change can be undone exactly;
* *atomic* multi-file patches: a hunk that does not match refuses the whole
  change instead of leaving half a fix on disk;
* an *approval* step between "here is the diff" and "write it", so a harness
  can show the diff to a person before the model commits it;
* a *test runner* whose output is parsed into failures with file:line, not
  handed back as an unread blob;
* *rollback* that refuses when the file changed since the patch, rather than
  clobbering somebody else's edit.

The session is bound to one root. Every path is resolved under it, symlinks
included, so a patch cannot name its way out. Nothing here runs a shell: the
test runner is an argv list from a small allowlist.
"""
from __future__ import annotations

import ast
import difflib
import hashlib
import hmac
import io
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import tokenize
import uuid

from . import code_git

#: One patch may not rewrite more than this, so a runaway diff cannot take the
#: server's memory with it. A repository file larger than this is refused by
#: name instead of being silently truncated.
MAX_FILE_BYTES = int(os.environ.get("REBAR_CODE_MAX_FILE_BYTES",
                                   str(8 * 1024 * 1024)))
#: How much of a test run's output is kept: the head shows the collection
#: errors, the tail shows the summary and the last traceback.
OUTPUT_HEAD = 4000
OUTPUT_TAIL = 12000
#: Directories never walked, listed or searched.
SKIP_DIRS = {".git", ".hg", ".svn", "__pycache__", ".pytest_cache",
             ".mypy_cache", ".ruff_cache", ".venv", "venv", "node_modules",
             "dist", "build", ".tox", ".eggs", "site-packages"}
#: A patch never writes here: version-control internals are not source.
NO_WRITE_DIRS = {".git", ".hg", ".svn"}

_RUNNERS = {
    "pytest": [sys.executable, "-m", "pytest", "-q"],
    "unittest": [sys.executable, "-m", "unittest", "discover", "-v"],
}
#: Runners that take the target as a script to execute rather than as a
#: pytest/unittest selector. Many repositories ship gate-style suites (a
#: script that prints PASS/FAIL and exits nonzero), and refusing to run them
#: would make "run the tests" a lie for those trees.
_SCRIPT_RUNNERS = {"python"}

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class CodeError(Exception):
    """A refusal with a reason the model can act on."""


#: The three ways a change can be described: a unified diff, exact edits, or
#: SEARCH/REPLACE blocks.
_SR_HEAD = re.compile(r"^<{7} SEARCH\s*$")
_SR_MID = re.compile(r"^={7}\s*$")
_SR_TAIL = re.compile(r"^>{7} REPLACE\s*$")
_SUGGESTION = re.compile(r"```suggestion[^\n]*\n(.*?)```", re.S)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _decode(data):
    return data.decode("utf-8", "surrogateescape")


def _encode(text):
    return text.encode("utf-8", "surrogateescape")


def _split_text(text):
    """(lines without endings, whether the text ended with a newline)."""
    if text.endswith("\n"):
        return text[:-1].split("\n"), True
    return (text.split("\n") if text else []), False


def _join_text(lines, final_newline):
    body = "\n".join(lines)
    if final_newline and lines:
        return body + "\n"
    if final_newline and not lines:
        return ""
    return body


def _tail(text, limit):
    if len(text) <= limit:
        return text
    return "...[%d chars dropped]...\n%s" % (len(text) - limit,
                                            text[-limit:])


def _clip(text):
    """Head and tail, with the dropped middle counted."""
    if len(text) <= OUTPUT_HEAD + OUTPUT_TAIL:
        return text
    return (text[:OUTPUT_HEAD]
            + "\n...[%d chars dropped]...\n" % (len(text) - OUTPUT_HEAD
                                               - OUTPUT_TAIL)
            + text[-OUTPUT_TAIL:])


class _Hunk:
    __slots__ = ("old_start", "old_count", "new_start", "new_count", "body")

    def __init__(self, old_start, old_count, new_start, new_count, body):
        self.old_start = old_start
        self.old_count = old_count
        self.new_start = new_start
        self.new_count = new_count
        self.body = body  # [(prefix, text)]


def parse_unified_diff(text):
    """Parse a unified diff into [{old, new, hunks}] without applying it.

    The parser trusts the hunk counts, not the line prefixes, to know where a
    hunk ends: a removed source line can itself begin with ``---`` and the
    naive "stop at the next header" rule would cut the hunk in half.
    """
    if not isinstance(text, str) or not text.strip():
        raise CodeError("patch is empty")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    files = []
    i = 0
    pending = {}

    def flush_rename():
        old, new = pending.get("old"), pending.get("new")
        if old and new:
            files.append({"old": old, "new": new, "hunks": [],
                          "git_line": pending.get("git", ""),
                          "from_rename": True})
        elif old or new:
            raise CodeError("malformed rename entry without both sides")
        pending.clear()

    while i < len(lines):
        line = lines[i]
        if line.startswith("diff --git "):
            # A pure rename has no ---/+++ block; its rename headers are
            # flushed when the next file starts (or at the end).
            flush_rename()
            pending["git"] = line
            i += 1
            continue
        if line.startswith("rename from "):
            pending["old"] = line[len("rename from "):].strip()
            i += 1
            continue
        if line.startswith("rename to "):
            pending["new"] = line[len("rename to "):].strip()
            i += 1
            continue
        if line.startswith("Binary files ") or line.startswith(
                "GIT binary patch"):
            raise CodeError("binary patches are not supported")
        if not line.startswith("--- "):
            i += 1
            continue
        if i + 1 >= len(lines) or not lines[i + 1].startswith("+++ "):
            raise CodeError("malformed patch: '---' without '+++' at line %d"
                            % (i + 1))
        old = line[4:].split("\t")[0].strip()
        new = lines[i + 1][4:].split("\t")[0].strip()
        i += 2
        hunks = []
        while i < len(lines) and lines[i].startswith("@@"):
            match = _HUNK.match(lines[i])
            if not match:
                raise CodeError("malformed hunk header at line %d: %r"
                                % (i + 1, lines[i]))
            old_start = int(match.group(1))
            old_count = int(match.group(2)) if match.group(2) is not None else 1
            new_start = int(match.group(3))
            new_count = int(match.group(4)) if match.group(4) is not None else 1
            i += 1
            body = []
            old_left, new_left = old_count, new_count
            while i < len(lines) and (old_left > 0 or new_left > 0):
                row = lines[i]
                if row.startswith("\\"):
                    # "No newline at end of file": marks the previous line.
                    if body:
                        prefix, content = body[-1]
                        body[-1] = (prefix, content, True)
                    i += 1
                    continue
                if not row:
                    # An empty row is a context line whose single space was
                    # stripped by an editor; treat it as empty context.
                    prefix, content = " ", ""
                else:
                    prefix, content = row[0], row[1:]
                if prefix == " ":
                    old_left -= 1
                    new_left -= 1
                elif prefix == "-":
                    old_left -= 1
                elif prefix == "+":
                    new_left -= 1
                else:
                    raise CodeError(
                        "malformed hunk line %d: %r" % (i + 1, row[:60]))
                body.append((prefix, content))
                i += 1
            if old_left or new_left:
                raise CodeError(
                    "truncated hunk in %s: expected %d old / %d new lines, "
                    "got %d / %d" % (new or old, old_count, new_count,
                                    old_count - old_left,
                                    new_count - new_left))
            hunks.append(_Hunk(old_start, old_count, new_start, new_count,
                               body))
        if not hunks:
            raise CodeError("patch entry for %r has no hunks" % (new or old))
        files.append({"old": old, "new": new, "hunks": hunks,
                      "git_line": pending.get("git", "")})
        pending = {}
    flush_rename()
    if not files:
        raise CodeError("patch has no file entries")
    return files


def _hunk_blocks(hunk):
    old_block, new_block = [], []
    old_no_nl = new_no_nl = False
    for row in hunk.body:
        prefix, content = row[0], row[1]
        no_newline = len(row) > 2 and row[2]
        if prefix in (" ", "-"):
            old_block.append(content)
            if no_newline:
                old_no_nl = True
        if prefix in (" ", "+"):
            new_block.append(content)
            if no_newline:
                new_no_nl = True
    return old_block, new_block, old_no_nl, new_no_nl


def _apply_hunks(text, hunks, label):
    """One file's text with every hunk applied, or CodeError naming the line."""
    lines, final_newline = _split_text(text)
    if not text:
        # A new file's final newline is the patch's to say: absent a
        # "No newline at end of file" marker, the added lines end with one.
        final_newline = True
    out = []
    pos = 0
    for number, hunk in enumerate(hunks, 1):
        old_block, new_block, _old_no_nl, new_no_nl = _hunk_blocks(hunk)
        start = hunk.old_start - 1 if hunk.old_count else hunk.old_start
        if start < 0 or start > len(lines):
            raise CodeError(
                "%s: hunk %d starts at line %d, past the end of the file "
                "(%d lines)" % (label, number, hunk.old_start, len(lines)))
        if start < pos:
            raise CodeError(
                "%s: hunk %d starts at line %d, before the previous hunk "
                "ended at line %d (hunks overlap or are out of order)"
                % (label, number, hunk.old_start, pos + 1))
        actual = lines[start:start + len(old_block)]
        if actual != old_block:
            bad = next((k for k, (a, b) in enumerate(zip(actual, old_block))
                        if a != b), min(len(actual), len(old_block)))
            expected = (old_block[bad] if bad < len(old_block) else "<end>")
            found = (actual[bad] if bad < len(actual) else "<end>")
            raise CodeError(
                "%s: hunk %d does not match at line %d: expected %r, found %r"
                % (label, number, hunk.old_start + bad,
                   expected[:120], found[:120]))
        out.extend(lines[pos:start])
        out.extend(new_block)
        pos = start + len(old_block)
        if new_no_nl:
            final_newline = False
    out.extend(lines[pos:])
    return _join_text(out, final_newline)


def _normalise_member_path(name, root, git_line=""):
    """A diff header path as a member path under root, or CodeError.

    git may be configured with prefixes other than a/ and b/ (this host
    prints c/ and w/). When the ``diff --git`` line is known it quotes the
    exact prefixed paths, so a header path that appears there verbatim only
    needs its first component dropped.
    """
    name = (name or "").strip()
    if name in ("", "/dev/null"):
        return None
    if len(name) >= 2 and name[0] == name[-1] == '"':
        name = name[1:-1]
    if git_line and "/" in name and name in git_line:
        name = name.split("/", 1)[1]
    elif name.startswith(("a/", "b/")):
        name = name[2:]
    if os.path.isabs(name):
        real = os.path.realpath(name)
        if os.path.commonpath([real, root]) != root:
            raise CodeError("patch names %r outside the session root" % name)
        return os.path.relpath(real, root)
    return os.path.normpath(name)


def parse_search_replace(text):
    """[{path, search, replace}] from SEARCH/REPLACE blocks.

    The format is a path line, then::

        <<<<<<< SEARCH
        old text
        =======
        new text
        >>>>>>> REPLACE

    An empty SEARCH block means "create this file with the replacement".
    """
    if not isinstance(text, str) or not text.strip():
        raise CodeError("SEARCH/REPLACE text is empty")
    lines = text.split("\n")
    blocks, path, i = [], None, 0
    while i < len(lines):
        line = lines[i]
        if _SR_HEAD.match(line):
            if not path:
                raise CodeError(
                    "SEARCH/REPLACE block at line %d has no file line"
                    % (i + 1))
            i += 1
            search = []
            while i < len(lines) and not _SR_MID.match(lines[i]):
                search.append(lines[i])
                i += 1
            if i >= len(lines):
                raise CodeError("unterminated SEARCH block for %r" % path)
            i += 1
            replace = []
            while i < len(lines) and not _SR_TAIL.match(lines[i]):
                replace.append(lines[i])
                i += 1
            if i >= len(lines):
                raise CodeError("unterminated REPLACE block for %r" % path)
            i += 1
            blocks.append({"path": path, "search": "\n".join(search),
                           "replace": "\n".join(replace)})
            continue
        if line.strip() and not line.startswith(("<", "=", ">")):
            # A path line only counts when a SEARCH marker follows it.
            j = i + 1
            while j < len(lines) and not lines[j].strip():
                j += 1
            if j < len(lines) and _SR_HEAD.match(lines[j]):
                path = line.strip()
        i += 1
    if not blocks:
        raise CodeError("no SEARCH/REPLACE blocks found")
    return blocks


def _rename_tokens(text, old, new):
    """(text with NAME tokens old renamed, changed line numbers)."""
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(text).readline))
    except (tokenize.TokenError, IndentationError) as exc:
        raise CodeError("cannot tokenize the file: %s" % exc)
    lines = text.split("\n")
    changed = set()
    # Reverse order: an earlier replacement on the same line must not move a
    # later token's column.
    for token in reversed(tokens):
        if token.type == tokenize.NAME and token.string == old:
            row, col = token.start
            end_col = token.end[1]
            lines[row - 1] = lines[row - 1][:col] + new + lines[row - 1][end_col:]
            changed.add(row)
    return "\n".join(lines), sorted(changed)


class _Change:
    """One staged or applied change: the diff, the exact bytes on both sides."""

    def __init__(self, files, diff):
        self.id = uuid.uuid4().hex[:12]
        self.diff = diff
        self.files = files  # {rel: {"before": bytes|None, "after": bytes}}
        self.applied = False
        self.rolled_back = False
        self.created = time.time()

    def summary(self):
        return {
            "change": self.id,
            "applied": self.applied,
            "rolled_back": self.rolled_back,
            "files": [{"path": p,
                       "created": f["before"] is None,
                       "before_sha256": (None if f["before"] is None
                                         else _sha(f["before"])[:16]),
                       "after_sha256": (None if f["after"] is None
                                        else _sha(f["after"])[:16]),
                       "bytes": 0 if f["after"] is None else len(f["after"]),
                       "deleted": f["after"] is None}
                      for p, f in self.files.items()],
        }


class CodeSession:
    """The state one MCP session keeps while it fixes code.

    A session is not a sandbox by itself: the caller decides the root, and
    every later path is kept under it. It is also not an approval authority:
    ``approve`` hands out the token ``commit`` checks, and a harness that
    wants a person in the loop routes the approve action to that person.
    """

    def __init__(self, root, policy="confirm", extra_roots=None):
        self.root = os.path.realpath(os.path.abspath(root))
        if policy not in ("auto", "confirm", "deny"):
            raise CodeError("policy must be auto, confirm or deny")
        self.policy = policy
        # Worktrees may live outside the repository root but still inside a
        # root the server already serves; the MCP layer passes those in.
        self.extra_roots = [os.path.realpath(os.path.abspath(p))
                            for p in (extra_roots or [])]
        self.changes = {}       # id -> _Change, staged and applied
        self.order = []         # applied change ids, oldest first
        self.tokens = {}        # change id -> approval token
        self.checkpoints = {}   # name -> number of applied changes at a mark
        self.lock = threading.RLock()
        self.created = time.time()

    # --- paths ---------------------------------------------------------

    def resolve(self, path, for_write=False):
        if not isinstance(path, str) or not path:
            raise CodeError("path must be a non-empty string")
        full = path if os.path.isabs(path) else os.path.join(self.root, path)
        real = os.path.realpath(os.path.abspath(full))
        try:
            inside = os.path.commonpath([real, self.root]) == self.root
        except ValueError:
            inside = False
        if not inside:
            raise CodeError("%r is outside the session root %s"
                            % (path, self.root))
        rel = os.path.relpath(real, self.root)
        parts = set(rel.split(os.sep)) if rel != "." else set()
        if for_write:
            blocked = parts & NO_WRITE_DIRS
            if blocked:
                raise CodeError("refusing to write under %s/"
                                % sorted(blocked)[0])
            if os.path.isdir(real):
                raise CodeError("refusing to write %r: it is a directory"
                                % rel)
        if for_write and os.path.basename(real).endswith(".pyc"):
            raise CodeError("refusing to write a compiled file")
        return real, rel

    # --- read-only views ----------------------------------------------

    def status(self):
        return {
            "root": self.root,
            "policy": self.policy,
            "pending": [c.summary() for c in self.changes.values()
                        if not c.applied and not c.rolled_back],
            "applied": [self.changes[cid].summary() for cid in self.order
                        if not self.changes[cid].rolled_back],
            "checkpoints": sorted(self.checkpoints),
            "files": len(self._walk()),
        }

    def _walk(self):
        found = []
        for base, dirs, names in os.walk(self.root):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
            for name in sorted(names):
                path = os.path.join(base, name)
                # A symlink inside the tree may point outside it; a walk
                # that returned it would let a rename or a search read
                # another tree.
                real = os.path.realpath(path)
                try:
                    if os.path.commonpath([real, self.root]) != self.root:
                        continue
                except ValueError:
                    continue
                rel = os.path.relpath(path, self.root)
                found.append(rel)
        return found

    def read(self, path, start=None, end=None):
        real, rel = self.resolve(path)
        if not os.path.isfile(real):
            raise CodeError("%r is not a file" % rel)
        size = os.path.getsize(real)
        if size > MAX_FILE_BYTES:
            raise CodeError("%r is %d bytes, over the %d-byte read limit"
                            % (rel, size, MAX_FILE_BYTES))
        with open(real, "rb") as fh:
            data = fh.read()
        text = _decode(data)
        # splitlines, not split("\n"): a file ending in a newline has no
        # phantom last line, so line numbers match an editor's.
        # split("\n") through _split_text keeps a CR of a CRLF file, so text
        # read here still matches an edit's old string byte for byte.
        lines, _ = _split_text(text)
        total = len(lines)
        if total == 0:
            return {"path": rel, "start": 0, "end": 0, "total_lines": 0,
                    "sha256": _sha(data), "text": ""}
        first = 1 if start is None else max(1, int(start))
        last = total if end is None else min(total, int(end))
        if end is not None and last < first:
            raise CodeError("end line %d is before start line %d"
                            % (last, first))
        # A start past the end reads as an empty range, not as an error and
        # not as the last line.
        first = min(first, total + 1)
        body = "\n".join(lines[first - 1:last])
        return {"path": rel, "start": first, "end": last, "total_lines": total,
                "sha256": _sha(data), "text": body}

    def search(self, pattern, glob=None, max_results=100):
        try:
            rx = re.compile(pattern)
        except re.error as exc:
            raise CodeError("bad pattern %r: %s" % (pattern, exc))
        limit = max(1, min(int(max_results or 100), 1000))
        matches, truncated = [], False
        for rel in self._walk():
            if glob and not _glob_match(rel, glob):
                continue
            real = os.path.realpath(os.path.join(self.root, rel))
            try:
                if os.path.commonpath([real, self.root]) != self.root:
                    # A symlink inside the tree may point outside it; the
                    # read action refuses that, and search must too.
                    continue
            except ValueError:
                continue
            try:
                if os.path.getsize(real) > MAX_FILE_BYTES:
                    continue
                with open(real, "rb") as fh:
                    text = _decode(fh.read())
            except OSError:
                continue
            if "\x00" in text[:4096]:
                continue
            for number, line in enumerate(text.split("\n"), 1):
                if rx.search(line):
                    if len(matches) >= limit:
                        truncated = True
                        break
                    matches.append({"path": rel, "line": number,
                                    "text": line[:300]})
            if truncated:
                break
        return {"pattern": pattern, "matches": matches,
                "truncated": truncated}

    def context(self, path, line, before=3, after=3):
        real, rel = self.resolve(path)
        if not os.path.isfile(real):
            raise CodeError("%r is not a file" % rel)
        with open(real, "rb") as fh:
            text = _decode(fh.read())
        lines = text.splitlines()
        line = int(line)
        if line < 1 or line > len(lines):
            raise CodeError("line %d is outside %r (%d lines)"
                            % (line, rel, len(lines)))
        first = max(1, line - max(0, int(before)))
        last = min(len(lines), line + max(0, int(after)))
        enclosing = None
        try:
            tree = ast.parse(text)
            best = None
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef,
                                         ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                end = getattr(node, "end_lineno", node.lineno)
                if node.lineno <= line <= end:
                    if best is None or end - node.lineno < (
                            best[1] - best[0]):
                        best = (node.lineno, end, node)
            if best is not None:
                node = best[2]
                enclosing = {
                    "kind": type(node).__name__,
                    "name": node.name,
                    "start": node.lineno,
                    "end": best[1],
                }
        except SyntaxError:
            pass
        return {"path": rel, "line": line, "start": first, "end": last,
                "enclosing": enclosing,
                "text": "\n".join(lines[first - 1:last])}

    def diff(self, change_id=None):
        if change_id:
            change = self._change(change_id)
            return {"change": change.id, "diff": change.diff,
                    "summary": change.summary()}
        parts = []
        for cid in self.order:
            change = self.changes[cid]
            if not change.rolled_back:
                parts.append(change.diff)
        for change in self.changes.values():
            if not change.applied and not change.rolled_back:
                parts.append("# staged %s\n%s" % (change.id, change.diff))
        return {"diff": "\n".join(parts)}

    # --- mutations -----------------------------------------------------

    def stage_patch(self, patch=None, edits=None, search_replace=None):
        """Stage one change: a unified diff, exact edits, or SEARCH/REPLACE.

        Exactly one description is accepted. In auto policy it is applied at
        once; in confirm policy it is staged for approve+commit; in deny
        policy nothing is written.
        """
        if self.policy == "deny":
            raise CodeError("this code session is read-only (policy deny)")
        given = [x is not None for x in (patch, edits, search_replace)]
        if sum(given) != 1:
            raise CodeError("give exactly one of patch, edits or search_replace")
        if search_replace is not None:
            edits = []
            for block in parse_search_replace(search_replace):
                if block["search"] == "":
                    edits.append({"op": "create", "path": block["path"],
                                  "content": block["replace"]})
                else:
                    edits.append({"path": block["path"],
                                  "old": block["search"],
                                  "new": block["replace"]})
        with self.lock:
            files, diff = self._prepare(patch=patch, edits=edits)
            return self._stage(files, diff)

    def _stage(self, files, diff):
        """Record a prepared change and apply it when policy is auto."""
        change = _Change(files, diff)
        self.changes[change.id] = change
        if self.policy == "auto":
            try:
                self._apply(change)
            except Exception:
                # A change that never landed must not linger as pending.
                self.changes.pop(change.id, None)
                raise
            return {"status": "applied", **change.summary(),
                    "diff": change.diff}
        return {"status": "staged", **change.summary(),
                "diff": change.diff,
                "next": "call approve for a token, then commit"}

    def approve(self, change_id):
        with self.lock:
            change = self._change(change_id)
            if change.applied or change.rolled_back:
                raise CodeError("change %s is not pending" % change_id)
            token = uuid.uuid4().hex
            self.tokens[change_id] = token
            return {"change": change_id, "approval_token": token,
                    "diff": change.diff,
                    "note": ("approval is a protocol step: a harness that "
                             "wants a person in the loop routes this action "
                             "to that person")}

    def commit(self, change_id, approval_token=None):
        with self.lock:
            change = self._change(change_id)
            if change.applied:
                return {"status": "already applied", **change.summary()}
            if change.rolled_back:
                raise CodeError("change %s was discarded" % change_id)
            if self.policy == "deny":
                raise CodeError("this code session is read-only (policy deny)")
            expected = self.tokens.get(change_id)
            if expected is None:
                raise CodeError("change %s has not been approved" % change_id)
            if not isinstance(approval_token, str) or not hmac.compare_digest(
                    approval_token, expected):
                raise CodeError("approval token does not match change %s"
                                % change_id)
            self._apply(change)
            self.tokens.pop(change_id, None)
            return {"status": "applied", **change.summary()}

    def rollback(self, change_id=None, all_changes=False, checkpoint=None):
        """Undo one change, every change, or every change after a checkpoint.

        A multi-change rollback validates every target before restoring any:
        it is all-or-nothing like a patch, so a conflict on the oldest change
        cannot leave the newer ones half-undone.
        """
        with self.lock:
            if (change_id and all_changes) or (
                    checkpoint is not None and (change_id or all_changes)):
                raise CodeError("give one of change, all or checkpoint")
            if checkpoint is not None:
                if checkpoint not in self.checkpoints:
                    raise CodeError("unknown checkpoint %r" % (checkpoint,))
                marked = set(self.checkpoints[checkpoint])
                targets = [cid for cid in reversed(self.order)
                           if cid not in marked
                           and not self.changes[cid].rolled_back]
            elif all_changes:
                targets = [cid for cid in reversed(self.order)
                           if not self.changes[cid].rolled_back]
            elif change_id:
                targets = [change_id]
            else:
                targets = [cid for cid in reversed(self.order)
                           if not self.changes[cid].rolled_back][:1]
            if not targets:
                raise CodeError("there is no applied change to roll back")
            # Validate first: nothing is touched when one target conflicts.
            for cid in targets:
                change = self._change(cid)
                if not change.applied:
                    continue
                conflicts = self._check_restore(change)
                if conflicts:
                    raise CodeError(
                        "refusing to roll back %s: %s changed since the patch"
                        % (cid, ", ".join(sorted(conflicts))))
            restored = []
            for cid in targets:
                change = self._change(cid)
                if not change.applied:
                    change.rolled_back = True
                    self.tokens.pop(cid, None)
                    restored.append({"change": cid, "discarded": True})
                    continue
                self._restore(change, check=False)
                restored.append({"change": cid,
                                 "files": sorted(change.files)})
            for name, ids in list(self.checkpoints.items()):
                self.checkpoints[name] = [c for c in ids
                                          if c in self.order]
            return {"status": "rolled_back", "restored": restored,
                    "remaining": [cid for cid in self.order
                                  if not self.changes[cid].rolled_back]}

    def checkpoint(self, name=None):
        """Name the current point of the change stack, for a later rollback."""
        with self.lock:
            if name is None:
                name = "ckpt-%d" % (len(self.checkpoints) + 1)
            if not isinstance(name, str) or not name:
                raise CodeError("checkpoint name must be a non-empty string")
            if name in self.checkpoints:
                raise CodeError("checkpoint %r already exists" % name)
            self.checkpoints[name] = list(self.order)
            return {"checkpoint": name, "applied": len(self.order),
                    "changes": list(self.order)}

    def history(self):
        """Every change this session made, oldest first, with its state."""
        rows = []
        for cid, change in sorted(self.changes.items(),
                                  key=lambda kv: kv[1].created):
            rows.append({
                "change": cid,
                "applied": change.applied,
                "rolled_back": change.rolled_back,
                "files": sorted(change.files),
                "created": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(change.created)),
                "in_order": cid in self.order,
            })
        return {"root": self.root, "changes": rows,
                "checkpoints": {name: len(ids)
                                for name, ids in self.checkpoints.items()},
                "applied": len([c for c in self.order
                                if not self.changes[c].rolled_back])}

    # --- git -----------------------------------------------------------

    #: Git verbs that move HEAD or rewrite the working tree. They are refused
    #: while this session has applied (uncommitted) changes of its own: its
    #: pre-images would no longer describe the tree.
    _HEAD_MOVING = {"merge", "bisect"}

    def git(self, sub, **kwargs):
        """One git operation, through code_git's argv-only allowlist."""
        moves_head = (sub in self._HEAD_MOVING
                      or (sub == "branch"
                          and kwargs.get("branch_action") == "switch")
                      or (sub == "stash"
                          and kwargs.get("stash_action") in ("pop", "apply")))
        if moves_head and not kwargs.get("force"):
            live = [cid for cid in self.order
                    if not self.changes[cid].rolled_back]
            if live:
                raise CodeError(
                    "refusing git %s with %d applied change(s) pending: "
                    "commit, stash or rollback them first (or pass force=true)"
                    % (sub, len(live)))
        repo = code_git.GitRepo(self.root, self.policy, self.extra_roots)
        try:
            return repo.dispatch(sub, **kwargs)
        except code_git.GitError as exc:
            raise CodeError(str(exc))

    # --- multi-file refactors -----------------------------------------

    @staticmethod
    def _module_of(rel):
        rel = rel.replace(os.sep, "/")
        if rel.endswith("/__init__.py"):
            return rel[:-len("/__init__.py")].replace("/", ".")
        if rel.endswith(".py"):
            return rel[:-3].replace("/", ".")
        return None

    @staticmethod
    def _abs_module(rel_file, level, module):
        """The absolute module an import names, for a file's position."""
        if level <= 0:
            return module or ""
        directory = os.path.dirname(rel_file)
        parts = directory.split(os.sep) if directory else []
        keep = len(parts) - (level - 1)
        if keep < 0:
            return None
        base = parts[:keep]
        return ".".join(base + ([module] if module else []))

    def _rewrite_imports(self, text, rel_file, old_mod, new_mod):
        """(new text, changed line numbers) with imports of old_mod renamed.

        Driven by the AST, so a line inside a string that looks like an
        import is never rewritten. Only import statements are touched;
        other references to the module are reported as untouched.
        """
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return text, []
        lines = text.split("\n")
        changed = set()
        nodes = [n for n in ast.walk(tree)
                 if isinstance(n, (ast.Import, ast.ImportFrom))]
        for node in sorted(nodes, key=lambda n: -n.lineno):
            start, stop = node.lineno - 1, node.end_lineno
            segment = "\n".join(lines[start:stop])
            new_segment = segment
            if isinstance(node, ast.ImportFrom):
                level = node.level or 0
                absolute = self._abs_module(rel_file, level, node.module)
                if absolute is None:
                    continue
                if node.module and (absolute == old_mod
                                    or absolute.startswith(old_mod + ".")):
                    suffix = absolute[len(old_mod):]
                    target = new_mod + suffix
                    if level:
                        directory = os.path.dirname(rel_file)
                        parts = (directory.split(os.sep)
                                 if directory else [])
                        keep = len(parts) - (level - 1)
                        tail = target.split(".")[keep:]
                        target = ".".join(tail)
                    if target != node.module:
                        new_segment = re.sub(
                            r"^(from\s+\.*)%s\b" % re.escape(node.module),
                            lambda m: m.group(1) + target,
                            new_segment, count=1)
                else:
                    parent, _, leaf = old_mod.rpartition(".")
                    if (absolute == parent
                            and any(a.name == leaf for a in node.names)):
                        new_leaf = new_mod.rpartition(".")[2]
                        new_segment = re.sub(
                            r"\b%s\b" % re.escape(leaf), new_leaf,
                            new_segment)
            else:
                for alias in node.names:
                    name = alias.name
                    if name == old_mod or name.startswith(old_mod + "."):
                        target = new_mod + name[len(old_mod):]
                        new_segment = re.sub(
                            r"\b%s\b" % re.escape(name), target, new_segment)
            if new_segment != segment:
                new_lines = new_segment.split("\n")
                lines[start:stop] = new_lines
                changed.update(range(node.lineno, node.end_lineno + 1))
        return "\n".join(lines), sorted(changed)

    def rename_file(self, path, to, update_imports=True):
        """Move a file and (for Python) rewrite the imports that name it."""
        if self.policy == "deny":
            raise CodeError("this code session is read-only (policy deny)")
        with self.lock:
            real, rel = self.resolve(path, for_write=True)
            real_to, rel_to = self.resolve(to, for_write=True)
            before = self._read_bytes(real)
            if before is None:
                raise CodeError("%r does not exist" % rel)
            if self._read_bytes(real_to) is not None:
                raise CodeError("%r already exists" % rel_to)
            files = {rel: {"before": before, "after": None},
                     rel_to: {"before": None, "after": before}}
            references = []
            old_mod, new_mod = self._module_of(rel), self._module_of(rel_to)
            if update_imports and old_mod and new_mod:
                for other in self._walk():
                    if other in (rel, rel_to) or not other.endswith(".py"):
                        continue
                    other_real = os.path.join(self.root, other)
                    other_before = self._read_bytes(other_real)
                    if other_before is None or len(other_before) > MAX_FILE_BYTES:
                        continue
                    text = _decode(other_before)
                    new_text, changed = self._rewrite_imports(
                        text, other, old_mod, new_mod)
                    if changed:
                        files[other] = {"before": other_before,
                                        "after": _encode(new_text)}
                        references.append({"path": other, "lines": changed})
            diff = "\n".join(self._file_diff(r, e["before"], e["after"])
                             for r, e in files.items())
            result = self._stage(files, diff)
            result["renamed"] = {"from": rel, "to": rel_to}
            result["references"] = references
            return result

    def rename_symbol(self, old, new, scope="*.py", dry_run=False):
        """Rename an identifier token across matching files.

        Token-aware (comments and strings are untouched), but textual in
        scope: it renames every NAME token equal to old, including locals that
        happen to share the name. The change is one atomic, rollback-able
        patch, and dry_run previews it without writing.
        """
        if not isinstance(old, str) or not _IDENT.match(old or ""):
            raise CodeError("rename_symbol needs an identifier to rename")
        if not isinstance(new, str) or not _IDENT.match(new or ""):
            raise CodeError("rename_symbol needs an identifier as the new name")
        if old == new:
            raise CodeError("the new name is the old name")
        if self.policy == "deny":
            raise CodeError("this code session is read-only (policy deny)")
        with self.lock:
            files, references = {}, []
            for rel in self._walk():
                if not _glob_match(rel, scope or "*.py"):
                    continue
                real = os.path.join(self.root, rel)
                before = self._read_bytes(real)
                if before is None or len(before) > MAX_FILE_BYTES:
                    continue
                new_text, changed = _rename_tokens(_decode(before), old, new)
                if changed:
                    files[rel] = {"before": before, "after": _encode(new_text)}
                    references.append({"path": rel, "lines": changed})
            if not files:
                raise CodeError("no occurrence of %r in %s"
                                % (old, scope or "*.py"))
            diff = "\n".join(self._file_diff(r, e["before"], e["after"])
                             for r, e in files.items())
            if dry_run:
                return {"status": "preview", "old": old, "new": new,
                        "files": sorted(files), "references": references,
                        "diff": diff}
            result = self._stage(files, diff)
            result["old"], result["new"] = old, new
            result["references"] = references
            return result

    # --- review comments and patch files ------------------------------

    def apply_review(self, path, line, end_line=None, body="",
                     replacement=None):
        """Apply a review comment's suggested replacement to a line range."""
        if self.policy == "deny":
            raise CodeError("this code session is read-only (policy deny)")
        with self.lock:
            real, rel = self.resolve(path, for_write=True)
            before = self._read_bytes(real)
            if before is None:
                raise CodeError("%r does not exist" % rel)
            lines, final_newline = _split_text(_decode(before))
            try:
                first = int(line)
                last = int(end_line if end_line is not None else line)
            except (TypeError, ValueError):
                raise CodeError("line and end_line must be integers")
            if first < 1 or last < first or first > len(lines):
                raise CodeError("line range %d-%d is outside %r (%d lines)"
                                % (first, last, rel, len(lines)))
            last = min(last, len(lines))
            if replacement is None:
                match = _SUGGESTION.search(body or "")
                if not match:
                    raise CodeError(
                        "the review comment carries no ```suggestion block; "
                        "pass replacement= with the new lines")
                replacement = match.group(1)
            new_lines, _ = _split_text(replacement)
            merged = lines[:first - 1] + new_lines + lines[last:]
            after = _encode(_join_text(merged, final_newline))
            if after == before:
                raise CodeError("the suggestion changes nothing")
            diff = self._file_diff(rel, before, after)
            result = self._stage({rel: {"before": before, "after": after}},
                                 diff)
            result["review"] = {"path": rel, "line": first, "end_line": last,
                                "replaced": last - first + 1,
                                "inserted": len(new_lines)}
            return result

    def import_patch(self, path):
        """Stage a patch file read from inside the session root."""
        real, rel = self.resolve(path)
        if not os.path.isfile(real):
            raise CodeError("%r is not a file" % rel)
        if os.path.getsize(real) > MAX_FILE_BYTES:
            raise CodeError("%r is over the patch size limit" % rel)
        with open(real, "rb") as fh:
            text = _decode(fh.read())
        result = self.stage_patch(patch=text)
        result["imported"] = rel
        return result

    def export_patch(self, path=None, change_id=None):
        """Return the session diff, and optionally save it as a new file."""
        data = (self.diff(change_id) or {}).get("diff") or ""
        if not data.strip():
            raise CodeError("there is no diff to export")
        if not path:
            return {"diff": data}
        with self.lock:
            real, rel = self.resolve(path, for_write=True)
            if self._read_bytes(real) is not None:
                raise CodeError("%r already exists" % rel)
            result = self.stage_patch(edits=[{"op": "create", "path": rel,
                                             "content": data}])
            result["exported"] = rel
            result["diff_text"] = data
            return result

    # --- tests ---------------------------------------------------------

    def run_tests(self, runner="pytest", target="", args=None, timeout=120):
        if runner not in _RUNNERS and runner not in _SCRIPT_RUNNERS:
            raise CodeError("runner must be one of %s"
                            % sorted(set(_RUNNERS) | _SCRIPT_RUNNERS))
        timeout = float(timeout or 120)
        if not 1 <= timeout <= 600:
            raise CodeError("timeout must be between 1 and 600 seconds")
        if runner in _SCRIPT_RUNNERS and not target:
            raise CodeError("runner %s needs a target script" % runner)
        argv = ([sys.executable] if runner in _SCRIPT_RUNNERS
                else list(_RUNNERS[runner]))
        if target:
            if not isinstance(target, str) or "\x00" in target:
                raise CodeError("target must be a plain path string")
            self.resolve(target)  # must stay inside the root
            argv.append(target)
        if args:
            if not isinstance(args, list) or not all(
                    isinstance(a, str) and "\x00" not in a for a in args):
                raise CodeError("args must be a list of strings")
            argv.extend(args)
        env = os.environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # The root is the tree under test; a stale installed copy of it must
        # not answer for the checkout.
        parts = [self.root]
        if env.get("PYTHONPATH"):
            parts.append(env["PYTHONPATH"])
        env["PYTHONPATH"] = os.pathsep.join(parts)
        started = time.time()
        timed_out = False
        try:
            done = subprocess.run(argv, cwd=self.root, env=env,
                                  capture_output=True, text=True,
                                  timeout=timeout)
            code, out, err = done.returncode, done.stdout, done.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            code = -9
            out = _as_text(exc.stdout)
            err = _as_text(exc.stderr)
        duration = round(time.time() - started, 3)
        if runner == "pytest":
            parsed = _parse_pytest(out, err, self.root)
        elif runner == "unittest":
            parsed = _parse_unittest(out, err, self.root)
        else:
            parsed = _parse_script(out, err)
        return {"runner": runner, "command": argv, "root": self.root,
                "exit_code": code, "ok": code == 0 and not timed_out,
                "timed_out": timed_out, "duration_s": duration,
                "summary": parsed["summary"],
                "passed": parsed["passed"], "failed": parsed["failed"],
                "errors": parsed["errors"],
                "skipped": parsed["skipped"],
                "failures": parsed["failures"],
                "location": parsed["location"],
                "error": parsed["error"],
                "output": _clip(out + ("\n" + err if err.strip() else ""))}

    def close(self, rollback=False):
        result = {"root": self.root, "changes": len(self.changes)}
        if rollback:
            try:
                result["rollback"] = self.rollback(all_changes=True)
            except CodeError as exc:
                result["rollback"] = {"status": "nothing to roll back",
                                      "reason": str(exc)}
        self.changes.clear()
        self.order.clear()
        self.tokens.clear()
        self.checkpoints.clear()
        return result

    # --- internals -----------------------------------------------------

    def _change(self, change_id):
        change = self.changes.get(change_id)
        if change is None:
            raise CodeError("unknown change %r" % (change_id,))
        return change

    def _read_bytes(self, real):
        try:
            with open(real, "rb") as fh:
                return fh.read()
        except FileNotFoundError:
            return None

    def _prepare(self, patch=None, edits=None):
        if bool(patch) == bool(edits):
            raise CodeError("give exactly one of patch or edits")
        files = self._prepare_patch(patch) if patch else \
            self._prepare_edits(edits)
        if not files:
            raise CodeError("the patch changes nothing")
        diff = "\n".join(self._file_diff(rel, entry["before"],
                                        entry["after"])
                         for rel, entry in files.items())
        return files, diff

    def _prepare_patch(self, patch):
        """File images a unified diff produces: create, delete, modify, move."""
        files, claimed = {}, set()

        def claim(rel):
            if rel in claimed:
                raise CodeError("patch names %r twice" % rel)
            claimed.add(rel)

        for entry in parse_unified_diff(patch):
            # rename from/to headers are unprefixed; only ---/+++ headers may
            # carry git's configured diff prefix.
            git_line = "" if entry.get("from_rename") else \
                (entry.get("git_line") or "")
            old = _normalise_member_path(entry["old"], self.root, git_line)
            new = _normalise_member_path(entry["new"], self.root, git_line)
            if old is None and new is None:
                raise CodeError("patch entry names no file")
            if old and new and old != new:
                # A rename: the pre-image is the old file, the result the new.
                real_old, rel_old = self.resolve(old, for_write=True)
                real_new, rel_new = self.resolve(new, for_write=True)
                claim(rel_old)
                claim(rel_new)
                before = self._read_bytes(real_old)
                if before is None:
                    raise CodeError("%r does not exist" % rel_old)
                if self._read_bytes(real_new) is not None:
                    raise CodeError("rename destination %r already exists"
                                    % rel_new)
                if len(before) > MAX_FILE_BYTES:
                    raise CodeError("%r is over the patch size limit"
                                    % rel_old)
                text = _decode(before)
                after_text = (_apply_hunks(text, entry["hunks"], rel_old)
                              if entry["hunks"] else text)
                after = _encode(after_text)
                if len(after) > MAX_FILE_BYTES:
                    raise CodeError("%r would grow over the patch size limit"
                                    % rel_new)
                files[rel_old] = {"before": before, "after": None}
                files[rel_new] = {"before": None, "after": after}
                continue
            rel = new or old
            real, rel = self.resolve(rel, for_write=True)
            claim(rel)
            before = self._read_bytes(real)
            if old is None and before is not None:
                raise CodeError("new file %r already exists" % rel)
            if old is not None and before is None:
                raise CodeError("%r does not exist" % rel)
            if before is None:
                text, existed = "", False
            else:
                if len(before) > MAX_FILE_BYTES:
                    raise CodeError("%r is over the patch size limit" % rel)
                text, existed = _decode(before), True
            after_text = _apply_hunks(text, entry["hunks"], rel)
            after = _encode(after_text)
            if new is None:
                after = None
            if after is not None and len(after) > MAX_FILE_BYTES:
                raise CodeError("%r would grow over the patch size limit"
                                % rel)
            if existed and after == before:
                continue
            if not existed and after is None:
                continue
            files[rel] = {"before": before, "after": after}
        return files

    def _state_get(self, state, rel, real):
        if rel in state:
            return state[rel]["after"]
        return self._read_bytes(real)

    def _state_set(self, state, rel, real, after):
        if rel in state:
            state[rel]["after"] = after
        else:
            state[rel] = {"before": self._read_bytes(real), "after": after}

    def _edit_create(self, state, rel, real, content):
        if rel in state:
            if state[rel]["after"] is not None:
                raise CodeError("create: %r already exists in this change"
                                % rel)
            state[rel]["after"] = _encode(content)
            return
        if self._read_bytes(real) is not None:
            raise CodeError("create: %r already exists" % rel)
        state[rel] = {"before": None, "after": _encode(content)}

    def _edit_delete(self, state, rel, real):
        if rel in state:
            entry = state[rel]
            if entry["after"] is None:
                raise CodeError("delete: %r is already deleted" % rel)
            if entry["before"] is None:
                # Created and deleted in one change: nothing happened.
                del state[rel]
            else:
                entry["after"] = None
            return
        before = self._read_bytes(real)
        if before is None:
            raise CodeError("delete: %r does not exist" % rel)
        state[rel] = {"before": before, "after": None}

    def _edit_rename(self, state, rel, real, rel_to, real_to):
        if rel == rel_to:
            raise CodeError("rename: source and destination are the same")
        if rel_to in state:
            raise CodeError("rename: destination %r is already part of this "
                            "change" % rel_to)
        if self._read_bytes(real_to) is not None:
            raise CodeError("rename: destination %r already exists" % rel_to)
        if rel in state:
            entry = state[rel]
            if entry["after"] is None:
                raise CodeError("rename: %r is deleted in this change" % rel)
            content = entry["after"]
            if entry["before"] is None:
                del state[rel]
            else:
                entry["after"] = None
            state[rel_to] = {"before": None, "after": content}
            return
        before = self._read_bytes(real)
        if before is None:
            raise CodeError("rename: %r does not exist" % rel)
        state[rel] = {"before": before, "after": None}
        state[rel_to] = {"before": None, "after": before}

    def _prepare_edits(self, edits):
        """File images a list of ops produces, chained in one virtual tree."""
        if not isinstance(edits, list) or not edits:
            raise CodeError("edits must be a non-empty list")
        state = {}
        for number, edit in enumerate(edits, 1):
            if not isinstance(edit, dict):
                raise CodeError("edit %d must be an object" % number)
            op = edit.get("op") or "edit"
            if op not in ("edit", "create", "delete", "rename", "move"):
                raise CodeError("edit %d: unknown op %r" % (number, op))
            real, rel = self.resolve(edit.get("path"), for_write=True)
            if op == "edit":
                old, new = edit.get("old"), edit.get("new")
                if not isinstance(old, str) or not old:
                    raise CodeError("edit %d needs a non-empty old string"
                                    % number)
                if not isinstance(new, str):
                    raise CodeError("edit %d needs a new string" % number)
                current = self._state_get(state, rel, real)
                if current is None:
                    raise CodeError("edit %d: %r does not exist"
                                    % (number, rel))
                if len(current) > MAX_FILE_BYTES:
                    raise CodeError("edit %d: %r is over the patch size limit"
                                    % (number, rel))
                text = _decode(current)
                count = text.count(old)
                if count == 0:
                    raise CodeError("edit %d: the old text does not occur in "
                                    "%r" % (number, rel))
                if count > 1:
                    raise CodeError("edit %d: the old text occurs %d times in "
                                    "%r; make it unique"
                                    % (number, count, rel))
                self._state_set(state, rel, real,
                                _encode(text.replace(old, new, 1)))
            elif op == "create":
                content = edit.get("content")
                if not isinstance(content, str):
                    raise CodeError("edit %d: create needs a content string"
                                    % number)
                self._edit_create(state, rel, real, content)
            elif op == "delete":
                self._edit_delete(state, rel, real)
            else:
                to = edit.get("to")
                if not isinstance(to, str) or not to:
                    raise CodeError("edit %d: rename needs a 'to' path"
                                    % number)
                real_to, rel_to = self.resolve(to, for_write=True)
                self._edit_rename(state, rel, real, rel_to, real_to)
        return {rel: entry for rel, entry in state.items()
                if entry["before"] != entry["after"]}

    def _file_diff(self, rel, before, after):
        if before is None:
            old, old_name = [], "/dev/null"
        else:
            old, _ = _split_text(_decode(before))
            old_name = "a/" + rel
        if after is None:
            new, new_name = [], "/dev/null"
        else:
            new, _ = _split_text(_decode(after))
            new_name = "b/" + rel
        out = list(difflib.unified_diff(old, new, fromfile=old_name,
                                       tofile=new_name, lineterm=""))
        return "\n".join(out)

    def _apply(self, change):
        # The pre-image check makes commit safe: a file edited after staging
        # is refused, not silently overwritten.
        for rel, entry in change.files.items():
            real, _ = self.resolve(rel, for_write=True)
            if self._read_bytes(real) != entry["before"]:
                raise CodeError(
                    "refusing to apply %s: %s changed since it was staged"
                    % (change.id, rel))
        written = []
        try:
            for rel, entry in change.files.items():
                real, _ = self.resolve(rel, for_write=True)
                if entry["after"] is None:
                    os.unlink(real)
                else:
                    self._write(real, entry["after"])
                written.append((real, entry["before"]))
        except Exception:
            for real, before in reversed(written):
                try:
                    if before is None:
                        os.unlink(real)
                    else:
                        self._write(real, before)
                except OSError:
                    pass
            raise
        change.applied = True
        self.order.append(change.id)

    def _write(self, real, data):
        directory = os.path.dirname(real)
        os.makedirs(directory, exist_ok=True)
        mode = None
        try:
            mode = os.stat(real).st_mode & 0o777
        except FileNotFoundError:
            pass
        fd, temp = tempfile.mkstemp(prefix=".rebar-code-", dir=directory)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if mode is not None:
                os.chmod(temp, mode)
            os.replace(temp, real)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def _check_restore(self, change):
        """Files whose current bytes are not the change's post-image."""
        conflicts = []
        for rel, entry in change.files.items():
            real, _ = self.resolve(rel)
            current = self._read_bytes(real)
            if current != entry["after"]:
                conflicts.append(rel)
        return conflicts

    def _restore(self, change, check=True):
        if check:
            conflicts = self._check_restore(change)
            if conflicts:
                raise CodeError(
                    "refusing to roll back %s: %s changed since the patch"
                    % (change.id, ", ".join(sorted(conflicts))))
        for rel, entry in change.files.items():
            real, _ = self.resolve(rel, for_write=True)
            if entry["before"] is None:
                try:
                    os.unlink(real)
                except FileNotFoundError:
                    pass
            else:
                self._write(real, entry["before"])
        change.rolled_back = True
        if change.id in self.order:
            self.order.remove(change.id)
        self.tokens.pop(change.id, None)


def _glob_match(rel, pattern):
    import fnmatch
    if fnmatch.fnmatch(rel, pattern):
        return True
    return fnmatch.fnmatch(os.path.basename(rel), pattern)


def _as_text(value):
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return value


_COUNTS = re.compile(r"(\d+) (passed|failed|error|errors|skipped|xfailed|"
                     r"xpassed|deselected|warning|warnings)")
_FAIL_LINE = re.compile(r"^(FAILED|ERROR) (\S+?)(?:\s+-\s+(.*))?$")
_UNITTEST_FAIL = re.compile(r"^(FAIL|ERROR): (\S+) \((.+)\)")
_FRAME = re.compile(r"^(\S+?\.py):(\d+): (?:in |at )?(\S*)")
_FILE_LINE = re.compile(r'File "([^"]+)", line (\d+), in (\S+)')


def _parse_pytest(out, err, root):
    text = out + "\n" + err
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    for number, word in _COUNTS.findall(text):
        number = int(number)
        if word == "passed":
            counts["passed"] = max(counts["passed"], number)
        elif word == "failed":
            counts["failed"] = max(counts["failed"], number)
        elif word in ("error", "errors"):
            counts["errors"] = max(counts["errors"], number)
        elif word == "skipped":
            counts["skipped"] = max(counts["skipped"], number)
    failures = []
    for line in text.split("\n"):
        match = _FAIL_LINE.match(line.strip())
        if match:
            kind, test, message = match.groups()
            path = test.split("::")[0]
            failures.append({"test": test, "kind": kind.lower(),
                             "file": _relative(path, root),
                             "error": (message or "")[:300]})
    summary = ""
    for line in reversed(text.split("\n")):
        if _COUNTS.search(line) and ("passed" in line or "failed" in line
                                    or "error" in line):
            summary = line.strip().strip("=").strip()
            break
    location = None
    for line in reversed(text.split("\n")):
        match = _FRAME.match(line.strip())
        if not match or match.group(1).startswith("<"):
            continue
        rel = _relative(match.group(1), root)
        if os.path.isabs(rel) or rel.startswith(".."):
            # A frame from an installed plugin or the stdlib is not a place
            # in the repository under test.
            continue
        location = {"file": rel, "line": int(match.group(2)),
                    "function": match.group(3)}
        break
    error_line = ""
    for line in reversed(text.split("\n")):
        if line.startswith("E "):
            error_line = line[2:].strip()[:300]
            break
    return {"summary": summary or ("no pytest summary" if not text.strip()
                                   else "unparsed"),
            "passed": counts["passed"], "failed": counts["failed"],
            "errors": counts["errors"], "skipped": counts["skipped"],
            "failures": failures, "location": location,
            "error": error_line}


def _parse_script(out, err):
    """A gate-style suite: exit code, FAIL lines, and a final fails=N count."""
    text = out + "\n" + err
    lines = [line for line in text.split("\n") if line.strip()]
    failures = [{"test": line.strip()[:200], "kind": "failed", "file": "",
                 "error": ""} for line in lines
                if re.search(r"\bFAIL\b", line)]
    summary = lines[-1][:300] if lines else "no output"
    counted = re.search(r"fails=(\d+)", summary)
    failed = int(counted.group(1)) if counted else len(failures)
    return {"summary": summary, "passed": 0, "failed": failed,
            "errors": 0, "skipped": 0, "failures": failures,
            "location": None, "error": ""}


def _parse_unittest(out, err, root):
    text = out + "\n" + err
    failures = []
    for line in text.split("\n"):
        match = _UNITTEST_FAIL.match(line.strip())
        if match:
            kind, name, where = match.groups()
            failures.append({"test": "%s.%s" % (where, name),
                             "kind": kind.lower(),
                             "file": _relative(where.split(".")[0]
                                               .replace(".", "/") + ".py",
                                               root),
                             "error": ""})
    summary = ""
    for line in reversed(text.split("\n")):
        if line.startswith(("OK", "FAILED")):
            summary = line.strip()
            break
    location = None
    for line in reversed(text.split("\n")):
        match = _FILE_LINE.search(line)
        if match:
            location = {"file": _relative(match.group(1), root),
                        "line": int(match.group(2)),
                        "function": match.group(3)}
            break
    error_line = ""
    for line in reversed(text.split("\n")):
        if re.match(r"^\w+(Error|Exception): ", line.strip()):
            error_line = line.strip()[:300]
            break
    def _count(word):
        match = re.search(r"%s=(\d+)" % word, summary)
        return int(match.group(1)) if match else 0
    failed, errors = _count("failures"), _count("errors")
    return {"summary": summary or "unparsed", "passed": 0,
            "failed": failed, "errors": errors, "skipped": 0,
            "failures": failures, "location": location, "error": error_line}


def _relative(path, root):
    try:
        real = os.path.realpath(os.path.abspath(
            path if os.path.isabs(path) else os.path.join(root, path)))
        if os.path.commonpath([real, root]) == root:
            return os.path.relpath(real, root)
    except (ValueError, OSError):
        pass
    return path
