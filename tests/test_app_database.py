import hashlib
import re
import sqlite3
from contextlib import closing

import pytest

from flood_agent.app_database import SCHEMA, SCHEMA_VERSION, AppDatabase, OtherSchemaVersion


def test_a_change_to_the_schema_comes_with_a_new_version():
    without_comments = " ".join(re.sub(r"--.*", "", SCHEMA).split())
    digest = hashlib.sha256(without_comments.encode()).hexdigest()[:16]
    assert (SCHEMA_VERSION, digest) == (5, "b9a7967cb44cf1dd"), "The schema changed: raise SCHEMA_VERSION, then update both here."


def test_a_new_database_is_created_and_reopens_with_what_was_written(tmp_path):
    path = tmp_path / "alice" / "app.db"
    with closing(AppDatabase(path).connect()) as con, con:
        con.execute("INSERT INTO notebooks(id, title, created_at, last_activity_at) VALUES ('n', 'Scans', 1, 1)")

    with closing(AppDatabase(path).connect()) as con:
        assert [r["title"] for r in con.execute("SELECT title FROM notebooks")] == ["Scans"]


@pytest.mark.parametrize("made_by", [
    "CREATE TABLE notebooks (id TEXT PRIMARY KEY)",  # before versions were kept
    "PRAGMA user_version = 999",
])
def test_a_database_from_another_schema_version_is_refused_naming_it_and_the_fix(tmp_path, made_by):
    path = tmp_path / "alice" / "app.db"
    path.parent.mkdir()
    with closing(sqlite3.connect(path)) as con, con:
        con.execute(made_by)
    before = path.read_bytes()

    with pytest.raises(OtherSchemaVersion) as refused:
        AppDatabase(path)

    assert str(path) in str(refused.value) and f"delete {path.parent}" in str(refused.value)
    assert path.read_bytes() == before
