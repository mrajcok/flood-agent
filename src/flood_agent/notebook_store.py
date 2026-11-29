"""Notebook storage: Notebooks, their ordered Cells (kind + Draft) and each Cell's latest Run.

Lives in the app database beside the table registry. A Cell has at most one Run, its latest: starting a new
Run replaces the old one (its messages, Displays and Trace) under a new id. AI and Markdown Cells exist so far (a Markdown Cell never has a Run).
A Run's Result Tables are the Catalog's, recorded against the `CellRun(cell_id, run_id)` that made them.
"""

import json
import re
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence, get_args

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


SCHEMA = """
CREATE TABLE IF NOT EXISTS notebooks (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  last_activity_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS cells (
  id TEXT PRIMARY KEY,
  notebook_id TEXT NOT NULL REFERENCES notebooks(id),
  position INTEGER NOT NULL,
  kind TEXT NOT NULL,
  draft TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS cells_notebook ON cells(notebook_id, position);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY,
  cell_id TEXT NOT NULL UNIQUE REFERENCES cells(id),
  status TEXT NOT NULL,
  prompt TEXT NOT NULL,
  settings TEXT NOT NULL,
  context_fingerprint TEXT NOT NULL,
  started_at INTEGER NOT NULL,
  number INTEGER NOT NULL DEFAULT 0,
  finished_at INTEGER,
  context_tokens INTEGER,
  trace BLOB,
  result TEXT,
  error TEXT,
  added_tables TEXT NOT NULL DEFAULT '[]'
);
CREATE TABLE IF NOT EXISTS run_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(id),
  body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_displays (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(id),
  after_message_id INTEGER NOT NULL,
  kind TEXT NOT NULL,
  result_table TEXT,
  definition TEXT NOT NULL
);
"""

DEFAULT_MAX_ROWS = 1000


def _now() -> int:
    return int(time.time() * 1000)


class NotebookStore:
    def __init__(self, path: Path, clock: Callable[[], int] = _now):
        self.path = Path(path)
        self._now = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as con, con:
            con.executescript(SCHEMA)
            if not any(r["name"] == "number" for r in con.execute("PRAGMA table_info(runs)")):
                con.execute("ALTER TABLE runs ADD COLUMN number INTEGER NOT NULL DEFAULT 0")  # a database from before it
            if not any(r["name"] == "result" for r in con.execute("PRAGMA table_info(runs)")):
                con.execute("ALTER TABLE runs ADD COLUMN result TEXT")

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        return con

    # --- notebooks and cells ------------------------------------------------------------------------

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
        for cell in self.cells(notebook_id):
            self.delete_cell(cell["id"])
        with closing(self._connect()) as con, con:
            if con.execute("DELETE FROM notebooks WHERE id=?", (notebook_id,)).rowcount == 0:
                raise KeyError(notebook_id)

    def add_ai_cell(self, notebook_id: str, draft: dict, after: str | None = None, before: str | None = None) -> str:
        return self.add_cell(notebook_id, AI, draft, after, before)

    def add_cell(self, notebook_id: str, kind: str, draft: dict, after: str | None = None,
                 before: str | None = None) -> str:
        """Insert a cell of this kind with this Draft after cell `after`, before cell `before`, or at the end.
        KeyError if the notebook (or `after`/`before` in it) is unknown."""
        cell_id, now = uuid.uuid4().hex, self._now()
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
            con.execute("INSERT INTO cells(id, notebook_id, position, kind, draft, created_at) VALUES (?,?,?,?,?,?)",
                        (cell_id, notebook_id, position, kind, json.dumps(draft), now))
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
            for (run_id,) in con.execute("SELECT id FROM runs WHERE cell_id=?", (cell_id,)).fetchall():
                for table in ("run_displays", "run_messages"):
                    con.execute(f"DELETE FROM {table} WHERE run_id=?", (run_id,))
            con.execute("DELETE FROM runs WHERE cell_id=?", (cell_id,))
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
            "context_tokens": run["context_tokens"], "messages": messages,
            "added_tables": json.loads(run["added_tables"]),
            "error": run["error"], "result": json.loads(run["result"]) if run["result"] else None,
            "trace": json.loads(run["trace"]) if run["trace"] else None,
        }

    # --- runs -----------------------------------------------------------------------------------------

    def start_run(self, cell_id: str, prompt: str, settings: dict, fingerprint: str) -> str:
        """Replace the cell's latest Run with a new, running one; returns its id."""
        run_id, now = uuid.uuid4().hex, self._now()
        with closing(self._connect()) as con, con:
            notebook_id = con.execute("SELECT notebook_id FROM cells WHERE id=?", (cell_id,)).fetchone()[0]
            number = con.execute(  # the notebook's run counter: the highest number in use, plus one
                "SELECT COALESCE(MAX(r.number), 0) + 1 FROM runs r JOIN cells c ON c.id = r.cell_id"
                " WHERE c.notebook_id=?", (notebook_id,)).fetchone()[0]
            old = con.execute("SELECT id FROM runs WHERE cell_id=?", (cell_id,)).fetchone()
            if old:
                for table in ("run_displays", "run_messages"):
                    con.execute(f"DELETE FROM {table} WHERE run_id=?", (old["id"],))
                con.execute("DELETE FROM runs WHERE id=?", (old["id"],))
            con.execute(
                "INSERT INTO runs(id, cell_id, status, prompt, settings, context_fingerprint, started_at, number)"
                " VALUES (?,?,?,?,?,?,?,?)",
                (run_id, cell_id, "running", prompt, json.dumps(settings), fingerprint, now, number))
            self._touch(con, notebook_id)
        return run_id

    def last_settings(self, kind: str = AI) -> dict | None:
        """The settings of the most recently started Run of a cell of this kind in any notebook (an AI Cell's
        model, effort, max_rows; a SQL Cell's max_rows), or None."""
        with closing(self._connect()) as con:
            row = con.execute(
                "SELECT r.settings FROM runs r JOIN cells c ON c.id = r.cell_id WHERE c.kind=?"
                " ORDER BY r.started_at DESC, r.rowid DESC LIMIT 1", (kind,)).fetchone()
        return json.loads(row[0]) if row else None

    def save_result(self, run_id: str, result: dict) -> None:
        """A SQL Cell Run's outcome as the page shows it: its rows, count or table, and its raw error."""
        with closing(self._connect()) as con, con:
            con.execute("UPDATE runs SET result=? WHERE id=?", (json.dumps(result), run_id))

    def finish_run(self, run_id: str, status: RunStatus, error: str | None = None) -> None:
        """End a Run as ok, failed or stopped. A failed Run needs its value-free reason (what AI Cells below are
        told); no other status may have one."""
        if status not in get_args(RunStatus):
            raise ValueError(f"a Run cannot finish as {status!r}")
        if (status == "failed") != (error is not None):
            raise ValueError("a failed Run needs an error, and only a failed Run may have one")
        with closing(self._connect()) as con, con:
            con.execute("UPDATE runs SET status=?, error=?, finished_at=? WHERE id=?",
                        (status, error, self._now(), run_id))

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
        self, run_id: str, items: list[tuple[dict, list[tuple]]], adds: Sequence[str] = (),
        in_order: Callable[[Iterable[str]], Sequence[str]] = tuple,
    ) -> tuple[list[int], list[list[int]]]:
        """Persist one LLM step atomically (messages and Displays together).

        `adds`: the Telemetry tables the step's results bring into the conversation (add_to_scope). In the same
        transaction they are appended to the Run's `added_tables` and ticked, both in the settings the Run recorded
        and in its Cell's Draft (so the Draft still matches the Run), each scope kept `in_order`."""
        ids: list[int] = []
        display_ids: list[list[int]] = []
        with closing(self._connect()) as con, con:
            if adds:
                self._record_added(con, run_id, adds)
                self._tick(con, run_id, adds, in_order)
            for message, displays in items:
                mid = con.execute("INSERT INTO run_messages(run_id, body) VALUES (?,?)",
                                  (run_id, json.dumps(message))).lastrowid or 0
                ids.append(mid)
                display_ids.append([])
                for kind, table, definition in displays:
                    cur = con.execute(
                        "INSERT INTO run_displays(run_id, after_message_id, kind, result_table, definition)"
                        " VALUES (?,?,?,?,?)", (run_id, mid, kind, table, json.dumps(definition)))
                    display_ids[-1].append(int(cur.lastrowid or 0))
        return ids, display_ids

    @staticmethod
    def _tick(con: sqlite3.Connection, run_id: str, tables: Sequence[str],
              in_order: Callable[[Iterable[str]], Sequence[str]]) -> None:
        """Add `tables` to the `scope` of the Run's settings and of its Cell's Draft; nothing else in either changes."""
        cell_id, settings, draft = con.execute(
            "SELECT c.id, r.settings, c.draft FROM runs r JOIN cells c ON c.id = r.cell_id WHERE r.id=?",
            (run_id,)).fetchone()

        def ticked(stored: str) -> str:
            values = json.loads(stored)
            return json.dumps({**values, "scope": list(in_order({*(values.get("scope") or ()), *tables}))})

        con.execute("UPDATE runs SET settings=? WHERE id=?", (ticked(settings), run_id))
        con.execute("UPDATE cells SET draft=? WHERE id=?", (ticked(draft), cell_id))

    def save_trace(self, run_id: str, trace: dict, context_tokens: int | None) -> None:
        with closing(self._connect()) as con, con:
            con.execute("UPDATE runs SET trace=?, context_tokens=? WHERE id=?",
                        (json.dumps(trace).encode("utf-8"), context_tokens, run_id))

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
                     **{k: v for k, v in d.items() if k not in ("id", "after_message_id")}}
                    for d in displays if d["after_message_id"] == row["id"]]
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
        """The Display definitions of a Run: {id, after_message_id, kind, result_table, **definition}."""
        with closing(self._connect()) as con:
            return [{"id": r["id"], "after_message_id": r["after_message_id"], "kind": r["kind"],
                     "result_table": r["result_table"], **json.loads(r["definition"])}
                    for r in con.execute("SELECT * FROM run_displays WHERE run_id=? ORDER BY id", (run_id,))]
