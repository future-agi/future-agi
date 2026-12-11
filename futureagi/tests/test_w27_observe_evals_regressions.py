"""Regression tests for Round-2 P0/P1 Observe, SDK, Evals, and Prompt-AI fixes.

Covers:
1. [P0] SDK evaluation `use_working_copy` / `resolved_version` signature drift
   between `evaluations.engine.runner.run_eval` and `create_eval_instance`.
2. [P1] Observe Spans sub-tab 500 (`SpanListQueryBuilderV2._latest_state_packed_columns`
   returning None and `_latest_state_source_sql` GROUP BY / empty packed handling).
3. [P1] Alert creation / preview-graph 500 (`MonitorMetricTypeChoices.DERIVED_METRIC`
   missing while serializer/utils reference it).
4. [P1] LLM-judge / Playground evals unable to use OpenRouter BYOK key stored in
   AI Gateway (`_get_api_key` returning a tuple + `provider_keys` gateway fallback).
5. [P1] Generate with AI / Improve Prompt backend agent calling gateway with
   empty model on Standalone when `BEDROCK_SONNET_ARN` is unset.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from django.test import override_settings
from rest_framework import serializers

# ---------------------------------------------------------------------------
# 1. [P0] SDK evaluation: run_eval -> create_eval_instance(use_working_copy)
# ---------------------------------------------------------------------------


class TestSdkEvalUseWorkingCopyDrift:
    def _make_is_json_template(self):
        return SimpleNamespace(
            id=uuid.uuid4(),
            pk=uuid.uuid4(),
            name="is_json",
            eval_type="function",
            owner="system",
            organization=None,
            workspace=None,
            criteria="",
            choices=[],
            choice_scores=None,
            pass_threshold=0.5,
            multi_choice=False,
            config={
                "eval_type_id": "IsJson",
                "function_eval": True,
                "required_keys": ["text"],
                "output": "Pass/Fail",
            },
        )

    @override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=0)
    @pytest.mark.parametrize("use_working_copy", [False, True])
    def test_run_eval_executes_is_json_through_create_eval_instance(
        self, use_working_copy
    ):
        from evaluations.engine.runner import EvalRequest, run_eval

        template = self._make_is_json_template()
        req_valid = EvalRequest(
            eval_template=template,
            inputs={"text": '{"a": 1}'},
            use_working_copy=use_working_copy,
        )
        res_valid = run_eval(req_valid)
        assert not res_valid.failure
        assert res_valid.value == "Passed"

        req_invalid = EvalRequest(
            eval_template=template,
            inputs={"text": "not json"},
            use_working_copy=use_working_copy,
        )
        res_invalid = run_eval(req_invalid)
        assert res_invalid.value == "Failed"

    @override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=1)
    def test_run_eval_accepts_resolved_version_kwarg_when_version_switch_on(self):
        from evaluations.engine import instance as instance_module
        from evaluations.engine.runner import EvalRequest, run_eval

        template = self._make_is_json_template()
        with patch.object(instance_module, "resolve_version", return_value=None):
            res = run_eval(
                EvalRequest(
                    eval_template=template,
                    inputs={"text": '{"ok": true}'},
                    use_working_copy=False,
                )
            )
        assert not res.failure
        assert res.value == "Passed"

    def test_create_eval_instance_rejects_working_copy_with_version_number(self):
        from evaluations.engine.instance import create_eval_instance

        template = self._make_is_json_template()
        with pytest.raises(
            ValueError, match="Cannot specify version_number when use_working_copy=True"
        ):
            create_eval_instance(
                eval_class=MagicMock(),
                eval_template=template,
                version_number=2,
                use_working_copy=True,
            )

    @override_settings(EVAL_BUILD_FROM_VERSION_ENABLED=0)
    def test_sdk_run_eval_helper_executes_without_use_working_copy_typeerror(self):
        from sdk.utils import evaluations as sdk_evals

        template = self._make_is_json_template()
        org = SimpleNamespace(id=uuid.uuid4())
        user = SimpleNamespace(id=uuid.uuid4(), organization=org)
        workspace = SimpleNamespace(id=uuid.uuid4())
        with (
            patch(
                "accounts.models.organization.Organization.objects.filter"
            ) as org_filter,
            patch(
                "model_hub.services.ground_truth_service.GroundTruthService.inject_context",
                return_value=None,
            ),
            patch.object(
                sdk_evals,
                "_log_and_deduct_cost_for_standalone_eval",
                return_value=None,
            ),
        ):
            org_filter.return_value.first.return_value = None
            res = sdk_evals._run_eval(
                eval_template=template,
                inputs={"text": '{"sdk": 1}'},
                model=None,
                user=user,
                workspace=workspace,
                eval_config={},
            )
        assert res is not None
        assert res["value"] == "Passed"


# ---------------------------------------------------------------------------
# 2. [P1] Observe Spans sub-tab 500 (_latest_state_packed_columns / source_sql)
# ---------------------------------------------------------------------------


class TestObserveSpansLatestStateQueryBuilder:
    def _make_builder(self):
        from tracer.services.clickhouse.v2.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )

        return SpanListQueryBuilderV2(
            project_id=str(uuid.uuid4()),
            start_date="2026-12-04 00:00:00",
            end_date="2026-12-11 00:00:00",
            page_size=25,
            eval_config_ids=[],
            annotation_label_ids=[],
        )

    @override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=False)
    def test_latest_state_packed_columns_never_returns_none_for_default_no_filter(self):
        from tracer.services.clickhouse.v2.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )

        packed = SpanListQueryBuilderV2._latest_state_packed_columns("")
        assert isinstance(packed, tuple)
        assert len(packed) > 0
        assert "is_deleted" in packed
        assert "start_time" in packed

    @override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=True)
    def test_latest_state_packed_columns_includes_named_trajectory_pointers(self):
        from tracer.services.clickhouse.v2.query_builders.span_list import (
            SpanListQueryBuilderV2,
        )

        packed = SpanListQueryBuilderV2._latest_state_packed_columns(
            "payload_encoding, input_item_hashes"
        )
        assert isinstance(packed, tuple)
        assert {"payload_encoding", "input_item_hashes"} <= set(packed)

    @override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=False)
    def test_build_filter_seed_page_with_no_filters_succeeds(self):
        builder = self._make_builder()
        sql, params = builder.build_filter_seed_page(
            slice_start=datetime(2026, 12, 4, 0, 0, 0),
            slice_end=datetime(2026, 12, 11, 0, 0, 0),
            limit=25,
        )
        assert "argMax(tuple(" in sql
        assert "_physical_winner.1 AS" in sql
        assert "filter_slice_start_us" in params

    @override_settings(FI_TRAJECTORY_STORE_READ_ENABLED=False)
    def test_latest_state_source_sql_logical_span_key_uses_logical_group_by(self):
        builder = self._make_builder()
        sql = builder._latest_state_source_sql(
            "sampled_spans",
            scope_sql="project_id = %(project_id)s",
            consumer_sql="status, name",
            logical_span_key=True,
        )
        assert "GROUP BY project_id, trace_id, id" in sql
        assert "observation_type" in sql
        assert "service_name" in sql

    def test_latest_state_source_sql_handles_none_or_empty_packed_columns(self):
        builder = self._make_builder()
        with patch.object(builder, "_latest_state_packed_columns", return_value=None):
            sql = builder._latest_state_source_sql(
                "empty_packed",
                scope_sql="project_id = %(project_id)s",
                consumer_sql="",
            )
        assert "argMax(tuple()" not in sql
        assert "FROM spans" in sql
        assert "AS empty_packed" in sql


# ---------------------------------------------------------------------------
# 3. [P1] Creating an alert 500 (MonitorMetricTypeChoices.DERIVED_METRIC)
# ---------------------------------------------------------------------------


class TestAlertMonitorDerivedMetricChoice:
    def test_monitor_metric_type_choices_defines_derived_metric(self):
        from tracer.models.monitor import MonitorMetricTypeChoices

        assert MonitorMetricTypeChoices.DERIVED_METRIC == "derived_metric"
        assert MonitorMetricTypeChoices.DERIVED_METRIC.value == "derived_metric"
        assert ("derived_metric", "Derived metric") in MonitorMetricTypeChoices.choices

    @pytest.mark.parametrize(
        "metric_type",
        [
            "llm_response_time",
            "span_response_time",
            "count_of_errors",
            "token_usage",
            "daily_tokens_spent",
            "monthly_tokens_spent",
            "daily_cost",
            "service_provider_error_rates",
            "llm_api_failure_rates",
        ],
    )
    def test_validate_metric_type_succeeds_for_system_metrics(self, metric_type):
        from tracer.serializers.monitor import UserAlertMonitorSerializer

        serializer = UserAlertMonitorSerializer()
        result = serializer._validate_metric_type(
            {
                "metric_type": metric_type,
                "metric": None,
                "project": SimpleNamespace(id=uuid.uuid4()),
                "threshold_type": "static",
                "threshold_operator": "greater_than",
                "alert_when": "point",
            }
        )
        assert result is False

    def test_validate_metric_type_rejects_confident_alert_for_non_derived_metric(self):
        from tracer.serializers.monitor import UserAlertMonitorSerializer

        serializer = UserAlertMonitorSerializer()
        with pytest.raises(serializers.ValidationError) as exc_info:
            serializer._validate_metric_type(
                {
                    "metric_type": "llm_response_time",
                    "metric": None,
                    "project": SimpleNamespace(id=uuid.uuid4()),
                    "threshold_type": "static",
                    "threshold_operator": "greater_than",
                    "alert_when": "confident",
                }
            )
        assert "alert_when" in exc_info.value.detail

    def test_validate_metric_type_rejects_non_uuid_for_derived_metric(self):
        from tracer.models.monitor import MonitorMetricTypeChoices
        from tracer.serializers.monitor import UserAlertMonitorSerializer

        serializer = UserAlertMonitorSerializer()
        with pytest.raises(serializers.ValidationError) as exc_info:
            serializer._validate_metric_type(
                {
                    "metric_type": MonitorMetricTypeChoices.DERIVED_METRIC.value,
                    "metric": "not-a-uuid",
                    "project": SimpleNamespace(id=uuid.uuid4()),
                    "threshold_type": "static",
                    "threshold_operator": "greater_than",
                    "alert_when": "point",
                }
            )
        assert "metric" in exc_info.value.detail

    def test_metric_options_excludes_derived_metric_from_system_options(self):
        from tracer.models.monitor import MonitorMetricTypeChoices

        system_values = [
            value
            for value, _ in MonitorMetricTypeChoices.choices
            if value
            not in (
                MonitorMetricTypeChoices.EVALUATION_METRICS.value,
                MonitorMetricTypeChoices.ANNOTATION_SCORE.value,
                MonitorMetricTypeChoices.DERIVED_METRIC.value,
            )
        ]
        assert "llm_response_time" in system_values
        assert "derived_metric" not in system_values


# ---------------------------------------------------------------------------
# 4. [P1] OpenRouter BYOK key in AI Gateway for LLM-judge / Playground Evals
# ---------------------------------------------------------------------------


class TestEvalOpenRouterGatewayByokKey:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for var in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
            monkeypatch.delenv(var, raising=False)

    def test_get_api_key_returns_scalar_openrouter_key_from_gateway_byok(self):
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            CustomAIModel,
            LiteLLMModelManager,
        )
        from evaluations.engine.instance import _get_api_key

        fake_gateway_key = "or-gw-test-token-placeholder"
        with (
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
                side_effect=CustomAIModel.DoesNotExist,
            ),
            patch.object(
                LiteLLMModelManager, "_add_custom_models", return_value=None
            ),
            patch.object(
                LiteLLMModelManager,
                "_add_gateway_discovered_models",
                return_value=None,
            ),
            patch.object(
                LiteLLMModelManager, "_find_api_key_entry", return_value=None
            ),
            patch(
                "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
                return_value=(fake_gateway_key, None),
            ),
        ):
            resolved = _get_api_key(
                "openrouter/openai/gpt-4o-mini",
                organization_id="org-gw-1",
                workspace_id="ws-gw-1",
                allow_managed=True,
            )
        assert isinstance(resolved, str)
        assert resolved == fake_gateway_key

    def test_create_eval_instance_builds_custom_prompt_evaluator_with_gateway_openrouter_key(
        self,
    ):
        from agentic_eval.core.llm import llm as llm_module
        from agentic_eval.core_evals.fi_evals.llm.custom_prompt_evaluator.evaluator import (
            CustomPromptEvaluator,
        )
        from agentic_eval.core_evals.run_prompt.litellm_models import (
            CustomAIModel,
            LiteLLMModelManager,
        )
        from evaluations.engine.instance import create_eval_instance

        fake_gateway_key = "or-gw-eval-playground-placeholder"
        template = SimpleNamespace(
            id=uuid.uuid4(),
            pk=uuid.uuid4(),
            name="tone",
            eval_type="llm",
            owner="system",
            organization=None,
            workspace=None,
            criteria="Rate the tone of {{output}}.",
            choices=[],
            choice_scores=None,
            pass_threshold=0.5,
            multi_choice=False,
            config={
                "eval_type_id": "CustomPromptEvaluator",
                "rule_prompt": "Rate the tone of {{output}}.",
                "output": "Pass/Fail",
                "model": "turing_large",
                "provider": "turing",
                "required_keys": ["output"],
            },
        )
        with (
            patch(
                "accounts.models.organization.Organization.objects.filter"
            ) as org_filter,
            patch(
                "agentic_eval.core_evals.run_prompt.litellm_models.CustomAIModel.objects.get",
                side_effect=CustomAIModel.DoesNotExist,
            ),
            patch.object(
                LiteLLMModelManager, "_add_custom_models", return_value=None
            ),
            patch.object(
                LiteLLMModelManager,
                "_add_gateway_discovered_models",
                return_value=None,
            ),
            patch.object(
                LiteLLMModelManager, "_find_api_key_entry", return_value=None
            ),
            patch(
                "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
                return_value=(fake_gateway_key, None),
            ),
            patch.object(llm_module, "OpenAI") as sync_openai,
            patch.object(llm_module, "AsyncOpenAI") as async_openai,
        ):
            org_filter.return_value.first.return_value = None
            evaluator, _ = create_eval_instance(
                eval_class=CustomPromptEvaluator,
                eval_template=template,
                config={},
                model="openrouter/openai/gpt-4o-mini",
                model_override="openrouter/openai/gpt-4o-mini",
                organization_id="org-gw-1",
                workspace_id="ws-gw-1",
            )

        assert isinstance(evaluator, CustomPromptEvaluator)
        assert evaluator.provider == "openrouter"
        assert evaluator.api_key == fake_gateway_key
        sync_openai.assert_called_once_with(
            base_url="https://openrouter.ai/api/v1", api_key=fake_gateway_key
        )
        async_openai.assert_called_once_with(
            base_url="https://openrouter.ai/api/v1", api_key=fake_gateway_key
        )

    def test_provider_keys_required_provider_key_falls_back_to_gateway_byok(self):
        from agentic_eval.core.llm.provider_keys import (
            ProviderKeyMissingError,
            required_provider_key,
        )

        fake_gateway_key = "or-gw-direct-provider-key-placeholder"
        with patch(
            "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
            return_value=(fake_gateway_key, None),
        ) as mock_lookup:
            resolved = required_provider_key(
                "openrouter",
                None,
                "OPENROUTER_API_KEY",
                organization_id="org-gw-2",
                workspace_id="ws-gw-2",
            )
        assert resolved == fake_gateway_key
        mock_lookup.assert_called_once_with(
            "org-gw-2", "openrouter", workspace_id="ws-gw-2"
        )

        with (
            patch(
                "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
                return_value=(None, None),
            ),
            pytest.raises(ProviderKeyMissingError) as exc_info,
        ):
            required_provider_key(
                "openrouter",
                None,
                "OPENROUTER_API_KEY",
                organization_id="org-gw-2",
            )
        assert exc_info.value.provider == "openrouter"
        assert fake_gateway_key not in str(exc_info.value)


# ---------------------------------------------------------------------------
# 5. [P1] Generate / Improve Prompt backend standalone model resolution
# ---------------------------------------------------------------------------


class TestPromptGenerateStandaloneModelResolution:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for var in (
            "BEDROCK_SONNET_ARN",
            "PROMPT_GENERATE_MODEL",
            "PROMPT_GENERATE_PROVIDER",
            "OPENROUTER_API_KEY",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
        ):
            monkeypatch.delenv(var, raising=False)

    def test_resolves_gateway_openrouter_byok_when_bedrock_arn_is_empty(self):
        from ee.agenthub.prompt_generate_agent.model_resolver import (
            resolve_prompt_generate_llm_config,
        )

        fake_key = "or-gw-prompt-gen-placeholder"
        with (
            patch("model_hub.models.api_key.ApiKey.objects.filter") as mock_filter,
            patch(
                "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
                side_effect=lambda org, prov, workspace_id=None: (
                    (fake_key, None) if prov == "openrouter" else (None, None)
                ),
            ),
        ):
            mock_filter.return_value.filter.return_value.order_by.return_value = []
            mock_filter.return_value.order_by.return_value = []
            resolved = resolve_prompt_generate_llm_config(
                default_model_name="",
                organization_id="org-standalone",
                workspace_id="ws-standalone",
            )

        assert resolved.provider == "openrouter"
        assert resolved.model_name == "openrouter/openai/gpt-4o-mini"
        assert resolved.api_key == fake_key
        assert resolved.source == "org_byok_fallback"

    def test_preserves_bedrock_arn_when_configured(self):
        from ee.agenthub.prompt_generate_agent.model_resolver import (
            resolve_prompt_generate_llm_config,
        )

        arn = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.anthropic.claude-sonnet-4-5"
        resolved = resolve_prompt_generate_llm_config(
            default_model_name=arn,
            default_provider="aws_bedrock_anthropic",
        )
        assert resolved.provider == "aws_bedrock_anthropic"
        assert resolved.model_name == arn
        assert resolved.source == "bedrock_default"

    def test_falls_back_to_env_provider_key_on_standalone(self, monkeypatch):
        from ee.agenthub.prompt_generate_agent.model_resolver import (
            resolve_prompt_generate_llm_config,
        )

        monkeypatch.setenv("OPENAI_API_KEY", "oa-env-prompt-gen-placeholder")
        resolved = resolve_prompt_generate_llm_config(default_model_name="")
        assert resolved.provider == "openai"
        assert resolved.model_name == "gpt-4o-mini"
        assert resolved.api_key == "oa-env-prompt-gen-placeholder"
        assert resolved.source == "env_fallback"

    def test_raises_actionable_error_instead_of_empty_model_when_unconfigured(self):
        from ee.agenthub.prompt_generate_agent.model_resolver import (
            MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE,
            PromptGenerateCredentialsError,
            resolve_prompt_generate_llm_config,
        )

        with pytest.raises(PromptGenerateCredentialsError) as exc_info:
            resolve_prompt_generate_llm_config(default_model_name="")
        assert str(exc_info.value) == MISSING_PROMPT_GENERATE_CREDENTIALS_MESSAGE
        assert "AI Gateway > Providers" in str(exc_info.value)

    def test_prompt_generator_builds_non_empty_model_with_gateway_openrouter_key(self):
        from agentic_eval.core.llm import llm as llm_module
        from ee.agenthub.prompt_generate_agent.prompt_generate import PromptGenerator

        fake_key = "or-gw-prompt-gen-instance-placeholder"
        with (
            patch(
                "ee.agenthub.prompt_generate_agent.model_resolver._lookup_org_byok_key",
                side_effect=lambda prov, organization_id=None, workspace_id=None: (
                    fake_key if prov == "openrouter" else None
                ),
            ),
            patch.object(llm_module, "OpenAI") as sync_openai,
            patch.object(llm_module, "AsyncOpenAI") as async_openai,
        ):
            gen = PromptGenerator(
                organization_id="org-standalone",
                workspace_id="ws-standalone",
            )

        assert gen.llm is not None
        assert gen.llm.provider == "openrouter"
        assert gen.llm.model_name == "openrouter/openai/gpt-4o-mini"
        assert gen.llm.api_key == fake_key
        sync_openai.assert_called_once_with(
            base_url="https://openrouter.ai/api/v1", api_key=fake_key
        )
        async_openai.assert_called_once_with(
            base_url="https://openrouter.ai/api/v1", api_key=fake_key
        )
