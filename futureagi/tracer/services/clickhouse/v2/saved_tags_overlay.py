"""Old name of ``tracer.services.trajectdb.writers.tags`` for readers not moved
yet."""

from tracer.services.trajectdb.writers.tags import (
    build_saved_tags_query,
    latest_saved_tags_select,
    overlay_tags,
    parse_ingested_tags,
    parse_tags,
    saved_tags_from_rows,
    saved_tags_select_sql,
    tag_names,
)

__all__ = [
    "build_saved_tags_query",
    "latest_saved_tags_select",
    "overlay_tags",
    "parse_ingested_tags",
    "parse_tags",
    "saved_tags_from_rows",
    "saved_tags_select_sql",
    "tag_names",
]
