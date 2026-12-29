"""Validation for project tags, which PostgreSQL stores as jsonb."""

import json
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass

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


# One PATCH may send at most this many tags in ``add`` and ``remove`` together.
# The request is checked before the project row is locked.
MAX_TAG_OPS_ITEMS = 1000
TOO_MANY_TAG_OPS = f"Send at most {MAX_TAG_OPS_ITEMS} tags in add and remove together"

_SCALAR_NULL = 0
_SCALAR_BOOL = 1
_SCALAR_NUMBER = 2
_SCALAR_STRING = 3
_CONTAINER = 4

TagIdentity = tuple[int] | tuple[int, object]
TagShape = tuple[bool, int]

# Python writes a float with an integral value either as "<digits>.0" or, from
# 1e16 up, in exponent form with "e+". Other floats can never equal an int.
_INTEGRAL_FLOAT_HINT = re.compile(r"\.0(?![0-9])|e\+")


def _canonical_json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _container_identity(tag: list[object] | dict[str, object]) -> str:
    """Canonical JSON text of a list or object tag.

    Object keys are sorted and the C codec writes every string, boolean and
    null the same way each time. Numbers need one more step: ``1`` and ``1.0``
    are the same tag but serialize differently, so when the text holds a
    float, it is parsed back with integral floats turned into ints and
    written again. The text is matched first, so this only happens when it
    may hold such a float (a string can match too, which is merely slower).
    """
    text = _canonical_json(tag)
    if _INTEGRAL_FLOAT_HINT.search(text) is None:
        # No float that could equal an int; the text is already canonical.
        return text
    saw_float = False

    def parse_float(literal: str) -> int | float:
        nonlocal saw_float
        saw_float = True
        number = float(literal)
        return int(number) if number.is_integer() else number

    normalized = json.loads(text, parse_float=parse_float)
    return _canonical_json(normalized) if saw_float else text


def _container_shape(tag: object) -> TagShape | None:
    """Kind and length of a list or object tag; equal containers share both."""
    if isinstance(tag, list):
        return (False, len(tag))
    if isinstance(tag, dict):
        return (True, len(tag))
    return None


def tag_identity(tag: object) -> TagIdentity:
    """Return a hashable key; two tags get equal keys exactly when they are the same tag.

    Booleans never equal numbers (``True`` and ``1`` are different tags, at any
    depth), ``1`` and ``1.0`` are the same tag, ``"1"`` is neither, list order
    matters and object key order does not.
    """
    if tag is None:
        return (_SCALAR_NULL,)
    if isinstance(tag, bool):
        return (_SCALAR_BOOL, tag)
    if isinstance(tag, int | float):
        # 1 == 1.0 and hash(1) == hash(1.0), so equal numbers share a key.
        return (_SCALAR_NUMBER, tag)
    if isinstance(tag, str):
        return (_SCALAR_STRING, tag)
    if isinstance(tag, list | dict):
        return (_CONTAINER, _container_identity(tag))
    raise TypeError(f"unsupported tag type: {type(tag).__name__}")


@dataclass(frozen=True)
class PreparedTagOps:
    """``add`` and ``remove`` with their identity keys computed up front.

    Build it before taking the project row lock, so the locked section only
    has to key the stored tags. ``container_shapes`` lets it skip keying a
    stored list or object that no requested tag could equal.
    """

    add: tuple[object, ...]
    add_keys: tuple[TagIdentity, ...]
    remove_keys: frozenset[TagIdentity]
    container_shapes: frozenset[TagShape]


def prepare_project_tag_ops(
    *,
    add: list[object] | None = None,
    remove: list[object] | None = None,
) -> PreparedTagOps:
    """Key the requested tags and drop repeated additions, keeping first-seen order."""
    add_items: list[object] = []
    add_keys: list[TagIdentity] = []
    seen: set[TagIdentity] = set()
    shapes: set[TagShape] = set()
    for tag in add or []:
        key = tag_identity(tag)
        if key not in seen:
            seen.add(key)
            add_items.append(tag)
            add_keys.append(key)
    remove_keys = frozenset(tag_identity(tag) for tag in remove or [])
    for tag in (*add_items, *(remove or [])):
        shape = _container_shape(tag)
        if shape is not None:
            shapes.add(shape)
    return PreparedTagOps(
        add=tuple(add_items),
        add_keys=tuple(add_keys),
        remove_keys=remove_keys,
        container_shapes=frozenset(shapes),
    )


def apply_project_tag_ops(
    existing_tags: object,
    *,
    add: list[object] | None = None,
    remove: list[object] | None = None,
    prepared: PreparedTagOps | None = None,
) -> list[object]:
    """Apply incremental add/remove tag operations while preserving tag order.

    Raises ``ValueError`` if ``existing_tags`` is neither ``None`` nor a ``list``.
    Removes any entries matching ``remove``, then appends entries from ``add``
    that are not already present (deduplicating repeated additions as well).
    Pass either ``add``/``remove`` or ``prepared``. Runs in time linear in the
    size of the existing and requested tags.
    """
    if prepared is None:
        prepared = prepare_project_tag_ops(add=add, remove=remove)
    elif add is not None or remove is not None:
        raise TypeError("pass add/remove or prepared, not both")
    if existing_tags is None:
        current: list[object] = []
    elif isinstance(existing_tags, list):
        current = existing_tags
    else:
        raise ValueError(EXISTING_TAGS_NOT_LIST)
    result: list[object] = []
    present: set[TagIdentity] = set()
    for tag in current:
        shape = _container_shape(tag)
        if shape is not None and shape not in prepared.container_shapes:
            # No requested tag can equal it, so it is neither removed nor
            # needed to deduplicate additions.
            result.append(tag)
            continue
        key = tag_identity(tag)
        if key in prepared.remove_keys:
            continue
        result.append(tag)
        present.add(key)
    for tag, key in zip(prepared.add, prepared.add_keys, strict=True):
        if key not in present:
            present.add(key)
            result.append(tag)
    return result
