"""ch25_validate Layer B and the environment / release columns (schema 028).

A span backfilled before 028 reads the column DEFAULT ('default' / '') in
ClickHouse, while the adapter now derives the value from its attributes. Such
a row must not fail deep-equal; a non-default ClickHouse value still compares.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from tracer.services.clickhouse.v2 import validate

PROJECT_ID = "00000000-0000-4000-8000-000000000001"


def _expected(span_attributes=None, resource_attributes=None):
    now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    pg_row = {
        "project_id": PROJECT_ID,
        "id": "a1b2c3d4e5f60718",
        "trace_id": str(uuid.UUID(int=7)),
        "observation_type": "llm",
        "start_time": now,
        "created_at": now,
        "updated_at": now,
        "span_attributes": span_attributes or {},
        "resource_attributes": resource_attributes or {},
    }
    row = validate.row_to_tuple(validate.adapt(pg_row))
    return dict(zip(validate.CH_INSERT_COLUMNS, row, strict=True))


def _fields(diffs):
    return {d["field"] for d in diffs}


def test_identical_rows_have_no_diff():
    expected = _expected(
        resource_attributes={
            "deployment.environment": "production",
            "service.version": "1.2.3",
        }
    )
    assert expected["environment"] == "production"
    assert expected["release"] == "1.2.3"
    assert validate._diff_rows(expected, dict(expected)) == []


def test_span_ingested_before_the_upgrade_passes():
    expected = _expected(
        resource_attributes={
            "deployment.environment": "production",
            "service.version": "1.2.3",
        }
    )
    actual = {**expected, "environment": "default", "release": ""}
    assert validate._diff_rows(expected, actual) == []


def test_a_null_column_is_treated_like_the_default():
    expected = _expected(resource_attributes={"deployment.environment": "production"})
    actual = {**expected, "environment": None, "release": None}
    assert validate._diff_rows(expected, actual) == []


def test_non_default_environment_still_compared():
    expected = _expected(resource_attributes={"deployment.environment": "production"})
    actual = {**expected, "environment": "staging"}
    diffs = validate._diff_rows(expected, actual)
    assert _fields(diffs) == {"environment"}
    # _diff_rows reports values through _short, i.e. their repr.
    assert diffs[0]["expected"] == "'production'"
    assert diffs[0]["actual"] == "'staging'"


def test_non_default_release_still_compared():
    expected = _expected(resource_attributes={"service.version": "1.2.3"})
    actual = {**expected, "release": "9.9.9"}
    assert _fields(validate._diff_rows(expected, actual)) == {"release"}


def test_other_columns_still_compared():
    expected = _expected(resource_attributes={"deployment.environment": "production"})
    actual = {**expected, "environment": "default", "name": "renamed"}
    assert _fields(validate._diff_rows(expected, actual)) == {"name"}


# --- only rows inserted before 028 may skip the default comparison -----------

CUTOFF = 1_000_000_000_000_000_000  # ns: when 028 was applied


def test_default_row_inserted_after_the_cutoff_is_compared():
    expected = _expected(resource_attributes={"deployment.environment": "production"})
    actual = {**expected, "environment": "default", "_version": CUTOFF + 1}
    diffs = validate._diff_rows(expected, actual, env_release_cutoff=CUTOFF)
    assert _fields(diffs) == {"environment"}


def test_default_row_inserted_before_the_cutoff_is_skipped_and_counted():
    expected = _expected(
        resource_attributes={
            "deployment.environment": "production",
            "service.version": "1.2.3",
        }
    )
    actual = {
        **expected,
        "environment": "default",
        "release": "",
        "_version": CUTOFF - 1,
    }
    skipped = []
    assert (
        validate._diff_rows(
            expected, actual, env_release_cutoff=CUTOFF, skipped=skipped
        )
        == []
    )
    assert sorted(skipped) == ["environment", "release"]


def test_unknown_cutoff_skips_but_reports_the_skipped_columns():
    expected = _expected(resource_attributes={"deployment.environment": "production"})
    actual = {**expected, "environment": "default"}
    skipped = []
    assert validate._diff_rows(expected, actual, skipped=skipped) == []
    assert skipped == ["environment"]


def test_cutoff_is_not_learned_from_data():
    # The backfill's ALTER UPDATE keeps _version, so the oldest non-default
    # row says nothing about when 028 was applied: the cutoff must be given.
    assert not hasattr(validate, "learn_env_release_cutoff")


def test_cli_accepts_an_explicit_cutoff():
    args = validate._build_argparser().parse_args(
        ["--deep", "--env-release-cutoff", str(CUTOFF)]
    )
    assert args.env_release_cutoff == CUTOFF


def test_cli_cutoff_defaults_to_none():
    args = validate._build_argparser().parse_args(["--deep"])
    assert args.env_release_cutoff is None


# --- Layer A / Layer B reports -------------------------------------------------


class _Cursor:
    def __init__(self, results):
        self._results = results
        self._current = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self._current = self._results.pop(0)

    def fetchall(self):
        return self._current


class _PG:
    def __init__(self, *results):
        self._results = list(results)

    def cursor(self):
        return _Cursor(self._results)


class _CH:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def query(self, sql, parameters=None, **_):
        self.calls.append(sql)
        rows = self.rows

        class Result:
            result_rows = rows

        return Result()


def test_layer_a_counts_runs_and_does_not_report_env_release():
    day = datetime(2026, 11, 18, tzinfo=UTC)
    pg = _PG([{"project_id": PROJECT_ID, "day": day, "n": 3}])
    ch = _CH([(PROJECT_ID, day, 3)])
    result = validate.layer_a_counts(pg, ch, projects=None, since=None, until=None)
    assert result["status"] == "pass"
    assert result["buckets_checked"] == 1
    assert "env_release_cutoff" not in result
    assert "env_release_skipped" not in result


SPAN_ID = "a1b2c3d4e5f60718"


def _layer_b(actual_overrides, *, version, cutoff):
    now = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)
    pg_row = {
        "project_id": PROJECT_ID,
        "id": SPAN_ID,
        "trace_id": str(uuid.UUID(int=7)),
        "observation_type": "llm",
        "start_time": now,
        "created_at": now,
        "updated_at": now,
        "span_attributes": {},
        "resource_attributes": {
            "deployment.environment": "production",
            "service.version": "1.2.3",
        },
        "trace_session_id": None,
    }
    expected = dict(
        zip(
            validate.CH_INSERT_COLUMNS,
            validate.row_to_tuple(validate.adapt(pg_row)),
            strict=True,
        )
    )
    actual = {**expected, **actual_overrides}
    ch_row = tuple(actual[c] for c in validate.CH_INSERT_COLUMNS) + (version,)
    pg = _PG([{"id": SPAN_ID}], [pg_row])
    ch = _CH([ch_row])
    result = validate.layer_b_deep_equal(
        pg,
        ch,
        sample_size=10,
        projects=None,
        since=None,
        until=None,
        env_release_cutoff=cutoff,
    )
    return result, ch


def test_layer_b_without_cutoff_skips_and_reports_default_rows():
    result, ch = _layer_b(
        {"environment": "default", "release": ""}, version=CUTOFF + 1, cutoff=None
    )
    assert result["status"] == "pass"
    assert result["env_release_cutoff"] is None
    assert result["env_release_skipped"] == 2
    assert result["env_release_skipped_rows"] == 1
    assert result["env_release_skipped_examples"] == [
        {"span_id": SPAN_ID, "fields": ["environment", "release"]}
    ]
    # Nothing is learned from the data.
    assert not any("min(_version)" in sql for sql in ch.calls)


def test_layer_b_with_cutoff_reports_skipped_pre_028_rows():
    result, _ = _layer_b({"environment": "default"}, version=CUTOFF - 1, cutoff=CUTOFF)
    assert result["status"] == "pass"
    assert result["env_release_cutoff"] == CUTOFF
    assert result["env_release_skipped"] == 1
    assert result["env_release_skipped_rows"] == 1


def test_layer_b_with_cutoff_compares_post_028_default_rows():
    result, _ = _layer_b({"environment": "default"}, version=CUTOFF + 1, cutoff=CUTOFF)
    assert result["status"] == "fail"
    assert result["env_release_skipped"] == 0
    assert result["env_release_skipped_rows"] == 0
    assert result["diff_examples"][0]["diffs"][0]["field"] == "environment"
