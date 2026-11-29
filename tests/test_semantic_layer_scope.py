"""Semantic Layer scope (ADR 0007): the scope module's rules, then, at the Notebook Run seam, what an AI Cell's Run
sends the LLM for the tables ticked on it and those the Cells above added."""

import json
import shutil
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import (
    ScriptedLLM,
    add_ai_cell,
    add_sql_cell,
    all_telemetry_values,
    collect,
    latest_run,
    tables_in,
    tool_call,
)

from flood_agent.cell_kinds import AI, MARKDOWN, SQL
from flood_agent.events import CountEvent, ScopeAdded, TraceLive
from flood_agent.llm import TextChunk
from flood_agent.semantic_layer import SemanticLayer
from flood_agent.semantic_layer_scope import SemanticLayerScope, telemetry_table
from flood_agent.tool_outcome import AlreadyInScope, ScopeRequested, TableAdded

REAL = Path(__file__).parent.parent / "semantic_layer.yaml"


# --- the scope module -----------------------------------------------------------------------------------------


@pytest.fixture
def scopes() -> SemanticLayerScope:
    return SemanticLayerScope(SemanticLayer(REAL))


@pytest.mark.parametrize(("name", "table"), [
    ("flows", "flows"), ("FLOWS", "flows"), ("dns_log", "DNS_Log"),  # the described spelling, whatever it is
    ("alerts", None), ("flows ", None), ("ﬂows", None), ("Älerts", None)])  # SQLite folds ASCII letters only
def test_a_telemetry_table_is_known_in_any_case_by_its_described_name(name, table):
    assert telemetry_table(name, ("flows", "DNS_Log", "älerts")) == table


def ran(number: int, *added: str,kind: str = AI, ticked: tuple[str, ...] = ()) -> dict:
    """A stored Cell whose current Run added `added`, with `ticked` ticked in its Draft."""
    return {"kind": kind, "draft": {"scope": list(ticked)}, "run": {"number": number, "added_tables": list(added)}}


def drafted(*ticked: str) -> dict:
    """A stored AI Cell that has never run."""
    return {"kind": AI, "draft": {"scope": list(ticked)}, "run": None}


def test_a_cell_inherits_what_the_current_runs_of_the_ai_cells_above_added(scopes):
    above = [
        ran(1, "flows", ticked=("flows", "diameter")),  # its Draft's new tick is not inherited
        drafted("dns_metadata"),
        {"kind": MARKDOWN, "draft": {"text": "note"}, "run": None},
        ran(2, kind=SQL),
    ]
    assert scopes.at_cell(above).inherited == {"flows": 1}
    assert scopes.at_cell([]).inherited == {}


def test_a_table_added_by_two_cells_above_is_inherited_from_the_topmost(scopes):
    above = [ran(5, "flows"), ran(2, "diameter", "flows")]
    assert scopes.at_cell(above).inherited == {"flows": 5, "diameter": 2}


def test_a_cells_own_ticks_are_those_it_does_not_inherit(scopes):
    at = scopes.at_cell([ran(1, "flows")], ("diameter", "flows", "dns_metadata"))
    assert at.own == ("diameter", "dns_metadata")


def part(*tables: str, in_scope: tuple[str, ...] = ()) -> str:
    """The message that adds `tables` to a conversation with the tables `in_scope`."""
    body = SemanticLayer(REAL).addition(tables, in_scope)
    return f"[Semantic Layer: {', '.join(tables)}]\n{body}"


@pytest.mark.parametrize(("above", "ticked"), [([], ()), ([ran(1, "flows")], ("flows",))])
def test_a_run_that_ticks_nothing_new_has_no_opening_addition(scopes, above, ticked):
    assert scopes.start_run(above, ticked).opening_addition() is None


def test_the_opening_addition_repeats_no_inherited_table_and_its_trace_entry_names_tables_and_labels(scopes):
    run = scopes.start_run([ran(1, "flows")], ("flows", "dns_metadata", "diameter"))
    addition = run.opening_addition()
    assert addition is not None
    assert addition.tables == ("dns_metadata", "diameter")
    assert addition.message == part("dns_metadata", "diameter", in_scope=("flows",))
    assert addition.trace_entry == {
        "tables": ["dns_metadata", "diameter"], "labels": ["DNS metadata", "Diameter"], "message": addition.message}
    assert run.tables == ("flows", "dns_metadata", "diameter") == run.queryable


def test_add_to_scope_on_a_table_inherited_ticked_or_already_added_adds_nothing(scopes):
    run = scopes.start_run([ran(1, "flows")], ("diameter",))
    run.answer(ScopeRequested("dns_metadata"))
    for table in ("flows", "diameter", "dns_metadata"):
        assert run.answer(ScopeRequested(table)) == AlreadyInScope(table)
    assert run.tables == ("flows", "diameter", "dns_metadata")
    assert [a.tables for a in run.step_additions] == [("dns_metadata",)]


def test_an_addition_brings_the_metrics_complete_only_now(scopes):
    run = scopes.start_run([], ("flows",))
    opening = run.opening_addition()
    assert opening and "bits_per_second:" in opening.message and "flows_dns_join:" not in opening.message
    answer = run.answer(ScopeRequested("dns_metadata"))
    assert isinstance(answer, TableAdded)
    assert answer.message == part("dns_metadata", in_scope=("flows",))
    assert "flows_dns_join:" in answer.message and "bits_per_second:" not in answer.message
    [added] = run.step_additions
    assert added.trace_entry == {"tables": ["dns_metadata"], "labels": ["DNS metadata"], "message": answer.message}


def test_a_table_added_in_a_step_cannot_be_queried_until_the_next_step_starts(scopes):
    run = scopes.start_run([ran(1, "flows")], ("diameter",))
    run.start_step()
    run.answer(ScopeRequested("dns_metadata"))
    assert run.queryable == ("flows", "diameter")
    assert run.adding == ("dns_metadata",)
    assert run.tables == ("flows", "diameter", "dns_metadata")
    run.start_step()
    assert run.queryable == run.tables == ("flows", "diameter", "dns_metadata")
    assert run.adding == () and run.step_additions == ()


def test_adding_ticks_keeps_the_rest_of_the_stored_settings_and_repeats_no_table(scopes):
    stored = {"prompt": "q", "scope": ["diameter"], "scope_manual": True}
    assert scopes.with_ticks(stored, ("flows", "diameter")) == {
        "prompt": "q", "scope": ["diameter", "flows"], "scope_manual": True}
    assert scopes.with_ticks({"model": "m"}, ("flows",)) == {"model": "m", "scope": ["flows"]}
    assert stored["scope"] == ["diameter"]


def no_tables(cell_id: str, run_id: str) -> list:
    return []


def test_auto_tick_suggests_the_tables_with_a_keyword_in_the_prompt(scopes):
    assert scopes.suggested_ticks("subscriber netflow", [], no_tables) == ("flows", "diameter")
    assert scopes.suggested_ticks("chart that", [], no_tables) == ()


def stored(cell_id: str, kind: str = SQL, added: tuple[str, ...] = ()) -> dict:
    """A stored Cell whose current Run, `<cell_id>-run`, added `added`."""
    run = {"id": f"{cell_id}-run", "number": 1, "added_tables": list(added)}
    return {"id": cell_id, "kind": kind, "draft": {}, "run": run}


def made(**sources_by_cell: tuple[str, ...] | None):
    """A "tables of this Run" function: the current Run of each Cell named made one live Result Table with these
    sources (None: not known)."""

    def tables_of_run(cell_id: str, run_id: str) -> list:
        if cell_id not in sources_by_cell or run_id != f"{cell_id}-run":
            return []
        sources = sources_by_cell[cell_id]
        return [SimpleNamespace(sources=None if sources is None else frozenset(sources))]

    return tables_of_run


def test_auto_tick_suggests_the_sources_of_the_live_result_tables_of_the_current_runs_above(scopes):
    above = [
        stored("a", AI),
        {"id": "b", "kind": SQL, "draft": {}, "run": None},
        stored("c"),
    ]
    tables_of_run = made(a=("diameter",), b=("dns_metadata",), c=("flows",))
    assert scopes.suggested_ticks("chart that", above, tables_of_run) == ("flows", "diameter")
    assert scopes.suggested_ticks("dns", above, tables_of_run) == ("flows", "dns_metadata", "diameter")


def test_auto_tick_suggests_nothing_the_cell_inherits(scopes):
    above = [stored("a", AI, added=("diameter",)), stored("b")]
    assert scopes.suggested_ticks("flows by imsi", above, made(b=("diameter",))) == ("flows",)


def test_auto_tick_suggests_nothing_for_a_result_table_whose_sources_are_not_known(scopes):
    assert scopes.suggested_ticks("chart that", [stored("a")], made(a=None)) == ()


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


async def test_the_system_prompt_is_the_same_whatever_the_scope_and_holds_no_tables_own_part(agent_and_llm):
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
        assert f"\n{table}:\n" not in prompt
    assert "columns:\n" not in prompt and "\nmetrics:\n" not in prompt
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


# --- add_to_scope -------------------------------------------------------------------------------------


def headings(messages) -> list[str]:
    return [m["content"].split("\n")[0] for m in messages if m["role"] in ("user", "tool")]


async def test_a_table_the_llm_adds_is_recorded_ticked_in_the_draft_and_inherited_below(make_agent):
    llm = ScriptedLLM([tool_call("add_to_scope", table="flows")], [TextChunk("One.")], [TextChunk("Two.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    above = add_ai_cell(agent, nb, prompt="one", scope=("diameter",))
    draft = agent.notebooks.cell(nb, above).draft
    agent.notebooks.save_draft(nb, above, replace(draft, scope_manual=True))
    below = add_ai_cell(agent, nb, prompt="two", scope=("flows",))
    await run(agent, nb, above)

    record = latest_run(agent, nb, above)
    assert record["added_tables"] == ["diameter", "flows"]
    assert agent.notebooks.cell(nb, above).run.settings.scope == ("flows", "diameter")  # the Semantic Layer's order
    ticked = agent.notebooks.cell(nb, above)
    assert ticked.draft.settings.scope == ("flows", "diameter")
    assert ticked.draft.scope_manual and ticked.prompt == "one"  # the rest of the Draft is kept
    assert not ticked.edited

    assert agent.notebooks.inherited_scopes(nb)[below] == {"flows": 1, "diameter": 1}
    await run(agent, nb, below)
    assert headings(llm.calls[-1][1:]) == [
        "[Semantic Layer: diameter]", "one", "[Semantic Layer: flows]", "two"]
    assert latest_run(agent, nb, below)["added_tables"] == []


async def test_the_trace_says_the_llm_added_a_table_to_scope(make_agent):
    llm = ScriptedLLM([tool_call("add_to_scope", table="flows")], [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="q")
    events = await run(agent, nb, cell)
    entries = latest_run(agent, nb, cell)["trace"]["entries"]
    assert [e["kind"] for e in entries] == ["llm_step", "tool_call", "scope_added", "llm_step"]
    added = entries[2]
    assert added["tables"] == ["flows"] and added["labels"] == ["IPFIX"]
    assert added["message"] == llm.calls[1][-1]["content"]
    assert [e.tables for e in events if isinstance(e, ScopeAdded)] == [("flows",)]


async def test_a_runs_added_tables_its_ordered_draft_scope_and_the_scope_added_event_agree(make_agent):
    llm = ScriptedLLM([tool_call("add_to_scope", table="dns_metadata")], [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="q", scope=("diameter",))
    events = await run(agent, nb, cell)
    assert latest_run(agent, nb, cell)["added_tables"] == ["diameter", "dns_metadata"]
    assert agent.notebooks.cell(nb, cell).draft.settings.scope == ("dns_metadata", "diameter")
    assert [e.tables for e in events if isinstance(e, ScopeAdded)] == [("dns_metadata",)]


async def test_a_table_the_llm_names_in_another_case_is_added_under_its_described_name(make_agent):
    llm = ScriptedLLM([tool_call("add_to_scope", "c1", table="Flows")],
                      [tool_call("run_count_query", "c2", sql="SELECT COUNT(*) FROM Flows", title="n")],
                      [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="q")
    events = await run(agent, nb, cell)
    assert latest_run(agent, nb, cell)["added_tables"] == ["flows"]
    assert agent.notebooks.cell(nb, cell).draft.settings.scope == ("flows",)
    assert [e.tables for e in events if isinstance(e, ScopeAdded)] == [("flows",)]
    assert json.loads(tool_results(llm.calls[-1])[1]) == {"success": True, "count": 3}


@pytest.mark.tool_errors
async def test_an_unknown_table_is_a_value_free_error_and_adds_nothing(make_agent):
    llm = ScriptedLLM([tool_call("add_to_scope", table="172.30.41.7")], [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="q")
    await run(agent, nb, cell)
    result = json.loads(llm.calls[1][-1]["content"])
    assert result["success"] is False and "No such Telemetry table" in result["error"]
    assert "172.30.41.7" not in result["error"]
    record = latest_run(agent, nb, cell)
    assert record["added_tables"] == [] and record["settings"]["scope"] == []
    assert "scope_added" not in [e["kind"] for e in record["trace"]["entries"]]


async def test_a_run_stopped_before_the_step_is_saved_adds_nothing(make_agent):
    llm = ScriptedLLM([tool_call("add_to_scope", "c1", table="flows"),
                       tool_call("run_count_query", "c2", sql="SELECT COUNT(*) FROM flows", title="n")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="q")
    events = []
    async for event in agent.notebooks.run_cell(nb, cell):
        events.append(event)
        if isinstance(event, TraceLive) and event.entry["kind"] == "tool_call":  # added, but the step is not saved
            agent.notebooks.stop_cell(nb, cell)
    record = latest_run(agent, nb, cell)
    assert record["status"] == "stopped"
    assert record["added_tables"] == [] and record["settings"]["scope"] == []
    assert agent.notebooks.cell(nb, cell).draft.settings.scope == ()
    assert not [e for e in events if isinstance(e, ScopeAdded)]


# --- the query gate -----------------------------------------------------------------------------------

PORTS = "SELECT dport, SUM(bytes) AS total_bytes FROM flows GROUP BY dport"
REFUSED = {"success": False, "error": "flows is not in scope; call add_to_scope first"}
ADDED_THIS_STEP = {"success": False, "error": "flows was added to scope in this step: read what add_to_scope returned, "
                                              "then run the query in your next step"}


def tool_results(messages) -> list[str]:
    return [m["content"] for m in messages if m["role"] == "tool"]


@pytest.mark.tool_errors
async def test_a_query_on_a_table_out_of_scope_is_refused_until_a_step_after_the_llm_adds_it(make_agent):
    query = tool_call("run_query", "c3", sql=PORTS, title="ports")
    llm = ScriptedLLM(
        [tool_call("run_query", "c1", sql=PORTS, title="ports")],
        [tool_call("add_to_scope", "c2", table="flows"), query],  # written before the LLM read what flows holds
        [tool_call("run_query", "c4", sql=PORTS, title="ports")],
        [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="q", scope=("diameter",))
    await run(agent, nb, cell)

    refused, _, too_soon, made = tool_results(llm.calls[-1])
    assert json.loads(refused) == REFUSED
    assert json.loads(too_soon) == ADDED_THIS_STEP
    assert json.loads(made)["success"] is True
    assert [t.name for t in tables_in(agent, nb)] == [json.loads(made)["result_table"]]
    assert latest_run(agent, nb, cell)["status"] == "ok"


@pytest.mark.tool_errors
async def test_a_count_query_on_a_table_out_of_scope_is_refused_until_the_llm_adds_it(make_agent):
    count = "SELECT COUNT(*) FROM FLOWS"
    llm = ScriptedLLM(
        [tool_call("run_count_query", "c1", sql=count, title="n")],
        [tool_call("add_to_scope", "c2", table="flows")],
        [tool_call("run_count_query", "c3", sql=count, title="n")],
        [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    events = await run(agent, nb, add_ai_cell(agent, nb, prompt="q"))

    refused, _, counted = tool_results(llm.calls[-1])
    assert json.loads(refused) == REFUSED
    assert json.loads(counted) == {"success": True, "count": 3}
    assert [e.value for e in events if isinstance(e, CountEvent)] == [3]


async def test_the_scope_a_cell_inherits_lets_it_query(make_agent):
    llm = ScriptedLLM([TextChunk("Above.")], [tool_call("run_query", sql=PORTS, title="ports")], [TextChunk("Below.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    await run(agent, nb, add_ai_cell(agent, nb, prompt="one", scope=("flows",)))
    await run(agent, nb, add_ai_cell(agent, nb, prompt="two"))
    assert json.loads(tool_results(llm.calls[-1])[0])["success"] is True


async def test_tables_in_the_results_database_are_never_refused_whatever_they_were_made_from(make_agent):
    names: dict[str, str] = {}
    llm = ScriptedLLM(
        lambda messages: [
            tool_call("run_query", "c1", sql=f"SELECT * FROM {names['result']}", title="again"),
            tool_call("run_query", "c2", sql="SELECT * FROM kept_ports JOIN lookup_ports USING (dport)", title="joined"),
            tool_call("run_count_query", "c3", sql=f"SELECT COUNT(*) FROM {names['result']}", title="n")],
        [TextChunk("Done.")])
    agent = await make_agent(llm)
    nb = agent.notebooks.create_notebook()
    for _ in range(2):  # SQL Cells are not limited: the user wrote their queries
        await run(agent, nb, add_sql_cell(agent, nb, PORTS))
    names["result"], saved = [t.name for t in tables_in(agent, nb)]
    agent.tables.update(saved, new_name="kept_ports")
    agent.tables.add_lookup("ports", "dport\n8443")

    await run(agent, nb, add_ai_cell(agent, nb, prompt="q"))
    assert [json.loads(r)["success"] for r in tool_results(llm.calls[-1])] == [True, True, True]


@pytest.mark.parametrize("sql", [
    "SELECT COUNT(*) FROM flows, json_each('[1]')",  # beside something the table sources do not recognise
    "SELECT COUNT(*) FROM (SELECT 1 FROM sqlite_master) CROSS JOIN flows",
    "SELECT COUNT(*) FROM (SELECT 1) WHERE EXISTS (SELECT 1 FROM main.flows)",
    "SELECT COUNT(*) FROM (WITH t AS (SELECT * FROM flows) SELECT * FROM t)",
])
@pytest.mark.tool_errors
async def test_a_telemetry_table_is_refused_however_the_query_reaches_it(make_agent, sql):
    llm = ScriptedLLM([tool_call("run_count_query", sql=sql, title="n")], [TextChunk("Done.")])
    agent = await make_agent(llm)
    await collect(agent, "q")
    assert json.loads(tool_results(llm.calls[-1])[0]) == REFUSED


@pytest.mark.tool_errors
@pytest.mark.generated_data
async def test_a_refusal_names_every_table_out_of_scope_and_nothing_else_from_the_query(make_agent):
    sql = ("SELECT COUNT(*) FROM flows f JOIN dns_metadata d ON d.sip = f.sip "
           "JOIN diameter m ON m.session_id = d.question WHERE f.sip = '203.0.113.9'")
    llm = ScriptedLLM([tool_call("add_to_scope", "c1", table="diameter"),
                       tool_call("run_count_query", "c2", sql=sql, title="n")], [TextChunk("Done.")])
    agent = await make_agent(llm)
    await collect(agent, "q")
    assert json.loads(tool_results(llm.calls[-1])[1])["error"] == "\n".join((
        ADDED_THIS_STEP["error"].replace("flows", "diameter"),
        "dns_metadata is not in scope; call add_to_scope first",
        "flows is not in scope; call add_to_scope first"))
