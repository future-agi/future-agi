"""Validation for project tags, which PostgreSQL stores as jsonb."""

import math
from collections.abc import Iterable

# Tags are labels. On Python 3.11 the C JSON codec shares the interpreter's
# 1000-frame recursion budget, and a request parses, checks, saves and renders
# tags from deep inside that stack: through the test client the deepest value
# that round-trips is about 830 levels on the detail route and 895 on the tags
# action. Keep the limit well below that, so every value within it is stored
# and returned, and the next level still parses and gets TAGS_TOO_DEEP.
TAG_MAX_NESTING_DEPTH = 500
INVALID_TAG_STRING = (
    "tags must not contain null characters or unpaired Unicode surrogates"
)
NON_FINITE_TAG_NUMBER = "tags must only contain finite numbers"
TAGS_TOO_DEEP = f"tags support at most {TAG_MAX_NESTING_DEPTH} nested levels"
TAGS_TOO_DEEP_TO_STORE = "tags are nested too deeply to store"
EXISTING_TAGS_NOT_LIST = "existing tags must be a list for add/remove operations"


def _is_jsonb_incompatible_string(value):
    """PostgreSQL jsonb rejects NUL and unpaired surrogates; JSON parsing allows both.

    Valid escaped surrogate pairs have already been combined by the parser, so
    any surrogate left is unpaired and fails strict UTF-8 encoding. Each check
    runs in C rather than looping over characters in Python.
    """
    if "\x00" in value:
        return True
    if value.isascii():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return True
    return False


def tag_validation_error(tags):
    """Return why parsed ``tags`` cannot be stored as jsonb, or None.

    Any JSON value is checked, including nested keys and values. Python's JSON
    parser accepts NUL, unpaired surrogates and overflowing numbers (``1e400``
    parses as infinity), all of which PostgreSQL rejects. The outermost list or
    object is level 1. Traverse iteratively so deep nesting cannot exhaust
    Python's stack.
    """
    # A virtual level-0 parent lets a scalar ``tags`` value share the loop.
    pending: list[tuple[list[object] | dict[str, object], int]] = [([tags], 0)]
    while pending:
        container, depth = pending.pop()
        if depth > TAG_MAX_NESTING_DEPTH:
            return TAGS_TOO_DEEP
        children: Iterable[object]
        if isinstance(container, dict):
            # JSON object keys are always strings.
            if any(_is_jsonb_incompatible_string(key) for key in container):
                return INVALID_TAG_STRING
            children = container.values()
        else:
            children = container
        for child in children:
            if isinstance(child, str):
                if _is_jsonb_incompatible_string(child):
                    return INVALID_TAG_STRING
            elif isinstance(child, float):
                if not math.isfinite(child):
                    return NON_FINITE_TAG_NUMBER
            elif isinstance(child, list | dict):
                pending.append((child, depth + 1))
    return None


def _tags_equal(left: object, right: object) -> bool:
    """JSON-aware equality that does not conflate booleans with numbers (True != 1)."""
    pending: list[tuple[object, object]] = [(left, right)]
    while pending:
        a, b = pending.pop()
        if isinstance(a, bool) != isinstance(b, bool):
            return False
        if isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                return False
            pending.extend(zip(a, b, strict=True))
        elif isinstance(a, dict) and isinstance(b, dict):
            if a.keys() != b.keys():
                return False
            pending.extend((a[k], b[k]) for k in a)
        elif a != b:
            return False
    return True


def _contains_tag(items: list[object], target: object) -> bool:
    return any(_tags_equal(item, target) for item in items)


def apply_project_tag_ops(
    existing_tags: object,
    *,
    add: list[object] | None = None,
    remove: list[object] | None = None,
) -> list[object]:
    """Apply incremental add/remove tag operations while preserving tag order.

    Raises ``ValueError`` if ``existing_tags`` is neither ``None`` nor a ``list``.
    Removes any entries matching ``remove``, then appends entries from ``add``
    that are not already present (deduplicating repeated additions as well).
    """
    if existing_tags is None:
        current: list[object] = []
    elif isinstance(existing_tags, list):
        current = list(existing_tags)
    else:
        raise ValueError(EXISTING_TAGS_NOT_LIST)
    remove_items = list(remove) if remove else []
    result = [tag for tag in current if not _contains_tag(remove_items, tag)]
    for tag in add or []:
        if not _contains_tag(result, tag):
            result.append(tag)
    return result
