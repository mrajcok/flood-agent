"""The Semantic Layer's matcher: which Telemetry tables a prompt's words call for."""

import pytest

from flood_agent.semantic_layer import SemanticLayer

LAYER = """\
dialect: sqlite
tables:
  flows:
    keywords: [flow, netflow]
  dns_metadata:
    keywords: [{word: dns, whole_word: true}, dns_metadata]
  diameter:
    keywords: [imsi, {word: gx, whole_word: true}]
  untagged: {}
"""


@pytest.fixture
def layer(tmp_path) -> SemanticLayer:
    path = tmp_path / "layer.yaml"
    path.write_text(LAYER)
    return SemanticLayer(path)


@pytest.mark.parametrize("prompt, tables", [
    ("top flows per minute", ("flows",)),
    ("Flows and NETFLOW", ("flows",)),
    ("show (flows),please", ("flows",)),
    ("did the buffer overflow?", ()),  # only at the start of a word
    ("IMSIs seen on Gx", ("diameter",)),
    ("gxe errors", ()),  # a whole-word keyword is not the start of a longer word
    ("agx", ()),
    ("DNS answers", ("dns_metadata",)),
    ("dnssec", ()),
    ("count the dns_metadata rows", ("dns_metadata",)),
    ("rt_flows_old", ()),  # an underscore does not start a word
    ("imsi lookups joined to flows over dns", ("flows", "dns_metadata", "diameter")),  # in the layer's order
    ("", ()),
])
def test_a_prompt_calls_for_the_tables_whose_keywords_start_a_word_in_it(layer, prompt, tables):
    assert layer.matching(prompt) == tables
