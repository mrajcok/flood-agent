"""A User's app database: its whole schema, and every connection to it."""

import sqlite3
from contextlib import closing
from pathlib import Path

SCHEMA_VERSION = 1
"""Raise this with every change to the schema: a database of any other version is refused."""

SCHEMA = """
CREATE TABLE notebooks (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  last_activity_at INTEGER NOT NULL
);
CREATE TABLE cells (
  id TEXT PRIMARY KEY,
  notebook_id TEXT NOT NULL REFERENCES notebooks(id) ON DELETE CASCADE,
  position INTEGER NOT NULL,
  kind TEXT NOT NULL,
  draft TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE INDEX cells_notebook ON cells(notebook_id, position);
CREATE TABLE runs (
  id TEXT PRIMARY KEY,
  cell_id TEXT NOT NULL UNIQUE REFERENCES cells(id) ON DELETE CASCADE,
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
CREATE TABLE run_messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  body TEXT NOT NULL
);
CREATE INDEX run_messages_run ON run_messages(run_id);
CREATE TABLE run_displays (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
  after_message_id INTEGER NOT NULL REFERENCES run_messages(id) ON DELETE CASCADE,
  kind TEXT NOT NULL,
  result_table TEXT,
  definition TEXT NOT NULL
);
CREATE INDEX run_displays_run ON run_displays(run_id);
CREATE INDEX run_displays_message ON run_displays(after_message_id);
CREATE TABLE result_tables (
  name TEXT PRIMARY KEY,
  cell_id TEXT NOT NULL,  -- not foreign keys: a table outlives its Cell and Run (ADR 0003, 0004)
  run_id TEXT NOT NULL,
  created_at INTEGER NOT NULL,
  title TEXT NOT NULL DEFAULT '',
  columns TEXT NOT NULL DEFAULT '[]',
  request TEXT NOT NULL DEFAULT '',
  expired INTEGER NOT NULL DEFAULT 0,
  truncated_to INTEGER,
  retention_ms INTEGER NOT NULL,
  sql TEXT NOT NULL,
  max_rows INTEGER NOT NULL,
  refreshed_at INTEGER,
  sources TEXT  -- the Telemetry Database tables its data came from, as a JSON list; NULL: not known (ADR 0008)
);
CREATE TABLE lookup_tables (
  name TEXT PRIMARY KEY,
  created_at INTEGER NOT NULL,
  columns TEXT NOT NULL DEFAULT '[]',
  row_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE public_key (
  id INTEGER PRIMARY KEY CHECK (id = 1),
  key_line TEXT NOT NULL,
  type TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  comment TEXT NOT NULL,
  added_at INTEGER NOT NULL
);
"""


class OtherSchemaVersion(RuntimeError):
    """The app database was made by a version of the app with another schema. The message says what to do."""


class AppDatabase:
    def __init__(self, path: Path, read_only: bool = False):
        """Creates the database if it is missing or empty; `OtherSchemaVersion` if it has another schema. A
        `read_only` one is neither created nor checked: it must already exist."""
        self.path = Path(path)
        self._read_only = read_only
        if not read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._create_or_check()

    def connect(self) -> sqlite3.Connection:
        """A new connection, which the caller closes."""
        if self._read_only:
            con = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        else:
            con = sqlite3.connect(self.path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys = ON")
        return con

    def _create_or_check(self) -> None:
        with closing(self.connect()) as con:
            (version,) = con.execute("PRAGMA user_version").fetchone()
            if version == SCHEMA_VERSION:
                return
            empty = con.execute("SELECT 1 FROM sqlite_master").fetchone() is None
            if version != 0 or not empty:
                raise OtherSchemaVersion(
                    f"{self.path} has schema version {version}, but this version of the app needs {SCHEMA_VERSION}. "
                    f"To start afresh, delete {self.path.parent} (that User's data directory: this loses their "
                    "Notebooks, tables and Public Key).")
            con.executescript(f"BEGIN; {SCHEMA} PRAGMA user_version = {SCHEMA_VERSION}; COMMIT;")
