"""Absolute times written as UTC `TIMESTAMP '...'` literals (spec #226), tested through the query runner.

The test flows end at 2023-11-14 22:13:20.999, 22:13:21.999 and 22:13:22.999 UTC (dports 8443, 8443 and 9053)."""

import pytest
from conftest import table_made

from flood_agent import queries
from flood_agent.tool_outcome import Counted, Failed


def rows_of(runner, sql):
    made = table_made(runner.run(sql, max_rows=100))
    return runner.fetch_rows(made.result_table)["rows"]


@pytest.mark.parametrize(("literal", "epoch_ms"), [
    ("TIMESTAMP '2023-11-14 22:13'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14T22:13'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14 22:13:21'", 1_700_000_001_000),
    ("TIMESTAMP '2023-11-14 22:13:21.9'", 1_700_000_001_900),
    ("TIMESTAMP '2023-11-14 22:13:21.999'", 1_700_000_001_999),
    ("TIMESTAMP '2023-11-14 22:13Z'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14 22:13 UTC'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14t22:13:21z'", 1_700_000_001_000),
    ("TIMESTAMP '2023-11-14'", 1_699_920_000_000),
    ("timestamp'2023-11-14'", 1_699_920_000_000),
    ("TIMESTAMP /* UTC */ -- always\n '2023-11-14'", 1_699_920_000_000),
    ("TIMESTAMP '1969-12-31 23:59:59.999'", -1),
])
def test_every_accepted_form_is_that_time_in_utc(query_runner, literal, epoch_ms):
    sql = (f"WITH t(ms) AS (VALUES ({epoch_ms - 1}), ({epoch_ms}), ({epoch_ms + 1})) "
           f"SELECT ms FROM t WHERE ms>={literal}AND ms<={literal}")
    assert rows_of(query_runner(), sql) == [[epoch_ms]]


FORMAT_MESSAGE = "Write a time as TIMESTAMP 'YYYY-MM-DD HH:MM[:SS]', in UTC."


@pytest.mark.parametrize("text", [
    "2026-03-04 05:06+02:00",
    "2026-03-04 05:06 EST",
    "05:06:07",
    "2026-03-04 05",
    "2026-03-04 05:06:07.1234",
    "2026-02-30",
    "2026-03-04 24:00",
    "2026-3-4",
    "2026-03-04 ",
    "2026-03-04 05:06''",
    "",
])
def test_anything_else_is_rejected_with_one_message_that_holds_none_of_it(query_runner, text):
    runner = query_runner()
    where = f"FROM flows WHERE etime >= TIMESTAMP '{text}'"
    refused = Failed(FORMAT_MESSAGE)
    assert runner.run(f"SELECT dport {where}", max_rows=10) == refused
    assert runner.count(f"SELECT COUNT(*) {where}") == refused
    with pytest.raises(queries.QueryRejected) as rejected:
        runner.explain(f"SELECT dport {where}")
    assert str(rejected.value) == FORMAT_MESSAGE


@pytest.mark.parametrize(("sql", "row"), [
    ("SELECT /* TIMESTAMP '' */ 1 -- since TIMESTAMP 'whenever'\n", [1]),
    ("SELECT '2023-11-14 22:13'", ["2023-11-14 22:13"]),
    ("SELECT 'TIMESTAMP ''2023-11-14'''", ["TIMESTAMP '2023-11-14'"]),
    ('SELECT "timestamp" \'label\' FROM (SELECT 7 AS "timestamp")', [7]),
    ("WITH t(timestamp) AS (VALUES ('a')) SELECT timestamp || '2023-11-14' FROM t", ["a2023-11-14"]),
    ("SELECT t.timestamp 'My col' FROM (SELECT 7 AS timestamp) t", [7]),
    ("SELECT t . /* the column */ timestamp '2023-11-14' FROM (SELECT 7 AS timestamp) t", [7]),
])
def test_other_text_that_looks_like_a_literal_is_left_alone(query_runner, sql, row):
    assert rows_of(query_runner(), sql) == [row]


def test_a_literal_goes_anywhere_a_value_can(query_runner):
    readable: set[str] = set()
    runner = query_runner(readable)
    sql = ("SELECT dport, TIMESTAMP '2023-11-14 22:13:20' AS since, stime FROM flows "
           "WHERE stime BETWEEN TIMESTAMP '2023-11-14 22:13:21' AND TIMESTAMP '2023-11-14 22:13:22'")
    first = table_made(runner.run(sql, max_rows=10)).result_table
    assert runner.fetch_rows(first)["rows"] == [[8443, 1_700_000_000_000, 1_700_000_001_111]]

    readable.add(first)
    later = f"SELECT dport FROM {first} WHERE stime > TIMESTAMP '2023-11-14 22:13:21'"
    assert rows_of(runner, later) == [[8443]]


def test_a_count_with_literals_counts_the_rows_in_the_range(query_runner):
    sql = ("SELECT COUNT(*) FROM flows WHERE etime >= TIMESTAMP '2023-11-14 22:13:21' "
           "AND etime < TIMESTAMP '2023-11-15';")
    assert query_runner().count(sql) == Counted(2)


def test_the_plan_of_a_query_with_literals_uses_the_time_key_index(query_runner):
    sql = "SELECT dport FROM flows WHERE etime >= TIMESTAMP '2023-11-14' AND etime < TIMESTAMP '2023-11-15'"
    assert query_runner().explain(sql) == [
        {"depth": 0, "detail": "SEARCH flows USING INDEX flows_etime (etime>? AND etime<?)"}]


def test_running_the_same_sql_again_gives_the_same_rows(query_runner):
    runner = query_runner()
    sql = "SELECT dport FROM flows WHERE etime >= TIMESTAMP '2023-11-14 22:13:22'"
    assert rows_of(runner, sql) == rows_of(runner, sql) == [[9053]]
