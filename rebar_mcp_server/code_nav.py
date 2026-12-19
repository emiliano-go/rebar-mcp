"""Code navigation over a local repository, backed by rebar-organ.

The organ's code index (organ-rs/src/codeindex.rs) is a sidecar of a source
tree: definitions with line spans, every identifier occurrence with its
enclosing definition, imports and call sites. This module is the MCP face of
it - one action per organ code verb - and owns the parts an MCP caller must
not choose freely:

  - which repository roots are readable (the server's own allowed roots),
  - where the index lives (the session workspace, never inside the repo),
  - which binary answers (REBAR_ORGAN_BIN, PATH, or the checkout's build).

A missing index is built once and saved before the query runs, so the first
call on a big repository pays the build and later calls do not. Every
subprocess is bounded and a non-zero exit is reported with the organ's own
stderr, never as an empty result.
"""
import hashlib
import json
import os
import shutil
import subprocess

DEFAULT_K = 20
MAX_K = 500
DEFAULT_BUDGET = 12_000
MAX_BUDGET = 64_000
TIMEOUT_S = 300

ACTIONS = ("index", "search", "definition", "references", "callers",
           "context", "outline", "imports", "stats")

_VERB = {
    "index": "code-index",
    "search": "code-search",
    "definition": "code-def",
    "references": "code-refs",
    "callers": "code-callers",
    "context": "code-context",
    "outline": "code-outline",
    "imports": "code-imports",
    "stats": "code-stats",
}

# actions that name a symbol or a query instead of a file
_NEEDS_TEXT = {"search", "definition", "references", "callers", "context"}
_NEEDS_PATH = {"outline", "imports"}


class CodeNavError(ValueError):
    """A code navigation request that cannot be answered."""


def organ_bin():
    """The rebar-organ executable, or None when this host has none."""
    explicit = os.environ.get("REBAR_ORGAN_BIN")
    if explicit:
        return explicit if os.access(explicit, os.X_OK) else None
    found = shutil.which("rebar-organ")
    if found:
        return found
    home = os.environ.get("REBAR_HOME")
    if home:
        cand = os.path.join(home, "organ-rs", "target", "release", "rebar-organ")
        if os.access(cand, os.X_OK):
            return cand
    return None


def _index_path(root, data_root):
    digest = hashlib.sha1(root.encode("utf-8", "replace")).hexdigest()[:16]
    return os.path.join(data_root, "code-index", digest + ".idx")


def _str(args, name, required=False):
    value = args.get(name)
    if value is None or value == "":
        if required:
            raise CodeNavError("rebar_code_nav needs %r for this action" % name)
        return None
    if not isinstance(value, str):
        raise CodeNavError("%r must be a string" % name)
    return value


def _int(args, name, default, lo, hi):
    value = args.get(name, default)
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise CodeNavError("%r must be an integer" % name)
    return max(lo, min(hi, value))


def _run(argv, timeout=TIMEOUT_S):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
    except OSError as exc:
        raise CodeNavError("cannot run %s: %s" % (argv[0], exc))
    except subprocess.TimeoutExpired:
        raise CodeNavError("code navigation timed out after %ss" % timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise CodeNavError("rebar-organ exited %d: %s"
                           % (proc.returncode, detail[:400] or "no output"))
    try:
        return json.loads(proc.stdout)
    except ValueError:
        raise CodeNavError("rebar-organ returned non-JSON output: %s"
                           % proc.stdout[:200])


def run(ctl, args):
    """One rebar_code_nav action against the session's allowed roots."""
    from .server_security import _allowed_roots, _inside

    action = _str(args, "action", required=True)
    if action not in ACTIONS:
        raise CodeNavError("unknown action %r (one of %s)"
                           % (action, ", ".join(ACTIONS)))
    binary = organ_bin()
    if binary is None:
        raise CodeNavError(
            "rebar-organ not found: build organ-rs (cargo build --release) "
            "or set REBAR_ORGAN_BIN")
    root = _str(args, "root", required=True)
    root = os.path.realpath(os.path.abspath(os.path.expanduser(root)))
    if not os.path.isdir(root):
        raise CodeNavError("root is not a directory: %s" % root)
    if _inside(root, _allowed_roots()) is None:
        raise CodeNavError("root is outside the roots this server serves")
    data_root = os.path.realpath(os.path.abspath(getattr(ctl, "data", None)
                                                or os.getcwd()))
    index = _index_path(root, data_root)
    os.makedirs(os.path.dirname(index), exist_ok=True)

    base = [binary, _VERB[action], root, "--index", index, "--json"]
    if action == "index":
        if args.get("rebuild"):
            base.append("--rebuild")
        result = _run(base)
    else:
        if not os.path.exists(index):
            # first touch of this repository: build and persist once
            _run([binary, "code-index", root, "--index", index, "--json"])
        if action in _NEEDS_TEXT:
            text = _str(args, "query") if action == "search" else _str(args, "name")
            if action == "context":
                text = _str(args, "query")
            if not text:
                raise CodeNavError("%s needs %s"
                                   % (action, "query" if action in ("search", "context") else "name"))
            base.append(text)
            if action in ("search", "references", "callers", "context"):
                base += ["--k", str(_int(args, "k", DEFAULT_K, 1, MAX_K))]
            if action == "context":
                base += ["--budget", str(_int(args, "budget", DEFAULT_BUDGET,
                                              256, MAX_BUDGET))]
        elif action in _NEEDS_PATH:
            path = _str(args, "path", required=True)
            base.append(path)
        result = _run(base)

    result["root"] = root
    result["index"] = index
    result["action"] = action
    return result
