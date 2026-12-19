#!/usr/bin/env python3
"""Calculator: arithmetic is computed, never retrieved and never executed.

Gates:
  1. owner's sentence - "what is 17 plus 26" answers 43 (the turn used to
                        refuse and offer the web, or quote the archive);
  2. spellings   - word operators and symbols are the same request, with
                   lead-ins ("what's", "how much is"), thousands commas,
                   decimals, negatives, parentheses and precedence;
  3. powers      - ^, **, "to the power of" and "squared" agree;
  4. percent     - "10% of 50" is 5; a percent between two numbers is modulo;
  5. bounds      - a huge exponent is refused fast, a huge result is refused,
                   and division by zero is named;
  6. malformed   - arithmetic-shaped nonsense refuses as bad_expression;
  7. no code     - names, calls and attributes never reach the interpreter;
  8. ownership   - currency conversions and record requests keep their tools;
  9. declared    - calculator is a built-in surface with a read capability;
 10. render      - the chat text is the answer line, never the result JSON.

Run: .venv/bin/python tool_system/calculator_test.py
Hermetic: temp data root under /var/tmp, REBAR_TOTEM off.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(os.path.dirname(HERE)), "rebar")
sys.path.insert(0, os.path.join(REBAR_HOME, "tool_system"))
sys.path.insert(0, REBAR_HOME)
os.environ["REBAR_TOTEM"] = "0"

WORK = tempfile.mkdtemp(prefix="rebar_calculator_", dir="/var/tmp")
os.environ["REBAR_DATA_ROOT"] = WORK

import rebar_mcp_server.engine as tool_ctl  # noqa: E402
import rebar_api  # noqa: E402
from core_py.shared import BUILTIN_SPECS  # noqa: E402
from tools.calculator_cmd import (CalcError, calculation, evaluate,  # noqa: E402
                                  normalize_expression)

FAIL = 0
CANARY = os.path.join(WORK, "CALCULATOR-CODE-RAN")


def gate(name, cond, detail=""):
    global FAIL
    print("%-58s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:160]), flush=True)
    if not cond:
        FAIL += 1


ctl = tool_ctl.ToolCtl(user="calc", data=WORK)


def ask(q):
    return ctl.handle(q)


def value(r):
    return r.get("value") or ""


def done(q, expected):
    r = ask(q)
    return (r.get("status") == "done" and r.get("tool") == "calculator"
            and value(r) == expected), r


# --- 1. the owner's sentence ----------------------------------------------
ok, r = done("what is 17 plus 26", "17 + 26 = 43")
gate("the owner's sentence computes instead of refusing", ok,
     (r.get("status"), r.get("tool"), value(r)))
out = rebar_api.render(r)
gate("...and the rendered answer is the answer line", out == "17 + 26 = 43",
     out)
gate("...and it no longer offers the web", "web" not in out.lower(), out)

# --- 2. spellings and shapes ----------------------------------------------
for q, want in [
        ("17 + 26", "17 + 26 = 43"),
        ("17 plus 26", "17 + 26 = 43"),
        ("what's 17 plus 26?", "17 + 26 = 43"),
        ("what is 12 times 4", "12 * 4 = 48"),
        ("12 multiplied by 4", "12 * 4 = 48"),
        ("100 divided by 4", "100 / 4 = 25"),
        ("100 over 4", "100 / 4 = 25"),
        ("50 minus 8", "50 - 8 = 42"),
        ("how much is 2 + 2", "2 + 2 = 4"),
        ("calculate 2 + 2", "2 + 2 = 4"),
        ("what is the result of 2 + 2", "2 + 2 = 4"),
        ("what is 1,000 + 2", "1000 + 2 = 1002"),
        ("1.5 + 2.25", "1.5 + 2.25 = 3.75"),
        ("0.1 + 0.2", "0.1 + 0.2 = 0.3"),
        ("-5 + 3", "-5 + 3 = -2"),
        ("5 - -3", "5 - -3 = 8"),
        ("2 + 3 * 4", "2 + 3 * 4 = 14"),
        ("(2 + 3) * 4", "(2 + 3) * 4 = 20"),
        ("12 x 4", "12 * 4 = 48"),
        ("01 + 2", "1 + 2 = 3"),
        ("2(3+4)", "2 * (3+4) = 14")]:
    ok, r = done(q, want)
    gate("computes %r" % q, ok, (r.get("status"), value(r) or r.get("detail")))

# --- 3. powers ------------------------------------------------------------
for q in ("2^10", "2 ** 10", "2 to the power of 10", "2 raised to 10"):
    ok, r = done(q, "2 ** 10 = 1024")
    gate("power spelling %r" % q, ok, value(r) or r.get("detail"))
ok, r = done("5 squared", "5 ** 2 = 25")
gate("'squared' is a power", ok, value(r) or r.get("detail"))
ok, r = done("2 cubed", "2 ** 3 = 8")
gate("'cubed' is a power", ok, value(r) or r.get("detail"))

# --- 4. percent and modulo ------------------------------------------------
ok, r = done("10% of 50", "10% of 50 = 5")
gate("'10% of 50' is 5, and the answer shows the request", ok,
     value(r) or r.get("detail"))
ok, r = done("20 percent of 80", "20% of 80 = 16")
gate("'percent' spelled out works", ok, value(r) or r.get("detail"))
ok, r = done("10 % 3", "10 % 3 = 1")
gate("a percent between two numbers stays modulo", ok,
     value(r) or r.get("detail"))
# A signed operand is still modulo. 7 % -3 was read as 7% minus 3 (-2.93)
# and -7 % 3 was refused because Decimal truncated while the exact
# verifier floored; both now give the floor remainder, like Python.
for q, want in [("7 mod -3", "7 % -3 = -2"), ("-7 mod 3", "-7 % 3 = 2"),
                ("7 % -3", "7 % -3 = -2"), ("-7 % 3", "-7 % 3 = 2"),
                ("7 % +3", "7 % +3 = 1"), ("10% - 3", "10% - 3 = -2.9")]:
    ok, r = done(q, want)
    gate("signed modulo %r" % q, ok, value(r) or r.get("detail"))

# --- 5. bounds and honest failures ----------------------------------------
r = ask("2 ^ 500")
gate("a huge exponent refuses instead of computing",
     r.get("status") == "abstain" and r.get("reason") == "bad_expression"
     and "exponent" in (r.get("detail") or ""), r.get("detail"))
r = ask("9 ** 9 ** 9")
gate("a nested huge exponent refuses before it is taken",
     r.get("status") == "abstain" and "exponent" in (r.get("detail") or ""),
     r.get("detail"))
r = ask("9" * 150 + " * " + "9" * 150)
gate("an oversized result refuses by size",
     r.get("status") == "abstain" and "too large" in (r.get("detail") or ""),
     r.get("detail"))
ok, r = done("2 ** 100", "2 ** 100 = 1267650600228229401496703205376")
gate("an exact big integer keeps every digit", ok, value(r) or r.get("detail"))
r = ask("1 / 0")
gate("division by zero is named",
     r.get("status") == "abstain" and r.get("reason") == "bad_expression"
     and "zero" in (r.get("detail") or ""), r.get("detail"))
gate("division by zero renders its reason",
     "zero" in rebar_api.render(r).lower(), rebar_api.render(r))

# --- 6. malformed --------------------------------------------------------
for q in ("2 +", "2 3 +", "2 + * 3"):
    r = ask(q)
    gate("malformed %r refuses as bad_expression" % q,
         r.get("status") == "abstain"
         and r.get("reason") == "bad_expression", r)

# --- 7. never executes code ----------------------------------------------
for hostile in ("__import__('os').system('touch %s')" % CANARY,
                "2 + open('/etc/passwd').read()",
                "().__class__"):
    try:
        evaluate(hostile)
        refused = False
    except CalcError:
        refused = True
    gate("evaluate refuses %r" % hostile[:30], refused)
    gate("...and the normaliser does not claim it",
         normalize_expression(hostile) is None, hostile[:40])
ask("what is 2 + __import__('os').system('touch %s')" % CANARY)
gate("a hostile arithmetic-looking turn never runs code",
     not os.path.exists(CANARY))

# --- 8. ownership --------------------------------------------------------
r = ask("convert 100 USD to EUR")
gate("currency conversion keeps the currency tool",
     r.get("tool") == "currency", r.get("tool"))
r = ask("add 2 eggs to my shopping list")
gate("a sentence with a number still routes to its record tool",
     r.get("tool") == "shopping", r.get("tool"))
r = ask("how many issues do i have")
gate("a count question still routes to its record tool",
     r.get("tool") == "issues", r.get("tool"))
gate("a lone number is not an arithmetic request",
     calculation("what is 5") is None)
gate("a date is not a division problem",
     calculation("what is 12/04/2026") is None)

# --- 9. declaration ------------------------------------------------------
spec = BUILTIN_SPECS.get("calculator") or {}
gate("calculator is a declared built-in surface",
     spec.get("actions") == ["query"]
     and spec.get("capability", {}).get("privileges") == ["read"], spec)
rows = {row["tool"]: row for row in ctl.capabilities()}
gate("the capability manifest names the calculator",
     "calculator" in rows and rows["calculator"]["privileges"] == ["read"],
     rows.get("calculator"))

from rebartools import rebar_access  # noqa: E402
denied = tool_ctl.ToolCtl(
    user="denied", data=WORK,
    policy=rebar_access.RulePolicy({"*": {"deny": ["calculator:*"]}}))
r = denied.handle("2 + 2")
gate("a policy that denies the calculator is enforced, not bypassed",
     r.get("status") == "abstain" and r.get("reason") == "access_denied"
     and r.get("tool") == "calculator", r)

# --- 10. render ----------------------------------------------------------
for q in ("what is 17 plus 26", "2^10", "1 / 0", "2 +"):
    out = rebar_api.render(ask(q))
    gate("no raw JSON: %s" % q,
         not out.lstrip().startswith('{"status"')
         and '"status": "done"' not in out, out[:100])

print("\n%s: %d" % ("CALCULATOR-DONE" if not FAIL else "CALCULATOR-FAIL", FAIL))
sys.exit(1 if FAIL else 0)
