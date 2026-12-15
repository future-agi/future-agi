"""Jobs whose voice provider calls back into the sandbox are refused at admission, and again at
launch, when the selected sandbox provider has no public ingress."""

from __future__ import annotations

from contextlib import ExitStack
from unittest.mock import Mock, patch

import pytest

from simulate.models import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.hosted_harness import HostedHarnessError, create_hosted_job
from simulate.services.hosted_harness_ingress import (
    CALLBACK_AGENT_MODES,
    refuse_callbacks_without_ingress,
)
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.test_code_archives import storage as storage  # noqa: F401

JOBS_URL = "/simulate/api/harness-jobs/"
PREFLIGHT_URL = "/simulate/api/harness-jobs/preflight/"


def _agent(mode):
    agent = {"connector": "vapi", "config": {}, "secret_refs": {}}
    if mode is not None:
        agent["mode"] = mode
    return {"agent": agent}


@pytest.mark.parametrize("mode", sorted(CALLBACK_AGENT_MODES))
def test_callback_modes_are_refused_without_public_ingress(settings, mode):
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"

    with pytest.raises(HostedHarnessError) as raised:
        refuse_callbacks_without_ingress(_agent(mode))

    assert raised.value.code == "ingress_unsupported"
    assert raised.value.status_code == 422
    assert raised.value.retryable is False
    assert mode in raised.value.message
    assert "boxd" in raised.value.message


@pytest.mark.parametrize("mode", ["connect_only", None])
def test_jobs_without_callbacks_are_admitted_without_public_ingress(settings, mode):
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"

    refuse_callbacks_without_ingress(_agent(mode))
    refuse_callbacks_without_ingress({})


@pytest.mark.parametrize("provider", ["daytona", "e2b"])
@pytest.mark.parametrize("mode", sorted(CALLBACK_AGENT_MODES))
def test_callback_modes_are_admitted_with_public_ingress(settings, provider, mode):
    settings.HOSTED_SANDBOX_PROVIDER = provider

    refuse_callbacks_without_ingress(_agent(mode))


def _provider_import_job():
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "github",
            "repository": "acme/agent-repo",
            "visibility": "public",
        },
        "agent": {
            "connector": "vapi",
            "mode": "provider_import",
            "config": {"assistant_id": "asst-1"},
        },
        "credential_values": {"VAPI_API_KEY": "val-vapi-1"},
        "scenario_count": 1,
        "artifacts": {"level": "full"},
    }


@pytest.fixture
def admission_gates():
    """The create and preflight gates that need outside services, off. The ingress check and
    the serializer stay real."""
    targets = [
        "simulate.services.harness_provider._validate_known_hosted_egress",
        "simulate.services.harness_provider._validate_github_installation",
        "simulate.services.harness_usage.require_harness_run_usage",
        "simulate.services.harness_usage.require_harness_source_call_usage",
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
    ]
    with ExitStack() as stack:
        for target in targets:
            stack.enter_context(patch(target))
        stack.enter_context(
            patch(
                "simulate.services.harness_agent_changes.validate_github_source",
                return_value=None,
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.harness_provider._preflight_source_connectors",
                return_value=([], [], 3),
            )
        )
        stack.enter_context(
            patch(
                "simulate.services.harness_provider._preflight_credential_probe",
                return_value=[],
            )
        )
        yield


def _post(auth_client, workspace, endpoint, key):
    headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
    if endpoint == JOBS_URL:
        headers["HTTP_IDEMPOTENCY_KEY"] = key
    return auth_client.post(endpoint, _provider_import_job(), format="json", **headers)


@pytest.mark.django_db
@pytest.mark.parametrize("endpoint", [JOBS_URL, PREFLIGHT_URL])
def test_create_and_preflight_refuse_a_callback_job_on_boxd(
    auth_client, workspace, settings, admission_gates, endpoint
):
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"

    response = _post(auth_client, workspace, endpoint, "callbacks-on-boxd")

    assert response.status_code == 422, response.content
    body = response.json()
    assert body["error"] == "ingress_unsupported"
    assert body["retryable"] is False
    assert HostedHarnessJob.no_workspace_objects.count() == 0


@pytest.mark.django_db
@pytest.mark.parametrize("endpoint", [JOBS_URL, PREFLIGHT_URL])
def test_create_and_preflight_admit_the_same_job_on_daytona(
    auth_client, workspace, settings, admission_gates, endpoint
):
    settings.HOSTED_SANDBOX_PROVIDER = "daytona"

    response = _post(auth_client, workspace, endpoint, "callbacks-on-daytona")

    assert response.status_code in (200, 201, 202), response.content
    assert "ingress_unsupported" not in response.content.decode()


@pytest.mark.django_db
def test_launch_refuses_a_queued_callback_job_before_any_sandbox(
    organization, settings
):
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway

    payload = hosted_job_payload()
    payload["agent"]["mode"] = "provider_import"
    job, _ = create_hosted_job(
        organization, payload, idempotency_key="queued-before-the-provider-changed"
    )
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"
    client = Mock()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    gateway.snapshot = "alk-hosted"
    gateway.snapshot_digest = "sha256:" + "b" * 64

    with (
        patch(
            "simulate.services.hosted_harness_gateway.HostedSourceAcquirer.acquire",
            side_effect=AssertionError("source must not be fetched"),
        ),
        pytest.raises(HostedHarnessError) as raised,
    ):
        gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert raised.value.code == "ingress_unsupported"
    client.create.assert_not_called()
    assert HostedHarnessAttempt.no_workspace_objects.filter(job=job).count() == 0


def _saved_environment(user, workspace, storage, key, mode):  # noqa: F811
    from simulate.tests.test_harness_versioning_api import _versioned

    environment = _versioned(user, workspace, key, storage)
    payload = dict(environment.payload)
    payload["agent"] = {**payload["agent"], "mode": mode}
    HostedHarnessJob.no_workspace_objects.filter(id=environment.id).update(
        payload=payload
    )
    environment.refresh_from_db()
    return environment


@pytest.mark.django_db
def test_a_run_of_a_saved_callback_environment_is_refused_before_it_is_stored(
    user,
    workspace,
    storage,  # noqa: F811
    settings,
):
    from simulate.services.hosted_harness import create_selected_harness_run
    from simulate.tests.test_harness_amend_archive import NAMES, _key

    environment = _saved_environment(
        user, workspace, storage, "callback-environment-run", "provider_import"
    )
    before = HostedHarnessJob.no_workspace_objects.count()
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"

    with pytest.raises(HostedHarnessError) as raised:
        create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="callback-environment-run",
        )

    assert raised.value.code == "ingress_unsupported"
    assert HostedHarnessJob.no_workspace_objects.count() == before


@pytest.mark.django_db
def test_a_run_of_a_saved_environment_without_callbacks_is_stored_on_boxd(
    user,
    workspace,
    storage,  # noqa: F811
    settings,
):
    from simulate.services.hosted_harness import create_selected_harness_run
    from simulate.tests.test_harness_amend_archive import NAMES, _key

    environment = _saved_environment(
        user, workspace, storage, "plain-environment-run", "connect_only"
    )
    settings.HOSTED_SANDBOX_PROVIDER = "boxd"

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        child, created = create_selected_harness_run(
            environment,
            scenario_keys=[_key(NAMES[0])],
            trials=1,
            idempotency_key="plain-environment-run",
        )

    assert created is True
    assert child.payload["agent"]["mode"] == "connect_only"
