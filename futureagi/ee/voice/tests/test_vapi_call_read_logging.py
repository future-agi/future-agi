"""Unit tests verifying VapiService logs status and size, not provider bodies."""

import json
from unittest.mock import Mock, patch

import pytest
import requests
from structlog.testing import capture_logs

from ee.voice.exceptions import VapiApiError
from ee.voice.services.vapi_service import VapiService
from simulate.pydantic_schemas.chat import ChatMessage, ChatRole

SENSITIVE_TEXT = "customer-transcript-secret-phrase-9918"


def _response(status_code: int, body: str) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = body.encode("utf-8")
    resp.encoding = "utf-8"
    return resp


def _service() -> VapiService:
    with patch.dict(
        "os.environ",
        {"VAPI_API_KEY": "test-key", "VAPI_API_BASE_URL": "https://api.vapi.ai"},
    ):
        return VapiService(api_key="test-key")


@pytest.mark.parametrize("status_code", [400, 404, 500, 503])
def test_fetch_call_non_200_logs_status_call_id_and_size_without_body(status_code):
    service = _service()
    raw_body = json.dumps(
        {"statusCode": status_code, "message": f"detail: {SENSITIVE_TEXT}"}
    )
    resp = _response(status_code, raw_body)

    with (
        patch("requests.get", return_value=resp),
        capture_logs() as events,
        pytest.raises(VapiApiError) as raised,
    ):
        service.fetch_call("call-read-123", max_attempts=1)

    assert raised.value.status_code == status_code
    assert raised.value.response_body == raw_body
    assert SENSITIVE_TEXT not in repr(events)
    assert raw_body not in repr(events)

    api_errors = [e for e in events if e.get("event") == "vapi_api_error"]
    assert len(api_errors) == 1
    assert api_errors[0]["action"] == "get call"
    assert api_errors[0]["status_code"] == status_code
    assert api_errors[0]["call_id"] == "call-read-123"
    assert api_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in api_errors[0]


def test_fetch_call_rate_limit_logs_status_call_id_and_size_without_body():
    service = _service()
    raw_body = json.dumps({"message": f"rate limit exceeded: {SENSITIVE_TEXT}"})
    resp = _response(429, raw_body)

    with (
        patch("requests.get", return_value=resp),
        capture_logs() as events,
        pytest.raises(requests.HTTPError),
    ):
        service.fetch_call("call-429", max_attempts=1)

    assert SENSITIVE_TEXT not in repr(events)
    assert raw_body not in repr(events)

    api_errors = [e for e in events if e.get("event") == "vapi_api_error"]
    assert len(api_errors) == 1
    assert api_errors[0]["action"] == "get call"
    assert api_errors[0]["call_id"] == "call-429"
    assert api_errors[0]["status_code"] == 429
    assert api_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in api_errors[0]


def test_fetch_call_transport_error_omits_exception_detail_from_logs():
    service = _service()
    err = requests.ConnectionError(f"upstream error containing {SENSITIVE_TEXT}")

    with (
        patch("requests.get", side_effect=err),
        capture_logs() as events,
        pytest.raises(requests.ConnectionError),
    ):
        service.fetch_call("call-conn-err", max_attempts=1)

    assert SENSITIVE_TEXT not in repr(events)
    failed = [e for e in events if e.get("event") == "fetch_call_failed"]
    assert len(failed) == 1
    assert failed[0]["call_id"] == "call-conn-err"
    assert failed[0]["error_type"] == "ConnectionError"


def test_handle_error_response_falls_back_to_utf8_text_length_for_mock_response():
    service = _service()
    body = f"é-{SENSITIVE_TEXT}"
    mock_resp = Mock(status_code=502, text=body)

    with capture_logs() as events, pytest.raises(VapiApiError):
        service._handle_error_response(mock_resp, "get call", call_id="call-mock")

    assert SENSITIVE_TEXT not in repr(events)
    api_errors = [e for e in events if e.get("event") == "vapi_api_error"]
    assert len(api_errors) == 1
    assert api_errors[0]["status_code"] == 502
    assert api_errors[0]["call_id"] == "call-mock"
    assert api_errors[0]["response_body_length"] == len(body.encode("utf-8"))
    assert "response_body" not in api_errors[0]


@pytest.mark.parametrize(
    ("method_name", "call_args", "expected_action", "expected_call_id"),
    [
        ("create_assistant", ("a", "prompt"), "create assistant", None),
        (
            "create_phone_call",
            ("pn-1", "+15550001111", "ast-1"),
            "create call",
            None,
        ),
        ("list_calls", (), "list calls", None),
        ("update_call", ("call-upd-1", None, "ended"), "update call", "call-upd-1"),
        ("list_phone_numbers", (), "list phone numbers", None),
        ("get_phone_number", ("pn-1",), "get phone number", None),
        ("create_phone_number", ("+15550001111",), "create phone number", None),
        ("list_assistants", (), "list assistants", None),
        (
            "assign_assistant_to_phone",
            ("pn-1", "ast-1"),
            "assign assistant to phone number",
            None,
        ),
        ("create_chat_session", ("ast-1", "chat-1"), "create chat session", None),
    ],
)
def test_other_handle_error_response_callers_log_status_and_size_only(
    method_name, call_args, expected_action, expected_call_id
):
    service = _service()
    raw_body = json.dumps({"statusCode": 500, "message": SENSITIVE_TEXT})
    resp = _response(500, raw_body)

    with (
        patch.object(service, "_make_api_request_with_retry", return_value=resp),
        capture_logs() as events,
        pytest.raises(VapiApiError),
    ):
        getattr(service, method_name)(*call_args)

    assert SENSITIVE_TEXT not in repr(events)
    assert raw_body not in repr(events)

    api_errors = [e for e in events if e.get("event") == "vapi_api_error"]
    assert len(api_errors) == 1
    assert api_errors[0]["action"] == expected_action
    assert api_errors[0]["status_code"] == 500
    assert api_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in api_errors[0]
    if expected_call_id is not None:
        assert api_errors[0]["call_id"] == expected_call_id


def test_create_outbound_call_keeps_provider_message_in_exception_not_logs():
    service = _service()
    raw_body = json.dumps({"statusCode": 400, "message": SENSITIVE_TEXT})
    resp = _response(400, raw_body)

    with (
        patch.object(service, "get_phone_number_id_by_number", return_value="pn-1"),
        patch.object(service, "_make_api_request_with_retry", return_value=resp),
        capture_logs() as events,
        pytest.raises(VapiApiError) as raised,
    ):
        service.create_outbound_call("ast-1", "+15550001111", "+15550002222")

    assert SENSITIVE_TEXT in str(raised.value)
    assert SENSITIVE_TEXT not in repr(events)
    assert raw_body not in repr(events)

    api_errors = [e for e in events if e.get("event") == "vapi_api_error"]
    assert len(api_errors) == 1
    assert api_errors[0]["status_code"] == 400
    assert api_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in api_errors[0]


def test_update_assistant_and_send_message_to_chat_never_log_provider_body():
    service = _service()
    raw_body = json.dumps({"statusCode": 500, "message": SENSITIVE_TEXT})
    resp = _response(500, raw_body)

    with (
        patch("requests.patch", return_value=resp),
        capture_logs() as patch_events,
        pytest.raises(VapiApiError),
    ):
        service.update_assistant("ast-1", name="updated")

    assert SENSITIVE_TEXT not in repr(patch_events)
    patch_errors = [e for e in patch_events if e.get("event") == "vapi_api_error"]
    assert len(patch_errors) == 1
    assert patch_errors[0]["status_code"] == 500
    assert patch_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in patch_errors[0]

    messages = [ChatMessage(role=ChatRole.USER, content="hello")]
    with (
        patch.object(service, "_make_api_request_with_retry", return_value=resp),
        capture_logs() as chat_events,
        pytest.raises(Exception, match="Error sending message to chat session"),
    ):
        service.send_message_to_chat("sess-1", messages)

    assert SENSITIVE_TEXT not in repr(chat_events)
    chat_errors = [e for e in chat_events if e.get("event") == "vapi_api_error"]
    assert len(chat_errors) == 1
    assert chat_errors[0]["status_code"] == 500
    assert chat_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in chat_errors[0]


def test_delete_assistant_and_get_chat_session_never_log_provider_body():
    service = _service()
    raw_body = json.dumps({"statusCode": 500, "message": SENSITIVE_TEXT})
    resp = _response(500, raw_body)

    with patch("requests.delete", return_value=resp), capture_logs() as del_events:
        assert service.delete_assistant("ast-1") is False

    assert SENSITIVE_TEXT not in repr(del_events)
    del_errors = [e for e in del_events if e.get("event") == "vapi_api_error"]
    assert len(del_errors) == 1
    assert del_errors[0]["status_code"] == 500
    assert del_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in del_errors[0]

    with (
        patch.object(service, "_make_api_request_with_retry", return_value=resp),
        capture_logs() as get_events,
    ):
        assert service.get_chat_session("sess-1") is None

    assert SENSITIVE_TEXT not in repr(get_events)
    get_errors = [e for e in get_events if e.get("event") == "vapi_api_error"]
    assert len(get_errors) == 1
    assert get_errors[0]["status_code"] == 500
    assert get_errors[0]["response_body_length"] == len(raw_body.encode("utf-8"))
    assert "response_body" not in get_errors[0]
