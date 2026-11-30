"""now(): the current time in epoch ms, available to the LLM's SQL so it never writes absolute timestamps."""

import time

from flood_agent.mcp_server import ServerSettings
from flood_agent.semantic_layer import SemanticLayer
from flood_agent.tool_outcome import Counted


def test_now_is_the_wall_clock_in_epoch_ms(query_runner):
    count = query_runner().count
    before = int(time.time() * 1000)
    # flows hold 2023 timestamps, so "the last hour" is empty and "before now" is all of them
    assert count("SELECT COUNT(*) FROM flows WHERE etime > now() - 3600000") == Counted(0)
    assert count("SELECT COUNT(*) FROM flows WHERE etime < now()") == Counted(3)
    assert count(f"SELECT COUNT(*) FROM (SELECT now() AS n) WHERE n >= {before}") == Counted(1)


def test_a_fixed_now_can_be_set_for_reproducible_runs(query_runner, monkeypatch):
    monkeypatch.setenv("FIXED_NOW_MS", "1700000003000")  # just after the test flows' etimes
    sql = "SELECT COUNT(*) FROM flows WHERE etime > now() - 500"
    assert query_runner().count(sql) == Counted(1)


def test_the_server_passes_a_fixed_now_to_its_process():
    s = ServerSettings(telemetry_db="t", users_dir="u", users=(), query_timeout_s=1, chart_row_cap=1, telemetry_tables=(), fixed_now_ms=42)  # pyright: ignore
    assert s.to_env()["FIXED_NOW_MS"] == "42"
    assert ServerSettings.from_env(s.to_env()).fixed_now_ms == 42
    assert "FIXED_NOW_MS" not in ServerSettings(telemetry_db="t", users_dir="u", users=(), query_timeout_s=1, chart_row_cap=1, telemetry_tables=()).to_env()  # pyright: ignore


def test_the_system_prompt_has_no_time_in_it_so_it_can_be_cached():
    from pathlib import Path

    layer = SemanticLayer(Path(__file__).parent.parent / "semantic_layer.yaml")
    prompt = layer.system_prompt()
    assert prompt == layer.system_prompt()
    assert "window_end" not in prompt and "epoch ms 1" not in prompt
    assert "now()" in prompt
