"""Tests for the managed AI activation client."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.core.exceptions import SynchronousOnlyOperation

from ee.licensing.activation_client import (
    ManagedServiceError,
    ServiceToken,
    call_managed_service,
    dispatch_managed_request,
    dispatch_managed_stream,
    get_service_token,
    invalidate_token,
    stream_managed_service,
)
from ee.usage.services import gateway_llm_client as gateway


@pytest.fixture(autouse=True)
def reset_token_cache(monkeypatch):
    import ee.licensing.activation_client as mod

    # The failing-first baseline has a token cache but no failure cache.
    state = getattr(mod, "_failure_state", None)
    if state is not None:
        monkeypatch.setattr(mod, "_failure_state", type(state)(last=None))
    invalidate_token()
    yield
    invalidate_token()


@pytest.fixture
def licensed(settings):
    """Opt in to a configured license key.

    Token acquisition and activation refuse locally without one, so the
    classes that exercise the licensed token lifecycle request this
    explicitly instead of every test inheriting it. Keyless behavior is
    covered by TestGetServiceTokenKeyless below and test_keyless_egress.py.
    """
    settings.EE_LICENSE_KEY = "fixture-license"


class TestServiceToken:
    def test_not_expired_when_fresh(self):
        token = ServiceToken(
            access_token="tok_123",
            gateway_url="https://gateway.futureagi.com",
            expires_at=time.time() + 3600,
            allowed_services=["turing", "falcon"],
            allowed_models=["turing_large"],
            scope="enterprise",
        )
        assert token.is_expired is False

    def test_usable_within_refresh_margin(self):
        token = ServiceToken(
            access_token="tok_123",
            gateway_url="https://gateway.futureagi.com",
            expires_at=time.time() + 200,  # Less than 300s margin
            allowed_services=[],
            allowed_models=[],
            scope="enterprise",
        )
        assert token.is_expired is False
        assert token.refresh_due is True

    def test_expired_past_expiry(self):
        token = ServiceToken(
            access_token="tok_123",
            gateway_url="https://gateway.futureagi.com",
            expires_at=time.time() - 100,
            allowed_services=[],
            allowed_models=[],
            scope="enterprise",
        )
        assert token.is_expired is True


@pytest.mark.usefixtures("licensed")
class TestGetServiceToken:
    def test_returns_cached_token_if_valid(self, activation):
        post, _ = activation
        post.return_value = httpx.Response(200, json={"access_token": "cached_tok"})
        token = get_service_token()
        assert token is not None and token.access_token == "cached_tok"
        assert get_service_token() is token
        post.assert_called_once()

    @patch("ee.licensing.activation_client._activate")
    def test_activates_on_first_call(self, mock_activate):
        mock_activate.return_value = ServiceToken(
            access_token="new_tok",
            gateway_url="https://gw.test",
            expires_at=time.time() + 3600,
            allowed_services=[],
            allowed_models=[],
            scope="enterprise",
        )
        result = get_service_token()
        assert result.access_token == "new_tok"
        mock_activate.assert_called_once()

    @patch("ee.licensing.activation_client._activate")
    def test_returns_none_on_activation_failure(self, mock_activate):
        mock_activate.return_value = None
        result = get_service_token()
        assert result is None


class TestGetServiceTokenKeyless:
    @patch("ee.licensing.activation_client._activate")
    def test_refuses_before_cache_or_activation(
        self, mock_activate, settings, monkeypatch
    ):
        import ee.licensing.activation_client as mod

        settings.EE_LICENSE_KEY = ""
        monkeypatch.delenv("EE_LICENSE_KEY", raising=False)
        mod._cached_token = ServiceToken(
            access_token="cached_tok",
            gateway_url="https://gw.test",
            expires_at=time.time() + 3600,
            allowed_services=["turing"],
            allowed_models=["turing_large"],
            scope="enterprise",
        )
        with pytest.raises(ManagedServiceError) as exc:
            get_service_token()
        assert exc.value.code == "NO_ENTERPRISE_LICENSE"
        mock_activate.assert_not_called()


class TestInvalidateToken:
    def test_clears_cached_token(self):
        import ee.licensing.activation_client as mod

        mod._cached_token = ServiceToken(
            access_token="old",
            gateway_url="",
            expires_at=time.time() + 3600,
            allowed_services=[],
            allowed_models=[],
            scope="enterprise",
        )
        invalidate_token()
        assert mod._cached_token is None


def _resolve_api_key(client) -> str:
    import asyncio
    import inspect

    key = client.api_key
    if inspect.iscoroutinefunction(key):
        return asyncio.run(key())
    if callable(key):
        return key()
    return key


def _activated(body, *, status_code=200):
    """Run _activate against a fake activation response; no network."""
    import importlib.util

    from ee.licensing.activation_client import _activate

    state = MagicMock(instance_id="00000000-0000-0000-0000-000000000001")
    response = MagicMock(status_code=status_code)
    response.json.return_value = body
    post_target = (
        "tracer.services.background_transport.httpx_post"
        if importlib.util.find_spec("tracer.services.background_transport") is not None
        else "httpx.post"
    )
    with (
        patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            return_value=state,
        ),
        patch(
            post_target,
            return_value=response,
        ),
    ):
        return _activate()


def _token(organization_id=None, *, expires_in=3600):
    return ServiceToken(
        access_token="tok_claim",
        gateway_url="https://gw.test",
        expires_at=time.time() + expires_in,
        allowed_services=[],
        allowed_models=[],
        scope="enterprise",
        organization_id=organization_id,
    )


@pytest.mark.usefixtures("licensed")
class TestOrganizationClaim:
    @pytest.mark.parametrize(
        "value",
        [
            "fa-org-1",
            "0b5e2d0c-6f6e-4b3c-9d39-8f1f3f7a2c11",
            "Org_9",
            "a",
            "a" * 128,
        ],
    )
    def test_a_valid_claim_is_kept(self, value):
        token = _activated({"access_token": "tok_claim", "organization_id": value})
        assert token.organization_id == value

    @pytest.mark.parametrize("body", [{}, {"organization_id": None}])
    def test_an_absent_claim_is_none(self, body):
        with patch("ee.licensing.activation_client.logger") as log:
            token = _activated({"access_token": "tok_claim", **body})
        assert token.access_token == "tok_claim"
        assert token.organization_id is None
        log.warning.assert_not_called()

    @pytest.mark.parametrize(
        "value",
        [
            "",
            " fa-org-1",
            "fa-org-1 ",
            "-fa-org",
            "_fa-org",
            "fa org",
            "fa/org",
            "fa.org",
            "fa-org\n",
            "fa-orgé",
            "a" * 129,
            42,
            True,
            ["fa-org-1"],
            {"id": "fa-org-1"},
        ],
    )
    def test_an_invalid_claim_is_treated_as_absent_and_logged(self, value):
        with patch("ee.licensing.activation_client.logger") as log:
            token = _activated({"access_token": "tok_claim", "organization_id": value})
        assert token.access_token == "tok_claim"
        assert token.organization_id is None
        log.warning.assert_called_once()
        assert log.warning.call_args.args == ("activation_organization_id_invalid",)
        logged = repr(log.warning.call_args)
        assert "tok_claim" not in logged
        assert "fixture-license" not in logged
        if isinstance(value, str) and value:
            assert value.strip() not in logged

    def test_the_token_field_defaults_to_none(self):
        token = ServiceToken(
            access_token="tok",
            gateway_url="https://gw.test",
            expires_at=time.time() + 3600,
            allowed_services=[],
            allowed_models=[],
            scope="enterprise",
        )
        assert token.organization_id is None

    def test_the_accessor_reads_a_live_cached_token(self):
        import ee.licensing.activation_client as mod

        mod._cached_token = _token("fa-org-1")
        with patch(
            "ee.licensing.activation_client._activate",
            side_effect=AssertionError("no activation on the hot path"),
        ):
            assert mod.licensed_organization_id() == "fa-org-1"

    @pytest.mark.parametrize("cached", [None, "expired", "no-claim"])
    def test_the_accessor_never_activates(self, cached):
        import ee.licensing.activation_client as mod

        mod._cached_token = {
            None: None,
            "expired": _token("fa-org-1", expires_in=-10),
            "no-claim": _token(None),
        }[cached]
        import importlib.util

        post_target = (
            "tracer.services.background_transport.httpx_post"
            if importlib.util.find_spec("tracer.services.background_transport")
            is not None
            else "httpx.post"
        )
        with (
            patch(
                "ee.licensing.activation_client._activate",
                side_effect=AssertionError("no activation on the hot path"),
            ),
            patch(
                post_target,
                side_effect=AssertionError("no network on the hot path"),
            ),
        ):
            assert mod.licensed_organization_id() is None

    @pytest.mark.parametrize("cached", [None, "expired", "live"])
    def test_the_cached_token_read_never_activates(self, cached):
        import ee.licensing.activation_client as mod

        live = _token(None)
        mod._cached_token = {
            None: None,
            "expired": _token("fa-org-1", expires_in=-10),
            "live": live,
        }[cached]
        import importlib.util

        post_target = (
            "tracer.services.background_transport.httpx_post"
            if importlib.util.find_spec("tracer.services.background_transport")
            is not None
            else "httpx.post"
        )
        with (
            patch(
                "ee.licensing.activation_client._activate",
                side_effect=AssertionError("no activation on the hot path"),
            ),
            patch(
                post_target,
                side_effect=AssertionError("no network on the hot path"),
            ),
        ):
            expected = live if cached == "live" else None
            assert mod.cached_service_token() is expected

    def test_the_accessor_is_none_once_the_license_key_is_removed(
        self, settings, monkeypatch
    ):
        import ee.licensing.activation_client as mod

        mod._cached_token = _token("fa-org-1")
        settings.EE_LICENSE_KEY = ""
        monkeypatch.delenv("EE_LICENSE_KEY", raising=False)
        assert mod.licensed_organization_id() is None
        assert mod.cached_service_token() is None


@pytest.mark.usefixtures("licensed")
class TestActivate:
    def test_reports_the_version_deployment_telemetry_reports(self, monkeypatch):
        """``latest`` is a placeholder tag: telemetry falls back to
        SERVICE_VERSION, and activation must send the same version."""
        from ee.licensing.activation_client import _activate

        monkeypatch.setenv("FUTURE_AGI_VERSION", "latest")
        monkeypatch.setenv("SERVICE_VERSION", "1.8.0")
        monkeypatch.delenv("GIT_SHA", raising=False)
        state = MagicMock(instance_id="00000000-0000-0000-0000-000000000001")
        with (
            patch(
                "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
                return_value=state,
            ),
            patch("httpx.post", return_value=MagicMock(status_code=503)) as post,
        ):
            assert _activate() is None

        assert post.call_args.kwargs["json"]["version"] == "1.8.0"


@pytest.fixture
def activation(settings):
    settings.EE_LICENSE_KEY = "fixture-license"
    with (
        patch("tfc.deployment_telemetry.state.get_or_create_telemetry_state"),
        patch("ee.licensing.activation_client.time", wraps=time) as clock,
        patch("httpx.post") as post,
    ):
        clock.monotonic.return_value = 100.0
        yield post, clock


@pytest.fixture(params=["sync", "async"])
def gateway_factory(request, settings, monkeypatch):
    settings.AGENTCC_INTERNAL_API_KEY = ""
    if request.param == "sync":
        factory, cache, constructor = gateway.get_gateway_client, "_client", "OpenAI"
    else:
        factory = gateway.get_async_gateway_client
        cache, constructor = "_async_client", "AsyncOpenAI"

    def sdk_client(*, base_url, **kwargs):
        return SimpleNamespace(base_url=httpx.URL(f"{base_url}/"), **kwargs)

    monkeypatch.setattr(gateway, cache, None)
    with patch(f"openai.{constructor}", side_effect=sdk_client):
        yield factory


class TestActivationBackoff:
    @pytest.mark.asyncio
    async def test_worker_can_activate_after_event_loop_lookup_fails(self, activation):
        post, _ = activation
        post.return_value = httpx.Response(200, json={"access_token": "service-token"})
        with patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            side_effect=[SynchronousOnlyOperation(), MagicMock(instance_id="worker")],
        ):
            assert get_service_token() is None
            post.assert_not_called()
            token = await asyncio.to_thread(get_service_token)

        assert token is not None
        assert token.access_token == "service-token"
        post.assert_called_once()
        assert post.call_args.kwargs["json"]["instance_id"] == "worker"

    @pytest.mark.asyncio
    async def test_local_preparation_failure_preserves_remote_backoff(self, activation):
        post, clock = activation
        post.return_value = httpx.Response(401, json={"error": "invalid_license"})
        assert await asyncio.to_thread(get_service_token) is None
        post.assert_called_once()

        clock.monotonic.return_value += 60
        with patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            side_effect=SynchronousOnlyOperation(),
        ):
            assert get_service_token() is None
            with pytest.raises(ManagedServiceError) as local:
                call_managed_service(json_body={})
        assert local.value.code == "ACTIVATION_FAILED"
        assert local.value.detail == "Could not prepare license activation"
        assert local.value.temporary is True
        post.assert_called_once()
        assert await asyncio.to_thread(get_service_token) is None
        assert post.call_count == 2

        post.return_value = httpx.Response(200, json={"access_token": "renewed"})
        clock.monotonic.return_value += 119
        assert await asyncio.to_thread(get_service_token) is None
        with pytest.raises(ManagedServiceError) as cooldown:
            await anext(stream_managed_service(json_body={}))
        assert cooldown.value.code == "ACTIVATION_FAILED"
        assert "not recognized" in cooldown.value.detail
        assert cooldown.value.temporary is False
        assert post.call_count == 2
        clock.monotonic.return_value += 1
        assert await asyncio.to_thread(get_service_token) is not None
        assert post.call_count == 3

    @pytest.mark.parametrize(
        ("answer", "temporary"),
        [
            (httpx.ConnectError("refused"), True),
            (httpx.ReadTimeout("slow"), True),
            (httpx.Response(503), True),
            (httpx.Response(429), True),
            (httpx.Response(401, json={"error": "invalid_license"}), False),
            (httpx.Response(403, json={"error": "license_expired"}), False),
            (httpx.Response(404), False),
            (httpx.Response(200, json={}), False),
        ],
        ids=lambda value: (
            getattr(value, "status_code", type(value).__name__)
            if not isinstance(value, bool)
            else None
        ),
    )
    def test_an_outage_is_told_from_a_refusal(self, activation, answer, temporary):
        """Also during the wait for the next try, when nothing is asked."""
        post, _ = activation
        post.side_effect = [answer]
        for _ in range(2):
            with pytest.raises(ManagedServiceError) as raised:
                call_managed_service(json_body={})
            assert raised.value.code == "ACTIVATION_FAILED"
            assert raised.value.temporary is temporary
        post.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status", "reason", "message"),
        [
            (401, "invalid_license", "not recognized"),
            (403, "license_inactive", "inactive"),
            (403, "license_expired", "expired"),
            (403, "instance_limit", "instance limit"),
        ],
    )
    async def test_shared_refusal(self, activation, status, reason, message):
        post, _ = activation
        post.return_value = httpx.Response(
            status, json={"error": reason, "detail": "untrusted response text"}
        )
        with patch("ee.licensing.activation_client.logger") as log:
            with pytest.raises(ManagedServiceError) as sync:
                call_managed_service(json_body={})
            with pytest.raises(ManagedServiceError) as stream:
                await anext(stream_managed_service(json_body={}))

        post.assert_called_once()
        assert sync.value.code == stream.value.code == "ACTIVATION_FAILED"
        assert sync.value.detail == stream.value.detail
        assert message in sync.value.detail
        assert "untrusted response text" not in sync.value.detail
        log.error.assert_called_once_with(
            "activation_failed",
            status_code=status,
            detail=sync.value.detail,
            retry_after=60,
        )

    def test_backoff_doubles_to_one_hour_and_resets_after_success(self, activation):
        post, clock = activation
        refusal = httpx.Response(401, json={"error": "invalid_license"})
        success = httpx.Response(200, json={"access_token": "service-token"})
        post.return_value = refusal
        for attempt, delay in enumerate([60, 120, 240, 480, 960, 1920, 3600, 3600], 1):
            assert get_service_token() is None
            assert post.call_count == attempt
            clock.monotonic.return_value += delay - 1
            assert get_service_token() is None
            assert post.call_count == attempt
            clock.monotonic.return_value += 1

        post.return_value = success
        assert get_service_token() is not None
        invalidate_token()
        post.return_value = refusal
        assert get_service_token() is None
        clock.monotonic.return_value += 60
        post.return_value = success
        assert get_service_token() is not None

    @pytest.mark.parametrize(
        "failure",
        [
            httpx.Response(503),
            httpx.Response(302),
            httpx.Response(400),
            httpx.Response(200, content=b"not json"),
            httpx.Response(200, json={}),
        ],
        ids=["server-error", "redirect", "bad-request", "invalid-json", "no-token"],
    )
    def test_failed_refresh_uses_old_token_only_until_expiry(self, activation, failure):
        post, clock = activation
        clock.time.return_value = 1000
        post.return_value = httpx.Response(
            200, json={"access_token": "old-token", "expires_in": 10}
        )
        token = get_service_token()
        assert token is not None
        post.return_value = failure
        assert get_service_token() is token
        clock.time.return_value += 10
        clock.monotonic.return_value += 10
        assert get_service_token() is None
        assert post.call_count == 2

    @pytest.mark.parametrize(
        ("failure", "seconds_left"),
        [
            (httpx.Response(503), 10),
            (httpx.Response(429, headers={"Retry-After": "120"}), 90),
        ],
        ids=["server-error", "rate-limited"],
    )
    def test_gateway_uses_token_until_expiry_during_backoff(
        self, activation, gateway_factory, failure, seconds_left
    ):
        post, clock = activation
        clock.time.return_value = 1000
        post.return_value = httpx.Response(
            200, json={"access_token": "original", "expires_in": 360}
        )
        client = gateway_factory()
        assert _resolve_api_key(client) == "original"

        clock.time.return_value += 360 - seconds_left
        clock.monotonic.return_value += 360 - seconds_left
        post.return_value = failure
        assert gateway_factory() is client
        assert post.call_count == 2

        clock.time.return_value += seconds_left - 1
        clock.monotonic.return_value += seconds_left - 1
        assert _resolve_api_key(gateway_factory(force_new=True)) == "original"
        clock.time.return_value += 1
        clock.monotonic.return_value += 1
        with pytest.raises(ManagedServiceError) as exc:
            gateway_factory()
        assert exc.value.code == "ACTIVATION_FAILED"
        assert post.call_count == 2

    @pytest.mark.parametrize("change", ["key", "endpoint"])
    @pytest.mark.parametrize("lifetime", [3600, 240], ids=["fresh", "refresh-due"])
    def test_gateway_does_not_reuse_token_after_config_change(
        self, activation, gateway_factory, settings, monkeypatch, change, lifetime
    ):
        post, clock = activation
        old_url = "https://original.example.invalid"
        post.return_value = httpx.Response(
            200,
            json={
                "access_token": "original",
                "gateway_url": old_url,
                "expires_in": lifetime,
            },
        )
        client = gateway_factory()
        assert _resolve_api_key(client) == "original"
        assert str(client.base_url) == f"{old_url}/v1/"
        first_request = post.call_args

        if change == "key":
            settings.EE_LICENSE_KEY = "replacement-key"
        else:
            monkeypatch.setenv("FUTURE_AGI_LICENSE_URL", "https://new.example.invalid")
        post.return_value = httpx.Response(503)
        with pytest.raises(ManagedServiceError) as exc:
            gateway_factory()
        assert exc.value.code == "ACTIVATION_FAILED"
        if change == "key":
            assert (
                post.call_args.kwargs["json"]["license_key"]
                != first_request.kwargs["json"]["license_key"]
            )
        else:
            assert post.call_args.args[0] != first_request.args[0]
        assert get_service_token() is None
        assert post.call_count == 2

        clock.monotonic.return_value += 60
        post.return_value = httpx.Response(200, json={"access_token": "replacement"})
        assert _resolve_api_key(gateway_factory()) == "replacement"
        assert post.call_count == 3

    def test_removing_key_drops_ee_gateway_client(
        self, activation, gateway_factory, settings
    ):
        post, _ = activation
        post.return_value = httpx.Response(200, json={"access_token": "original"})
        assert _resolve_api_key(gateway_factory()) == "original"
        settings.EE_LICENSE_KEY = ""
        assert gateway_factory() is None
        post.assert_called_once()

    def test_gateway_reuses_client_when_sdk_normalizes_url(
        self, activation, gateway_factory
    ):
        post, _ = activation
        post.return_value = httpx.Response(
            200,
            json={
                "access_token": "original",
                "gateway_url": "https://gw.example.invalid:443",
            },
        )
        client = gateway_factory()
        assert str(client.base_url) == "https://gw.example.invalid/v1/"
        assert gateway_factory() is client
        post.assert_called_once()

    def test_gateway_replaces_client_when_expired_token_is_renewed(
        self, activation, gateway_factory
    ):
        post, clock = activation
        clock.time.return_value = 1000
        post.return_value = httpx.Response(
            200, json={"access_token": "original", "expires_in": 360}
        )
        assert _resolve_api_key(gateway_factory()) == "original"
        clock.time.return_value += 360
        clock.monotonic.return_value += 360
        post.return_value = httpx.Response(200, json={"access_token": "renewed"})
        assert _resolve_api_key(gateway_factory()) == "renewed"
        assert post.call_count == 2

    @pytest.mark.asyncio
    async def test_rate_limited_refresh_preserves_managed_calls(self, activation):
        post, clock = activation
        clock.time.return_value = 1000
        post.side_effect = [
            httpx.Response(200, json={"access_token": "original", "expires_in": 90}),
            httpx.Response(429, headers={"Retry-After": "120"}),
            httpx.Response(200, json={"answer": "ok"}),  # Gateway, not activation.
            httpx.Response(200, json={"access_token": "renewed"}),
        ]
        assert get_service_token() is not None
        assert call_managed_service(json_body={}) == {"answer": "ok"}
        assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer original"

        clock.time.return_value += 89
        clock.monotonic.return_value += 89
        lines = ['data: {"answer":"ok"}', "data: [DONE]"]
        client = _StreamClient(_StreamResponse(lines))
        with patch("httpx.AsyncClient", return_value=client):
            chunks = [chunk async for chunk in stream_managed_service(json_body={})]
        assert chunks == [{"answer": "ok"}]
        assert client.call[2]["headers"]["Authorization"] == "Bearer original"

        clock.time.return_value += 1
        clock.monotonic.return_value += 1
        with pytest.raises(ManagedServiceError) as exc:
            call_managed_service(json_body={})
        assert exc.value.code == "ACTIVATION_FAILED"
        assert "rate limited" in exc.value.detail
        clock.time.return_value += 29
        clock.monotonic.return_value += 29
        assert get_service_token() is None
        assert post.call_count == 3
        clock.time.return_value += 1
        clock.monotonic.return_value += 1
        renewed = get_service_token()
        assert renewed is not None and renewed.access_token == "renewed"
        assert post.call_count == 4

    @pytest.mark.parametrize("status", [401, 403])
    def test_refused_refresh_does_not_reuse_cached_token(self, activation, status):
        post, _ = activation
        post.return_value = httpx.Response(
            200, json={"access_token": "original", "expires_in": 240}
        )
        assert get_service_token() is not None
        post.return_value = httpx.Response(status)
        assert get_service_token() is None
        assert get_service_token() is None
        assert post.call_count == 2

    @pytest.mark.parametrize(("hint", "delay"), [(5, 5), (7200, 7200), ("bad", 60)])
    def test_rate_limit_defers_until_retry_after(self, activation, hint, delay):
        post, clock = activation
        post.side_effect = [
            httpx.Response(429, headers={"Retry-After": str(hint)}),
            httpx.Response(200, json={"access_token": "service-token"}),
        ]
        assert get_service_token() is None
        clock.monotonic.return_value += delay - 1
        assert get_service_token() is None
        post.assert_called_once()
        clock.monotonic.return_value += 1
        token = get_service_token()
        assert token is not None
        assert get_service_token() is token
        assert post.call_count == 2

    @pytest.mark.parametrize("change", ["key", "endpoint", "keyless"])
    def test_config_change_retries(self, activation, settings, monkeypatch, change):
        post, _ = activation
        post.return_value = httpx.Response(401, json={"error": "invalid_license"})
        assert get_service_token() is None
        assert get_service_token() is None
        post.assert_called_once()

        if change == "endpoint":
            monkeypatch.setenv("FUTURE_AGI_LICENSE_URL", "https://new.example.invalid")
        else:
            settings.EE_LICENSE_KEY = "" if change == "keyless" else "corrected-key"
        if change == "keyless":
            monkeypatch.delenv("EE_LICENSE_KEY", raising=False)
            with pytest.raises(ManagedServiceError) as exc:
                call_managed_service(json_body={})
            assert exc.value.code == "NO_ENTERPRISE_LICENSE"
            assert post.call_count == 1
        else:
            post.return_value = httpx.Response(200, json={"access_token": "token"})
            assert get_service_token() is not None
            assert post.call_count == 2


class _StreamResponse:
    def __init__(self, lines, status_code=200, headers=None):
        self.lines = lines
        self.status_code = status_code
        self.headers = headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    async def aiter_lines(self):
        for line in self.lines:
            yield line

    def raise_for_status(self):
        return None


class _StreamClient:
    def __init__(self, response):
        self.response = response
        self.call = None

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def stream(self, method, url, **kwargs):
        self.call = (method, url, kwargs)
        return self.response


class TestManagedStreamDispatch:
    @pytest.mark.asyncio
    async def test_yields_data_events_and_stops_at_done(self):
        response = _StreamResponse(
            [
                "",
                ": keepalive",
                "event: message",
                'data: {"choices":[{"delta":{"content":"hi"}}]}',
                "data: [DONE]",
                'data: {"ignored":true}',
            ]
        )
        client = _StreamClient(response)

        with patch("httpx.AsyncClient", return_value=client):
            chunks = [
                chunk
                async for chunk in dispatch_managed_stream(
                    url="https://gw.test/v1/chat/completions",
                    api_key="token",
                    json_body={"model": "falcon_ai", "stream": True},
                    timeout=300.0,
                    on_unauthorized=lambda: None,
                )
            ]

        assert chunks == [{"choices": [{"delta": {"content": "hi"}}]}]
        assert client.call[0:2] == (
            "POST",
            "https://gw.test/v1/chat/completions",
        )
        headers = client.call[2]["headers"]
        assert headers["Authorization"] == "Bearer token"
        assert headers["x-agentcc-include-metadata"] == "true"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tail", "expected_code"),
        [
            (['data: {"error":{"code":503}}', "data: [DONE]"], "SERVICE_ERROR"),
            ([], "INCOMPLETE_STREAM"),
        ],
    )
    async def test_partial_stream_reports_failure(self, tail, expected_code):
        lines = ['data: {"answer":"partial"}', *tail]
        client = _StreamClient(_StreamResponse(lines))
        with patch("httpx.AsyncClient", return_value=client):
            stream = dispatch_managed_stream(
                url="https://gw.test/v1/chat/completions",
                api_key="token",
                json_body={},
                timeout=300.0,
                on_unauthorized=lambda: None,
            )
            assert await anext(stream) == {"answer": "partial"}
            with pytest.raises(ManagedServiceError) as exc:
                await anext(stream)
        assert exc.value.code == expected_code

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("status_code", "expected_code"),
        [
            (403, "FEATURE_DENIED"),
            (429, "RATE_LIMITED"),
            (500, "SERVICE_ERROR"),
        ],
    )
    async def test_maps_gateway_status(self, status_code, expected_code):
        client = _StreamClient(_StreamResponse([], status_code=status_code))

        with patch("httpx.AsyncClient", return_value=client):
            with pytest.raises(ManagedServiceError) as exc:
                async for _ in dispatch_managed_stream(
                    url="https://gw.test/v1/chat/completions",
                    api_key="token",
                    json_body={},
                    timeout=300.0,
                    on_unauthorized=lambda: None,
                ):
                    pass

        assert exc.value.code == expected_code

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("error", "expected_code"),
        [
            (httpx.TimeoutException("timed out"), "GATEWAY_TIMEOUT"),
            (httpx.ConnectError("unreachable"), "GATEWAY_UNREACHABLE"),
        ],
    )
    async def test_maps_transport_failure(self, error, expected_code):
        client = _StreamClient(_StreamResponse([]))
        client.stream = MagicMock(side_effect=error)

        with patch("httpx.AsyncClient", return_value=client):
            with pytest.raises(ManagedServiceError) as exc:
                async for _ in dispatch_managed_stream(
                    url="https://gw.test/v1/chat/completions",
                    api_key="token",
                    json_body={},
                    timeout=300.0,
                    on_unauthorized=lambda: None,
                ):
                    pass

        assert exc.value.code == expected_code


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("2", 2),
        ("0", 0),
        ("-1", 0),
        # Kept as sent: the retry policy, not the parser, decides whether a
        # wait is one to sit out or one to fail on.
        ("3600", 3600),
        ("Tue, 14 Nov 2023 22:13:22 GMT", 2),
        ("Tue, 14 Nov 2023 22:14:20 GMT", 60),
        ("Tue, 14 Nov 2023 23:13:20 GMT", 3600),
        ("Tue, 14 Nov 2023 22:13:00 GMT", 0),
        (None, None),
        ("", None),
        ("not a delay", None),
        ("NaN", None),
        ("inf", None),
    ],
)
@pytest.mark.asyncio
async def test_retry_after_survives_managed_status_mapping(
    monkeypatch, streaming, header, expected
):
    monkeypatch.setattr("ee.licensing.activation_client.time.time", lambda: 1700000000)
    headers = {} if header is None else {"Retry-After": header}
    kwargs = {
        "url": "https://judge.example.invalid/v1/chat/completions",
        "api_key": "synthetic-fixture-key",
        "json_body": {},
        "timeout": 300,
        "on_unauthorized": lambda: None,
    }
    with pytest.raises(ManagedServiceError) as exc:
        if streaming:
            client = _StreamClient(_StreamResponse([], 429, headers=headers))
            with patch("httpx.AsyncClient", return_value=client):
                async for _ in dispatch_managed_stream(**kwargs):
                    pass
        else:
            with patch("httpx.post", return_value=httpx.Response(429, headers=headers)):
                dispatch_managed_request(**kwargs)
    assert exc.value.code == "RATE_LIMITED"
    assert exc.value.retry_after == expected


# The gateway send re-checks the license key after the (mocked) token.
@pytest.mark.usefixtures("licensed")
class TestStreamManagedService:
    @pytest.mark.asyncio
    async def test_unauthorized_invalidates_cached_token(self):
        token = ServiceToken(
            access_token="service-token",
            gateway_url="https://gw.test",
            expires_at=time.time() + 3600,
            allowed_services=["falcon"],
            allowed_models=["falcon_ai"],
            scope="enterprise",
        )

        async def dispatch(**kwargs):
            kwargs["on_unauthorized"]()
            if False:
                yield {}

        with (
            patch(
                "ee.licensing.activation_client.get_service_token",
                return_value=token,
            ),
            patch(
                "ee.licensing.activation_client.dispatch_managed_stream",
                new=dispatch,
            ),
            patch("ee.licensing.activation_client.invalidate_token") as invalidate,
        ):
            with pytest.raises(ManagedServiceError) as exc:
                async for _ in stream_managed_service(json_body={}):
                    pass

        assert exc.value.code == "TOKEN_EXPIRED"
        invalidate.assert_called_once_with()


# The gateway send re-checks the license key after the (mocked) token.
@pytest.mark.usefixtures("licensed")
class TestCallManagedService:
    def test_raises_on_no_token(self):
        with patch(
            "ee.licensing.activation_client.get_service_token", return_value=None
        ):
            with pytest.raises(ManagedServiceError) as exc:
                call_managed_service(
                    json_body={"model": "turing_large", "messages": []}
                )
            assert exc.value.code == "ACTIVATION_FAILED"

    def test_raises_on_oss_scope_without_token(self):
        oss_token = ServiceToken(
            access_token="",
            gateway_url="https://gw.test",
            expires_at=time.time() + 3600,
            allowed_services=[],
            allowed_models=[],
            scope="oss",
        )
        with patch(
            "ee.licensing.activation_client.get_service_token", return_value=oss_token
        ):
            with pytest.raises(ManagedServiceError) as exc:
                call_managed_service(
                    json_body={"model": "turing_large", "messages": []}
                )
            assert exc.value.code == "NO_ENTERPRISE_LICENSE"

    @pytest.mark.parametrize(
        ("status_code", "expected_code"),
        [
            (403, "FEATURE_DENIED"),
            (429, "RATE_LIMITED"),
            (500, "SERVICE_ERROR"),
        ],
    )
    def test_raises_typed_error_for_gateway_response(
        self,
        status_code,
        expected_code,
    ):
        token = self._enterprise_token()
        response = MagicMock(status_code=status_code)
        with (
            patch(
                "ee.licensing.activation_client.get_service_token",
                return_value=token,
            ),
            patch("httpx.post", return_value=response),
        ):
            with pytest.raises(ManagedServiceError) as exc:
                call_managed_service(
                    json_body={"model": "turing_large", "messages": []}
                )

        assert exc.value.code == expected_code

    def test_unauthorized_response_invalidates_cached_token(self):
        token = self._enterprise_token()
        response = MagicMock(status_code=401)
        with (
            patch(
                "ee.licensing.activation_client.get_service_token",
                return_value=token,
            ),
            patch("httpx.post", return_value=response),
            patch("ee.licensing.activation_client.invalidate_token") as invalidate,
        ):
            with pytest.raises(ManagedServiceError) as exc:
                call_managed_service(
                    json_body={"model": "turing_large", "messages": []}
                )

        assert exc.value.code == "TOKEN_EXPIRED"
        invalidate.assert_called_once_with()

    @pytest.mark.parametrize(
        ("error", "expected_code"),
        [
            (httpx.TimeoutException("timed out"), "GATEWAY_TIMEOUT"),
            (httpx.ConnectError("unreachable"), "GATEWAY_UNREACHABLE"),
        ],
    )
    def test_raises_typed_error_for_transport_failure(self, error, expected_code):
        token = self._enterprise_token()
        with (
            patch(
                "ee.licensing.activation_client.get_service_token",
                return_value=token,
            ),
            patch("httpx.post", side_effect=error),
        ):
            with pytest.raises(ManagedServiceError) as exc:
                call_managed_service(
                    json_body={"model": "turing_large", "messages": []}
                )

        assert exc.value.code == expected_code

    @staticmethod
    def _enterprise_token():
        return ServiceToken(
            access_token="service-token",
            gateway_url="https://gw.test",
            expires_at=time.time() + 3600,
            allowed_services=["turing"],
            allowed_models=["turing_large"],
            scope="enterprise",
        )
