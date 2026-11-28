"""Absolute times written as UTC `TIMESTAMP '...'` literals (spec #226), tested through the query runner.

The test flows end at 2023-11-14 22:13:20.999, 22:13:21.999 and 22:13:22.999 UTC (dports 8443, 8443 and 9053)."""

import pytest

from flood_agent import queries


def rows_of(runner, sql):
    made = runner.run(sql, max_rows=100)
    assert made["success"], made
    return runner.fetch_rows(made["result_table"])["rows"]


def test_a_time_range_selects_the_same_rows_as_in_epoch_ms(query_runner):
    runner = query_runner()
    readable = ("SELECT etime FROM flows WHERE etime >= TIMESTAMP '2023-11-14 22:13:21' "
                "AND etime < TIMESTAMP '2023-11-14 22:13:22'")
    epoch = "SELECT etime FROM flows WHERE etime >= 1700000001000 AND etime < 1700000002000"
    assert rows_of(runner, readable) == rows_of(runner, epoch) == [[1_700_000_001_999]]


@pytest.mark.parametrize(("literal", "epoch_ms"), [
    ("TIMESTAMP '2023-11-14 22:13'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14T22:13'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14 22:13:21'", 1_700_000_001_000),
    ("TIMESTAMP '2023-11-14 22:13:21.9'", 1_700_000_001_900),
    ("TIMESTAMP '2023-11-14 22:13:21.99'", 1_700_000_001_990),
    ("TIMESTAMP '2023-11-14 22:13:21.999'", 1_700_000_001_999),
    ("TIMESTAMP '2023-11-14 22:13Z'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14T22:13:21.999Z'", 1_700_000_001_999),
    ("TIMESTAMP '2023-11-14 22:13 UTC'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14t22:13:21z'", 1_700_000_001_000),
    ("TIMESTAMP '2023-11-14 22:13 utc'", 1_699_999_980_000),
    ("TIMESTAMP '2023-11-14'", 1_699_920_000_000),
    ("timestamp '2023-11-14'", 1_699_920_000_000),
    ("TimeStamp'2023-11-14'", 1_699_920_000_000),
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
    "2026-03-04 05:06:07-0500",
    "2026-03-04T05:06 +00:00",
    "2026-03-04 05:06 EST",
    "2026-03-04 05:06 Europe/Paris",
    "05:06:07",
    "2026-03-04 05",
    "2026-03-04 05:06:07.1234",
    "2026-02-30",
    "2026-13-04",
    "0000-03-04",
    "2026-03-04 24:00",
    "2026-03-04 05:60",
    "2026-03-04 05:06:60",
    "2026-3-4",
    "20260304",
    "2026-03-04  05:06",
    " 2026-03-04",
    "2026-03-04 ",
    "2026-03-04 05:06''",
    "yesterday",
    "",
])
def test_anything_else_is_rejected_with_one_message_that_holds_none_of_it(query_runner, text):
    runner = query_runner()
    where = f"FROM flows WHERE etime >= TIMESTAMP '{text}'"
    refused = {"success": False, "error": FORMAT_MESSAGE}
    assert runner.run(f"SELECT dport {where}", max_rows=10) == refused
    assert runner.count(f"SELECT COUNT(*) {where}") == refused
    with pytest.raises(queries.QueryRejected) as rejected:
        runner.explain(f"SELECT dport {where}")
    assert str(rejected.value) == FORMAT_MESSAGE


@pytest.mark.parametrize(("sql", "row"), [
    ("SELECT 1 -- since TIMESTAMP 'whenever'\n", [1]),
    ("SELECT /* TIMESTAMP '2023-11-14' TIMESTAMP '' */ 1", [1]),
    ("SELECT '2023-11-14 22:13'", ["2023-11-14 22:13"]),
    ("SELECT 'TIMESTAMP ''2023-11-14'''", ["TIMESTAMP '2023-11-14'"]),
    ('SELECT "timestamp" \'label\' FROM (SELECT 7 AS "timestamp")', [7]),
    ("SELECT `timestamp` 'label' FROM (SELECT 7 AS `timestamp`)", [7]),
    ("SELECT [timestamp] 'label' FROM (SELECT 7 AS [timestamp])", [7]),
    ("WITH t(timestamp) AS (VALUES ('a')) SELECT timestamp || '2023-11-14' FROM t", ["a2023-11-14"]),
])
def test_other_text_that_looks_like_a_literal_is_left_alone(query_runner, sql, row):
    assert rows_of(query_runner(), sql) == [row]


def test_a_literal_goes_anywhere_a_value_can(query_runner):
    readable: set[str] = set()
    runner = query_runner(readable)
    sql = ("SELECT dport, TIMESTAMP '2023-11-14 22:13:20' AS since, stime FROM flows "
           "WHERE stime BETWEEN TIMESTAMP '2023-11-14 22:13:21' AND TIMESTAMP '2023-11-14 22:13:22'")
    first = runner.run(sql, max_rows=10)["result_table"]
    assert runner.fetch_rows(first)["rows"] == [[8443, 1_700_000_000_000, 1_700_000_001_111]]

    readable.add(first)
    later = f"SELECT dport FROM {first} WHERE stime > TIMESTAMP '2023-11-14 22:13:21'"
    assert rows_of(runner, later) == [[8443]]


def test_a_count_with_literals_counts_the_rows_in_the_range(query_runner):
    sql = ("SELECT COUNT(*) FROM flows WHERE etime >= TIMESTAMP '2023-11-14 22:13:21' "
           "AND etime < TIMESTAMP '2023-11-15';")
    assert query_runner().count(sql) == {"success": True, "count": 2}


def test_the_plan_of_a_query_with_literals_uses_the_time_key_index(query_runner):
    sql = "SELECT dport FROM flows WHERE etime >= TIMESTAMP '2023-11-14' AND etime < TIMESTAMP '2023-11-15'"
    assert query_runner().explain(sql) == [
        {"depth": 0, "detail": "SEARCH flows USING INDEX flows_etime (etime>? AND etime<?)"}]


def test_running_the_same_sql_again_gives_the_same_rows(query_runner):
    runner = query_runner()
    sql = "SELECT dport FROM flows WHERE etime >= TIMESTAMP '2023-11-14 22:13:22'"
    assert rows_of(runner, sql) == rows_of(runner, sql) == [[9053]]
