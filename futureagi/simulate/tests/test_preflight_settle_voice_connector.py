"""Settling Vapi/Retell connectors when code agent versions pass preflight or bind."""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services.harness_agent_versions import (
    CONNECTED_OWNER,
    _normalized_runtime_connector,
    _runtime_hash,
    preflight_agent_version,
)
from simulate.services.harness_github import GitHubResponse
from simulate.services.hosted_harness_gateway import _explicit_connector_refusal
from simulate.services.phone_telephony import sandbox_phone_telephony
from simulate.tests.test_agent_bind_lock_order import _Ranks, _recorded
from simulate.tests.test_agent_connect_identity import COMMIT, CONNECT, LOOKUP, PUBLIC
from simulate.tests.test_harness_agent_creation import _job, _post, _repo, _side

pytestmark = pytest.mark.django_db

Status = HarnessAgentVersionRuntime.PreflightStatus
Types = AgentDefinition.AgentTypeChoices
PREFLIGHT_SCHEDULE = "simulate.services.harness_agent_versions._schedule_preflight"
UPLOADED_FP = "simulate.services.agent_connect.uploaded_fingerprint"
SCAN = "simulate.services.harness_provider._preflight_source_connectors"
PROBE = "simulate.services.harness_provider._preflight_credential_probe"
NUDGE = "simulate.services.harness_versioning.nudges.schedule_environment_nudge"
TELEPHONY_SETTINGS = {
    "LIVEKIT_URL": "wss://platform-lk.example.test",
    "LIVEKIT_API_KEY": "lk-platform-key",
    "LIVEKIT_API_SECRET": "lk-platform-secret",
}
VOICE_PROVIDERS = [
    pytest.param("vapi", "VAPI_API_KEY", "val-vapi-key-1", id="vapi"),
    pytest.param("retell", "RETELL_API_KEY", "val-retell-key-1", id="retell"),
]


@pytest.fixture(autouse=True)
def harness_flags(settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_AGENT_READING_ENABLED = True
    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    settings.HARNESS_PROVIDER = "hosted"
    settings.HARNESS_SOURCE_SUBFOLDER_ENABLED = False


@pytest.fixture
def connect_gates():
    public = GitHubResponse("ok", {"id": 7, "private": False})
    with ExitStack() as stack:
        stack.enter_context(patch(LOOKUP, return_value=public))
        stack.enter_context(patch(UPLOADED_FP, return_value=None))
        stack.enter_context(patch(PREFLIGHT_SCHEDULE))
        stack.enter_context(patch(NUDGE))
        yield


@pytest.fixture
def build_gates():
    public = GitHubResponse("ok", {"id": 7, "private": False})
    with ExitStack() as stack:

        def on(target, **kwargs):
            return stack.enter_context(patch(target, **kwargs))

        on("simulate.services.harness_provider._validate_known_hosted_egress")
        on(
            "simulate.services.harness_agent_changes.validate_github_source",
            return_value=7,
        )
        on(LOOKUP, return_value=public)
        on("simulate.services.harness_provider._validate_phone_connectivity")
        on(
            "simulate.services.hosted_harness_gateway.platform_dialer_status",
            return_value={"available": True, "missing": []},
        )
        on("simulate.services.harness_usage.require_harness_run_usage")
        on("simulate.services.harness_usage.require_harness_source_call_usage")
        on(PREFLIGHT_SCHEDULE)
        on(NUDGE)
        yield SimpleNamespace(
            start=on("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
            scan=on(SCAN, return_value=([], [], 3, [], [], [])),
            probe=on(PROBE, return_value=[]),
        )


def _connect_github(auth_client, *, env_values=None, name="Voice Bot", entry=None):
    body = {**PUBLIC, "name": name}
    if entry:
        body["entry"] = entry
    if env_values:
        body["env_values"] = env_values
    response = auth_client.post(CONNECT, body, format="json")
    assert response.status_code == 201, response.content
    data = response.json()
    definition = AgentDefinition.no_workspace_objects.get(id=data["agent_id"])
    version = AgentVersion.no_workspace_objects.get(id=data["version_id"])
    return definition, version


def _run_version_preflight(version, *, detected):
    with (
        patch(SCAN, return_value=(list(detected), [], 3, [], [], [])) as scan,
        patch(PROBE, return_value=[]),
    ):
        result = preflight_agent_version(version)
    return result, scan


def _confirm_found_check(auth_client, definition, version, *, agent_type="voice"):
    AgentVersionSetup.no_workspace_objects.create(
        agent_version=version,
        status=AgentVersionSetup.Status.STORED,
        origin=AgentVersionSetup.Origin.READING,
        agent_type=agent_type,
    )
    confirm = auth_client.post(
        f"/simulate/agent-definitions/{definition.id}/found-check/",
        {},
        format="json",
    )
    assert confirm.status_code == 200, confirm.content


class TestAgentsPageConnectSettlesVoiceConnector:
    @pytest.mark.usefixtures("connect_gates", "build_gates")
    @pytest.mark.parametrize(("connector", "alias", "secret_value"), VOICE_PROVIDERS)
    def test_agents_page_connect_settles_connector_flips_agent_and_builds_for_launch(
        self, auth_client, workspace, connector, alias, secret_value
    ):
        definition, version = _connect_github(
            auth_client, env_values={alias: secret_value}, name="Agents Page Voice"
        )
        assert definition.agent_type == Types.TEXT
        assert definition.provider is None
        before = _side(version.id)
        assert before.agent_payload["connector"] == "auto"
        hash_before = before.hash

        result, _ = _run_version_preflight(version, detected=[connector])

        assert result.status == Status.PASSED
        runtime = _side(version.id)
        assert runtime.agent_payload["connector"] == connector
        assert runtime.hash == _runtime_hash(runtime)
        assert runtime.hash != hash_before
        assert _normalized_runtime_connector(runtime, connector) == connector

        definition.refresh_from_db()
        version.refresh_from_db()
        assert definition.agent_type == Types.VOICE
        assert definition.provider == connector
        assert version.status == AgentVersion.StatusChoices.ACTIVE
        assert version.configuration_snapshot["agent_type"] == "voice"
        assert version.configuration_snapshot["provider"] == connector

        detail = auth_client.get(f"/simulate/agent-definitions/{definition.id}/")
        assert detail.status_code == 200, detail.content
        assert detail.json()["agent_type"] == "voice"
        assert detail.json()["provider"] == connector

        _confirm_found_check(auth_client, definition, version, agent_type="voice")
        build_body = _repo(commit_sha=COMMIT)
        build_body["metadata"]["agent_definition_id"] = str(definition.id)
        job = _job(_post(auth_client, workspace, build_body))

        assert job.agent_version_id == version.id
        assert job.payload["agent"]["connector"] == connector
        assert alias in job.payload["agent"]["secret_refs"]
        assert _explicit_connector_refusal(job.payload, {alias: secret_value}) is None
        with patch(
            "simulate.services.phone_telephony.platform_phone_telephony",
            return_value=TELEPHONY_SETTINGS,
        ):
            telephony = sandbox_phone_telephony(job.payload)
            assert set(telephony) == set(TELEPHONY_SETTINGS)


class TestCredentialsChangeSettlesVoiceConnector:
    @pytest.mark.usefixtures("connect_gates", "build_gates")
    @pytest.mark.parametrize(("connector", "alias", "secret_value"), VOICE_PROVIDERS)
    def test_credentials_change_version_after_failed_connect_settles_and_flips_agent(
        self, auth_client, workspace, connector, alias, secret_value
    ):
        definition, first = _connect_github(auth_client, name="Missing Key Voice")
        failed, _ = _run_version_preflight(first, detected=[connector])

        assert failed.status == Status.FAILED
        assert alias in failed.report["missing"]
        assert _side(first.id).agent_payload["connector"] == "auto"
        definition.refresh_from_db()
        assert definition.agent_type == Types.TEXT
        assert definition.provider is None

        change = auth_client.post(
            f"/simulate/agent-definitions/{definition.id}/versions/change/",
            {"kind": "credentials", "secret_values": {alias: secret_value}},
            format="json",
        )
        assert change.status_code == 202, change.content
        body = change.json()
        assert body["created"] is True
        second = AgentVersion.no_workspace_objects.get(id=body["version"]["id"])
        assert second.id != first.id
        before = _side(second.id)
        assert before.agent_payload["connector"] == "auto"
        hash_before = before.hash

        # Credentials-only version reuses the parent's saved source_scan.
        result, scan = _run_version_preflight(second, detected=[])

        scan.assert_not_called()
        assert result.status == Status.PASSED
        runtime = _side(second.id)
        assert runtime.agent_payload["connector"] == connector
        assert runtime.hash == _runtime_hash(runtime)
        assert runtime.hash != hash_before

        definition.refresh_from_db()
        second.refresh_from_db()
        assert definition.agent_type == Types.VOICE
        assert definition.provider == connector
        assert second.status == AgentVersion.StatusChoices.ACTIVE
        assert second.configuration_snapshot["agent_type"] == "voice"
        assert second.configuration_snapshot["provider"] == connector

        detail = auth_client.get(f"/simulate/agent-definitions/{definition.id}/")
        assert detail.status_code == 200, detail.content
        assert detail.json()["agent_type"] == "voice"
        assert detail.json()["provider"] == connector

        _confirm_found_check(auth_client, definition, second, agent_type="voice")
        build_body = _repo(commit_sha=COMMIT)
        build_body["metadata"]["agent_definition_id"] = str(definition.id)
        job = _job(_post(auth_client, workspace, build_body))

        assert job.agent_version_id == second.id
        assert job.payload["agent"]["connector"] == connector
        assert _explicit_connector_refusal(job.payload, {alias: secret_value}) is None

    @pytest.mark.usefixtures("connect_gates")
    def test_credentials_change_removing_livekit_url_settles_remaining_vapi_connector(
        self, auth_client
    ):
        definition, first = _connect_github(
            auth_client,
            env_values={
                "VAPI_API_KEY": "val-vapi-1",
                "LIVEKIT_URL": "wss://lk.example.test",
                "LIVEKIT_API_KEY": "val-lk-key",
                "LIVEKIT_API_SECRET": "val-lk-secret",
            },
            name="LiveKit First",
        )
        passed_first, _ = _run_version_preflight(first, detected=["vapi"])

        assert passed_first.status == Status.PASSED
        assert _side(first.id).agent_payload["connector"] == "auto"
        definition.refresh_from_db()
        assert definition.agent_type == Types.TEXT
        assert definition.provider is None

        change = auth_client.post(
            f"/simulate/agent-definitions/{definition.id}/versions/change/",
            {
                "kind": "credentials",
                "remove_names": [
                    "LIVEKIT_URL",
                    "LIVEKIT_API_KEY",
                    "LIVEKIT_API_SECRET",
                ],
            },
            format="json",
        )
        assert change.status_code == 202, change.content
        second = AgentVersion.no_workspace_objects.get(
            id=change.json()["version"]["id"]
        )

        passed_second, scan = _run_version_preflight(second, detected=[])

        scan.assert_not_called()
        assert passed_second.status == Status.PASSED
        runtime = _side(second.id)
        assert runtime.agent_payload["connector"] == "vapi"
        assert runtime.hash == _runtime_hash(runtime)
        definition.refresh_from_db()
        assert definition.agent_type == Types.VOICE
        assert definition.provider == "vapi"


class TestGitHubBuildWithReadingOnCarriesSettledConnector:
    @pytest.mark.parametrize(("connector", "alias", "secret_value"), VOICE_PROVIDERS)
    def test_github_build_with_reading_on_creates_and_reuses_settled_voice_agent(
        self,
        auth_client,
        organization,
        workspace,
        build_gates,
        connector,
        alias,
        secret_value,
    ):
        build_gates.scan.return_value = ([connector], [], 3, [], [], [])

        first_job = _job(
            _post(
                auth_client,
                workspace,
                _repo(values={alias: secret_value, "OPENAI_API_KEY": "val-openai-1"}),
            )
        )

        assert first_job.payload["agent"]["connector"] == connector
        owner = first_job.payload["metadata"]["agent_definition_owner"]
        assert owner == CONNECTED_OWNER
        version = first_job.agent_version
        definition = version.agent_definition
        definition.refresh_from_db()
        runtime = _side(version.id)

        assert definition.agent_type == Types.VOICE
        assert definition.provider == connector
        assert definition.found_checked_at is not None
        assert runtime.agent_payload["connector"] == connector
        assert runtime.agent_payload["definition_owner"] == CONNECTED_OWNER
        assert runtime.preflight_status == Status.PASSED
        assert version.configuration_snapshot["agent_type"] == "voice"
        assert version.configuration_snapshot["provider"] == connector

        creds = ProviderCredentials.objects.get(agent_version=version)
        assert creds.provider_type == connector
        assert creds.get_api_key() == secret_value

        detail = auth_client.get(f"/simulate/agent-definitions/{definition.id}/")
        assert detail.status_code == 200, detail.content
        assert detail.json()["agent_type"] == "voice"
        assert detail.json()["provider"] == connector
        assert detail.json()["connected"] is True

        refusal = _explicit_connector_refusal(first_job.payload, {alias: secret_value})
        assert refusal is None
        with patch(
            "simulate.services.phone_telephony.platform_phone_telephony",
            return_value=TELEPHONY_SETTINGS,
        ):
            telephony = sandbox_phone_telephony(first_job.payload)
            assert set(telephony) == set(TELEPHONY_SETTINGS)

        # A second GitHub build reuses the connected agent and carries its connector.
        build_gates.probe.reset_mock()
        second_job = _job(_post(auth_client, workspace, _repo()))

        assert second_job.agent_version_id == version.id
        assert second_job.payload["agent"]["connector"] == connector
        assert alias in second_job.payload["agent"]["secret_refs"]
        org_agents = AgentDefinition.no_workspace_objects.filter(
            organization=organization
        )
        assert org_agents.count() == 1
        build_gates.probe.assert_not_called()

    @pytest.mark.usefixtures("connect_gates")
    @pytest.mark.parametrize(("connector", "alias", "secret_value"), VOICE_PROVIDERS)
    def test_explicit_voice_connector_does_not_reuse_existing_text_auto_repo_agent(
        self,
        auth_client,
        organization,
        workspace,
        build_gates,
        connector,
        alias,
        secret_value,
    ):
        text_def, text_version = _connect_github(
            auth_client, env_values={"OPENAI_API_KEY": "val-openai-1"}, name="Text Repo"
        )
        _run_version_preflight(text_version, detected=[])
        _confirm_found_check(auth_client, text_def, text_version, agent_type="text")

        body = _repo(values={alias: secret_value, "OPENAI_API_KEY": "val-openai-2"})
        body["agent"]["connector"] = connector
        job = _job(_post(auth_client, workspace, body))

        assert job.payload["agent"]["connector"] == connector
        assert job.agent_version_id != text_version.id
        assert job.agent_version.agent_definition_id != text_def.id

        own_def = job.agent_version.agent_definition
        own_def.refresh_from_db()
        assert own_def.agent_type == Types.VOICE
        assert own_def.provider == connector
        creds = ProviderCredentials.objects.get(agent_version=job.agent_version)
        assert creds.provider_type == connector
        assert creds.get_api_key() == secret_value

        text_def.refresh_from_db()
        assert text_def.agent_type == Types.TEXT
        assert text_def.provider is None
        assert _side(text_version.id).agent_payload["connector"] == "auto"

    @pytest.mark.usefixtures("connect_gates")
    def test_explicit_voice_connector_does_not_reuse_voice_repo_agent_missing_provider_key(
        self,
        auth_client,
        workspace,
        build_gates,
    ):
        repo_def, repo_version = _connect_github(
            auth_client,
            env_values={"VAPI_API_KEY": "val-vapi-old"},
            name="Keyless Voice",
        )
        _run_version_preflight(repo_version, detected=["vapi"])
        _confirm_found_check(auth_client, repo_def, repo_version, agent_type="voice")
        ProviderCredentials.objects.filter(agent_version=repo_version).delete()

        body = _repo(values={"VAPI_API_KEY": "val-vapi-fresh"})
        body["agent"]["connector"] = "vapi"
        job = _job(_post(auth_client, workspace, body))

        assert job.payload["agent"]["connector"] == "vapi"
        assert job.agent_version_id != repo_version.id
        assert job.agent_version.agent_definition_id != repo_def.id
        creds = ProviderCredentials.objects.get(agent_version=job.agent_version)
        assert creds.provider_type == "vapi"
        assert creds.get_api_key() == "val-vapi-fresh"

    @pytest.mark.usefixtures("connect_gates")
    def test_bind_source_agent_skips_incompatible_text_auto_repo_agent(
        self,
        auth_client,
        organization,
        workspace,
        user,
        build_gates,
    ):
        from simulate.models import HostedHarnessJob
        from simulate.services.harness_agent_versions import (
            CreationCheck,
            CredentialSet,
            SubmittedCredentials,
            _bind_source_agent,
        )

        text_def, text_version = _connect_github(
            auth_client, env_values={"OPENAI_API_KEY": "val-openai-1"}, name="Text Repo"
        )
        _run_version_preflight(text_version, detected=[])

        payload = _repo(values={"VAPI_API_KEY": "val-vapi-bind"})
        payload["agent"]["connector"] = "vapi"
        job = HostedHarnessJob(
            organization=organization,
            workspace=workspace,
            payload=payload,
        )
        submitted = SubmittedCredentials(
            secret_set=CredentialSet(env={}, files={}),
            provider_secrets={"VAPI_API_KEY": "val-vapi-bind"},
        )
        bound = _bind_source_agent(
            job,
            submitted=submitted,
            check=CreationCheck(required_variable_names=(), report={}),
            user=user,
            repository_id=7,
        )
        assert bound is None


class TestPreflightSettlingGuardsAndEdgeCases:
    @pytest.mark.usefixtures("connect_gates")
    def test_no_scan_detection_leaves_connector_auto_and_agent_text(self, auth_client):
        definition, version = _connect_github(
            auth_client, env_values={"VAPI_API_KEY": "val-vapi-1"}, name="Names Only"
        )
        hash_before = _side(version.id).hash

        result, _ = _run_version_preflight(version, detected=[])

        assert result.status == Status.PASSED
        runtime = _side(version.id)
        assert runtime.agent_payload["connector"] == "auto"
        assert runtime.hash == hash_before
        definition.refresh_from_db()
        assert definition.agent_type == Types.TEXT
        assert definition.provider is None

    @pytest.mark.usefixtures("connect_gates")
    def test_two_complete_detected_providers_leave_connector_auto_and_agent_text(
        self, auth_client
    ):
        definition, version = _connect_github(
            auth_client,
            env_values={
                "VAPI_API_KEY": "val-vapi-1",
                "RETELL_API_KEY": "val-retell-1",
            },
            name="Ambiguous Voice",
        )

        result, _ = _run_version_preflight(version, detected=["vapi", "retell"])

        assert result.status == Status.PASSED
        assert _side(version.id).agent_payload["connector"] == "auto"
        definition.refresh_from_db()
        assert definition.agent_type == Types.TEXT
        assert definition.provider is None

    @pytest.mark.usefixtures("connect_gates")
    def test_agent_with_fixed_text_type_is_not_flipped_or_settled(self, auth_client):
        definition, version = _connect_github(
            auth_client, env_values={"RETELL_API_KEY": "val-retell-1"}, name="Fixed"
        )
        AgentVersionSetup.no_workspace_objects.create(
            agent_version=version,
            status=AgentVersionSetup.Status.STORED,
            origin=AgentVersionSetup.Origin.READING,
            agent_type=Types.TEXT,
        )

        result, _ = _run_version_preflight(version, detected=["retell"])

        assert result.status == Status.PASSED
        assert _side(version.id).agent_payload["connector"] == "auto"
        definition.refresh_from_db()
        assert definition.agent_type == Types.TEXT
        assert definition.provider is None

    @pytest.mark.usefixtures("connect_gates")
    def test_agent_already_typed_voice_by_reading_still_gets_provider_and_connector(
        self, auth_client
    ):
        definition, version = _connect_github(
            auth_client, env_values={"VAPI_API_KEY": "val-vapi-1"}, name="Read First"
        )
        AgentDefinition.no_workspace_objects.filter(id=definition.id).update(
            agent_type=Types.VOICE
        )

        result, _ = _run_version_preflight(version, detected=["vapi"])

        assert result.status == Status.PASSED
        assert _side(version.id).agent_payload["connector"] == "vapi"
        definition.refresh_from_db()
        assert definition.agent_type == Types.VOICE
        assert definition.provider == "vapi"
        version.refresh_from_db()
        assert version.configuration_snapshot["provider"] == "vapi"

    @pytest.mark.usefixtures("connect_gates")
    def test_hash_collision_keeps_stored_hash_without_failing_preflight(
        self, auth_client
    ):
        definition, version = _connect_github(
            auth_client, env_values={"VAPI_API_KEY": "val-vapi-1"}, name="Hash Clash"
        )
        runtime = _side(version.id)
        original_hash = runtime.hash
        probe = _side(version.id)
        probe.agent_payload = {**(probe.agent_payload or {}), "connector": "vapi"}
        target_hash = _runtime_hash(probe)

        sibling = AgentVersion.no_workspace_objects.create(
            agent_definition=definition,
            organization=definition.organization,
            workspace=definition.workspace,
            version_number=99,
            description="",
            commit_message="Sibling",
            status=AgentVersion.StatusChoices.DRAFT,
        )
        HarnessAgentVersionRuntime.no_workspace_objects.create(
            agent_version=sibling,
            agent_definition=definition,
            organization=definition.organization,
            workspace=definition.workspace,
            prompt_hash=runtime.prompt_hash,
            source_kind=runtime.source_kind,
            source=runtime.source,
            agent_payload=probe.agent_payload,
            credential_set_hash=runtime.credential_set_hash,
            credential_fingerprints=runtime.credential_fingerprints,
            credential_names_hash=runtime.credential_names_hash,
            credential_names=runtime.credential_names,
            preflight_status=Status.PASSED,
            hash=target_hash,
            trigger=HarnessAgentVersionRuntime.Trigger.CONNECT,
        )

        result, _ = _run_version_preflight(version, detected=["vapi"])

        assert result.status == Status.PASSED
        updated = _side(version.id)
        assert updated.agent_payload["connector"] == "vapi"
        assert updated.hash == original_hash
        definition.refresh_from_db()
        assert definition.agent_type == Types.VOICE
        assert definition.provider == "vapi"

    @pytest.mark.usefixtures("connect_gates")
    def test_discarded_version_is_not_settled_or_flipped(self, auth_client):
        definition, version = _connect_github(
            auth_client, env_values={"VAPI_API_KEY": "val-vapi-1"}, name="Discarded"
        )

        def discard_mid_check(*_args, **_kwargs):
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=version.id
            ).update(preflight_status=Status.DISCARDED)
            return (["vapi"], [], 3, [], [], [])

        with (
            patch(SCAN, side_effect=discard_mid_check),
            patch(PROBE, return_value=[]),
        ):
            result = preflight_agent_version(version)

        assert result.status == Status.DISCARDED
        assert _side(version.id).agent_payload["connector"] == "auto"
        definition.refresh_from_db()
        assert definition.agent_type == Types.TEXT
        assert definition.provider is None

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.usefixtures("connect_gates")
    def test_settling_locks_definition_before_runtime(self, auth_client):
        definition, version = _connect_github(
            auth_client, env_values={"VAPI_API_KEY": "val-vapi-1"}, name="Lock Order"
        )
        ranks = _Ranks({}, {definition.id})

        with (
            patch(SCAN, return_value=(["vapi"], [], 3, [], [], [])),
            patch(PROBE, return_value=[]),
            _recorded(ranks),
        ):
            result = preflight_agent_version(version, activate=False)

        assert result.status == Status.PASSED
        assert [3, 4] in ranks.sequences()
        assert all(seq == sorted(seq) for seq in ranks.sequences())
