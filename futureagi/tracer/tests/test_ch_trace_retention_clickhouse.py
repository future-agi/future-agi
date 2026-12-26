"""Trace retention against a real ClickHouse: drops, deletes and what stays."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from functools import partial

import pytest
from django.db import OperationalError
from django.db.models.query import QuerySet

from accounts.models import Organization
from conftest import _ch_test_native_client, _ch_test_owned_database
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.trace import RetentionPendingTrace, Trace
from tracer.services.clickhouse.v2.retention import TABLES_BY_NAME, execute, run

NOW = datetime(2026, 12, 15, 12, tzinfo=UTC)


@pytest.fixture
def ch():
    with _ch_test_owned_database("test_ch_trace_retention_") as database:
        with _ch_test_native_client(database=database) as client:
            # Partition keys, key types and a projection as in the v2 schema.
            client.execute(
                "CREATE TABLE spans (project_id UUID, org_id Nullable(UUID), "
                "trace_id String, id String, start_time DateTime64(6, 'UTC'), "
                "is_deleted UInt8 DEFAULT 0, _version UInt64 DEFAULT 1, "
                "PROJECTION by_time (SELECT * ORDER BY start_time)) "
                "ENGINE = MergeTree PARTITION BY toDate(start_time) "
                "ORDER BY (project_id, start_time)"
            )
            client.execute(
                "CREATE TABLE traces (id UUID, project_id UUID, "
                "created_at DateTime64(6, 'UTC')) ENGINE = MergeTree "
                "PARTITION BY toYYYYMM(created_at) ORDER BY (project_id, id)"
            )
            yield client


def _project(org, workspace, *, deleted=False):
    return Project.objects.create(
        name=f"retention {uuid.uuid4().hex[:6]}",
        organization=org,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
        deleted=deleted,
    )


def _counts(ch, table):
    return dict(
        ch.execute(
            f"SELECT _partition_id, count() FROM {table} "
            "GROUP BY _partition_id ORDER BY _partition_id"
        )
    )


def _parts(ch, table):
    return {
        row[0]
        for row in ch.execute(
            "SELECT DISTINCT partition_id FROM system.parts "
            "WHERE database = currentDatabase() AND table = %(t)s AND active",
            {"t": table},
        )
    }


@pytest.mark.integration
@pytest.mark.django_db
def test_policy_run_drops_and_deletes_only_expired_rows(
    ch, settings, organization, workspace
):
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    short = _project(organization, workspace)
    # A soft-deleted project still has an organization and a window.
    long_org = Organization.objects.create(name="Retention long")
    long = _project(long_org, workspace, deleted=True)
    unknown = uuid.uuid4()
    windows = {str(organization.id): 30, str(long_org.id): 365}

    pg_expired_drop = Trace.no_workspace_objects.create(project=short, name="drop")
    pg_imported_old_start = Trace.no_workspace_objects.create(
        project=short, name="imported-old-start"
    )
    pg_spanning_kept = Trace.no_workspace_objects.create(
        project=short, name="spanning-kept"
    )
    pg_expired_delete = Trace.no_workspace_objects.create(project=short, name="delete")
    pg_long_kept = Trace.no_workspace_objects.create(project=long, name="long-kept")
    pg_fresh_kept = Trace.no_workspace_objects.create(project=short, name="fresh-kept")
    for trace_obj, created_at in (
        (pg_expired_drop, datetime(2026, 11, 1, 1, tzinfo=UTC)),
        # Recent arrival time (auto_now_add style), old span start_time:
        (pg_imported_old_start, datetime(2026, 12, 14, 1, tzinfo=UTC)),
        # Created inside the dropped partition, but still has a span in 20261210:
        (pg_spanning_kept, datetime(2026, 11, 1, 2, tzinfo=UTC)),
        (pg_expired_delete, datetime(2026, 11, 2, 1, tzinfo=UTC)),
        (pg_long_kept, datetime(2026, 11, 2, 3, tzinfo=UTC)),
        (pg_fresh_kept, datetime(2026, 12, 10, 1, tzinfo=UTC)),
    ):
        Trace.no_workspace_objects.filter(pk=trace_obj.pk).update(created_at=created_at)

    def span(project, trace_id, when, org=None, *, is_deleted=0, version=1):
        return (project, org, str(trace_id), uuid.uuid4().hex, when, is_deleted, version)

    ch.execute(
        "INSERT INTO spans "
        "(project_id, org_id, trace_id, id, start_time, is_deleted, _version) VALUES",
        [
            span(short.id, pg_expired_drop.id, datetime(2026, 11, 1, 1), organization.id),
            span(short.id, pg_imported_old_start.id, datetime(2026, 11, 1, 2)),
            span(short.id, pg_spanning_kept.id, datetime(2026, 11, 1, 3), organization.id),
            span(short.id, pg_expired_delete.id, datetime(2026, 11, 2, 1), organization.id),
            span(short.id, uuid.uuid4(), datetime(2026, 11, 2, 2)),  # NULL org_id
            span(long.id, pg_long_kept.id, datetime(2026, 11, 2, 3), long_org.id),
            span(unknown, uuid.uuid4(), datetime(2026, 11, 2, 4)),
            span(short.id, pg_fresh_kept.id, datetime(2026, 12, 10, 1), organization.id),
            span(short.id, pg_spanning_kept.id, datetime(2026, 12, 10, 2), organization.id),
        ],
    )
    ch.execute(
        "INSERT INTO traces (id, project_id, created_at) VALUES",
        [
            (pg_fresh_kept.id, short.id, datetime(2026, 10, 5)),
            (uuid.uuid4(), short.id, datetime(2026, 10, 20)),
            (pg_long_kept.id, long.id, datetime(2026, 10, 5)),
            (uuid.uuid4(), short.id, datetime(2026, 12, 1)),
        ],
    )
    tables = [TABLES_BY_NAME["spans"], TABLES_BY_NAME["traces"]]
    common = {
        "client": ch,
        "now": NOW,
        "mode": "policy",
        "resolver": windows.__getitem__,
        "cluster": "",
        "max_bytes": 1024**3,
        "tables": tables,
    }

    check = run(apply=False, **common)
    assert [(a["table"], a["partition"], a["action"]) for a in check["actions"]] == [
        ("spans", "20261101", "drop"),
        ("spans", "20261102", "delete"),
        ("traces", "202610", "delete"),
    ]
    assert check["unknown_projects"] == 1
    assert _counts(ch, "spans") == {"20261101": 3, "20261102": 4, "20261210": 2}
    assert Trace.all_objects.get(pk=pg_expired_drop.pk).deleted is False

    summary = run(apply=True, executor=partial(execute, poll_seconds=0.2), **common)
    assert summary["applied"] == 3 and summary["stopped"] is None
    assert summary["pg_traces_deleted"] == 3
    assert Trace.all_objects.get(pk=pg_expired_drop.pk).deleted is True
    assert Trace.all_objects.get(pk=pg_imported_old_start.pk).deleted is True
    assert Trace.all_objects.get(pk=pg_expired_delete.pk).deleted is True
    assert Trace.all_objects.get(pk=pg_spanning_kept.pk).deleted is False
    assert Trace.all_objects.get(pk=pg_long_kept.pk).deleted is False
    assert Trace.all_objects.get(pk=pg_fresh_kept.pk).deleted is False
    assert RetentionPendingTrace.objects.count() == 0
    assert "20261101" not in _parts(ch, "spans")
    assert _counts(ch, "spans") == {"20261102": 2, "20261210": 2}
    assert {
        str(p)
        for (p,) in ch.execute(
            "SELECT project_id FROM spans WHERE _partition_id = '20261102'"
        )
    } == {str(long.id), str(unknown)}
    assert _counts(ch, "traces") == {"202610": 1, "202612": 1}
    assert ch.execute(
        "SELECT project_id FROM traces WHERE _partition_id = '202610'"
    ) == [(long.id,)]

    # A second run finds nothing left to do.
    assert run(apply=False, **common)["actions"] == []


@pytest.mark.integration
@pytest.mark.django_db
def test_traces_table_alone_and_tombstoned_kept_span_and_pg_failure_recovery(
    ch, settings, organization, workspace, monkeypatch
):
    settings.TRACE_RETENTION_GRACE_DAYS = 0
    project = _project(organization, workspace)
    windows = {str(organization.id): 30}

    traces_only_trace = Trace.no_workspace_objects.create(
        project=project, name="traces-only"
    )
    tombstoned_kept_trace = Trace.no_workspace_objects.create(
        project=project, name="tombstoned-kept"
    )
    recovered_trace = Trace.no_workspace_objects.create(
        project=project, name="recovered-after-pg-fail"
    )
    tombstoned_span_id = uuid.uuid4().hex
    tombstoned_time = datetime(2026, 12, 10, 1)

    ch.execute(
        "INSERT INTO traces (id, project_id, created_at) VALUES",
        [(traces_only_trace.id, project.id, datetime(2026, 10, 5))],
    )
    ch.execute(
        "INSERT INTO spans "
        "(project_id, org_id, trace_id, id, start_time, is_deleted, _version) VALUES",
        [
            (
                project.id,
                organization.id,
                str(traces_only_trace.id),
                uuid.uuid4().hex,
                datetime(2026, 12, 10, 1),
                0,
                1,
            ),
            (
                project.id,
                organization.id,
                str(tombstoned_kept_trace.id),
                uuid.uuid4().hex,
                datetime(2026, 11, 1, 1),
                0,
                1,
            ),
            # Tombstoned span in a kept partition does not count as live.
            (
                project.id,
                organization.id,
                str(tombstoned_kept_trace.id),
                tombstoned_span_id,
                tombstoned_time,
                0,
                10,
            ),
            (
                project.id,
                organization.id,
                str(tombstoned_kept_trace.id),
                tombstoned_span_id,
                tombstoned_time,
                1,
                20,
            ),
            (
                project.id,
                organization.id,
                str(recovered_trace.id),
                uuid.uuid4().hex,
                datetime(2026, 11, 1, 2),
                0,
                1,
            ),
        ],
    )

    # Removing from traces alone must not retire Postgres traces.
    traces_summary = run(
        apply=True,
        client=ch,
        now=NOW,
        mode="policy",
        resolver=windows.__getitem__,
        cluster="",
        max_bytes=1024**3,
        tables=[TABLES_BY_NAME["traces"]],
        executor=partial(execute, poll_seconds=0.2),
    )
    assert traces_summary["applied"] == 1
    assert traces_summary["pg_traces_deleted"] == 0
    assert Trace.all_objects.get(pk=traces_only_trace.pk).deleted is False

    # Fail Postgres Trace.update once after the ClickHouse spans partition drop.
    original_update = QuerySet.update
    failed_once = {"triggered": False}

    def fail_trace_update_once(queryset, **kwargs):
        if queryset.model is Trace and not failed_once["triggered"]:
            failed_once["triggered"] = True
            raise OperationalError("simulated postgres outage")
        return original_update(queryset, **kwargs)

    common_spans = {
        "client": ch,
        "now": NOW,
        "mode": "policy",
        "resolver": windows.__getitem__,
        "cluster": "",
        "max_bytes": 1024**3,
        "tables": [TABLES_BY_NAME["spans"]],
        "executor": partial(execute, poll_seconds=0.2),
    }
    with monkeypatch.context() as patcher:
        patcher.setattr(QuerySet, "update", fail_trace_update_once)
        with pytest.raises(OperationalError, match="simulated postgres outage"):
            run(apply=True, **common_spans)

    assert "20261101" not in _parts(ch, "spans")
    assert Trace.all_objects.get(pk=recovered_trace.pk).deleted is False
    assert Trace.all_objects.get(pk=tombstoned_kept_trace.pk).deleted is False
    assert RetentionPendingTrace.objects.count() == 2

    # Second --apply plans nothing in ClickHouse but finishes pending PG deletes.
    recovery = run(apply=True, **common_spans)
    assert recovery["applied"] == 0
    assert recovery["pg_traces_deleted"] == 2
    assert RetentionPendingTrace.objects.count() == 0
    assert Trace.all_objects.get(pk=recovered_trace.pk).deleted is True
    assert Trace.all_objects.get(pk=tombstoned_kept_trace.pk).deleted is True
    assert Trace.all_objects.get(pk=traces_only_trace.pk).deleted is False


@pytest.mark.integration
def test_delete_with_more_project_ids_than_the_default_query_size(ch):
    # About 10k inlined UUIDs, well past the 256 KiB default max_query_size.
    expired = [str(uuid.uuid4()) for _ in range(10_000)]
    kept = str(uuid.uuid4())
    ch.execute(
        "INSERT INTO traces (id, project_id, created_at) VALUES",
        [(uuid.uuid4(), p, datetime(2026, 1, 5)) for p in [*expired, kept]],
    )
    orgs = dict.fromkeys(expired, "short") | {kept: "long"}
    summary = run(
        apply=True,
        client=ch,
        now=NOW,
        mode="policy",
        resolver={"short": 30, "long": 3650}.__getitem__,
        project_orgs=lambda ids: {p: orgs[p] for p in ids if p in orgs},
        cluster="",
        max_bytes=1024**3,
        tables=[TABLES_BY_NAME["traces"]],
        executor=partial(execute, poll_seconds=0.2),
        pg_stager=lambda _client, _action: 0,
        pg_drainer=lambda _client, **_kw: 0,
    )
    assert summary["applied"] == 1 and summary["stopped"] is None
    assert ch.execute("SELECT toString(project_id) FROM traces") == [(kept,)]
