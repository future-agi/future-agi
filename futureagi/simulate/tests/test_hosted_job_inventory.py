from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import HostedHarnessJob
from simulate.services import harness_provider


@pytest.mark.django_db
def test_inventory_cursor_reaches_oldest_job_after_a_new_insert(
    user, workspace, monkeypatch
):
    jobs = HostedHarnessJob.no_workspace_objects

    def job(space):
        return HostedHarnessJob(
            organization=user.organization,
            workspace=space,
            run_id=uuid4(),
            idempotency_key=str(uuid4()),
            payload={},
            seed=1,
            scenario_count=1,
            max_artifact_bytes=1,
            deadline_at=timezone.now(),
        )

    seeded = jobs.bulk_create([job(workspace) for _ in range(101)])
    ids = [one.pk for one in seeded]
    jobs.filter(pk__in=ids).update(created_at=timezone.now())
    jobs.bulk_create([job(None)])  # Not in the requested workspace.
    provider = harness_provider.HostedHarnessProvider()
    request = SimpleNamespace(
        user=user,
        organization=user.organization,
        workspace=workspace,
        query_params={},
    )
    monkeypatch.setattr(
        harness_provider, "serialize_job", lambda row, **kw: {"detail": str(row.id)}
    )
    legacy = provider.list(request).data
    assert len(legacy) == 100 and "detail" in legacy[0]

    request.query_params = {"page_size": "100"}
    first = provider.list(request).data
    assert isinstance(first, dict), "paged inventory needs a continuation cursor"
    assert len(first["results"]) == 100
    assert "detail" not in first["results"][0]
    jobs.bulk_create([job(workspace)])
    request.query_params["cursor"] = first["next_cursor"]
    second = provider.list(request).data
    assert second["next_cursor"] is None
    assert [str(row["id"]) for row in first["results"] + second["results"]] == sorted(
        map(str, ids), reverse=True
    )
    for params, code in [
        ({"cursor": "invalid"}, "invalid_cursor"),
        ({"page_size": "101"}, "invalid_page_size"),
    ]:
        request.query_params = params
        response = provider.list(request)
        assert response.status_code == 400
        assert response.data["status"] is False
        assert response.data["code"] == code
