"""The Semantic Layer scope checkboxes in a real browser: ticking by hand, "edited, not run", and boxes that lock on
an open page when a Cell above adds their table."""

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
