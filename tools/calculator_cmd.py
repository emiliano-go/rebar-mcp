"""Calculator: plain arithmetic, evaluated without executing code.

"what is 17 plus 26" is computation, not retrieval: the archive quotes text
and the web looks things up, so both would be the wrong owner (the archive
once answered that question with a coincidental quotation about Gaussian
elimination). This module owns the sentence instead.

The expression is normalised from words and symbols ("17 plus 26" and
"17 + 26" are the same string), parsed with ``ast`` and evaluated by walking
only numeric nodes - no names, no calls, no attributes, so nothing in the
text can run. Exponents and result size are bounded so a typed expression
can never ask for an unbounded amount of work, and a division by zero is a
named refusal rather than an exception.
"""
import ast
import decimal
import math
import os
import re
import unicodedata
from fractions import Fraction

from core_py.shared import BUILTIN_SPECS

# A calculator that can compute 9**9**9 is a denial of service with a
# friendly face. The exponent is bounded before the power is taken, and the
# result's digit count is checked after every step that could grow it.
MAX_EXPONENT = 100
MAX_DIGITS = 200
MAX_INPUT = 400

# Exact decimal arithmetic: 0.1 + 0.2 is 0.3, not 0.30000000000000004, and
# 2 ** 100 keeps every digit instead of rounding to a float.
PRECISION = 50
DISPLAY_DIGITS = 12

# A dependent chain is read one step at a time, and each step's result is fed
# to the next as an exact value. Three is the budget: longer chains are the
# plan layer's job (it can show its work), and an unbounded rewrite loop in a
# calculator is how a sentence about arithmetic becomes a program.
MAX_CHAIN_STEPS = 3

# The two evaluations (exact rational, 50-digit decimal) must agree to this
# relative tolerance before an answer is spoken. They are the same arithmetic
# on the same tree, so a larger gap means a bug in one of them, not rounding.
EXACT_TOLERANCE = decimal.Decimal("1e-9")


class CalcError(ValueError):
    """An arithmetic expression that cannot be evaluated honestly."""


class _NotExact(CalcError):
    """The expression has no exact rational value (a fractional power)."""


# Typographic symbols a person or a document may use for the four operators.
_SYMBOLS = {
    "\u00d7": "*", "\u2715": "*", "\u2716": "*", "\u22c5": "*",
    "\u00f7": "/", "\u2215": "/", "\u2044": "/",
    "\u2212": "-", "\u2013": "-", "\u2014": "-",
}

# The lead-in a question may put before the expression. It is stripped only
# from the front, and only whole words, so "2 + 2" is untouched.
_LEAD_RE = re.compile(
    r"^(?:(?:what(?:'s|s|\s+is)?|what\s+does|how\s+much\s+is|how\s+much|"
    r"calculate|compute|evaluate|work\s+out|tell\s+me|the\s+answer\s+to|"
    r"the\s+result\s+of|answer|please)\s+)+", re.I)

# Trailing politeness, the question mark, or a dangling "=".
_TAIL_RE = re.compile(r"(?:\s+(?:equal|equals|please|be))?[\s?.!=]+$", re.I)

# Longest phrases first: "multiplied by" must win before "by" could be read as
# anything, and "divided by" before "over" so the two spellings agree.
_WORD_OPS = [
    (r"\bto\s+the\s+power\s+of\b", "**"),
    (r"\braised\s+to(?:\s+the)?(?:\s+power)?(?:\s+of)?\b", "**"),
    (r"\bmultiplied\s+by\b", "*"),
    (r"\bmultiply\s+by\b", "*"),
    (r"\bdivided\s+by\b", "/"),
    (r"\bdivide\s+by\b", "/"),
    (r"\bplus\b", "+"),
    (r"\bminus\b", "-"),
    (r"\btimes\b", "*"),
    (r"\bover\b", "/"),
    (r"\bmodulo\b", "%"),
    (r"\bmod\b", "%"),
]

_ALLOWED_RE = re.compile(r"^[\d\s.+\-*/%()]+$")
_DATE_SHAPE_RE = re.compile(r"\b\d{1,4}[/-]\d{1,2}[/-]\d{2,4}\b")


def _fold_symbols(text):
    out = unicodedata.normalize("NFKC", str(text or ""))
    for bad, good in _SYMBOLS.items():
        out = out.replace(bad, good)
    return out


def _replace_words(expr):
    """Spell the arithmetic in symbols, then read percent as a fraction."""
    had_percent = bool(re.search(r"%|\bpercent\b", expr, re.I))
    for pattern, symbol in _WORD_OPS:
        expr = re.sub(pattern, symbol, expr, flags=re.I)
    expr = re.sub(r"\bnegative\s+", "-", expr, flags=re.I)
    # Root/power phrasing a person uses in math questions. The expression
    # stays numeric (fractional powers are bounded by _power), so no names
    # ever enter the AST walk.
    expr = re.sub(r"\b(?:the\s+)?square\s+root\s+of\s+"
                  r"(\d+(?:\.\d+)?)\b", r"(\1 ** 0.5)", expr, flags=re.I)
    expr = re.sub(r"\b(?:the\s+)?cube\s+root\s+of\s+"
                  r"(\d+(?:\.\d+)?)\b", r"(\1 ** (1/3))", expr, flags=re.I)
    expr = re.sub(r"\bsqrt\s*\(\s*([^()]+)\s*\)", r"(\1 ** 0.5)",
                  expr, flags=re.I)
    expr = re.sub(r"\b(?:the\s+)?square\s+of\s+(\d+(?:\.\d+)?)\b",
                  r"(\1 ** 2)", expr, flags=re.I)
    expr = re.sub(r"(\d+(?:\.\d+)?)\s+squared\b", r"(\1 ** 2)", expr, flags=re.I)
    expr = re.sub(r"(\d+(?:\.\d+)?)\s+cubed\b", r"(\1 ** 3)", expr, flags=re.I)
    expr = re.sub(r"(?<=\d)\s*x\s*(?=\d)", " * ", expr, flags=re.I)
    expr = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", expr)
    # A percent with a number on both sides is the remainder operator a
    # programmer typed; anywhere else it is "per hundred", the calculator
    # meaning. "10 % 3" stays 1 while "10% of 50" becomes a fraction.
    # A signed right operand ("7 % -3") is modulo too, but the percent
    # rewrite would read it as "7% minus 3" (-2.93) because the lookahead
    # below only knows unsigned digits. Hold those aside first.
    expr = re.sub(r"(?<=\d)\s+%\s+(?=[+-]\s*\d)", " \u0001 ", expr)
    expr = re.sub(r"(\d+(?:\.\d+)?)\s*%(?!\s*\d)", r"(\1/100)", expr)
    expr = expr.replace("\u0001", "%")
    expr = re.sub(r"(\d+(?:\.\d+)?)\s*\bpercent\b", r"(\1/100)", expr,
                  flags=re.I)
    if had_percent:
        expr = re.sub(r"\bof\b", "*", expr, flags=re.I)
    expr = expr.replace("^", "**")
    expr = re.sub(r"\s*\*\*\s*", " ** ", expr)
    # implicit multiplication: 2(3+4) and (3+4)2 read as products
    expr = re.sub(r"(?<=[\d)])\s*(?=\()", " * ", expr)
    expr = re.sub(r"(?<=\))\s*(?=\d)", " * ", expr)
    # Python refuses a leading zero ("01 + 2"), a person does not mean octal
    expr = re.sub(r"(?<![\d.])0+(?=\d)", "", expr)
    return expr


def normalize_expression(text):
    """-> the arithmetic expression in symbols, or None if this is not one.

    None is the important answer: a sentence with a number in it ("add 2 eggs
    to my shopping list") is not an arithmetic request, and the ordinary
    pipeline must keep it. Only a sentence whose every remaining token is a
    number, an operator or a bracket is claimed.
    """
    raw = _fold_symbols(text).strip()
    expr = _LEAD_RE.sub("", raw)
    expr = _TAIL_RE.sub("", expr).strip()
    if not expr or len(expr) > MAX_INPUT:
        return None
    if _DATE_SHAPE_RE.search(expr):
        # 12/04/2026 is a date, not a division problem; the date pipeline
        # owns it. A bare "2-3" stays arithmetic.
        return None
    expr = _replace_words(expr)
    if not _ALLOWED_RE.match(expr) or not re.search(r"\d", expr):
        return None
    if not re.search(r"[+\-*/%]", expr):
        return None
    return " ".join(expr.split())


def parse_expression(text):
    """-> (expr, tree_or_None) for an arithmetic request, else None.

    ``tree`` is None when the text is arithmetic-shaped but malformed
    ("2 +"): that is a refusal, not something another tool should answer.
    A lone number (no binary operator) is not an arithmetic request at all.
    """
    expr = normalize_expression(text)
    if expr is None:
        return None
    try:
        tree = ast.parse(expr, mode="eval")
    except SyntaxError:
        return expr, None
    if not any(isinstance(node, ast.BinOp) for node in ast.walk(tree)):
        return None
    return expr, tree


def _bounded(value):
    if not value.is_finite():
        raise CalcError("that result is not a finite number")
    if value != 0 and (value.adjusted() >= MAX_DIGITS
                       or len(value.as_tuple().digits) > MAX_DIGITS):
        raise CalcError("that result is too large")
    return value


def _power(base, exponent):
    if exponent == exponent.to_integral_value():
        power = int(exponent)
        if abs(power) > MAX_EXPONENT:
            raise CalcError("the exponent is too large (I stop at %d)"
                            % MAX_EXPONENT)
        if base == 0 and power < 0:
            raise CalcError("I can't divide by zero.")
        return _bounded(base ** power)
    # A fractional power has no exact decimal form; the float is bounded and
    # checked, and the display rounds it anyway.
    try:
        value = math.pow(float(base), float(exponent))
    except (ValueError, OverflowError):
        raise CalcError("that power has no finite real answer")
    if not math.isfinite(value):
        raise CalcError("that power is too large")
    return decimal.Decimal(repr(value))


def _node(node):
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CalcError("only numbers are allowed")
        if len(str(value)) > MAX_DIGITS:
            raise CalcError("that number is too long")
        return decimal.Decimal(str(value))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op,
                                                   (ast.UAdd, ast.USub)):
        value = _node(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        left = _node(node.left)
        right = _node(node.right)
        op = node.op
        if isinstance(op, ast.Add):
            return _bounded(left + right)
        if isinstance(op, ast.Sub):
            return _bounded(left - right)
        if isinstance(op, ast.Mult):
            return _bounded(left * right)
        if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
            raise CalcError("I can't divide by zero.")
        if isinstance(op, ast.Div):
            return _bounded(left / right)
        # Decimal's // and % truncate toward zero while the exact Fraction
        # evaluation (and Python, and the usual mathematical convention)
        # floor. -7 % 3 was -1 here and 2 there, so the verifier refused the
        # answer; 7 % -3 was even read as 7% - 3 above. Do the exact floor
        # operation and convert the finite result back.
        if isinstance(op, ast.FloorDiv):
            return _bounded(decimal.Decimal(
                Fraction(left) // Fraction(right)))
        if isinstance(op, ast.Mod):
            q = Fraction(left) // Fraction(right)
            rem = Fraction(left) - q * Fraction(right)
            return _bounded(decimal.Decimal(rem.numerator)
                            / decimal.Decimal(rem.denominator))
        if isinstance(op, ast.Pow):
            return _power(left, right)
    # Names, calls, attributes, subscripts and everything else land here:
    # the walk is a whitelist, so no text can reach the interpreter.
    raise CalcError("I only do arithmetic on numbers")


def evaluate(expression):
    """Evaluate one normalised expression; raises CalcError on any failure."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        raise CalcError("that isn't a valid arithmetic expression")
    with decimal.localcontext() as ctx:
        ctx.prec = PRECISION
        try:
            return _bounded(_node(tree.body))
        except decimal.DecimalException:
            raise CalcError("that expression has no finite answer")


def format_number(value):
    """A Decimal as a person reads it: no exponent, no float noise."""
    if value == value.to_integral_value():
        # Truncate rather than normalize: normalize rounds to the context
        # precision, which would turn 2 ** 100's last digits into zeros.
        text = format(value, "f")
        return text.split(".")[0] if "." in text else text
    with decimal.localcontext() as ctx:
        ctx.prec = DISPLAY_DIGITS
        rounded = +value
    # 'g' keeps ordinary magnitudes in plain notation and falls back to an
    # exponent only where fixed notation would be a wall of zeros.
    return format(rounded, "g")


# --------------------------------------------------------------------------
# exact rational evaluation: the second opinion the decimal answer is
# checked against (the verifier arm of the reasoning bench)

def _exact_bound(value):
    if (len(str(abs(value.numerator))) > MAX_DIGITS
            or len(str(value.denominator)) > MAX_DIGITS):
        raise CalcError("that result is too large")
    return value


def _exact_node(node):
    """The same tree as _node, evaluated in Fractions instead of Decimals."""
    if isinstance(node, ast.Constant):
        value = node.value
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise CalcError("only numbers are allowed")
        if len(str(value)) > MAX_DIGITS:
            raise CalcError("that number is too long")
        return Fraction(str(value))
    if isinstance(node, ast.UnaryOp) and isinstance(node.op,
                                                   (ast.UAdd, ast.USub)):
        value = _exact_node(node.operand)
        return -value if isinstance(node.op, ast.USub) else value
    if isinstance(node, ast.BinOp):
        left = _exact_node(node.left)
        right = _exact_node(node.right)
        op = node.op
        if isinstance(op, ast.Add):
            return _exact_bound(left + right)
        if isinstance(op, ast.Sub):
            return _exact_bound(left - right)
        if isinstance(op, ast.Mult):
            return _exact_bound(left * right)
        if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)) and right == 0:
            raise CalcError("I can't divide by zero.")
        if isinstance(op, ast.Div):
            return _exact_bound(left / right)
        if isinstance(op, ast.FloorDiv):
            return _exact_bound(Fraction(left // right))
        if isinstance(op, ast.Mod):
            return _exact_bound(Fraction(left % right))
        if isinstance(op, ast.Pow):
            if right.denominator != 1:
                raise _NotExact("that power has no exact form")
            power = right.numerator
            if abs(power) > MAX_EXPONENT:
                raise CalcError("the exponent is too large (I stop at %d)"
                                % MAX_EXPONENT)
            if left == 0 and power < 0:
                raise CalcError("I can't divide by zero.")
            return _exact_bound(left ** power)
    raise CalcError("I only do arithmetic on numbers")


def exact_value(expression):
    """The expression as an exact Fraction, or None when it has none."""
    try:
        tree = ast.parse(expression, mode="eval")
    except SyntaxError:
        return None
    try:
        return _exact_node(tree.body)
    except CalcError:
        return None


def format_exact(value):
    """A Fraction as exact decimal text, or None if it does not terminate.

    1/3 has no finite decimal form and is left to the decimal display; 1/2,
    1/8 and 100/3*3 do, and printing them exactly is what stops the answer
    from being "1.00000000000" for one.
    """
    if value.denominator == 1:
        return str(value.numerator)
    d = value.denominator
    twos = fives = 0
    while d % 2 == 0:
        d //= 2
        twos += 1
    while d % 5 == 0:
        d //= 5
        fives += 1
    if d != 1:
        return None
    places = max(twos, fives)
    if places > 60:
        return None
    scaled = value * (10 ** places)
    digits = str(abs(scaled.numerator)).rjust(places + 1, "0")
    text = (digits[:-places] + "." + digits[-places:]).rstrip("0").rstrip(".")
    if value < 0:
        text = "-" + text
    return text or "0"


def _step_text(value, expression):
    """A step result written so the next step can read it back exactly.

    A terminating exact value is its decimal text; a repeating one is the
    fraction itself, because "0.333333333333" fed to a later multiplication
    is a different number from the third that produced it.
    """
    exact = exact_value(expression)
    if exact is not None:
        text = format_exact(exact)
        if text is not None:
            return text
        return "(%d/%d)" % (exact.numerator, exact.denominator)
    return format_number(value)


def verified_number(value, expression):
    """-> (display text, None) or (None, refusal) from two evaluations."""
    exact = (exact_value(expression)
             if os.environ.get("REBAR_EXACT_ARITH", "1") == "1" else None)
    if exact is not None:
        approx = (decimal.Decimal(exact.numerator)
                  / decimal.Decimal(exact.denominator))
        scale = max(abs(approx), decimal.Decimal(1))
        if abs(approx - value) > scale * EXACT_TOLERANCE:
            return None, ("the exact and decimal evaluations disagree, "
                          "so I won't guess which is right")
        text = format_exact(exact)
        if text is not None:
            return text, None
    return format_number(value), None


# --------------------------------------------------------------------------
# dependent chains: "what is 17 plus 26, then multiply that by 3"

_CHAIN_MARK = re.compile(
    r"\s*(?:,\s*)?(?:and\s+then|then|after\s+that|next)\s+", re.I)
_ANAPHOR = re.compile(
    r"\b(?:that(?:\s+(?:result|number|total))?|it|this(?:\s+result)?|"
    r"the\s+(?:result|answer|total))\b", re.I)
# "multiply (43) by 3" -> "(43) * 3": the phrase names the operand order
_STEP_OPS = [
    (re.compile(r"^multiply\s+(.+?)\s+by\s+(.+)$", re.I), r"(\1) * (\2)"),
    (re.compile(r"^divide\s+(.+?)\s+by\s+(.+)$", re.I), r"(\1) / (\2)"),
    (re.compile(r"^add\s+(.+?)\s+to\s+(.+)$", re.I), r"(\2) + (\1)"),
    (re.compile(r"^subtract\s+(.+?)\s+from\s+(.+)$", re.I), r"(\2) - (\1)"),
    (re.compile(r"^take\s+(.+)$", re.I), r"\1"),
]
# a step that names no operand continues the previous one: "then multiply by 3"
_BARE_OPS = [
    (re.compile(r"^multiply\s+by\s+(.+)$", re.I), r"* (\1)"),
    (re.compile(r"^divide\s+by\s+(.+)$", re.I), r"/ (\1)"),
    (re.compile(r"^add\s+(.+)$", re.I), r"+ (\1)"),
    (re.compile(r"^subtract\s+(.+)$", re.I), r"- (\1)"),
    (re.compile(r"^double$", re.I), r"* 2"),
    (re.compile(r"^halve$", re.I), r"/ 2"),
]


def _step_expression(segment, previous):
    """The next step as an expression, or None when it is not a step."""
    seg = segment.strip().strip("?.!")
    if not seg:
        return None
    # a bare number needs no brackets; a fraction or a sum does, or the next
    # operator would bind inside it ((10/3) + 1 is not 10/3 + 1)
    bare = _strip_outer_parens(previous)
    prev = "(%s)" % bare if re.search(r"[+\-*/% ]", bare) else bare
    referenced = bool(_ANAPHOR.search(seg))
    if referenced:
        seg = _ANAPHOR.sub(prev, seg)
    for rx, rep in _STEP_OPS:
        m = rx.match(seg)
        if m:
            return m.expand(rep)
    for rx, rep in _BARE_OPS:
        m = rx.match(seg)
        if m:
            return prev + " " + m.expand(rep)
    return None


def chained_calculation(text):
    """A dependent arithmetic chain as a tool result, or None.

    None means "not a chain" and the ordinary path still owns the sentence; a
    dict is the answer, including an honest refusal when a step that looked
    like arithmetic could not be evaluated.
    """
    if os.environ.get("REBAR_REASON_CHAIN", "1") != "1":
        return None
    segments = _CHAIN_MARK.split(_fold_symbols(text).strip())
    if len(segments) < 2 or len(segments) > MAX_CHAIN_STEPS + 1:
        return None
    first = parse_expression(segments[0])
    if first is None or first[1] is None:
        return None
    expr = first[0]
    try:
        value = evaluate(expr)
    except CalcError:
        return None          # the first clause alone is not answerable
    shown, bad = verified_number(value, expr)
    if bad:
        return _refuse(display_expression(expr), bad)
    steps = [(display_expression(expr), shown)]
    for number, segment in enumerate(segments[1:], start=2):
        step = _step_expression(segment, _step_text(value, expr))
        if step is None:
            return None      # not a dependent step: let the pipeline decide
        got = parse_expression(step)
        if got is None or got[1] is None:
            return None
        expr = got[0]
        try:
            value = evaluate(expr)
        except CalcError as exc:
            return _refuse(
                "; ".join(s[0] for s in steps),
                "step %d could not be computed: %s" % (number, exc))
        shown, bad = verified_number(value, expr)
        if bad:
            return _refuse(display_expression(expr), bad)
        steps.append((display_expression(expr), shown))
    return {"status": "done", "tool": "calculator", "action": "query",
            "expression": "; ".join(s[0] for s in steps),
            "result": steps[-1][1],
            "value": "; ".join("%s = %s" % s for s in steps),
            "steps": [{"expression": e, "value": v} for e, v in steps]}


def _strip_outer_parens(expr):
    """'(5 ** 2)' -> '5 ** 2', but '(2 + 3) * 4' is left alone."""
    if not (expr.startswith("(") and expr.endswith(")")):
        return expr
    depth = 0
    for i, ch in enumerate(expr):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0 and i != len(expr) - 1:
                return expr
    return expr[1:-1].strip()


def display_expression(expr):
    """The evaluated expression written the way the person would write it.

    The normal form is what the evaluator reads ('(10/100) * 50'); the answer
    should show the request, so a fraction folds back to a percent and the
    multiplication a percent-of introduced reads as 'of' again.
    """
    shown = re.sub(r"\((\d+(?:\.\d+)?)/100\)", r"\1%", expr)
    shown = re.sub(r"(\d+(?:\.\d+)?)% \* ", r"\1% of ", shown)
    return _strip_outer_parens(shown).strip()


def _refuse(expr, detail):
    return {"status": "abstain", "reason": "bad_expression",
            "tool": "calculator", "action": "query",
            "expression": expr, "detail": detail}


def calculation(text):
    """The arithmetic request as a tool result, or None if it is not one."""
    chained = chained_calculation(text)
    if chained is not None:
        return chained
    got = parse_expression(text)
    if got is None:
        return None
    expr, tree = got
    if tree is None:
        return _refuse(expr, "that isn't a valid arithmetic expression")
    try:
        value = evaluate(expr)
    except CalcError as exc:
        return _refuse(expr, str(exc))
    shown, bad = verified_number(value, expr)
    if bad:
        return _refuse(expr, bad)
    return {"status": "done", "tool": "calculator", "action": "query",
            "expression": display_expression(expr), "result": shown,
            "value": "%s = %s" % (display_expression(expr), shown)}


class CalculatorMixin:
    def _calculator_command(self, text, low=None):
        """Answer plain arithmetic before docs/record/web routing.

        The calculator is a computation, not a lookup: no archive, database or
        search can answer it, and routing it to one of them is how the archive
        ended up quoting a coincidental passage. None means the sentence is
        not arithmetic and the ordinary pipeline owns it.
        """
        got = calculation(text)
        if got is None:
            return None
        ok, note = self.policy.allowed(self.user, {
            "kind": "calculator", "tool": "calculator", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["calculator"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "calculator", "action": "query", "note": note}
        return got
