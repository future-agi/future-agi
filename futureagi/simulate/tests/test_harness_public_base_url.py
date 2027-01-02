"""Hosted runs reach the platform only through the configured public URL, never
through the Host a request arrives with."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework.test import APIClient

from simulate.models import HostedHarnessJob
from simulate.serializers.harness_release import HarnessDesignRequestSerializer
from simulate.services.harness_designs import design_base_url
from simulate.services.harness_provider import HostedHarnessProvider
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _hostname_from_url
from simulate.tests.test_harness_provider import _v1_payload

CONFIGURED = "https://platform.example"
OTHER_HOST = "other.example"
UNUSABLE = [
    ("", "public_base_url_missing"),
    ("http://platform.example", "public_base_url_invalid"),
    ("https:///no-host", "public_base_url_invalid"),
]


class _Job:
    id = "11111111-1111-1111-1111-111111111111"
    # Past "received" and with no design review, so dispatch starts the workflow.
    state = "queued"
    payload = {
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
        }
    }


@pytest.fixture
def hosted(settings):
    settings.HARNESS_PROVIDER = "daytona"
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.HARNESS_VERSIONING_ENABLED = False
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = []
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    settings.ALLOWED_HOSTS = ["testserver", OTHER_HOST]
    return settings


def _client(user):
    client = APIClient()
    client.force_authenticate(user=user)
    return client


def _post(client, workspace, key, host):
    return client.post(
        "/simulate/api/harness-jobs/",
        _v1_payload(),
        format="json",
        HTTP_HOST=host,
        HTTP_IDEMPOTENCY_KEY=key,
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )


def _other_host_request(**fields):
    return SimpleNamespace(
        headers={},
        get_host=lambda: OTHER_HOST,
        build_absolute_uri=lambda _path: f"https://{OTHER_HOST}/",
        **fields,
    )


def _design_request(user, workspace, key):
    serializer = HarnessDesignRequestSerializer(
        data={
            "name": "Orders",
            "requirements": "Handle purchase inquiries",
            "idempotency_key": key,
        }
    )
    serializer.is_valid(raise_exception=True)
    return _other_host_request(
        user=user,
        organization=user.organization,
        workspace=workspace,
        validated_data=serializer.validated_data,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_start_with_other_host_is_refused_without_an_https_public_url(
    hosted, user, workspace, configured, error
):
    hosted.HARNESS_PUBLIC_BASE_URL = configured

    with (
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch(
            "simulate.services.harness_provider._validate_known_hosted_egress"
        ) as egress,
        patch("simulate.services.harness_usage.require_harness_run_usage"),
    ):
        response = _post(_client(user), workspace, "no-public-url", OTHER_HOST)

    assert response.status_code == 400
    assert response.json()["error"] == error
    assert not HostedHarnessJob.no_workspace_objects.filter(
        organization=user.organization
    ).exists()
    egress.assert_not_called()
    start.assert_not_called()


@pytest.mark.django_db
def test_callback_url_and_allowed_host_ignore_the_request_host(hosted, user, workspace):
    hosted.HARNESS_PUBLIC_BASE_URL = f"{CONFIGURED}/"
    client = _client(user)

    with (
        patch(
            "simulate.services.hosted_harness.create_hosted_job",
            return_value=(_Job(), True),
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        patch(
            "simulate.services.harness_provider._validate_known_hosted_egress"
        ) as egress,
        patch("simulate.services.harness_provider.serialize_job", return_value={}),
        patch("simulate.services.harness_provider._validate_required_credential_files"),
        patch("simulate.services.harness_usage.require_harness_run_usage"),
    ):
        for key, host in (("own-host", "testserver"), ("other-host", OTHER_HOST)):
            response = _post(client, workspace, key, host)
            assert response.status_code == 202

    assert [call.args[1] for call in start.call_args_list] == [CONFIGURED] * 2
    assert [call.args[1] for call in egress.call_args_list] == [CONFIGURED] * 2
    # The sandbox's allowed platform host is read from the workflow's base URL.
    assert _hostname_from_url(start.call_args.args[1]) == "platform.example"


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_preflight_is_refused_without_an_https_public_url(settings, configured, error):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    request = _other_host_request(validated_data=_v1_payload())

    with patch(
        "simulate.services.harness_provider._validate_known_hosted_egress"
    ) as egress:
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 400
    assert response.data["error"] == error
    egress.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_design_start_is_refused_without_an_https_public_url(
    user, workspace, settings, storage, monkeypatch, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    launches = []
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda org: None
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: launches.append(args),
    )

    response = HostedHarnessProvider().create_design(
        _design_request(user, workspace, "design-no-url")
    )

    assert response.status_code == 400
    assert response.data["error"] == error
    assert not HostedHarnessJob.no_workspace_objects.filter(
        idempotency_key="design-no-url"
    ).exists()
    assert launches == []


@pytest.mark.django_db
def test_design_start_uses_the_configured_url_whatever_the_host(
    user, workspace, settings, storage, monkeypatch
):
    settings.HARNESS_PUBLIC_BASE_URL = CONFIGURED
    launches = []
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda org: None
    )
    monkeypatch.setattr(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        lambda *args, **kwargs: launches.append(args),
    )

    response = HostedHarnessProvider().create_design(
        _design_request(user, workspace, "design-configured")
    )

    assert response.status_code == 202, response.data
    job = HostedHarnessJob.no_workspace_objects.get(idempotency_key="design-configured")
    assert [(args[0], args[1]) for args in launches] == [(str(job.id), CONFIGURED)]


def test_design_base_url_ignores_the_request_host(settings):
    settings.HARNESS_PUBLIC_BASE_URL = f"{CONFIGURED}/"

    assert design_base_url(_other_host_request()) == CONFIGURED


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_design_base_url_refuses_a_missing_or_plain_http_url(
    settings, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured

    with pytest.raises(HostedHarnessError) as refused:
        design_base_url(_other_host_request())

    assert refused.value.code == error


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_reruns_are_refused_without_an_https_public_url(settings, configured, error):
    from simulate.services.hosted_harness import rerun_calls_in_run

    settings.HARNESS_PUBLIC_BASE_URL = configured
    with pytest.raises(HostedHarnessError) as saved:
        HostedHarnessProvider().rerun_saved(
            "job", organization=None, workspace=None, environment_values={}
        )
    with pytest.raises(HostedHarnessError) as calls:
        rerun_calls_in_run(None, [])

    assert saved.value.code == error
    assert calls.value.code == error
    assert "HARNESS_PUBLIC_BASE_URL" not in saved.value.message
    assert "HARNESS_PUBLIC_BASE_URL" not in calls.value.message


def test_self_hosted_https_api_url_fallback_and_cloud_isolation(settings):
    from simulate.services.agent_fix_sandbox import _public_base_url as fix_url
    from simulate.services.hosted_harness import _require_public_base_url

    settings.HARNESS_PUBLIC_BASE_URL = ""
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "https://api.selfhost.example/"
    settings.BASE_URL = "http://localhost:8000"

    assert design_base_url(_other_host_request()) == "https://api.selfhost.example"
    assert _require_public_base_url() == "https://api.selfhost.example"
    assert fix_url() == "https://api.selfhost.example"

    # Cloud deployments never fall back to FI_API_PUBLIC_URL or BASE_URL.
    settings.CLOUD_DEPLOYMENT = "US"
    with pytest.raises(HostedHarnessError) as cloud_missing:
        design_base_url(_other_host_request())
    assert cloud_missing.value.code == "public_base_url_missing"
    assert "HARNESS_PUBLIC_BASE_URL" not in cloud_missing.value.message
    assert cloud_missing.value.as_dict()["docs_path"].startswith("/docs/")


def test_unconfigured_self_host_returns_actionable_non_env_var_error(settings):
    settings.HARNESS_PUBLIC_BASE_URL = ""
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "http://localhost:8000"
    settings.BASE_URL = "http://localhost:8000"

    request = _other_host_request(validated_data=_v1_payload())
    with patch("simulate.services.harness_provider._validate_known_hosted_egress"):
        response = HostedHarnessProvider().preflight(request)

    assert response.status_code == 400
    assert response.data["error"] == "public_base_url_missing"
    assert "HARNESS_PUBLIC_BASE_URL" not in response.data["message"]
    assert "HTTPS" in response.data["message"]
    assert response.data["docs_path"] == "/docs/self-hosting/configuration/reference"
    assert response.data["action"]


def test_harness_design_view_self_hosted_error_and_https_fallback(
    settings, monkeypatch
):
    """End-to-end DRF view test for POST /simulate/api/harness-environment-designs/
    covering both unconfigured self-host (clean actionable error, no raw env var)
    and self-host with trusted HTTPS FI_API_PUBLIC_URL (proceeds to submission)."""
    from rest_framework.test import APIRequestFactory, force_authenticate

    from simulate.views.harness_release import HarnessDesignViewSet

    org = SimpleNamespace(id="org-1")
    workspace = SimpleNamespace(id="ws-1")
    fake_user = SimpleNamespace(
        id="user-1",
        is_authenticated=True,
        organization=org,
        workspace=workspace,
    )
    factory = APIRequestFactory()
    view = HarnessDesignViewSet.as_view({"post": "create"})

    monkeypatch.setattr(
        "simulate.services.harness_provider.request_organization", lambda _req: org
    )
    monkeypatch.setattr(
        "simulate.services.harness_provider.request_workspace", lambda _req: workspace
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring", lambda _org: None
    )

    body = {
        "name": "Refund desk",
        "requirements": "Handle customer refund inquiries and escalate over 500 dollars.",
        "idempotency_key": "design-view-e2e-1",
    }

    # 1. Unconfigured self-host: clean structured error, no raw env var.
    settings.HARNESS_PUBLIC_BASE_URL = ""
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "http://localhost:8000"
    settings.BASE_URL = "http://localhost:8000"

    req_unconfigured = factory.post(
        "/simulate/api/harness-environment-designs/", body, format="json"
    )
    force_authenticate(req_unconfigured, user=fake_user)
    with patch(
        "simulate.services.harness_designs.design_payload",
        return_value={"metadata": {"design": True}},
    ):
        resp = view(req_unconfigured)
    assert resp.status_code == 400
    assert resp.data["error"] == "public_base_url_missing"
    assert "HARNESS_PUBLIC_BASE_URL" not in resp.data["message"]
    assert resp.data["docs_path"] == "/docs/self-hosting/configuration/reference"

    # 2. Self-host with trusted HTTPS API URL: resolves callback URL cleanly and dispatches.
    settings.FI_API_PUBLIC_URL = "https://api.selfhost.example/"
    captured = {}

    def fake_submit_design(self, request, organization, payload, idempotency_key):
        from rest_framework.response import Response

        captured["base_url"] = design_base_url(request)
        captured["idempotency_key"] = idempotency_key
        return Response({"id": "job-1", "state": "queued"}, status=202)

    req_https = factory.post(
        "/simulate/api/harness-environment-designs/", body, format="json"
    )
    force_authenticate(req_https, user=fake_user)
    with (
        patch(
            "simulate.services.harness_designs.design_payload",
            return_value={"metadata": {"design": True}},
        ),
        patch.object(HostedHarnessProvider, "_submit_design", fake_submit_design),
    ):
        resp_ok = view(req_https)
    assert resp_ok.status_code == 202
    assert captured["base_url"] == "https://api.selfhost.example"
    assert captured["idempotency_key"] == "design-view-e2e-1"


@pytest.mark.parametrize(("configured", "expected_code"), UNUSABLE)
def test_preview_run_marks_unrunnable_without_public_https_callback_url(
    settings, configured, expected_code
):
    """Run-plan readiness preview must report runnable=False when no valid
    public HTTPS callback URL is configured so UI and CLI dry-run match launch."""
    from simulate.services.harness_versioning.run_warnings import preview_run

    settings.HARNESS_PUBLIC_BASE_URL = configured
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "http://localhost:8000"
    settings.BASE_URL = "http://localhost:8000"

    fake_env = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        scenario_registrations=SimpleNamespace(
            exclude=lambda **_kw: SimpleNamespace(count=lambda: 1)
        ),
    )

    with (
        patch(
            "simulate.services.harness_versioning.run_warnings.resolve_run_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.refuse_unpaired_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.composition_of",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_tool_reach.run_verdict",
            return_value={
                "blocked_tools": [],
                "runnable": True,
                "blocked_code": None,
                "held_back": 0,
            },
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings._readiness_blocked",
            return_value=0,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.run_warnings",
            return_value=[],
        ),
        patch(
            "simulate.services.hosted_harness._resolve_scenario_modality",
            return_value="chat",
        ),
        patch(
            "simulate.selectors.run_cost.estimate_run",
            return_value={"available": False, "reason": "no_history"},
        ),
    ):
        plan = preview_run(fake_env, scenario_keys=["s1"])

    assert plan["runnable"] is False
    assert plan["blocked_code"] == "all_cases_blocked"
    warning_codes = [w["code"] for w in plan["warnings"]]
    assert expected_code in warning_codes
    assert all("HARNESS_PUBLIC_BASE_URL" not in w["message"] for w in plan["warnings"])


def test_preview_run_is_runnable_with_self_hosted_https_fallback(settings, monkeypatch):
    """Self-hosted installs with an HTTPS FI_API_PUBLIC_URL and configured sandbox report runnable=True."""
    from simulate.services.harness_versioning.run_warnings import preview_run

    settings.HARNESS_PUBLIC_BASE_URL = ""
    settings.CLOUD_DEPLOYMENT = ""
    settings.FI_API_PUBLIC_URL = "https://api.selfhost.example"
    settings.BASE_URL = "http://localhost:8000"
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = "test-sandbox-key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-snapshot-v1"
    monkeypatch.setenv("OPENAI_API_KEY", "test-simulator-key")

    fake_env = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        scenario_registrations=SimpleNamespace(
            exclude=lambda **_kw: SimpleNamespace(count=lambda: 1)
        ),
    )

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch(
            "simulate.services.harness_versioning.run_warnings.resolve_run_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.refuse_unpaired_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.composition_of",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_tool_reach.run_verdict",
            return_value={
                "blocked_tools": [],
                "runnable": True,
                "blocked_code": None,
                "held_back": 0,
            },
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings._readiness_blocked",
            return_value=0,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.run_warnings",
            return_value=[],
        ),
        patch(
            "simulate.services.hosted_harness._resolve_scenario_modality",
            return_value="chat",
        ),
        patch(
            "simulate.selectors.run_cost.estimate_run",
            return_value={"available": False, "reason": "no_history"},
        ),
    ):
        plan = preview_run(fake_env, scenario_keys=["s1"])

    assert plan["runnable"] is True
    assert plan["blocked_code"] is None
    assert plan["warnings"] == []


def test_preview_run_blocks_when_https_set_but_sandbox_unconfigured_no_raw_env_vars(
    settings,
):
    """Setting HTTPS callback without sandbox credentials still blocks preview_run with product copy."""
    from simulate.services.harness_versioning.run_warnings import preview_run

    settings.HARNESS_PUBLIC_BASE_URL = "https://api.selfhost.example"
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = ""
    settings.ALK_DAYTONA_SNAPSHOT = ""
    settings.ALK_DAYTONA_DOCKERFILE = ""

    fake_env = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        scenario_registrations=SimpleNamespace(
            exclude=lambda **_kw: SimpleNamespace(count=lambda: 1)
        ),
    )

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch(
            "simulate.services.harness_versioning.run_warnings.resolve_run_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.refuse_unpaired_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.composition_of",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_tool_reach.run_verdict",
            return_value={
                "blocked_tools": [],
                "runnable": True,
                "blocked_code": None,
                "held_back": 0,
            },
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings._readiness_blocked",
            return_value=0,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.run_warnings",
            return_value=[],
        ),
        patch(
            "simulate.services.hosted_harness._resolve_scenario_modality",
            return_value="chat",
        ),
        patch(
            "simulate.selectors.run_cost.estimate_run",
            return_value={"available": False, "reason": "no_history"},
        ),
    ):
        plan = preview_run(fake_env, scenario_keys=["s1"])

    assert plan["runnable"] is False
    assert plan["blocked_code"] == "all_cases_blocked"
    codes = [w["code"] for w in plan["warnings"]]
    assert "sandbox_provider_not_configured" in codes
    for w in plan["warnings"]:
        assert "DAYTONA_API_KEY" not in w["message"]
        assert "ALK_DAYTONA_" not in w["message"]
        assert "HARNESS_PUBLIC_BASE_URL" not in w["message"]
        assert w["details"]["docs_path"] == "/docs/self-hosting/configuration/reference"


def test_hosted_harness_gateway_sandbox_errors_omit_raw_env_vars(settings):
    """HostedHarnessGateway maps missing sandbox SDK/credentials to clean product copy."""
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.services.hosted_sandbox.base import (
        SandboxProviderConfigurationError,
        SandboxProviderUnavailableError,
    )

    with patch(
        "simulate.services.hosted_harness_gateway.get_sandbox_provider",
        side_effect=SandboxProviderConfigurationError(
            "DAYTONA_API_KEY and either ALK_DAYTONA_SNAPSHOT or ALK_DAYTONA_DOCKERFILE are required"
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            HostedHarnessGateway(require_provider=True)
    assert exc_info.value.code == "sandbox_provider_not_configured"
    assert "DAYTONA_API_KEY" not in exc_info.value.message
    assert "ALK_DAYTONA_" not in exc_info.value.message

    with patch(
        "simulate.services.hosted_harness_gateway.get_sandbox_provider",
        side_effect=SandboxProviderUnavailableError("Daytona", "daytona"),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            HostedHarnessGateway(require_provider=True)
    assert exc_info.value.code == "sandbox_sdk_missing"
    assert "EXTRAS=sandbox" not in exc_info.value.message
    assert "Dockerfile.oss" not in exc_info.value.message


def test_hosted_runner_preflight_blockers_flags_missing_simulator_model(
    settings, monkeypatch
):
    """Preflight blocks when neither AI Gateway nor simulator model credentials exist,
    and HarnessRunWarningSerializer preserves details.docs_path for the UI."""
    from simulate.serializers.harness_job import HarnessRunWarningSerializer
    from simulate.services.harness_versioning.run_warnings import preview_run

    settings.HARNESS_PUBLIC_BASE_URL = "https://api.selfhost.example"
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"
    settings.DAYTONA_API_KEY = "test-sandbox-key"
    settings.ALK_DAYTONA_SNAPSHOT = "alk-snapshot-v1"
    for name in (
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_BASE_URL",
        "AGENTCC_HARNESS_API_KEY",
        "AGENTCC_INTERNAL_API_KEY",
        "SIMULATOR_LLM_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "VERTEX_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "AZURE_OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
        if hasattr(settings, name):
            setattr(settings, name, "")

    fake_env = SimpleNamespace(
        id="11111111-1111-1111-1111-111111111111",
        scenario_registrations=SimpleNamespace(
            exclude=lambda **_kw: SimpleNamespace(count=lambda: 1)
        ),
    )

    with (
        patch("importlib.util.find_spec", return_value=object()),
        patch(
            "simulate.services.harness_versioning.run_warnings.resolve_run_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.refuse_unpaired_pins",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_releases.composition_of",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_tool_reach.run_verdict",
            return_value={
                "blocked_tools": [],
                "runnable": True,
                "blocked_code": None,
                "held_back": 0,
            },
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings._readiness_blocked",
            return_value=0,
        ),
        patch(
            "simulate.services.harness_versioning.run_warnings.run_warnings",
            return_value=[],
        ),
        patch(
            "simulate.services.hosted_harness._resolve_scenario_modality",
            return_value="chat",
        ),
        patch(
            "simulate.selectors.run_cost.estimate_run",
            return_value={"available": False, "reason": "no_history"},
        ),
    ):
        plan = preview_run(fake_env, scenario_keys=["s1"])

    assert plan["runnable"] is False
    codes = [w["code"] for w in plan["warnings"]]
    assert "simulator_model_not_configured" in codes

    serialized = HarnessRunWarningSerializer(plan["warnings"], many=True).data
    sim_warning = next(
        w for w in serialized if w["code"] == "simulator_model_not_configured"
    )
    assert sim_warning["details"] == {
        "docs_path": "/docs/self-hosting/configuration/reference"
    }
    assert "OPENAI_API_KEY" not in sim_warning["message"]
    assert "AGENTCC_" not in sim_warning["message"]


@pytest.mark.parametrize(
    ("key", "configured"),
    [
        ("AGENTCC_HARNESS_API_KEY", True),
        # The API process may hold only this one; the worker holds the harness key.
        ("AGENTCC_INTERNAL_API_KEY", True),
        (None, False),
    ],
)
def test_run_check_accepts_either_gateway_key(settings, monkeypatch, key, configured):
    from simulate.services.hosted_harness_ingress import (
        hosted_runner_preflight_blockers,
    )

    for name in (
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_HARNESS_API_KEY",
        "AGENTCC_INTERNAL_API_KEY",
        "SIMULATOR_LLM_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "VERTEX_PROJECT",
        "GOOGLE_CLOUD_PROJECT",
        "AZURE_OPENAI_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
        if hasattr(settings, name):
            setattr(settings, name, "")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    if key:
        monkeypatch.setenv(key, "gateway-key")

    codes = {blocker["code"] for blocker in hosted_runner_preflight_blockers()}

    assert ("simulator_model_not_configured" not in codes) is configured
