"""Regression tests for SSRF, billing metering, upload, encryption, DRF, and licensing hardening."""

from __future__ import annotations

import asyncio
import hmac
import io
from types import SimpleNamespace
from unittest.mock import MagicMock, PropertyMock, patch

import httpx
import pytest
from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from rest_framework.exceptions import NotAcceptable, ParseError
from rest_framework.renderers import JSONRenderer
from rest_framework.test import APIRequestFactory, force_authenticate

# ---------------------------------------------------------------------------
# 1. Gateway log ingestion reserved metadata stripping
# ---------------------------------------------------------------------------


def test_log_ingestion_strips_caller_gateway_log_storage_mode():
    from agentcc.services.log_ingestion import _sanitize_entry_metadata

    cleaned = _sanitize_entry_metadata(
        {
            "gateway_log_storage_mode": "off",
            "trace_id": "trace-123",
            "user_tag": "ok",
        }
    )
    assert "gateway_log_storage_mode" not in cleaned
    assert cleaned == {"trace_id": "trace-123", "user_tag": "ok"}
    assert _sanitize_entry_metadata(None) == {}


# ---------------------------------------------------------------------------
# 2. CLIP / FID / embeddings / model_serving SSRF & redirect protection
# ---------------------------------------------------------------------------


def test_clip_and_fid_preprocessing_refuse_raw_http_urls():
    from agentic_eval.core.embeddings.embedding_manager import model_manager
    from evaluations.engine.preprocessing import _preprocess_clip, _resolve_fid_input

    fake_serving = MagicMock()
    with (
        patch("evaluations.engine.preprocessing.require_serving"),
        patch(
            "evaluations.engine.preprocessing._resolve_image_input_as_data_uri",
            return_value="http://169.254.169.254/latest/meta-data/",
        ),
        patch.object(
            type(model_manager),
            "serving_client",
            new_callable=PropertyMock,
            return_value=fake_serving,
        ),
    ):
        result = _preprocess_clip(
            {
                "images": ["http://169.254.169.254/latest/meta-data/"],
                "text": "hello",
            }
        )
    assert "_image_embeddings" not in result
    fake_serving.embed_image_text.assert_not_called()

    with (
        patch(
            "evaluations.engine.preprocessing._resolve_image_input_as_data_uri",
            return_value="https://internal.local/image.png",
        ),
        pytest.raises(
            ValueError, match="Refused to forward unverified external image URL"
        ),
    ):
        _resolve_fid_input(["https://internal.local/image.png"])


def test_serving_client_prefetches_media_through_safe_fetch():
    from agentic_eval.core.embeddings.serving_client import ModelServingClient

    client = ModelServingClient.__new__(ModelServingClient)
    fake_resp = SimpleNamespace(
        status_code=200,
        content=b"\x89PNG\r\n\x1a\nfake",
        headers={"Content-Type": "image/png"},
    )
    with patch("tfc.utils.ssrf_guard.safe_fetch", return_value=fake_resp) as mock_fetch:
        out = client._process_image_input("https://example.com/pic.png")
    assert out.startswith("data:image/")
    assert ";base64," in out
    assert mock_fetch.called

    with (
        patch(
            "tfc.utils.ssrf_guard.safe_fetch",
            side_effect=ValueError("blocked private ip"),
        ),
        pytest.raises(ValueError, match="blocked private ip"),
    ):
        client._process_audio_input("http://127.0.0.1/clip.wav")


def test_model_serving_safe_download_blocks_private_ips_redirects_and_oversize():
    # Model serving fetches media through its outbound guard; the guard module
    # imports nothing from the model serving app, so it loads from here too.
    # Redirects and size caps are covered in model_serving/tests.
    from model_serving.app.utils.outbound_guard import (
        IPClass,
        SsrfBlocked,
        _resolve_pinned_ip,
        classify_ip,
    )

    assert classify_ip("169.254.169.254") is not IPClass.PUBLIC
    assert classify_ip("127.0.0.1") is not IPClass.PUBLIC
    assert classify_ip("10.0.0.1") is not IPClass.PUBLIC
    assert classify_ip("93.184.216.34") is IPClass.PUBLIC

    with pytest.raises(SsrfBlocked):
        _resolve_pinned_ip("169.254.169.254")

    with pytest.raises(SsrfBlocked):
        _resolve_pinned_ip("127.0.0.1")


# ---------------------------------------------------------------------------
# 3. DeterministicAgent blocks gs:// and s3:// media URIs before judge provider
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("uri", ["gs://bucket/obj.png", "s3://bucket/obj.png"])
def test_deterministic_agent_rejects_gs_and_s3_media_uris(uri):
    from ee.agenthub.deterministic_agent.deterministic_agent import DeterministicAgent

    assert DeterministicAgent._is_blocked_storage_uri(uri) is True
    assert DeterministicAgent._is_url_like(uri) is False
    assert DeterministicAgent._is_url_like("https://example.com/img.png") is True


# ---------------------------------------------------------------------------
# 4. RL episode metering is server-authoritative
# ---------------------------------------------------------------------------


def test_rl_episode_metering_ignores_sandbox_platform_failure_claim_and_enforces_floor():
    from simulate.services import rl_sessions
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    emitted = []
    fake_session = SimpleNamespace(
        id="sess-1",
        organization_id="org-1",
        workspace_id="ws-1",
        task="refund",
    )

    domain = sorted(PLATFORM_FAILURE_DOMAINS)[0]
    forged_record = {
        "action": "text_call",
        "amount": 0,
        "funding": "platform",
        "outcome": "failed",
        "failure_domain": domain,
    }

    with (
        patch.object(
            rl_sessions,
            "_valid_usage_record",
            side_effect=lambda _s, rec: (
                dict(rec)
                if isinstance(rec, dict) and rec.get("action") == "text_call"
                else None
            ),
        ),
        patch.object(
            rl_sessions,
            "_judge_usage_record",
            return_value={
                "action": "text_call",
                "amount": 1,
                "funding": "platform",
                "outcome": "completed",
                "failure_domain": None,
            },
        ),
        patch.object(rl_sessions.transaction, "on_commit", side_effect=lambda fn: fn()),
        patch.object(
            rl_sessions,
            "_emit_usage_event",
            side_effect=lambda **kw: emitted.append(kw),
        ),
    ):
        rl_sessions._emit_episode_usage(
            fake_session,
            forged_record,
        )
        assert len(emitted) == 1
        assert emitted[0]["record"]["amount"] == 1
        # A sandbox-claimed platform failure is recorded as the agent's.
        assert emitted[0]["record"]["failure_domain"] == "agent"

        emitted.clear()
        rl_sessions._emit_episode_usage(
            fake_session,
            {
                "action": "text_call",
                "amount": 4,
                "funding": "platform",
                "outcome": "failed",
                "failure_domain": "agent",
            },
        )
        assert len(emitted) == 1
        assert emitted[0]["record"]["amount"] == 4
        assert emitted[0]["record"]["failure_domain"] == "agent"

        emitted.clear()
        rl_sessions._emit_episode_usage(
            fake_session,
            {"action": "invalid_bad"},
        )
        assert len(emitted) == 1
        assert emitted[0]["record"]["amount"] == 1


# ---------------------------------------------------------------------------
# 5. Hosted harness gateway never injects AGENTCC_INTERNAL_API_KEY into sandboxes
# ---------------------------------------------------------------------------


def test_sandbox_gateway_never_falls_back_to_internal_key_and_reading_scrubs_secrets(
    monkeypatch,
):
    from simulate.services import agent_reading_sandbox, hosted_harness_gateway
    from simulate.services.hosted_harness import HostedHarnessError

    monkeypatch.setenv("CLOUD_DEPLOYMENT", "")
    monkeypatch.setenv("AGENTCC_INTERNAL_API_KEY", "internal-super-secret")
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.com")

    with pytest.raises(HostedHarnessError, match="AGENTCC_HARNESS_API_KEY"):
        hosted_harness_gateway.platform_model_gateway(for_sandbox=True)

    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "scoped-harness-key")
    url, key = hosted_harness_gateway.platform_model_gateway(for_sandbox=True)
    assert url == "https://gateway.example.com"
    assert key == "scoped-harness-key"

    scrubbed = agent_reading_sandbox._scrub_reading_value(
        {"note": "leaked internal-super-secret and scoped-harness-key"},
        ["internal-super-secret", "scoped-harness-key"],
    )
    assert "internal-super-secret" not in scrubbed["note"]
    assert "scoped-harness-key" not in scrubbed["note"]


# ---------------------------------------------------------------------------
# 6. Voice bridge LiveKit URL SSRF validation & allow_redirects=False
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://127.0.0.1:7880",
        "wss://169.254.169.254/livekit",
        "https://10.0.0.5:7880",
        "wss://localhost:7880",
        "https://[::1]:7880",
        "https://2130706433:7880",
    ],
)
def test_livekit_url_validator_blocks_private_and_loopback_hosts(bad_url):
    from rest_framework import serializers as drf_serializers

    from simulate.serializers.requests.agent_definition import (
        validate_livekit_url_value,
    )

    with pytest.raises(drf_serializers.ValidationError):
        validate_livekit_url_value(bad_url)


def test_livekit_bridge_connector_blocks_ssrf_and_disables_redirects(monkeypatch):
    from ee.voice.services.livekit.bridge.connector import ConnectorConfig
    from ee.voice.services.livekit.bridge.livekit_connector import (
        LiveKitBridgeConnector,
    )
    from simulate.services import livekit_url_policy
    from simulate.services.livekit_url_policy import (
        LiveKitUrlRefused,
        create_livekit_aiohttp_session,
    )
    from tfc.utils.ssrf_guard import SsrfBlocked

    monkeypatch.delenv("AGENTCC_ALLOW_PRIVATE_PROVIDER_URLS", raising=False)
    cfg = ConnectorConfig(
        api_key="k",
        livekit_api_secret="s",
        assistant_id="agent-1",
        livekit_url="wss://169.254.169.254/room",
        room_name="room-1",
        call_id="call-1",
    )
    connector = LiveKitBridgeConnector(cfg)
    with pytest.raises(LiveKitUrlRefused) as exc_info:
        asyncio.run(connector.connect())
    assert isinstance(exc_info.value, SsrfBlocked)

    async def _check_redirect_hook():
        session = create_livekit_aiohttp_session(allow_private=False, plain=False)
        try:
            return [
                hook
                for trace in session.trace_configs
                for hook in trace.on_request_redirect
            ]
        finally:
            await session.close()

    hooks = asyncio.run(_check_redirect_hook())
    assert livekit_url_policy._refuse_redirect in hooks


def test_phone_telephony_livekit_request_checks_ssrf_and_disables_redirects():
    import requests

    from simulate.services.phone_telephony import _livekit_room_request
    from tfc.utils.ssrf_guard import SsrfBlocked

    with pytest.raises(SsrfBlocked):
        _livekit_room_request(
            url="https://127.0.0.1:7880",
            api_key="k",
            api_secret="s",
            method="DeleteRoom",
            body={"room": "r"},
            customer_url=True,
        )

    redirect_resp = SimpleNamespace(status_code=302, content=b"")
    with (
        patch(
            "simulate.services.harness_credential_probes.safe_fetch",
            return_value=redirect_resp,
        ) as mock_fetch,
        pytest.raises(requests.HTTPError, match="redirected"),
    ):
        _livekit_room_request(
            url="https://livekit.example.com",
            api_key="k",
            api_secret="s",
            method="DeleteRoom",
            body={"room": "r"},
            customer_url=True,
        )
    assert mock_fetch.call_args.kwargs["follow_redirects"] is False


# ---------------------------------------------------------------------------
# 7. Observe monitor delivery credential encryption & masking
# ---------------------------------------------------------------------------


def test_monitor_delivery_credentials_encrypt_decrypt_and_mask():
    from tracer.models.monitor import (
        ENCRYPTED_DELIVERY_PREFIX,
        decrypt_delivery_credential,
        encrypt_delivery_credential,
        mask_delivery_credential,
    )
    from tracer.serializers.monitor import UserAlertMonitorDetailSerializer

    secret = "https://hooks.slack.com/services/T00000000/B00000000/SECRETVALUE9999"
    enc = encrypt_delivery_credential(secret)
    assert enc.startswith(ENCRYPTED_DELIVERY_PREFIX)
    assert secret not in enc
    assert decrypt_delivery_credential(enc) == secret
    assert decrypt_delivery_credential(secret) == secret  # legacy plaintext fallback

    masked = mask_delivery_credential(secret)
    assert masked.startswith("https://hooks.slack.com/")
    assert "****" in masked
    assert "SECRETVALUE" not in masked

    ser = UserAlertMonitorDetailSerializer()
    with patch(
        "rest_framework.serializers.ModelSerializer.to_representation",
        return_value={
            "id": "m1",
            "slack_webhook_url": secret,
            "webhook_url": "https://example.com/hook/tok-abcdef",
            "pagerduty_routing_key": "pd-routing-key-secret-1234",
            "dynatrace_api_token": "dt0c01.PUB.SECRETTOKEN9876",
        },
    ):
        rep = ser.to_representation(SimpleNamespace(id="m1"))
    assert "****" in rep["slack_webhook_url"]
    assert "SECRETVALUE" not in rep["slack_webhook_url"]
    assert "****" in rep["webhook_url"]
    assert "tok-abcdef" not in rep["webhook_url"]
    assert "****" in rep["pagerduty_routing_key"]
    assert "pd-routing-key-secret" not in rep["pagerduty_routing_key"]
    assert "****" in rep["dynatrace_api_token"]
    assert "SECRETTOKEN" not in rep["dynatrace_api_token"]


# ---------------------------------------------------------------------------
# 8. Deployment workspace ownership verification (fail-closed)
# ---------------------------------------------------------------------------


def test_deployment_workspace_ownership_verification_is_fail_closed():
    from tracer.services.deployment_ownership import (
        DeploymentOwnershipError,
        verify_deployment_workspace_ownership,
    )

    with pytest.raises(DeploymentOwnershipError) as exc_unconf:
        verify_deployment_workspace_ownership(
            deployment_id="dep-123",
            organization_id="org-1",
            workspace_id="ws-1",
            base_url="",
        )
    assert exc_unconf.value.status_code == 503

    not_found = MagicMock(status_code=404)
    with (
        patch("requests.get", return_value=not_found),
        pytest.raises(DeploymentOwnershipError) as exc_404,
    ):
        verify_deployment_workspace_ownership(
            deployment_id="dep-missing",
            organization_id="org-1",
            workspace_id="ws-1",
            base_url="https://ee.internal",
        )
    assert exc_404.value.status_code == 404

    wrong_ws = MagicMock(status_code=200)
    wrong_ws.json.return_value = {
        "deployment": {
            "id": "dep-123",
            "organization_id": "org-1",
            "workspace_id": "ws-OTHER",
            "name": "other",
        }
    }
    with (
        patch("requests.get", return_value=wrong_ws),
        pytest.raises(DeploymentOwnershipError) as exc_403,
    ):
        verify_deployment_workspace_ownership(
            deployment_id="dep-123",
            organization_id="org-1",
            workspace_id="ws-1",
            base_url="https://ee.internal",
        )
    assert exc_403.value.status_code == 403

    ok_resp = MagicMock(status_code=200)
    ok_resp.json.return_value = {
        "deployment": {
            "id": "dep-123",
            "organization_id": "org-1",
            "workspace_id": "ws-1",
            "name": "prod-bot",
        }
    }
    with patch("requests.get", return_value=ok_resp) as mock_get:
        verified = verify_deployment_workspace_ownership(
            deployment_id="dep-123",
            organization_id="org-1",
            workspace_id="ws-1",
            base_url="https://ee.internal",
        )
    assert verified.deployment_id == "dep-123"
    assert verified.workspace_id == "ws-1"
    assert mock_get.call_args.kwargs["allow_redirects"] is False


# ---------------------------------------------------------------------------
# 9. Falcon AI upload blocks HTML/SVG and forces attachment disposition
# ---------------------------------------------------------------------------


def test_falcon_ai_file_upload_rejects_html_and_sets_attachment_metadata():
    from ee.falcon_ai.views import FileUploadView

    factory = APIRequestFactory()
    user = SimpleNamespace(is_authenticated=True, id="u1")
    org = SimpleNamespace(id="org-1")

    from rest_framework.views import APIView

    with (
        patch.object(FileUploadView, "permission_classes", []),
        patch.object(FileUploadView, "authentication_classes", []),
        patch.object(FileUploadView, "initial", APIView.initial),
    ):
        view_fn = FileUploadView.as_view()

        req_html = factory.post(
            "/falcon-ai/upload/",
            {
                "file": SimpleUploadedFile(
                    "x.html", b"<h1>xss</h1>", content_type="text/html"
                )
            },
        )
        req_html.organization = org
        force_authenticate(req_html, user=user)
        resp_html = view_fn(req_html)
        assert resp_html.status_code == 400

        req_sniff = factory.post(
            "/falcon-ai/upload/",
            {
                "file": SimpleUploadedFile(
                    "notes.txt",
                    b"<!DOCTYPE html><script>alert(1)</script>",
                    content_type="text/plain",
                )
            },
        )
        req_sniff.organization = org
        force_authenticate(req_sniff, user=user)
        resp_sniff = view_fn(req_sniff)
        assert resp_sniff.status_code == 400

        captured = {}

        class _FakeStorage:
            def presigned_get_object(self, bucket, obj, **kwargs):
                return f"https://storage.local/{bucket}/{obj}?sig=1"

            def bucket_exists(self, bucket):
                return True

            def put_object(
                self,
                bucket_name,
                object_name,
                data,
                length,
                content_type=None,
                metadata=None,
            ):
                captured["metadata"] = metadata

        req_ok = factory.post(
            "/falcon-ai/upload/",
            {
                "file": SimpleUploadedFile(
                    "report.txt", b"hello world", content_type="text/plain"
                )
            },
        )
        req_ok.organization = org
        force_authenticate(req_ok, user=user)
        with (
            patch(
                "tfc.utils.storage_client.get_storage_client",
                return_value=_FakeStorage(),
            ),
            patch("tfc.utils.storage_client.STORAGE_BACKEND", "s3"),
            patch(
                "tfc.utils.storage_client.get_object_url",
                return_value="https://storage.example.com/report.txt",
            ),
            patch("ee.falcon_ai.views.FalconFile.objects.create") as mock_create,
        ):
            mock_create.return_value = SimpleNamespace(
                id="file-1",
                name="report.txt",
                size=11,
                content_type="text/plain",
                storage_url="https://storage.example.com/report.txt",
            )
            resp_ok = view_fn(req_ok)
        assert resp_ok.status_code == 201
        assert captured["metadata"]["Content-Disposition"].startswith("attachment;")
        assert captured["metadata"]["X-Content-Type-Options"] == "nosniff"


# ---------------------------------------------------------------------------
# 10. DRF SafeJSONParser & BoundedContentNegotiation + upload limits
# ---------------------------------------------------------------------------


def test_drf_parser_blocks_byte_transform_charsets_and_oversize_and_accept_bomb():
    from tfc.utils.drf_hardening import BoundedContentNegotiation, SafeJSONParser

    parser = SafeJSONParser()
    assert parser.parse(
        io.BytesIO(b'{"a": 1}'), media_type="application/json; charset=utf-8"
    ) == {"a": 1}

    for bad_charset in ("unicode_escape", "idna", "bz2", "base64", "utf-32"):
        with pytest.raises(ParseError):
            parser.parse(
                io.BytesIO(b'{"a": 1}'),
                media_type=f"application/json; charset={bad_charset}",
            )

    with override_settings(DATA_UPLOAD_MAX_MEMORY_SIZE=16):
        with pytest.raises(ParseError, match="exceeds maximum"):
            parser.parse(
                io.BytesIO(b'{"payload": "aaaaaaaaaaaaaaaaaaaa"}'),
                media_type="application/json",
            )

    neg = BoundedContentNegotiation()
    ok_req = SimpleNamespace(
        META={"HTTP_ACCEPT": "application/json"},
        headers={"Accept": "application/json"},
        query_params={},
    )
    renderer, _ = neg.select_renderer(ok_req, [JSONRenderer()])
    assert isinstance(renderer, JSONRenderer)

    huge_accept = SimpleNamespace(
        META={"HTTP_ACCEPT": "application/json," * 200}, query_params={}
    )
    with pytest.raises(NotAcceptable):
        neg.select_renderer(huge_accept, [JSONRenderer()])

    many_ranges = SimpleNamespace(
        META={"HTTP_ACCEPT": ",".join(f"text/x-{i}" for i in range(25))},
        query_params={},
    )
    with pytest.raises(NotAcceptable):
        neg.select_renderer(many_ranges, [JSONRenderer()])

    assert settings.DATA_UPLOAD_MAX_MEMORY_SIZE <= 10 * 1024 * 1024
    assert settings.FILE_UPLOAD_MAX_MEMORY_SIZE <= 25 * 1024 * 1024


# ---------------------------------------------------------------------------
# 11. Licensing domain-separated HMAC & activation proof
# ---------------------------------------------------------------------------


def test_licensing_uses_domain_separated_hmac_and_activation_proof(monkeypatch):
    from ee.licensing import activation_client, heartbeat
    from ee.licensing.validator import (
        derive_heartbeat_key,
        hash_key,
        verify_hmac_constant_time,
    )

    raw_key = "FA-TEST-LICENSE-KEY-1234"
    stored_hash = hash_key(raw_key)
    hb_key = derive_heartbeat_key(raw_key)
    assert hb_key != stored_hash
    assert hb_key != raw_key

    hb_captured = {}

    def _fake_hb_post(url, content=None, headers=None, timeout=None):
        hb_captured["headers"] = headers
        hb_captured["content"] = content
        return MagicMock(status_code=200)

    monkeypatch.setenv("FUTURE_AGI_LICENSE_KEY", raw_key)
    with (
        patch.object(heartbeat, "is_heartbeat_enabled", return_value=True),
        patch(
            "ee.licensing.activation_client._get_configured_license_key",
            return_value=raw_key,
        ),
        patch(
            "ee.licensing.state.get_snapshot",
            return_value=SimpleNamespace(license_id="lic-1"),
        ),
        patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            return_value=SimpleNamespace(instance_id="inst-1"),
        ),
        patch(
            "tfc.deployment_telemetry.config.get_version",
            return_value="1.0.0",
        ),
        patch(
            "tfc.deployment_telemetry.config.detect_deployment_type",
            return_value="docker",
        ),
        patch.object(heartbeat, "collect_heartbeat_usage", return_value={}),
        patch.object(
            heartbeat,
            "build_heartbeat_payload",
            return_value={"license_id": "lic-1", "sequence": 1},
        ),
        patch.object(httpx, "post", side_effect=_fake_hb_post),
    ):
        assert heartbeat.send_heartbeat() is True

    assert hb_captured["headers"]["X-FutureAGI-Heartbeat-Key-Scheme"] == "hmac-v2"
    expected_hb_sig = hmac.new(hb_key, hb_captured["content"], "sha256").hexdigest()
    assert (
        verify_hmac_constant_time(
            hb_captured["headers"]["X-FutureAGI-Heartbeat-Signature"],
            expected_hb_sig,
        )
        is True
    )
    assert (
        verify_hmac_constant_time(expected_hb_sig, "0" * len(expected_hb_sig)) is False
    )

    act_captured = {}

    def _fake_act_post(url, json=None, headers=None, timeout=None):
        act_captured["headers"] = headers
        act_captured["json"] = json
        resp = MagicMock()
        resp.status_code = 200
        resp.json.return_value = {
            "access_token": "svc-tok",
            "expires_in": 3600,
        }
        return resp

    activation_client._failure_state.last = None
    with (
        patch.object(
            activation_client,
            "_activation_config",
            return_value=("https://license.example.com/activate", stored_hash),
        ),
        patch.object(
            activation_client,
            "_get_configured_license_key",
            return_value=raw_key,
        ),
        patch(
            "tfc.deployment_telemetry.state.get_or_create_telemetry_state",
            return_value=SimpleNamespace(instance_id="inst-1"),
        ),
        patch(
            "tfc.deployment_telemetry.config.get_version",
            return_value="1.0.0",
        ),
        patch.object(httpx, "post", side_effect=_fake_act_post),
    ):
        tok = activation_client._activate()

    assert tok is not None
    # The control plane takes the raw key over TLS and checks a fresh body
    # proof; the stored hash is never sent as a credential.
    body = act_captured["json"]
    assert not act_captured["headers"]
    assert "license_key_hash" not in body
    assert body["license_key"] == raw_key
    ts = body["activation_timestamp"]
    assert isinstance(ts, int)
    expected_proof = hmac.new(
        raw_key.encode(),
        f"futureagi-activation-v2:inst-1:{ts}".encode(),
        "sha256",
    ).hexdigest()
    assert verify_hmac_constant_time(body["activation_proof"], expected_proof) is True
    assert body["activation_proof"] != stored_hash
