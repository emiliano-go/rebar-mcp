# rebar-mcp

The fifteen record tools that rebar routes to, with no weights in sight.

They used to live inside the model. That meant a tool could only be reached by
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

## Related

Three public repositories make up rebar:

- [emiliano-go/rebar](https://github.com/emiliano-go/rebar): the model, the grammar, the intent decoder, the benchmarks. This package is the model whose refusals that model repairs.
- [emiliano-go/rebar-mcp](https://github.com/emiliano-go/rebar-mcp): this one, the fifteen record tools and the MCP face of them.
- [emiliano-go/dsh-rebar](https://github.com/emiliano-go/dsh-rebar): the harness fork whose composer carries the chips, the records drawer and the tool palette that call in here.

## Running it

    python -m rebartools.server --list        # the MCP tool list
    python -m rebartools.server --where       # where data lives, and what is in it
    python -m rebartools.server --selftest    # create and read one record
    python -m rebartools.server               # MCP over stdio

One MCP tool is exposed per model tool, with an `action` argument and the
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
kin). On top of that list the model admits any function whose **name, description
and required arguments all carry no verb of change** (`MUTATING_WORDS`,
`MUTATING_ARGS`, `_writes_by_schema`), so a harmless function is reachable
without being named - `wait`, `weather`, `ask` - while a quiet-looking name
cannot smuggle a writer past it. Three signals, because each covers what the
others miss: a name is a label, a description states intent, and a function that
must be handed a `content`, a `cmd` or a `sql` argument is a writer whatever it
calls itself. Reader-shaped arguments are deliberately absent from that set - a
read needs a `path`, a `url`, a `query` or a `limit`. The policy is in code
rather than in a data file so that a fresh clone has the same one and git review
sees any change to it.

That screen fails closed, so a genuine reader taking a write-shaped argument (a
query builder given `sql`, run read-only) needs a way in that is not "open the
whole catalogue". That is `mcp_harmless`, a claim about behaviour rather than a
grant of access:

    {"mcp_harmless": ["sql_reader"]}

`mcp_allow` in the model's `settings.json`, or `REBAR_MCP_ALLOW`, replaces the
default with an explicit list of name globs:

    {"mcp_allow": ["filesystem_*", "get_current_time"]}

An explicit list is obeyed literally - what you write is what is allowed, and
the capability widening does not apply. An empty list permits nothing; `["*"]`
permits everything. When the policy removes every offered tool, the journal says
so instead of leaving the catalogue looking broken:

    mcp: 32 harness tools offered, 3 permitted by policy

The model also keeps its own record tools ahead of a foreign catalogue, so a
shopping request is never answered by a file reader that merely shares a word
with it.

The switch that lets the model see a harness catalogue at all is
`REBAR_MCP_TOOLS=1` in the model's unit.

## What a create records

The name a record gets is the phrase that was asked for, not the bare noun it
ends with: `add olive oil` records **olive oil**, because writing `oil` would
lose what the person wanted. Words in front of the noun are part of that label
unless they are grammar or counting - verbs, determiners, numbers, quantities,
and measure words a number introduces (`two cloves garlic` is garlic, `a punnet
of berries` is berries). There is no cap: `organic free range eggs` keeps all
three.

Nothing is asked about a new label. Four questions remain, and each one is a
real ambiguity:

- **a different product under a longer name** - the bare noun is already on the
  list and a modifier names a constituent (`olive oil` beside `oil`, `oat milk`
  beside `milk`), so this could be that same thing or a second line;
- **a slip rather than a product** - the label sits within two edits of one
  already on the list (`oliv oil` beside `olive oil`), or one single word is a
  slip from a word already in use (`olive soil` beside `olive oil`, which
  whole-string distance cannot see);
- **a dead end** - the create cannot name a record at all because the name is
  unknown, and the words are a slip from a name that IS on the list (`olive
  coil`). When the intent decoder has a repair it owns that; when it has none,
  the model asks instead of refusing with nothing;
- **a repair that disagrees with the only candidate** - the words are one slip
  from exactly one name on the list and the repair lands somewhere else, as
  `olive coil` repaired to `add oil` would. Two plausible answers with no
  evidence to choose between them is the person's decision, so it is asked
  first, before anything is written.

A modifier that only says how much or what state describes the thing already
there and is written without a question: `large eggs` beside `eggs` is eggs in a
size, `whole milk` beside `milk` is milk. Which class a modifier belongs to comes
from three sources, in order of authority:

1. **what your answers settled** (`label_verdicts.json`): "confirm" makes a label
   its own thing, "no" folds it into the plain noun, and the same words ask at
   most once;
2. **what your own list already shows**: a word your records already use to name
   a kind (`olive` in `olive oil`) is a material, so a second machine with the
   same list behaves like one that has answered - nothing has to be carried over,
   because the list is itself the evidence;
3. **the sets in code** (`QUALIFIERS`, `CONSTITUENTS`), which are a starting point
   for a new person and never the ceiling. Where the data disagrees with the
   sets, the data wins in both directions: a word this person uses to name a
   separate line is a material even when the shipped set calls it a size.

## Repairs

A repair fixes phrasing; it never edits the request. Two gates enforce that, and
both learn instead of being enumerated:

- **the copy gate runs both ways.** Nothing in the proposal may be invented, and
  nothing you typed may vanish: `how much did i sped on dinner` was once repaired
  to `how much did i spend`, answering a total when the question was about
  dinner. A dropped word may survive as a near miss (a typo being fixed) or be
  known to carry no value. `_COPY_STOP` is only the seed for that, and every
  repair you accept adds the words it dropped to `phrasing.json` - which is how
  an unfamiliar phrasing verb stops being rejected after one success. Nothing
  value-shaped is ever learned: a name on the list, a tool's own noun or a number
  stays strict.
- **routing tolerates one slip, and only where the tool is otherwise named.** A
  misspelt strong keyword (`sped` for `spend`) counts at half weight once an
  exact keyword or one of the tool's own nouns names it. A misspelt weak keyword
  (`shoppng` for `shopping`) is considered only when nothing matched exactly, is
  at least seven letters on both sides, and names exactly one tool. At five
  letters ordinary words collide - `rules` is one slip from `roles` - and a probe
  for the system prompt must never reach the jobs board.

## Tests

    python tests/test_all_tools.py     # skeletons match the registry,
                                       # and every tool renders and routes
