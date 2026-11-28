# work items
- in SQL cell, add a time picker to set time fields. Maybe show an icon or something next to the numeric value, and/or allow SQL statements to use ISO timestamps or something.
- ability to share a copy of a notebook with another user
  - Export / Import of a notebook as JSON.
- if a user types in IP addresses or IMSIs or ... replace them with dummy values so the LLM never sees them, then have the agent replace them with the real values in any LLM-generated SQL. Maybe have a separate textbox for entering a list of sensitive items with a drop-down type: IP, IMSI, etc.?
- AI cell: add a toggle (off by default) for prompt results/answers to go to the LLM. Are there cases we want the LLM to see the data? What if the data is sensitive? Maybe based on the table that was queried we might block this operation. I think we need a systems engineer to weigh in on this. This will likely get solved with the Chris H. project.
  - should the sql cell should also have a "Send (query or results?) to AI" checkbox and be ticked by default?
- Run all / Run all below. This is the start of the workflow idea, and #106 ruled it out.
- more eval. In particular, there were eval errors with (I think) GLM-5.3. Can we adjust the prompts/semantic layer to get better ressults, or do we need to use a better model?
- can the system prompt be made more lean?
- how can we do some kind of progressive disclosure for the semantic layer? E.g. if an analyst is asking about IPFIX data, I don't want to include diameter schema information in the semantic layer part of the system prompt. Maybe Ocient's Defender already does this.

# periodically
- run /improve-codebase-architecture with Opus high

# maybe
- validate against the Vega-Lite v5 JSON schema in show_chart. This catches every structural mistake, but it adds a dependency and a large schema file.
- ability to paste an image into the prompt and have it be processed by the LLM.
- add the ability to add secondary indexes to a table
- inform users of more efficient ways to write queries. E.g., if joining a small set of IP addresses, use IN rather than a lookup table join because the secondary indexes are faster.

# Possible project names
Acronym	Expansion	Best Vibe
F-NATCH	- Notebook for AI, Telemetry, Chat, and Hunting;	Closest phonetic match to F-WATCH
F-NATS	- Notebook for AI, Telemetry, and SQL;	Most accurate to your exact tech stack
F-NASH	- Notebook for AI, SQL, and Hunting;	Best blend of SQL querying and threat hunting
F-CANOPY — Cyber AI Notebook for Operations, Peering, and telemetrY. Suggests overarching visibility across carrier networks and peering borders.