#!/usr/bin/env python3
"""Currency conversion and table ordering: the two owner-reported errors.

Gates:
  1. ordering  - average sales, average unit price and totals rank by their
                 metric highest first (not alphabetically by currency), a
                 month table is chronological, equal values tie-break
                 alphabetically, an explicit "alphabetical" is honoured;
  2. most sold - "Most sold per currency?" names the top product(s) by units
                 within each currency (with units and order value), never the
                 per-currency totals it used to return;
  3. convert   - single and multiple targets, plural/word/symbol forms,
                 thousands separators and precision, multi-word currency
                 names, negative amounts and Spanish phrasing, with the rate
                 and its date in every answer;
  4. refusal   - an unknown currency is refused by name, never guessed;
  5. business  - a business table converted to a requested currency keeps
                 the original figures and adds the converted value + rate;
  6. render    - answers are markdown prose, never the raw result JSON, and
                 the source file is cited only when asked.

The XML is generated from ROWS and the expected figures are computed from
ROWS with plain Python, so the parser and the arithmetic are checked against
independent code rather than against each other.

Run: .venv/bin/python tool_system/currency_test.py
Hermetic: temp data root under /var/tmp, REBAR_TOTEM off.
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
# rebar_api (the deployment renderer) and core_py live in the rebar checkout
REBAR_HOME = os.environ.get("REBAR_HOME") or os.path.join(
    os.path.dirname(os.path.dirname(HERE)), "rebar")
sys.path.insert(0, os.path.join(REBAR_HOME, "tool_system"))
sys.path.insert(0, REBAR_HOME)
os.environ["REBAR_TOTEM"] = "0"

WORK = tempfile.mkdtemp(prefix="rebar_currency_", dir="/var/tmp")
os.environ["REBAR_DATA_ROOT"] = WORK

import rebar_mcp_server.engine as tool_ctl  # noqa: E402
import rebar_api  # noqa: E402
from tools.currency_cmd import USD_VALUE  # noqa: E402
from tools.docs_layer import _converted_block, _summary_part  # noqa: E402

FAIL = 0


def gate(name, cond, detail=""):
    global FAIL
    print("%-56s %s %s" % (name, "PASS" if cond else "FAIL",
                          str(detail)[:160]), flush=True)
    if not cond:
        FAIL += 1


# order_id, customer, product, quantity, unit_price, currency, ordered_at
ROWS = [
    ("SO-1", "Acme", "Widget", 2, 100.0, "USD", "2026-11-01"),
    ("SO-2", "Beta", "Gadget", 1, 10.0, "EUR", "2026-12-02"),
    ("SO-3", "Acme", "Widget", 1, 300.0, "USD", "2026-11-03"),
    ("SO-4", "Gamma", "Gizmo", 4, 50.0, "EUR", "2026-12-04"),
    ("SO-5", "Delta", "Widget", 5, 20.0, "ARS", "2026-11-05"),
    ("SO-6", "Epsilon", "Thing", 1, 300.0, "CHF", "2026-01-06"),
    ("SO-7", "Zeta", "Stuff", 1, 300.0, "DKK", "2026-02-07"),
    ("SO-8", "Acme", "Cheap", 10, 1.0, "USD", "2026-11-08"),
]
FIELDS = ("order_id", "customer", "product", "quantity", "unit_price",
          "currency", "ordered_at")


def orders_xml(rows):
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<orders>"]
    for oid, cust, prod, qty, price, cur, when in rows:
        out += ["  <order>", "    <order_id>%s</order_id>" % oid,
                "    <customer>%s</customer>" % cust,
                "    <product>%s</product>" % prod,
                "    <quantity>%d</quantity>" % qty,
                "    <unit_price>%.2f</unit_price>" % price,
                "    <currency>%s</currency>" % cur,
                "    <ordered_at>%s</ordered_at>" % when, "  </order>"]
    out.append("</orders>")
    return "\n".join(out) + "\n"


ctl = tool_ctl.ToolCtl(user="cur", data=WORK)
inbox = os.path.join(ctl.data, "documents", "inbox")
os.makedirs(inbox, exist_ok=True)
with open(os.path.join(inbox, "orders.xml"), "w", encoding="utf-8") as fh:
    fh.write(orders_xml(ROWS))


def ask(q):
    return ctl.handle(q)


def value(r):
    return r.get("value") or ""


def money(v):
    return "{:,.2f}".format(v)


def order_values(rows, cur):
    return [q * p for _o, _c, _pr, q, p, c, _w in rows if c == cur]


def avg_value(cur):
    vals = order_values(ROWS, cur)
    return sum(vals) / len(vals)


def avg_price(cur):
    vals = [p for _o, _c, _pr, _q, p, c, _w in ROWS if c == cur]
    return sum(vals) / len(vals)


def total_value(cur):
    return sum(order_values(ROWS, cur))


def before(text, first, second):
    a, b = text.find(first), text.find(second)
    return a >= 0 and b >= 0 and a < b


# --- 1. ordering ----------------------------------------------------------
r = ask("Average sales?")
t = value(r)
gate("average sales ranks by value, not currency",
     before(t, "| CHF |", "| DKK |") and before(t, "| DKK |", "| USD |")
     and before(t, "| USD |", "| EUR |") and before(t, "| EUR |", "| ARS |"),
     t.replace("\n", " ")[:200])
gate("average sales shows the engine's arithmetic",
     "| CHF | %s | 1 |" % money(avg_value("CHF")) in t
     and "| USD | %s | 3 |" % money(avg_value("USD")) in t, t[:160])
gate("equal averages tie-break alphabetically",
     t.find("| CHF |") < t.find("| DKK |"), t[:160])

r = ask("Average price per item")
t = value(r)
gate("average unit price ranks by value",
     before(t, "| CHF |", "| DKK |") and before(t, "| DKK |", "| USD |")
     and before(t, "| USD |", "| EUR |") and before(t, "| EUR |", "| ARS |"),
     t.replace("\n", " ")[:200])
gate("average unit price shows the engine's arithmetic",
     "| USD | %s | 3 |" % money(avg_price("USD")) in t, t[:160])

r = ask("Total sales?")
t = value(r)
gate("totals rank by value",
     before(t, "| USD |", "| CHF |") and before(t, "| CHF |", "| DKK |")
     and before(t, "| DKK |", "| EUR |") and before(t, "| EUR |", "| ARS |"),
     t.replace("\n", " ")[:200])
gate("totals show the engine's arithmetic",
     "| USD | %s | 3 |" % money(total_value("USD")) in t, t[:160])

r = ask("Total sales by month")
t = value(r)
gate("month table is chronological",
     before(t, "| 2026-01 |", "| 2026-02 |")
     and before(t, "| 2026-02 |", "| 2026-11 |")
     and before(t, "| 2026-11 |", "| 2026-12 |"),
     t.replace("\n", " ")[:220])

r = ask("Average sales alphabetically")
t = value(r)
gate("an explicit 'alphabetical' is honoured",
     before(t, "| ARS |", "| CHF |") and before(t, "| EUR |", "| USD |"),
     t.replace("\n", " ")[:160])

r = ask("Total sales by currency sorted by orders")
t = value(r)
gate("'sort by orders' ranks by the order count",
     before(t, "| USD |", "| EUR |") and before(t, "| EUR |", "| CHF |"),
     t.replace("\n", " ")[:200])

# --- 2. most sold per currency -------------------------------------------
r = ask("Most sold per currency?")
t = value(r)
gate("most sold answers with products, not currency totals",
     "| Currency | Product | Units sold | Order value |" in t
     and "Total order value" not in t, t.replace("\n", " ")[:200])
gate("USD's most sold is the units leader, not the value leader",
     before(t, "| USD | Cheap |", "| USD | Widget |"), t[:200])
gate("EUR's most sold is ranked inside EUR",
     "| EUR | Gizmo | 4 |" in t, t[:200])

# --- 3. conversion --------------------------------------------------------
r = ask("convert 100 USD to EUR")
t = value(r)
eur = USD_VALUE["USD"] / USD_VALUE["EUR"]
gate("single conversion routes to the currency tool",
     r.get("status") == "done" and r.get("tool") == "currency", str(r)[:160])
gate("single conversion shows amount, result and rate",
     "100.00 USD" in t and "%s EUR" % money(100 * eur) in t
     and "1 USD = 0.9259 EUR" in t, t)
gate("conversion names the rate date and source",
     "2026-12-01" in t and "bundled static reference rates" in t, t)

r = ask("convert 100 USD to EUR and UYU")
t = value(r)
uyu = USD_VALUE["USD"] / USD_VALUE["UYU"]
gate("multi-target converts to every named currency",
     "%s EUR" % money(100 * eur) in t and "%s UYU" % money(100 * uyu) in t,
     t)
gate("multi-target shows each rate",
     "1 USD = 0.9259 EUR" in t and "1 USD = 40.0000 UYU" in t, t)

r = ask("how much is 50 euros in dollars?")
t = value(r)
gate("plural words convert (euros -> dollars)",
     r.get("tool") == "currency" and "50.00 EUR" in t
     and "%s USD" % money(50 * USD_VALUE["EUR"]) in t
     and "1 EUR = 1.0800 USD" in t, t)

r = ask("convert $100 to \u20ac")
t = value(r)
gate("symbols convert ($ -> \u20ac)",
     r.get("tool") == "currency" and "100.00 USD" in t
     and "%s EUR" % money(100 * eur) in t, t)

r = ask("500 UYU in USD")
t = value(r)
gate("a bare amount-and-currency pair converts",
     r.get("tool") == "currency"
     and "%s USD" % money(500 * USD_VALUE["UYU"]) in t, t)

r = ask("what is 100 USD in UYU")
t = value(r)
gate("'what is X in Y' converts",
     r.get("tool") == "currency"
     and "%s UYU" % money(100 * USD_VALUE["USD"] / USD_VALUE["UYU"]) in t, t)

r = ask("convert 1,250.50 EUR to JPY")
t = value(r)
jpy = 1250.50 * USD_VALUE["EUR"] / USD_VALUE["JPY"]
gate("thousands separators parse, result keeps two decimals",
     "1,250.50 EUR" in t and "%s JPY" % money(jpy) in t
     and "1 EUR = 168.7500 JPY" in t, t)

r = ask("convert 1,000,000 USD to EUR")
t = value(r)
gate("several thousand separators parse",
     r.get("tool") == "currency" and "1,000,000.00 USD" in t
     and "%s EUR" % money(1000000 * eur) in t, t)

r = ask("convert -100 USD to EUR")
t = value(r)
gate("a negative amount keeps its sign",
     r.get("tool") == "currency" and "-100.00 USD" in t
     and "-%s EUR" % money(100 * eur) in t, t)

r = ask("convert 100 Uruguay pesos to USD")
t = value(r)
gate("a multi-word name is read whole (Uruguay pesos -> UYU)",
     r.get("tool") == "currency" and "100.00 UYU" in t
     and "%s USD" % money(100 * USD_VALUE["UYU"]) in t, t)

r = ask("convert 100 Canadian dollars to EUR")
t = value(r)
gate("a multi-word name beats its last word (Canadian -> CAD)",
     r.get("tool") == "currency" and "100.00 CAD" in t
     and "1 CAD = 0.6759 EUR" in t, t)

r = ask("cu\u00e1nto es 100 d\u00f3lares en euros")
t = value(r)
gate("Spanish 'cu\u00e1nto es ... d\u00f3lares en euros' converts",
     r.get("tool") == "currency" and "100.00 USD" in t
     and "%s EUR" % money(100 * eur) in t, t)

r = ask("convert\u00ed 50 USD a UYU")
t = value(r)
gate("Spanish 'convert\u00ed ... a ...' converts",
     r.get("tool") == "currency" and "50.00 USD" in t
     and "%s UYU" % money(50 * USD_VALUE["USD"] / USD_VALUE["UYU"]) in t, t)

# --- 4. unknown currency -------------------------------------------------
r = ask("convert 100 USD to XYZ")
t = rebar_api.render(r)
gate("unknown currency refuses by name",
     r.get("status") == "abstain" and r.get("reason") == "no_rate"
     and "XYZ" in t, t[:200])
gate("unknown currency invents no figure",
     "converted" not in r and "=" not in t.split("convert")[-1], t[:200])

# --- 5. converted business table ----------------------------------------
r = ask("average sales in USD")
t = value(r)
gate("converted average keeps the original and adds USD + rate",
     "| Currency | Average order value (quantity x unit_price) | Orders "
     "| In USD | Rate |" in t
     and "| EUR | %s | 2 | %s | 1 EUR = 1.0800 USD |"
     % (money(avg_value("EUR")), money(avg_value("EUR") * 1.08)) in t, t[:300])
gate("converted average is ranked by the converted value",
     before(t, "| CHF |", "| USD |") and before(t, "| USD |", "| DKK |"),
     t.replace("\n", " ")[:200])
gate("converted table labels the rate date",
     "2026-12-01" in t and "bundled static reference rates" in t, t[-240:])

r = ask("average sales per country in USD")
t = value(r)
gate("average per country in USD converts each currency group",
     r.get("tool") == "docs" and "In USD" in t and "Rate" in t
     and "1 EUR = 1.0800 USD" in t, t[:220])

r = ask("average sales in $")
t = value(r)
gate("a one-character symbol names the target ($ -> USD)",
     r.get("tool") == "docs" and "In USD" in t
     and "1 EUR = 1.0800 USD" in t, t[:220])

r = ask("total sales in Uruguay pesos")
t = value(r)
gate("a multi-word target converts a business table",
     r.get("tool") == "docs" and "In UYU" in t
     and "1 EUR = 43.2000 UYU" in t, t[:220])

r = ask("most sold per currency in USD")
t = value(r)
gate("most sold converts the order value, not the units",
     "| EUR | Gizmo | 4 | 200.00 | 216.00 | 1 EUR = 1.0800 USD |" in t,
     t[:260])

blk = _converted_block({"headers": ["Currency", "Total order value",
                                    "Orders"],
                        "rows": [["USD", 10.0, 1], ["XAF", 8.0, 1],
                                 ["", 5.0, 1]],
                        "numeric": (1, 2)}, "EUR")
gate("a row with no bundled rate is marked, not converted",
     blk["rows"][1][3] == "no rate for XAF" and blk["rows"][1][4] == "-"
     and blk["rows"][2][3] == "no currency on record",
     str(blk["rows"]))
gate("the converted-table note admits the unconverted rows",
     "No bundled rate for XAF" in blk["note"], blk["note"][-120:])

r = ask("total sales converted to USD")
t = value(r)
gate("converted total keeps the original and adds USD + rate",
     "| Currency | Total order value | Orders | In USD | Rate |" in t
     and "| EUR | %s | 2 | %s | 1 EUR = 1.0800 USD |"
     % (money(total_value("EUR")),
        money(total_value("EUR") * 1.08)) in t, t[:300])

r = ask("export average sales in USD as CSV")
d = (r.get("downloads") or [{}])[0]
csv_text = (open(d["path"], encoding="utf-8").read()
            if d.get("path") else "")
gate("a converted export carries the In USD and Rate columns",
     bool(csv_text) and csv_text.splitlines()[0].endswith(",In USD,Rate")
     and "1 EUR = 1.0800 USD" in csv_text, csv_text[:200])
gate("the converted export answer names the rate date",
     "2026-12-01" in value(r), value(r)[-180:])

mixed = [{"customer": "Acme", "currency": "USD", "quantity": "1",
          "unit_price": "100"},
         {"customer": "Acme", "currency": "EUR", "quantity": "1",
          "unit_price": "100"}]
mixed_rows = _summary_part(mixed, ["customer", "currency", "quantity",
                                   "unit_price"], "total sales by customer")
gate("an export summary never adds two currencies together",
     len(mixed_rows) == 2 and all("Acme (" in row[1]
                                  and row[2] == "100.00"
                                  for row in mixed_rows), str(mixed_rows))

# --- 6. rendering and citation ------------------------------------------
for q in ("Average sales?", "Most sold per currency?", "convert 100 USD to EUR",
          "average sales in USD"):
    out = rebar_api.render(ask(q))
    gate("no raw JSON: %s" % q,
         not out.lstrip().startswith('{"status"')
         and '"status": "done"' not in out, out[:100])

r = ask("Average sales?")
gate("no source citation by default",
     "orders.xml" not in value(r) and not r.get("source"), value(r)[:100])
r = ask("Average sales? cite the source")
# the frame around a citation varies with the house voice; the file it
# names and the count it reports are the fact and are asserted as such
gate("source citation appears when asked",
     "orders.xml" in value(r) and "(8 order records)" in value(r),
     value(r)[-120:])

print("\n%s: %d" % ("CURRENCY-DONE" if not FAIL else "CURRENCY-FAIL", FAIL))
sys.exit(1 if FAIL else 0)
