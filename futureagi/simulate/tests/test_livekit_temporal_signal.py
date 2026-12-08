"""How the call_ended signal route answers each Temporal outcome.

A workflow that has already finished is a 404 and a warning, not a fault. A service
that cannot be reached is a 503 with Retry-After. Anything else is a 502. No answer
carries the exception's text.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.test import RequestFactory, override_settings
from structlog.testing import capture_logs
from temporalio.service import RPCError, RPCStatusCode

from simulate.views.livekit_api import TemporalSignalView

INTERNAL_SECRET = "test-secret-key-for-testing"
PATH = "/simulate/api/livekit/temporal-signal/"
DETAIL = "synthetic internal detail"

pytestmark = [
    pytest.mark.unit,
    pytest.mark.usefixtures("internal_secret"),
]


@pytest.fixture
def internal_secret():
    with override_settings(INTERNAL_API_SECRET=INTERNAL_SECRET):
        yield


def _request(workflow_id="wf-abc-123", auth_token=INTERNAL_SECRET):
    request = RequestFactory().post(
        PATH,
        data={"workflow_id": workflow_id, "status": "completed"},
        content_type="application/json",
    )
    request.META["HTTP_AUTHORIZATION"] = f"Bearer {auth_token}"
    return request


def _send(request):
    response = asyncio.run(TemporalSignalView.as_view()(request))
    if hasattr(response, "render"):
        response.render()
    return response


def _signal_raising(error):
    handle = AsyncMock()
    handle.signal.side_effect = error
    client = MagicMock()
    client.get_workflow_handle.return_value = handle
    return client


def _client_raising(error):
    return patch("tfc.temporal.get_client", new_callable=AsyncMock, side_effect=error)


def _client_returning(client):
    return patch("tfc.temporal.get_client", new_callable=AsyncMock, return_value=client)


def test_an_unexpected_error_is_a_502_without_its_text():
    with _client_raising(Exception(DETAIL)):
        response = _send(_request())

    assert response.status_code == 502
    assert DETAIL not in response.content.decode()


def test_a_finished_workflow_is_a_404_and_a_warning():
    error = RPCError(DETAIL, RPCStatusCode.NOT_FOUND, b"")

    with _client_returning(_signal_raising(error)), capture_logs() as logs:
        response = _send(_request("wf-gone"))

    assert response.status_code == 404
    assert response.data["error"] == "workflow_not_found"
    assert response.data["code"] == "workflow_not_found"
    assert "Retry-After" not in response
    assert DETAIL not in response.content.decode()
    # A finished workflow is an outcome, not a fault: a warning, no traceback.
    [entry] = [
        one
        for one in logs
        if one["event"] == "livekit_api_temporal_signal_workflow_not_found"
    ]
    assert entry["log_level"] == "warning"
    assert "exc_info" not in entry
    assert not [one for one in logs if one["log_level"] == "error"]


def test_another_rpc_error_is_a_503_with_retry_after():
    error = RPCError(DETAIL, RPCStatusCode.UNAVAILABLE, b"")

    with _client_returning(_signal_raising(error)):
        response = _send(_request())

    assert response.status_code == 503
    assert response["Retry-After"] == "5"
    assert DETAIL not in response.content.decode()


def test_a_failed_connection_is_a_503_with_retry_after():
    with _client_raising(RuntimeError(DETAIL)), capture_logs() as logs:
        response = _send(_request())

    assert response.status_code == 503
    assert response["Retry-After"] == "5"
    assert DETAIL not in response.content.decode()
    [entry] = [
        one for one in logs if one["event"] == "livekit_api_temporal_signal_failed"
    ]
    assert entry["log_level"] == "error"
    assert entry["exc_info"]


@pytest.mark.parametrize("error", [RuntimeError(DETAIL), NotImplementedError(DETAIL)])
def test_a_fault_after_connecting_is_a_502_without_retry_after(error):
    with _client_returning(_signal_raising(error)):
        response = _send(_request())

    assert response.status_code == 502
    assert "Retry-After" not in response
    assert DETAIL not in response.content.decode()


def test_a_programming_fault_while_connecting_is_a_502():
    with _client_raising(NotImplementedError(DETAIL)):
        response = _send(_request())

    assert response.status_code == 502
    assert "Retry-After" not in response
    assert DETAIL not in response.content.decode()


def test_an_unauthenticated_request_is_refused_before_signalling():
    error = RPCError("synthetic", RPCStatusCode.NOT_FOUND, b"")

    with _client_returning(_signal_raising(error)) as get_client:
        response = _send(_request("wf-gone", auth_token="wrong-token"))

    assert response.status_code == 401
    get_client.assert_not_awaited()
