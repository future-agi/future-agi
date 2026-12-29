"""Regression tests for attaching media artifacts acknowledged after receipt projection."""

from __future__ import annotations

import hashlib
import io
import json
from unittest.mock import MagicMock, patch

import pytest
from rest_framework.test import APIClient

from simulate.models import CallExecution
from simulate.serializers.hosted_harness import HarnessResultReceiptSerializer
from simulate.services.hosted_harness import (
    canonical_digest,
    create_hosted_job,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_artifact,
    ingest_result_receipt,
)
from simulate.tests.test_hosted_harness_channels import _headers as attempt_headers
from simulate.tests.test_hosted_harness_conversation import _payload

pytestmark = pytest.mark.django_db

STORAGE = "simulate.services.hosted_harness_ingestion.get_storage_client"


def _provision_and_begin(organization, workspace):
    job, _ = create_hosted_job(
        organization,
        _payload(),
        idempotency_key="late-media-attach",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    client = APIClient()
    url = f"/simulate/api/harness/attempts/{capability.attempt.id}/scenarios/"
    provision = client.post(
        url,
        {
            "operation": "provision",
            "name": "Synthetic late media",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": "one",
                    "name": "Customer",
                    "situation": "Needs help",
                    "outcome": "Gets help",
                }
            ],
        },
        format="json",
        **attempt_headers(capability),
    )
    assert provision.status_code == 200, provision.content
    result = provision.json()["result"]
    begin = client.post(
        url,
        {
            "operation": "begin",
            "run_test_id": result["run_test_id"],
            "scenario_keys": ["one"],
        },
        format="json",
        **attempt_headers(capability),
    )
    assert begin.status_code == 200, begin.content
    body = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": 1,
        "scenario_key": "one",
        "scenario_id": result["scenarios"][0]["scenario_id"],
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "failure": None,
        "call": {
            "started_at": "2026-01-02T03:04:05Z",
            "ended_at": "2026-01-02T03:04:15Z",
            "duration_ms": 10000,
            "turns": 2,
            "recording_artifacts": [],
        },
    }
    body["digest"] = canonical_digest(body)
    return job, capability, body


def test_late_transcript_and_recording_artifacts_attach_to_projected_call(
    organization, workspace
):
    """Artifacts acknowledged after the scenario receipt is projected must be
    attached to CallExecution without altering the signed receipt."""
    job, capability, body = _provision_and_begin(organization, workspace)
    reg = job.scenario_registrations.get()

    transcript_bytes = json.dumps(
        {
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": "Hi there"},
            ]
        }
    ).encode()
    transcript_sha = hashlib.sha256(transcript_bytes).hexdigest()

    recording_bytes = b"RIFF\x24\x00\x00\x00WAVEfmt "
    recording_sha = hashlib.sha256(recording_bytes).hexdigest()

    storage = MagicMock()
    storage.get_object.return_value.read.return_value = transcript_bytes

    with patch(STORAGE, return_value=storage):
        serializer = HarnessResultReceiptSerializer(data=body)
        serializer.is_valid(raise_exception=True)
        ingest_result_receipt(
            capability.attempt,
            serializer.validated_data,
            digest_body=body,
            replay_usage=False,
        )

        call_before = CallExecution.objects.get(id=reg.call_execution_id)
        before_artifacts = (call_before.call_metadata or {}).get(
            "hosted_harness_artifacts"
        ) or {}
        assert "transcript" not in before_artifacts
        assert "recording_combined" not in before_artifacts

        # Late transcript upload acknowledged after receipt projection
        ingest_artifact(
            capability.attempt,
            digest=transcript_sha,
            kind="transcript",
            size=len(transcript_bytes),
            stream=io.BytesIO(transcript_bytes),
            content_type="application/json",
            scenario_key=reg.scenario_key,
        )

        call_after_transcript = CallExecution.objects.get(id=reg.call_execution_id)
        meta_after_transcript = call_after_transcript.call_metadata or {}
        assert "transcript" in (
            meta_after_transcript.get("hosted_harness_artifacts") or {}
        )
        assert call_after_transcript.transcript_available is True

        # Late combined recording upload acknowledged after receipt projection
        ingest_artifact(
            capability.attempt,
            digest=recording_sha,
            kind="recording_combined",
            size=len(recording_bytes),
            stream=io.BytesIO(recording_bytes),
            content_type="audio/wav",
            scenario_key=reg.scenario_key,
        )

        call_after_recording = CallExecution.objects.get(id=reg.call_execution_id)
        meta_after_recording = call_after_recording.call_metadata or {}
        artifacts_map = meta_after_recording.get("hosted_harness_artifacts") or {}
        assert "transcript" in artifacts_map
        assert "recording_combined" in artifacts_map
        assert call_after_recording.recording_available is True
        assert bool(call_after_recording.recording_url)
