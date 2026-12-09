from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIRequestFactory

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services import hosted_harness_ingress as ingress
from simulate.services import hosted_sandbox
from simulate.views.hosted_harness import HostedHarnessIngressProxyView


@pytest.fixture
def active_callback(settings, monkeypatch):
    settings.HARNESS_PUBLIC_BASE_URL = "https://platform.invalid"
    attempt = HostedHarnessAttempt(
        id=uuid4(),
        attempt_number=1,
        provider_ref="local-fixture",
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    attempt.job = HostedHarnessJob(
        id=uuid4(), current_attempt_number=1, credentials_revoked_through=0
    )
    url = ingress.create_ingress_proxy_url(None, attempt, 8080, expires_in_seconds=300)
    token = unquote(urlsplit(url).path.rstrip("/").rsplit("/", 1)[1])
    # The callback reads the attempt and its job from the primary in one query.
    attempts = Mock()
    attempts.using.return_value.select_related.return_value.get.return_value = attempt
    monkeypatch.setattr(HostedHarnessAttempt, "no_workspace_objects", attempts)
    provider = Mock()
    provider.create_preview_url.return_value = SimpleNamespace(
        url="https://sandbox.invalid", headers={}
    )
    monkeypatch.setattr(
        hosted_sandbox, "get_sandbox_provider", Mock(return_value=provider)
    )
    relay = Mock(
        return_value=SimpleNamespace(status_code=200, content=b"OK", headers={})
    )
    monkeypatch.setattr(ingress.requests, "request", relay)
    return token, relay, attempt


@pytest.mark.parametrize(
    ("method", "content_type", "payload"),
    [
        ("POST", "application/x-www-form-urlencoded", b"name=a+b&name=a%20b"),
        ("PUT", "application/json; charset=utf-8", b'{ "message" : "hello" }\n'),
        ("PATCH", "application/octet-stream", b"\x00\xff"),
    ],
)
def test_callback_forwards_original_bytes(
    active_callback, method, content_type, payload
):
    token, relay, _attempt = active_callback
    request = APIRequestFactory().generic(method, "/", payload, content_type)
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 200
    assert relay.call_args.kwargs["data"] == payload
    assert relay.call_args.kwargs["headers"]["Content-Type"] == content_type


def test_callback_bounds_read_before_relay(active_callback, monkeypatch):
    token, relay, _attempt = active_callback
    monkeypatch.setattr(ingress, "MAX_REQUEST_BYTES", 3)
    request = APIRequestFactory().generic("POST", "/", "12345678", "text/plain")
    read = Mock(wraps=request.read)
    monkeypatch.setattr(request, "read", read)
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 413
    for call in read.call_args_list:
        assert call.args and 0 <= call.args[0] <= 4
    relay.assert_not_called()


@pytest.mark.parametrize("closed_by", ["cutoff", "later_attempt"])
def test_callback_from_a_displaced_attempt_is_closed(active_callback, closed_by):
    token, relay, attempt = active_callback
    if closed_by == "cutoff":
        attempt.job.credentials_revoked_through = attempt.attempt_number
    else:
        attempt.job.current_attempt_number = attempt.attempt_number + 1
    request = APIRequestFactory().generic("POST", "/", b"{}", "application/json")
    response = HostedHarnessIngressProxyView.as_view()(request, token=token)
    assert response.status_code == 410
    relay.assert_not_called()
