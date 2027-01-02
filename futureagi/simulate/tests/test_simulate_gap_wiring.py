"""Unit tests for shared-link end-reason sanitization, scenario failure reasons,
and recording rehost admission wiring."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import httpx
import pytest

from model_hub.models.choices import StatusType
from simulate.serializers.response.scenarios import ScenarioDetailResponseSerializer
from simulate.services.scenario_failure import (
    FAILURE_REASON_KEY,
    UNEXPECTED_ERROR,
    apply_failure_reason,
    scenario_failure_reason,
)
from simulate.temporal.utils import async_storage as storage
from simulate.temporal.utils.rehost_admission import RecordingRehostRefused
from simulate.utils.ended_reason import (
    SHARED_LINK_ENDED,
    EndedReasonSource,
    set_ended_reason,
)
from tracer.views.shared_link import _resolve_shared_call_execution

_AUDIO_URL = "https://recordings.example.test/sample.wav"


@pytest.mark.unit
class TestSharedCallExecutionSanitization:
    def test_resolve_shared_call_execution_masks_provider_ended_reason_and_payload(
        self,
    ):
        call = SimpleNamespace(
            id=uuid4(),
            ended_reason=None,
            call_metadata={},
        )
        set_ended_reason(
            call,
            "Upstream 500: provider internal stack trace",
            EndedReasonSource.PROVIDER_ERROR,
        )
        link = SimpleNamespace(
            resource_id=str(call.id),
            organization=SimpleNamespace(id=uuid4()),
            workspace=SimpleNamespace(id=uuid4()),
        )
        detail_payload = {
            "id": str(call.id),
            "ended_reason": call.ended_reason,
            "provider_call_data": {"raw_error": "secret"},
            "rerun_snapshots": [{"id": "prior-run"}],
        }
        with (
            patch(
                "tracer.views.shared_link._get_shared_call_execution",
                return_value=call,
            ),
            patch(
                "simulate.views.run_results_v3.build_call_execution_detail",
                return_value=dict(detail_payload),
            ),
        ):
            resolved = _resolve_shared_call_execution(link)

        assert resolved is not None
        assert resolved["ended_reason"] == SHARED_LINK_ENDED
        assert "provider_call_data" not in resolved
        assert resolved["rerun_snapshots"] == []

    def test_resolve_shared_call_execution_preserves_fixed_ended_reason(self):
        fixed_reason = "The call could not start because of an error. Re-run it."
        call = SimpleNamespace(
            id=uuid4(),
            ended_reason=None,
            call_metadata={},
        )
        set_ended_reason(call, fixed_reason, EndedReasonSource.FIXED)
        link = SimpleNamespace(
            resource_id=str(call.id),
            organization=SimpleNamespace(id=uuid4()),
            workspace=SimpleNamespace(id=uuid4()),
        )
        with (
            patch(
                "tracer.views.shared_link._get_shared_call_execution",
                return_value=call,
            ),
            patch(
                "simulate.views.run_results_v3.build_call_execution_detail",
                return_value={"id": str(call.id), "ended_reason": fixed_reason},
            ),
        ):
            resolved = _resolve_shared_call_execution(link)

        assert resolved is not None
        assert resolved["ended_reason"] == fixed_reason


@pytest.mark.unit
class TestScenarioFailureReasonWiring:
    def test_apply_failure_reason_sets_metadata_and_serializer_exposes_it(self):
        scenario = SimpleNamespace(
            id=uuid4(),
            status=StatusType.FAILED.value,
            metadata={},
        )
        assert apply_failure_reason(scenario, RuntimeError("internal boom")) is True
        assert scenario.metadata[FAILURE_REASON_KEY] == UNEXPECTED_ERROR
        assert scenario_failure_reason(scenario) == UNEXPECTED_ERROR

        # Existing failure_reason is preserved on subsequent calls.
        assert apply_failure_reason(scenario, ValueError("second")) is False
        assert scenario.metadata[FAILURE_REASON_KEY] == UNEXPECTED_ERROR

        now = datetime(2026, 12, 22, tzinfo=UTC)
        data = ScenarioDetailResponseSerializer(
            {
                "id": str(uuid4()),
                "name": "Failed scenario",
                "description": None,
                "source": "Graph-based scenario",
                "scenario_type": "graph",
                "dataset_id": None,
                "organization": str(uuid4()),
                "dataset": None,
                "created_at": now,
                "updated_at": now,
                "deleted": False,
                "deleted_at": None,
                "status": StatusType.FAILED.value,
                "failure_reason": scenario_failure_reason(scenario),
                "agent_type": "voice",
                "graph": {},
                "prompts": [],
                "dataset_rows": 0,
                "dataset_column_config": None,
            }
        ).data
        assert data["failure_reason"] == UNEXPECTED_ERROR


@pytest.mark.unit
class TestRecordingRehostAdmissionWiring:
    def test_sync_rehost_checks_admission_before_download_and_upload(self):
        audio = b"fake-mp3-bytes"
        response = httpx.Response(
            200, content=audio, request=httpx.Request("GET", _AUDIO_URL)
        )
        with (
            patch(
                "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
            ) as mock_admit,
            patch.object(storage, "_existing_rehosted_audio", return_value=None),
            patch.object(storage, "safe_fetch", return_value=response),
            patch("tfc.utils.storage.detect_audio_format", return_value="mp3"),
            patch(
                "tfc.utils.storage.upload_audio_to_s3",
                return_value="https://storage.example.test/call.mp3",
            ) as mock_upload,
        ):
            url, size = storage.convert_audio_url_to_s3_sync(
                "call-1", _AUDIO_URL, provider="retell", project_id="proj-1"
            )

        assert url == "https://storage.example.test/call.mp3"
        assert size == len(audio)
        assert mock_admit.call_count == 2
        assert mock_admit.call_args_list[0].args == ("proj-1",)
        assert mock_admit.call_args_list[0].kwargs == {}
        assert mock_admit.call_args_list[1].args == ("proj-1",)
        assert mock_admit.call_args_list[1].kwargs == {"amount": len(audio)}
        mock_upload.assert_called_once()

    def test_sync_rehost_aborts_before_download_when_admission_refused(self):
        with (
            patch(
                "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission",
                side_effect=RecordingRehostRefused("LIMIT_REACHED", "Budget reached"),
            ),
            patch.object(storage, "_existing_rehosted_audio", return_value=None),
            patch.object(storage, "safe_fetch") as mock_fetch,
            patch("tfc.utils.storage.upload_audio_to_s3") as mock_upload,
        ):
            result = storage.convert_audio_url_to_s3_sync(
                "call-1", _AUDIO_URL, provider="retell", project_id="proj-1"
            )

        assert result == (_AUDIO_URL, 0)
        mock_fetch.assert_not_called()
        mock_upload.assert_not_called()

    @pytest.mark.asyncio
    async def test_async_rehost_checks_admission_with_call_id_fallback(self):
        audio = b"fake-wav-bytes"
        with (
            patch(
                "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
            ) as mock_admit,
            patch.object(storage, "_existing_rehosted_audio", return_value=None),
            patch("tfc.utils.ssrf_guard.assert_url_host_public"),
            patch.object(
                storage,
                "download_audio_from_url_async",
                new=AsyncMock(return_value=audio),
            ),
            patch.object(storage, "_detected_audio_extension", return_value="wav"),
            patch(
                "tfc.utils.storage.upload_audio_to_s3",
                return_value="https://storage.example.test/call.wav",
            ) as mock_upload,
        ):
            url, size = await storage.convert_audio_url_to_s3_async_with_size(
                "exec-call-9", _AUDIO_URL, provider="retell", project_id=None
            )

        assert url == "https://storage.example.test/call.wav"
        assert size == len(audio)
        assert mock_admit.call_count == 2
        assert mock_admit.call_args_list[0].args == (None,)
        assert mock_admit.call_args_list[0].kwargs == {
            "call_execution_id": "exec-call-9"
        }
        assert mock_admit.call_args_list[1].args == (None,)
        assert mock_admit.call_args_list[1].kwargs == {
            "call_execution_id": "exec-call-9",
            "amount": len(audio),
        }
        mock_upload.assert_called_once()

    @pytest.mark.asyncio
    async def test_async_rehost_aborts_before_upload_when_second_check_refused(self):
        audio = b"fake-wav-bytes"
        admit = MagicMock(
            side_effect=[
                None,
                RecordingRehostRefused("LIMIT_REACHED", "Budget reached"),
            ]
        )
        with (
            patch(
                "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission",
                admit,
            ),
            patch.object(storage, "_existing_rehosted_audio", return_value=None),
            patch("tfc.utils.ssrf_guard.assert_url_host_public"),
            patch.object(
                storage,
                "download_audio_from_url_async",
                new=AsyncMock(return_value=audio),
            ),
            patch.object(storage, "_detected_audio_extension", return_value="wav"),
            patch("tfc.utils.storage.upload_audio_to_s3") as mock_upload,
        ):
            result = await storage.convert_audio_url_to_s3_async_with_size(
                "exec-call-9", _AUDIO_URL, provider="retell", project_id="proj-1"
            )

        assert result == (_AUDIO_URL, 0)
        assert admit.call_count == 2
        mock_upload.assert_not_called()
