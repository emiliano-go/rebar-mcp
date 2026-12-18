"""Short, grounded answers to "what is X in Python" concept questions.

Not a language model: every entry is a hand-written explanation plus one
runnable example, matched by the concept's name. A known concept gets a real
answer instead of a file-name citation (the defect: "what is a mutable
default argument in python" answered "sample.py"), and an unknown one still
falls through to the document archive and the honest refusal.

The bank is deliberately small and Python-only: an entry is a claim about
the language, so it is written once, reviewed once, and never generated.
"""
import re

# A concept question is definitional. "fix my mutable default" is a request
# about the owner's code, not a definition, and must keep its normal route.
_ASK_RE = re.compile(
    r"^\s*(?:what(?:'s| is| are)|explain|define|meaning of|"
    r"how (?:does|do|is|are)|why (?:is|are|does|do))\b", re.I)

# Possessive questions ask about the owner's own records, never the world.
_OWN_RE = re.compile(r"\b(?:my|our)\b", re.I)


_CONCEPTS = (
    {
        "match": re.compile(r"\bmutable\s+default\b|"
                            r"\bdefault\s+(?:argument|parameter|value)\b"
                            r"[^.]*\bmutable\b", re.I),
        "reply": """\
**Mutable default argument** (Python)

A default value in a `def` line is evaluated once, when the function is
defined - not on every call. A list, dict or set default is therefore one
shared object: every call that leaves the argument out mutates the same
value, so state leaks from one call into the next.

```python
def greet(names=[]):
    names.append("you")
    return names

greet()   # ['you']
greet()   # ['you', 'you'] - the same list, not a fresh one
```

The fix is to default to `None` and build the value inside the function:

```python
def greet(names=None):
    names = [] if names is None else names
    names.append("you")
    return names
```""",
    },
    {
        "match": re.compile(r"\bdecorators?\b", re.I),
        "reply": """\
**Decorator** (Python)

A decorator is a function that takes another function, wraps or changes it,
and returns the replacement. `@name` above a `def` is shorthand for
`f = name(f)` - the name is applied to the function and the result is what
the module keeps.

```python
def logged(fn):
    def wrapper(*args, **kwargs):
        print("calling", fn.__name__)
        return fn(*args, **kwargs)
    return wrapper

@logged
def add(a, b):
    return a + b

add(1, 2)   # prints "calling add", returns 3
```

`functools.wraps(fn)` on `wrapper` keeps the original name and docstring.""",
    },
    {
        "match": re.compile(r"\blist\s+comprehensions?\b", re.I),
        "reply": """\
**List comprehension** (Python)

A list comprehension builds a list in one expression: an output expression,
a `for` clause, and any number of `if` filters, all inside `[...]`. It is
the same result as an append loop, written as a value.

```python
squares = [n * n for n in range(5)]          # [0, 1, 4, 9, 16]
evens = [n for n in range(10) if n % 2 == 0]  # [0, 2, 4, 6, 8]
```

Use it for a plain transform-and-filter; a loop that also branches or has
side effects is clearer as a loop.""",
    },
    {
        "match": re.compile(r"\bgenerators?\b|\byield\b", re.I),
        "reply": """\
**Generator** (Python)

A function with `yield` in it returns a generator: calling it runs nothing
yet, and each `next()` resumes it up to the next `yield` and hands back that
value. State between yields is kept, so it produces a sequence lazily
without building the whole list.

```python
def countdown(n):
    while n > 0:
        yield n
        n -= 1

for i in countdown(3):   # 3, 2, 1 - one value at a time
    print(i)
```""",
    },
    {
        "match": re.compile(r"\bcontext\s+managers?\b|\bwith\s+statement\b",
                            re.I),
        "reply": """\
**Context manager** (Python)

A context manager is the object behind `with`: it runs setup when the block
starts and cleanup when it ends, including when the block raises. A file
closes itself, a lock releases itself - the cleanup cannot be skipped.

```python
with open("data.txt") as f:
    text = f.read()
# the file is closed here, even if read() raised
```

Write one with `@contextlib.contextmanager` on a generator, or by defining
`__enter__` and `__exit__` on a class.""",
    },
)


def python_concept(text):
    """The bank entry for a known Python concept question, or None.

    Returns {"title": str, "reply": str}: the reply is markdown that already
    names the concept, so a caller can hand it to the chat surface as-is.
    """
    if not text:
        return None
    if not _ASK_RE.match(text.strip()):
        return None
    if _OWN_RE.search(text):
        return None
    for entry in _CONCEPTS:
        if entry["match"].search(text):
            title = entry["reply"].splitlines()[0].strip("* ")
            return {"title": title, "reply": entry["reply"]}
    return None
