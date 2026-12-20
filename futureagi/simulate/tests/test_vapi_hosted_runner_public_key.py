"""Hosted runner Vapi public control key reference and Cloud refusal behavior."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services.hosted_runner import (
    HostedRunnerBuildError,
    _vapi_control_secret_ref,
)


def test_vapi_control_secret_ref_none_when_disabled():
    creds = SimpleNamespace(
        id="cred-1",
        api_secret="",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": False}},
    )
    assert _vapi_control_secret_ref(creds) is None


def test_vapi_control_secret_ref_rejects_non_bool_flag():
    creds = SimpleNamespace(
        id="cred-1",
        api_secret="sec",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": "yes"}},
    )
    with pytest.raises(HostedRunnerBuildError, match="control authentication"):
        _vapi_control_secret_ref(creds)


def test_vapi_control_secret_ref_uses_encrypted_api_secret_on_cloud(settings):
    creds = SimpleNamespace(
        id="cred-2",
        api_secret="encrypted-secret",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
    )
    settings.CLOUD_DEPLOYMENT = "US"
    ref = _vapi_control_secret_ref(creds)
    assert ref == {
        "key": "VAPI_PUBLIC_API_KEY",
        "manager": "provider_credentials",
        "credential_id": "cred-2",
        "field": "public_api_key",
    }


def test_vapi_control_secret_ref_retains_ref_on_cloud_when_empty_so_activity_refuses(
    settings,
):
    creds = SimpleNamespace(
        id="cred-3",
        api_secret="",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
    )
    settings.CLOUD_DEPLOYMENT = "US"
    ref = _vapi_control_secret_ref(creds)
    assert ref == {
        "key": "VAPI_PUBLIC_API_KEY",
        "manager": "provider_credentials",
        "credential_id": "cred-3",
        "field": "public_api_key",
    }


def test_vapi_control_secret_ref_returns_none_self_hosted_when_empty(settings):
    creds = SimpleNamespace(
        id="cred-4",
        api_secret="",
        config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
    )
    settings.CLOUD_DEPLOYMENT = ""
    with patch("simulate.services.hosted_runner.is_cloud_env", return_value=False):
        assert _vapi_control_secret_ref(creds) is None


@pytest.mark.django_db(transaction=True)
class TestVapiWebCallHostedRunnerPublicKey:
    """PG16 tests for Vapi web-call (vapi_websocket) public key delivery and Cloud guard."""

    @pytest.fixture(autouse=True)
    def _configure_hosted_runner(self, settings):
        settings.LIVEKIT_URL = "wss://sim.livekit.test"
        settings.CLOUD_DEPLOYMENT = "US"

    def _create_vapi_web_agent(
        self,
        organization,
        workspace,
        *,
        api_key="vapi-private-key-0001",
        api_secret="",
        config_json=None,
    ):
        from simulate.models import AgentDefinition
        from simulate.models.agent_definition import ProviderCredentials

        agent = AgentDefinition.no_workspace_objects.create(
            agent_name="Vapi Web Agent",
            agent_type=AgentDefinition.AgentTypeChoices.VOICE,
            contact_number="",
            inbound=True,
            description="Vapi web-call target",
            provider="vapi",
            assistant_id="asst_web_123",
            organization=organization,
            workspace=workspace,
            languages=["en"],
        )
        version = agent.create_version(
            description="v1", commit_message="v1", status="active"
        )
        creds = ProviderCredentials.objects.create(
            agent_definition=agent,
            agent_version=version,
            provider_type=ProviderCredentials.ProviderType.VAPI,
            assistant_id="asst_web_123",
            api_key=api_key,
            api_secret=api_secret,
            config_json=config_json if config_json is not None else {},
        )
        return agent, version, creds

    def _build_web_job(self, organization, workspace, agent, version=None):
        from simulate.models import RunTest, Scenarios, SimulatorAgent
        from simulate.models.scenarios import StatusType
        from simulate.services.alk_simulate_ingestion import (
            create_alk_sim_test_execution,
        )
        from simulate.services.hosted_runner import (
            build_start_runner_job,
            resolve_runner_mode,
        )

        simulator_agent = SimulatorAgent.objects.create(
            name="Voice Sim",
            organization=organization,
            workspace=workspace,
        )
        scenario = Scenarios.objects.create(
            name="Web Call Scenario",
            description="Customer asks for order status.",
            source="test",
            scenario_type=Scenarios.ScenarioTypes.DATASET,
            organization=organization,
            workspace=workspace,
            agent_definition=agent,
            simulator_agent=simulator_agent,
            status=StatusType.COMPLETED.value,
        )
        run_test = RunTest.objects.create(
            name="Vapi Web Run",
            description="web voice",
            agent_definition=agent,
            agent_version=version,
            simulator_agent=simulator_agent,
            organization=organization,
            workspace=workspace,
        )
        run_test.scenarios.add(scenario)
        execution = create_alk_sim_test_execution(run_test)
        mode = resolve_runner_mode(agent, version)
        job = build_start_runner_job(
            test_execution_id=str(execution.id),
            run_test_id=str(run_test.id),
            scenario_ids=[str(scenario.id)],
            mode=mode,
        )
        return job, mode

    def test_vapi_websocket_job_attaches_and_resolves_public_key_on_cloud(
        self, organization, workspace, monkeypatch
    ):
        import asyncio
        import json

        from simulate.temporal.activities.hosted_runner import (
            _child_environment,
            _resolve_voice_secret_env,
        )

        private_key = "vapi-private-key-never-public"
        public_key = "vapi-public-web-key-0001"
        worker_decoy = "worker-env-vapi-public-decoy"
        monkeypatch.setenv("VAPI_PUBLIC_API_KEY", worker_decoy)
        monkeypatch.setenv("INTERNAL_API_SECRET", "internal-test-secret")

        agent, version, creds = self._create_vapi_web_agent(
            organization,
            workspace,
            api_key=private_key,
            api_secret=public_key,
            config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
        )
        job, mode = self._build_web_job(organization, workspace, agent, version)

        assert mode == "voice_webrtc"
        assert job["voice"]["agent_definition"]["transport"]["kind"] == "vapi_websocket"
        serialized_job = json.dumps(job)
        assert private_key not in serialized_job
        assert public_key not in serialized_job

        refs = {r["key"]: r for r in job["metadata"]["secret_env"]}
        assert refs["VAPI_API_KEY"] == {
            "key": "VAPI_API_KEY",
            "manager": "provider_credentials",
            "credential_id": str(creds.id),
            "field": "api_key",
        }
        assert refs["VAPI_PUBLIC_API_KEY"] == {
            "key": "VAPI_PUBLIC_API_KEY",
            "manager": "provider_credentials",
            "credential_id": str(creds.id),
            "field": "public_api_key",
        }

        child_env = _child_environment(job)
        assert "VAPI_PUBLIC_API_KEY" not in child_env
        resolved = asyncio.run(_resolve_voice_secret_env(job))
        assert resolved["VAPI_API_KEY"] == private_key
        assert resolved["VAPI_PUBLIC_API_KEY"] == public_key
        assert resolved["VAPI_PUBLIC_API_KEY"] != private_key
        assert resolved["VAPI_PUBLIC_API_KEY"] != worker_decoy

    def test_vapi_websocket_cloud_refuses_authenticated_agent_without_saved_public_key(
        self, organization, workspace, monkeypatch
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        monkeypatch.setenv("VAPI_PUBLIC_API_KEY", "worker-env-decoy-key")
        agent, version, creds = self._create_vapi_web_agent(
            organization,
            workspace,
            api_key="vapi-private-key-0002",
            api_secret="",
            config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
        )
        job, _mode = self._build_web_job(organization, workspace, agent, version)

        refs = {r["key"]: r for r in job["metadata"]["secret_env"]}
        assert refs["VAPI_PUBLIC_API_KEY"]["credential_id"] == str(creds.id)

        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(_resolve_voice_secret_env(job))
        assert exc_info.value.type == "vapi_public_control_key_required"
        assert exc_info.value.non_retryable is True

    def test_vapi_voice_cloud_refuses_stale_payload_omitting_public_key_ref(
        self, organization, workspace
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        _agent, _version, creds = self._create_vapi_web_agent(
            organization,
            workspace,
            api_key="vapi-private-key-0003",
            api_secret="vapi-public-key-0003",
            config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
        )
        stale_job = {
            "mode": "voice_webrtc",
            "metadata": {
                "organization_id": str(organization.id),
                "secret_env": [
                    {
                        "key": "VAPI_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": str(creds.id),
                        "field": "api_key",
                    }
                ],
            },
        }
        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(_resolve_voice_secret_env(stale_job))
        assert exc_info.value.type == "vapi_public_control_key_required"
        assert exc_info.value.non_retryable is True

    def test_vapi_websocket_unauthenticated_agent_does_not_require_public_key_on_cloud(
        self, organization, workspace
    ):
        import asyncio

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        agent, version, _creds = self._create_vapi_web_agent(
            organization,
            workspace,
            api_key="vapi-private-key-0004",
            api_secret="",
            config_json={"monitorPlan": {"controlAuthenticationEnabled": False}},
        )
        job, _mode = self._build_web_job(organization, workspace, agent, version)
        refs = {r["key"]: r for r in job["metadata"]["secret_env"]}
        assert "VAPI_PUBLIC_API_KEY" not in refs

        resolved = asyncio.run(_resolve_voice_secret_env(job))
        assert resolved["VAPI_API_KEY"] == "vapi-private-key-0004"
        assert "VAPI_PUBLIC_API_KEY" not in resolved

    def test_vapi_websocket_public_key_ref_never_resolves_private_api_key(
        self, organization, workspace
    ):
        import asyncio

        from temporalio.exceptions import ApplicationError

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        _agent, _version, creds = self._create_vapi_web_agent(
            organization,
            workspace,
            api_key="vapi-private-key-secret",
            api_secret="vapi-public-key-safe",
            config_json={"monitorPlan": {"controlAuthenticationEnabled": True}},
        )
        tampered_job = {
            "mode": "voice_webrtc",
            "metadata": {
                "organization_id": str(organization.id),
                "secret_env": [
                    {
                        "key": "VAPI_PUBLIC_API_KEY",
                        "manager": "provider_credentials",
                        "credential_id": str(creds.id),
                        "field": "api_key",
                    }
                ],
            },
        }
        with pytest.raises(ApplicationError) as exc_info:
            asyncio.run(_resolve_voice_secret_env(tampered_job))
        assert exc_info.value.type == "provider_credentials_missing"
        assert exc_info.value.non_retryable is True

    def test_vapi_websocket_save_via_api_scrubs_plaintext_and_resolves_on_cloud(
        self, auth_client, organization, workspace
    ):
        import asyncio

        from rest_framework import status

        from simulate.temporal.activities.hosted_runner import (
            _resolve_voice_secret_env,
        )

        private_key = "vapi-private-key-e2e"
        rotated_public_key = "vapi-public-key-rotated-e2e"
        agent, version, creds = self._create_vapi_web_agent(
            organization,
            workspace,
            api_key=private_key,
            api_secret="",
            config_json={"public_api_key": "legacy-plaintext-public-key"},
        )

        response = auth_client.patch(
            f"/simulate/api/agent-definition-operations/{agent.pk}/",
            {
                "api_key": private_key,
                "assistant_id": "asst_web_123",
                "vapi_public_key": rotated_public_key,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.content.decode()
        assert rotated_public_key not in body
        assert private_key not in body
        assert "legacy-plaintext-public-key" not in body
        assert response.json()["has_vapi_public_key"] is True

        creds.refresh_from_db()
        assert creds.api_secret.startswith("enc::")
        assert "public_api_key" not in creds.config_json
        assert creds.config_json["monitorPlan"]["controlAuthenticationEnabled"] is True

        job, mode = self._build_web_job(organization, workspace, agent, version)
        assert mode == "voice_webrtc"
        assert job["voice"]["agent_definition"]["transport"]["kind"] == "vapi_websocket"
        resolved = asyncio.run(_resolve_voice_secret_env(job))
        assert resolved["VAPI_API_KEY"] == private_key
        assert resolved["VAPI_PUBLIC_API_KEY"] == rotated_public_key
