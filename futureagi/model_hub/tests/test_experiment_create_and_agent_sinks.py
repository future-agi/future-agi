"""Tests for structured V2 experiment creation responses and agent output sink calls."""

import uuid
from unittest.mock import patch

import pytest
from rest_framework import status

from agent_playground.services.engine.output_sink import (
    BaseOutputSink,
    OutputSinkContext,
    clear_sinks,
    register_sink,
)
from model_hub.serializers.experiment_contracts import (
    ExperimentCreateV2ResponseSerializer,
)
from tfc.temporal.agent_playground.activities import _call_sinks_safe


class _RecordingSink(BaseOutputSink):
    def __init__(self) -> None:
        self.contexts: list[OutputSinkContext] = []

    def store(self, context: OutputSinkContext) -> None:
        self.contexts.append(context)


@pytest.mark.unit
class TestCallSinksSafe:
    def test_accepts_graph_execution_id_from_metadata_fallback(self):
        exec_id = uuid.uuid4()
        sink = _RecordingSink()
        clear_sinks()
        register_sink("recording", sink)
        try:
            _call_sinks_safe(
                [{"name": "recording", "config": {"dataset_id": "ds-1"}}],
                node_id="node-1",
                node_name="Agent Node",
                template_name="llm_prompt",
                inputs={"query": "hello"},
                outputs={"output": "world"},
                status="SUCCESS",
                metadata={"graph_execution_id": str(exec_id), "source": "agent"},
            )
        finally:
            clear_sinks()

        assert len(sink.contexts) == 1
        ctx = sink.contexts[0]
        assert ctx.graph_execution_id == exec_id
        assert ctx.metadata["graph_execution_id"] == str(exec_id)
        assert ctx.metadata["source"] == "agent"
        assert ctx.outputs == {"output": "world"}

    def test_accepts_explicit_graph_execution_id_kwarg(self):
        exec_id = uuid.uuid4()
        sink = _RecordingSink()
        clear_sinks()
        register_sink("recording", sink)
        try:
            _call_sinks_safe(
                [{"name": "recording", "config": {}}],
                node_id="node-2",
                node_name="Agent Node",
                template_name="llm_prompt",
                inputs={},
                outputs={"output": "ok"},
                status="SUCCESS",
                graph_execution_id=exec_id,
            )
        finally:
            clear_sinks()

        assert len(sink.contexts) == 1
        ctx = sink.contexts[0]
        assert ctx.graph_execution_id == exec_id
        assert ctx.metadata["graph_execution_id"] == str(exec_id)

    @pytest.mark.parametrize(
        "bad_meta", [None, {}, {"graph_execution_id": "not-a-uuid"}]
    )
    def test_missing_or_invalid_graph_execution_id_does_not_raise(self, bad_meta):
        sink = _RecordingSink()
        clear_sinks()
        register_sink("recording", sink)
        try:
            _call_sinks_safe(
                [{"name": "recording", "config": {}}],
                node_id="node-3",
                node_name="Agent Node",
                template_name="llm_prompt",
                inputs={},
                outputs={},
                status="FAILED",
                metadata=bad_meta,
            )
        finally:
            clear_sinks()

        assert len(sink.contexts) == 1
        assert sink.contexts[0].graph_execution_id is None

    def test_failing_sink_store_is_logged_never_raised(self):
        class _FailingSink(BaseOutputSink):
            def store(self, context: OutputSinkContext) -> None:
                raise RuntimeError("boom")

        clear_sinks()
        register_sink("failing", _FailingSink())
        try:
            _call_sinks_safe(
                [{"name": "failing", "config": {}}],
                node_id="node-4",
                node_name="Agent Node",
                template_name="llm_prompt",
                inputs={},
                outputs={},
                status="SUCCESS",
                graph_execution_id=uuid.uuid4(),
            )
        finally:
            clear_sinks()


@pytest.mark.unit
def test_experiment_create_v2_response_serializer_validates_structured_payload():
    exp_id = uuid.uuid4()
    ds_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    payload = {
        "status": True,
        "result": {
            "id": str(exp_id),
            "experiment_id": str(exp_id),
            "run_id": f"experiment-v2-{exp_id}",
            "name": "Structured Experiment",
            "status": "queued",
            "dataset_id": str(ds_id),
            "snapshot_dataset_id": str(snap_id),
            "experiment_type": "llm",
            "workflow_id": f"experiment-v2-{exp_id}",
            "message": f"Experiment created successfully. experiment_id={exp_id}",
        },
    }
    serializer = ExperimentCreateV2ResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors


@pytest.mark.django_db
class TestAgentSinkAndExperimentCreateV2Integration:
    def test_call_sinks_safe_writes_cell_for_agent_row_via_metadata_exec_id(self):
        from accounts.models import Organization, User
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import Workspace
        from agent_playground.models.choices import GraphVersionStatus
        from agent_playground.models.graph import Graph
        from agent_playground.models.graph_execution import GraphExecution
        from agent_playground.models.graph_version import GraphVersion
        from agent_playground.services.engine.output_sinks.cell_sink import (
            CellOutputSink,
        )
        from model_hub.models.choices import (
            DatasetSourceChoices,
            DataTypeChoices,
            SourceChoices,
        )
        from model_hub.models.develop_dataset import Cell, Column, Dataset, Row

        org = Organization.objects.create(name="Agent Sink Org")
        user = User.objects.create_user(
            email="agent-sink@example.com",
            password="testpassword123",
            name="Agent Sink User",
            organization=org,
        )
        OrganizationMembership.objects.get_or_create(user=user, organization=org)
        workspace = Workspace.objects.create(
            name="Default Workspace",
            organization=org,
            is_default=True,
            created_by=user,
        )
        dataset = Dataset.objects.create(
            name="Agent Dataset",
            organization=org,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        column = Column.objects.create(
            name="Agent Output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
        )
        row = Row.objects.create(dataset=dataset, order=0)
        graph = Graph.objects.create(
            name="Test Agent",
            organization=org,
            workspace=workspace,
            created_by=user,
        )
        graph_version = GraphVersion.objects.create(
            graph=graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
        )
        graph_execution = GraphExecution.objects.create(
            graph_version=graph_version,
            input_payload={"query": "hi"},
        )

        register_sink("cell", CellOutputSink())
        _call_sinks_safe(
            [
                {
                    "name": "cell",
                    "config": {
                        "dataset_id": str(dataset.id),
                        "column_id": str(column.id),
                        "row_id": str(row.id),
                    },
                }
            ],
            node_id=str(uuid.uuid4()),
            node_name="Agent",
            template_name="llm_prompt",
            inputs={"query": "hi"},
            outputs={"response": "agent answer"},
            status="SUCCESS",
            metadata={"graph_execution_id": str(graph_execution.id)},
        )

        cell = Cell.objects.get(dataset=dataset, column=column, row=row)
        assert cell.value == "agent answer"
        assert cell.status == "pass"

    def test_v2_create_returns_structured_experiment_object(self):
        from accounts.models import Organization, User
        from accounts.models.organization_membership import OrganizationMembership
        from accounts.models.workspace import Workspace, WorkspaceMembership
        from conftest import WorkspaceAwareAPIClient
        from model_hub.models.choices import (
            DatasetSourceChoices,
            DataTypeChoices,
            SourceChoices,
        )
        from model_hub.models.develop_dataset import Column, Dataset, Row
        from model_hub.models.evals_metric import EvalTemplate
        from model_hub.models.experiments import ExperimentsTable
        from model_hub.models.run_prompt import PromptTemplate, PromptVersion
        from tfc.middleware.workspace_context import set_workspace_context

        org = Organization.objects.create(name="Create V2 Org")
        user = User.objects.create_user(
            email="create-v2@example.com",
            password="testpassword123",
            name="Create V2 User",
            organization=org,
        )
        OrganizationMembership.objects.get_or_create(user=user, organization=org)
        workspace = Workspace.objects.create(
            name="Default Workspace",
            organization=org,
            is_default=True,
            created_by=user,
        )
        from tfc.constants.roles import OrganizationRoles

        user.organization_role = OrganizationRoles.OWNER
        user.save(update_fields=["organization_role"])
        OrganizationMembership.objects.filter(user=user, organization=org).update(
            role=OrganizationRoles.OWNER, is_active=True
        )
        WorkspaceMembership.no_workspace_objects.get_or_create(
            user=user,
            workspace=workspace,
            defaults={"role": "admin", "is_active": True},
        )
        dataset = Dataset.objects.create(
            name="Create V2 Dataset",
            organization=org,
            workspace=workspace,
            user=user,
            source=DatasetSourceChoices.BUILD.value,
        )
        Column.objects.create(
            name="input",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        Row.objects.create(dataset=dataset, order=0)
        template = PromptTemplate.objects.create(
            name="Structured Prompt",
            organization=org,
            workspace=workspace,
        )
        prompt_version = PromptVersion.objects.create(
            original_template=template,
            template_version="v1",
            prompt_config_snapshot=[{"role": "user", "content": "{{input}}"}],
        )
        from model_hub.models.evals_metric import EvalTemplateVersion

        eval_template = EvalTemplate.objects.create(
            name="structured-output-json",
            organization=org,
            workspace=workspace,
            config={
                "eval_type_id": "IsJson",
                "required_keys": ["text"],
                "output": "Pass/Fail",
            },
        )
        EvalTemplateVersion.objects.create_version(
            eval_template=eval_template,
            config_snapshot=eval_template.config,
            user=user,
            organization=org,
            workspace=workspace,
        )

        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        set_workspace_context(workspace=workspace, organization=org)
        try:
            payload = {
                "name": "Structured Create Experiment",
                "dataset_id": str(dataset.id),
                "experiment_type": "llm",
                "prompt_config": [
                    {
                        "prompt_id": str(template.id),
                        "prompt_version": str(prompt_version.id),
                        "model": "gpt-4o",
                    }
                ],
                "user_eval_metrics": [
                    {
                        "template_id": str(eval_template.id),
                        "name": eval_template.name,
                        "config": {"mapping": {"text": "output"}},
                    }
                ],
            }
            with patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-exp-v2-test",
            ):
                response = client.post(
                    "/model-hub/experiments/v2/",
                    payload,
                    format="json",
                )
        finally:
            client.stop_workspace_injection()

        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["status"] is True
        result = response.data["result"]
        assert isinstance(result, dict)

        experiment = ExperimentsTable.objects.get(name="Structured Create Experiment")
        assert result["id"] == str(experiment.id)
        assert result["experiment_id"] == str(experiment.id)
        assert result["run_id"] == "wf-exp-v2-test"
        assert result["workflow_id"] == "wf-exp-v2-test"
        assert result["name"] == "Structured Create Experiment"
        assert result["status"] == experiment.status
        assert result["dataset_id"] == str(dataset.id)
        assert result["snapshot_dataset_id"] == str(experiment.snapshot_dataset_id)
        assert result["experiment_type"] == "llm"
        assert (
            result["message"]
            == f"Experiment created successfully. experiment_id={experiment.id}"
        )
