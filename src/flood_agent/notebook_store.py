"""Notebook storage, in the app database beside the table registry. A Cell has at most one Run, its latest: starting
a new Run replaces the old one (its messages, Displays and Trace) under a new id. A Run's Result Tables are the
Catalog's, recorded against the `CellRun` that made them."""

import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Sequence, get_args

from flood_agent.app_database import AppDatabase
from flood_agent.cell_kinds import AI, MARKDOWN

COUNT_KIND = "count"  # the kind of a Count Display, among table and chart Displays

RunStatus = Literal["ok", "failed", "stopped"]
"""How a Run ended."""

StoredRunStatus = RunStatus | Literal["running"]
"""A Run's status as stored: how it ended, or running while it runs."""


def rename_data_source(node: Any, old: str, new: str) -> Any:
    """A saved Chart Spec with every {"name": old} data reference pointing at `new`."""
    if isinstance(node, dict):
        if node == {"name": old}:
            return {"name": new}
        return {k: rename_data_source(v, old, new) for k, v in node.items()}
    if isinstance(node, list):
        return [rename_data_source(i, old, new) for i in node]
    return node


DEFAULT_MAX_ROWS = 1000

StepItem = tuple[dict, list[tuple]]
"""A message, with the Displays (kind, table, definition) shown after it."""


@dataclass(frozen=True)
class SqlRunOutput:
    row_count: int | None = None  # None: the Run made no rows (a count, say)
    raw_error: str | None = None  # for the user only: never sent to AI Cells below
    show_output: dict | None = None  # a SHOW or DESCRIBE's {columns, rows}


def _now() -> int:
    return int(time.time() * 1000)


class NotebookStore:
    def __init__(self, path: Path, clock: Callable[[], int] = _now):
        self._now = clock
        self._connect = AppDatabase(path).connect

    def create_notebook(self, title: str | None = None) -> str:
        """`title` defaults to "Notebook N", N being one more than the highest number in use."""
        notebook_id, now = uuid.uuid4().hex, self._now()
        with closing(self._connect()) as con, con:
            if title is None:
                used = [int(m[1]) for (t,) in con.execute("SELECT title FROM notebooks")
                        if (m := re.fullmatch(r"Notebook (\d+)", t))]
                title = f"Notebook {max(used, default=0) + 1}"
            con.execute("INSERT INTO notebooks(id, title, created_at, last_activity_at) VALUES (?,?,?,?)",
                        (notebook_id, title, now, now))
        return notebook_id

    def exists(self, notebook_id: str) -> bool:
        with closing(self._connect()) as con:
            return con.execute("SELECT 1 FROM notebooks WHERE id=?", (notebook_id,)).fetchone() is not None

    def title_of(self, notebook_id: str) -> str:
        with closing(self._connect()) as con:
            row = con.execute("SELECT title FROM notebooks WHERE id=?", (notebook_id,)).fetchone()
        if row is None:
            raise KeyError(notebook_id)
        return row[0]

    def list_notebooks(self, query: str = "") -> list[dict]:
        """The notebooks, most recent activity first. A non-blank `query` keeps those whose title or any cell's
        Draft text (prompt, SQL, Markdown) contains it, ignoring case; answers and tables are never searched."""
        with closing(self._connect()) as con:
            notebooks = [dict(r) for r in con.execute(
                "SELECT id, title, created_at, last_activity_at FROM notebooks "
                "ORDER BY last_activity_at DESC, created_at DESC")]
            needle = query.strip().casefold()
            if not needle:
                return notebooks
            texts: dict[str, list[str]] = {}
            for row in con.execute("SELECT notebook_id, draft FROM cells"):
                draft = json.loads(row["draft"])
                texts.setdefault(row["notebook_id"], []).extend(
                    str(draft.get(k) or "") for k in ("prompt", "sql", "text"))
        return [n for n in notebooks
                if any(needle in t.casefold() for t in [n["title"], *texts.get(n["id"], [])])]

    def rename_notebook(self, notebook_id: str, title: str) -> None:
        """Retitle a notebook (a rename is not activity: the list order stays). KeyError if unknown."""
        with closing(self._connect()) as con, con:
            if con.execute("UPDATE notebooks SET title=? WHERE id=?", (title, notebook_id)).rowcount == 0:
                raise KeyError(notebook_id)

    def delete_notebook(self, notebook_id: str) -> None:
        """Remove a notebook with its cells, Runs, messages and Displays. (Its tables are the Catalog's: see
        `Notebooks.delete_notebook`.) KeyError if unknown."""
        with closing(self._connect()) as con, con:
            if con.execute("DELETE FROM notebooks WHERE id=?", (notebook_id,)).rowcount == 0:
                raise KeyError(notebook_id)

    def add_ai_cell(self, notebook_id: str, draft: dict, after: str | None = None, before: str | None = None) -> str:
        return self.add_cell(notebook_id, AI, draft, after, before)

    def add_cell(self, notebook_id: str, kind: str, draft: dict, after: str | None = None,
                 before: str | None = None) -> str:
        """Insert a cell of this kind with this Draft after cell `after`, before cell `before`, or at the end.
        KeyError if the notebook (or `after`/`before` in it) is unknown."""
        cell_id = uuid.uuid4().hex
        with closing(self._connect()) as con, con:
            if con.execute("SELECT 1 FROM notebooks WHERE id=?", (notebook_id,)).fetchone() is None:
                raise KeyError(notebook_id)
            if before is not None:
                row = con.execute("SELECT position FROM cells WHERE id=? AND notebook_id=?",
                                  (before, notebook_id)).fetchone()
                if row is None:
                    raise KeyError(before)
                position = row[0]
                con.execute("UPDATE cells SET position=position+1 WHERE notebook_id=? AND position>=?",
                            (notebook_id, position))
            elif after is None:
                position = con.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM cells WHERE notebook_id=?",
                                       (notebook_id,)).fetchone()[0]
            else:
                row = con.execute("SELECT position FROM cells WHERE id=? AND notebook_id=?",
                                  (after, notebook_id)).fetchone()
                if row is None:
                    raise KeyError(after)
                position = row[0] + 1
                con.execute("UPDATE cells SET position=position+1 WHERE notebook_id=? AND position>=?",
                            (notebook_id, position))
            con.execute("INSERT INTO cells(id, notebook_id, position, kind, draft) VALUES (?,?,?,?,?)",
                        (cell_id, notebook_id, position, kind, json.dumps(draft)))
            self._touch(con, notebook_id)
        return cell_id

    def move_cell(self, cell_id: str, direction: str) -> None:
        """Swap the cell with its neighbour above ("up") or below ("down"); at either end, nothing changes."""
        with closing(self._connect()) as con, con:
            row = con.execute("SELECT notebook_id, position FROM cells WHERE id=?", (cell_id,)).fetchone()
            if row is None:
                raise KeyError(cell_id)
            op, order = ("<", "DESC") if direction == "up" else (">", "ASC")
            other = con.execute(
                f"SELECT id, position FROM cells WHERE notebook_id=? AND position {op} ? ORDER BY position {order} LIMIT 1",
                (row["notebook_id"], row["position"])).fetchone()
            if other is None:
                return
            con.execute("UPDATE cells SET position=? WHERE id=?", (other["position"], cell_id))
            con.execute("UPDATE cells SET position=? WHERE id=?", (row["position"], other["id"]))
            self._touch(con, row["notebook_id"])

    def delete_cell(self, cell_id: str) -> None:
        """Remove a cell with its Run, messages and Displays. (Its tables are the Catalog's: see `Notebooks.delete_cell`.)"""
        with closing(self._connect()) as con, con:
            row = con.execute("SELECT notebook_id FROM cells WHERE id=?", (cell_id,)).fetchone()
            if row is None:
                raise KeyError(cell_id)
            con.execute("DELETE FROM cells WHERE id=?", (cell_id,))
            self._touch(con, row["notebook_id"])

    def replace_draft(self, cell_id: str, kind: str, draft: dict) -> None:
        """Replace a cell's stored Draft with `draft`, a Draft of a `kind` Cell (see `cell.save_draft`, which saves a
        typed one). The latest Run is untouched. KeyError if unknown, ValueError if the cell is of another kind."""
        with closing(self._connect()) as con, con:
            row = con.execute("SELECT notebook_id, kind FROM cells WHERE id=?", (cell_id,)).fetchone()
            if row is None:
                raise KeyError(cell_id)
            if row["kind"] != kind:
                raise ValueError(f"a {kind} Cell's Draft is not the Draft of a {row['kind']} Cell")
            con.execute("UPDATE cells SET draft=? WHERE id=?", (json.dumps(draft), cell_id))
            self._touch(con, row["notebook_id"])

    def _touch(self, con: sqlite3.Connection, notebook_id: str) -> None:
        con.execute("UPDATE notebooks SET last_activity_at=? WHERE id=?", (self._now(), notebook_id))

    def cell(self, cell_id: str) -> dict:
        """A cell: {id, notebook_id, kind, draft, run}; KeyError if unknown."""
        with closing(self._connect()) as con:
            row = con.execute("SELECT * FROM cells WHERE id=?", (cell_id,)).fetchone()
            if row is None:
                raise KeyError(cell_id)
            return self._cell(con, row)

    def cells(self, notebook_id: str) -> list[dict]:
        """The notebook's cells in order, each with its Draft and its latest Run (None if it has not run)."""
        with closing(self._connect()) as con:
            return [self._cell(con, r) for r in con.execute(
                "SELECT * FROM cells WHERE notebook_id=? ORDER BY position", (notebook_id,))]

    def _cell(self, con: sqlite3.Connection, row: sqlite3.Row) -> dict:
        run = con.execute("SELECT * FROM runs WHERE cell_id=?", (row["id"],)).fetchone()
        return {"id": row["id"], "notebook_id": row["notebook_id"], "kind": row["kind"],
                "draft": json.loads(row["draft"]), "run": self._run(con, run) if run else None}

    @staticmethod
    def _run(con: sqlite3.Connection, run: sqlite3.Row) -> dict:
        messages = [json.loads(r[0]) for r in con.execute(
            "SELECT body FROM run_messages WHERE run_id=? ORDER BY id", (run["id"],))]
        return {
            "id": run["id"], "status": run["status"], "prompt": run["prompt"],
            "settings": json.loads(run["settings"]), "context_fingerprint": run["context_fingerprint"],
            "number": run["number"], "started_at": run["started_at"], "finished_at": run["finished_at"],
            "messages": messages, "added_tables": json.loads(run["added_tables"]),
            "error": run["error"], "row_count": run["row_count"], "raw_error": run["raw_error"],
            "show_output": json.loads(run["show_output"]) if run["show_output"] else None,
            "elapsed_ms": run["elapsed_ms"],
            "trace": json.loads(run["trace"]) if run["trace"] else None,
        }

    def start_run(self, cell_id: str, prompt: str, settings: dict, fingerprint: str | None) -> str:
        """Replace the cell's latest Run with a new, running one; returns its id. `fingerprint` is of the context it is
        sent: None for a SQL Cell."""
        run_id, now = uuid.uuid4().hex, self._now()
        with closing(self._connect()) as con, con:
            notebook_id = con.execute("SELECT notebook_id FROM cells WHERE id=?", (cell_id,)).fetchone()[0]
            number = con.execute(  # the notebook's run counter: the highest number in use, plus one
                "SELECT COALESCE(MAX(r.number), 0) + 1 FROM runs r JOIN cells c ON c.id = r.cell_id"
                " WHERE c.notebook_id=?", (notebook_id,)).fetchone()[0]
            con.execute("DELETE FROM runs WHERE cell_id=?", (cell_id,))
            con.execute(
                "INSERT INTO runs(id, cell_id, status, prompt, settings, context_fingerprint, started_at, number)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (run_id, cell_id, "running", prompt, json.dumps(settings), fingerprint, now, number))
            self._touch(con, notebook_id)
        return run_id

    def last_settings(self, kind: str = AI) -> dict | None:
        """The settings of the most recently started Run of a cell of this kind in any notebook, or None."""
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT r.settings FROM runs r JOIN cells c ON c.id = r.cell_id WHERE c.kind=?"
                " ORDER BY r.started_at DESC, r.rowid DESC LIMIT 1", (kind,)).fetchone()
        return json.loads(row[0]) if row else None

    def finish_run(self, run_id: str, status: RunStatus, error: str | None = None, trace: dict | None = None) -> None:
        """End a Run as ok, failed or stopped, with its Trace if it has one. A failed Run needs its value-free reason
        (what AI Cells below are told); no other status may have one."""
        with closing(self._connect()) as con, con:
            if trace is not None:
                con.execute("UPDATE runs SET trace=? WHERE id=?", (json.dumps(trace).encode("utf-8"), run_id))
            self._finish(con, run_id, status, error)

    def finish_sql_run(
        self, run_id: str, item: StepItem, output: SqlRunOutput, elapsed_ms: int, status: RunStatus, error: str | None,
    ) -> None:
        """End a SQL Cell's Run whose query came back (see `finish_run`) and save what it made, all or nothing."""
        show_output = None if output.show_output is None else json.dumps(output.show_output)
        with closing(self._connect()) as con, con:
            self._add_items(con, run_id, [item])
            con.execute("UPDATE runs SET row_count=?, raw_error=?, show_output=?, elapsed_ms=? WHERE id=?",
                        (output.row_count, output.raw_error, show_output, elapsed_ms, run_id))
            self._finish(con, run_id, status, error)

    def _finish(self, con: sqlite3.Connection, run_id: str, status: RunStatus, error: str | None) -> None:
        if status not in get_args(RunStatus):
            raise ValueError(f"a Run cannot finish as {status!r}")
        if (status == "failed") != (error is not None):
            raise ValueError("a failed Run needs an error, and only a failed Run may have one")
        con.execute("UPDATE runs SET status=?, error=?, finished_at=? WHERE id=?", (status, error, self._now(), run_id))

    def running_runs(self) -> list[str]:
        """The ids of every Run still marked running, in any notebook."""
        with closing(self._connect()) as con:
            return [r[0] for r in con.execute("SELECT id FROM runs WHERE status='running'")]

    def status_of(self, run_id: str) -> StoredRunStatus | None:
        with closing(self._connect()) as con:
            row = con.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
        return row[0] if row else None

    def add_message(self, run_id: str, message: dict, adds: Sequence[str] = ()) -> int:
        """Append a message to a Run. `adds`: the Telemetry tables this message brings into the conversation (a
        Semantic Layer addition), appended to the Run's `added_tables` in the same transaction, so that what Cells
        below inherit cannot disagree with the history they are sent."""
        with closing(self._connect()) as con, con:
            if adds:
                self._record_added(con, run_id, adds)
            return con.execute("INSERT INTO run_messages(run_id, body) VALUES (?,?)",
                               (run_id, json.dumps(message))).lastrowid or 0

    @staticmethod
    def _record_added(con: sqlite3.Connection, run_id: str, tables: Sequence[str]) -> None:
        (added,) = con.execute("SELECT added_tables FROM runs WHERE id=?", (run_id,)).fetchone()
        con.execute("UPDATE runs SET added_tables=? WHERE id=?", (json.dumps([*json.loads(added), *tables]), run_id))

    def add_step(
        self, run_id: str, items: list[StepItem], adds: Sequence[str] = (),
        settings: dict | None = None, draft: dict | None = None,
    ) -> tuple[list[int], list[list[int]]]:
        """Persist one LLM step atomically (messages and Displays together).

        `adds`: the Telemetry tables the step's results bring into the conversation (add_to_scope), appended to the
        Run's `added_tables`. `settings` and `draft`, when given, replace the settings the Run recorded and its Cell's
        Draft, in the same transaction."""
        with closing(self._connect()) as con, con:
            if adds:
                self._record_added(con, run_id, adds)
            if settings is not None:
                con.execute("UPDATE runs SET settings=? WHERE id=?", (json.dumps(settings), run_id))
            if draft is not None:
                con.execute("UPDATE cells SET draft=? WHERE id=(SELECT cell_id FROM runs WHERE id=?)",
                            (json.dumps(draft), run_id))
            return self._add_items(con, run_id, items)

    @staticmethod
    def _add_items(con: sqlite3.Connection, run_id: str, items: list[StepItem]) -> tuple[list[int], list[list[int]]]:
        ids: list[int] = []
        display_ids: list[list[int]] = []
        for message, displays in items:
            mid = con.execute("INSERT INTO run_messages(run_id, body) VALUES (?,?)",
                              (run_id, json.dumps(message))).lastrowid or 0
            ids.append(mid)
            display_ids.append([])
            for kind, table, definition in displays:
                cur = con.execute("INSERT INTO run_displays(message_id, kind, result_table, definition) VALUES (?,?,?,?)",
                                  (mid, kind, table, json.dumps(definition)))
                display_ids[-1].append(int(cur.lastrowid or 0))
        return ids, display_ids

    def transcript(self, run_id: str) -> list[dict]:
        """A Run's messages interleaved with its Displays, in order (no Trace):
        {"type": "message", "message"} and {"type": "display", "display_id", "kind", "result_table", **definition}."""
        displays = self.displays(run_id)
        with closing(self._connect()) as con:
            rows = con.execute("SELECT id, body FROM run_messages WHERE run_id=? ORDER BY id", (run_id,)).fetchall()
        out: list[dict] = []
        for row in rows:
            out.append({"type": "message", "message": json.loads(row["body"])})
            out += [{"type": "display", "display_id": d["id"],
                     **{k: v for k, v in d.items() if k not in ("id", "message_id")}}
                    for d in displays if d["message_id"] == row["id"]]
        return out

    def count_display(self, display_id: int) -> dict | None:
        """A Run's Count Display definition ({title, value, sql, computed_at_ms}), or None if there is none with that id."""
        with closing(self._connect()) as con:
            row = con.execute("SELECT definition FROM run_displays WHERE id=? AND kind=?", (display_id, COUNT_KIND)).fetchone()
        return json.loads(row[0]) if row else None

    def update_count(self, display_id: int, value: int, computed_at_ms: int) -> None:
        """Overwrite a Count Display's number and "as of" time (a Refresh): nothing of its Run changes, and the
        Run's saved message, which cells below are sent, stays as it was. KeyError if it no longer exists."""
        with closing(self._connect()) as con, con:
            row = con.execute("SELECT definition FROM run_displays WHERE id=? AND kind=?", (display_id, COUNT_KIND)).fetchone()
            if row is None:
                raise KeyError(display_id)
            definition = {**json.loads(row[0]), "value": value, "computed_at_ms": computed_at_ms}
            con.execute("UPDATE run_displays SET definition=? WHERE id=?", (json.dumps(definition), display_id))

    def follow_rename(self, con: sqlite3.Connection, old: str, new: str) -> None:
        """The Catalog's rename hook: point every Run Display and every Markdown Cell's embedded Display (and
        their Chart Spec data references) at `new`, on the Catalog's connection so it commits or rolls back with
        the registry rename."""
        for row in con.execute("SELECT id, definition FROM run_displays WHERE result_table=?", (old,)).fetchall():
            definition = json.dumps(rename_data_source(json.loads(row[1]), old, new))
            con.execute("UPDATE run_displays SET result_table=?, definition=? WHERE id=?", (new, definition, row[0]))
        for row in con.execute("SELECT id, draft FROM cells WHERE kind=? AND draft LIKE ?",
                               (MARKDOWN, f"%{old}%")).fetchall():
            draft = json.loads(row[1])
            displays = rename_data_source(draft.get("displays") or [], old, new)
            for d in displays:
                if d.get("table") == old:
                    d["table"] = new
            if displays != (draft.get("displays") or []):
                con.execute("UPDATE cells SET draft=? WHERE id=?", (json.dumps({**draft, "displays": displays}), row[0]))

    def displays(self, run_id: str) -> list[dict]:
        """The Display definitions of a Run: {id, message_id, kind, result_table, **definition}."""
        with closing(self._connect()) as con:
            return [{"id": r["id"], "message_id": r["message_id"], "kind": r["kind"],
                     "result_table": r["result_table"], **json.loads(r["definition"])}
                    for r in con.execute(
                        "SELECT d.* FROM run_displays d JOIN run_messages m ON m.id = d.message_id"
                        " WHERE m.run_id=? ORDER BY d.id", (run_id,))]
