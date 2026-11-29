"""Refresh a Count Display: POST /api/notebook-displays/{id}/refresh runs its stored count query again, without the
LLM, and overwrites the number and its "as of" time (HTTP seam, ADR 0006)."""

import re
import sqlite3
import threading
from contextlib import closing

import pytest
from conftest import Clock, ScriptedLLM, run_of, tool_call
from conftest import ask as run_in_notebook

from flood_agent.llm import TextChunk

HOUR = 3_600_000
RECENT_COUNT = "SELECT COUNT(*) FROM flows WHERE etime > now() - 1500"  # 2 at 1700000003000, 1 at ...3600
SLOW = "SELECT COUNT(*) FROM " + ", ".join(f"flows t{n}" for n in range(18))


def ask(build_agent, web_client, sql=RECENT_COUNT):
    """An AI Cell that runs one count query. Returns (client, agent, clock, llm, notebook id, display id)."""
    clock = Clock()
    llm = ScriptedLLM([tool_call("run_count_query", sql=sql, title="Recent flows")], [TextChunk("Two flows.")])
    agent = build_agent(llm, clock=clock)
    client = web_client(agent)
    nb, _, _ = run_in_notebook(client, "go", scope="flows")
    display_id = int(re.search(r'data-display-id="(\d+)"', client.get(f"/n/{nb}").text).group(1))
    return client, agent, clock, llm, nb, display_id


def refresh(client, display_id):
    return client.post(f"/api/notebook-displays/{display_id}/refresh")


def shown(client, nb):
    page = client.get(f"/n/{nb}").text
    value = re.search(r'class="count-value"[^>]*>([\d,]+)<', page).group(1)
    return int(value.replace(",", "")), int(re.search(r'data-as-of-ms="(\d+)"', page).group(1))


def set_stored_sql(agent, sql):
    with closing(sqlite3.connect(agent.databases.app_db)) as con, con:
        con.execute("UPDATE run_displays SET definition=json_set(definition, '$.sql', ?)", (sql,))


def test_refresh_gives_a_new_number_and_a_new_as_of_time_that_survive_a_reload(build_agent, web_client, monkeypatch):
    monkeypatch.setenv("FIXED_NOW_MS", "1700000003000")
    client, _, clock, _, nb, display_id = ask(build_agent, web_client)
    assert shown(client, nb) == (2, clock.ms)

    monkeypatch.setenv("FIXED_NOW_MS", "1700000003600")
    clock.ms += HOUR
    r = refresh(client, display_id)

    assert r.status_code == 200
    assert r.json() == {"value": 1, "computed_at_ms": clock.ms}
    assert shown(client, nb) == (1, clock.ms)


def test_a_query_that_times_out_fails_plainly_and_keeps_the_old_number(
        build_agent, web_client, monkeypatch, query_runner):
    monkeypatch.setenv("FIXED_NOW_MS", "1700000003000")
    client, agent, clock, _, nb, display_id = ask(build_agent, web_client)
    before = shown(client, nb)
    set_stored_sql(agent, SLOW)
    agent.queries = query_runner(agent.tables.readable, timeout_s=0.01)
    clock.ms += HOUR

    r = refresh(client, display_id)

    assert r.status_code == 422 and "time limit" in r.json()["detail"]
    assert shown(client, nb) == before


def test_the_stored_query_goes_through_the_same_one_number_and_safety_checks(build_agent, web_client):
    client, agent, clock, _, nb, display_id = ask(build_agent, web_client)
    before = shown(client, nb)
    clock.ms += HOUR
    for bad in ("DROP TABLE flows", "SELECT sip FROM flows", "SELECT COUNT(*) FROM nope",
                "SELECT COUNT(*) FROM flows GROUP BY sip"):
        set_stored_sql(agent, bad)
        assert refresh(client, display_id).status_code == 422, bad
        assert shown(client, nb) == before


@pytest.mark.parametrize("stored, detail", [
    ("SELECT COUNT(*) FROM rt_20200101_000000", "A table this query reads has expired or been deleted. "
                                                "Ask again to regenerate it."),
    ("SELECT COUNT(*) FROM pragma_table_info('flows')", "Access to a table or column was denied."),
])
def test_a_refused_refresh_says_a_table_has_expired_only_when_one_has(build_agent, web_client, stored, detail):
    client, agent, _, _, nb, display_id = ask(build_agent, web_client)
    before = shown(client, nb)
    set_stored_sql(agent, stored)

    r = refresh(client, display_id)

    assert r.status_code == 422 and r.json()["detail"] == detail
    assert shown(client, nb) == before


def test_a_second_refresh_while_one_runs_is_a_conflict(build_agent, web_client, monkeypatch):
    client, agent, _, _, _, display_id = ask(build_agent, web_client)
    started, release, real = threading.Event(), threading.Event(), agent.queries.count

    def slow(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return real(*args, **kwargs)

    monkeypatch.setattr(agent.queries, "count", slow)
    first = []
    t = threading.Thread(target=lambda: first.append(refresh(client, display_id)))
    t.start()
    assert started.wait(5)
    try:
        assert refresh(client, display_id).status_code == 409
    finally:
        release.set()
        t.join(5)
    assert first[0].status_code == 200
    monkeypatch.setattr(agent.queries, "count", real)
    assert refresh(client, display_id).status_code == 200  # the guard is released


def test_unknown_displays_are_not_found(build_agent, web_client):
    client, *_ = ask(build_agent, web_client)
    assert refresh(client, 9999).status_code == 404


def test_the_llm_is_told_nothing_and_its_earlier_text_is_left_alone(build_agent, web_client, monkeypatch):
    monkeypatch.setenv("FIXED_NOW_MS", "1700000003000")
    client, agent, clock, llm, nb, display_id = ask(build_agent, web_client)
    calls, messages = len(llm.calls), run_of(agent, nb)["messages"]

    monkeypatch.setenv("FIXED_NOW_MS", "1700000003600")
    clock.ms += HOUR
    refresh(client, display_id)

    assert len(llm.calls) == calls and run_of(agent, nb)["messages"] == messages


def test_a_notebook_deleted_mid_refresh_is_not_found(build_agent, web_client, monkeypatch):
    client, agent, _, _, nb, display_id = ask(build_agent, web_client)
    real = agent.queries.count

    def delete_then_run(*args, **kwargs):
        agent.notebooks.delete_notebook(nb)
        return real(*args, **kwargs)

    monkeypatch.setattr(agent.queries, "count", delete_then_run)
    r = refresh(client, display_id)
    assert r.status_code == 404 and r.json()["detail"] == "unknown Count Display"
