"""Result Table names: rt_<YYYYMMDD>_<HHMMSS>[_<n>], valid unquoted in SQLite and Ocient."""

import re
import sqlite3

from conftest import (
    ScriptedLLM,
    collect,
    databases_for_test,
    table_made,
    tool_call,
)

from flood_agent import queries, table_names
from flood_agent.llm import TextChunk

SQL = "SELECT dport, SUM(bytes) AS total_bytes FROM flows GROUP BY dport"
NAME = re.compile(r"rt_\d{8}_\d{6}(_\d+)?")


def test_name_ignores_the_title(query_runner):
    runner = query_runner()
    for title in ["Top 10 dest IPs", "évil_name; DROP TABLE flows", ""]:
        meta = table_made(runner.run(SQL, max_rows=1_000_000, title=title))
        name = meta.result_table
        assert NAME.fullmatch(name) and table_names.GENERATED_RE.fullmatch(name), name
        assert meta.executed_sql and f"results.{name} AS" in meta.executed_sql


def test_two_tables_in_the_same_second_get_distinct_names(query_runner, tmp_path, monkeypatch):
    monkeypatch.setattr(queries, "_timestamp", lambda: "20261101_230402")
    runner = query_runner()
    a, b, c = (table_made(runner.run(SQL, max_rows=1_000_000, title=title)).result_table
               for title in ("Top ports", "Other title", "Top ports"))
    assert (a, b, c) == ("rt_20261101_230402", "rt_20261101_230402_2", "rt_20261101_230402_3")
    con = sqlite3.connect(databases_for_test(tmp_path).results_db)
    assert con.execute(f"SELECT COUNT(*) FROM {c}").fetchone()[0] > 0


async def test_llm_title_still_appears_in_the_system_prompt(make_agent):
    llm = ScriptedLLM(
        [tool_call("run_query", sql=SQL, title="Top ports by bytes")],
        [TextChunk("done")],
        [TextChunk("again")],
    )
    agent = await make_agent(llm)
    notebook = agent.notebooks.create_notebook()
    await collect(agent, "q", notebook, scope=("flows",))
    await collect(agent, "q2", notebook, scope=("flows",))
    system = llm.calls[2][0]["content"]
    assert "Top ports by bytes" in system and "rt_" in system
