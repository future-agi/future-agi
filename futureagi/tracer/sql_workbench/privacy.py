"""What SQL Workbench leaves out of the spans it shows.

A call's run can be set to keep no recordings, and every other read path asks a
gate before it serves one. SQL cannot ask that gate for each row, so Workbench
serves no recording to anybody: not the provider's call payload (``raw_log``),
no attribute that names a recording, and no link in any text, since a recording
can be linked under every name. The rules are written once and used twice: in
the scoped sources, before the user's SQL sees a value, and in Python for the
structured answers of the diagnostic commands.

The patterns hold no backslash. TrajectDB's two routes read one in a literal
differently, and the same patterns go to both.
"""

from __future__ import annotations

import re
from typing import Any

from tracer.services.trajectdb.apply_schema import sql_literal as _literal

LINK_REMOVED = "[link removed]"

# Columns that TrajectDB repeats in a span's attribute map. They are not what
# the sender wrote, and ``attributes_extra`` holds the provider's call payload.
# The two ``fi.`` ones are the marks our writers add (``writers.adapter``).
INTERNAL_ATTRIBUTES = (
    "_version",
    "attributes_extra",
    "cost_unknown",
    "custom_eval_config_id",
    "end_user_id",
    "eval_status",
    "fi.is_root",
    "fi.tags",
    "id",
    "ingested_at_ns",
    "input",
    "input_item_hashes",
    "input_length",
    "is_deleted",
    "item_scope_id",
    "observation_type",
    "org_id",
    "output",
    "output_item_hashes",
    "output_length",
    "payload_encoding",
    "payload_envelope",
    "project_id",
    "project_version_id",
    "prompt_version",
    "resource_attrs",
    "semconv_source",
    "tool_def_hashes",
    "trace_name",
    "trace_session_id",
    "workspace_id",
)
# The diagnostics show a span whole, so there its own input and output stay.
_TREE_ATTRIBUTES = frozenset(INTERNAL_ATTRIBUTES) - {"input", "output"}

# ``//`` as text may hold it: escaped, percent-encoded once or more, or as a
# JSON escape. Everything between the two slashes that is not a letter, digit
# or space is skipped, so any number of backslashes is.
_COLON = "(?::|%(?:25)*3a|u003a)"
_SLASHES = "(?:(?:[^a-z0-9%/ ]|%(?:25)*5c)*(?:/|%(?:25)*2f|u002f)){2}"
# Up to a space, a control character, a quote or an angle bracket. TrajectDB
# 1.14.2 has a regex engine of its own, which reads ``[:space:]`` as letters.
_REST = "[!#-&(-;=?-~\u00a1-\uffef]*"

# The marks are here too, for a name spelled in other letters. The other internal
# names are not: ``ID`` or ``Input`` may be a sender's own attribute.
SENSITIVE_KEY = (
    "(?i)raw_?log|recording|audio_?url|^fi[.]attachment[.]|^fi[.]is_root$|^fi[.]tags$"
)
LINK = f"(?i)(?:[a-z][a-z0-9+.-]{{0,31}}{_COLON}{_SLASHES}|data:audio/|fi-attachment:){_REST}"
# A link however it is spelled, or a provider payload stored as JSON text.
SENSITIVE_TEXT = f"(?i){_COLON}{_SLASHES}|data:audio/|fi-attachment:|raw_?log[^a-z0-9]{{1,6}}:"


_KEY, _LINK, _TEXT = map(re.compile, (SENSITIVE_KEY, LINK, SENSITIVE_TEXT))


# Every match of SENSITIVE_TEXT has one of each. Looking for these first takes a
# fraction of the time of the pattern, and most texts have none.
_NEEDLES = (
    ("':'", "'%3a'", "'%25'", "'u003a'"),
    ("'/'", "'%2f'", "'%25'", "'u002f'", "'fi-attachment'", "'raw_log'", "'rawlog'"),
)
# An integer has the type of its size: 1 is UInt8 and 300 is UInt16.
_NUMBER = "'^(U?Int|Float)[0-9]'"


def _is_safe(expression: str) -> str:
    without = " OR ".join(
        f"multiSearchAnyCaseInsensitive({expression}, [{', '.join(needles)}]) = 0"
        for needles in _NEEDLES
    )
    return f"({without} OR NOT match({expression}, {_literal(SENSITIVE_TEXT)}))"


def attributes_sql(*, numbers: bool = False) -> str:
    """The map of a span's own attributes, without a sensitive name or value."""
    internal = ", ".join(map(_literal, INTERNAL_ATTRIBUTES))
    value = f"match(toTypeName(v), {_NUMBER})" if numbers else _is_safe("toString(v)")
    return (
        f"mapFilter((k, v) -> NOT k IN ({internal}) AND {value} "
        f"AND NOT match(k, {_literal(SENSITIVE_KEY)}) AND {_is_safe('k')}, attributes)"
    )


def attribute_sql(key: str, *, numbers: bool = False) -> str:
    """One attribute, as the map above has it. TrajectDB reads it many times
    faster than it filters the map of every span."""
    if key in INTERNAL_ATTRIBUTES or _KEY.search(key) or _TEXT.search(key):
        return "CAST(NULL AS Nullable(String))"
    value = f"attributes[{_literal(key)}]"
    shown = f"match(toTypeName({value}), {_NUMBER})" if numbers else _is_safe(f"toString({value})")
    return f"if({shown}, {value}, NULL)"


def text_sql(expression: str) -> str:
    """A text with its links cut out; empty if something sensitive is left."""
    cut = f"replaceRegexpAll({expression}, {_literal(LINK)}, {_literal(LINK_REMOVED)})"
    cut = f"if(match({cut}, {_literal(SENSITIVE_TEXT)}), '', {cut})"
    return f"if({_is_safe(expression)}, {expression}, {cut})"


def safe_text(text: str) -> str:
    """As ``text_sql``."""
    cut = _LINK.sub(LINK_REMOVED, text)
    return "" if _TEXT.search(cut) else cut


def safe_payload(value: Any, *, left_out: frozenset[str] = frozenset()) -> Any:
    """A diagnostic's structured answer without recordings and links, and a
    span's attributes in it without the ones of ``left_out``."""
    if isinstance(value, str):
        return safe_text(value)
    if isinstance(value, dict):
        return {
            key: safe_payload(
                item, left_out=_TREE_ATTRIBUTES if key == "attributes" else frozenset()
            )
            for key, item in value.items()
            if str(key) not in left_out
            and not (_KEY.search(str(key)) or _TEXT.search(str(key)))
        }
    if isinstance(value, list | tuple):
        return [safe_payload(item) for item in value]
    return value


_WORD = re.compile(r"[a-z0-9]+", re.I)


def _texts(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _texts(item)


def link_words(value: Any) -> frozenset[str]:
    """The words of every link in a payload."""
    return frozenset(
        word.lower()
        for text in _texts(value)
        for link in _LINK.findall(text)
        for word in _WORD.findall(link)
    )


def safe_label(label: Any, words: frozenset[str]) -> Any:
    """A cluster's label, ``wav / https / example``, without a link's words.

    TrajectDB names a cluster by the most frequent words of its spans, so a link
    comes back taken apart, where no pattern finds it.
    """
    if not isinstance(label, str) or not words:
        return label
    kept = [part for part in label.split(" / ") if part.strip().lower() not in words]
    return " / ".join(kept) or "(links only)"
