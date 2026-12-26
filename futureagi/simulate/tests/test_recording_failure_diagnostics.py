"""Terminal recording errors retain useful fields, not signed URLs or credentials."""

from unittest.mock import patch

import httpx
import pytest
from structlog.testing import capture_logs

from simulate.temporal.utils import async_storage as storage
from tracer.utils.vapi_recording import VapiRecordingService

URL = "https://recordings.invalid/audio?signature=synthetic-private"


def test_sync_signed_url_failure_keeps_fallback_and_one_error():
    response = httpx.Response(403, request=httpx.Request("GET", URL))
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(storage, "safe_fetch", return_value=response),
        capture_logs() as logs,
    ):
        assert storage.convert_audio_url_to_s3_sync("call", URL, provider="retell") == (
            URL,
            0,
        )
    assert logs == [
        {
            "event": "recording_rehost_failed",
            "log_level": "error",
            "provider": "retell",
            "status_code": 403,
            "artifact_type": "audio",
            "error_type": "HTTPStatusError",
        }
    ]
    assert "synthetic-private" not in str(logs)


@pytest.mark.parametrize("status", [401, 403, 404, 429, 503])
async def test_authenticated_async_failure_preserves_status(status):
    response = httpx.Response(status, request=httpx.Request("GET", URL))

    async def fail(**kwargs):
        VapiRecordingService._raise_for_artifact_response(
            response, "call", "mono-recording"
        )

    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(VapiRecordingService, "download_artifact_async", fail),
        capture_logs() as logs,
    ):
        assert await storage.convert_audio_url_to_s3_async_with_size(
            "call",
            URL,
            provider="vapi",
            api_key="dummy",
            artifact_type="mono-recording",
        ) == (URL, 0)
    errors = [log for log in logs if log["log_level"] == "error"]
    assert len(errors) == 1
    assert (errors[0]["provider"], errors[0]["status_code"]) == ("vapi", status)
    assert "synthetic-private" not in str(logs)
    assert "dummy" not in str(logs)


def test_transport_error_has_no_invented_status_or_freeform_provider():
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        patch.object(storage, "safe_fetch", side_effect=httpx.ReadTimeout(URL)),
        capture_logs() as logs,
    ):
        assert storage.convert_audio_url_to_s3_sync("call", URL, provider=URL) == (
            URL,
            0,
        )
    assert logs[-1]["provider"] == "unknown"
    assert logs[-1]["status_code"] is None
    assert URL not in str(logs)


@pytest.mark.parametrize("is_async", [False, True])
async def test_vapi_warning_does_not_log_redirect_signature(is_async):
    def artifact(request):
        if request.url.host == "api.vapi.ai":
            return httpx.Response(302, headers={"location": URL})
        return httpx.Response(503)

    client_type = httpx.AsyncClient if is_async else httpx.Client
    client = client_type(transport=httpx.MockTransport(artifact), follow_redirects=True)
    with (
        patch(
            "simulate.temporal.utils.rehost_admission.require_recording_rehost_admission"
        ),
        patch.object(httpx, client_type.__name__, return_value=client),
        patch.object(storage, "_existing_rehosted_audio", return_value=None),
        capture_logs() as logs,
    ):
        kwargs = {
            "provider": "vapi",
            "api_key": "dummy",
            "artifact_type": "mono-recording",
        }
        if is_async:
            result = await storage.convert_audio_url_to_s3_async_with_size(
                "call", URL, **kwargs
            )
        else:
            result = storage.convert_audio_url_to_s3_sync("call", URL, **kwargs)
    assert result == (URL, 0)
    assert [log["status_code"] for log in logs if log["log_level"] == "error"] == [503]
    assert "synthetic-private" not in str(logs)
