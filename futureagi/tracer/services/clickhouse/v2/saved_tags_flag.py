"""Saved tags are always on: ``schema/002_core_tables.sql`` creates the table.

``FI_SAVED_TAGS_ENABLED`` is no longer read. These constants are for callers
that still ask, and go with the last of them.
"""


def saved_tags_enabled() -> bool:
    return True


def saved_tags_joinable() -> bool:
    return True


__all__ = ["saved_tags_enabled", "saved_tags_joinable"]
