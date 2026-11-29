from pathlib import Path

import pytest
import yaml

from flood_agent.semantic_layer import Keyword, SemanticLayer

REAL = Path(__file__).parent.parent / "semantic_layer.yaml"


def test_shipped_semantic_layer_declares_dialect_time_key_and_column_examples():
    sl = SemanticLayer(REAL)
    assert sl.data["dialect"] == "sqlite" and sl.data["time_key"] == "etime"
    for name, col in sl.data["tables"]["flows"]["columns"].items():
        assert "example" in col, name
    assert "window_end" not in sl.data and "window_start" not in sl.data


def test_the_system_prompt_asks_for_thousands_separators_in_stated_counts():
    prompt = SemanticLayer(REAL).system_prompt()
    assert "thousands separators" in prompt and "17,392" in prompt



def test_only_the_diameter_subscriber_and_device_columns_are_restricted():
    assert SemanticLayer(REAL).restricted_columns() == {
        "flows": (), "dns_metadata": (), "diameter": ("imsi", "msisdn", "imei")}


def test_a_restricted_that_is_not_a_boolean_is_refused(tmp_path):
    layer = tmp_path / "layer.yaml"
    layer.write_text("tables:\n  subscribers:\n    columns:\n      imsi: {type: TEXT, restricted: 'yes'}\n")
    with pytest.raises(ValueError, match="restricted on column subscribers.imsi"):
        SemanticLayer(layer)


def test_the_system_prompt_says_what_a_restricted_column_means_and_an_addition_marks_which_columns_are():
    layer = SemanticLayer(REAL)
    prompt = " ".join(layer.system_prompt().split())
    assert ("Columns marked restricted identify a Subscriber or device. The result of any query that reads a table with "
            "such a column, even without selecting it, and anything queried from that result, can only be downloaded "
            "encrypted.") in prompt
    assert "restricted: true" not in prompt
    assert "restricted: true" in layer.addition(["diameter"], [])
    assert "restricted: true" not in layer.addition(["flows", "dns_metadata"], [])


LABELLED = """\
dialect: sqlite
time_key: etime
time_key_rule: Filter on etime.
tables:
  flows:
    label: Label-Flows
    keywords: [kw-netflow, {word: kw-gx, whole_word: true}]
    summary: One Flow Record per row.
    description: Flow detail.
    columns:
      proto: {type: INTEGER, enum: {6: TCP}}
      etime: {type: INTEGER, unit: epoch ms UTC}
  dns:
    summary: One DNS record per row.
    columns:
      etime: {type: INTEGER, unit: epoch ms UTC}
functions:
  now: {signature: now(), description: The current time.}
metrics:
  rate:
    tables: [flows]
    description: Flow rate.
    sql: COUNT(*) / 60
  both:
    tables: [flows, dns]
    description: Joined.
    sql: SELECT 1 FROM flows JOIN dns
"""


def labelled(tmp_path, text=LABELLED):
    path = tmp_path / "layer.yaml"
    path.write_text(text)
    return SemanticLayer(path)


def test_the_shared_part_is_the_dialect_and_time_key_then_the_functions_then_one_line_per_table(tmp_path):
    assert labelled(tmp_path).shared_part() == """\
dialect: sqlite
time_key: etime
time_key_rule: Filter on etime.
functions:
  now:
    signature: now()
    description: The current time.
telemetry_tables:
  flows: One Flow Record per row.
  dns: One DNS record per row.
"""


FLOWS_PART = """\
flows:
  description: Flow detail.
  columns:
    proto:
      type: INTEGER
      enum:
        6: TCP
    etime:
      type: INTEGER
      unit: epoch ms UTC
"""
DNS_PART = """\
dns:
  columns:
    etime:
      type: INTEGER
      unit: epoch ms UTC
"""
RATE = """\
  rate:
    description: Flow rate.
    sql: COUNT(*) / 60
"""
BOTH = """\
  both:
    description: Joined.
    sql: SELECT 1 FROM flows JOIN dns
"""


def test_an_addition_is_each_new_tables_own_part_then_the_metrics_now_complete(tmp_path):
    layer = labelled(tmp_path)
    assert layer.addition(["flows"], []) == FLOWS_PART + "metrics:\n" + RATE
    assert layer.addition(["dns"], []) == DNS_PART  # `both` waits for flows


def test_a_join_metric_comes_with_the_last_of_its_tables_and_only_then(tmp_path):
    layer = labelled(tmp_path)
    assert layer.addition(["dns"], ["flows"]) == DNS_PART + "metrics:\n" + BOTH
    assert layer.addition(["dns", "flows"], []) == (  # in the order described, whatever order asked
        FLOWS_PART + DNS_PART + "metrics:\n" + RATE + BOTH)


def test_tables_are_put_in_the_order_described_without_repeats_or_unknown_names(tmp_path):
    assert labelled(tmp_path).in_order(["dns", "nope", "flows", "dns"]) == ("flows", "dns")


FLOW_METRICS = {"bits_per_second", "packets_per_second", "top_talkers", "per_minute_series"}


@pytest.mark.parametrize("new, in_scope, metrics", [
    ("flows", [], FLOW_METRICS),
    ("dns_metadata", [], {"top_names"}),
    ("diameter", [], {"failure_rate", "timeouts_per_minute"}),
    ("dns_metadata", ["flows"], {"top_names", "flows_dns_join"}),
    ("diameter", ["flows"], {"failure_rate", "timeouts_per_minute", "flows_subscriber_join"}),
])
def test_each_shipped_metric_comes_once_every_table_it_reads_is_in_scope(new, in_scope, metrics):
    assert set(yaml.safe_load(SemanticLayer(REAL).addition([new], in_scope))["metrics"]) == metrics


@pytest.mark.parametrize("tables", ["", "    tables: []\n", "    tables: [flows, nope]\n", "    tables: flows\n"])
def test_a_metric_that_does_not_name_described_tables_is_refused(tmp_path, tables):
    with pytest.raises(ValueError, match="metric 'rate'"):
        labelled(tmp_path, LABELLED.replace("    tables: [flows]\n", tables))


def test_the_pieces_together_carry_everything_in_the_shipped_layer():
    layer = SemanticLayer(REAL)
    pieces = yaml.safe_load(layer.shared_part()) | yaml.safe_load(layer.addition(layer.table_names(), []))
    metrics = pieces["metrics"]
    source = yaml.safe_load(REAL.read_text())
    for key in ("dialect", "time_key", "time_key_rule", "time_key_example", "functions"):
        assert pieces[key] == source[key]
    for name, spec in source["tables"].items():
        assert pieces[name] == {"description": spec["description"], "columns": spec["columns"]}
        assert pieces["telemetry_tables"][name] == spec["summary"]
    assert metrics == {name: {"description": m["description"], "sql": m["sql"]} for name, m in source["metrics"].items()}


def test_a_table_has_a_label_and_keywords_some_of_them_whole_word(tmp_path):
    layer = labelled(tmp_path)
    assert layer.label("flows") == "Label-Flows"
    assert layer.keywords("flows") == (Keyword("kw-netflow"), Keyword("kw-gx", whole_word=True))
    assert layer.label("dns") == "dns" and layer.keywords("dns") == ()


def test_no_label_or_keyword_is_ever_rendered(tmp_path):
    layer = labelled(tmp_path)
    for text in (layer.system_prompt(), layer.addition(["flows", "dns"], [])):
        for hidden in ("Label-Flows", "kw-netflow", "kw-gx", "label:", "keywords:", "whole_word"):
            assert hidden not in text


@pytest.mark.parametrize("keywords", ["flow", "[1]", "[{word: gx, whole: true}]", "[{word: gx, whole_word: 'yes'}]"])
def test_a_malformed_keyword_is_refused(tmp_path, keywords):
    text = LABELLED.replace("[kw-netflow, {word: kw-gx, whole_word: true}]", keywords)
    with pytest.raises(ValueError, match="keywords of table 'flows'"):
        labelled(tmp_path, text)


def test_every_shipped_table_has_its_label_and_keywords():
    layer = SemanticLayer(REAL)
    assert [layer.label(t) for t in layer.table_names()] == ["IPFIX", "DNS metadata", "Diameter"]
    expected = {
        "flows": {Keyword("flow"), Keyword("netflow"), Keyword("ipfix")},
        "dns_metadata": {Keyword("dns", whole_word=True), Keyword("nxdomain")},
        "diameter": {Keyword("diameter"), Keyword("imsi"), Keyword("subscriber"), Keyword("gx", whole_word=True)},
    }
    for table, keywords in expected.items():
        assert keywords <= set(layer.keywords(table)), table


def test_every_shipped_table_has_one_line_in_the_shared_part_naming_its_records():
    lines = SemanticLayer(REAL).shared_part().split("telemetry_tables:\n")[1].splitlines()
    assert [line.split(":")[0].strip() for line in lines] == ["flows", "dns_metadata", "diameter"]
    for line, records in zip(lines, ("Flow Record", "DNS Response Record", "Diameter Transaction Record"), strict=True):
        assert records in line


def test_the_shipped_layer_and_instructions_hold_what_the_llm_needs():
    layer = SemanticLayer(REAL)
    shared, parts = layer.system_prompt(), layer.addition(layer.table_names(), [])
    # dialect, Time Key rule, now() for relative phrases
    assert "sqlite" in shared and "etime" in shared
    assert "now()" in shared and "last hour" in shared
    # absolute times are TIMESTAMP literals: the instructions say so and the Semantic Layer shows one
    assert "UTC `TIMESTAMP` literal" in shared and "never as epoch ms" in shared
    assert "etime >= TIMESTAMP '2026-01-01 00:00' AND etime < TIMESTAMP '2026-01-08 00:00'" in " ".join(shared.split())
    # enums so names map to values
    for needle in ("TCP", "UDP", "ICMP", "SYN", "ACK", "FIN", "RST", "PSH", "URG"):
        assert needle in parts
    # UDF documented with Ocient caveat, and common metrics
    assert "in_cidr" in shared and "Ocient" in shared
    assert "bits" in parts.lower() and "top talkers" in parts.lower()
