"""Live-DB API, tenancy, encryption-at-rest, SSRF, and delivery tests for SIEM export."""

from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
from dataclasses import dataclass
from unittest.mock import patch

import pytest
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from agentcc.models import (
    AgentccSIEMDelivery,
    AgentccSIEMDestination,
    AgentccToolCall,
)
from agentcc.services import siem_delivery, siem_destinations
from agentcc.services.credential_manager import (
    ENCRYPTED_PREFIX,
    decrypt_token,
    encrypt_token,
)
from conftest import WorkspaceAwareAPIClient
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

PUBLIC_WEBHOOK_URL = "https://siem.example.com/hook"
PUBLIC_HEC_URL = "https://splunk.example.com:8088/services/collector/event"
PUBLIC_OTLP_URL = "https://otel.example.com"


class _FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        body: bytes = b"{}",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {}
        self.closed = False

    def iter_content(self, chunk_size: int = 4096):
        yield self._body

    def close(self) -> None:
        self.closed = True


@dataclass
class _PostedCall:
    url: str
    data: bytes
    headers: dict[str, str]
    timeout: tuple[float, float] | float
    allow_redirects: bool
    stream: bool


class _FakeSession:
    def __init__(self, response: _FakeResponse) -> None:
        self.response = response
        self.calls: list[_PostedCall] = []

    def post(self, url, *, data, headers, timeout, allow_redirects, stream):
        self.calls.append(
            _PostedCall(
                url=url,
                data=data,
                headers=dict(headers),
                timeout=timeout,
                allow_redirects=allow_redirects,
                stream=stream,
            )
        )
        return self.response

    def close(self) -> None:
        pass


def _make_org_and_client(
    slug: str,
    *,
    role: str = OrganizationRoles.ADMIN,
    level: int = Level.ADMIN,
) -> tuple[Organization, Workspace, User, WorkspaceAwareAPIClient]:
    org = Organization.objects.create(name=f"SIEM Org {slug}")
    ws = Workspace.objects.create(name=f"SIEM WS {slug}", organization=org)
    user = User.objects.create_user(
        email=f"siem-{slug}@example.com",
        password="test-password-123!",
    )
    OrganizationMembership.objects.create(
        organization=org,
        user=user,
        role=role,
        level=level,
    )
    WorkspaceMembership.objects.create(
        workspace=ws,
        user=user,
        role=OrganizationRoles.WORKSPACE_ADMIN
        if level >= Level.ADMIN
        else OrganizationRoles.WORKSPACE_VIEWER,
        level=level,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(ws)
    return org, ws, user, client


@pytest.mark.django_db
class TestSIEMEncryptionAtRest:
    def test_refuses_plaintext_and_fake_prefix_accepts_fernet(self):
        org = Organization.objects.create(name="SIEM Encryption Org")
        with pytest.raises(ValidationError):
            AgentccSIEMDestination.objects.create(
                organization=org,
                name="plain-secret",
                kind=AgentccSIEMDestination.Kind.WEBHOOK,
                url=PUBLIC_WEBHOOK_URL,
                streams=["audit_events"],
                encrypted_secret="whsec_not_encrypted",
            )
        with pytest.raises(ValidationError):
            AgentccSIEMDestination.objects.create(
                organization=org,
                name="fake-prefix",
                kind=AgentccSIEMDestination.Kind.WEBHOOK,
                url=PUBLIC_WEBHOOK_URL,
                streams=["audit_events"],
                encrypted_secret=f"{ENCRYPTED_PREFIX}not-a-fernet-token",
            )
        encrypted = encrypt_token("whsec_" + base64.b64encode(b"x" * 32).decode())
        dest = AgentccSIEMDestination.objects.create(
            organization=org,
            name="fernet-ok",
            kind=AgentccSIEMDestination.Kind.WEBHOOK,
            url=PUBLIC_WEBHOOK_URL,
            streams=["audit_events"],
            encrypted_secret=encrypted,
        )
        assert dest.encrypted_secret == encrypted
        assert dest.encrypted_secret.startswith(ENCRYPTED_PREFIX)


@pytest.mark.django_db
class TestSIEMApiSecurityAndTenancy:
    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=False)
    def test_switch_off_returns_404_no_store_on_all_routes(self):
        _, _, _, client = _make_org_and_client("switch-off")
        response = client.get("/agentcc/siem/destinations/")
        assert response.status_code == 404
        assert response["Cache-Control"] == "no-store"

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_webhook_secret_shown_only_on_create_and_rotate_never_on_read(
        self, mock_check
    ):
        _, _, _, client = _make_org_and_client("webhook-sec")
        created = client.post(
            "/agentcc/siem/destinations/",
            {
                "name": "Primary Webhook",
                "kind": "webhook",
                "url": PUBLIC_WEBHOOK_URL,
                "streams": ["audit_events", "spans"],
            },
            format="json",
        )
        assert created.status_code == 201
        result = created.json()["result"]
        secret = result["signing_secret"]
        assert secret.startswith("whsec_")
        assert result["has_secret"] is True
        assert result["enabled"] is False

        dest = AgentccSIEMDestination.objects.get(pk=result["id"])
        assert dest.encrypted_secret is not None
        assert dest.encrypted_secret.startswith(ENCRYPTED_PREFIX)
        assert secret not in dest.encrypted_secret

        listed = client.get("/agentcc/siem/destinations/")
        assert listed.status_code == 200
        assert secret not in listed.content.decode()
        assert "signing_secret" not in listed.json()["result"]["destinations"][0]

        detail = client.get(f"/agentcc/siem/destinations/{dest.id}/")
        assert detail.status_code == 200
        assert secret not in detail.content.decode()
        assert "signing_secret" not in detail.json()["result"]

        rotated = client.post(
            f"/agentcc/siem/destinations/{dest.id}/rotate-secret/",
            {},
            format="json",
        )
        assert rotated.status_code == 200
        new_secret = rotated.json()["result"]["signing_secret"]
        assert new_secret.startswith("whsec_")
        assert new_secret != secret
        mock_check.assert_called_once_with(PUBLIC_WEBHOOK_URL)

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_hec_token_never_echoed_or_hinted_and_encrypted_at_rest(self, mock_check):
        _, _, _, client = _make_org_and_client("hec-sec")
        hec_token = "hec-super-secret-token-9999"
        created = client.post(
            "/agentcc/siem/destinations/",
            {
                "name": "Splunk HEC",
                "kind": "hec",
                "url": PUBLIC_HEC_URL,
                "streams": ["audit_events"],
                "token": hec_token,
            },
            format="json",
        )
        assert created.status_code == 201
        body = created.content.decode()
        assert hec_token not in body
        assert "9999" not in body
        result = created.json()["result"]
        assert result["has_secret"] is True
        assert result["secret_hint"] == ""
        assert "signing_secret" not in result

        dest = AgentccSIEMDestination.objects.get(pk=result["id"])
        assert dest.encrypted_secret is not None
        assert dest.encrypted_secret.startswith(ENCRYPTED_PREFIX)
        assert hec_token not in dest.encrypted_secret
        mock_check.assert_called_once_with(PUBLIC_HEC_URL)

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    def test_ssrf_loopback_private_and_http_urls_refused(self):
        org, _, _, client = _make_org_and_client("ssrf")
        for bad_url in (
            "http://siem.example.com/hook",
            "https://127.0.0.1/hook",
            "https://169.254.169.254/latest/meta-data/",
            "https://user:pass@siem.example.com/hook",
            "https://siem.example.com/hook?token=leak",
        ):
            resp = client.post(
                "/agentcc/siem/destinations/",
                {
                    "name": "Bad Dest",
                    "kind": "webhook",
                    "url": bad_url,
                    "streams": ["audit_events"],
                },
                format="json",
            )
            assert resp.status_code == 400, (
                f"Expected 400 for {bad_url}, got {resp.status_code}"
            )
        assert AgentccSIEMDestination.objects.filter(organization=org).count() == 0

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_cross_org_isolation_and_viewer_rbac(self, _mock_check):
        org_a, ws_a, user_a, client_a = _make_org_and_client("tenant-a")
        _, _, _, client_b = _make_org_and_client("tenant-b")
        viewer_user = User.objects.create_user(
            email="siem-viewer@example.com",
            password="test-password-123!",
        )
        OrganizationMembership.objects.create(
            organization=org_a,
            user=viewer_user,
            role=OrganizationRoles.MEMBER_VIEW_ONLY,
            level=Level.VIEWER,
        )
        WorkspaceMembership.objects.create(
            workspace=ws_a,
            user=viewer_user,
            role=OrganizationRoles.WORKSPACE_VIEWER,
            level=Level.VIEWER,
        )
        viewer_client = WorkspaceAwareAPIClient()
        viewer_client.force_authenticate(user=viewer_user)
        viewer_client.set_workspace(ws_a)

        dest_a, _ = siem_destinations.create(
            org_a,
            user_a,
            {
                "name": "Org A Dest",
                "kind": "webhook",
                "url": PUBLIC_WEBHOOK_URL,
                "streams": ["audit_events"],
            },
        )
        delivery_a = AgentccSIEMDelivery.objects.create(
            organization=org_a,
            destination=dest_a,
            stream="audit_events",
            event_ids=["evt-1"],
            event_count=1,
            status=AgentccSIEMDelivery.Status.DEAD_LETTER,
        )

        # Org B list excludes Org A destination & delivery; direct IDs return 404.
        list_b = client_b.get("/agentcc/siem/destinations/")
        assert list_b.status_code == 200
        assert list_b.json()["result"]["destinations"] == []

        assert (
            client_b.get(f"/agentcc/siem/destinations/{dest_a.id}/").status_code == 404
        )
        assert (
            client_b.delete(f"/agentcc/siem/destinations/{dest_a.id}/").status_code
            == 404
        )
        assert (
            client_b.post(
                f"/agentcc/siem/deliveries/{delivery_a.id}/retry/",
                {},
                format="json",
            ).status_code
            == 404
        )
        list_deliv_b = client_b.get("/agentcc/siem/deliveries/")
        assert list_deliv_b.status_code == 200
        assert list_deliv_b.json()["result"]["deliveries"] == []

        # Viewer in Org A can read (with can_manage=False) but cannot mutate.
        viewer_list = viewer_client.get("/agentcc/siem/destinations/")
        assert viewer_list.status_code == 200
        assert viewer_list.json()["result"]["can_manage"] is False
        assert [d["id"] for d in viewer_list.json()["result"]["destinations"]] == [
            str(dest_a.id)
        ]
        assert (
            viewer_client.post(
                "/agentcc/siem/destinations/",
                {
                    "name": "Viewer Attempt",
                    "kind": "webhook",
                    "url": PUBLIC_WEBHOOK_URL,
                    "streams": ["audit_events"],
                },
                format="json",
            ).status_code
            == 403
        )
        assert (
            viewer_client.post(
                "/agentcc/siem/destinations/test-connection/",
                {"url": PUBLIC_HEC_URL, "token": "tok"},
                format="json",
            ).status_code
            == 403
        )

        # Org A admin can retry and discard its own dead letter.
        retried = client_a.post(
            f"/agentcc/siem/deliveries/{delivery_a.id}/retry/",
            {},
            format="json",
        )
        assert retried.status_code == 200
        assert retried.json()["result"]["status"] == "pending"

        discarded = client_a.post(
            f"/agentcc/siem/deliveries/{delivery_a.id}/discard/",
            {},
            format="json",
        )
        assert discarded.status_code == 200
        assert discarded.json()["result"]["status"] == "discarded"

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_members_and_viewers_read_only_the_host_of_a_destination(self, _mock_check):
        org, ws, admin, admin_client = _make_org_and_client("url-admin")
        url = "https://collector.example.com:8443/receiver/v1/room-1234"
        destination, _ = siem_destinations.create(
            org,
            admin,
            {
                "name": "Collector",
                "kind": "webhook",
                "url": url,
                "streams": ["audit_events"],
            },
        )
        path = f"/agentcc/siem/destinations/{destination.id}/"

        def shown_to(client):
            listed = client.get("/agentcc/siem/destinations/")
            detail = client.get(path)
            assert (listed.status_code, detail.status_code) == (200, 200)
            return [
                listed.json()["result"]["destinations"][0]["url"],
                detail.json()["result"]["url"],
            ]

        for slug, role, level in (
            ("url-viewer", OrganizationRoles.MEMBER_VIEW_ONLY, Level.VIEWER),
            ("url-member", OrganizationRoles.MEMBER, Level.MEMBER),
        ):
            reader = User.objects.create_user(
                email=f"siem-{slug}@example.com", password="test-password-123!"
            )
            OrganizationMembership.objects.create(
                organization=org, user=reader, role=role, level=level
            )
            WorkspaceMembership.objects.create(
                workspace=ws,
                user=reader,
                role=OrganizationRoles.WORKSPACE_VIEWER,
                level=Level.WORKSPACE_VIEWER,
            )
            client = WorkspaceAwareAPIClient()
            client.force_authenticate(user=reader)
            client.set_workspace(ws)

            host_only = "https://collector.example.com:8443"
            assert shown_to(client) == [host_only, host_only]
            refused = client.patch(path, {"url": host_only}, format="json")
            assert refused.status_code == 403

        # An Owner or Admin reads the whole URL, so the edit form sends it back.
        assert shown_to(admin_client) == [url, url]
        saved = admin_client.patch(path, {"name": "Renamed", "url": url}, format="json")
        assert saved.status_code == 200
        assert saved.json()["result"]["url"] == url
        destination.refresh_from_db()
        assert (destination.name, destination.url) == ("Renamed", url)

    @pytest.mark.parametrize("kind", ["hec", "otlp_http"])
    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_a_new_url_needs_the_secret_again(self, _mock_check, kind):
        org, _, user, client = _make_org_and_client(f"new-url-{kind}")
        created, resent, secret_field = {
            "hec": (
                {
                    "url": PUBLIC_HEC_URL,
                    "streams": ["audit_events"],
                    "token": "hec-token-0001",
                },
                {},
                "token",
            ),
            "otlp_http": (
                {
                    "url": PUBLIC_OTLP_URL,
                    "streams": ["spans"],
                    "auth_header": "X-Api-Key",
                    "auth_value": "otlp-value-0001",
                },
                # The edit form sends the header name with every save.
                {"auth_header": "X-Api-Key"},
                "auth_value",
            ),
        }[kind]
        destination, _ = siem_destinations.create(
            org, user, {"name": "Collector", "kind": kind, **created}
        )
        saved_secret = destination.encrypted_secret
        path = f"/agentcc/siem/destinations/{destination.id}/"
        same_host = created["url"] + "/other"

        for new_url in ("https://collector.example.net/events", same_host):
            refused = client.patch(
                path,
                {"name": "Moved", "url": new_url, "enabled": True, **resent},
                format="json",
            )
            assert refused.status_code == 400, refused.content
            assert refused.json()["code"] == "secret_required"
            assert "saved one is only sent" in refused.json()["result"]
            destination.refresh_from_db()
            assert destination.name == "Collector"
            assert destination.url == created["url"]
            assert destination.enabled is False
            assert destination.encrypted_secret == saved_secret

        moved = client.patch(
            path,
            {"url": same_host, secret_field: "a-new-value-0002", **resent},
            format="json",
        )
        assert moved.status_code == 200, moved.content
        destination.refresh_from_db()
        assert destination.url == same_host
        assert decrypt_token(destination.encrypted_secret) == "a-new-value-0002"

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_an_unchanged_url_keeps_the_secret(self, _mock_check):
        org, _, user, client = _make_org_and_client("same-url")
        hec, _ = siem_destinations.create(
            org,
            user,
            {
                "name": "Splunk",
                "kind": "hec",
                "url": PUBLIC_HEC_URL,
                "streams": ["audit_events"],
                "token": "hec-token-0001",
            },
        )
        otlp, _ = siem_destinations.create(
            org,
            user,
            {
                "name": "Collector",
                "kind": "otlp_http",
                "url": PUBLIC_OTLP_URL,
                "streams": ["spans"],
                "auth_header": "X-Api-Key",
                "auth_value": "otlp-value-0001",
            },
        )
        # A collector's base URL is saved without its trailing slash.
        for destination, url in ((hec, PUBLIC_HEC_URL), (otlp, PUBLIC_OTLP_URL + "/")):
            saved_url, saved_secret = destination.url, destination.encrypted_secret
            saved = client.patch(
                f"/agentcc/siem/destinations/{destination.id}/",
                {"name": f"Renamed {destination.kind}", "url": url},
                format="json",
            )
            assert saved.status_code == 200, saved.content
            destination.refresh_from_db()
            assert destination.name == f"Renamed {destination.kind}"
            assert destination.url == saved_url
            assert destination.encrypted_secret == saved_secret

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_a_new_url_alone_is_saved_when_no_secret_is_sent_there(self, _mock_check):
        org, _, user, client = _make_org_and_client("url-alone")
        new_url = "https://collector.example.net/events"

        # A webhook's secret signs the request and is never in it.
        webhook, signing_secret = siem_destinations.create(
            org,
            user,
            {
                "name": "Webhook",
                "kind": "webhook",
                "url": PUBLIC_WEBHOOK_URL,
                "streams": ["audit_events"],
            },
        )
        # This collector gives up its header with the move.
        otlp, _ = siem_destinations.create(
            org,
            user,
            {
                "name": "Collector",
                "kind": "otlp_http",
                "url": PUBLIC_OTLP_URL,
                "streams": ["spans"],
                "auth_header": "X-Api-Key",
                "auth_value": "otlp-value-0001",
            },
        )
        for destination, extra in ((webhook, {}), (otlp, {"auth_header": ""})):
            saved = client.patch(
                f"/agentcc/siem/destinations/{destination.id}/",
                {"url": new_url, **extra},
                format="json",
            )
            assert saved.status_code == 200, saved.content
            destination.refresh_from_db()
            assert destination.url == new_url

        assert decrypt_token(webhook.encrypted_secret) == signing_secret
        assert not otlp.encrypted_secret
        # With no secret saved, the collector moves by its URL alone.
        moved = client.patch(
            f"/agentcc/siem/destinations/{otlp.id}/",
            {"url": PUBLIC_OTLP_URL},
            format="json",
        )
        assert moved.status_code == 200, moved.content


@pytest.mark.django_db
class TestSIEMDeliveryPipeline:
    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_deliver_due_signs_webhook_with_finite_timeout_and_no_redirects(
        self, _mock_check
    ):
        org, _, user, _ = _make_org_and_client("deliver-webhook")
        dest, secret = siem_destinations.create(
            org,
            user,
            {
                "name": "Signed Webhook",
                "kind": "webhook",
                "url": PUBLIC_WEBHOOK_URL,
                "streams": ["audit_events"],
            },
        )
        siem_destinations.update(dest, user, {"enabled": True})
        now = timezone.now()
        tool_call = AgentccToolCall.objects.create(
            organization=org,
            event_id="tc-evt-1",
            tool_call_id="tc-call-1",
            server_id="github",
            tool="list_issues",
            outcome="allowed",
            latency_ms=12,
            started_at=now,
        )
        queued = siem_delivery.enqueue(org, [tool_call.event_id])
        assert queued == 1

        fake_session = _FakeSession(_FakeResponse(status_code=200))
        out = io.StringIO()
        with patch(
            "agentcc.services.siem_delivery.siem_transport.open_session",
            return_value=fake_session,
        ):
            call_command("agentcc_siem_deliver", "--limit", "10", stdout=out)

        summary = json.loads(out.getvalue())
        assert summary == {
            "delivered": 1,
            "failed": 0,
            "lease_lost": 0,
            "skipped": False,
        }
        assert len(fake_session.calls) == 1
        call = fake_session.calls[0]
        assert call.url == PUBLIC_WEBHOOK_URL
        assert call.allow_redirects is False
        assert call.stream is True
        timeout = call.timeout
        assert isinstance(timeout, tuple) and all(t > 0 for t in timeout)

        # Verify Standard Webhooks HMAC-SHA256 signature matches secret
        headers = call.headers
        raw = call.data
        key = base64.b64decode(secret.removeprefix("whsec_"))
        signed = b".".join(
            [
                headers["webhook-id"].encode(),
                headers["webhook-timestamp"].encode(),
                raw,
            ]
        )
        expected_sig = (
            "v1,"
            + base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
        )
        assert headers["webhook-signature"] == expected_sig

        delivery = AgentccSIEMDelivery.objects.get(destination=dest)
        assert delivery.status == AgentccSIEMDelivery.Status.DELIVERED
        assert delivery.last_response_code == 200
        assert delivery.delivered_at is not None

    @override_settings(AGENTCC_SIEM_EXPORT_ENABLED=True)
    @patch("agentcc.services.siem_destinations.siem_transport.check_destination_url")
    def test_hec_connection_test_and_4xx_dead_letter(self, _mock_check):
        org, _, user, client = _make_org_and_client("deliver-hec")
        fake_ok = _FakeSession(_FakeResponse(status_code=200, body=b'{"code":0}'))
        with patch(
            "agentcc.services.siem_delivery.siem_transport.open_session",
            return_value=fake_ok,
        ):
            resp = client.post(
                "/agentcc/siem/destinations/test-connection/",
                {
                    "url": PUBLIC_HEC_URL,
                    "token": "hec-probe-secret-value",
                },
                format="json",
            )
        assert resp.status_code == 200
        assert resp.json()["result"]["connected"] is True
        assert "hec-probe-secret-value" not in resp.content.decode()
        assert (
            fake_ok.calls[0].headers["Authorization"] == "Splunk hec-probe-secret-value"
        )
        assert AgentccSIEMDestination.objects.filter(organization=org).count() == 0

        # Permanent 400 dead-letters a pending delivery without leaking response body.
        dest, _ = siem_destinations.create(
            org,
            user,
            {
                "name": "OTLP Dead Letter",
                "kind": "otlp_http",
                "url": PUBLIC_OTLP_URL,
                "streams": ["spans"],
                "auth_header": "X-Api-Key",
                "auth_value": "otlp-secret-1234",
            },
        )
        siem_destinations.update(dest, user, {"enabled": True})
        tool_call = AgentccToolCall.objects.create(
            organization=org,
            event_id="tc-evt-otlp-1",
            tool_call_id="tc-call-otlp-1",
            server_id="slack",
            tool="post_message",
            outcome="allowed",
            latency_ms=8,
            started_at=timezone.now(),
        )
        siem_delivery.enqueue(org, [tool_call.event_id])
        fake_bad = _FakeSession(
            _FakeResponse(status_code=400, body=b"secret-body-must-not-be-stored")
        )
        with patch(
            "agentcc.services.siem_delivery.siem_transport.open_session",
            return_value=fake_bad,
        ):
            summary = siem_delivery.deliver_due(limit=10)
        assert summary == {
            "delivered": 0,
            "failed": 1,
            "lease_lost": 0,
            "skipped": False,
        }
        assert fake_bad.calls[0].url == f"{PUBLIC_OTLP_URL}/v1/traces"
        assert fake_bad.calls[0].headers["X-Api-Key"] == "otlp-secret-1234"
        delivery = AgentccSIEMDelivery.objects.get(destination=dest)
        assert delivery.status == AgentccSIEMDelivery.Status.DEAD_LETTER
        assert delivery.last_error == "HTTP 400"
        assert "secret-body" not in delivery.last_error
