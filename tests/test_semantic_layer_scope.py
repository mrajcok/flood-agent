"""Semantic Layer scope (ADR 0007), at the Notebook Run seam: what an AI Cell's Run sends the LLM for the tables
ticked on it and those the Cells above added."""

import shutil
from dataclasses import replace
from pathlib import Path

import pytest
from conftest import ScriptedLLM, add_ai_cell, all_telemetry_values, latest_run

from flood_agent.llm import TextChunk
from flood_agent.semantic_layer import SemanticLayer

REAL = Path(__file__).parent.parent / "semantic_layer.yaml"


@pytest.fixture
def semantic_layer_path(tmp_path) -> Path:
    """A copy of the shipped Semantic Layer (all three tables), which a test may edit."""
    return Path(shutil.copy(REAL, tmp_path / "semantic_layer.yaml"))


@pytest.fixture
async def agent_and_llm(make_agent):
    llm = ScriptedLLM(*([TextChunk(f"Answer {n}.")] for n in range(1, 9)))
    return await make_agent(llm), llm


async def run(agent, nb, cell):
    return [e async for e in agent.notebooks.run_cell(nb, cell)]


def set_scope(agent, nb, cell, *tables):
    draft = agent.notebooks.cell(nb, cell).draft
    agent.notebooks.save_draft(nb, cell, replace(draft, settings=replace(draft.settings, scope=tables)))


def additions(messages) -> list[str]:
    return [m["content"] for m in messages
            if m["role"] == "user" and m["content"].startswith("[Semantic Layer:")]


async def test_the_system_prompt_is_the_same_whatever_the_scope_and_holds_no_tables_own_schema(agent_and_llm):
    agent, llm = agent_and_llm
    for scope in ((), ("flows",), ("flows", "dns_metadata", "diameter")):
        nb = agent.notebooks.create_notebook()
        await run(agent, nb, add_ai_cell(agent, nb, prompt="q", scope=scope))
    systems = {call[0]["content"] for call in llm.calls}
    assert len(systems) == 1
    prompt = systems.pop()
    layer = SemanticLayer(REAL)
    assert f"# Semantic Layer\n{layer.shared_part()}\n# Result Tables\n" in prompt
    for table in layer.table_names():
        assert layer.table_section(table) not in prompt
    assert "\nmetrics:\n" not in prompt
    said = " ".join(prompt.split())
    assert "`[Semantic Layer: <tables>]` message or from add_to_scope" in said
    assert "A table must be in the conversation before you query it" in said


async def test_the_ticked_tables_are_sent_as_one_message_just_before_the_prompt(agent_and_llm):
    agent, llm = agent_and_llm
    nb = agent.notebooks.create_notebook()
    await run(agent, nb, add_ai_cell(agent, nb, prompt="top ports", scope=("dns_metadata", "flows")))
    body = SemanticLayer(REAL).addition(["flows", "dns_metadata"], [])
    assert llm.calls[0][1:] == [
        {"role": "user", "content": f"[Semantic Layer: flows, dns_metadata]\n{body}"},
        {"role": "user", "content": "top ports"},
    ]


async def test_nothing_ticked_sends_no_addition(agent_and_llm):
    agent, llm = agent_and_llm
    nb = agent.notebooks.create_notebook()
    await run(agent, nb, add_ai_cell(agent, nb, prompt="hello"))
    assert llm.calls[0][1:] == [{"role": "user", "content": "hello"}]


async def test_a_cell_below_gets_the_addition_from_history_and_repeats_no_inherited_table(agent_and_llm):
    agent, llm = agent_and_llm
    nb = agent.notebooks.create_notebook()
    await run(agent, nb, add_ai_cell(agent, nb, prompt="one", scope=("flows",)))
    await run(agent, nb, add_ai_cell(agent, nb, prompt="two", scope=("flows",)))
    await run(agent, nb, add_ai_cell(agent, nb, prompt="three", scope=("flows", "diameter")))
    first = additions(llm.calls[0])
    assert additions(llm.calls[1]) == first  # nothing added twice
    third = additions(llm.calls[2])
    assert third[:1] == first and len(third) == 2
    assert third[1].startswith("[Semantic Layer: diameter]\n")
    assert llm.calls[2][-2:] == [{"role": "user", "content": third[1]}, {"role": "user", "content": "three"}]


async def test_a_join_metric_arrives_with_the_last_of_its_tables_and_not_before(agent_and_llm):
    agent, llm = agent_and_llm
    nb = agent.notebooks.create_notebook()
    await run(agent, nb, add_ai_cell(agent, nb, prompt="one", scope=("flows",)))
    await run(agent, nb, add_ai_cell(agent, nb, prompt="two", scope=("dns_metadata",)))
    flows, dns = additions(llm.calls[1])
    assert "flows_dns_join" not in flows and "flows_dns_join:" in dns
    assert "flows_subscriber_join" not in flows + dns
    assert "bits_per_second:" in flows and "bits_per_second:" not in dns


async def test_only_what_the_cells_above_added_in_their_current_runs_is_inherited(agent_and_llm):
    agent, llm = agent_and_llm
    nb = agent.notebooks.create_notebook()
    above = add_ai_cell(agent, nb, prompt="one", scope=("flows",))
    below = add_ai_cell(agent, nb, prompt="two", scope=("flows",))
    await run(agent, nb, below)  # before the Cell above has run: it adds flows itself
    assert [m["content"].split("\n")[0] for m in llm.calls[-1][1:]] == ["[Semantic Layer: flows]", "two"]
    await run(agent, nb, above)
    set_scope(agent, nb, above)  # a Draft is not inherited from: the Run still has flows
    await run(agent, nb, below)
    assert [m["content"].split("\n")[0] for m in llm.calls[-1][1:]] == [
        "[Semantic Layer: flows]", "one", "Answer 2.", "two"]
    await run(agent, nb, above)  # now its current Run adds nothing
    await run(agent, nb, below)
    assert [m["content"].split("\n")[0] for m in llm.calls[-1][1:]] == [
        "one", "Answer 4.", "[Semantic Layer: flows]", "two"]


async def test_changing_a_cells_scope_and_rerunning_it_makes_the_cells_below_stale(agent_and_llm):
    agent, _ = agent_and_llm
    nb = agent.notebooks.create_notebook()
    above = add_ai_cell(agent, nb, prompt="one", scope=("flows",))
    below = add_ai_cell(agent, nb, prompt="two")
    await run(agent, nb, above)
    await run(agent, nb, below)
    assert not agent.notebooks.cell(nb, above).edited
    set_scope(agent, nb, above, "flows", "diameter")
    assert agent.notebooks.cell(nb, above).edited
    assert agent.notebooks.stale_ids(nb) == []
    await run(agent, nb, above)
    assert not agent.notebooks.cell(nb, above).edited
    assert agent.notebooks.stale_ids(nb) == [below]


async def test_editing_the_semantic_layer_changes_no_history_and_makes_no_cell_stale(make_agent, semantic_layer_path):
    llm = ScriptedLLM([TextChunk("A.")], [TextChunk("B.")])
    first = await make_agent(llm)
    nb = first.notebooks.create_notebook()
    above = add_ai_cell(first, nb, prompt="one", scope=("flows",))
    below = add_ai_cell(first, nb, prompt="two")
    await run(first, nb, above)
    await run(first, nb, below)
    sent = additions(llm.calls[1])
    await first.aclose()

    semantic_layer_path.write_text(REAL.read_text().replace("Source port", "EDITED port"))
    later = ScriptedLLM([TextChunk("C.")])
    again = await make_agent(later)
    assert again.notebooks.stale_ids(nb) == []
    await run(again, nb, below)
    assert additions(later.calls[0]) == sent and "EDITED" not in sent[0]


@pytest.mark.generated_data
async def test_no_telemetry_value_reaches_the_llm_through_an_addition(agent_and_llm, telemetry_db):
    agent, llm = agent_and_llm
    nb = agent.notebooks.create_notebook()
    await run(agent, nb, add_ai_cell(agent, nb, prompt="q", scope=("flows", "dns_metadata", "diameter")))
    sent = llm.all_sent_text()
    curated = REAL.read_text()  # the YAML's own examples are hand-written, and may happen to match a record
    assert [v for v in all_telemetry_values(telemetry_db) if len(v) >= 7 and v in sent and v not in curated] == []


async def test_the_run_records_the_scope_and_the_trace_shows_what_was_added(agent_and_llm):
    agent, _ = agent_and_llm
    nb = agent.notebooks.create_notebook()
    first = add_ai_cell(agent, nb, prompt="one", scope=("flows",))
    second = add_ai_cell(agent, nb, prompt="two", scope=("flows", "diameter"))
    await run(agent, nb, first)
    await run(agent, nb, second)
    record = latest_run(agent, nb, second)
    assert record["settings"]["scope"] == ["flows", "diameter"]  # the ticked tables
    assert record["added_tables"] == ["diameter"]  # what the history gained
    [entry] = [e for e in record["trace"]["entries"] if e["kind"] == "scope_added"]
    assert entry["tables"] == ["diameter"] and entry["labels"] == ["Diameter"]
    assert entry["message"] == record["messages"][0]["content"]
