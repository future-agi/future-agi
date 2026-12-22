"""SQL over the logical (dedup-off) content of items_v1 spans.

``trajectory_hydration`` rebuilds a compacted side in Python after a read.
SQL that filters, measures or reads attributes cannot wait for that: a
filter on ``input`` must match what the inline row would have held, or the
counts and pages it drives are wrong. This module emits that SQL. It is
used only in the READY read state and only for a scope that holds
compacted rows (see "Scope gate"); NOT_READY callers keep the dev SQL byte
for byte, and KILLED callers refuse in a compacted scope
(``require_logical_reads_for``).

Logical content
    ``logical_text_predicate`` turns one row predicate over ``input`` or
    ``output`` into a predicate over the logical text. An inline side (any
    row whose ``payload_encoding`` is not ``items_v1``, or whose readable v2
    envelope has no template for the side) keeps the predicate on the
    column. A compacted side is matched by its own pointer data: its key is
    ``(project_id, x)``, where ``x`` is the side's checksum, and
    ``logical_content_relation_sql`` rebuilds the text of every compacted
    side in the scope once; one IN set labels each key (matches, does not
    match, not yet visible, unavailable). The key does not depend on the span id or ``_version``,
    so every physical version and every enclosing relation (raw rows,
    latest-state collapses, trace-membership scans) matches the same way.

    The relation mirrors ``trajectory_hydration``: v2 envelopes only,
    ``len(g) == len(r) + 1``, slot counts equal to the hash arrays, ``s``
    only with ``sh``, ``p:`` refs in the ``__project__`` scope, refreshed
    item copies collapsed per ``(project, scope, hash)`` with
    ``argMax(content, persisted_at)`` (never a raw join, which would repeat
    an unmerged copy), and the rebuilt text checked against ``x``. The
    relation itself never fails: it labels each key. A compacted row the
    statement evaluates fails it with a marker (``throwIf`` on that row,
    never an empty or partial match) when its key did not rebuild: items
    missing on a span written in the last ``FRESH_MISSING_WINDOW`` raise
    ``LOGICAL_CONTENT_NOT_YET_VISIBLE`` (replica lag, retry), every other
    failure (items gone, an unreadable or non-v2 envelope, an invalid
    template, a checksum mismatch) ``LOGICAL_CONTENT_UNAVAILABLE``, as does
    a key the relation does not hold at all (``project_sql`` did not admit
    the row's project). Only rows that reach
    the predicate can raise: a compacted row outside the statement's scan
    (another time range, trace set or project) never does.
    ``logical_content_error`` maps either marker (only from a ``throwIf``
    error, code 395) to ``TrajectoryHydrationUnavailable``.

Scope gate
    Everything above is needed only where compacted rows can exist.
    ``scope_has_compacted_content(project_ids)`` asks ``trajectory_items``
    (ordered by ``project_id``, so one ``LIMIT 1`` lookup) whether any
    project in scope has items. The collector commits items before the span
    rows that point at them and never compacts a side without an item, and
    items are never deleted (soft delete only, see
    ``trajectory_lifecycle``): a project without items has no compacted
    span. In such a scope the dev SQL is exact, so filters, sorts and
    attribute reads keep it (also under the kill switch) instead of
    rebuilding or refusing. A content filter there still carries a row-local
    guard (``inline_scope_guard_sql``): a compacted row the gate could not
    see fails the statement rather than match its preview, with
    ``LOGICAL_CONTENT_NOT_YET_VISIBLE`` when it can be replica lag (a
    project's very first compacted span, written within
    ``FRESH_MISSING_WINDOW``, on a replica that does not have its items yet)
    and ``LOGICAL_CONTENT_UNAVAILABLE`` otherwise (items lost outright, an
    unreadable envelope). Session first/last messages read there (the
    message filter-value picker, the session list's message filters and
    sorts, the session graph's message filters) carry a guard on the stored
    input they aggregate (``inline_scope_guard_text_sql``), which fails with
    the same two markers, so their rows carry the span's ``created_at``. Span
    content sorts and attribute reads have no such guard. Positive answers
    are cached; a probe error counts as compacted.

Logical lengths
    ``logical_length_sql`` is row-local: the envelope carries ``il`` (the
    side's original length in code points, which is ``lengthUTF8`` of the
    original) for both sides. There is no ``ol``; the output template uses
    ``il`` too.

Promoted attributes
    The collector removes a promoted content attribute from
    ``attributes_extra`` and writes the four sentinel keys only on items_v1
    rows. ``logical_extra_keys_sql`` lists the keys an inline row would have
    had. Readers that would need a promoted key's raw JSON value refuse it
    while READY in a compacted scope (``refuse_promoted_attribute_sql``): its
    exact JSON text depends on the collector's encoder and cannot be
    rebuilt in SQL.
"""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.clickhouse.v2.trajectory_hydration import (
    ENCODING_ITEMS_V1,
    ENVELOPE_VERSION,
    FRESH_MISSING_WINDOW,
    PROJECT_HASH_PREFIX,
    PROJECT_SCOPE_ID,
    SENTINEL_PROMOTED_INPUT_JSON,
    SENTINEL_PROMOTED_INPUT_KEY,
    SENTINEL_PROMOTED_OUTPUT_JSON,
    SENTINEL_PROMOTED_OUTPUT_KEY,
    TrajectoryHydrationUnavailable,
    TrajectoryReadState,
    trajectory_read_state,
)

logger = logging.getLogger(__name__)

LOGICAL_CONTENT_NOT_YET_VISIBLE = "TRAJECTORY_LOGICAL_CONTENT_NOT_YET_VISIBLE"
LOGICAL_CONTENT_UNAVAILABLE = "TRAJECTORY_LOGICAL_CONTENT_UNAVAILABLE"
LOGICAL_CONTENT_ERROR_CODES = {
    LOGICAL_CONTENT_NOT_YET_VISIBLE: "logical_content_not_yet_visible",
    LOGICAL_CONTENT_UNAVAILABLE: "logical_content_unavailable",
}

SENTINEL_KEYS: tuple[str, ...] = (
    SENTINEL_PROMOTED_INPUT_KEY,
    SENTINEL_PROMOTED_INPUT_JSON,
    SENTINEL_PROMOTED_OUTPUT_KEY,
    SENTINEL_PROMOTED_OUTPUT_JSON,
)
# The attributes a sentinel can name: the collector's content keys
# (fi-collector/exporter/clickhouse25exporter/converter.go
# inputContentKeys / outputContentKeys). Only an attributes_extra copy is
# ever removed, so readers of attrs_string are unaffected.
PROMOTED_INPUT_KEYS: tuple[str, ...] = (
    "input.value",
    "span.input",
    "gen_ai.prompt",
    "gen_ai.input.messages",
)
PROMOTED_OUTPUT_KEYS: tuple[str, ...] = (
    "output.value",
    "span.output",
    "gen_ai.completion",
    "gen_ai.output.messages",
)
PROMOTED_KEYS = frozenset(PROMOTED_INPUT_KEYS + PROMOTED_OUTPUT_KEYS)

_FRESH_SECONDS = int(FRESH_MISSING_WINDOW.total_seconds())


@dataclass(frozen=True)
class LogicalSide:
    """One extracted side: its envelope key and the span columns it uses."""

    envelope_key: str
    column: str
    hashes_column: str
    tools_column: str | None
    length_column: str
    key_sentinel: str


INPUT_SIDE = LogicalSide(
    envelope_key="in",
    column="input",
    hashes_column="input_item_hashes",
    tools_column="tool_def_hashes",
    length_column="input_length",
    key_sentinel=SENTINEL_PROMOTED_INPUT_KEY,
)
OUTPUT_SIDE = LogicalSide(
    envelope_key="out",
    column="output",
    hashes_column="output_item_hashes",
    tools_column=None,
    length_column="output_length",
    key_sentinel=SENTINEL_PROMOTED_OUTPUT_KEY,
)
CONTENT_SIDES = {INPUT_SIDE.column: INPUT_SIDE, OUTPUT_SIDE.column: OUTPUT_SIDE}
LENGTH_SIDES = {
    INPUT_SIDE.length_column: INPUT_SIDE,
    OUTPUT_SIDE.length_column: OUTPUT_SIDE,
}


COMPACTED_SCOPE_POSITIVE_TTL_S = 600.0
_COMPACTED_SCOPE_SQL = (
    "SELECT 1 AS present FROM trajectory_items "
    "WHERE project_id IN %(traj_scope_project_ids)s LIMIT 1"
)
_compacted_lock = threading.Lock()
# (endpoint, project ids) -> expiry (monotonic). Positive answers only: a
# project that has items keeps them for days, one without may get some at
# any time.
_compacted_cache: dict[tuple[str, frozenset[str]], float] = {}
_pinned_compacted: ContextVar[bool | None] = ContextVar(
    "trajectory_compacted_scope_pinned", default=None
)


@contextmanager
def pinned_compacted_scope(value: bool) -> Iterator[bool]:
    """Answer ``scope_has_compacted_content`` with ``value`` (no probe) in
    this context, the way ``pinned_read_state`` pins the read state."""
    token = _pinned_compacted.set(value)
    try:
        yield value
    finally:
        _pinned_compacted.reset(token)


def reset_compacted_scope_cache() -> None:
    with _compacted_lock:
        _compacted_cache.clear()


def scope_project_ids(project_ids: Any) -> frozenset[str] | None:
    """The scope's project ids as strings, or None when there are none."""
    if project_ids is None:
        return None
    if isinstance(project_ids, str) or not isinstance(project_ids, Iterable):
        project_ids = (project_ids,)
    ids = frozenset(str(p) for p in project_ids if p not in (None, ""))
    return ids or None


def builder_project_ids(builder: Any) -> frozenset[str] | None:
    """The scope of a query builder: ``project_ids`` or ``project_id``."""
    return scope_project_ids(
        getattr(builder, "project_ids", None) or getattr(builder, "project_id", None)
    )


def scope_has_compacted_content(
    project_ids: Any,
    *,
    state: TrajectoryReadState | None = None,
    probe: Any = None,
) -> bool:
    """Whether any project in scope can hold a compacted (items_v1) side.

    False while NOT_READY (no probe). Otherwise True unless
    ``trajectory_items`` holds no row for any of ``project_ids`` (see the
    module's "Scope gate" for why that is a sound witness). An empty or
    missing scope, and a probe error, count as compacted: the callers then
    rebuild or refuse, never answer from previews.
    """
    state = trajectory_read_state() if state is None else state
    if state is TrajectoryReadState.NOT_READY:
        return False
    pinned = _pinned_compacted.get()
    if pinned is not None:
        return pinned
    ids = scope_project_ids(project_ids)
    if ids is None:
        return True
    resolved = trajectory_hydration._resolve_probe(probe)
    key = (resolved.endpoint, ids)
    now = trajectory_hydration._monotonic()
    with _compacted_lock:
        expires = _compacted_cache.get(key)
    if expires is not None and expires > now:
        return True
    try:
        rows = resolved.run(
            _COMPACTED_SCOPE_SQL,
            {"traj_scope_project_ids": tuple(sorted(ids))},
            ("present",),
        )
    except Exception as exc:  # noqa: BLE001 - any failure counts as compacted
        logger.warning(
            "trajectory_compacted_scope_probe_failed endpoint=%s error=%s",
            resolved.endpoint,
            type(exc).__name__,
        )
        return True
    if not rows:
        return False
    with _compacted_lock:
        _compacted_cache[key] = now + COMPACTED_SCOPE_POSITIVE_TTL_S
    return True


def require_logical_reads(state: TrajectoryReadState | None = None) -> bool:
    """Whether SQL over content must use the logical helpers, for a caller
    that cannot name its project scope (treated as compacted).

    False while NOT_READY (emit the dev SQL), True while READY. KILLED
    raises: the kill switch serves no item, so a content predicate could
    only be evaluated against previews.
    """
    state = trajectory_read_state() if state is None else state
    if state is TrajectoryReadState.NOT_READY:
        return False
    if state is TrajectoryReadState.KILLED:
        raise TrajectoryHydrationUnavailable("kill_switch")
    return True


def require_logical_reads_for(
    project_ids: Any, state: TrajectoryReadState | None = None
) -> bool:
    """``require_logical_reads`` for one project scope.

    A scope without compacted rows keeps the dev SQL (False) in every read
    state, the kill switch included: its stored columns are the content.
    """
    state = trajectory_read_state() if state is None else state
    if not scope_has_compacted_content(project_ids, state=state):
        return False
    return require_logical_reads(state)


def logical_lengths_readable(state: TrajectoryReadState | None = None) -> bool:
    """Whether length SQL must read the envelope's ``il``: READY and KILLED
    (the pointer columns exist and the length needs no item)."""
    state = trajectory_read_state() if state is None else state
    return state.projects_pointers


# --------------------------------------------------------------------------- #
# Fragment allowlist
# --------------------------------------------------------------------------- #
# The relation helpers splice their callers' SQL into the statement: the
# project bound, the scope filters, table names and aliases. Each is checked
# against the shapes below before any SQL is built, and anything else raises
# ValueError: a value reaches the statement only as a bound query parameter,
# never as text. The errors never quote the rejected fragment.
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PARAMETER = r"%\([A-Za-z_][A-Za-z0-9_]*\)s"
_PROJECT_SQL = re.compile(
    r"(?:[A-Za-z_][A-Za-z0-9_]*\.)?project_id"
    rf" (?:= (?:{_PARAMETER}|toUUID\({_PARAMETER}\))|IN {_PARAMETER})"
)
# Text no registered scope may hold: a quote, a statement, comment or heredoc
# marker, a line break, or a '%' outside a bound parameter.
_UNSAFE_SCOPE = re.compile(r"['\"`;#$\x00\r\n%]|--|/\*")
_SCOPE_FRAGMENTS: set[str] = set()
_SCOPE_FRAGMENTS_LOCK = threading.Lock()


_TOP_LEVEL_OR = re.compile(r"\bOR\b", re.IGNORECASE)

# The exact JSON-string-unwrap expressions ClickHouseFilterBuilder compiles
# around ``input`` and ``output`` for system-metric and toolbar content filters.
# Only these two constant sub-expressions may carry single/double quotes inside
# a compiled guard predicate.
_CONTENT_VALUE_EXPRS = tuple(
    (
        f"if(startsWith({col}, '\"') AND endsWith({col}, '\"') "
        f"AND JSONType({col}) = 'String', "
        f"JSONExtractString({col}), {col})",
        col,
    )
    for col in ("input", "output")
)


def _top_level_text(sql: str) -> str | None:
    """``sql`` with every parenthesised part blanked out, or None when its
    parentheses do not balance."""
    depth = 0
    kept: list[str] = []
    for char in sql:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth < 0:
                return None
        kept.append(char if depth == 0 and char != ")" else " ")
    return "".join(kept) if depth == 0 else None


def _scope_shape_ok(sql: str) -> bool:
    """A scope can only narrow the helper's filter: balanced parentheses (it
    cannot close the helper's own) and no top-level OR (it cannot widen it),
    with no quote, statement, comment or heredoc marker, no line break and
    no ``%`` outside a bound parameter."""
    if type(sql) is not str or not sql.strip():
        return False
    if _UNSAFE_SCOPE.search(re.sub(_PARAMETER, "", sql)):
        return False
    top = _top_level_text(sql)
    return top is not None and not _TOP_LEVEL_OR.search(top)


def _predicate_shape_ok(sql: str) -> bool:
    """A guard predicate stays inside the parentheses the guard puts around
    it: balanced parentheses, with no quote, statement, comment or heredoc
    marker, no line break and no ``%`` outside a bound parameter. A
    top-level OR is allowed (a filter predicate may hold one)."""
    if type(sql) is not str or not sql.strip():
        return False
    normalized = sql
    for expr, col in _CONTENT_VALUE_EXPRS:
        normalized = normalized.replace(expr, col)
    if _UNSAFE_SCOPE.search(re.sub(_PARAMETER, "", normalized)):
        return False
    return _top_level_text(normalized) is not None


_PREDICATE_FRAGMENTS: set[str] = set()


def predicate_fragment(sql: str) -> str:
    """Register a constant ``inline_scope_guard_sql`` predicate, and return
    it. Call it at import on a module constant; a predicate compiled per
    request is passed with ``compiled=True`` instead."""
    if not _predicate_shape_ok(sql):
        raise ValueError(
            "a predicate fragment is a non-empty SQL constant with balanced "
            "parentheses, no quote, ';', '#', '$', line break, '--' or '/*', "
            "and no '%' outside a %(name)s parameter"
        )
    with _SCOPE_FRAGMENTS_LOCK:
        _PREDICATE_FRAGMENTS.add(sql)
    return sql


def scope_fragment(sql: str) -> str:
    """Register ``sql`` as a scope the relation helpers accept as their
    ``span_scope_sql`` or ``row_scope_sql``, and return it.

    Call it at import, on a module constant whose values are all bound
    query parameters: a scope is never built per request. The shape is
    checked here and again at every use (``_scope_shape_ok``)."""
    if not _scope_shape_ok(sql):
        raise ValueError(
            "a scope fragment is a non-empty SQL constant with balanced "
            "parentheses, no top-level OR, no quote, ';', '#', '$', line "
            "break, '--' or '/*', and no '%' outside a %(name)s parameter"
        )
    with _SCOPE_FRAGMENTS_LOCK:
        _SCOPE_FRAGMENTS.add(sql)
    return sql


def _check_identifier(name: str, value: str, *, empty: bool = False) -> None:
    if empty and value == "":
        return
    if type(value) is not str or not _IDENTIFIER.fullmatch(value):
        raise ValueError(f"{name} must be a plain SQL identifier")


def _check_project_sql(project_sql: str) -> None:
    if type(project_sql) is not str or not _PROJECT_SQL.fullmatch(project_sql):
        raise ValueError(
            "project_sql must be project_id = %(name)s, "
            "project_id = toUUID(%(name)s) or project_id IN %(name)s"
        )


def _check_scope(name: str, value: str) -> None:
    if value == "":
        return
    if not _scope_shape_ok(value) or value not in _SCOPE_FRAGMENTS:
        raise ValueError(f"{name} must be a scope registered with scope_fragment")


def _check_side(side: LogicalSide) -> None:
    if side is not INPUT_SIDE and side is not OUTPUT_SIDE:
        raise ValueError("side must be INPUT_SIDE or OUTPUT_SIDE")


def _check_relation_fragments(
    side: LogicalSide,
    *,
    project_sql: str,
    table: str,
    span_scope_sql: str,
    items_table: str | None = None,
) -> None:
    """Every fragment a relation read splices in, checked before any SQL.
    ``items_table`` is None for the span reads, which have no items table."""
    _check_side(side)
    _check_project_sql(project_sql)
    _check_identifier("table", table)
    if items_table is not None:
        _check_identifier("items_table", items_table)
    _check_scope("span_scope_sql", span_scope_sql)


def _q(alias: str) -> str:
    _check_identifier("alias", alias, empty=True)
    return f"{alias}." if alias else ""


def side_is_inline_sql(side: LogicalSide, alias: str = "") -> str:
    """True when the row's ``side`` column holds the full content.

    ``trajectory_hydration`` treats a side as inline when the row is not
    items_v1, or when its envelope is a readable v2 object without a
    template for the side. Every other items_v1 row (unreadable envelope,
    other version, a template of any shape) is compacted, and its content
    comes from the relation (where an unusable template fails closed).
    """
    _check_side(side)
    a = _q(alias)
    s = side.envelope_key
    return (
        f"({a}payload_encoding != '{ENCODING_ITEMS_V1}' OR ("
        f"isValidJSON({a}payload_envelope) "
        f"AND JSONType({a}payload_envelope) = 'Object' "
        f"AND JSONExtractInt({a}payload_envelope, 'v') = {ENVELOPE_VERSION} "
        f"AND JSONType({a}payload_envelope, '{s}') = 'Null'))"
    )


def side_key_sql(side: LogicalSide, alias: str = "") -> str:
    """The compacted side's relation key: its project and checksum."""
    _check_side(side)
    a = _q(alias)
    return (
        f"({a}project_id, "
        f"JSONExtractString({a}payload_envelope, '{side.envelope_key}', 'x'))"
    )


def logical_length_sql(side: LogicalSide, alias: str = "") -> str:
    """The side's logical length in code points (``lengthUTF8`` of the
    original). A compacted side without ``il`` fails the statement."""
    _check_side(side)
    a = _q(alias)
    s = side.envelope_key
    inline = side_is_inline_sql(side, alias)
    return (
        f"(if({inline}, toUInt64({a}{side.length_column}), "
        f"JSONExtractUInt({a}payload_envelope, '{s}', 'il')) "
        f"+ throwIf((NOT {inline}) "
        f"AND NOT JSONHas({a}payload_envelope, '{s}', 'il'), "
        f"'{LOGICAL_CONTENT_UNAVAILABLE}'))"
    )


def _span_scope_suffix(span_scope_sql: str) -> str:
    """An extra row filter in the PREWHERE of the relation's span reads ('' keeps
    the SQL): a span outside the scope is rejected before its envelope and hash
    arrays are parsed or array-joined, and they are read only in a granule
    that also holds an in-scope span."""
    return f"\n              AND ({span_scope_sql})" if span_scope_sql else ""


def _compacted_envelopes_sql(
    side: LogicalSide, *, project_sql: str, table: str, span_scope_sql: str = ""
) -> str:
    """Every distinct compacted template of ``side`` in scope, once."""
    _check_relation_fragments(
        side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
    )
    s = side.envelope_key
    tools = side.tools_column or "emptyArrayString()"
    return f"""
            SELECT
                project_id AS lc_project_id,
                item_scope_id AS lc_scope,
                {side.hashes_column} AS lc_hashes,
                {tools} AS lc_tools,
                JSONExtract(payload_envelope, '{s}', 'g', 'Array(String)') AS lc_gaps,
                JSONExtractString(payload_envelope, '{s}', 'r') AS lc_slots,
                JSONExtractString(payload_envelope, '{s}', 'sh') AS lc_sh,
                JSONExtractString(payload_envelope, '{s}', 'x') AS lc_key,
                JSONExtractUInt(payload_envelope, '{s}', 'il') AS lc_il,
                toUInt8(isValidJSON(payload_envelope)
                    AND JSONType(payload_envelope) = 'Object'
                    AND JSONExtractInt(payload_envelope, 'v') = {ENVELOPE_VERSION}
                    AND JSONType(payload_envelope, '{s}') = 'Object'
                    AND JSONType(payload_envelope, '{s}', 'g') = 'Array') AS lc_v2,
                max(toUInt8(created_at >= now64(6, 'UTC')
                    - INTERVAL {_FRESH_SECONDS} SECOND)) AS lc_fresh
            FROM {table}
            PREWHERE ({project_sql}) AND payload_encoding = '{ENCODING_ITEMS_V1}'{_span_scope_suffix(span_scope_sql)}
            WHERE is_deleted = 0
              AND NOT {side_is_inline_sql(side)}
            GROUP BY lc_project_id, lc_scope, lc_hashes, lc_tools, lc_gaps,
                     lc_slots, lc_sh, lc_key, lc_il, lc_v2"""


def _slot_rows_sql(
    side: LogicalSide, *, project_sql: str, table: str, span_scope_sql: str = ""
) -> str:
    """One row per slot of every template (one row at position 0 for a
    template with no slot), with the slot's resolved (scope, hash)."""
    return f"""
        SELECT
            lc_project_id, lc_scope, lc_hashes, lc_tools, lc_gaps, lc_slots,
            lc_sh, lc_key, lc_il, lc_fresh, lc_valid, lc_pos,
            if(startsWith(lc_ref, '{PROJECT_HASH_PREFIX}'),
               '{PROJECT_SCOPE_ID}', lc_scope) AS lc_item_scope,
            if(startsWith(lc_ref, '{PROJECT_HASH_PREFIX}'),
               substring(lc_ref, {len(PROJECT_HASH_PREFIX) + 1}), lc_ref) AS lc_item_hash
        FROM (
            SELECT
                lc_project_id, lc_scope, lc_hashes, lc_tools, lc_gaps, lc_slots,
                lc_sh, lc_key, lc_il, lc_fresh,
                arrayMap(lc_i -> substring(lc_slots, lc_i, 1),
                         range(1, length(lc_slots) + 1)) AS lc_chars,
                arrayMap((lc_c, lc_m, lc_t) -> multiIf(
                             lc_c = 'm', lc_hashes[lc_m],
                             lc_c = 't', lc_tools[lc_t],
                             lc_c = 's', lc_sh, ''),
                         lc_chars,
                         arrayCumSum(arrayMap(lc_c -> toUInt64(lc_c = 'm'), lc_chars)),
                         arrayCumSum(arrayMap(lc_c -> toUInt64(lc_c = 't'), lc_chars))
                ) AS lc_refs,
                toUInt8(lc_v2 = 1
                    AND length(lc_gaps) = length(lc_chars) + 1
                    AND countEqual(lc_chars, 'm') = length(lc_hashes)
                    AND countEqual(lc_chars, 't') = length(lc_tools)
                    AND arrayAll(lc_c -> has(['m', 't', 's'], lc_c), lc_chars)
                    AND (NOT has(lc_chars, 's') OR lc_sh != '')) AS lc_valid
            FROM ({_compacted_envelopes_sql(side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql)}
            )
        )
        LEFT ARRAY JOIN arrayEnumerate(lc_refs) AS lc_pos, lc_refs AS lc_ref"""


# The scoped items read's key filter around ``_referenced_items_sql``: the
# referenced (project, scope, hash) as the items key types it (item_hash is
# FixedString(32)). A hash of any other length can match no item, through
# toString(item_hash) as here, so leaving it out of the set changes nothing.
_TYPED_ITEM_KEYS_OPEN = (
    "(project_id, scope_id, item_hash) IN (SELECT lc_r.1, lc_r.2, "
    "toFixedString(substring(lc_r.3, 1, 32), 32) "
    "FROM (SELECT tuple(*) AS lc_r FROM ("
)
_TYPED_ITEM_KEYS_CLOSE = ")) WHERE length(lc_r.3) = 32)"


def _referenced_items_sql(
    side: LogicalSide, *, project_sql: str, table: str, span_scope_sql: str = ""
) -> str:
    """Every ``(project, scope, hash)`` a compacted ``side`` in scope can
    reference: its hash arrays and its ``sh``, ``p:`` refs in the
    ``__project__`` scope. A superset of the slots' refs (it reads no
    template), used only to bound the items read."""
    _check_relation_fragments(
        side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
    )
    s = side.envelope_key
    tools = side.tools_column or "emptyArrayString()"
    prefix = len(PROJECT_HASH_PREFIX)
    return f"""SELECT
                        project_id,
                        if(startsWith(lc_ref_hash, '{PROJECT_HASH_PREFIX}'),
                           '{PROJECT_SCOPE_ID}', item_scope_id),
                        if(startsWith(lc_ref_hash, '{PROJECT_HASH_PREFIX}'),
                           substring(lc_ref_hash, {prefix + 1}), lc_ref_hash)
                    FROM {table}
                    ARRAY JOIN arrayConcat({side.hashes_column}, {tools},
                        [JSONExtractString(payload_envelope, '{s}', 'sh')]) AS lc_ref_hash
                    PREWHERE ({project_sql}) AND payload_encoding = '{ENCODING_ITEMS_V1}'{_span_scope_suffix(span_scope_sql)}
                    WHERE is_deleted = 0
                      AND lc_ref_hash != ''
                      AND NOT {side_is_inline_sql(side)}"""


def logical_content_relation_sql(
    side: LogicalSide,
    *,
    project_sql: str,
    table: str = "spans",
    items_table: str = "trajectory_items",
    span_scope_sql: str = "",
) -> str:
    """``(lc_project_id, lc_key, lc_status, lc_text)`` for every compacted
    ``side`` key in scope.

    ``lc_status`` is 0 when some template with that key rebuilds into text
    whose checksum matches the envelope's ``x``; 1 when none does and one of
    them is a valid template that only misses items on a span written
    within ``FRESH_MISSING_WINDOW`` (replica lag); else 2 (items gone, an
    unreadable or non-v2 envelope, an invalid template, a checksum
    mismatch), as ``trajectory_hydration`` decides per side. ``lc_text`` is
    the rebuilt text (empty unless ``lc_status`` is 0).

    ``project_sql`` must restrict ``project_id`` on its own (it is applied to
    both ``spans`` and ``trajectory_items``) and must admit every project
    the enclosing relation can hold. ``span_scope_sql`` (optional) narrows
    the span rows read to the enclosing statement's own rows (a trace set),
    so the rebuild is bounded by them; the enclosing predicate must then
    pass the same rows as its ``row_scope_sql`` (``logical_text_predicate``).
    The scope and the referenced-items set are both PREWHERE filters, so
    the rest of the project's spans and items are rejected on their filter
    columns and read in full only in a granule shared with a row in scope.

    Every fragment must pass the allowlist (``project_sql`` one of the
    bound ``project_id`` shapes, ``span_scope_sql`` a registered
    ``scope_fragment``, plain table names), or ``ValueError`` is raised
    before any SQL is built.
    """
    _check_relation_fragments(
        side,
        project_sql=project_sql,
        table=table,
        span_scope_sql=span_scope_sql,
        items_table=items_table,
    )
    slots = _slot_rows_sql(
        side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
    )
    referenced = _referenced_items_sql(
        side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
    )
    # Unscoped, the items SQL stays as it was. Scoped, the referenced set is
    # matched on the items key as typed, so the primary key selects only the
    # granules that hold a referenced item: through toString(item_hash) every
    # granule of the project's items is selected, and the content of one that
    # shares rows with nothing referenced can still be read.
    if span_scope_sql:
        items_filter = (
            f"PREWHERE ({project_sql})\n                AND {_TYPED_ITEM_KEYS_OPEN}"
        )
        items_close = _TYPED_ITEM_KEYS_CLOSE
    else:
        items_filter = (
            f"PREWHERE {project_sql}\n                WHERE "
            "(project_id, scope_id, toString(item_hash)) IN ("
        )
        items_close = ")"
    return f"""
    SELECT
        lc_project_id,
        lc_key,
        multiIf(max(lc_complete) = 1, 0, max(lc_pending) = 1, 1, 2) AS lc_status,
        anyIf(lc_rebuilt, lc_complete = 1) AS lc_text
    FROM (
        SELECT
            lc_project_id, lc_key, lc_rebuilt,
            toUInt8(lc_valid = 1
                AND lc_missing = 0
                AND lower(hex(substring(SHA256(lc_rebuilt), 1, 16))) = lc_key)
                AS lc_complete,
            toUInt8(lc_valid = 1 AND lc_missing > 0 AND lc_fresh = 1) AS lc_pending
        FROM (
            SELECT
                lc_project_id, lc_key, lc_fresh, lc_valid, lc_il, lc_gaps,
                countIf(lc_pos > 0 AND ifNull(lc_present, 0) = 0) AS lc_missing,
                arrayMap(lc_part -> lc_part.2,
                         arraySort(lc_part -> lc_part.1,
                                   groupArrayIf((lc_pos, ifNull(lc_content, '')),
                                                lc_pos > 0))) AS lc_contents,
                concat(lc_gaps[1], arrayStringConcat(arrayMap(
                    (lc_c, lc_g) -> concat(lc_c, lc_g),
                    lc_contents,
                    arrayResize(arraySlice(lc_gaps, 2), length(lc_contents), '')
                ))) AS lc_rebuilt
            FROM ({slots}
            ) AS lc_rows
            LEFT JOIN (
                SELECT
                    project_id AS lc_item_project_id,
                    scope_id AS lc_item_scope_id,
                    toString(item_hash) AS lc_item_hash_id,
                    argMax(content, persisted_at) AS lc_content,
                    toUInt8(1) AS lc_present
                FROM {items_table}
                {items_filter}
                    {referenced}
                {items_close}
                GROUP BY project_id, scope_id, item_hash
            ) AS lc_items
              ON lc_rows.lc_project_id = lc_items.lc_item_project_id
             AND lc_rows.lc_item_scope = lc_items.lc_item_scope_id
             AND lc_rows.lc_item_hash = lc_items.lc_item_hash_id
            GROUP BY lc_project_id, lc_key, lc_scope, lc_hashes, lc_tools, lc_gaps,
                     lc_slots, lc_sh, lc_il, lc_valid, lc_fresh
        )
    )
    GROUP BY lc_project_id, lc_key"""


def logical_text_predicate(
    side: LogicalSide,
    compile_predicate: Callable[[str], str | None],
    *,
    project_sql: str,
    alias: str = "",
    table: str = "spans",
    span_scope_sql: str = "",
    row_scope_sql: str = "",
) -> str | None:
    """One row predicate over the side's logical text.

    ``compile_predicate(expression)`` returns the predicate for one text
    expression; it is called for the inline column and for the relation's
    rebuilt text, so both sides of the ``if`` apply the identical operation
    (one SQL predicate per row: counts and pages stay exact).

    The relation runs as one IN set of ``(project, key, code)``: 0 the
    rebuilt text satisfies the predicate, 1 it does not, 2 not yet visible,
    3 unavailable. Every membership test below uses the identical subquery
    text (whitespace collapsed to keep the statement small), which
    ClickHouse builds into one set. The failure is row-local: a compacted
    row whose key is 2 raises ``LOGICAL_CONTENT_NOT_YET_VISIBLE``, one whose
    key is 3 or absent ``LOGICAL_CONTENT_UNAVAILABLE``, through a
    ``throwIf`` added to the row's value (no short-circuit is relied on), so
    only a row the statement evaluates can fail it. (A key is absent only
    when ``project_sql`` does not admit the row's project, a caller bug.)

    ``span_scope_sql`` bounds the relation to the statement's own span rows
    (see ``logical_content_relation_sql``); ``row_scope_sql`` is the same
    filter on the enclosing row, ANDed into both failure markers, so a
    compacted row outside the bound (whose key the relation does not hold)
    can never fail the statement, whatever order the engine evaluates the
    enclosing conjuncts in.
    """
    if not project_sql or project_sql.strip() in {"1 = 1", "1=1", "1"}:
        # Without a project bound the relation would rebuild every tenant.
        raise TrajectoryHydrationUnavailable("logical_content_unscoped")
    _check_relation_fragments(
        side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
    )
    _check_scope("row_scope_sql", row_scope_sql)
    if bool(span_scope_sql) != bool(row_scope_sql):
        raise ValueError("span_scope_sql and row_scope_sql go together")
    inline_predicate = compile_predicate(f"{_q(alias)}{side.column}")
    if inline_predicate is None:
        return None
    logical_predicate = compile_predicate("lc_text")
    if logical_predicate is None:
        return None
    # The relation is this module's own SQL (no string literal holds a run
    # of whitespace), so collapsing whitespace does not change it.
    relation = " ".join(
        logical_content_relation_sql(
            side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
        ).split()
    )
    codes = (
        "SELECT lc_project_id, lc_key, "
        f"toUInt8(multiIf(lc_status = 0 AND ({logical_predicate}), 0, "
        "lc_status = 0, 1, lc_status = 1, 2, 3)) AS lc_code "
        f"FROM ({relation})"
    )
    a = _q(alias)
    project = f"{a}project_id"
    key = f"JSONExtractString({a}payload_envelope, '{side.envelope_key}', 'x')"

    def member(code: int) -> str:
        return f"(({project}, {key}, toUInt8({code})) IN ({codes}))"

    inline = side_is_inline_sql(side, alias)
    compacted = f"(NOT {inline})"
    if row_scope_sql:
        compacted = f"({compacted} AND ({row_scope_sql}))"
    known = " OR ".join(member(code) for code in range(3))
    return (
        f"((if({inline}, ({inline_predicate}), {member(0)})"
        f" + throwIf({compacted} AND {member(2)}, '{LOGICAL_CONTENT_NOT_YET_VISIBLE}')"
        f" + throwIf({compacted} AND NOT ({known}), '{LOGICAL_CONTENT_UNAVAILABLE}'))"
        " != 0)"
    )


def logical_text_join_sql(
    side: LogicalSide,
    *,
    project_sql: str,
    alias: str,
    join_alias: str = "lc_join",
    table: str = "spans",
    span_scope_sql: str = "",
    row_scope_sql: str = "",
) -> tuple[str, str]:
    """``(join_clause, text_expression)``: the side's logical text as a value.

    For a reader that must select the text itself (a picker that returns,
    searches and orders distinct texts), not only test it.
    ``join_clause`` LEFT ANY JOINs the relation onto the rows of ``alias``
    (which must carry ``project_id``, ``payload_encoding``,
    ``payload_envelope`` and the side's column); ``text_expression`` is the
    column on an inline side and the rebuilt text on a compacted one. A
    compacted row whose key did not rebuild fails the statement with the
    same markers as ``logical_text_predicate`` (row-local: only a row the
    statement evaluates can fail it), never an empty text.

    Joined, the relation is one table expression of the statement and is
    built once, however many rows or predicates read it.
    ``span_scope_sql`` and ``row_scope_sql`` bound the relation and guard
    the markers as in ``logical_text_predicate``; without them the SQL is
    unchanged apart from the null-safe ``lc_found`` test.
    """
    if not project_sql or project_sql.strip() in {"1 = 1", "1=1", "1"}:
        raise TrajectoryHydrationUnavailable("logical_content_unscoped")
    _check_relation_fragments(
        side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
    )
    _check_scope("row_scope_sql", row_scope_sql)
    if bool(span_scope_sql) != bool(row_scope_sql):
        raise ValueError("span_scope_sql and row_scope_sql go together")
    _check_identifier("alias", alias, empty=True)
    _check_identifier("join_alias", join_alias)
    relation = " ".join(
        logical_content_relation_sql(
            side, project_sql=project_sql, table=table, span_scope_sql=span_scope_sql
        ).split()
    )
    a = _q(alias)
    j = join_alias
    join = (
        f"LEFT ANY JOIN (SELECT lc_project_id, lc_key, lc_status, lc_text, "
        f"toUInt8(1) AS lc_found FROM ({relation})) AS {j} "
        f"ON {j}.lc_project_id = {a}project_id "
        f"AND {j}.lc_key = JSONExtractString({a}payload_envelope, "
        f"'{side.envelope_key}', 'x')"
    )
    inline = side_is_inline_sql(side, alias)
    compacted = f"(NOT {inline})"
    if row_scope_sql:
        compacted = f"({compacted} AND ({row_scope_sql}))"
    # An unmatched row reads 0 here whether or not join_use_nulls is set.
    found = f"ifNull({j}.lc_found, 0)"
    failures = (
        f"throwIf({compacted} AND {found} = 1 AND {j}.lc_status = 1, "
        f"'{LOGICAL_CONTENT_NOT_YET_VISIBLE}') + "
        f"throwIf({compacted} AND ({found} = 0 OR {j}.lc_status = 2), "
        f"'{LOGICAL_CONTENT_UNAVAILABLE}')"
    )
    text = f"if(({failures}) = 0, if({inline}, {a}{side.column}, {j}.lc_text), '')"
    return join, text


def _compacted_row_may_be_lagging_sql(side: LogicalSide, alias: str = "") -> str:
    """Whether a compacted row can still be waiting for its items on this
    replica: its envelope is a v2 template for ``side`` (the relation's
    ``lc_v2``) and the row was written within ``FRESH_MISSING_WINDOW`` (the
    relation's ``lc_fresh``). Never NULL (a NULL write time is not fresh), so
    a marker on this value and one on its negation cover every compacted
    row."""
    a = _q(alias)
    _check_side(side)
    s = side.envelope_key
    return (
        f"ifNull(toUInt8(isValidJSON({a}payload_envelope) "
        f"AND JSONType({a}payload_envelope) = 'Object' "
        f"AND JSONExtractInt({a}payload_envelope, 'v') = {ENVELOPE_VERSION} "
        f"AND JSONType({a}payload_envelope, '{s}') = 'Object' "
        f"AND JSONType({a}payload_envelope, '{s}', 'g') = 'Array' "
        f"AND {a}created_at >= now64(6, 'UTC') - INTERVAL {_FRESH_SECONDS} SECOND"
        "), 0)"
    )


def inline_scope_guard_sql(
    side: LogicalSide,
    predicate: str,
    alias: str = "",
    *,
    project_sql: str,
    compiled: bool = False,
) -> str:
    """``predicate`` (the dev SQL) for a scope the gate found without items,
    failing a row that is compacted all the same instead of matching its
    preview. Row-local and added arithmetically, like the logical predicate's
    own markers.

    ClickHouse can evaluate the markers on rows the statement's other
    conditions exclude (a WHERE condition moved to PREWHERE runs over whole
    granules, other projects' rows included), so each marker also requires
    ``project_sql``, the statement's project scope over the rows ``alias``
    names: a compacted row of another project never fails the statement.

    The markers follow ``trajectory_hydration``: a row with a v2 template
    written within ``FRESH_MISSING_WINDOW`` (its items can still be on their
    way to this replica) fails with ``LOGICAL_CONTENT_NOT_YET_VISIBLE``,
    which is retried; any other compacted row (items gone, an unreadable or
    non-v2 envelope) with ``LOGICAL_CONTENT_UNAVAILABLE``, which is not. The
    rows ``alias`` names must carry the span's ``created_at``.

    ``predicate`` is a constant registered with ``predicate_fragment``, or,
    with ``compiled=True``, one a filter builder compiled per request, which
    must keep the fragment shape (``_predicate_shape_ok``). Either way it is
    spliced inside its own parentheses, so an OR in it stays in it."""
    if not project_sql or project_sql.strip() in {"1 = 1", "1=1", "1"}:
        raise TrajectoryHydrationUnavailable("logical_content_unscoped")
    _check_side(side)
    _check_project_sql(project_sql)
    if compiled:
        if not _predicate_shape_ok(predicate):
            raise ValueError(
                "a compiled guard predicate keeps balanced parentheses, no "
                "quote, ';', '#', '$', line break, '--' or '/*', and no '%' "
                "outside a %(name)s parameter"
            )
    elif type(predicate) is not str or predicate not in _PREDICATE_FRAGMENTS:
        raise ValueError(
            "a constant guard predicate must be registered with predicate_fragment"
        )
    compacted = f"(({project_sql}) AND NOT {side_is_inline_sql(side, alias)})"
    lagging = _compacted_row_may_be_lagging_sql(side, alias)
    return (
        f"((({predicate})"
        f" + throwIf({compacted} AND {lagging}, '{LOGICAL_CONTENT_NOT_YET_VISIBLE}')"
        f" + throwIf({compacted} AND NOT {lagging}, '{LOGICAL_CONTENT_UNAVAILABLE}'))"
        " != 0)"
    )


def inline_scope_guard_text_sql(side: LogicalSide, alias: str = "") -> str:
    """The side's stored column (the dev SQL's value) for a scope the gate
    found without items, failing a row that is compacted all the same instead
    of returning its preview.

    The value form of ``inline_scope_guard_sql``, for readers that select or
    aggregate the text itself (session first/last messages), with the same
    markers: a row with a v2 template written within ``FRESH_MISSING_WINDOW``
    fails with ``LOGICAL_CONTENT_NOT_YET_VISIBLE``, which is retried; any
    other compacted row with ``LOGICAL_CONTENT_UNAVAILABLE``, which is not.
    Row-local: only a row whose value the statement computes can fail it.
    The rows ``alias`` names must carry the span's ``created_at``."""
    a = _q(alias)
    compacted = f"(NOT {side_is_inline_sql(side, alias)})"
    lagging = _compacted_row_may_be_lagging_sql(side, alias)
    return (
        f"if((throwIf({compacted} AND {lagging}, '{LOGICAL_CONTENT_NOT_YET_VISIBLE}')"
        f" + throwIf({compacted} AND NOT {lagging}, '{LOGICAL_CONTENT_UNAVAILABLE}'))"
        f" = 0, {a}{side.column}, '')"
    )


def logical_extra_keys_sql(alias: str = "") -> str:
    """The ``attributes_extra`` keys an inline row would have had.

    Only on items_v1 rows: the four sentinel keys are dropped and the keys
    they name are added (when the named key is not already present). Every
    other row's keys are returned exactly as stored, a customer key that
    merely shares a sentinel's name included.
    """
    a = _q(alias)
    sentinels = ", ".join(f"'{k}'" for k in SENTINEL_KEYS)
    stored = f"JSONExtractKeys({a}attributes_extra)"
    named = (
        f"arrayFilter(lc_k -> lc_k != '' AND NOT has({stored}, lc_k), "
        f"arrayDistinct(["
        f"JSONExtractString({a}attributes_extra, '{SENTINEL_PROMOTED_INPUT_KEY}'), "
        f"JSONExtractString({a}attributes_extra, '{SENTINEL_PROMOTED_OUTPUT_KEY}')]))"
    )
    return (
        f"if({a}payload_encoding = '{ENCODING_ITEMS_V1}', "
        f"arrayConcat(arrayFilter(lc_k -> NOT has([{sentinels}], lc_k), {stored}), "
        f"{named}), {stored})"
    )


def is_promoted_or_sentinel_key(key: Any) -> bool:
    return isinstance(key, str) and (key in PROMOTED_KEYS or key in SENTINEL_KEYS)


def refuse_promoted_attribute_sql(
    keys: Any,
    *,
    surface: str,
    state: TrajectoryReadState | None = None,
    project_ids: Any = None,
) -> None:
    """Refuse an ``attributes_extra`` value read of a promoted or sentinel
    key while the store is readable and the scope can hold compacted rows.

    On items_v1 rows the promoted key's value lives in the side's items and
    the sentinels are not customer data; an SQL reader of the raw JSON value
    would miss the first and expose the second. Raises
    ``TrajectoryHydrationUnavailable`` (503) instead of answering from the
    stored JSON. NOT_READY never refuses; other keys never refuse; a scope
    named by ``project_ids`` that has no compacted row keeps the dev SQL
    (``scope_has_compacted_content``). Without ``project_ids`` the scope is
    treated as compacted.
    """
    if isinstance(keys, str) or keys is None:
        keys = (keys,)
    named = [k for k in keys if is_promoted_or_sentinel_key(k)]
    if not named:
        return
    current = trajectory_read_state() if state is None else state
    if current is TrajectoryReadState.NOT_READY:
        return
    if project_ids is not None and not scope_has_compacted_content(
        project_ids, state=current
    ):
        return
    raise TrajectoryHydrationUnavailable(f"logical_attribute_unsupported:{surface}")


# ClickHouse FUNCTION_THROW_IF_VALUE_IS_NON_ZERO: the only error a marker can
# come from. Other errors (UNKNOWN_IDENTIFIER and the like) may print the
# statement, and with it both marker literals, but are not markers.
THROW_IF_ERROR_CODE = 395
# A thrown marker is printed bare; the statement and the failing expression
# print it as a quoted literal ('TRAJECTORY_...').
_MARKER_RE = re.compile(
    r"(?<![\w'])("
    + "|".join(re.escape(m) for m in LOGICAL_CONTENT_ERROR_CODES)
    + r")(?![\w'])"
)
_ERROR_CODE_RE = re.compile(r"\bCode:\s*(\d+)")


def logical_content_error(exc: BaseException) -> TrajectoryHydrationUnavailable | None:
    """The typed failure for a statement a logical-content marker failed.

    Only a ``throwIf`` error (code 395) qualifies; the marker is the first
    bare occurrence in the message, never a quoted literal of the SQL."""
    text = str(exc)
    code = getattr(exc, "code", None)
    if not isinstance(code, int):
        found = _ERROR_CODE_RE.search(text)
        code = int(found.group(1)) if found else None
    if code != THROW_IF_ERROR_CODE:
        return None
    marker = _MARKER_RE.search(text)
    if marker is None:
        return None
    return TrajectoryHydrationUnavailable(LOGICAL_CONTENT_ERROR_CODES[marker.group(1)])


def _scope_from_params(params: Any) -> str:
    if not isinstance(params, dict):
        return ""
    for name in ("project_id", "project_ids", "evidence_project_id"):
        value = params.get(name)
        if value:
            ids = scope_project_ids(value)
            return ",".join(sorted(ids)) if ids else ""
    return ""


def report_logical_content_failure(
    typed: TrajectoryHydrationUnavailable, params: Any, *, surface: str
) -> None:
    """Log and report (rate-limited Sentry, as the Python hydrator does) a
    statement a marker failed, with the project scope it ran in. The marker
    cannot carry the span (``throwIf`` takes a constant message); the scope
    and code are what an operator starts from."""
    scope = _scope_from_params(params)
    logger.warning(
        "trajectory_logical_content_failed code=%s surface=%s project_scope=%s",
        typed.code,
        surface,
        scope,
    )
    trajectory_hydration._report_content_unavailable(
        typed.code, surface=surface, project_id=scope, span_id="", side=""
    )


__all__ = [
    "CONTENT_SIDES",
    "INPUT_SIDE",
    "LENGTH_SIDES",
    "LOGICAL_CONTENT_NOT_YET_VISIBLE",
    "LOGICAL_CONTENT_UNAVAILABLE",
    "COMPACTED_SCOPE_POSITIVE_TTL_S",
    "LogicalSide",
    "OUTPUT_SIDE",
    "PROMOTED_INPUT_KEYS",
    "PROMOTED_KEYS",
    "PROMOTED_OUTPUT_KEYS",
    "SENTINEL_KEYS",
    "THROW_IF_ERROR_CODE",
    "builder_project_ids",
    "is_promoted_or_sentinel_key",
    "logical_content_error",
    "logical_content_relation_sql",
    "logical_extra_keys_sql",
    "logical_length_sql",
    "logical_lengths_readable",
    "logical_text_join_sql",
    "inline_scope_guard_sql",
    "inline_scope_guard_text_sql",
    "logical_text_predicate",
    "pinned_compacted_scope",
    "predicate_fragment",
    "refuse_promoted_attribute_sql",
    "report_logical_content_failure",
    "require_logical_reads",
    "require_logical_reads_for",
    "reset_compacted_scope_cache",
    "scope_fragment",
    "scope_has_compacted_content",
    "scope_project_ids",
    "side_is_inline_sql",
    "side_key_sql",
]
