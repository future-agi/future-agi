"""Users SQL contract and immutable historical entry points (no source authority)."""

import ast
import hashlib
import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from tracer.services.clickhouse.v2.id_remap_sql import (
    seeded_survivor_map_subquery,
    survivor_map_subquery,
)
from tracer.services.clickhouse.v2.query_builders.user_list import (
    UserListQueryBuilderV2,
)
from tracer.services.derived_metrics.base_list_current import CurrentFactsRead
from tracer.tests._base_list_parity import (
    FixtureAuthority,
    FixtureCurrentFactsRead,
    filters,
    fixture_current_facts,
)
from tracer.tests._users_seeded_remap import (
    NULLABLE_USER_ID_HASH_REGION,
    ORACLE_USER_ID_HASH_REGION,
    base_ref_sql,
    with_nullable_hash,
    without_nullable_hash,
)

ORG, PROJECT = str(UUID(int=10)), str(UUID(int=20))
START, END = datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 11, 1, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures/base_list_parity"
ORACLE = FIXTURES / "users_old_builder.json"
NATIVE_DEV_ORACLE = FIXTURES / "users_native_dev_builder.json"
NATIVE_DEV_COMMIT = "8ddeb72ab0fa8d2f46dc38c212252f9ebb0d35ca"

# The oracle's unseeded, witness-free page inlines the global survivor map.
ORACLE_GLOBAL_MAP_REGION = " ".join(
    f"eu_survivor_map AS ({survivor_map_subquery('end_user_id_remap')}),".split()
)
# Seeded survivor map: that page now seeds the map with every id it can probe it with, the
# scoped curated rows and the users of the replayed span versions (the same
# PREWHERE as latest_candidate_spans, plus the null filter), whitespace-normal.
SEED_CTE_REGION = (
    "eu_remap_seed AS ( "
    "SELECT eu.end_user_id AS seed_end_user_id "
    "FROM end_users AS eu "
    "WHERE eu.organization_id = toUUID(%(org_id)s) "
    "AND eu.project_id = %(project_id)s "
    "UNION ALL "
    "SELECT assumeNotNull(end_user_id) AS seed_end_user_id "
    "FROM spans "
    "PREWHERE spans.project_id = %(project_id)s "
    "AND toDate(start_time) BETWEEN toDate(%(start_date)s) AND toDate(%(end_date)s) "
    "AND toStartOfHour(start_time) >= toStartOfHour( "
    "fromUnixTimestamp64Micro(%(user_window_start_us)s, 'UTC') ) "
    "AND toStartOfHour(start_time) < fromUnixTimestamp64Micro( "
    "%(user_window_end_us)s, 'UTC' ) "
    "AND isNotNull(end_user_id) ),"
)
SEEDED_MAP = seeded_survivor_map_subquery(
    "end_user_id_remap", seed_cte="eu_remap_seed", seed_column="seed_end_user_id"
)
SEEDED_MAP_REGION = f"{SEED_CTE_REGION} eu_survivor_map AS ({SEEDED_MAP}),"
# The oracle's statement opens its SETTINGS clause with the v2 settings; the
# seeded page states optimize_move_to_prewhere_if_final = 0 ahead of them.
ORACLE_SETTINGS_REGION = "SETTINGS use_skip_indexes_if_final = 0,"
SEEDED_SETTINGS_REGION = (
    "SETTINGS optimize_move_to_prewhere_if_final = 0, use_skip_indexes_if_final = 0,"
)


def old_user_builder():
    """Historical 9fc537515 Users builder: the base-list parity control."""
    fixture = json.loads(ORACLE.read_text())
    assert fixture["header"]["source_commit"].startswith("9fc537515")
    return _load_user_builder(fixture)


def native_dev_user_builder():
    """Dev 8ddeb72ab0 Users builder: pins the installed native entry point."""
    fixture = json.loads(NATIVE_DEV_ORACLE.read_text())
    assert fixture["header"]["source_commit"] == NATIVE_DEV_COMMIT
    return _load_user_builder(fixture)


def _load_user_builder(fixture):
    sources = fixture["builders"]
    for entry in sources.values():
        assert hashlib.sha256(entry["source"].encode()).hexdigest() == entry["sha256"]
    namespace = {"__name__": "baseline_user_builder"}
    exec(
        compile(
            sources["query_builders/user_list.py"]["source"], "baseline_users", "exec"
        ),
        namespace,
    )
    tree = ast.parse(sources["v2/query_builders/user_list.py"]["source"])
    tree.body = [
        node
        for node in tree.body
        if not (
            isinstance(node, ast.ImportFrom)
            and node.module == "tracer.services.clickhouse.query_builders.user_list"
        )
    ]
    exec(compile(tree, "baseline_users_v2", "exec"), namespace)
    return namespace["UserListQueryBuilderV2"]


class UserFixtureRead(FixtureCurrentFactsRead):
    """Synthetic immutable fixture only; cannot qualify a production request."""

    def permits_user_activity(self, project_id):
        return self.permits(project_id) and any(
            batch["table"] == "list_current_user_activity"
            for batch in self.manifest.visibility_receipts.get("batches", [])
        )


@contextmanager
def user_fixture_pin(writer, authority):
    with fixture_current_facts(
        writer.store,
        project_id=writer.lease.project_id,
        org_id=writer.org_id,
        authority=authority,
    ) as base:
        read = UserFixtureRead(base.manifest, base.org_id, base.authority)
        try:
            yield read
        finally:
            read.active = False


def fixture_read(**proof):
    manifest = SimpleNamespace(
        id="fixture",
        project_id=PROJECT,
        remap_revision=1,
        revoked_at=None,
        checkpoint_attempt_id=None,
        delta_attempt_ids=[],
        allowed_attempts=lambda: [(1, str(UUID(int=1000)))],
        visibility_receipts={"batches": [{"table": "list_current_user_activity"}]},
    )
    authority = FixtureAuthority(
        **{
            "manifest_id": "fixture",
            "remap_revision": 1,
            "complete_retention_coverage": True,
            "fresh": True,
            "unique_physical_versions": True,
            "anchor_authoritative": True,
            **proof,
        }
    )
    return UserFixtureRead(manifest, ORG, authority)


def builder(**kwargs):
    return UserListQueryBuilderV2(
        **{
            "organization_id": ORG,
            "project_id": PROJECT,
            "filters": filters(START, END),
            "limit": 26,
            "offset": 0,
            **kwargs,
        }
    )


def test_native_entry_point_is_dev_oracle_without_a_pin():
    """Without a pin, the installed native entry point emits the dev oracle's SQL.

    The oracles are split on purpose. The historical 9fc537515 oracle
    (old_user_builder) stays the parity control for the base-list builder,
    whose ClickHouse parity tests reproduce those historical semantics. The dev
    8ddeb72ab0 oracle (native_dev_user_builder) pins the installed native path,
    which dev legitimately changed after 9fc537515.
    """
    native = builder()
    dev = native_dev_user_builder()(
        organization_id=ORG,
        project_id=PROJECT,
        filters=filters(START, END),
        limit=26,
        offset=0,
    )
    # Sharing the curated SQL is a whitespace-only change to the native reader.
    # Three regions changed since the oracle: the global survivor map of this
    # unseeded, witness-free page became the seed CTE plus the seeded map, its
    # SETTINGS gained the FINAL pin, and base_rows reads an empty hash as NULL.
    # Swap those three regions and pin everything else byte for byte.
    native_raw = native.build_candidate_page_query()[0]
    native_sql = " ".join(native_raw.split())
    dev_sql = " ".join(dev.build_candidate_page_query()[0].split())
    assert dev_sql.count(ORACLE_GLOBAL_MAP_REGION) == 1
    assert dev_sql.count(ORACLE_SETTINGS_REGION) == 1
    assert native_sql.count(ORACLE_GLOBAL_MAP_REGION) == 0
    assert native_sql.count(SEEDED_MAP_REGION) == 1
    assert native_sql.count(SEEDED_SETTINGS_REGION) == 1
    assert native_sql.count(NULLABLE_USER_ID_HASH_REGION) == 1
    expected = dev_sql.replace(ORACLE_GLOBAL_MAP_REGION, SEEDED_MAP_REGION)
    expected = expected.replace(ORACLE_SETTINGS_REGION, SEEDED_SETTINGS_REGION)
    assert native_sql == with_nullable_hash(expected)
    # The revert the seeded-remap differential uses as its "before" statement
    # gives back the oracle's statement on this shape.
    assert " ".join(without_nullable_hash(base_ref_sql(native_raw)).split()) == dev_sql
    assert native.build_candidate_page_query()[1] == dev.build_candidate_page_query()[1]


@pytest.mark.parametrize("enabled", [0, 1])
def test_production_foundation_cannot_claim_coverage(settings, enabled):
    settings.METRICS_ENABLED = enabled
    native = builder()
    baseline = native.build_candidate_page_query()
    read = fixture_read()
    native.bind_current_facts(CurrentFactsRead(read.manifest, ORG))
    assert native.build_candidate_page_query() == baseline
    assert not native._current_facts.permits_user_activity(PROJECT)


def test_flag_off_preserves_native_even_for_test_pin(settings):
    settings.METRICS_ENABLED = 0
    native = builder()
    baseline = native.build_candidate_page_query()
    native.bind_current_facts(fixture_read())
    assert native.build_candidate_page_query() == baseline


@pytest.mark.parametrize(
    "proof",
    [
        {"fresh": False},
        {"complete_retention_coverage": False},
        {"unique_physical_versions": False},
        {"remap_revision": 2},
    ],
)
def test_unproven_state_falls_back(settings, proof):
    settings.METRICS_ENABLED = 1
    native = builder()
    baseline = native.build_candidate_page_query()
    native.bind_current_facts(fixture_read(**proof))
    assert native.build_candidate_page_query() == baseline


@pytest.mark.parametrize(
    "change", ["expired", "wrong_org", "missing_activity_receipt", "revoked"]
)
def test_invalid_pin_falls_back(settings, change):
    settings.METRICS_ENABLED = 1
    native = builder()
    baseline = native.build_candidate_page_query()
    read = fixture_read()
    if change == "expired":
        read.active = False
    elif change == "wrong_org":
        read.org_id = str(UUID(int=999))
    elif change == "missing_activity_receipt":
        read.manifest.visibility_receipts = {}
    else:
        read.manifest.revoked_at = END
    native.bind_current_facts(read)
    assert native.build_candidate_page_query() == baseline


@pytest.mark.parametrize(
    "kwargs",
    [
        {"project_ids": [PROJECT, str(UUID(int=30))]},
        {"sort_params": [{"column_id": "total_cost", "direction": "desc"}]},
        {
            "filters": filters(START, END)
            + [
                {
                    "column_id": "total_cost",
                    "filter_config": {"filter_op": "greater_than", "filter_value": 1},
                }
            ]
        },
    ],
)
def test_non_base_shapes_do_not_post_filter_limited_candidates(settings, kwargs):
    settings.METRICS_ENABLED = 1
    native = builder(**kwargs)
    baseline = native.build_candidate_page_query()
    native.bind_current_facts(fixture_read())
    assert native.build_candidate_page_query() == baseline


def test_activity_admission_has_no_usage_or_approximate_session_aggregate(settings):
    settings.METRICS_ENABLED = 1
    native = builder()
    native.bind_current_facts(fixture_read())
    sql, _ = native.build_dimension_candidate_query(
        limit=26, window_start=START, window_end=END
    )
    assert "list_current_user_activity" in sql
    admission = sql.split("page_usage AS (", 1)[0]
    assert "sum(" not in admission and "uniqExact(" not in admission
    assert "sum(cost)" in sql  # hydrated only after finite candidate admission
    assert (
        "(canonical_user_id) IN (SELECT toString(end_user_id) FROM admitted_users)"
        in sql
    )
    assert "FROM spans" not in sql and "span_user_rollup" not in sql
    assert "ORDER BY last_active DESC NULLS LAST, end_user_id DESC" in sql
    assert "INNER JOIN activity_by_user" in sql


def test_usage_is_finite_and_count_precedes_limit(settings):
    settings.METRICS_ENABLED = 1
    native = builder()
    native.bind_current_facts(fixture_read())
    sql, params = native.build_candidate_page_query()
    assert "count() OVER() AS total_count" in sql
    assert (
        "(canonical_user_id) IN (SELECT toString(end_user_id) FROM admitted_users)"
        in sql
    )
    assert "toUInt64(0) AS num_sessions" in sql
    assert not native.embedded_page_metric_fields
    assert params["activity_limit"] == 26
    assert "FROM spans" not in sql


def test_null_activity_cursor_uses_uuid_order(settings):
    settings.METRICS_ENABLED = 1
    native = builder()
    native.bind_current_facts(fixture_read())
    sql, params = native.build_candidate_page_query(
        cursor_mode=True, cursor_before=(None, str(UUID(int=31)))
    )
    assert "WHERE last_active IS NULL AND end_user_id < toUUID" in sql
    assert "count() OVER()" not in sql
    assert params["activity_before_id"] == str(UUID(int=31))


HASH_IS_NULL_FILTER = {
    "column_id": "user_id_hash",
    "filter_config": {
        "filter_type": "text",
        "filter_op": "is_null",
        "col_type": "SYSTEM_METRIC",
    },
}


def test_candidate_page_reads_an_empty_hash_as_null():
    sql, _ = builder(
        filters=filters(START, END) + [HASH_IS_NULL_FILTER]
    ).build_candidate_page_query()
    assert sql.count(NULLABLE_USER_ID_HASH_REGION) == 1
    assert ORACLE_USER_ID_HASH_REGION not in sql
    assert "isNull(user_id_hash)" in sql


def test_candidate_first_build_reads_an_empty_hash_as_null():
    sql, _ = builder(filters=filters(START, END) + [HASH_IS_NULL_FILTER]).build()
    assert sql.count(NULLABLE_USER_ID_HASH_REGION) == 1
    assert ORACLE_USER_ID_HASH_REGION not in sql
    assert "isNull(user_id_hash)" in sql
