"""Hosted callbacks and collector fallback require an HTTPS HARNESS_PUBLIC_BASE_URL."""

import json
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone

from simulate.models import (
    HostedHarnessConversation,
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessSecret,
    RlEvaluation,
)
from simulate.services import (
    agent_fix_engine,
    agent_fix_sandbox,
    agent_fix_verify,
    evidence_reproduce,
    harness_releases,
    harness_verify,
    hosted_harness_gateway,
    rl_evaluations,
)
from simulate.services.harness_versioning import validation as harness_validation
from simulate.services.hosted_harness import HostedHarnessError, run_idempotency_key
from simulate.services.hosted_harness_conversation import start_conversation_run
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


def _queued_job(user, workspace, *, idempotency_key: str, payload: dict | None = None):
    return HostedHarnessJob.no_workspace_objects.create(
        organization=user.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=idempotency_key,
        request_digest="sha256:" + "0" * 64,
        schema_version="1.0",
        payload=payload
        or {
            "retry": {
                "max_infrastructure_attempts": 3,
                "initial_backoff_seconds": 10,
                "max_backoff_seconds": 120,
            }
        },
        state=HostedHarnessJob.State.QUEUED,
        seed=1,
        scenario_count=1,
        artifact_level="full",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
    )


@pytest.mark.parametrize("configured", [value for value, _ in UNUSABLE])
def test_agent_fix_dispatch_refuses_unusable_public_base_url(
    user, workspace, settings, configured
):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    engine_run = _queued_job(user, workspace, idempotency_key=f"eng-{uuid.uuid4()}")
    verify_run = _queued_job(user, workspace, idempotency_key=f"ver-{uuid.uuid4()}")

    with patch.object(
        agent_fix_engine, "start_hosted_harness_gateway_workflow"
    ) as start_engine:
        agent_fix_engine.dispatch_run(engine_run)

    start_engine.assert_not_called()
    engine_run.refresh_from_db()
    assert engine_run.state == HostedHarnessJob.State.FAILED

    with patch.object(
        agent_fix_verify, "start_hosted_harness_gateway_workflow"
    ) as start_verify:
        agent_fix_verify._dispatch_check_run(verify_run)

    start_verify.assert_not_called()
    verify_run.refresh_from_db()
    assert verify_run.state == HostedHarnessJob.State.FAILED


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_check_dispatch_sites_refuse_unusable_public_base_url(
    user, workspace, settings, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured

    repro_run = _queued_job(user, workspace, idempotency_key=f"repro-{uuid.uuid4()}")
    with (
        patch.object(
            evidence_reproduce, "start_hosted_harness_gateway_workflow"
        ) as start_repro,
        pytest.raises(HostedHarnessError) as repro_err,
    ):
        evidence_reproduce._dispatch_run(repro_run)
    assert repro_err.value.code == error
    start_repro.assert_not_called()

    environment = _queued_job(user, workspace, idempotency_key=f"env-{uuid.uuid4()}")
    adapt_job = _queued_job(
        user,
        workspace,
        idempotency_key=f"adapt-{uuid.uuid4()}",
        payload={"metadata": {"adaptation_result": {}}},
    )
    adapt_retry = _queued_job(
        user,
        workspace,
        idempotency_key=f"adapt-retry-{uuid.uuid4()}",
        payload={"metadata": {"adaptation_result": {}}},
    )
    queued_adapt_run = _queued_job(
        user,
        workspace,
        idempotency_key=run_idempotency_key(
            environment, f"adaptation-run:{adapt_retry.id}"
        ),
    )
    suite = SimpleNamespace(manifest={"scenarios": [{"key": "s1"}]})
    with (
        patch.object(
            harness_releases,
            "held_composition",
            return_value={"suite": {"digest": "sha256:s"}},
        ),
        patch.object(harness_releases, "_visible", return_value=suite),
        patch.object(harness_releases, "adaptation_of", return_value={}),
        patch("simulate.services.harness_usage.require_harness_call_usage"),
        patch(
            "simulate.services.hosted_harness.create_selected_harness_run"
        ) as create_run,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_release,
    ):
        harness_releases._run_measurable(adapt_job, str(environment.id))
        harness_releases._run_measurable(adapt_retry, str(environment.id))

    create_run.assert_not_called()
    start_release.assert_not_called()
    adapt_job.refresh_from_db()
    assert adapt_job.payload["metadata"]["adaptation_result"]["run_failure"] == {
        "code": error,
        "message": repro_err.value.message,
    }
    adapt_retry.refresh_from_db()
    assert (
        adapt_retry.payload["metadata"]["adaptation_result"]["run_failure"]["code"]
        == error
    )
    queued_adapt_run.refresh_from_db()
    assert queued_adapt_run.state == HostedHarnessJob.State.FAILED

    verify_run = _queued_job(user, workspace, idempotency_key=f"hver-{uuid.uuid4()}")
    with patch.object(
        harness_verify, "start_hosted_harness_gateway_workflow"
    ) as start_hverify:
        harness_verify._dispatch(verify_run)
    start_hverify.assert_not_called()
    verify_run.refresh_from_db()
    assert verify_run.state == HostedHarnessJob.State.FAILED

    val_job = _queued_job(user, workspace, idempotency_key=f"val-{uuid.uuid4()}")
    with (
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_val,
        patch.object(harness_validation, "finish_validation") as finish_val,
    ):
        harness_validation._dispatch(val_job.id)
    start_val.assert_not_called()
    val_job.refresh_from_db()
    assert val_job.state == HostedHarnessJob.State.FAILED
    finish_val.assert_called_once_with(val_job.id)


@pytest.mark.parametrize(("configured", "error"), UNUSABLE)
def test_conversation_run_dispatch_refuses_unusable_public_base_url(
    user, workspace, settings, configured, error
):
    settings.HARNESS_PUBLIC_BASE_URL = configured
    environment = _queued_job(user, workspace, idempotency_key=f"conv-{uuid.uuid4()}")
    conversation = HostedHarnessConversation.no_workspace_objects.create(
        job=environment,
        organization=user.organization,
        workspace=workspace,
    )
    HostedHarnessScenario.no_workspace_objects.create(
        job=environment,
        scenario_key="scenario-1",
        number=1,
        name="Scenario 1",
    )

    with (
        patch("simulate.services.harness_usage.require_harness_call_usage"),
        patch(
            "simulate.services.hosted_harness.create_selected_harness_run"
        ) as create_run,
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_conv,
        pytest.raises(HostedHarnessError) as conv_err,
    ):
        start_conversation_run(conversation, numbers=[1], ranges=[], trials=1)

    assert conv_err.value.code == error
    create_run.assert_not_called()
    start_conv.assert_not_called()


@pytest.mark.parametrize(
    "configured",
    ["http://platform.example", "https://", "https:///callback"],
)
def test_gateway_collector_refuses_http_or_hostless_public_base_url(
    monkeypatch, configured
):
    monkeypatch.delenv("ALK_HOSTED_FI_BASE_URL", raising=False)
    monkeypatch.delenv("FI_BASE_URL", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "test-harness-key")
    monkeypatch.setenv("HARNESS_PUBLIC_BASE_URL", configured)

    with pytest.raises(HostedHarnessError) as collector_err:
        hosted_harness_gateway._sandbox_collector_url()
    assert collector_err.value.code == "public_base_url_invalid"

    with pytest.raises(HostedHarnessError) as material_err:
        hosted_harness_gateway._platform_simulator_material()
    assert material_err.value.code == "public_base_url_invalid"


def test_gateway_export_refuses_http_public_base_url_before_issuing_credentials(
    organization, workspace, user, settings, monkeypatch
):
    from simulate.tests.test_hosted_harness_gateway import _ExportWorld

    world = _ExportWorld(
        organization,
        workspace,
        user,
        settings,
        monkeypatch,
        tag="http-public-base",
        instrumentation="traceai",
        collector=None,
    )
    monkeypatch.setenv("HARNESS_PUBLIC_BASE_URL", "http://platform.example.test")

    plan = hosted_harness_gateway._plan_observability_export(
        world.job,
        world.job.payload,
        secret_values={},
        selected_snapshot=world.gateway.snapshot,
        allowed_domains=(),
        max_egress_domains=None,
    )

    assert plan.export is None
    assert plan.collector_url is None
    assert world.credential_calls == []
