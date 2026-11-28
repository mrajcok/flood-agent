"""The SQL Cell time picker in a real browser: the Time button, a chip per TIMESTAMP literal, and the popup."""

import re

from conftest import ScriptedLLM
from playwright.sync_api import expect
from test_sql_cell_browser import add_sql_cell

RANGE = "SELECT dport FROM flows\nWHERE etime >= TIMESTAMP '2026-01-01' AND etime < timestamp '2026-01-08T12:30Z'"


def open_cell(live_page, build_agent, sql="", **page_args):
    page = live_page(agent=build_agent(ScriptedLLM()), **page_args)
    cell = add_sql_cell(page)
    if sql:
        cell.get_by_label("SQL", exact=True).fill(sql)
    return page, cell


def popup(cell):
    return cell.get_by_role("dialog", name="Pick a time")


def test_each_literal_has_a_chip_that_follows_the_sql(live_page, build_agent):
    _, cell = open_cell(live_page, build_agent, RANGE)
    chips = cell.locator(".time-chip")
    expect(chips).to_have_text(["📅 etime >= 2026-01-01", "📅 etime < 2026-01-08T12:30Z"])
    cell.get_by_label("SQL", exact=True).fill("SELECT dport FROM flows")
    expect(chips).to_have_count(0)
    cell.get_by_label("SQL", exact=True).fill(RANGE)
    cell.get_by_label("Command").select_option("SHOW TABLES")
    expect(chips.first).to_be_hidden()
    expect(cell.get_by_role("button", name="Time", exact=True)).to_be_hidden()


def test_picking_a_day_and_time_rewrites_only_that_literal_and_saves_without_running(live_page, build_agent):
    # A zone where a browser-local reading of the picked time would change it, and where it falls in a DST gap.
    page, cell = open_cell(live_page, build_agent, RANGE, timezone="America/New_York")
    cell.locator(".time-chip").nth(1).click()
    pick = popup(cell)
    expect(pick).to_contain_text("UTC")
    expect(pick.locator(".tp-month")).to_have_text("2026-01")
    expect(pick.get_by_label("Time of day")).to_have_value("12:30")
    expect(pick.get_by_role("button", name="2026-01-08")).to_have_attribute("aria-pressed", "true")
    for _ in range(2):
        pick.get_by_role("button", name="Next month").click()
    pick.get_by_role("button", name="2026-03-08").click()
    pick.get_by_label("Time of day").fill("02:30")
    expect(cell.get_by_label("SQL", exact=True)).to_have_value(RANGE)  # nothing changes before Apply
    with page.expect_response(re.compile(r"/draft$")):
        pick.get_by_role("button", name="Apply").click()

    rewritten = RANGE.replace("2026-01-08T12:30Z", "2026-03-08 02:30")
    expect(cell.get_by_label("SQL", exact=True)).to_have_value(rewritten)
    expect(pick).to_be_hidden()
    expect(cell.locator(".gutter .num")).to_have_text("[ ]")
    page.reload()
    expect(cell.get_by_label("SQL", exact=True)).to_have_value(rewritten)


def test_applying_marks_a_cell_that_has_run_as_edited(live_page, build_agent):
    _, cell = open_cell(live_page, build_agent, "SELECT dport FROM flows WHERE etime >= TIMESTAMP '2020-01-01'")
    cell.get_by_role("button", name="Run").click()
    expect(cell.locator(".gutter .num")).to_have_text("[1]")
    cell.locator(".time-chip").click()
    popup(cell).get_by_role("button", name="2020-01-02").click()
    popup(cell).get_by_label("Time of day").press("Enter")

    expect(cell.get_by_label("SQL", exact=True)).to_have_value("SELECT dport FROM flows WHERE etime >= TIMESTAMP '2020-01-02'")
    expect(cell.locator(".sql-status .edited")).to_be_visible()
    expect(cell.locator(".gutter .num")).to_have_text("[1]")


def test_escape_and_clicking_outside_leave_the_sql_alone(live_page, build_agent):
    page, cell = open_cell(live_page, build_agent, RANGE)
    for cancel in (lambda: page.keyboard.press("Escape"), lambda: page.locator("h1").click()):
        cell.locator(".time-chip").first.click()
        popup(cell).get_by_role("button", name="2026-01-05").click()
        cancel()
        expect(popup(cell)).to_be_hidden()
        expect(cell.get_by_label("SQL", exact=True)).to_have_value(RANGE)


def test_a_time_that_cannot_be_read_cannot_be_applied(live_page, build_agent):
    _, cell = open_cell(live_page, build_agent, RANGE)
    cell.locator(".time-chip").first.click()
    popup(cell).get_by_label("Time of day").fill("25:00")
    expect(popup(cell).get_by_role("button", name="Apply")).to_be_disabled()
    popup(cell).get_by_label("Time of day").press("Enter")
    expect(popup(cell)).to_be_visible()
    expect(cell.get_by_label("SQL", exact=True)).to_have_value(RANGE)


def test_the_time_button_inserts_a_literal_at_the_cursor_starting_from_today_in_utc(live_page, build_agent):
    page, cell = open_cell(live_page, build_agent, "SELECT dport FROM flows WHERE etime >= ")
    today = page.evaluate("() => new Date().toISOString().slice(0, 10)")
    cell.get_by_role("button", name="Time", exact=True).click()
    expect(popup(cell).get_by_label("Time of day")).to_have_value("00:00")
    expect(popup(cell).get_by_role("button", name=today)).to_have_attribute("aria-pressed", "true")
    expect(cell.get_by_label("SQL", exact=True)).to_have_value("SELECT dport FROM flows WHERE etime >= ")
    popup(cell).get_by_role("button", name="Apply").click()

    expect(cell.get_by_label("SQL", exact=True)).to_have_value(
        f"SELECT dport FROM flows WHERE etime >= TIMESTAMP '{today} 00:00'")
    expect(cell.locator(".time-chip")).to_have_count(1)


def test_a_malformed_literal_is_marked_and_apply_replaces_it(live_page, build_agent):
    page, cell = open_cell(live_page, build_agent, "SELECT dport FROM flows WHERE etime >= TIMESTAMP '2026-13-01'")
    today = page.evaluate("() => new Date().toISOString().slice(0, 10)")
    chip = cell.locator(".time-chip")
    expect(chip).to_have_text(re.compile("^⚠.*2026-13-01$"))
    chip.click()
    popup(cell).get_by_role("button", name="Apply").click()

    expect(cell.get_by_label("SQL", exact=True)).to_have_value(
        f"SELECT dport FROM flows WHERE etime >= TIMESTAMP '{today} 00:00'")
    expect(chip).to_have_text(re.compile("^📅"))


def test_editing_the_sql_closes_the_popup(live_page, build_agent):
    _, cell = open_cell(live_page, build_agent, RANGE)
    cell.locator(".time-chip").first.click()
    cell.get_by_label("SQL", exact=True).focus()
    cell.get_by_label("SQL", exact=True).press_sequentially(" ")
    expect(popup(cell)).to_be_hidden()


def test_escape_and_apply_return_focus_to_the_chip(live_page, build_agent):
    page, cell = open_cell(live_page, build_agent, RANGE)
    chip = cell.locator(".time-chip").first
    chip.press("Enter")
    page.keyboard.press("Escape")
    expect(chip).to_be_focused()
    chip.press("Enter")
    popup(cell).get_by_label("Time of day").press("Enter")
    expect(popup(cell)).to_be_hidden()
    expect(chip).to_be_focused()
