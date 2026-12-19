"""Git operations for a code session, without a shell.

A code session edits files; the same session also has to answer "what did I
change", "on which branch am I", "who wrote this line", and "commit it". This
module is that git face. It is deliberately not a generic ``git`` passthrough:

* every subcommand is built here as an argv list, so a caller cannot smuggle
  an option (``--exec``, ``-c``, ``--upload-pack``) through a free-form args
  field;
* only operations a local code session needs are implemented, and network
  verbs (push, pull, fetch, remote add) do not exist at all - a code session
  never publishes anything;
* every path argument is resolved under the session root (or one of the
  caller-supplied extra roots for worktrees), so git cannot be pointed at
  another user's tree;
* destructive verbs are refused, not merely discouraged: no ``reset --hard``,
  ``clean -fd``, ``branch -D``, ``worktree remove --force``. Work is discarded
  through ``stash`` (recoverable) or the session's own rollback, not through
  git.

A non-zero exit is not automatically an error for the verbs where git uses it
to report state: ``merge`` returns 1 on conflicts, ``bisect good`` may return
1 when it has an answer, ``diff --exit-code`` returns 1 when there is a
difference. Those results are returned with ``ok: False`` and the caller
decides; a genuine failure (bad ref, not a repository) raises GitError.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time

#: One git invocation is bounded: a hook or a merge must not hang the server.
GIT_TIMEOUT = 120
#: Diff and show output are clipped like a test run's output.
OUTPUT_HEAD = 6000
OUTPUT_TAIL = 14000
class GitError(ValueError):
    """A git request that cannot be answered, with the reason."""


def _clip(text, head=OUTPUT_HEAD, tail=OUTPUT_TAIL):
    if len(text) <= head + tail:
        return text
    return (text[:head]
            + "\n...[%d chars dropped]...\n" % (len(text) - head - tail)
            + text[-tail:])


class GitRepo:
    """Git over one repository root, with the session's path policy."""

    def __init__(self, root, policy="confirm", extra_roots=None):
        self.root = os.path.realpath(os.path.abspath(root))
        self.policy = policy
        self.extra_roots = [os.path.realpath(os.path.abspath(p))
                            for p in (extra_roots or [])]
        self.git = shutil.which("git")
        self._prefix = None

    # --- plumbing ------------------------------------------------------

    def available(self):
        return self.git is not None

    def _require(self):
        if not self.git:
            raise GitError("git is not installed on this host")
        if not os.path.exists(os.path.join(self.root, ".git")) and \
                self._run(["rev-parse", "--git-dir"], check=False)[0] != 0:
            raise GitError("%s is not a git repository" % self.root)

    def _run(self, argv, check=True, timeout=GIT_TIMEOUT):
        if not self.git:
            raise GitError("git is not installed on this host")
        env = os.environ.copy()
        env.update({"GIT_PAGER": "cat", "GIT_TERMINAL_PROMPT": "0",
                    "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"})
        try:
            done = subprocess.run([self.git] + argv, cwd=self.root, env=env,
                                  capture_output=True, text=True,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            raise GitError("git %s timed out after %ss"
                           % (" ".join(argv[:2]), timeout))
        except OSError as exc:
            raise GitError("cannot run git: %s" % exc)
        code, out, err = done.returncode, done.stdout, done.stderr
        if check and code != 0:
            detail = (err or out).strip().splitlines()
            raise GitError("git %s exited %d: %s"
                           % (" ".join(argv[:2]), code,
                              detail[-1][:300] if detail else "no output"))
        return code, out, err

    def _path(self, path, must_exist=False):
        """A repo path argument, resolved under the allowed roots."""
        if not isinstance(path, str) or not path:
            raise GitError("path must be a non-empty string")
        full = path if os.path.isabs(path) else os.path.join(self.root, path)
        real = os.path.realpath(os.path.abspath(full))
        roots = [self.root] + self.extra_roots
        inside = False
        for root in roots:
            try:
                if os.path.commonpath([real, root]) == root:
                    inside = True
                    break
            except ValueError:
                continue
        if not inside:
            raise GitError("%r is outside the session root %s"
                           % (path, self.root))
        if must_exist and not os.path.exists(real):
            raise GitError("%r does not exist" % path)
        return real

    def _rel(self, path):
        return os.path.relpath(self._path(path), self.root).replace(os.sep, "/")

    def _prefix_path(self):
        """The session root relative to the repository top level, or ''.

        git reports paths relative to the repository root even when it runs
        in a subdirectory. A session opened on a subdirectory wants its own
        view: paths under the root, not the whole repository's names.
        """
        if self._prefix is None:
            code, out, _ = self._run(["rev-parse", "--show-toplevel"],
                                     check=False)
            prefix = ""
            if code == 0 and out.strip():
                top = os.path.realpath(out.strip())
                try:
                    rel = os.path.relpath(self.root, top)
                except ValueError:
                    rel = "."
                prefix = "" if rel == "." else rel.replace(os.sep, "/")
            self._prefix = prefix
        return self._prefix

    def _session_rel(self, path):
        prefix = self._prefix_path()
        if not prefix:
            return path
        if path == prefix:
            return "."
        if path.startswith(prefix + "/"):
            return path[len(prefix) + 1:]
        return path

    def _check_write(self):
        if self.policy == "deny":
            raise GitError("this code session is read-only (policy deny)")

    def _result(self, sub, argv, code=0, out="", err="", **extra):
        result = {"sub": sub, "command": ["git"] + argv, "root": self.root,
                  "exit_code": code, "ok": code == 0,
                  "output": _clip(out + ("\n" + err if err.strip() else ""))}
        result.update(extra)
        return result

    # --- read verbs ----------------------------------------------------

    def status(self):
        self._require()
        code, out, err = self._run(["status", "--porcelain=v1", "-z",
                                   "--branch", "--untracked-files=normal"])
        entries, branch = _parse_status(out)
        prefix = self._prefix_path()
        if prefix:
            kept = []
            for entry in entries:
                if entry["path"] == prefix or entry["path"].startswith(
                        prefix + "/"):
                    entry["path"] = self._session_rel(entry["path"])
                    if "orig_path" in entry:
                        entry["orig_path"] = self._session_rel(
                            entry["orig_path"])
                    kept.append(entry)
            entries = kept
        conflicts = [e for e in entries
                     if e["x"] in ("U",) or e["y"] in ("U",)
                     or (e["x"], e["y"]) in (("A", "A"), ("D", "D"))]
        result = self._result("status", ["status"], code, err=err,
                              branch=branch, entries=entries,
                              conflicts=conflicts,
                              dirty=bool(entries))
        return result

    def diff(self, ref=None, staged=False, path=None, stat=False):
        self._require()
        argv = ["diff", "--no-color", "--relative"]
        if staged:
            argv.append("--cached")
        if stat:
            argv.append("--stat")
        if ref:
            argv.append(str(ref))
        if path:
            argv += ["--", self._rel(path)]
        code, out, err = self._run(argv, check=False)
        if code not in (0, 1):
            raise GitError("git diff exited %d: %s" % (code, err.strip()[:300]))
        return self._result("diff", argv, code, out, err,
                            empty=(out.strip() == ""))

    def log(self, limit=20, ref=None, path=None):
        self._require()
        try:
            limit = max(1, min(int(limit or 20), 200))
        except (TypeError, ValueError):
            raise GitError("limit must be an integer")
        fmt = "%H%x1f%h%x1f%an%x1f%ae%x1f%aI%x1f%s%x1e"
        argv = ["log", "--no-color", "--format=" + fmt, "-n", str(limit)]
        if ref:
            argv.append(str(ref))
        if path:
            argv += ["--", self._rel(path)]
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git log exited %d: %s" % (code, err.strip()[:300]))
        commits = []
        for record in out.split("\x1e"):
            record = record.strip("\n")
            if not record:
                continue
            parts = record.split("\x1f")
            if len(parts) == 6:
                commits.append(dict(zip(
                    ("commit", "short", "author", "email", "date",
                     "subject"), parts)))
        return self._result("log", argv, code, err=err, commits=commits)

    def show(self, ref="HEAD", stat=False):
        self._require()
        argv = ["show", "--no-color", "--relative", "--format=fuller"]
        if stat:
            argv += ["--stat", "--oneline"]
        argv.append(str(ref or "HEAD"))
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git show exited %d: %s" % (code, err.strip()[:300]))
        return self._result("show", argv, code, out, err)

    def blame(self, path, start=None, end=None):
        self._require()
        rel = self._rel(path)
        argv = ["blame", "--line-porcelain"]
        if start:
            argv += ["-L", "%d,%s" % (int(start), int(end or start))]
        argv += ["--", rel]
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git blame exited %d: %s" % (code, err.strip()[:300]))
        lines, current = [], {}
        for row in out.split("\n"):
            if row.startswith("\t"):
                current["text"] = row[1:]
                lines.append(current)
                current = {}
                continue
            if re.match(r"^[0-9a-f]{40} \d+ \d+", row):
                head = row.split()
                current = {"commit": head[0], "line": int(head[2])}
                continue
            parts = row.split(" ", 1)
            key, value = parts[0], (parts[1] if len(parts) > 1 else "")
            if key == "author":
                current["author"] = value
            elif key == "author-time":
                current["epoch"] = int(value or 0)
            elif key == "summary":
                current["summary"] = value
            elif key == "filename":
                current["path"] = self._session_rel(value)
        return self._result("blame", argv, code, err=err, path=rel,
                            lines=lines)

    def branch(self, action="list", name=None, start=None):
        self._require()
        if action == "list":
            fmt = "%(refname:short)%1f%(objectname:short)%1f%(HEAD)%1e"
            argv = ["branch", "--list", "--format=" + fmt]
            code, out, err = self._run(argv, check=False)
            rows = []
            for rec in out.split("\x1e"):
                rec = rec.strip("\n")
                if not rec:
                    continue
                parts = rec.split("\x1f")
                if len(parts) == 3:
                    rows.append({"name": parts[0], "commit": parts[1],
                                 "current": parts[2] == "*"})
            return self._result("branch", argv, code, err=err, branches=rows)
        self._check_write()
        if action == "create":
            if not name:
                raise GitError("branch create needs a name")
            argv = ["branch", str(name)] + ([str(start)] if start else [])
        elif action == "switch":
            if not name:
                raise GitError("branch switch needs a name")
            argv = ["switch", str(name)]
        elif action == "delete":
            if not name:
                raise GitError("branch delete needs a name")
            # -d, never -D: git refuses to delete unmerged work
            argv = ["branch", "-d", str(name)]
        else:
            raise GitError("branch action must be list, create, switch "
                           "or delete")
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git %s exited %d: %s"
                           % (argv[0], code, (err or out).strip()[:300]))
        return self._result("branch", argv, code, out, err)

    def worktree(self, action="list", path=None, branch=None, ref=None):
        self._require()
        if action == "list":
            argv = ["worktree", "list", "--porcelain"]
            code, out, err = self._run(argv)
            rows, block = [], {}
            for row in out.split("\n"):
                if not row.strip():
                    if block:
                        rows.append(block)
                    block = {}
                    continue
                key, _, value = row.partition(" ")
                block[key] = value
            if block:
                rows.append(block)
            worktrees = [{"path": b.get("worktree"),
                          "head": b.get("HEAD"),
                          "branch": (b.get("branch") or "").replace(
                              "refs/heads/", "") or None,
                          "detached": "detached" in b,
                          "bare": "bare" in b} for b in rows]
            return self._result("worktree", argv, code, err=err,
                                worktrees=worktrees)
        self._check_write()
        if action == "add":
            if not path:
                raise GitError("worktree add needs a path")
            real = self._path(path)
            if os.path.exists(real) and os.listdir(real):
                raise GitError("worktree path %r is not empty" % path)
            argv = ["worktree", "add", real]
            if branch:
                exists = self._run(
                    ["rev-parse", "--verify", "--quiet",
                     "refs/heads/%s" % branch], check=False)[0] == 0
                if exists:
                    argv.append(str(branch))
                else:
                    # A branch name that does not exist yet means "make it".
                    argv = ["worktree", "add", "-b", str(branch), real]
            elif ref:
                argv += ["--detach", str(ref)]
        elif action == "remove":
            if not path:
                raise GitError("worktree remove needs a path")
            real = self._path(path, must_exist=True)
            # no --force: a dirty worktree is refused by git itself
            argv = ["worktree", "remove", real]
        elif action == "prune":
            argv = ["worktree", "prune"]
        else:
            raise GitError("worktree action must be list, add, remove or prune")
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git worktree %s exited %d: %s"
                           % (action, code, (err or out).strip()[:300]))
        return self._result("worktree", argv, code, out, err)

    def stash(self, action="list", message=None, index=0):
        self._require()
        if action == "list":
            argv = ["stash", "list"]
            code, out, err = self._run(argv)
            rows = []
            for row in out.splitlines():
                if not row.strip():
                    continue
                ref, _, rest = row.partition(": ")
                rows.append({"ref": ref, "text": rest})
            return self._result("stash", argv, code, err=err, stashes=rows)
        self._check_write()
        try:
            index = int(index or 0)
        except (TypeError, ValueError):
            raise GitError("index must be an integer")
        if action == "push":
            argv = ["stash", "push", "-u"]
            if message:
                argv += ["-m", str(message)]
        elif action in ("pop", "apply"):
            argv = ["stash", action, "stash@{%d}" % index]
        elif action == "show":
            argv = ["stash", "show", "-p", "stash@{%d}" % index]
        else:
            raise GitError("stash action must be list, push, pop, apply "
                           "or show")
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git stash %s exited %d: %s"
                           % (action, code, (err or out).strip()[:300]))
        return self._result("stash", argv, code, out, err)

    def add(self, paths=None, all=False):
        self._check_write()
        self._require()
        if all:
            argv = ["add", "-A"]
        else:
            if not isinstance(paths, list) or not paths:
                raise GitError("add needs a list of paths or all=true")
            rels = [self._rel(p) for p in paths]
            argv = ["add", "--"] + rels
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git add exited %d: %s" % (code, err.strip()[:300]))
        return self._result("add", argv, code, out, err)

    def commit(self, message, paths=None, all=False, no_verify=False):
        self._check_write()
        self._require()
        if not isinstance(message, str) or not message.strip():
            raise GitError("commit needs a non-empty message")
        argv = ["commit", "-m", message]
        if all:
            argv.append("-a")
        if no_verify:
            argv.append("--no-verify")
        if paths:
            argv += ["--"] + [self._rel(p) for p in paths]
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git commit exited %d: %s"
                           % (code, (err or out).strip()[:300]))
        head = self._run(["rev-parse", "--short", "HEAD"], check=False)[1]
        return self._result("commit", argv, code, out, err,
                            commit=head.strip())

    def merge(self, ref, abort=False, no_commit=False):
        self._check_write()
        self._require()
        if abort:
            argv = ["merge", "--abort"]
        else:
            if not ref:
                raise GitError("merge needs a ref")
            argv = ["merge", "--no-edit"]
            if no_commit:
                argv.append("--no-commit")
            argv.append(str(ref))
        code, out, err = self._run(argv, check=False)
        if code not in (0, 1):
            raise GitError("git merge exited %d: %s"
                           % (code, (err or out).strip()[:300]))
        conflicts = []
        if code == 1:
            st = self.status()
            conflicts = st["conflicts"]
        return self._result("merge", argv, code, out + "\n" + err,
                            merged=(code == 0), conflicts=conflicts)

    def bisect(self, action="start", ref=None):
        self._check_write()
        self._require()
        if action == "start":
            argv = ["bisect", "start"]
            if ref:
                argv.append(str(ref))
        elif action in ("good", "bad"):
            argv = ["bisect", action] + ([str(ref)] if ref else [])
        elif action == "reset":
            argv = ["bisect", "reset"]
        elif action == "log":
            argv = ["bisect", "log"]
        else:
            raise GitError("bisect action must be start, good, bad, reset "
                           "or log")
        code, out, err = self._run(argv, check=False)
        if code not in (0, 1) or (action != "log" and code == 1):
            raise GitError("git bisect %s exited %d: %s"
                           % (action, code, (err or out).strip()[:300]))
        return self._result("bisect", argv, code, out, err)

    def hooks(self):
        self._require()
        configured = self._run(["config", "--get", "core.hooksPath"],
                               check=False)[1].strip()
        if configured:
            hooks_dir = configured if os.path.isabs(configured) else \
                os.path.join(self.root, configured)
        else:
            hooks_dir = self._run(["rev-parse", "--git-path", "hooks"])[1]
            hooks_dir = hooks_dir.strip()
            if not os.path.isabs(hooks_dir):
                hooks_dir = os.path.join(self.root, hooks_dir)
        hooks_dir = os.path.realpath(hooks_dir)
        installed = []
        if os.path.isdir(hooks_dir):
            for name in sorted(os.listdir(hooks_dir)):
                full = os.path.join(hooks_dir, name)
                if name.endswith(".sample") or not os.path.isfile(full):
                    continue
                if os.access(full, os.X_OK):
                    installed.append(name)
        return {"sub": "hooks", "root": self.root,
                "hooks_path": hooks_dir,
                "configured": configured or None,
                "installed": installed,
                "note": ("git runs these files on commit/merge/push; a "
                         "commit in this session executes them")}

    def remote(self):
        self._require()
        argv = ["remote", "-v"]
        code, out, err = self._run(argv, check=False)
        rows = []
        for row in out.splitlines():
            name, _, rest = row.partition("\t")
            url, _, kind = rest.partition(" ")
            if name:
                rows.append({"name": name, "url": url,
                             "kind": kind.strip("()")})
        return self._result("remote", argv, code, err=err, remotes=rows)

    def tag(self, action="list", name=None, ref=None):
        self._require()
        if action == "list":
            argv = ["tag", "--list"]
            code, out, err = self._run(argv, check=False)
            return self._result("tag", argv, code, err=err,
                                tags=[t for t in out.split() if t])
        self._check_write()
        if not name:
            raise GitError("tag %s needs a name" % action)
        if action == "create":
            argv = ["tag", str(name)] + ([str(ref)] if ref else [])
        elif action == "delete":
            argv = ["tag", "-d", str(name)]
        else:
            raise GitError("tag action must be list, create or delete")
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("git tag exited %d: %s" % (code, err.strip()[:300]))
        return self._result("tag", argv, code, out, err)

    def rev(self, ref="HEAD"):
        self._require()
        argv = ["rev-parse", "--verify", str(ref or "HEAD")]
        code, out, err = self._run(argv, check=False)
        if code != 0:
            raise GitError("unknown revision %r" % ref)
        return self._result("rev", argv, code, err=err,
                            commit=out.strip())

    def dispatch(self, sub, **kw):
        """One named git operation. Unknown names are refused, never passed."""
        handlers = {
            "status": lambda: self.status(),
            "diff": lambda: self.diff(kw.get("ref"), bool(kw.get("staged")),
                                      kw.get("path"), bool(kw.get("stat"))),
            "log": lambda: self.log(kw.get("limit") or 20, kw.get("ref"),
                                    kw.get("path")),
            "show": lambda: self.show(kw.get("ref") or "HEAD",
                                      bool(kw.get("stat"))),
            "blame": lambda: self.blame(kw.get("path"), kw.get("start"),
                                        kw.get("end")),
            "branch": lambda: self.branch(kw.get("branch_action") or "list",
                                          kw.get("name"), kw.get("start")),
            "worktree": lambda: self.worktree(
                kw.get("worktree_action") or "list", kw.get("path"),
                kw.get("branch"), kw.get("ref")),
            "stash": lambda: self.stash(kw.get("stash_action") or "list",
                                        kw.get("message"), kw.get("index", 0)),
            "add": lambda: self.add(kw.get("paths"), bool(kw.get("all"))),
            "commit": lambda: self.commit(kw.get("message"), kw.get("paths"),
                                          bool(kw.get("all")),
                                          bool(kw.get("no_verify"))),
            "merge": lambda: self.merge(kw.get("ref"),
                                        bool(kw.get("abort")),
                                        bool(kw.get("no_commit"))),
            "bisect": lambda: self.bisect(kw.get("bisect_action") or "start",
                                          kw.get("ref")),
            "hooks": self.hooks,
            "remote": self.remote,
            "tag": lambda: self.tag(kw.get("tag_action") or "list",
                                    kw.get("name"), kw.get("ref")),
            "rev": lambda: self.rev(kw.get("ref") or "HEAD"),
        }
        handler = handlers.get(sub)
        if handler is None:
            raise GitError("unknown git subcommand %r (one of %s)"
                           % (sub, ", ".join(sorted(handlers))))
        started = time.time()
        result = handler()
        result["duration_s"] = round(time.time() - started, 3)
        return result


def _parse_status(out):
    """(entries, branch) from ``git status --porcelain=v1 -z --branch``."""
    tokens = out.split("\x00")
    entries, branch = [], {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if tok.startswith("## "):
            head = tok[3:]
            if head.startswith("No commits yet on "):
                branch = {"head": head[len("No commits yet on "):]}
                continue
            name, _, rest = head.partition("...")
            branch = {"head": name}
            if rest:
                branch["upstream"] = rest.split(" ")[0]
                for word in ("ahead", "behind"):
                    m = re.search(r"%s (\d+)" % word, rest)
                    if m:
                        branch[word] = int(m.group(1))
            continue
        if len(tok) < 4:
            continue
        x, y, path = tok[0], tok[1], tok[3:]
        entry = {"x": x, "y": y, "path": path}
        if x in ("R", "C") or y in ("R", "C"):
            if i < len(tokens):
                entry["orig_path"] = tokens[i]
                i += 1
        entries.append(entry)
    return entries, branch
