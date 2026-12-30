"""Old name of ``tracer.services.trajectdb.writers.tags`` for callers not moved
yet. Nothing here writes to ClickHouse."""

from tracer.services.trajectdb.writers.tags import (
    ENTITY_SPAN,
    ENTITY_TRACE,
    ENTITY_TYPES,
    TAG_OBJECT_KEYS,
    InvalidTagsError,
    SavedTagsError,
    clamp_redacted_tag_items,
    normalize_tag_items,
    span_project_in_scope,
    tags_to_text,
    trace_project_in_scope,
    write_saved_tags,
    write_saved_tags_batch,
)

__all__ = [
    "ENTITY_SPAN",
    "ENTITY_TRACE",
    "ENTITY_TYPES",
    "TAG_OBJECT_KEYS",
    "InvalidTagsError",
    "SavedTagsError",
    "clamp_redacted_tag_items",
    "normalize_tag_items",
    "span_project_in_scope",
    "tags_to_text",
    "trace_project_in_scope",
    "write_saved_tags",
    "write_saved_tags_batch",
]
