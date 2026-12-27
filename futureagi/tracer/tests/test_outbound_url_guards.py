"""Real-user-path tests for outbound address checks on server-side fetches and hooks.

Covers:
1. Vapi call-log backfill (`tracer.utils.vapi_recording.VapiRecordingService`)
2. Metric monitor Slack webhooks (serializer routes + `_send_slack_notification`)
3. External Langfuse evaluation configs (SDK configure route + score delivery)
"""

import contextlib
import gzip
import importlib.util
import json
import socket
import uuid
from unittest.mock import Mock, patch

import httpcore
import httpx
import pytest
import urllib3
from opentelemetry.instrumentation.utils import suppress_http_instrumentation
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import OrgApiKey
from model_hub.models.evals_metric import CompositeEvalChild, EvalTemplate
from tfc.constants.api_calls import APICallStatusChoices
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.utils import ssrf_guard
from tfc.utils.ssrf_guard import SsrfBlocked
from tfc.utils.ssrf_httpx import _PinnedBackend
from tracer.models.external_eval_config import (
    ExternalEvalConfig,
    PlatformChoices,
    StatusChoices,
)
from tracer.models.monitor import UserAlertMonitor
from tracer.utils import external_eval as external_eval_module
from tracer.utils.monitor import _send_slack_notification
from tracer.utils.vapi_recording import VapiRecordingService

PUBLIC_IP = "93.184.216.34"
_REAL_GETADDRINFO = socket.getaddrinfo
_LOCAL_SERVICE_PORTS = frozenset(
    {5432, 6379, 15432, 16379, "5432", "6379", "15432", "16379"}
)


class _FakeDNS:
    """Table-backed `socket.getaddrinfo` stand-in with no external network."""

    def __init__(self, table: dict[str, list[str]]):
        self.table = dict(table)
        self.calls: list[str] = []

    def __call__(self, host, port, *args, **kwargs):
        if port in _LOCAL_SERVICE_PORTS:
            return _REAL_GETADDRINFO(host, port, *args, **kwargs)
        if isinstance(host, bytes):
            host = host.decode("ascii")
        self.calls.append(host)
        try:
            addresses = self.table[host]
        except KeyError:
            raise socket.gaierror(socket.EAI_NONAME, "not known") from None
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port or 0),
            )
            for ip in addresses
        ]


class _Connected(Exception):
    """Sentinel raised by patched `httpcore.SyncBackend.connect_tcp`."""


def _upstream_response(status_code: int, body: bytes = b"", headers=None) -> Mock:
    """Return a urllib3-like response suitable for pinned connection pools."""
    response = Mock()
    response.status = status_code
    response.headers = urllib3.HTTPHeaderDict(headers or {})
    response.stream.return_value = iter([body] if body else [])
    return response


@pytest.fixture
def fake_dns(monkeypatch):
    dns = _FakeDNS(
        {
            "logs.public.example": [PUBLIC_IP],
            "public.example": [PUBLIC_IP],
            "rebind.example": ["10.0.0.5"],
            "hooks.slack.com": [PUBLIC_IP],
            "hooks.slack.example": [PUBLIC_IP],
            "private.slack.example": ["10.0.0.9"],
            "rebound.slack.example": ["127.0.0.1"],
            "langfuse.public.example": [PUBLIC_IP],
            "rebound.langfuse.example": ["10.0.0.8"],
        }
    )
    # Private hosts turned off by the operator. Unset, webhooks still refuse
    # them and a self-hosted Langfuse is allowed; that has its own tests below.
    monkeypatch.setenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", "false")
    monkeypatch.delenv("CLOUD_DEPLOYMENT", raising=False)
    monkeypatch.setattr(ssrf_guard.socket, "getaddrinfo", dns)
    return dns


@pytest.fixture
def allow_monitor_create(monkeypatch):
    monkeypatch.setattr(
        "tfc.ee_gating.check_ee_can_create", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(
        "tracer.views.alerts.check_ee_can_create", lambda *args, **kwargs: None
    )


@pytest.fixture
def jwt_client(user, workspace):
    """Real JWT bearer client obtained via POST /accounts/token/."""
    login_client = APIClient()
    login = login_client.post(
        "/accounts/token/",
        {"email": user.email, "password": "testpassword123"},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.json()
    access = login.json()["access"]
    clear_workspace_context()
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def sdk_api_client(db, organization, user, workspace):
    """Real APIKeyAuthentication client backed by an OrgApiKey row."""
    api_key = OrgApiKey.objects.create(
        organization=organization,
        user=user,
        api_key=f"guard_api_{uuid.uuid4().hex[:12]}",
        secret_key=f"guard_secret_{uuid.uuid4().hex[:12]}",
        name="Outbound Guard Key",
        enabled=True,
        type="user",
    )
    clear_workspace_context()
    client = APIClient()
    client.credentials(
        HTTP_X_API_KEY=api_key.api_key,
        HTTP_X_SECRET_KEY=api_key.secret_key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


@pytest.fixture
def langfuse_eval_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name=f"outbound_guard_eval_{uuid.uuid4().hex[:8]}",
        description="Template for outbound destination validation tests",
        eval_id=999401,
        organization=organization,
        workspace=workspace,
        owner="user",
        config={
            "eval_type_id": "OutboundGuardEval",
            "required_keys": ["input", "output"],
            "optional_keys": [],
        },
    )


# ── 1. Vapi call-log backfill ──────────────────────────────────────────


class TestVapiCallLogsOutboundGuard:
    @pytest.mark.parametrize(
        "url",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1/logs.gz",
            "http://[::1]/logs.gz",
            "http://10.0.0.5/logs.gz",
            "http://localhost/logs.gz",
            "http://metadata.google.internal/computeMetadata/v1/",
            "http://redis/logs.gz",
            "file:///etc/passwd",
            "http://user:pass@public.example/logs.gz",
            "https://rebind.example/logs.gz",
        ],
    )
    def test_refuses_private_metadata_and_internal_legacy_urls(self, fake_dns, url):
        with patch("tfc.utils.ssrf_guard._open_pinned_pool") as open_pool:
            raw = VapiRecordingService.fetch_call_logs_content(
                call_id=None,
                api_key=None,
                legacy_url=url,
                verify_ssl=False,
            )
            records = list(
                VapiRecordingService.iter_parsed_call_log_records(
                    call_id=None,
                    api_key=None,
                    legacy_url=url,
                    verify_ssl=False,
                )
            )

        assert raw is None
        assert records == []
        open_pool.assert_not_called()

    def test_blocks_redirect_from_public_legacy_url_to_private_address(self, fake_dns):
        pool = Mock()
        pool.request.return_value = _upstream_response(
            302, headers={"Location": "http://127.0.0.1/secret.gz"}
        )
        with patch(
            "tfc.utils.ssrf_guard._open_pinned_pool", return_value=pool
        ) as open_pool:
            out = VapiRecordingService.fetch_call_logs_content(
                call_id=None,
                api_key=None,
                legacy_url="https://public.example/logs.gz",
                verify_ssl=False,
            )

        assert out is None
        open_pool.assert_called_once()
        assert open_pool.call_args.args[:4] == (
            "https",
            PUBLIC_IP,
            "public.example",
            443,
        )

    def test_public_legacy_url_uses_pinned_ip_and_tls_even_when_verify_ssl_false(
        self, fake_dns
    ):
        payload = gzip.compress(b'{"level": "info", "message": "ok"}\n')
        with patch("tfc.utils.ssrf_guard.urllib3.HTTPSConnectionPool") as pool_cls:
            pool_cls.return_value.request.return_value = _upstream_response(
                200, body=payload
            )
            records = list(
                VapiRecordingService.iter_parsed_call_log_records(
                    call_id=None,
                    api_key=None,
                    legacy_url="https://logs.public.example/call.jsonl.gz",
                    verify_ssl=False,
                )
            )

        assert records == [{"level": "info", "message": "ok"}]
        pool_cls.assert_called_once()
        assert pool_cls.call_args.args == (PUBLIC_IP,)
        assert pool_cls.call_args.kwargs["assert_hostname"] == "logs.public.example"
        assert pool_cls.call_args.kwargs["server_hostname"] == "logs.public.example"
        assert pool_cls.call_args.kwargs["cert_reqs"] == "CERT_REQUIRED"

    def test_tier2_blocked_log_omits_raw_legacy_url(self, fake_dns):
        logged: list[tuple] = []

        def capture(*args, **kwargs):
            logged.append((args, kwargs))

        with patch("tracer.utils.vapi_recording.logger.warning", side_effect=capture):
            out = VapiRecordingService.fetch_call_logs_content(
                call_id="cid-redacted",
                api_key=None,
                legacy_url="http://169.254.169.254/signed?sig=secret-token-xyz",
                verify_ssl=False,
            )

        assert out is None
        assert any(args == ("vapi_call_logs_tier2_blocked",) for args, _ in logged)
        assert "secret-token-xyz" not in repr(logged)
        assert "169.254.169.254" not in repr(logged)


# ── 2. Metric monitor Slack webhook validation & delivery ──────────────


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestMetricMonitorSlackWebhookGuard:
    @staticmethod
    def _monitor_payload(observe_project, name: str, slack_url: str) -> dict:
        return {
            "project": str(observe_project.id),
            "name": name,
            "metric_type": "count_of_errors",
            "threshold_operator": "greater_than",
            "threshold_type": "static",
            "critical_threshold_value": 1,
            "alert_frequency": 60,
            "slack_webhook_url": slack_url,
        }

    @pytest.mark.parametrize(
        "slack_url",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1/services/T/B/X",
            "http://[::1]/services/T/B/X",
            "https://user:pass@hooks.slack.example/services/T/B/X",
            "https://private.slack.example/services/T/B/X",
        ],
    )
    def test_user_alerts_create_rejects_unsafe_slack_webhook_urls(
        self, jwt_client, observe_project, allow_monitor_create, fake_dns, slack_url
    ):
        name = f"Unsafe Slack {uuid.uuid4().hex[:8]}"
        response = jwt_client.post(
            "/tracer/user-alerts/",
            self._monitor_payload(observe_project, name, slack_url),
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not UserAlertMonitor.no_workspace_objects.filter(name=name).exists()

    def test_user_alerts_create_put_patch_and_legacy_mute_lifecycle(
        self, jwt_client, observe_project, allow_monitor_create, fake_dns
    ):
        name = f"Public Slack {uuid.uuid4().hex[:8]}"
        public_url = "https://hooks.slack.com/services/T1/B2/PUBLIC"
        created = jwt_client.post(
            "/tracer/user-alerts/",
            self._monitor_payload(observe_project, name, public_url),
            format="json",
        )
        assert created.status_code == status.HTTP_200_OK, created.json()
        monitor = UserAlertMonitor.no_workspace_objects.get(name=name)
        assert monitor.slack_webhook_url == public_url

        bad_patch = jwt_client.patch(
            f"/tracer/user-alerts/{monitor.id}/",
            {"slack_webhook_url": "http://169.254.169.254/latest/meta-data/"},
            format="json",
        )
        assert bad_patch.status_code == status.HTTP_400_BAD_REQUEST
        monitor.refresh_from_db()
        assert monitor.slack_webhook_url == public_url

        bad_put = jwt_client.put(
            f"/tracer/user-alerts/{monitor.id}/",
            self._monitor_payload(
                observe_project, name, "http://127.0.0.1/services/T/B/BAD"
            ),
            format="json",
        )
        assert bad_put.status_code == status.HTTP_400_BAD_REQUEST
        monitor.refresh_from_db()
        assert monitor.slack_webhook_url == public_url

        # Existing legacy rows with unvalidated URLs can still be muted via PATCH.
        UserAlertMonitor.no_workspace_objects.filter(pk=monitor.pk).update(
            slack_webhook_url="http://127.0.0.1/legacy-hook"
        )
        muted = jwt_client.patch(
            f"/tracer/user-alerts/{monitor.id}/",
            {"is_mute": True},
            format="json",
        )
        assert muted.status_code == status.HTTP_200_OK, muted.json()
        monitor.refresh_from_db()
        assert monitor.is_mute is True

    def test_central_alerts_metric_create_and_patch_validate_slack_webhook_url(
        self, jwt_client, observe_project, allow_monitor_create, fake_dns
    ):
        unsafe_name = f"Central Unsafe {uuid.uuid4().hex[:8]}"
        rejected = jwt_client.post(
            "/tracer/alerts/",
            {
                "kind": "metric",
                **self._monitor_payload(
                    observe_project,
                    unsafe_name,
                    "http://169.254.169.254/latest/meta-data/",
                ),
            },
            format="json",
        )
        assert rejected.status_code == status.HTTP_400_BAD_REQUEST
        assert not UserAlertMonitor.no_workspace_objects.filter(
            name=unsafe_name
        ).exists()

        safe_name = f"Central Safe {uuid.uuid4().hex[:8]}"
        public_url = "https://hooks.slack.com/services/T1/B2/CENTRAL"
        created = jwt_client.post(
            "/tracer/alerts/",
            {
                "kind": "metric",
                **self._monitor_payload(observe_project, safe_name, public_url),
            },
            format="json",
        )
        assert created.status_code == status.HTTP_201_CREATED, created.json()
        alert_id = created.json()["result"]["id"]

        bad_patch = jwt_client.patch(
            f"/tracer/alerts/metric/{alert_id}/",
            {"slack_webhook_url": "http://127.0.0.1/services/T/B/BAD"},
            format="json",
        )
        assert bad_patch.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            UserAlertMonitor.no_workspace_objects.get(pk=alert_id).slack_webhook_url
            == public_url
        )

        disabled = jwt_client.patch(
            f"/tracer/alerts/metric/{alert_id}/",
            {"enabled": False},
            format="json",
        )
        assert disabled.status_code == status.HTTP_200_OK
        assert UserAlertMonitor.no_workspace_objects.get(pk=alert_id).is_mute is True

    @pytest.mark.parametrize(
        "unsafe_url",
        [
            "http://169.254.169.254/services/T1/B2/SECRET-TOKEN",
            "https://rebound.slack.example/services/T1/B2/SECRET-TOKEN",
        ],
    )
    def test_send_slack_notification_blocks_unsafe_destinations_and_redacts_logs(
        self, user_alert_monitor, fake_dns, unsafe_url
    ):
        user_alert_monitor.slack_webhook_url = unsafe_url
        logged: list[tuple] = []

        def capture(*args, **kwargs):
            logged.append((args, kwargs))

        with (
            patch("tfc.utils.webhook_delivery._open_pinned_pool") as open_pool,
            patch("tracer.utils.monitor.logger.warning", side_effect=capture),
        ):
            _send_slack_notification(user_alert_monitor, "Error spike", "critical")

        open_pool.assert_not_called()
        assert logged == [
            (
                ("monitor_slack_destination_invalid",),
                {"monitor_id": str(user_alert_monitor.id)},
            )
        ]
        assert "SECRET-TOKEN" not in repr(logged)

    def test_send_slack_notification_posts_blocks_to_pinned_public_ip(
        self, user_alert_monitor, fake_dns
    ):
        user_alert_monitor.slack_webhook_url = (
            "https://hooks.slack.com/services/T1/B2/SECRET"
        )
        user_alert_monitor.slack_notes = "Check latest deploy"

        with (
            patch("tfc.utils.ssrf_guard.urllib3.HTTPSConnectionPool") as pool_cls,
            patch(
                "tracer.utils.monitor.suppress_http_instrumentation",
                wraps=suppress_http_instrumentation,
            ) as suppress_ctx,
        ):
            pool_cls.return_value.request.return_value = _upstream_response(200)
            _send_slack_notification(user_alert_monitor, "Error spike", "critical")

        suppress_ctx.assert_called_once_with()
        pool_cls.assert_called_once()
        assert pool_cls.call_args.args == (PUBLIC_IP,)
        assert pool_cls.call_args.kwargs["assert_hostname"] == "hooks.slack.com"
        assert pool_cls.call_args.kwargs["server_hostname"] == "hooks.slack.com"
        assert pool_cls.call_args.kwargs["cert_reqs"] == "CERT_REQUIRED"

        req = pool_cls.return_value.request.call_args
        assert req.args == ("POST", "/services/T1/B2/SECRET")
        assert req.kwargs["redirect"] is False
        assert req.kwargs["retries"] is False
        assert req.kwargs["headers"]["Content-Type"] == "application/json"
        assert req.kwargs["headers"]["Host"] == "hooks.slack.com"
        body = json.loads(req.kwargs["body"].decode("utf-8"))
        assert len(body["blocks"]) == 4
        assert body["blocks"][1]["text"]["text"] == "Error spike"
        assert "Check latest deploy" in body["blocks"][3]["text"]["text"]


# ── 3. External evaluation Langfuse destination guard ──────────────────


@pytest.mark.integration
@pytest.mark.api
@pytest.mark.django_db
class TestExternalEvalLangfuseOutboundGuard:
    @staticmethod
    def _configure_payload(template_name: str, eval_name: str, host: str) -> dict:
        return {
            "eval_config": {
                "eval_templates": template_name,
                "inputs": {"input": "prompt", "output": "answer"},
            },
            "platform": "langfuse",
            "custom_eval_name": eval_name,
            "langfuse_secret_key": "sk-lf-test",
            "langfuse_public_key": "pk-lf-test",
            "langfuse_host": host,
        }

    @pytest.mark.parametrize(
        "host",
        [
            "http://169.254.169.254",
            "http://127.0.0.1:3000",
            "http://[::1]:3000",
            "http://localhost:3000",
            "http://metadata.google.internal",
            "http://langfuse.default.svc.cluster.local",
            "http://redis:3000",
            "https://user:pass@langfuse.public.example",
            "ftp://langfuse.public.example",
            "https://rebound.langfuse.example",
        ],
    )
    def test_configure_evaluations_api_rejects_unsafe_langfuse_hosts(
        self, sdk_api_client, langfuse_eval_template, fake_dns, host
    ):
        eval_name = f"unsafe-lf-{uuid.uuid4().hex[:8]}"
        response = sdk_api_client.post(
            "/sdk/api/v1/configure-evaluations/",
            self._configure_payload(langfuse_eval_template.name, eval_name, host),
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ExternalEvalConfig.no_workspace_objects.filter(
            name=eval_name
        ).exists()

    @pytest.mark.parametrize(
        "host",
        ["https://langfuse.public.example", "https://example.invalid"],
    )
    def test_configure_evaluations_api_accepts_public_and_unresolvable_hosts(
        self, sdk_api_client, langfuse_eval_template, fake_dns, host
    ):
        eval_name = f"safe-lf-{uuid.uuid4().hex[:8]}"
        response = sdk_api_client.post(
            "/sdk/api/v1/configure-evaluations/",
            self._configure_payload(langfuse_eval_template.name, eval_name, host),
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        row = ExternalEvalConfig.no_workspace_objects.get(name=eval_name)
        assert row.credentials["langfuse_host"] == host

    @pytest.mark.parametrize(
        "stored_host",
        [
            "http://169.254.169.254",
            "http://127.0.0.1:3000",
            "http://localhost:3000",
            "http://langfuse.default.svc.cluster.local",
            "https://rebound.langfuse.example",
        ],
    )
    def test_send_langfuse_eval_result_rejects_unsafe_stored_host_before_init(
        self, organization, workspace, langfuse_eval_template, fake_dns, stored_host
    ):
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="legacy-lf",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )
        ExternalEvalConfig.no_workspace_objects.filter(pk=config.pk).update(
            credentials={**config.credentials, "langfuse_host": stored_host}
        )
        config.refresh_from_db()

        with patch("langfuse.Langfuse") as langfuse_cls, pytest.raises(SsrfBlocked):
            external_eval_module._send_langfuse_eval_result(config, "Passed", "ok")

        langfuse_cls.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_run_external_eval_config_marks_legacy_unsafe_host_row_failed(
        self, organization, workspace, langfuse_eval_template, fake_dns
    ):
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="legacy-lf-fail",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )
        ExternalEvalConfig.no_workspace_objects.filter(pk=config.pk).update(
            credentials={
                **config.credentials,
                "langfuse_host": "http://169.254.169.254",
            }
        )

        with patch.object(
            external_eval_module,
            "_execute_evaluation_on_external_platform",
            side_effect=lambda cfg: external_eval_module._send_langfuse_eval_result(
                cfg, "Passed", "ok"
            ),
        ):
            external_eval_module.run_external_eval_config(str(config.id))

        reloaded = ExternalEvalConfig.no_workspace_objects.get(pk=config.pk)
        assert reloaded.status == StatusChoices.FAILED
        assert reloaded.error_message

    def test_send_langfuse_eval_result_wires_pinned_no_redirect_httpx_client(
        self, organization, workspace, langfuse_eval_template, fake_dns, monkeypatch
    ):
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="pinned-lf",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )

        with patch("langfuse.Langfuse") as langfuse_cls:
            external_eval_module._send_langfuse_eval_result(config, "Passed", "ok")

        langfuse_cls.assert_called_once()
        kwargs = langfuse_cls.call_args.kwargs
        assert kwargs["host"] == "https://langfuse.public.example"
        http_client = kwargs["httpx_client"]
        assert isinstance(http_client, httpx.Client)
        assert http_client.follow_redirects is False
        assert isinstance(http_client._transport._pool._network_backend, _PinnedBackend)

        seen: list[tuple[str, int]] = []

        def fake_connect_tcp(self, host, port, **connect_kwargs):
            seen.append((host, port))
            raise _Connected(host)

        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect_tcp)
        try:
            with pytest.raises(SsrfBlocked):
                http_client.get("http://127.0.0.1:3000/api/public/scores")
            with pytest.raises(SsrfBlocked):
                http_client.get("https://rebound.langfuse.example/api/public/scores")
            assert seen == []

            with pytest.raises(_Connected):
                http_client.get("https://langfuse.public.example/api/public/scores")
            assert seen == [(PUBLIC_IP, 443)]
        finally:
            http_client.close()

    def test_send_langfuse_eval_result_closes_http_client_on_constructor_error(
        self, organization, workspace, langfuse_eval_template, fake_dns
    ):
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="close-lf",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
            },
            status=StatusChoices.PENDING,
        )
        fake_client = Mock()
        with (
            patch("tracer.utils.external_eval.pinned_client", return_value=fake_client),
            patch("langfuse.Langfuse", side_effect=RuntimeError("init boom")),
            pytest.raises(RuntimeError, match="init boom"),
        ):
            external_eval_module._send_langfuse_eval_result(config, "Passed", "ok")

        fake_client.close.assert_called_once_with()

    @pytest.mark.parametrize(
        "host",
        [
            "http://10.0.0.8:3000",
            "http://192.168.1.5:3000",
            "http://langfuse:3000",
            "http://langfuse.default.svc.cluster.local",
            "https://rebound.langfuse.example",
        ],
    )
    @pytest.mark.parametrize("setting", [None, "", "true"])
    def test_configure_evaluations_api_allows_private_langfuse_hosts_on_self_hosted(
        self,
        sdk_api_client,
        langfuse_eval_template,
        fake_dns,
        monkeypatch,
        setting,
        host,
    ):
        if setting is None:
            monkeypatch.delenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS")
        else:
            monkeypatch.setenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", setting)
        eval_name = f"private-lf-{uuid.uuid4().hex[:8]}"
        response = sdk_api_client.post(
            "/sdk/api/v1/configure-evaluations/",
            self._configure_payload(langfuse_eval_template.name, eval_name, host),
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        row = ExternalEvalConfig.no_workspace_objects.get(name=eval_name)
        assert row.credentials["langfuse_host"] == host

    @pytest.mark.parametrize(
        "host",
        [
            "http://169.254.169.254",
            "http://127.0.0.1:3000",
            "http://[::1]:3000",
            "http://localhost:3000",
            "http://metadata.google.internal",
            "http://0.0.0.0:3000",
            "https://user:pass@10.0.0.8:3000",
            "ftp://10.0.0.8:3000",
        ],
    )
    @pytest.mark.parametrize("setting", [None, "true"])
    def test_configure_evaluations_api_still_rejects_never_allowed_hosts_on_self_hosted(
        self,
        sdk_api_client,
        langfuse_eval_template,
        fake_dns,
        monkeypatch,
        setting,
        host,
    ):
        if setting is None:
            monkeypatch.delenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS")
        else:
            monkeypatch.setenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", setting)
        eval_name = f"never-lf-{uuid.uuid4().hex[:8]}"
        response = sdk_api_client.post(
            "/sdk/api/v1/configure-evaluations/",
            self._configure_payload(langfuse_eval_template.name, eval_name, host),
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ExternalEvalConfig.no_workspace_objects.filter(
            name=eval_name
        ).exists()

    @pytest.mark.parametrize(
        "host",
        [
            "http://10.0.0.8:3000",
            "http://langfuse:3000",
            "https://rebound.langfuse.example",
        ],
    )
    @pytest.mark.parametrize("setting", [None, "true"])
    def test_configure_evaluations_api_refuses_private_hosts_on_managed_cloud(
        self,
        sdk_api_client,
        langfuse_eval_template,
        fake_dns,
        monkeypatch,
        setting,
        host,
    ):
        if setting is None:
            monkeypatch.delenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS")
        else:
            monkeypatch.setenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", setting)
        monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
        eval_name = f"cloud-lf-{uuid.uuid4().hex[:8]}"
        response = sdk_api_client.post(
            "/sdk/api/v1/configure-evaluations/",
            self._configure_payload(langfuse_eval_template.name, eval_name, host),
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ExternalEvalConfig.no_workspace_objects.filter(
            name=eval_name
        ).exists()

    @pytest.mark.parametrize(
        "stored_host",
        [
            "http://10.0.0.8:3000",
            "http://langfuse:3000",
            "https://rebound.langfuse.example",
            "http://127.0.0.1:3000",
            "http://169.254.169.254",
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_run_external_eval_config_blocks_disallowed_host_before_billing_or_execution(
        self, organization, workspace, langfuse_eval_template, fake_dns, stored_host
    ):
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="seeded-blocked-host",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )
        ExternalEvalConfig.no_workspace_objects.filter(pk=config.pk).update(
            credentials={**config.credentials, "langfuse_host": stored_host}
        )

        with (
            patch.object(
                external_eval_module, "_log_and_deduct_cost_for_external_eval"
            ) as bill_mock,
            patch.object(
                external_eval_module, "log_and_deduct_cost_for_api_request"
            ) as deduct_mock,
            patch.object(
                external_eval_module, "_emit_external_eval_usage"
            ) as usage_mock,
            patch.object(external_eval_module, "EvaluationRunner") as runner_cls,
            patch("langfuse.Langfuse") as langfuse_cls,
        ):
            external_eval_module.run_external_eval_config(str(config.id))

        reloaded = ExternalEvalConfig.no_workspace_objects.get(pk=config.pk)
        assert reloaded.status == StatusChoices.FAILED
        assert reloaded.error_message
        assert "langfuse_secret_key" not in reloaded.credentials
        bill_mock.assert_not_called()
        deduct_mock.assert_not_called()
        usage_mock.assert_not_called()
        runner_cls.assert_not_called()
        langfuse_cls.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_run_external_eval_config_composite_blocks_disallowed_host_before_billing_or_children(
        self, organization, workspace, langfuse_eval_template, fake_dns
    ):
        parent = EvalTemplate.objects.create(
            name=f"outbound_composite_{uuid.uuid4().hex[:8]}",
            description="Composite template for outbound destination billing order test",
            eval_id=999402,
            organization=organization,
            workspace=workspace,
            owner="user",
            template_type="composite",
            config={"required_keys": ["input", "output"]},
        )
        CompositeEvalChild.objects.create(
            parent=parent,
            child=langfuse_eval_template,
            order=0,
        )
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=parent,
            name="seeded-composite-blocked",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )
        ExternalEvalConfig.no_workspace_objects.filter(pk=config.pk).update(
            credentials={**config.credentials, "langfuse_host": "http://10.0.0.8:3000"}
        )

        with (
            patch.object(
                external_eval_module, "_log_and_deduct_cost_for_external_eval"
            ) as bill_mock,
            patch(
                "model_hub.utils.composite_execution.execute_composite_children_sync"
            ) as children_mock,
        ):
            external_eval_module.run_external_eval_config(str(config.id))
            reloaded = ExternalEvalConfig.no_workspace_objects.get(pk=config.pk)
            assert reloaded.status == StatusChoices.FAILED
            assert reloaded.error_message
            bill_mock.assert_not_called()
            children_mock.assert_not_called()

            # Direct composite helper call also rejects before billing or children.
            with pytest.raises(SsrfBlocked):
                external_eval_module._execute_composite_on_external_platform(reloaded)
            bill_mock.assert_not_called()
            children_mock.assert_not_called()

    @pytest.mark.parametrize("setting", [None, "true"])
    @pytest.mark.django_db(transaction=True)
    def test_run_external_eval_config_allows_private_host_and_bills_once(
        self,
        organization,
        workspace,
        langfuse_eval_template,
        fake_dns,
        monkeypatch,
        setting,
    ):
        if setting is None:
            monkeypatch.delenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS")
        else:
            monkeypatch.setenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", setting)
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="seeded-private-optin",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://rebound.langfuse.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )
        fake_log_row = Mock(
            status=APICallStatusChoices.PROCESSING.value, log_id="log-1"
        )
        fake_runner = Mock()
        fake_runner._create_eval_instance.return_value = Mock()
        fake_runner.map_fields.return_value = {"input": "a", "output": "b"}

        with contextlib.ExitStack() as stack:
            if importlib.util.find_spec("ee.usage.services.metering") is not None:
                stack.enter_context(
                    patch(
                        "ee.usage.services.metering.check_usage",
                        return_value=Mock(allowed=True),
                    )
                )
            deduct_mock = stack.enter_context(
                patch.object(
                    external_eval_module,
                    "log_and_deduct_cost_for_api_request",
                    return_value=fake_log_row,
                )
            )
            usage_mock = stack.enter_context(
                patch.object(external_eval_module, "_emit_external_eval_usage")
            )
            stack.enter_context(
                patch.object(
                    external_eval_module, "_is_jev_evaluator", return_value=False
                )
            )
            stack.enter_context(
                patch.object(
                    external_eval_module, "EvaluationRunner", return_value=fake_runner
                )
            )
            stack.enter_context(
                patch("evaluations.engine.registry.get_eval_class", return_value=Mock())
            )
            stack.enter_context(
                patch.object(
                    external_eval_module,
                    "_run_external_platform_evaluation",
                    return_value={"value": "Passed", "reason": "ok"},
                )
            )
            langfuse_cls = stack.enter_context(patch("langfuse.Langfuse"))
            external_eval_module.run_external_eval_config(str(config.id))

        reloaded = ExternalEvalConfig.no_workspace_objects.get(pk=config.pk)
        assert reloaded.status == StatusChoices.COMPLETED
        assert "langfuse_secret_key" not in reloaded.credentials
        deduct_mock.assert_called_once()
        usage_mock.assert_called_once()
        langfuse_cls.assert_called_once()

        http_client = langfuse_cls.call_args.kwargs["httpx_client"]
        assert isinstance(http_client, httpx.Client)
        assert http_client.follow_redirects is False
        backend = http_client._transport._pool._network_backend
        assert isinstance(backend, _PinnedBackend)
        assert backend._allow_private is True

        seen: list[tuple[str, int]] = []

        def fake_connect_tcp(self, host, port, **connect_kwargs):
            seen.append((host, port))
            raise _Connected(host)

        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", fake_connect_tcp)
        try:
            with pytest.raises(SsrfBlocked):
                http_client.get("http://127.0.0.1:3000/api/public/scores")
            with pytest.raises(SsrfBlocked):
                http_client.get("http://169.254.169.254/latest/meta-data/")
            assert seen == []

            with pytest.raises(_Connected):
                http_client.get("https://rebound.langfuse.example/api/public/scores")
            assert seen == [("10.0.0.8", 443)]
        finally:
            http_client.close()

    @pytest.mark.parametrize(
        "stored_host",
        [
            "http://127.0.0.1:3000",
            "http://localhost:3000",
            "http://169.254.169.254",
            "http://metadata.google.internal",
        ],
    )
    @pytest.mark.django_db(transaction=True)
    def test_run_external_eval_config_with_private_optin_still_blocks_never_allowed_before_billing(
        self,
        organization,
        workspace,
        langfuse_eval_template,
        fake_dns,
        monkeypatch,
        stored_host,
    ):
        monkeypatch.setenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", "true")
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="seeded-never-optin",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )
        ExternalEvalConfig.no_workspace_objects.filter(pk=config.pk).update(
            credentials={**config.credentials, "langfuse_host": stored_host}
        )

        with (
            patch.object(
                external_eval_module, "_log_and_deduct_cost_for_external_eval"
            ) as bill_mock,
            patch.object(external_eval_module, "EvaluationRunner") as runner_cls,
        ):
            external_eval_module.run_external_eval_config(str(config.id))

        reloaded = ExternalEvalConfig.no_workspace_objects.get(pk=config.pk)
        assert reloaded.status == StatusChoices.FAILED
        bill_mock.assert_not_called()
        runner_cls.assert_not_called()

    @pytest.mark.django_db(transaction=True)
    def test_run_external_eval_config_managed_cloud_blocks_private_host_before_billing(
        self, organization, workspace, langfuse_eval_template, fake_dns, monkeypatch
    ):
        monkeypatch.setenv("INTEGRATIONS_ALLOW_PRIVATE_HOST_URLS", "true")
        monkeypatch.setenv("CLOUD_DEPLOYMENT", "US")
        config = ExternalEvalConfig.objects.create(
            organization=organization,
            workspace=workspace,
            eval_template=langfuse_eval_template,
            name="seeded-cloud-blocked",
            mapping={"input": "a", "output": "b"},
            platform=PlatformChoices.LANGFUSE,
            credentials={
                "langfuse_secret_key": "sk-lf-test",
                "langfuse_public_key": "pk-lf-test",
                "langfuse_host": "https://langfuse.public.example",
                "trace_id": "trace-1",
                "span_id": "span-1",
            },
            status=StatusChoices.PENDING,
        )
        ExternalEvalConfig.no_workspace_objects.filter(pk=config.pk).update(
            credentials={**config.credentials, "langfuse_host": "http://10.0.0.8:3000"}
        )

        with (
            patch.object(
                external_eval_module, "_log_and_deduct_cost_for_external_eval"
            ) as bill_mock,
            patch.object(external_eval_module, "EvaluationRunner") as runner_cls,
        ):
            external_eval_module.run_external_eval_config(str(config.id))

        reloaded = ExternalEvalConfig.no_workspace_objects.get(pk=config.pk)
        assert reloaded.status == StatusChoices.FAILED
        bill_mock.assert_not_called()
        runner_cls.assert_not_called()
