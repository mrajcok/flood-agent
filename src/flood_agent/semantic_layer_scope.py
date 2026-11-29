"""Semantic Layer scope (ADR 0007): the Telemetry tables whose part of the Semantic Layer an AI Cell's Run has been sent.

`SemanticLayerScope` answers what a Cell inherits from the Cells above it, which of its ticks are its own and what
auto-tick suggests, adds ticks to stored settings, and starts the `RunScope` of a Run: what is in scope as the Run
goes, what its current step may query, and what each addition brings (an `Addition`: the new tables' sections and the
metrics complete only now, under the AI Cell context's label) with its `scope_added` Trace entry. `telemetry_table`
is the one check of whether a name is a Telemetry table.

Pure over stored cell data (the dicts `NotebookStore.cells` returns): no store, no LLM, no MCP connection. The Table
Catalog's lookup of a Run's tables is passed in."""

from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from flood_agent import ai_cell_context
from flood_agent.cell_kinds import AI
from flood_agent.semantic_layer import SemanticLayer
from flood_agent.table_sources import fold
from flood_agent.tool_outcome import AlreadyInScope, ScopeAnswer, ScopeRequested, TableAdded

if TYPE_CHECKING:  # annotations only: no import-time coupling to the Catalog
    from flood_agent.catalog import Table


def telemetry_table(name: str, tables: Iterable[str]) -> str | None:
    """The canonical name of the Telemetry table `name`: its spelling among the `tables` the Semantic Layer
    describes, or None if it is none of them. Names compare as SQLite compares them."""
    return next((table for table in tables if fold(table) == fold(name)), None)


@dataclass(frozen=True)
class CellScope:
    """The scope at a Cell. `inherited`: each table that the current Run of an AI Cell above added, with the run number
    of the first (topmost) Cell that did; Drafts add nothing. `own`: the ticked tables it does not inherit, in the
    order given."""

    inherited: dict[str, int]
    own: tuple[str, ...]


@dataclass(frozen=True)
class Addition:
    """Tables joining the scope in an AI Cell's Run: the `message` that sends the LLM their part of the Semantic Layer, and the
    `scope_added` Trace entry saying so ({"tables", "labels", "message"})."""

    tables: tuple[str, ...]
    message: str
    trace_entry: dict


class RunScope:
    """The Semantic Layer scope of one Run: what the Cell inherits and its own ticks, plus what add_to_scope adds as
    the Run goes."""

    def __init__(self, semantic_layer: SemanticLayer, at_cell: CellScope):
        self._layer = semantic_layer
        self._inherited, self._own = tuple(at_cell.inherited), at_cell.own
        self._added: list[Addition] = []  # by add_to_scope, one table each
        self._read = 0  # how many of `_added` the LLM had been sent when the current step started

    @property
    def tables(self) -> tuple[str, ...]:
        """Every Telemetry table in scope now."""
        return self._with(self._added)

    @property
    def queryable(self) -> tuple[str, ...]:
        """The tables a query of the current LLM step may read: those in scope when it started."""
        return self._with(self._added[: self._read])

    @property
    def step_additions(self) -> tuple[Addition, ...]:
        """The `Addition`s add_to_scope has made in the current step, in order, each with its message and Trace
        entry."""
        return tuple(self._added[self._read :])

    @property
    def step_tables(self) -> tuple[str, ...]:
        """The names of the tables in `step_additions`: in `tables` already, but not `queryable` until the next step
        starts."""
        return tuple(t for a in self.step_additions for t in a.tables)

    def start_step(self) -> None:
        self._read = len(self._added)

    def opening_addition(self) -> Addition | None:
        """What adds the Cell's own ticks, sent before its prompt; None if it ticks nothing new."""
        return self._addition(self._own, self._inherited) if self._own else None

    def answer(self, asked: ScopeRequested) -> ScopeAnswer:
        """Answer add_to_scope: a table not yet in scope joins it, with the message that adds it."""
        if asked.table in self.tables:
            return AlreadyInScope(asked.table)
        addition = self._addition((asked.table,), self.tables)
        self._added.append(addition)
        return TableAdded(asked.table, addition.message)

    def _with(self, added: Sequence[Addition]) -> tuple[str, ...]:
        return (*self._inherited, *self._own, *(t for a in added for t in a.tables))

    def _addition(self, tables: tuple[str, ...], in_scope: tuple[str, ...]) -> Addition:
        """The addition of `tables` to a scope that holds the tables `in_scope`."""
        message = ai_cell_context.semantic_layer_note(tables, self._layer.addition(tables, in_scope))
        labels = [self._layer.label(t) for t in tables]
        return Addition(tables, message, {"tables": list(tables), "labels": labels, "message": message})


class SemanticLayerScope:
    """The rules of one User's Semantic Layer scope, over their Semantic Layer."""

    def __init__(self, semantic_layer: SemanticLayer):
        self._layer = semantic_layer

    def at_cell(self, above: Sequence[dict], ticked: Sequence[str] = ()) -> CellScope:
        """The scope at a Cell with the stored Cells `above` it and the tables `ticked` on it."""
        inherited: dict[str, int] = {}
        for cell in above:
            if cell["kind"] == AI and cell["run"]:
                for table in cell["run"]["added_tables"]:
                    inherited.setdefault(table, cell["run"]["number"])
        return CellScope(inherited, tuple(t for t in ticked if t not in inherited))

    def suggested_ticks(self, prompt: str, above: Sequence[dict],
                        tables_of_run: "Callable[[str, str], list[Table]]") -> tuple[str, ...]:
        """The tables auto-tick suggests for a Cell with `prompt` and the stored Cells `above` it, in the Semantic
        Layer's order: those with a keyword in the prompt and those behind the live Result Tables of the current Runs
        above, less those it inherits. A Result Table whose sources are not known suggests nothing.
        `tables_of_run(cell_id, run_id)` looks up a Run's live tables."""
        keyed = self._layer.matching(prompt)
        sources = {source for c in above if c["run"]
                   for t in tables_of_run(c["id"], c["run"]["id"]) for source in t.sources or ()}
        called_for = [t for t in self._layer.table_names() if t in keyed or fold(t) in sources]
        return self.at_cell(above, called_for).own

    @staticmethod
    def with_ticks(stored: dict, tables: Sequence[str]) -> dict:
        """An AI Cell's stored Draft, or the settings its Run recorded, with `tables` ticked too, in the order given;
        nothing else changes."""
        return {**stored, "scope": list(dict.fromkeys([*(stored.get("scope") or ()), *tables]))}

    def start_run(self, above: Sequence[dict], ticked: Sequence[str]) -> RunScope:
        """The scope of a Run of a Cell with the stored Cells `above` it and the tables `ticked` on it."""
        return RunScope(self._layer, self.at_cell(above, ticked))
