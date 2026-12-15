"""Regression tests proving refused or superseded hosted harness artifact uploads leave no stored object."""

from __future__ import annotations

import hashlib
import io
import uuid
from unittest.mock import patch

import pytest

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

pytestmark = pytest.mark.django_db(transaction=True)


class _InMemoryStorage:
    def __init__(self, *, on_first_put=None):
        self.objects: dict[str, bytes] = {}
        self.put_keys: list[str] = []
        self.removed_keys: list[str] = []
        self._on_first_put = on_first_put
        self._first_put_fired = False

    def stat_object(self, _bucket, key):
        if key not in self.objects:
            raise FileNotFoundError(key)
        return {"size": len(self.objects[key])}

    def put_object(self, *, bucket_name, object_name, data, length, content_type):
        self.put_keys.append(object_name)
        self.objects[object_name] = data.read(length)
        if not self._first_put_fired and self._on_first_put is not None:
            self._first_put_fired = True
            self._on_first_put()

    def remove_object(self, _bucket, key):
        self.removed_keys.append(key)
        self.objects.pop(key, None)


def _make_job_and_attempt(organization, workspace, *, max_artifact_bytes=1024):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key=f"artifact-staging-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        max_artifact_bytes=max_artifact_bytes
    )
    job.refresh_from_db()
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    return job, capability.attempt


def test_refused_over_budget_publication_leaves_no_object_in_storage(
    organization, workspace
):
    job, attempt = _make_job_and_attempt(
        organization, workspace, max_artifact_bytes=120
    )
    payload = b'{"messages": [{"role": "user", "content": "over-budget-payload"}]}'
    digest = hashlib.sha256(payload).hexdigest()

    def _exhaust_budget():
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            uploaded_artifact_bytes=100
        )

    storage = _InMemoryStorage(on_first_put=_exhaust_budget)
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        ingest_artifact(
            attempt,
            digest=digest,
            kind="transcript",
            size=len(payload),
            content_type="application/json",
            scenario_key="s1",
            stream=io.BytesIO(payload),
        )

    assert exc_info.value.code == "artifact_budget_exceeded"
    assert storage.objects == {}
    assert all("/.staging/" in k for k in storage.put_keys)
    assert not HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, sha256=digest
    ).exists()


def test_superseded_attempt_publication_leaves_no_object_in_storage(
    organization, workspace
):
    job, attempt = _make_job_and_attempt(
        organization, workspace, max_artifact_bytes=1024
    )
    payload = b'{"messages": [{"role": "user", "content": "superseded"}]}'
    digest = hashlib.sha256(payload).hexdigest()

    def _supersede_attempt():
        register_attempt(job.id, endpoint_base_url="https://platform.example")

    storage = _InMemoryStorage(on_first_put=_supersede_attempt)
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        ingest_artifact(
            attempt,
            digest=digest,
            kind="transcript",
            size=len(payload),
            content_type="application/json",
            scenario_key="s1",
            stream=io.BytesIO(payload),
        )

    assert exc_info.value.status_code == 409
    assert storage.objects == {}
    assert all("/.staging/" in k for k in storage.put_keys)
    assert not HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, sha256=digest
    ).exists()


def test_accepted_publication_promotes_to_content_address_and_cleans_staging(
    organization, workspace
):
    job, attempt = _make_job_and_attempt(
        organization, workspace, max_artifact_bytes=1024
    )
    payload = b'{"messages": [{"role": "user", "content": "accepted"}]}'
    digest = hashlib.sha256(payload).hexdigest()
    storage = _InMemoryStorage()

    with patch(
        "simulate.services.hosted_harness_ingestion.get_storage_client",
        return_value=storage,
    ):
        artifact, created = ingest_artifact(
            attempt,
            digest=digest,
            kind="transcript",
            size=len(payload),
            content_type="application/json",
            scenario_key="s1",
            stream=io.BytesIO(payload),
        )

    assert created is True
    assert list(storage.objects.keys()) == [artifact.object_key]
    assert storage.objects[artifact.object_key] == payload
    assert "/.staging/" not in artifact.object_key
    assert len(storage.removed_keys) == 1
    assert "/.staging/" in storage.removed_keys[0]


def test_promotion_storage_failure_compensates_db_row_bytes_and_cleans_staging(
    organization, workspace
):
    job, attempt = _make_job_and_attempt(
        organization, workspace, max_artifact_bytes=1024
    )
    payload = b'{"messages": [{"role": "user", "content": "fail-promote"}]}'
    digest = hashlib.sha256(payload).hexdigest()

    class _FailOnPromoteStorage(_InMemoryStorage):
        def put_object(self, *, bucket_name, object_name, data, length, content_type):
            if "/.staging/" not in object_name:
                raise RuntimeError("simulated storage outage during promotion")
            super().put_object(
                bucket_name=bucket_name,
                object_name=object_name,
                data=data,
                length=length,
                content_type=content_type,
            )

    storage = _FailOnPromoteStorage()
    with (
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        pytest.raises(RuntimeError, match="simulated storage outage"),
    ):
        ingest_artifact(
            attempt,
            digest=digest,
            kind="transcript",
            size=len(payload),
            content_type="application/json",
            scenario_key="s1",
            stream=io.BytesIO(payload),
        )

    job.refresh_from_db()
    attempt.refresh_from_db()
    assert storage.objects == {}
    assert len(storage.removed_keys) == 1
    assert "/.staging/" in storage.removed_keys[0]
    assert not HostedHarnessArtifact.no_workspace_objects.filter(
        job=job, sha256=digest
    ).exists()
    assert job.uploaded_artifact_bytes == 0
    assert attempt.uploaded_artifact_bytes == 0
