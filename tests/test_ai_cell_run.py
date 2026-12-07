from conftest import ScriptedLLM, add_ai_cell, add_markdown_cell, displays_of, last_tool_result, run_of, tool_call

from flood_agent.ai_cell_context import parse_system_prompt
from flood_agent.catalog import CellRun
from flood_agent.events import DisplayEvent, TraceLive
from flood_agent.llm import TextChunk

SQL = "SELECT dport, SUM(bytes) AS total_bytes FROM flows GROUP BY dport ORDER BY total_bytes DESC"


async def test_an_ai_cell_run_starts_from_the_context_above_and_records_its_tables_against_its_cell_and_run(make_agent):
    llm = ScriptedLLM([TextChunk("Looking."), tool_call("run_query", sql=SQL, title="Ports")], [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    add_markdown_cell(agent, nb, "hi", send_to_ai=True)
    cell = add_ai_cell(agent, nb, prompt="ports please", scope=("flows",))

    [e async for e in agent.notebooks.run_cell(nb, cell)]

    first, second = llm.calls
    note, addition, prompt = first[1:]
    assert (note["content"], prompt["content"]) == ("[Markdown note] hi", "ports please")
    assert addition["content"].startswith("[Semantic Layer: flows]\n")
    run = run_of(agent, nb)
    assert [m["role"] for m in run["messages"]] == ["user", "user", "assistant", "tool", "assistant"]
    [table] = agent.tables.tables_of_run(cell, run["id"])
    assert table.owner == CellRun(cell, run["id"])
    # the Result Tables the system prompt lists are worked out again before every step
    assert table.name not in parse_system_prompt(first[0]["content"]).result_tables
    listed = parse_system_prompt(second[0]["content"]).result_tables
    assert f"- {table.name} (Ports): " in listed and "; from request: 'ports please'" in listed


async def test_a_table_renamed_before_the_step_that_shows_it_is_saved_is_shown_under_its_new_name(make_agent):
    def show_then_count(msgs):
        table = last_tool_result(msgs)["result_table"]
        spec = {"data": {"name": table}, "mark": "bar", "encoding": {"x": {"field": "dport", "type": "nominal"}}}
        return [tool_call("show_table", "a", result_table=table), tool_call("show_chart", "b", vega_lite_spec=spec),
                tool_call("run_count_query", "c", sql="SELECT COUNT(*) FROM flows", title="Flows")]

    agent = await make_agent(ScriptedLLM(
        [tool_call("run_query", sql=SQL, title="Ports")], show_then_count, [TextChunk("Done.")]))
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="ports please", scope=("flows",))
    shown = []
    async for e in agent.notebooks.run_cell(nb, cell):
        if isinstance(e, TraceLive) and e.entry.get("name") == "show_chart":  # the step's next call is under way
            [table] = agent.tables.tables_of_cell(cell)
            agent.tables.update(table.name, new_name="top_ports")
        elif isinstance(e, DisplayEvent):
            shown.append(e)

    assert [(e.kind, e.result_table) for e in shown] == [("table", "top_ports"), ("chart", "top_ports")]
    assert shown[1].spec is not None and shown[1].spec["data"] == {"url": "/api/results/top_ports/chart-rows"}
    assert [d["result_table"] for d in displays_of(agent, nb, cell)] == ["top_ports", "top_ports", None]
