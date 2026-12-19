"""Human-style code-understanding probes over an ingested repository.

Two small repositories are written to disk (a service package and a worker
queue), ingested through the real engine, and then asked the questions a
person asks about code: what does this do, where is X handled, what calls
X, how do the modules interact, walk me through this file, why would this
fail, how does data reach the database, draw the flow.

Every expectation is derived from the source that was written - a symbol's
own name, the calls it makes, the import edges - never from a stored answer
key. A question that names something absent must say it is absent rather
than quote the nearest chunk.

The probes marked "heldout" were written after the implementation and are
kept in the same table so a later change cannot quietly tune only the
development set.
"""
import os
import re
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
ORGAN = os.environ.get("REBAR_ORGAN_RS_BIN") or os.path.join(
    REBAR_HOME, "organ-rs", "target", "release", "rebar-organ")
FASTPATH = os.environ.get("REBAR_FASTPATH_LIB") or os.path.join(
    REBAR_HOME, "core-rs", "target", "release", "librebar_core.so")
if os.path.isdir(os.path.join(REBAR_HOME, "core_py")):
    sys.path.insert(0, os.path.join(REBAR_HOME, "tool_system"))
    sys.path.insert(0, REBAR_HOME)

pytestmark = [
    pytest.mark.skipif(not os.path.isdir(os.path.join(REBAR_HOME, "core_py")),
                       reason="no rebar checkout at %s" % REBAR_HOME),
    pytest.mark.skipif(not os.path.isfile(ORGAN),
                       reason="no rebar-organ binary at %s" % ORGAN),
    pytest.mark.skipif(not os.path.isfile(FASTPATH),
                       reason="no core-rs fastpath at %s" % FASTPATH),
]

SVC = {
    "pkg/db.py": '''"""A tiny database wrapper."""
import sqlite3


class Store:
    """Keeps one sqlite handle."""

    def __init__(self, path):
        self.path = path
        self.conn = None

    def connect(self):
        """Open the connection lazily."""
        if self.conn is None:
            self.conn = sqlite3.connect(self.path)
        return self.conn

    def query(self, sql, args=()):
        """Run one statement and return every row."""
        return self.connect().execute(sql, args).fetchall()


def open_store(path):
    """Build a Store for a database file."""
    return Store(path)
''',
    "pkg/auth.py": '''"""Password hashing and sessions."""
import hashlib

from .db import open_store


def hash_password(raw, salt=None):
    """Return (salt, hex digest) for a password."""
    salt = salt or "s"
    return salt, hashlib.sha256((salt + raw).encode()).hexdigest()


class Session:
    """A logged-in session."""

    def __init__(self, store, user):
        self.store = store
        self.user = user

    def login(self, raw):
        """Check a password against the stored hash."""
        row = self.store.query("select salt, digest from users", ())
        if not row:
            return False
        salt, digest = row[0]
        return hash_password(raw, salt)[1] == digest

    def logout(self):
        """Forget the session."""
        self.user = None


def make_session(db_path, user):
    """Open the store and return a Session."""
    return Session(open_store(db_path), user)
''',
    "pkg/app.py": '''"""Command line entry point."""
import sys

from .auth import make_session


def run(argv):
    """Dispatch a login command line."""
    session = make_session(argv[1], argv[2])
    if not session.login(argv[3]):
        print("bad password")
        return 1
    return 0


def main():
    """Run with the process arguments."""
    return run(sys.argv)
''',
}

PIPE = {
    "src/pipe/jobs.py": '''"""Job records and the queue that holds them."""
from dataclasses import dataclass, field
from enum import Enum


class State(Enum):
    """Lifecycle of one job."""
    QUEUED = "queued"
    FAILED = "failed"


@dataclass
class Job:
    """One unit of work: a name and an attempt counter."""
    name: str
    payload: dict = field(default_factory=dict)
    attempts: int = 0
    state: State = State.QUEUED


class Queue:
    """A FIFO of jobs with a bounded retry policy."""

    def __init__(self, max_attempts=3):
        self.items = []
        self.max_attempts = max_attempts

    def enqueue(self, job):
        """Put a job at the back of the queue."""
        self.items.append(job)
        return job

    def dequeue(self):
        """Take the next job, or None when the queue is empty."""
        if not self.items:
            return None
        return self.items.pop(0)

    def retry(self, job):
        """Requeue a failed job until max_attempts, then mark it failed."""
        job.attempts += 1
        if job.attempts >= self.max_attempts:
            job.state = State.FAILED
            return False
        job.state = State.QUEUED
        self.enqueue(job)
        return True
''',
    "src/pipe/worker.py": '''"""The worker loop: take a job, run its handler, retry on failure."""
from .jobs import Queue, State

HANDLERS = {}


def handler(name):
    """Register a function as the handler for a job name."""
    def wrap(fn):
        HANDLERS[name] = fn
        return fn
    return wrap


@handler("add")
def add(job):
    """Add the two numbers in the payload."""
    return job.payload["a"] + job.payload["b"]


def process(job):
    """Run one job's handler and update its state."""
    fn = HANDLERS.get(job.name)
    if fn is None:
        raise KeyError("no handler for %s" % job.name)
    job.state = State.RUNNING
    try:
        result = fn(job)
    except Exception:
        job.state = State.FAILED
        raise
    job.state = State.DONE
    return result


def run_job(queue):
    """Take one job, run it, and retry it on failure."""
    job = queue.dequeue()
    if job is None:
        return None
    try:
        return process(job)
    except Exception:
        queue.retry(job)
        return None
''',
    "src/pipe/cli.py": '''"""Command line entry point for the worker queue."""
import argparse

from .jobs import Job, Queue
from .worker import drain


def build_parser():
    """The argument parser for the queue command."""
    p = argparse.ArgumentParser(prog="pipe")
    p.add_argument("--limit", type=int, default=10)
    return p


def main(argv=None):
    """Seed the queue and drain it."""
    args = build_parser().parse_args(argv)
    q = Queue()
    q.enqueue(Job(name="add", payload={"a": 1, "b": 2}))
    return drain(q, args.limit)
''',
    "conf/config.yaml": "worker:\n  pool: 4\n  timeout: 30\nqueue:\n"
                        "  max_attempts: 3\n  backend: memory\n",
}

# (id, repo, question, required regexes, forbidden regexes, heldout)
PROBES = [
    ("file", "svc", "explain pkg/auth.py",
     [r"Session", r"hash_password", r"login", r"logout", r"open_store"], []),
    ("func", "svc", "what does hash_password do",
     [r"sha256", r"salt", r"digest"], []),
    ("class", "svc", "what does the Session class do",
     [r"login", r"logout", r"store|token"], []),
    ("where", "svc", "where is login handled",
     [r"pkg/auth\.py", r"Session\.login"], []),
    ("import", "svc", "what imports open_store",
     [r"pkg/auth\.py", r"pkg/db\.py"], []),
    ("calls", "svc", "what calls make_session", [r"\brun\b", r"pkg/app\.py"], []),
    ("modules", "svc", "how do the modules interact",
     [r"pkg/app\.py", r"pkg/auth\.py", r"pkg/db\.py"], []),
    ("walk", "svc", "walk me through pkg/app.py",
     [r"reading order", r"\brun\b", r"\bmain\b"], []),
    ("flow", "svc", "how does a password reach the database",
     [r"hash_password", r"login", r"query"], []),
    ("diagram", "svc", "draw a diagram of how the modules interact",
     [r"(?i)flowchart", r"pkg_app_py", r"pkg_auth_py", r"pkg_db_py"], []),
    ("error", "svc", "why would login fail",
     [r"\brow\b", r"returns False"], []),
    ("missing", "svc", "where is frobnicate handled",
     [r"not in the ingested code"], [r"^### "]),
    # ---- held out: written after the implementation ---------------------
    ("h-func", "pipe", "what does Queue.enqueue do", [r"append", r"items"], []),
    ("h-where", "pipe", "where is retry handled",
     [r"jobs\.py", r"Queue\.retry"], []),
    ("h-calls", "pipe", "what calls process",
     [r"run_job", r"worker\.py"], []),
    ("h-modules", "pipe", "how do jobs.py and worker.py interact",
     [r"worker\.py.*jobs\.py|jobs\.py.*worker\.py", r"Job|Queue"], []),
    ("h-walk", "pipe", "walk me through src/pipe/worker.py",
     [r"process", r"run_job"], []),
    ("h-error", "pipe", "why would run_job fail", [r"retry", r"except|queue"], []),
    ("h-config", "pipe", "what does config.yaml configure",
     [r"worker\.pool", r"queue\.backend"], []),
    ("h-import", "pipe", "what imports Job",
     [r"src/pipe/cli\.py|tests|worker\.py"], []),
    ("h-flow", "pipe", "how does a job reach the worker",
     [r"Job|enqueue", r"run_job|process|worker"], []),
]


def _write_repo(base, files):
    for rel, text in files.items():
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    return base


@pytest.fixture(scope="module")
def engines(tmp_path_factory):
    os.environ["REBAR_ORGAN_RS_BIN"] = ORGAN
    os.environ["REBAR_TOTEM"] = "0"
    import rebar_mcp_server.engine as engine

    out = {}
    for key, files in (("svc", SVC), ("pipe", PIPE)):
        base = str(tmp_path_factory.mktemp("repo_" + key))
        repo = _write_repo(base, files)
        data = str(tmp_path_factory.mktemp("data_" + key))
        ctl = engine.ToolCtl(user="cu", data=data)
        ing = ctl.handle("read everything in %s" % repo)
        assert ing.get("status") == "done", ing
        out[key] = (ctl, repo)
    return out


def _text(r):
    if not isinstance(r, dict):
        return str(r)
    parts = []
    for k in ("value", "markdown", "detail", "answer", "reply", "note",
              "summary", "source", "subject", "failures", "output_tail"):
        v = r.get(k)
        if v is None:
            continue
        parts.append(v if isinstance(v, str) else str(v))
    return "\n".join(parts)


@pytest.mark.parametrize("pid,repo,q,must,forbid", PROBES,
                         ids=[p[0] for p in PROBES])
def test_code_probe(engines, pid, repo, q, must, forbid):
    ctl, _repo = engines[repo]
    r = ctl.handle(q)
    text = _text(r)
    for pat in must:
        assert re.search(pat, text, re.I | re.M), \
            "probe %s: %r missing from %r" % (pid, pat, text[:600])
    for pat in forbid:
        assert not re.search(pat, text, re.I | re.M), \
            "probe %s: forbidden %r in %r" % (pid, pat, text[:600])
