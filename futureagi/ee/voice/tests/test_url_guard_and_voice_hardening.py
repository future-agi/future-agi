"""Regression tests for URL guard hardening, Vapi null-artifact & retry bounds, and Retell/Bland rehost keying."""

from __future__ import annotations

import asyncio
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from model_serving.app.utils import outbound_guard


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("s3.amazonaws.com", True),
        ("s3.us-east-1.amazonaws.com", True),
        ("s3-fips.us-west-2.amazonaws.com", True),
        ("s3.dualstack.eu-west-1.amazonaws.com", True),
        ("storage.googleapis.com", True),
        ("amazonaws.com", False),
        ("ec2-1-2-3-4.compute-1.amazonaws.com", False),
        ("minio.internal.amazonaws.com", False),
        ("vpce-123.s3.us-east-1.vpce.amazonaws.com", False),
    ],
)
def test_shared_provider_host_narrows_amazonaws_exemption(host, expected):
    assert outbound_guard._shared_provider_host(host) is expected


def test_storage_endpoint_address_fails_closed_on_dns_lookup_error(monkeypatch):
    monkeypatch.delenv("MINIO_URL", raising=False)
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.setenv("S3_ENDPOINT_URL", "https://storage.internal.example:9000")

    def failing_getaddrinfo(host, port, *args, **kwargs):
        if host == "storage.internal.example":
            raise socket.gaierror("temporary dns failure")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]

    with patch.object(
        outbound_guard.socket, "getaddrinfo", side_effect=failing_getaddrinfo
    ):
        assert outbound_guard.storage_endpoint_address("203.0.113.10", 9000) is True
        assert outbound_guard.storage_endpoint_address("203.0.113.10", 8443) is False


def test_rehost_object_key_base_separates_reruns_by_provider_call_id():
    from simulate.temporal.utils.async_storage import _rehost_object_key_base

    exec_id = str(uuid4())
    proj_id = str(uuid4())
    for provider in ("retell", "bland"):
        key1 = _rehost_object_key_base(
            exec_id, "recording", proj_id, provider, provider_call_id="call_run_1"
        )
        key2 = _rehost_object_key_base(
            exec_id, "recording", proj_id, provider, provider_call_id="call_run_2"
        )
        assert key1 != key2
        assert "call_run_1-recording" in key1
        assert "call_run_2-recording" in key2


def test_inject_client_tool_calls_handles_null_artifact():
    from simulate.temporal.activities.xl import _inject_client_tool_calls

    call = SimpleNamespace(id=uuid4())
    asyncio.run(_inject_client_tool_calls(call, {"artifact": None}))
    asyncio.run(_inject_client_tool_calls(call, {"artifact": {"messages": None}}))


def test_vapi_find_client_call_handles_null_artifact_and_bounds_list_calls():
    from ee.voice.services.vapi_service import VapiService
    from ee.voice.services.voice_engine import (
        CALL_RESULT_READ_ATTEMPTS,
        FindClientCallInput,
    )
    from tracer.models.observability_provider import ProviderChoices

    service = VapiService(api_key="test-key")
    our_call_data = SimpleNamespace(
        started_at="2026-12-10T10:00:00Z",
        ended_at="2026-12-10T10:01:00Z",
        call_type="inbound",
        system_phone_number="+15550002222",
        customer_phone_number="+15550001111",
        raw_log={
            ProviderChoices.VAPI.value: {
                "artifact": None,
                "messages": [{"role": "user", "message": "hello support"}],
            }
        },
    )
    candidates = [
        {
            "id": "cand-1",
            "type": "inboundPhoneCall",
            "startedAt": "2026-12-10T10:00:01Z",
            "endedAt": "2026-12-10T10:01:01Z",
            "artifact": None,
            # Our "user" is the customer's own assistant, there the "bot".
            "messages": [{"role": "bot", "message": "hello support"}],
            "phoneNumber": {"number": "+15550001111"},
            "customer": {"number": "+15550002222"},
        },
        {
            "id": "cand-2",
            "type": "inboundPhoneCall",
            "startedAt": "2026-12-10T10:00:05Z",
            "endedAt": "2026-12-10T10:01:05Z",
            "artifact": None,
            "messages": None,
            "phoneNumber": {"number": "+15550001111"},
            "customer": {"number": "+15550002222"},
        },
    ]

    with patch.object(VapiService, "list_calls", return_value=candidates) as mock_list:
        found = service.find_client_call(
            FindClientCallInput(
                customer_api_key="cust-key",
                customer_assistant_id="asst-1",
                our_call_data=our_call_data,
                customer_voice_service_provider=ProviderChoices.VAPI.value,
                time_window_seconds=10,
            )
        )

    assert found == "cand-1"
    assert mock_list.call_args.kwargs["max_attempts"] == CALL_RESULT_READ_ATTEMPTS


def test_vapi_get_call_async_defaults_to_bounded_attempts():
    from ee.voice.services.vapi_service import VapiService
    from ee.voice.services.voice_engine import CALL_RESULT_READ_ATTEMPTS, GetCallInput

    service = VapiService(api_key="test-key")
    sentinel = SimpleNamespace(status="ended")
    with patch.object(service, "get_call", return_value=sentinel) as mock_get:
        result = asyncio.run(
            service.get_call_async(GetCallInput(call_id="c-1", call_data_stored=False))
        )

    assert result is sentinel
    assert mock_get.call_args.kwargs["max_attempts"] == CALL_RESULT_READ_ATTEMPTS


def test_retell_and_bland_rehost_forward_provider_call_id():
    from ee.voice.services.bland_service import BlandService
    from ee.voice.services.retell_service import RetellService

    exec_id = uuid4()
    org_id = uuid4()
    ws_id = uuid4()
    proj_id = uuid4()
    op = SimpleNamespace(project_id=proj_id)
    test_exec = SimpleNamespace(
        agent_definition=SimpleNamespace(observability_provider=op),
        run_test=SimpleNamespace(organization_id=org_id, workspace_id=ws_id),
    )

    retell_call = SimpleNamespace(
        id=exec_id,
        service_provider_call_id="retell_call_2",
        provider_call_data={
            "retell": {
                "call_id": "retell_call_2",
                "recording_url": "https://cdn.retell.test/rec2.mp3",
            }
        },
        test_execution=test_exec,
    )
    bland_call = SimpleNamespace(
        id=exec_id,
        service_provider_call_id="bland_call_2",
        provider_call_data={
            "bland": {
                "call_id": "bland_call_2",
                "recording_url": "https://cdn.bland.test/rec2.mp3",
            }
        },
        test_execution=test_exec,
    )

    emitted = []
    with (
        patch(
            "simulate.models.test_execution.CallExecution.objects.select_related"
        ) as mock_sr,
        patch(
            "simulate.temporal.utils.async_storage.convert_audio_url_to_s3_async_with_size",
            new=AsyncMock(return_value=("https://s3.test/rec2.mp3", 4096)),
        ) as mock_conv,
        patch("ee.usage.services.emitter.emit", side_effect=emitted.append),
    ):
        mock_sr.return_value.aget = AsyncMock(return_value=retell_call)
        asyncio.run(
            RetellService(api_key="k").extract_and_persist_recordings(str(exec_id))
        )
        assert mock_conv.call_args.kwargs["provider_call_id"] == "retell_call_2"
        assert len(emitted) == 1
        assert emitted[0].amount == 4096
        assert emitted[0].properties["workspace_id"] == str(ws_id)

        emitted.clear()
        mock_conv.reset_mock()
        mock_sr.return_value.aget = AsyncMock(return_value=bland_call)
        asyncio.run(
            BlandService(api_key="k").extract_and_persist_recordings(str(exec_id))
        )
        assert mock_conv.call_args.kwargs["provider_call_id"] == "bland_call_2"
        assert len(emitted) == 1
        assert emitted[0].amount == 4096
        assert emitted[0].properties["workspace_id"] == str(ws_id)
