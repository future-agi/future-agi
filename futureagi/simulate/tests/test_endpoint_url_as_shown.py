"""An HTTP chat agent's endpoint URL is shown everywhere as its agent page shows it:
with its host and path, and with the values it holds masked."""

import asyncio
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HarnessAgentVersionRuntime,
    HarnessRunManifest,
)
from simulate.services import agent_definition
from simulate.services import harness_releases as releases
from simulate.services.agent_definition import MASKED_VALUE, mask_websocket_url
from simulate.services.harness_environment import _provenance, _settings
from simulate.services.harness_provider import _public_metadata, _source_for_read
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_diagnostics import (
    forget_attempt_redaction_values,
    redact_log_text,
)
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.sandbox_logs import _resolve_host_from_parts
from simulate.temporal.activities import hosted_runner
from simulate.temporal.activities.xl import stringify_leaf, walk_subject_path
from simulate.temporal.types.hosted_runner import RunHostedJobInput
from simulate.tests.test_graph_setup_usage_event_id import (
    _run_attempt,
    emitted_events,  # noqa: F401 -- pytest fixture
    graph_setup_input,  # noqa: F401 -- pytest fixture
    use_fixture_thread,  # noqa: F401 -- pytest fixture
)
from simulate.tests.test_harness_compositions import (
    ENVIRONMENTS,
    JOBS,
    _compose,
    _environment,
    _run,
    _suite,
    _targz,
    archives,  # noqa: F401 -- pytest fixture
)
from simulate.tests.test_hosted_harness_conversation import _payload

URL = "https://desk:example-pw@agent.example.com/v1/chat?key=example-value&region=eu"
HIDDEN = ("example-pw", "example-value")
CONFIG = {"url": URL}


def _assert_masked(shown):
    text = shown if isinstance(shown, str) else json.dumps(shown, default=str)
    assert "agent.example.com" in text
    assert not [value for value in HIDDEN if value in text]


def _chat_version(organization):
    definition = AgentDefinition.no_workspace_objects.create(
        agent_name="Teller",
        agent_type="text",
        provider="others",
        websocket_url=URL,
        inbound=True,
        organization=organization,
        description="You are Teller.",
    )
    return AgentVersion.no_workspace_objects.create(
        agent_definition=definition,
        version_number=1,
        version_name="v1",
        organization=organization,
        description="",
        commit_message="",
    )


@pytest.mark.django_db
def test_a_composition_its_run_and_its_report_show_the_endpoint_url_masked(
    auth_client,
    organization,
    workspace,
    archives,  # noqa: F811
):
    environment = _environment(organization)
    archives[environment.object_key] = _targz({})
    suite = _suite(archives, environment, ["kept"])
    version = _chat_version(organization)
    composition = _compose(
        organization,
        workspace,
        suite,
        version,
        {"connector": "http", "mode": "connect_only", "config": CONFIG},
        releases.canonical_agent_binding(version, "http", CONFIG, environment.digest),
    )
    run = _run(composition, "kept")

    for job in (composition, run):
        response = auth_client.get(f"{JOBS}{job.id}/")
        assert response.status_code == 200, response.content
        _assert_masked(response.json())
    metadata = response.json()["job"]["metadata"]
    masked = mask_websocket_url(URL)
    assert metadata["run_manifest"]["agent"]["provider_target_id"] == masked
    bound = metadata["release_composition"]["binding"]["agent"]
    assert bound["provider_target_id"] == masked

    report = auth_client.get(
        f"{ENVIRONMENTS}{composition.id}/runs/{run.test_execution_id}/report/"
    )
    assert report.status_code == 200, report.content
    _assert_masked(report.json())
    assert report.json()["manifest"]["agent"]["provider_target_id"] == masked

    # What a run is sealed over and reads its target from is stored as given.
    run.refresh_from_db()
    held = run.payload["metadata"]["release_composition"]["binding"]
    assert held["agent"]["provider_target_id"] == URL
    assert held["digest"] == releases.canonical_digest(
        {key: value for key, value in held.items() if key != "digest"}
    )
    manifest = HarnessRunManifest.no_workspace_objects.get(job=run)
    assert manifest.document["agent"]["provider_target_id"] == URL
    assert run.payload["agent"]["config"]["url"] == URL

    # An evaluation reads those records with the URL masked too.
    HarnessAgentVersionRuntime(
        agent_version=version, agent_payload={"connector": "http", "config": CONFIG}
    )
    subjects = {
        "call": CallExecution(test_execution=run.test_execution),
        "agent_version": version,
    }
    job = "call.test_execution.hosted_harness_job"
    binding = "payload.metadata.release_composition.binding"
    for path in (
        f"{job}.payload",
        f"{job}.payload.agent",
        f"{job}.payload.agent.config.url",
        f"{job}.{binding}.agent.provider_target_id",
        f"{job}.run_manifest.document.agent.provider_target_id",
        "agent_version.harness_runtime.agent_payload",
        "agent_version.harness_runtime.agent_payload.config.url",
    ):
        _assert_masked(stringify_leaf(walk_subject_path(subjects, path)))
    assert walk_subject_path(subjects, f"{job}.payload.agent.connector") == "http"
    assert version.harness_runtime.agent_payload["config"]["url"] == URL
    held = subjects["call"].test_execution.hosted_harness_job.payload
    assert held["agent"]["config"]["url"] == URL


@pytest.mark.django_db
def test_a_job_and_its_environment_show_a_remote_source_address_masked(organization):
    payload = _payload()
    payload["source"]["endpoint"] = URL
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"remote-{uuid.uuid4().hex[:8]}"
    )

    for source in (
        _source_for_read(job.payload["source"]),
        _settings(job)["source"],
        _provenance(job, None)["source"],
    ):
        assert source["kind"] == "remote"
        assert source["endpoint"] == mask_websocket_url(URL)
    assert job.payload["source"]["endpoint"] == URL


@pytest.mark.parametrize(
    ("target", "shown"),
    [
        ("asst_0a1b", "asst_0a1b"),
        ("support-desk", "support-desk"),
        ("https://agent.example.com/v1/chat", "https://agent.example.com/v1/chat"),
        ("https://[agent.example.com/chat?key=example-value", MASKED_VALUE),
        (None, None),
    ],
)
def test_only_an_endpoint_url_is_masked_among_the_targets(target, shown):
    metadata = {"bindings": [{"agent": {"provider_target_id": target}}]}
    assert _public_metadata(metadata) == {
        "bindings": [{"agent": {"provider_target_id": shown}}]
    }
    assert metadata["bindings"][0]["agent"]["provider_target_id"] == target


@pytest.mark.parametrize("provider", ["http", "others"])
def test_the_host_of_a_run_without_a_connector_is_its_endpoint_origin(provider):
    definition = SimpleNamespace(provider=provider, websocket_url=URL)
    assert _resolve_host_from_parts(definition=definition) == {
        "kind": "endpoint",
        "label": "agent.example.com",
        "where": "https://agent.example.com",
    }


@pytest.mark.parametrize(
    "path",
    [
        "agent.websocket_url",
        "websocket_url",
        "agent_version.configuration_snapshot",
        "agent_version.configuration_snapshot.websocket_url",
    ],
)
def test_an_evaluation_reads_the_endpoint_url_masked(path):
    snapshot = {"agent_name": "Teller", "websocket_url": URL}
    subjects = {
        "agent": SimpleNamespace(agent_name="Teller", websocket_url=URL),
        "agent_version": SimpleNamespace(configuration_snapshot=snapshot),
    }
    _assert_masked(stringify_leaf(walk_subject_path(subjects, path)))
    assert snapshot["websocket_url"] == URL
    assert walk_subject_path(subjects, "agent.agent_name") == "Teller"


def test_an_evaluation_reads_header_values_masked_and_call_data_as_stored():
    recording = "https://storage.example.com/call.wav?signature=example-value"
    subjects = {
        "call": SimpleNamespace(provider_call_data={"payload": {"url": recording}}),
        "agent": SimpleNamespace(websocket_headers={"Authorization": "example-value"}),
    }
    headers = "agent.websocket_headers"
    assert walk_subject_path(subjects, headers) == {"Authorization": MASKED_VALUE}
    assert walk_subject_path(subjects, f"{headers}.Authorization") == MASKED_VALUE
    url = "call.provider_call_data.payload.url"
    assert walk_subject_path(subjects, url) == recording


@pytest.mark.integration
@pytest.mark.usefixtures("use_fixture_thread", "emitted_events")
def test_graph_setup_returns_the_version_snapshot_without_its_endpoint_url(
    organization,
    graph_setup_input,  # noqa: F811
):
    from tfc.temporal.simulate import activities
    from tfc.temporal.simulate.types import SetupGraphScenarioInput

    version = _chat_version(organization)
    snapshot = version.configuration_snapshot
    assert snapshot["websocket_url"] == URL
    scenario_id, data = graph_setup_input
    result = _run_attempt(
        activities.setup_graph_scenario_activity,
        SetupGraphScenarioInput(
            scenario_id,
            {
                **data,
                "agent_definition_id": str(version.agent_definition_id),
                "agent_definition_version_id": str(version.id),
            },
        ),
        attempt=1,
    )

    assert result.status == "COMPLETED", result.error
    assert result.configuration_snapshot["agent_name"] == "Teller"
    assert set(snapshot) - set(result.configuration_snapshot) == {"websocket_url"}
    assert "agent.example.com" not in str(result)
    version.refresh_from_db()
    assert version.configuration_snapshot["websocket_url"] == URL


REFUSED = f"401 Unauthorized for url '{URL}'"


def test_log_values_are_the_parts_of_the_url_the_agent_page_masks():
    secrets = agent_definition.websocket_url_secrets
    assert secrets(URL) == ("desk:example-pw@", "key=example-value", "region=eu")
    assert secrets("https://agent.example.com/v1/chat") == ()
    assert secrets(None) == ()
    for query in ("example-value", "ZXhhbXBsZQ==", "key=ZXhhbXBsZQ=="):
        assert secrets(f"https://agent.example.com/v1/chat?{query}") == (query,)
    _assert_masked(redact_log_text(REFUSED, secrets(URL)))


@pytest.mark.django_db
def test_the_logs_of_a_chat_endpoint_run_are_kept_without_its_url_values(
    organization, monkeypatch
):
    payload = {
        **_payload(),
        "agent": {
            "connector": "http",
            "mode": "connect_only",
            "config": CONFIG,
            "secret_refs": {},
        },
    }
    job, _ = create_hosted_job(
        organization, payload, idempotency_key=f"endpoint-{uuid.uuid4().hex[:8]}"
    )
    attempt = register_attempt(
        job.id, endpoint_base_url="https://platform.example"
    ).attempt
    forget_attempt_redaction_values(attempt.id)
    seen = {}
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.poll_sandbox_diagnostics",
        lambda _attempt, _sandbox, **kwargs: seen.update(kwargs),
    )
    HostedHarnessGateway._capture_diagnostics(attempt, object(), final=True)

    _assert_masked(redact_log_text(REFUSED, seen["secret_values"]))


def test_a_runner_child_reports_its_failure_without_the_url_values(
    monkeypatch, tmp_path
):
    job = {
        "job_id": "job-endpoint-1",
        "mode": "chat",
        "metadata": {"run_id": "run-endpoint-1"},
        "spec": {"target": {"config": {"url": URL}, "secret_refs": {}}},
        "sink": {"api_url": "http://localhost:8000", "secret_refs": {}},
    }
    sent = []

    class _Child:
        returncode = 1

        def __init__(self):
            self.stdout = asyncio.StreamReader()
            status = json.dumps({"phase": "failed", "detail": REFUSED})
            self.stdout.feed_data(f"{REFUSED}\n{status}\n".encode())
            self.stdout.feed_eof()

        async def wait(self):
            return 1

    async def _spawn(*cmd, **kwargs):
        with open(cmd[3], encoding="utf-8") as handle:
            sent.append(json.load(handle))
        return _Child()

    slots = asyncio.Semaphore(1)

    async def _acquire():
        await slots.acquire()
        return True

    log = Mock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn)
    monkeypatch.setattr(hosted_runner, "_child_semaphore", slots)
    monkeypatch.setattr(hosted_runner, "_try_acquire_child_slot", _acquire)
    monkeypatch.setattr(hosted_runner, "_runs_base", lambda: str(tmp_path / "runs"))
    monkeypatch.setattr(
        hosted_runner, "_resolve_target_secret_env", AsyncMock(return_value={})
    )
    monkeypatch.setattr(hosted_runner.activity, "heartbeat", lambda *a, **kw: None)
    monkeypatch.setattr(hosted_runner.activity, "logger", log)

    result = asyncio.run(
        hosted_runner.run_hosted_sdk_job(
            RunHostedJobInput(
                job_id="job-endpoint-1",
                run_id="run-endpoint-1",
                mode="chat",
                job_json=json.dumps(job),
                run_seconds=300,
                requeue_on_busy=True,
            )
        )
    )

    assert result.phase == "failed"
    _assert_masked(result.detail)
    _assert_masked(str(log.info.call_args_list))
    # The child itself is given the URL it calls.
    assert sent[0]["spec"]["target"]["config"]["url"] == URL
