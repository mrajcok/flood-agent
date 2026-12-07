"""Table replacement: put a query's rows under a live table's name, all or nothing.

A Refresh (run the table's stored query again) and a SQL Cell re-run (run the Cell's current SQL) both end the
same way: the table keeps its name, gets new rows, and its Table Catalog row says what those rows are. This
module owns those steps so the two callers cannot drift apart, and so a database that replaces a table in one
statement only has one place to change.
"""

import dataclasses
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

from flood_agent.catalog import Catalog, CellRun, Table
from flood_agent.queries import QueryRunner
from flood_agent.table_sources import union
from flood_agent.tool_outcome import Failed, ResultTableMade, Stopped


class RefreshInProgress(Exception):
    """The table is already being replaced (refreshed, or re-run by its SQL Cell)."""


class ReplacementFailed(Exception):
    """The query did not give rows (it was rejected, failed, timed out or was stopped); the table is as it was.
    `outcome` is the query runner's `Failed` or `Stopped`."""

    def __init__(self, outcome: Failed | Stopped):
        super().__init__(outcome.error)
        self.outcome = outcome


@dataclass(frozen=True)
class Rerun:
    """What a SQL Cell re-run changes besides the rows: the table now belongs to the Cell's new Run and carries
    the new title. Its SQL and row cap are the ones passed to `replace`."""

    owner: CellRun
    title: str


@dataclass(frozen=True)
class Replaced:
    """A finished replacement: the table as the Table Catalog now describes it, and how many rows it holds."""

    table: Table
    row_count: int


class TableReplacement:
    def __init__(self, tables: Catalog, runner: QueryRunner):
        self.tables, self.runner = tables, runner
        self._busy: set[int] = set()  # ids of the tables being replaced now
        self._lock = threading.Lock()

    def replace(self, table: Table, sql: str, max_rows: int, *, stop: threading.Event | None = None,
                rerun: Rerun | None = None) -> Replaced:
        """Run `sql` and put its rows (at most `max_rows`) in place of those of `table`; return the updated
        table and its row count.

        The rows are built under a temporary name first, then the Table Catalog is written in one step (the
        refresh fields, and for a `rerun` the new owner, title, SQL and row cap), and the swap comes last, so
        a failure leaves the rows and the catalog as they were. Nothing after the swap can undo the catalog.

        `UnknownTable` if, before or after the query, `table` is not live or does not have its name (another table
        may have it: that one is left alone). `RefreshInProgress` if it is being replaced, `ReplacementFailed` if the
        query fails or is stopped."""
        with self._one_at_a_time(table):
            before = self.tables.current(table)
            result = self.runner.run(sql, max_rows, rerun.title if rerun else before.title, stop)
            if not isinstance(result, ResultTableMade):
                raise ReplacementFailed(result)
            temp, undo = result.result_table, None
            after = dataclasses.replace(before, columns=result.columns,
                                        truncated=result.truncated_to is not None, sources=result.sources)
            if rerun:
                after = dataclasses.replace(after, cell_id=rerun.owner.cell_id, run_id=rerun.owner.run_id,
                                            title=rerun.title, sql=sql, max_rows=max_rows)
            with self.tables.settled():  # the catalog row and the rows do not match until both are written
                try:
                    # The one catalog write is the step that can be undone.
                    # Until the swap is done the row may be read beside the old rows or the new, by a query too (which
                    # no lock here holds up), so its sources cover both.
                    both = union(self.tables.current(before).sources, after.sources)
                    undo = self.tables.record_replacement(dataclasses.replace(after, sources=both))
                    self.runner.swap(temp, before.name)
                except BaseException:
                    try:
                        if undo is not None:
                            self.tables.restore_replacement(undo)
                    finally:
                        self.runner.drop(temp)  # even if the restore fails
                    self.tables.current(before)  # the plain answer if the swap failed because the table is gone
                    raise
                self.tables.record_sources(before.id, after.sources)
                return Replaced(self.tables.current(before), result.row_count)

    @contextmanager
    def _one_at_a_time(self, table: Table) -> Iterator[None]:
        with self._lock:
            if table.id in self._busy:
                raise RefreshInProgress(f"{table.name} is already being replaced; try again when that finishes.")
            self._busy.add(table.id)
        try:
            yield
        finally:
            with self._lock:
                self._busy.discard(table.id)
