"""Tests ensuring sandbox log host fields expose only URL origins."""

import json
import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HarnessAgentVersionRuntime,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    RunTest,
    Scenarios,
    TestExecution,
)
from simulate.services.hosted_harness import create_hosted_job
from simulate.services.sandbox_logs import (
    _resolve_host_from_parts,
    _url_origin,
    build_job_sandbox_logs,
)
from simulate.tests.test_sandbox_logs import (
    _payload,
    fake_storage,  # noqa: F401
    persist_ephemeral_diagnostics,
)

pytestmark = pytest.mark.django_db

SECRET_ENDPOINT_URL = (
    "https://alice:top-secret-pw@agent.example.com:8443"
    "/v1/private-hook/tok_98765?api_key=sk-live-secret#frag-secret"
)
EXPECTED_ORIGIN = "https://agent.example.com:8443"


@pytest.mark.parametrize(
    "raw, expected",
    [
        (SECRET_ENDPOINT_URL, EXPECTED_ORIGIN),
        ("wss://user:pass@lk.example.com/room?token=xyz", "wss://lk.example.com"),
        ("http://[::1]:9000/secret?k=v", "http://[::1]:9000"),
        ("agent.example.com/path?x=1", "https://agent.example.com"),
        ("https://bad-port.example.com:notaport/x", ""),
        ("", ""),
    ],
)
def test_url_origin_strips_userinfo_path_query_and_fragment(raw, expected):
    assert _url_origin(raw) == expected


def test_resolve_host_from_parts_exposes_only_origin_for_endpoint_and_livekit():
    ep_host = _resolve_host_from_parts(
        connector="http",
        config={"url": SECRET_ENDPOINT_URL},
    )
    assert ep_host == {
        "kind": "endpoint",
        "label": "agent.example.com",
        "where": EXPECTED_ORIGIN,
    }

    lk_host = _resolve_host_from_parts(
        connector="livekit",
        config={"livekit_url": "wss://lkuser:lkpass@lk.example.com:7880/rtc?jwt=abc"},
    )
    assert lk_host == {
        "kind": "platform",
        "label": "LiveKit",
        "where": "wss://lk.example.com:7880",
    }

    lk_src_host = _resolve_host_from_parts(
        source_kind="livekit",
        source={"livekit_url": "wss://lkuser:lkpass@lk2.example.com/rtc?jwt=abc"},
    )
    assert lk_src_host == {
        "kind": "platform",
        "label": "LiveKit",
        "where": "wss://lk2.example.com",
    }


def _assert_no_url_secrets(payload: dict):
    body = json.dumps(payload)
    for leaked in (
        "alice",
        "top-secret-pw",
        "private-hook",
        "tok_98765",
        "sk-live-secret",
        "frag-secret",
    ):
        assert leaked not in body


def test_sandbox_logs_routes_expose_only_origin_for_endpoint_urls(
    organization,
    workspace,
    auth_client,
    fake_storage,  # noqa: F811
):
    """Test-execution, call-execution, and agent-definition version sandbox-logs
    routes all expose only the URL origin in host.where with no embedded secrets."""
    suffix = uuid.uuid4().hex[:8]
    agent = AgentDefinition.objects.create(
        agent_name=f"secret-endpoint-agent-{suffix}",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="websocket",
        websocket_url=SECRET_ENDPOINT_URL,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name=f"origin-run-{suffix}",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    scenario = Scenarios.objects.create(
        name=f"origin-scenario-{suffix}",
        source="test",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
    )
    now = timezone.now()
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
        started_at=now - timedelta(seconds=30),
        completed_at=now - timedelta(seconds=15),
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        status=CallExecution.CallStatus.COMPLETED,
        started_at=now - timedelta(seconds=30),
        ended_at=now - timedelta(seconds=15),
        completed_at=now - timedelta(seconds=15),
    )

    ep_payload = _payload()
    ep_payload["agent"] = {
        "connector": "websocket",
        "mode": "connect_only",
        "config": {"url": SECRET_ENDPOINT_URL},
        "secret_refs": {},
    }
    ep_payload["source"] = {
        "kind": "remote",
        "url": SECRET_ENDPOINT_URL,
        "visibility": "public",
    }

    env_job, _ = create_hosted_job(
        organization,
        ep_payload,
        idempotency_key=f"origin-env-{suffix}",
        workspace=workspace,
    )
    run_job, _ = create_hosted_job(
        organization,
        ep_payload,
        idempotency_key=f"origin-run-{suffix}",
        workspace=workspace,
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run_job.id).update(
        test_execution=execution,
        state=HostedHarnessJob.State.COMPLETED,
    )
    run_job.refresh_from_db()

    hh_scenario = HostedHarnessScenario.no_workspace_objects.create(
        job=env_job, scenario_key="origin_case", scenario=scenario
    )
    HostedHarnessExecution.no_workspace_objects.create(
        job=run_job,
        source_scenario=hh_scenario,
        execution_key="origin_case__t1",
        trial_index=1,
        call_execution=call,
    )

    direct = build_job_sandbox_logs(run_job, scope="run")
    assert direct["host"] == {
        "kind": "endpoint",
        "label": "agent.example.com",
        "where": EXPECTED_ORIGIN,
    }
    _assert_no_url_secrets(direct)

    run_res = auth_client.get(
        f"/simulate/v3/test-executions/{execution.id}/sandbox-logs/"
    )
    assert run_res.status_code == 200, run_res.json()
    run_body = run_res.json()
    assert run_body["host"] == {
        "kind": "endpoint",
        "label": "agent.example.com",
        "where": EXPECTED_ORIGIN,
    }
    _assert_no_url_secrets(run_body)

    call_res = auth_client.get(f"/simulate/v3/call-executions/{call.id}/sandbox-logs/")
    assert call_res.status_code == 200, call_res.json()
    call_body = call_res.json()
    assert call_body["host"] == {
        "kind": "endpoint",
        "label": "agent.example.com",
        "where": EXPECTED_ORIGIN,
    }
    _assert_no_url_secrets(call_body)

    version = AgentVersion.objects.create(
        agent_definition=agent,
        version_number=1,
        version_name="v1",
        configuration_snapshot={"url": SECRET_ENDPOINT_URL},
        commit_message="origin test",
        organization=organization,
        workspace=workspace,
    )
    pf_meta = persist_ephemeral_diagnostics(
        scope="connect",
        organization_id=organization.id,
        resource_id=version.id,
        sandbox_id="sbx-origin-1",
        entrypoint_log="2026-12-03T10:01:00Z INFO reading endpoint",
        exit_code=0,
    )
    HarnessAgentVersionRuntime.no_workspace_objects.create(
        agent_version=version,
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "b" * 64,
        source_kind="remote",
        source={"url": SECRET_ENDPOINT_URL},
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        preflight_report={"_diagnostics": pf_meta},
        check_started_at=timezone.now() - timedelta(seconds=5),
        preflighted_at=timezone.now(),
        trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
    )
    ver_res = auth_client.get(
        f"/simulate/agent-definitions/{agent.id}/versions/{version.id}/logs/"
    )
    assert ver_res.status_code == 200, ver_res.json()
    ver_body = ver_res.json()
    assert ver_body["host"] == {
        "kind": "endpoint",
        "label": "agent.example.com",
        "where": EXPECTED_ORIGIN,
    }
    _assert_no_url_secrets(ver_body)
