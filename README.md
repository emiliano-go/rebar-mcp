# rebar-mcp — the tools and their MCP server

This repository owns the capability layer of REBAR:

- `tools/` — the tool implementations the model routes to: records
  (`crud`, `db_tool`, `routines`, `jobs`), documents and exports
  (`docs_layer`, `export_files`), databases and research (`db_cmd`,
  `research_cmd`, `multisource`), calculator (`calculator_cmd`), currency,
  plans, goals, learning and the wordbanks. Notes are not a separate record
  type: a taught note is a topic row in `facts`.
- `tools_registry.json` — the declaration of every tool: name, description,
  routing keywords, actions, typed fields, archive and phrasing. The engine
  validates it at load and refuses a malformed entry rather than failing at
  runtime.
- `tools_registry.json` also carries the contract keys the engine generalizes
  from instead of naming a tool in code: `required` (create-gate fields),
  `person_fields` (fields holding people), `surname_after_noun` (keep
  "First Last"), `on_hand` (a list can answer "how many do I have"), plus the
  existing `unique_topic`, `set_like`, `hard_fields`, `confirm_create`,
  `secret_scan`, `totem_mirror` and `phrasing`. A new tool joins those
  behaviours by declaring the contract; no engine edit is needed.
- `tool_data/` — the data root the tools seed from: each user's records live
  in `users/<user>/rebar.db` (SQLite), with the registry's `<tool>.json`
  marker archives beside it (runtime state overrides this with
  `REBAR_TOOL_DATA`).
- `rebar_mcp_server/` — the engine composition (`engine.py`, `ToolCtl`) and
  the MCP server (`server.py`) that speaks JSON-RPC 2.0 over stdio. It exposes
  `rebar_handle` (one full turn), the per-record tools,
  `rebar_engine_call`/`rebar_engine_attr`/`rebar_engine_class` for clients that
  used to hold the engine in-process, session open/close, `rebar_list_tools`,
  `rebar_chart`, `rebar_acl`, `rebar_code_nav`, `rebar_code` (a code-fixing
  session over one repository root: atomic patches, an approval step, parsed
  test runs and exact rollback), and `rebar_workflow` (the opt-in composition
  layer described below).
- `rebar_mcp_server/declarations.py` — `load_registry()` and `mcp_tools()`:
  the MCP manifest generated from the registry.
- `rebar_mcp_server/code_session.py` — the code-fixing session behind
  `rebar_code`: unified-diff and exact-edit patches applied all-or-nothing,
  pre-images for rollback, a pytest/unittest runner whose failures are parsed
  to file:line, and the approve/commit protocol for a harness that wants a
  person between a diff and a write.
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

## Structured record operations

Every record tool also accepts one generic `ops` object beside its own
declared fields, so a whole table is workable without writing a sentence per
row (`tools/record_ops.py`):

| What | `action` + `ops` | Safety |
|---|---|---|
| Filter, sort, page | `query` + `filter`, `sort`, `limit`, `offset` | read-only, policy-filtered |
| Aggregate | `query` + `group_by`, `sum_field` | read-only |
| Export | `query` + `format` (`csv`, `json`, `md`, `xlsx`, `pdf`, `docx`), `path` | path held inside the session workspace |
| Import | `create` + `file` (CSV, TSV or JSON) | previews first; writes only with the returned `confirm_token` |
| Tag / status | `edit` + `changes`, `tags_add`, `tags_remove` | one edit per selected row, journaled |
| Bulk edit / delete | `edit`/`delete` + `filter` or `ids` | needs a selector, capped at 100 rows, previews first, and a stale token is refused |

A selector is never optional for a bulk write and never means "everything":
the call previews the exact rows and returns a token derived from their
content. Repeating the call with that token applies it; if a row changed in
between, the token no longer matches and nothing is written. Rows go through
`do_create`/`do_edit`/`do_delete`, so the access policy, journal and undo entry
are the same ones a single sentence gets, and a per-record read stays
policy-filtered (`_read`).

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

## Workflow layer

`rebar_workflow` is an opt-in turn surface beside `rebar_handle` for requests
that are more than one record action: a half-said create that should be asked
about, a mixed compound whose destructive clause waits behind the existing
confirm gate, a question that spans tools, a bulk change stated in words, a
note payload, the last action, or an external action this workspace cannot
perform.

It is off by default and every mechanism has its own switch. With no flag set
the tool is not even listed, and the layer is the engine verbatim.

| Flag | Mechanism |
|---|---|
| `REBAR_WORKFLOW=1` | master switch (all of the below) |
| `REBAR_WORKFLOW_CLARIFY` | ask for a missing field and carry the request over |
| `REBAR_WORKFLOW_COMPOUND` | clause queue, confirm gating, anaphor binding |
| `REBAR_WORKFLOW_FANOUT` | cross-tool dossier, relation join, money total |
| `REBAR_WORKFLOW_GRAPH` | registry-driven identity/relation graph for fanout |
| `REBAR_WORKFLOW_BULK` | bulk requests through the structured preview token |
| `REBAR_WORKFLOW_PAYLOAD` | note payload capture |
| `REBAR_WORKFLOW_MEMORY` | last-action memory |
| `REBAR_WORKFLOW_GUARD` | external-action, health and calendar guards |

`REBAR_WORKFLOW_<MECHANISM>=0` turns one mechanism off under the master
switch. The layer keeps one bounded slot per conversation (one clarification,
one deferred clause list, one bulk preview) on the session's engine; every
mutation still goes through the engine's own confirm, policy, journal and
undo path, and every read through its policy-filtered `_read`.

## Tests

```bash
python3 tests/test_tools_only.py       # declaration contract
python3 tests/test_registry_contract.py # contract keys are well formed
python3 tests/test_all_tools.py        # every record tool through the engine
python3 tests/test_contact_flow.py     # contacts and notes over the MCP wire
python3 tests/test_record_ops.py       # filter/aggregate/export/import/tag/bulk over MCP
python3 tests/test_calculator.py       # arithmetic computed, never retrieved
python3 tests/test_currency.py         # conversion and table ordering
python3 tests/test_docs_showcase.py    # concept questions over the archive
python3 tests/test_export.py           # export content, format and source
python3 tests/test_mcp_roundtrip.py    # client -> MCP -> engine, all capabilities
python3 tests/test_policy_wire.py      # a policy crosses as data and is enforced
python3 tests/test_hooks_env.py        # REBAR_HOOKS installs in the server
python3 tests/test_goal_layer.py       # goal reconcile, on the local seam
python3 tests/test_multisource_seams.py # scan seams the wire cannot carry
python3 tests/test_command_definition.py
python3 tests/test_organ_python_perf.py
python3 tests/bench_mcp_overhead.py    # 20-prompt parity + interleaved latency
python3 tests/test_mcp_security.py     # security regressions for the MCP surface
python3 tests/test_workflow_mechanisms.py # one gate per workflow mechanism
python3 tests/test_workflow_parity.py  # flags off = engine; per-flag isolation
python3 tests/test_mcp_workflow.py     # the layer over the strict MCP wire
python3 tests/test_showcase_fixture.py # the showcase baseline, and safe re-seeding
```

The suites are scripts: run them with `python3 tests/<name>.py`. Several
decide at import time, so a pytest collector does not run them as test
functions. The rebar `.venv` does not install pytest today; when a pytest
runner is needed, use the system `python3` or the accroresolv venv
(`../accroresolv/.venv/bin/python -m pytest`).

## Known limits

- Structured data is the supported path. A business question over a CSV,
  XML, JSON, delimited text table or Markdown table is arithmetic over
  parsed records. Free prose with embedded numbers stays extractive: the
  number is read from the sentence, not reasoned about, because real
  natural-language understanding is out of scope. Treat a prose-derived
  figure as a quotation, not a computed total.
- A slash date such as `01/11/2026` is ambiguous between day-first and
  month-first. It keeps its readable label and is not placed into a month
  or quarter, rather than being guessed into the wrong one.
- Days overdue counts from an explicit "as of" date when the question
  gives one; otherwise it counts from today, and the answer says which
  day it used.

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

`test_docs_showcase.py` needs `pytest` installed; it skips when the showcase
folder, the rebar checkout or the organ binary is missing.
