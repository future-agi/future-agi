"""Fail-closed cluster compiler, migration and diagnostic regressions (offline).

The SQL fixtures are byte-for-byte schemas 028/029/030 at metrics commit
43d15fe7f4e322533258e61a3ac4099d68dcdf03, not copies of a moving sibling checkout.
Live distribution still requires the hosted acceptance job.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import cluster_apply as apply
from tracer.services.clickhouse.v2 import cluster_health as health
from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.services.clickhouse.v2 import cluster_schema as schema

FIXTURES = Path(__file__).parent / "fixtures" / "cluster_metrics_43d15fe7"
TOPOLOGY = schema.ClusterTopology("test_cluster_v1", "test_cluster", "/tests/cluster")


def test_pinned_metrics_upgrades_compile_and_keep_prior_receipts(tmp_path):
    baseline = schema.native_plan(TOPOLOGY, schema_dir=tmp_path)
    plan = schema.native_plan(TOPOLOGY, schema_dir=FIXTURES)
    assert plan[: len(baseline)] == baseline
    views = [s for s in plan if s.name == "derived_metrics"]
    assert len(views) == 3
    for step in views:
        assert "ON CLUSTER 'test_cluster'" in step.sql
        assert "FROM test_cluster_v1.derived_metric_results" in step.sql
        assert "FROM test_cluster_v1.derived_metric_commits FINAL" in step.sql
        assert "_local" not in step.sql
    assert all(s.sql.startswith("CREATE OR REPLACE VIEW") for s in views[1:])
    adds = [s for s in plan if s.key.startswith("029_") and not s.engine]
    assert len(adds) == 22  # all columns on both physical and logical tables
    assert max(plan.index(s) for s in adds) < plan.index(views[1])


@pytest.mark.parametrize("upgrade", ["029_additions_only", "030_repair_only"])
def test_upgrade_annotations_and_view_repair_are_independently_supported(
    tmp_path, upgrade
):
    name = "028_derived_metrics.sql"
    (tmp_path / name).write_bytes((FIXTURES / name).read_bytes())
    if upgrade == "029_additions_only":
        sql = (
            (FIXTURES / "029_derived_metric_uncertainty.sql")
            .read_text()
            .split("CREATE OR REPLACE VIEW", 1)[0]
        )
    else:
        sql = (FIXTURES / "030_derived_metric_view_refresh.sql").read_text()
    (tmp_path / f"{upgrade}.sql").write_text(sql)
    plan = schema.native_plan(TOPOLOGY, schema_dir=tmp_path)
    assert any(s.key.startswith(upgrade + "/") for s in plan)


@pytest.mark.parametrize("header", ["CREATE VIEW", "CREATE OR REPLACE VIEW"])
def test_ordinary_view_headers_are_supported(header):
    (step,) = schema.compile_definitions(
        [f"{header} result_view AS SELECT * FROM spans"],
        TOPOLOGY,
        version="reviewed",
        known_tables={"spans"},
    )
    assert step.engine == "View"
    assert "test_cluster_v1.result_view ON CLUSTER" in step.sql
    assert "FROM test_cluster_v1.spans" in step.sql
    if "REPLACE" in header:
        assert step.sql.startswith(header)


def test_upgrade_annotation_cannot_change_existing_routing(tmp_path):
    (tmp_path / "028_bad.sql").write_text(
        "-- cluster-shard-key: spans = cityHash64(project_id)\nALTER TABLE spans ADD COLUMN IF NOT EXISTS extra String;"
    )
    with pytest.raises(schema.ClusterSchemaError, match="routing|shard key"):
        schema.native_plan(TOPOLOGY, schema_dir=tmp_path)


@pytest.mark.parametrize("watermark", [None, "2030-01-01"])
@pytest.mark.parametrize(
    "table,time_column",
    [
        ("end_users", None),
        ("trace_sessions", None),
        ("end_user_id_remap", None),
        ("spans", "start_time"),
        ("traces", "created_at"),
    ],
)
def test_rollback_never_uses_event_time_to_authorize_endpoint_reversal(
    watermark, table, time_column
):
    spec = migrate.TableSpec(
        table, ("id", "version"), "id", "latest", "version", None, time_column, False
    )
    plan = migrate.MigrationPlan("old_db", "new_db", 24, 100, tables={table: spec})
    target = SimpleNamespace(query=lambda *a, **k: SimpleNamespace(result_rows=[(0,)]))
    text = "\n".join(
        migrate.rollback_plan(
            target,
            plan,
            watermark=watermark,
            endpoints=["api"],
            source_endpoint=("old", "old_db"),
        )
    )
    assert "no data needs to move back" not in text
    assert "unsafe" in text.lower() or "unknown" in text.lower()
    assert "Do not switch" in text
    assert "--since" not in text  # event-time filtering misses updates/tombstones


@pytest.mark.parametrize(
    "exists,tables",
    [(False, []), (True, []), (True, ["unrelated"]), (True, ["traces"])],
)
def test_absent_or_incomplete_source_is_not_an_empty_success(exists, tables):
    sent = []

    def query(sql, parameters=None, settings=None):
        sent.append(sql)
        if "system.databases" in sql:
            return SimpleNamespace(result_rows=[("old_db",)] if exists else [])
        if "SELECT name FROM system.tables" in sql:
            return SimpleNamespace(result_rows=[(t,) for t in tables])
        pytest.fail("Invalid source reached table inspection or data copy")

    source = migrate.ReadOnlySource(SimpleNamespace(query=query))
    with pytest.raises(migrate.MigrationError, match="source database|required source"):
        migrate.build_plan(
            source,
            object(),
            steps=schema.native_plan(TOPOLOGY),
            source_database="old_db",
            target_database="new_db",
        )
    assert sent


def test_empty_explicit_table_selection_is_not_silently_excluded():
    source = SimpleNamespace(
        query=lambda sql, **k: SimpleNamespace(
            result_rows=[("old_db",)] if "system.databases" in sql else [("traces",)]
        )
    )
    with pytest.raises(migrate.MigrationError, match="required source"):
        migrate.build_plan(
            source,
            object(),
            steps=schema.native_plan(TOPOLOGY),
            source_database="old_db",
            target_database="new_db",
            tables=["spans"],
        )


def test_logical_windows_do_not_repartition_after_source_merges():
    spec = migrate.TableSpec(
        "spans", ("id", "_version"), "id", "latest", "_version", None, None, True
    )
    plan = migrate.MigrationPlan("old_db", "new_db", 24, 1, tables={"spans": spec})
    physical = [4]
    sent = []

    def query(sql, **kwargs):
        sent.append(sql)
        # Real RMT behaviour: count over latest identity selection is stable;
        # count directly over physical parts shrinks when they merge.
        return SimpleNamespace(
            result_rows=[(2 if "LIMIT 1 BY" in sql else physical[0],)]
        )

    source = SimpleNamespace(query=query)
    first = migrate.discover(source, plan)
    physical[0] = 2
    resumed = migrate.discover(source, plan)
    assert first == resumed
    assert first[0].buckets == 2
    assert all("LIMIT 1 BY id" in s for s in sent)


def test_local_mv_rollup_states_split_across_shards_are_not_corruption():
    plan = schema.native_plan(TOPOLOGY)
    alias = next(s for s in plan if s.name == "span_user_rollup")
    mv = next(s for s in plan if s.name == "span_user_rollup_mv")
    assert "TO test_cluster_v1.span_user_rollup_local" in mv.sql
    assert "FROM test_cluster_v1.spans_local" in mv.sql

    def query(sql, parameters=None, settings=None):
        if "system.tables" in sql:
            rows = [(alias.sql.split("ENGINE = ", 1)[1],)]
        elif "system.columns" in sql:
            rows = [("project_id",), ("end_user_id",)]
        elif sql.startswith("SELECT _shard_num"):
            rows = [(1, 30), (2, 30), (3, 30)]
        elif sql.startswith("SELECT count() FROM (SELECT 1"):
            rows = [(1,)]
        else:
            rows = [("one-project", 90, 1, 3)]
        return SimpleNamespace(result_rows=rows)

    result = health.diagnose_skew(
        SimpleNamespace(query=query), TOPOLOGY, "span_user_rollup"
    )
    assert result.verdict == "balanced"
    assert result.key_class == "local_mv"
    assert result.split_keys == 1  # retained as information, not hidden
    assert "merge" in " ".join(result.explanation).lower()


@pytest.mark.parametrize(
    "divergence",
    ["role_grants", "user_defaults", "profile_assignment", "grants", "auth"],
)
def test_principal_configuration_assignments_must_match_on_every_node(divergence):
    topology = schema.ClusterTopology("db1", "c1", "/c1", shards=1, replicas=2)
    profile = {**apply.read_profile(), "readonly": "1"}

    def query(sql, parameters=None, settings=None):
        if "system.settings_profile_elements" in sql:
            rows = [
                (host, None, None, "strict_reader", key, val, None, None, None, None)
                for host in ("h1", "h2")
                for key, val in profile.items()
            ]
        elif "system.users" in sql and sql.startswith("SELECT hostName(), name FROM"):
            rows = [("h1", "reader"), ("h2", "reader")]
        elif "system.role_grants" in sql:
            assert "granted_role_is_default" in sql and "role_name" in sql
            rows = [
                (h, "reader", None, "strict_reader", 1, 0)
                for h in ("h1", "h2")
                if h != "h2" or divergence != "role_grants"
            ]
        elif "system.settings_profiles" in sql:
            assert all(
                k in sql for k in ("apply_to_all", "apply_to_list", "apply_to_except")
            )
            rows = [
                (
                    h,
                    "reader_profile",
                    0,
                    []
                    if h == "h2" and divergence == "profile_assignment"
                    else ["strict_reader"],
                    [],
                )
                for h in ("h1", "h2")
            ]
        elif "system.grants" in sql:
            assert "is_partial_revoke" in sql and "grant_option" in sql
            rows = [
                (h, None, "strict_reader", "SELECT", "db1", None, None, 0, 0)
                for h in ("h1", "h2")
                if h != "h2" or divergence != "grants"
            ]
        elif "auth_params" in sql:
            assert "SHA256" in sql
            rows = [
                (
                    h,
                    "reader",
                    ["sha256_password"],
                    "other-digest" if h == "h2" and divergence == "auth" else "digest",
                    ["::/0"],
                    [],
                    [],
                    [],
                )
                for h in ("h1", "h2")
            ]
        else:
            assert all(
                k in sql
                for k in (
                    "default_roles_all",
                    "default_roles_list",
                    "default_roles_except",
                )
            )
            rows = [
                (
                    h,
                    "reader",
                    0,
                    []
                    if h == "h2" and divergence == "user_defaults"
                    else ["strict_reader"],
                    [],
                )
                for h in ("h1", "h2")
            ]
        return SimpleNamespace(result_rows=rows)

    def connect(principal):
        return SimpleNamespace(
            query=lambda *a, **kw: SimpleNamespace(result_rows=list(profile.items())),
            close=lambda: None,
        )

    with pytest.raises(apply.ClusterSchemaError, match="differ between cluster nodes"):
        apply.validate_principals(
            SimpleNamespace(query=query),
            topology,
            [apply.Principal("reader", "reader", readonly=True)],
            connect,
            hosts={"h1", "h2"},
        )
