"""Insights report run_count, run_number, and tie-broken previous/next navigation."""

from datetime import UTC, datetime, timedelta

import pytest
from rest_framework import status

from tracer.models.insights import InsightConfig, InsightRun
from tracer.views import insights as views

RUNS = "/tracer/insights/runs/"
CONFIGS = "/tracer/insights/configs/"


@pytest.fixture(autouse=True)
def insight_enabled(monkeypatch):
    from tfc.capabilities import service as capability_service
    from tfc.capabilities.service import CapabilityDecision

    monkeypatch.setattr(capability_service, "_configured", True)
    monkeypatch.setattr(
        capability_service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(views, "_start", lambda run: None)
    monkeypatch.setattr(views, "_spend", lambda *a: True)


def _make_config(project, user):
    return InsightConfig.objects.create(
        organization=project.organization,
        workspace=project.workspace,
        project=project,
        created_by=user,
        name="Long-running report",
        unit="sessions",
        lens="failures",
        question="Where is the agent failing?",
    )


def _seed_runs(config, count, *, same_timestamp=False):
    base = datetime(2026, 10, 1, 10, 0, tzinfo=UTC)
    created = []
    for i in range(count):
        run = InsightRun.objects.create(
            organization=config.organization,
            workspace=config.workspace,
            project=config.project,
            config=config,
            status="completed",
            unit=config.unit,
            population_size=10,
            sample_size=10,
            analysed_count=10,
        )
        ts = base if same_timestamp else base + timedelta(minutes=i)
        InsightRun.objects.filter(pk=run.pk).update(created_at=ts, finished_at=ts)
        run.refresh_from_db()
        created.append(run)
    return created


@pytest.mark.django_db
def test_config_detail_and_run_detail_report_full_run_count_beyond_50(
    auth_client, observe_project, user
):
    config = _make_config(observe_project, user)
    seeded = _seed_runs(config, 55)

    # Config list does not include run_count.
    list_resp = auth_client.get(CONFIGS, {"project_id": str(observe_project.id)})
    assert list_resp.status_code == status.HTTP_200_OK
    listed = next(
        c for c in list_resp.json()["result"]["configs"] if c["id"] == str(config.id)
    )
    assert "run_count" not in listed

    # Config detail caps runs at 50 but returns full run_count == 55.
    detail_resp = auth_client.get(f"{CONFIGS}{config.id}/")
    assert detail_resp.status_code == status.HTTP_200_OK
    detail = detail_resp.json()["result"]
    assert len(detail["runs"]) == views.REPORT_HISTORY_LIMIT
    assert detail["run_count"] == 55

    # Oldest run (outside newest 50) reports run_number == 1 and run_count == 55.
    oldest_resp = auth_client.get(f"{RUNS}{seeded[0].id}/")
    assert oldest_resp.status_code == status.HTTP_200_OK
    oldest = oldest_resp.json()["result"]
    assert oldest["run_number"] == 1
    assert oldest["run_count"] == 55
    assert oldest["previous_run_id"] is None
    assert oldest["next_run_id"] == str(seeded[1].id)

    # 51st-newest run (index 4) reports run_number == 5 and both neighbors.
    fifth_resp = auth_client.get(f"{RUNS}{seeded[4].id}/")
    assert fifth_resp.status_code == status.HTTP_200_OK
    fifth = fifth_resp.json()["result"]
    assert fifth["run_number"] == 5
    assert fifth["run_count"] == 55
    assert fifth["previous_run_id"] == str(seeded[3].id)
    assert fifth["next_run_id"] == str(seeded[5].id)

    # Newest run reports run_number == 55 and next_run_id is None.
    newest_resp = auth_client.get(f"{RUNS}{seeded[-1].id}/")
    assert newest_resp.status_code == status.HTTP_200_OK
    newest = newest_resp.json()["result"]
    assert newest["run_number"] == 55
    assert newest["run_count"] == 55
    assert newest["next_run_id"] is None

    # DELETE marks all 55 runs deleted, matching run_count.
    del_resp = auth_client.delete(f"{CONFIGS}{config.id}/")
    assert del_resp.status_code == status.HTTP_200_OK
    deleted_count = InsightRun.all_objects.filter(config=config, deleted=True).count()
    assert deleted_count == detail["run_count"] == 55


@pytest.mark.django_db
def test_tied_created_at_previous_run_id_walk_matches_history_order(
    auth_client, observe_project, user
):
    config = _make_config(observe_project, user)
    _seed_runs(config, 4, same_timestamp=True)

    detail_resp = auth_client.get(f"{CONFIGS}{config.id}/")
    assert detail_resp.status_code == status.HTTP_200_OK
    history_ids = [r["id"] for r in detail_resp.json()["result"]["runs"]]
    assert len(history_ids) == 4

    visited = []
    current_id = history_ids[0]
    while current_id is not None:
        visited.append(current_id)
        resp = auth_client.get(f"{RUNS}{current_id}/")
        assert resp.status_code == status.HTTP_200_OK
        body = resp.json()["result"]
        assert body["run_count"] == 4
        assert body["run_number"] == 4 - len(visited) + 1
        current_id = body["previous_run_id"]

    assert visited == history_ids
