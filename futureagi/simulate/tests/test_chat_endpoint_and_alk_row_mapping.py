"""Regression tests for HTTP chat endpoint connections and ALK template row attribution."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.serializers.harness_job import (
    HarnessAgentSerializer,
    HarnessJobCreateSerializer,
    missing_provider_credentials,
)
from simulate.services.agent_versions import connected_payload
from simulate.services.alk_simulate_ingestion import (
    ALKSimulateIngestionError,
    _reconcile_template_row_attribution,
)
from simulate.services.harness_releases import (
    check_agent_connection,
    connected_agent_connection,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_runner import _build_target, _chat_target_credentials


class TestHttpChatEndpointConnections:
    def test_harness_agent_serializer_accepts_http_and_chat_endpoint(self):
        for connector in ("http", "chat_endpoint"):
            ser = HarnessAgentSerializer(
                data={
                    "connector": connector,
                    "mode": "connect_only",
                    "config": {"url": "https://agent.acme.test/v1/chat/completions"},
                }
            )
            assert ser.is_valid(), ser.errors
            for mode in ("connect_only", None):
                job_ser = HarnessJobCreateSerializer(
                    data={
                        "agent": {
                            "connector": connector,
                            **({"mode": mode} if mode is not None else {}),
                            "config": {
                                "url": "https://agent.acme.test/v1/chat/completions"
                            },
                        },
                        "artifacts": {"level": "full"},
                        "scenario_count": 1,
                        "metadata": {"name": "HTTP Chat · Retail"},
                    },
                    context={"composition": True},
                )
                assert job_ser.is_valid(), job_ser.errors
            assert (
                missing_provider_credentials(
                    {
                        "connector": connector,
                        "config": {
                            "url": "https://agent.acme.test/v1/chat/completions"
                        },
                    }
                )
                == []
            )

    def test_connected_payload_builds_http_chat_config(self):
        payload = connected_payload(
            "http",
            target="https://agent.acme.test/v1/chat/completions",
            inbound=True,
            speaks_first=None,
            prompt="Be helpful.",
        )
        assert payload["connector"] == "http"
        assert payload["config"]["url"] == "https://agent.acme.test/v1/chat/completions"
        assert payload["config"]["target_system_prompt"] == "Be helpful."
        assert "call_direction" not in payload

    def test_connected_agent_connection_accepts_others_text_endpoint(self):
        org = SimpleNamespace(id="org-1")
        definition = SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            model="gpt-4o-mini",
            description="Helpful banking assistant",
            assistant_id="",
        )
        version = SimpleNamespace(id="ver-1", agent_definition=definition)
        with (
            patch(
                "simulate.services.harness_agent_versions._version_values",
                return_value={"ALK_RUNNER_TARGET_API_KEY": "sk-test-token"},
            ),
            patch(
                "simulate.services.harness_agent_versions._own_provider_row",
                return_value=None,
            ),
        ):
            agent, secrets = connected_agent_connection(org, version)

        assert agent["connector"] == "http"
        assert agent["mode"] == "connect_only"
        assert agent["config"]["url"] == "https://agent.acme.test/v1/chat/completions"
        assert agent["config"]["model"] == "gpt-4o-mini"
        assert secrets == {"ALK_RUNNER_TARGET_API_KEY": "sk-test-token"}

        # check_agent_connection accepts matching URL and refuses mismatched URL.
        check_agent_connection(version, agent)
        with pytest.raises(HostedHarnessError) as bad:
            check_agent_connection(
                version,
                {
                    "connector": "http",
                    "config": {"url": "https://other.acme.test/chat"},
                },
            )
        assert bad.value.code == "agent_connection_mismatch"

    def test_chat_target_credentials_and_build_target_support_http_endpoint_only_for_others_text(
        self,
    ):
        cred = SimpleNamespace(id="cred-1", provider="others", api_key="sk-chat-123")
        chat_def = SimpleNamespace(
            provider="others",
            agent_type="text",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            latest_version=SimpleNamespace(credentials=cred),
            credentials_legacy=None,
        )
        target = _build_target(chat_def, run_id="run-1")
        assert target["adapter"] == "http"
        assert target["config"]["url"] == "https://agent.acme.test/v1/chat/completions"
        assert target["secret_refs"]["api_key"]["credential_id"] == "cred-1"

        # Voice provider row must never be returned as an http chat target.
        voice_def = SimpleNamespace(
            provider="livekit",
            agent_type="text",
            websocket_url="https://livekit.acme.test",
            latest_version=SimpleNamespace(
                credentials=SimpleNamespace(
                    id="cred-voice", provider="livekit", api_key="lk-secret"
                )
            ),
            credentials_legacy=None,
        )
        assert _chat_target_credentials(voice_def) is None


class TestAlkTemplateRowAttribution:
    def _make_template_call(self, *, origin="template"):
        return SimpleNamespace(
            test_execution=SimpleNamespace(execution_metadata={}),
            scenario=SimpleNamespace(metadata={"origin": origin}),
            call_metadata={
                "external_runner": "alk",
                "row_data": {
                    "persona": {
                        "name": "Marie Dubois",
                        "gender": "female",
                        "age": "32-40",
                    },
                    "situation": "Dispute charge on CARD118",
                    "ideal_outcome": "Passes when agent verifies Marie and CARD118",
                    "outcome": "Passes when agent verifies Marie and CARD118",
                },
            },
        )

    def test_refuses_sdk_result_without_identity_on_template_run_test(self):
        call = self._make_template_call(origin="template")
        with pytest.raises(ALKSimulateIngestionError) as exc_info:
            _reconcile_template_row_attribution(
                call,
                {"status": "completed", "call_metadata": {}},
                sdk_caller=True,
            )
        assert "provision" in str(exc_info.value).lower()
        assert "template scenario rows" in str(exc_info.value).lower()

    def test_replaces_unrelated_template_persona_and_ideal_outcome_when_submitted(self):
        call = self._make_template_call(origin="template")
        _reconcile_template_row_attribution(
            call,
            {
                "status": "completed",
                "persona": {"name": "Zoltan Verifier", "gender": "male"},
                "scenario": "Hotel refund has not arrived",
                "ideal_outcome": "Agent confirms hotel refund timeline for Zoltan",
            },
            sdk_caller=True,
        )
        meta = call.call_metadata
        assert meta["persona_attribution"] == "mapped"
        assert meta["persona_name"] == "Zoltan Verifier"
        assert meta["row_data"]["persona"]["name"] == "Zoltan Verifier"
        assert meta["row_data"]["situation"] == "Hotel refund has not arrived"
        assert (
            meta["row_data"]["ideal_outcome"]
            == "Agent confirms hotel refund timeline for Zoltan"
        )
        assert "Marie Dubois" not in str(meta["row_data"])
        assert "CARD118" not in str(meta["row_data"])
        assert meta["template_row_data_replaced"]["persona"]["name"] == "Marie Dubois"

    def test_allow_positional_mapping_clears_wrong_outcome_and_marks_unknown(self):
        call = self._make_template_call(origin="template")
        _reconcile_template_row_attribution(
            call,
            {"status": "completed", "allow_positional_mapping": True},
            sdk_caller=True,
        )
        meta = call.call_metadata
        assert meta["persona_attribution"] == "unknown"
        assert meta["persona_name"] == "Unknown persona"
        assert meta["row_data"] == {"persona": "Unknown persona"}
        assert "ideal_outcome" not in meta["row_data"]

    def test_alk_provisioned_run_test_passes_unchanged(self):
        call = self._make_template_call(origin="alk_sdk_ingestion")
        _reconcile_template_row_attribution(
            call,
            {"status": "completed", "call_metadata": {}},
            sdk_caller=True,
        )
        assert call.call_metadata["row_data"]["persona"]["name"] == "Marie Dubois"


def test_call_read_serializers_expose_persona_attribution():
    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from simulate.services.run_results_v3 import CALL_ROW_METADATA_KEYS
    from simulate.views.run_results_v3 import RunCallSerializer

    assert "persona_attribution" in CALL_ROW_METADATA_KEYS
    assert "persona_attribution" in RunCallSerializer().fields

    call_mapped = SimpleNamespace(call_metadata={"persona_attribution": "mapped"})
    call_unknown = SimpleNamespace(call_metadata={"persona_attribution": "unknown"})
    call_empty = SimpleNamespace(call_metadata={})
    ser = CallExecutionDetailSerializer()
    assert ser.get_persona_attribution(call_mapped) == "mapped"
    assert ser.get_persona_attribution(call_unknown) == "unknown"
    assert ser.get_persona_attribution(call_empty) is None


@pytest.mark.django_db
class TestHttpChatEndpointReadyWorldIntegration:
    def _create_chat_endpoint_agent(
        self, organization, workspace, *, api_key="sk-orm-chat-key"
    ):
        from simulate.models import AgentDefinition, AgentVersion
        from simulate.models.agent_definition import ProviderCredentials

        definition = AgentDefinition.no_workspace_objects.create(
            agent_name="HTTP Support Chat",
            agent_type="text",
            provider="others",
            assistant_id="",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            model="openai/gpt-4o-mini",
            description="Help customers politely.",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        version = AgentVersion.no_workspace_objects.create(
            agent_definition=definition,
            version_number=1,
            version_name="v1",
            organization=organization,
            workspace=workspace,
            description="Help customers politely.",
            commit_message="initial",
            configuration_snapshot={},
        )
        cred = None
        if api_key:
            # Matches voice_binding_writer._unbound_plan: unstamped provider_type="vapi" row.
            cred = ProviderCredentials.objects.create(
                agent_version=version,
                provider_type="vapi",
                api_key=api_key,
            )
        return definition, version, cred

    def test_orm_unstamped_vapi_row_works_while_real_voice_row_is_refused(
        self, organization, workspace
    ):
        from simulate.models import AgentDefinition, AgentVersion
        from simulate.models.agent_definition import ProviderCredentials
        from simulate.services.voice_binding import MARKER

        definition, version, cred = self._create_chat_endpoint_agent(
            organization, workspace, api_key="sk-orm-chat-secret"
        )
        target_cred = _chat_target_credentials(definition)
        assert target_cred is not None
        assert target_cred.id == cred.id
        assert target_cred.api_key == "sk-orm-chat-secret"

        target = _build_target(definition, run_id="run-orm-1")
        assert target["adapter"] == "http"
        assert target["secret_refs"]["api_key"]["credential_id"] == str(cred.id)

        conn, secrets = connected_agent_connection(organization, version)
        assert conn == {
            "connector": "http",
            "mode": "connect_only",
            "config": {
                "url": "https://agent.acme.test/v1/chat/completions",
                "model": "openai/gpt-4o-mini",
                "target_system_prompt": "Help customers politely.",
            },
        }
        assert secrets == {"ALK_RUNNER_TARGET_API_KEY": "sk-orm-chat-secret"}

        # A stamped voice-bound Vapi row must NEVER be exposed as a chat endpoint credential.
        voice_def = AgentDefinition.no_workspace_objects.create(
            agent_name="Voice Bound Agent",
            agent_type="text",
            provider="others",
            websocket_url="https://agent.acme.test/v1/chat/completions",
            inbound=True,
            organization=organization,
            workspace=workspace,
        )
        voice_version = AgentVersion.no_workspace_objects.create(
            agent_definition=voice_def,
            version_number=1,
            organization=organization,
            workspace=workspace,
            description="",
            commit_message="",
            configuration_snapshot={MARKER: {"provider": "vapi"}},
        )
        ProviderCredentials.objects.create(
            agent_version=voice_version,
            provider_type="vapi",
            assistant_id="asst_123",
            api_key="sk-real-vapi-secret",
        )
        assert _chat_target_credentials(voice_def).api_key == ""
        _, no_secrets = connected_agent_connection(organization, voice_version)
        assert no_secrets == {}

    def test_http_chat_binding_profile_fit_and_adapt_conversation_only(
        self, organization, workspace, tmp_path, monkeypatch
    ):
        import hashlib
        import json

        from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease
        from simulate.services import harness_fit, harness_releases
        from simulate.services.hosted_harness import canonical_digest

        _, version, _ = self._create_chat_endpoint_agent(
            organization, workspace, api_key="sk-orm-chat-secret"
        )
        read = harness_fit.agent_of(version)
        assert read["tools"] == []
        assert read["platform_actions"] == []
        assert read["instructions"] == "Help customers politely."
        config = {
            "url": "https://agent.acme.test/v1/chat/completions",
            "model": "openai/gpt-4o-mini",
            "target_system_prompt": "Help customers politely.",
        }
        assert read["digest"] == harness_releases.http_chat_digest(config)

        resolved = harness_releases.resolve_adaptation_agent(organization, version)
        assert resolved.agent["connector"] == "http"

        assert ("http", "connect_only") in harness_releases.COMPOSABLE
        assert ("chat_endpoint", "connect_only") in harness_releases.COMPOSABLE
        assert harness_releases.MODALITY["http"] == "text"
        assert harness_releases.MODALITY["chat_endpoint"] == "text"

        env_digest = "sha256:" + "a" * 64
        suite_digest = "sha256:" + "b" * 64
        env = HarnessEnvironmentRelease.no_workspace_objects.create(
            organization=organization,
            digest=env_digest,
            name="retail",
            object_key="harness-releases/test/env-http-chat.tar.gz",
            manifest={"digest": env_digest, "name": "retail"},
            tools=[{"name": "lookup_order", "description": "Look up order"}],
            policy={"rules": []},
        )
        suite = HarnessSuiteRelease.no_workspace_objects.create(
            organization=organization,
            digest=suite_digest,
            name="retail_base",
            environment=env,
            object_key="harness-releases/test/suite-http-chat.tar.gz",
            manifest={
                "digest": suite_digest,
                "name": "retail_base",
                "scenarios": [{"key": "case_1", "path": "scenarios/case_1"}],
            },
            personas=[
                {
                    "scenario_key": "case_1",
                    "scenario_name": "Use case of case_1",
                    "name": "Gareth",
                    "situation": "Wants case_1",
                    "outcome": "Done",
                }
            ],
        )
        import gzip
        import io
        import tarfile

        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            body = json.dumps({"name": "case_1", "tests": "tests case_1"}).encode()
            info = tarfile.TarInfo("scenarios/case_1/scenario.json")
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
        stored = {
            "harness-releases/test/suite-http-chat.tar.gz": gzip.compress(
                raw.getvalue(), mtime=0
            )
        }
        monkeypatch.setattr(harness_releases, "_download", stored.__getitem__)
        monkeypatch.setattr(harness_releases, "_upload", stored.__setitem__)
        monkeypatch.setattr(
            harness_fit,
            "_solution_tools",
            lambda *_args, **_kwargs: [("case_1", "Case 1", [])],
        )
        fit = harness_fit.release_fit(suite, version)
        assert fit["agent_tools"] == []
        assert fit["unmeasured"] == []
        assert fit["requires_mapping_review"] is False
        assert fit["total"] == 1

        binding_doc = harness_releases.canonical_agent_binding(
            version, "http", config, env_digest
        )
        assert binding_doc["agent"]["provider_target_id"] == config["url"]
        assert binding_doc["agent"][
            "provider_digest"
        ] == harness_releases.http_chat_digest(config)

        conv_binding = {**binding_doc, "mode": "conversation_only"}
        del conv_binding["digest"]
        conv_binding = {**conv_binding, "digest": canonical_digest(conv_binding)}

        checked = harness_releases._checked_binding(
            conv_binding,
            agent=harness_releases.agent_reference(version, "http", config),
            target_id=config["url"],
            environment_digest=env_digest,
            suite_digest=suite_digest,
            proof=None,
            scenario_keys={"case_1"},
        )
        assert checked["mode"] == "conversation_only"

        # Adapt completion composes http conversation_only bindings when verified record matches.
        output_dir = tmp_path / "adaptation"
        output_dir.mkdir()
        (output_dir / "result.json").write_text(
            json.dumps(
                {
                    "schema_version": harness_releases.ADAPTATION_RESULT_SCHEMA,
                    "status": "completed",
                    "suite": {"digest": suite_digest, "derived": False},
                }
            )
        )
        (output_dir / "binding.json").write_text(json.dumps(conv_binding))
        from datetime import timedelta

        from django.utils import timezone

        from simulate.models import HostedHarnessJob

        job = HostedHarnessJob.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            run_id=harness_releases.uuid.uuid4(),
            seed=0,
            scenario_count=1,
            artifact_level="summary",
            max_artifact_bytes=1024,
            deadline_at=timezone.now() + timedelta(hours=1),
            idempotency_key=f"http-chat-adapt-{hashlib.sha256(b'1').hexdigest()[:12]}",
            payload={
                "agent": {
                    "connector": "http",
                    "mode": "connect_only",
                    "config": config,
                },
                "metadata": {
                    "name": "HTTP Chat · Retail",
                    "adaptation": {
                        "suite": {"digest": suite_digest},
                        "agent_version_id": str(version.id),
                        "mode": "run",
                    },
                },
            },
        )
        verified = {
            "schema_version": harness_releases.ADAPTATION_VERIFIED_SCHEMA,
            "binding": {"digest": conv_binding["digest"], "mode": "conversation_only"},
            "binding_proof": None,
        }
        res, failure = harness_releases._adapt(job, output_dir, verified)
        assert failure is None
        assert res["mode"] == "conversation_only"
        assert res["composition_id"]
