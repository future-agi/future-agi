"""Physical contract for the live metric store, independent of Django and clients.

These are immutable attempt deltas, not authoritative latest-state tables.
Readers must restrict to ONE pinned Postgres manifest's exact checkpoint and
committed attempts *before* collapsing the logical key, then apply deletion,
status and time predicates. A generation <= head test is not sufficient.
Publication, read guards, retention and GC belong to publication.py/refresh.py.

A checkpoint uses the same payload and attempt-qualified replacement key as its
source. Compaction writes a new frozen attempt, never overwrites a pinned base.
Retries of a frozen batch must be byte-identical. ``row_deleted`` is ordinary
payload: TrajectDB hides every ``is_deleted = 1`` row of a ReplacingMergeTree
from all reads, so a tombstone under that name could never be read again.
Dirty keys/preimages live in the append-only PG attempt ledger, written once:
state transitions never copy them (DCM1). There is deliberately no key ledger
in TrajectDB.

Each table has a *logical* schema (what the engine reads and writes) and the
physical columns of ``trajectdb/schema/004_derived_metrics.sql``. A logical
column is stored in one of three ways:

* under its own name, when 004 has it;
* inside a JSON column of 004 (``packed``): the bucket statistics;
* in a column that ``schema_install`` adds (``extensions``), because 004 has
  neither a column nor a JSON payload for it.

``fencing_epoch`` and ``row_sequence`` are not stored: the version column is
``(fencing_epoch << 32) | row_sequence``.
"""

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from types import MappingProxyType
from typing import Any
from uuid import UUID

NIL_ID = "00000000-0000-0000-0000-000000000000"

FIELD_VALUE_SCHEMA = (
    ("org_id", "UUID"),
    ("workspace_id", "UUID"),
    ("project_id", "UUID"),
    ("field_id", "UUID"),
    ("field_version", "UInt32"),
    ("level", "String"),
    ("unit_id", "String"),
    ("session_id", "String"),
    ("user_id", "String"),
    ("unit_start", "DateTime64"),
    ("bucket_start", "DateTime64"),
    ("last_arrival_ns", "UInt64"),
    ("settled_at", "Nullable(DateTime64)"),
    ("status", "String"),
    ("no_value_reason", "String"),
    ("value_bool", "Nullable(UInt8)"),
    ("value_number", "Nullable(Float64)"),
    ("value_text", "Nullable(String)"),
    ("part_n", "Nullable(Float64)"),
    ("part_d", "Nullable(Float64)"),
    ("inputs", "JSON"),
    ("sample_probability", "Nullable(Float64)"),
    ("sampling_scope", "String"),
    ("sampling_stratum", "String"),
    ("sampling_design", "String"),
    ("population_size", "Nullable(UInt64)"),
    ("invalid_probability", "UInt8"),
    ("group_key", "String"),
    ("row_deleted", "UInt8"),
    ("_version", "UInt64"),
    ("generation", "UInt64"),
    ("attempt_id", "UUID"),
    ("inputs_bool", "JSON"),
    ("inputs_text", "JSON"),
)
FIELD_VALUE_KEY = (
    "org_id",
    "project_id",
    "field_id",
    "field_version",
    "level",
    "unit_id",
    "generation",
    "attempt_id",
)

# Untransformed per-(group, scope, stratum) sufficient statistics. Closed-stratum
# corrections and support decisions must be recomputed AFTER merging buckets.
# Missing/invalid rows contribute scope evidence too, not just successful units.
BUCKET_STAT_SCHEMA = (
    ("unit_count", "UInt64"),
    ("valid_count", "UInt64"),
    ("missing_count", "UInt64"),
    ("invalid_count", "UInt64"),
    ("population_missing", "UInt64"),
    ("non_binary", "UInt64"),
    ("sampled", "UInt64"),
    ("known_sampled", "UInt64"),
    ("census_disqualifiers", "UInt64"),
    ("support_invalid", "UInt64"),
    ("support_m", "UInt64"),
    ("support_q", "UInt64"),
    ("support_success", "UInt64"),
    ("support_failure", "UInt64"),
    ("nonempty_scope_count", "UInt64"),
    ("weighted_n", "Float64"),
    ("weighted_d", "Float64"),
    ("sum_w", "Float64"),
    ("sum_w2", "Float64"),
    ("p_min", "Float64"),
    ("p_max", "Float64"),
    ("population_min", "Float64"),
    ("population_max", "Float64"),
    ("support_p_min", "Float64"),
    ("support_p_max", "Float64"),
    ("b_yy", "Float64"),
    ("b_xy", "Float64"),
    ("b_xx", "Float64"),
    ("c_yy", "Float64"),
    ("c_xy", "Float64"),
    ("c_xx", "Float64"),
    ("support_n_min", "Float64"),
    ("support_n_max", "Float64"),
    ("support_d_min", "Float64"),
    ("support_d_max", "Float64"),
    ("support_n", "Float64"),
    ("support_d", "Float64"),
    ("support_nn", "Float64"),
    ("support_nd", "Float64"),
    ("support_abs_nd", "Float64"),
    ("support_dd", "Float64"),
    ("design_min", "String"),
    ("design_max", "String"),
    ("raw_design_min", "String"),
    ("raw_design_max", "String"),
    ("scope_min", "String"),
    ("scope_max", "String"),
    ("uniq_state", "Sketch"),
    ("quantile_state", "Sketch"),
)
SKETCH_COLUMNS = ("uniq_state", "quantile_state")
BUCKET_STATS = tuple(name for name, _ in BUCKET_STAT_SCHEMA)
# 004 gives these four counts their own column; the others share one JSON text.
_BUCKET_SCALARS = ("unit_count", "valid_count", "missing_count", "invalid_count")
BUCKET_TOTAL_SCHEMA = (
    ("org_id", "UUID"),
    ("workspace_id", "UUID"),
    ("project_id", "UUID"),
    ("metric_id", "UUID"),
    ("metric_version", "UInt32"),
    ("bucket_start", "DateTime64"),
    ("group_key", "String"),
    ("scope_key", "String"),
    ("stratum_key", "String"),
    *BUCKET_STAT_SCHEMA,
    ("row_deleted", "UInt8"),
    ("version", "UInt64"),
    ("generation", "UInt64"),
    ("attempt_id", "UUID"),
)
BUCKET_TOTAL_KEY = (
    "org_id",
    "project_id",
    "metric_id",
    "metric_version",
    "bucket_start",
    "group_key",
    "scope_key",
    "stratum_key",
    "generation",
    "attempt_id",
)

UNIT_STATE_SCHEMA = (
    ("org_id", "UUID"),
    ("project_id", "UUID"),
    ("level", "String"),
    ("unit_id", "String"),
    ("last_arrival_ns", "UInt64"),
    ("first_seen", "DateTime64"),
    ("reopened", "UInt8"),
    ("row_deleted", "UInt8"),
    ("_version", "UInt64"),
    ("due_at", "DateTime64"),
    ("generation", "UInt64"),
    ("attempt_id", "UUID"),
)
UNIT_STATE_KEY = (
    "org_id",
    "project_id",
    "level",
    "unit_id",
    "generation",
    "attempt_id",
)

SOURCE_DEPENDENCY_SCHEMA = (
    ("org_id", "UUID"),
    ("project_id", "UUID"),
    ("trace_id", "String"),
    ("span_id", "String"),
    ("raw_session_id", "String"),
    ("canonical_session_id", "String"),
    ("raw_user_id", "String"),
    ("canonical_user_id", "String"),
    ("unit_start", "DateTime64"),
    ("row_deleted", "UInt8"),
    ("generation", "UInt64"),
    ("attempt_id", "UUID"),
    ("_version", "UInt64"),
)
SOURCE_DEPENDENCY_KEY = (
    "org_id",
    "project_id",
    "trace_id",
    "span_id",
    "generation",
    "attempt_id",
)

# Anonymous pre-fold group statistics, never unit evidence or a user group key.
RETIRED_PART_SCHEMA = BUCKET_TOTAL_SCHEMA
RETIRED_PART_KEY = BUCKET_TOTAL_KEY

FIELD_VALUE_COLUMNS = tuple(name for name, _ in FIELD_VALUE_SCHEMA)
BUCKET_TOTAL_COLUMNS = tuple(name for name, _ in BUCKET_TOTAL_SCHEMA)
UNIT_STATE_COLUMNS = tuple(name for name, _ in UNIT_STATE_SCHEMA)
SOURCE_DEPENDENCY_COLUMNS = tuple(name for name, _ in SOURCE_DEPENDENCY_SCHEMA)
RETIRED_PART_COLUMNS = tuple(name for name, _ in RETIRED_PART_SCHEMA)


# -- values ------------------------------------------------------------------


def utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def timestamp_text(value: datetime) -> str:
    """The one text form a ``DateTime64`` is written in.

    TrajectDB stores the text it is given and compares it as text, so every
    writer and every bound parameter must use this fixed width in UTC.
    """
    return utc(value).strftime("%Y-%m-%d %H:%M:%S.%f")


def parse_timestamp(value: Any) -> datetime:
    """A stored or computed TrajectDB time: text, or integer nanoseconds."""
    if isinstance(value, datetime):
        return utc(value)
    if isinstance(value, int) and not isinstance(value, bool):
        return from_ns(value)
    return utc(datetime.fromisoformat(str(value)))


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def from_ns(value: int) -> datetime:
    seconds, rest = divmod(int(value), 1_000_000_000)
    return datetime.fromtimestamp(seconds, UTC).replace(microsecond=rest // 1000)


def to_ns(value: datetime) -> int:
    delta = utc(value) - _EPOCH
    return (
        (delta.days * 86_400 + delta.seconds) * 1_000_000 + delta.microseconds
    ) * 1000


def quarter(value: datetime) -> datetime:
    """The UTC 15-minute bucket an instant belongs to."""
    at = utc(value)
    return at.replace(minute=at.minute // 15 * 15, second=0, microsecond=0)


def canonical_json(value: Any) -> str:
    """Deterministic JSON text. A NaN or an infinity has no JSON form."""
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _finite_float(value: Any) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("a metric row cannot hold a non-finite number")
    return number


def encode_value(kind: str, value: Any) -> Any:
    """The JSON value a logical value is sent as."""
    if kind.startswith("Nullable("):
        return None if value is None else encode_value(kind[9:-1], value)
    if value is None:
        raise ValueError(f"a {kind} metric column cannot be null")
    if kind == "UUID":
        return str(value if isinstance(value, UUID) else UUID(str(value)))
    if kind.startswith("UInt"):
        number = int(value)
        if not 0 <= number < 1 << int(kind[4:]):
            raise ValueError(f"metric value is outside {kind}")
        return number
    if kind == "Float64":
        return _finite_float(value)
    if kind == "String":
        return str(value)
    if kind == "DateTime64":
        return timestamp_text(parse_timestamp(value))
    if kind == "Date":
        return value.isoformat() if isinstance(value, date) else str(value)
    if kind == "JSON":
        return canonical_json(
            {
                name: {_NON_FINITE: repr(item)}
                if isinstance(item, float) and not math.isfinite(item)
                else item
                for name, item in value.items()
            }
        )
    raise ValueError(f"unsupported metric column type {kind}")


# A telemetry number can be infinite or NaN, which JSON cannot hold. The unit
# keeps it as evidence and reports ``non_finite``; it must not fail the batch.
_NON_FINITE = "non_finite"


def _decode_inputs(text: str) -> dict[str, Any]:
    return {
        name: float(item[_NON_FINITE]) if isinstance(item, dict) else item
        for name, item in json.loads(text).items()
    }


def decode_value(kind: str, value: Any) -> Any:
    """The logical value of a column as the client returned it."""
    if kind.startswith("Nullable("):
        return None if value is None else decode_value(kind[9:-1], value)
    if kind == "UUID":
        return UUID(str(value))
    if kind.startswith("UInt"):
        return int(value or 0)
    if kind == "Float64":
        return float(value or 0.0)
    if kind == "String":
        return "" if value is None else str(value)
    if kind == "DateTime64":
        return parse_timestamp(value)
    if kind == "Date":
        return date.fromisoformat(str(value)[:10])
    if kind == "JSON":
        return _decode_inputs(value) if value else {}
    raise ValueError(f"unsupported metric column type {kind}")


def _encode_packed(kind: str, value: Any) -> Any:
    if kind == "Sketch":
        return value or None
    if kind == "Float64":
        # An overflowed moment must stay infinite, so a read reports non_finite.
        number = float(value)
        return number if math.isfinite(number) else repr(number)
    return encode_value(kind, value)


def _decode_packed(kind: str, value: Any) -> Any:
    return value if kind == "Sketch" else decode_value(kind, value)


# -- tables ------------------------------------------------------------------


@dataclass(frozen=True)
class MetricTable:
    """One table: its logical columns, their physical home, and its row codec."""

    name: str
    schema: tuple[tuple[str, str], ...]
    order_by: tuple[str, ...]
    version_column: str = ""
    # Logical columns that share the one JSON column ``packed_into``.
    packed: tuple[str, ...] = ()
    packed_into: str = ""
    # (column, SQL type and default) that schema_install adds to 004's table.
    extensions: tuple[tuple[str, str], ...] = ()

    @property
    def columns(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.schema)

    @property
    def types(self) -> dict[str, str]:
        return dict(self.schema)

    @property
    def logical_key(self) -> tuple[str, ...]:
        return self.order_by[:-2]

    @property
    def physical_columns(self) -> tuple[str, ...]:
        """Columns of the stored row, in the order rows are sent and compared."""
        names = [name for name, _ in self.schema if name not in self.packed]
        return (*names, *([self.packed_into] if self.packed_into else []))

    def physical_for(self, columns: Iterable[str]) -> tuple[str, ...]:
        """The stored columns that hold these logical columns.

        Always in the order of ``physical_columns``, so a statement and the
        decoding of its rows agree however each names its columns.
        """
        types = self.types
        names = set()
        for column in columns:
            if column not in types:
                raise ValueError(f"{self.name} has no column {column}")
            names.add(self.packed_into if column in self.packed else column)
        return tuple(name for name in self.physical_columns if name in names)

    def encode(self, row: Mapping[str, Any]) -> dict[str, Any]:
        """The stored row of a complete logical row."""
        types = self.types
        stored = {
            name: encode_value(kind, row[name])
            for name, kind in self.schema
            if name not in self.packed
        }
        if self.packed_into:
            stored[self.packed_into] = canonical_json(
                {
                    name: _encode_packed(types[name], row[name])
                    for name in self.packed
                }
            )
        return stored

    def decode(self, stored: Mapping[str, Any]) -> dict[str, Any]:
        """The logical row of a stored row, or of some of its columns."""
        types = self.types
        row: dict[str, Any] = {}
        for name, value in stored.items():
            if name == self.packed_into and self.packed_into:
                payload = json.loads(value) if value else {}
                for column in self.packed:
                    row[column] = _decode_packed(types[column], payload.get(column))
            else:
                row[name] = decode_value(types[name], value)
        return row


FIELD_VALUE_EXTENSIONS = (
    ("workspace_id", "String DEFAULT ''"),
    ("session_id", "String DEFAULT ''"),
    ("user_id", "String DEFAULT ''"),
    ("unit_start", "DateTime64(6, 'UTC')"),
    ("bucket_start", "DateTime64(6, 'UTC')"),
    ("settled_at", "Nullable(DateTime64(6, 'UTC'))"),
    ("status", "String DEFAULT ''"),
    ("no_value_reason", "String DEFAULT ''"),
    ("value_bool", "Nullable(UInt8)"),
    ("value_number", "Nullable(Float64)"),
    ("value_text", "Nullable(String)"),
    ("part_n", "Nullable(Float64)"),
    ("part_d", "Nullable(Float64)"),
    ("sample_probability", "Nullable(Float64)"),
    ("sampling_scope", "String DEFAULT ''"),
    ("sampling_stratum", "String DEFAULT ''"),
    ("sampling_design", "String DEFAULT ''"),
    ("population_size", "Nullable(UInt64)"),
    ("invalid_probability", "UInt8 DEFAULT 0"),
    ("group_key", "String DEFAULT ''"),
)
_PACKED_STATS = tuple(name for name in BUCKET_STATS if name not in _BUCKET_SCALARS)


def _bucket_table(name: str) -> MetricTable:
    return MetricTable(
        name,
        BUCKET_TOTAL_SCHEMA,
        BUCKET_TOTAL_KEY,
        "version",
        packed=_PACKED_STATS,
        packed_into="aggregate_json",
    )


FIELD_VALUES = MetricTable(
    "metric_field_values",
    FIELD_VALUE_SCHEMA,
    FIELD_VALUE_KEY,
    "_version",
    extensions=FIELD_VALUE_EXTENSIONS,
)
FIELD_CHECKPOINT = MetricTable(
    "metric_field_values_checkpoint",
    FIELD_VALUE_SCHEMA,
    FIELD_VALUE_KEY,
    "_version",
    extensions=FIELD_VALUE_EXTENSIONS,
)
BUCKET_TOTALS = _bucket_table("metric_bucket_totals")
BUCKET_CHECKPOINT = _bucket_table("metric_bucket_totals_checkpoint")
RETIRED_PARTS = _bucket_table("metric_bucket_retired_parts")
UNIT_STATE = MetricTable(
    "metric_unit_state",
    UNIT_STATE_SCHEMA,
    UNIT_STATE_KEY,
    "_version",
    extensions=(("reopened", "UInt8 DEFAULT 0"),),
)
SOURCE_DEPENDENCIES = MetricTable(
    "metric_source_dependencies",
    SOURCE_DEPENDENCY_SCHEMA,
    SOURCE_DEPENDENCY_KEY,
    "_version",
    extensions=(
        ("raw_session_id", "String DEFAULT ''"),
        ("canonical_session_id", "String DEFAULT ''"),
        ("raw_user_id", "String DEFAULT ''"),
        ("canonical_user_id", "String DEFAULT ''"),
    ),
)
TABLES = MappingProxyType(
    {
        table.name: table
        for table in (
            FIELD_VALUES,
            FIELD_CHECKPOINT,
            BUCKET_TOTALS,
            BUCKET_CHECKPOINT,
            UNIT_STATE,
            SOURCE_DEPENDENCIES,
            RETIRED_PARTS,
        )
    }
)

# Frozen runs and saved snapshots. Rows of one run share a snapshot_id or a
# result_id and are never replaced, only deleted with their run.
SNAPSHOT_INPUTS = MetricTable(
    "derived_metric_inputs",
    (
        ("org_id", "UUID"),
        ("workspace_id", "UUID"),
        ("project_id", "UUID"),
        ("snapshot_id", "UUID"),
        ("unit_id", "String"),
        ("session_id", "String"),
        ("user_id", "String"),
        ("cohort", "String"),
        ("day", "Date"),
        ("unit_start", "DateTime64"),
        ("bucket_start", "DateTime64"),
        ("input_values", "JSON"),
        ("probability", "Nullable(Float64)"),
        ("invalid_probability", "UInt8"),
        ("source_rows", "UInt64"),
        ("sampling_scope", "String"),
        ("sampling_stratum", "String"),
        ("sampling_design", "String"),
        ("population_size", "Nullable(UInt64)"),
        ("status", "String"),
        ("value_bool", "Nullable(UInt8)"),
        ("value_number", "Nullable(Float64)"),
        ("value_text", "Nullable(String)"),
    ),
    ("org_id", "workspace_id", "project_id", "snapshot_id", "unit_id"),
    extensions=(
        ("session_id", "String DEFAULT ''"),
        ("user_id", "String DEFAULT ''"),
        ("cohort", "String DEFAULT ''"),
        ("probability", "Nullable(Float64)"),
        ("invalid_probability", "UInt8 DEFAULT 0"),
        ("source_rows", "UInt64 DEFAULT 0"),
        ("sampling_scope", "String DEFAULT ''"),
        ("sampling_stratum", "String DEFAULT ''"),
        ("population_size", "Nullable(UInt64)"),
    ),
)
SNAPSHOT_RESULTS = MetricTable(
    "derived_metric_results",
    (
        ("org_id", "UUID"),
        ("workspace_id", "UUID"),
        ("project_id", "UUID"),
        ("metric_id", "UUID"),
        ("metric_version", "UInt32"),
        ("run_id", "UUID"),
        ("result_id", "UUID"),
        ("rollup", "String"),
        ("group_key", "String"),
        ("value", "Nullable(Float64)"),
        ("numerator", "Nullable(Float64)"),
        ("denominator", "Nullable(Float64)"),
        ("status", "String"),
        ("unit_count", "UInt64"),
        ("valid_count", "UInt64"),
        ("missing_count", "UInt64"),
        ("invalid_probability_count", "UInt64"),
        ("window_start", "DateTime64"),
        ("window_end", "DateTime64"),
        ("as_of", "DateTime64"),
        ("source_run_id", "String"),
        ("definition_hash", "String"),
        ("sampling_scope", "String"),
        ("std_error", "Nullable(Float64)"),
        ("ci_low", "Nullable(Float64)"),
        ("ci_high", "Nullable(Float64)"),
        ("effective_n", "Nullable(Float64)"),
        ("ci_df", "Nullable(UInt64)"),
        ("ci_method", "String"),
        ("ci_status", "String"),
        ("ci_reason", "String"),
        ("ci_interval", "String"),
    ),
    (
        "org_id",
        "workspace_id",
        "project_id",
        "metric_id",
        "run_id",
        "result_id",
        "rollup",
        "group_key",
    ),
    # Own columns, not result_json: the SQL workbench offers them by name
    # through the ``derived_metrics`` view, and TrajectDB answers NULL for a
    # column that does not exist.
    extensions=(
        ("metric_version", "UInt32 DEFAULT 0"),
        ("numerator", "Nullable(Float64)"),
        ("denominator", "Nullable(Float64)"),
        ("unit_count", "UInt64 DEFAULT 0"),
        ("valid_count", "UInt64 DEFAULT 0"),
        ("missing_count", "UInt64 DEFAULT 0"),
        ("invalid_probability_count", "UInt64 DEFAULT 0"),
        ("source_run_id", "String DEFAULT ''"),
        ("definition_hash", "String DEFAULT ''"),
        ("sampling_scope", "String DEFAULT ''"),
    ),
)
SNAPSHOT_COMMITS = MetricTable(
    "derived_metric_commits",
    (
        ("org_id", "UUID"),
        ("workspace_id", "UUID"),
        ("project_id", "UUID"),
        ("metric_id", "UUID"),
        ("run_id", "UUID"),
        ("result_id", "UUID"),
        ("committed_at", "DateTime64"),
        ("version", "UInt64"),
    ),
    ("org_id", "workspace_id", "project_id", "metric_id", "run_id"),
    "version",
    extensions=(("result_id", "String DEFAULT ''"),),
)
SNAPSHOT_UNITS = MetricTable(
    "derived_metric_snapshot_units",
    (
        ("org_id", "UUID"),
        ("workspace_id", "UUID"),
        ("project_id", "UUID"),
        ("snapshot_id", "UUID"),
        ("unit_id", "String"),
        ("session_id", "String"),
        ("user_id", "String"),
        ("cohort", "String"),
        ("unit_start", "DateTime64"),
        ("bucket_start", "DateTime64"),
        ("status", "String"),
        ("value_bool", "Nullable(UInt8)"),
        ("value_number", "Nullable(Float64)"),
        ("value_text", "Nullable(String)"),
        ("probability", "Nullable(Float64)"),
        ("invalid_probability", "UInt8"),
        ("sampling_scope", "String"),
        ("sampling_stratum", "String"),
        ("sampling_design", "String"),
        ("population_size", "Nullable(UInt64)"),
    ),
    (
        "org_id",
        "workspace_id",
        "project_id",
        "snapshot_id",
        "bucket_start",
        "unit_id",
    ),
    extensions=(
        ("session_id", "String DEFAULT ''"),
        ("user_id", "String DEFAULT ''"),
        ("cohort", "String DEFAULT ''"),
        ("probability", "Nullable(Float64)"),
        ("invalid_probability", "UInt8 DEFAULT 0"),
        ("sampling_scope", "String DEFAULT ''"),
        ("sampling_stratum", "String DEFAULT ''"),
        ("population_size", "Nullable(UInt64)"),
    ),
)
SNAPSHOT_BUCKETS = MetricTable(
    "derived_metric_snapshot_buckets",
    (
        ("org_id", "UUID"),
        ("workspace_id", "UUID"),
        ("project_id", "UUID"),
        ("snapshot_id", "UUID"),
        ("bucket_start", "DateTime64"),
        ("group_key", "String"),
        ("scope_key", "String"),
        ("stratum_key", "String"),
        *BUCKET_STAT_SCHEMA,
    ),
    (
        "org_id",
        "project_id",
        "snapshot_id",
        "bucket_start",
        "group_key",
        "scope_key",
        "stratum_key",
    ),
    packed=tuple(
        name for name in BUCKET_STATS if name not in {"unit_count", "valid_count"}
    ),
    packed_into="aggregate_json",
)
SNAPSHOT_TABLES = MappingProxyType(
    {
        table.name: table
        for table in (
            SNAPSHOT_INPUTS,
            SNAPSHOT_RESULTS,
            SNAPSHOT_COMMITS,
            SNAPSHOT_UNITS,
            SNAPSHOT_BUCKETS,
        )
    }
)
ALL_TABLES = MappingProxyType({**TABLES, **SNAPSHOT_TABLES})


def extension_statements() -> tuple[str, ...]:
    """DDL for the columns 004 lacks. Each one is safe to run again."""
    return tuple(
        f"ALTER TABLE {table.name} ADD COLUMN IF NOT EXISTS {column} {kind}"
        for table in ALL_TABLES.values()
        for column, kind in table.extensions
    )
