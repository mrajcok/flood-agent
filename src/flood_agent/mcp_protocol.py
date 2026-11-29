"""Wire constants shared by the MCP client (`mcp_connection`) and server (`mcp_server`)."""

# Request `_meta` key carrying the User a call is made for. Required on every tool.
META_USER = "flood_agent/user"

# Request `_meta` key carrying the row cap the user chose for this turn. Required on run_query.
META_MAX_RESULT_ROWS = "flood_agent/max_result_rows"

# Request `_meta` key carrying the Telemetry tables in the Run's Semantic Layer scope as the LLM step started, the only
# ones the call's query may read. Required on run_query and run_count_query.
META_SCOPE = "flood_agent/scope"

# Request `_meta` key carrying the Telemetry tables add_to_scope added earlier in the same LLM step, which are not yet in
# the scope above: a query on one is refused with word to try again in the next step. Absent means none.
META_ADDING = "flood_agent/scope_adding"

# Tools that take LLM-written SQL; failed attempts count toward the per-turn retry limit.
QUERY_TOOLS = ("run_query", "run_count_query")
