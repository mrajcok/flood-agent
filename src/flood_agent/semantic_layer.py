"""The Semantic Layer: a hand-authored YAML file the LLM writes its queries against.

It renders as two pieces, so that a table's own part can be sent apart from what every table shares: the shared part
(`shared_part`), which is in the system prompt, and what adds tables to a conversation (`addition`): a section per table,
then the metrics that can now be used, each metric naming the tables it reads. A table's `label` and `keywords` are in
neither, so the LLM is never sent them: `matching` finds the tables a prompt's words call for."""

import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

import yaml

from flood_agent.ai_cell_context import SystemPrompt

if TYPE_CHECKING:  # annotations only: no import-time coupling to the Catalog
    from flood_agent.catalog import Table


SYSTEM_INSTRUCTIONS = """\
You help analysts explore network telemetry (flow records, DNS response metadata and Diameter
signaling) by writing SQL. You never see any data: only the Semantic Layer and Query
Metadata (column names, types, row counts). Rules:
- The Semantic Layer below holds only what every Telemetry table shares, with one line naming each
  table. A table's own part (its columns, enums and the metrics that read it) arrives in a
  `[Semantic Layer: <tables>]` message or from add_to_scope. A table must be in the conversation
  before you query it: after add_to_scope, query the table in your next step, not alongside the call.
- Use run_query to create a Result Table from a single SELECT. It returns only metadata.
- To get just a count (how many rows match?) call run_count_query with a SELECT COUNT(...)
  query. It returns the number to you, with no Result Table, and you may state it, written
  with thousands separators (e.g. 17,392). Use
  run_query when the user wants to see rows or a chart.
- To show data to the user call show_table with the Result Table name. Rows go
  straight to the user's screen; you cannot read them.
- To chart data call show_chart with a Vega-Lite spec whose data is exactly
  {"name": "<Result Table name>"}; never include data values, urls or datasets. Shape the
  Result Table with run_query first so the chart needs no transforms, and aggregate to
  fewer rows than the chart limit (e.g. GROUP BY a time bucket, or top N with LIMIT).
  Every encoding needs "field" (a Result Table column name, spelled and cased exactly as in
  Query Metadata) and "type" (quantitative, temporal, nominal or ordinal). Numeric columns
  (INTEGER, REAL) are quantitative; IPs, ports and protocols used as categories are nominal.
  Don't set "width": the page sizes the chart to fit. Chart types, as complete examples:
  - time series (time columns are epoch ms; always UTC, never local time; add a "color"
    nominal field for several series):
    {"data": {"name": "<rt>"}, "mark": "line", "encoding": {
     "x": {"field": "bucket_ms", "type": "temporal", "scale": {"type": "utc"}, "title": "Time (UTC)"},
     "y": {"field": "total_bytes", "type": "quantitative", "title": "Bytes"}}}
  - top-N (horizontal bars; "height": {"step": 16} keeps many bars readable):
    {"data": {"name": "<rt>"}, "mark": "bar", "height": {"step": 16}, "encoding": {
     "y": {"field": "dip", "type": "nominal", "sort": "-x", "title": "Destination IP"},
     "x": {"field": "total_bytes", "type": "quantitative", "title": "Bytes"}}}
  - heatmap: mark "rect", two discrete axes (e.g. time bucket by dport, both "ordinal" or
    "nominal"), and a quantitative "color" field.
  Give each axis a readable "title". Charts do not use Semantic Layer formatting, so
  convert units in SQL when helpful (e.g. bytes / 1e6 AS mbytes) and say so in the title.
  If show_chart fails, fix the spec or aggregate further and retry.
  You cannot see the rendered chart. If the user says a chart is blank or wrong, do not
  guess a cause: check each field and type against describe_table, fix what is actually
  wrong, or ask the user what they see.
- Your reply text and the tables and charts appear in the order you produce them. Introduce a
  table or chart before you call show_table or show_chart. After it, add only caveats or
  next steps, never another "here is".
- Never state data values (numbers, IPs, IMSIs, circuits) you have not been told by the user
  or received from run_count_query.
  You cannot know them: do not guess, estimate or recall them. Point the user to the
  table or chart instead. Any IP address or large number in your reply that is not in the
  user's messages, the Semantic Layer or Query Metadata, or a run_count_query count is flagged to the user as unverified.
- Some user messages are labelled. "[Semantic Layer: <tables>] ..." is sent by the notebook: the part
  of the Semantic Layer for those tables. "[Markdown note] ..." is a note the user wrote in the
  notebook. Other labelled messages report queries the user ran themselves, without you. Treat
  notes and those reports as the user's own words and work. You may state a row count, a count query's number and the
  rows of a SHOW or DESCRIBE result that such a message gives you. You were never sent any other
  values from those queries, so do not state any.
- Filter time ranges on the Time Key column (etime), never on stime.
- Write an absolute time in SQL as a UTC `TIMESTAMP` literal, e.g.
  `etime >= TIMESTAMP '2026-01-01 00:00'`, never as epoch ms.
- Resolve relative time phrases ("last hour", "yesterday", "past 15 minutes") with the SQL
  function now() (epoch ms), e.g. `etime >= now() - 2 * 3600 * 1000`. You are not told the
  current time and cannot know it: never write an absolute timestamp for a relative phrase.
  When you mention a time to
  the user, write it as a UTC date and time (e.g. 2026-01-07 23:00 UTC), not epoch ms.
- Map names (protocols, flags, record types, response codes) to values with the Semantic Layer
  enums; a column with `enum_bits` is a bitmask, so test it with `col & bit != 0`.
- Columns marked restricted identify a Subscriber or device. The result of any query that reads a table with such a
  column, even without selecting it, and anything queried from that result, can only be downloaded encrypted.
- Use the functions and metrics documented in the Semantic Layer (e.g. in_cidr for CIDR filters).
"""


_NOT_IN_SECTION = ("label", "keywords", "summary")  # the first two are the page's alone; the summary is shared


def _yaml(data: dict, **options) -> str:
    return yaml.safe_dump(data, sort_keys=False, **options) if data else ""


@dataclass(frozen=True)
class Keyword:
    """A word that calls for a table. `whole_word`: it matches only a whole word, not the start of a longer one."""

    word: str
    whole_word: bool = False

    def in_text(self, text: str) -> bool:
        """Whether `text` has this word at the start of a word (letters, digits and underscores), ignoring case."""
        end = r"(?!\w)" if self.whole_word else ""
        return re.search(rf"(?<!\w){re.escape(self.word)}{end}", text, re.IGNORECASE) is not None


def _keywords(table: str, entries) -> tuple[Keyword, ...]:
    """A table's `keywords:` (None or empty: it has none). ValueError if they are malformed."""
    if entries and not isinstance(entries, list):
        raise _bad_keywords(table)
    return tuple(_keyword(table, entry) for entry in entries or ())


def _keyword(table: str, entry) -> Keyword:
    """A `keywords:` entry: a word, or {word: ..., whole_word: true}."""
    spec = {"word": entry} if isinstance(entry, str) else entry
    if isinstance(spec, dict) and set(spec) <= {"word", "whole_word"}:
        word, whole_word = spec.get("word"), spec.get("whole_word", False)
        if isinstance(word, str) and isinstance(whole_word, bool):
            return Keyword(word, whole_word)
    raise _bad_keywords(table)


def _bad_keywords(table: str) -> ValueError:
    return ValueError(f"Semantic Layer: keywords of table {table!r} must be a list of words or "
                      "{word: ..., whole_word: true|false}")


class SemanticLayer:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.data = yaml.safe_load(self.path.read_text())
        self._keywords: dict[str, tuple[Keyword, ...]] = {}  # of each table, filled in by `_validate`
        self._validate()

    def time_key(self, table: str) -> str:
        """The table's own `time_key`, else the global default ("" if neither is set)."""
        own = ((self.data.get("tables") or {}).get(table) or {}).get("time_key")
        return own or self.data.get("time_key") or ""

    def _validate(self) -> None:
        """Refuse to start on a table without its Time Key column, on one column name with two formats, on a
        `restricted` that is not a boolean, on malformed keywords, or on a metric that does not name the tables it
        reads."""
        tables = self.data.get("tables") or {}
        seen: dict[str, tuple[str, tuple]] = {}
        for table, spec in tables.items():
            self._keywords[table] = _keywords(table, (spec or {}).get("keywords"))
            cols = (spec or {}).get("columns") or {}
            key = self.time_key(table)
            if key and key not in cols:
                raise ValueError(f"Semantic Layer: table {table!r} has no Time Key column {key!r}")
            for name, meta in cols.items():
                meta = meta or {}
                if not isinstance(meta.get("restricted", False), bool):
                    raise ValueError(f"Semantic Layer: restricted on column {table}.{name} must be true or false")
                fmt = (meta.get("unit"), meta.get("enum"), meta.get("enum_bits"))
                if name in seen and seen[name][1] != fmt:
                    raise ValueError(
                        f"Semantic Layer: column {name!r} has different unit/enum/enum_bits in "
                        f"tables {seen[name][0]!r} and {table!r}"
                    )
                seen.setdefault(name, (table, fmt))
        for name, spec in (self.data.get("metrics") or {}).items():
            reads = (spec or {}).get("tables")
            if not isinstance(reads, list) or not reads or not all(t in tables for t in reads):
                raise ValueError(f"Semantic Layer: metric {name!r} must list the described tables it reads in `tables:`")

    def table_names(self) -> list[str]:
        """Names of the Telemetry Database tables described in the Semantic Layer's `tables:` map."""
        return list(self.data.get("tables") or {})

    def label(self, table: str) -> str:
        """What the page calls the table (its name if it has no label). Never sent to the LLM."""
        return (self.data["tables"][table] or {}).get("label") or table

    def keywords(self, table: str) -> tuple[Keyword, ...]:
        """The words in a prompt that call for the table. Never sent to the LLM."""
        return self._keywords[table]

    def matching(self, text: str) -> tuple[str, ...]:
        """The tables with a keyword in `text` (a prompt), in the order described."""
        return tuple(t for t in self.table_names() if any(k.in_text(text) for k in self.keywords(t)))

    def restricted_columns(self) -> dict[str, tuple[str, ...]]:
        """Each Telemetry Database table described here, with its Restricted Columns, in the order described."""
        out = {}
        for table, spec in (self.data.get("tables") or {}).items():
            columns = (spec or {}).get("columns") or {}
            out[table] = tuple(name for name, meta in columns.items() if (meta or {}).get("restricted"))
        return out

    def column_formats(self, columns: list[str]) -> dict:
        """Display format per Result Table column, from Semantic Layer column metadata.

        A Result Table column is matched to a source column by identical name in any Telemetry table; aliased
        or derived columns (e.g. `bytes_total`) get plain formatting."""
        meta: dict = {}
        for spec in (self.data.get("tables") or {}).values():
            for name, m in ((spec or {}).get("columns") or {}).items():
                meta.setdefault(name, m)
        out = {}
        for c in columns:
            m = meta.get(c) or {}
            unit = str(m.get("unit", "")).lower()
            if m.get("enum_bits"):
                out[c] = {"kind": "flags", "map": {str(k): str(v) for k, v in m["enum_bits"].items()}}
            elif m.get("enum"):
                out[c] = {"kind": "enum", "map": {str(k): str(v) for k, v in m["enum"].items()}}
            elif unit == "bytes":
                out[c] = {"kind": "bytes"}
            elif unit.startswith("epoch ms"):
                out[c] = {"kind": "time"}
            else:
                out[c] = {"kind": "plain"}
        return out

    def shared_part(self) -> str:
        """What every table shares: dialect and Time Key rules, then functions, then one line per Telemetry table."""
        tables = self.data.get("tables") or {}
        shared = {k: v for k, v in self.data.items() if k not in ("tables", "metrics", "functions")}
        if "functions" in self.data:
            shared["functions"] = self.data["functions"]
        summaries = {name: (spec or {}).get("summary", "") for name, spec in tables.items()}
        # `width`: one line per table, however long its summary
        return _yaml(shared) + (_yaml({"telemetry_tables": summaries}, width=sys.maxsize) if summaries else "")

    def _table_section(self, table: str) -> str:
        """One table's own part: its description, columns, enums and examples."""
        spec = self.data["tables"][table] or {}
        return _yaml({table: {k: v for k, v in spec.items() if k not in _NOT_IN_SECTION}})

    def _metric_tables(self) -> dict[str, tuple[str, ...]]:
        """Each metric, with the Telemetry tables it reads, in the order described."""
        return {name: tuple(spec["tables"]) for name, spec in (self.data.get("metrics") or {}).items()}

    def _metrics_section(self, names: Iterable[str]) -> str:
        """The named metrics, in the order given ("" for none)."""
        metrics = {n: {k: v for k, v in self.data["metrics"][n].items() if k != "tables"} for n in names}
        return _yaml({"metrics": metrics}) if metrics else ""

    def in_order(self, tables: Iterable[str]) -> tuple[str, ...]:
        """Those of `tables` described here, each once, in the order described: how a typed Cell holds a scope."""
        wanted = set(tables)
        return tuple(t for t in self.table_names() if t in wanted)

    def addition(self, new: Iterable[str], in_scope: Iterable[str]) -> str:
        """What a conversation that has the tables `in_scope` is sent to add the tables `new` (none of them in scope
        yet): each new table's section, then every metric whose tables are all in scope only now."""
        added, before = self.in_order(new), set(in_scope)
        after = before | set(added)
        completed = [name for name, reads in self._metric_tables().items()
                     if set(reads) <= after and not set(reads) <= before]
        return "".join(self._table_section(t) for t in added) + self._metrics_section(completed)

    def system_prompt(self, result_tables: "list[Table] | None" = None) -> str:
        """The system prompt, assembled by the AI Cell context module from these instructions, the shared part of this
        layer and the tables. No table's own part is in it, so it is the same whatever a Cell's scope (ADR 0007)."""
        return SystemPrompt.build(SYSTEM_INSTRUCTIONS, self.shared_part(), result_tables or []).render()
