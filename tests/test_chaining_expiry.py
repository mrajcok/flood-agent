"""Result Table chaining across cells and expiry, through the Agent notebook seam and thin HTTP layer."""

import pytest
from conftest import (
    Clock,
    ScriptedLLM,
    all_telemetry_values,
    ask,
    collect,
    databases_for_test,
    last_tool_result,
    table_made,
    tool_call,
)

from flood_agent.events import DisplayEvent
from flood_agent.llm import TextChunk
from flood_agent.tool_outcome import Failed

BY_PORT = "SELECT dport, SUM(bytes) AS total_bytes FROM flows GROUP BY dport"
HOUR = 3_600_000


async def run_first(make_agent, request="bytes per port please", **cfg):
    """Cell 1: run_query only. Returns (agent, llm, notebook id, result table name)."""
    llm = ScriptedLLM([tool_call("run_query", sql=BY_PORT, title="Bytes per port")], [TextChunk("done")])
    agent = await make_agent(llm, **cfg)
    nb = agent.notebooks.create_notebook()
    await collect(agent, request, nb, scope=("flows",))
    return agent, llm, nb, last_tool_result(llm.calls[1])["result_table"]


async def test_follow_up_prompt_lists_result_table_schema_title_and_request(make_agent):
    agent, llm, nb, name = await run_first(make_agent)
    llm.steps = [[TextChunk("ok")]]
    await collect(agent, "now break that down", nb, scope=("flows",))
    system = llm.calls[2][0]["content"]
    assert name in system and "Bytes per port" in system
    assert "bytes per port please" in system
    assert "dport" in system and "total_bytes" in system


async def test_follow_up_query_can_select_from_previous_result_table(make_agent):
    agent, llm, nb, name = await run_first(make_agent)
    llm.steps = [
        [tool_call("run_query", sql=f"SELECT dport FROM {name} WHERE total_bytes > 600000", title="big")],
        lambda msgs: [tool_call("show_table", result_table=last_tool_result(msgs)["result_table"])],
        [TextChunk("ok")],
    ]
    events = await collect(agent, "only the big ones", nb, scope=("flows",))
    d = next(e for e in events if isinstance(e, DisplayEvent))
    assert agent.fetch_rows(d.result_table)["rows"] == [[8443]]


async def test_another_notebooks_live_result_table_is_unlisted_but_queryable(make_agent):
    agent, llm, nb, name = await run_first(make_agent)
    llm.steps = [
        [tool_call("run_query", sql=f"SELECT dport FROM {name} WHERE total_bytes > 600000", title="peek")],
        [TextChunk("ok")],
    ]
    await collect(agent, "other notebook question", scope=("flows",))
    system = llm.calls[2][0]["content"]
    assert name not in system and "describe_table" in system
    assert last_tool_result(llm.calls[3])["success"] is True


async def test_chained_cells_never_leak_telemetry_values(make_agent, telemetry_db):
    agent, llm, nb, name = await run_first(make_agent)
    llm.steps = [
        [tool_call("run_query", sql=f"SELECT * FROM {name}", title="again")],
        lambda msgs: [tool_call("show_table", result_table=last_tool_result(msgs)["result_table"])],
        [TextChunk("shown")],
    ]
    await collect(agent, "show it again", nb, scope=("flows",))
    values = {v for v in all_telemetry_values(telemetry_db) if len(v) >= 4} | {"1111111", "555321"}
    for call in llm.calls:
        for m in call:
            if m["role"] in ("system", "tool"):
                for v in values:
                    assert v not in m["content"], (v, m["role"])


async def test_result_tables_expire_after_retention_from_creation_despite_later_cells(make_agent):
    clock = Clock()
    agent, llm, nb, name = await run_first(make_agent, clock=clock, result_ttl_ms=HOUR)
    clock.ms += HOUR - 1
    assert agent.fetch_rows(name)["rows"]  # still live
    llm.steps = [[TextChunk("hi")]]
    await collect(agent, "later activity", nb, scope=("flows",))  # does not extend the table's life
    clock.ms += 2
    with pytest.raises(Exception) as exc:
        agent.fetch_rows(name)
    assert "expired" in str(exc.value).lower()


async def test_querying_a_table_from_a_cell_does_not_extend_its_life(make_agent):
    clock = Clock()
    agent, llm, nb, name = await run_first(make_agent, clock=clock, result_ttl_ms=HOUR)
    clock.ms += HOUR - 10
    llm.steps = [[tool_call("run_query", sql=f"SELECT * FROM {name}", title="again")], [TextChunk("ok")]]
    await collect(agent, "use it", nb, scope=("flows",))
    clock.ms += 20
    with pytest.raises(Exception) as exc:
        agent.fetch_rows(name)
    assert "expired" in str(exc.value).lower()


@pytest.mark.tool_errors
async def test_expired_table_is_gone_from_prompt_and_unqueryable(make_agent):
    clock = Clock()
    agent, llm, nb, name = await run_first(make_agent, clock=clock, result_ttl_ms=HOUR)
    clock.ms += HOUR + 1
    llm.steps = [
        [tool_call("run_query", sql=f"SELECT * FROM {name}", title="late")],
        [TextChunk("sorry")],
    ]
    await collect(agent, "use the old one", nb, scope=("flows",))
    assert name not in llm.calls[2][0]["content"]
    assert last_tool_result(llm.calls[3])["success"] is False


def test_expired_display_renders_expired_and_rows_endpoint_gives_410(build_agent, web_client):
    clock = Clock()
    llm = ScriptedLLM(
        [tool_call("run_query", sql=BY_PORT, title="t")],
        lambda msgs: [tool_call("show_table", result_table=last_tool_result(msgs)["result_table"])],
        [TextChunk("here")],
    )
    client = web_client(build_agent(llm, clock=clock, result_ttl_ms=HOUR))
    nb, _, body = ask(client, "ports", scope="flows")
    rows_url = body.split('data-rows-url="')[1].split('"')[0]
    assert client.get(rows_url).status_code == 200

    clock.ms += HOUR + 1
    resp = client.get(rows_url)
    assert resp.status_code == 410 and "expired" in resp.json()["detail"].lower()

    for suffix in ("psv", "chart-rows"):
        gone = client.get(rows_url.replace("/rows", "/" + suffix))
        assert gone.status_code == 410 and "expired" in gone.json()["detail"].lower()

    page = client.get(f"/n/{nb}").text.split("</aside>")[1]
    assert "expired" in page.lower() and "data-rows-url" not in page


async def test_same_run_chain_selects_from_table_created_earlier_in_the_run(make_agent):
    llm = ScriptedLLM(
        [tool_call("run_query", sql=BY_PORT, title="Bytes per port")],
        lambda msgs: [
            tool_call(
                "run_query",
                sql=f"SELECT dport FROM {last_tool_result(msgs)['result_table']} WHERE total_bytes > 600000",
                title="big",
            )
        ],
        lambda msgs: [tool_call("show_table", result_table=last_tool_result(msgs)["result_table"])],
        [TextChunk("ok")],
    )
    agent = await make_agent(llm)
    events = await collect(agent, "big ports", scope=("flows",))
    d = next(e for e in events if isinstance(e, DisplayEvent))
    assert agent.fetch_rows(d.result_table)["rows"] == [[8443]]


def test_single_composed_authorizer_enforces_action_list_and_table_scope(query_runner, tmp_path, monkeypatch):
    """With the SELECT guard patched out, the one authorizer still rejects DDL/DML/ATTACH/PRAGMA
    and reads of Result Tables outside the readable set, while the CTAS and own-table reads work."""
    import sqlite3

    from flood_agent import queries

    monkeypatch.setattr(queries, "validate_select", lambda sql: sql)
    readable: set[str] = set()
    runner = query_runner(readable)

    def run(sql):
        return runner.run(sql, max_rows=1_000_000)

    own = table_made(run("SELECT dport FROM flows")).result_table  # CTAS into results still works
    other = table_made(run("SELECT dport FROM flows")).result_table
    readable.add(own)
    table_made(run(f"SELECT * FROM {own}"))
    assert isinstance(run(f"SELECT * FROM {other}"), Failed)
    for sql in [
        "SELECT 1) ; DROP TABLE flows; --",
        "SELECT 1) ; ATTACH DATABASE ':memory:' AS e; --",
        "SELECT 1) ; PRAGMA writable_schema=1; --",
        f"SELECT 1) ; DROP TABLE results.{own}; --",
        "SELECT 1) ; CREATE TABLE main.evil(a); --",
    ]:
        assert isinstance(run(sql), Failed)
    con = sqlite3.connect(databases_for_test(tmp_path).results_db)
    assert {r[0] for r in con.execute("SELECT name FROM sqlite_master")} >= {own, other}


def _physical(agent):
    import sqlite3

    con = sqlite3.connect(agent.databases.results_db)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        con.close()


async def test_expired_table_is_dropped_when_a_new_notebook_starts_not_on_a_later_cell(make_agent):
    clock = Clock()
    agent, llm, nb, name = await run_first(make_agent, clock=clock, result_ttl_ms=HOUR)
    clock.ms += HOUR + 1

    llm.steps = [[TextChunk("ok")]]
    await collect(agent, "same notebook", nb, scope=("flows",))
    assert name in _physical(agent)  # a cell run does not sweep

    llm.steps = [[TextChunk("ok")]]
    await collect(agent, "fresh start", scope=("flows",))
    assert name not in _physical(agent)
    with pytest.raises(Exception, match="expired"):
        agent.fetch_rows(name)  # dropped but still registered, so it reads as expired, not unknown


async def test_expired_table_is_dropped_at_app_startup(make_agent, build_agent):
    clock = Clock()
    agent, _, _, name = await run_first(make_agent, clock=clock, result_ttl_ms=HOUR)
    clock.ms += HOUR + 1
    assert name in _physical(agent)

    restarted = build_agent(ScriptedLLM(), clock=clock, result_ttl_ms=HOUR)

    assert name not in _physical(restarted)
