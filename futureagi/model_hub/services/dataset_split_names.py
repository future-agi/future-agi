"""Canonical split-name grammar for APIs and file imports.

The reserved ``none`` value and delimiters have meanings in saved split filters.
Names must remain unambiguous when filters are serialized and reloaded.
"""

SPLIT_NAME_PATTERN = r"^(?!none$)[a-z0-9][a-z0-9._-]{0,29}$"
