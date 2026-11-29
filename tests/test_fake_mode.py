"""Fake Mode: the scripted LLM stand-in, its Canned Prompts, and the page that lists them."""

import json
import re
import sqlite3
import time
from html import unescape
from pathlib import Path

import pytest
from conftest import (
    SHIPPED_SEMANTIC_LAYER,
    TEST_USERS,
    canned_params,
    collect,
    failed_tool_calls,
    leakable_values,
    new_client,
    post_run,
    sign_in,
    text_of,
)

from flood_agent.__main__ import build_app, picker_entries
from flood_agent.config import Settings
from flood_agent.dev_tools import shift_to_now
from flood_agent.events import DisplayEvent, TraceReady, TurnError
from flood_agent.fake_llm import CannedPrompt, FakeClient, Step, load_canned_prompts, parent_of
from flood_agent.llm import TextChunk, ToolCallChunk
from flood_agent.model_choices import NO_MODEL
from flood_agent.semantic_layer import SemanticLayer

CANNED = load_canned_prompts()
PICKER = picker_entries(CANNED)
FAKE_CAP = 20_000  # above the chart cap (for the chart-over-row-cap prompt), yet small enough to trip fast


@pytest.fixture
def semantic_layer_path() -> Path:
    """The shipped Semantic Layer: the Canned Prompts add its tables to their scope."""
    return SHIPPED_SEMANTIC_LAYER


def fake_client(canned=CANNED) -> FakeClient:
    return FakeClient(canned, chunk_delay_s=0)


class Recorder:
    """Wraps a client and keeps every message list it receives (for the leak check)."""

    def __init__(self, inner):
        self.inner, self.calls = inner, []

    def stream_chat(self, messages, tools, reasoning: dict | None = None, session_id: str | None = None):
        self.calls.append(json.dumps(messages))
        return self.inner.stream_chat(messages, tools, reasoning=reasoning, session_id=session_id)


async def test_the_too_many_rows_prompt_shows_a_table_truncated_to_the_row_cap(make_agent):
    agent = await make_agent(fake_client(), api_key=False)
    canned = next(c for c in CANNED if c.id == "too-many-rows")

    events = await collect(agent, canned.prompt, max_result_rows=FAKE_CAP)

    shown = [e for e in events if isinstance(e, DisplayEvent)]
    assert [e.kind for e in shown] == ["table"]
    data = agent.fetch_rows(shown[0].result_table)
    assert data["total"] == FAKE_CAP and data["truncated_to"] == FAKE_CAP
    assert "truncated" in text_of(events).lower()


@pytest.mark.parametrize("canned", canned_params(CANNED))
async def test_every_canned_prompt_produces_its_declared_outcome(canned, make_agent, telemetry_db):
    llm = Recorder(fake_client())
    agent = await make_agent(llm, api_key=False)
    notebook = agent.notebooks.create_notebook()
    parent = parent_of(canned, CANNED)
    if parent:
        await collect(agent, parent.prompt, notebook, max_result_rows=FAKE_CAP)

    events = await collect(agent, canned.prompt, notebook, max_result_rows=FAKE_CAP)

    assert [e.kind for e in events if isinstance(e, DisplayEvent)] == list(canned.expect.displays)
    trace = next(e.trace for e in events if isinstance(e, TraceReady))
    assert trace["model"] == NO_MODEL
    totals = trace["totals"]
    assert (totals["prompt_tokens"], totals["completion_tokens"]) == (0, 0)
    # an errored stream reports no usage, so its Trace honestly shows cost n/a
    assert totals["cost"] == (None if canned.expect.turn_error else 0)
    assert len(failed_tool_calls(trace)) == canned.expect.failed_tool_calls
    text = text_of(events)
    assert canned.expect.notice in text
    assert any(isinstance(e, TurnError) for e in events) == canned.expect.turn_error
    values = leakable_values(telemetry_db, canned)
    sent = [re.sub(r"rt_\w+", "", call) for call in llm.calls]  # Result Table names are random, not telemetry
    leaked = {v for v in values for call in sent if v in call}
    assert not leaked


async def test_an_unmatched_message_gets_a_reply_naming_fake_mode_without_relisting_the_prompts(make_agent):
    agent = await make_agent(fake_client(), api_key=False)

    events = await collect(agent, "what is the weather?")

    text = text_of(events)
    assert "Fake Mode" in text
    assert not any(c.prompt in text for c in CANNED)  # the page already lists them above the textbox
    assert not [e for e in events if isinstance(e, DisplayEvent)]


async def test_a_failed_query_without_telemetry_data_says_so_instead_of_asking_for_an_earlier_prompt(
    make_agent, telemetry_db
):
    with sqlite3.connect(telemetry_db) as con:  # this test's own copy: as if the data was never generated
        con.execute("DROP TABLE flows")
    agent = await make_agent(fake_client(), api_key=False)
    top_dest = next(c for c in CANNED if c.id == "top-destinations")

    events = await collect(agent, top_dest.prompt)

    text = text_of(events)
    assert "run an earlier prompt" not in text
    assert "query failed" in text
    assert "flood_agent.generator" in text
    assert not [e for e in events if isinstance(e, DisplayEvent)]


async def test_a_failed_query_after_an_earlier_success_does_not_show_the_earlier_result_table(
    make_agent, telemetry_db
):
    agent = await make_agent(fake_client(), api_key=False)
    top_dest = next(c for c in CANNED if c.id == "top-destinations")
    notebook = agent.notebooks.create_notebook()
    await collect(agent, top_dest.prompt, notebook)
    with sqlite3.connect(telemetry_db) as con:
        con.execute("DROP TABLE flows")

    events = await collect(agent, top_dest.prompt, notebook)

    assert "query failed" in text_of(events)
    assert not [e for e in events if isinstance(e, DisplayEvent)]


async def test_a_follow_up_whose_parent_query_failed_says_the_query_failed_not_run_the_parent(
    make_agent, telemetry_db
):
    with sqlite3.connect(telemetry_db) as con:
        con.execute("DROP TABLE flows")
    agent = await make_agent(fake_client(), api_key=False)
    follow_up = next(c for c in CANNED if c.after)
    parent = parent_of(follow_up, CANNED)
    assert parent
    notebook = agent.notebooks.create_notebook()
    await collect(agent, parent.prompt, notebook, max_result_rows=FAKE_CAP)

    events = await collect(agent, follow_up.prompt, notebook)

    text = text_of(events)
    assert "query failed" in text
    assert "first in an AI Cell above" not in text
    assert not [e for e in events if isinstance(e, DisplayEvent)]


def test_page_lists_canned_prompts_that_always_send_a_no_model_prompt_and_has_no_badge(build_agent, web_client):
    client = web_client(build_agent(fake_client()), picker=PICKER)

    html = client.get("/").text

    assert ">Fake Mode<" not in html and 'class="badge"' not in html
    assert CANNED[0].prompt in html
    assert html.count("&#34;prompt&#34;:") == len(CANNED)  # every Canned Prompt is in the list
    assert html.count("&#34;no-model&#34;") >= 1  # the list sends them all as No model


def test_page_without_canned_prompts_has_no_list(build_agent, web_client):
    html = web_client(build_agent(fake_client())).get("/").text

    assert CANNED[0].prompt not in html and 'class="canned"' not in html


def test_real_models_are_refused_without_a_key_and_refuses_real_models_until_one_is_set(
    tmp_path, telemetry_db, semantic_layer_path
):
    settings = Settings(  # pyright: ignore[reportCallIssue]
        users=TEST_USERS, session_cookie_secure=False, telemetry_db=telemetry_db, users_dir=tmp_path / "users",
        results_db=tmp_path / "results.db", app_db=tmp_path / "app.db", semantic_layer=semantic_layer_path,
    )

    with new_client(build_app(settings)) as client:
        sign_in(client)
        refused = post_run(client, max_rows="10", model="anthropic/claude-sonnet-5.5")
    assert refused.status_code == 422 and "OPENROUTER_API_KEY" in refused.json()["detail"]


async def test_a_follow_up_picked_first_replies_to_run_its_parent_and_makes_no_tool_call(make_agent):
    follow_up = next(c for c in CANNED if c.after)
    parent = parent_of(follow_up, CANNED)
    assert parent
    agent = await make_agent(fake_client(), api_key=False)

    events = await collect(agent, follow_up.prompt)

    assert f"Fake Mode: run *{parent.prompt}* first in an AI Cell above" in text_of(events)
    assert not [e for e in events if isinstance(e, DisplayEvent)]


async def test_a_follow_up_after_an_unrelated_prompt_replies_parent_first_and_makes_no_tool_call(make_agent):
    follow_up = next(c for c in CANNED if c.after)
    parent = parent_of(follow_up, CANNED)
    unrelated = next(c for c in CANNED if c.id == "flow-count")
    assert parent and parent is not unrelated
    agent = await make_agent(fake_client(), api_key=False)
    notebook = agent.notebooks.create_notebook()
    await collect(agent, unrelated.prompt, notebook)

    events = await collect(agent, follow_up.prompt, notebook)

    assert f"Fake Mode: run *{parent.prompt}* first in an AI Cell above" in text_of(events)
    assert not [e for e in events if isinstance(e, DisplayEvent)]
    trace = next(e.trace for e in events if isinstance(e, TraceReady))
    assert not [e for e in trace["entries"] if e["kind"] == "tool_call"]


async def test_malformed_tool_result_json_is_not_reported_as_run_parent_first():
    follow_up = next(c for c in CANNED if c.after)
    parent = parent_of(follow_up, CANNED)
    assert parent
    messages = [
        {"role": "user", "content": parent.prompt},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "q1", "type": "function", "function": {"name": "run_query", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "q1", "content": "not json"},
        {"role": "user", "content": follow_up.prompt},
    ]

    with pytest.raises(ValueError):
        [c async for c in fake_client().stream_chat(messages, [])]


async def test_a_script_that_runs_out_of_steps_ends_the_turn_with_no_more_text():
    """A script may end on its show_* call, whose text introduced the Display, as a real model does."""
    ad_hoc = CannedPrompt(id="x", prompt="ad hoc", steps=(Step(text="only step"),))
    messages = [{"role": "user", "content": "ad hoc"}, {"role": "assistant", "content": "only step"}]

    chunks = [c async for c in fake_client([ad_hoc]).stream_chat(messages, [])]

    assert not [c for c in chunks if isinstance(c, (TextChunk, ToolCallChunk))]


@pytest.mark.parametrize("canned_id", ["bytes-over-time", "bytes-by-port", "top-destinations"])
async def test_a_canned_display_is_introduced_before_it_appears(canned_id, make_agent, telemetry_db):
    agent = await make_agent(fake_client(), api_key=False)
    canned = next(c for c in CANNED if c.id == canned_id)

    events = await collect(agent, canned.prompt, max_result_rows=FAKE_CAP)

    first_display = next(i for i, e in enumerate(events) if isinstance(e, DisplayEvent))
    assert text_of(events[:first_display]).startswith("Here ")
    assert not text_of(events[first_display:]).strip()


def test_an_unknown_key_in_a_canned_prompt_is_a_load_error(tmp_path):
    path = tmp_path / "canned.yaml"
    path.write_text("- {id: a, prompt: A, steps: [{txt: oops}]}\n")

    with pytest.raises(TypeError, match="txt"):
        load_canned_prompts(path)


def test_a_dangling_after_is_a_load_error(tmp_path):
    path = tmp_path / "canned.yaml"
    path.write_text("- {id: a, prompt: A, steps: [], after: missing}\n")

    with pytest.raises(ValueError, match="missing"):
        load_canned_prompts(path)


def picker_items(html):
    """The Canned Prompts list the page hands its picker, in order."""
    raw = re.search(r"canned: (\[.*?\]), noModel", html, re.S).group(1)
    return json.loads(unescape(raw))


def test_picker_lists_follow_ups_right_after_their_parent(build_agent, web_client):
    follow_up = next(c for c in CANNED if c.after)
    parent = parent_of(follow_up, CANNED)
    assert parent
    client = web_client(build_agent(fake_client()), picker=PICKER)

    items = picker_items(client.get("/").text)

    assert sum(i["follow"] for i in items) == sum(1 for c in CANNED if c.after)
    prompts = [i["prompt"] for i in items]
    assert prompts.index(follow_up.prompt) > prompts.index(parent.prompt)
    assert next(i for i in items if i["prompt"] == follow_up.prompt)["follow"]


def test_picker_marks_prompts_that_fail_on_purpose(build_agent, web_client):
    client = web_client(build_agent(fake_client()), picker=PICKER)

    marked = {i["prompt"] for i in picker_items(client.get("/").text) if i["fails"]}

    assert marked == {c.prompt for c in CANNED if c.fails_on_purpose}
    assert marked and len(marked) < len(CANNED)


async def test_the_total_flow_count_prompt_uses_run_count_query_and_makes_no_result_table(make_agent):
    canned = next(c for c in CANNED if c.id == "flow-count")
    agent = await make_agent(fake_client(), api_key=False)

    events = await collect(agent, canned.prompt)

    trace = next(e.trace for e in events if isinstance(e, TraceReady))
    calls = [e for e in trace["entries"] if e["kind"] == "tool_call"]
    assert [c["name"] for c in calls] == ["add_to_scope", "run_count_query"]
    assert not [e for e in trace["entries"] if e["kind"] == "result_table"]
    assert not [e for e in events if isinstance(e, DisplayEvent)]


async def test_the_total_flow_count_reply_states_the_number_without_flagging_it(make_agent, telemetry_db):
    canned = next(c for c in CANNED if c.id == "flow-count")
    with sqlite3.connect(telemetry_db) as con:
        (n,) = con.execute("SELECT COUNT(*) FROM flows").fetchone()
    agent = await make_agent(fake_client(), api_key=False)

    events = await collect(agent, canned.prompt)

    assert str(n) in text_of(events)
    trace = next(e.trace for e in events if isinstance(e, TraceReady))
    assert not [e for e in trace["entries"] if e["kind"] == "flag"]


async def test_a_failed_count_query_says_so_instead_of_stating_a_number(make_agent, telemetry_db):
    canned = next(c for c in CANNED if c.id == "flow-count")
    with sqlite3.connect(telemetry_db) as con:
        con.execute("DROP TABLE flows")
    agent = await make_agent(fake_client(), api_key=False)

    events = await collect(agent, canned.prompt)

    assert "query failed" in text_of(events) and "{count}" not in text_of(events)


def test_a_canned_prompt_returns_more_rows_than_fit_on_one_table_page():
    page_size = 20  # the Table Display's default page size
    canned = next(c for c in CANNED if c.id == "many-rows")
    sql = next(c.args["sql"] for step in canned.steps for c in step.tool_calls if c.name == "run_query")
    assert int(re.search(r"LIMIT (\d+)", sql)[1]) > page_size


async def test_the_fake_count_reply_puts_thousands_commas_in_the_number():
    canned = next(c for c in CANNED if c.id == "flow-count")
    messages = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": canned.prompt},
        {"role": "assistant", "content": ""},  # the step that added flows to the scope
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "fake-0-0", "type": "function", "function": {"name": "run_count_query", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "fake-0-0", "content": json.dumps({"success": True, "count": 17392})},
    ]

    text = "".join([c.text async for c in fake_client().stream_chat(messages, []) if isinstance(c, TextChunk)])

    assert "17,392" in text and "17392" not in text


WATCHLIST_PROMPT = "Which flows involve the IPs in lookup_watchlist?"


def test_the_lookup_table_prompt_is_offered_in_fake_mode():
    assert WATCHLIST_PROMPT in [c.prompt for c in CANNED]


async def test_with_the_lookup_table_present_the_turn_describes_it_joins_it_and_shows_a_display(
    make_agent, telemetry_db
):
    agent = await make_agent(fake_client(), api_key=False)
    with sqlite3.connect(telemetry_db) as db:
        watched = db.execute("SELECT dip FROM flows LIMIT 1").fetchone()[0]
    agent.tables.add_lookup("watchlist", f"ip\n{watched}")

    events = await collect(agent, WATCHLIST_PROMPT)

    trace = next(e.trace for e in events if isinstance(e, TraceReady))
    tools = [e["name"] for e in trace["entries"] if e["kind"] == "tool_call"]
    assert tools[:3] == ["add_to_scope", "describe_table", "run_query"]
    assert [e.kind for e in events if isinstance(e, DisplayEvent)] == ["table"]
    assert not any(isinstance(e, TurnError) for e in events)


async def test_with_the_lookup_table_absent_the_reply_explains_how_to_create_it_and_the_turn_does_not_fail(make_agent):
    agent = await make_agent(fake_client(), api_key=False)

    events = await collect(agent, WATCHLIST_PROMPT)

    assert "Create lookup table" in text_of(events)
    assert not any(isinstance(e, TurnError) for e in events)
    assert not [e for e in events if isinstance(e, DisplayEvent)]


async def test_a_stream_that_breaks_partway_starts_its_error_on_a_new_paragraph(make_agent):
    agent = await make_agent(fake_client(), api_key=False)
    canned = next(c for c in CANNED if c.id == "llm-stream-error")

    events = await collect(agent, canned.prompt)

    assert text_of(events) == (
        "Let me look into that, and then\n\n"
        "Sorry, I couldn't get a complete answer from the model. The response stream was cut off."
    )


async def test_a_canned_prompt_matches_despite_a_trailing_period_and_spaces(make_agent):
    agent = await make_agent(fake_client(), api_key=False)
    canned = next(c for c in CANNED if c.id == "llm-stream-error")

    events = await collect(agent, f"  {canned.prompt}. ")

    assert "couldn't get a complete answer" in text_of(events)


@pytest.mark.generated_data
async def test_the_dns_amplification_prompt_puts_the_abused_name_first(make_agent):
    agent = await make_agent(fake_client(), api_key=False)
    canned = next(c for c in CANNED if c.id == "dns-amplification-names")

    events = await collect(agent, canned.prompt)

    shown = [e for e in events if isinstance(e, DisplayEvent)]
    assert "amp.example.net" in agent.fetch_rows(shown[0].result_table)["rows"][0]


@pytest.mark.generated_data
async def test_the_diameter_failures_prompt_lists_only_failed_requests(make_agent):
    agent = await make_agent(fake_client(), api_key=False)
    canned = next(c for c in CANNED if c.prompt == "Which Diameter requests failed most?")

    events = await collect(agent, canned.prompt)

    (shown,) = [e for e in events if isinstance(e, DisplayEvent)]
    table = agent.fetch_rows(shown.result_table)
    assert table["columns"] == ["command_code", "result_code", "experimental_result_code", "records"]
    assert table["rows"]
    assert all(2001 not in (result, experimental) for _, result, experimental, _ in table["rows"])


def test_the_dns_prompts_are_in_the_picker():
    prompts = {c.prompt for c in CANNED}
    assert {"Which DNS names were queried most?", "Chart DNS records per hour by record type",
            "Which DNS names drove the traffic to 198.51.100.77?"} <= prompts


@pytest.mark.parametrize("canned", canned_params([c for c in CANNED if "TIMESTAMP '" in str(c.steps)]))
async def test_a_canned_prompt_with_a_time_range_still_finds_rows_after_the_data_is_shifted_to_now(
    canned, make_agent, telemetry_db
):
    shipped_layer = SemanticLayer(Path(__file__).parents[1] / "semantic_layer.yaml")  # names every time column
    shift_to_now(telemetry_db, shipped_layer, int(time.time() * 1000))
    agent = await make_agent(fake_client(), api_key=False)

    events = await collect(agent, canned.prompt, max_result_rows=FAKE_CAP)

    shown = [e for e in events if isinstance(e, DisplayEvent)]
    assert shown and all(agent.fetch_rows(e.result_table)["total"] for e in shown)
