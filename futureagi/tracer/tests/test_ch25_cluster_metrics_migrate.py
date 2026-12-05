"""Migration inventory for the pinned 028 -> 029 -> 030 metrics stack (offline).

Real preservation, partial-copy refusal and restart tests live in
``test_ch25_cluster_metrics_migrate_clickhouse.py``.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.services.clickhouse.v2 import cluster_schema as schema

FIXTURES = Path(__file__).parent / "fixtures" / "cluster_metrics_43d15fe7"
METRIC_TABLES = {
    "derived_metric_inputs",
    "derived_metric_results",
    "derived_metric_commits",
}
TOPOLOGY = schema.ClusterTopology("new_db", "test_cluster", "/tests/metrics")


@pytest.mark.parametrize("selected", [None, ["spans"], sorted(METRIC_TABLES)])
def test_combined_plan_keeps_full_and_selected_migrations_usable(monkeypatch, selected):
    steps = schema.native_plan(TOPOLOGY, schema_dir=FIXTURES)
    assert {s.key.split("/", 1)[0][:3] for s in steps} >= {"028", "029", "030"}
    names = {s.name for s in steps if s.engine == "Distributed"}

    def query(sql, **kwargs):
        if "system.databases" in sql:
            rows = [("old_db",)]
        elif "SELECT name FROM system.tables" in sql:
            rows = [(name,) for name in names]
        else:
            rows = []  # empty tables; this test checks planning, not SQL execution
        return SimpleNamespace(result_rows=rows)

    def inspect(source, target, source_db, target_db, name, *, mv_sources):
        project, time = migrate.TABLE_SPECS[name]
        return migrate.TableSpec(
            name, ("id",), "id", "all", None, project, time, name in mv_sources
        )

    monkeypatch.setattr(migrate, "inspect_table", inspect)
    monkeypatch.setattr(migrate, "storage_incarnation", lambda client, db, names: db)
    client = SimpleNamespace(query=query)
    plan = migrate.build_plan(
        migrate.ReadOnlySource(client),
        client,
        steps=steps,
        source_database="old_db",
        target_database="new_db",
        tables=selected,
    )
    expected = set(selected) if selected else (names - set(plan.excluded))
    assert set(plan.tables) == expected
    assert not METRIC_TABLES & set(plan.excluded)
    assert "derived_metrics" not in plan.tables  # ordinary view, not stored rows
    assert not plan.windows


def test_combined_inventory_covers_every_base_table_without_hiding_unknown_tables():
    steps = schema.native_plan(TOPOLOGY, schema_dir=FIXTURES)
    copy, excluded = migrate.base_tables(steps)
    assert set(copy) == (
        {s.name for s in steps if s.engine == "Distributed"} - set(excluded)
    )
    assert set(copy) <= set(migrate.TABLE_SPECS)
    assert METRIC_TABLES <= set(copy)
    assert not METRIC_TABLES & set(excluded)
    unknown = SimpleNamespace(engine="Distributed", name="unreviewed_records")
    # Even --table spans must refuse a schema with an unreviewed base table.
    with pytest.raises(migrate.MigrationError, match="unreviewed_records"):
        migrate.build_plan(
            object(),
            object(),
            steps=[*steps, unknown],
            source_database="old_db",
            target_database="new_db",
            tables=["spans"],
        )


@pytest.mark.parametrize("name", sorted(METRIC_TABLES))
def test_metrics_copy_whole_project_history_not_event_time_fragments(name):
    assert migrate.TABLE_SPECS[name] == ("project_id", None)
    spec = migrate.TableSpec(
        name,
        ("project_id", "id"),
        "project_id, id",
        "all",
        None,
        *migrate.TABLE_SPECS[name],
        False,
    )
    plan = migrate.MigrationPlan(
        "old_db",
        "new_db",
        24,
        100,
        projects=("one-project",),
        since="2030-01-01 00:00:00",
        until="2030-01-02 00:00:00",
    )
    sql, parameters = migrate._selection(spec, "old_db", plan)
    assert parameters == {"projects": ("one-project",)}
    assert "WHERE `project_id` IN %(projects)s" in sql
    assert "since" not in sql and "until" not in sql


def test_current_packaged_inventory_covers_all_reviewed_base_tables():
    steps = schema.native_plan(TOPOLOGY)
    copy, excluded = migrate.base_tables(steps)
    assert set(copy) == set(migrate.TABLE_SPECS)
    assert {
        "derived_metric_snapshot_units",
        "derived_metric_snapshot_buckets",
        "trajectory_items",
    } <= set(copy)
    assert not METRIC_TABLES.intersection(excluded)
