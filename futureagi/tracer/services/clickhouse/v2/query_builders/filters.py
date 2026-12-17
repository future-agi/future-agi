"""
v2 ClickHouse filter compiler — targets the new CH 25.3 `spans` schema.

Strategy: SUBCLASS the legacy `ClickHouseFilterBuilder` so we inherit all
~1500 lines of frontend-filter-JSON parsing logic AND the shared canonical
filter contract (the operator/type/column-id rules pulled from
`api_contracts/filter_contract.json`). Then rewrite the COLUMN REFERENCES in
the compiled SQL output.

Why this works:
  - Filter operator/type/value contract is identical between v1 and v2. The
    only thing that changes is which CH column the SQL references.
  - Legacy column identifiers (`_peerdb_is_deleted`, `span_attr_str`, etc.)
    are unique tokens; word-boundary substitution is safe.
  - Typed-JSON access syntax (`attributes_extra.path.:Type`) replaces
    `JSONExtractString(span_attributes_raw, 'path')`; a few targeted regex
    rewrites cover the JSONExtract* calls v1 emits.

Why not refactor v1 to use overridable constants:
  - 41 column references across 1657 lines. Touching each line is high-risk
    on a hot dashboard path. The post-rewrite approach keeps v1 unchanged
    and isolates v2 risk to the rewrite + the parity-shadow harness.

Risk mitigations:
  - The parity-shadow harness (tracer/services/clickhouse/v2/shadow.py) runs
    v1 and v2 in parallel and logs diffs. Any v1 emission pattern the
    rewriter doesn't anticipate surfaces as a shadow diff long before any
    query type is flipped to v2-primary.
  - Tests in `tracer/tests/test_ch25_filter_compiler.py` cover every
    column-rewrite case + every JSONExtract* pattern v1 currently emits.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from tracer.services.clickhouse.query_builders.filters import (
    ClickHouseFilterBuilder,
    _coerce_strict_bool,
)
from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
    _legacy_ascii_lower_bloom_predicate,
)
from tracer.services.clickhouse.v2.query_builders import columns as cols
from tracer.services.clickhouse.v2.saved_tags_flag import saved_tags_joinable
from tracer.services.clickhouse.v2.saved_tags_overlay import saved_tags_select_sql
from tracer.services.clickhouse.v2.saved_tags_writer import ENTITY_TRACE

# ─── Environment and release ─────────────────────────────────────────────────
# What the 039 DEFAULT expressions compute from the span and resource OTEL
# attributes (the first non-blank value wins, trimmed, span keys first). 039
# spells each resource read getSubcolumn(resource_attrs, 'key.:`Type`') so an
# INSERT that omits resource_attrs still works; reads use the equivalent
# resource_attrs.`key`.:Type subcolumn. Otherwise they must stay token-identical
# to 039 (test_observe_filter_fixes pins this).
ENVIRONMENT_FROM_ATTRS_SQL = (
    "multiIf("
    "mapContains(attrs_string, 'langfuse.environment') AND (trimBoth(attrs_string['langfuse.environment']) != ''), trimBoth(attrs_string['langfuse.environment']), "
    "mapContains(attrs_string, 'deployment.environment.name') AND (trimBoth(attrs_string['deployment.environment.name']) != ''), trimBoth(attrs_string['deployment.environment.name']), "
    "mapContains(attrs_string, 'deployment.environment') AND (trimBoth(attrs_string['deployment.environment']) != ''), trimBoth(attrs_string['deployment.environment']), "
    "mapContains(attrs_string, 'environment') AND (trimBoth(attrs_string['environment']) != ''), trimBoth(attrs_string['environment']), "
    "trimBoth(ifNull(resource_attrs.`langfuse.environment`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`langfuse.environment`.:String, '')), "
    "ifNull(toString(resource_attrs.`langfuse.environment`.:Date), '') != '', ifNull(toString(resource_attrs.`langfuse.environment`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.`deployment.environment.name`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`deployment.environment.name`.:String, '')), "
    "ifNull(toString(resource_attrs.`deployment.environment.name`.:Date), '') != '', ifNull(toString(resource_attrs.`deployment.environment.name`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.`deployment.environment`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`deployment.environment`.:String, '')), "
    "ifNull(toString(resource_attrs.`deployment.environment`.:Date), '') != '', ifNull(toString(resource_attrs.`deployment.environment`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.environment.:String, '')) != '', trimBoth(ifNull(resource_attrs.environment.:String, '')), "
    "ifNull(toString(resource_attrs.environment.:Date), '') != '', ifNull(toString(resource_attrs.environment.:Date), ''), "
    "'default')"
)
RELEASE_FROM_ATTRS_SQL = (
    "multiIf("
    "mapContains(attrs_string, 'langfuse.release') AND (trimBoth(attrs_string['langfuse.release']) != ''), trimBoth(attrs_string['langfuse.release']), "
    "mapContains(attrs_string, 'release') AND (trimBoth(attrs_string['release']) != ''), trimBoth(attrs_string['release']), "
    "mapContains(attrs_string, 'service.version') AND (trimBoth(attrs_string['service.version']) != ''), trimBoth(attrs_string['service.version']), "
    "trimBoth(ifNull(resource_attrs.`langfuse.release`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`langfuse.release`.:String, '')), "
    "ifNull(toString(resource_attrs.`langfuse.release`.:Date), '') != '', ifNull(toString(resource_attrs.`langfuse.release`.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.release.:String, '')) != '', trimBoth(ifNull(resource_attrs.release.:String, '')), "
    "ifNull(toString(resource_attrs.release.:Date), '') != '', ifNull(toString(resource_attrs.release.:Date), ''), "
    "trimBoth(ifNull(resource_attrs.`service.version`.:String, '')) != '', trimBoth(ifNull(resource_attrs.`service.version`.:String, '')), "
    "ifNull(toString(resource_attrs.`service.version`.:Date), '') != '', ifNull(toString(resource_attrs.`service.version`.:Date), ''), "
    "'')"
)
# The read expressions. A row stored before 039 (or written by a pod or
# collector that still sent the 028 constants) holds 'default' / '' in the
# column even when its attributes name a value: parts merged under 028 keep
# the constant, and 039 changes only the DEFAULT. Those rows fall back to the
# attributes, so every reader sees the same value 039 computes for new rows.
ENVIRONMENT_READ_SQL = (
    "if(environment NOT IN ('', 'default'), toString(environment), "
    f"{ENVIRONMENT_FROM_ATTRS_SQL})"
)
RELEASE_READ_SQL = f"if(release != '', toString(release), {RELEASE_FROM_ATTRS_SQL})"

# ─── Simple column-name renames ───────────────────────────────────────────────
# These are tokens; word-boundary regex substitutes them safely.
_COL_RENAMES: dict[str, str] = {
    "_peerdb_is_deleted": cols.IS_DELETED,
    "_peerdb_version": cols.VERSION,
    "span_attr_str": cols.ATTRS_STRING,
    "span_attr_num": cols.ATTRS_NUMBER,
    "span_attr_bool": cols.ATTRS_BOOL,
}

# Pre-compile a single regex that matches any legacy column name as a whole word.
_COL_RENAME_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _COL_RENAMES.keys()) + r")\b"
)


# Legacy CDC dict names → v2 CH-native dicts (same key/attrs, so a token rename).
# Sourced from the now-renamed v2 curated dimension tables (end_users RMT,
# trace_sessions RMT) instead of the legacy CDC landing tables.
_DICT_RENAMES: dict[str, str] = {
    "enduser_dict": "end_users_dict",
    "trace_session_dict": "trace_sessions_dict",
}
_DICT_RENAME_RE = re.compile(
    r"\b(" + "|".join(re.escape(k) for k in _DICT_RENAMES.keys()) + r")\b"
)


_EVAL_LEGACY_COLUMN_MARKERS = {
    "raw_eval_logger._peerdb_is_deleted": (
        "raw_eval_logger.__eval_legacy_cdc_deleted__"
    ),
    "raw_eval_logger._peerdb_version": "raw_eval_logger.__eval_legacy_version__",
    "eval_scan._peerdb_is_deleted": "eval_scan.__eval_legacy_cdc_deleted__",
    "eval_scan._peerdb_version": "eval_scan.__eval_legacy_version__",
    "latest_eval._peerdb_is_deleted": "latest_eval.__eval_legacy_cdc_deleted__",
    "latest_eval._peerdb_version": "latest_eval.__eval_legacy_version__",
    "physical_eval._peerdb_is_deleted": "physical_eval.__eval_legacy_cdc_deleted__",
    "physical_eval._peerdb_version": "physical_eval.__eval_legacy_version__",
    "candidate_eval._peerdb_is_deleted": "candidate_eval.__eval_legacy_cdc_deleted__",
    "candidate_eval._peerdb_version": "candidate_eval.__eval_legacy_version__",
}

# ``model_hub_score`` is not part of the spans migration and retains PeerDB's
# CDC columns on the CH25 connection. Filter fragments can mix migrated spans
# with one or more nested Score subqueries, so protect only aliases proven to
# originate from that physical table while the global span-column rewrite runs.
_SCORE_LEGACY_ALIAS_RE = re.compile(
    r"\bmodel_hub_score\s+(?:AS\s+)?(?P<alias>[A-Za-z_][A-Za-z0-9_]*)\b",
    re.IGNORECASE,
)


def _protect_score_legacy_columns(sql: str) -> tuple[str, tuple[str, ...]]:
    aliases = tuple(dict.fromkeys(_SCORE_LEGACY_ALIAS_RE.findall(sql)))
    for alias in aliases:
        sql = sql.replace(
            f"{alias}._peerdb_is_deleted",
            f"{alias}.__score_legacy_cdc_deleted__",
        ).replace(
            f"{alias}._peerdb_version",
            f"{alias}.__score_legacy_version__",
        )
    return sql, aliases


def _restore_score_legacy_columns(sql: str, aliases: tuple[str, ...]) -> str:
    for alias in aliases:
        sql = sql.replace(
            f"{alias}.__score_legacy_cdc_deleted__",
            f"{alias}._peerdb_is_deleted",
        ).replace(
            f"{alias}.__score_legacy_version__",
            f"{alias}._peerdb_version",
        )
    return sql


# ─── JSON-overflow access rewrites ────────────────────────────────────────────
# Schema 013 stores attributes_extra as String JSON. Preserve JSONExtract*/
# JSONHas and replace only the legacy first argument, including variadic paths.
_ATTRIBUTES_EXTRA_JSON_FUNCTION_PATTERN = re.compile(
    r"\b(?P<function>JSONExtract(?:String|Float|U?Int|Bool|ArrayRaw|Raw)|JSONHas|JSONType)"
    r"(?P<open>\s*\(\s*)span_attributes_raw(?P<comma>\s*,)"
)

# Resource attributes and metadata remain typed JSON.
_JSON_EXTRACT_PATTERNS: list[tuple[re.Pattern, str, str]] = [
    (
        re.compile(
            r"JSONExtractString\(\s*resource_attributes_raw\s*,\s*'([^']+)'\s*\)"
        ),
        cols.RESOURCE_ATTRS,
        "String",
    ),
    (
        re.compile(r"JSONExtractString\(\s*metadata_map\s*,\s*'([^']+)'\s*\)"),
        cols.METADATA_JSON,
        "String",
    ),
]

# `JSONHas(span_attributes_raw, 'path')` → `(attributes_extra.path.:String IS NOT NULL)`
_JSON_HAS_PATTERN = re.compile(
    r"JSONHas\(\s*(resource_attributes_raw|metadata_map)\s*,\s*'([^']+)'\s*\)"
)
_JSON_HAS_TARGET = {
    "resource_attributes_raw": (cols.RESOURCE_ATTRS, "String"),
    "metadata_map": (cols.METADATA_JSON, "String"),
}

# Map from legacy bare JSON columns to v2 columns. attributes_extra is already
# String JSON; resource_attrs and metadata remain typed JSON and are stringified
# only when callers require the legacy textual row shape.
_BARE_JSON_REWRITES = {
    "span_attributes_raw": cols.ATTRIBUTES_EXTRA,
    "metadata_map": cols.METADATA_JSON,
    "resource_attributes_raw": cols.RESOURCE_ATTRS,
}
_STRING_JSON_LEGACY_COLUMNS = frozenset({"span_attributes_raw"})

# Latest-state content hydration wraps the legacy JSON string in a one-element
# tuple so nullable values survive ``argMax``.  Treat that aggregate as one SQL
# expression before the generic bare-column pass; otherwise the latter would
# inject ``AS span_attributes_raw`` *inside* ``tuple(...)`` and emit invalid
# CH25 SQL (``tuple(attributes_extra AS span_attributes_raw)``).
_ARGMAX_TUPLE_SPAN_ATTRIBUTES_PATTERN = re.compile(
    r"argMax\(\s*tuple\(\s*span_attributes_raw\s*\)\s*,\s*"
    r"(?P<version>_peerdb_version)\s*\)\.1"
)


def _json_text_expression(legacy_col: str, v2_col: str) -> str:
    if legacy_col in _STRING_JSON_LEGACY_COLUMNS:
        return v2_col
    return f"toJSONString({v2_col})"


# WHERE emptiness checks v1 emits: `<legacy_col> != '{}'`, `!= ''`, `= '{}'`, `= ''`.
# Pattern allows single or doubled `{}` (the `{{}}` form appears when the SQL
# was built via `f.format(...)` — the double-brace escapes inside an f-string).
_WHERE_EMPTY_PATTERN = re.compile(
    r"\b(span_attributes_raw|resource_attributes_raw|metadata_map)\b"
    r"\s*(!=|=)\s*'(\{?\}?|\{\{?\}?\}?)'"
)

# Bare SELECT-list / projection reference. The negative lookahead skips matches
# that are immediately followed by `[` (Map subscript — but the legacy Map
# columns are span_attr_*, never these) or `(` (function call — already
# consumed by the JSONExtract patterns above), and negative lookbehind skips
# matches inside identifiers (preceded by alphanumeric or underscore).
_BARE_REF_PATTERN = re.compile(
    r"(?<![A-Za-z0-9_'])"
    r"\b(span_attributes_raw|resource_attributes_raw|metadata_map)\b"
    r"(?![\[\(A-Za-z0-9_])"
)


# ─── v2 attribute-type meta (same shape as v1 module-level constant, retargeted) ─
_SPAN_ATTR_TYPE_META_V2: dict[str, tuple[str, Callable[[Any], Any]]] = {
    "text": (cols.ATTRS_STRING, lambda v: v if isinstance(v, str) else str(v)),
    "number": (cols.ATTRS_NUMBER, lambda v: float(v)),
    "boolean": (cols.ATTRS_BOOL, _coerce_strict_bool),
}


_V2_REQUIRED_SETTINGS = (
    # Correctness boundary for ReplacingMergeTree reads.  A skip index on a
    # column outside the sorting key may hide the newest physical version from
    # FINAL, allowing an older version to survive the merge.  List, graph, and
    # eval-filter builders accept arbitrary mutable Map/JSON/custom-attribute
    # predicates (and can include FINAL reads of dimension/score tables), so a
    # blanket opt-in is not sound.  Pin the safe ClickHouse default explicitly;
    # this also makes ordinary application reads match the server-enforced
    # read-only A/B profile, which locks this setting to zero.
    #
    # Narrow point reads over stable identity keys opt in separately in
    # ``v2.span_reader._FINAL_SKIP_INDEX_SETTINGS``.  Those queries deliberately
    # omit mutable ``is_deleted``/attribute predicates, preserving their bloom-
    # index speedup without weakening the general query-builder contract.
    "use_skip_indexes_if_final = 0",
    # Encourage projection auto-routing for dashboard aggregates. Falls
    # through to base-table read if no projection matches — zero risk.
    "optimize_use_projections = 1",
)


def _append_v2_settings(sql: str, *, aggregation_in_order: bool = True) -> str:
    """Append the v2-required settings to a SQL string.

    Idempotent: if the SQL already ends with a SETTINGS clause, merge the
    v2 settings into it (don't double-apply). If not, append a fresh one.

    Handles trailing FORMAT clause: SETTINGS must come BEFORE FORMAT.
    Ordered aggregation remains the default; individual helpers may opt out,
    either through ``aggregation_in_order`` or by stating
    ``optimize_aggregation_in_order`` in the statement's own SETTINGS clause,
    which this boundary then leaves alone.
    """
    sql_stripped = sql.rstrip().rstrip(";").rstrip()
    # Check for an existing SETTINGS clause (case-insensitive, at end before
    # any FORMAT clause). Use a simple heuristic — the v1 builders rarely
    # emit SETTINGS, so the common case is "no existing clause."
    import re as _re

    # Pull out a trailing FORMAT clause so we can re-attach it after SETTINGS.
    fmt_match = _re.search(r"\s+FORMAT\s+\w+\s*$", sql_stripped, _re.IGNORECASE)
    if fmt_match:
        format_clause = fmt_match.group(0)
        sql_stripped = sql_stripped[: fmt_match.start()].rstrip()
    else:
        format_clause = ""

    required_settings = (
        *_V2_REQUIRED_SETTINGS,
        f"optimize_aggregation_in_order = {int(aggregation_in_order)}",
    )
    existing = _re.search(r"\s+SETTINGS\s+", sql_stripped, _re.IGNORECASE)
    if existing:
        # Merge — append our settings to the existing clause (later wins on
        # duplicate keys, which is what we want for the required keys). The
        # aggregation strategy is a DEFAULT this boundary supplies, never a
        # veto: a statement that states ``optimize_aggregation_in_order``
        # itself has chosen its execution shape (the seeded Users acquisition
        # opts out of in-order reads as a whole), so that key is not repeated.
        if _re.search(
            r"\boptimize_aggregation_in_order\s*=", sql_stripped[existing.end() :]
        ):
            required_settings = _V2_REQUIRED_SETTINGS
        sql_stripped = sql_stripped + ", " + ", ".join(required_settings)
    else:
        sql_stripped = sql_stripped + "\nSETTINGS " + ", ".join(required_settings)

    return sql_stripped + format_clause


def rewrite_v1_sql_to_v2(sql: str) -> str:
    """Translate a v1-compiled SQL string to v2 column references.

    Public so tests can pin every rewrite case directly without going through
    the full filter compiler.

    Order matters:
      1. String JSON access keeps JSONExtract*/JSONHas and retargets its first
         argument to attributes_extra.
      2. Typed resource/metadata JSON access becomes typed path syntax.
      3. WHERE emptiness predicates — `WHERE legacy_col != '{}'` →
         length-based check on the JSON string representation.
      4. Bare SELECT-list refs — `SELECT … legacy_col …` →
         `SELECT … <json text> AS legacy_col …`. Preserves the
         downstream Python `row["legacy_col"]` shape (still a JSON string).
      5. Naked simple renames — `_peerdb_is_deleted` → `is_deleted`, etc.
         Word-boundary substitution; runs last.
      6. Append v2-required settings (use_skip_indexes_if_final etc).
    """
    # A legacy-named eval table can be authoritative while the surrounding
    # span SQL uses CH25. Preserve eval aliases' version/tombstone columns
    # through the global span-column rewrite. A v2 eval source never emits
    # these tokens, so this is a no-op for that table shape.
    sql, score_legacy_aliases = _protect_score_legacy_columns(sql)
    for source, marker in _EVAL_LEGACY_COLUMN_MARKERS.items():
        sql = sql.replace(source, marker)

    # 1. String JSON access. Replace only the first argument so nested paths
    # and escaped/unicode literals remain unchanged.
    sql = _ATTRIBUTES_EXTRA_JSON_FUNCTION_PATTERN.sub(
        lambda match: (
            f"{match.group('function')}{match.group('open')}"
            f"{cols.ATTRIBUTES_EXTRA}{match.group('comma')}"
        ),
        sql,
    )

    # 1b. Aggregate-level JSON projection. This must precede the bare-column
    # alias rewrite; the version token is intentionally left for step 5.
    sql = _ARGMAX_TUPLE_SPAN_ATTRIBUTES_PATTERN.sub(
        lambda match: (
            f"argMax(tuple({cols.ATTRIBUTES_EXTRA}), {match.group('version')}).1"
        ),
        sql,
    )

    # 2. Typed resource/metadata JSON path access.
    for pat, target_col, ch_type in _JSON_EXTRACT_PATTERNS:
        sql = pat.sub(
            lambda m, c=target_col, t=ch_type: cols.json_path(c, m.group(1), t),
            sql,
        )

    # 2. JSON has
    def _has_repl(m):
        col, ch_type = _JSON_HAS_TARGET[m.group(1)]
        return f"({cols.json_path(col, m.group(2), ch_type)} IS NOT NULL)"

    sql = _JSON_HAS_PATTERN.sub(_has_repl, sql)

    # 3. WHERE emptiness predicates
    def _empty_repl(m):
        legacy_col = m.group(1)
        op = m.group(2)
        literal = m.group(3)
        v2_col = _BARE_JSON_REWRITES[legacy_col]
        wrapped = _json_text_expression(legacy_col, v2_col)
        # `'{}'` or `'{{}}'` mean "empty object literal" → 2 chars (or 4 if
        # the double-brace was a Python format-string escape, which CH never
        # sees — by the time SQL reaches us, the braces are concrete).
        is_empty_obj = literal in ("{}", "{{}}", "{")
        if op == "!=" and is_empty_obj:
            return f"length({wrapped}) > 2"
        if op == "!=" and literal == "":
            return f"length({wrapped}) > 0"
        if op == "=" and is_empty_obj:
            return f"length({wrapped}) <= 2"
        if op == "=" and literal == "":
            return f"length({wrapped}) = 0"
        # Fall back — wrap with toJSONString and keep the literal compare
        return f"{wrapped} {op} '{literal}'"

    sql = _WHERE_EMPTY_PATTERN.sub(_empty_repl, sql)

    # 4. Bare SELECT-list refs preserve the caller's JSON-string row shape.
    def _bare_repl(m):
        legacy_col = m.group(1)
        v2_col = _BARE_JSON_REWRITES[legacy_col]
        return f"{_json_text_expression(legacy_col, v2_col)} AS {legacy_col}"

    sql = _BARE_REF_PATTERN.sub(_bare_repl, sql)

    # 5. Naked simple renames (must come last so we don't accidentally rewrite
    # inside the AS aliases we just produced).
    sql = _COL_RENAME_RE.sub(lambda m: _COL_RENAMES[m.group(1)], sql)
    # 5b. Legacy CDC dictionary names → v2 CH-native dictionary names.
    sql = _DICT_RENAME_RE.sub(lambda m: _DICT_RENAMES[m.group(1)], sql)
    for source, marker in _EVAL_LEGACY_COLUMN_MARKERS.items():
        sql = sql.replace(marker, source)
    sql = _restore_score_legacy_columns(sql, score_legacy_aliases)
    # NOTE: this function does NOT append the v2 SETTINGS clause. The settings
    # are appended at the BUILDER boundary (v2 `build()`/`build_count_query()` etc)
    # via `_append_v2_settings()` — see ClickHouseFilterBuilderV2.translate.
    # Keeping rewrite_v1_sql_to_v2 pure lets tests assert exact-string rewrites
    # without dragging SETTINGS into every expectation.
    return sql


def rewrite_and_apply_v2_settings(sql: str) -> str:
    """One-call helper for builder methods: pure rewrite + SETTINGS append."""
    return _append_v2_settings(rewrite_v1_sql_to_v2(sql))


class ClickHouseFilterBuilderV2(ClickHouseFilterBuilder):
    """Filter compiler for the new CH 25.3 spans schema.

    Drop-in replacement for the v1 builder:
      v1: from tracer.services.clickhouse.query_builders.filters import ClickHouseFilterBuilder
      v2: from tracer.services.clickhouse.v2.query_builders.filters import ClickHouseFilterBuilderV2

    Call sites swap one import line; everything else works.
    """

    # Expose the v2 attribute-type meta on the instance.
    SPAN_ATTR_TYPE_META = _SPAN_ATTR_TYPE_META_V2

    # End-user filter subquery reads the v2 `end_users` RMT (keyed by
    # end_user_id, soft-deleted via is_deleted) instead of the dropped legacy
    # `tracer_enduser` (id + _peerdb_is_deleted/deleted).
    _ENDUSER_DIM_TABLE = "end_users"
    _ENDUSER_DIM_ID_COL = "end_user_id"
    _ENDUSER_DIM_NOT_DELETED = "is_deleted = 0"

    _TRACE_TAGS_TABLE = "traces"
    _TRACE_TAGS_VERSION = "_version"
    _TRACE_TAGS_DELETED = "is_deleted"

    # Trajectory store (RD-7/RD-11): while the read state is READY a filter or
    # sort over a span's content or length reads the logical (dedup-off)
    # value; NOT_READY emits exactly the dev SQL; KILLED refuses. A project
    # scope without compacted rows keeps the dev SQL in every state
    # (``trajectory_sql.require_logical_reads_for``). Emptiness predicates
    # stay on the stored column (a compacted side keeps a non-empty preview
    # exactly when its content is non-empty).
    _CONTENT_EMPTINESS_OPS = frozenset({"is_null", "is_not_null"})
    # Session aggregates over a span's input. Their filters and sorts have no
    # logical rewrite yet, so they refuse while READY rather than compare a
    # preview.
    _SESSION_MESSAGE_COLUMNS = frozenset({"first_message", "last_message"})
    # The rewrite below replaces the v1 refusal of content comparisons.
    _TRAJECTORY_LOGICAL_CONTENT = True

    def _build_column_condition(
        self,
        column: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        from tracer.services.clickhouse.v2 import trajectory_sql

        base = super()._build_column_condition
        side = trajectory_sql.CONTENT_SIDES.get(column)
        length_side = trajectory_sql.LENGTH_SIDES.get(column)
        message = column in self._SESSION_MESSAGE_COLUMNS
        if (side is None and length_side is None and not message) or (
            (side is not None or message) and filter_op in self._CONTENT_EMPTINESS_OPS
        ):
            return base(column, filter_type, filter_op, filter_value)
        if length_side is not None:
            # The envelope carries the logical length, so lengths need no
            # item and stay exact under the kill switch too.
            if not trajectory_sql.logical_lengths_readable():
                return base(column, filter_type, filter_op, filter_value)
            return base(
                trajectory_sql.logical_length_sql(length_side),
                filter_type,
                filter_op,
                filter_value,
            )
        state = trajectory_sql.trajectory_read_state()
        if not trajectory_sql.require_logical_reads_for(self.project_ids, state):
            plain = base(column, filter_type, filter_op, filter_value)
            if (
                side is None
                or plain is None
                or state is trajectory_sql.TrajectoryReadState.NOT_READY
            ):
                return plain
            # The scope has no item: the stored column is the content, but a
            # compacted row the gate could not see fails rather than match.
            return trajectory_sql.inline_scope_guard_sql(side, plain)
        if message:
            from tracer.services.clickhouse.v2.trajectory_hydration import (
                TrajectoryHydrationUnavailable,
            )

            raise TrajectoryHydrationUnavailable("logical_session_message_unsupported")
        assert side is not None
        # The relation always reads the physical spans table: ``self.table``
        # can name a caller's candidate relation, which need not carry every
        # compacted row or the pointer columns.
        return trajectory_sql.logical_text_predicate(
            side,
            lambda expression: base(expression, filter_type, filter_op, filter_value),
            project_sql=self._project_scope_predicate(),
        )

    def _refuse_system_metric_content_filter(self, filter_op: str | None) -> None:
        """The input/output system-metric filter compares the stored column,
        which holds a preview on a compacted side, and has no logical rewrite
        yet: while the store is readable it refuses (503) in a scope that can
        hold compacted rows, like the session message aggregates. NOT_READY
        keeps the dev SQL. Emptiness predicates stay exact."""
        if filter_op in self._CONTENT_EMPTINESS_OPS:
            return
        from tracer.services.clickhouse.v2 import trajectory_sql

        state = trajectory_sql.trajectory_read_state()
        if state is trajectory_sql.TrajectoryReadState.NOT_READY:
            return
        if trajectory_sql.require_logical_reads_for(self.project_ids, state):
            from tracer.services.clickhouse.v2.trajectory_hydration import (
                TrajectoryHydrationUnavailable,
            )

            raise TrajectoryHydrationUnavailable(
                "logical_system_metric_content_unsupported"
            )

    # Environment and release read the stored column when it holds a value and
    # otherwise the OTEL attributes (ENVIRONMENT_READ_SQL / RELEASE_READ_SQL):
    # rows stored with the 028 constants keep matching after 039.
    @classmethod
    def _environment_expr(cls) -> str:
        return ENVIRONMENT_READ_SQL

    @classmethod
    def _release_expr(cls) -> str:
        return RELEASE_READ_SQL

    def _build_system_metric_condition(
        self,
        col_id: str,
        filter_type: str | None,
        filter_op: str | None,
        filter_value: Any,
    ) -> str | None:
        if col_id in ("input", "output"):
            self._refuse_system_metric_content_filter(filter_op)
        if col_id in ("environment", "release"):
            expr = (
                self._environment_expr()
                if col_id == "environment"
                else self._release_expr()
            )
            inner: str | None
            if filter_op == "is_null":
                inner = (
                    f"({expr} = '' OR {expr} = 'default')"
                    if col_id == "environment"
                    else f"({expr} = '')"
                )
            elif filter_op == "is_not_null":
                inner = (
                    f"({expr} != '' AND {expr} != 'default')"
                    if col_id == "environment"
                    else f"({expr} != '')"
                )
            else:
                inner = self._build_expr_condition(
                    expr,
                    filter_op,
                    filter_value,
                    case_insensitive=False,
                )
            if not inner:
                return None
            if self.query_mode == self.QUERY_MODE_SPAN:
                return inner
            project_pred = (
                "project_id IN %(project_ids)s"
                if self._org_scoped
                else "project_id = %(project_id)s"
            )
            candidate_filter = self._candidate_trace_filter()
            if self.span_version_scope:
                return self._version_scoped_latest_span_subquery(
                    project_pred,
                    candidate_filter,
                    inner,
                )
            return (
                f"trace_id IN ("
                f"SELECT trace_id FROM {self.table} "
                f"WHERE {project_pred} AND _peerdb_is_deleted = 0"
                f"{self._span_membership_date_filter()}"
                f" {candidate_filter} "
                f"AND {inner})"
            )
        return super()._build_system_metric_condition(
            col_id, filter_type, filter_op, filter_value
        )

    def _native_trace_tags_latest_sql(
        self, tags_alias: str = "latest_native_trace_tags"
    ) -> str:
        """Latest trace rows with saved tags taking the place of ingested tags.

        A trace with a live saved row is matched on its saved tags (an explicit
        empty list matches nothing), any other trace on its ingested tags. The
        saved read has the same project and candidate scope as the trace read,
        and a deleted trace stays deleted whatever was saved for it.

        With ``FI_SAVED_TAGS_ENABLED`` off, or while the ``saved_tags`` table
        does not exist, every trace is matched on its ingested tags.
        """

        if not saved_tags_joinable():
            return super()._native_trace_tags_latest_sql(tags_alias)
        # The shared predicate reads ``1 = 1`` for an empty scope; the saved
        # read must then match no row rather than every project's.
        saved_scope = self._project_scope_predicate() if self.project_ids else "0 = 1"
        saved_sql = saved_tags_select_sql(
            project_predicate=saved_scope,
            entity_type_sql=f"'{ENTITY_TRACE}'",
            entity_filter=self._candidate_trace_filter("entity_id"),
        )
        ingested_sql = super()._native_trace_tags_latest_sql(
            "ingested_native_trace_tags"
        )
        return f"""SELECT ing.project_id AS project_id,
                        ing.id AS id,
                        if(ifNull(sv.entity_id, '') != ''
                                AND ing.ingested_native_trace_tags.2 = 0,
                            tuple(ifNull(sv.latest_tags, '[]'), toUInt8(0)),
                            ing.ingested_native_trace_tags
                        ) AS {tags_alias}
                    FROM (
                        {ingested_sql}
                    ) AS ing
                    LEFT ANY JOIN (
                        {saved_sql}
                    ) AS sv
                      ON ing.project_id = sv.project_id
                     AND toString(ing.id) = sv.entity_id"""

    def _score_resolved_span_columns_sql(self) -> str:
        return "project_id, id, trace_id, start_time, observation_type, service_name"

    def _score_span_join_conditions_sql(self) -> tuple[str, str]:
        scored_join, root_join = super()._score_span_join_conditions_sql()
        if self.resolved_candidate_spans_table is None:
            return scored_join, root_join
        # Authorized project membership alone cannot correlate a Score with
        # its target when multiple projects reuse an external trace/span ID.
        # Span-backed Scores may omit trace_id (NULL/empty/NIL); a populated
        # trace_id is authoritative and must not attach to another trace.
        return (
            scored_join
            + " AND scored_sp.project_id = s.tracer_project_id"
            + " AND (ifNull(toString(s.trace_id), '') IN "
            "('', '00000000-0000-0000-0000-000000000000')"
            " OR scored_sp.trace_id = toString(s.trace_id))",
            root_join + " AND root_sp.project_id = s.tracer_project_id",
        )

    @staticmethod
    def _score_physical_span_key_sql(
        project: str,
        trace: str,
        span: str,
        start: str,
        observation: str,
        service: str,
    ) -> str:
        """CH25 replacement identity, not the mutable exact start timestamp."""
        return (
            f"tuple(toString({project}), toString({trace}), toString({span}), "
            f"toUnixTimestamp64Micro(toDateTime64(toStartOfHour({start}), 6, 'UTC')), "
            f"toString({observation}), toString({service}))"
        )

    def _score_resolved_span_entity_sql(
        self, score_trace_expr: str, score_span_expr: str
    ) -> str:
        # Both arms come from the caller's already-latest, live candidates.
        # Select every discriminator from the same joined arm. In particular,
        # a trace-only Score must retain root_sp's service/observation type.
        def selected(column: str) -> str:
            return (
                "if(ifNull(s.observation_span_id, '') != '', "
                f"scored_sp.{column}, root_sp.{column})"
            )

        return self._score_physical_span_key_sql(
            selected("project_id"),
            score_trace_expr,
            score_span_expr,
            selected("start_time"),
            selected("observation_type"),
            selected("service_name"),
        )

    def _score_entity_column(self) -> str:
        if self.resolved_candidate_spans_table is not None:
            return self._score_physical_span_key_sql(
                "project_id",
                "trace_id",
                "id",
                "start_time",
                "observation_type",
                "service_name",
            )
        # Unresolved candidate probes and trace-mode callers retain their
        # existing contract; the six-part key requires a resolved v2 relation.
        return super()._score_entity_column()

    def _score_membership_condition(
        self, extra_where: str = "", *, predicate: str = "", negate: bool = False
    ) -> str:
        if self.resolved_candidate_spans_table is None:
            return super()._score_membership_condition(
                extra_where, predicate=predicate, negate=negate
            )

        # Evaluate on the already-latest physical row, without Score/span joins.
        # Every Score arm must still be bounded by the finite resolved domain.
        score_trace = "ifNull(toString(s.trace_id), '')"
        score_span = "ifNull(toString(s.observation_span_id), '')"
        missing_trace = f"{score_trace} IN ('', '00000000-0000-0000-0000-000000000000')"

        def score_set(
            columns: str, arm: str, candidate_columns: str, *, root_only: bool = False
        ) -> str:
            # Reuse the candidate table/parameter restriction and project fence;
            # the resolved relation supplies project/root columns even when the
            # caller's narrower entity CTE contains only (trace_id, id).
            candidates = self._scoped_spans_subquery(
                select_cols=f"tuple(toString(project_id), {candidate_columns})",
                extra_where="ifNull(parent_span_id, '') = ''" if root_only else "",
            )
            score_key = f"tuple(toString(s.tracer_project_id), {columns})"
            return (
                f"SELECT {score_key} "
                "FROM model_hub_score AS s FINAL "
                f"WHERE {self._score_live_predicate('s')}"
                f"{self._score_project_filter('s')}{self._score_date_filter('s')} "
                f"{extra_where}{predicate} AND ({arm}) AND {score_key} IN {candidates}"
            )

        trace_scores = score_set(
            score_trace,
            f"{score_span} = '' AND {score_trace} != ''",
            "toString(trace_id)",
            root_only=True,
        )
        span_scores = score_set(
            score_span, f"{score_span} != '' AND {missing_trace}", "toString(id)"
        )
        trace_span_scores = score_set(
            f"{score_trace}, {score_span}",
            f"{score_span} != '' AND NOT ({missing_trace})",
            "toString(trace_id), toString(id)",
        )
        # Preserve the old positive relation's valid-ID domain *inside* M;
        # absence is NOT(M), not a new outer-row restriction. Root role belongs
        # to this physical row, never a sibling service/type with the same ID.
        membership = (
            "(ifNull(toString(id), '') != '' AND "
            "ifNull(toString(trace_id), '') != '' AND ("
            "(ifNull(parent_span_id, '') = '' AND "
            f"tuple(toString(project_id), toString(trace_id)) IN ({trace_scores})) "
            f"OR tuple(toString(project_id), toString(id)) IN ({span_scores}) "
            "OR tuple(toString(project_id), toString(trace_id), toString(id)) "
            f"IN ({trace_span_scores})))"
        )
        return f"NOT {membership}" if negate else membership

    def _score_label_completeness_condition(
        self, label_ids: list[str], *, negate: bool = False
    ) -> str:
        if self.resolved_candidate_spans_table is None:
            return super()._score_label_completeness_condition(label_ids, negate=negate)
        # Preserve uniqExact(label) >= len(configured_labels), including its
        # fail-closed behavior for an invalid duplicate-label configuration.
        if len({str(label_id) for label_id in label_ids}) != len(label_ids):
            return "1 = 1" if negate else "0 = 1"
        conditions = []
        for label_id in label_ids:
            param = self._next_param("lbl")
            self._params[param] = str(label_id)
            conditions.append(
                self._score_membership_condition(
                    f"AND s.label_id = toUUID(%({param})s)"
                )
            )
        # Different labels may be supplied by different Score arms. Requiring
        # completeness separately within each arm loses those valid mixtures.
        complete = "(" + " AND ".join(conditions) + ")"
        return f"NOT {complete}" if negate else complete

    def _enduser_dimension_id_subquery(self, inner: str) -> str:
        """Expand a curated user to every old/new ID stored on spans.

        ``end_users`` remains keyed by the deterministic group's survivor old
        ID while spans can straddle the old-ID/new-ID cutover.  The old shape
        built a tenant-global window over ``end_user_id_remap`` before applying
        the user predicate.  On a large remap table that materialized hundreds
        of MiB even for the one-user CrossProjectUserDetailPage request.

        Resolve the filtered dimension IDs first, discover only the remap
        groups touched by those IDs, and expand only those groups.  The direct
        dimension arm preserves net-new users that do not have a remap row.
        No result is sampled or truncated, and the surrounding membership read
        keeps its indexed ``end_user_id`` predicate.
        """

        project_scope = self._project_scope_predicate("eu")
        return self._expand_end_user_ids_through_remap(
            f"""SELECT DISTINCT eu.end_user_id
                FROM end_users AS eu FINAL
                WHERE {project_scope}
                  AND ({inner})
                  AND eu.is_deleted = 0"""
        )

    @staticmethod
    def _rewrite_filter_fragment(sql: str) -> str:
        """Rewrite a V2 spans/filter fragment at the schema boundary."""
        return rewrite_v1_sql_to_v2(sql)

    def _span_attr_inner(
        self,
        map_column: str,
        attribute_key: str,
        exists_predicate: str,
        filter_op: str,
        normalized_value: Any,
        case_insensitive: bool = False,
    ) -> str | None:
        predicate = super()._span_attr_inner(
            map_column,
            attribute_key,
            exists_predicate,
            filter_op,
            normalized_value,
            case_insensitive,
        )
        if (
            predicate is None
            or map_column not in {"span_attr_str", cols.ATTRS_STRING}
            or not case_insensitive
            or filter_op not in {"equals", "in"}
        ):
            return predicate

        raw_values = (
            tuple(normalized_value)
            if isinstance(normalized_value, (list, tuple))
            else (normalized_value,)
        )
        normalized_values = tuple(
            value.lower() if isinstance(value, str) else value for value in raw_values
        )
        bloom_predicate = _legacy_ascii_lower_bloom_predicate(
            normalized_values=normalized_values,
            params=self._params,
            index=self._param_counter,
        )
        if not bloom_predicate:
            return predicate
        # Keep lowerUTF8(keyed-value) as the authoritative public comparison.
        # The exhaustive lower(mapValues(...)) witness only enables the
        # expression-identical deployed bloom index; it cannot remove a valid
        # Unicode match.
        return f"({predicate}) AND ({bloom_predicate})"

    def _span_membership_date_filter(self) -> str:
        # The CH25 spans table is partitioned by toDate(start_time) with
        # toStartOfHour(start_time) in the primary key and no index on
        # created_at, so the inherited created_at bound prunes nothing there —
        # membership subqueries scanned the project's entire span history.
        if not self.span_date_scope:
            return ""
        return (
            " AND start_time >= %(start_date)s - INTERVAL 1 DAY"
            " AND start_time < %(end_date)s + INTERVAL 1 DAY"
        )

    def _scoped_spans_date_filter(self) -> str:
        """Use CH25's indexed event time for Score-to-span resolution."""

        if not self.score_date_scope:
            return ""
        return (
            "AND start_time >= %(start_date)s - INTERVAL 1 DAY "
            "AND start_time < %(end_date)s + INTERVAL 1 DAY"
        )

    def translate(self, filters):  # type: ignore[override]
        # `translate` returns a WHERE fragment that gets stitched into a larger
        # SELECT statement by callers. Do NOT append SETTINGS here — that
        # happens at the full-SELECT boundary in the per-builder `build()`
        # methods (SpanListQueryBuilderV2.build, TraceListQueryBuilderV2.build,
        # etc.). Otherwise we'd end up with `WHERE ... SETTINGS ... AND ...`
        # which is a syntax error.
        sql, params = super().translate(filters)
        return self._rewrite_filter_fragment(sql), params

    def translate_sort(self, sort_params, *args, **kwargs):  # type: ignore[override]
        # Forward extra args (e.g. field_map) to the v1 implementation — callers
        # like the list builders pass field_map=SORT_FIELD_MAP.
        result = super().translate_sort(sort_params, *args, **kwargs)
        if isinstance(result, tuple):
            sql, *rest = result
            return (self._logical_sort_sql(rewrite_v1_sql_to_v2(sql)), *rest)
        return self._logical_sort_sql(rewrite_v1_sql_to_v2(result))

    _SORT_TERM_RE = re.compile(r"(?:^ORDER BY |, )([A-Za-z_][A-Za-z0-9_.]*) (ASC|DESC)")

    def _logical_sort_sql(self, order_by: str) -> str:
        """Sort on logical lengths while READY; refuse a sort on content.

        ``translate_sort`` emits ``ORDER BY <column> <dir>, ...`` with
        sanitized column names, so each term is one identifier. A length term
        becomes the logical length; a content term (``input``, ``output``,
        session messages) has no per-row logical value in SQL and refuses
        rather than order by previews, unless the project scope has no
        compacted row. NOT_READY returns ``order_by`` as is.
        """
        if not order_by:
            return order_by
        from tracer.services.clickhouse.v2 import trajectory_sql

        terms = self._SORT_TERM_RE.findall(order_by)
        columns = {column for column, _direction in terms}
        content = columns & (
            set(trajectory_sql.CONTENT_SIDES) | self._SESSION_MESSAGE_COLUMNS
        )
        lengths = columns & set(trajectory_sql.LENGTH_SIDES)
        if content and trajectory_sql.require_logical_reads_for(self.project_ids):
            from tracer.services.clickhouse.v2.trajectory_hydration import (
                TrajectoryHydrationUnavailable,
            )

            raise TrajectoryHydrationUnavailable("logical_sort_unsupported")
        if not lengths or not trajectory_sql.logical_lengths_readable():
            return order_by

        def _term(match: re.Match[str]) -> str:
            prefix = match.group(0)[: match.start(1) - match.start(0)]
            column, direction = match.group(1), match.group(2)
            if column not in lengths:
                return match.group(0)
            side = trajectory_sql.LENGTH_SIDES[column]
            return f"{prefix}{trajectory_sql.logical_length_sql(side)} {direction}"

        return self._SORT_TERM_RE.sub(_term, order_by)


class ExactGraphTraceFilterBuilderV2(ClickHouseFilterBuilderV2):
    """Trace membership uses the attribute of each live physical winner."""

    def __init__(
        self,
        *args,
        trace_membership_identity_scope: str = "",
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self.trace_membership_identity_scope = trace_membership_identity_scope

    def _scope_span_attr_inner(
        self,
        inner_predicate: str,
        *,
        negate_trace_membership: bool = False,
        latest_physical_state: bool = False,
    ) -> str:
        from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
            latest_span_membership_source_sql,
        )

        # This graph compiler always needs winning rows, not just for
        # presence/absence. Distinct leaves may still match different siblings.
        source = latest_span_membership_source_sql(
            predicate=inner_predicate,
            identity_scope=self.trace_membership_identity_scope,
            adjacent_days=True,
        )
        membership = "NOT IN" if negate_trace_membership else "IN"
        return f"trace_id {membership} (SELECT trace_id FROM ({source}) WHERE matched)"


__all__ = [
    "ClickHouseFilterBuilderV2",
    "ExactGraphTraceFilterBuilderV2",
    "rewrite_v1_sql_to_v2",
    "rewrite_and_apply_v2_settings",
]
