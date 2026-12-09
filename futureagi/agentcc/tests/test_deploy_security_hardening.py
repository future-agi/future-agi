"""Unit tests for Deploy-related Django security hardening (P1-1, P1-2, P2-1, P2-2)."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.core.cache import cache
from rest_framework.test import APIRequestFactory, force_authenticate

from agentcc.services import console_run_signer
from agentcc.services.gateway_client import GatewayClient
from agentcc.views import console_run as console_run_views
from agentcc.views import deployment_grants as deployment_grants_views
from agentcc.views import mcp_service_provisioning as mcp_views


def _make_user_request(method: str, path: str, raw_body: bytes, user_id=None):
    factory = APIRequestFactory()
    fn = getattr(factory, method)
    req = fn(path, data=raw_body, content_type="application/json")
    org = SimpleNamespace(id=uuid.uuid4())
    user = SimpleNamespace(
        id=user_id or uuid.uuid4(),
        pk=user_id or uuid.uuid4(),
        is_authenticated=True,
        organization=org,
    )
    force_authenticate(req, user=user)
    req.organization = org
    return req


class TestConsoleRunThrottling:
    """P1-1: Dedicated DRF throttles on ConsoleRunSignView and ConsoleRunAuthorizationsView."""

    def test_console_run_views_declare_explicit_throttles(self):
        assert console_run_views.ConsoleRunSignThrottle in (
            console_run_views.ConsoleRunSignView.throttle_classes
        )
        assert console_run_views.ConsoleRunAuthorizationsThrottle in (
            console_run_views.ConsoleRunAuthorizationsView.throttle_classes
        )
        assert console_run_views.ConsoleRunSignThrottle.rate == "600/min"
        assert console_run_views.ConsoleRunAuthorizationsThrottle.rate == "60/min"

    def test_console_run_sign_throttle_returns_429_when_limit_exceeded(self, monkeypatch):
        cache.clear()
        monkeypatch.setattr(console_run_views.ConsoleRunSignThrottle, "rate", "2/min")
        factory = APIRequestFactory()

        with patch.object(
            console_run_views,
            "sign_console_run",
            side_effect=console_run_signer.SignRefused(401, "assertion_rejected"),
        ):
            view = console_run_views.ConsoleRunSignView.as_view()
            r1 = view(factory.post("/agentcc/console-run/sign/", b"{}", content_type="application/json"))
            r2 = view(factory.post("/agentcc/console-run/sign/", b"{}", content_type="application/json"))
            r3 = view(factory.post("/agentcc/console-run/sign/", b"{}", content_type="application/json"))

        assert r1.status_code == 401
        assert r2.status_code == 401
        assert r3.status_code == 429

    def test_console_run_authorizations_throttle_returns_429_when_limit_exceeded(
        self, monkeypatch
    ):
        cache.clear()
        monkeypatch.setattr(
            console_run_views.ConsoleRunAuthorizationsThrottle, "rate", "1/min"
        )
        uid = uuid.uuid4()
        view = console_run_views.ConsoleRunAuthorizationsView.as_view()

        with patch.object(
            console_run_views,
            "authorize_console_run",
            return_value={"run_authorization": "tok"},
        ):
            r1 = view(
                _make_user_request(
                    "post",
                    "/agentcc/console-run/authorizations/",
                    json.dumps({"models": ["gpt-4o"]}).encode(),
                    user_id=uid,
                )
            )
            r2 = view(
                _make_user_request(
                    "post",
                    "/agentcc/console-run/authorizations/",
                    json.dumps({"models": ["gpt-4o"]}).encode(),
                    user_id=uid,
                )
            )

        assert r1.status_code == 200
        assert r2.status_code == 429


class TestDeployBodySizeCaps:
    """P1-2: Explicit 64 KiB body size cap before request.data parsing."""

    def test_console_run_authorizations_rejects_oversized_body_with_413(self):
        cache.clear()
        oversized = b'{"models":["' + (b"a" * (64 * 1024 + 10)) + b'"]}'
        req = _make_user_request(
            "post", "/agentcc/console-run/authorizations/", oversized
        )
        resp = console_run_views.ConsoleRunAuthorizationsView.as_view()(req)
        assert resp.status_code == 413

    def test_envelope_service_view_rejects_oversized_body_with_413(self):
        oversized = b'{"x":"' + (b"a" * (64 * 1024 + 10)) + b'"}'
        factory = APIRequestFactory()
        req = factory.post(
            "/agentcc/mcp/service/virtual-servers/ensure/",
            data=oversized,
            content_type="application/json",
        )
        fake_cred = MagicMock(spec=mcp_views.AgentccEEServiceCredential)
        fake_cred.pk = uuid.uuid4()
        fake_principal = SimpleNamespace(is_authenticated=True)

        with (
            patch.object(
                mcp_views.ProvisioningAvailabilityMixin,
                "initial",
                lambda self, request, *a, **kw: super(
                    mcp_views.ProvisioningAvailabilityMixin, self
                ).initial(request, *a, **kw),
            ),
            patch.object(
                mcp_views.EEServiceCredentialAuthentication,
                "authenticate",
                return_value=(fake_principal, fake_cred),
            ),
            patch.object(
                mcp_views.EEServiceCredentialThrottle,
                "allow_request",
                return_value=True,
            ),
        ):
            resp = mcp_views.EnsureVirtualServerView.as_view()(req)

        assert resp.status_code == 413

    def test_deployment_grants_view_rejects_oversized_body_with_413(self):
        oversized = b'{"deployment":"' + (b"a" * (64 * 1024 + 10)) + b'"}'
        factory = APIRequestFactory()
        req = factory.post(
            f"/agentcc/agent-keys/{uuid.uuid4()}/grants/",
            data=oversized,
            content_type="application/json",
        )
        fake_cred = MagicMock(spec=mcp_views.AgentccEEServiceCredential)
        fake_cred.pk = uuid.uuid4()
        fake_principal = SimpleNamespace(is_authenticated=True)

        with (
            patch.object(
                mcp_views.ProvisioningAvailabilityMixin,
                "initial",
                lambda self, request, *a, **kw: super(
                    mcp_views.ProvisioningAvailabilityMixin, self
                ).initial(request, *a, **kw),
            ),
            patch.object(
                mcp_views.EEServiceCredentialAuthentication,
                "authenticate",
                return_value=(fake_principal, fake_cred),
            ),
            patch.object(
                mcp_views.EEServiceCredentialThrottle,
                "allow_request",
                return_value=True,
            ),
        ):
            resp = deployment_grants_views.DeploymentGrantsView.as_view()(
                req, parent_id=str(uuid.uuid4())
            )

        assert resp.status_code == 413

    def test_deployment_grant_delete_view_rejects_oversized_body_with_413(self):
        oversized = b'{"reason":"' + (b"a" * (64 * 1024 + 10)) + b'"}'
        factory = APIRequestFactory()
        req = factory.delete(
            f"/agentcc/agent-keys/{uuid.uuid4()}/grants/{uuid.uuid4()}/",
            data=oversized,
            content_type="application/json",
        )
        fake_cred = MagicMock(spec=mcp_views.AgentccEEServiceCredential)
        fake_cred.pk = uuid.uuid4()
        fake_principal = SimpleNamespace(is_authenticated=True)

        with (
            patch.object(
                mcp_views.ProvisioningAvailabilityMixin,
                "initial",
                lambda self, request, *a, **kw: super(
                    mcp_views.ProvisioningAvailabilityMixin, self
                ).initial(request, *a, **kw),
            ),
            patch.object(
                mcp_views.EEServiceCredentialAuthentication,
                "authenticate",
                return_value=(fake_principal, fake_cred),
            ),
            patch.object(
                mcp_views.EEServiceCredentialThrottle,
                "allow_request",
                return_value=True,
            ),
        ):
            resp = deployment_grants_views.DeploymentGrantView.as_view()(
                req, parent_id=str(uuid.uuid4()), grant_id=str(uuid.uuid4())
            )

        assert resp.status_code == 413


class TestGatewayClientKeyQuoting:
    """P2-1: GatewayClient.get_key and revoke_key must URL-encode key_id."""

    def test_get_key_and_revoke_key_quote_key_id(self):
        client = GatewayClient(base_url="http://127.0.0.1:8090", admin_token="tok")
        with patch.object(client, "_request", return_value={}) as mock_req:
            client.get_key("../admin/secret?x=1")
            client.revoke_key("../admin/secret?x=1")

        assert mock_req.call_args_list[0].args == (
            "GET",
            "/-/keys/..%2Fadmin%2Fsecret%3Fx%3D1",
        )
        assert mock_req.call_args_list[1].args == (
            "DELETE",
            "/-/keys/..%2Fadmin%2Fsecret%3Fx%3D1",
        )


class TestConsoleRunSignerConstantTimeBodyhash:
    """P2-2: console_run_signer uses hmac.compare_digest for bodyhash."""

    def test_bodyhash_uses_hmac_compare_digest(self):
        import base64
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        priv = Ed25519PrivateKey.generate()
        pub = priv.public_key()
        raw_body = b'{"hello":"world"}'
        bodyhash = hashlib.sha256(raw_body).hexdigest()
        now = 1_700_000_000
        jti = base64.urlsafe_b64encode(b"0123456789abcdef").rstrip(b"=").decode("ascii")

        def b64(obj):
            return base64.urlsafe_b64encode(
                json.dumps(obj, separators=(",", ":")).encode("ascii")
            ).rstrip(b"=").decode("ascii")

        hdr = b64({"alg": "EdDSA", "kid": "k1", "typ": console_run_signer.ASSERTION_TYP})
        pld = b64(
            {
                "iss": "dep-1",
                "aud": console_run_signer.AUDIENCE,
                "htu": console_run_signer.SIGN_ROUTE,
                "htm": "POST",
                "iat": now,
                "exp": now + 30,
                "jti": jti,
                "bodyhash": bodyhash,
            }
        )
        sig = base64.urlsafe_b64encode(
            priv.sign(f"{hdr}.{pld}".encode("ascii"))
        ).rstrip(b"=").decode("ascii")
        assertion = f"{hdr}.{pld}.{sig}"

        called = []
        real_compare = hmac.compare_digest

        def spy_compare(a, b):
            called.append((a, b))
            return real_compare(a, b)

        with (
            patch.object(console_run_signer, "active_key", return_value=(pub, "dep-1")),
            patch.object(
                console_run_signer.DurableNonceStore, "consume", return_value=True
            ),
            patch.object(console_run_signer.hmac, "compare_digest", side_effect=spy_compare),
        ):
            dep, kid = console_run_signer._assertion_deployment(assertion, raw_body, now)

        assert (dep, kid) == ("dep-1", "k1")
        assert called == [(bodyhash, bodyhash)]
