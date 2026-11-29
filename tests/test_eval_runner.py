"""The eval runner, driven through the real Agent turn entrypoint with the scripted fake LLM."""

import json
from pathlib import Path

import pytest
from conftest import SHIPPED_SEMANTIC_LAYER, ScriptedLLM, all_telemetry_values, mcp_children, tool_call

from flood_agent.evalset import runner
from flood_agent.evalset.golden import Question
from flood_agent.llm import TextChunk

Q = Question(
    id="top-dport",
    question="Which destination port carried the most flow bytes? Return dport and total bytes.",
    sql="SELECT dport, SUM(bytes) AS total FROM flows GROUP BY dport ORDER BY total DESC LIMIT 1",
)
GOOD = Q.sql
DONE = [TextChunk("done")]


@pytest.fixture
def semantic_layer_path() -> Path:
    """The shipped Semantic Layer, which has keywords: a case's scope, which its queries are limited to, is what
    auto-tick suggests for its question below the cells above it."""
    return SHIPPED_SEMANTIC_LAYER


def query(sql, call_id="c1"):
    return [tool_call("run_query", call_id, sql=sql, title="t")]


async def run_one(scripts, telemetry_db, semantic_layer_path, tmp_path, question=Q):
    llms = []

    def factory(model, question_id):
        llm = ScriptedLLM(*scripts)
        llms.append(llm)
        return llm

    results = await runner.run_eval(
        ["fake/model"], [question], telemetry_db, semantic_layer_path, factory, tmp_path / "work"
    )
    return results[0], llms[0]


async def test_right_answer_is_correct(telemetry_db, semantic_layer_path, tmp_path):
    r, _ = await run_one([query(GOOD), DONE], telemetry_db, semantic_layer_path, tmp_path)
    assert r.correct and r.retries == 0 and r.error is None
    assert r.latency_s > 0 and r.model == "fake/model" and r.question_id == "top-dport"


@pytest.mark.subprocess
async def test_eval_run_leaves_no_mcp_server_processes_behind(telemetry_db, semantic_layer_path, tmp_path):
    await run_one([query(GOOD), DONE], telemetry_db, semantic_layer_path, tmp_path)
    assert mcp_children() == []


async def test_a_case_runs_with_the_scope_the_app_would_tick_including_the_tables_behind_a_sql_cell_above(
    telemetry_db, semantic_layer_path, tmp_path
):
    # The question's only keyword is "DNS": flows is behind the SQL Cell's Result Table.
    q = Question(id="top-port", question="Which port in the table above has the most bytes? Ignore DNS.", sql=GOOD,
                 above=[{"kind": "sql", "sql": "SELECT dport, SUM(bytes) AS total FROM flows GROUP BY dport"}])
    r, llm = await run_one([query(GOOD), DONE], telemetry_db, semantic_layer_path, tmp_path, question=q)
    addition, prompt = llm.calls[0][-2:]
    assert r.correct and prompt["content"] == q.question
    assert addition["content"].startswith("[Semantic Layer: flows, dns_metadata]\n")


async def test_different_column_order_and_names_still_correct(telemetry_db, semantic_layer_path, tmp_path):
    sql = "SELECT SUM(bytes) AS b, dport AS port FROM flows GROUP BY dport ORDER BY b DESC LIMIT 1"
    r, _ = await run_one([query(sql), DONE], telemetry_db, semantic_layer_path, tmp_path)
    assert r.correct and r.extra_columns == 0


async def test_extra_columns_still_correct_and_counted(telemetry_db, semantic_layer_path, tmp_path):
    sql = "SELECT dport, SUM(bytes) AS total, COUNT(*) AS n FROM flows GROUP BY dport ORDER BY total DESC LIMIT 1"
    r, _ = await run_one([query(sql), DONE], telemetry_db, semantic_layer_path, tmp_path)
    assert r.correct and r.extra_columns == 1


async def test_wrong_answer_is_incorrect(telemetry_db, semantic_layer_path, tmp_path):
    sql = "SELECT dport, SUM(bytes) AS total FROM flows GROUP BY dport ORDER BY total ASC LIMIT 1"
    r, _ = await run_one([query(sql), DONE], telemetry_db, semantic_layer_path, tmp_path)
    assert not r.correct and r.reason


@pytest.mark.tool_errors
async def test_failed_queries_then_success_counts_retries(telemetry_db, semantic_layer_path, tmp_path):
    scripts = [query("SELECT nope FROM flows", "a"), query("SELEC 1", "b"), query(GOOD, "c"), DONE]
    r, _ = await run_one(scripts, telemetry_db, semantic_layer_path, tmp_path)
    assert r.correct and r.retries == 2


@pytest.mark.tool_errors
async def test_giving_up_is_incorrect(telemetry_db, semantic_layer_path, tmp_path):
    bad = lambda i: query("SELECT nope FROM flows", f"c{i}")  # noqa: E731
    r, _ = await run_one([bad(1), bad(2), bad(3)], telemetry_db, semantic_layer_path, tmp_path)
    assert not r.correct and r.retries == 3 and "no Result Table" in r.reason


async def test_answering_without_a_query_is_incorrect(telemetry_db, semantic_layer_path, tmp_path):
    r, _ = await run_one([[TextChunk("It is 8443.")]], telemetry_db, semantic_layer_path, tmp_path)
    assert not r.correct and "no Result Table" in r.reason


async def test_any_successful_result_table_may_match(telemetry_db, semantic_layer_path, tmp_path):
    scripts = [query("SELECT 1 AS x", "a"), query(GOOD, "b"), DONE]
    r, _ = await run_one(scripts, telemetry_db, semantic_layer_path, tmp_path)
    assert r.correct


async def test_ordered_question_requires_order(telemetry_db, semantic_layer_path, tmp_path):
    q = Question(id="o", question="flow ports by bytes, biggest first", ordered=True,
                 sql="SELECT dport FROM flows GROUP BY dport ORDER BY SUM(bytes) DESC")
    asc = "SELECT dport FROM flows GROUP BY dport ORDER BY SUM(bytes) ASC"
    r, _ = await run_one([query(asc), DONE], telemetry_db, semantic_layer_path, tmp_path, question=q)
    assert not r.correct
    q2 = Question(**{**q.__dict__, "ordered": False})
    r, _ = await run_one([query(asc), DONE], telemetry_db, semantic_layer_path, tmp_path, question=q2)
    assert r.correct


async def test_llm_sees_only_the_question_and_no_telemetry_values(telemetry_db, semantic_layer_path, tmp_path):
    r, llm = await run_one([query(GOOD), DONE], telemetry_db, semantic_layer_path, tmp_path)
    sent = llm.all_sent_text()
    assert Q.question in sent
    assert "Return dport" in sent
    for value in all_telemetry_values(telemetry_db):
        if len(value) >= 4:
            assert value not in sent
    assert llm.tools_seen_names == ["run_query", "run_count_query", "describe_table", "add_to_scope", "show_table", "show_chart"]


async def test_cost_and_tokens_come_from_client_usage(telemetry_db, semantic_layer_path, tmp_path):
    # the scripted fake emits UsageChunk(100, 20, 0.0012) after each of the two LLM steps
    r, _ = await run_one([query(GOOD), DONE], telemetry_db, semantic_layer_path, tmp_path)
    assert r.cost == pytest.approx(0.0024) and r.prompt_tokens == 200 and r.completion_tokens == 40


async def test_usage_meter_totals_cached_tokens():
    from flood_agent.evalset.client import UsageMeter
    from flood_agent.llm import UsageChunk

    class Inner:
        async def stream_chat(self, messages, tools, reasoning=None, session_id=None):
            yield UsageChunk(100, 20, 0.001, cached_tokens=80)
            yield UsageChunk(100, 20, 0.001, cache_write_tokens=30)

    meter = UsageMeter(Inner())
    async for _ in meter.stream_chat([], []):
        pass
    assert meter.usage["cached_tokens"] == 80
    assert meter.usage["cache_write_tokens"] == 30


async def test_client_exception_is_recorded_not_raised(telemetry_db, semantic_layer_path, tmp_path):
    def boom(messages):
        raise RuntimeError("HTTP 500")

    r, _ = await run_one([boom], telemetry_db, semantic_layer_path, tmp_path)
    assert not r.correct and "HTTP 500" in r.error


def test_summary_and_reports():
    R = runner.QuestionResult
    results = [
        R("q1", "m/a", True, "", 0, 2.0, 0.01, 10, 5, 0),
        R("q2", "m/a", False, "values: x", 2, 4.0, 0.03, 10, 5, 0),
        R("q1", "m/b", True, "", 1, 1.0, None, None, None, 1),
    ]
    summary = runner.summarize(results)
    a = summary["m/a"]
    assert a["correct"] == 1 and a["total"] == 2 and a["retries"] == 2
    assert a["mean_latency_s"] == pytest.approx(3.0) and a["cost"] == pytest.approx(0.04)
    assert summary["m/b"]["cost"] is None
    md = runner.render_markdown(summary, results)
    assert "m/a" in md and "50%" in md and "q2" in md
    data = json.loads(runner.render_json(summary, results))
    assert data["summary"]["m/a"]["correct"] == 1 and len(data["results"]) == 3


def test_main_requires_api_key(monkeypatch, capsys):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert runner.main(["--db", "x.db"]) == 2
    assert "OPENROUTER_API_KEY" in capsys.readouterr().err


@pytest.mark.tool_errors
async def test_eval_limits_ignore_the_operators_environment(telemetry_db, semantic_layer_path, tmp_path, monkeypatch):
    # Models must be scored under the same limits on every machine: defaults.toml, not the shell or .env.
    monkeypatch.setenv("MAX_FAILED_ATTEMPTS", "1")  # would make the Agent give up after the first failure
    scripts = [query("SELECT nope FROM flows", "a"), query(GOOD, "b"), DONE]
    r, _ = await run_one(scripts, telemetry_db, semantic_layer_path, tmp_path)
    assert r.correct and r.retries == 1


def test_main_reports_invalid_settings_instead_of_a_traceback(monkeypatch, capsys):
    monkeypatch.setenv("PORT", "abc")  # irrelevant to the runner, but still an invalid setting
    assert runner.main(["--db", "x.db"]) == 2
    assert "port" in capsys.readouterr().err.lower()


COUNT_Q = Question(
    id="total-flow-count",
    question="How many Flow Records are there in total? Return a single number.",
    sql="SELECT COUNT(*) AS flows FROM flows",
)


def count(sql, call_id="c1"):
    return [tool_call("run_count_query", call_id, sql=sql, title="T")]


async def test_a_right_run_count_query_answer_is_correct_without_a_result_table(
    telemetry_db, semantic_layer_path, tmp_path
):
    r, _ = await run_one([count(COUNT_Q.sql), DONE], telemetry_db, semantic_layer_path, tmp_path, COUNT_Q)
    assert r.correct and r.matched_table == "run_count_query" and r.result_tables == 0 and r.count_queries == 1


async def test_a_wrong_run_count_query_answer_is_incorrect(telemetry_db, semantic_layer_path, tmp_path):
    sql = "SELECT COUNT(*) FROM flows WHERE dport = 443"
    r, _ = await run_one([count(sql), DONE], telemetry_db, semantic_layer_path, tmp_path, COUNT_Q)
    assert not r.correct and r.count_queries == 1 and "row count" not in r.reason and r.reason


@pytest.mark.tool_errors
async def test_a_rejected_count_query_is_not_an_answer(telemetry_db, semantic_layer_path, tmp_path):
    r, _ = await run_one([count("SELECT dport FROM flows"), DONE], telemetry_db, semantic_layer_path, tmp_path, COUNT_Q)
    assert not r.correct and r.count_queries == 0 and r.reason == "no Result Table or count answer was produced"


async def test_a_count_does_not_answer_a_question_that_wants_a_table(telemetry_db, semantic_layer_path, tmp_path):
    r, _ = await run_one([count("SELECT COUNT(*) FROM flows"), DONE], telemetry_db, semantic_layer_path, tmp_path)
    assert not r.correct and r.count_queries == 1


async def test_an_unregistered_rt_table_is_never_counted_as_a_result(telemetry_db, semantic_layer_path, tmp_path):
    import sqlite3

    def factory(model, question_id):
        db = tmp_path / "work" / "fake_model" / Q.id / "eval" / "results.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(db) as con:  # the right answer, but no registry row: an orphan
            con.execute("CREATE TABLE rt_20200101_000000 AS SELECT 0 AS dport, 0 AS total")
        return ScriptedLLM(query("SELECT 1 AS dport, 1 AS total", "a"), DONE)

    [r] = await runner.run_eval(["fake/model"], [Q], telemetry_db, semantic_layer_path, factory, tmp_path / "work")
    assert r.result_tables == 1
    assert r.matched_table is None or "rt_2020" not in r.matched_table


def sent_text(llm) -> str:
    return json.dumps(llm.calls[0])


async def test_a_question_with_a_sql_cell_above_sends_what_the_cell_ran(telemetry_db, semantic_layer_path, tmp_path):
    q = Question(id="q", question="Which flow port is first above?", sql=GOOD,
                 above=[{"kind": "sql", "sql": "SELECT dport, SUM(bytes) AS b FROM flows GROUP BY dport"}])
    r, llm = await run_one([query(GOOD), DONE], telemetry_db, semantic_layer_path, tmp_path, q)
    sent = llm.calls[0]
    assert r.correct
    assert any(m["role"] == "user" and m["content"].startswith("[SQL Cell, run by the user] SELECT dport") for m in sent)
    assert sent[-1] == {"role": "user", "content": "Which flow port is first above?"}


async def test_only_ticked_markdown_and_a_show_cell_reach_the_question(telemetry_db, semantic_layer_path, tmp_path):
    q = Question(id="q", question="How many flows?", sql=GOOD, above=[
        {"kind": "markdown", "text": "TICKED-NOTE", "send_to_ai": True},
        {"kind": "markdown", "text": "UNTICKED-NOTE", "send_to_ai": False},
        {"kind": "show", "command": "DESCRIBE TABLE", "table": "flows"},
    ])
    _, llm = await run_one([query(GOOD), DONE], telemetry_db, semantic_layer_path, tmp_path, q)
    text = sent_text(llm)
    assert "[Markdown note]" in text and "TICKED-NOTE" in text and "UNTICKED-NOTE" not in text
    assert "[SHOW Cell, run by the user] DESCRIBE TABLE flows" in text


async def test_the_judge_reads_only_the_ai_cells_tables_not_those_of_cells_above(telemetry_db, semantic_layer_path, tmp_path):
    q = Question(id="q", question="top flow port", sql=GOOD, above=[{"kind": "sql", "sql": GOOD}])
    wrong = "SELECT dport, SUM(bytes) AS total FROM flows GROUP BY dport ORDER BY total ASC LIMIT 1"
    r, _ = await run_one([query(wrong), DONE], telemetry_db, semantic_layer_path, tmp_path, q)
    assert not r.correct  # the correct table above does not count


def test_the_multi_cell_golden_questions_exist():
    from flood_agent.evalset.golden import load_golden

    by_id = {q.id: q for q in load_golden()}
    kinds = {c["kind"] for q in by_id.values() for c in q.above or []}
    assert len([q for q in by_id.values() if q.above]) == 3 and kinds == {"sql", "markdown", "show"}
