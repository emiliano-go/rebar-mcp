# rebar-mcp — the tools and their MCP server

This repository owns the capability layer of REBAR:

- `tools/` — the tool implementations the model routes to: records
  (`crud`, `db_tool`, `routines`, `jobs`), documents and exports
  (`docs_layer`, `export_files`), databases and research (`db_cmd`,
  `research_cmd`, `multisource`), currency, plans, goals, learning and the
  wordbanks.
- `tools_registry.json` — the declaration of every tool: name, description,
  routing keywords, actions, typed fields, archive and phrasing. The engine
  validates it at load and refuses a malformed entry rather than failing at
  runtime.
- `tool_data/` — the archives the tools seed from (runtime state overrides
  this with `REBAR_TOOL_DATA`).
- `rebar_mcp_server/` — the engine composition (`engine.py`, `ToolCtl`) and
  the MCP server (`server.py`) that speaks JSON-RPC 2.0 over stdio. It exposes
  `rebar_handle` (one full turn), the per-record tools, and
  `rebar_engine_call`/`rebar_engine_attr` for clients that used to hold the
  engine in-process.
- `rebar_mcp_server/declarations.py` — `load_registry()` and `mcp_tools()`:
  the MCP manifest generated from the registry.
- `rebar_mcp_server/testing.py` — the documented local seam for tests that
  must monkeypatch an engine instance (a spy, a flag, a module clock). It
  composes the same engine the server composes, in process; the shipped path
  stays MCP, because the wire carries JSON and not callables.

## What crosses the wire

The MCP boundary carries JSON only. Two things therefore travel as data
instead of as objects:

- **A policy.** `AccessPolicy.to_spec()` describes it and
  `core_py.rebar_access.policy_from_spec()` rebuilds it in the server. A
  client may also send `{"rules": ...}`, `{"file": path}` or
  `{"module": ..., "factory": ...}`. A policy with no spec form is refused
  unless the server can load it from `REBAR_POLICY`/`REBAR_POLICY_FILE`;
  it is never silently dropped. The same environment loads the turn hooks
  (`REBAR_HOOKS`), which are callables too.

`on_event`/`on_token` callbacks remain local observers: they are not sent
through the wire, and the turn's returned result is the same with or without
them.

## Where the rules live

`core_py/` (the shared vocabulary, routing rules and turn rules) stays in the
main rebar repository. This server imports it as a dependency: put the rebar
checkout on `PYTHONPATH` (the rebar MCP client does this automatically) or set
`REBAR_HOME`.

## Install and run

```bash
pip install -e .                      # provides `tools` + the rebar-tools entry point
export PYTHONPATH=/path/to/rebar:$PYTHONPATH
rebar-tools --list                    # the MCP tool list
rebar-tools                           # MCP over stdio
```

The rebar checkout launches the same server itself; nothing here needs to be
started by hand for a normal REBAR turn.

## Tests

```bash
python3 tests/test_tools_only.py       # declaration contract
python3 tests/test_all_tools.py        # every record tool through the engine
python3 tests/test_mcp_roundtrip.py    # client -> MCP -> engine, all capabilities
python3 tests/test_policy_wire.py      # a policy crosses as data and is enforced
python3 tests/test_hooks_env.py        # REBAR_HOOKS installs in the server
python3 tests/test_goal_layer.py       # goal reconcile, on the local seam
python3 tests/test_multisource_seams.py # scan seams the wire cannot carry
python3 tests/test_command_definition.py
python3 tests/test_organ_python_perf.py
python3 tests/bench_mcp_overhead.py    # 20-prompt parity + interleaved latency
```

## Showcase fixture

The record baseline the showcase script opens with is reproducible instead of
being whatever a demo store has accumulated:

```bash
python3 -m tools.showcase_fixture --data-root /var/tmp/showcase-data
python3 -m tools.showcase_fixture --data-root /var/tmp/showcase-data --check
```

`--replace --yes` rebuilds an existing workspace, but only after writing a
verified tar.gz backup (default `~/.rebar/backups`); nothing is deleted when
the backup cannot be written. Records live in `rebar.db` (SQLite), so seeding
writes the store and never the legacy `*.json` mirrors beside it.
Set `REBAR_HOME` to the rebar checkout (or place it beside this one) when
running them; the rules layer and the MCP proxy live there.
