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

## Data

The archives live beside the engine, under `rebartools/tool_data/users/<user>/`,
and are gitignored: this repository carries the tools, not your records.

`REBAR_TOOL_DATA` moves the whole data directory; `REBAR_REGISTRY_FILE` moves
the registry. Both are read once, at import, so a caller that redirects them
must do it before importing the engine - `rebartools/paths.py` exists for the
cases that need a path without that side effect.

## Who may call what

Every tool is reachable by default. `mcp_allow` in the organ's `settings.json`,
or `REBAR_MCP_ALLOW`, restricts the catalogue by name glob:

    {"mcp_allow": ["filesystem_*", "get_current_time"]}

An empty list permits nothing; an absent key permits everything. The organ also
keeps its own record tools ahead of a foreign catalogue, so a shopping request
is never answered by a file reader that merely shares a word with it.

The switch that lets the organ see a harness catalogue at all is
`REBAR_MCP_TOOLS=1` in the organ's unit.

## Tests

    python tests/test_all_tools.py     # every tool renders and routes
