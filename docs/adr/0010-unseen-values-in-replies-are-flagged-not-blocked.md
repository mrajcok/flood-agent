# Unseen values in a reply are flagged, not blocked

The LLM never sees telemetry (ADR 0001), so an IP address, domain or large number in its reply that it was never sent is probably invented. When an AI Cell's reply is complete, the app scans it for those tokens and compares them with what that LLM call received: the system prompt, the user messages, the tool results (Query Metadata) and the SQL of its own tool calls, including this step's. The LLM's own earlier prose does not count, so repeating an invented value is flagged again. Each unseen value is shown in an "Unverified values" note under the reply and recorded as a `flag` entry in the Trace. The reply itself is left as it is: nothing is blocked, retried or rewritten.

The scan is a heuristic backstop for the "never state data values" rule in the system prompt, not a guarantee. The token rules are in `flood_agent.flagging`.

## Considered Options

- Block the reply, or send it back to the LLM to try again without the unseen values. Rejected: another LLM call costs time and money and tends to give a similar reply. It is better to show the user the first reply with its unseen values flagged, and let them check those values against the tables and charts.

## Consequences

- Some invented values are not flagged, by design: values below `LARGE_NUMBER` (counts, ports, years), numbers spelled out in words, IPs with leading zeros, IPv6 with a zone, tokens split across words or markup, and 4-part version strings with parts of 255 or less, which look exactly like IPv4 addresses.
- Some real values are flagged: arithmetic the LLM did itself (a sum, or a `window_end - 3600000` it states but never wrote in SQL) is not in anything it was sent.
- Values the LLM copied from tool output it was legitimately sent are never flagged; that is the point.
- There is no allowlist of well-known domains: a domain passes only if it, or a name beneath it, appears in what the LLM was sent, so an unseen subdomain of a seen name is flagged.
