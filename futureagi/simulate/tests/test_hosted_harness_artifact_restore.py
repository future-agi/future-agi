from __future__ import annotations

import hashlib
import io
import json
from unittest.mock import MagicMock, Mock, patch

import pytest
from minio.error import S3Error

from simulate.models import (
    HostedHarnessArtifact,
    HostedHarnessAttempt,
    HostedHarnessJob,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import ingest_artifact
from simulate.tests.test_hosted_harness_conversation import _payload

pytestmark = pytest.mark.django_db

STORAGE = "simulate.services.hosted_harness_ingestion.get_storage_client"
CONTENT = json.dumps({"messages": [{"role": "user", "content": "Hello"}]}).encode()
DIGEST = hashlib.sha256(CONTENT).hexdigest()


@pytest.fixture
def capability(organization, workspace):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="artifact-restore",
        workspace=workspace,
    )
    return register_attempt(job.id, endpoint_base_url="https://platform.example")


def _upload(capability, storage, content=CONTENT):
    with patch(STORAGE, return_value=storage):
        return ingest_artifact(
            capability.attempt,
            digest=hashlib.sha256(content).hexdigest(),
            kind="transcript",
            size=len(content),
            stream=io.BytesIO(content),
            content_type="application/json",
            scenario_key="one",
        )


def _missing():
    return S3Error(Mock(), "NoSuchKey", "gone", "r", "q", "h")


def test_same_digest_upload_restores_a_missing_object(capability):
    first, created = _upload(capability, MagicMock())
    assert created
    job = HostedHarnessJob.no_workspace_objects.get(id=capability.attempt.job_id)
    job_bytes = job.uploaded_artifact_bytes
    attempt = HostedHarnessAttempt.no_workspace_objects.get(id=capability.attempt.id)
    attempt_bytes = attempt.uploaded_artifact_bytes

    storage = MagicMock()
    storage.stat_object.side_effect = _missing()
    again, created = _upload(capability, storage)

    assert not created
    assert again.id == first.id
    storage.put_object.assert_called_once()
    kwargs = storage.put_object.call_args.kwargs
    assert kwargs["object_name"] == first.object_key
    assert kwargs["length"] == len(CONTENT)
    rows = HostedHarnessArtifact.no_workspace_objects.filter(sha256=DIGEST)
    assert rows.count() == 1
    # The row was already counted, so a restore must not count it again.
    job = HostedHarnessJob.no_workspace_objects.get(id=capability.attempt.job_id)
    assert job.uploaded_artifact_bytes == job_bytes
    attempt = HostedHarnessAttempt.no_workspace_objects.get(id=capability.attempt.id)
    assert attempt.uploaded_artifact_bytes == attempt_bytes


def test_same_digest_upload_stores_nothing_when_the_object_exists(capability):
    first, _ = _upload(capability, MagicMock())

    storage = MagicMock()
    again, created = _upload(capability, storage)

    assert not created
    assert again.id == first.id
    storage.stat_object.assert_called_once()
    storage.put_object.assert_not_called()


def test_storage_error_other_than_missing_is_not_treated_as_missing(capability):
    _upload(capability, MagicMock())

    storage = MagicMock()
    storage.stat_object.side_effect = S3Error(
        Mock(), "AccessDenied", "no", "r", "q", "h"
    )
    with pytest.raises(S3Error):
        _upload(capability, storage)
    storage.put_object.assert_not_called()


def test_restore_still_rejects_bytes_that_do_not_match_the_digest(capability):
    _upload(capability, MagicMock())

    storage = MagicMock()
    storage.stat_object.side_effect = _missing()
    with (
        patch(STORAGE, return_value=storage),
        pytest.raises(HostedHarnessError) as error,
    ):
        ingest_artifact(
            capability.attempt,
            digest=DIGEST,
            kind="transcript",
            size=len(CONTENT),
            stream=io.BytesIO(b"x" * len(CONTENT)),
            content_type="application/json",
            scenario_key="one",
        )
    assert error.value.code == "digest_mismatch"
    storage.put_object.assert_not_called()
