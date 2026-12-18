"""Regression tests for ported Simulate and RL provider gaps."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, mock_open, patch
from uuid import uuid4

import pytest

from agentic_eval.core.llm.platform_model import (
    PLATFORM_MODELS,
    PlatformFeature,
    call_platform_model,
)
from ee.voice.services import background_sound_selector
from model_hub.utils.model_endpoints import ModelConfigurationRefused
from simulate.models.test_execution import CallExecution
from simulate.serializers.requests.call_execution import CallExecutionFilterSerializer
from simulate.serializers.requests.scenarios import ScenarioFilterSerializer
from simulate.serializers.test_execution import (
    ExecutionDetailQuerySerializer,
    TestExecutionListQuerySerializer,
)
from simulate.services import chat_initial_message, sim_collector_emit
from simulate.services.alk_simulate_ingestion import (
    _RESERVED_CALL_METADATA_KEYS,
    ALKSimulateIngestionError,
    _validate_call_metadata_row_id,
)
from simulate.services.chat_service_manager import ChatServiceManager
from simulate.services.harness_versioning.backfill import _unchanged
from simulate.services.prompt_based_agent_adapter import PromptBasedAgentAdapter
from simulate.services.run_results_v3_expressions import LABEL_SPACE_CLASS
from simulate.temporal.utils.rehost_admission import (
    RecordingRehostRefused,
    require_recording_rehost_admission,
)
from simulate.temporal.workflows.rerun_coordinator_workflow import RERUN_STOPPED
from simulate.utils.ended_reason import (
    CALL_METADATA_SECRET_KEYS,
    ENDED_REASON_SOURCE_KEY,
    SHARED_LINK_ENDED,
    EndedReasonSource,
    call_metadata_for_answer,
    ended_reason_for_shared_link,
    set_ended_reason,
    stored_ended_reason_source,
)
from tfc.utils.pagination import PageSizeTooLarge


@pytest.mark.unit
class TestPlatformModelRouting:
    def test_background_sound_selector_routes_through_platform_model(self):
        source = Path(background_sound_selector.__file__).read_text()
        assert "vertex_ai" not in source
        assert "gemini-3.5-flash-lite" not in source

        catalogue_json = (
            '[{"id": "BG_01", "file_name": "bg_01.wav", "path": "bg/bg_01.wav", '
            '"title": "Gentle Park", "intensity": "quiet", '
            '"environment": "outdoors", "description": "Park sounds", '
            '"url": "https://example.test/bg_01.wav"}]'
        )
        with (
            patch("builtins.open", mock_open(read_data=catalogue_json)),
            patch.object(
                background_sound_selector,
                "call_platform_model",
                return_value="BG_01",
            ) as mock_call,
        ):
            result = background_sound_selector.select_background_sound(
                "quiet park outdoors"
            )
            mock_call.assert_called_once()
            feature, messages = mock_call.call_args.args
            assert feature is PlatformFeature.VOICE_BACKGROUND_CHOICE
            assert isinstance(messages, list) and len(messages) == 2
            assert result["id"] == "BG_01"

    def test_chat_initial_message_routes_through_platform_model(self):
        source = Path(chat_initial_message.__file__).read_text()
        assert "CHAT_SIM_MODEL_CONFIG" not in source

        with patch.object(
            chat_initial_message,
            "call_platform_model",
            return_value='"Hello there!"',
        ) as mock_call:
            text = chat_initial_message._generate_chat_initial_message(
                persona={"name": "Alex", "description": "Helpful customer"},
                situation="Ask about billing",
                agent_name="SupportBot",
                initial_message_hint="",
            )
            mock_call.assert_called_once()
            feature, _messages = mock_call.call_args.args
            assert feature is PlatformFeature.CHAT_SIMULATOR_FIRST_MESSAGE
            assert text == "Hello there!"

    def test_call_platform_model_rejects_non_feature(self):
        with pytest.raises(ModelConfigurationRefused):
            call_platform_model("not-a-feature", [])  # type: ignore[arg-type]

    def test_call_platform_model_uses_llm_fallback_on_dev(self):
        config, temperature = PLATFORM_MODELS[PlatformFeature.VOICE_BACKGROUND_CHOICE]
        with patch("agentic_eval.core.llm.platform_model.LLM") as mock_llm_cls:
            mock_llm = MagicMock()
            del mock_llm._call_llm_through_gateway
            mock_llm.call_llm.return_value = "office"
            mock_llm_cls.return_value = mock_llm

            out = call_platform_model(
                PlatformFeature.VOICE_BACKGROUND_CHOICE,
                [{"role": "user", "content": "hi"}],
            )
            assert out == "office"
            mock_llm_cls.assert_called_once_with(
                provider=config.provider,
                model_name=config.model_name,
                temperature=temperature,
                api_key=None,
            )
            mock_llm.call_llm.assert_called_once_with(
                [{"role": "user", "content": "hi"}], config.provider
            )


@pytest.mark.unit
class TestEndedReasonAndMetadataScrubbing:
    def test_call_metadata_for_answer_scrubs_secrets_and_source_recursively(self):
        raw = {
            "ended_reason_source": "fixed:abc",
            "user_api_key": "secret-1",
            "customer_livekit_api_secret": "secret-2",
            "nested": {
                "api_key": "secret-3",
                "safe_field": "kept",
            },
            "items": [{"client_api_key": "secret-4", "ok": True}],
            "recording_offset_ms": 250,
        }
        cleaned = call_metadata_for_answer(raw)
        assert ENDED_REASON_SOURCE_KEY not in cleaned
        for key in CALL_METADATA_SECRET_KEYS:
            assert key not in cleaned
        assert cleaned["nested"] == {"safe_field": "kept"}
        assert cleaned["items"] == [{"ok": True}]
        assert cleaned["recording_offset_ms"] == 250

    def test_ended_reason_for_shared_link_hides_provider_errors(self):
        call = SimpleNamespace(ended_reason=None, call_metadata={})
        reason = "upstream 500 stacktrace"
        set_ended_reason(call, reason, EndedReasonSource.PROVIDER_ERROR)
        assert (
            stored_ended_reason_source(call.call_metadata, reason)
            == EndedReasonSource.PROVIDER_ERROR
        )
        assert ended_reason_for_shared_link(call) == SHARED_LINK_ENDED

        fixed_call = SimpleNamespace(ended_reason=None, call_metadata={})
        set_ended_reason(fixed_call, RERUN_STOPPED, EndedReasonSource.FIXED)
        assert ended_reason_for_shared_link(fixed_call) == RERUN_STOPPED

    def test_reset_metadata_keys_clears_ended_reason_source(self):
        assert ENDED_REASON_SOURCE_KEY in CallExecution.RESET_METADATA_KEYS
        assert ENDED_REASON_SOURCE_KEY in _RESERVED_CALL_METADATA_KEYS


@pytest.mark.unit
class TestValidationAndAdapterHardening:
    def test_page_size_serializers_reject_over_ceiling(self):
        for serializer_cls in (
            CallExecutionFilterSerializer,
            ScenarioFilterSerializer,
            TestExecutionListQuerySerializer,
            ExecutionDetailQuerySerializer,
        ):
            serializer = serializer_cls(data={"limit": 100_000})
            with pytest.raises(PageSizeTooLarge):
                serializer.is_valid(raise_exception=True)

    def test_prompt_adapter_keeps_backslashes_literal(self):
        adapter = PromptBasedAgentAdapter.__new__(PromptBasedAgentAdapter)
        adapter.variable_values = {"path": r"C:\new\test\1\g<0>"}
        out = adapter._inject_variables_in_string("Use {{ path }} here")
        assert out == r"Use C:\new\test\1\g<0> here"

    def test_alk_validate_call_metadata_row_id_rejects_malformed_uuid(self):
        call = SimpleNamespace(
            row_id=uuid4(),
            scenario=SimpleNamespace(dataset_id=None),
            test_execution=SimpleNamespace(
                run_test=SimpleNamespace(organization_id=uuid4())
            ),
        )
        with pytest.raises(ALKSimulateIngestionError):
            _validate_call_metadata_row_id(
                call,  # type: ignore[arg-type]
                {"call_metadata": {"row_id": "not-a-uuid"}},
            )

    def test_rehost_admission_noop_in_oss_and_refuses_missing_tenant_in_cloud(self):
        with patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=True):
            require_recording_rehost_admission(None)

        with patch("ee.usage.deployment.DeploymentMode.is_oss", return_value=False):
            with pytest.raises(RecordingRehostRefused) as exc_info:
                require_recording_rehost_admission(None)
            assert exc_info.value.error_code == "BUDGET_CHECK_UNAVAILABLE"

    def test_chat_service_manager_rejects_persist_outcome_on_non_futureagi(self):
        manager = ChatServiceManager.__new__(ChatServiceManager)
        manager.provider = "vapi"  # type: ignore[assignment]
        manager.organization_id = None
        manager.workspace_id = None
        manager.engine = MagicMock()
        with pytest.raises(ValueError, match="cannot commit a local outcome"):
            manager.send_message(
                "sess-1",
                [],
                persist_outcome=lambda _res: None,
            )

    def test_sim_collector_emit_supports_grant_header_and_preserves_resource_attrs(
        self, monkeypatch
    ):
        captured: dict = {}

        class _FakeExporter:
            def __init__(self, protocol, *, endpoint, insecure, headers):
                captured["protocol"] = protocol
                captured["headers"] = headers

            def export(self, spans):
                from opentelemetry.sdk.trace.export import SpanExportResult

                captured["resource"] = spans[0].resource
                return SpanExportResult.SUCCESS

            def shutdown(self):
                captured["shutdown"] = True

        monkeypatch.setattr(sim_collector_emit, "span_exporter", _FakeExporter)
        count = sim_collector_emit.export_sim_spans(
            [
                {
                    "name": "turn",
                    "trace_id": "0" * 31 + "1",
                    "span_id": "0" * 15 + "1",
                    "parent_span_id": None,
                    "start_time_ns": 1,
                    "end_time_ns": 2,
                    "attributes": {},
                    "status": "OK",
                }
            ],  # type: ignore[list-item]
            project_name="proj",
            project_type="simulation",
            grant="grant-token-123",
            resource_attributes={"custom.attr": "preserved"},
        )
        assert count == 1
        assert captured["protocol"] == "grpc"
        assert dict(captured["headers"]) == {"x-fa-grant": "grant-token-123"}
        assert captured["resource"].attributes["custom.attr"] == "preserved"

    def test_label_space_class_matches_unicode_spaces(self):
        pat = re.compile(f"^{LABEL_SPACE_CLASS}*yes{LABEL_SPACE_CLASS}*$")
        assert pat.match("\u2003yes\u3000")
        assert not pat.match("no")

    def test_harness_versioning_backfill_unchanged_requires_both_pins(self):
        job = SimpleNamespace(environment_version_id=uuid4(), suite_version_id=None)
        assert _unchanged(MagicMock(), job, "rev-1") is False

    def test_agent_fix_github_refuses_when_platform_app_refused(self):
        from simulate.services import agent_fix_github
        from simulate.services.hosted_harness import HostedHarnessError

        candidate = SimpleNamespace(
            fix_run=SimpleNamespace(
                id=uuid4(),
                organization_id=uuid4(),
                workspace_id=uuid4(),
                base_agent_version_id=uuid4(),
                source_run=None,
                request={},
            ),
            pull_request_url="",
            patch_object_key="",
            attempt=1,
        )
        with (
            patch.object(agent_fix_github, "is_recheck", return_value=False),
            patch.object(agent_fix_github, "is_verify_change", return_value=False),
            patch.object(agent_fix_github, "require_shippable"),
            patch.object(
                agent_fix_github,
                "github_ship_source",
                return_value=("inst-1", "org/repo", "main", "a" * 40),
            ),
            patch.object(
                agent_fix_github, "platform_github_app_refused", return_value=True
            ),
        ):
            with pytest.raises(HostedHarnessError) as exc_info:
                agent_fix_github.open_pull_request(
                    candidate,  # type: ignore[arg-type]
                    user=SimpleNamespace(id=uuid4()),
                )
            assert exc_info.value.code == "fix_github_not_connected"

    def test_no_syntax_errors_in_rehost_admission(self):
        tree = ast.parse(
            Path("simulate/temporal/utils/rehost_admission.py").read_text()
        )
        assert tree is not None
