# work items
- when might a system one model like Jev be useful in this application? Maybe with chosing what to include in the semantic layer?
- if a user types in IP addresses, CIDR blocks or values for any sensitive columns replace them with dummy values so the LLM never sees them, then have the agent replace them in the LLM-generated SQL with the real values. Maybe have a separate textbox for entering a list of sensitive items with a drop-down type: IP, IMSI, etc.?

# periodically
- run /improve-codebase-architecture with Opus high

# maybe / TBD
- ability to share a copy of a notebook with another user. But I don't know how to share an AI cell. Would just the prompt and table results be shared? But the app can't copy a result table to another person's schema.
- can the system prompt be made more lean?
- more eval? In particular, there were eval errors with (I think) GLM-5.3. Can we adjust the prompts/semantic layer to get better results, or do we need to use a better model?
- give each user a "computer"--i.e., a docker sandbox where LLM-generated code can run to analyze data in a result table. This could be tricky: how could we ensure the LLM never sees the data?
- validate against the Vega-Lite v5 JSON schema in show_chart. This catches every structural mistake, but it adds a dependency and a large schema file.
- ability to paste an image into the prompt and have it be processed by the LLM.
- add the ability to add secondary indexes to a table
- inform users of more efficient ways to write queries. E.g., if joining a small set of IP addresses, use IN rather than a lookup table join because the secondary indexes are faster.
- AI cell: add a toggle (off by default) for prompt results/answers to go to the LLM. Are there cases we want the LLM to see the data? What if the data is sensitive? Maybe based on the table that was queried we might block this operation. I think we need a systems engineer to weigh in on this. This will likely get solved with the Chris H. project.
  - should the sql cell also have a "Send query results to the LLM" checkbox and be un-checked by default? How about a send results table rows to the LLM?

# Possible project names
Acronym	Expansion	Best Vibe
- F-NATCH	- Notebook for AI, Telemetry, Chat, and Hunting;	Closest phonetic match to F-WATCH
- F-NATS - Notebook for AI, Telemetry, and SQL;	Most accurate to your - exact tech stack
- F-NASH	- Notebook for AI, SQL, and Hunting;	Best blend of SQL querying - and threat hunting
- F-CANOPY - Cyber AI Notebook for Operations, Peering, and telemetrY. Suggests overarching visibility across carrier networks and peering borders.