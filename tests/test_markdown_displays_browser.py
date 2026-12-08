from conftest import ScriptedLLM
from playwright.sync_api import expect
from test_markdown_displays import answer_with_table_and_chart


def ran_page(live_page, build_agent):
    page = live_page(agent=build_agent(ScriptedLLM(*answer_with_table_and_chart())))
    page.get_by_role("button", name="New notebook").click()
    page.get_by_placeholder("Write a prompt").fill("top ports")
    page.get_by_label("flows", exact=True).check()
    page.get_by_role("button", name="Run").click()
    expect(page.locator(".cellblock.ai .display.chart").first).to_be_visible()
    expect(page.get_by_role("button", name="Copy to Markdown Cell")).to_be_visible()
    return page


def test_copy_offers_to_save_then_embeds_live_displays_that_follow_the_rename(live_page, build_agent):
    page = ran_page(live_page, build_agent)
    page.get_by_role("button", name="Copy to Markdown Cell").click()
    offer = page.get_by_role("group", name="Save tables")
    expect(offer).to_be_visible()
    offer.locator("input").fill("top_ports")
    offer.get_by_role("button", name="Copy").click()

    md = page.locator(".cellblock.markdown")
    expect(md.get_by_text("Port 8443 moved most.")).to_be_visible()
    expect(md.get_by_label("Send to AI")).not_to_be_checked()
    expect(md.locator(".display table")).to_contain_text("8443")
    expect(md.locator(".display.chart canvas, .display.chart svg.marks").first).to_be_visible()
    expect(md.locator(".table-name .name").first).to_have_text("top_ports")

    page.reload()
    expect(page.locator(".cellblock.markdown .display table")).to_contain_text("8443")
    expect(page.locator(".cellblock.ai .table-name .name").first).to_have_text("top_ports")  # the AI Cell followed too


def test_every_open_display_of_a_table_follows_its_rename(live_page, build_agent):
    page = ran_page(live_page, build_agent)
    ai, md = page.locator(".cellblock.ai"), page.locator(".cellblock.markdown")
    page.get_by_role("button", name="Copy to Markdown Cell").click()
    offer = page.get_by_role("group", name="Save tables")
    offer.locator("input").fill("top_ports")
    offer.get_by_role("button", name="Copy").click()
    names = page.locator(".display .table-name .name")
    expect(names).to_have_text(["top_ports"] * 4)  # saving it renamed it: a table and a chart in each Cell
    expect(ai.locator(".table-name .expires").first).to_have_text("expires in 30d")

    md.locator(".table-name .edit").first.click()
    md.get_by_label("Table name (SQL)").first.fill("busy_ports")
    md.get_by_role("button", name="Save", exact=True).first.click()
    expect(names).to_have_text(["busy_ports"] * 4)

    ai.locator(".display th").first.click()
    expect(ai.locator(".display th").first).to_have_attribute("aria-sort", "ascending")
    chart = ai.locator(".display.chart")
    with page.expect_response("**/api/results/busy_ports/chart-rows") as rows:
        chart.get_by_role("button", name="Refresh").click()
    assert rows.value.ok
    expect(page.get_by_text("this result has been deleted").locator("visible=true")).to_have_count(0)


def test_a_deleted_table_shows_expired_in_the_embedded_display(live_page, build_agent):
    page = ran_page(live_page, build_agent)
    page.get_by_role("button", name="Copy to Markdown Cell").click()
    page.get_by_role("group", name="Save tables").get_by_role("button", name="Copy").click()
    md = page.locator(".cellblock.markdown")
    expect(md.locator(".display table")).to_contain_text("8443")
    first = md.locator(".display").first
    first.get_by_role("button", name="Delete rt_", exact=False).first.click()
    first.get_by_role("button", name="Delete", exact=True).click()
    expect(md.get_by_text("expired").first).to_be_visible()
    page.reload()
    expect(page.locator(".cellblock.markdown").get_by_text("expired").first).to_be_visible()
