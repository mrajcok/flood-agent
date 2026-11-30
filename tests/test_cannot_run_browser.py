"""A SQL Cell's Run button, which mirrors some of `SqlCell.cannot_run` as the user types (cell_sql.html, `runnable`)."""

import pytest
from conftest import ScriptedLLM
from playwright.sync_api import expect
from test_sql_cell_browser import add_sql_cell

from flood_agent.cell import SqlCell, SqlDraft, SqlRunSettings

# The reasons the page checks as the user types; the server alone checks the rest on Run.
MIRRORED = {"Write some SQL to run", "Pick a table to describe"}

DRAFTS = [  # (sql, command, table)
    ("", "", ""),
    ("  \n\t", "", ""),
    ("SELECT 1", "", ""),
    ("SHOW TABLES", "", ""),
    ("SELECT dport FROM flows LIMIT 5", "", ""),
    ("", "SHOW TABLES", ""),
    ("", "DESCRIBE TABLE", ""),
    ("", "DESCRIBE TABLE", "flows"),
    ("SELECT 1", "DESCRIBE TABLE", ""),
]


@pytest.mark.parametrize("sql, command, table", DRAFTS)
def test_the_run_button_is_disabled_exactly_for_the_reasons_the_page_mirrors(live_page, build_agent, sql, command, table):
    cell = add_sql_cell(live_page(agent=build_agent(ScriptedLLM())))
    cell.evaluate("(el, d) => Object.assign(Alpine.$data(el), d)", {"sql": sql, "command": command, "tbl": table})
    reason = SqlCell("c", "nb", SqlDraft(sql, SqlRunSettings(1000, command), table), None).cannot_run()

    run = cell.get_by_role("button", name="Run")
    if reason in MIRRORED:
        expect(run).to_be_disabled()
    else:
        expect(run).to_be_enabled()
