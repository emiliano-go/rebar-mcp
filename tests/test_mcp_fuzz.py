#!/usr/bin/env python3
"""MCP chaos suite: malformed JSON-RPC, hostile params and a server that must not die.

The roundtrip suite proves the tools work. This one is the general net around
the stdio protocol: lines that are not JSON, JSON that is not an object
(batches, scalars), methods and params of the wrong type, unknown methods,
huge and deeply nested params, unpaired surrogates, invalid UTF-8, duplicate
ids, pipelined and concurrent requests, session eviction and a server that is
killed and restarted. For every case the invariants are:

  * the process is still alive and answers the next request;
  * every stdout line is a complete JSON-RPC document - never a traceback or a
    stray print;
  * a request with an id gets exactly one answer carrying that id;
  * a notification gets no answer;
  * stderr may carry logs, but never an uncaught traceback.

Deterministic and hermetic: temp data root, the registry from this checkout,
REBAR_HOME pointing at the companion rebar checkout.

Run: python3 tests/test_mcp_fuzz.py
"""
import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
DATA = tempfile.mkdtemp(prefix="mcp_fuzz_data_")

env = os.environ.copy()
env["REBAR_MCP_HOME"] = ROOT
env["REBAR_TOTEM"] = "0"
env["REBAR_TOOL_DATA"] = DATA
env["REBAR_MCP_MAX_LINE"] = "65536"
parts = [ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")]
if env.get("PYTHONPATH"):
    parts.append(env["PYTHONPATH"])
env["PYTHONPATH"] = os.pathsep.join(parts)

PASS = 0
FAIL = 0
FAILED = []


def gate(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS %s" % name)
    else:
        FAIL += 1
        FAILED.append(name)
        print("FAIL %s :: %s" % (name, str(detail)[:400]))


class Mcp:
    """The server as a child process, with deadline-bounded reads."""

    def __init__(self):
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "rebar_mcp_server.server"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, env=env, text=True, bufsize=1)
        self.q = queue.Queue()
        self.lines = []
        self.err = []
        self.n = 0
        threading.Thread(target=self._read_out, daemon=True).start()
        threading.Thread(target=self._read_err, daemon=True).start()

    def _read_out(self):
        for line in self.proc.stdout:
            self.q.put(line)
        self.q.put(None)

    def _read_err(self):
        for line in self.proc.stderr:
            self.err.append(line)

    def send_raw(self, text):
        self.proc.stdin.write(text)
        self.proc.stdin.flush()

    def send(self, msg):
        self.send_raw(json.dumps(msg) + "\n")

    def next_line(self, timeout=120):
        """One stdout line, or None on the deadline / EOF."""
        try:
            item = self.q.get(timeout=timeout)
        except queue.Empty:
            return None
        self.lines.append(item)
        return item

    def response(self, rid, timeout=120):
        """The answer carrying this id, skipping anything that is not it."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            line = self.next_line(max(0.1, deadline - time.time()))
            if line is None:
                return None
            try:
                msg = json.loads(line)
            except ValueError:
                return {"_bad_line": line}
            if isinstance(msg, dict) and msg.get("id") == rid:
                return msg
        return None

    def request(self, method, params=None, rid=None, timeout=120):
        if rid is None:
            self.n += 1
            rid = self.n
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        self.send(msg)
        return rid, self.response(rid, timeout)

    def initialize(self):
        rid, res = self.request("initialize", {
            "protocolVersion": "2025-06-18", "capabilities": {},
            "clientInfo": {"name": "fuzz", "version": "0"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized",
                   "params": {}})
        return res

    def alive(self):
        return self.proc.poll() is None

    def stderr_text(self):
        return "".join(self.err)

    def stop(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5)


def no_traceback(text):
    return "Traceback (most recent call last)" not in text


def _mcp():
    mcp = Mcp()
    return mcp


def _a_hard_kill_the_way_a_supervisor_or_an_oom(sid):

    # ------------------------------------------------- H. kill and restart
    mcp2 = Mcp()
    try:
        init2 = mcp2.initialize()
        gate("H1 a killed server restarts cleanly",
             isinstance(init2, dict) and (init2.get("result") or {}).get(
                 "serverInfo"), init2)
        rid, res = mcp2.request("tools/call", {"name": "rebar_handle",
                                              "arguments": {
                                                  "text": "hi",
                                                  "session": sid}})
        result = (res or {}).get("result") or {}
        gate("H2 a session id from the old process is unknown after restart",
             result.get("isError") is True, res)
    finally:
        mcp2.stop()

    # ------------------------------------------------ I. invalid UTF-8 bytes
    import select
    proc = subprocess.Popen([sys.executable, "-m", "rebar_mcp_server.server"],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, bufsize=0)
    return proc, select


def _i_invalid_utf_8_bytes():

    print("\n%d passed, %d failed" % (PASS, FAIL))
    if FAILED:
        print("failed: %s" % ", ".join(FAILED))


def main():
    mcp = _mcp()
    try:
        init = mcp.initialize()
        gate("A0 initialize answers with the protocol version",
             isinstance(init, dict) and (init.get("result") or {}).get(
                 "protocolVersion") == "2025-06-18", init)

        # ------------------------------------------------------ A. framing
        mcp.send_raw("\n\n   \n")
        rid, res = mcp.request("ping")
        gate("A1 blank and whitespace lines are ignored",
             isinstance(res, dict) and res.get("result") == {}, res)

        mcp.send_raw("{not json\n")
        line = mcp.next_line(10)
        gate("A2 invalid JSON is a -32700 parse error", "-32700" in (line or ""),
             line)

        huge = '{"jsonrpc":"2.0","id":"huge","method":"ping","params":{"x":"%s"}}' \
               % ("y" * 70000)
        mcp.send_raw(huge + "\n")
        line = mcp.next_line(20)
        gate("A3 an over-long line is refused, not buffered forever",
             "-32600" in (line or "") and "longer than" in (line or ""), line)
        rid, res = mcp.request("ping")
        gate("A4 the server still answers after an over-long line",
             isinstance(res, dict) and res.get("result") == {}, res)

        # ---------------------------------------------- B. JSON-RPC shapes
        for name, raw in (("an empty batch", "[]"),
                          ("a batch", '[{"jsonrpc":"2.0","id":1,"method":"ping"}]'),
                          ("null", "null"),
                          ("a string", '"x"'),
                          ("a number", "42"),
                          ("a boolean", "true"),
                          ("no method", "{}"),
                          ("a numeric method",
                           '{"jsonrpc":"2.0","id":9,"method":5}'),
                          ("an empty method",
                           '{"jsonrpc":"2.0","id":9,"method":""}'),
                          ("array params",
                           '{"jsonrpc":"2.0","id":9,"method":"ping","params":[]}'),
                          ("string params",
                           '{"jsonrpc":"2.0","id":9,"method":"ping","params":"x"}'),
                          ("numeric params",
                           '{"jsonrpc":"2.0","id":9,"method":"ping","params":5}')):
            mcp.send_raw(raw + "\n")
            line = mcp.next_line(10)
            msg = json.loads(line) if line else None
            gate("B1 %s gets a JSON-RPC error, not a crash" % name,
                 isinstance(msg, dict) and "error" in msg, line)
            if not mcp.alive():
                break
        gate("B2 the server survived every malformed shape", mcp.alive(),
             mcp.stderr_text()[-400:])

        # id shapes are echoed, not interpreted
        for name, rid_value in (("null", None), ("an object", {"a": 1}),
                                ("a list", [1, 2]), ("a string", "id-str"),
                                ("a float", 1.5)):
            mcp.send({"jsonrpc": "2.0", "id": rid_value, "method": "ping"})
            msg = mcp.response(rid_value, timeout=10)
            gate("B3 an id that is %s is echoed" % name,
                 isinstance(msg, dict) and msg.get("id") == rid_value, msg)

        # ------------------------------------------------ C. methods
        rid, res = mcp.request("tools/list")
        names = [t.get("name") for t in ((res or {}).get("result") or {}).get("tools") or []]
        gate("C1 tools/list names both engine and record tools",
             isinstance(res, dict) and "rebar_handle" in names
             and "shopping" in names, names[:6])

        rid, res = mcp.request("resources/list")
        gate("C2 resources/list is an empty list",
             isinstance(res, dict) and res.get("result") == {"resources": []}, res)

        rid, res = mcp.request("no/such/method")
        gate("C3 an unknown method is -32601",
             isinstance(res, dict) and (res.get("error") or {}).get("code") == -32601,
             res)

        mcp.send({"jsonrpc": "2.0", "method": "no/such/notification"})
        gate("C4 an unknown notification gets no answer",
             mcp.next_line(2) is None)

        mcp.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        gate("C5 initialized notification gets no answer",
             mcp.next_line(2) is None)

        rid, res = mcp.request("tools/call", {"name": "not_a_tool",
                                             "arguments": {}})
        result = (res or {}).get("result") or {}
        gate("C6 an unknown tool is an isError result, not a crash",
             result.get("isError") is True, res)

        rid, res = mcp.request("tools/call", {"name": "rebar_handle",
                                             "arguments": "not-an-object"})
        gate("C7 non-object arguments are -32602",
             isinstance(res, dict) and (res.get("error") or {}).get("code") == -32602,
             res)

        for name, args in (
                ("a list tool name", {"name": ["x"]}),
                ("an object session", {"name": "rebar_handle",
                                       "arguments": {"text": "hi",
                                                     "session": {"x": 1}}}),
                ("an unknown session", {"name": "rebar_handle",
                                        "arguments": {"text": "hi",
                                                      "session": "nope"}}),
                ("a dunder attribute", {"name": "rebar_engine_attr",
                                        "arguments": {"name": "__class__"}}),
                ("a dunder method", {"name": "rebar_engine_call",
                                     "arguments": {"method": "__init__"}}),
                ("a dunder class attribute", {"name": "rebar_engine_class",
                                              "arguments": {"name": "__dict__"}})):
            rid, res = mcp.request("tools/call", args)
            result = (res or {}).get("result") or {}
            gate("C8 %s is refused as isError" % name,
                 result.get("isError") is True, res)

        # ------------------------------------------------- D. sessions
        rid, res = mcp.request("tools/call", {"name": "rebar_open_session",
                                             "arguments": {}})
        sid = ((res or {}).get("result") or {}).get("structuredContent", {}).get(
            "session") if isinstance((res or {}).get("result"), dict) else None
        if not sid:
            sid = (((res or {}).get("result") or {}).get("content") or [{}])[0].get("text")
            try:
                sid = json.loads(sid).get("session")
            except (ValueError, AttributeError):
                sid = None
        gate("D1 a session opens", isinstance(sid, str) and bool(sid), res)

        rid, res = mcp.request("tools/call", {
            "name": "shopping", "arguments": {"action": "create", "item": "milk",
                                             "session": sid}})
        result = (res or {}).get("result") or {}
        gate("D2 the session serves a record tool", result.get("isError") is False,
             res)

        rid, res = mcp.request("tools/call", {"name": "rebar_close_session",
                                             "arguments": {"session": sid}})
        gate("D3 the session closes", not ((res or {}).get("result") or {}).get(
            "isError", False), res)

        rid, res = mcp.request("tools/call", {
            "name": "shopping", "arguments": {"action": "query",
                                             "session": sid}})
        result = (res or {}).get("result") or {}
        gate("D4 a closed session is an isError, not a crash",
             result.get("isError") is True
             and "unknown session" in json.dumps(result), res)

        # eviction is a pure data-structure rule: test it without 257 engines
        sys.path.insert(0, ROOT)
        from rebar_mcp_server import server as srv_mod
        real_controller = srv_mod._controller
        try:
            srv_mod._controller = lambda cfg: object()
            srv_mod._SESSIONS.clear()
            srv_mod._ORDER.clear()
            sids = [srv_mod._open({})["session"]
                    for _ in range(srv_mod._MAX_SESSIONS + 4)]
            gate("D5 the session table is capped at MAX_SESSIONS",
                 len(srv_mod._SESSIONS) == srv_mod._MAX_SESSIONS
                 and len(srv_mod._ORDER) == srv_mod._MAX_SESSIONS,
                 (len(srv_mod._SESSIONS), srv_mod._MAX_SESSIONS))
            gate("D6 the oldest sessions are the ones evicted",
                 sids[0] not in srv_mod._SESSIONS
                 and sids[-1] in srv_mod._SESSIONS)
        finally:
            srv_mod._controller = real_controller
            srv_mod._SESSIONS.clear()
            srv_mod._ORDER.clear()

        # --------------------------------------- E. huge / hostile params
        for name, value in (
                ("lone surrogate", "\ud800"),
                ("NUL and controls", "a\x00b\x01c"),
                ("emoji", "\U0001F600")):
            rid, res = mcp.request("tools/call", {"name": "rebar_engine_attr",
                                                  "arguments": {"name": value}})
            gate("E1 %s in params is answered" % name, isinstance(res, dict),
                 res)
        gate("E2 no traceback on stderr after hostile params",
             no_traceback(mcp.stderr_text()), mcp.stderr_text()[-400:])

        deep = []
        for _ in range(2000):
            deep = [deep]
        rid, res = mcp.request("tools/call", {"name": "rebar_engine_attr",
                                              "arguments": {"name": deep}})
        gate("E3 a deeply nested param is -32600 (was a stack overflow)",
             isinstance(res, dict) and (res.get("error") or {}).get("code") == -32600,
             res)

        big = "z" * 50000
        rid, res = mcp.request("tools/call", {"name": "rebar_engine_attr",
                                              "arguments": {"name": big}}, timeout=60)
        gate("E4 a large param under the line cap is answered",
             isinstance(res, dict), res)

        # ---------------------------------------- F. pipelining/concurrency
        mcp.n += 1
        first = mcp.n
        for _ in range(20):
            mcp.n += 1
            mcp.send({"jsonrpc": "2.0", "id": mcp.n, "method": "ping"})
        got = [mcp.response(first + i, timeout=20) for i in range(1, 21)]
        gate("F1 20 pipelined requests get 20 matching answers",
             all(isinstance(m, dict) and m.get("id") == first + i
                 for i, m in enumerate(got, 1)),
             [m and m.get("id") for m in got])

        dup_id = "duplicate-id"
        mcp.send({"jsonrpc": "2.0", "id": dup_id, "method": "ping"})
        mcp.send({"jsonrpc": "2.0", "id": dup_id, "method": "ping"})
        two = [mcp.next_line(10), mcp.next_line(10)]
        gate("F2 a duplicate id gets two answers and no crash",
             all(l and json.loads(l).get("id") == dup_id for l in two), two)

        errors = []
        lock = threading.Lock()
        sent = []

        def writer(i):
            try:
                with lock:
                    mcp.n += 1
                    rid = mcp.n
                    sent.append(rid)
                    mcp.send({"jsonrpc": "2.0", "id": rid, "method": "ping"})
            except Exception as exc:  # noqa: BLE001
                errors.append("%s: %s" % (type(exc).__name__, exc))

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # one reader: concurrent writers must not interleave into broken lines
        seen = set()
        for _ in range(len(sent)):
            line = mcp.next_line(30)
            try:
                seen.add(json.loads(line).get("id"))
            except (ValueError, TypeError, AttributeError):
                pass
        gate("F3 8 concurrent writers produce 8 intact requests",
             len(sent) == 8 and seen == set(sent) and not errors,
             (len(sent), sorted(seen), errors[:2]))

        # -------------------------------------------- G. wire hygiene
        bad = []
        for line in mcp.lines:
            try:
                msg = json.loads(line)
            except ValueError:
                bad.append(line)
                continue
            if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
                bad.append(line)
        gate("G1 every stdout line was a JSON-RPC document", not bad,
             bad[:2])
        gate("G2 no traceback on stderr during the whole session",
             no_traceback(mcp.stderr_text()), mcp.stderr_text()[-500:])
        gate("G3 the process is still alive at the end", mcp.alive(),
             mcp.proc.poll())
    finally:
        # a hard kill, the way a supervisor or an OOM does it
        if mcp.proc.poll() is None:
            mcp.proc.kill()
        mcp.stop()
    proc, select = _a_hard_kill_the_way_a_supervisor_or_an_oom(sid)
    try:
        proc.stdin.write(b"\xff\n")
        proc.stdin.write(b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n')
        proc.stdin.flush()
        out = b""
        deadline = time.time() + 15
        while time.time() < deadline and out.count(b"\n") < 2:
            ready, _w, _x = select.select([proc.stdout], [], [],
                                         max(0.1, deadline - time.time()))
            if not ready:
                break
            part = os.read(proc.stdout.fileno(), 4096)
            if not part:
                break
            out += part
        lines = out.splitlines()
        gate("I1 invalid UTF-8 is a parse error, not a dead session",
             len(lines) >= 2 and b"-32700" in lines[0] and b'"id": 1' in lines[1],
             out[:240])
    finally:
        proc.kill()
        proc.wait(timeout=10)
    _i_invalid_utf_8_bytes()
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
