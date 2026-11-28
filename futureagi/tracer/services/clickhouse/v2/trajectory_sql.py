"""SQL over the logical (dedup-off) content of items_v1 spans.

``trajectory_hydration`` rebuilds a compacted side in Python after a read.
SQL that filters, measures or reads attributes cannot wait for that: a
filter on ``input`` must match what the inline row would have held, or the
counts and pages it drives are wrong. This module emits that SQL. It is
used only in the READY read state; NOT_READY callers keep the dev SQL
byte for byte and KILLED callers refuse (``require_logical_reads``).

Logical content
    ``logical_text_predicate`` turns one row predicate over ``input`` or
    ``output`` into a predicate over the logical text. An inline side (any
    row whose ``payload_encoding`` is not ``items_v1``, or whose readable v2
    envelope has no template for the side) keeps the predicate on the
    column. A compacted side is matched by its own pointer data: its key is
    ``(project_id, x)``, where ``x`` is the side's checksum, and
    ``logical_content_relation_sql`` rebuilds the text of every compacted
    side in the project once and keeps only the keys whose text satisfies
    the predicate. The key does not depend on the span id or ``_version``,
    so every physical version and every enclosing relation (raw rows,
    latest-state collapses, trace-membership scans) matches the same way.

    The relation mirrors ``trajectory_hydration`` exactly: v2 envelopes only,
    ``len(g) == len(r) + 1``, slot counts equal to the hash arrays, ``s``
    only with ``sh``, ``p:`` refs in the ``__project__`` scope, refreshed
    item copies collapsed per ``(project, scope, hash)`` with
    ``argMax(content, persisted_at)`` (never a raw join, which would repeat
    an unmerged copy), and the rebuilt text checked against ``x`` and
    ``il``. A key whose text cannot be rebuilt fails the whole statement
    with a marker (``throwIf``), never an empty or partial match: a span
    written in the last ``FRESH_MISSING_WINDOW`` raises
    ``LOGICAL_CONTENT_NOT_YET_VISIBLE`` (replica lag, retry), an older one
    ``LOGICAL_CONTENT_UNAVAILABLE`` (the content is gone).
    ``logical_content_error`` maps either marker to
    ``TrajectoryHydrationUnavailable``, which the views answer with 503.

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
    while READY (``refuse_promoted_attribute_sql``): its exact JSON text
    depends on the collector's encoder and cannot be rebuilt in SQL.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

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


def require_logical_reads(state: TrajectoryReadState | None = None) -> bool:
    """Whether SQL over content must use the logical helpers.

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


def logical_lengths_readable(state: TrajectoryReadState | None = None) -> bool:
    """Whether length SQL must read the envelope's ``il``: READY and KILLED
    (the pointer columns exist and the length needs no item)."""
    state = trajectory_read_state() if state is None else state
    return state.projects_pointers


def _q(alias: str) -> str:
    return f"{alias}." if alias else ""


def side_is_inline_sql(side: LogicalSide, alias: str = "") -> str:
    """True when the row's ``side`` column holds the full content.

    ``trajectory_hydration`` treats a side as inline when the row is not
    items_v1, or when its envelope is a readable v2 object without a
    template for the side. Every other items_v1 row (unreadable envelope,
    other version, a template of any shape) is compacted, and its content
    comes from the relation (where an unusable template fails closed).
    """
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
    a = _q(alias)
    return (
        f"({a}project_id, "
        f"JSONExtractString({a}payload_envelope, '{side.envelope_key}', 'x'))"
    )


def logical_length_sql(side: LogicalSide, alias: str = "") -> str:
    """The side's logical length in code points (``lengthUTF8`` of the
    original). A compacted side without ``il`` fails the statement."""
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


def _compacted_envelopes_sql(side: LogicalSide, *, project_sql: str, table: str) -> str:
    """Every distinct compacted template of ``side`` in scope, once."""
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
            PREWHERE {project_sql}
            WHERE is_deleted = 0
              AND payload_encoding = '{ENCODING_ITEMS_V1}'
              AND NOT {side_is_inline_sql(side)}
            GROUP BY lc_project_id, lc_scope, lc_hashes, lc_tools, lc_gaps,
                     lc_slots, lc_sh, lc_key, lc_il, lc_v2"""


def _slot_rows_sql(side: LogicalSide, *, project_sql: str, table: str) -> str:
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
            FROM ({_compacted_envelopes_sql(side, project_sql=project_sql, table=table)}
            )
        )
        LEFT ARRAY JOIN arrayEnumerate(lc_refs) AS lc_pos, lc_refs AS lc_ref"""


def logical_content_relation_sql(
    side: LogicalSide,
    *,
    project_sql: str,
    table: str = "spans",
    items_table: str = "trajectory_items",
) -> str:
    """``(lc_project_id, lc_key, lc_status, lc_text)`` for every compacted
    ``side`` key in scope.

    ``lc_status`` is 0 when some template with that key rebuilds into text
    whose checksum and length match the envelope, 1 when none does and one
    of them was written within ``FRESH_MISSING_WINDOW``, else 2. ``lc_text``
    is the rebuilt text (empty unless ``lc_status`` is 0).

    ``project_sql`` must restrict ``project_id`` on its own (it is applied to
    both ``spans`` and ``trajectory_items``) and must admit every project
    the enclosing relation can hold.
    """
    slots = _slot_rows_sql(side, project_sql=project_sql, table=table)
    return f"""
    SELECT
        lc_project_id,
        lc_key,
        multiIf(max(lc_complete) = 1, 0, max(lc_fresh) = 1, 1, 2) AS lc_status,
        anyIf(lc_rebuilt, lc_complete = 1) AS lc_text
    FROM (
        SELECT
            lc_project_id, lc_key, lc_fresh, lc_rebuilt,
            toUInt8(lc_valid = 1
                AND lc_missing = 0
                AND lengthUTF8(lc_rebuilt) = lc_il
                AND lower(hex(substring(SHA256(lc_rebuilt), 1, 16))) = lc_key)
                AS lc_complete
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
                PREWHERE {project_sql}
                WHERE (project_id, scope_id, toString(item_hash)) IN (
                    SELECT lc_project_id, lc_item_scope, lc_item_hash
                    FROM ({slots}
                    )
                    WHERE lc_pos > 0 AND lc_item_hash != ''
                )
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
) -> str | None:
    """One row predicate over the side's logical text.

    ``compile_predicate(expression)`` returns the predicate for one text
    expression; it is called for the inline column and for the relation's
    rebuilt text, so both sides of the ``if`` apply the identical operation
    (one SQL predicate per row: counts and pages stay exact). The statement
    fails with a marker when any compacted key in scope cannot be rebuilt.
    """
    if not project_sql or project_sql.strip() in {"1 = 1", "1=1", "1"}:
        # Without a project bound the relation would rebuild every tenant.
        raise TrajectoryHydrationUnavailable("logical_content_unscoped")
    inline_predicate = compile_predicate(f"{_q(alias)}{side.column}")
    if inline_predicate is None:
        return None
    logical_predicate = compile_predicate("lc_text")
    if logical_predicate is None:
        return None
    relation = logical_content_relation_sql(side, project_sql=project_sql, table=table)
    return (
        f"if({side_is_inline_sql(side, alias)}, ({inline_predicate}), "
        f"{side_key_sql(side, alias)} IN ("
        f"SELECT lc_project_id, lc_key FROM ({relation}\n    ) "
        f"WHERE throwIf(lc_status = 1, '{LOGICAL_CONTENT_NOT_YET_VISIBLE}') "
        f"+ throwIf(lc_status = 2, '{LOGICAL_CONTENT_UNAVAILABLE}') = 0 "
        f"AND ({logical_predicate})))"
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
    keys: Any, *, surface: str, state: TrajectoryReadState | None = None
) -> None:
    """Refuse an ``attributes_extra`` value read of a promoted or sentinel
    key while the store is readable.

    On items_v1 rows the promoted key's value lives in the side's items and
    the sentinels are not customer data; an SQL reader of the raw JSON value
    would miss the first and expose the second. Raises
    ``TrajectoryHydrationUnavailable`` (503) instead of answering from the
    stored JSON. NOT_READY never refuses; other keys never refuse.
    """
    if isinstance(keys, str) or keys is None:
        keys = (keys,)
    named = [k for k in keys if is_promoted_or_sentinel_key(k)]
    if not named:
        return
    current = trajectory_read_state() if state is None else state
    if current is TrajectoryReadState.NOT_READY:
        return
    raise TrajectoryHydrationUnavailable(f"logical_attribute_unsupported:{surface}")


def logical_content_error(exc: BaseException) -> TrajectoryHydrationUnavailable | None:
    """The typed failure for a statement a logical-content marker failed."""
    text = str(exc)
    for marker, code in LOGICAL_CONTENT_ERROR_CODES.items():
        if marker in text:
            return TrajectoryHydrationUnavailable(code)
    return None


__all__ = [
    "CONTENT_SIDES",
    "INPUT_SIDE",
    "LENGTH_SIDES",
    "LOGICAL_CONTENT_NOT_YET_VISIBLE",
    "LOGICAL_CONTENT_UNAVAILABLE",
    "LogicalSide",
    "OUTPUT_SIDE",
    "PROMOTED_INPUT_KEYS",
    "PROMOTED_KEYS",
    "PROMOTED_OUTPUT_KEYS",
    "SENTINEL_KEYS",
    "is_promoted_or_sentinel_key",
    "logical_content_error",
    "logical_content_relation_sql",
    "logical_extra_keys_sql",
    "logical_length_sql",
    "logical_lengths_readable",
    "logical_text_predicate",
    "refuse_promoted_attribute_sql",
    "require_logical_reads",
    "side_is_inline_sql",
    "side_key_sql",
]
