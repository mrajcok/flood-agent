"""FastAPI adapter: server-rendered Jinja + htmx + Alpine, streaming over SSE.

A thin layer over the signed-in User's parts of the Agent (`UserSpace`), chiefly their Notebook module. The row-JSON
endpoint is the Agent's internal data path to the browser; it is a plain HTTP route, never registered as an MCP tool.
"""

import json
import logging
import time
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field, replace
from html import escape
from pathlib import Path
from typing import Annotated, AsyncGenerator, Literal, cast

from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from flood_agent import dev_tools, lookup_tables, sign_in
from flood_agent.agent import Agent, NotRefreshable, RefreshFailed, UserSpace
from flood_agent.ai_cell_context import without_stop_note
from flood_agent.ai_cell_run import resolve_chart_data
from flood_agent.catalog import TableExpired
from flood_agent.cell import (
    AiCell,
    AiDraft,
    AiRunSettings,
    CannotRun,
    MarkdownCell,
    SqlCell,
    SqlDraft,
    SqlRunSettings,
)
from flood_agent.cell_kinds import AI, MARKDOWN, SQL
from flood_agent.context_usage import context_usage
from flood_agent.downloads import DownloadRefused, Mode, NoPublicKey
from flood_agent.events import (
    CountEvent,
    DisplayEvent,
    FlagEvent,
    LlmCallStarted,
    ScopeAdded,
    TextDelta,
    TraceLive,
    TurnEnd,
)
from flood_agent.lookup_tables import InvalidLookupTable
from flood_agent.model_choices import NO_MODEL
from flood_agent.notebook import COUNT_KIND, NotebookBusy, PageCell, TablesChoice, UnknownCell, UnknownNotebook
from flood_agent.public_keys import KeyRefused, parse_public_key
from flood_agent.queries import InvalidSort, QueryFailed, QueryRejected
from flood_agent.semantic_layer import SemanticLayer
from flood_agent.semantic_layer_scope import telemetry_table
from flood_agent.show_commands import SHOW_COMMANDS
from flood_agent.sign_in import SignInConfig
from flood_agent.table_replacement import RefreshInProgress
from flood_agent.table_sources import sources_json
from flood_agent.trace import short_model, split_system_prompt

log = logging.getLogger("uvicorn.error")  # the app's terminal log

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
TEMPLATES.env.filters["split_system_prompt"] = split_system_prompt
TEMPLATES.env.filters["short_model"] = short_model
STATIC_DIR = Path(__file__).parent / "static"
KEY_FILE_READ_LIMIT = 1_048_576  # bytes of an uploaded key file that are looked at, a private key in it included


def static_version(name: str) -> int:
    """Changes whenever the static file does, so a browser never reuses a stale cached copy."""
    return (STATIC_DIR / name).stat().st_mtime_ns


TEMPLATES.env.globals["static_version"] = static_version
TEMPLATES.env.globals["show_commands"] = SHOW_COMMANDS


def _sse(event: str, data: str) -> str:
    lines = "".join(f"data: {line}\n" for line in data.split("\n"))
    return f"event: {event}\n{lines}\n"


class DraftForm(BaseModel):
    """What an AI or SQL Cell's form posts, as typed: an AI Cell's prompt, model, Effort, ticked Semantic Layer scope
    boxes and whether the user has changed them by hand; a SQL Cell's query, command and table; either's row cap. Each
    is "" (no box ticked) when not posted."""

    prompt: str = ""
    model: str = ""
    effort: str = ""
    scope: list[str] = []
    scope_manual: str = ""
    max_rows: str = ""
    sql: str = ""
    command: str = ""
    table: str = ""


@dataclass(frozen=True)
class PickerEntry:
    """One clickable prompt in the Fake Mode picker, with the follow-ups listed under it."""

    prompt: str
    fails_on_purpose: bool = False
    follow_ups: list["PickerEntry"] = field(default_factory=list)


@dataclass
class LiveCounter:
    """The number of the LLM call a streaming cell is in, for the live entries."""

    call: int = 0


NOTEBOOK_COUNT_REFRESH = "/api/notebook-displays/{}/refresh"


def live_event_sse(ev, key: str, live: LiveCounter, refreshable_counts: bool = True, notebook: bool = False) -> str | None:
    """The SSE message a streamed event becomes in the live view (text, Displays, steps, flags, scope ticks), for
    Notebook cells; None for the events a caller handles itself (Trace, end).
    `key` names the cell in the ids of its live steps. Count Displays are only refreshable
    (display_id); `notebook` says it is a cell's, which refreshes through the notebook endpoint."""
    if isinstance(ev, TextDelta):
        return _sse("text", f'<span class="md-delta">{escape(ev.text)}</span>')  # markdown.js renders it
    if isinstance(ev, CountEvent):
        return _sse("display", TEMPLATES.get_template("display_count.html").render(
            title=ev.title, value=ev.value, computed_at_ms=ev.computed_at_ms,
            display_id=ev.display_id if refreshable_counts else None,
            refresh_url=NOTEBOOK_COUNT_REFRESH.format(ev.display_id) if notebook and ev.display_id else None).strip())
    if isinstance(ev, DisplayEvent) and ev.kind == "chart":
        html = TEMPLATES.get_template("display_chart.html").render(
            spec_json=json.dumps(ev.spec), **_table_display_urls(ev.result_table)
        ).strip()  # no stray newlines: the reply box keeps whitespace
        return _sse("display", html)
    if isinstance(ev, DisplayEvent):
        html = TEMPLATES.get_template("display_table.html").render(
            **_table_display_urls(ev.result_table), result_table=ev.result_table, columns=ev.columns,
        ).strip()
        return _sse("display", html)
    if isinstance(ev, LlmCallStarted):
        live.call = ev.number
        return _sse("live-step", TEMPLATES.get_template("live_step.html").render(number=ev.number, key=key).strip())
    if isinstance(ev, TraceLive):
        if not live.call:  # before the first LLM call there is no section to put it in; the finished Trace has it
            return None
        entry_html = TEMPLATES.get_template("trace_entry.html").render(e=ev.entry, step=live.call).strip()
        oob = f'<div hx-swap-oob="beforeend:#live-body-{key}-{live.call}">{entry_html}</div>'
        if ev.entry["kind"] == "llm_step":  # the call is over: its summary line gets the figures
            meta = TEMPLATES.get_template("live_meta.html").render(e=ev.entry).strip()
            oob += f'<span hx-swap-oob="innerHTML:#live-meta-{key}-{live.call}">{meta}</span>'
        return _sse("entry", oob)
    if isinstance(ev, ScopeAdded):  # runs in the Cell's Alpine scope once swapped in: it ticks the boxes
        return _sse("scope", f'<span x-init="addedToScope({escape(json.dumps(ev.tables))})"></span>')
    if isinstance(ev, FlagEvent):
        return _sse("flag", TEMPLATES.get_template("flag_note.html").render(flags=ev.items))
    return None


def _table_display_urls(result_table: str) -> dict:
    """The URLs a table Display (display_table.html) loads and saves through."""
    base = f"/api/results/{result_table}"
    return {"rows_url": f"{base}/rows", "psv_url": f"{base}/psv", "options_url": f"{base}/download-options",
            "settings_url": f"{base}/settings"}


NEEDS_KEY = "needs OPENROUTER_API_KEY"


def _signed_in_space(request: Request) -> UserSpace:
    """The signed-in User's parts: the only way a route reaches Notebooks and tables."""
    agent: Agent = request.app.state.agent
    return agent.for_user(request.state.user)


Space = Annotated[UserSpace, Depends(_signed_in_space)]


def create_app(agent: Agent, sign_in_config: SignInConfig, picker: list[PickerEntry] | None = None,
               dev: bool = False) -> FastAPI:
    """Every page and API needs a User of `sign_in_config` to have signed in. The Model dropdown lists the Agent's model choices: the curated models, disabled when they cannot be used
    here (no API key), then "No model" (Fake Mode, always selectable). The `picker` Canned Prompts show on the page only while it is selected.
    `dev` (set by flood-agent-dev only) adds the button and endpoint that shift the Telemetry Database to now."""
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # One long-lived MCP server for the app; a server that can't start fails app startup.
        async with agent:
            yield

    app = FastAPI(title="CANOPY", lifespan=lifespan)
    app.state.agent = agent
    choices = agent.config.choices

    @app.exception_handler(TableExpired)
    def expired_handler(request: Request, exc: TableExpired):
        # Any endpoint reading Result Table rows (rows, PSV, chart rows) gets a clear 410.
        return JSONResponse({"detail": "This result has expired and been deleted. Ask again to regenerate it."}, 410)

    @app.exception_handler(UnknownNotebook)
    def unknown_notebook_handler(request: Request, exc: UnknownNotebook):
        return JSONResponse({"detail": "unknown notebook"}, 404)

    @app.exception_handler(UnknownCell)
    def unknown_cell_handler(request: Request, exc: UnknownCell):
        return JSONResponse({"detail": "unknown cell"}, 404)

    @app.exception_handler(NotebookBusy)
    def notebook_busy_handler(request: Request, exc: NotebookBusy):
        return JSONResponse({"detail": str(exc)}, 409)

    @app.exception_handler(RefreshInProgress)
    def refresh_in_progress_handler(request: Request, exc: RefreshInProgress):
        return JSONResponse({"detail": str(exc)}, 409)

    @app.exception_handler(NotRefreshable)
    @app.exception_handler(RefreshFailed)
    def refresh_failed_handler(request: Request, exc: NotRefreshable | RefreshFailed):
        return JSONResponse({"detail": str(exc)}, 422)

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    def sidebar(space: UserSpace, current_notebook: str | None = None) -> dict:
        return {
            "notebooks": space.notebooks.list_notebooks(), "current_notebook_id": current_notebook,
            "picker": picker or [], "dev": dev,
        }

    models = [{"id": m.id, "label": m.label, "disabled": not choices.can_use(m.id), "efforts": m.efforts,
               "default_effort": m.default_effort} for m in choices.models]
    models.append({"id": NO_MODEL, "label": "No model", "disabled": False, "efforts": [], "default_effort": None})
    default_model = choices.default_model

    def usage(tokens: int | None, model: str | None = None) -> dict:
        """The Context Usage for `model` (the default when None); No model has no window."""
        return context_usage(tokens, choices.window_of(model or default_model))

    def known_model(choice: str) -> str:
        """`choice` if it is in the curated list or NO_MODEL (422 otherwise)."""
        if not choices.is_known(choice):
            raise HTTPException(422, f"unknown model {choice!r}")
        return choice

    def model_choice(raw: str | None) -> str:
        """The model a prompt asked for, checked against the curated list and the API key (422 otherwise)."""
        choice = known_model(raw or default_model)
        if not choices.can_use(choice):
            raise HTTPException(422, f"{choice} {NEEDS_KEY}: set it in .env and restart the app")
        return choice

    def effort_choice(model: str, raw: str | None) -> str | None:
        """The Effort a prompt asked for (None: the model's default), checked against the model's levels (422 otherwise)."""
        if model == NO_MODEL or not raw:
            return None
        spec = choices.spec_of(model)
        assert spec is not None  # model_choice has already vetted it
        if raw not in spec.efforts:
            raise HTTPException(422, f"{spec.label} does not offer reasoning effort {raw!r}")
        return raw

    def display_item(item: dict, expired: set[str]) -> dict:
        """A saved Display with what its template needs: the URLs it loads through, a chart's resolved
        spec, and whether its table has expired."""
        if item["kind"] == COUNT_KIND:
            return item
        extra = {**_table_display_urls(item["result_table"]), "expired": item["result_table"] in expired}
        if item["kind"] == "chart":
            extra["spec_json"] = json.dumps(resolve_chart_data(item["spec"], item["result_table"]))
        return {**item, **extra}

    def model_picker() -> dict:
        return {"models": models, "default_model": default_model, "needs_key": NEEDS_KEY, "no_model": NO_MODEL,
                "canned_items": [{"prompt": c.prompt, "fails": c.fails_on_purpose, "follow": n > 0}
                                 for top in picker or [] for n, c in enumerate([top, *top.follow_ups])]}

    # --- Notebooks -------------------------------------------------------------------------------------

    def settings_label(model: str, effort: str | None, max_rows: int) -> str:
        """The settings chip's text: "Claude Sonnet 5.5 · high · ≤ 1,000 rows"."""
        label = next((m["label"] for m in models if m["id"] == model), model)
        return f"{label} · {effort or 'no effort'} · ≤ {max_rows:,} rows"

    def output_items(space: UserSpace, cell: AiCell | SqlCell, refreshable_counts: bool = True) -> list[dict]:
        """What a Cell's finished (or stopped) Run shows under its prompt: the answer's text and its Displays, in
        order. An AI Cell's Count Displays refresh; a SQL Cell's do not (its Run is its refresh)."""
        transcript = space.notebooks.run_transcript(cell.notebook_id, cell.id)
        shown = {i["result_table"] for i in transcript if i["type"] == "display" and i["result_table"]}
        expired = shown - space.tables.live_among(shown)
        items: list[dict] = []
        for item in transcript:
            if item["type"] == "display":
                if item["kind"] == COUNT_KIND:  # its id is a notebook row: it refreshes through the notebook's endpoint
                    item = {**item, "display_id": item["display_id"] if refreshable_counts else None,
                            "refresh_url": NOTEBOOK_COUNT_REFRESH.format(item["display_id"])}
                items.append(display_item(item, expired))
                continue
            m = item["message"]
            if m["role"] == "assistant" and m.get("content"):
                text = without_stop_note(m["content"])  # the cell says it in its own words
                if text:
                    items.append({"type": "assistant", "text": text})
        return items

    def refreshed_elsewhere(space: UserSpace, run: dict) -> int | None:
        """When a SQL Cell's table was last refreshed (in the Tables dialog, say) after the Run finished, else None."""
        name = (run["result"] or {}).get("table")
        if not name or run["finished_at"] is None:
            return None
        try:
            as_of = space.tables[name].as_of_ms
        except (KeyError, TableExpired):  # dropped or expired
            return None
        return as_of if as_of > run["finished_at"] else None

    def markdown_view(space: UserSpace, cell: MarkdownCell) -> dict:
        """What a Markdown Cell's template needs: its text, its Send to AI tick and its embedded Displays."""
        embedded = cell.draft.displays
        tables = {d["table"] for d in embedded}
        expired = tables - space.tables.live_among(tables)
        displays = [display_item({"kind": d["kind"], "result_table": d["table"], "spec": d.get("spec"), "columns": []},
                                 expired) for d in embedded]
        return {"id": cell.id, "notebook_id": cell.notebook_id, "kind": MARKDOWN,
                "text": cell.draft.text, "send_to_ai": cell.draft.send_to_ai, "displays": displays}

    def runnable_view(cell: AiCell | SqlCell, run: dict | None, starting: bool, stale: bool, model: str, effort: str,
                      **fields) -> dict:
        """What an AI or SQL Cell's template needs whatever its kind: its Draft (`fields`, the kind's own), its chip,
        and its latest Run's number and status."""
        view = {
            "id": cell.id, "notebook_id": cell.notebook_id, "prompt": "", "sql": "", "command": "", "table": "",
            **fields, "model": model, "effort": effort, "max_rows": cell.run_settings.max_rows,
            "running": starting, "streaming": starting, "polling": False, "status": None, "number": None,
            "output": [], "footer": None, "ran": None, "edited": False, "earlier_tables": [],
            "stale": stale,
        }
        view["chip"] = settings_label(model, effort, view["max_rows"])
        if starting or run is None:
            return view
        view["number"], view["status"], view["edited"] = run["number"], run["status"], cell.edited
        if run["status"] == "running":
            view["running"] = view["polling"] = True  # opened mid-run: nothing streams to this page, so it re-fetches
        return view

    def ran_label(layer: SemanticLayer, ran: AiRunSettings) -> str:
        """The settings an AI Cell's Run ran with, as its Trace line says them: the chip's, then the tables ticked for
        its Semantic Layer scope, if any."""
        label = settings_label(ran.model, ran.effort, ran.max_rows)
        ticked = ", ".join(layer.label(t) for t in ran.scope)
        return f"{label} · Semantic layer: {ticked}" if ticked else label

    def ai_view(space: UserSpace, cell: AiCell, run: dict | None, starting: bool, stale: bool,
                inherited: dict[str, int]) -> dict:
        s, layer = cell.run_settings, space.semantic_layer
        view = runnable_view(cell, run, starting, stale, s.model, s.effort or "", kind=AI, prompt=cell.prompt)
        view["scope"] = list(s.scope)
        view["scope_manual"] = cell.draft.scope_manual
        view["inherited"] = inherited
        view["scope_boxes"] = [{"table": t, "label": layer.label(t)} for t in layer.table_names()]
        if starting or run is None or cell.run is None:
            return view
        view["output"] = output_items(space, cell)
        ran = cell.run.settings
        view["ran"] = {"prompt": cell.run.prompt, "model": ran.model, "effort": ran.effort or "",
                       "max_rows": ran.max_rows, "scope": list(ran.scope)}
        if not view["running"]:
            view["earlier_tables"] = [
                {"name": t.name, "settings_url": _table_display_urls(t.name)["settings_url"]}
                for t in space.tables.earlier_tables_of_cell(cell.id, run["id"])]
        trace = run["trace"]
        view["footer"] = {
            "started_at_ms": run["started_at"], "ran_utc": time.strftime("%H:%M UTC", time.gmtime(run["started_at"] / 1000)),
            "settings": ran_label(layer, ran),
            "stopped": run["status"] == "stopped", "failed": run["status"] == "failed", "error": run["error"], "trace": trace,
            "calls": trace["totals"]["llm_steps"] if trace else None,
            "cost": trace["totals"]["cost"] if trace else None,
            "context": usage(run["context_tokens"], ran.model),
        }
        return view

    def sql_view(space: UserSpace, cell: SqlCell, run: dict | None, starting: bool, stale: bool) -> dict:
        d = cell.draft
        view = runnable_view(cell, run, starting, stale, default_model, "", kind=SQL, sql=d.sql,
                             command=d.settings.command, table=d.table)
        if starting or run is None or cell.run is None:
            return view
        view["output"] = output_items(space, cell, refreshable_counts=False)
        view["result"] = run["result"]
        view["ran_utc"] = time.strftime("%H:%M UTC", time.gmtime(run["started_at"] / 1000))
        view["started_at_ms"] = run["started_at"]
        view["refreshed_at_ms"] = refreshed_elsewhere(space, run)
        view["ran"] = {"statement": cell.run.statement, "command": cell.run.settings.command,
                       "max_rows": cell.run.settings.max_rows}
        return view

    def cell_view(space: UserSpace, shown: PageCell, starting: bool = False) -> dict:
        """What the cell template needs. `starting`: its run has been asked for and its stream not yet opened, so it
        shows as running with no output."""
        cell = shown.cell
        if isinstance(cell, MarkdownCell):
            return markdown_view(space, cell)
        if isinstance(cell, AiCell):
            return ai_view(space, cell, shown.run, starting, shown.stale, shown.inherited)
        return sql_view(space, cell, shown.run, starting, shown.stale)

    def cell_html(space: UserSpace, notebook_id: str, cell_id: str, template: str, starting: bool = False,
                  **context) -> str:
        shown = space.notebooks.page_cell(notebook_id, cell_id)
        return TEMPLATES.get_template(template).render(
            cell=cell_view(space, shown, starting), notebook_id=notebook_id, **model_picker(), **context)

    def posted_draft(layer: SemanticLayer, cell: AiCell | SqlCell, form: DraftForm) -> AiDraft | SqlDraft:
        """The typed Draft an AI or SQL Cell's form posted (422 for a model, Effort, row cap, table or command it
        can't have)."""
        max_rows = _parse_max_rows(form.max_rows)
        if isinstance(cell, SqlCell):
            if form.command and form.command not in SHOW_COMMANDS:
                raise HTTPException(422, f"unknown command {form.command!r}")
            return SqlDraft(form.sql, SqlRunSettings(max_rows, form.command), form.table.strip())
        chosen = model_choice(form.model)
        ticked = {name: telemetry_table(name, layer.table_names()) for name in form.scope}
        unknown = [name for name, table in ticked.items() if table is None]
        if unknown:
            raise HTTPException(422, f"unknown table {min(unknown)!r}")
        scope = tuple(table for table in ticked.values() if table is not None)
        settings = AiRunSettings(chosen, effort_choice(chosen, form.effort), max_rows, scope)
        return AiDraft(form.prompt, settings, bool(form.scope_manual))

    def new_notebook(space: UserSpace) -> str:
        notebook_id = space.notebooks.create_notebook()
        space.notebooks.add_cell(notebook_id, AI)
        return notebook_id

    @app.get("/")
    def home(space: Space):
        """The landing page: the notebook with the most recent activity, or a new one if there is none yet."""
        existing = space.notebooks.list_notebooks()
        return RedirectResponse(f"/n/{existing[0]['id'] if existing else new_notebook(space)}", status_code=303)

    @app.post("/notebooks")
    def create_notebook(space: Space):
        """The sidebar's "+": a new "Notebook N" with one empty AI Cell, opened."""
        return RedirectResponse(f"/n/{new_notebook(space)}", status_code=303)

    @app.get("/api/notebooks")
    def search_notebooks(space: Space, q: str = ""):
        """The notebooks (id, title) whose title or cell text contains `q`, most recent activity first."""
        return [{"id": n["id"], "title": n["title"]} for n in space.notebooks.list_notebooks(q)]

    @app.post("/n/{notebook_id}/rename")
    def rename_notebook(space: Space, notebook_id: str, title: str = Form("")):
        try:
            space.notebooks.rename_notebook(notebook_id, title)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return RedirectResponse(f"/n/{notebook_id}", status_code=303)

    @app.get("/n/{notebook_id}/delete-preview")
    def notebook_delete_preview(space: Space, notebook_id: str):
        return space.notebooks.notebook_delete_preview(notebook_id)

    @app.post("/n/{notebook_id}/delete")
    def delete_notebook(space: Space, notebook_id: str, tables: TablesChoice = Form("keep")):
        space.notebooks.delete_notebook(notebook_id, tables)
        return RedirectResponse("/", status_code=303)

    @app.get("/n/{notebook_id}", response_class=HTMLResponse)
    def open_notebook(space: Space, request: Request, notebook_id: str):
        page = space.notebooks.notebook_page(notebook_id)
        return TEMPLATES.TemplateResponse(request, "notebook.html", {
            **sidebar(space, notebook_id), **model_picker(), "notebook_id": notebook_id, "title": page.title,
            "user": request.state.user,
            "cells": [cell_view(space, c) for c in page.cells], "stale_ids": sorted(page.stale_ids),
        })

    @app.get("/n/{notebook_id}/stale")
    def stale_cells(space: Space, notebook_id: str) -> list[str]:
        """The ids of the notebook's stale AI Cells: the page re-reads them after anything that can change one."""
        return space.notebooks.stale_ids(notebook_id)

    @app.get("/n/{notebook_id}/inherited-scope")
    def inherited_scope(space: Space, notebook_id: str) -> dict[str, dict[str, int]]:
        """What each AI Cell inherits of the Semantic Layer scope (table: run number of the Cell that added it): the
        page re-reads it when it re-reads the stale Cells. It saves no Draft."""
        return space.notebooks.inherited_scopes(notebook_id)

    @app.post("/n/{notebook_id}/cells", response_class=HTMLResponse)
    def add_cell(space: Space, notebook_id: str, kind: str = Form(AI), after: str | None = Form(None), at: str = Form(""),
                 sql: str = Form("")):
        """Insert a cell after `after` (or at the end; at the very top with `at=start`); returns it, for the
        page to place. A SQL Cell starts with `sql` as its Draft (Open as SQL Cell)."""
        if kind not in (AI, SQL, MARKDOWN):
            raise HTTPException(422, f"unknown cell kind {kind!r}")
        position = "after" if after else "start" if at == "start" else "end"
        cell_id = space.notebooks.add_cell(notebook_id, kind, position, after or None, sql)
        return cell_html(space, notebook_id, cell_id, "notebook_slot.html")

    @app.post("/n/{notebook_id}/cells/{cell_id}/move", status_code=204)
    def move_cell(space: Space, notebook_id: str, cell_id: str, direction: Literal["up", "down"] = Form(...)):
        space.notebooks.move_cell(notebook_id, cell_id, direction)

    @app.post("/n/{notebook_id}/cells/{cell_id}/copy", response_class=HTMLResponse)
    def copy_cell(space: Space, notebook_id: str, cell_id: str):
        """Copy the cell's Draft into a new cell just below it; returns it, for the page to place."""
        new_id = space.notebooks.copy_cell(notebook_id, cell_id)
        return cell_html(space, notebook_id, new_id, "notebook_slot.html")

    @app.get("/n/{notebook_id}/cells/{cell_id}/copy-to-markdown")
    def copy_to_markdown_preview(space: Space, notebook_id: str, cell_id: str):
        """The `rt_` tables a Copy to Markdown Cell would embed: the user may save (rename) them first."""
        try:
            return {"tables": space.notebooks.markdown_copy_tables(notebook_id, cell_id)}
        except ValueError as e:
            raise HTTPException(422, str(e))

    @app.post("/n/{notebook_id}/cells/{cell_id}/copy-to-markdown", response_class=HTMLResponse)
    def copy_to_markdown(space: Space, notebook_id: str, cell_id: str, save: list[str] = Form([])):
        """Insert a Markdown Cell below the AI Cell with its answer and Displays; each `save` is "rt_name:new_name"
        (that table is renamed, so a Saved Table). Returns the new cell, for the page to place."""
        pairs = {old: new for old, _, new in (item.partition(":") for item in save)}
        try:
            new_id = space.notebooks.copy_to_markdown_cell(notebook_id, cell_id, pairs)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return cell_html(space, notebook_id, new_id, "notebook_slot.html")

    @app.get("/n/{notebook_id}/cells/{cell_id}/delete-preview")
    def cell_delete_preview(space: Space, notebook_id: str, cell_id: str):
        return space.notebooks.cell_delete_preview(notebook_id, cell_id)

    @app.post("/n/{notebook_id}/cells/{cell_id}/delete", status_code=204)
    def delete_cell(space: Space, notebook_id: str, cell_id: str, tables: TablesChoice = Form("keep")):
        space.notebooks.delete_cell(notebook_id, cell_id, tables)

    @app.get("/n/{notebook_id}/cells/{cell_id}", response_class=HTMLResponse)
    def get_cell(space: Space, notebook_id: str, cell_id: str):
        return cell_html(space, notebook_id, cell_id, "notebook_cell.html")

    @app.post("/n/{notebook_id}/cells/{cell_id}/draft", status_code=204)
    def save_posted_draft(space: Space, notebook_id: str, cell_id: str, form: Annotated[DraftForm, Form()]):
        """Remember a cell's edited prompt (or SQL) and settings without running them."""
        cell = space.notebooks.cell(notebook_id, cell_id)
        if isinstance(cell, MarkdownCell):
            raise HTTPException(422, "a Markdown Cell's Draft is saved as Markdown")
        space.notebooks.save_draft(notebook_id, cell_id, posted_draft(space.semantic_layer, cell, form))

    @app.post("/n/{notebook_id}/cells/{cell_id}/scope", response_class=HTMLResponse)
    def auto_tick_scope(space: Space, notebook_id: str, cell_id: str, prompt: str = Form("")):
        """While an AI Cell's prompt is edited: save it, tick the Semantic Layer scope boxes it calls for, and return
        the boxes. 409, saving nothing, while the Cell runs."""
        try:
            space.notebooks.auto_tick(notebook_id, cell_id, prompt)
        except ValueError as e:
            raise HTTPException(422, str(e))
        return cell_html(space, notebook_id, cell_id, "scope_row.html", scope_answer=True)

    @app.post("/n/{notebook_id}/cells/{cell_id}/markdown", status_code=204)
    def save_markdown(space: Space, notebook_id: str, cell_id: str, text: str = Form(""), send_to_ai: str = Form("")):
        """Remember a Markdown Cell's text and its Send to AI tick (a missing tick is unticked)."""
        cell = space.notebooks.cell(notebook_id, cell_id)
        if not isinstance(cell, MarkdownCell):
            raise HTTPException(422, "not a Markdown Cell")
        space.notebooks.save_draft(notebook_id, cell_id, replace(cell.draft, text=text, send_to_ai=bool(send_to_ai)))

    @app.post("/n/{notebook_id}/cells/{cell_id}/earlier-tables/delete", response_class=HTMLResponse)
    def delete_earlier_tables(space: Space, notebook_id: str, cell_id: str):
        """Drop the `rt_` tables of the cell's earlier Runs (never Saved Tables); returns the cell. 409 while it runs."""
        space.notebooks.delete_earlier_tables(notebook_id, cell_id)
        return cell_html(space, notebook_id, cell_id, "notebook_cell.html")

    @app.post("/n/{notebook_id}/cells/{cell_id}/run", response_class=HTMLResponse)
    def run_cell(space: Space, notebook_id: str, cell_id: str, form: Annotated[DraftForm, Form()]):
        """Save the cell's prompt (or SQL) and settings as its Draft and return the cell, running; its stream starts the
        Run. 422 with the reason if the Draft cannot be Run (it stays saved)."""
        cell = space.notebooks.cell(notebook_id, cell_id)
        if isinstance(cell, MarkdownCell):
            raise HTTPException(422, "only AI and SQL Cells run")
        draft = posted_draft(space.semantic_layer, cell, form)
        space.notebooks.save_draft(notebook_id, cell_id, draft)
        reason = replace(cell, draft=draft).cannot_run()
        if reason is not None:
            raise HTTPException(422, reason)
        if space.notebooks.running_cell(notebook_id):  # early: the claim when the stream opens is what counts
            raise HTTPException(409, "A cell in this notebook is already running")
        return cell_html(space, notebook_id, cell_id, "notebook_cell.html", starting=True)

    @app.get("/n/{notebook_id}/cells/{cell_id}/stream")
    async def stream_cell(space: Space, notebook_id: str, cell_id: str):
        space.notebooks.cell(notebook_id, cell_id)  # 404 now: once it streams, an error can only be told in the stream

        async def events():
            live = LiveCounter()
            try:
                async with aclosing(cast(AsyncGenerator, space.notebooks.run_cell(notebook_id, cell_id))) as run:
                    async for ev in run:
                        sse = live_event_sse(ev, cell_id, live, notebook=True)  # a SQL Cell's event has no display_id
                        if sse is not None:
                            yield sse
                        elif isinstance(ev, TurnEnd):
                            break
            except NotebookBusy:
                yield _sse("text", '<span class="md-delta">A cell in this notebook is already running.</span>')
            except CannotRun as e:  # its Draft changed after the Run route accepted it
                yield _sse("text", f'<span class="md-delta">{escape(str(e))}</span>')
            except Exception as e:  # keep the stream well-formed for the browser
                yield _sse("text", f'<span class="md-delta">{escape(f" [error: {type(e).__name__}]")}</span>')
            yield _sse("end", "done")

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.post("/n/{notebook_id}/cells/{cell_id}/stop", status_code=204)
    async def stop_cell(space: Space, notebook_id: str, cell_id: str):  # async: it touches the event loop's tasks
        """Stop a running cell now; its stream still ends. Does nothing if it already ended."""
        space.notebooks.stop_cell(notebook_id, cell_id)

    # --- Settings --------------------------------------------------------------------------------------

    def settings_page(request: Request, space: UserSpace, error: str = ""):
        return TEMPLATES.TemplateResponse(
            request, "settings.html", {"user": request.state.user, "key": space.public_keys.get(), "error": error},
            422 if error else 200)

    @app.get("/settings", response_class=HTMLResponse)
    def open_settings(space: Space, request: Request):
        return settings_page(request, space)

    @app.post("/settings/public-key")
    def save_public_key(space: Space, request: Request, key: str = Form(""), file: UploadFile | None = File(None)):
        """Keep the one key pasted or uploaded, in place of any on file; the page again, with why not, otherwise."""
        if file is not None:
            key += "\n" + file.file.read(KEY_FILE_READ_LIMIT).decode("utf-8-sig", errors="replace")
        try:
            space.public_keys.save(parse_public_key(key))
        except KeyRefused as e:
            return settings_page(request, space, str(e))
        return RedirectResponse("/settings", status_code=303)

    @app.post("/settings/public-key/remove")
    def remove_public_key(space: Space):
        space.public_keys.remove()
        return RedirectResponse("/settings", status_code=303)

    if dev:
        @app.post("/api/dev/shift-timestamps")
        def shift_timestamps():
            """Move the Telemetry Database's timestamps so its latest record is the current time."""
            delta = dev_tools.shift_to_now(agent.config.telemetry_db, agent.semantic_layer, agent.config.clock())
            return {"delta_ms": delta}

    @app.post("/api/lookup-tables")
    def add_lookup_table(space: Space, name: str = Form(""), rows: str = Form(""), overwrite: str = Form("")):
        """Create a Lookup Table from pasted rows. Plain HTTP, never an MCP tool."""
        try:
            return space.tables.add_lookup(name, rows, overwrite=bool(overwrite))
        except InvalidLookupTable as e:
            raise HTTPException(422, str(e))

    @app.post("/api/lookup-tables/reformat")
    def reformat_lookup_rows(rows: str = Form(""), sep: str = Form("comma")):
        """Edited rows re-shown in another separator, for the edit dialog. 422 if they do not parse."""
        try:
            return {"text": lookup_tables.format_rows(lookup_tables.parse_rows(rows), sep)}
        except InvalidLookupTable as e:
            raise HTTPException(422, str(e))

    @app.get("/api/lookup-tables/{name}")
    def lookup_table_text(space: Space, name: str, sep: str = "comma"):
        """A Lookup Table's rows as text, for the edit dialog. Plain HTTP, never an MCP tool."""
        try:
            return space.tables.lookup_text(name, sep)
        except InvalidLookupTable as e:
            raise HTTPException(422, str(e))
        except KeyError:
            raise HTTPException(404, "unknown lookup table")

    @app.put("/api/lookup-tables/{name}")
    def update_lookup_table(space: Space, name: str, rows: str = Form("")):
        """Save edited rows over a Lookup Table. Plain HTTP, never an MCP tool."""
        try:
            return space.tables.replace_lookup(name, rows)
        except InvalidLookupTable as e:
            raise HTTPException(422, str(e))
        except KeyError:
            raise HTTPException(404, "unknown lookup table")

    @app.delete("/api/tables/{name}", status_code=204)
    def delete_table(space: Space, name: str):
        """Delete a Lookup, Saved or Result Table from the Tables dialog. Plain HTTP, never an MCP tool."""
        try:
            space.tables.delete(name)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except KeyError:
            raise HTTPException(404, "unknown table")

    @app.get("/api/tables/{name}/display", response_class=HTMLResponse)
    def table_display(space: Space, name: str):
        """A Saved or Result Table as the chat's table Display, for the Tables dialog's viewer.
        404 for any other table (Telemetry, Lookup, unknown); 410 once it has expired."""
        try:
            space.tables[name]
        except KeyError:
            raise HTTPException(404, "not a Saved or Result Table")
        return TEMPLATES.get_template("display_table.html").render(**_table_display_urls(name), result_table=name)

    @app.get("/api/tables")
    def list_tables(space: Space):
        """Names of the tables the user can query, for the Tables dialog. Plain HTTP, never an MCP tool."""
        return space.tables.listing()

    @app.get("/api/tables/{name}/columns")
    def table_columns(space: Space, name: str):
        """A readable table's column names and types, for a SQL Cell's click-to-insert list. Never rows, never
        an MCP tool. 404 for a table the user may not query."""
        kind = space.tables.kind_of(name)
        if kind is None:
            raise HTTPException(404, "unknown table")
        columns = space.queries.table_columns(space.tables.canonical(name), kind == "telemetry")
        if columns is None:
            raise HTTPException(404, "unknown table")
        return {"name": space.tables.canonical(name), "kind": kind, "columns": columns}

    @app.get("/api/results/{result_table}/rows")
    def rows(
        space: Space, result_table: str,
        page: int = Query(1, ge=1),
        page_size: int = Query(20, ge=1, le=500),
        sort: str | None = None,
        dir: Literal["asc", "desc"] = "asc",
    ):
        try:
            return space.fetch_rows(
                result_table, page=page, page_size=page_size, sort=sort, descending=dir == "desc"
            )
        except KeyError:
            raise HTTPException(404, "unknown result table")
        except InvalidSort:
            raise HTTPException(400, "unknown sort column")

    @app.get("/api/results/{result_table}/settings")
    def get_result_table_settings(space: Space, result_table: str):
        """A live Result Table's name, Retention in days and time left in ms (for a Display's name header)."""
        try:
            return space.tables[result_table].to_json()
        except KeyError:
            raise HTTPException(404, "unknown result table")

    @app.post("/api/results/{result_table}/refresh")
    def refresh_result_table(space: Space, result_table: str):
        """Refresh a Result or Saved Table: run its stored query again and replace it under the same name.
        Plain HTTP, never an MCP tool; the LLM is not involved. 404 unknown, 410 expired, 409 already
        refreshing, 422 not refreshable or the query failed (the table is then unchanged). Returns the
        refreshed table's metadata."""
        try:
            table = space.refresh_table(result_table)
        except KeyError:
            raise HTTPException(404, "unknown result table")
        info = space.queries.describe(table.name) or {}
        return {**table.to_json(), **info, "truncated_to": table.truncated_to}

    @app.post("/api/explain")
    def explain(space: Space, sql: str = Form("")):
        """The Query Plan of a Generated SQL from a Trace, for the user only: no LLM, nothing stored.
        It may read any live table. 422 with a plain, value-free reason (rejected SQL, a database error)."""
        try:
            plan = space.queries.explain(sql)
        except (QueryRejected, QueryFailed) as e:
            raise HTTPException(422, str(e))
        return {"plan": plan}

    @app.post("/api/notebook-displays/{display_id}/refresh")
    def refresh_notebook_count_display(space: Space, display_id: int):
        """Refresh an AI Cell's Count Display: run its stored count query again and overwrite the number and "as of"
        time. Plain HTTP, never an MCP tool; the LLM is not involved. 404 unknown, 409 already refreshing, 422 the
        query failed (the old number is then kept). Never a Run: the cell's Run and what cells below are sent are untouched."""
        try:
            return space.refresh_count(display_id)
        except KeyError:
            raise HTTPException(404, "unknown Count Display")

    @app.post("/api/results/{result_table}/settings")
    def result_table_settings(
        space: Space, result_table: str, name: str | None = Form(None), retention_days: str | None = Form(None)
    ):
        """Rename a Result Table and/or set how long it is kept (days from its creation)."""
        if name is not None:
            name = name.strip()
        days = None if retention_days is None else _parse_retention_days(retention_days)
        try:
            return space.tables.update(result_table, name, days).to_json()
        except KeyError:
            raise HTTPException(404, "unknown result table")
        except ValueError as e:
            raise HTTPException(422, str(e))

    @app.get("/api/results/{result_table}/download-options")
    def download_options(space: Space, result_table: str):
        """Whether the table is restricted, the Telemetry tables that make it so with their Restricted Columns,
        whether its origin is unknown, and the User's Public Key, for the Display's download dialog."""
        try:
            restriction = space.tables.restriction(space.tables[result_table])
        except KeyError:
            raise HTTPException(404, "unknown result table")
        key = space.public_keys.get()
        return {"restricted": restriction.restricted,
                "sources": [{"table": table, "restricted_columns": list(columns)}
                            for table, columns in restriction.restricting_sources],
                "unknown_origin": restriction.unknown_origin,
                "public_key": None if key is None else {"type": key.type, "fingerprint": key.fingerprint}}

    @app.get("/api/results/{result_table}/psv")
    def psv_download(request: Request, space: Space, result_table: str, mode: Mode = "plain"):
        """The whole table as a PSV file, in `mode`. 403 with the reason if it may not be had that way, 409 for an
        encrypted one with no Public Key on file."""
        try:
            download = space.download(result_table, mode)
        except KeyError:
            raise HTTPException(404, "unknown result table")
        except DownloadRefused as e:
            raise HTTPException(403, str(e))
        except NoPublicKey as e:
            raise HTTPException(409, str(e))
        allowed = download.allowed
        if allowed.key and allowed.restriction.restricted:  # who took what from a Restricted Table
            log.info("download: user=%s table=%s sources=%s key=%s", request.state.user, allowed.table.name,
                     sources_json(allowed.table.sources) or "unknown", allowed.key.fingerprint)
        return StreamingResponse(
            download.chunks,
            media_type=download.media_type,
            headers={"Content-Disposition": f'attachment; filename="{download.filename}"'},
        )

    @app.get("/api/results/{result_table}/chart-rows")
    def chart_rows(space: Space, result_table: str):
        """Internal data path for charts (row objects, chart cap). Never an MCP tool."""
        try:
            return space.fetch_chart_rows(result_table)
        except KeyError:
            raise HTTPException(404, "unknown result table")

    sign_in.install(app, sign_in_config, agent.config.clock, TEMPLATES)
    return app


def _parse_max_rows(raw: str) -> int:
    """The "Max result rows" choice (the only source of the row cap): a positive integer."""
    raw = raw.strip().replace(",", "")
    if not raw.isascii() or not raw.isdigit() or int(raw) < 1:
        raise HTTPException(422, "Max result rows must be a whole number of at least 1")
    return int(raw)


def _parse_retention_days(raw: str) -> float:
    """The posted number of days; the Catalog's Retention policy decides whether it is in range."""
    try:
        return float(raw)
    except ValueError:
        raise HTTPException(422, "retention must be a number of days")
