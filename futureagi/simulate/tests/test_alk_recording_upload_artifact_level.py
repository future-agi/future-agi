from __future__ import annotations

import json
import uuid
from datetime import timedelta
from unittest.mock import MagicMock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone

from simulate.models import CallExecution, HostedHarnessJob, TestExecution
from simulate.services.alk_simulate_ingestion import (
    HOSTED_HARNESS_RESULT_SINK,
    RECORDINGS_NOT_KEPT_REFUSAL,
    with_result_sink,
)
from simulate.tests.test_alk_simulate_ingestion import ALK_BASE, _start_and_batch

pytest_plugins = ("simulate.tests.test_alk_simulate_ingestion",)


def _attach_harness_job(
    target_run_test, *, artifact_level: str, deleted: bool = False
) -> HostedHarnessJob:
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=target_run_test.organization,
        workspace=target_run_test.workspace,
        run_test=target_run_test,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level=artifact_level,
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=1,
        payload={"runtime": {"max_duration_seconds": 600}},
    )
    if deleted:
        HostedHarnessJob._base_manager.filter(id=job.id).update(deleted=True)
        job.refresh_from_db()
    return job


@pytest.mark.django_db
class TestALKRecordingUploadArtifactLevel:
    # An unknown or empty level counts as keeping recordings (legacy jobs keep
    # the offer they had; harness_evals.recordings_kept), as on every read path.
    @pytest.mark.parametrize("artifact_level", ["metadata-only", "traces"])
    def test_recording_upload_is_refused_when_environment_does_not_keep_recordings(
        self, auth_client, run_test, artifact_level
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        _attach_harness_job(run_test, artifact_level=artifact_level)
        call = CallExecution.objects.get(id=call_ids[0])
        storage = MagicMock()

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ) as get_client,
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value="https://storage.example.com/recording.wav",
            ),
        ):
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            )

        assert response.status_code == 400, response.content
        assert RECORDINGS_NOT_KEPT_REFUSAL in json.dumps(response.json())
        get_client.assert_not_called()
        storage.put_object.assert_not_called()
        call.refresh_from_db()
        assert not call.recording_url
        assert not call.stereo_recording_url
        assert not call.recording_available
        assert "alk_recording_artifacts" not in (call.call_metadata or {})

    @pytest.mark.parametrize("artifact_level", ["metadata-only", "traces"])
    def test_recording_upload_stays_refused_after_environment_job_is_soft_deleted(
        self, auth_client, run_test, artifact_level
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        _attach_harness_job(run_test, artifact_level=artifact_level, deleted=True)
        call = CallExecution.objects.get(id=call_ids[0])
        storage = MagicMock()

        with patch(
            "simulate.services.alk_simulate_ingestion.get_storage_client",
            return_value=storage,
        ) as get_client:
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            )

        assert response.status_code == 400, response.content
        assert RECORDINGS_NOT_KEPT_REFUSAL in json.dumps(response.json())
        get_client.assert_not_called()
        storage.put_object.assert_not_called()
        call.refresh_from_db()
        assert not call.recording_url
        assert not call.recording_available

    def test_strictest_owning_job_level_decides_when_multiple_jobs_exist(
        self, auth_client, run_test
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        _attach_harness_job(run_test, artifact_level="full")
        _attach_harness_job(run_test, artifact_level="metadata-only")
        call = CallExecution.objects.get(id=call_ids[0])
        storage = MagicMock()

        with patch(
            "simulate.services.alk_simulate_ingestion.get_storage_client",
            return_value=storage,
        ) as get_client:
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            )

        assert response.status_code == 400, response.content
        get_client.assert_not_called()
        storage.put_object.assert_not_called()

    @pytest.mark.parametrize("artifact_level", [None, "traces-and-recordings", "full"])
    def test_recording_upload_succeeds_when_recordings_are_kept(
        self, auth_client, run_test, artifact_level
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        if artifact_level is not None:
            _attach_harness_job(run_test, artifact_level=artifact_level)
        call = CallExecution.objects.get(id=call_ids[0])
        storage = MagicMock()
        expected_url = "https://storage.example.com/kept.wav"

        with (
            patch(
                "simulate.services.alk_simulate_ingestion.get_storage_client",
                return_value=storage,
            ),
            patch(
                "simulate.services.alk_simulate_ingestion.get_object_url",
                return_value=expected_url,
            ),
        ):
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call.id}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            )

        assert response.status_code == 200, response.content
        storage.put_object.assert_called_once()
        call.refresh_from_db()
        assert call.recording_url == expected_url
        assert call.recording_available is True
        assert (
            call.call_metadata["alk_recording_artifacts"]["combined"]["recording_url"]
            == expected_url
        )

    def test_sdk_caller_on_platform_owned_call_still_gets_404_before_level_check(
        self, auth_client, run_test
    ):
        test_execution_id, call_ids = _start_and_batch(auth_client, run_test)
        _attach_harness_job(run_test, artifact_level="metadata-only")
        execution = TestExecution.objects.get(id=test_execution_id)
        TestExecution.objects.filter(id=execution.id).update(
            execution_metadata=with_result_sink(
                execution.execution_metadata, HOSTED_HARNESS_RESULT_SINK
            )
        )
        storage = MagicMock()

        with patch(
            "simulate.services.alk_simulate_ingestion.get_storage_client",
            return_value=storage,
        ):
            response = auth_client.post(
                f"{ALK_BASE}/call-executions/{call_ids[0]}/recording/",
                {"file": SimpleUploadedFile("call.wav", b"RIFFaudio")},
                format="multipart",
            )

        assert response.status_code == 404, response.content
        storage.put_object.assert_not_called()

    @pytest.mark.parametrize("artifact_level", ["metadata-only", "traces"])
    def test_result_patch_does_not_store_recording_urls_when_recordings_not_kept(
        self, auth_client, run_test, artifact_level
    ):
        _, call_ids = _start_and_batch(auth_client, run_test)
        _attach_harness_job(run_test, artifact_level=artifact_level)
        call = CallExecution.objects.get(id=call_ids[0])

        response = auth_client.patch(
            f"{ALK_BASE}/call-executions/{call.id}/result/",
            {
                "status": "completed",
                "duration_seconds": 12,
                "recording_url": "https://storage.example.com/combined.wav",
                "stereo_recording_url": "https://storage.example.com/stereo.wav",
            },
            format="json",
        )

        assert response.status_code == 200, response.content
        call.refresh_from_db()
        assert not call.recording_url
        assert not call.stereo_recording_url
        assert not call.recording_available
