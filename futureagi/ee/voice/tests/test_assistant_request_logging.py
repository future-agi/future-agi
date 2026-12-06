from unittest.mock import Mock, patch

import pytest
import requests
from structlog.testing import capture_logs

from ee.voice.exceptions import VapiApiError
from ee.voice.services.vapi_service import VAPI_ASSISTANT_FETCH_TIMEOUT, VapiService


def test_failed_assistant_request_reraises_without_retry():
    service = VapiService(api_key="test-key")
    failure = RuntimeError("test-provider-exception-detail")
    with (
        patch("requests.get", side_effect=failure) as request,
        patch("ee.voice.services.voice_engine.time.sleep") as sleep,
        capture_logs() as events,
        pytest.raises(RuntimeError) as raised,
    ):
        service.get_assistant("test-id")

    assert raised.value is failure
    assert request.call_count == 1
    sleep.assert_not_called()
    assert str(failure) not in repr(events)
    levels = [
        event["log_level"]
        for event in events
        if event.get("error_type") == "RuntimeError"
    ]
    assert levels == ["error"]


def test_assistant_request_timeout_is_bounded_and_not_retried():
    service = VapiService(api_key="test-key")
    timeout = requests.exceptions.ReadTimeout()
    with (
        patch("requests.get", side_effect=timeout) as request,
        patch("ee.voice.services.voice_engine.time.sleep") as sleep,
        pytest.raises(requests.exceptions.Timeout),
    ):
        service.get_assistant("test-id")

    assert request.call_count == 1
    sleep.assert_not_called()
    connect_timeout, read_timeout = request.call_args.kwargs["timeout"]
    assert (connect_timeout, read_timeout) == VAPI_ASSISTANT_FETCH_TIMEOUT
    assert connect_timeout + read_timeout < 30


def test_assistant_request_success_body_is_returned_as_is():
    service = VapiService(api_key="test-key")
    # A successful body is returned even if its text resembles a rate-limit
    # message; only the status code decides success.
    body = {
        "name": "Support Bot",
        "model": {"messages": [{"role": "system", "content": "limit exceeded"}]},
    }
    response = Mock(status_code=200, text='{"limit exceeded"}')
    response.json.return_value = body
    with patch("requests.get", return_value=response) as request:
        assert service.get_assistant("test-id") == body

    assert request.call_count == 1


def test_rejected_assistant_request_does_not_log_provider_body():
    service = VapiService(api_key="test-key")
    response = Mock(status_code=401, text="test-provider-response-detail")
    with (
        patch("requests.get", return_value=response),
        capture_logs() as events,
        pytest.raises(VapiApiError) as raised,
    ):
        service.get_assistant("test-id")

    assert raised.value.status_code == 401
    assert raised.value.response_body == response.text
    assert response.text not in repr(events)
    assert any(event.get("error_type") == "VapiApiError" for event in events)
