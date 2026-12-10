import inspect
import json
import secrets
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import structlog.testing
from asgiref.sync import async_to_sync
from django.test import RequestFactory, override_settings
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory

from simulate.views.livekit_api import (
    CallConfigView,
    CallExecutionUpdateView,
    LiveCallListenerTokenView,
    LiveKitWebhookView,
    PhoneResolutionView,
    TemporalSignalView,
    TranscriptsView,
    ValidateLiveKitCredentialsView,
)

ANONYMOUS_LIVEKIT_CALL_ID = "00000000-0000-4000-8000-000000001023"
ANONYMOUS_LIVEKIT_PHONE_NUMBER = "+15551234567"


def _repo_root():
    return Path(__file__).resolve().parents[3]


def _swagger():
    with (_repo_root() / "api_contracts" / "openapi" / "swagger.json").open() as f:
        return json.load(f)


def _debt_report():
    with (
        _repo_root()
        / "api_contracts"
        / "openapi"
        / "management-api-contract-debt.generated.json"
    ).open() as f:
        return json.load(f)


def _operation(path, method):
    return _swagger()["paths"][path][method.lower()]


def _body_schema(operation):
    body = next(
        parameter
        for parameter in operation.get("parameters", [])
        if parameter.get("in") == "body"
    )
    return body["schema"]


def _response_schema(operation, status_code="200"):
    return operation["responses"][status_code]["schema"]


def _schema_ref_name(schema):
    return schema["$ref"].rsplit("/", 1)[-1]


async def _await_response(response):
    return await response


def _dispatch_view(view_class, request, **kwargs):
    response = view_class.as_view()(request, **kwargs)
    if inspect.isawaitable(response):
        response = async_to_sync(_await_response)(response)
    return response


def _json_request(factory, method, path, body=None):
    request_method = getattr(factory, method.lower())
    if body is None:
        return request_method(path)
    return request_method(path, body, format="json")


def _django_json_request(factory, method, path, body=None):
    request_method = getattr(factory, method.lower())
    if body is None:
        return request_method(path)
    return request_method(path, data=json.dumps(body), content_type="application/json")


def _client_json_request(client, method, path, body=None):
    request_method = getattr(client, method.lower())
    if body is None:
        return request_method(path)
    return request_method(path, data=json.dumps(body), content_type="application/json")


def test_livekit_mutations_have_explicit_body_contracts():
    expected = {
        ("POST", "/simulate/api/livekit/transcripts/{call_id}/"): (
            "LiveKitTranscriptsRequest"
        ),
        ("PATCH", "/simulate/api/livekit/call-execution/{call_id}/"): (
            "LiveKitCallExecutionUpdateRequest"
        ),
        ("POST", "/simulate/api/livekit/temporal-signal/"): (
            "LiveKitTemporalSignalRequest"
        ),
        ("POST", "/simulate/api/livekit/validate-credentials/"): (
            "ValidateLiveKitCredentialsRequest"
        ),
    }

    for (method, path), definition_name in expected.items():
        assert _schema_ref_name(_body_schema(_operation(path, method))) == (
            definition_name
        )

    webhook_body = _body_schema(_operation("/simulate/api/livekit/webhook/", "POST"))
    assert webhook_body["type"] == "object"


def test_livekit_endpoints_have_explicit_response_contracts():
    expected_refs = {
        ("PATCH", "/simulate/api/livekit/call-execution/{call_id}/"): (
            "LiveKitOkResponse"
        ),
        ("POST", "/simulate/api/livekit/temporal-signal/"): ("LiveKitOkResponse"),
        ("GET", "/simulate/api/livekit/listener-token/{call_id}/"): (
            "LiveKitListenerTokenResponse"
        ),
        ("POST", "/simulate/api/livekit/validate-credentials/"): (
            "ValidateLiveKitCredentialsResponse"
        ),
        ("POST", "/simulate/api/livekit/webhook/"): "LiveKitOkResponse",
        ("GET", "/simulate/api/livekit/call-config/{call_id}/"): (
            "LiveKitCallConfigResponse"
        ),
        ("POST", "/simulate/api/livekit/transcripts/{call_id}/", "201"): (
            "LiveKitTranscriptCreatedResponse"
        ),
        ("GET", "/simulate/api/livekit/phone-resolution/{phone_number}/"): (
            "LiveKitPhoneResolutionResponse"
        ),
    }

    for key, definition_name in expected_refs.items():
        method, path, *status_code = key
        assert (
            _schema_ref_name(
                _response_schema(
                    _operation(path, method),
                    status_code[0] if status_code else "200",
                )
            )
            == definition_name
        )


def test_livekit_contract_debt_stays_burned_down():
    covered_paths = {
        "/simulate/api/livekit/call-config/{call_id}/",
        "/simulate/api/livekit/transcripts/{call_id}/",
        "/simulate/api/livekit/phone-resolution/{phone_number}/",
        "/simulate/api/livekit/call-execution/{call_id}/",
        "/simulate/api/livekit/temporal-signal/",
        "/simulate/api/livekit/listener-token/{call_id}/",
        "/simulate/api/livekit/validate-credentials/",
        "/simulate/api/livekit/webhook/",
    }
    report = _debt_report()

    body_debt = {
        item["path"] for item in report["mutation_endpoints_without_body_schema"]
    }
    response_debt = {
        item["path"] for item in report["operations_without_response_schema"]
    }

    assert body_debt.isdisjoint(covered_paths)
    assert response_debt.isdisjoint(covered_paths)


def test_livekit_runtime_contract_debt_stays_burned_down():
    report = (
        _repo_root()
        / "api_contracts"
        / "openapi"
        / "runtime-management-api-contract-debt.generated.json"
    )
    debt = json.loads(report.read_text())
    livekit_debt = [
        item
        for item in debt["app_wide_doc_only_input_contract_decorators"]
        if item["path"] == "futureagi/simulate/views/livekit_api.py"
    ]

    assert livekit_debt == []


@pytest.mark.parametrize(
    ("method", "path", "view_class", "kwargs", "body"),
    [
        (
            "get",
            f"/simulate/api/livekit/call-config/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            CallConfigView,
            {"call_id": ANONYMOUS_LIVEKIT_CALL_ID},
            None,
        ),
        (
            "patch",
            f"/simulate/api/livekit/call-execution/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            CallExecutionUpdateView,
            {"call_id": ANONYMOUS_LIVEKIT_CALL_ID},
            {},
        ),
        (
            "get",
            f"/simulate/api/livekit/phone-resolution/{ANONYMOUS_LIVEKIT_PHONE_NUMBER}/",
            PhoneResolutionView,
            {"phone_number": ANONYMOUS_LIVEKIT_PHONE_NUMBER},
            None,
        ),
        (
            "post",
            "/simulate/api/livekit/temporal-signal/",
            TemporalSignalView,
            {},
            {},
        ),
        (
            "post",
            f"/simulate/api/livekit/transcripts/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            TranscriptsView,
            {"call_id": ANONYMOUS_LIVEKIT_CALL_ID},
            {},
        ),
    ],
)
@override_settings(INTERNAL_API_SECRET="test-secret")
def test_livekit_internal_routes_reject_missing_worker_bearer_before_work(
    method,
    path,
    view_class,
    kwargs,
    body,
):
    factory = RequestFactory()
    request = _django_json_request(factory, method, path, body)

    response = _dispatch_view(view_class, request, **kwargs)

    assert response.status_code == 401
    assert "Missing Bearer token" in str(response.data)


@override_settings(INTERNAL_API_SECRET="")
def test_livekit_internal_routes_reject_missing_worker_bearer_before_secret_config():
    factory = RequestFactory()
    request = _django_json_request(
        factory,
        "get",
        f"/simulate/api/livekit/call-config/{ANONYMOUS_LIVEKIT_CALL_ID}/",
    )

    response = _dispatch_view(
        CallConfigView,
        request,
        call_id=ANONYMOUS_LIVEKIT_CALL_ID,
    )

    assert response.status_code == 401
    assert "Missing Bearer token" in str(response.data)
    assert "INTERNAL_API_SECRET not configured" not in str(response.data)


@override_settings(INTERNAL_API_SECRET="test-secret")
def test_livekit_internal_routes_compare_bearer_with_compare_digest():
    factory = RequestFactory()
    request = _django_json_request(
        factory,
        "get",
        f"/simulate/api/livekit/call-config/{ANONYMOUS_LIVEKIT_CALL_ID}/",
    )
    request.META["HTTP_AUTHORIZATION"] = "Bearer wrong-secret"

    with patch(
        "simulate.views.livekit_api.secrets.compare_digest",
        wraps=secrets.compare_digest,
    ) as compare_digest:
        response = _dispatch_view(
            CallConfigView, request, call_id=ANONYMOUS_LIVEKIT_CALL_ID
        )

    assert response.status_code == 401
    assert "Invalid token" in str(response.data)
    compare_digest.assert_any_call(b"wrong-secret", b"test-secret")


@pytest.mark.parametrize("configured_secret", ["test-secret", "tést-secret"])
def test_livekit_internal_routes_reject_non_ascii_bearer_as_invalid(configured_secret):
    factory = RequestFactory()
    request = _django_json_request(
        factory,
        "get",
        f"/simulate/api/livekit/call-config/{ANONYMOUS_LIVEKIT_CALL_ID}/",
    )
    request.META["HTTP_AUTHORIZATION"] = "Bearer tést-wrong"

    with override_settings(INTERNAL_API_SECRET=configured_secret):
        response = _dispatch_view(
            CallConfigView, request, call_id=ANONYMOUS_LIVEKIT_CALL_ID
        )

    assert response.status_code == 401
    assert "Invalid token" in str(response.data)


@pytest.mark.parametrize("configured_secret", ["test-secret", "tést-secret"])
def test_service_authentication_refuses_a_non_ascii_bearer(configured_secret):
    from simulate.authentication import InternalServiceAuthentication

    # UTF-8 bytes, as a server hands them on in a header (decoded as Latin-1).
    bearer = "tést-wrong".encode().decode("latin-1")
    request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {bearer}")
    with override_settings(INTERNAL_API_SECRET=configured_secret):
        assert InternalServiceAuthentication().authenticate(request) is None


@override_settings(INTERNAL_API_SECRET="test-secret")
def test_service_authentication_accepts_the_configured_secret():
    from simulate.authentication import InternalServiceAuthentication

    request = RequestFactory().get("/", HTTP_AUTHORIZATION="Bearer test-secret")
    user, auth = InternalServiceAuthentication().authenticate(request)
    assert user.is_internal_service is True
    assert auth is None


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        (
            "get",
            f"/simulate/api/livekit/call-config/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            None,
        ),
        (
            "patch",
            f"/simulate/api/livekit/call-execution/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            {},
        ),
        (
            "get",
            f"/simulate/api/livekit/phone-resolution/{ANONYMOUS_LIVEKIT_PHONE_NUMBER}/",
            None,
        ),
        ("post", "/simulate/api/livekit/temporal-signal/", {}),
        (
            "post",
            f"/simulate/api/livekit/transcripts/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            {},
        ),
    ],
)
@override_settings(INTERNAL_API_SECRET="test-secret")
def test_livekit_internal_url_routes_reject_missing_bearer_without_html_500(
    client,
    method,
    path,
    body,
):
    response = _client_json_request(client, method, path, body)

    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["message"] == "Missing Bearer token"


@pytest.mark.parametrize(
    ("method", "path", "view_class", "kwargs", "body"),
    [
        (
            "get",
            f"/simulate/api/livekit/listener-token/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            LiveCallListenerTokenView,
            {"call_id": ANONYMOUS_LIVEKIT_CALL_ID},
            None,
        ),
        (
            "post",
            "/simulate/api/livekit/validate-credentials/",
            ValidateLiveKitCredentialsView,
            {},
            {},
        ),
    ],
)
def test_livekit_user_routes_reject_anonymous_before_work(
    method,
    path,
    view_class,
    kwargs,
    body,
):
    factory = APIRequestFactory()
    request = _json_request(factory, method, path, body)

    response = _dispatch_view(view_class, request, **kwargs)

    assert response.status_code in (401, 403)
    assert "Authentication credentials" in str(response.data)


@override_settings(
    LIVEKIT_API_KEY="test-livekit-key",
    LIVEKIT_API_SECRET="test-livekit-secret",
)
def test_livekit_webhook_rejects_missing_authorization_before_verification():
    factory = APIRequestFactory()
    request = factory.post("/simulate/api/livekit/webhook/", {}, format="json")

    response = _dispatch_view(LiveKitWebhookView, request)

    assert response.status_code == 401
    assert response.data["code"] == "not_authenticated"
    assert response.data["message"] == "Missing Authorization header"


@override_settings(
    LIVEKIT_API_KEY="test-livekit-key",
    LIVEKIT_API_SECRET="test-livekit-secret",
)
def test_livekit_webhook_failure_hides_verifier_error_and_token():
    token = "synthetic-token-abcdefghijklmnopqrstuvwxyz"

    class _FailingReceiver:
        def __init__(self, verifier):
            pass

        def receive(self, body, auth_token):
            raise ValueError("verifier detail " + auth_token)

    class _FakeApi:
        TokenVerifier = staticmethod(lambda **kwargs: object())
        WebhookReceiver = _FailingReceiver

    factory = APIRequestFactory()
    request = factory.post(
        "/simulate/api/livekit/webhook/",
        {},
        format="json",
        HTTP_AUTHORIZATION=token,
    )

    with (
        patch("tfc.ee_gates.voice_sim_oss_gate_response", return_value=None),
        patch("tfc.utils.lazy_extras.load_extra", return_value=_FakeApi),
        structlog.testing.capture_logs() as captured,
    ):
        response = _dispatch_view(LiveKitWebhookView, request)

    assert response.status_code == 401
    assert response.data["message"] == "Webhook verification failed"
    assert "verifier detail" not in str(response.data)
    assert token not in str(response.data)
    failed = [
        e
        for e in captured
        if e.get("event") == "livekit_webhook_verification_failed"
    ]
    assert len(failed) == 1
    assert failed[0]["error_type"] == "ValueError"
    assert failed[0]["log_level"] == "warning"
    for entry in captured:
        assert "exc_info" not in entry
        rendered = str(entry)
        assert token not in rendered
        assert "verifier detail" not in rendered
        assert "synthetic-token" not in rendered


@override_settings(
    LIVEKIT_API_KEY="test-livekit-key",
    LIVEKIT_API_SECRET="test-livekit-secret",
)
def test_livekit_webhook_valid_event_returns_ok_and_runs_handler():
    event = SimpleNamespace(
        event="room_started", room=SimpleNamespace(name="room-synthetic")
    )

    class _OkReceiver:
        def __init__(self, verifier):
            pass

        def receive(self, body, auth_token):
            return event

    class _FakeApi:
        TokenVerifier = staticmethod(lambda **kwargs: object())
        WebhookReceiver = _OkReceiver

    factory = APIRequestFactory()
    request = factory.post(
        "/simulate/api/livekit/webhook/",
        {},
        format="json",
        HTTP_AUTHORIZATION="synthetic-valid-token",
    )

    with (
        patch("tfc.ee_gates.voice_sim_oss_gate_response", return_value=None),
        patch("tfc.utils.lazy_extras.load_extra", return_value=_FakeApi),
        patch(
            "simulate.views.livekit_api._handle_room_started",
            new_callable=AsyncMock,
        ) as handler,
    ):
        response = _dispatch_view(LiveKitWebhookView, request)

    assert response.status_code == 200
    assert response.data == {"ok": True}
    handler.assert_awaited_once_with(event)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        (
            "get",
            f"/simulate/api/livekit/listener-token/{ANONYMOUS_LIVEKIT_CALL_ID}/",
            None,
        ),
        (
            "post",
            "/simulate/api/livekit/validate-credentials/",
            {
                "livekit_url": "wss://example.livekit.cloud",
                "api_key": "key",
                "api_secret": "secret",
            },
        ),
    ],
)
def test_livekit_user_routes_return_voice_gate_response(
    auth_client, method, path, body
):
    denial = Response(
        {"message": "Voice simulation is unavailable", "feature": "voice_sim"},
        status=402,
    )
    with patch("tfc.ee_gates.voice_sim_gate_response", return_value=denial):
        request = getattr(auth_client, method)
        response = request(path, body, format="json") if body else request(path)

    assert response.status_code == 402
    assert response.json()["feature"] == "voice_sim"


def test_livekit_webhook_returns_voice_gate_response_before_sdk_import():
    denial = Response(
        {"message": "Voice simulation is unavailable", "feature": "voice_sim"},
        status=402,
    )
    factory = APIRequestFactory()
    request = factory.post(
        "/simulate/api/livekit/webhook/",
        {},
        format="json",
        HTTP_AUTHORIZATION="signed-livekit-token",
    )

    with patch("tfc.ee_gates.voice_sim_oss_gate_response", return_value=denial):
        response = _dispatch_view(LiveKitWebhookView, request)

    assert response.status_code == 402
    assert response.data["feature"] == "voice_sim"


@pytest.mark.django_db
@override_settings(INTERNAL_API_SECRET="test-secret")
def test_livekit_transcripts_rejects_unknown_request_fields():
    factory = APIRequestFactory()
    request = factory.post(
        f"/simulate/api/livekit/transcripts/{uuid.uuid4()}/",
        {
            "role": "user",
            "content": "hello",
            "start_time_ms": 0,
            "displayName": "Future AGI",
        },
        format="json",
        HTTP_AUTHORIZATION="Bearer test-secret",
    )

    response = async_to_sync(TranscriptsView.as_view())(
        request,
        call_id=str(uuid.uuid4()),
    )

    assert response.status_code == 400
    assert response.data["status"] is False
    assert response.data["message"] == "displayName: Unknown field."
    assert response.data["details"] == {"displayName": ["Unknown field."]}
