"""The endpoint itself is tested in test_refresh_table.py."""

import re
import sqlite3
import threading
from contextlib import closing

from conftest import Clock, ScriptedLLM, last_tool_result, tool_call
from playwright.sync_api import expect
from test_chart_tooltip_browser import chart_script
from test_notebook_browser import run_in_new_notebook

from flood_agent.llm import TextChunk

RECENT = "SELECT sip, etime FROM flows WHERE etime > now() - 1500 ORDER BY etime"
HOUR = 3_600_000


def ask_for_recent_table(build_agent, live_page, monkeypatch, script=None):
    monkeypatch.setenv("FIXED_NOW_MS", "1700000003000")
    clock = Clock()
    llm = ScriptedLLM(*(script or [
        [tool_call("run_query", sql=RECENT, title="Recent")],
        lambda msgs: [tool_call("show_table", result_table=last_tool_result(msgs)["result_table"])],
        [TextChunk("Here you go.")],
    ]))
    agent = build_agent(llm, clock=clock)
    page = live_page(agent=agent)
    run_in_new_notebook(page, "recent flows", scope=("flows",))
    expect(page.locator(".reply", has_text=("Here you go." if script is None else "Here is the chart."))).to_be_visible()
    expect(page.locator(".cell-foot")).to_be_visible()  # the run is over: the cell no longer re-renders
    (table,) = agent.tables.names()
    return agent, clock, page, table


def test_refresh_updates_the_table_in_place_and_moves_its_as_of_time(build_agent, live_page, monkeypatch):
    agent, clock, page, _ = ask_for_recent_table(build_agent, live_page, monkeypatch)
    line = page.locator(".display .table-name")
    expect(page.locator(".display tbody tr")).to_have_count(2)
    expect(line.locator(".as-of")).to_have_text(re.compile(r"^as of \d"))  # filled in by the page's script
    first_as_of = line.locator(".as-of").inner_text()

    monkeypatch.setenv("FIXED_NOW_MS", "1700000003600")
    clock.ms += HOUR
    line.get_by_role("button", name="Refresh").click()

    expect(page.locator(".display tbody tr")).to_have_count(1)
    expect(page.get_by_text("(1 rows)")).to_be_visible()
    expect(line.locator(".as-of")).not_to_have_text(first_as_of)
    expect(line.locator(".expires")).to_have_text("expires in 1d")
    expect(line.get_by_role("button", name="Refresh")).to_be_enabled()


def test_refreshing_a_table_deleted_elsewhere_shows_it_as_expired(build_agent, live_page, monkeypatch):
    agent, _, page, table = ask_for_recent_table(build_agent, live_page, monkeypatch)
    expect(page.locator(".display tbody tr")).to_have_count(2)
    agent.tables.delete(table)
    page.locator(".display .table-name").get_by_role("button", name="Refresh").click()
    expect(page.locator(".display").get_by_text("expired", exact=True)).to_be_visible()


def test_paging_through_a_table_deleted_elsewhere_shows_it_as_expired(build_agent, live_page, monkeypatch):
    agent, _, page, table = ask_for_recent_table(build_agent, live_page, monkeypatch)
    expect(page.locator(".display tbody tr")).to_have_count(2)
    agent.tables.delete(table)
    page.locator(".display th").first.click()
    expect(page.locator(".display").get_by_text("expired", exact=True)).to_be_visible()


def test_the_control_is_disabled_while_a_refresh_runs(build_agent, live_page, monkeypatch):
    agent, _, page, _ = ask_for_recent_table(build_agent, live_page, monkeypatch)
    started, release, real = threading.Event(), threading.Event(), agent.queries.run

    def slow(*args, **kwargs):
        started.set()
        release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(agent.queries, "run", slow)
    button = page.locator(".display .table-name").get_by_role("button", name="Refresh")
    button.click()
    assert started.wait(5)
    expect(button).to_be_disabled()
    release.set()
    expect(button).to_be_enabled()


def test_a_failed_refresh_shows_a_plain_error_and_keeps_the_table(build_agent, live_page, monkeypatch):
    agent, _, page, table = ask_for_recent_table(build_agent, live_page, monkeypatch)
    with closing(sqlite3.connect(agent.tables.path)) as con, con:
        con.execute("UPDATE result_tables SET sql='DROP TABLE flows'")
    line = page.locator(".display .table-name")

    line.get_by_role("button", name="Refresh").click()

    expect(line.locator(".refresh-error")).to_contain_text("Only a single read-only SELECT")
    expect(page.locator(".display tbody tr")).to_have_count(2)
    expect(line.get_by_role("button", name="Refresh")).to_be_enabled()


def test_a_chart_reloads_its_rows_when_its_table_is_refreshed(build_agent, live_page, monkeypatch):
    script = chart_script(RECENT, "bar", {"x": {"field": "sip", "type": "nominal"}, "y": {"field": "etime", "type": "quantitative"}})
    _, _, page, _ = ask_for_recent_table(build_agent, live_page, monkeypatch, script)
    expect(page.locator(".display.chart canvas")).to_be_visible()
    button = page.locator(".display.chart .table-name").get_by_role("button", name="Refresh")

    with page.expect_request(lambda r: r.url.endswith("/chart-rows")):
        button.click()

    expect(page.locator(".display.chart canvas")).to_be_visible()


def test_the_table_info_line_hides_the_refresh_control_with_the_rest(build_agent, live_page, monkeypatch):
    _, _, page, _ = ask_for_recent_table(build_agent, live_page, monkeypatch)
    expect(page.get_by_role("button", name="Refresh")).to_be_visible()
    page.evaluate("document.body.classList.add('hide-tables')")
    expect(page.get_by_role("button", name="Refresh")).to_be_hidden()


def test_the_truncated_notice_follows_a_refresh(build_agent, live_page, monkeypatch):
    agent, _, page, _ = ask_for_recent_table(build_agent, live_page, monkeypatch)
    badge = page.locator(".display .badge-truncated")
    expect(page.locator(".display tbody tr")).to_have_count(2)
    expect(badge).to_be_hidden()
    with closing(sqlite3.connect(agent.tables.path)) as con, con:
        con.execute("UPDATE result_tables SET max_rows=1")  # the next run is cut to one row

    page.locator(".display .table-name").get_by_role("button", name="Refresh").click()

    expect(page.locator(".display tbody tr")).to_have_count(1)
    expect(badge).to_be_visible()
    expect(badge).to_have_text("truncated to 1")
