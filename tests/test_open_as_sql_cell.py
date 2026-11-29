"""Open as SQL Cell: a Trace's Generated SQL becomes a SQL Cell just below its AI Cell, ready to run."""

import re

from conftest import ScriptedLLM, tool_call
from playwright.sync_api import expect
from test_notebook_page import new_notebook

from flood_agent.llm import TextChunk
from flood_agent.queries import split_limit

SQL = "SELECT dport FROM flows GROUP BY dport"


def test_the_cells_endpoint_takes_initial_sql_for_a_sql_cell(build_agent, web_client):
    client = web_client(build_agent(ScriptedLLM()))
    nb, first = new_notebook(client)
    added = client.post(f"/n/{nb}/cells", data={"kind": "sql", "after": first, "sql": SQL})
    assert added.status_code == 200 and 'data-kind="sql"' in added.text and SQL in added.text


def test_a_final_limit_becomes_the_new_cells_row_cap(build_agent):
    notebooks = build_agent(ScriptedLLM()).notebooks
    nb = notebooks.create_notebook()
    cell = notebooks.cell(nb, notebooks.add_cell(nb, "sql", sql=f"{SQL}\nlimit 5;\n"))
    assert (cell.draft.sql, cell.draft.settings.max_rows, cell.cannot_run()) == (SQL, 5, None)


def test_only_a_plain_final_limit_is_taken_off():
    for sql in (SQL, f"{SQL} LIMIT 5 OFFSET 10", f"{SQL} LIMIT 10, 5", f"{SQL} LIMIT 0", f"{SQL} -- limit 5",
                f"{SQL} LIMIT 5 -- limit 9", f"SELECT * FROM ({SQL} LIMIT 5)"):
        assert split_limit(sql) == (sql, None), sql


def test_open_as_sql_cell_inserts_a_runnable_cell_below_the_ai_cell(live_page, build_agent):
    llm = ScriptedLLM([tool_call("run_query", sql=SQL, title="t")], [TextChunk("Done.")])
    page = live_page(agent=build_agent(llm))
    page.get_by_role("button", name="New notebook").click()
    expect(page).to_have_url(re.compile(r"/n/\w+$"))
    ai = page.locator(".cellblock.ai")
    ai.get_by_label("Prompt").fill("go")
    ai.get_by_label("flows", exact=True).check()
    ai.get_by_role("button", name="Run").click()
    expect(ai.locator(".reply")).to_contain_text("Done.")
    calls = len(llm.calls)
    ai.locator("details.cell-trace > summary").click()
    ai.locator(".sql-label").get_by_role("button", name="Open as SQL Cell").click()
    cells = page.locator(".cellblock")
    expect(cells).to_have_count(2)
    sql_cell = cells.nth(1)
    expect(sql_cell).to_have_attribute("data-kind", "sql")
    expect(sql_cell.get_by_label("SQL")).to_have_value(SQL)
    sql_cell.get_by_role("button", name="Run").click()
    expect(sql_cell.locator(".output .display")).to_contain_text("8443")
    assert len(llm.calls) == calls  # no LLM

    # The footer has the same action.
    ai.locator(".cell-actions").get_by_role("button", name="Open as SQL Cell").click()
    expect(cells).to_have_count(3)
    expect(cells.nth(1).get_by_label("SQL")).to_have_value(SQL)
