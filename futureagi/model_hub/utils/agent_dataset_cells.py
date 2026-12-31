"""A dataset table cell as an agent (MCP or in-app) reads it."""

_EMPTY: tuple[object, ...] = (None, "", "{}", "[]", {}, [])
# Said elsewhere in the same answer: the run's input, its output again, its clock.
_REPEATED_DETAILS = frozenset(
    {"data", "name", "runtime", "start_time", "end_time", "duration", "output"}
)


def agent_cell(cell):
    """``cell`` without its empty fields and without the copies of its value.

    An empty cell took 250 bytes and a scored one held its reason three times, so a
    page of an ordinary dataset was larger than an MCP answer may be. ``cell_id`` goes
    too: every tool names a cell by its row and column.
    """
    value = cell["cell_value"]
    details = cell.get("value_infos")
    if isinstance(details, dict):
        details = {
            key: detail
            for key, detail in details.items()
            if key not in _REPEATED_DETAILS and detail not in _EMPTY and detail != value
        }
    metadata = {
        key: item
        for key, item in (cell.get("metadata") or {}).items()
        if item is not None
    }
    shown = {**cell, "value_infos": details, "metadata": metadata}
    del shown["cell_id"]
    return {
        key: item
        for key, item in shown.items()
        if key in ("cell_value", "status") or item not in _EMPTY
    }
