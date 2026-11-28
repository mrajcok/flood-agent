# Absolute times are timestamp literals

SQL writes an absolute time as the standard literal `TIMESTAMP '2026-01-01 00:00'`, always UTC. Ocient's Time Key `etime` is a `TIMESTAMP` column, so this is the SQL production will run, and a reader can see which time window a query covers, which epoch-ms integers hid. The columns of the SQLite stand-in hold epoch ms and SQLite has no such literal, so the SQLite query runner replaces each one with its epoch ms after checking that the statement is a single read-only SELECT, just before running it (`run`, `count` and `explain`). An Ocient query runner will pass the SQL through. Everything above the runner keeps the SQL as written: what is stored, shown, refreshed or opened as a SQL Cell has the readable form.

The runner accepts a date, optionally with a space or `T` and a time to the minute, second or millisecond, then optionally `Z` or ` UTC`; a bare date is midnight UTC. Anything else, an offset above all, is rejected rather than shifted, with one message that shows the format and holds nothing of the query (ADR 0001).

## Considered Options

- A CANOPY function such as `utc('2026-01-01 00:00')`, registered as a SQLite UDF. Rejected: it needs an Ocient mapping, and LLMs do not know it.
- Keep epoch ms. Rejected: nobody can read the window a query covers without converting the numbers, and it is not production SQL.

## Consequences

- A Trace's "Generated SQL" has the literal and its "Executed CTAS" has epoch ms: the latter records the statement SQLite ran.
- Raw epoch ms still works in SQLite.
- Whether Ocient takes the literal as written, compares it as UTC and prunes partitions is unverified: see the checklist in `docs/ocient/README.md`.
- Time arithmetic and time buckets (`now() - 3600 * 1000`, `(etime / 60000) * 60000`) still assume epoch-ms columns.
