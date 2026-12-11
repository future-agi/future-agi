"""RL runs, hosted evaluations, and fix sandboxes require HARNESS_PUBLIC_BASE_URL."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessJob, HostedHarnessSecret, RlEvaluation
from simulate.services import agent_fix_sandbox, rl_evaluations
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.tests.test_rl_front_door import BASE, ENV, trainer_client
from simulate.tests.test_rl_path_b import chat_agent as _chat_agent_fixture

pytestmark = pytest.mark.django_db

chat_agent = _chat_agent_fixture

CONFIGURED = "https://platform.example"
OTHER_HOST = "other.example"
POLICY_KEY = "sk-trainer-SENTINEL-base-url"
POLICY = {"base_url": "https://trainer.example.com/v1", "api_key": POLICY_KEY}
UNUSABLE = [
    ("", "public_base_url_missing"),
    ("http://platform.example", "public_base_url_invalid"),
    ("https://", "public_base_url_invalid"),
    ("https:///callback", "public_base_url_invalid"),
]


@pytest.fixture(autouse=True)
def rl_settings(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.RL_TEST_EVALUATION_HOSTED_AGENT = True
    settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY = True
    settings.ALLOWED_HOSTS = ["testserver", OTHER_HOST]
    return settings


def _post_run(client, *, host=OTHER_HOST):
    return client.post(
        f"{BASE}/runs",
        json.dumps({"env_name": ENV, "policy": POLICY}),
        content_type="application/json",
        HTTP_HOST=host,
    )


def _post_evaluation(client, *, mode="hosted_agent", policy=None, host=OTHER_HOST):
    return client.post(
        f"{BASE}/evaluations",
        json.dumps(
            {
                "env_name": ENV,
                "checkpoint_id": "ckpt-1",
                "mode": mode,
                "policy": policy or POLICY,
            }
        ),
        content_type="application/json",
        HTTP_HOST=host,
    )


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_rl_run_refuses_missing_http_or_hostless_public_base_url(
    user, workspace, chat_agent, settings, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    client = trainer_client(user, workspace)
    jobs_before = HostedHarnessJob.no_workspace_objects.count()

    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow"
    ) as start:
        response = _post_run(client)

    assert response.status_code == 503
    assert response.json()["error"] == error
    assert HostedHarnessJob.no_workspace_objects.count() == jobs_before
    assert not HostedHarnessSecret.no_workspace_objects.filter(
        organization=user.organization
    ).exists()
    start.assert_not_called()


def test_rl_run_uses_configured_https_public_base_url_ignoring_request_host(
    user, workspace, chat_agent, settings
):
    settings.HARNESS_PUBLIC_BASE_URL = f"{CONFIGURED}/"
    client = trainer_client(user, workspace)

    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow"
    ) as start:
        response = _post_run(client)

    assert response.status_code == 201, response.content
    assert start.call_count == 1
    assert start.call_args.args[1] == CONFIGURED


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_rl_hosted_evaluation_refuses_missing_http_or_hostless_public_base_url(
    user, workspace, chat_agent, settings, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    client = trainer_client(user, workspace)
    jobs_before = HostedHarnessJob.no_workspace_objects.count()

    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow"
    ) as start:
        response = _post_evaluation(client, mode="hosted_agent")

    assert response.status_code == 503
    assert response.json()["error"] == error
    assert not RlEvaluation.no_workspace_objects.filter(
        organization=user.organization
    ).exists()
    assert HostedHarnessJob.no_workspace_objects.count() == jobs_before
    assert not HostedHarnessSecret.no_workspace_objects.filter(
        organization=user.organization
    ).exists()
    start.assert_not_called()


def test_rl_hosted_evaluation_uses_configured_https_url_ignoring_request_host(
    user, workspace, chat_agent, settings
):
    settings.HARNESS_PUBLIC_BASE_URL = f"{CONFIGURED}/"
    client = trainer_client(user, workspace)

    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow"
    ) as start:
        response = _post_evaluation(client, mode="hosted_agent")

    assert response.status_code == 202, response.content
    assert start.call_count == 1
    assert start.call_args.args[1] == CONFIGURED


def test_rl_policy_only_evaluation_does_not_require_public_base_url(
    user, workspace, lock, settings
):
    settings.HARNESS_PUBLIC_BASE_URL = ""
    client = trainer_client(user, workspace)
    policy = {**POLICY, "model": "my-policy"}

    with patch("simulate.services.rl_test_trials.begin") as begin:
        response = _post_evaluation(client, mode="policy_only", policy=policy)

    assert response.status_code == 202, response.content
    begin.assert_called_once()


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_rl_launch_hosted_helper_refuses_unusable_public_base_url(
    user, workspace, chat_agent, settings, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        mode=RlEvaluation.Mode.HOSTED_AGENT,
        checkpoint_id="ckpt-direct",
        env_name=ENV,
        locked_version=chat_agent,
        target_key=f"lock:{chat_agent.id}",
        policy_base_url=POLICY["base_url"],
        policy_secret="",
        request_digest="0" * 64,
        trials=1,
        test_tasks=1,
        total=1,
    )
    request = SimpleNamespace(
        org_api_key=None,
        build_absolute_uri=lambda _path="/": f"https://{OTHER_HOST}/",
    )
    jobs_before = HostedHarnessJob.no_workspace_objects.count()

    with (
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        pytest.raises(HostedHarnessError) as refused,
    ):
        rl_evaluations._launch_hosted(request, evaluation, chat_agent)

    assert refused.value.status_code == 503
    assert refused.value.code == error
    evaluation.refresh_from_db()
    assert evaluation.state == RlEvaluation.State.FAILED
    assert HostedHarnessJob.no_workspace_objects.count() == jobs_before
    start.assert_not_called()


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_agent_fix_sandbox_refuses_missing_http_or_hostless_public_base_url(
    settings, configured, error
):
    settings.AGENT_FIX_E2B_TEMPLATE_REFERENCE = "e2b-template-test"
    settings.HARNESS_PUBLIC_BASE_URL = configured
    fix_run = SimpleNamespace(id="11111111-1111-1111-1111-111111111111")
    provider = SimpleNamespace(max_egress_domains=None)

    with pytest.raises(HostedHarnessError) as direct:
        agent_fix_sandbox._public_base_url()
    assert direct.value.status_code == 503
    assert direct.value.code == error

    with (
        patch.object(
            agent_fix_sandbox, "_validate_resolved_egress_domains"
        ) as validate_egress,
        pytest.raises(HostedHarnessError) as spec_err,
    ):
        agent_fix_sandbox._launch_spec(fix_run, provider)

    assert spec_err.value.status_code == 503
    assert spec_err.value.code == error
    validate_egress.assert_not_called()


def test_agent_fix_sandbox_launch_spec_uses_validated_https_host(settings):
    settings.AGENT_FIX_E2B_TEMPLATE_REFERENCE = "e2b-template-test"
    settings.HARNESS_PUBLIC_BASE_URL = f"{CONFIGURED}/"
    fix_run = SimpleNamespace(id="11111111-1111-1111-1111-111111111111")
    provider = SimpleNamespace(max_egress_domains=None)

    with patch.object(
        agent_fix_sandbox, "_validate_resolved_egress_domains"
    ) as validate_egress:
        spec = agent_fix_sandbox._launch_spec(fix_run, provider)

    assert agent_fix_sandbox._public_base_url() == CONFIGURED
    assert spec.allowed_domains == ("platform.example",)
    validate_egress.assert_called_once_with({"platform.example"}, max_domains=None)


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_public_base_url_status_codes(settings, configured, error):
    settings.HARNESS_PUBLIC_BASE_URL = configured

    with pytest.raises(HostedHarnessError) as default_err:
        public_base_url(None)
    assert default_err.value.status_code == 500
    assert default_err.value.code == error

    with pytest.raises(HostedHarnessError) as custom_err:
        public_base_url(error_status=503)
    assert custom_err.value.status_code == 503
    assert custom_err.value.code == error
