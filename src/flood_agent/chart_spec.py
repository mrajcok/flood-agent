"""A Chart Spec's data reference: the LLM writes its table's name, storage keeps a placeholder (so a rename changes
nothing stored), and the page loads a URL."""

from typing import Any

_STORED = {"name": "result_table"}


def with_table(spec: dict, old: str, new: str) -> dict:
    """The spec with its data references to the table `old` naming `new`."""
    return _with_data(spec, {"name": old}, {"name": new})


def to_stored(spec: dict, table: str) -> dict:
    """The spec to store, given one that names `table`."""
    return _with_data(spec, {"name": table}, _STORED)


def to_shown(stored: dict, table: str) -> dict:
    """The spec the page draws, given the stored one and its table's current name."""
    return _with_data(stored, _STORED, {"url": f"/api/results/{table}/chart-rows"})


def _with_data(node: Any, old: dict, new: dict) -> Any:
    if isinstance(node, dict):
        return {k: dict(new) if k == "data" and v == old else _with_data(v, old, new) for k, v in node.items()}
    if isinstance(node, list):
        return [_with_data(i, old, new) for i in node]
    return node
