# rebar-mcp

The fifteen record tools that rebar routes to, with no model in sight.

They used to live inside the organ. That meant a tool could only be reached by
the one process that also carried a 3M-parameter language model, a grammar
compiler and a GPU dependency it never used. This repository is the tool layer
on its own:

    rebartools/tool_ctl.py          the engine: routing, typed extraction, archives
    rebartools/capture.py           files that arrive with a request
    rebartools/rebar_access.py      who may touch what
    rebartools/rebar_window.py      time windows over records
    rebartools/tools_registry.json  the fifteen tools, and their contract
    rebartools/paths.py             where those files are, importable before any env
    rebartools/server.py            the same contract, over MCP

Pure standard library. No torch, no model, no GPU.

## Running it

    python -m rebartools.server --list        # the MCP tool list
    python -m rebartools.server --where       # where data lives, and what is in it
    python -m rebartools.server --selftest    # create and read one record
    python -m rebartools.server               # MCP over stdio

One MCP tool is exposed per organ tool, with an `action` argument and the
tool's own typed fields, so a client never has to know a particular tool's
shape to use it:

    {"name": "expenses", "arguments": {"action": "create", "item": "coffee",
                                       "amount": 3.5}}

## Why the text contract survives

`tools/call` renders a structured call back into the sentence the engine
validates, rather than writing archives around it. The engine's promise is that
a value it stores is a value the words supported; reaching around that promise
with a direct write would be a different product wearing the same name.

Each tool has a required skeleton and optional detail. A call that omits a
skeleton field is refused with the field's name - never guessed - and a call
that omits detail simply renders without it. Anything without a phrasing is
refused too, rather than rendered into a sentence the engine would misread.
Pass `text` to say it in your own words and skip the rendering entirely.

A tool may have more than one natural shape, and the first whose fields are all
supplied wins: a trip is named by its city (`add a trip to Rome`) or, when no
city came, by its title (`add a trip: rome`). A skeleton is written against the
registry, so `tests/test_all_tools.py` checks every placeholder against the
tool's real field names - rename a field and the failure names it, instead of
surfacing later as a confusing refusal.

## Data

The archives live beside the engine, under `rebartools/tool_data/users/<user>/`,
and are gitignored: this repository carries the tools, not your records. A
fresh clone therefore starts empty, and `--where` says so in one line rather
than looking broken:

    registry  .../rebartools/tools_registry.json
    data root .../rebartools/tool_data
    this user .../rebartools/tool_data/users/default
    tools     15
    records   0
    users     none yet

`REBAR_TOOL_DATA` moves the whole data directory; `REBAR_REGISTRY_FILE` moves
the registry. Both are read once, at import, so a caller that redirects them
must do it before importing the engine - `rebartools/paths.py` exists for the
cases that need a path without that side effect.

## Who may call what

Nothing is unrestricted. The shipped default lives in code, as
`mcp_client.DEFAULT_ALLOW`: read-shaped name globs (`*_read*`, `*_list*`,
`*_search*`, `*_get*`, `*_find*`, `*_stat*`, `*_info*`, `*_status*` and their
kin), because reading is what a chat turn usually needs and the only shape that
cannot change anything. It is in code rather than in a data file so that a
fresh clone has the same policy and git review sees any change to it.

`mcp_allow` in the organ's `settings.json`, or `REBAR_MCP_ALLOW`, replaces the
default with an explicit list of name globs:

    {"mcp_allow": ["filesystem_*", "get_current_time"]}

An empty list permits nothing; `["*"]` permits everything. When the policy
removes every offered tool, the journal says so instead of leaving the
catalogue looking broken:

    mcp: 32 harness tools offered, 3 permitted by policy

The organ also keeps its own record tools ahead of a foreign catalogue, so a
shopping request is never answered by a file reader that merely shares a word
with it.

The switch that lets the organ see a harness catalogue at all is
`REBAR_MCP_TOOLS=1` in the organ's unit.

## What a create records

The name a record gets is the phrase that was asked for, not the bare noun it
ends with: `add olive oil` records **olive oil**, because writing `oil` would
lose what the person wanted. Words in front of the noun are part of that label
unless they are grammar or counting - verbs, determiners, numbers, quantities,
and measure words a number introduces (`two cloves garlic` is garlic, `a punnet
of berries` is berries). There is no cap: `organic free range eggs` keeps all
three.

Nothing is asked about a new label. The one question is a real ambiguity: the
bare noun is already on the list, so the longer name could be that same thing
or a second one, and only the person knows which. Confirming adds it as its own
entry and teaches the label, so it never asks twice.

## Tests

    python tests/test_all_tools.py     # skeletons match the registry,
                                       # and every tool renders and routes
