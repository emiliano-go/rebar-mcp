# rebar-mcp

The fifteen record tools that rebar routes to, with no model in sight.

They used to live inside the organ. That meant a tool could only be reached by
the one process that also carried a 3M-parameter language model, a grammar
compiler and a GPU dependency it never used. This repository is the tool layer
on its own:

    rebartools/tool_ctl.py         the engine: routing, typed extraction, archives
    rebartools/capture.py          files that arrive with a request
    rebartools/rebar_access.py     who may touch what
    rebartools/rebar_window.py     time windows over records
    rebartools/tools_registry.json the fifteen tools, and their contract
    rebartools/server.py           the same contract, over MCP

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

## Data

Records live outside this repository, under the data directory the organ uses.
`REBAR_MCP_DATA` overrides it, `REBAR_MCP_USER` picks another user's archives.
