import re

from conftest import ScriptedLLM, tool_call
from playwright.sync_api import expect
from test_notebooks import SQL
from test_sql_cell_browser import add_sql_cell

from flood_agent.cell import (
    AiCell,
    AiDraft,
    AiRunSettings,
    LatestAiRun,
    LatestSqlRun,
    SqlCell,
    SqlDraft,
    SqlRunSettings,
)
from flood_agent.llm import TextChunk

# Assigns a Draft to a Cell's Alpine state, then reads back the state the page holds (it may adjust some, as the
# Effort follows the model) and what its live `edited` answers for it.
ASSIGN_AND_READ = """(el, [draft, fields]) => {
  const data = Alpine.$data(el);
  Object.assign(data, draft);
  return { state: Object.fromEntries(fields.map(f => [f, data[f]])), edited: data.edited, ran: data.ran };
}"""


def open_notebook(page):
    page.get_by_role("button", name="New notebook").click()
    expect(page).to_have_url(re.compile(r"/n/\w+$"))
    return page.locator(".cellblock.ai").first


def test_editing_a_ran_cell_shows_the_badge_until_it_is_back_to_what_ran(live_page, build_agent):
    page = live_page(agent=build_agent(ScriptedLLM([TextChunk("Old answer.")])))
    cell = open_notebook(page)
    cell.get_by_label("Prompt").fill("original")
    cell.get_by_role("button", name="Run").click()
    expect(cell.locator(".reply")).to_contain_text("Old answer.")
    badge = cell.get_by_text("edited, not run")
    expect(badge).to_be_hidden()

    cell.get_by_label("Prompt").fill("original, edited")
    expect(badge).to_be_visible()
    expect(cell.locator(".reply")).to_contain_text("Old answer.")  # the old output stays
    cell.get_by_label("Prompt").fill("original")
    expect(badge).to_be_hidden()
    cell.get_by_label("Prompt").fill("  original  ")
    expect(badge).to_be_hidden()  # extra spaces are not an edit
    cell.get_by_label("Prompt").fill("orig inal")
    expect(badge).to_be_visible()  # a space inside a word is


def test_a_rerun_lists_the_earlier_tables_collapsed_and_delete_all_clears_them(live_page, build_agent):
    llm = ScriptedLLM(
        [tool_call("run_query", sql=SQL, title="First")], [TextChunk("one")],
        [tool_call("run_query", sql=SQL, title="Second")], [TextChunk("two")])
    page = live_page(agent=build_agent(llm))
    cell = open_notebook(page)
    cell.get_by_label("Prompt").fill("ports")
    cell.get_by_label("flows", exact=True).check()
    cell.get_by_role("button", name="Run").click()
    expect(cell.locator(".reply")).to_contain_text("one")
    expect(cell.get_by_text("Tables from earlier runs")).to_have_count(0)
    cell.get_by_label("Prompt").fill("ports again")
    cell.get_by_role("button", name="Run").click()
    expect(cell.locator(".reply")).to_contain_text("two")

    line = cell.get_by_text("Tables from earlier runs (1)")
    expect(line).to_be_visible()
    expect(cell.get_by_role("button", name=re.compile("Delete all"))).to_be_hidden()  # collapsed
    line.click()
    expect(cell.locator(".earlier-tables .table-name .name")).to_have_count(1)
    cell.get_by_role("button", name=re.compile("Delete all")).click()
    expect(cell.get_by_text("Tables from earlier runs")).to_have_count(0)


def _effort(value):
    return value or None  # the page holds "" for no Effort


def test_the_pages_live_edited_check_agrees_with_the_ai_cell_module(live_page, build_agent):
    page = live_page(agent=build_agent(ScriptedLLM([TextChunk("Answer.")])))
    cell = open_notebook(page)
    cell.get_by_label("Prompt").fill("top ports")
    cell.get_by_role("button", name="Run").click()
    expect(cell.locator(".cell-foot")).to_be_visible()  # the finished cell, which holds what ran
    ran = cell.evaluate("el => Alpine.$data(el).ran")

    drafts = [
        {},
        {"prompt": "  top \n ports "},
        {"prompt": "top port"},
        {"prompt": "top ports", "model": "anthropic/claude-sonnet-5.5"},
        {"model": ran["model"], "effort": "low"},
        {"effort": ""},
        {"effort": ran["effort"], "maxRows": 50},
        {"maxRows": str(ran["max_rows"])},
        {"maxRows": ran["max_rows"], "scope": ["flows"]},
        {"scope": []},
    ]
    fields = ["prompt", "model", "effort", "maxRows", "scope"]
    answers = set()
    for draft in drafts:
        seen = cell.evaluate(ASSIGN_AND_READ, [draft, fields])
        s, r = seen["state"], seen["ran"]
        expected = AiCell("c", "nb", AiDraft(s["prompt"], AiRunSettings(
            s["model"], _effort(s["effort"]), int(s["maxRows"]), tuple(s["scope"]))), LatestAiRun("r", r["prompt"], AiRunSettings(
                r["model"], _effort(r["effort"]), int(r["max_rows"]), tuple(r["scope"])))).edited
        assert seen["edited"] == expected, (draft, s, r)
        answers.add(expected)
    assert answers == {True, False}


def test_the_pages_live_edited_check_agrees_with_the_sql_cell_module(live_page, build_agent):
    cell = add_sql_cell(live_page(agent=build_agent(ScriptedLLM())))
    cell.get_by_label("SQL", exact=True).fill("SELECT 1 AS one")
    cell.get_by_role("button", name="Run").click()
    expect(cell.locator(".sql-status")).to_be_visible()
    ran = cell.evaluate("el => Alpine.$data(el).ran")

    drafts = [
        {},
        {"sql": "SELECT   1\nAS one  "},
        {"sql": "SELECT 2 AS one"},
        {"sql": "SELECT 1 AS one", "command": "SHOW TABLES"},
        {"command": "DESCRIBE TABLE", "tbl": "flows"},
        {"command": "", "tbl": "", "maxRows": 50},
        {"maxRows": str(ran["max_rows"])},
    ]
    fields = ["sql", "command", "tbl", "maxRows"]
    answers = set()
    for draft in drafts:
        seen = cell.evaluate(ASSIGN_AND_READ, [draft, fields])
        s, r = seen["state"], seen["ran"]
        expected = SqlCell("c", "nb", SqlDraft(s["sql"], SqlRunSettings(int(s["maxRows"]), s["command"]), s["tbl"]),
                           LatestSqlRun("r", r["statement"], SqlRunSettings(int(r["max_rows"]), r["command"]))).edited
        assert seen["edited"] == expected, (draft, s, r)
        answers.add(expected)
    assert answers == {True, False}
