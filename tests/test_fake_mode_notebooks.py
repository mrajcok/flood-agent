"""Fake Mode in AI Cells: Canned Prompts run per cell; a follow-up needs its parent in an AI Cell above."""

import json
import re
from pathlib import Path

import pytest
from conftest import (
    RANDOM_NAMES,
    SHIPPED_SEMANTIC_LAYER,
    add_ai_cell,
    canned_params,
    cell_ids,
    failed_tool_calls,
    latest_run,
    leakable_values,
)

from flood_agent.events import DisplayEvent, TextDelta, TraceReady, TurnError
from flood_agent.fake_llm import Call, CannedPrompt, FakeClient, Step, load_canned_prompts, parent_of
from flood_agent.model_choices import NO_MODEL

CANNED = load_canned_prompts()
FAKE_CAP = 20_000


@pytest.fixture
def semantic_layer_path() -> Path:
    """The shipped Semantic Layer: the Canned Prompts add its tables to their scope."""
    return SHIPPED_SEMANTIC_LAYER


async def run(agent, nb, cell):
    return [ev async for ev in agent.notebooks.run_cell(nb, cell)]


def text(events) -> str:
    return "".join(e.text for e in events if isinstance(e, TextDelta))


async def fake_agent(make_agent):
    agent = await make_agent(FakeClient(CANNED, chunk_delay_s=0))
    return agent, agent.notebooks.create_notebook()


def follow_up():
    f = next(c for c in CANNED if c.after)
    return f, parent_of(f, CANNED)


async def test_a_follow_up_with_no_parent_above_says_to_run_it_first_in_an_ai_cell_above(make_agent):
    agent, nb = await fake_agent(make_agent)
    f, parent = follow_up()
    cell = add_ai_cell(agent, nb, prompt=f.prompt, model=NO_MODEL)

    events = await run(agent, nb, cell)

    assert f"Fake Mode: run *{parent.prompt}* first in an AI Cell above" in text(events)
    assert not [e for e in events if isinstance(e, DisplayEvent)]


async def test_a_follow_up_whose_parent_is_only_below_it_says_to_run_it_first(make_agent):
    agent, nb = await fake_agent(make_agent)
    f, parent = follow_up()
    below_first = add_ai_cell(agent, nb, prompt=f.prompt, model=NO_MODEL)
    add_ai_cell(agent, nb, prompt=parent.prompt, model=NO_MODEL)
    await run(agent, nb, cell_ids(agent, nb)[1])

    events = await run(agent, nb, below_first)

    assert "first in an AI Cell above" in text(events)


async def test_a_follow_up_below_its_parents_cell_resolves_the_parents_tables(make_agent):
    agent, nb = await fake_agent(make_agent)
    f, parent = follow_up()
    p = add_ai_cell(agent, nb, prompt=parent.prompt, model=NO_MODEL, max_rows=FAKE_CAP)
    c = add_ai_cell(agent, nb, prompt=f.prompt, model=NO_MODEL, max_rows=FAKE_CAP)
    await run(agent, nb, p)

    events = await run(agent, nb, c)

    assert [e.kind for e in events if isinstance(e, DisplayEvent)] == list(f.expect.displays)
    assert "first in an AI Cell above" not in text(events)


async def test_a_follow_up_runs_after_other_cells_between_it_and_its_parent(make_agent, telemetry_db):
    agent, nb = await fake_agent(make_agent)
    f, parent = follow_up()
    between = next(c for c in CANNED if c.id == "too-many-rows")
    cells = [add_ai_cell(agent, nb, prompt=p.prompt, model=NO_MODEL, max_rows=FAKE_CAP) for p in (parent, between, f)]
    for cell in cells[:2]:
        await run(agent, nb, cell)

    events = await run(agent, nb, cells[2])

    assert not [e for e in events if isinstance(e, TurnError)]
    assert latest_run(agent, nb, cells[2])["status"] == "ok"


async def test_a_step_that_depends_on_a_successful_call_follows_add_to_scope(make_agent):
    scripted = CannedPrompt("after-adding", "Add flows, then go on", (
        Step(tool_calls=(Call("add_to_scope", {"table": "flows"}),)),
        Step(text="Went on.", if_previous_failed="It failed."),
    ))
    agent = await make_agent(FakeClient([scripted], chunk_delay_s=0))
    nb = agent.notebooks.create_notebook()

    events = await run(agent, nb, add_ai_cell(agent, nb, prompt=scripted.prompt, model=NO_MODEL))

    assert text(events) == "Went on."


@pytest.mark.parametrize("canned", canned_params(CANNED))
async def test_every_canned_prompt_run_in_a_notebook_meets_its_declared_expectations(canned, make_agent, telemetry_db):
    agent, nb = await fake_agent(make_agent)
    parent = parent_of(canned, CANNED)
    if parent:
        await run(agent, nb, add_ai_cell(agent, nb, prompt=parent.prompt, model=NO_MODEL, max_rows=FAKE_CAP))
    cell = add_ai_cell(agent, nb, prompt=canned.prompt, model=NO_MODEL, max_rows=FAKE_CAP)

    events = await run(agent, nb, cell)

    assert [e.kind for e in events if isinstance(e, DisplayEvent)] == list(canned.expect.displays)
    trace = next(e.trace for e in events if isinstance(e, TraceReady))
    assert trace["model"] == NO_MODEL
    assert len(failed_tool_calls(trace)) == canned.expect.failed_tool_calls
    assert canned.expect.notice in text(events)
    assert any(isinstance(e, TurnError) for e in events) == canned.expect.turn_error
    values = leakable_values(telemetry_db, canned)
    stored = re.sub(RANDOM_NAMES, "", json.dumps(agent.notebooks.run_transcript(nb, cell)))
    assert not any(v in stored for v in values)
