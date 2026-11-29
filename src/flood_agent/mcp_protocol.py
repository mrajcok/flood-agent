"""Wire constants shared by the MCP client (`mcp_connection`) and server (`mcp_server`)."""

# Request `_meta` key carrying the User a call is made for. Required on every tool.
META_USER = "flood_agent/user"

# Request `_meta` key carrying the row cap the user chose for this turn. Required on run_query.
META_MAX_RESULT_ROWS = "flood_agent/max_result_rows"

# Request `_meta` key carrying the Telemetry tables in the Run's Semantic Layer scope, the only ones the call's query may
# read. Required on run_query and run_count_query.
META_SCOPE = "flood_agent/scope"

# Tools that take LLM-written SQL; failed attempts count toward the per-turn retry limit.
QUERY_TOOLS = ("run_query", "run_count_query")
