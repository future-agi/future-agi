"""Verify dataset agent evals run with the dataset run's starter as their actor."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from evaluations.engine.instance import create_eval_instance
from model_hub.views.develop_dataset import _run_dataset_evaluation_row
from model_hub.views.eval_runner import EvaluationRunner

pytestmark = pytest.mark.unit


class _CapturingAgentEvaluator:
    def __init__(self, config=None, **kwargs):
        self.config = dict(config) if config is not None else dict(kwargs)
        self.kwargs = kwargs


def _make_agent_template(org_id, ws_id):
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Dataset Agent Eval",
        eval_type_id="AgentEvaluator",
        organization=SimpleNamespace(id=org_id),
        organization_id=org_id,
        workspace=SimpleNamespace(id=ws_id),
        workspace_id=ws_id,
        config={
            "eval_type_id": "AgentEvaluator",
            "model": "gpt-4o-mini",
            "provider": "openai",
            "rule_prompt": "Grade {{output}}",
            "system_prompt": "",
            "output": "Pass/Fail",
            "tools": [],
        },
        choice_scores=None,
        choices=None,
        pass_threshold=None,
        model="gpt-4o-mini",
        criteria="Grade {{output}}",
        description="",
    )


def test_create_eval_instance_uses_runner_actor_and_falls_back_to_metric_user():
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    starter_id = uuid.uuid4()
    metric_creator_id = uuid.uuid4()
    override_id = uuid.uuid4()
    template = _make_agent_template(org_id, ws_id)

    # 1. Explicit runner actor_user_id wins over metric.user_id.
    runner = EvaluationRunner(
        user_eval_metric_id=None,
        format_output=True,
        organization_id=org_id,
        workspace_id=ws_id,
        actor_user_id=starter_id,
    )
    runner.eval_template = template
    runner.user_eval_metric = SimpleNamespace(user_id=metric_creator_id, config={})
    runner._prepare_template = lambda tpl: tpl

    captured = {}

    def _capture(**kwargs):
        captured.update(kwargs)
        return _CapturingAgentEvaluator(kwargs["config"]), None

    with patch(
        "evaluations.engine.instance.create_eval_instance", side_effect=_capture
    ):
        runner._create_eval_instance(
            config={"user_id": "forged-user"},
            eval_class=_CapturingAgentEvaluator,
        )
    assert captured["actor_user_id"] == str(starter_id)

    # 2. When runner.actor_user_id is None, falls back to user_eval_metric.user_id.
    captured.clear()
    runner.actor_user_id = None
    with patch(
        "evaluations.engine.instance.create_eval_instance", side_effect=_capture
    ):
        runner._create_eval_instance(
            config={},
            eval_class=_CapturingAgentEvaluator,
        )
    assert captured["actor_user_id"] == str(metric_creator_id)

    # 3. Explicit actor_user_id argument overrides both runner and metric.
    captured.clear()
    runner.actor_user_id = starter_id
    with patch(
        "evaluations.engine.instance.create_eval_instance", side_effect=_capture
    ):
        runner._create_eval_instance(
            config={},
            eval_class=_CapturingAgentEvaluator,
            actor_user_id=override_id,
        )
    assert captured["actor_user_id"] == str(override_id)

    # 4. When both runner and metric lack a starter, actor_user_id stays None.
    captured.clear()
    runner.actor_user_id = None
    runner.user_eval_metric = SimpleNamespace(user_id=None, config={})
    with patch(
        "evaluations.engine.instance.create_eval_instance", side_effect=_capture
    ):
        runner._create_eval_instance(
            config={},
            eval_class=_CapturingAgentEvaluator,
        )
    assert captured["actor_user_id"] is None


def test_agent_evaluator_strips_forged_config_user_id_and_applies_starter_actor():
    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    starter_id = uuid.uuid4()
    template = _make_agent_template(org_id, ws_id)

    with (
        patch(
            "accounts.models.organization.Organization.objects.filter",
            return_value=SimpleNamespace(first=lambda: SimpleNamespace(id=org_id)),
        ),
        patch(
            "accounts.models.workspace.Workspace.objects.filter",
            return_value=SimpleNamespace(
                first=lambda: SimpleNamespace(id=ws_id, organization_id=org_id)
            ),
        ),
    ):
        instance_with_actor, _ = create_eval_instance(
            eval_class=_CapturingAgentEvaluator,
            eval_template=template,
            config={
                "user_id": "forged-cross-tenant-user",
                "eval_type_id": "AgentEvaluator",
            },
            organization_id=str(org_id),
            workspace_id=str(ws_id),
            actor_user_id=str(starter_id),
            use_working_copy=True,
        )
        assert instance_with_actor.config["user_id"] == str(starter_id)

        instance_without_actor, _ = create_eval_instance(
            eval_class=_CapturingAgentEvaluator,
            eval_template=template,
            config={
                "user_id": "forged-cross-tenant-user",
                "eval_type_id": "AgentEvaluator",
            },
            organization_id=str(org_id),
            workspace_id=str(ws_id),
            actor_user_id=None,
            use_working_copy=True,
        )
        assert "user_id" not in instance_without_actor.config


def test_run_dataset_evaluation_row_forwards_actor_user_id_to_runner():
    metric_id = str(uuid.uuid4())
    row_id = str(uuid.uuid4())
    starter_id = str(uuid.uuid4())
    mock_runner = MagicMock()
    mock_runner.run_evaluation_for_row.return_value = False

    with (
        patch("model_hub.views.develop_dataset.close_old_connections"),
        patch(
            "model_hub.views.develop_dataset.EvaluationRunner",
            return_value=mock_runner,
        ) as runner_cls,
    ):
        declined = _run_dataset_evaluation_row(
            metric_id,
            row_id,
            {"is_only_eval": True, "actor_user_id": starter_id, "source_configs": {}},
        )

    assert declined is False
    runner_cls.assert_called_once()
    assert runner_cls.call_args.kwargs["actor_user_id"] == starter_id
    mock_runner.run_evaluation_for_row.assert_called_once_with(row_id)


def test_stored_evaluation_runner_wires_run_created_by_id_as_actor():
    from model_hub.services.experiment_run_writes import _RUN_KEY
    from model_hub.services.external_run_evaluations import (
        STORED_EVALUATION,
        StoredEvaluationRunner,
    )

    org_id = uuid.uuid4()
    ws_id = uuid.uuid4()
    metric_id = uuid.uuid4()
    template_id = uuid.uuid4()
    version_id = uuid.uuid4()
    starter_id = str(uuid.uuid4())

    dataset = SimpleNamespace(
        id=uuid.uuid4(),
        organization=SimpleNamespace(id=org_id),
        organization_id=org_id,
        workspace=SimpleNamespace(id=ws_id),
        workspace_id=ws_id,
        _state=SimpleNamespace(db="default"),
    )
    pin = {
        "metric_id": str(metric_id),
        "template_id": str(template_id),
        "evaluator_version_id": str(version_id),
        "version_number": 1,
        "prompt_messages": None,
        "config_snapshot": {"eval_type_id": "AgentEvaluator"},
        "criteria": "Grade",
        "model": "gpt-4o-mini",
        "output_type_normalized": "Pass/Fail",
        "pass_threshold": None,
        "choice_scores": None,
        "binding_model": "gpt-4o-mini",
        "binding_config": {},
    }
    version = SimpleNamespace(
        id=version_id,
        version_number=1,
        prompt_messages=None,
        config_snapshot={"eval_type_id": "AgentEvaluator"},
        criteria="Grade",
        model="gpt-4o-mini",
        output_type_normalized="Pass/Fail",
        pass_threshold=None,
        choice_scores=None,
    )
    run = SimpleNamespace(
        id=uuid.uuid4(),
        dataset_version=SimpleNamespace(dataset=dataset),
        evaluator_versions=[pin],
        metadata={
            _RUN_KEY: {
                "creation": {"created_by_id": starter_id},
                STORED_EVALUATION: {
                    "template": {
                        "name": "Agent Eval",
                        "config": {"eval_type_id": "AgentEvaluator"},
                    },
                    "kb_id": None,
                    "mapping": {},
                },
            }
        },
    )

    with (
        patch(
            "model_hub.services.external_run_evaluations.EvalTemplateVersion.objects.filter",
            return_value=SimpleNamespace(first=lambda: version),
        ),
        patch(
            "model_hub.services.external_run_evaluations.EvalTemplate",
            side_effect=lambda **kw: SimpleNamespace(
                _state=SimpleNamespace(adding=True, db="default"), **kw
            ),
        ),
        patch(
            "model_hub.services.external_run_evaluations.UserEvalMetric",
            side_effect=lambda **kw: SimpleNamespace(**kw),
        ),
    ):
        runner = StoredEvaluationRunner(run)

    assert runner.actor_user_id == starter_id
