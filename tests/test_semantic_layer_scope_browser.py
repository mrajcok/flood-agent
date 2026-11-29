"""The Semantic Layer scope checkboxes in a real browser: ticking by hand and as the user types, "edited, not run", and
boxes that lock on an open page when a Cell above adds their table."""

from pathlib import Path

import pytest
from conftest import GatedLLM, ScriptedLLM, add_below, tool_call
from playwright.sync_api import expect
from test_cell_operations_browser import operate
from test_notebook_browser import open_new_notebook, write_prompt

from flood_agent.llm import TextChunk

REAL = Path(__file__).parent.parent / "semantic_layer.yaml"


@pytest.fixture
def semantic_layer_path() -> Path:
    """The shipped Semantic Layer: three tables."""
    return REAL


def test_a_ticked_box_is_run_and_locks_on_the_cells_below_until_the_cell_above_is_gone(live_page, build_agent):
    llm = ScriptedLLM([TextChunk("First answer.")])
    page = live_page(agent=build_agent(llm))
    first = open_new_notebook(page)
    add_below(page, "ai", first)
    second = page.locator(".cellblock").nth(1)
    ipfix = second.get_by_role("checkbox", name="IPFIX")
    expect(ipfix).to_be_enabled()
    ipfix.check()  # the second cell's own tick, kept while the table is inherited

    first.get_by_role("checkbox", name="IPFIX").check()
    write_prompt(first, "top ports")
    first.get_by_role("button", name="Run").click()
    expect(first.get_by_role("paragraph").filter(has_text="First answer.")).to_be_visible()
    assert llm.calls[0][-2]["content"].startswith("[Semantic Layer: flows]\n")

    # the open page re-reads what the cell below inherits
    expect(ipfix).to_be_disabled()
    expect(ipfix).to_be_checked()
    expect(second.get_by_text("added by [1]")).to_be_visible()

    expect(first.get_by_text("edited, not run")).to_have_count(0)
    first.get_by_role("checkbox", name="Diameter").check()
    expect(first.get_by_text("edited, not run")).to_be_visible()
    first.get_by_role("checkbox", name="Diameter").uncheck()
    expect(first.get_by_text("edited, not run")).to_have_count(0)

    page.reload()
    blocks = page.locator(".cellblock")
    expect(blocks.nth(1).get_by_text("added by [1]")).to_be_visible()
    operate(blocks.nth(0), "Delete cell")
    page.get_by_role("dialog").get_by_role("button", name="Delete", exact=True).click()
    expect(blocks).to_have_count(1)
    left = blocks.first.get_by_role("checkbox", name="IPFIX")
    expect(left).to_be_enabled()
    expect(left).to_be_checked()  # its own tick is still there
    expect(blocks.first.get_by_text("added by [1]")).to_be_hidden()


def box(cell, name):
    return cell.get_by_role("checkbox", name=name)


def test_typing_a_keyword_ticks_its_box_until_a_box_is_changed_by_hand(live_page, build_agent):
    page = live_page(agent=build_agent(ScriptedLLM()))
    cell = open_new_notebook(page)
    expect(box(cell, "IPFIX")).not_to_be_checked()

    write_prompt(cell, "top Flows by bytes")
    expect(box(cell, "IPFIX")).to_be_checked()
    expect(box(cell, "DNS metadata")).not_to_be_checked()
    cell.get_by_label("Prompt").blur()
    page.reload()
    expect(box(cell, "IPFIX")).to_be_checked()  # saved in the Draft

    box(cell, "IPFIX").uncheck()
    with page.expect_response("**/scope"):
        write_prompt(cell, "flows joined to dns")
    expect(box(cell, "IPFIX")).not_to_be_checked()
    expect(box(cell, "DNS metadata")).not_to_be_checked()
    page.reload()
    expect(box(cell, "IPFIX")).not_to_be_checked()
    expect(box(cell, "DNS metadata")).not_to_be_checked()


def hold_scope_requests(page) -> list:
    """Keep each scope request from reaching the server until the test lets it go (`continue_`)."""
    held = []
    page.route("**/scope", lambda route: held.append(route))  # a bound method is refused
    return held


def test_a_save_made_while_a_scope_request_is_out_keeps_its_ticks(live_page, build_agent):
    page = live_page(agent=build_agent(ScriptedLLM()))
    cell = open_new_notebook(page)
    held = hold_scope_requests(page)
    with page.expect_request("**/scope"):
        write_prompt(cell, "flows")
    cell.get_by_label("Prompt").blur()  # saves the Draft, after the request under way
    with page.expect_response("**/draft"):
        held[0].continue_()
    page.reload()

    expect(box(cell, "IPFIX")).to_be_checked()


def test_a_run_uses_the_boxes_as_submitted_and_no_scope_request_changes_them_after(live_page, build_agent):
    llm = ScriptedLLM([TextChunk("First answer.")], [TextChunk("Second answer.")])
    page = live_page(agent=build_agent(llm))
    cell = open_new_notebook(page)
    held = hold_scope_requests(page)

    write_prompt(cell, "flows")  # run before the request is made: it is dropped
    cell.get_by_label("Prompt").press("Shift+Enter")
    expect(cell.get_by_role("paragraph").filter(has_text="First answer.")).to_be_visible()
    page.wait_for_timeout(1000)  # well past the delay before a request
    assert held == []

    with page.expect_request("**/scope"):
        write_prompt(cell, "dns answers")
    cell.get_by_label("Prompt").press("Shift+Enter")  # run with the request under way: the Run waits, and wins
    held[0].continue_()
    expect(cell.get_by_role("paragraph").filter(has_text="Second answer.")).to_be_visible()
    page.reload()
    expect(box(cell, "DNS metadata")).not_to_be_checked()
    expect(cell.get_by_text("edited, not run")).to_have_count(0)
    assert not any("[Semantic Layer:" in m["content"] for call in llm.calls for m in call if m["role"] == "user")


def test_a_box_ticks_live_when_the_llm_adds_its_table_and_stays_ticked(live_page, build_agent):
    llm = GatedLLM([tool_call("add_to_scope", table="diameter")], [TextChunk("Added it.")])
    page = live_page(agent=build_agent(llm))
    cell = open_new_notebook(page)
    diameter = cell.get_by_role("checkbox", name="Diameter")
    write_prompt(cell, "timeouts per peer")
    cell.get_by_role("button", name="Run").click()

    expect(diameter).to_be_checked()  # while the Run is still going: the second LLM call waits for the gate
    expect(cell.get_by_role("button", name="Stop")).to_be_visible()
    expect(cell.get_by_role("checkbox", name="IPFIX")).not_to_be_checked()
    llm.gate.set()

    expect(cell.get_by_role("button", name="Run")).to_be_visible()
    expect(diameter).to_be_checked()
    expect(diameter).to_be_enabled()
    expect(cell.get_by_text("edited, not run")).to_have_count(0)
