import sqlite3
from contextlib import closing

import pytest
from conftest import (
    databases_for_test,
    register_table,
)

from flood_agent.catalog import Catalog
from flood_agent.queries import QueryFailed

HOUR = 3_600_000
DAY = 24 * HOUR
RT = "rt_20260101_000000"
RT2 = "rt_20260101_000001"

FLOWS = {"flows": ()}


class Clock:
    def __init__(self):
        self.now = 1_000_000_000_000

    def __call__(self) -> int:
        return self.now


def physical(results_db) -> set[str]:
    with closing(sqlite3.connect(results_db)) as con:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def make(tmp_path, runner, telemetry=FLOWS):
    """(catalog, cell id, results db path) with one Result Table, registered and physical, 1-day default."""
    app_db, results_db = tmp_path / "app.db", databases_for_test(tmp_path).results_db
    clock = Clock()
    catalog = Catalog(app_db, clock, default_retention_ms=DAY, restricted_columns_by_table=telemetry, results_db=results_db,
                      runner=runner)
    cid = "cell-1"
    with closing(sqlite3.connect(results_db)) as con, con:
        con.execute(f'CREATE TABLE "{RT}" AS SELECT 1 AS n')
    register_table(catalog, RT, cid, 1)
    return catalog, cid, results_db


def add_second(catalog, cid, results_db):
    with closing(sqlite3.connect(results_db)) as con, con:
        con.execute(f'CREATE TABLE "{RT2}" (n INTEGER)')
    register_table(catalog, RT2, cid, 1)


def test_rename_lowercases_and_every_lookup_ignores_case(tmp_path, query_runner):
    catalog, _, results_db = make(tmp_path, query_runner())

    table = catalog.update(RT, "MyTable")

    assert table.name == "mytable" and table.kind == "saved"
    assert catalog["MyTable"].name == "mytable" and "MYTABLE" in catalog
    assert catalog.names() == ["mytable"]
    assert "mytable" in physical(results_db) and RT not in physical(results_db)
    assert RT not in catalog


def test_rename_without_retention_raises_a_short_one_to_30_days(tmp_path, query_runner):
    catalog, _, _ = make(tmp_path, query_runner())
    assert catalog.update(RT, "kept").retention_days == 30


def test_rename_keeps_a_longer_retention(tmp_path, query_runner):
    catalog, _, _ = make(tmp_path, query_runner())
    catalog.update(RT, retention_days=90)
    assert catalog.update(RT, "kept").retention_days == 90


def test_retention_given_with_the_rename_wins(tmp_path, query_runner):
    catalog, _, _ = make(tmp_path, query_runner())
    assert catalog.update(RT, "kept", retention_days=2).retention_days == 2


def test_retention_alone_changes_only_retention(tmp_path, query_runner):
    catalog, _, _ = make(tmp_path, query_runner())
    table = catalog.update(RT, retention_days=5)
    assert (table.name, table.retention_days) == (RT, 5)


def test_renaming_a_saved_table_leaves_its_retention(tmp_path, query_runner):
    catalog, _, _ = make(tmp_path, query_runner())
    catalog.update(RT, "kept", retention_days=3)
    assert catalog.update("kept", "kept_too").retention_days == 3


@pytest.mark.parametrize("days", [0, -1, 3650.5, float("nan")])
def test_a_retention_outside_the_range_is_refused_and_nothing_changes(tmp_path, query_runner, days):
    catalog, _, results_db = make(tmp_path, query_runner())
    with pytest.raises(ValueError):
        catalog.update(RT, "kept", retention_days=days)
    assert catalog[RT].retention_days == 1 and RT in physical(results_db)


def test_the_cap_itself_is_allowed(tmp_path, query_runner):
    catalog, _, _ = make(tmp_path, query_runner())
    assert catalog.update(RT, retention_days=3650).retention_days == 3650


@pytest.mark.parametrize("new", ["rt_mine", "Lookup_x", "1bad", "has space", "flows", "FLOWS"])
def test_refused_names_change_nothing(tmp_path, query_runner, new):
    catalog, _, results_db = make(tmp_path, query_runner())
    with pytest.raises(ValueError):
        catalog.update(RT, new)
    assert catalog[RT].name == RT and RT in physical(results_db)


def test_a_taken_name_is_refused(tmp_path, query_runner):
    catalog, cid, results_db = make(tmp_path, query_runner())
    add_second(catalog, cid, results_db)
    catalog.update(RT2, "mine")
    with pytest.raises(ValueError, match="already"):
        catalog.update(RT, "MINE")
    assert catalog[RT].name == RT


@pytest.mark.parametrize("gone", ["deleted", "expired", "swept"])
def test_the_name_of_a_table_that_is_gone_can_be_reused(tmp_path, query_runner, gone):
    catalog, cid, results_db = make(tmp_path, query_runner())
    add_second(catalog, cid, results_db)
    old = catalog.update(RT2, "mine", retention_days=0.5)
    if gone == "deleted":
        catalog.delete("mine")
    else:
        catalog._now.now += DAY // 2
    if gone == "swept":
        catalog.sweep()

    catalog.check_new_name("Mine")
    new = catalog.update(RT, "Mine")

    assert catalog["mine"] == new and new.id != old.id
    assert catalog.live_names([old.id, new.id]) == {new.id: "mine"}
    assert physical(results_db) == {"mine"}
    with closing(sqlite3.connect(results_db)) as con:
        assert con.execute("SELECT n FROM mine").fetchall() == [(1,)]


def test_when_the_registry_update_fails_the_physical_rename_is_undone(tmp_path, query_runner):
    catalog, _, results_db = make(tmp_path, query_runner())
    with closing(sqlite3.connect(catalog.path)) as con, con:
        con.execute("CREATE TRIGGER fail_rename BEFORE UPDATE OF name ON result_tables "
                    "BEGIN SELECT * FROM missing; END")
    with pytest.raises(sqlite3.OperationalError):
        catalog.update(RT, "kept")
    assert catalog[RT].name == RT
    assert RT in physical(results_db) and "kept" not in physical(results_db)


def test_a_results_database_error_on_rename_or_delete_is_the_runners_and_the_table_stays_live(tmp_path, query_runner):
    catalog, _, results_db = make(tmp_path, query_runner())
    results_db.write_bytes(b"not a database, whatever its name says")
    with pytest.raises(QueryFailed):
        catalog.update(RT, "kept")
    with pytest.raises(QueryFailed):
        catalog.delete(RT)
    assert catalog[RT].name == RT


def test_register_lowercases_the_name(tmp_path, query_runner):
    catalog, cid, _ = make(tmp_path, query_runner())
    register_table(catalog, "RT_20260101_000002", cid, 1)
    assert catalog["rt_20260101_000002"].name == "rt_20260101_000002"


def test_the_retention_policy_is_exposed(tmp_path, query_runner):
    catalog, _, _ = make(tmp_path, query_runner())
    assert (catalog.policy.result_days, catalog.policy.saved_days, catalog.policy.max_days) == (1, 30, 3650)
