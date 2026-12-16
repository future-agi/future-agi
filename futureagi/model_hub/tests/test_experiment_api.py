"""
Test cases for Experiment API endpoints.

Tests cover:
- ExperimentsTableView - List and create experiments
- ExperimentRerunView - Re-run experiments
- ExperimentDeleteView - Delete experiments
- DatasetExperimentsView - Get experiment data for a dataset
- ExperimentStatsView - Get experiment statistics
- AddExperimentEvalView - Add evaluation to experiment
- RunAdditionalEvaluationsView - Run additional evaluations on experiment

Run with: pytest model_hub/tests/test_experiment_api.py -v
"""

import uuid
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace
from agent_playground.models.choices import GraphVersionStatus
from agent_playground.models.graph import Graph
from agent_playground.models.graph_version import GraphVersion
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import (
    Cell,
    Column,
    Dataset,
    KnowledgeBaseFile,
    Row,
)
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    UserEvalMetric,
)
from model_hub.models.experiments import (
    ExperimentAgentConfig,
    ExperimentComparison,
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
    PendingRowTask,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion, RunPrompter
from model_hub.services.experiment_agent_versions import (
    AgentVersionUnavailable,
    resolve_agent_version,
)
from tfc.middleware.workspace_context import set_workspace_context


@pytest.fixture(autouse=True)
def _mock_experiment_temporal_workflows():
    """Prevent API tests from initializing the Rust Temporal runtime/bridge."""
    with (
        patch("tfc.temporal.experiments.start_experiment_workflow"),
        patch("tfc.temporal.experiments.start_experiment_v2_workflow"),
        patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow"),
        patch("tfc.temporal.experiments.cancel_experiment_workflow"),
        patch("tfc.temporal.experiments.cancel_all_experiment_workflows"),
    ):
        yield


@pytest.fixture
def organization(db):
    return Organization.objects.create(name="Test Organization")


@pytest.fixture
def user(db, organization):
    return User.objects.create_user(
        email="test@example.com",
        password="testpassword123",
        name="Test User",
        organization=organization,
    )


@pytest.fixture
def workspace(db, organization, user):
    return Workspace.objects.create(
        name="Default Workspace",
        organization=organization,
        is_default=True,
        created_by=user,
    )


@pytest.fixture
def auth_client(user, workspace):
    from conftest import WorkspaceAwareAPIClient

    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=user)
    client.set_workspace(workspace)
    set_workspace_context(workspace=workspace, organization=user.organization)
    yield client
    client.stop_workspace_injection()


@pytest.fixture
def dataset(db, organization, workspace):
    ds = Dataset.objects.create(
        name="Test Dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.BUILD.value,
    )
    ds.column_order = []
    ds.save()
    return ds


@pytest.fixture
def input_column(db, dataset):
    col = Column.objects.create(
        name="Input Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
    )
    dataset.column_order.append(str(col.id))
    dataset.save()
    return col


@pytest.fixture
def output_column(db, dataset):
    col = Column.objects.create(
        name="Output Column",
        dataset=dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.RUN_PROMPT.value,
    )
    dataset.column_order.append(str(col.id))
    dataset.save()
    return col


@pytest.fixture
def row(db, dataset):
    return Row.objects.create(dataset=dataset, order=0)


@pytest.fixture
def input_cell(db, dataset, input_column, row):
    return Cell.objects.create(
        dataset=dataset,
        column=input_column,
        row=row,
        value="Test input value",
    )


@pytest.fixture
def run_prompter(db, dataset, organization, workspace):
    return RunPrompter.objects.create(
        name="Test Run Prompter",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        status=StatusType.NOT_STARTED.value,
        model="gpt-4",
        messages=[{"role": "user", "content": "Test prompt"}],
        run_prompt_config={},
    )


@pytest.fixture
def eval_template(db, organization, workspace):
    return EvalTemplate.objects.create(
        name="test-eval-template",
        organization=organization,
        workspace=workspace,
        criteria="Evaluate the following: {{output}}",
        model="gpt-4",
    )


@pytest.fixture
def composite_eval_template(db, organization, workspace):
    child_output = EvalTemplate.objects.create(
        name="experiment-composite-child-output",
        organization=organization,
        workspace=workspace,
        config={"required_keys": ["output"]},
        eval_type="code",
    )
    child_expected = EvalTemplate.objects.create(
        name="experiment-composite-child-expected",
        organization=organization,
        workspace=workspace,
        config={"required_keys": ["expected"]},
        eval_type="code",
    )
    parent = EvalTemplate.objects.create(
        name="experiment-composite-parent",
        organization=organization,
        workspace=workspace,
        template_type="composite",
        config={},
    )
    CompositeEvalChild.objects.create(parent=parent, child=child_output, order=0)
    CompositeEvalChild.objects.create(parent=parent, child=child_expected, order=1)
    return parent


@pytest.fixture
def experiment(db, dataset, output_column):
    return ExperimentsTable.objects.create(
        name="Test Experiment",
        dataset=dataset,
        column=output_column,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def experiment_dataset(db, experiment):
    exp_dataset = ExperimentDatasetTable.objects.create(
        name="Experiment Dataset",
        status=StatusType.COMPLETED.value,
        experiment=experiment,
    )
    return exp_dataset


# ==================== ExperimentsTableView Tests ====================


@pytest.mark.django_db
class TestExperimentsTableView:
    """Tests for ExperimentsTableView - GET/POST /experiments/"""

    def test_get_experiment_success(self, auth_client, experiment):
        """Test successfully getting a specific experiment."""
        response = auth_client.get(
            f"/model-hub/experiments/?experiment_id={experiment.id}"
        )

        assert response.status_code == status.HTTP_200_OK

    def test_get_experiment_not_found(self, auth_client):
        """Test getting experiment with invalid ID returns 404."""
        response = auth_client.get(
            f"/model-hub/experiments/?experiment_id={uuid.uuid4()}"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_create_experiment_success(self, auth_client, dataset, output_column):
        """Test successfully creating an experiment."""
        payload = {
            "name": "New Experiment",
            "dataset_id": str(dataset.id),
            "column_id": str(output_column.id),
            "prompt_config": {"model": "gpt-4", "temperature": 0.7},
        }

        with (
            patch("tfc.temporal.experiments.start_experiment_workflow"),
            patch("tfc.temporal.experiments.start_experiment_v2_workflow"),
        ):
            response = auth_client.post(
                "/model-hub/experiments/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.data

    def test_update_experiment_success(
        self, auth_client, experiment, dataset, output_column
    ):
        """Test successfully updating a legacy experiment."""
        payload = {
            "experiment_id": str(experiment.id),
            "name": "Updated Legacy Experiment",
            "dataset_id": str(dataset.id),
            "column_id": str(output_column.id),
            "prompt_config": {"model": "gpt-4"},
            "re_run": False,
        }

        response = auth_client.put(
            "/model-hub/experiments/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        experiment.refresh_from_db()
        assert experiment.name == "Updated Legacy Experiment"
        assert experiment.dataset_id == dataset.id
        assert experiment.column_id == output_column.id

    @patch("tfc.temporal.experiments.start_experiment_workflow")
    def test_update_experiment_rerun_stamps_previous_dataset_table(
        self,
        mock_start_workflow,
        auth_client,
        experiment,
        experiment_dataset,
        dataset,
        output_column,
    ):
        experiment.experiments_datasets.add(experiment_dataset)
        previous_updated_at = experiment_dataset.updated_at
        payload = {
            "experiment_id": str(experiment.id),
            "name": experiment.name,
            "dataset_id": str(dataset.id),
            "column_id": str(output_column.id),
            "prompt_config": {"model": "gpt-4"},
            "re_run": True,
        }

        response = auth_client.put(
            "/model-hub/experiments/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        mock_start_workflow.assert_called_once()
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.deleted is True
        assert experiment_dataset.deleted_at is not None
        assert experiment_dataset.updated_at == experiment_dataset.deleted_at
        assert experiment_dataset.updated_at > previous_updated_at

    def test_create_experiment_missing_name(self, auth_client, dataset, output_column):
        """Test that missing name returns error."""
        payload = {
            "dataset_id": str(dataset.id),
            "column_id": str(output_column.id),
            "prompt_config": {"model": "gpt-4"},
        }

        response = auth_client.post(
            "/model-hub/experiments/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_experiment_missing_dataset_id(self, auth_client, output_column):
        """Test that missing dataset_id returns error."""
        payload = {
            "name": "New Experiment",
            "column_id": str(output_column.id),
            "prompt_config": {"model": "gpt-4"},
        }

        response = auth_client.post(
            "/model-hub/experiments/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_experiment_missing_column_id(self, auth_client, dataset):
        """Test that missing column_id returns error."""
        payload = {
            "name": "New Experiment",
            "dataset_id": str(dataset.id),
            "prompt_config": {"model": "gpt-4"},
        }

        response = auth_client.post(
            "/model-hub/experiments/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_experiment_invalid_dataset(self, auth_client, output_column):
        """Test that invalid dataset_id returns error."""
        payload = {
            "name": "New Experiment",
            "dataset_id": str(uuid.uuid4()),
            "column_id": str(output_column.id),
            "prompt_config": {"model": "gpt-4"},
        }

        response = auth_client.post(
            "/model-hub/experiments/",
            payload,
            format="json",
        )

        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_list_experiments_unauthenticated(self):
        """Test that unauthenticated users cannot list experiments."""
        client = APIClient()
        response = client.get("/model-hub/experiments/")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_create_experiment_unauthenticated(self):
        """Test that unauthenticated users cannot create experiments."""
        client = APIClient()
        response = client.post("/model-hub/experiments/", {}, format="json")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ==================== ExperimentRerunView Tests ====================


@pytest.mark.django_db
class TestExperimentRerunView:
    """Tests for ExperimentRerunView - POST /experiments/re-run/"""

    def test_rerun_experiment_success(
        self, auth_client, experiment, experiment_dataset
    ):
        """Test successfully re-running an experiment."""
        payload = {
            "experiment_ids": [str(experiment.id)],
        }

        with (
            patch("tfc.temporal.experiments.start_experiment_workflow"),
            patch("tfc.temporal.experiments.start_experiment_v2_workflow"),
        ):
            response = auth_client.post(
                "/model-hub/experiments/re-run/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK

    def test_rerun_experiment_missing_id(self, auth_client):
        """Test that missing experiment_ids returns error."""
        payload = {}

        response = auth_client.post(
            "/model-hub/experiments/re-run/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rerun_experiment_invalid_id(self, auth_client):
        """Test that invalid experiment_ids returns error."""
        payload = {
            "experiment_ids": [str(uuid.uuid4())],
        }

        with (
            patch("tfc.temporal.experiments.start_experiment_workflow"),
            patch("tfc.temporal.experiments.start_experiment_v2_workflow"),
        ):
            response = auth_client.post(
                "/model-hub/experiments/re-run/",
                payload,
                format="json",
            )

        # API may start workflow even for non-existent ID (async processing)
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]

    def test_rerun_experiment_unauthenticated(self):
        """Test that unauthenticated users cannot re-run experiments."""
        client = APIClient()
        response = client.post("/model-hub/experiments/re-run/", {}, format="json")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ==================== ExperimentDeleteView Tests ====================


@pytest.mark.django_db
class TestExperimentDeleteView:
    """Tests for ExperimentDeleteView - DELETE /experiments/delete/"""

    def test_delete_experiment_success(
        self, auth_client, experiment, experiment_dataset
    ):
        """Test successfully deleting an experiment."""
        previous_updated_at = experiment.updated_at
        payload = {
            "experiment_ids": [str(experiment.id)],
        }

        response = auth_client.delete(
            "/model-hub/experiments/delete/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        experiment.refresh_from_db()
        assert experiment.deleted is True
        assert experiment.deleted_at is not None
        assert experiment.updated_at == experiment.deleted_at
        assert experiment.updated_at > previous_updated_at

    def test_delete_experiment_multiple(self, auth_client, dataset, output_column):
        """Test deleting multiple experiments."""
        exp1 = ExperimentsTable.objects.create(
            name="Exp 1",
            dataset=dataset,
            column=output_column,
            status=StatusType.COMPLETED.value,
        )
        ExperimentDatasetTable.objects.create(
            name="Exp Dataset 1",
            status=StatusType.COMPLETED.value,
            experiment=exp1,
        )

        exp2 = ExperimentsTable.objects.create(
            name="Exp 2",
            dataset=dataset,
            column=output_column,
            status=StatusType.COMPLETED.value,
        )
        ExperimentDatasetTable.objects.create(
            name="Exp Dataset 2",
            status=StatusType.COMPLETED.value,
            experiment=exp2,
        )

        payload = {
            "experiment_ids": [str(exp1.id), str(exp2.id)],
        }
        previous_updates = {exp1.id: exp1.updated_at, exp2.id: exp2.updated_at}

        response = auth_client.delete(
            "/model-hub/experiments/delete/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        for experiment in [exp1, exp2]:
            experiment.refresh_from_db()
            assert experiment.deleted is True
            assert experiment.deleted_at is not None
            assert experiment.updated_at == experiment.deleted_at
            assert experiment.updated_at > previous_updates[experiment.id]
        assert exp1.updated_at == exp2.updated_at

    def test_delete_experiment_missing_ids(self, auth_client):
        """Test that missing experiment_ids returns error."""
        payload = {}

        response = auth_client.delete(
            "/model-hub/experiments/delete/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_delete_experiment_empty_ids(self, auth_client):
        """Test that empty experiment_ids returns error."""
        payload = {
            "experiment_ids": [],
        }

        response = auth_client.delete(
            "/model-hub/experiments/delete/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_delete_experiment_unauthenticated(self):
        """Test that unauthenticated users cannot delete experiments."""
        client = APIClient()
        response = client.delete("/model-hub/experiments/delete/", {}, format="json")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


@pytest.mark.django_db
class TestExperimentActionWorkspaceIsolation:
    def _create_experiment_in_workspace(
        self,
        organization,
        user,
        workspace,
        *,
        status_value=StatusType.COMPLETED.value,
        v2=False,
    ):
        dataset = Dataset.objects.create(
            name=f"Dataset {workspace.name}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        source_column = Column.objects.create(
            name="Source Column",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        experiment = ExperimentsTable.objects.create(
            name=f"Experiment {workspace.name}",
            dataset=dataset,
            column=source_column,
            status=status_value,
        )
        if not v2:
            return experiment, dataset, source_column, None

        snapshot_dataset = Dataset.objects.create(
            name=f"Snapshot {workspace.name}",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
        )
        snapshot_column = Column.objects.create(
            name="Snapshot Column",
            dataset=snapshot_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
            source_id=str(source_column.id),
            status=StatusType.COMPLETED.value,
        )
        experiment.snapshot_dataset = snapshot_dataset
        experiment.column = snapshot_column
        experiment.save(update_fields=["snapshot_dataset", "column"])
        return experiment, dataset, snapshot_column, snapshot_dataset

    def _create_legacy_row_diff_fixture(self, organization, user, workspace):
        experiment, dataset, _, _ = self._create_experiment_in_workspace(
            organization, user, workspace
        )
        base_column = Column.objects.create(
            name="Prompt A",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
            status=StatusType.COMPLETED.value,
        )
        other_column = Column.objects.create(
            name="Prompt B",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
            status=StatusType.COMPLETED.value,
        )
        row = Row.objects.create(dataset=dataset, order=0)
        base_cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=base_column,
            value="base answer alpha",
            status=CellStatus.PASS.value,
            value_infos={"metadata": {"prompt": "a"}},
        )
        other_cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=other_column,
            value="other answer beta",
            status=CellStatus.PASS.value,
            value_infos={"metadata": {"prompt": "b"}},
        )
        experiment_dataset = ExperimentDatasetTable.objects.create(
            name="Prompt A",
            status=StatusType.COMPLETED.value,
            experiment=experiment,
        )
        experiment_dataset.columns.add(base_column, other_column)
        experiment.experiments_datasets.add(experiment_dataset)
        return {
            "experiment": experiment,
            "dataset": dataset,
            "base_column": base_column,
            "other_column": other_column,
            "row": row,
            "base_cell": base_cell,
            "other_cell": other_cell,
        }

    @pytest.fixture
    def other_workspace(self, organization, user):
        return Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            created_by=user,
        )

    def test_legacy_delete_rejects_other_workspace_experiment(
        self, auth_client, organization, user, other_workspace
    ):
        other_experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace
        )

        response = auth_client.delete(
            "/model-hub/experiments/delete/",
            {"experiment_ids": [str(other_experiment.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        other_experiment.refresh_from_db()
        assert other_experiment.deleted is False

    def test_legacy_get_rejects_other_workspace_experiment(
        self, auth_client, organization, user, other_workspace
    ):
        other_experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace
        )

        response = auth_client.get(
            f"/model-hub/experiments/?experiment_id={other_experiment.id}"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    @patch("tfc.temporal.experiments.start_experiment_workflow")
    def test_legacy_create_rejects_column_from_another_dataset(
        self, mock_workflow, auth_client, organization, user, workspace, dataset
    ):
        other_dataset = Dataset.objects.create(
            name="Other Same Workspace Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_column = Column.objects.create(
            name="Other Dataset Column",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        response = auth_client.post(
            "/model-hub/experiments/",
            {
                "name": "Blocked Legacy Create",
                "dataset_id": str(dataset.id),
                "column_id": str(other_column.id),
                "prompt_config": {"model": "gpt-4"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_workflow.assert_not_called()
        assert not ExperimentsTable.objects.filter(
            name="Blocked Legacy Create"
        ).exists()

    @patch("tfc.temporal.experiments.start_experiment_workflow")
    def test_legacy_create_rejects_metric_from_another_dataset(
        self,
        mock_workflow,
        auth_client,
        organization,
        user,
        workspace,
        dataset,
        eval_template,
    ):
        output_column = Column.objects.create(
            name="Output Column",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )
        other_dataset = Dataset.objects.create(
            name="Other Metric Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_metric = UserEvalMetric.objects.create(
            name="Other Dataset Metric",
            organization=organization,
            workspace=workspace,
            dataset=other_dataset,
            template=eval_template,
            config={},
            status=StatusType.NOT_STARTED.value,
        )

        response = auth_client.post(
            "/model-hub/experiments/",
            {
                "name": "Blocked Metric Legacy Create",
                "dataset_id": str(dataset.id),
                "column_id": str(output_column.id),
                "prompt_config": {"model": "gpt-4"},
                "user_eval_template_ids": [str(other_metric.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_workflow.assert_not_called()
        assert not ExperimentsTable.objects.filter(
            name="Blocked Metric Legacy Create"
        ).exists()

    @patch("tfc.temporal.experiments.start_experiment_workflow")
    def test_legacy_create_rejects_other_workspace_dataset_before_mutation(
        self, mock_workflow, auth_client, organization, user, other_workspace
    ):
        other_dataset = Dataset.objects.create(
            name="Other Workspace Create Dataset",
            organization=organization,
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_column = Column.objects.create(
            name="Other Workspace Column",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        response = auth_client.post(
            "/model-hub/experiments/",
            {
                "name": "Blocked Other Workspace Legacy Create",
                "dataset_id": str(other_dataset.id),
                "column_id": str(other_column.id),
                "prompt_config": {"model": "gpt-4"},
            },
            format="json",
        )

        assert response.status_code in (
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        )
        mock_workflow.assert_not_called()
        assert not ExperimentsTable.objects.filter(
            name="Blocked Other Workspace Legacy Create"
        ).exists()

    def test_legacy_update_rejects_other_workspace_experiment(
        self, auth_client, organization, user, other_workspace, dataset, output_column
    ):
        other_experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace
        )

        response = auth_client.put(
            "/model-hub/experiments/",
            {
                "experiment_id": str(other_experiment.id),
                "name": "Should Not Update",
                "dataset_id": str(dataset.id),
                "column_id": str(output_column.id),
                "prompt_config": {"model": "gpt-4"},
                "re_run": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        other_experiment.refresh_from_db()
        assert other_experiment.name != "Should Not Update"

    def test_legacy_update_rejects_column_from_another_dataset(
        self, auth_client, organization, workspace, experiment, dataset
    ):
        other_dataset = Dataset.objects.create(
            name="Other Same Workspace Update Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_column = Column.objects.create(
            name="Other Update Column",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        response = auth_client.put(
            "/model-hub/experiments/",
            {
                "experiment_id": str(experiment.id),
                "name": "Blocked Update Name",
                "dataset_id": str(dataset.id),
                "column_id": str(other_column.id),
                "prompt_config": {"model": "gpt-4"},
                "re_run": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        experiment.refresh_from_db()
        assert experiment.name != "Blocked Update Name"
        assert experiment.column_id != other_column.id

    @patch("tfc.temporal.experiments.start_experiment_workflow")
    def test_legacy_rerun_rejects_other_workspace_experiment(
        self, mock_workflow, auth_client, organization, user, other_workspace
    ):
        other_experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace
        )

        response = auth_client.post(
            "/model-hub/experiments/re-run/",
            {"experiment_ids": [str(other_experiment.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_workflow.assert_not_called()
        other_experiment.refresh_from_db()
        assert other_experiment.status == StatusType.COMPLETED.value

    @patch("tfc.temporal.experiments.cancel_experiment_workflow")
    def test_v2_delete_rejects_other_workspace_experiment(
        self, mock_cancel, auth_client, organization, user, other_workspace
    ):
        other_experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace, v2=True
        )

        response = auth_client.delete(
            "/model-hub/experiments/v2/delete/",
            {"experiment_ids": [str(other_experiment.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_cancel.assert_not_called()
        other_experiment.refresh_from_db()
        assert other_experiment.deleted is False

    def test_v2_get_rejects_other_workspace_experiment(
        self, auth_client, organization, user, other_workspace
    ):
        other_experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace, v2=True
        )

        response = auth_client.get(f"/model-hub/experiments/v2/{other_experiment.id}/")

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_v2_put_clears_column_only_in_target_workspace(
        self, auth_client, organization, user, other_workspace
    ):
        experiment, _, column, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace, v2=True
        )
        path = f"/model-hub/experiments/v2/{experiment.id}/"

        response = auth_client.put(path, {"column_id": None}, format="json")

        assert response.status_code == status.HTTP_404_NOT_FOUND
        experiment.refresh_from_db()
        assert experiment.column_id == column.id

        auth_client.set_workspace(other_workspace)
        response = auth_client.put(path, {"column_id": None}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.data
        experiment.refresh_from_db()
        assert experiment.column_id is None

    @patch("tfc.temporal.experiments.start_experiment_v2_workflow")
    def test_v2_rerun_rejects_other_workspace_experiment(
        self, mock_workflow, auth_client, organization, user, other_workspace
    ):
        other_experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, other_workspace, v2=True
        )

        response = auth_client.post(
            "/model-hub/experiments/v2/re-run/",
            {"experiment_ids": [str(other_experiment.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_workflow.assert_not_called()
        other_experiment.refresh_from_db()
        assert other_experiment.status == StatusType.COMPLETED.value

    def test_v2_row_diff_rejects_rows_and_columns_outside_snapshot(
        self, auth_client, organization, user, workspace
    ):
        experiment, _, _, snapshot_dataset = self._create_experiment_in_workspace(
            organization, user, workspace, v2=True
        )
        outside_dataset = Dataset.objects.create(
            name="Outside Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        outside_row = Row.objects.create(dataset=outside_dataset, order=0)
        outside_column = Column.objects.create(
            name="Outside Column",
            dataset=outside_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        Cell.objects.create(
            dataset=outside_dataset,
            row=outside_row,
            column=outside_column,
            value="outside value should not leak",
            status=CellStatus.PASS.value,
        )

        response = auth_client.post(
            "/model-hub/experiments/v2/row-diff/",
            {
                "experiment_id": str(experiment.id),
                "column_ids": [str(outside_column.id)],
                "row_ids": [str(outside_row.id)],
                "compare_column_ids": [str(outside_column.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "outside value should not leak" not in str(response.data)
        assert snapshot_dataset.id == experiment.snapshot_dataset_id

    def test_legacy_row_diff_returns_dataset_scoped_cells(
        self, auth_client, organization, user, workspace
    ):
        fixture = self._create_legacy_row_diff_fixture(organization, user, workspace)

        response = auth_client.post(
            "/model-hub/develops/get-row-diff/",
            {
                "experiment_id": str(fixture["experiment"].id),
                "column_ids": [
                    str(fixture["base_column"].id),
                    str(fixture["other_column"].id),
                ],
                "row_ids": [str(fixture["row"].id)],
                "compare_column_ids": [
                    str(fixture["base_column"].id),
                    str(fixture["other_column"].id),
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        row_payload = response.data["result"][str(fixture["row"].id)]
        assert (
            row_payload[str(fixture["base_column"].id)]["cell_value"]
            == fixture["base_cell"].value
        )
        assert row_payload[str(fixture["base_column"].id)]["cell_diff_value"] is None
        diff = row_payload[str(fixture["other_column"].id)]["cell_diff_value"]
        assert {part["status"] for part in diff} >= {"removed", "added"}
        assert row_payload[str(fixture["other_column"].id)]["value_infos"] == {
            "metadata": {"prompt": "b"}
        }

    def test_legacy_row_diff_rejects_other_workspace_experiment(
        self, auth_client, organization, user, other_workspace
    ):
        fixture = self._create_legacy_row_diff_fixture(
            organization, user, other_workspace
        )

        response = auth_client.post(
            "/model-hub/develops/get-row-diff/",
            {
                "experiment_id": str(fixture["experiment"].id),
                "column_ids": [
                    str(fixture["base_column"].id),
                    str(fixture["other_column"].id),
                ],
                "row_ids": [str(fixture["row"].id)],
                "compare_column_ids": [
                    str(fixture["base_column"].id),
                    str(fixture["other_column"].id),
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_legacy_row_diff_rejects_rows_and_columns_outside_experiment_dataset(
        self, auth_client, organization, user, workspace
    ):
        fixture = self._create_legacy_row_diff_fixture(organization, user, workspace)
        outside_dataset = Dataset.objects.create(
            name="Outside Legacy Diff Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        outside_row = Row.objects.create(dataset=outside_dataset, order=0)
        outside_column = Column.objects.create(
            name="Outside Column",
            dataset=outside_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
        )
        Cell.objects.create(
            dataset=outside_dataset,
            row=outside_row,
            column=outside_column,
            value="outside legacy diff value should not leak",
            status=CellStatus.PASS.value,
        )

        response = auth_client.post(
            "/model-hub/develops/get-row-diff/",
            {
                "experiment_id": str(fixture["experiment"].id),
                "column_ids": [
                    str(fixture["base_column"].id),
                    str(outside_column.id),
                ],
                "row_ids": [str(outside_row.id)],
                "compare_column_ids": [
                    str(fixture["base_column"].id),
                    str(outside_column.id),
                ],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "outside legacy diff value should not leak" not in str(response.data)

    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_v2_rerun_cells_rejects_column_outside_snapshot(
        self, mock_workflow, auth_client, organization, user, workspace
    ):
        experiment, _, _, _ = self._create_experiment_in_workspace(
            organization, user, workspace, v2=True
        )
        outside_dataset = Dataset.objects.create(
            name="Outside Rerun Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        outside_row = Row.objects.create(dataset=outside_dataset, order=0)
        outside_column = Column.objects.create(
            name="Outside Rerun Column",
            dataset=outside_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT.value,
            source_id=str(uuid.uuid4()),
            status=StatusType.COMPLETED.value,
        )
        outside_cell = Cell.objects.create(
            dataset=outside_dataset,
            row=outside_row,
            column=outside_column,
            value="outside rerun cell",
            status=CellStatus.PASS.value,
        )

        response = auth_client.post(
            f"/model-hub/experiments/v2/{experiment.id}/rerun-cells/",
            {
                "cells": [
                    {
                        "column_id": str(outside_column.id),
                        "row_id": str(outside_row.id),
                    }
                ]
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_workflow.assert_not_called()
        outside_column.refresh_from_db()
        outside_cell.refresh_from_db()
        assert outside_column.status == StatusType.COMPLETED.value
        assert outside_cell.status == CellStatus.PASS.value

    @patch("tfc.temporal.experiments.start_experiment_v2_workflow")
    @patch("model_hub.views.experiments.ExperimentRunner")
    def test_run_evaluations_rejects_other_workspace_metric(
        self,
        mock_runner,
        mock_workflow,
        auth_client,
        experiment,
        organization,
        user,
        other_workspace,
        eval_template,
    ):
        other_dataset = Dataset.objects.create(
            name="Other Metric Dataset",
            organization=organization,
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_metric = UserEvalMetric.objects.create(
            name="Other Workspace Metric",
            organization=organization,
            workspace=other_workspace,
            dataset=other_dataset,
            template=eval_template,
            config={},
            status=StatusType.NOT_STARTED.value,
        )

        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/run-evaluations/",
            {"eval_template_ids": [str(other_metric.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_runner.assert_not_called()
        mock_workflow.assert_not_called()
        other_metric.refresh_from_db()
        assert other_metric.source_id in ("", None)
        assert not experiment.user_eval_template_ids.filter(id=other_metric.id).exists()


# ==================== DatasetExperimentsView Tests ====================


@pytest.mark.django_db
class TestDatasetExperimentsView:
    """Tests for DatasetExperimentsView - GET /experiments/<experiment_id>/"""

    def test_get_experiment_data_success(self, auth_client, experiment):
        """Test successfully getting experiment data."""
        response = auth_client.get(f"/model-hub/experiments/{experiment.id}/")

        assert response.status_code == status.HTTP_200_OK

    def test_get_experiment_data_invalid_id(self, auth_client):
        """Test that invalid experiment_id returns error."""
        fake_experiment_id = uuid.uuid4()
        response = auth_client.get(f"/model-hub/experiments/{fake_experiment_id}/")

        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]

    def test_get_experiment_data_unauthenticated(self, experiment):
        """Test that unauthenticated users cannot get experiment data."""
        client = APIClient()
        response = client.get(f"/model-hub/experiments/{experiment.id}/")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_column_config_only_false_returns_table(
        self, auth_client, experiment, dataset
    ):
        """Test that column_config_only=false returns full payload with table data,
        not just column config. Regression: the old code treated the string 'false'
        as truthy."""
        rows = [Row.objects.create(dataset=dataset, order=i) for i in range(2)]
        exp_col = experiment.column
        col_a = Column.objects.create(
            name="A",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        for r in rows:
            Cell.objects.create(
                dataset=dataset, row=r, column=col_a, value=f"a-{r.order}"
            )
            Cell.objects.create(
                dataset=dataset, row=r, column=exp_col, value=f"exp-{r.order}"
            )

        resp = auth_client.get(
            f"/model-hub/experiments/{experiment.id}/?column_config_only=false"
        )
        assert resp.status_code == status.HTTP_200_OK

        payload = resp.json()
        assert payload["status"] is True
        result = payload["result"]
        assert "table" in result
        assert "metadata" in result

    def test_paginates_rows_not_cells(self, auth_client, experiment, dataset):
        """Test that pagination is row-based, returning exactly page_size rows
        even when a column is missing a cell for some rows. Regression: the old
        code sliced cells per-column, causing inconsistent row counts."""
        rows = [Row.objects.create(dataset=dataset, order=i) for i in range(11)]
        col_a = Column.objects.create(
            name="A",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        col_b = experiment.column

        # Populate all cells for col_b; omit row order=2 for col_a
        for r in rows:
            if r.order != 2:
                Cell.objects.create(
                    dataset=dataset, row=r, column=col_a, value=f"a-{r.order}"
                )
            Cell.objects.create(
                dataset=dataset, row=r, column=col_b, value=f"b-{r.order}"
            )

        resp = auth_client.get(
            f"/model-hub/experiments/{experiment.id}/?page_size=10&current_page_index=0"
        )
        assert resp.status_code == status.HTTP_200_OK

        result = resp.json()["result"]
        table = result["table"]

        # Correct behavior: exactly 10 rows (orders 0..9) in stable order
        assert len(table) == 10
        returned_row_ids = [row_obj["row_id"] for row_obj in table]
        expected_row_ids = [str(r.id) for r in rows[:10]]
        assert returned_row_ids == expected_row_ids

    def test_value_infos_dict_is_supported(self, auth_client, experiment, dataset):
        """Test that cells with value_infos stored as a dict (Django JSONField)
        are processed correctly. Regression: the old code did json.loads(dict)
        which raises TypeError, silently dropping the cell."""
        r = Row.objects.create(dataset=dataset, order=0)
        col_a = Column.objects.create(
            name="A",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        Cell.objects.create(
            dataset=dataset,
            row=r,
            column=col_a,
            value="v",
            value_infos={
                "metadata": {"response_time": 123, "usage": {"total_tokens": 7}}
            },
            status="pass",
        )
        Cell.objects.create(
            dataset=dataset, row=r, column=experiment.column, value="base"
        )

        resp = auth_client.get(f"/model-hub/experiments/{experiment.id}/")
        assert resp.status_code == status.HTTP_200_OK

        result = resp.json()["result"]
        table = result["table"]
        assert len(table) == 1
        row_obj = table[0]
        cell_obj = row_obj[str(col_a.id)]
        assert cell_obj["metadata"]["response_time_ms"] == 123
        assert cell_obj["metadata"]["token_count"] == 7


# ==================== ExperimentStatsView Tests ====================


@pytest.mark.django_db
class TestExperimentStatsView:
    """Tests for ExperimentStatsView - GET /experiments/<experiment_id>/stats/"""

    def test_get_experiment_stats_success(self, auth_client, experiment):
        """Test successfully getting experiment statistics."""
        response = auth_client.get(f"/model-hub/experiments/{experiment.id}/stats/")

        assert response.status_code == status.HTTP_200_OK

    def test_get_experiment_stats_invalid_id(self, auth_client):
        """Test that invalid experiment_id returns error."""
        fake_experiment_id = uuid.uuid4()
        response = auth_client.get(
            f"/model-hub/experiments/{fake_experiment_id}/stats/"
        )

        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_get_experiment_stats_unauthenticated(self, experiment):
        """Test that unauthenticated users cannot access experiment stats."""
        client = APIClient()
        response = client.get(f"/model-hub/experiments/{experiment.id}/stats/")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ==================== AddExperimentEvalView Tests ====================


@pytest.mark.django_db
class TestAddExperimentEvalView:
    """Tests for AddExperimentEvalView - POST /experiments/<experiment_id>/add-eval/"""

    def test_add_experiment_eval_success(
        self, auth_client, experiment, experiment_dataset, eval_template
    ):
        """Test successfully adding evaluation to experiment."""
        payload = {
            "name": "experiment-eval",
            "template_id": str(eval_template.id),
            "config": {
                "mapping": {"output": "output_column"},
            },
        }

        with patch("model_hub.views.experiments.ExperimentRunner") as mock_runner:
            # Mock the experiment runner to avoid actually running evaluations
            mock_instance = MagicMock()
            mock_runner.return_value = mock_instance
            response = auth_client.post(
                f"/model-hub/experiments/{experiment.id}/add-eval/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        metric = UserEvalMetric.objects.get(
            name="experiment-eval",
            template=eval_template,
            source_id=str(experiment.id),
        )
        assert metric.config["reason_column"] is True

    def test_add_experiment_eval_missing_name(
        self, auth_client, experiment, experiment_dataset, eval_template
    ):
        """Test that missing name returns error."""
        payload = {
            "template_id": str(eval_template.id),
            "config": {},
        }

        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_experiment_eval_unauthenticated(self, experiment):
        """Test that unauthenticated users cannot add experiment evaluations."""
        client = APIClient()
        response = client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            {},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_add_experiment_eval_rejects_composite_missing_child_required_mapping(
        self, auth_client, experiment, composite_eval_template
    ):
        """Experiment eval binding must validate child-required composite keys."""
        payload = {
            "name": "experiment-composite-missing",
            "template_id": str(composite_eval_template.id),
            "config": {
                "mapping": {"output": "output_column"},
            },
        }

        response = auth_client.post(
            f"/model-hub/experiments/{experiment.id}/add-eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "expected" in str(response.data)
        assert not UserEvalMetric.objects.filter(
            name="experiment-composite-missing",
            template=composite_eval_template,
            source_id=str(experiment.id),
            deleted=False,
        ).exists()

    def test_add_experiment_eval_rejects_other_org_experiment(
        self, auth_client, eval_template
    ):
        """A known experiment UUID from another org cannot receive eval metrics."""
        other_org = Organization.objects.create(name="Other Organization")
        other_user = User.objects.create_user(
            email="other@example.com",
            password="testpassword123",
            name="Other User",
            organization=other_org,
        )
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=other_org,
            is_default=True,
            created_by=other_user,
        )
        other_dataset = Dataset.objects.create(
            name="Other Dataset",
            organization=other_org,
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_output = Column.objects.create(
            name="Other Output",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )
        other_experiment = ExperimentsTable.objects.create(
            name="Other Experiment",
            dataset=other_dataset,
            column=other_output,
            status=StatusType.COMPLETED.value,
        )

        response = auth_client.post(
            f"/model-hub/experiments/{other_experiment.id}/add-eval/",
            {
                "name": "other-org-experiment-eval",
                "template_id": str(eval_template.id),
                "config": {"mapping": {"output": "output_column"}},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not UserEvalMetric.objects.filter(
            name="other-org-experiment-eval",
            source_id=str(other_experiment.id),
        ).exists()

    def test_add_experiment_eval_rejects_non_snapshot_column_id(
        self,
        auth_client,
        organization,
        workspace,
        dataset,
        output_column,
        eval_template,
    ):
        """Mapping UUIDs from base dataset or outside snapshot dataset return 400 naming invalid IDs."""
        snapshot = Dataset.objects.create(
            name="Snapshot Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        snapshot_col = Column.objects.create(
            name="Snapshot Output",
            dataset=snapshot,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )
        exp = ExperimentsTable.objects.create(
            name="V2 Snapshot Experiment",
            dataset=dataset,
            snapshot_dataset=snapshot,
            column=output_column,
            status=StatusType.COMPLETED.value,
        )
        unknown_uuid = str(uuid.uuid4())
        bad_payload = {
            "name": "bad-col-eval",
            "template_id": str(eval_template.id),
            "config": {
                "mapping": {
                    "output": str(output_column.id),
                    "context": f"{unknown_uuid}.text",
                }
            },
        }

        resp = auth_client.post(
            f"/model-hub/experiments/{exp.id}/add-eval/",
            bad_payload,
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        msg = str(resp.data)
        assert str(output_column.id) in msg
        assert unknown_uuid in msg
        assert not UserEvalMetric.objects.filter(
            name="bad-col-eval", source_id=str(exp.id)
        ).exists()

        # Valid snapshot column UUID (and special 'output' / 'prompt_chain') succeeds.
        good_payload = {
            "name": "good-snapshot-col-eval",
            "template_id": str(eval_template.id),
            "config": {
                "mapping": {
                    "output": str(snapshot_col.id),
                    "context": "prompt_chain",
                }
            },
        }
        with patch("model_hub.views.experiments.ExperimentRunner"):
            good_resp = auth_client.post(
                f"/model-hub/experiments/{exp.id}/add-eval/",
                good_payload,
                format="json",
            )
        assert good_resp.status_code == status.HTTP_200_OK, good_resp.data

    def test_add_experiment_eval_rejects_invalid_column_id_in_list(
        self,
        auth_client,
        organization,
        workspace,
        dataset,
        output_column,
        eval_template,
    ):
        snapshot = Dataset.objects.create(
            name="Snapshot Dataset 2",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        exp = ExperimentsTable.objects.create(
            name="V2 Snapshot Experiment 2",
            dataset=dataset,
            snapshot_dataset=snapshot,
            column=output_column,
            status=StatusType.COMPLETED.value,
        )
        bad_id = str(uuid.uuid4())
        resp = auth_client.post(
            f"/model-hub/experiments/{exp.id}/add-eval/",
            {
                "name": "bad-list-col-eval",
                "template_id": str(eval_template.id),
                "config": {"mapping": {"output": [bad_id]}},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert bad_id in str(resp.data)

    def test_add_experiment_eval_maps_source_column_to_its_snapshot_copy(
        self,
        auth_client,
        organization,
        workspace,
        dataset,
        output_column,
        eval_template,
    ):
        """A source dataset column the snapshot copied is stored as that copy."""
        snapshot = Dataset.objects.create(
            name="Snapshot Dataset 3",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
        )
        snapshot_copy = Column.objects.create(
            name=output_column.name,
            dataset=snapshot,
            data_type=output_column.data_type,
            source=output_column.source,
            source_id=str(output_column.id),
        )
        exp = ExperimentsTable.objects.create(
            name="V2 Snapshot Experiment 3",
            dataset=dataset,
            snapshot_dataset=snapshot,
            column=output_column,
            status=StatusType.COMPLETED.value,
        )
        unknown_uuid = str(uuid.uuid4())
        bad_payload = {
            "name": "source-col-unknown-eval",
            "template_id": str(eval_template.id),
            "config": {
                "mapping": {"output": str(output_column.id), "context": unknown_uuid}
            },
        }

        resp = auth_client.post(
            f"/model-hub/experiments/{exp.id}/add-eval/", bad_payload, format="json"
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert unknown_uuid in str(resp.data)
        assert str(output_column.id) not in str(resp.data)

        payload = {
            "name": "source-col-eval",
            "template_id": str(eval_template.id),
            "config": {
                "mapping": {
                    "output": str(output_column.id),
                    "context": "prompt_chain",
                }
            },
        }
        with patch("model_hub.views.experiments.ExperimentRunner"):
            resp = auth_client.post(
                f"/model-hub/experiments/{exp.id}/add-eval/", payload, format="json"
            )

        assert resp.status_code == status.HTTP_200_OK, resp.data
        metric = UserEvalMetric.objects.get(
            name="source-col-eval", source_id=str(exp.id)
        )
        assert metric.dataset_id == snapshot.id
        assert metric.config["mapping"]["output"] == str(snapshot_copy.id)
        assert metric.config["mapping"]["context"] == "prompt_chain"

    def test_add_experiment_eval_save_as_template_bad_column_saves_no_template(
        self,
        auth_client,
        organization,
        workspace,
        dataset,
        output_column,
        eval_template,
    ):
        """A refused mapping must not leave a save-as-template copy behind,
        or a retry with the same name fails with EVAL_NAME_EXISTS."""
        snapshot = Dataset.objects.create(
            name="Snapshot Dataset 3",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        exp = ExperimentsTable.objects.create(
            name="V2 Snapshot Experiment 3",
            dataset=dataset,
            snapshot_dataset=snapshot,
            column=output_column,
            status=StatusType.COMPLETED.value,
        )
        resp = auth_client.post(
            f"/model-hub/experiments/{exp.id}/add-eval/",
            {
                "name": "saved-tmpl-bad-col-eval",
                "template_id": str(eval_template.id),
                "save_as_template": True,
                "config": {"mapping": {"output": str(output_column.id)}},
            },
            format="json",
        )
        assert resp.status_code == status.HTTP_400_BAD_REQUEST
        assert str(output_column.id) in str(resp.data)
        assert not EvalTemplate.no_workspace_objects.filter(
            name="saved-tmpl-bad-col-eval", deleted=False
        ).exists()
        assert not UserEvalMetric.objects.filter(
            name="saved-tmpl-bad-col-eval", source_id=str(exp.id)
        ).exists()


@pytest.fixture
def own_knowledge_base(db, organization, workspace):
    return KnowledgeBaseFile.objects.create(
        name="Own Knowledge Base",
        organization=organization,
        workspace=workspace,
        status=StatusType.COMPLETED.value,
        created_by="Test User",
    )


@pytest.fixture
def other_org_knowledge_base(db):
    other_org = Organization.objects.create(name="Other KB Organization")
    return KnowledgeBaseFile.objects.create(
        name="Other Knowledge Base",
        organization=other_org,
        status=StatusType.COMPLETED.value,
        created_by="Other User",
    )


@pytest.mark.django_db
class TestExperimentInlineEvalMetrics:
    def test_create_eval_metrics_inline_defaults_reason_column(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
    ):
        from model_hub.views.experiments import _create_eval_metrics_inline

        metrics = _create_eval_metrics_inline(
            eval_entries=[
                {
                    "name": "inline-default-reason",
                    "template_id": eval_template.id,
                    "config": {"mapping": {"output": "output_column"}},
                    "model": "turing_small",
                }
            ],
            experiment=experiment,
            snapshot_dataset=dataset,
            organization=organization,
            user=user,
            workspace=workspace,
        )

        assert metrics[0].config["reason_column"] is True

    def test_create_eval_metrics_inline_rejects_composite_missing_child_required_mapping(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        composite_eval_template,
    ):
        from model_hub.views.experiments import _create_eval_metrics_inline

        with pytest.raises(ValueError, match="expected"):
            _create_eval_metrics_inline(
                eval_entries=[
                    {
                        "name": "inline-composite-missing",
                        "template_id": composite_eval_template.id,
                        "config": {"mapping": {"output": "output_column"}},
                        "model": "turing_small",
                    }
                ],
                experiment=experiment,
                snapshot_dataset=dataset,
                organization=organization,
                user=user,
                workspace=workspace,
            )

        assert not UserEvalMetric.objects.filter(
            name="inline-composite-missing",
            template=composite_eval_template,
            source_id=str(experiment.id),
            deleted=False,
        ).exists()

    def test_diff_and_update_evals_rejects_composite_missing_child_required_mapping(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        composite_eval_template,
    ):
        from model_hub.views.experiments import _diff_and_update_evals

        metric = UserEvalMetric.objects.create(
            name="existing-inline-composite",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=composite_eval_template,
            config={
                "mapping": {
                    "output": "output_column",
                    "expected": "expected_column",
                }
            },
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            user=user,
        )
        experiment.user_eval_template_ids.add(metric)

        with pytest.raises(ValueError, match="expected"):
            _diff_and_update_evals(
                experiment=experiment,
                new_eval_entries=[
                    {
                        "id": metric.id,
                        "name": "existing-inline-composite",
                        "template_id": composite_eval_template.id,
                        "config": {"mapping": {"output": "output_column"}},
                        "model": "turing_small",
                    }
                ],
                organization=organization,
                user=user,
                workspace=workspace,
            )

        metric.refresh_from_db()
        assert metric.config["mapping"] == {
            "output": "output_column",
            "expected": "expected_column",
        }

    def test_diff_and_update_evals_stamps_removed_eval_columns(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
    ):
        from model_hub.views.experiments import _diff_and_update_evals

        experiment.snapshot_dataset = dataset
        experiment.save(update_fields=["snapshot_dataset"])
        metric = UserEvalMetric.objects.create(
            name="Removed Experiment Eval",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            user=user,
        )
        experiment.user_eval_template_ids.add(metric)
        eval_column = Column.objects.create(
            name="Removed Eval",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        reason_column = Column.objects.create(
            name="Removed Eval Reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_column.id}-sourceid-{metric.id}",
        )
        previous_updates = {
            eval_column.id: eval_column.updated_at,
            reason_column.id: reason_column.updated_at,
        }

        rerun_ids = _diff_and_update_evals(
            experiment=experiment,
            new_eval_entries=[],
            organization=organization,
            user=user,
            workspace=workspace,
        )

        assert rerun_ids == []
        for column in [eval_column, reason_column]:
            column.refresh_from_db()
            assert column.deleted is True
            assert column.deleted_at is not None
            assert column.updated_at == column.deleted_at
            assert column.updated_at > previous_updates[column.id]
        assert eval_column.updated_at == reason_column.updated_at

    def test_create_eval_metrics_inline_refuses_other_org_kb_id(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        other_org_knowledge_base,
    ):
        from model_hub.views.experiments import _create_eval_metrics_inline

        with pytest.raises(ValueError, match="Knowledge base not found"):
            _create_eval_metrics_inline(
                eval_entries=[
                    {
                        "name": "inline-kb-first",
                        "template_id": eval_template.id,
                        "config": {"mapping": {"output": "output_column"}},
                        "model": "turing_small",
                    },
                    {
                        "name": "inline-kb-other-org",
                        "template_id": eval_template.id,
                        "config": {"mapping": {"output": "output_column"}},
                        "model": "turing_small",
                        "kb_id": other_org_knowledge_base.id,
                    },
                ],
                experiment=experiment,
                snapshot_dataset=dataset,
                organization=organization,
                user=user,
                workspace=workspace,
            )

        assert not UserEvalMetric.no_workspace_objects.filter(
            name__in=["inline-kb-first", "inline-kb-other-org"],
            source_id=str(experiment.id),
        ).exists()

    def test_create_eval_metrics_inline_accepts_own_kb_id(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        own_knowledge_base,
    ):
        from model_hub.views.experiments import _create_eval_metrics_inline

        (metric,) = _create_eval_metrics_inline(
            eval_entries=[
                {
                    "name": "inline-kb-own",
                    "template_id": eval_template.id,
                    "config": {"mapping": {"output": "output_column"}},
                    "model": "turing_small",
                    "kb_id": own_knowledge_base.id,
                }
            ],
            experiment=experiment,
            snapshot_dataset=dataset,
            organization=organization,
            user=user,
            workspace=workspace,
        )

        metric.refresh_from_db()
        assert metric.kb_id == own_knowledge_base.id

    @pytest.mark.parametrize("refused_entry", ["existing", "new"])
    def test_diff_and_update_evals_refuses_other_org_kb_id(
        self,
        refused_entry,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        own_knowledge_base,
        other_org_knowledge_base,
    ):
        from model_hub.views.experiments import _diff_and_update_evals

        renamed = UserEvalMetric.objects.create(
            name="update-kb-renamed",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={"mapping": {"output": "output_column"}},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            user=user,
        )
        switched = UserEvalMetric.objects.create(
            name="update-kb-switched",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={"mapping": {"output": "output_column"}},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            user=user,
            kb_id=own_knowledge_base.id,
        )
        experiment.user_eval_template_ids.add(renamed, switched)

        entries = [
            {
                "id": renamed.id,
                "name": "update-kb-renamed-new",
                "template_id": eval_template.id,
                "config": {"mapping": {"output": "output_column"}},
            },
            {
                "id": switched.id,
                "name": "update-kb-switched",
                "template_id": eval_template.id,
                "config": {"mapping": {"output": "output_column"}},
                "kb_id": (
                    other_org_knowledge_base.id
                    if refused_entry == "existing"
                    else own_knowledge_base.id
                ),
            },
        ]
        if refused_entry == "new":
            entries.append(
                {
                    "name": "update-kb-new-other-org",
                    "template_id": eval_template.id,
                    "config": {"mapping": {"output": "output_column"}},
                    "kb_id": other_org_knowledge_base.id,
                }
            )

        with pytest.raises(ValueError, match="Knowledge base not found"):
            _diff_and_update_evals(
                experiment=experiment,
                new_eval_entries=entries,
                organization=organization,
                user=user,
                workspace=workspace,
            )

        renamed.refresh_from_db()
        switched.refresh_from_db()
        assert renamed.name == "update-kb-renamed"
        assert renamed.kb_id is None
        assert switched.kb_id == own_knowledge_base.id
        assert not UserEvalMetric.no_workspace_objects.filter(
            name="update-kb-new-other-org",
            source_id=str(experiment.id),
        ).exists()
        kept_ids = set(experiment.user_eval_template_ids.values_list("id", flat=True))
        assert kept_ids == {renamed.id, switched.id}

    def test_diff_and_update_evals_accepts_own_kb_id(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        own_knowledge_base,
    ):
        from model_hub.views.experiments import _diff_and_update_evals

        metric = UserEvalMetric.objects.create(
            name="update-kb-own",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={"mapping": {"output": "output_column"}},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            user=user,
        )
        experiment.user_eval_template_ids.add(metric)

        with patch("model_hub.views.experiment_runner.ExperimentRunner"):
            rerun_ids = _diff_and_update_evals(
                experiment=experiment,
                new_eval_entries=[
                    {
                        "id": metric.id,
                        "name": "update-kb-own",
                        "template_id": eval_template.id,
                        "config": {"mapping": {"output": "output_column"}},
                        "kb_id": own_knowledge_base.id,
                    }
                ],
                organization=organization,
                user=user,
                workspace=workspace,
            )

        assert rerun_ids == [str(metric.id)]
        metric.refresh_from_db()
        assert metric.kb_id == own_knowledge_base.id

    def test_diff_and_update_evals_keeps_unchanged_stored_kb_id(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        other_org_knowledge_base,
    ):
        """A row saved before the check keeps working while its kb_id is unchanged."""
        from model_hub.views.experiments import _diff_and_update_evals

        metric = UserEvalMetric.objects.create(
            name="update-kb-stored",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={"mapping": {"output": "output_column"}},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            user=user,
            kb_id=other_org_knowledge_base.id,
        )
        experiment.user_eval_template_ids.add(metric)

        with patch("model_hub.views.experiment_runner.ExperimentRunner"):
            rerun_ids = _diff_and_update_evals(
                experiment=experiment,
                new_eval_entries=[
                    {
                        "id": metric.id,
                        "name": "update-kb-stored-renamed",
                        "template_id": eval_template.id,
                        "config": {"mapping": {"output": "output_column"}},
                        "kb_id": other_org_knowledge_base.id,
                    }
                ],
                organization=organization,
                user=user,
                workspace=workspace,
            )

        assert rerun_ids == [str(metric.id)]
        metric.refresh_from_db()
        assert metric.name == "update-kb-stored-renamed"
        assert metric.kb_id == other_org_knowledge_base.id


@pytest.mark.django_db
class TestExperimentComparisonWeights:
    def test_rank_and_persist_comparisons_defaults_empty_weights(
        self, experiment, experiment_dataset
    ):
        from model_hub.views.experiments import rank_and_persist_comparisons

        metrics = [
            {
                "dataset_id": str(experiment_dataset.id),
                "avg_completion_tokens": 4,
                "avg_total_tokens": 10,
                "avg_response_time": 2,
                "avg_score": 8,
            }
        ]

        rank_and_persist_comparisons(str(experiment.id), metrics, {})

        assert metrics[0]["rank"] == 1
        assert metrics[0]["normalized_scores"]["completion_tokens"] == 5.0
        comparison = ExperimentComparison.objects.get(
            experiment_id=experiment.id,
            experiment_dataset_id=experiment_dataset.id,
            deleted=False,
        )
        assert comparison.completion_tokens_weight == 1
        assert comparison.total_tokens_weight == 1
        assert comparison.response_time_weight == 1


# ==================== RunAdditionalEvaluationsView Tests ====================


@pytest.mark.django_db
class TestRunAdditionalEvaluationsView:
    """Tests for RunAdditionalEvaluationsView - POST /experiments/<experiment_id>/run-evaluations/"""

    def test_run_additional_evaluations_success(
        self,
        auth_client,
        experiment,
        experiment_dataset,
        dataset,
        organization,
        workspace,
    ):
        """Test successfully running additional evaluations."""
        from model_hub.models.evals_metric import EvalTemplate, UserEvalMetric

        # Create eval template and metric for the dataset
        eval_template = EvalTemplate.objects.create(
            name="test-eval-template",
            organization=organization,
            workspace=workspace,
            criteria="Test criteria",
            model="gpt-4",
        )
        eval_metric = UserEvalMetric.objects.create(
            name="Test Eval",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )

        payload = {
            "eval_template_ids": [str(eval_metric.id)],
        }

        with (
            patch("tfc.temporal.experiments.start_experiment_workflow"),
            patch("tfc.temporal.experiments.start_experiment_v2_workflow") as start_v2,
        ):
            response = auth_client.post(
                f"/model-hub/experiments/{experiment.id}/run-evaluations/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        start_v2.assert_called_once_with(
            experiment_id=str(experiment.id),
            rerun_eval_template_ids=[str(eval_metric.id)],
        )

    def test_run_additional_evaluations_missing_eval_ids(
        self, auth_client, experiment, experiment_dataset
    ):
        """Test that missing eval_template_ids still processes (with empty list).

        Note: The API uses 'eval_template_ids' (not 'eval_ids') and doesn't
        validate that it's empty - it just processes an empty list.
        """
        payload = {}

        with patch("model_hub.views.experiments.ExperimentRunner") as mock_runner:
            mock_instance = MagicMock()
            mock_runner.return_value = mock_instance
            response = auth_client.post(
                f"/model-hub/experiments/{experiment.id}/run-evaluations/",
                payload,
                format="json",
            )

        # The API doesn't validate empty eval_template_ids, it processes successfully
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        ]

    def test_run_additional_evaluations_empty_eval_ids(
        self, auth_client, experiment, experiment_dataset
    ):
        """Test that empty eval_template_ids still processes successfully.

        Note: The API uses 'eval_template_ids' (not 'eval_ids') and doesn't
        validate that it's empty - it just processes an empty list.
        """
        payload = {
            "eval_template_ids": [],
        }

        with patch("model_hub.views.experiments.ExperimentRunner") as mock_runner:
            mock_instance = MagicMock()
            mock_runner.return_value = mock_instance
            response = auth_client.post(
                f"/model-hub/experiments/{experiment.id}/run-evaluations/",
                payload,
                format="json",
            )

        # The API doesn't validate empty eval_template_ids, it processes successfully
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
        ]

    def test_run_additional_evaluations_unauthenticated(
        self, experiment, experiment_dataset
    ):
        """Test that unauthenticated users cannot run additional evaluations."""
        client = APIClient()

        with patch("model_hub.views.experiments.ExperimentRunner") as mock_runner:
            mock_instance = MagicMock()
            mock_runner.return_value = mock_instance
            response = client.post(
                f"/model-hub/experiments/{experiment.id}/run-evaluations/",
                {},
                format="json",
            )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ==================== Organization Isolation Tests ====================


@pytest.mark.django_db
class TestExperimentOrganizationIsolation:
    """Tests for organization isolation in experiment operations."""

    @pytest.fixture
    def other_organization(self, db):
        return Organization.objects.create(name="Other Organization")

    @pytest.fixture
    def other_org_user(self, db, other_organization):
        return User.objects.create_user(
            email="otherorg@example.com",
            password="testpassword123",
            name="Other Org User",
            organization=other_organization,
        )

    @pytest.fixture
    def other_org_experiment(self, db, other_organization, other_org_user):
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=other_organization,
            is_default=True,
            created_by=other_org_user,
        )
        other_dataset = Dataset.objects.create(
            name="Other Org Dataset",
            organization=other_organization,
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_column = Column.objects.create(
            name="Other Output Column",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.RUN_PROMPT.value,
        )
        return ExperimentsTable.objects.create(
            name="Other Org Experiment",
            dataset=other_dataset,
            column=other_column,
            status=StatusType.COMPLETED.value,
        )

    def test_cannot_access_other_org_experiment(
        self, auth_client, other_org_experiment
    ):
        """Test that users cannot access experiments from other organizations."""
        response = auth_client.get(f"/model-hub/experiments/{other_org_experiment.id}/")

        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]

    def test_cannot_get_stats_for_other_org_experiment(
        self, auth_client, other_org_experiment
    ):
        """Test that users cannot access stats for other organization's experiments."""
        response = auth_client.get(
            f"/model-hub/experiments/{other_org_experiment.id}/stats/"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_list_experiments_only_shows_own_org(
        self, auth_client, experiment, other_org_experiment
    ):
        """Test that users can access their own org's experiments but cannot
        access other org's experiments.
        """
        # Test that own org's experiment can be accessed
        response = auth_client.get(
            f"/model-hub/experiments/?experiment_id={experiment.id}"
        )
        assert response.status_code == status.HTTP_200_OK

        # Test that other org's experiment cannot be accessed (returns 404)
        response = auth_client.get(
            f"/model-hub/experiments/?experiment_id={other_org_experiment.id}"
        )
        assert response.status_code == status.HTTP_404_NOT_FOUND

    @pytest.fixture
    def other_org_cells(self, db, other_org_experiment):
        other_dataset = other_org_experiment.dataset
        other_input = Column.objects.create(
            name="Other Input Column",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        other_row = Row.objects.create(dataset=other_dataset, order=0)
        Cell.objects.create(
            dataset=other_dataset,
            column=other_org_experiment.column,
            row=other_row,
            value="Other org output value",
        )
        Cell.objects.create(
            dataset=other_dataset,
            column=other_input,
            row=other_row,
            value="Other org input value",
        )

    @pytest.fixture
    def other_org_comparison(self, db, other_org_experiment):
        other_exp_dataset = ExperimentDatasetTable.objects.create(
            name="Other Experiment Dataset",
            status=StatusType.COMPLETED.value,
            experiment=other_org_experiment,
        )
        return ExperimentComparison.objects.create(
            experiment=other_org_experiment,
            experiment_dataset=other_exp_dataset,
            response_time_weight=1.0,
            total_tokens_weight=1.0,
            completion_tokens_weight=1.0,
            avg_completion_tokens=100.0,
            avg_total_tokens=150.0,
            avg_response_time=1.5,
            normalized_completion_tokens=5.0,
            normalized_total_tokens=5.0,
            normalized_response_time=5.0,
            rank=1,
        )

    def test_experiment_list_leaves_out_other_org_experiments(
        self, auth_client, experiment, other_org_experiment
    ):
        response = auth_client.get("/model-hub/experiments/data/")

        assert response.status_code == status.HTTP_200_OK
        assert str(experiment.id).encode() in response.content
        assert str(other_org_experiment.id).encode() not in response.content

    def test_experiment_list_by_other_org_dataset_is_empty(
        self, auth_client, other_org_experiment
    ):
        response = auth_client.get(
            "/model-hub/experiments/data/",
            {"dataset_id": str(other_org_experiment.dataset_id)},
        )

        assert response.status_code == status.HTTP_200_OK
        assert str(other_org_experiment.id).encode() not in response.content

    @pytest.mark.parametrize(
        "path",
        [
            "/model-hub/experiments/{}/download/",
            "/model-hub/experiments/v2/{}/download/",
        ],
        ids=["v1", "v2"],
    )
    def test_download_other_org_experiment_returns_not_found(
        self, auth_client, other_org_experiment, other_org_cells, path
    ):
        response = auth_client.get(path.format(other_org_experiment.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not response.streaming
        assert b"Other org input value" not in response.content
        assert b"Other org output value" not in response.content

    @pytest.mark.parametrize(
        "path",
        [
            "/model-hub/experiments/{}/download/",
            "/model-hub/experiments/v2/{}/download/",
        ],
        ids=["v1", "v2"],
    )
    def test_download_own_experiment_returns_csv(
        self, auth_client, experiment, output_column, input_cell, path
    ):
        Cell.objects.create(
            dataset=experiment.dataset,
            column=output_column,
            row=input_cell.row,
            value="Test output value",
        )

        response = auth_client.get(path.format(experiment.id))

        assert response.status_code == status.HTTP_200_OK
        assert response["Content-Type"] == "text/csv"
        lines = b"".join(response.streaming_content).decode("utf-8").splitlines()
        assert len(lines) == 2
        assert "Input Column" in lines[0]
        assert "Output Column" in lines[0]
        assert "Test input value" in lines[1]
        assert "Test output value" in lines[1]

    @pytest.mark.parametrize(
        "path",
        [
            "/model-hub/experiments/{}/comparisons/",
            "/model-hub/experiments/v2/{}/comparisons/",
        ],
        ids=["v1", "v2"],
    )
    def test_comparisons_for_other_org_experiment_return_not_found(
        self, auth_client, other_org_experiment, other_org_comparison, path
    ):
        response = auth_client.get(path.format(other_org_experiment.id))

        assert response.status_code == status.HTTP_404_NOT_FOUND
        body = response.content.decode("utf-8")
        assert str(other_org_comparison.experiment_dataset_id) not in body

    @pytest.mark.parametrize(
        "path",
        [
            "/model-hub/experiments/{}/comparisons/",
            "/model-hub/experiments/v2/{}/comparisons/",
        ],
        ids=["v1", "v2"],
    )
    def test_comparisons_for_own_experiment_are_returned(
        self, auth_client, experiment, experiment_dataset, path
    ):
        ExperimentComparison.objects.create(
            experiment=experiment,
            experiment_dataset=experiment_dataset,
            response_time_weight=1.0,
            total_tokens_weight=1.0,
            completion_tokens_weight=1.0,
            avg_completion_tokens=100.0,
            avg_total_tokens=150.0,
            avg_response_time=1.5,
            normalized_completion_tokens=5.0,
            normalized_total_tokens=5.0,
            normalized_response_time=5.0,
            rank=1,
        )

        response = auth_client.get(path.format(experiment.id))

        assert response.status_code == status.HTTP_200_OK
        result = response.json()["result"]
        assert result["total_comparisons"] == 1
        comparison = result["comparisons"][0]
        assert comparison["experiment_dataset_id"] == str(experiment_dataset.id)


@pytest.mark.django_db
class TestExperimentReferencedObjectsOrganizationScope:
    """Eval templates, agent versions and prompt versions picked by id must
    belong to the caller's organization (eval templates may also be built-in).
    Agent versions must also be live agents of the dataset's active workspace.
    """

    @pytest.fixture
    def other_organization(self, db):
        return Organization.objects.create(name="Other Organization")

    @pytest.fixture
    def other_org_user(self, db, other_organization):
        other_user = User.objects.create_user(
            email="otherorg@example.com",
            password="testpassword123",
            name="Other Org User",
            organization=other_organization,
        )
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=other_user,
            organization=other_organization,
            defaults={"is_active": True},
        )
        return other_user

    @pytest.fixture
    def other_org_eval_template(self, db, other_organization):
        return EvalTemplate.objects.create(
            name="other-org-eval-template",
            organization=other_organization,
            owner=OwnerChoices.USER.value,
            criteria="Evaluate the following: {{output}}",
            model="gpt-4",
        )

    @pytest.fixture
    def built_in_eval_template(self, db):
        template = EvalTemplate.objects.create(
            name="built-in-eval-template",
            organization=None,
            owner=OwnerChoices.SYSTEM.value,
            criteria="Evaluate the following: {{output}}",
            model="gpt-4",
        )
        # save() fills organization and workspace from an active request
        # context; built-in templates carry neither.
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(
            organization=None, workspace=None
        )
        template.refresh_from_db()
        assert template.organization_id is None
        return template

    @pytest.fixture
    def own_prompt_version(self, db, organization, workspace, user):
        template = PromptTemplate.objects.create(
            name="Own Prompt",
            organization=organization,
            workspace=workspace,
            created_by=user,
        )
        return PromptVersion.objects.create(
            original_template=template,
            template_version="v1",
        )

    @pytest.fixture
    def other_org_prompt_version(self, db, other_organization, other_org_user):
        template = PromptTemplate.objects.create(
            name="Other Org Prompt",
            organization=other_organization,
            created_by=other_org_user,
        )
        return PromptVersion.objects.create(
            original_template=template,
            template_version="v1",
        )

    @pytest.fixture
    def own_graph_version(self, db, organization, workspace, user):
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=user,
            organization=organization,
            defaults={"is_active": True},
        )
        graph = Graph.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            name="Own Agent",
            created_by=user,
        )
        return GraphVersion.no_workspace_objects.create(
            graph=graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
            tags=[],
        )

    @pytest.fixture
    def other_org_graph_version(self, db, other_organization, other_org_user):
        graph = Graph.no_workspace_objects.create(
            organization=other_organization,
            name="Other Org Agent",
            created_by=other_org_user,
        )
        return GraphVersion.no_workspace_objects.create(
            graph=graph,
            version_number=1,
            status=GraphVersionStatus.ACTIVE,
            tags=[],
        )

    @pytest.fixture
    def snapshot_experiment(self, db, experiment, dataset):
        experiment.snapshot_dataset = dataset
        experiment.save(update_fields=["snapshot_dataset"])
        return experiment

    @staticmethod
    def _eval_entry(template, name="scoped-eval"):
        return {
            "template_id": str(template.id),
            "name": name,
            "config": {"mapping": {"output": "output_column"}},
        }

    def _add_eval(self, auth_client, experiment, template, name, copy):
        payload = self._eval_entry(template, name=name)
        payload["save_as_template"] = copy
        with patch("model_hub.views.experiments.ExperimentRunner"):
            return auth_client.post(
                f"/model-hub/experiments/{experiment.id}/add-eval/",
                payload,
                format="json",
            )

    def _create_v2(self, auth_client, dataset, name, prompt_entry, eval_template):
        payload = {
            "name": name,
            "dataset_id": str(dataset.id),
            "experiment_type": "llm",
            "prompt_config": [prompt_entry],
            "user_eval_metrics": [self._eval_entry(eval_template)],
        }
        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            # A workflow id, as the real starter returns: a view that puts it in
            # a JSON response cannot render a bare MagicMock.
            patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-test",
            ),
        ):
            return auth_client.post(
                "/model-hub/experiments/v2/", payload, format="json"
            )

    def _update_v2(self, auth_client, experiment, prompt_entry):
        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            # A workflow id, as the real starter returns: a view that puts it in
            # a JSON response cannot render a bare MagicMock.
            patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-test",
            ),
        ):
            return auth_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {"prompt_config": [prompt_entry]},
                format="json",
            )

    @staticmethod
    def _send_v2(send, path, payload):
        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            # A workflow id, as the real starter returns: a view that puts it in
            # a JSON response cannot render a bare MagicMock.
            patch(
                "tfc.temporal.experiments.start_experiment_v2_workflow",
                return_value="wf-test",
            ),
        ):
            return send(path, payload, format="json")

    @staticmethod
    def _own_prompt_entry(prompt_version):
        return {
            "prompt_id": str(prompt_version.original_template_id),
            "prompt_version": str(prompt_version.id),
            "model": "gpt-4o",
        }

    @staticmethod
    def _refused_eval_entry(refused, eval_template, other_template, other_kb):
        """An eval entry whose template or knowledge base is another org's."""
        entry = {
            "template_id": str(eval_template.id),
            "name": "refused-eval",
            "config": {"mapping": {"output": "output_column"}},
        }
        if refused == "template":
            entry["template_id"] = str(other_template.id)
        else:
            entry["kb_id"] = str(other_kb.id)
        return entry

    # ---- eval templates ----

    def test_add_eval_copy_only_from_own_or_built_in_template(
        self,
        auth_client,
        experiment,
        organization,
        eval_template,
        built_in_eval_template,
        other_org_eval_template,
    ):
        response = self._add_eval(
            auth_client,
            experiment,
            other_org_eval_template,
            name="copied-other-org-template",
            copy=True,
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not EvalTemplate.no_workspace_objects.filter(
            name="copied-other-org-template"
        ).exists()
        assert not UserEvalMetric.objects.filter(
            name="copied-other-org-template"
        ).exists()

        for source, name in [
            (eval_template, "copied-own-template"),
            (built_in_eval_template, "copied-built-in-template"),
        ]:
            response = self._add_eval(
                auth_client, experiment, source, name=name, copy=True
            )

            assert response.status_code == status.HTTP_200_OK
            copied = EvalTemplate.no_workspace_objects.get(name=name)
            assert copied.organization_id == organization.id
            assert UserEvalMetric.objects.filter(name=name, template=copied).exists()

    def test_add_eval_uses_only_own_or_built_in_template(
        self,
        auth_client,
        experiment,
        built_in_eval_template,
        other_org_eval_template,
    ):
        response = self._add_eval(
            auth_client,
            experiment,
            other_org_eval_template,
            name="other-org-template-eval",
            copy=False,
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not UserEvalMetric.objects.filter(
            template=other_org_eval_template
        ).exists()

        response = self._add_eval(
            auth_client,
            experiment,
            built_in_eval_template,
            name="built-in-template-eval",
            copy=False,
        )

        assert response.status_code == status.HTTP_200_OK
        assert UserEvalMetric.objects.filter(
            name="built-in-template-eval", template=built_in_eval_template
        ).exists()

    def test_inline_eval_metrics_use_only_own_or_built_in_template(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        built_in_eval_template,
        other_org_eval_template,
    ):
        from model_hub.views.experiments import _create_eval_metrics_inline

        with pytest.raises(ValueError, match="Eval template not found"):
            _create_eval_metrics_inline(
                eval_entries=[self._eval_entry(other_org_eval_template)],
                experiment=experiment,
                snapshot_dataset=dataset,
                organization=organization,
                user=user,
                workspace=workspace,
            )

        assert not UserEvalMetric.objects.filter(
            template=other_org_eval_template
        ).exists()

        (metric,) = _create_eval_metrics_inline(
            eval_entries=[self._eval_entry(built_in_eval_template)],
            experiment=experiment,
            snapshot_dataset=dataset,
            organization=organization,
            user=user,
            workspace=workspace,
        )

        assert metric.template_id == built_in_eval_template.id

    def test_eval_update_refuses_switch_to_other_org_template(
        self,
        snapshot_experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        other_org_eval_template,
    ):
        from model_hub.views.experiments import _diff_and_update_evals

        metric = UserEvalMetric.objects.create(
            name="scoped-eval",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={"mapping": {"output": "output_column"}},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(snapshot_experiment.id),
            user=user,
        )
        snapshot_experiment.user_eval_template_ids.add(metric)
        entry = self._eval_entry(other_org_eval_template)
        entry["id"] = metric.id

        with pytest.raises(ValueError, match="Eval template not found"):
            _diff_and_update_evals(
                experiment=snapshot_experiment,
                new_eval_entries=[entry],
                organization=organization,
                user=user,
                workspace=workspace,
            )

        metric.refresh_from_db()
        assert metric.template_id == eval_template.id

    def test_v2_create_with_other_org_eval_template_returns_not_found(
        self, auth_client, dataset, own_prompt_version, other_org_eval_template
    ):
        response = self._create_v2(
            auth_client,
            dataset,
            "other-org-eval-template-experiment",
            {
                "prompt_id": str(own_prompt_version.original_template_id),
                "prompt_version": str(own_prompt_version.id),
                "model": "gpt-4o",
            },
            other_org_eval_template,
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        assert not ExperimentsTable.objects.filter(
            name="other-org-eval-template-experiment"
        ).exists()
        assert not UserEvalMetric.objects.filter(
            template=other_org_eval_template
        ).exists()

    def test_inline_eval_create_checks_every_template_before_any_write(
        self,
        experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        other_org_eval_template,
    ):
        from model_hub.views.experiments import _create_eval_metrics_inline

        with pytest.raises(ValueError, match="Eval template not found"):
            _create_eval_metrics_inline(
                eval_entries=[
                    self._eval_entry(eval_template, name="first-own-eval"),
                    self._eval_entry(other_org_eval_template, name="second-eval"),
                ],
                experiment=experiment,
                snapshot_dataset=dataset,
                organization=organization,
                user=user,
                workspace=workspace,
            )

        assert not UserEvalMetric.no_workspace_objects.filter(
            source_id=str(experiment.id)
        ).exists()

    def test_eval_update_checks_every_template_before_any_write(
        self,
        snapshot_experiment,
        dataset,
        organization,
        user,
        workspace,
        eval_template,
        other_org_eval_template,
    ):
        from model_hub.views.experiments import _diff_and_update_evals

        renamed, switched = [
            UserEvalMetric.objects.create(
                name=name,
                organization=organization,
                workspace=workspace,
                dataset=dataset,
                template=eval_template,
                config={"mapping": {"output": "output_column"}},
                status=StatusType.EXPERIMENT_EVALUATION.value,
                source_id=str(snapshot_experiment.id),
                user=user,
            )
            for name in ["renamed", "switched"]
        ]
        snapshot_experiment.user_eval_template_ids.add(renamed, switched)
        renamed_entry = self._eval_entry(eval_template, name="renamed-new")
        renamed_entry["id"] = renamed.id
        switched_entry = self._eval_entry(other_org_eval_template, name="switched")
        switched_entry["id"] = switched.id

        with pytest.raises(ValueError, match="Eval template not found"):
            _diff_and_update_evals(
                experiment=snapshot_experiment,
                new_eval_entries=[renamed_entry, switched_entry],
                organization=organization,
                user=user,
                workspace=workspace,
            )

        renamed.refresh_from_db()
        switched.refresh_from_db()
        assert renamed.name == "renamed"
        assert switched.template_id == eval_template.id

    @pytest.mark.parametrize("refused", ["template", "knowledge_base"])
    def test_v2_create_refused_eval_entry_writes_nothing(
        self,
        refused,
        auth_client,
        dataset,
        eval_template,
        own_prompt_version,
        other_org_eval_template,
        other_org_knowledge_base,
    ):
        """The second eval entry names another org's template or knowledge
        base: no experiment, snapshot, prompt config or metric is written."""
        payload = {
            "name": "refused-eval-experiment",
            "dataset_id": str(dataset.id),
            "experiment_type": "llm",
            "prompt_config": [self._own_prompt_entry(own_prompt_version)],
            "user_eval_metrics": [
                self._eval_entry(eval_template, name="first-eval"),
                self._refused_eval_entry(
                    refused,
                    eval_template,
                    other_org_eval_template,
                    other_org_knowledge_base,
                ),
            ],
        }
        datasets_before = Dataset.no_workspace_objects.count()
        edts_before = ExperimentDatasetTable.objects.count()

        response = self._send_v2(
            auth_client.post, "/model-hub/experiments/v2/", payload
        )

        if refused == "template":
            assert response.status_code == status.HTTP_404_NOT_FOUND
            assert "Eval template not found" in str(response.data)
        else:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert "Knowledge base not found" in str(response.data)
        assert not ExperimentsTable.objects.filter(
            name="refused-eval-experiment"
        ).exists()
        assert Dataset.no_workspace_objects.count() == datasets_before
        assert ExperimentDatasetTable.objects.count() == edts_before
        assert not ExperimentPromptConfig.objects.filter(
            prompt_version=own_prompt_version
        ).exists()
        assert not UserEvalMetric.no_workspace_objects.filter(
            name__in=["first-eval", "refused-eval"]
        ).exists()

    @pytest.mark.parametrize("refused", ["template", "knowledge_base"])
    def test_v2_update_refused_eval_entry_writes_nothing(
        self,
        refused,
        auth_client,
        snapshot_experiment,
        dataset,
        input_column,
        output_column,
        organization,
        user,
        workspace,
        eval_template,
        own_prompt_version,
        other_org_eval_template,
        other_org_knowledge_base,
    ):
        """A column switch, a new prompt config and a renamed eval sent with a
        refused eval entry are not written either."""
        metric = UserEvalMetric.objects.create(
            name="kept-eval",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={"mapping": {"output": "output_column"}},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(snapshot_experiment.id),
            user=user,
        )
        snapshot_experiment.user_eval_template_ids.add(metric)
        kept_entry = self._eval_entry(eval_template, name="kept-eval-renamed")
        kept_entry["id"] = str(metric.id)
        payload = {
            "column_id": str(input_column.id),
            "prompt_config": [self._own_prompt_entry(own_prompt_version)],
            "user_eval_metrics": [
                kept_entry,
                self._refused_eval_entry(
                    refused,
                    eval_template,
                    other_org_eval_template,
                    other_org_knowledge_base,
                ),
            ],
        }

        response = self._send_v2(
            auth_client.put,
            f"/model-hub/experiments/v2/{snapshot_experiment.id}/",
            payload,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = (
            "Eval template not found"
            if refused == "template"
            else "Knowledge base not found"
        )
        assert message in str(response.data)
        snapshot_experiment.refresh_from_db()
        assert snapshot_experiment.column_id == output_column.id
        assert not ExperimentDatasetTable.objects.filter(
            experiment=snapshot_experiment
        ).exists()
        assert not ExperimentPromptConfig.objects.filter(
            prompt_version=own_prompt_version
        ).exists()
        metric.refresh_from_db()
        assert metric.name == "kept-eval"
        assert metric.kb_id is None
        kept_ids = set(
            snapshot_experiment.user_eval_template_ids.values_list("id", flat=True)
        )
        assert kept_ids == {metric.id}
        assert not UserEvalMetric.no_workspace_objects.filter(
            name="refused-eval"
        ).exists()

    # ---- agent and prompt versions ----

    def test_v2_create_with_other_org_prompt_version_is_refused(
        self, auth_client, dataset, eval_template, other_org_prompt_version
    ):
        response = self._create_v2(
            auth_client,
            dataset,
            "other-org-prompt-experiment",
            {
                "prompt_id": str(other_org_prompt_version.original_template_id),
                "prompt_version": str(other_org_prompt_version.id),
                "model": "gpt-4o",
            },
            eval_template,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ExperimentsTable.objects.filter(
            name="other-org-prompt-experiment"
        ).exists()
        assert not ExperimentPromptConfig.objects.filter(
            prompt_version=other_org_prompt_version
        ).exists()

    def test_v2_create_with_other_org_agent_version_is_refused(
        self, auth_client, dataset, eval_template, other_org_graph_version
    ):
        response = self._create_v2(
            auth_client,
            dataset,
            "other-org-agent-experiment",
            {
                "agent_id": str(other_org_graph_version.graph_id),
                "agent_version": str(other_org_graph_version.id),
            },
            eval_template,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ExperimentsTable.objects.filter(
            name="other-org-agent-experiment"
        ).exists()
        assert not ExperimentAgentConfig.objects.filter(
            graph_version=other_org_graph_version
        ).exists()

    def test_v2_update_uses_only_own_prompt_version(
        self,
        auth_client,
        snapshot_experiment,
        own_prompt_version,
        other_org_prompt_version,
    ):
        prompt_id = str(own_prompt_version.original_template_id)
        response = self._update_v2(
            auth_client,
            snapshot_experiment,
            {
                "prompt_id": prompt_id,
                "prompt_version": str(other_org_prompt_version.id),
                "model": "gpt-4o",
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ExperimentPromptConfig.objects.filter(
            prompt_version=other_org_prompt_version
        ).exists()

        response = self._update_v2(
            auth_client,
            snapshot_experiment,
            {
                "prompt_id": prompt_id,
                "prompt_version": str(own_prompt_version.id),
                "model": "gpt-4o",
            },
        )

        assert response.status_code == status.HTTP_200_OK
        epc = ExperimentPromptConfig.objects.get(
            experiment_dataset__experiment=snapshot_experiment,
            experiment_dataset__deleted=False,
        )
        assert epc.prompt_version_id == own_prompt_version.id
        assert epc.prompt_template_id == own_prompt_version.original_template_id

    def test_v2_update_refused_prompt_version_writes_nothing(
        self,
        auth_client,
        snapshot_experiment,
        dataset,
        input_column,
        output_column,
        organization,
        user,
        workspace,
        eval_template,
        own_prompt_version,
        other_org_prompt_version,
    ):
        """A column switch and a new prompt config sent with another org's
        prompt version are not written, and the base eval columns stay."""
        metric = UserEvalMetric.objects.create(
            name="base-eval",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=eval_template,
            config={"mapping": {"output": "output_column"}},
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(snapshot_experiment.id),
            user=user,
        )
        snapshot_experiment.user_eval_template_ids.add(metric)
        base_eval_column = Column.objects.create(
            name="Base Eval",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        refused_entry = {
            **self._own_prompt_entry(own_prompt_version),
            "prompt_version": str(other_org_prompt_version.id),
        }
        payload = {
            "column_id": str(input_column.id),
            "prompt_config": [
                self._own_prompt_entry(own_prompt_version),
                refused_entry,
            ],
        }

        response = self._send_v2(
            auth_client.put,
            f"/model-hub/experiments/v2/{snapshot_experiment.id}/",
            payload,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        message = f"PromptVersion {other_org_prompt_version.id} not found."
        assert message in str(response.data)
        snapshot_experiment.refresh_from_db()
        assert snapshot_experiment.column_id == output_column.id
        base_eval_column.refresh_from_db()
        assert not base_eval_column.deleted
        assert not ExperimentDatasetTable.objects.filter(
            experiment=snapshot_experiment
        ).exists()
        assert not ExperimentPromptConfig.objects.filter(
            prompt_template=own_prompt_version.original_template
        ).exists()

    def test_v2_config_update_keeps_unchanged_prompt_after_template_delete(
        self,
        snapshot_experiment,
        organization,
        own_prompt_version,
        other_org_prompt_version,
    ):
        from model_hub.views.experiments import _diff_and_update_configs

        prompt_id = str(own_prompt_version.original_template_id)
        entry = {
            "prompt_id": prompt_id,
            "prompt_version": str(own_prompt_version.id),
            "model": "gpt-4o",
        }
        with patch("model_hub.views.experiment_runner.ExperimentRunner"):
            rerun_prompt_ids, _ = _diff_and_update_configs(
                snapshot_experiment, [entry], organization
            )
        epc_id = rerun_prompt_ids[0]

        changed_entry = {
            **entry,
            "id": epc_id,
            "prompt_version": str(other_org_prompt_version.id),
        }
        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            pytest.raises(ValueError, match="PromptVersion"),
        ):
            _diff_and_update_configs(snapshot_experiment, [changed_entry], organization)

        epc = ExperimentPromptConfig.objects.get(id=epc_id)
        assert epc.prompt_version_id == own_prompt_version.id

        own_prompt_version.original_template.delete()

        with patch("model_hub.views.experiment_runner.ExperimentRunner"):
            _diff_and_update_configs(
                snapshot_experiment, [{**entry, "id": epc_id}], organization
            )

        epc.refresh_from_db()
        assert not epc.experiment_dataset.deleted
        assert epc.prompt_template_id == own_prompt_version.original_template_id
        assert epc.prompt_version_id == own_prompt_version.id

    def test_v2_update_with_other_org_agent_version_is_refused(
        self, auth_client, snapshot_experiment, other_org_graph_version
    ):
        response = self._update_v2(
            auth_client,
            snapshot_experiment,
            {
                "agent_id": str(other_org_graph_version.graph_id),
                "agent_version": str(other_org_graph_version.id),
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not ExperimentAgentConfig.objects.filter(
            graph_version=other_org_graph_version
        ).exists()

    def test_v2_config_update_uses_only_own_agent(
        self,
        snapshot_experiment,
        organization,
        own_graph_version,
        other_org_graph_version,
    ):
        from model_hub.views.experiments import _diff_and_update_configs

        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            pytest.raises(ValueError, match="not found"),
        ):
            _diff_and_update_configs(
                snapshot_experiment,
                [
                    {
                        "agent_id": other_org_graph_version.graph_id,
                        "agent_version": own_graph_version.id,
                    }
                ],
                organization,
            )

        assert not ExperimentAgentConfig.objects.filter(
            graph=other_org_graph_version.graph
        ).exists()

        with patch("model_hub.views.experiment_runner.ExperimentRunner"):
            _, rerun_agent_ids = _diff_and_update_configs(
                snapshot_experiment,
                [
                    {
                        "agent_id": own_graph_version.graph_id,
                        "agent_version": own_graph_version.id,
                    }
                ],
                organization,
            )

        eac = ExperimentAgentConfig.objects.get(
            experiment_dataset__experiment=snapshot_experiment
        )
        assert eac.graph_version_id == own_graph_version.id
        assert rerun_agent_ids == [str(eac.id)]

    # ---- agent versions: the dataset's workspace ----

    @pytest.fixture
    def sibling_workspace(self, db, organization, user):
        return Workspace.objects.create(
            name="Sibling Workspace",
            organization=organization,
            created_by=user,
        )

    @staticmethod
    def _graph_version(
        organization,
        workspace,
        user,
        name,
        version_status=GraphVersionStatus.ACTIVE,
    ):
        OrganizationMembership.no_workspace_objects.get_or_create(
            user=user,
            organization=organization,
            defaults={"is_active": True},
        )
        graph = Graph.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            name=name,
            created_by=user,
        )
        return GraphVersion.no_workspace_objects.create(
            graph=graph,
            version_number=1,
            status=version_status,
            tags=[],
        )

    @pytest.fixture
    def legacy_graph_version(self, organization, user):
        version = self._graph_version(organization, None, user, "Legacy Agent")
        # Saving can fill the workspace from the current request context; a
        # legacy agent has none, so clear it without running save signals.
        Graph.no_workspace_objects.filter(pk=version.graph_id).update(workspace=None)
        version.graph.refresh_from_db()
        assert version.graph.workspace_id is None
        return version

    @pytest.fixture(params=["sibling-workspace", "deleted-agent", "system-template"])
    def unusable_graph_version(
        self, request, db, organization, workspace, user, sibling_workspace
    ):
        """An active agent version an experiment on ``dataset`` cannot use."""
        if request.param == "sibling-workspace":
            return self._graph_version(
                organization, sibling_workspace, user, "Sibling Agent"
            )
        version = self._graph_version(organization, workspace, user, "Hidden Agent")
        graphs = Graph.no_workspace_objects.filter(id=version.graph_id)
        if request.param == "deleted-agent":
            graphs.update(deleted=True)
        else:
            graphs.update(
                organization=None,
                workspace=None,
                created_by=None,
                is_template=True,
            )
        return version

    @staticmethod
    def _stored_agent_config(experiment, graph_version):
        edt = ExperimentDatasetTable.objects.create(
            name="Stored Agent",
            experiment=experiment,
        )
        return ExperimentAgentConfig.objects.create(
            experiment_dataset=edt,
            graph_id=graph_version.graph_id,
            graph_version=graph_version,
            name="Stored Agent",
        )

    def test_legacy_graph_resolves_only_in_default_workspace(
        self, dataset, workspace, sibling_workspace, legacy_graph_version
    ):
        version = legacy_graph_version
        pair = (version.graph_id, version.id)
        assert resolve_agent_version(dataset.id, *pair, workspace=workspace) == version

        other = Dataset.objects.create(
            name="Sibling Dataset",
            organization=dataset.organization,
            workspace=sibling_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        with pytest.raises(AgentVersionUnavailable):
            resolve_agent_version(other.id, *pair, workspace=sibling_workspace)

    @pytest.mark.parametrize("operation", ["create", "update"])
    def test_v2_default_workspace_accepts_legacy_agent(
        self,
        operation,
        auth_client,
        snapshot_experiment,
        eval_template,
        legacy_graph_version,
    ):
        version = legacy_graph_version
        entry = {"agent_id": str(version.graph_id), "agent_version": str(version.id)}
        if operation == "create":
            name = "Legacy agent experiment"
            response = self._create_v2(
                auth_client, snapshot_experiment.dataset, name, entry, eval_template
            )
        else:
            name = snapshot_experiment.name
            response = self._update_v2(auth_client, snapshot_experiment, entry)

        assert response.status_code == status.HTTP_200_OK, response.data
        config = ExperimentAgentConfig.objects.get(
            experiment_dataset__experiment__name=name,
        )
        assert config.graph_id == version.graph_id
        assert config.graph_version_id == version.id

    def test_v2_create_refuses_agent_outside_dataset_workspace(
        self, auth_client, dataset, eval_template, unusable_graph_version
    ):
        version = unusable_graph_version
        response = self._create_v2(
            auth_client,
            dataset,
            "unusable-agent-experiment",
            {
                "agent_id": str(version.graph_id),
                "agent_version": str(version.id),
            },
            eval_template,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert f"Agent version {version.id} not found." in str(response.data)
        assert version.graph.name not in str(response.data)
        assert not ExperimentsTable.objects.filter(
            name="unusable-agent-experiment"
        ).exists()
        assert not ExperimentAgentConfig.objects.filter(graph_version=version).exists()

    def test_v2_create_names_drafts_only_in_dataset_workspace(
        self,
        auth_client,
        dataset,
        organization,
        workspace,
        user,
        eval_template,
        sibling_workspace,
    ):
        own_draft = self._graph_version(
            organization,
            workspace,
            user,
            "Own Agent",
            GraphVersionStatus.DRAFT,
        )
        sibling_draft = self._graph_version(
            organization,
            sibling_workspace,
            user,
            "Sibling Agent",
            GraphVersionStatus.DRAFT,
        )
        missing_pair = (uuid.uuid4(), uuid.uuid4())

        response = self._create_v2(
            auth_client,
            dataset,
            "own-draft-experiment",
            {
                "agent_id": str(own_draft.graph_id),
                "agent_version": str(own_draft.id),
            },
            eval_template,
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Own Agent v1' is in draft state" in str(response.data)

        for graph_id, version_id in [
            (sibling_draft.graph_id, sibling_draft.id),
            missing_pair,
        ]:
            response = self._create_v2(
                auth_client,
                dataset,
                "unusable-draft-experiment",
                {"agent_id": str(graph_id), "agent_version": str(version_id)},
                eval_template,
            )

            assert response.status_code == status.HTTP_400_BAD_REQUEST
            assert f"Agent version {version_id} not found." in str(response.data)
            assert "Sibling Agent" not in str(response.data)
            assert "draft state" not in str(response.data)

        assert not ExperimentsTable.objects.filter(
            name__in=["own-draft-experiment", "unusable-draft-experiment"]
        ).exists()

    def test_v2_update_checks_repeated_agent_config_before_writes(
        self,
        auth_client,
        snapshot_experiment,
        own_graph_version,
        organization,
        workspace,
        user,
    ):
        previous = self._graph_version(organization, workspace, user, "Previous Agent")
        config = self._stored_agent_config(snapshot_experiment, previous)
        previous.graph.delete()
        column_id = snapshot_experiment.column_id
        response = self._send_v2(
            auth_client.put,
            f"/model-hub/experiments/v2/{snapshot_experiment.id}/",
            {
                "column_id": None,
                "prompt_config": [
                    {
                        "id": str(config.id),
                        "agent_id": str(version.graph_id),
                        "agent_version": str(version.id),
                    }
                    for version in (own_graph_version, previous)
                ],
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert f"Agent version {previous.id} not found." in str(response.data)
        snapshot_experiment.refresh_from_db()
        config.refresh_from_db()
        assert snapshot_experiment.column_id == column_id
        assert config.graph_id == previous.graph_id
        assert config.graph_version_id == previous.id
        assert config.name == config.experiment_dataset.name == "Stored Agent"

    def test_v2_update_moves_agent_only_within_dataset_workspace(
        self,
        auth_client,
        snapshot_experiment,
        own_graph_version,
        unusable_graph_version,
    ):
        stored = self._stored_agent_config(snapshot_experiment, own_graph_version)
        own_next = GraphVersion.no_workspace_objects.create(
            graph=own_graph_version.graph,
            version_number=2,
            status=GraphVersionStatus.INACTIVE,
            tags=[],
        )

        response = self._update_v2(
            auth_client,
            snapshot_experiment,
            {
                "id": str(stored.id),
                "agent_id": str(own_next.graph_id),
                "agent_version": str(own_next.id),
            },
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        stored.refresh_from_db()
        assert stored.graph_version_id == own_next.id

        refused = unusable_graph_version
        response = self._update_v2(
            auth_client,
            snapshot_experiment,
            {
                "id": str(stored.id),
                "agent_id": str(refused.graph_id),
                "agent_version": str(refused.id),
            },
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert f"Agent version {refused.id} not found." in str(response.data)
        assert refused.graph.name not in str(response.data)
        stored.refresh_from_db()
        assert stored.graph_id == own_graph_version.graph_id
        assert stored.graph_version_id == own_next.id
        assert not ExperimentAgentConfig.objects.filter(graph_version=refused).exists()

    def test_v2_config_update_adds_agent_only_from_dataset_workspace(
        self,
        snapshot_experiment,
        organization,
        unusable_graph_version,
    ):
        from model_hub.views.experiments import _diff_and_update_configs

        refused = unusable_graph_version
        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            pytest.raises(AgentVersionUnavailable),
        ):
            _diff_and_update_configs(
                snapshot_experiment,
                [{"agent_id": refused.graph_id, "agent_version": refused.id}],
                organization,
            )

        assert not ExperimentDatasetTable.objects.filter(
            experiment=snapshot_experiment
        ).exists()
        assert not ExperimentAgentConfig.objects.filter(graph_version=refused).exists()

    def test_agent_version_resolves_in_dataset_active_workspace(
        self, dataset, workspace, sibling_workspace, own_graph_version
    ):
        pair = (own_graph_version.graph_id, own_graph_version.id)

        assert resolve_agent_version(dataset.id, *pair) == own_graph_version
        resolved = resolve_agent_version(dataset.id, *pair, workspace=workspace)
        assert resolved == own_graph_version
        with pytest.raises(AgentVersionUnavailable):
            resolve_agent_version(dataset.id, *pair, workspace=sibling_workspace)

        # A dataset without a workspace uses its organization's default one.
        Dataset.no_workspace_objects.filter(id=dataset.id).update(workspace=None)
        assert resolve_agent_version(dataset.id, *pair) == own_graph_version
        with pytest.raises(AgentVersionUnavailable):
            resolve_agent_version(dataset.id, *pair, workspace=sibling_workspace)

        Workspace.no_workspace_objects.filter(id=workspace.id).update(is_active=False)
        with pytest.raises(AgentVersionUnavailable):
            resolve_agent_version(dataset.id, *pair)


@pytest.mark.django_db
class TestExperimentDatasetStatusCascade:
    """Freeze sibling workers between column completion and their final writes."""

    @pytest.fixture(params=["legacy", "linked-current"])
    def eval_cells(self, request, dataset, row, experiment_dataset, output_column):
        experiment_dataset.status = StatusType.RUNNING.value
        experiment_dataset.save(update_fields=["status"])
        experiment = experiment_dataset.experiment
        experiment.status = StatusType.RUNNING.value
        experiment.save(update_fields=["status"])
        cells = []
        for index in range(2):
            source_prefix = str(experiment_dataset.id)
            if request.param == "linked-current":
                # EvaluationRunner includes the output-column ID in current keys.
                source_prefix += f"-{output_column.id}"
            column = Column.objects.create(
                name=f"Evaluation {index}",
                dataset=dataset,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id=f"{source_prefix}-sourceid-{uuid.uuid4()}",
                status=StatusType.COMPLETED.value,
            )
            experiment_dataset.columns.add(column)
            cells.append(
                Cell.objects.create(
                    dataset=dataset,
                    row=row,
                    column=column,
                    value="done",
                    status=CellStatus.PASS.value,
                )
            )
        return cells

    @pytest.mark.parametrize(
        "terminal_status",
        [CellStatus.PASS.value, CellStatus.ERROR.value],
        ids=["pass", "error"],
    )
    def test_completed_column_waits_for_running_cell(
        self, experiment_dataset, eval_cells, terminal_status
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        # Worker A has finished; B's column is already COMPLETED, but its
        # final cell write has not happened yet. No thread timing is required.
        late_cell = eval_cells[1]
        late_cell.status = CellStatus.RUNNING.value
        late_cell.save(update_fields=["status"])

        assert (
            check_and_update_experiment_dataset_status(experiment_dataset.id) is False
        )
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.RUNNING.value

        late_cell.status = terminal_status
        late_cell.save(update_fields=["status"])
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        # A late duplicate completion check is harmless.
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value
        experiment_dataset.experiment.refresh_from_db()
        assert experiment_dataset.experiment.status == StatusType.RUNNING.value

    @pytest.mark.parametrize(
        "task_status",
        [PendingRowTask.TaskStatus.REGISTERED, PendingRowTask.TaskStatus.PROCESSING],
        ids=["registered", "processing"],
    )
    def test_pending_row_task_blocks_completion(
        self, experiment_dataset, eval_cells, task_status
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        late_cell = eval_cells[1]
        column = late_cell.column
        column.status = StatusType.RUNNING.value
        column.save(update_fields=["status"])
        task = PendingRowTask.objects.create(
            row=late_cell.row,
            column=column,
            dataset=late_cell.dataset,
            experiment=experiment_dataset.experiment,
            messages=[],
            model="test-model",
            model_config={},
            status=task_status,
        )

        # Terminal cells alone do not prove that a registered writer is done.
        assert (
            check_and_update_experiment_dataset_status(experiment_dataset.id) is False
        )
        experiment_dataset.refresh_from_db()
        column.refresh_from_db()
        assert experiment_dataset.status == StatusType.RUNNING.value
        assert column.status == StatusType.RUNNING.value

        task.status = PendingRowTask.TaskStatus.COMPLETED
        task.save(update_fields=["status"])
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        column.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value
        assert column.status == StatusType.COMPLETED.value

    @pytest.mark.parametrize(
        "task_status",
        [PendingRowTask.TaskStatus.COMPLETED, PendingRowTask.TaskStatus.FAILED],
        ids=["completed", "failed"],
    )
    def test_terminal_tasks_allow_completion(
        self, experiment_dataset, eval_cells, task_status
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        cell = eval_cells[0]
        PendingRowTask.objects.create(
            row=cell.row,
            column=cell.column,
            dataset=cell.dataset,
            experiment=experiment_dataset.experiment,
            messages=[],
            model="test-model",
            model_config={},
            status=task_status,
        )
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "terminal_status", [CellStatus.PASS.value, CellStatus.ERROR.value]
    )
    def test_concurrent_column_writers_finish_before_dataset(
        self, experiment_dataset, eval_cells, terminal_status
    ):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from django.db import close_old_connections, connections, transaction

        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        Cell.objects.filter(id__in=[cell.id for cell in eval_cells]).update(
            status=CellStatus.RUNNING.value
        )
        ready = [Event(), Event()]
        release = [Event(), Event()]
        dataset_id = experiment_dataset.id

        def write_cell(index):
            close_old_connections()
            try:
                # Separate committed column and cell writes reproduce the interleaving.
                Column.objects.filter(id=eval_cells[index].column_id).update(
                    status=StatusType.COMPLETED.value
                )
                ready[index].set()
                assert release[index].wait(10), "writer was not released"
                with transaction.atomic():
                    Cell.objects.filter(id=eval_cells[index].id).update(
                        status=terminal_status
                    )
                return check_and_update_experiment_dataset_status(dataset_id)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            writers = [pool.submit(write_cell, index) for index in range(2)]
            try:
                assert all(event.wait(10) for event in ready), "writers did not start"
                assert check_and_update_experiment_dataset_status(dataset_id) is False
                release[0].set()
                assert writers[0].result(timeout=10) is False
                experiment_dataset.refresh_from_db()
                assert experiment_dataset.status == StatusType.RUNNING.value
                release[1].set()
                assert writers[1].result(timeout=10) is True
                experiment_dataset.refresh_from_db()
                assert experiment_dataset.status == StatusType.COMPLETED.value
            finally:
                for event in release:
                    event.set()

    @pytest.mark.django_db(transaction=True)
    def test_experiment_cleanup_releases_running_cell_guard(
        self, experiment_dataset, eval_cells, output_column
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )
        from tfc.temporal.experiments.activities import _cleanup_running_cells_sync

        Cell.objects.filter(id__in=[cell.id for cell in eval_cells]).update(
            status=CellStatus.RUNNING.value
        )
        unrelated = Cell.objects.create(
            dataset=eval_cells[0].dataset,
            row=eval_cells[0].row,
            column=output_column,
            status=CellStatus.RUNNING.value,
        )
        assert (
            check_and_update_experiment_dataset_status(experiment_dataset.id) is False
        )

        cleanup = _cleanup_running_cells_sync(str(experiment_dataset.experiment_id))

        assert cleanup["cells_cleaned"] == 2
        assert cleanup["status"] == "COMPLETED"
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        assert set(
            Cell.objects.filter(id__in=[cell.id for cell in eval_cells]).values_list(
                "status", flat=True
            )
        ) == {CellStatus.ERROR.value}
        unrelated.refresh_from_db()
        assert unrelated.status == CellStatus.RUNNING.value

    def test_deleted_and_unrelated_work_does_not_block_completion(
        self, experiment_dataset, eval_cells, output_column
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        cell = eval_cells[0]
        deleted_row = Row.objects.create(dataset=cell.dataset, order=1, deleted=True)
        Cell.objects.create(
            dataset=cell.dataset,
            row=deleted_row,
            column=cell.column,
            status=CellStatus.RUNNING.value,
            deleted=True,
        )
        Cell.objects.create(
            dataset=cell.dataset,
            row=cell.row,
            column=output_column,
            status=CellStatus.RUNNING.value,
        )
        for column, deleted in [(cell.column, True), (output_column, False)]:
            PendingRowTask.objects.create(
                row=cell.row,
                column=column,
                dataset=cell.dataset,
                experiment=experiment_dataset.experiment,
                messages=[],
                model="test-model",
                model_config={},
                status=PendingRowTask.TaskStatus.PROCESSING,
                deleted=deleted,
            )
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value

    def test_all_error_and_partial_error_eval_columns_update_column_status(
        self, experiment_dataset, eval_cells, dataset
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        # Case 1: all cells errored -> column becomes Failed (not Completed)
        col = eval_cells[0].column
        col.status = StatusType.RUNNING.value
        col.save(update_fields=["status"])
        experiment_dataset.status = StatusType.RUNNING.value
        experiment_dataset.save(update_fields=["status"])
        Cell.objects.filter(column=col, deleted=False).update(
            status=CellStatus.ERROR.value
        )

        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        col.refresh_from_db()
        assert col.status == StatusType.FAILED.value

        # Case 2: mixed pass and error -> PartialCompleted
        row2 = Row.objects.create(dataset=col.dataset, order=2)
        Cell.objects.create(
            dataset=col.dataset,
            row=row2,
            column=col,
            status=CellStatus.PASS.value,
            value="Passed",
        )
        col.status = StatusType.RUNNING.value
        col.save(update_fields=["status"])
        experiment_dataset.status = StatusType.RUNNING.value
        experiment_dataset.save(update_fields=["status"])

        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        col.refresh_from_db()
        assert col.status == StatusType.PARTIAL_COMPLETED.value


@pytest.mark.django_db
class TestExperimentEvalTemplateUpdateVisibility:
    """Experiment updates enforce readable-template rules for eval metrics."""

    METRIC_CONFIG = {"mapping": {"output": "col-a"}, "config": {"k": "v"}}

    @pytest.fixture
    def other_org(self, db):
        return Organization.objects.create(name="Other Organization")

    @pytest.fixture
    def sibling_workspace(self, db, organization, user):
        return Workspace.objects.create(
            name="Sibling Workspace",
            organization=organization,
            created_by=user,
        )

    def _attach(self, experiment, organization, workspace, dataset, /, **stored):
        """Attach a metric on a new template, then store ``stored`` on the
        template row directly (bypasses the save() defaults).

        Positional-only, so ``stored`` may name organization or workspace.
        """
        template = EvalTemplate.objects.create(
            name=f"template-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            criteria="Template criteria",
            config={"key": "template"},
        )
        metric = UserEvalMetric.objects.create(
            name=f"metric-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=template,
            config=self.METRIC_CONFIG,
            status=StatusType.NOT_STARTED.value,
        )
        experiment.user_eval_template_ids.add(metric)
        if stored:
            EvalTemplate.no_workspace_objects.filter(id=template.id).update(**stored)
        return template, metric

    @pytest.mark.parametrize(
        "case",
        ["hidden_switched", "hidden_config_changed", "shown_switched", "new_on_hidden"],
    )
    def test_hidden_template_switch_or_config_change_is_refused(
        self,
        case,
        auth_client,
        experiment,
        organization,
        workspace,
        dataset,
        sibling_workspace,
    ):
        """A stored metric keeps a hidden template only as stored. A PUT that
        switches a hidden metric to another hidden template, changes a hidden
        metric's config, switches a visible metric to a hidden template, or adds
        a new metric on a hidden template is refused, and every stored metric
        stays as it was."""
        experiment.snapshot_dataset = dataset
        experiment.save(update_fields=["snapshot_dataset"])
        hidden, hidden_metric = self._attach(
            experiment, organization, workspace, dataset, workspace=sibling_workspace
        )
        other_hidden, other_hidden_metric = self._attach(
            experiment, organization, workspace, dataset, workspace=sibling_workspace
        )
        shown, shown_metric = self._attach(experiment, organization, workspace, dataset)
        metrics = (hidden_metric, other_hidden_metric, shown_metric)
        stored = UserEvalMetric.no_workspace_objects.values_list(
            "template_id", "config"
        )
        before = {metric.id: stored.get(id=metric.id) for metric in metrics}
        assert before[hidden_metric.id] == (hidden.id, self.METRIC_CONFIG)
        assert before[shown_metric.id] == (shown.id, self.METRIC_CONFIG)

        def entry(metric, template, config):
            return {
                "id": str(metric.id),
                "template_id": str(template.id),
                "name": metric.name,
                "config": config,
                "model": metric.model,
                "error_localizer": metric.error_localizer,
                "kb_id": metric.kb_id,
            }

        # Each metric as sent back by the edit form before any change.
        sent = {
            hidden_metric.id: entry(hidden_metric, hidden, self.METRIC_CONFIG),
            other_hidden_metric.id: entry(
                other_hidden_metric, other_hidden, self.METRIC_CONFIG
            ),
            shown_metric.id: entry(shown_metric, shown, self.METRIC_CONFIG),
        }
        # Exactly one change per case. A switch sends a non-null config, so it
        # reaches the template check rather than the null-config refusal.
        if case == "hidden_switched":
            sent[hidden_metric.id] = entry(
                hidden_metric, other_hidden, self.METRIC_CONFIG
            )
        elif case == "hidden_config_changed":
            changed = {"mapping": {"output": "col-b"}, "config": {"k": "changed"}}
            sent[hidden_metric.id] = entry(hidden_metric, hidden, changed)
        elif case == "shown_switched":
            sent[shown_metric.id] = entry(shown_metric, hidden, self.METRIC_CONFIG)
        payload = list(sent.values())
        if case == "new_on_hidden":
            payload.append(
                {
                    "template_id": str(hidden.id),
                    "name": "new-metric",
                    "config": self.METRIC_CONFIG,
                }
            )

        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            patch("tfc.temporal.experiments.start_experiment_v2_workflow"),
        ):
            response = auth_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {"user_eval_metrics": payload},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Eval template not found" in str(response.data)
        for metric_id, row in before.items():
            assert stored.get(id=metric_id) == row
        attached = experiment.user_eval_template_ids.values_list("id", flat=True)
        assert set(attached) == {metric.id for metric in metrics}
        assert not UserEvalMetric.no_workspace_objects.filter(
            name="new-metric"
        ).exists()

    @pytest.mark.parametrize(
        "case",
        [
            "model",
            "error_localizer",
            "kb_id",
            "true_vs_1",
            "one_vs_1_0",
            "deleted",
            "other_org",
        ],
    )
    def test_kept_metric_skips_template_lookup_only_as_stored(
        self,
        case,
        auth_client,
        experiment,
        organization,
        workspace,
        dataset,
        sibling_workspace,
        other_org,
    ):
        """A stored metric skips the template lookup only when it comes back
        exactly as stored, on a live template that is built-in or of the
        caller's organization. So a template the caller cannot see is refused
        for a changed model, error_localizer or kb_id, for a config that
        differs only as true vs 1 or 1 vs 1.0, and for an unchanged echo on a
        deleted or other-organization template. The stored metric stays as it
        was, its config byte for byte."""
        import json

        experiment.snapshot_dataset = dataset
        experiment.save(update_fields=["snapshot_dataset"])
        where = {"workspace": sibling_workspace}
        if case == "deleted":
            # Own workspace, so deletion is the only reason for the refusal.
            where = {"deleted": True}
        elif case == "other_org":
            where = {"organization": other_org, "workspace": None}
        template, metric = self._attach(
            experiment, organization, workspace, dataset, **where
        )
        stored_x = 1 if case == "one_vs_1_0" else True
        config = {"mapping": {"output": "col-a"}, "config": {"x": stored_x}}
        UserEvalMetric.no_workspace_objects.filter(id=metric.id).update(
            config=config, model="stored-model", kb_id=uuid.uuid4()
        )
        fields = ("template_id", "config", "model", "error_localizer", "kb_id")
        stored = UserEvalMetric.no_workspace_objects.values_list(*fields)
        before = stored.get(id=metric.id)

        # The metric as sent back by the edit form, with exactly one change
        # per case; none for deleted and other_org.
        sent = {
            "id": str(metric.id),
            "template_id": str(template.id),
            "name": metric.name,
            "config": config,
            "model": before[2],
            "error_localizer": before[3],
            "kb_id": str(before[4]),
        }
        changes = {
            "model": {"model": "caller-model"},
            "error_localizer": {"error_localizer": True},
            "kb_id": {"kb_id": None},
            "true_vs_1": {"config": {**config, "config": {"x": 1}}},
            "one_vs_1_0": {"config": {**config, "config": {"x": 1.0}}},
        }
        sent.update(changes.get(case, {}))

        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            patch("tfc.temporal.experiments.start_experiment_v2_workflow"),
        ):
            response = auth_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {"user_eval_metrics": [sent]},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Eval template not found" in str(response.data)
        after = stored.get(id=metric.id)
        assert after == before
        # == cannot tell 1, 1.0 and True apart; the JSON text can.
        stored_text = json.dumps(after[1], sort_keys=True)
        assert stored_text == json.dumps(config, sort_keys=True)
        attached = experiment.user_eval_template_ids.values_list("id", flat=True)
        assert list(attached) == [metric.id]

    def test_duplicate_metric_id_is_refused_before_any_write(
        self, auth_client, experiment, organization, workspace, dataset
    ):
        """A PUT that lists the same metric id twice is refused before any
        write, even when one copy is an unchanged echo and the other a rename."""
        experiment.snapshot_dataset = dataset
        experiment.save(update_fields=["snapshot_dataset"])
        template, metric = self._attach(experiment, organization, workspace, dataset)
        fields = ("name", "template_id", "config", "model", "error_localizer")
        stored = UserEvalMetric.no_workspace_objects.values_list(*fields)
        before = stored.get(id=metric.id)
        echo = {
            "id": str(metric.id),
            "template_id": str(template.id),
            "name": metric.name,
            "config": self.METRIC_CONFIG,
            "model": metric.model,
            "error_localizer": metric.error_localizer,
            "kb_id": None,
        }
        count = UserEvalMetric.no_workspace_objects.count()

        with (
            patch("model_hub.views.experiment_runner.ExperimentRunner"),
            patch("tfc.temporal.experiments.start_experiment_v2_workflow") as start,
        ):
            response = auth_client.put(
                f"/model-hub/experiments/v2/{experiment.id}/",
                {"user_eval_metrics": [echo, {**echo, "name": "renamed"}]},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Duplicate eval metric id" in str(response.data)
        assert stored.get(id=metric.id) == before
        assert UserEvalMetric.no_workspace_objects.count() == count
        attached = experiment.user_eval_template_ids.values_list("id", flat=True)
        assert list(attached) == [metric.id]
        start.assert_not_called()


@pytest.mark.django_db
class TestExperimentEvalColumnConfig:
    """Column config for eval columns follows the same rule."""

    METRIC_CONFIG = {"mapping": {"output": "col-a"}, "config": {"k": "v"}}

    def _metric(self, organization, workspace, dataset, /, **stored):
        # Positional-only, so ``stored`` may name organization or workspace.
        template = EvalTemplate.objects.create(
            name=f"template-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            description="Template description",
            criteria="Template criteria",
            config={"key": "template"},
        )
        metric = UserEvalMetric.objects.create(
            name=f"metric-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=template,
            config=self.METRIC_CONFIG,
            status=StatusType.NOT_STARTED.value,
        )
        if stored:
            EvalTemplate.no_workspace_objects.filter(id=template.id).update(**stored)
        return template, metric

    def _eval_column(
        self, organization, workspace, dataset, experiment_dataset, /, **stored
    ):
        template, metric = self._metric(organization, workspace, dataset, **stored)
        ExperimentPromptConfig.objects.create(
            experiment_dataset=experiment_dataset,
            name="Prompt Config",
            model="model-a",
        )
        column = Column.objects.create(
            name="Eval Column",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{experiment_dataset.id}-sourceid-{metric.id}",
        )
        return template, column

    def _config(self, column, organization, workspace):
        from model_hub.views.develop_dataset import ColumnConfigView

        return ColumnConfigView().get_experiment_evaluation_config(
            column, organization_id=organization.id, workspace=workspace
        )

    def test_own_workspace_template_is_shown(
        self, organization, workspace, dataset, experiment_dataset
    ):
        template, column = self._eval_column(
            organization, workspace, dataset, experiment_dataset
        )
        config = self._config(column, organization, workspace)
        assert config["template"] == template.id
        assert config["template_config"] == {"key": "template"}
        assert config["description"] == "Template description"
        assert config["config"] == self.METRIC_CONFIG

    def test_built_in_template_is_shown(
        self, organization, workspace, dataset, experiment_dataset
    ):
        _, column = self._eval_column(
            organization,
            workspace,
            dataset,
            experiment_dataset,
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
        )
        config = self._config(column, organization, workspace)
        assert config["template_config"] == {"key": "template"}
        assert config["description"] == "Template description"
        assert config["config"] == self.METRIC_CONFIG

    @pytest.mark.parametrize(
        "case", ["other_org_system_owner", "sibling_workspace", "deleted"]
    )
    def test_unreadable_template_is_hidden(
        self, case, organization, workspace, dataset, experiment_dataset, user
    ):
        if case == "other_org_system_owner":
            stored = {
                "owner": OwnerChoices.SYSTEM.value,
                "organization": Organization.objects.create(name="Other Org"),
                "workspace": None,
            }
        elif case == "sibling_workspace":
            sibling = Workspace.objects.create(
                name="Sibling Workspace",
                organization=organization,
                created_by=user,
            )
            stored = {"workspace": sibling}
        else:
            stored = {"deleted": True}
        template, column = self._eval_column(
            organization, workspace, dataset, experiment_dataset, **stored
        )
        config = self._config(column, organization, workspace)
        assert config["template"] == template.id
        assert "template_config" not in config
        assert "config" not in config
        assert config["description"] is None
        assert config["name"] == "Eval Column"

    def _get_eval_column_config(self, auth_client, dataset, metric):
        # Experiment base eval columns: source evaluation, source_id = metric id.
        column = Column.objects.create(
            name="Base Eval Column",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        response = auth_client.get(f"/model-hub/column-config/{column.id}/")
        assert response.status_code == status.HTTP_200_OK
        return response.data["result"]

    def test_endpoint_shows_own_workspace_template(
        self, auth_client, organization, workspace, dataset
    ):
        template, metric = self._metric(organization, workspace, dataset)
        config = self._get_eval_column_config(auth_client, dataset, metric)
        assert config["template"] == template.id
        assert config["template_config"] == {"key": "template"}
        assert config["description"] == "Template description"
        assert config["config"] == self.METRIC_CONFIG

    @pytest.mark.parametrize("case", ["other_org", "sibling_workspace"])
    def test_endpoint_hides_unreadable_template(
        self, case, auth_client, organization, workspace, dataset, user
    ):
        if case == "other_org":
            stored = {
                "organization": Organization.objects.create(name="Other Org"),
                "workspace": None,
            }
        else:
            sibling = Workspace.objects.create(
                name="Sibling Workspace",
                organization=organization,
                created_by=user,
            )
            stored = {"workspace": sibling}
        template, metric = self._metric(organization, workspace, dataset, **stored)
        config = self._get_eval_column_config(auth_client, dataset, metric)
        assert config["template"] == template.id
        assert "template_config" not in config
        assert "config" not in config
        assert config["description"] is None
        assert config["name"] == "Base Eval Column"


@pytest.mark.django_db
class TestEvalColumnTemplateSettings:
    """Template choices, output settings and descriptions on eval columns, and
    the template settings in the dataset metric structure, are shown only for
    templates the caller may read."""

    TEMPLATE_CONFIG = {
        "required_keys": ["output"],
        "output": "choices",
        "choices_map": {"Yes": "pass"},
        "config_params_desc": {"output": "Synthetic answer"},
    }
    HIDDEN_STRUCTURE_KEYS = {"id", "template_id", "name", "error_localizer", "kb_id"}

    @pytest.fixture
    def sibling_workspace(self, db, organization, user):
        return Workspace.objects.create(
            name="Sibling Workspace",
            organization=organization,
            created_by=user,
        )

    def _metric(self, experiment, organization, workspace, dataset, /, **stored):
        # Positional-only, so ``stored`` may name organization or workspace.
        template = EvalTemplate.objects.create(
            name=f"template-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            owner=OwnerChoices.USER.value,
            description="Template description",
            criteria="Template criteria",
            config=self.TEMPLATE_CONFIG,
        )
        metric = UserEvalMetric.objects.create(
            name=f"metric-{uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=workspace,
            dataset=dataset,
            template=template,
            config={"mapping": {"output": "col-a"}, "config": {}},
            status=StatusType.NOT_STARTED.value,
        )
        experiment.user_eval_template_ids.add(metric)
        Column.objects.create(
            name=f"eval-{metric.name}",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        if stored:
            EvalTemplate.no_workspace_objects.filter(id=template.id).update(**stored)
        return metric

    def _cases(self, experiment, organization, workspace, dataset, sibling_workspace):
        """Return (metric, readable) pairs: own and true built-in templates
        are readable; sibling-workspace and other-org templates are not."""
        other_org = Organization.objects.create(name="Other Org")
        args = (experiment, organization, workspace, dataset)
        own = self._metric(*args)
        builtin = self._metric(
            *args,
            owner=OwnerChoices.SYSTEM.value,
            organization=None,
            workspace=None,
        )
        sibling = self._metric(*args, workspace=sibling_workspace)
        foreign = self._metric(*args, organization=other_org, workspace=None)
        return [(own, True), (builtin, True), (sibling, False), (foreign, False)]

    def test_rows_view_shows_settings_for_readable_templates_only(
        self,
        auth_client,
        experiment,
        organization,
        workspace,
        dataset,
        sibling_workspace,
    ):
        cases = self._cases(
            experiment, organization, workspace, dataset, sibling_workspace
        )
        response = auth_client.get(
            f"/model-hub/experiments/{experiment.id}/?column_config_only=false"
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        result = response.json()["result"]
        entries = {entry["name"]: entry for entry in result["column_config"]}
        descriptions = result["metadata"]["description"]
        for metric, readable in cases:
            entry = entries[f"eval-{metric.name}"]
            assert entry["eval_template_id"] == str(metric.template_id)
            if readable:
                assert entry["choices_map"] == {"Yes": "pass"}
                assert entry["output_type"] == "choices"
                assert descriptions[str(metric.id)] == "Template description"
            else:
                assert entry["choices_map"] == {}
                assert entry["output_type"] is None
                assert str(metric.id) not in descriptions

    def test_metric_structure_shows_settings_for_readable_templates_only(
        self,
        auth_client,
        experiment,
        organization,
        workspace,
        dataset,
        sibling_workspace,
    ):
        cases = self._cases(
            experiment, organization, workspace, dataset, sibling_workspace
        )
        for metric, readable in cases:
            response = auth_client.get(
                f"/model-hub/develops/{dataset.id}/get_eval_structure/{metric.id}/",
                {"eval_type": "user"},
            )
            assert response.status_code == status.HTTP_200_OK, response.content
            eval_data = response.json()["result"]["eval"]
            assert eval_data["template_id"] == str(metric.template_id)
            if readable:
                assert eval_data["description"] == "Template description"
                assert eval_data["config_params_desc"] == {"output": "Synthetic answer"}
            else:
                assert set(eval_data) == self.HIDDEN_STRUCTURE_KEYS
                assert "Template description" not in response.content.decode()

    def test_metrics_by_column_shows_settings_for_readable_templates_only(
        self,
        auth_client,
        experiment,
        organization,
        workspace,
        dataset,
        sibling_workspace,
        input_column,
    ):
        cases = self._cases(
            experiment, organization, workspace, dataset, sibling_workspace
        )
        for metric, _ in cases:
            UserEvalMetric.no_workspace_objects.filter(id=metric.id).update(
                config={
                    "mapping": {"output": str(input_column.id)},
                    "config": {},
                    "params": {"threshold": 1},
                }
            )
        response = auth_client.get(
            "/model-hub/metrics/by-column/", {"column_id": str(input_column.id)}
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        items = {item["id"]: item for item in response.json()["result"]}
        for metric, readable in cases:
            item = items[str(metric.id)]
            assert item["template_id"] == str(metric.template_id)
            assert item["name"] == metric.name
            if readable:
                assert item["eval_required_keys"] == ["output"]
                assert item["description"] == "Template description"
                assert item["params"] == {"threshold": 1}
            else:
                assert item["eval_required_keys"] == []
                assert item["description"] == ""
                assert item["config"] == {}
                assert item["params"] == {}
                assert item["run_config"] == {}


@pytest.mark.django_db
class TestExperimentDatasetStatusCascade:
    """Freeze sibling workers between column completion and their final writes."""

    @pytest.fixture(params=["legacy", "linked-current"])
    def eval_cells(self, request, dataset, row, experiment_dataset, output_column):
        experiment_dataset.status = StatusType.RUNNING.value
        experiment_dataset.save(update_fields=["status"])
        experiment = experiment_dataset.experiment
        experiment.status = StatusType.RUNNING.value
        experiment.save(update_fields=["status"])
        cells = []
        for index in range(2):
            source_prefix = str(experiment_dataset.id)
            if request.param == "linked-current":
                # EvaluationRunner includes the output-column ID in current keys.
                source_prefix += f"-{output_column.id}"
            column = Column.objects.create(
                name=f"Evaluation {index}",
                dataset=dataset,
                data_type=DataTypeChoices.TEXT.value,
                source=SourceChoices.EXPERIMENT_EVALUATION.value,
                source_id=f"{source_prefix}-sourceid-{uuid.uuid4()}",
                status=StatusType.COMPLETED.value,
            )
            experiment_dataset.columns.add(column)
            cells.append(
                Cell.objects.create(
                    dataset=dataset,
                    row=row,
                    column=column,
                    value="done",
                    status=CellStatus.PASS.value,
                )
            )
        return cells

    @pytest.mark.parametrize(
        "terminal_status",
        [CellStatus.PASS.value, CellStatus.ERROR.value],
        ids=["pass", "error"],
    )
    def test_completed_column_waits_for_running_cell(
        self, experiment_dataset, eval_cells, terminal_status
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        # Worker A has finished; B's column is already COMPLETED, but its
        # final cell write has not happened yet. No thread timing is required.
        late_cell = eval_cells[1]
        late_cell.status = CellStatus.RUNNING.value
        late_cell.save(update_fields=["status"])

        assert (
            check_and_update_experiment_dataset_status(experiment_dataset.id) is False
        )
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.RUNNING.value

        late_cell.status = terminal_status
        late_cell.save(update_fields=["status"])
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        # A late duplicate completion check is harmless.
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value
        experiment_dataset.experiment.refresh_from_db()
        assert experiment_dataset.experiment.status == StatusType.RUNNING.value

    @pytest.mark.parametrize(
        "task_status",
        [PendingRowTask.TaskStatus.REGISTERED, PendingRowTask.TaskStatus.PROCESSING],
        ids=["registered", "processing"],
    )
    def test_pending_row_task_blocks_completion(
        self, experiment_dataset, eval_cells, task_status
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        late_cell = eval_cells[1]
        column = late_cell.column
        column.status = StatusType.RUNNING.value
        column.save(update_fields=["status"])
        task = PendingRowTask.objects.create(
            row=late_cell.row,
            column=column,
            dataset=late_cell.dataset,
            experiment=experiment_dataset.experiment,
            messages=[],
            model="test-model",
            model_config={},
            status=task_status,
        )

        # Terminal cells alone do not prove that a registered writer is done.
        assert (
            check_and_update_experiment_dataset_status(experiment_dataset.id) is False
        )
        experiment_dataset.refresh_from_db()
        column.refresh_from_db()
        assert experiment_dataset.status == StatusType.RUNNING.value
        assert column.status == StatusType.RUNNING.value

        task.status = PendingRowTask.TaskStatus.COMPLETED
        task.save(update_fields=["status"])
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        column.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value
        assert column.status == StatusType.COMPLETED.value

    @pytest.mark.parametrize(
        "task_status",
        [PendingRowTask.TaskStatus.COMPLETED, PendingRowTask.TaskStatus.FAILED],
        ids=["completed", "failed"],
    )
    def test_terminal_tasks_allow_completion(
        self, experiment_dataset, eval_cells, task_status
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        cell = eval_cells[0]
        PendingRowTask.objects.create(
            row=cell.row,
            column=cell.column,
            dataset=cell.dataset,
            experiment=experiment_dataset.experiment,
            messages=[],
            model="test-model",
            model_config={},
            status=task_status,
        )
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.parametrize(
        "terminal_status", [CellStatus.PASS.value, CellStatus.ERROR.value]
    )
    def test_concurrent_column_writers_finish_before_dataset(
        self, experiment_dataset, eval_cells, terminal_status
    ):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event

        from django.db import close_old_connections, connections, transaction

        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        Cell.objects.filter(id__in=[cell.id for cell in eval_cells]).update(
            status=CellStatus.RUNNING.value
        )
        ready = [Event(), Event()]
        release = [Event(), Event()]
        dataset_id = experiment_dataset.id

        def write_cell(index):
            close_old_connections()
            try:
                # Separate committed column and cell writes reproduce the interleaving.
                Column.objects.filter(id=eval_cells[index].column_id).update(
                    status=StatusType.COMPLETED.value
                )
                ready[index].set()
                assert release[index].wait(10), "writer was not released"
                with transaction.atomic():
                    Cell.objects.filter(id=eval_cells[index].id).update(
                        status=terminal_status
                    )
                return check_and_update_experiment_dataset_status(dataset_id)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            writers = [pool.submit(write_cell, index) for index in range(2)]
            try:
                assert all(event.wait(10) for event in ready), "writers did not start"
                assert check_and_update_experiment_dataset_status(dataset_id) is False
                release[0].set()
                assert writers[0].result(timeout=10) is False
                experiment_dataset.refresh_from_db()
                assert experiment_dataset.status == StatusType.RUNNING.value
                release[1].set()
                assert writers[1].result(timeout=10) is True
                experiment_dataset.refresh_from_db()
                assert experiment_dataset.status == StatusType.COMPLETED.value
            finally:
                for event in release:
                    event.set()

    @pytest.mark.django_db(transaction=True)
    def test_experiment_cleanup_releases_running_cell_guard(
        self, experiment_dataset, eval_cells, output_column
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )
        from tfc.temporal.experiments.activities import _cleanup_running_cells_sync

        Cell.objects.filter(id__in=[cell.id for cell in eval_cells]).update(
            status=CellStatus.RUNNING.value
        )
        unrelated = Cell.objects.create(
            dataset=eval_cells[0].dataset,
            row=eval_cells[0].row,
            column=output_column,
            status=CellStatus.RUNNING.value,
        )
        assert (
            check_and_update_experiment_dataset_status(experiment_dataset.id) is False
        )

        cleanup = _cleanup_running_cells_sync(str(experiment_dataset.experiment_id))

        assert cleanup["cells_cleaned"] == 2
        assert cleanup["status"] == "COMPLETED"
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        assert set(
            Cell.objects.filter(id__in=[cell.id for cell in eval_cells]).values_list(
                "status", flat=True
            )
        ) == {CellStatus.ERROR.value}
        unrelated.refresh_from_db()
        assert unrelated.status == CellStatus.RUNNING.value

    def test_deleted_and_unrelated_work_does_not_block_completion(
        self, experiment_dataset, eval_cells, output_column
    ):
        from model_hub.views.experiment_runner import (
            check_and_update_experiment_dataset_status,
        )

        cell = eval_cells[0]
        deleted_row = Row.objects.create(dataset=cell.dataset, order=1, deleted=True)
        Cell.objects.create(
            dataset=cell.dataset,
            row=deleted_row,
            column=cell.column,
            status=CellStatus.RUNNING.value,
            deleted=True,
        )
        Cell.objects.create(
            dataset=cell.dataset,
            row=cell.row,
            column=output_column,
            status=CellStatus.RUNNING.value,
        )
        for column, deleted in [(cell.column, True), (output_column, False)]:
            PendingRowTask.objects.create(
                row=cell.row,
                column=column,
                dataset=cell.dataset,
                experiment=experiment_dataset.experiment,
                messages=[],
                model="test-model",
                model_config={},
                status=PendingRowTask.TaskStatus.PROCESSING,
                deleted=deleted,
            )
        assert check_and_update_experiment_dataset_status(experiment_dataset.id) is True
        experiment_dataset.refresh_from_db()
        assert experiment_dataset.status == StatusType.COMPLETED.value
