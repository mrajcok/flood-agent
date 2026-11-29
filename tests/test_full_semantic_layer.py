"""Full Semantic Layer (ticket #4): tested at the Agent turn seam with the scripted fake LLM."""

import sqlite3
from pathlib import Path

import pytest
from conftest import (
    AgentForTest,
    ScriptedLLM,
    add_ai_cell,
    collect,
    config_for_test,
    last_tool_result,
    tool_call,
)

from flood_agent.generator import END_MS, START_MS
from flood_agent.llm import TextChunk
from flood_agent.semantic_layer import SemanticLayer

REAL = Path(__file__).parent.parent / "semantic_layer.yaml"


@pytest.fixture
async def real_layer_agent(tmp_path, telemetry_db):
    """Factory for started Agents on the real Semantic Layer; closed at teardown."""
    agents = []

    async def _make(llm, tmp_path=tmp_path, telemetry_db=telemetry_db):
        agent = AgentForTest(config_for_test(tmp_path, telemetry_db, REAL), lambda model: llm)
        await agent.start()
        agents.append(agent)
        return agent

    yield _make
    for agent in agents:
        await agent.aclose()


async def test_the_shipped_layers_shared_part_and_table_sections_hold_what_the_llm_needs(real_layer_agent):
    llm = ScriptedLLM([TextChunk("ok")])
    agent = await real_layer_agent(llm)
    nb = agent.notebooks.create_notebook()
    cell = add_ai_cell(agent, nb, prompt="SYN packets from 10.1.0.0/16 in the last hour?",
                       scope=("flows", "dns_metadata", "diameter"))
    [e async for e in agent.notebooks.run_cell(nb, cell)]
    system, addition, _prompt = llm.calls[0]
    shared, sections = system["content"], addition["content"]
    # the shared part (dialect, functions, one line per table) in the system prompt, then the Result Tables
    order = ["\ndialect: ", "\nfunctions:\n", "\ntelemetry_tables:\n", "\n# Result Tables\n"]
    positions = [shared.index(heading) for heading in order]
    assert positions == sorted(positions)
    # every table's section, then the metrics, in the addition
    order = ["\nflows:\n", "\ndns_metadata:\n", "\ndiameter:\n", "\nmetrics:\n"]
    positions = [sections.index(heading) for heading in order]
    assert positions == sorted(positions)
    # labels and keywords are the page's alone
    assert "label:" not in shared + sections and "keywords:" not in shared + sections
    # dialect, Time Key rule, now() for relative phrases
    assert "sqlite" in shared and "etime" in shared
    assert "now()" in shared and "last hour" in shared
    # absolute times are TIMESTAMP literals: the instructions say so and the Semantic Layer shows one
    assert "UTC `TIMESTAMP` literal" in shared and "never as epoch ms" in shared
    assert "etime >= TIMESTAMP '2026-01-01 00:00' AND etime < TIMESTAMP '2026-01-08 00:00'" in " ".join(shared.split())
    # enums so names map to values
    for needle in ("TCP", "UDP", "ICMP", "SYN", "ACK", "FIN", "RST", "PSH", "URG"):
        assert needle in sections
    # UDF documented with Ocient caveat, and common metrics
    assert "in_cidr" in shared and "Ocient" in shared
    assert "bits" in sections.lower() and "top talkers" in sections.lower()


async def test_in_cidr_works_in_llm_generated_query_via_mcp(make_agent):
    sql = (
        "SELECT dport, COUNT(*) AS n FROM flows "
        "WHERE in_cidr(sip, '172.30.41.0/24') AND NOT in_cidr(sip, '10.0.0.0/8') GROUP BY dport"
    )
    llm = ScriptedLLM([tool_call("run_query", sql=sql, title="cidr")], [TextChunk("done")])
    agent = await make_agent(llm)
    await collect(agent, "traffic from 172.30.41.0/24", scope=("flows",))
    meta = last_tool_result(llm.calls[1])
    assert meta["success"] is True and meta["row_count"] == 1
    assert agent.fetch_rows(meta["result_table"])["rows"] == [[8443, 2]]


def test_shipped_layer_shape_is_stable_for_table_formatting_and_generator():
    data = SemanticLayer(REAL).data
    cols = data["tables"]["flows"]["columns"]
    assert cols["proto"]["enum"] == {6: "TCP", 17: "UDP", 1: "ICMP", 132: "SCTP"}
    assert cols["tcp_flags"]["enum_bits"][2] == "SYN"
    assert cols["bytes"]["unit"] == "bytes" and cols["etime"]["unit"] == "epoch ms UTC"
    assert "window_start" not in data and "window_end" not in data


def test_diameter_is_a_telemetry_table_with_named_codes(generated_db):
    layer = SemanticLayer(REAL)  # loading it runs the startup checks
    assert layer.table_names() == ["flows", "dns_metadata", "diameter"]
    assert layer.time_key("diameter") == "etime"
    con = sqlite3.connect(generated_db)
    in_database = [r[1] for r in con.execute("PRAGMA table_info(diameter)")]
    assert list(layer.data["tables"]["diameter"]["columns"]) == in_database
    for column in ("application_id", "command_code", "result_code", "experimental_result_code", "rat_type",
                   "cancellation_type", "proto"):
        generated = {v for (v,) in con.execute(f"SELECT DISTINCT {column} FROM diameter") if v is not None}
        assert generated <= set(layer.data["tables"]["diameter"]["columns"][column]["enum"]), column
    con.close()
    fmt = layer.column_formats(["application_id", "command_code", "result_code", "experimental_result_code",
                                "rat_type", "cancellation_type", "proto", "stime", "status"])
    assert fmt["application_id"]["map"] == {"16777251": "S6a", "16777238": "Gx", "4": "Gy"}
    assert fmt["command_code"]["map"]["317"] == "CLR" and fmt["command_code"]["map"]["272"] == "CCR"
    assert fmt["result_code"]["map"]["5001"] == "DIAMETER_AVP_UNSUPPORTED"
    assert fmt["experimental_result_code"]["map"]["5001"] == "DIAMETER_ERROR_USER_UNKNOWN"
    assert fmt["rat_type"]["map"]["1006"] == "NR"
    assert fmt["cancellation_type"]["map"]["2"] == "SUBSCRIPTION_WITHDRAWAL"
    assert fmt["proto"]["map"]["132"] == "SCTP"
    assert fmt["stime"]["kind"] == "time" and fmt["status"]["kind"] == "plain"


@pytest.mark.parametrize("metric", ["failure_rate", "timeouts_per_minute"])
def test_diameter_metrics_run_on_the_generated_database(generated_db, metric):
    sql = SemanticLayer(REAL).data["metrics"][metric]["sql"]
    con = sqlite3.connect(generated_db)
    result = con.execute(sql.replace("<start>", str(START_MS)).replace("<end>", str(END_MS))).fetchall()
    con.close()
    assert result
    if metric == "failure_rate":
        assert all(0 <= rate <= 1 for _command, rate in result) and any(rate > 0 for _command, rate in result)


def test_dns_metadata_is_a_telemetry_table_with_named_codes():
    layer = SemanticLayer(REAL)
    assert "dns_metadata" in layer.table_names()
    fmt = layer.column_formats(["rtype", "qtype", "rcode", "opcode", "proto", "etime"])
    assert fmt["rtype"]["kind"] == "enum" and fmt["rtype"]["map"]["28"] == "AAAA"
    assert fmt["qtype"]["map"]["1"] == "A" and fmt["rcode"]["map"]["3"] == "NXDOMAIN"
    assert fmt["opcode"]["map"]["4"] == "NOTIFY" and fmt["proto"]["map"]["17"] == "UDP"
    assert fmt["etime"]["kind"] == "time"
    cols = layer.data["tables"]["dns_metadata"]["columns"]
    assert "enum" not in cols["flags"] and "enum" not in cols["rsection"]
    assert "top_names" in layer.data["metrics"]
