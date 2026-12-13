"""Regression tests for HTTP chat endpoint connections and ALK template row attribution."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.serializers.harness_job import HarnessAgentSerializer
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


def test_chat_sink_lone_scenario_name_still_refused_on_template_run_test():
    """Real chat sink emits call_metadata.scenario_name without persona/outcome; must still refuse with 400."""
    call = SimpleNamespace(
        row_id="row-template-1",
        test_execution=SimpleNamespace(execution_metadata={}),
        scenario=SimpleNamespace(metadata={"origin": "template"}),
        call_metadata={
            "external_runner": "alk",
            "row_id": "row-template-1",
            "row_data": {
                "persona": {"name": "Marie Dubois"},
                "situation": "Dispute charge on CARD118",
                "ideal_outcome": "Passes when agent verifies Marie and CARD118",
                "outcome": "Passes when agent verifies Marie and CARD118",
            },
        },
    )
    with pytest.raises(ALKSimulateIngestionError):
        _reconcile_template_row_attribution(
            call,
            {
                "status": "completed",
                "call_metadata": {"scenario_name": "R37 Banking"},
            },
            sdk_caller=True,
        )


def test_reconciled_call_detaches_template_row_id_and_blocks_serializer_leak():
    """Reconciled mapped/unknown calls detach row_id and never leak template cells on read paths."""
    from simulate.serializers.test_execution import CallExecutionDetailSerializer
    from simulate.services.run_results_v3 import _shared_columns

    call = SimpleNamespace(
        row_id="row-template-99",
        scenario=SimpleNamespace(name="R37 Banking", metadata={"origin": "template"}),
        test_execution=SimpleNamespace(execution_metadata={}),
        call_metadata={
            "external_runner": "alk",
            "row_id": "row-template-99",
            "row_data": {
                "persona": {"name": "Marie Dubois"},
                "situation": "Dispute charge on CARD118",
                "ideal_outcome": "Passes when agent verifies Marie and CARD118",
                "outcome": "Passes when agent verifies Marie and CARD118",
            },
        },
    )
    _reconcile_template_row_attribution(
        call,
        {
            "status": "completed",
            "persona": {"name": "Zoltan Verifier"},
            "scenario": "Hotel refund has not arrived",
            "ideal_outcome": "Agent confirms hotel refund timeline",
        },
        sdk_caller=True,
    )
    assert call.row_id is None
    assert "row_id" not in call.call_metadata
    assert call.call_metadata["template_row_id_replaced"] == "row-template-99"

    leaked_sources = SimpleNamespace(
        metadata=call.call_metadata,
        row_data=call.call_metadata["row_data"],
        row_dimensions={
            "outcome": "Marie CARD118 outcome",
            "situation": "Marie situation",
        },
        scenario_dimensions={
            "outcome": "Marie CARD118 outcome",
            "situation": "Marie situation",
        },
        scenario_metadata={},
    )
    shared = _shared_columns(call, leaked_sources)
    assert shared["ideal_outcome"] == "Agent confirms hotel refund timeline"
    assert "CARD118" not in str(shared)
    assert "Marie" not in str(shared)

    ser = CallExecutionDetailSerializer()
    call.row_id = "row-template-99"
    cols = ser.get_scenario_columns(call)
    assert cols["ideal_outcome"] == "Agent confirms hotel refund timeline"
    assert "Marie" not in str(cols)
    assert "CARD118" not in str(cols)
