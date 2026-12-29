"""API and service tests for moving a hosted agent via POST /versions/change/ (kind=move)."""

from unittest.mock import Mock, patch

import pytest
from rest_framework import status

from accounts.tests.test_rbac_regressions import _viewer_client
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    RunTest,
)
from simulate.models import TestExecution as SimulationExecution
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_overview import annotate_agent_rows
from simulate.services.agent_versions import move_version
from simulate.services.harness_agent_versions import (
    CONNECTED_OWNER,
    PENDING_MOVE_KEY,
    create_agent_version,
    credential_set,
)
from simulate.services.harness_credential_probes import (
    LIVEKIT_URL_REFUSED_MESSAGE,
    ProbeResult,
)
from simulate.services.voice_binding import MARKER, Bound, resolve_voice_binding
from simulate.tests.test_harness_agent_versions import _preflight
from simulate.tests.test_harness_connected_versions import _connect

pytestmark = pytest.mark.django_db

AGENTS = "/simulate/agent-definitions/"
Trigger = HarnessAgentVersionRuntime.Trigger
SourceKind = HarnessAgentVersionRuntime.SourceKind


@pytest.fixture(autouse=True)
def versioning_on(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False


def _change(client, agent, **body):
    return client.post(f"{AGENTS}{agent.id}/versions/change/", body, format="json")


def _hosted_vapi_agent(organization, workspace, *, with_key: bool = True):
    agent = AgentDefinition.objects.create(
        agent_name="Support Line",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="vapi",
        assistant_id="asst_v1",
        inbound=True,
        description="Initial support instructions.",
        organization=organization,
        workspace=workspace,
    )
    version = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={"kind": "provider"},
        agent_payload={
            "connector": "vapi",
            "mode": "connect_only",
            "config": {"assistant_id": "asst_v1", "inbound": True},
            "definition_owner": CONNECTED_OWNER,
        },
        secret_values={"VAPI_API_KEY": "vapi-initial-key"} if with_key else None,
        trigger=Trigger.CONNECT,
        activate=False,
    )
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    version.refresh_from_db()
    return agent, version


def test_same_platform_vapi_move_preserves_agent_versions_runs_and_voice_bindings(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)
    run = RunTest.objects.create(
        name="Historical run",
        agent_definition=agent,
        agent_version=v1,
        organization=organization,
        workspace=workspace,
    )
    execution = SimulationExecution.objects.create(
        run_test=run, agent_definition=agent, agent_version=v1
    )

    response = _change(
        auth_client,
        agent,
        kind="move",
        provider="vapi",
        assistant_id="asst_v2",
        secret_values={"VAPI_API_KEY": "vapi-moved-key"},
    )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    body = response.json()
    assert body["created"] is True
    assert body["up_to_date"] is False
    assert body["version"]["version_number"] == 2
    assert body["version"]["status"] == "active"
    assert body["version"]["origin"] == "agent_payload"

    agent.refresh_from_db()
    assert agent.provider == "vapi"
    assert agent.assistant_id == "asst_v2"
    assert agent.api_key == ""
    assert agent.versions.count() == 2

    v1.refresh_from_db()
    v2 = agent.active_version
    assert v1.status == AgentVersion.StatusChoices.ARCHIVED
    assert v2.pk != v1.pk
    assert v2.configuration_snapshot["provider"] == "vapi"
    assert v2.configuration_snapshot["assistant_id"] == "asst_v2"
    assert MARKER in v2.configuration_snapshot

    execution.refresh_from_db()
    assert execution.agent_version_id == v1.pk

    bound_v1 = resolve_voice_binding(
        organization_id=organization.id,
        workspace=workspace,
        definition_id=agent.id,
        expected_provider="vapi",
        selection=v1.id,
        purpose="call_logs",
    )
    assert isinstance(bound_v1, Bound)
    assert (bound_v1.target, bound_v1.api_key) == ("asst_v1", "vapi-initial-key")

    bound_v2 = resolve_voice_binding(
        organization_id=organization.id,
        workspace=workspace,
        definition_id=agent.id,
        expected_provider="vapi",
        selection=v2.id,
        purpose="sync",
    )
    assert isinstance(bound_v2, Bound)
    assert (bound_v2.target, bound_v2.api_key) == ("asst_v2", "vapi-moved-key")


def test_cross_platform_vapi_to_retell_move_isolates_secrets_and_allows_restore_and_sync(
    auth_client, organization, workspace, monkeypatch
):
    from simulate.services import provider_profile

    agent, v1 = _hosted_vapi_agent(organization, workspace)

    response = _change(
        auth_client,
        agent,
        kind="move",
        provider="retell",
        assistant_id="agent_retell_99",
        secret_values={"RETELL_API_KEY": "retell-secret-key"},
    )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    agent.refresh_from_db()
    assert agent.provider == "retell"
    assert agent.assistant_id == "agent_retell_99"
    assert agent.api_key == ""

    v2 = agent.active_version
    assert v2.pk != v1.pk
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=v2)
    assert runtime.source_kind == SourceKind.PROVIDER
    assert runtime.source["provider"] == "retell"
    assert runtime.source["assistant_id"] == "agent_retell_99"
    # Old platform key must never leak into the new platform version's blob.
    secrets_v2 = credential_set(runtime)
    assert "VAPI_API_KEY" not in secrets_v2.env
    assert "VAPI_API_KEY" not in (runtime.credential_fingerprints or {})

    bound_v2 = resolve_voice_binding(
        organization_id=organization.id,
        workspace=workspace,
        definition_id=agent.id,
        expected_provider="retell",
        selection=v2.id,
        purpose="sync",
    )
    assert isinstance(bound_v2, Bound)
    assert (bound_v2.provider, bound_v2.target, bound_v2.api_key) == (
        "retell",
        "agent_retell_99",
        "retell-secret-key",
    )

    # Next Sync reads from the moved destination (Retell, agent_retell_99).
    calls = []

    def fake_read(provider, *, assistant_id, api_key, modality):
        calls.append((provider, assistant_id, api_key, modality))
        return {"prompt": "Synced from Retell"}

    monkeypatch.setattr(provider_profile, "read_profile", fake_read)
    monkeypatch.setattr(provider_profile, "profile_digest", lambda p: "retell-digest-1")
    monkeypatch.setattr(
        provider_profile,
        "profile_document",
        lambda provider, aid, p, modality="voice": {
            "schema_version": "1.0",
            "type": modality,
            "kind": "endpoint",
            "name": "Support Line",
            "behaviour": [{"id": "main", "instructions": p["prompt"]}],
            "tools": [],
            "setup_hash": "sh1:retell",
        },
    )
    with patch("simulate.services.agent_versions._read_synced"):
        synced = _change(auth_client, agent, kind="sync")
    assert synced.status_code in (status.HTTP_200_OK, status.HTTP_202_ACCEPTED), (
        synced.content
    )
    assert calls == [("retell", "agent_retell_99", "retell-secret-key", "voice")]

    # Restoring v1 (Vapi) through restore_from_snapshot safely handles lock_source.
    v1.restore_from_snapshot(organization_id=organization.id, workspace=workspace)
    agent.refresh_from_db()
    assert agent.provider == "vapi"
    assert agent.assistant_id == "asst_v1"
    assert agent.api_key == ""
    bound_v1 = resolve_voice_binding(
        organization_id=organization.id,
        workspace=workspace,
        definition_id=agent.id,
        expected_provider="vapi",
        selection=v1.id,
        purpose="import",
    )
    assert isinstance(bound_v1, Bound)
    assert (bound_v1.provider, bound_v1.target, bound_v1.api_key) == (
        "vapi",
        "asst_v1",
        "vapi-initial-key",
    )


def test_cross_platform_vapi_to_livekit_and_back_updates_source_cleanly(
    auth_client, organization, workspace
):
    agent, _v1 = _hosted_vapi_agent(organization, workspace)

    moved_lk = _change(
        auth_client,
        agent,
        kind="move",
        provider="livekit_bridge",
        assistant_id="dispatch-worker-1",
        secret_values={
            "LIVEKIT_URL": "wss://room.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-key-1",
            "LIVEKIT_API_SECRET": "lk-secret-1",
        },
    )
    assert moved_lk.status_code == status.HTTP_202_ACCEPTED, moved_lk.content
    annotated = annotate_agent_rows(
        AgentDefinition.objects.filter(pk=agent.pk), workspace=workspace
    ).get()
    assert annotated._source == "livekit"
    v2 = agent.active_version
    bound_lk = resolve_voice_binding(
        organization_id=organization.id,
        workspace=workspace,
        definition_id=agent.id,
        expected_provider="livekit_bridge",
        selection=v2.id,
        purpose="hosted",
    )
    assert isinstance(bound_lk, Bound)
    assert (
        bound_lk.target,
        bound_lk.server,
        bound_lk.api_key,
        bound_lk.api_secret,
    ) == (
        "dispatch-worker-1",
        "wss://room.example.livekit.cloud",
        "lk-key-1",
        "lk-secret-1",
    )

    moved_vapi = _change(
        auth_client,
        agent,
        kind="move",
        provider="vapi",
        assistant_id="asst_v3",
        secret_values={"VAPI_API_KEY": "vapi-return-key"},
    )
    assert moved_vapi.status_code == status.HTTP_202_ACCEPTED, moved_vapi.content
    annotated_back = annotate_agent_rows(
        AgentDefinition.objects.filter(pk=agent.pk), workspace=workspace
    ).get()
    assert annotated_back._source == "vapi"


def test_retell_chat_move_within_chat_channel(auth_client, organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="Orders Chat",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="retell_chat",
        assistant_id="chat_agent_1",
        inbound=True,
        description="Chat assistant.",
        organization=organization,
        workspace=workspace,
    )
    v1 = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={"kind": "provider"},
        agent_payload={
            "connector": "retell_chat",
            "mode": "connect_only",
            "config": {"agent_id": "chat_agent_1"},
            "definition_owner": CONNECTED_OWNER,
        },
        secret_values={"RETELL_API_KEY": "retell-chat-key-1"},
        trigger=Trigger.CONNECT,
        activate=False,
    )
    AgentVersion.no_workspace_objects.filter(pk=v1.pk).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )

    # Channel mismatch refused (chat cannot move to voice provider).
    bad = _change(
        auth_client,
        agent,
        kind="move",
        provider="vapi",
        assistant_id="asst_voice",
        secret_values={"VAPI_API_KEY": "vapi-key"},
    )
    assert bad.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert bad.json()["code"] == "move_channel_mismatch"

    ok = _change(
        auth_client,
        agent,
        kind="move",
        provider="retell_chat",
        assistant_id="chat_agent_2",
        secret_values={"RETELL_API_KEY": "retell-chat-key-2"},
    )
    assert ok.status_code == status.HTTP_202_ACCEPTED, ok.content
    agent.refresh_from_db()
    assert agent.provider == "retell_chat"
    assert agent.assistant_id == "chat_agent_2"


def test_move_enforces_voice_binding_reentry_when_agent_has_stored_key(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace, with_key=True)

    # Same platform new ID without key must be refused by voice_binding.
    same_no_key = _change(
        auth_client, agent, kind="move", provider="vapi", assistant_id="asst_v2"
    )
    assert same_no_key.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert same_no_key.json()["code"] == "credentials_need_reentry"

    # Cross platform without key must be refused.
    cross_no_key = _change(
        auth_client, agent, kind="move", provider="retell", assistant_id="agent_r2"
    )
    assert cross_no_key.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert cross_no_key.json()["code"] == "credentials_need_reentry"

    # Cross platform to LiveKit missing secret must be refused.
    lk_partial = _change(
        auth_client,
        agent,
        kind="move",
        provider="livekit_bridge",
        assistant_id="lk_worker",
        secret_values={"LIVEKIT_API_KEY": "lk-only"},
    )
    assert lk_partial.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert lk_partial.json()["code"] == "credentials_need_reentry"

    agent.refresh_from_db()
    assert agent.assistant_id == "asst_v1"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == v1.pk


def test_move_keyless_hosted_agent_same_platform_updates_snapshot_and_definition(
    auth_client, organization, workspace
):
    agent, _v1 = _hosted_vapi_agent(organization, workspace, with_key=False)

    response = _change(
        auth_client, agent, kind="move", provider="vapi", assistant_id="asst_v2"
    )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    agent.refresh_from_db()
    assert agent.assistant_id == "asst_v2"
    assert agent.active_version.configuration_snapshot["assistant_id"] == "asst_v2"


def test_move_noop_same_destination_returns_up_to_date(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)

    response = _change(
        auth_client, agent, kind="move", provider="vapi", assistant_id="asst_v1"
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["up_to_date"] is True
    assert response.json()["created"] is False
    assert response.json()["version"]["id"] == str(v1.id)
    assert agent.versions.count() == 1


def test_move_guards_non_hosted_channel_mismatch_serializer_and_viewer(
    auth_client, organization, workspace
):
    # Code agent cannot be moved.
    code_agent = AgentDefinition.objects.create(
        agent_name="Code bot",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        inbound=True,
        organization=organization,
        workspace=workspace,
    )
    _connect(code_agent)
    code_resp = _change(
        auth_client,
        code_agent,
        kind="move",
        provider="retell_chat",
        assistant_id="agent_1",
        secret_values={"RETELL_API_KEY": "k"},
    )
    assert code_resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert code_resp.json()["code"] == "move_unsupported"

    # Voice hosted agent cannot move to chat provider.
    vapi_agent, _v1 = _hosted_vapi_agent(organization, workspace)
    mismatch = _change(
        auth_client,
        vapi_agent,
        kind="move",
        provider="retell_chat",
        assistant_id="chat_1",
        secret_values={"RETELL_API_KEY": "k"},
    )
    assert mismatch.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert mismatch.json()["code"] == "move_channel_mismatch"

    # Serializer validation.
    assert (
        _change(auth_client, vapi_agent, kind="move", provider="vapi").status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert (
        _change(
            auth_client,
            vapi_agent,
            kind="move",
            provider="vapi",
            assistant_id="   ",
        ).status_code
        == status.HTTP_400_BAD_REQUEST
    )
    assert (
        _change(
            auth_client,
            vapi_agent,
            kind="move",
            provider="vapi",
            assistant_id="asst_2",
            prompt="nope",
        ).status_code
        == status.HTTP_400_BAD_REQUEST
    )

    # Viewer cannot move.
    viewer = _viewer_client(organization, workspace)
    viewer_resp = _change(
        viewer,
        vapi_agent,
        kind="move",
        provider="vapi",
        assistant_id="asst_2",
        secret_values={"VAPI_API_KEY": "k"},
    )
    assert viewer_resp.status_code == status.HTTP_403_FORBIDDEN

    # Environment-managed agent refuses move.
    with patch("simulate.services.agent_versions.environment_owned", return_value=True):
        managed_resp = _change(
            auth_client,
            vapi_agent,
            kind="move",
            provider="vapi",
            assistant_id="asst_2",
            secret_values={"VAPI_API_KEY": "k"},
        )
    assert managed_resp.status_code == status.HTTP_409_CONFLICT
    assert managed_resp.json()["code"] == "managed_by_environment"


def test_move_preserves_provider_credentials_count_per_version(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)
    _change(
        auth_client,
        agent,
        kind="move",
        provider="retell",
        assistant_id="agent_r2",
        secret_values={"RETELL_API_KEY": "retell-key"},
    )
    v2 = agent.active_version
    assert ProviderCredentials.objects.filter(agent_version=v1).count() == 1
    assert ProviderCredentials.objects.filter(agent_version=v2).count() == 1
    assert v1.credentials.pk != v2.credentials.pk


def test_move_updates_observability_provider_and_keeps_production_project(
    auth_client, organization, workspace
):
    from django.utils import timezone

    from simulate.services.production_project import reserve_production_project
    from tracer.models.observability_provider import (
        ObservabilityProvider,
        ProviderChoices,
    )

    agent, _v1 = _hosted_vapi_agent(organization, workspace)
    project = reserve_production_project(
        agent_definition=agent, name="move-obs-keep", workspace=workspace
    )
    obs = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
        last_fetched_at=timezone.now(),
        poll_state={"cursor": "old-vapi-cursor"},
    )
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
        observability_provider=obs
    )

    # 1. Same-platform move resets stale poll cursor while keeping observability on.
    same_resp = _change(
        auth_client,
        agent,
        kind="move",
        provider="vapi",
        assistant_id="asst_vapi_new_obs",
        secret_values={"VAPI_API_KEY": "vapi-key-new"},
    )
    assert same_resp.status_code == status.HTTP_202_ACCEPTED
    obs.refresh_from_db()
    agent.refresh_from_db()
    assert obs.enabled is True
    assert obs.provider == ProviderChoices.VAPI
    assert obs.poll_state == {}
    assert obs.last_fetched_at is None
    assert agent.production_project_id == project.id

    # 2. Cross-platform Vapi -> Retell disables polling and retargets provider, keeping project.
    obs.poll_state = {"cursor": "vapi-2"}
    obs.last_fetched_at = timezone.now()
    obs.save(update_fields=["poll_state", "last_fetched_at", "updated_at"])
    retell_resp = _change(
        auth_client,
        agent,
        kind="move",
        provider="retell",
        assistant_id="agent_retell_obs",
        secret_values={"RETELL_API_KEY": "retell-key-obs"},
    )
    assert retell_resp.status_code == status.HTTP_202_ACCEPTED
    obs.refresh_from_db()
    agent.refresh_from_db()
    assert obs.enabled is False
    assert obs.provider == ProviderChoices.RETELL
    assert obs.poll_state == {}
    assert obs.last_fetched_at is None
    assert agent.observability_provider_id == obs.id
    assert agent.production_project_id == project.id

    # 3. Cross-platform Retell -> LiveKit disables and detaches poller while keeping project.
    obs.enabled = True
    obs.save(update_fields=["enabled", "updated_at"])
    lk_resp = _change(
        auth_client,
        agent,
        kind="move",
        provider="livekit_bridge",
        assistant_id="livekit-obs-worker",
        secret_values={
            "LIVEKIT_URL": "wss://obs.livekit.cloud",
            "LIVEKIT_API_KEY": "APIobs123",
            "LIVEKIT_API_SECRET": "secobs456",
        },
    )
    assert lk_resp.status_code == status.HTTP_202_ACCEPTED
    obs.refresh_from_db()
    agent.refresh_from_db()
    assert obs.enabled is False
    assert agent.observability_provider_id is None
    assert agent.production_project_id == project.id


PROBES = "simulate.services.harness_agent_versions._probe_values"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"


def _hosted_livekit_agent(organization, workspace):
    agent = AgentDefinition.objects.create(
        agent_name="LiveKit Support",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        provider="livekit_bridge",
        assistant_id="",
        inbound=True,
        description="Initial LiveKit instructions.",
        organization=organization,
        workspace=workspace,
    )
    version = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={},
        agent_payload={
            "connector": "livekit",
            "mode": "connect_only",
            "config": {
                "agent_name": "worker-v1",
                "livekit_url": "wss://working.example.livekit.cloud",
                "inbound": True,
                "target_system_prompt": "Initial LiveKit instructions.",
            },
            "definition_owner": CONNECTED_OWNER,
        },
        secret_values={
            "LIVEKIT_URL": "wss://working.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-working-key",
            "LIVEKIT_API_SECRET": "lk-working-secret",
        },
        trigger=Trigger.CONNECT,
        activate=False,
    )
    AgentVersion.no_workspace_objects.filter(pk=version.pk).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)
    version.refresh_from_db()
    return agent, version


def test_move_to_livekit_with_rejected_credentials_returns_422_and_preserves_production(
    auth_client, organization, workspace
):
    from django.utils import timezone

    from simulate.services.production_project import reserve_production_project
    from tracer.models.observability_provider import (
        ObservabilityProvider,
        ProviderChoices,
    )

    agent, v1 = _hosted_vapi_agent(organization, workspace)
    project = reserve_production_project(
        agent_definition=agent, name="move-lk-reject-keep", workspace=workspace
    )
    fetched_at = timezone.now()
    obs = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
        last_fetched_at=fetched_at,
        poll_state={"cursor": "vapi-cursor-1"},
    )
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
        observability_provider=obs
    )

    seen_values = []

    def reject_livekit(values):
        seen_values.append(dict(values))
        return [
            ProbeResult(
                provider="livekit",
                label="LiveKit",
                aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
                ok=False,
                message="LiveKit rejected LIVEKIT_API_KEY + LIVEKIT_API_SECRET",
                rejected=True,
                reason_code="auth_rejected",
            )
        ]

    with patch(PROBES, side_effect=reject_livekit):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider="livekit_bridge",
            assistant_id="bad-worker",
            secret_values={
                "LIVEKIT_URL": "wss://bad.example.livekit.cloud",
                "LIVEKIT_API_KEY": "lk-dead-key",
                "LIVEKIT_API_SECRET": "lk-dead-secret",
            },
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    body = response.json()
    assert body["code"] == "credentials_rejected"
    assert body["details"]["invalid"] == [
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "LIVEKIT_URL",
    ]
    raw_body = response.content.decode()
    assert "lk-dead-key" not in raw_body
    assert "lk-dead-secret" not in raw_body

    assert seen_values == [
        {
            "LIVEKIT_URL": "wss://bad.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-dead-key",
            "LIVEKIT_API_SECRET": "lk-dead-secret",
        }
    ]

    agent.refresh_from_db()
    v1.refresh_from_db()
    obs.refresh_from_db()
    assert agent.provider == "vapi"
    assert agent.assistant_id == "asst_v1"
    assert agent.observability_provider_id == obs.id
    assert agent.versions.count() == 1
    assert agent.active_version.pk == v1.pk
    assert v1.status == AgentVersion.StatusChoices.ACTIVE
    assert obs.enabled is True
    assert obs.provider == ProviderChoices.VAPI
    assert obs.poll_state == {"cursor": "vapi-cursor-1"}
    assert obs.last_fetched_at == fetched_at


def test_same_platform_livekit_move_reusing_server_url_rejects_invalid_keys(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_livekit_agent(organization, workspace)
    seen_values = []

    def reject_livekit(values):
        seen_values.append(dict(values))
        return [
            ProbeResult(
                provider="livekit",
                label="LiveKit",
                aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
                ok=False,
                message="LiveKit rejected LIVEKIT_API_KEY + LIVEKIT_API_SECRET",
                rejected=True,
                reason_code="auth_rejected",
            )
        ]

    with patch(PROBES, side_effect=reject_livekit):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider="livekit_bridge",
            assistant_id="worker-v2",
            secret_values={
                "LIVEKIT_API_KEY": "lk-bad-key",
                "LIVEKIT_API_SECRET": "lk-bad-secret",
            },
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    body = response.json()
    assert body["code"] == "credentials_rejected"
    assert body["details"]["invalid"] == [
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
        "LIVEKIT_URL",
    ]
    assert seen_values == [
        {
            "LIVEKIT_URL": "wss://working.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-bad-key",
            "LIVEKIT_API_SECRET": "lk-bad-secret",
        }
    ]
    agent.refresh_from_db()
    v1.refresh_from_db()
    assert agent.versions.count() == 1
    assert agent.active_version.pk == v1.pk
    assert v1.status == AgentVersion.StatusChoices.ACTIVE


def test_move_to_livekit_with_refused_url_returns_422_and_preserves_production(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)

    response = _change(
        auth_client,
        agent,
        kind="move",
        provider="livekit_bridge",
        assistant_id="worker-ssrf",
        secret_values={
            "LIVEKIT_URL": "http://127.0.0.1:7880",
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    body = response.json()
    assert body["code"] == "credentials_rejected"
    assert body["details"]["invalid"] == ["LIVEKIT_URL"]
    assert LIVEKIT_URL_REFUSED_MESSAGE in body["error"]

    agent.refresh_from_db()
    v1.refresh_from_db()
    assert agent.provider == "vapi"
    assert agent.assistant_id == "asst_v1"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == v1.pk
    assert v1.status == AgentVersion.StatusChoices.ACTIVE


@pytest.mark.parametrize(
    ("target_provider", "target_id", "secret_key", "probe_provider"),
    [
        ("vapi", "asst_v2", "VAPI_API_KEY", "vapi"),
        ("retell", "agent_r2", "RETELL_API_KEY", "retell"),
    ],
)
def test_move_hosted_voice_rejects_invalid_provider_key_without_mutating_production(
    auth_client,
    organization,
    workspace,
    target_provider,
    target_id,
    secret_key,
    probe_provider,
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)
    seen_values = []

    def reject_key(values):
        seen_values.append(dict(values))
        return [
            ProbeResult(
                provider=probe_provider,
                label=probe_provider.title(),
                aliases=(secret_key,),
                ok=False,
                message=f"{probe_provider} rejected {secret_key}",
                rejected=True,
                reason_code="auth_rejected",
            )
        ]

    with patch(PROBES, side_effect=reject_key):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider=target_provider,
            assistant_id=target_id,
            secret_values={secret_key: "bad-secret-value"},
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    body = response.json()
    assert body["code"] == "credentials_rejected"
    assert body["details"]["invalid"] == [secret_key]
    assert "bad-secret-value" not in response.content.decode()
    assert seen_values == [{secret_key: "bad-secret-value"}]

    agent.refresh_from_db()
    v1.refresh_from_db()
    assert agent.provider == "vapi"
    assert agent.assistant_id == "asst_v1"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == v1.pk
    assert v1.status == AgentVersion.StatusChoices.ACTIVE


def test_retell_chat_move_rejects_invalid_key_without_mutating_production(
    auth_client, organization, workspace
):
    agent = AgentDefinition.objects.create(
        agent_name="Orders Chat",
        agent_type=AgentDefinition.AgentTypeChoices.TEXT,
        provider="retell_chat",
        assistant_id="chat_agent_1",
        inbound=True,
        description="Chat assistant.",
        organization=organization,
        workspace=workspace,
    )
    v1 = create_agent_version(
        agent,
        parent=None,
        env=None,
        source={"kind": "provider"},
        agent_payload={
            "connector": "retell_chat",
            "mode": "connect_only",
            "config": {"agent_id": "chat_agent_1"},
            "definition_owner": CONNECTED_OWNER,
        },
        secret_values={"RETELL_API_KEY": "retell-chat-key-1"},
        trigger=Trigger.CONNECT,
        activate=False,
    )
    AgentVersion.no_workspace_objects.filter(pk=v1.pk).update(
        status=AgentVersion.StatusChoices.ACTIVE
    )

    def reject_retell(values):
        return [
            ProbeResult(
                provider="retell",
                label="Retell",
                aliases=("RETELL_API_KEY",),
                ok=False,
                message="Retell rejected RETELL_API_KEY",
                rejected=True,
                reason_code="auth_rejected",
            )
        ]

    with patch(PROBES, side_effect=reject_retell):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider="retell_chat",
            assistant_id="chat_agent_2",
            secret_values={"RETELL_API_KEY": "retell-chat-bad"},
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert response.json()["code"] == "credentials_rejected"
    assert response.json()["details"]["invalid"] == ["RETELL_API_KEY"]

    agent.refresh_from_db()
    v1.refresh_from_db()
    assert agent.provider == "retell_chat"
    assert agent.assistant_id == "chat_agent_1"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == v1.pk
    assert v1.status == AgentVersion.StatusChoices.ACTIVE


def test_move_with_unreachable_provider_keeps_draft_until_preflight_passes(
    auth_client, organization, workspace
):
    from django.utils import timezone

    from simulate.services.production_project import reserve_production_project
    from tracer.models.observability_provider import (
        ObservabilityProvider,
        ProviderChoices,
    )

    agent, v1 = _hosted_vapi_agent(organization, workspace)
    project = reserve_production_project(
        agent_definition=agent, name="move-unreachable-obs", workspace=workspace
    )
    obs = ObservabilityProvider.no_workspace_objects.create(
        project=project,
        provider=ProviderChoices.VAPI,
        enabled=True,
        organization=organization,
        workspace=workspace,
        last_fetched_at=timezone.now(),
        poll_state={"cursor": "vapi-live-cursor"},
    )
    AgentDefinition.no_workspace_objects.filter(pk=agent.pk).update(
        observability_provider=obs
    )

    def unreachable_livekit(values):
        return [
            ProbeResult(
                provider="livekit",
                label="LiveKit",
                aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
                ok=False,
                message="Could not validate these LiveKit credentials.",
                retryable=True,
                rejected=False,
                reason_code="unreachable",
            )
        ]

    with patch(PROBES, side_effect=unreachable_livekit):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider="livekit_bridge",
            assistant_id="dispatch-worker-pending",
            secret_values={
                "LIVEKIT_URL": "wss://pending.example.livekit.cloud",
                "LIVEKIT_API_KEY": "lk-pending-key",
                "LIVEKIT_API_SECRET": "lk-pending-secret",
            },
        )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    body = response.json()
    assert body["created"] is True
    assert body["version"]["status"] == "draft"

    agent.refresh_from_db()
    v1.refresh_from_db()
    obs.refresh_from_db()
    v2 = AgentVersion.no_workspace_objects.get(pk=body["version"]["id"])
    runtime_v2 = HarnessAgentVersionRuntime.no_workspace_objects.get(agent_version=v2)
    assert v1.status == AgentVersion.StatusChoices.ACTIVE
    assert v2.status == AgentVersion.StatusChoices.DRAFT
    assert agent.active_version.pk == v1.pk
    assert agent.provider == "vapi"
    assert agent.assistant_id == "asst_v1"
    assert agent.observability_provider_id == obs.id
    assert obs.enabled is True
    assert PENDING_MOVE_KEY in (runtime_v2.agent_payload or {})

    with patch(NUDGE):
        result = _preflight(v2)
    assert result.status == HarnessAgentVersionRuntime.PreflightStatus.PASSED

    agent.refresh_from_db()
    v1.refresh_from_db()
    v2.refresh_from_db()
    obs.refresh_from_db()
    runtime_v2.refresh_from_db()
    assert v1.status == AgentVersion.StatusChoices.ARCHIVED
    assert v2.status == AgentVersion.StatusChoices.ACTIVE
    assert agent.active_version.pk == v2.pk
    assert agent.provider == "livekit_bridge"
    assert agent.assistant_id == ""
    assert agent.observability_provider_id is None
    assert obs.enabled is False
    assert PENDING_MOVE_KEY not in (runtime_v2.agent_payload or {})


def test_move_with_unreachable_provider_keeps_production_intact_when_preflight_fails(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)

    def unreachable_livekit(values):
        return [
            ProbeResult(
                provider="livekit",
                label="LiveKit",
                aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
                ok=False,
                message="Could not validate these LiveKit credentials.",
                retryable=True,
                rejected=False,
                reason_code="unreachable",
            )
        ]

    with patch(PROBES, side_effect=unreachable_livekit):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider="livekit_bridge",
            assistant_id="dispatch-worker-broken",
            secret_values={
                "LIVEKIT_URL": "wss://broken.example.livekit.cloud",
                "LIVEKIT_API_KEY": "lk-broken-key",
                "LIVEKIT_API_SECRET": "lk-broken-secret",
            },
        )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    v2 = AgentVersion.no_workspace_objects.get(pk=response.json()["version"]["id"])

    with (
        patch(NUDGE),
        patch(
            "simulate.services.harness_agent_versions._run_preflight",
            return_value=(
                False,
                {
                    "checks": [
                        {
                            "id": "credentials_valid",
                            "label": "Credentials",
                            "status": "failed",
                            "missing": [],
                            "reason_code": "auth_rejected",
                        }
                    ],
                    "missing": [],
                    "invalid": [
                        "LIVEKIT_API_KEY",
                        "LIVEKIT_API_SECRET",
                        "LIVEKIT_URL",
                    ],
                    "unverified": [],
                    "rejected": [
                        "LIVEKIT_API_KEY",
                        "LIVEKIT_API_SECRET",
                        "LIVEKIT_URL",
                    ],
                    "error": None,
                },
            ),
        ),
    ):
        result = _preflight(v2)

    assert result.status == HarnessAgentVersionRuntime.PreflightStatus.FAILED
    agent.refresh_from_db()
    v1.refresh_from_db()
    v2.refresh_from_db()
    assert v1.status == AgentVersion.StatusChoices.ACTIVE
    assert v2.status == AgentVersion.StatusChoices.DRAFT
    assert agent.active_version.pk == v1.pk
    assert agent.provider == "vapi"
    assert agent.assistant_id == "asst_v1"


def test_move_to_livekit_with_valid_credentials_promotes_and_updates_definition(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)

    def accept_livekit(values):
        assert values == {
            "LIVEKIT_URL": "wss://valid.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-valid-key",
            "LIVEKIT_API_SECRET": "lk-valid-secret",
        }
        return [
            ProbeResult(
                provider="livekit",
                label="LiveKit",
                aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
                ok=True,
                message="LiveKit accepted credentials",
            )
        ]

    with patch(PROBES, side_effect=accept_livekit):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider="livekit_bridge",
            assistant_id="dispatch-worker-live",
            secret_values={
                "LIVEKIT_URL": "wss://valid.example.livekit.cloud",
                "LIVEKIT_API_KEY": "lk-valid-key",
                "LIVEKIT_API_SECRET": "lk-valid-secret",
            },
        )

    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    body = response.json()
    assert body["created"] is True
    assert body["version"]["status"] == "active"

    agent.refresh_from_db()
    v1.refresh_from_db()
    v2 = agent.active_version
    assert v1.status == AgentVersion.StatusChoices.ARCHIVED
    assert v2.pk != v1.pk
    assert agent.provider == "livekit_bridge"
    assert agent.assistant_id == ""
    assert agent.api_key == ""


def _held_move(client, agent, provider, assistant_id, secret_key, value):
    unreachable = ProbeResult(
        provider=provider,
        label=provider.title(),
        aliases=(secret_key,),
        ok=False,
        message="unreachable",
        retryable=True,
        reason_code="unreachable",
    )
    with patch(PROBES, return_value=[unreachable]):
        response = _change(
            client,
            agent,
            kind="move",
            provider=provider,
            assistant_id=assistant_id,
            secret_values={secret_key: value},
        )
    assert response.status_code in (
        status.HTTP_200_OK,
        status.HTTP_202_ACCEPTED,
    ), response.content
    assert response.json()["version"]["status"] == "draft"
    return AgentVersion.no_workspace_objects.get(pk=response.json()["version"]["id"])


def _changed_key(client, agent, secret_key, value, **body):
    response = _change(
        client, agent, kind="credentials", secret_values={secret_key: value}, **body
    )
    assert response.status_code == status.HTTP_202_ACCEPTED, response.content
    return AgentVersion.no_workspace_objects.get(pk=response.json()["version"]["id"])


def test_a_new_key_on_a_waiting_move_moves_the_agent_once_it_passes(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)
    held = _held_move(
        auth_client, agent, "retell", "agent_r2", "RETELL_API_KEY", "retell-key-1"
    )
    HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=held).update(
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.FAILED
    )

    fixed = _changed_key(
        auth_client,
        agent,
        "RETELL_API_KEY",
        "retell-key-2",
        source_version_id=str(held.pk),
    )
    agent.refresh_from_db()
    assert (agent.provider, agent.assistant_id) == ("vapi", "asst_v1")

    with patch(NUDGE):
        _preflight(fixed)

    agent.refresh_from_db()
    v1.refresh_from_db()
    assert agent.active_version.pk == fixed.pk
    assert v1.status == AgentVersion.StatusChoices.ARCHIVED
    assert (agent.provider, agent.assistant_id) == ("retell", "agent_r2")


def test_a_new_key_on_a_waiting_move_still_moves_the_agent_when_promoted_by_hand(
    auth_client, organization, workspace
):
    agent, _v1 = _hosted_vapi_agent(organization, workspace)
    held = _held_move(
        auth_client, agent, "retell", "agent_r2", "RETELL_API_KEY", "retell-key-1"
    )
    fixed = _changed_key(
        auth_client,
        agent,
        "RETELL_API_KEY",
        "retell-key-2",
        source_version_id=str(held.pk),
    )
    production = _changed_key(auth_client, agent, "VAPI_API_KEY", "vapi-new-key")

    with patch(NUDGE):
        _preflight(production)
        _preflight(fixed)
        agent.refresh_from_db()
        assert agent.active_version.pk == production.pk
        assert (agent.provider, agent.assistant_id) == ("vapi", "asst_v1")

        promoted = auth_client.post(
            f"{AGENTS}{agent.id}/versions/{fixed.pk}/production/", {}, format="json"
        )

    assert promoted.status_code == status.HTTP_200_OK, promoted.content
    agent.refresh_from_db()
    assert agent.active_version.pk == fixed.pk
    assert (agent.provider, agent.assistant_id) == ("retell", "agent_r2")


@pytest.mark.parametrize("older_first", [True, False])
def test_the_newest_waiting_move_wins_whichever_passes_first(
    auth_client, organization, workspace, older_first
):
    agent, _v1 = _hosted_vapi_agent(organization, workspace)
    older = _held_move(
        auth_client, agent, "vapi", "asst_v2", "VAPI_API_KEY", "vapi-key-2"
    )
    newer = _held_move(
        auth_client, agent, "vapi", "asst_v3", "VAPI_API_KEY", "vapi-key-3"
    )

    with patch(NUDGE):
        for version in (older, newer) if older_first else (newer, older):
            _preflight(version)

    agent.refresh_from_db()
    assert agent.active_version.pk == newer.pk
    assert agent.assistant_id == "asst_v3"


def test_a_waiting_move_asked_for_again_is_the_newest(
    auth_client, organization, workspace
):
    agent, _v1 = _hosted_vapi_agent(organization, workspace)
    first = _held_move(
        auth_client, agent, "vapi", "asst_v2", "VAPI_API_KEY", "vapi-key-2"
    )
    other = _held_move(
        auth_client, agent, "vapi", "asst_v3", "VAPI_API_KEY", "vapi-key-3"
    )
    again = _held_move(
        auth_client, agent, "vapi", "asst_v2", "VAPI_API_KEY", "vapi-key-2"
    )
    assert again.pk == first.pk

    with patch(NUDGE):
        _preflight(other)
        _preflight(first)

    agent.refresh_from_db()
    assert agent.active_version.pk == first.pk
    assert agent.assistant_id == "asst_v2"


def test_the_same_move_sent_while_the_first_lands_returns_its_version(
    auth_client, organization, workspace
):
    agent, _v1 = _hosted_vapi_agent(organization, workspace)
    move = {
        "provider": "retell",
        "assistant_id": "agent_r2",
        "secret_values": {"RETELL_API_KEY": "retell-key"},
    }
    landed = []

    def first_lands_meanwhile(values):
        if not landed:
            landed.append(None)
            landed[0] = move_version(
                AgentDefinition.no_workspace_objects.get(pk=agent.pk), **move
            )
        return []

    with patch(PROBES, side_effect=first_lands_meanwhile):
        repeated = _change(auth_client, agent, kind="move", **move)

    assert repeated.status_code == status.HTTP_202_ACCEPTED, repeated.content
    assert repeated.json()["version"]["id"] == str(landed[0].pk)
    assert repeated.json()["version"]["status"] == "active"
    agent.refresh_from_db()
    assert agent.versions.count() == 2
    assert (agent.provider, agent.assistant_id) == ("retell", "agent_r2")


def test_move_to_an_id_the_key_cannot_reach_keeps_production(
    auth_client, organization, workspace
):
    agent, v1 = _hosted_vapi_agent(organization, workspace)
    accepted = ProbeResult(
        provider="vapi",
        label="Vapi",
        aliases=("VAPI_API_KEY",),
        ok=True,
        message="Vapi accepted VAPI_API_KEY",
    )

    with (
        patch(PROBES, return_value=[accepted]),
        patch(
            "simulate.services.harness_credential_probes.requests.get",
            return_value=Mock(status_code=404),
        ),
    ):
        response = _change(
            auth_client,
            agent,
            kind="move",
            provider="vapi",
            assistant_id="asst_missing",
            secret_values={"VAPI_API_KEY": "vapi-valid-key"},
        )

    assert response.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert "Vapi assistant ID was not found" in response.json()["error"]
    agent.refresh_from_db()
    assert agent.assistant_id == "asst_v1"
    assert agent.versions.count() == 1
    assert agent.active_version.pk == v1.pk
