from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from simulate.models import HostedHarnessJob
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload


@pytest.mark.django_db
def test_offline_begin_sees_job_committed_after_the_attempt_was_loaded(
    organization, monkeypatch
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="offline-begin-current-job"
    )
    stale_job = HostedHarnessJob.no_workspace_objects.get(id=job.id)
    # Provisioning commits after the attempt (and its cached job) was loaded.
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        current_stage="provisioned"
    )

    request_path = "/work/outbound-spool/control/one.request.json"
    response_path = "/work/outbound-spool/control/one.response.json"
    request = {
        "job_id": str(job.id),
        "attempt_id": "attempt-1",
        "attempt_number": 1,
        "payload": {"operation": "begin"},
    }
    uploads = {}

    def download(path, timeout=None):
        if path == request_path:
            return json.dumps(request).encode()
        raise FileNotFoundError(path)

    sandbox = SimpleNamespace(
        process=SimpleNamespace(
            exec=lambda *args, **kwargs: SimpleNamespace(
                exit_code=0, result=request_path
            )
        ),
        fs=SimpleNamespace(
            download_file=download,
            upload_file=lambda body, path: uploads.__setitem__(path, body),
        ),
    )
    attempt = SimpleNamespace(
        id="attempt-1", job_id=job.id, attempt_number=1, job=stale_job
    )
    seen = []

    def fake_begin(actual_attempt, payload):
        seen.append(actual_attempt.job.current_stage)
        return {"result": {"accepted": True}}

    monkeypatch.setattr("simulate.services.hosted_harness.begin_scenarios", fake_begin)

    HostedHarnessGateway._sync_offline_control(attempt, sandbox)

    assert seen == ["provisioned"]
    assert json.loads(uploads[response_path]) == {"result": {"accepted": True}}
