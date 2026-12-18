#!/usr/bin/env python3
"""Answer parity and interleaved latency A/B for the MCP split.

The same 20 prompts run against two engines holding the same registry and
separate but identically-prepared data roots:

  local  - rebar_mcp_server.engine.ToolCtl in this process (the pre-split
           shape, and the documented test seam)
  wire   - rebartools.tool_ctl.ToolCtl from the rebar checkout, which reaches
           the same engine through the MCP server subprocess

Parity is the gate: every answer must match after normalising the fields
that are clocks (timestamps, elapsed times) or containers JSON changes
(tuples become lists). Latency is a measurement, not a gate: calls are
interleaved (local, wire, then wire, local on the next round) so machine
drift cannot favour one side, and the median ratio is reported.

Run: python3 tests/bench_mcp_overhead.py [--rounds 3]
Needs the rebar checkout: REBAR_HOME, else ../rebar.
"""
import argparse
import json
import os
import statistics
import sys
import tempfile
import time

os.environ["REBAR_TOTEM"] = "0"
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(ROOT), "rebar")
for _p in (ROOT, REBAR_HOME, os.path.join(REBAR_HOME, "tool_system")):
    sys.path.insert(0, _p)
os.environ.setdefault("REBAR_MCP_HOME", ROOT)

PROMPTS = [
    "add milk to my shopping list",
    "what is on my shopping list",
    "i spent 12.50 on coffee",
    "how much did i spend on coffee",
    "schedule a meeting with Ana tomorrow at 15:00",
    "what meetings do i have",
    "add contact Marc",
    "what is 12 * 7 + 3",
    "convert 10 usd to eur",
    "remember that wifi is net5",
    "what is the wifi",
    "add an invoice for acme worth 100 due 2026-12-20",
    "what invoices are due",
    "add a book dune",
    "list my books",
    "hello",
    "what can you do",
    "add an issue: login broken",
    "remove milk from my shopping list",
    "what is the date",
]

CLOCK_KEYS = {"valid_from", "valid_to", "was", "created_at", "updated_at",
              "elapsed_ms", "latency_ms", "duration_ms", "timestamp",
              "since", "at"}


def norm(value):
    """Compare what the answer says, not when it was said or how it was typed."""
    if isinstance(value, dict):
        return {str(k): norm(v) for k, v in value.items()
                if k not in CLOCK_KEYS}
    if isinstance(value, (list, tuple)):
        return [norm(v) for v in value]
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def one_turn(ctl, text):
    t0 = time.perf_counter()
    r = ctl.handle(text)
    dt = time.perf_counter() - t0
    follow = None
    if r.get("status") == "pending_confirm":
        t1 = time.perf_counter()
        follow = ctl.handle("confirm")
        dt += time.perf_counter() - t1
    return r, follow, dt


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--json", action="store_true")
    ns = ap.parse_args(argv)

    from rebar_mcp_server import testing
    from rebartools.tool_ctl import ToolCtl as WireCtl

    roots = {kind: tempfile.mkdtemp(prefix="parity_%s_" % kind)
             for kind in ("local", "wire")}
    ctls = {"local": testing.engine_ctl(user="default", data=roots["local"]),
            "wire": WireCtl(user="default", data=roots["wire"])}

    answers = {"local": [], "wire": []}
    times = {"local": [], "wire": []}
    for i, prompt in enumerate(PROMPTS):
        order = ("local", "wire") if i % 2 == 0 else ("wire", "local")
        for kind in order:
            r, follow, dt = one_turn(ctls[kind], prompt)
            answers[kind].append((r, follow))
            times[kind].append(dt)

    mismatches = []
    for i, prompt in enumerate(PROMPTS):
        a, b = norm(answers["local"][i]), norm(answers["wire"][i])
        if a != b:
            mismatches.append({"prompt": prompt, "local": a, "wire": b})

    # interleaved latency: another pass, alternating the leading side
    perf = {"local": [], "wire": []}
    for rnd in range(ns.rounds):
        for i, prompt in enumerate(PROMPTS):
            order = ("local", "wire") if (i + rnd) % 2 == 0 else ("wire", "local")
            for kind in order:
                t0 = time.perf_counter()
                ctls[kind].handle(prompt)
                perf[kind].append(time.perf_counter() - t0)

    med = {k: statistics.median(v) for k, v in perf.items()}
    report = {
        "prompts": len(PROMPTS),
        "parity": "ok" if not mismatches else "FAIL",
        "mismatches": mismatches[:3],
        "median_ms": {k: round(v * 1000, 2) for k, v in med.items()},
        "wire_over_local": round(med["wire"] / med["local"], 3),
    }
    if ns.json:
        print(json.dumps(report, indent=2))
    else:
        print("parity: %d/%d prompts identical"
              % (len(PROMPTS) - len(mismatches), len(PROMPTS)))
        for m in mismatches[:3]:
            print("  MISMATCH %r\n    local=%r\n    wire =%r"
                  % (m["prompt"], m["local"], m["wire"]))
        print("latency (interleaved, %d rounds): local %.2f ms, wire %.2f ms,"
              " wire/local %.3fx"
              % (ns.rounds, report["median_ms"]["local"],
                 report["median_ms"]["wire"], report["wire_over_local"]))
    return 0 if not mismatches else 1


if __name__ == "__main__":
    sys.exit(main())
