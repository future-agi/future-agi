"""Live-metric DDL contract. Pure tests need neither Django nor any service.

Opt into live checks with FI_METRIC_SCHEMA_TEST_HTTP_PORT pointing at an owned
loopback sidecar. The fixture creates/removes its own database, never an app DB.
"""

import re
from pathlib import Path


from tracer.services.derived_metrics import storage
from tracer.services.derived_metrics.support import SUPPORT_REDUCERS

SCHEMA_DIR = Path(__file__).resolve().parents[1] / "services/clickhouse/v2/schema"


def _normalized(sql):
    return re.sub(r"\s+", "", sql).replace("`", "")


def _declarations(statement):
    """Split the CREATE body at top-level commas, preserving nested type args."""
    start = statement.index("(")
    depth, quoted, current, declarations = 0, False, [], []
    for char in statement[start + 1 :]:
        if char == "'":
            quoted = not quoted
        if not quoted:
            if char == "(" or char == ")" and depth > 0:
                depth += 1 if char == "(" else -1
            elif char == ")":
                declarations.append("".join(current).strip())
                return declarations
            elif char == "," and depth == 0:
                declarations.append("".join(current).strip())
                current = []
                continue
        current.append(char)
    raise AssertionError("Unterminated CREATE body")


def _columns(statement):
    # SHOW CREATE TABLE over HTTP returns escaped newlines/quotes in a TSV cell.
    statement = statement.replace("\\n", "\n").replace("\\t", "\t").replace("\\'", "'")
    return tuple(
        (name.strip("`"), data_type)
        for declaration in _declarations(statement)
        if not declaration.startswith("INDEX ")
        for name, data_type in (declaration.split(maxsplit=1),)
    )


def test_bucket_statistics_are_complete_and_scope_separated():
    names = set(storage.BUCKET_TOTAL_COLUMNS)
    assert {f"support_{name}" for name in SUPPORT_REDUCERS} <= names
    assert {
        "support_p_min",
        "support_p_max",
        "census_disqualifiers",
        "support_invalid",
        "known_sampled",
        "population_missing",
        "raw_design_min",
        "raw_design_max",
        "scope_min",
        "scope_max",
        "nonempty_scope_count",
    } <= names
    assert {
        f"{prefix}_{component}"
        for prefix in ("b", "c")
        for component in ("yy", "xy", "xx")
    } <= names
    assert {"scope_key", "stratum_key"} <= set(storage.BUCKET_TOTALS.logical_key)
    schema = dict(storage.BUCKET_TOTAL_SCHEMA)
    assert {schema[name] for name in storage.SKETCH_COLUMNS} == {"Sketch"}
    # Kept with the other statistics of the part, never on their own.
    assert set(storage.SKETCH_COLUMNS) <= set(storage.BUCKET_TOTALS.packed)


def test_retired_parts_are_anonymous_complete_prefold_statistics():
    assert storage.RETIRED_PART_SCHEMA == storage.BUCKET_TOTAL_SCHEMA
    assert storage.RETIRED_PART_KEY == storage.BUCKET_TOTAL_KEY
    assert not {
        "unit_id",
        "session_id",
        "user_id",
        "raw_user_id",
        "canonical_user_id",
        "raw_session_id",
        "canonical_session_id",
        "inputs",
        "inputs_bool",
        "inputs_text",
        "value_text",
    } & set(storage.RETIRED_PART_COLUMNS)
    assert not any("Map(" in data_type for _, data_type in storage.RETIRED_PART_SCHEMA)


def test_dependencies_preserve_old_and_canonical_membership():
    assert {
        "trace_id",
        "span_id",
        "raw_session_id",
        "canonical_session_id",
        "raw_user_id",
        "canonical_user_id",
        "unit_start",
        "row_deleted",
    } <= set(storage.SOURCE_DEPENDENCY_COLUMNS)
    # TrajectDB drops rows with a truthy ``is_deleted``: a tombstone would go.
    for table in storage.TABLES.values():
        assert "is_deleted" not in table.columns
    assert not {"unit_start", "raw_session_id", "canonical_session_id"} & set(
        storage.SOURCE_DEPENDENCIES.order_by
    )


