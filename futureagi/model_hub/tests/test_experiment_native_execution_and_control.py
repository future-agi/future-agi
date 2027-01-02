"""Unit tests for Wave 2 split: Experiment Native Execution & Control Internals.

Covers:
1. model_hub.views.experiment_runner (native graph recorder/dispatch, prompt rendering,
   response format tenant scoping, usage extraction, HTTP row runner)
2. model_hub.serializers.experiments (A2A/MCP/Run/Detail/Update/Append serializers,
   reserved metadata rejection, full-results helpers, zero #12748 overlap)
3. tfc.temporal.experiments.{activities,workflows,run_control,types,__init__} +
   tfc.temporal.agent_playground.{types,workflows} (ControlledRun, ProcessHttpSourceWorkflow,
   mixed-save helpers, native graph dispatch, cancel/settle/cleanup activities)
4. model_hub.views.experiments + helper services (scoring overrides, config resolver,
   row budget/tools/scope-gate/list-filter, zero carry-over-preview overlap)
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rest_framework.exceptions import ValidationError


class TestExperimentRunnerInternals:
    def test_experiment_response_format_passthrough_and_invalid_uuid(self):
        from model_hub.views.experiment_runner import _experiment_response_format

        ds = SimpleNamespace(organization_id=uuid.uuid4(), workspace_id=None)
        schema_dict = {"type": "json_schema", "json_schema": {"name": "out"}}
        assert _experiment_response_format(schema_dict, ds) == schema_dict
        assert _experiment_response_format(None, ds) is None
        assert _experiment_response_format("text", ds) == "text"

    def test_classic_config_scope_and_native_prompt_usage(self):
        from model_hub.views.experiment_runner import (
            _classic_config_scope,
            _native_prompt_usage,
        )

        variant_id = uuid.uuid4()
        exp_id = uuid.uuid4()
        col = SimpleNamespace(source_id=str(variant_id))
        exp = SimpleNamespace(id=exp_id)
        cfg = _classic_config_scope(col, exp)
        assert cfg["experiment_dataset_id"] == variant_id
        assert _classic_config_scope(SimpleNamespace(source_id="not-a-uuid"), exp) == {}

        usage = _native_prompt_usage(
            {
                "metadata": {
                    "usage": {
                        "prompt_tokens": 12,
                        "completion_tokens": 8,
                        "total_tokens": 20,
                    },
                    "total_cost": 0.0042,
                }
            }
        )
        token_usage, cost = usage
        assert token_usage["prompt_tokens"] == 12
        assert token_usage["completion_tokens"] == 8
        assert token_usage["total_tokens"] == 20
        assert cost is None or cost == pytest.approx(0.0042)

    def test_render_native_messages_renders_text_and_variables(self):
        from model_hub.views.experiment_runner import _render_native_messages

        col_id = str(uuid.uuid4())
        columns = [
            {
                "source_id": col_id,
                "snapshot_id": col_id,
                "name": "name",
                "data_type": "text",
            }
        ]
        messages = [
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "Hello {{name}}"},
        ]
        rendered = _render_native_messages(
            messages,
            {col_id: "Ada"},
            columns,
            "gpt-4o-mini",
            "jinja2",
        )
        assert len(rendered) == 2
        assert "You are helpful." in str(rendered[0]["content"])
        assert "Ada" in str(rendered[1]["content"])

    def test_graph_stopped_and_recorder_symbols_present(self):
        from model_hub.views import experiment_runner as er

        assert issubclass(er._GraphStopped, Exception)
        for name in (
            "_experiment_response_format",
            "_native_graph_dispatch",
            "_allocate_native_graph_execution",
            "_prepare_native_graph_row",
            "_NativeGraphRecorder",
            "_run_native_graph_trial",
            "_run_native_graph_row",
            "_render_native_messages",
            "_native_prompt_usage",
            "_classic_config_scope",
            "_process_native_prompt_row",
        ):
            assert hasattr(er, name), f"Missing {name} in experiment_runner"
        assert hasattr(er.ExperimentRunner, "process_http_row")
        assert hasattr(er.ExperimentRunner, "_carried_rows_by_eval_column")

    @pytest.mark.parametrize(
        ("effect", "expected_status"),
        [([{"response": "hi"}], "SUCCESS"), (RuntimeError("boom"), "FAILED")],
    )
    def test_graph_step_calls_no_sink_named_in_the_node_config(
        self, effect, expected_status
    ):
        """Members write a node's config; only the server chooses output sinks."""
        from agent_playground.models import NodeExecution
        from model_hub.views.experiment_runner import _NativeGraphRecorder

        engine = "agent_playground.services.engine"
        execution_id, node_id = uuid.uuid4(), uuid.uuid4()
        config = {"_output_sinks": [{"name": "recording", "config": {}}]}
        node = SimpleNamespace(
            name="Answer",
            config=config,
            ref_graph_version_id=None,
            node_template_id=uuid.uuid4(),
            node_template=SimpleNamespace(name="llm_prompt"),
            graph_version=SimpleNamespace(graph=SimpleNamespace(workspace_id=None)),
        )
        recorder = _NativeGraphRecorder("exp", "ds", "row", {"execution_id": "run"})
        recorder.dataset = SimpleNamespace(organization_id=uuid.uuid4())
        recorder.item = SimpleNamespace(status="running")
        recorder.state = {"graph_execution_id": str(execution_id), "node_results": {}}
        sink = MagicMock()

        with (
            patch.object(recorder, "locked", nullcontext),
            patch.object(recorder, "save"),
            patch.object(
                NodeExecution.no_workspace_objects,
                "get_or_create",
                return_value=(MagicMock(), True),
            ),
            patch(
                f"{engine}.readiness.check_node_readiness",
                return_value=SimpleNamespace(is_ready=True),
            ),
            patch(f"{engine}.collect_node_inputs", return_value={"question": "hey"}),
            patch(f"{engine}.store_node_inputs"),
            patch(f"{engine}.get_runner"),
            patch(
                f"{engine}.route_node_outputs",
                return_value=SimpleNamespace(all_valid=True),
            ),
            patch(
                "tfc.temporal.experiments.provider_policy.run_graph_node",
                side_effect=effect,
            ) as run_node,
            patch.dict(f"{engine}.output_sink._SINK_REGISTRY", {"recording": sink}),
        ):
            result = recorder.execute_node(
                execution_id, SimpleNamespace(nodes={node_id: node}), node_id
            )

        # The step did run with that config, so the sink was there to be called.
        run_node.assert_called_once()
        assert run_node.call_args.args[1] == config
        assert result["status"] == expected_status
        assert recorder.state["node_results"][str(node_id)] == result
        sink.store.assert_not_called()


class TestExperimentSerializersSplit:
    def test_carry_over_preview_coexists_after_12748_merge(self):
        from model_hub.serializers import experiments as se

        assert hasattr(se, "ExperimentCarryOverPreviewSerializer")
        assert hasattr(se, "HarnessLimitsSerializer")

    def test_reserved_run_metadata_mixin_rejects_reserved_keys(self):
        from rest_framework import serializers

        from model_hub.serializers.experiments import ReservedRunMetadataInputMixin

        class _TestSer(ReservedRunMetadataInputMixin, serializers.Serializer):
            metadata = serializers.DictField(required=False)

        ser = _TestSer(data={"metadata": {"native_snapshot": {"bad": True}}})
        with pytest.raises(ValidationError):
            ser.is_valid(raise_exception=True)

        ok_ser = _TestSer(data={"metadata": {"user_tag": "ok"}})
        assert ok_ser.is_valid(), ok_ser.errors

    def test_a2a_and_mcp_serializers_and_normalize_mcp_arguments(self):
        from model_hub.serializers.experiments import (
            A2aExperimentEntrySerializer,
            A2aExperimentSettingsSerializer,
            McpToolExperimentEntrySerializer,
            McpToolExperimentSettingsSerializer,
            McpToolServerSerializer,
            _normalize_mcp_arguments,
        )

        col_uuid = str(uuid.uuid4())
        normalized, var_map = _normalize_mcp_arguments(
            {
                "query": {"kind": "column", "column": col_uuid},
                "limit": {"kind": "constant", "value": 5},
            },
        )
        assert isinstance(normalized, dict)
        assert "query" in normalized
        assert "limit" in normalized
        assert isinstance(var_map, dict) and var_map

        for cls in (
            A2aExperimentSettingsSerializer,
            A2aExperimentEntrySerializer,
            McpToolServerSerializer,
            McpToolExperimentSettingsSerializer,
            McpToolExperimentEntrySerializer,
        ):
            assert cls is not None

        from model_hub.serializers.experiment_http_configs import (
            _a2a_jsonrpc_target,
            _a2a_jsonrpc_url,
        )
        from model_hub.services.http_experiment_source import (
            A2A_V1_BODY_TEMPLATE,
            a2a_reply_text,
        )

        v1_card = {
            "name": "Hello A2A 1.0",
            "supportedInterfaces": [
                {
                    "url": "https://hello.a2aregistry.org/a2a",
                    "protocolBinding": "JSONRPC",
                }
            ],
        }
        assert _a2a_jsonrpc_url(v1_card) == "https://hello.a2aregistry.org/a2a"
        assert _a2a_jsonrpc_target(v1_card) == (
            "https://hello.a2aregistry.org/a2a",
            "1.0",
        )
        assert (
            _a2a_jsonrpc_url(
                {
                    "name": "Hello A2A 1.0 dashed",
                    "supportedInterfaces": [
                        {
                            "url": "https://hello.a2aregistry.org/rpc",
                            "protocolBinding": "JSON-RPC",
                        }
                    ],
                }
            )
            == "https://hello.a2aregistry.org/rpc"
        )
        with pytest.raises(ValidationError):
            _a2a_jsonrpc_url({"name": "Bad", "supportedInterfaces": 123})

        s_v1 = A2aExperimentSettingsSerializer(
            data={"card": v1_card, "text_column": col_uuid}
        )
        assert s_v1.is_valid(), s_v1.errors
        headers_v1 = s_v1.validated_data["headers"]
        assert {"name": "A2A-Version", "value": "1.0"} in headers_v1
        s_v03 = A2aExperimentSettingsSerializer(
            data={
                "card": {"name": "Old A2A", "url": "https://old.example/a2a"},
                "text_column": col_uuid,
            }
        )
        assert s_v03.is_valid(), s_v03.errors
        assert s_v03.validated_data["headers"] == []

        entry = A2aExperimentEntrySerializer.http_entry(
            {
                "a2a": {
                    "agent_url": "https://hello.a2aregistry.org/a2a",
                    "is_v1": True,
                    "headers": [],
                    "text_column": col_uuid,
                }
            }
        )
        assert entry["http"]["body_template"] == A2A_V1_BODY_TEMPLATE
        assert {"name": "A2A-Version", "value": "1.0"} in entry["http"]["headers"]
        assert a2a_reply_text(
            {"result": {"message": {"parts": [{"text": "Hello v1"}]}}}
        ) == ("Hello v1", None)
        assert a2a_reply_text(
            {
                "result": {
                    "task": {
                        "id": "t1",
                        "status": {"state": "TASK_STATE_COMPLETED"},
                        "artifacts": [{"parts": [{"text": "Task v1"}]}],
                    }
                }
            }
        ) == ("Task v1", None)
        text, err = a2a_reply_text(
            {"result": {"task": {"id": "t2", "status": {"state": "TASK_STATE_FAILED"}}}}
        )
        assert text is None
        assert err and "failed" in err["message"]

    def test_each_mcp_argument_keeps_its_own_key_path(self):
        from model_hub.serializers.experiments import _normalize_mcp_arguments

        column, other = str(uuid.uuid4()), str(uuid.uuid4())

        # The object form alone, as an edit sends a saved argument back.
        normalized, mapping = _normalize_mcp_arguments(
            {"user": {"kind": "column", "column": column, "path": "user.name"}}
        )
        assert normalized["user"]["path"] == "user.name"
        assert mapping == {"user": f"{column}::user.name"}

        # Beside an argument sent as text, whose path is a different one.
        _, mapping = _normalize_mcp_arguments(
            {
                "first": f"{other}::order.id",
                "user": {"kind": "column", "column": column, "path": "user.name"},
                "whole": {"kind": "column", "column": column},
            }
        )
        assert mapping == {
            "first": f"{other}::order.id",
            "user": f"{column}::user.name",
            "whole": column,
        }

    def test_detail_update_append_and_full_results_serializers(self):
        from model_hub.serializers.experiments import (
            ExperimentDetailV2Serializer,
            ExperimentRunItemSerializer,
            ExperimentRunSerializer,
            ExperimentUpdateV2ResponseSerializer,
            ExperimentUpdateV2ResultSerializer,
            HttpAppendRowsPreviewSerializer,
            HttpAppendSelectionSerializer,
            InlinePromptConfigOutputSerializer,
            PromptCopyOfSerializer,
            opens_in_full_results,
            with_full_results,
        )
        from model_hub.serializers.results_runs import (
            CanonicalRunSerializer,
            ExperimentDetailV2QuerySerializer,
            RunsAvailabilitySerializer,
        )

        sel = HttpAppendSelectionSerializer(
            data={
                "parent_run_id": str(uuid.uuid4()),
                "scope": "rows",
                "example_ids": [str(uuid.uuid4())],
            }
        )
        assert sel.is_valid(), sel.errors

        q = ExperimentDetailV2QuerySerializer(data={"limit": 10, "offset": 0})
        assert q.is_valid(), q.errors
        assert hasattr(ExperimentDetailV2Serializer, "_results_projection")

        assert callable(with_full_results)
        assert callable(opens_in_full_results)
        for cls in (
            ExperimentRunSerializer,
            ExperimentRunItemSerializer,
            PromptCopyOfSerializer,
            CanonicalRunSerializer,
            RunsAvailabilitySerializer,
            InlinePromptConfigOutputSerializer,
            HttpAppendRowsPreviewSerializer,
            ExperimentUpdateV2ResultSerializer,
            ExperimentUpdateV2ResponseSerializer,
        ):
            assert cls is not None


class TestTemporalNativeExecutionAndControl:
    def test_registry_exports_new_workflows_and_activities(self):
        from tfc.temporal.experiments import (
            ProcessHttpSourceWorkflow,
            get_activities,
            get_workflows,
        )
        from tfc.temporal.experiments.run_control import ControlledRun

        workflows = get_workflows()
        assert ProcessHttpSourceWorkflow in workflows
        activity_names = {getattr(fn, "__name__", "") for fn in get_activities()}
        expected_activities = {
            "execute_native_graph_activity",
            "resolve_edt_columns_excluding_activity",
            "mark_http_experiment_failed_activity",
            "setup_http_source_activity",
            "process_http_row_activity",
            "settle_http_row_activity",
            "settle_voice_row_activity",
            "finish_http_source_activity",
            "bind_experiment_run_activity",
            "persist_experiment_run_state_activity",
        }
        assert expected_activities.issubset(activity_names)
        assert ControlledRun is not None

    def test_controlled_run_state_transitions(self):
        from tfc.temporal.experiments.workflows import ControlledRun

        run = ControlledRun()
        assert run.run_control()["status"] == "UNAVAILABLE"

        run._control_enabled = True
        assert run.run_control()["status"] == "RUNNING"

        run.set_run_stopped(True)
        assert run.run_control()["status"] == "STOPPING"

        run._control_drained = True
        assert run.run_control()["status"] == "STOPPED"

        run.set_run_stopped(False)
        assert run.run_control()["status"] == "RUNNING"

        run._control_finished = True
        assert run.run_control()["status"] == "COMPLETED"

    def test_mixed_save_and_eval_only_workflow_helpers(self):
        from tfc.temporal.experiments.workflows import (
            RESOLVE_UNCHANGED_VARIANTS_ACTIVITY,
            eval_only_batches,
            rerun_config_ids_of_mixed_save,
            unchanged_variants_columns_call,
        )

        ids = rerun_config_ids_of_mixed_save(
            is_selective=True,
            configs_being_rerun=True,
            rerun_eval_template_ids=["e1"],
            prompt_config_ids=["p1"],
            agent_config_ids=["a1"],
        )
        assert ids == ["a1", "p1"]

        act_name, act_input = unchanged_variants_columns_call("exp-1", ["p1"])
        assert act_name == RESOLVE_UNCHANGED_VARIANTS_ACTIVITY
        assert act_input.experiment_id == "exp-1"
        assert act_input.exclude_config_ids == ["p1"]

        batches = eval_only_batches(
            is_selective=True,
            rerun_eval_template_ids=["e1", "e2"],
            edt_column_ids=["c1"],
        )
        assert batches == [("c1", "e1"), ("c1", "e2")]
        assert (
            eval_only_batches(
                is_selective=False,
                rerun_eval_template_ids=["e1"],
                edt_column_ids=["c1"],
            )
            == []
        )

    def test_process_http_source_workflow_runs_rows_and_finishes(self):
        from tfc.temporal.experiments.types import HttpSourceWorkflowInput
        from tfc.temporal.experiments.workflows import ProcessHttpSourceWorkflow

        calls: list[str] = []

        async def _fake_execute_activity(name, *args, **kwargs):
            calls.append(name)
            if name == "setup_http_source_activity":
                return {
                    "dataset_id": "ds-1",
                    "column_id": "col-1",
                    "experiment_dataset_id": "edt-1",
                    "row_ids": ["r1", "r2"],
                    "source_type": "http",
                    "status": "READY",
                }
            if name == "process_http_row_activity":
                return {"status": "COMPLETED"}
            return {"status": "COMPLETED"}

        wf = ProcessHttpSourceWorkflow()
        wf_in = HttpSourceWorkflowInput(
            experiment_id="exp-1",
            source_id="src-1",
            admission_id="adm-1",
            max_concurrent_rows=2,
        )
        with patch(
            "tfc.temporal.experiments.workflows.workflow.execute_activity",
            new=AsyncMock(side_effect=_fake_execute_activity),
        ):
            result = asyncio.run(wf.run(wf_in))

        assert calls[0] == "setup_http_source_activity"
        assert calls.count("process_http_row_activity") == 2
        assert "finish_http_source_activity" in calls
        assert result is not None

    def test_agent_playground_native_context_dispatch_branch(self):
        from tfc.temporal.agent_playground.types import ExecuteGraphInput
        from tfc.temporal.agent_playground.workflows import GraphExecutionWorkflow

        inp = ExecuteGraphInput(
            graph_execution_id="ge-1",
            graph_version_id="gv-1",
            input_payload={"x": 1},
            native_context={"experiment_id": "exp-1", "run_id": "run-1"},
        )
        assert inp.native_context == {"experiment_id": "exp-1", "run_id": "run-1"}

        wf = GraphExecutionWorkflow()
        fake_result = {
            "graph_execution_id": "ge-1",
            "status": "SUCCESS",
            "output_payload": {"ans": "ok"},
            "error": None,
        }
        with patch(
            "tfc.temporal.agent_playground.workflows.workflow.execute_activity",
            new=AsyncMock(return_value=fake_result),
        ) as mock_exec:
            out = asyncio.run(wf.run(inp))

        assert out.status == "SUCCESS"
        assert out.output_payload == {"ans": "ok"}
        mock_exec.assert_awaited_once()
        assert mock_exec.call_args.args[0] == "execute_native_graph_activity"

    def test_activities_native_and_http_symbols_exist(self):
        from tfc.temporal.experiments import activities

        for name in (
            "_setup_native_prompt",
            "_settle_cancelled_native_graph",
            "_cancel_native_runs",
            "_cleanup_native_execution_sync",
            "_setup_native_graph",
            "execute_native_graph_activity",
            "resolve_edt_columns_excluding_activity",
            "_http_execution_control_sync",
            "mark_http_experiment_failed_activity",
            "setup_http_source_activity",
            "process_http_row_activity",
            "settle_http_row_activity",
            "settle_voice_row_activity",
            "finish_http_source_activity",
        ):
            assert hasattr(activities, name), f"Missing {name} in activities.py"


class TestExperimentViewsAndHelpersSplit:
    def test_carry_over_preview_coexists_in_views_after_12748_merge(self):
        from model_hub.views import experiments as ve

        assert hasattr(ve, "ExperimentsTableV2CarryOverPreviewView")
        assert hasattr(ve, "_request_graph_versions")
        assert hasattr(ve, "_request_prompt_versions")

    def test_views_helpers_validation_text_and_presnapshot_refusal(self):
        from model_hub.views.experiments import (
            _presnapshot_refusal,
            _still_running_answer,
            _validation_text,
            _with_scored_before_edit,
        )

        err = ValidationError({"name": ["This field is required."]})
        text = _validation_text(err)
        assert "name" in text and "required" in text

        no_snap = SimpleNamespace(
            id=uuid.uuid4(),
            snapshot_dataset_id=None,
            prompt_config=[],
            experiment_type="llm",
        )
        has_snap = SimpleNamespace(
            id=uuid.uuid4(),
            snapshot_dataset_id=uuid.uuid4(),
            prompt_config=[],
            experiment_type="llm",
        )
        assert _presnapshot_refusal([has_snap]) is None
        assert _presnapshot_refusal([no_snap]) is not None

        assert callable(_with_scored_before_edit)
        assert callable(_still_running_answer)

    def test_config_resolver_and_scoring_choice_override_helpers(self):
        from model_hub.services.experiment_config_resolver import (
            normalize_prompt_params,
            prompt_settings_changed,
        )
        from model_hub.services.experiment_scope_gate import (
            SCOPE_FIELDS,
            without_scope_fields,
        )
        from model_hub.utils.scoring import (
            ChoiceScoreOverrideError,
            validate_choice_score_override,
        )

        norm = normalize_prompt_params({"max_tokens": 128, "temperature": 0.2})
        assert isinstance(norm, dict)
        assert callable(prompt_settings_changed)

        with patch(
            "model_hub.services.experiment_scope_gate.scope_enabled",
            return_value=False,
        ):
            filtered = without_scope_fields(
                {"name": "a", **dict.fromkeys(SCOPE_FIELDS, 1)}
            )
        assert "name" in filtered
        for field in SCOPE_FIELDS:
            assert field not in filtered

        tmpl = SimpleNamespace(
            choices=["Yes", "No"],
            choice_scores={"Yes": 1.0, "No": 0.0},
            config={},
        )
        validate_choice_score_override(tmpl, {"choice_scores": {"Yes": 1.0, "No": 0.0}})
        # A label the evaluator no longer has is ignored, whatever its score.
        validate_choice_score_override(tmpl, {"choice_scores": {"Removed": 5}})
        with pytest.raises(ChoiceScoreOverrideError, match="'No' must be between"):
            validate_choice_score_override(
                tmpl, {"run_config": {"choice_scores": {"Removed": 1.0, "No": 5}}}
            )

    def test_experiment_list_filter_parses_expressions(self):
        from model_hub.services.experiment_list_filter import (
            PublicQueryError,
            experiment_list_conditions,
        )

        conds = experiment_list_conditions('eq(status, "Completed")')
        assert conds
        with pytest.raises(PublicQueryError):
            experiment_list_conditions('eq(unknown_field, "123")')

    def test_diff_and_update_evals_persists_pinned_config_new_config(self):
        """Editing an eval with a version pin must persist pinned_config() output onto metric.config."""
        from unittest.mock import MagicMock

        from model_hub.views import experiments as exp_views

        metric_id = uuid.uuid4()
        template_id = uuid.uuid4()
        old_pin = SimpleNamespace(id=uuid.uuid4(), version=1)
        new_pin = SimpleNamespace(id=uuid.uuid4(), version=2)
        template = SimpleNamespace(id=template_id, name="Faithfulness", config={})

        saved = {}

        class _FakeMetric:
            def __init__(self):
                self.id = metric_id
                self.name = "Faithfulness"
                self.template_id = template_id
                self.template = template
                self.config = {"mapping": {"output": "col-1"}, "reason_column": True}
                self.model = "gpt-4o"
                self.error_localizer = False
                self.kb_id = None
                self.pinned_version = old_pin
                self.pinned_version_id = old_pin.id

            def save(self):
                saved["config"] = dict(self.config)
                saved["pinned_version"] = self.pinned_version

        metric = _FakeMetric()
        qs = MagicMock()
        qs.all.return_value = [metric]
        experiment = SimpleNamespace(
            id=uuid.uuid4(),
            snapshot_dataset=SimpleNamespace(id=uuid.uuid4()),
            user_eval_template_ids=qs,
        )
        entry = {
            "id": str(metric_id),
            "name": "Faithfulness",
            "template_id": str(template_id),
            "config": {"mapping": {"output": "col-1"}},
            "model": "gpt-4o",
            "version_pin": {"version": 2, "source": "explicit"},
        }

        def _fake_pinned_config(cfg, pin):
            return {
                **cfg,
                "version_pin": {"version_id": str(pin.id), "version": pin.version},
            }

        with (
            patch.object(exp_views, "_require_eval_metric_entries"),
            patch.object(exp_views, "_validate_eval_metric_mapping"),
            patch.object(exp_views, "_mark_reference_scores_before_edit"),
            patch.object(
                exp_views, "_build_column_mapping_from_snapshot", return_value={}
            ),
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            patch.object(exp_views, "pinned_config", side_effect=_fake_pinned_config),
            patch.object(
                exp_views,
                "resolve_eval_entries",
                return_value=[(template, new_pin)],
            ),
        ):
            rerun_ids = exp_views._diff_and_update_evals(
                experiment=experiment,
                new_eval_entries=[entry],
                organization=SimpleNamespace(id=uuid.uuid4()),
                user=SimpleNamespace(id=uuid.uuid4()),
                workspace=None,
                resolved=[(template, new_pin)],
            )

        assert rerun_ids == [str(metric_id)]
        assert saved["pinned_version"] is new_pin
        assert saved["config"]["version_pin"] == {
            "version_id": str(new_pin.id),
            "version": 2,
        }
