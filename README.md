# rebar-mcp — the tools

This repository holds **only the tools** REBAR plugs into its engine:

- `rebartools/tools_registry.json` — the declaration of every tool: name,
  description, routing keywords, actions, typed fields, archive, and the
  capability it declares. This file is the contract; the engine validates
  it at load and refuses a malformed entry rather than failing at runtime.
- `rebartools/tool_data/` — the bundled archives the tools seed from
  (runtime state overrides this with `REBAR_TOOL_DATA`).
- `rebartools/tools.py` — `load_registry()` and `mcp_tools()`: the MCP
  manifest generated from the registry, one MCP tool per entry with the
  declared actions as the `action` enum and the declared fields as typed
  properties. Fully MCP-compatible by construction, checkable without
  running anything.

## Where the engine lives

The tool engine and the MCP server moved back to the main repository
(`rebar/tool_system/rebartools/`): validation, routing, extraction,
archives, the database/research surfaces, and the stdio MCP server. The
engine resolves this registry through `paths.py`'s fallback chain
(package-local copy first, then this sibling checkout), so a tools-only
checkout is enough for the engine to run against.

Engine suites live beside the engine in `rebar/tool_system/`; this repo's
own test (`tests/test_tools_only.py`) covers only the declaration contract
above.
