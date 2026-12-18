"""Currency conversion: a dated rate table, its grammar, and the tool.

Rates are bundled with the engine instead of fetched, so an answer is the
same offline and online, and every answer names the rate and the day it is
from. A currency the table does not hold is refused by name: a guessed rate
is a wrong number wearing a confident face.
"""
import re

from core_py.shared import BUILTIN_SPECS

RATE_SOURCE = "bundled static reference rates"
RATE_DATE = "2026-12-01"

# One unit of each currency in USD. These are indicative reference rates for
# the bundled table's date, not a live quote: the answer says so every time.
from core_py.currency_words import (  # noqa: F401
    USD_VALUE, _MULTI_NAMES, _NAMES, _SYMBOLS, _TOKEN_RE,
    _CONVERT_RE, _EXPLICIT_RE, _SYM, _TARGET_SPLIT_RE,
    _spanish_to_english, currency_code)


def _find_currency(text):
    """The first currency named in a phrase, and the phrase if none.

    A multi-word name ("uruguayan pesos", "hong kong dollars") is matched
    before its last word, so "pesos" alone never wins over the country that
    qualifies it - and the table's multi-word names are reachable at all.
    """
    text = text or ""
    words = list(_TOKEN_RE.finditer(text))
    for i in range(len(words)):
        for name in _MULTI_NAMES:
            n = name.count(" ") + 1
            if i + n > len(words):
                continue
            if " ".join(w.group(0).lower()
                        for w in words[i:i + n]) == name:
                return _NAMES[name]
        code = currency_code(words[i].group(0))
        if code:
            return code
    return None


def _amount(raw):
    """'1,250.50' -> 1250.5; '1.250,50' -> 1250.5; '1,000,000' -> 1000000."""
    s = str(raw).replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        if s.count(",") > 1:
            s = s.replace(",", "")      # 1,000,000: every comma groups
        else:
            head, _sep, tail = s.rpartition(",")
            s = (head + tail) if len(tail) == 3 and head else s.replace(",", ".")
    elif s.count(".") > 1:
        s = s.replace(".", "")          # 1.000.000: every dot groups
    try:
        return float(s)
    except ValueError:
        return None


def parse_conversion(text):
    """-> {amount, source, source_text, targets, unknown} or None.

    The amount is required, so "average sales in USD" is not a conversion.
    When the sentence does not open like a conversion, an unrecognised
    currency word means it was never a conversion at all (None); when it
    does ("convert ...", "how much is ..."), the unknown word is kept so the
    answer can refuse it by name.
    """
    text = _spanish_to_english(text or "")
    m = _CONVERT_RE.search(text)
    if not m:
        return None
    amount = _amount(m.group("amt"))
    if amount is None:
        return None
    pre = m.group("pre") or ""
    source_text = (m.group("src") or "").strip()
    source = _find_currency(source_text)
    if source is None and pre in _SYMBOLS:
        source = _SYMBOLS[pre]      # "$100 to EUR": the symbol names it
        source_text = source_text or pre
    targets, unknown = [], []
    for chunk in _TARGET_SPLIT_RE.split(m.group("tgts")):
        chunk = chunk.strip(" .?!")
        if not chunk:
            continue
        code = _find_currency(chunk)
        if code:
            if code not in targets:
                targets.append(code)
        else:
            unknown.append(chunk)
    explicit = bool(_EXPLICIT_RE.search(text or "")
                    or re.search(r"\bhow\s+much\s+is\b", text or "", re.I)
                    or re.search(r"\bwhat(?:'s|\s+is)\b", text or "", re.I))
    if source is None and not explicit:
        return None
    if not targets and not unknown and not explicit:
        return None
    return {"amount": amount, "source": source,
            "source_text": source_text,
            "targets": targets, "unknown": unknown}


def convert_amount(amount, source, target):
    """-> (converted, rate) or None when either currency has no rate."""
    try:
        amount = float(amount)
    except (TypeError, ValueError):
        return None
    a = USD_VALUE.get((source or "").upper())
    b = USD_VALUE.get((target or "").upper())
    if a is None or b is None:
        return None
    rate = a / b
    return amount * rate, rate


def _rate_value(rate):
    if rate >= 1:
        return "{:,.4f}".format(rate)
    if rate >= 0.01:
        return "{:.4f}".format(rate)
    return "{:.6f}".format(rate)


def rate_text(source, target, rate):
    """'1 EUR = 1.0800 USD' - the rate behind one converted figure."""
    return "1 %s = %s %s" % (source, _rate_value(rate), target)


def _money(amount):
    return "{:,.2f}".format(amount)


def _rate_note():
    return ("Rates: %s, dated %s (indicative, not a live quote)."
            % (RATE_SOURCE, RATE_DATE))


def conversion(text):
    """The natural-language conversion as a tool result, or None."""
    got = parse_conversion(text)
    if got is None:
        return None
    amount, source = got["amount"], got["source"]
    targets, unknown = got["targets"], got["unknown"]
    if source is None:
        if not got["source_text"]:
            detail = ("I can't tell which currency %s is in - name it, "
                      "e.g. 'convert 100 USD to EUR'." % _money(amount))
        else:
            detail = ("I don't have a rate for '%s', so I can't convert "
                      "%s. Known currencies: %s."
                      % (got["source_text"], _money(amount),
                         ", ".join(sorted(USD_VALUE))))
        return {"status": "abstain", "reason": "no_rate", "tool": "currency",
                "action": "query", "detail": detail}
    if unknown:
        known = ", ".join(sorted(USD_VALUE))
        return {"status": "abstain", "reason": "no_rate", "tool": "currency",
                "action": "query",
                "detail": "I don't have a rate for %s, so I can't convert "
                          "%s %s to %s. Known currencies: %s."
                          % (", ".join("'%s'" % u for u in unknown),
                             _money(amount), source,
                             " or ".join(unknown), known)}
    converted = []
    for target in targets:
        pair = convert_amount(amount, source, target)
        if pair is None:      # unreachable while targets are known codes
            continue
        converted.append({"from": source, "to": target,
                          "amount": amount, "value": pair[0],
                          "rate": pair[1]})
    if not converted:
        return None
    if len(converted) == 1:
        one = converted[0]
        value = ("%s %s = %s %s (%s).\n%s"
                 % (_money(amount), source, _money(one["value"]), one["to"],
                    rate_text(source, one["to"], one["rate"]), _rate_note()))
    else:
        lines = ["%s %s is:" % (_money(amount), source)]
        for one in converted:
            lines.append("- %s %s (%s)"
                         % (_money(one["value"]), one["to"],
                            rate_text(source, one["to"], one["rate"])))
        lines.append("")
        lines.append(_rate_note())
        value = "\n".join(lines)
    return {"status": "done", "tool": "currency", "action": "query",
            "value": value, "converted": converted}


class CurrencyMixin:
    _EXPLICIT_CUR_RE = re.compile(
        r"\b(?:" + "|".join(sorted(USD_VALUE, key=len, reverse=True))
        + r")\b|[" + _SYM + r"]", re.I)

    def _explicit_currency(self, text):
        """The currency code a sentence spells out (15 USD, 10 EUR, $15).

        Spoken "dollars" is deliberately not read here: the money extractor
        treats it as the amount's grammar, and turning it into a stored code
        would relabel every legacy dollar record. An explicit code or symbol
        is unambiguous, and it is what lets a mixed ledger keep USD and EUR
        apart instead of adding them together.
        """
        m = self._EXPLICIT_CUR_RE.search(text or "")
        return currency_code(m.group(0)) if m else None

    def _currency_command(self, text, low):
        """Convert an amount between currencies, before docs/record routing.

        A conversion is arithmetic over the bundled table, so it must not be
        sent to a database, the web or the document archive. None means the
        sentence is not a conversion and the ordinary pipeline owns it.
        """
        got = conversion(text)
        if got is None:
            return None
        ok, note = self.policy.allowed(self.user, {
            "kind": "currency", "tool": "currency", "action": "query",
            "mutation": False, "spec": BUILTIN_SPECS["currency"]})
        if not ok:
            return {"status": "abstain", "reason": "access_denied",
                    "tool": "currency", "action": "query", "note": note}
        return got
