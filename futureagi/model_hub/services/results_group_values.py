"""Example metadata offered to Results "Group by" and metadata filters.

Only top-level scalar metadata is groupable, and the keys the product writes
for its own bookkeeping never are. Rows carry the values; the summary lists
the keys and their distinct values, capped like the frontend's value lists.
"""

# Keys the product stores on an example for itself (splits, row identity,
# ordering, tagging, trace links); they are not user metadata.
INTERNAL_EXAMPLE_METADATA_KEYS = frozenset(
    {"split_names", "split_name", "row_id", "order", "tags", "traces"}
)
MAX_GROUP_VALUES = 50


def group_values(metadata):
    """The example's public scalar metadata, as a new dict."""
    if not isinstance(metadata, dict):
        return {}
    return {
        key: value
        for key, value in metadata.items()
        if isinstance(key, str)
        and key not in INTERNAL_EXAMPLE_METADATA_KEYS
        and isinstance(value, (str, int, float, bool))
    }


def _order(value):
    # bool before number before text, so mixed-type keys still sort.
    kind = 0 if isinstance(value, bool) else 2 if isinstance(value, str) else 1
    return kind, value


def metadata_summary(metadatas):
    """``{"metadata_keys": [...], "metadata_values": {key: [...]}}``.

    A key is offered while it has at most MAX_GROUP_VALUES distinct values
    across the examples; one with more is an identifier, not a group.
    """
    distinct = {}
    for metadata in metadatas:
        for key, value in group_values(metadata).items():
            distinct.setdefault(key, set()).add((type(value) is bool, value))
    values = {
        key: [v for _, v in sorted(seen, key=lambda t: _order(t[1]))]
        for key, seen in sorted(distinct.items())
        if len(seen) <= MAX_GROUP_VALUES
    }
    return {"metadata_keys": list(values), "metadata_values": values}
