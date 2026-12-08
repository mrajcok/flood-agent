"""The tool outcome codec: what an MCP tool call produced, as one typed value. The query runner reports what a query
did as these values too.

The MCP server `encode`s an outcome to the text it returns; the Agent `decode`s that text once and
branches on the outcome's kind. `project` builds what the LLM is sent (the Query Metadata JSON), field by
field from each kind's allow-list: a field no projection names never reaches the LLM (ADR 0001). Values
only the Agent needs (`raw_error`, `executed_sql`, the raw text of unreadable content) live in a separate
`internal` part of the wire format that no projection reads; they reach only the Trace.
"""
import json
from dataclasses import Field, dataclass, field, fields
from typing import Any, Literal

from flood_agent.table_sources import Sources, from_names

UNREADABLE = "The tool returned an unreadable result."
# Field metadata for the fields that are not public on the wire.
_INTERNAL = {"wire": "internal"}  # crosses in the `internal` part
_IN_PROCESS = {"wire": "never"}  # never crosses the wire


@dataclass(frozen=True)
class ResultTableMade:
    """A query made a Result Table. `truncated_to` is set only when rows were cut; `note`, the tool result's wording
    about the cut, only with it."""
    result_table: str
    columns: list
    row_count: int
    truncated_to: int | None = None
    note: str | None = None
    executed_sql: str | None = field(default=None, metadata=_INTERNAL)  # the CTAS that ran
    sources: Sources = field(default=None, metadata=_INTERNAL)  # for the Table Catalog

    @property
    def truncated(self) -> bool:
        return self.truncated_to is not None


@dataclass(frozen=True)
class Counted:
    count: int


@dataclass(frozen=True)
class TableDescribed:
    name: str
    kind: str
    columns: list
    row_count: int


@dataclass(frozen=True)
class DisplayMade:
    """A table or chart Display, with an optional note for the LLM."""
    display: dict
    table_id: int = field(metadata=_INTERNAL)
    note: str | None = None


@dataclass(frozen=True)
class ScopeRequested:
    """add_to_scope named a Telemetry table. The MCP server holds no Run, so the Agent answers it, with `TableAdded` or
    `AlreadyInScope`, before anything is sent to the LLM."""
    table: str


@dataclass(frozen=True)
class TableAdded:
    """The table joined the Run's scope. `message` adds its part of the Semantic Layer to the conversation."""
    table: str
    message: str


@dataclass(frozen=True)
class AlreadyInScope:
    """The table was in the Run's scope already, so nothing is added."""
    table: str


FailureKind = Literal["wrong_count_shape", "table_gone", "other"]
"""What a caller decides on: a count that is not one number, or a query reading a table that is not there to read."""


class _Unsuccessful:
    """What the outcomes of a call that gave no result share."""
    error: str
    raw_error: str | None

    @property
    def full_error(self) -> str:
        """The raw error if there is one, else the value-free one. For the user and the logs, never the LLM."""
        return self.raw_error or self.error


@dataclass(frozen=True)
class Failed(_Unsuccessful):
    """`error` is value-free and safe for the LLM. `kind` stays in this process: it is never encoded or projected.
    The rest is internal (Trace only)."""
    error: str
    raw_error: str | None = field(default=None, metadata=_INTERNAL)
    executed_sql: str | None = field(default=None, metadata=_INTERNAL)
    raw_content: str | None = field(default=None, metadata=_INTERNAL)  # the undecodable text, when that is why
    kind: FailureKind = field(default="other", metadata=_IN_PROCESS)


@dataclass(frozen=True)
class Stopped(_Unsuccessful):
    """The user's Stop ended the call."""
    error: str = "Stopped by the user."
    raw_error: str | None = field(default=None, metadata=_INTERNAL)
    executed_sql: str | None = field(default=None, metadata=_INTERNAL)


ScopeAnswer = TableAdded | AlreadyInScope
"""The Agent's answers to a `ScopeRequested`. It makes them, so they never cross the wire."""

Outcome = ResultTableMade | Counted | TableDescribed | DisplayMade | ScopeRequested | ScopeAnswer | Failed | Stopped

_KINDS: dict[str, type] = {
    "result_table_made": ResultTableMade, "counted": Counted, "table_described": TableDescribed,
    "display_made": DisplayMade, "scope_requested": ScopeRequested, "failed": Failed, "stopped": Stopped,
}
_KIND_OF = {cls: kind for kind, cls in _KINDS.items()}


def encode(outcome: Outcome) -> str:
    public, internal = {}, {}
    for f in _wire_fields(outcome):
        value = getattr(outcome, f.name)
        if value is None:
            continue
        if isinstance(value, frozenset):
            value = sorted(value)
        (internal if f.metadata == _INTERNAL else public)[f.name] = value
    return json.dumps({"outcome": _KIND_OF[type(outcome)], **public, "internal": internal})


def _wire_fields(outcome: Outcome | type) -> list[Field]:
    return [f for f in fields(outcome) if f.metadata != _IN_PROCESS]


def decode(text: str) -> Outcome:
    """The outcome in tool content; content that is not one becomes a generic Failed keeping the raw text."""
    try:
        return _decode(text)
    except (ValueError, TypeError, KeyError):
        return Failed(UNREADABLE, raw_content=text)


_TYPES: dict[str, Any] = {
    "result_table": str, "columns": list, "row_count": int, "truncated_to": int, "note": str, "count": int,
    "name": str, "kind": str, "display": dict, "error": str, "raw_error": str, "executed_sql": str,
    "raw_content": str, "sources": list, "table": str, "table_id": int,
}


def _decode(text: str) -> Outcome:
    wire = json.loads(text)
    cls = _KINDS[wire["outcome"]]
    internal = wire.get("internal", {})
    if not isinstance(internal, dict):
        raise TypeError("internal")
    values = {}
    for f in _wire_fields(cls):
        source = internal if f.metadata == _INTERNAL else wire
        if f.name in source:
            value = source[f.name]
            expected = _TYPES[f.name]
            if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
                raise TypeError(f.name)
            values[f.name] = _sources(value) if f.name == "sources" else value
    result = cls(**values)  # a missing required field raises TypeError
    if isinstance(result, DisplayMade):
        _project_display(result.display)  # a Display that cannot be projected is unreadable
    return result


def _sources(wire: list) -> Sources:
    sources = from_names(wire)
    if sources is None:
        raise TypeError("sources")
    return sources


def query_metadata(made: ResultTableMade) -> dict:
    """The Query Metadata of a Result Table made: the fields of it that may reach the LLM (ADR 0001). The tool result
    and the SQL Cell's message are both built from this, so its keys and their order are part of what the LLM is
    sent."""
    metadata = {"result_table": made.result_table, "columns": made.columns, "row_count": made.row_count}
    if made.truncated:
        metadata["truncated_to"] = made.truncated_to
    return metadata


def project(outcome: Outcome) -> str:
    """What the LLM is sent for this outcome: built field by field, never by deleting keys from a dict.
    JSON (the Query Metadata the tools returned before the codec: same keys, order and serialisation), except a
    Semantic Layer addition, which is sent as the text it is."""
    match outcome:
        case TableAdded():
            return outcome.message
        case AlreadyInScope():
            view = {"success": True, "note": f"{outcome.table} is already in scope; nothing was added."}
        case ScopeRequested():
            raise TypeError("a ScopeRequested is answered by the Agent before anything is projected")
        case ResultTableMade():
            view: dict = {"success": True} | query_metadata(outcome)
            if outcome.truncated:
                view["note"] = outcome.note
        case Counted():
            view = {"success": True, "count": outcome.count}
        case TableDescribed():
            view = {"success": True, "name": outcome.name, "kind": outcome.kind, "columns": outcome.columns,
                    "row_count": outcome.row_count}
        case DisplayMade():
            view = {"success": True, "display": _project_display(outcome.display)}
            if outcome.note is not None:
                view["note"] = outcome.note
        case Stopped():
            view = {"success": False, "stopped": True, "error": outcome.error}
        case Failed():
            view = {"success": False, "error": outcome.error}
    return json.dumps(view)


def _project_display(display: dict) -> dict:
    """A table Display names its columns; a chart Display echoes its Chart Spec."""
    if display["kind"] == "chart":
        return {"kind": "chart", "result_table": display["result_table"], "spec": display["spec"]}
    return {"kind": display["kind"], "result_table": display["result_table"], "columns": display["columns"]}
