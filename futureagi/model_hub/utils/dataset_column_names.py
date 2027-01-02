"""Column names a caller wrote where the dataset API stores or compares column IDs.

An evaluation mapping, a filter or a sort by name was accepted and then failed on
every row, or did nothing. A name that belongs to exactly one column is turned into
its ID; any other name is refused with the columns the dataset has.
"""

import json
import re

_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
# The forms the evaluation runner reads: the ID alone, ``<id>.a.path``, ``<id>[0]``.
_ID_AND_PATH = re.compile(rf"^({_UUID})(\..+|\[\d+\])?$", re.IGNORECASE)
# What may follow a column in a mapping: ``.a.json.path`` or one list index.
_PATH = re.compile(r"\.(?=.)|\[\d+\]$")
_MAX_LISTED_COLUMNS = 40
# Mapping values that are not columns: the experiment runner fills them in.
EXPERIMENT_WORDS = frozenset({"output", "prompt_chain"})


def _listed(columns):
    shown = [f"{column.name} ({column.id})" for column in columns[:_MAX_LISTED_COLUMNS]]
    if len(columns) > _MAX_LISTED_COLUMNS:
        shown.append(f"and {len(columns) - _MAX_LISTED_COLUMNS} more")
    return ", ".join(shown) or "none"


def column_id_of(name, columns):
    """The ID of the one column called ``name``; ``ValueError`` names the columns."""
    named = [column for column in columns if column.name == name]
    if len(named) == 1:
        return str(named[0].id)
    if named:
        raise ValueError(
            f"{len(named)} columns are named '{name}'. Use the column ID: "
            f"{_listed(named)}."
        )
    raise ValueError(
        f"This dataset has no column '{name}'. Its columns: {_listed(columns)}."
    )


def _mapped_column(value, columns, is_other_id):
    written_id = _ID_AND_PATH.match(value)
    if written_id:
        # Lower case: the runner compares the ID as text.
        found, path = written_id.group(1).lower(), written_id.group(2) or ""
        if any(str(column.id) == found for column in columns) or is_other_id(found):
            return f"{found}{path}"
        return column_id_of(value, columns)
    # A column name may hold a dot, so the whole text is tried as a name first.
    names = {column.name for column in columns}
    if value not in names:
        for part in reversed(list(_PATH.finditer(value))):
            if value[: part.start()] in names:
                name, path = value[: part.start()], value[part.start() :]
                return f"{column_id_of(name, columns)}{path}"
    return column_id_of(value, columns)


def mapping_with_column_ids(
    mapping, columns, *, words=frozenset(), is_other_id=lambda _id: False, strict=True
):
    """An evaluation's ``mapping`` with each column name turned into its ID.

    ``words`` are values left as written, and ``is_other_id`` accepts an ID that is
    not a column. A value that is none of these raises ``ValueError``, or stays as
    written when not ``strict``.
    """
    if not isinstance(mapping, dict):
        if not strict:
            return mapping
        raise ValueError(
            "config.mapping must be an object from input name to column ID."
        )

    def resolved(value):
        if isinstance(value, list):
            return [resolved(item) for item in value]
        if value is not None and not isinstance(value, str) and strict:
            raise ValueError(
                f"config.mapping takes column names or IDs, not {json.dumps(value)}. "
                f"Columns: {_listed(columns)}."
            )
        if not isinstance(value, str) or not value or value.lower() in words:
            return value
        try:
            return _mapped_column(value, columns, is_other_id)
        except ValueError:
            if strict:
                raise
            return value

    # ``call_type`` is a literal, not a column.
    return {
        key: value if key == "call_type" else resolved(value)
        for key, value in mapping.items()
    }


def items_with_column_ids(items, columns, is_own_key):
    """Filter or sort ``items`` with a column name in ``column_id`` turned into its ID.

    ``is_own_key`` tells the keys that are the table's own, not columns. A filter's
    ``<column>::<path>`` into a JSON column keeps its path.
    """
    ids = {str(column.id) for column in columns}
    names = {column.name for column in columns}
    resolved = []
    for item in items:
        key = str(item["column_id"])
        column, separator, path = key.partition("::")
        if key in names or not separator:
            column, separator, path = key, "", ""
        if not is_own_key(key) and column not in ids:
            column_id = f"{column_id_of(column, columns)}{separator}{path}"
            item = {**item, "column_id": column_id}
        resolved.append(item)
    return resolved
