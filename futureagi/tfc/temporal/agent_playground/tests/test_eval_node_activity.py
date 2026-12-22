"""Activity-level tests for executing eval nodes without Temporal."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import Mock

import pytest

from agent_playground.models import (
    ExecutionData,
    Graph,
    GraphExecution,
    GraphVersion,
    NodeTemplate,
)
from agent_playground.models.choices import (
    GraphExecutionStatus,
    GraphVersionStatus,
    NodeType,
)
from agent_playground.services import node_crud
from agent_playground.services.engine import GraphAnalyzer
from agent_playground.services.engine.node_runner import register_runner
from agent_playground.services.engine.runners.eval_node import EvalRunner
from agent_playground.templates.eval_node import EVAL_TEMPLATE
from evaluations.engine.runner import EvalResult
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from tfc.temporal.agent_playground.activities import (
    _execute_node_sync,
    _inject_inputs_sync,
)

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(autouse=True)
def _no_usage_events(monkeypatch):
    try:
        import ee.usage.services.config  # noqa: F401
    except ImportError:
        return
    monkeypatch.setattr(
        "ee.usage.services.config.BillingConfig.get", Mock(return_value=None)
    )


def _eval_result(value: Any, reason: Any = "ok") -> EvalResult:
    return EvalResult(
        value=value,
        data=None,
        reason=reason,
        failure=None,
        runtime=0.0,
        model_used=None,
        metrics=None,
        metadata=None,
        output_type="",
        cost={},
        token_usage={},
    )


def _setup_eval_execution(organization: Any, user: Any, workspace: Any):
    eval_node_template, _ = NodeTemplate.no_workspace_objects.get_or_create(
        name="eval",
        defaults={
            k: v for k, v in EVAL_TEMPLATE.items() if k not in ("name", "ui")
        },
    )
    eval_template = EvalTemplate.no_workspace_objects.create(
        name="ap-node-activity-check",
        organization=organization,
        owner=OwnerChoices.USER.value,
        config={
            "eval_type_id": "CustomPromptEvaluator",
            "required_keys": ["input", "output"],
            "output": "Pass/Fail",
        },
        output_type_normalized="pass_fail",
    )
    EvalTemplateVersion.objects.create_version(eval_template, organization=organization)

    graph = Graph.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        name="Eval Activity Graph",
        created_by=user,
    )
    version = GraphVersion.no_workspace_objects.create(
        graph=graph,
        version_number=1,
        status=GraphVersionStatus.DRAFT,
        tags=[],
    )
    node, _ = node_crud.create_node(
        version,
        {
            "id": uuid.uuid4(),
            "type": NodeType.ATOMIC,
            "name": "Eval",
            "node_template_id": eval_node_template.id,
            "config": {
                "evaluators": [
                    {
                        "key": "quality",
                        "eval_template_id": str(eval_template.id),
                        "mapping": {"input": "question", "output": "answer"},
                    }
                ]
            },
        },
        user,
        organization,
        workspace,
    )

    register_runner("eval", EvalRunner())

    execution = GraphExecution.no_workspace_objects.create(
        graph_version=version,
        status=GraphExecutionStatus.RUNNING,
        input_payload={"question": "q", "answer": "a"},
    )
    topology_data = GraphAnalyzer.analyze(version.id).to_dict()
    _inject_inputs_sync(
        graph_execution_id=str(execution.id),
        graph_version_id=str(version.id),
        input_payload={"question": "q", "answer": "a"},
        topology_data=topology_data,
    )
    return eval_template, version, node, execution, topology_data


def test_eval_node_success_writes_valid_port_data(
    monkeypatch, organization, user, workspace
):
    _, version, node, execution, topology_data = _setup_eval_execution(
        organization, user, workspace
    )
    monkeypatch.setattr(
        "evaluations.engine.run_eval", Mock(return_value=_eval_result("Passed"))
    )
    monkeypatch.setattr(
        "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval",
        Mock(return_value=None),
    )

    result = _execute_node_sync(
        graph_execution_id=str(execution.id),
        graph_version_id=str(version.id),
        node_id=str(node.id),
        topology_data=topology_data,
    )

    assert result["status"] == "SUCCESS"
    quality_data = ExecutionData.no_workspace_objects.get(
        node_execution__graph_execution=execution,
        port__display_name="quality",
    )
    assert quality_data.payload == {"output": True, "reason": "ok", "passed": True}
    assert quality_data.is_valid is True

    passthrough_data = ExecutionData.no_workspace_objects.get(
        node_execution__graph_execution=execution,
        port__display_name="passthrough",
    )
    assert passthrough_data.payload == {"question": "q", "answer": "a"}
    assert passthrough_data.is_valid is True


def test_eval_node_fails_when_template_deleted(
    monkeypatch, organization, user, workspace
):
    eval_template, version, node, execution, topology_data = _setup_eval_execution(
        organization, user, workspace
    )
    EvalTemplate.no_workspace_objects.filter(id=eval_template.id).update(deleted=True)

    run_eval_mock = Mock()
    billing = Mock()
    monkeypatch.setattr("evaluations.engine.run_eval", run_eval_mock)
    monkeypatch.setattr(
        "sdk.utils.evaluations._log_and_deduct_cost_for_standalone_eval", billing
    )

    result = _execute_node_sync(
        graph_execution_id=str(execution.id),
        graph_version_id=str(version.id),
        node_id=str(node.id),
        topology_data=topology_data,
    )

    assert result["status"] == "FAILED"
    assert "eval template not found" in result["error"]
    billing.assert_not_called()
    run_eval_mock.assert_not_called()
