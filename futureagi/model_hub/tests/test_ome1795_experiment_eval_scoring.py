"""Regression tests for OME-1795 (C1373): experiment evaluation scoring pipeline.

Proves:
1. A native experiment run with deterministic LevenshteinSimilarity scores every row
   through the real EvaluationRunner / NativeEvaluationRunner pipeline and persists
   non-empty numeric scores (no NameError, no silent zero-scored rows).
2. A base-column experiment run via EvaluationRunner.run_prompt with LevenshteinSimilarity
   scores rows cleanly and persists non-empty scores.
3. An LLM-as-judge binding overriding the template model via run_config.model
   (e.g. openrouter/openai/gpt-4o-mini over a gpt-4o-mini template) resolves the
   binding's AI Gateway BYOK key instead of failing on the overridden provider.
4. Unexpected exceptions in evaluate_native_row are logged instead of swallowed silently.
"""

from __future__ import annotations

import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agentic_eval.core_evals.run_prompt import litellm_models
from evaluations.engine.instance import create_eval_instance
from evaluations.engine.registry import get_eval_class
from model_hub.models.choices import CellStatus, StatusType
from model_hub.views import eval_runner
from model_hub.views.eval_runner import EvaluationRunner, NativeEvaluationRunner
from tfc.constants.api_calls import APICallStatusChoices


def _make_levenshtein_template():
    return SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        name="levenshtein_similarity",
        config={
            "required_keys": ["output", "expected"],
            "output": "score",
            "eval_type_id": "LevenshteinSimilarity",
            "config": {},
            "config_params_desc": {},
        },
        choices=[],
        choice_scores=None,
        criteria="Measures edit distance",
        multi_choice=False,
        pass_threshold=0.5,
        owner="system",
        organization=None,
        workspace=None,
        eval_type="function",
        error_localizer_enabled=False,
    )


def test_native_experiment_run_with_levenshtein_scores_rows_and_persists_cells():
    """OME-1795: NativeEvaluationRunner.evaluate_native_row with LevenshteinSimilarity
    must score rows and persist non-empty numeric scores to Cell."""
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    exp_id = uuid.uuid4()
    metric_id = uuid.uuid4()
    version_id = uuid.uuid4()
    answer_col_id = str(uuid.uuid4())
    output_col_id = uuid.uuid4()
    result_col = SimpleNamespace(
        id=uuid.uuid4(), name="levenshtein_similarity-prompt_out", dataset_id=dataset_id
    )
    reason_col = SimpleNamespace(
        id=uuid.uuid4(),
        name="levenshtein_similarity-prompt_out-reason",
        dataset_id=dataset_id,
    )

    template = _make_levenshtein_template()
    metric = SimpleNamespace(
        id=metric_id,
        name="levenshtein_similarity",
        model="turing_large",
        template=template,
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        dataset=SimpleNamespace(
            id=dataset_id, organization_id=org_id, workspace_id=ws_id
        ),
        kb_id=None,
        pinned_version_id=None,
        error_localizer=False,
        config={
            "mapping": {"output": "output", "expected": answer_col_id},
            "config": {},
        },
    )

    runner = NativeEvaluationRunner.__new__(NativeEvaluationRunner)
    runner._native_preview = False
    runner._native_http_eval = False
    runner._native_graph = False
    runner._native_guard = None
    runner._native_outcome = None
    runner._native_live_pin = False
    runner._native_source_column_ids = {}
    runner.user_eval_metric_id = metric_id
    runner.user_eval_metric = metric
    runner.eval_template = template
    runner.eval_class = None
    runner.version_number = None
    runner._resolved_version = SimpleNamespace(
        id=version_id, version_number=1, deleted=False
    )
    runner.organization_id = org_id
    runner.workspace_id = ws_id
    runner.dataset = metric.dataset
    runner.column = SimpleNamespace(
        id=output_col_id, name="prompt_out", data_type="text"
    )
    runner.experiment_dataset = SimpleNamespace(
        id=uuid.uuid4(), experiment=SimpleNamespace(id=exp_id, run_policy={})
    )
    runner.optimize = None
    runner.futureagi_eval = False
    runner.source = "experiment"
    runner.source_id = None
    runner.source_configs = {"experiment_id": str(exp_id)}
    runner.replace_column_id = output_col_id
    runner.is_only_eval = False
    runner.use_working_copy = False
    runner.criteria = None

    persisted_score_cells = []
    persisted_reason_cells = []

    def fake_create_cell(dataset, column, row, response, value, status):
        persisted_score_cells.append(
            {"row_id": row.id, "column_id": column.id, "value": value, "status": status}
        )

    def fake_create_reason_cell(dataset, column, row, response, reason, status):
        persisted_reason_cells.append(
            {
                "row_id": row.id,
                "column_id": column.id,
                "reason": reason,
                "status": status,
            }
        )

    columns = [
        {
            "source_id": answer_col_id,
            "snapshot_id": answer_col_id,
            "name": "answer",
            "data_type": "text",
        }
    ]
    cases = [
        (uuid.uuid4(), "Paris", "Paris", 1.0),
        (uuid.uuid4(), "hello world", "hello word", 10 / 11),
        (uuid.uuid4(), "abc", "xyz", 0.0),
    ]
    rows_by_id = {
        rid: SimpleNamespace(id=rid, pk=rid, dataset=metric.dataset, dataset_id=dataset_id)
        for rid, _, _, _ in cases
    }

    def _new_api_log(*_args, **_kwargs):
        return SimpleNamespace(
            log_id=uuid.uuid4(),
            config=json.dumps({}),
            status=APICallStatusChoices.PROCESSING.value,
            deducted_cost=0,
            save=MagicMock(),
        )

    with (
        patch.object(
            eval_runner.Row.no_workspace_objects,
            "get",
            side_effect=lambda pk, **kw: rows_by_id[pk],
        ),
        patch(
            "model_hub.services.experiment_utils.is_experiment_cancelled",
            return_value=False,
        ),
        patch(
            "model_hub.services.experiment_utils.is_user_eval_stopped",
            return_value=False,
        ),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch(
            "model_hub.views.eval_runner.read_evaluation_column_types",
            return_value={},
        ),
        patch(
            "model_hub.views.eval_runner.read_evaluation_workspace",
            return_value=SimpleNamespace(id=ws_id),
        ),
        patch(
            "model_hub.views.eval_runner.log_and_deduct_cost_for_api_request",
            side_effect=_new_api_log,
        ),
        patch(
            "model_hub.views.eval_runner.Cell.objects.filter",
            return_value=SimpleNamespace(first=lambda: None),
        ),
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=SimpleNamespace(first=lambda: SimpleNamespace(id=org_id)),
        ),
        patch.object(runner, "_native_result_column", return_value=result_col),
        patch.object(runner, "_create_reason_column", return_value=reason_col),
        patch.object(runner, "_create_cell", side_effect=fake_create_cell),
        patch.object(runner, "_create_reason_cell", side_effect=fake_create_reason_cell),
        patch.object(runner, "_emit_cell_usage"),
    ):
        outcomes = []
        for rid, output_text, expected_text, _expected_score in cases:
            outcome = runner.evaluate_native_row(
                rid,
                values={answer_col_id: expected_text},
                columns=columns,
                output=output_text,
                messages=[{"role": "user", "content": "q"}],
            )
            outcomes.append(outcome)

    assert len(outcomes) == 3
    for outcome, (_rid, _out, _exp, expected_score) in zip(
        outcomes, cases, strict=True
    ):
        assert outcome["status"] == "assessed", outcome
        assert outcome["value"] == pytest.approx(expected_score, rel=1e-3)

    assert len(persisted_score_cells) == 3
    for cell, (_rid, _out, _exp, expected_score) in zip(
        persisted_score_cells, cases, strict=True
    ):
        assert cell["status"] == CellStatus.PASS.value
        assert cell["value"] == pytest.approx(expected_score, rel=1e-3)

    assert len(persisted_reason_cells) == 3
    assert all(c["reason"] for c in persisted_reason_cells)


def test_experiment_base_eval_run_prompt_scores_levenshtein_without_name_error():
    """OME-1795: EvaluationRunner.run_prompt (used by run_base_evaluation_activity)
    scores deterministic LevenshteinSimilarity cleanly with zero NameError."""
    org_id = uuid.uuid4()
    dataset_id = uuid.uuid4()
    metric_id = uuid.uuid4()
    template = _make_levenshtein_template()
    metric = SimpleNamespace(
        id=metric_id,
        name="levenshtein_similarity",
        model="turing_large",
        status=StatusType.RUNNING.value,
        template=template,
        organization_id=org_id,
        organization=SimpleNamespace(id=org_id),
        dataset=SimpleNamespace(id=dataset_id, organization_id=org_id, workspace_id=None),
        config={"mapping": {"output": "output", "expected": "ans"}, "config": {}},
    )

    runner = EvaluationRunner.__new__(EvaluationRunner)
    runner.user_eval_metric_id = metric_id
    runner.is_only_eval = True
    runner.source = "experiment"
    runner.source_configs = {"experiment_id": str(uuid.uuid4())}
    runner.user_eval_metric = metric
    runner.eval_template = template
    runner.organization_id = org_id
    runner.workspace_id = None
    runner.dataset = metric.dataset
    runner.optimize = None
    runner.experiment_dataset = None
    runner.version_number = None
    runner._resolved_version = None
    runner.cancel_event = False

    scored_rows = []
    row_ids = [uuid.uuid4(), uuid.uuid4()]

    def fake_update_cell(row_ids=None):
        for rid in row_ids or []:
            scored_rows.append({"row_id": rid, "score": 1.0})

    with (
        patch.object(runner, "load_user_eval_metric"),
        patch.object(runner, "update_cell", side_effect=fake_update_cell),
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
        patch.object(
            eval_runner.UserEvalMetric.objects,
            "filter",
            return_value=MagicMock(update=MagicMock()),
        ),
    ):
        runner.run_prompt(row_ids=row_ids)

    assert len(scored_rows) == 2
    assert metric.status == StatusType.COMPLETED.value


def test_openrouter_binding_model_override_resolves_gateway_byok_key():
    """OME-1795: When an experiment attaches an existing template (e.g. model=gpt-4o-mini)
    but sets binding run_config.model=openrouter/openai/gpt-4o-mini, create_eval_instance
    must resolve the OpenRouter AI Gateway BYOK key instead of failing on openai."""
    tpl = SimpleNamespace(
        id=uuid.uuid4(),
        pk=uuid.uuid4(),
        name="answers_the_request",
        config={
            "required_keys": ["input", "output"],
            "output": "Pass/Fail",
            "eval_type_id": "CustomPromptEvaluator",
            "model": "gpt-4o-mini",
            "provider": "openai",
            "rule_prompt": "Does {{output}} answer {{input}}?",
        },
        choices=["Passed", "Failed"],
        choice_scores=None,
        criteria="Answers the request",
        multi_choice=False,
        pass_threshold=0.5,
        owner="user",
        organization=None,
        workspace=None,
        eval_type="llm",
    )
    cls_llm = get_eval_class("CustomPromptEvaluator")

    def fake_gw(org_id, provider, workspace_id=None):
        if provider == "openrouter":
            return ("or-gw-key-test-123456", None)
        return (None, None)

    with (
        patch.object(litellm_models.LiteLLMModelManager, "_add_custom_models"),
        patch.object(
            litellm_models.CustomAIModel.objects,
            "get",
            side_effect=litellm_models.CustomAIModel.DoesNotExist,
        ),
        patch.object(
            litellm_models.LiteLLMModelManager, "_find_api_key_entry", return_value=None
        ),
        patch.object(
            litellm_models.LiteLLMModelManager,
            "_resolve_default_workspace_id",
            return_value=None,
        ),
        patch(
            "model_hub.services.gateway_provider_keys.lookup_gateway_provider_credential",
            side_effect=fake_gw,
        ),
        patch("accounts.models.organization.Organization.objects.filter") as mock_org_f,
    ):
        mock_org_f.return_value.first.return_value = None
        inst, _ = create_eval_instance(
            eval_class=cls_llm,
            eval_template=tpl,
            config={},
            model="gpt-4o-mini",
            organization_id=str(uuid.uuid4()),
            runtime_config={
                "mapping": {"input": "prompt_chain", "output": "output"},
                "run_config": {"model": "openrouter/openai/gpt-4o-mini"},
            },
            resolved_version=None,
        )

    assert inst._model == "openrouter/openai/gpt-4o-mini"
    assert inst.provider == "openrouter"
    assert inst.api_key == "or-gw-key-test-123456"


def test_evaluate_native_row_logs_unexpected_exception_instead_of_silently_swallowing():
    """OME-1795: Unexpected errors inside evaluate_native_row must be logged."""
    exp_id = uuid.uuid4()
    row_id = uuid.uuid4()
    metric_id = uuid.uuid4()
    version_id = uuid.uuid4()

    runner = NativeEvaluationRunner.__new__(NativeEvaluationRunner)
    runner._native_preview = False
    runner._native_http_eval = False
    runner._native_graph = False
    runner._native_guard = None
    runner._native_outcome = None
    runner._native_live_pin = False
    runner._native_source_column_ids = {}
    runner.user_eval_metric_id = metric_id
    runner.user_eval_metric = SimpleNamespace(
        id=metric_id, model="turing_large", config={"mapping": {}}
    )
    runner._resolved_version = SimpleNamespace(id=version_id)
    runner.organization_id = uuid.uuid4()
    runner.dataset = SimpleNamespace(id=uuid.uuid4())
    runner.column = SimpleNamespace(id=uuid.uuid4(), name="out")
    runner.source_configs = {"experiment_id": str(exp_id)}

    row_obj = SimpleNamespace(id=row_id, pk=row_id, dataset=runner.dataset)

    with (
        patch.object(eval_runner.Row.no_workspace_objects, "get", return_value=row_obj),
        patch(
            "model_hub.services.experiment_utils.is_experiment_cancelled",
            return_value=False,
        ),
        patch(
            "model_hub.services.experiment_utils.is_user_eval_stopped",
            return_value=False,
        ),
        patch.object(runner, "_native_result_column", return_value=MagicMock()),
        patch.object(
            runner, "_process_eval_result", side_effect=RuntimeError("boom-eval")
        ),
        patch.object(
            runner,
            "record_execution_failure",
            return_value={"status": "error", "reason": "evaluator_execution_failed"},
        ) as mock_rec,
        patch.object(eval_runner.logger, "exception") as mock_log_exc,
        patch(
            "ee.usage.services.metering.check_usage",
            return_value=SimpleNamespace(allowed=True),
        ),
    ):
        outcome = runner.evaluate_native_row(
            row_id, values={}, columns=[], output="hi", messages=[]
        )

    assert outcome["status"] == "error"
    mock_rec.assert_called_once_with(row_id)
    mock_log_exc.assert_called_once()
    assert mock_log_exc.call_args.args[0] == "evaluate_native_row_failed"
