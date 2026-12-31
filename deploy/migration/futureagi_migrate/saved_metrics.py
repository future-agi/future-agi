"""The columns of saved metric results that schema file 004 does not have.

The application adds them itself when Metrics is installed (``schema_install``).
A migration runs before that, and without them the results that users saved
could not be copied. Must match the ``extensions`` of the same tables in
futureagi/tracer/services/derived_metrics/storage.py: both use IF NOT EXISTS, so
whichever comes first decides the type.
"""

from __future__ import annotations

SAVED_METRIC_COLUMNS: dict[str, tuple[tuple[str, str], ...]] = {
    "derived_metric_inputs": (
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
    "derived_metric_results": (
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
    "derived_metric_commits": (("result_id", "String DEFAULT ''"),),
}


def statements() -> list[str]:
    return [
        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {kind}"
        for table, columns in SAVED_METRIC_COLUMNS.items() for name, kind in columns
    ]


__all__ = ["SAVED_METRIC_COLUMNS", "statements"]
