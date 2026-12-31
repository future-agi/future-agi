"""One hundred frozen snapshots on TrajectDB: bounded, resumable erasure of a
user and then of the whole organization, every stored version included.

The spans, the metric, its live values and the first snapshot come from the
production writers. ``Lab`` is the project under test of the live Metrics suite.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from tracer.models.derived_metric import DerivedMetricRun, MetricErasureRequest
from tracer.services.derived_metrics import erasure, schema_install
from tracer.services.derived_metrics.storage import (
    SNAPSHOT_COMMITS,
    SNAPSHOT_INPUTS,
    SNAPSHOT_RESULTS,
)
from tracer.services.derived_metrics.tests import (
    test_derived_metrics_trajectdb_live as live,
)
from tracer.services.trajectdb.client import get_trajectdb_client

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

SNAPSHOTS = 100
# One conversation each; the first is the erased user's.
LATENCIES = (100, 200, 400, 600)


@pytest.fixture
def lab(settings: Any) -> live.Lab:
    settings.METRICS_ENABLED = 1
    settings.METRICS_MAX_CONCURRENT_PROJECTS = 1
    # Keeps everything, so only an erasure removes a row.
    settings.METRICS_RETENTION_DAYS_PROVIDER = f"{live.__name__}.retention_days"
    assert schema_install.main(["--apply"]) == 0
    return live.Lab(
        SimpleNamespace(app=get_trajectdb_client(), admin=get_trajectdb_client("admin"))
    )


def _copy_rows(
    table: Any, where: str, params: dict[str, str], copies: list[dict[str, Any]]
) -> int:
    """Store the rows of ``table`` that match once more for each of ``copies``,
    under its ids. Returns how many match."""
    client = get_trajectdb_client()
    found = client.query(
        f"SELECT * FROM {table.name} WHERE {where}",  # noqa: S608
        params,
    ).as_dicts()
    client.insert_rows(
        table.name,
        [
            {**row, **{name: str(value) for name, value in ids.items()}}
            for ids in copies
            for row in found
        ],
    )
    return len(found)


def _copy_snapshot(first: DerivedMetricRun, copies: int) -> None:
    """Historical captures with the stored rows of ``first``. The capture path
    itself is tested on its own; every deletion and recomputation here is the
    real worker's."""
    runs = [
        DerivedMetricRun.objects.create(
            definition=first.definition,
            kind="snapshot",
            supported_grain="conversation",
            window_start=first.window_start,
            window_end=first.window_end,
            as_of=first.as_of,
            captured_at=first.captured_at,
            status="complete",
            snapshot_id=uuid.uuid4(),
            result_id=uuid.uuid4(),
            fingerprint=uuid.uuid4().hex + uuid.uuid4().hex,
            source_manifest=first.source_manifest,
        )
        for _ in range(copies)
    ]
    inputs = _copy_rows(
        SNAPSHOT_INPUTS,
        "snapshot_id = {snapshot:String}",
        {"snapshot": str(first.snapshot_id)},
        [{"snapshot_id": run.snapshot_id} for run in runs],
    )
    of_run = [{"run_id": run.id, "result_id": run.result_id} for run in runs]
    results = _copy_rows(
        SNAPSHOT_RESULTS,
        "run_id = {run:String} AND result_id = {result:String}",
        {"run": str(first.id), "result": str(first.result_id)},
        of_run,
    )
    commits = _copy_rows(
        SNAPSHOT_COMMITS, "run_id = {run:String}", {"run": str(first.id)}, of_run
    )
    assert inputs == len(LATENCIES) and results and commits == 1


def _rows(sql: str, **params: str) -> list[tuple[Any, ...]]:
    return [tuple(row) for row in get_trajectdb_client().query(sql, params).rows]


def test_user_and_organization_erasure_resume_across_100_snapshots(
    lab: live.Lab,
) -> None:
    start = live.yesterday()
    erased, kept = str(uuid.uuid4()), str(uuid.uuid4())
    for index, latency in enumerate(LATENCIES):
        lab.span(
            str(uuid.uuid4()),
            start + index * 2 * live.QUARTER,
            latency_ms=latency,
            user=kept if index else erased,
        )
    metric = lab.metric("average", live.LATENCY)
    lab.settle()
    first = live.snapshot(lab, metric, start)
    _copy_snapshot(first, SNAPSHOTS - 1)
    runs = DerivedMetricRun.objects.filter(definition=first.definition)
    assert runs.count() == SNAPSHOTS

    def overall() -> list[tuple[Any, ...]]:
        return _rows(
            "SELECT value, unit_count FROM derived_metric_results"
            " WHERE metric_id = {metric:String} AND rollup = 'overall'",
            metric=str(metric.id),
        )

    def held_by(user: str) -> tuple[int, int]:
        """Rows that name the user: frozen inputs, and results of any version."""
        ((inputs,),) = _rows(
            "SELECT count() FROM derived_metric_inputs WHERE user_id = {u:String}",
            u=user,
        )
        ((results,),) = _rows(
            "SELECT count() FROM derived_metric_results"
            " WHERE metric_id = {metric:String} AND group_key = {u:String}",
            metric=str(metric.id),
            u=user,
        )
        return inputs, results

    assert overall() == [(pytest.approx(sum(LATENCIES) / 4), 4)] * SNAPSHOTS
    # Every snapshot holds the user before the erasure, so none of it is vacuous.
    assert held_by(erased) == (SNAPSHOTS, SNAPSHOTS)

    for scope, subjects, removed, value, units in [
        ("users", [erased], 1, 400.0, 3),
        ("organization", [], 4, None, 0),
    ]:
        request = erasure.erase_metric_data(
            organization_id=lab.organization.id,
            project_id=lab.project.id if scope == "users" else None,
            scope_kind=scope,
            subject_ids=subjects,
        )
        passes = 0
        for _ in range(10):
            done = erasure.process_erasure(request.id)
            passes += 1
            if done:
                break
            redacted = runs.filter(
                removed_unit_count=removed, changed_at__isnull=False
            ).count()
            # Ten children per pass, never an unbounded job; each pass goes on
            # where the one before it stopped.
            assert redacted == 10 * passes
        assert done and passes == 10
        assert (
            runs.filter(
                removed_unit_count=removed, changed_at__isnull=False, status="complete"
            ).count()
            == SNAPSHOTS
        )
        expected = value if value is None else pytest.approx(value)
        assert overall() == [(expected, units)] * SNAPSHOTS
        assert held_by(erased) == (0, 0)
        request.refresh_from_db()
        assert request.status == "done"
        assert set(request.receipts) == set(MetricErasureRequest.Store.values)
        # A repeated delivery must neither subtract again nor add result versions.
        assert erasure.process_erasure(request.id)
        assert runs.filter(removed_unit_count=removed).count() == SNAPSHOTS
        assert overall() == [(expected, units)] * SNAPSHOTS

    assert held_by(kept) == (0, 0)
    assert _rows(
        "SELECT count() FROM derived_metric_inputs WHERE org_id = {org:String}",
        org=str(lab.organization.id),
    ) == [(0,)]
