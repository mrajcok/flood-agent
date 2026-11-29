"""The Semantic Layer scope checkboxes on the Notebook page (HTTP): what they show, what is saved in the Draft, and
what a Cell inherits from the Cells above."""

import re
import threading
import time
from pathlib import Path

import pytest
from conftest import ScriptedLLM, draft_of, tool_call
from test_notebook_page import SONNET, new_notebook
from test_notebooks import Slow

from flood_agent.llm import TextChunk

REAL = Path(__file__).parent.parent / "semantic_layer.yaml"


@pytest.fixture
def semantic_layer_path() -> Path:
    """The shipped Semantic Layer: three tables."""
    return REAL


@pytest.fixture
def app(build_agent, web_client):
    agent = build_agent(ScriptedLLM(*([TextChunk(f"Answer {n}.")] for n in range(1, 9))))
    return web_client(agent), agent


def form(*scope, prompt="hello", **fields):
    return {"prompt": prompt, "model": SONNET, "effort": "high", "max_rows": "1000", "scope": list(scope), **fields}


def run(client, nb, cell, *scope, **fields) -> str:
    """Run the Cell with these boxes ticked, as the page does; returns the finished Cell."""
    asked = client.post(f"/n/{nb}/cells/{cell}/run", data=form(*scope, **fields))
    assert asked.status_code == 200, asked.text
    client.get(f"/n/{nb}/cells/{cell}/stream")
    return client.get(f"/n/{nb}/cells/{cell}").text


def add_cell(client, nb) -> tuple[str, str]:
    """A new AI Cell at the end; returns (its id, its HTML)."""
    html = client.post(f"/n/{nb}/cells", data={"kind": "ai"}).text
    return re.search(r'data-cell-id="(\w+)"', html).group(1), html


def boxes(cell_html: str) -> dict[str, tuple[bool, bool, str]]:
    """Each checkbox of a Cell as served: label -> (ticked, locked, the note beside it)."""
    found = {}
    for box in re.findall(r'<label class="scope-box".*?</label>', cell_html, re.S):
        tag = re.search(r"<input[^>]*>", box).group(0)
        bare = re.sub(r'(?<![\w-]):?[\w-]+="[^"]*"', "", tag)  # drop attributes with values, leaving the bare ones
        label = re.search(r'<span class="scope-label">(.*?)</span>', box).group(1)
        note = re.search(r'<small[^>]*>(.*?)</small>', box, re.S).group(1).strip()
        found[label] = (" checked" in bare, " disabled" in bare, note)
    return found


UNTICKED = (False, False, "")


def test_a_new_ai_cell_shows_an_unticked_box_per_table_below_its_prompt(app):
    client, _ = app
    nb, _first = new_notebook(client)
    page = client.get(f"/n/{nb}").text

    assert boxes(page) == {"IPFIX": UNTICKED, "DNS metadata": UNTICKED, "Diameter": UNTICKED}
    assert page.index('class="cell-prompt') < page.index("Semantic layer:")


def test_ticked_boxes_are_saved_in_the_draft_with_the_changed_by_hand_flag(app):
    client, agent = app
    nb, cell = new_notebook(client)
    saved = client.post(f"/n/{nb}/cells/{cell}/draft", data=form("diameter", "flows", scope_manual="on"))

    assert saved.status_code == 204
    draft = draft_of(agent, nb, cell)
    assert draft["scope"] == ["flows", "diameter"] and draft["scope_manual"] is True  # in the layer's order
    assert boxes(client.get(f"/n/{nb}").text) == {
        "IPFIX": (True, False, ""), "DNS metadata": UNTICKED, "Diameter": (True, False, "")}
    client.post(f"/n/{nb}/cells/{cell}/draft", data=form())  # every box unticked
    assert draft_of(agent, nb, cell)["scope"] == [] and draft_of(agent, nb, cell)["scope_manual"] is False


def test_a_table_the_semantic_layer_does_not_describe_is_refused(app):
    client, agent = app
    nb, cell = new_notebook(client)
    refused = client.post(f"/n/{nb}/cells/{cell}/draft", data=form("secrets"))

    assert refused.status_code == 422 and "secrets" in refused.text
    assert draft_of(agent, nb, cell)["scope"] == []


def test_a_run_shows_its_scope_in_the_trace_line_and_a_changed_box_marks_the_cell_edited(app):
    client, _ = app
    nb, cell = new_notebook(client)
    done = run(client, nb, cell, "flows", "diameter")

    footer = done[done.index('class="trace-totals'):done.index("</summary>", done.index('class="trace-totals'))]
    assert "Semantic layer: IPFIX, Diameter" in footer
    assert "Added IPFIX, Diameter to scope" in done
    assert 'data-edited="false"' in done
    client.post(f"/n/{nb}/cells/{cell}/draft", data=form("flows"))
    assert 'data-edited="true"' in client.get(f"/n/{nb}/cells/{cell}").text
    bare = run(client, nb, cell)  # run with nothing ticked
    assert 'data-edited="false"' in bare and "rows &middot; 1 LLM call" in " ".join(bare.split())


def test_tables_added_above_show_ticked_and_locked_naming_the_cell_that_added_them(app):
    client, agent = app
    nb, first = new_notebook(client)
    run(client, nb, first, "flows")
    second, fresh = add_cell(client, nb)

    inherited = {"IPFIX": (True, True, "added by [1]"), "DNS metadata": UNTICKED, "Diameter": UNTICKED}
    assert boxes(fresh) == inherited
    done = run(client, nb, second, "diameter")
    assert boxes(done) == {**inherited, "Diameter": (True, False, "")}
    third, shown = add_cell(client, nb)
    assert boxes(shown) == {**inherited, "Diameter": (True, True, "added by [2]")}
    assert draft_of(agent, nb, third)["scope"] == []  # inherited tables are not the Cell's own


def test_a_cells_own_tick_is_kept_while_the_table_is_inherited(app):
    client, agent = app
    nb, above = new_notebook(client)
    below, _ = add_cell(client, nb)
    run(client, nb, below, "flows")
    done = run(client, nb, above, "flows") and client.get(f"/n/{nb}/cells/{below}").text

    assert boxes(done)["IPFIX"] == (True, True, "added by [2]")
    assert draft_of(agent, nb, below)["scope"] == ["flows"] and 'data-edited="false"' in done


def test_the_page_rereads_what_each_ai_cell_inherits_without_saving_a_draft(app):
    client, agent = app
    nb, first = new_notebook(client)
    second, _ = add_cell(client, nb)
    assert client.get(f"/n/{nb}/inherited-scope").json() == {first: {}, second: {}}
    run(client, nb, first, "flows")
    before = draft_of(agent, nb, second)

    assert client.get(f"/n/{nb}/inherited-scope").json() == {first: {}, second: {"flows": 1}}
    client.post(f"/n/{nb}/cells/{second}/move", data={"direction": "up"})
    assert client.get(f"/n/{nb}/inherited-scope").json() == {second: {}, first: {}}
    client.post(f"/n/{nb}/cells/{second}/move", data={"direction": "down"})
    client.post(f"/n/{nb}/cells/{first}/delete")
    assert client.get(f"/n/{nb}/inherited-scope").json() == {second: {}}
    assert draft_of(agent, nb, second) == before


def test_a_new_ai_cell_does_not_start_with_the_scope_last_run(app):
    client, agent = app
    nb, first = new_notebook(client)
    run(client, nb, first, "flows", scope_manual="on")
    other, _ = new_notebook(client)
    cell = re.search(r'data-cell-id="(\w+)"', client.get(f"/n/{other}").text).group(1)

    assert draft_of(agent, other, cell)["scope"] == [] and draft_of(agent, other, cell)["scope_manual"] is False


def test_a_table_the_llm_adds_ticks_its_box_as_the_run_streams_and_in_the_finished_cell(build_agent, web_client):
    llm = ScriptedLLM([tool_call("add_to_scope", table="dns_metadata")], [TextChunk("Done.")])
    client = web_client(build_agent(llm))
    nb, cell = new_notebook(client)
    running = client.post(f"/n/{nb}/cells/{cell}/run", data=form("flows", scope_manual="on")).text
    stream = client.get(f"/n/{nb}/cells/{cell}/stream").text
    done = client.get(f"/n/{nb}/cells/{cell}").text

    assert re.search(r'sse-swap="scope"', running)
    [ticking] = [m for m in stream.split("\n\n") if m.startswith("event: scope\n")]
    assert "dns_metadata" in ticking
    assert "Added DNS metadata to scope" in stream  # the live Trace
    assert boxes(done) == {"IPFIX": (True, False, ""), "DNS metadata": (True, False, ""), "Diameter": UNTICKED}
    assert "Added DNS metadata to scope" in done and "Semantic layer: IPFIX, DNS metadata" in done
    assert 'data-edited="false"' in done


def test_a_running_cells_boxes_are_locked_as_ticked(app):
    client, _ = app
    nb, cell = new_notebook(client)
    running = client.post(f"/n/{nb}/cells/{cell}/run", data=form("flows")).text

    assert boxes(running) == {"IPFIX": (True, True, ""), "DNS metadata": (False, True, ""),
                              "Diameter": (False, True, "")}


# --- the scope request: boxes that tick themselves ----------------------------------------------------------------


def typed(client, nb, cell, prompt) -> str:
    """The scope request the page sends while the prompt is edited; returns the checkbox fragment."""
    asked = client.post(f"/n/{nb}/cells/{cell}/scope", data={"prompt": prompt})
    assert asked.status_code == 200, asked.text
    return asked.text


def run_sql(client, nb, sql) -> str:
    """Add a SQL Cell at the end and Run it with this query; returns its id."""
    html = client.post(f"/n/{nb}/cells", data={"kind": "sql"}).text
    cell = re.search(r'data-cell-id="(\w+)"', html).group(1)
    assert client.post(f"/n/{nb}/cells/{cell}/run", data={"sql": sql, "max_rows": "10"}).status_code == 200
    client.get(f"/n/{nb}/cells/{cell}/stream")
    assert 'data-state="ok"' in client.get(f"/n/{nb}/cells/{cell}").text
    return cell


def test_the_scope_request_ticks_the_tables_the_prompt_calls_for_and_saves_the_draft(app):
    client, agent = app
    nb, cell = new_notebook(client)
    client.post(f"/n/{nb}/cells/{cell}/draft", data=form(max_rows="10"))
    fragment = typed(client, nb, cell, "NetFlow bytes per subscriber, ignoring overflow of gxe")

    assert boxes(fragment) == {"IPFIX": (True, False, ""), "DNS metadata": UNTICKED, "Diameter": (True, False, "")}
    draft = draft_of(agent, nb, cell)
    assert draft["scope"] == ["flows", "diameter"] and draft["scope_manual"] is False
    assert draft["prompt"].startswith("NetFlow bytes") and draft["max_rows"] == 10  # the other settings are kept
    assert boxes(typed(client, nb, cell, "dns answers")) == {  # it only adds
        "IPFIX": (True, False, ""), "DNS metadata": (True, False, ""), "Diameter": (True, False, "")}


def test_the_scope_request_adds_no_ticks_once_a_box_was_changed_by_hand(app):
    client, agent = app
    nb, cell = new_notebook(client)
    client.post(f"/n/{nb}/cells/{cell}/draft", data=form("diameter", scope_manual="on"))
    fragment = typed(client, nb, cell, "flows and dns")

    assert boxes(fragment) == {"IPFIX": UNTICKED, "DNS metadata": UNTICKED, "Diameter": (True, False, "")}
    draft = draft_of(agent, nb, cell)
    assert draft["scope"] == ["diameter"] and draft["scope_manual"] is True and draft["prompt"] == "flows and dns"


def test_inherited_boxes_stay_locked_and_are_not_ticked_as_the_cells_own(app):
    client, agent = app
    nb, first = new_notebook(client)
    run(client, nb, first, "flows")
    second, _ = add_cell(client, nb)

    for prompt in ("nothing to match", "flows by imsi"):
        assert boxes(typed(client, nb, second, prompt))["IPFIX"] == (True, True, "added by [1]")
    assert draft_of(agent, nb, second)["scope"] == ["diameter"]


@pytest.mark.generated_data
def test_the_sources_of_the_result_tables_above_are_ticked_when_a_cell_is_created_and_edited(app):
    client, agent = app
    nb, first = new_notebook(client)
    sql = run_sql(client, nb, "SELECT command_code FROM diameter")
    below, fresh = add_cell(client, nb)

    ticked = {"IPFIX": UNTICKED, "DNS metadata": UNTICKED, "Diameter": (True, False, "")}
    assert boxes(fresh) == ticked and draft_of(agent, nb, below)["scope"] == ["diameter"]
    assert boxes(typed(client, nb, below, "chart that per minute")) == ticked
    assert boxes(typed(client, nb, first, "chart that per minute"))["Diameter"] == UNTICKED  # not above it
    assert draft_of(agent, nb, first)["scope"] == []

    client.post(f"/n/{nb}/cells/{sql}/delete", data={"tables": "delete_rt"})
    _, after = add_cell(client, nb)
    assert boxes(after)["Diameter"] == UNTICKED  # a deleted table calls for nothing


@pytest.mark.generated_data
def test_a_new_ai_cell_does_not_tick_what_it_inherits_as_its_own(app):
    client, agent = app
    nb, first = new_notebook(client)
    run(client, nb, first, "diameter")
    run_sql(client, nb, "SELECT command_code FROM diameter")
    below, _ = add_cell(client, nb)

    assert draft_of(agent, nb, below)["scope"] == []


@pytest.mark.generated_data
def test_a_cell_gains_no_ticks_from_a_page_load_or_a_move_only_from_an_edit(app):
    client, agent = app
    nb, _first = new_notebook(client)
    below, _ = add_cell(client, nb)
    sql = run_sql(client, nb, "SELECT command_code FROM diameter")
    client.post(f"/n/{nb}/cells/{sql}/move", data={"direction": "up"})
    client.get(f"/n/{nb}")
    client.get(f"/n/{nb}/cells/{below}")

    assert draft_of(agent, nb, below)["scope"] == []
    assert boxes(typed(client, nb, below, ""))["Diameter"] == (True, False, "")


@pytest.mark.generated_data
def test_the_scope_request_is_refused_for_a_cell_that_is_not_an_ai_cell(app):
    client, _ = app
    nb, _first = new_notebook(client)
    sql = run_sql(client, nb, "SELECT command_code FROM diameter")

    assert client.post(f"/n/{nb}/cells/{sql}/scope", data={"prompt": "flows"}).status_code == 422


def test_a_scope_request_for_a_running_cell_is_refused_and_saves_nothing(build_agent, web_client):
    agent = build_agent(Slow())
    client = web_client(agent)
    nb, cell = new_notebook(client)
    client.post(f"/n/{nb}/cells/{cell}/run", data=form())
    reader = threading.Thread(target=lambda: client.get(f"/n/{nb}/cells/{cell}/stream"))
    reader.start()
    for _ in range(100):
        if agent.notebooks.running_cell(nb) == cell:
            break
        time.sleep(0.05)
    refused = client.post(f"/n/{nb}/cells/{cell}/scope", data={"prompt": "flows"})
    client.post(f"/n/{nb}/cells/{cell}/stop")
    reader.join(5)

    assert refused.status_code == 409
    draft = draft_of(agent, nb, cell)
    assert draft["prompt"] == "hello" and draft["scope"] == []
