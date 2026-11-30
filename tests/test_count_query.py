"""run_count_query and the runner's count: returns one count to the LLM, creates no Result Table."""

import pytest

from flood_agent.tool_outcome import Counted, Failed


def test_returns_the_count(query_runner):
    assert query_runner().count("SELECT COUNT(*) FROM flows") == Counted(3)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT bytes FROM flows LIMIT 1",  # not a count
        "SELECT MAX(dport) AS count FROM flows",  # 'count' only as an alias
        "SELECT bytes AS count FROM flows LIMIT 1",
        "SELECT COUNT(*) + MAX(bytes) FROM flows",  # arithmetic mixing in a value
        "SELECT (SELECT bytes FROM flows LIMIT 1) AS count",
        "SELECT COUNT(*), 1 FROM flows",  # two columns
        "SELECT COUNT(*) FROM flows GROUP BY dport",  # several rows
        "SELECT COUNT(*) FROM flows WHERE 0 GROUP BY dport",  # no row
        "SELECT sip || COUNT(*) FROM flows",  # not the count form
        "SELECT COUNT(*) FROM flows WHERE 0 GROUP BY dport UNION ALL SELECT 'a'",  # one row, not an integer
        "SELECT COUNT(*) FROM flows WHERE 0 GROUP BY dport UNION ALL SELECT -1",  # a negative one
    ],
)
def test_rejects_anything_but_one_integer_count(query_runner, sql):
    failed = query_runner().count(sql)
    assert isinstance(failed, Failed) and failed.kind == "wrong_count_shape"


def test_sqlite_error_keeps_raw_error(query_runner):
    result = query_runner().count("SELECT COUNT(*) FROM nope")
    assert isinstance(result, Failed) and result.raw_error == "no such table: nope"


async def test_agent_turn_gives_llm_the_count_and_creates_no_result_table(make_agent):
    from conftest import ScriptedLLM, collect, last_tool_result, tool_call

    from flood_agent.llm import TextChunk

    llm = ScriptedLLM(
        [tool_call("run_count_query", sql="SELECT COUNT(*) FROM flows", title="T")], [TextChunk("There are 3 flows.")]
    )
    agent = await make_agent(llm)
    events = await collect(agent, "how many flows?", scope=("flows",))
    assert "run_count_query" in llm.tools_seen_names
    assert last_tool_result(llm.calls[1]) == {"success": True, "count": 3}
    assert not any(type(e).__name__ == "DisplayEvent" for e in events)


@pytest.mark.tool_errors
async def test_failed_count_queries_count_toward_the_retry_limit(make_agent):
    from conftest import ScriptedLLM, collect, text_of, tool_call

    bad = [[tool_call("run_count_query", call_id=f"c{i}", sql="SELECT sip FROM flows", title="T")] for i in range(3)]
    llm = ScriptedLLM(*bad, [])
    text = text_of(await collect(await make_agent(llm), "q"))
    assert "couldn't build" in text.lower()
    assert "raw_error" not in llm.all_sent_text()



async def test_large_count_stated_in_reply_is_not_flagged(make_agent):
    from conftest import ScriptedLLM, collect, tool_call

    from flood_agent.llm import TextChunk

    cross = "SELECT COUNT(*) FROM " + ", ".join(f"flows t{i}" for i in range(9))  # 3**9 = 19683
    llm = ScriptedLLM([tool_call("run_count_query", sql=cross, title="T")], [TextChunk("There are 19,683 rows.")])
    events = await collect(await make_agent(llm), "how many?", scope=("flows",))
    assert not any(type(e).__name__ == "FlagEvent" for e in events)
