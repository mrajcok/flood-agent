"""The query runner (spec #194): what a caller gets from it. Query safety, limits and the count form are tested in
their own files."""

import sqlite3
import threading

import pytest
from conftest import databases_for_test, table_made

from flood_agent import queries
from flood_agent.tool_outcome import Counted, Failed, Stopped


def _locked_app_database() -> set[str]:
    raise sqlite3.OperationalError("the app database is locked")


def test_a_table_made_readable_after_the_runner_was_built_can_be_read(query_runner):
    readable: set[str] = set()
    runner = query_runner(readable)
    first = table_made(runner.run("SELECT dport FROM flows", max_rows=10, title="ports")).result_table
    sql = f"SELECT dport FROM {first}"

    refused = runner.run(sql, max_rows=10)
    assert isinstance(refused, Failed) and refused.error == queries.ACCESS_DENIED

    readable.add(first)
    assert table_made(runner.run(sql, max_rows=10)).row_count == 3
    assert runner.count(f"SELECT COUNT(*) FROM {first}") == Counted(3)


def test_a_query_ended_by_the_stop_flag_is_a_stop(query_runner):
    runner, stop = query_runner(), threading.Event()
    stop.set()
    slow = "SELECT COUNT(*) FROM " + ", ".join(f"flows t{i}" for i in range(15))  # 3**15 rows

    ran = runner.run(slow, max_rows=10, stop=stop)
    assert isinstance(ran, Stopped) and ran.raw_error == "interrupted" and ran.executed_sql
    assert runner.count(slow, stop=stop) == Stopped(raw_error="interrupted")


@pytest.mark.parametrize("sql", [
    "SELECT bytes FROM flows",  # not the count form
    "SELECT COUNT(*) FROM flows GROUP BY dport",  # more than one row
    "SELECT COUNT(*) FROM flows WHERE 0 GROUP BY dport",  # no row
    "SELECT COUNT(*), 1 FROM flows",  # two columns
    "SELECT COUNT(*) FROM flows WHERE 0 GROUP BY dport UNION ALL SELECT 'a'",  # one row, not an integer
    "SELECT COUNT(*) FROM flows WHERE 0 GROUP BY dport UNION ALL SELECT -1",  # a negative one
])
def test_a_count_of_the_wrong_shape_says_so(query_runner, sql):
    failed = query_runner().count(sql)
    assert isinstance(failed, Failed) and failed.kind == "wrong_count_shape"


@pytest.mark.parametrize("operation", [
    lambda runner: runner.run("SELECT * FROM nope", max_rows=10),
    lambda runner: runner.run("SELECT * FROM nope", max_rows=10, scope=("flows",)),
    lambda runner: runner.count("SELECT COUNT(*) FROM nope"),
    lambda runner: runner.count("SELECT COUNT(*) FROM nope", scope=("flows",)),
])
def test_a_missing_table_is_a_table_gone(query_runner, operation):
    failed = operation(query_runner())
    assert isinstance(failed, Failed) and failed.kind == "table_gone"


@pytest.mark.parametrize("scope", [None, ("flows",)])
def test_reading_a_result_table_that_is_no_longer_readable_is_a_table_gone(query_runner, scope):
    readable: set[str] = set()
    runner = query_runner(readable)
    name = table_made(runner.run("SELECT dport FROM flows", max_rows=10)).result_table

    for failed in (runner.run(f"SELECT dport FROM {name}", max_rows=10, scope=scope),
                   runner.count(f"SELECT COUNT(dport) FROM {name}", scope=scope)):
        assert isinstance(failed, Failed) and failed.kind == "table_gone"
        assert failed.error == queries.ACCESS_DENIED


@pytest.mark.parametrize("operation", [
    lambda runner: runner.run("SELECT * FROM pragma_table_info('flows')", max_rows=10),  # the authorizer forbids it
    lambda runner: runner.count("SELECT COUNT(*) FROM pragma_table_info('flows')"),
    lambda runner: runner.run("DROP TABLE flows", max_rows=10),  # rejected
    lambda runner: runner.count("SELECT COUNT(*) FROM flows; DROP TABLE flows"),
    lambda runner: runner.run("SELECT * FROM flows", max_rows=10, scope=()),  # scope refusal
    lambda runner: runner.count("SELECT COUNT(*) FROM flows", scope=()),
    lambda runner: runner.run("SELECT no_such_column FROM flows", max_rows=10),
])
def test_any_other_failure_is_of_no_particular_kind(query_runner, operation):
    failed = operation(query_runner())
    assert isinstance(failed, Failed) and failed.kind == "other"


def test_a_timeout_is_of_no_particular_kind(query_runner):
    runner = query_runner(timeout_s=0)
    slow = "SELECT COUNT(*) FROM " + ", ".join(f"flows t{i}" for i in range(15))  # 3**15 rows
    for failed in (runner.run(slow, max_rows=10), runner.count(slow)):
        assert isinstance(failed, Failed) and failed.kind == "other" and "time limit" in failed.error


@pytest.mark.parametrize("operation", [
    lambda runner: runner.run("SELECT 1", max_rows=10),
    lambda runner: runner.count("SELECT COUNT(*) FROM flows"),
    lambda runner: runner.explain("SELECT * FROM flows"),
    lambda runner: runner.describe("t"),
    lambda runner: runner.table_columns("t", telemetry=False),
    lambda runner: runner.row_count("t"),
    lambda runner: runner.result_columns("t"),
    lambda runner: runner.fetch_rows("t"),
    lambda runner: runner.all_rows("t"),
    lambda runner: runner.chart_rows("t", 10),
    lambda runner: runner.drop("t"),
    lambda runner: runner.swap("temp", "t"),
    lambda runner: runner.rename("t", "other"),
])
def test_a_database_error_is_the_runners_own_error(query_runner, tmp_path, operation):
    (databases_for_test(tmp_path).results_db).write_text("this is not a database " * 100)
    with pytest.raises(queries.QueryFailed):
        operation(query_runner())


@pytest.mark.parametrize("operation", [
    lambda runner: runner.run("SELECT 1", max_rows=10),
    lambda runner: runner.count("SELECT COUNT(*) FROM flows"),
])
def test_run_and_count_do_not_turn_a_failure_to_read_the_readable_set_into_a_query_failure(query_runner, operation):
    with pytest.raises(sqlite3.OperationalError):
        operation(query_runner(_locked_app_database))


def test_explain_reports_a_failure_to_read_the_readable_set_as_a_query_failure(query_runner):
    with pytest.raises(queries.QueryFailed):
        query_runner(_locked_app_database).explain("SELECT * FROM flows")


def test_drop_swap_and_rename_change_the_tables_in_the_results_database(query_runner):
    runner = query_runner()
    old = table_made(runner.run("SELECT dport FROM flows", max_rows=10)).result_table
    new = table_made(runner.run("SELECT sip FROM flows", max_rows=2)).result_table

    runner.swap(new, old)
    assert (runner.result_columns(old), runner.row_count(old), runner.result_columns(new)) == (["sip"], 2, None)

    runner.rename(old, "victims")
    assert (runner.row_count(old), runner.row_count("victims")) == (None, 2)
    taken = table_made(runner.run("SELECT 1 AS one", max_rows=10)).result_table
    with pytest.raises(ValueError):
        runner.rename(taken, "victims")

    runner.drop("victims")
    runner.drop("victims")  # dropping a table that is gone is fine
    assert runner.describe("victims") is None
