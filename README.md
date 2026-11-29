# CANOPY

CANOPY: Cyber AI Notebook for Operations, Peering, and telemetrY.

Notebook-driven flow telemetry analysis where no telemetry data passes through the LLM
(see `GLOSSARY.md` and `docs/adr/0001-no-telemetry-data-through-the-llm.md`).

Build a notebook of Markdown, SQL and AI Cells. An AI Cell takes a question and streams text plus inline Displays: tables and Vega-Lite charts;
a SQL Cell runs your own query without the LLM. Notebooks are saved in a sidebar (the home page opens the most recent one, or makes the first),
and each AI Cell has a collapsed Trace showing what the LLM saw and did.

## Setup

Requires [uv](https://docs.astral.sh/uv/) (Python 3.11+; the MCP SDK is pinned to 1.x).

```
uv sync
uv run python -m flood_agent.generator data/telemetry.db   # 7 days of Flow, DNS and Diameter records (~2M
                                                              # Flow Records), with injected attacks;
                                                              # also writes data/telemetry.db.attacks.json
```

## Run

```
cp .env.example .env     # then set USERS (see Users) and OPENROUTER_API_KEY in .env (never commit it)
uv run python -m flood_agent                    # http://127.0.0.1:8000
```

To restart automatically when the code, templates, Semantic Layer or `.env` change, run
`uv run flood-agent-dev` instead (same settings). It also adds a **Shift data to now** button that moves
the Telemetry Database's timestamps so its latest record is the current time (the generated data is a
fixed week, and "the last hour" means the real last hour).
Reload the page after a restart.

To stop a running app, find the process listening on its port; its command line doesn't always name
`flood_agent`:

```
ss -ltnp 'sport = :8000'     # the PID listening on the port; then kill <PID>
fuser -k 8000/tcp            # or find and stop it in one step
pgrep -af flood_agent        # processes by name, including the MCP server child; pkill -f flood_agent stops them
```

### Users

Every page and API needs a signed-in User, and the app does not start until `.env` lists at least one:

```
uv run flood-agent-user alice     # prompts for a password twice and prints alice:<hash>
```

Put the entries in `.env`, separated by commas: `USERS=alice:<hash>,bob:<hash>`. A name is a lower-case letter
followed by up to 30 lower-case letters, digits or underscores. (A hash holds `$` signs, which `.env` keeps as
they are; to set `USERS` in a shell instead, put it in single quotes.)

Each User has their own Notebooks, Result Tables, Saved Tables, Lookup Tables and Public Key, which no other User can see; all
Users read the same Telemetry Database. A User's databases, `app.db` and `results.db`, are in `USERS_DIR/<name>/`
(default `data/users/`) and are created on first use. The app deletes the single-user databases of earlier versions
(`APP_DB` and `RESULTS_DB`, default `data/app.db` and `data/results.db`) when it starts: nothing in them is migrated.
Taking a name out of `USERS` leaves that User's directory in place.

On the **Settings** page (linked next to Sign out) a User can keep one Public Key, which Restricted Tables can be
downloaded encrypted for: an age key (`age1…`), or an OpenSSH `ssh-ed25519` or `ssh-rsa` (2048 to 4096 bits) Public Key,
pasted or uploaded as a `.pub` file. Private keys are refused.

**Remember me** on the sign-in page keeps the User name (not the password or the session) in that browser for a year,
fills it in next time and puts the cursor in the password box. Signing in with it unticked forgets the name.

A session ends after `SESSION_IDLE_TIMEOUT_HOURS` without a request, on Sign out, or when the app restarts.
Sessions are held in memory, so run one process. The session cookie is Secure, so over a network serve the app
through HTTPS (`flood-agent-dev` turns the flag off for plain http). A request that changes something must come
from the app's own origin: a reverse proxy has to pass on the `Host` header and, if it terminates HTTPS,
`X-Forwarded-Proto` (uvicorn trusts it from 127.0.0.1, or the addresses in `FORWARDED_ALLOW_IPS`).

### Fake Mode ("No model")

Choosing "No model" in an AI Cell's settings runs that cell to a scripted stand-in instead of a
language model, so you can try the MCP tools, table and chart Displays, Traces, saved
notebooks and PSV export without an OpenRouter key and without any cost or model latency.
It is always selectable, and a notebook can mix "No model" and real AI Cells. Generate the
data first (default seed, as in Setup), run the app, and pick "No model".

A list of Canned Prompts appears in the cell while "No model" is selected; click one
to run it. Follow-ups are indented under the prompt they build on (run the parent first in an
AI Cell above), and entries marked "fails on purpose" exercise error paths (bad SQL, row and
chart caps, malformed tool calls, an LLM stream error). Any other message gets a short reply
pointing to the Canned Prompts. Traces show "No model" and $0.00. Canned Prompts live
in `src/flood_agent/canned_prompts.yaml` (format in its header); `pytest` runs every one and
checks its declared outcome.

## Settings

Every setting has a default in `src/flood_agent/defaults.toml`, the only place defaults
are written. Override any of them, highest priority first, with an environment variable, a
`.env` file in the working directory, or (lowest) that defaults file. Names are the keys in
upper case (`QUERY_TIMEOUT_S`, `MAX_LLM_STEPS`, ...); blank values count as unset and `$`
is never interpolated. Validation errors name the offending setting.

`.env.example` documents every setting and is generated from `flood_agent/config.py`
and `defaults.toml`; a test fails if it is stale. After changing either, regenerate it:

```
uv run python -m flood_agent.config > .env.example
```

## Users in Ocient

Setting up a User in production Ocient (a DBA SQL script), the design for the future Ocient query
runner and the checks to make on a real cluster are in [`docs/ocient/`](docs/ocient/README.md).

## Test

```
uv run pytest
```

Tests run at the Agent's notebook seam (running a cell): a real MCP server subprocess and real SQLite files,
with only the OpenRouter client replaced by a scripted fake (`tests/conftest.py`).
No network or credentials needed.

The page loads htmx, Alpine and Vega from CDNs in the browser. `uv run pytest --network -m network`
(needs internet access, skipped by default) checks that every one of those script URLs loads.

## Table Displays

Tables are paginated (50 rows/page, max 500) and sortable on any column by the Agent:
`GET /api/results/<rt>/rows?page=&page_size=&sort=<col>&dir=asc|desc` re-queries the
Result Table; `sort` must exactly match a column of that Result Table or the request is a
400. `GET /api/results/<rt>/psv` streams the full Result Table as pipe-separated values (fields containing `|`, a quote or a newline are double-quoted, CSV-style; raw values, formula-leading
text prefixed with `'`). Both are Agent endpoints, not LLM tools. The `/api/results/...`
endpoints are not scoped per notebook by design: they need a signed-in User (see Users), and reach only that
User's tables (another User's table is a 404).

A Restricted Table (ADR 0008) is a table with data from a Telemetry table that has a Restricted Column, or whose data
sources CANOPY doesn't know; it can only be downloaded encrypted. Each Result Table records the Telemetry tables its data
came from, as SQLite reports them for the query that made it, and that record is checked against the Semantic Layer at
each download. A Display's Download PSV first asks `GET /api/results/<rt>/download-options` whether the table is
restricted, and why: an unrestricted one downloads at once, a restricted one opens a dialog offering an encrypted file.
`psv?mode=plain|encrypted` (plain by default) refuses, with a 403, a Restricted Table in plain mode. An encrypted file
(`<rt>.psv.age`) is the plain one in age's binary format for the User's Public Key
(`age -d -i <identity or SSH private key> <rt>.psv.age`); with no Public Key on file it is a 409. Each encrypted download
of a Restricted Table is logged with the User, table, source tables and key fingerprint.

Formatting comes from Semantic Layer column metadata (`tables.flows.columns.<col>`):
`enum` -> names (proto), `enum_bits` -> flag letters (S, SA, FPA), `unit: bytes` -> decimal
KB/MB/GB/TB, `unit: epoch ms ...` -> UTC timestamps (never local time). A Result Table
column is matched to its source column by **identical name** (`proto`, `bytes`, `etime`);
aliased or derived columns (`SUM(bytes) AS total_bytes`) are shown plain. Pure formatting
functions live in `static/format.js` (tested with `node --test` via pytest).

## Chart Displays

The LLM asks for a chart with `show_chart(vega_lite_spec)`, a [Vega-Lite](https://vega.github.io/vega-lite/)
Chart Spec (time series, bar/top-N, heatmap, ...). The spec's `data` must be exactly
`{"name": "<result table>"}` naming an existing Result Table; inline `values`, `url`,
`datasets` and any other data source are rejected, so the LLM can't put data in a chart.
A Result Table with more than `CHART_ROW_CAP` rows (default 10,000) is charted from its first
`CHART_ROW_CAP` rows only, and the LLM is told so (and to aggregate to chart everything).

The Agent rewrites the data reference to `GET /api/results/<rt>/chart-rows` (row objects,
capped at `CHART_ROW_CAP`; an Agent endpoint, not an LLM tool), and the browser renders the
chart with vega-embed (Vega, Vega-Lite and vega-embed load from jsdelivr, so charts need
internet access in the browser). The Alpine component in `templates/display_chart.html`
finalizes the Vega view when htmx removes it. The Trace shows the Chart Spec before and
after the data reference is resolved.

Before embedding, `static/chart.js` adds interaction the LLM doesn't have to write: tooltips on
every mark (on a line chart, from the point nearest the pointer anywhere in the plot), and on
charts with a time x axis, Ctrl+scroll to zoom that axis, drag to pan and double-click to reset.

## Layout

- `agent.py` - the Agent: builds each User's parts (`agent.for_user(name)`), supervises the one MCP server, Refresh and
  row reads.
- `notebook.py` - the Notebook module (a User's `notebooks`): Notebook and Cell lifecycle; `run_cell(notebook_id, cell_id)` yields `TextDelta`, `DisplayEvent`, `TurnEnd`.
- `llm.py` - `LLMClient` protocol and the OpenRouter implementation.
- `fake_llm.py` + `canned_prompts.yaml` - the Fake Mode `LLMClient` and its Canned Prompts.
- `mcp_server.py` - stdio MCP server; the only LLM tools are `run_query`, `run_count_query`, `describe_table`, `add_to_scope`,
  `show_table` and `show_chart`.
- `queries.py` - the query runner (`QueryRunner`): read-only Telemetry Database access, CTAS into the results DB,
  internal row access.
- `web.py` + `templates/` - FastAPI, Jinja, htmx (SSE), Alpine table and chart components.
- `users.py` + `sign_in.py` - the configured Users, their password hashes and where their databases are; the sign-in page, sessions and the
  check every request passes.
- `table_sources.py` - which Telemetry tables a query's rows came from, which decides whether its table is restricted.
- `downloads.py` - a table's PSV download: the modes it may be had in (plain, encrypted) and the file.
- `public_keys.py` - a User's one Public Key: what an upload may be, and where it is kept.
- `semantic_layer.yaml` - hand-authored Semantic Layer. The system prompt carries what every table shares (with
  each table's one-line `summary`); a table's section, and each metric once all the `tables` it lists are in scope, are
  sent as a message when an AI Cell adds the table to its Semantic Layer scope (the boxes below its prompt), or as
  the result of the LLM's `add_to_scope` call, which ticks the box. A query of the LLM's that reads a Telemetry table
  outside the scope as it was when that LLM step started is refused, so an added table is queried from the next step.
  A table's `label` and `keywords` are never sent to the LLM. A box is also ticked for you when the prompt has one of
  the table's keywords at the start of a word, or when a Result Table above came from the table, until you tick or
  untick a box by hand; the eval ticks its Cells the same way, from the question and the Cells above it.

## Eval set and runner (on demand, not CI)

`src/flood_agent/evalset/golden.yaml` holds ~30 golden questions with reference SQL
(many target the injected attacks of the default seed-1 database). `pytest` checks that
every reference query runs and that attack answers agree with `attacks.json`, and tests
the runner with the scripted fake LLM; it never calls OpenRouter.

To compare models against real OpenRouter (costs money):

```
uv run python -m flood_agent.generator data/telemetry.db        # default seed 1, full scale
export OPENROUTER_API_KEY=...
uv run python -m flood_agent.evalset --db data/telemetry.db \
    --models anthropic/claude-sonnet-5.5 deepseek/deepseek-v4-pro-0813 z-ai/glm-5.3 qwen/qwen3.8-27b \
    --out eval-report                                              # writes eval-report.md / .json
```

The eval always runs with the limits in `defaults.toml`, ignoring your `.env` and exported
variables, so runs are comparable between machines; the API key (`.env` is fine) and the
default `--db` / `--semantic-layer` paths are the only settings it reads from them.

`--models` defaults to those four; `--questions id ...` runs a subset. Per model it reports
correctness, retries (failed `run_query` attempts), latency and cost (OpenRouter-reported).

Comparison rules (`evalset/compare.py`): a question is correct if any successful Result Table
the LLM created matches the reference, or any successful `run_count_query` number matches a
one-cell reference (a count makes no Result Table). Column names and order are ignored; extra columns are
allowed (counted in the JSON); every reference column must appear with identical values and
rows must line up. Rows are order-insensitive unless the question sets `ordered: true`.
Numbers: int/float interchangeable, relative tolerance 1e-6 (per-question `tolerance`);
strings exact and case-sensitive; NULL equals NULL.
The runner reads Result Tables itself (Agent-side harness); the LLM receives only what the
Agent normally sends.

Each question runs as a new notebook with the question as its AI Cell, and the judge reads the
tables that cell's current Run made. A question may have an `above:` list of cells placed above its AI
Cell (a Markdown note, ticked or not, a SQL Cell, a SHOW Cell; SQL and SHOW cells are run first), so the
AI Cell is sent what they ran. Three questions (`cells-*`) cover this.

Caching smoke check (real API, a few cents; exit 0 working, 1 not working, 2 inconclusive):

```
export OPENROUTER_API_KEY=...
uv run python -m flood_agent.evalset.smoke_caching --model anthropic/claude-sonnet-5.5
```

It runs two AI Cells in one notebook (`--question`, `--question2`) and checks that caching works within
the first cell and across cells: the second cell's first request must start, byte for byte, with the first
cell's last request (same `notebook-<id>` session id) and read the cache it wrote. Both questions must make
no Result Table, since a new one changes the end of the system prompt (ADR 0007). The harness and the
verdict logic are tested offline against a simulated provider.
