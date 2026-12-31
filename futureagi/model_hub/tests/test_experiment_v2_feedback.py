"""
Test cases for Experiment V2 Feedback API endpoints.

Run with: pytest model_hub/tests/test_experiment_v2_feedback.py -v
"""

import threading
import uuid
from unittest.mock import MagicMock, patch

import pytest
from django.conf import settings
from django.db import connections
from rest_framework import status

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
from agentic_eval.core.embeddings.embedding_manager import EmbeddingManager
from model_hub.models.choices import (
    CellStatus,
    DatasetSourceChoices,
    DataTypeChoices,
    FeedbackSourceChoices,
    OwnerChoices,
    SourceChoices,
    StatusType,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.models.evals_metric import EvalTemplate, Feedback, UserEvalMetric
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentsTable,
)

# ==================== Fixtures ====================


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
    settings.CURRENT_WORKSPACE = workspace
    settings.ORGANIZATION = user.organization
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
def snapshot_dataset(db, organization, workspace):
    ds = Dataset.objects.create(
        name="Snapshot Dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    ds.column_order = []
    ds.save()
    return ds


@pytest.fixture
def experiment(db, dataset, snapshot_dataset):
    return ExperimentsTable.objects.create(
        name="Test Experiment",
        dataset=dataset,
        snapshot_dataset=snapshot_dataset,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def output_column(db, snapshot_dataset):
    return Column.objects.create(
        name="Output Column",
        dataset=snapshot_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT.value,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def experiment_dataset(db, experiment, output_column):
    edt = ExperimentDatasetTable.objects.create(
        name="Experiment Dataset",
        status=StatusType.COMPLETED.value,
        experiment=experiment,
    )
    edt.columns.add(output_column)
    return edt


@pytest.fixture
def eval_template(db, organization):
    return EvalTemplate.objects.create(
        name="test-eval-template",
        description="A test evaluation template",
        organization=organization,
        owner=OwnerChoices.USER.value,
        config={"output": "Pass/Fail", "eval_type_id": "test_eval_type"},
    )


@pytest.fixture
def eval_template_choices(db, organization):
    return EvalTemplate.objects.create(
        name="test-eval-template-choices",
        description="A choices evaluation template",
        organization=organization,
        owner=OwnerChoices.USER.value,
        config={"output": "choices", "eval_type_id": "test_eval_type"},
        choices=["Good", "Bad", "Neutral"],
        multi_choice=True,
    )


@pytest.fixture
def eval_template_choice_scores(db, organization):
    return EvalTemplate.objects.create(
        name="test-eval-template-choice-scores",
        description="A scoring template with a choice→score map",
        organization=organization,
        owner=OwnerChoices.USER.value,
        config={"output": "score", "eval_type_id": "test_eval_type"},
        choice_scores={"Yes": 1.0, "Maybe": 0.5, "No": 0.0},
    )


@pytest.fixture
def user_eval_metric_choice_scores(
    db, organization, workspace, dataset, eval_template_choice_scores
):
    return UserEvalMetric.objects.create(
        name="Test Eval Metric Choice Scores",
        organization=organization,
        workspace=workspace,
        template=eval_template_choice_scores,
        dataset=dataset,
        config={"mapping": {}},
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def user_eval_metric(db, organization, workspace, dataset, eval_template):
    return UserEvalMetric.objects.create(
        name="Test Eval Metric",
        organization=organization,
        workspace=workspace,
        template=eval_template,
        dataset=dataset,
        config={"mapping": {}},
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def user_eval_metric_choices(
    db, organization, workspace, dataset, eval_template_choices
):
    return UserEvalMetric.objects.create(
        name="Test Eval Metric Choices",
        organization=organization,
        workspace=workspace,
        template=eval_template_choices,
        dataset=dataset,
        config={
            "mapping": {},
            "config": {"choices": ["A", "B", "C"], "multi_choice": True},
        },
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def row(db, snapshot_dataset):
    return Row.objects.create(dataset=snapshot_dataset, order=0)


@pytest.fixture
def input_column(db, snapshot_dataset):
    return Column.objects.create(
        name="Input Column",
        dataset=snapshot_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.OTHERS.value,
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def input_cell(db, snapshot_dataset, input_column, row):
    return Cell.objects.create(
        dataset=snapshot_dataset,
        column=input_column,
        row=row,
        value="test input value",
        status=CellStatus.PASS.value,
    )


@pytest.fixture
def eval_column_per_edt(
    db, snapshot_dataset, experiment_dataset, user_eval_metric, output_column
):
    """Per-EDT eval column with source_id = {edt_id}-{col_id}-sourceid-{metric_id}"""
    source_id = (
        f"{experiment_dataset.id}-{output_column.id}-sourceid-{user_eval_metric.id}"
    )
    col = Column.objects.create(
        name="Per-EDT Eval Column",
        dataset=snapshot_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EXPERIMENT_EVALUATION.value,
        source_id=source_id,
        status=StatusType.COMPLETED.value,
    )
    experiment_dataset.columns.add(col)
    return col


@pytest.fixture
def eval_column_base(db, snapshot_dataset, user_eval_metric):
    """Base eval column with source_id = str(metric_id)"""
    return Column.objects.create(
        name="Base Eval Column",
        dataset=snapshot_dataset,
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(user_eval_metric.id),
        status=StatusType.COMPLETED.value,
    )


@pytest.fixture
def eval_cell_per_edt(db, snapshot_dataset, eval_column_per_edt, row):
    return Cell.objects.create(
        dataset=snapshot_dataset,
        column=eval_column_per_edt,
        row=row,
        value="Passed",
        status=CellStatus.PASS.value,
    )


@pytest.fixture
def eval_cell_base(db, snapshot_dataset, eval_column_base, row):
    return Cell.objects.create(
        dataset=snapshot_dataset,
        column=eval_column_base,
        row=row,
        value="Passed",
        status=CellStatus.PASS.value,
    )


@pytest.fixture
def feedback_per_edt(
    db, organization, user, eval_column_per_edt, user_eval_metric, row
):
    return Feedback.objects.create(
        source=FeedbackSourceChoices.EXPERIMENT.value,
        source_id=str(eval_column_per_edt.id),
        user_eval_metric=user_eval_metric,
        value="Failed",
        explanation="The model hallucinated",
        user=user,
        row_id=str(row.id),
        organization=organization,
    )


@pytest.fixture
def feedback_base(db, organization, user, eval_column_base, user_eval_metric, row):
    return Feedback.objects.create(
        source=FeedbackSourceChoices.EXPERIMENT.value,
        source_id=str(eval_column_base.id),
        user_eval_metric=user_eval_metric,
        value="Failed",
        explanation="Incorrect evaluation",
        user=user,
        row_id=str(row.id),
        organization=organization,
    )


@pytest.fixture
def experiment_with_evals(experiment, user_eval_metric):
    experiment.user_eval_template_ids.add(user_eval_metric)
    return experiment


# ==================== Helper ====================

BASE_URL = "/model-hub/experiments/v2"


def url(experiment_id, path=""):
    return f"{BASE_URL}/{experiment_id}/feedback/{path}"


# ==================== GetTemplate Tests ====================


@pytest.mark.django_db
class TestExperimentFeedbackGetTemplateV2:
    def test_get_template_success_pass_fail(
        self, auth_client, experiment_with_evals, user_eval_metric
    ):
        response = auth_client.get(
            url(experiment_with_evals.id, "get-template/"),
            {"user_eval_metric_id": str(user_eval_metric.id)},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()["result"]
        assert data["output_type"] == "Pass/Fail"
        assert data["choices"] == ["Passed", "Failed"]
        assert data["eval_name"] == "test-eval-template"
        assert data["user_eval_name"] == "Test Eval Metric"

    def test_get_template_success_choices(
        self, auth_client, experiment, user_eval_metric_choices
    ):
        experiment.user_eval_template_ids.add(user_eval_metric_choices)
        response = auth_client.get(
            url(experiment.id, "get-template/"),
            {"user_eval_metric_id": str(user_eval_metric_choices.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["output_type"] == "choices"
        assert data["choices"] == ["A", "B", "C"]
        assert data["multi_choice"] is True

    def test_get_template_multi_choice_ignores_metric_side_override(
        self,
        auth_client,
        experiment,
        eval_template_choices,
        dataset,
        organization,
        workspace,
    ):
        # Metric-side multi_choice override is ignored; the template's
        # canonical direct field is the single source of truth.
        metric = UserEvalMetric.objects.create(
            name="Tone-like Metric",
            organization=organization,
            workspace=workspace,
            template=eval_template_choices,
            dataset=dataset,
            config={"config": {"multi_choice": False}},
            status=StatusType.COMPLETED.value,
        )
        experiment.user_eval_template_ids.add(metric)

        response = auth_client.get(
            url(experiment.id, "get-template/"),
            {"user_eval_metric_id": str(metric.id)},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()["result"]
        assert data["multi_choice"] is True
        assert data["choices"] == eval_template_choices.choices

    def test_get_template_returns_choice_scores_when_defined(
        self, auth_client, experiment, user_eval_metric_choice_scores
    ):
        experiment.user_eval_template_ids.add(user_eval_metric_choice_scores)
        response = auth_client.get(
            url(experiment.id, "get-template/"),
            {"user_eval_metric_id": str(user_eval_metric_choice_scores.id)},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()["result"]
        assert data["choice_scores"] == {"Yes": 1.0, "Maybe": 0.5, "No": 0.0}

    def test_get_template_returns_null_choice_scores_when_absent(
        self, auth_client, experiment_with_evals, user_eval_metric
    ):
        response = auth_client.get(
            url(experiment_with_evals.id, "get-template/"),
            {"user_eval_metric_id": str(user_eval_metric.id)},
        )
        assert response.status_code == status.HTTP_200_OK, response.json()
        data = response.json()["result"]
        assert data["choice_scores"] is None

    def test_get_template_missing_metric_id(self, auth_client, experiment):
        response = auth_client.get(url(experiment.id, "get-template/"))
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_template_invalid_metric_id(self, auth_client, experiment):
        response = auth_client.get(
            url(experiment.id, "get-template/"),
            {"user_eval_metric_id": str(uuid.uuid4())},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_template_rejects_metric_not_attached_to_experiment(
        self, auth_client, experiment, user_eval_metric
    ):
        response = auth_client.get(
            url(experiment.id, "get-template/"),
            {"user_eval_metric_id": str(user_eval_metric.id)},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_template_nonexistent_experiment(self, auth_client):
        response = auth_client.get(
            url(uuid.uuid4(), "get-template/"),
            {"user_eval_metric_id": str(uuid.uuid4())},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_template_cross_org_experiment(self, auth_client, snapshot_dataset):
        other_org = Organization.objects.create(name="Other Org")
        other_ds = Dataset.objects.create(
            name="Other Dataset",
            organization=other_org,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_exp = ExperimentsTable.objects.create(
            name="Other Experiment",
            dataset=other_ds,
            snapshot_dataset=snapshot_dataset,
            status=StatusType.COMPLETED.value,
        )
        response = auth_client.get(
            url(other_exp.id, "get-template/"),
            {"user_eval_metric_id": str(uuid.uuid4())},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_template_rejects_other_org_metric(
        self, auth_client, experiment, snapshot_dataset
    ):
        other_org = Organization.objects.create(name="Other Org Metric")
        other_template = EvalTemplate.objects.create(
            name="other-org-eval-template",
            description="A different org template",
            organization=other_org,
            owner=OwnerChoices.USER.value,
            config={"output": "Pass/Fail", "eval_type_id": "test_eval_type"},
        )
        other_metric = UserEvalMetric.objects.create(
            name="Other Org Metric",
            organization=other_org,
            template=other_template,
            dataset=snapshot_dataset,
            config={"mapping": {}},
            status=StatusType.COMPLETED.value,
        )

        response = auth_client.get(
            url(experiment.id, "get-template/"),
            {"user_eval_metric_id": str(other_metric.id)},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


# ==================== Create Tests ====================


@pytest.mark.django_db
class TestExperimentFeedbackCreateV2:
    def test_create_feedback_success(
        self,
        auth_client,
        experiment_with_evals,
        user_eval_metric,
        eval_column_per_edt,
        row,
    ):
        response = auth_client.post(
            url(experiment_with_evals.id),
            {
                "source": FeedbackSourceChoices.EXPERIMENT.value,
                "source_id": str(eval_column_per_edt.id),
                "user_eval_metric": str(user_eval_metric.id),
                "value": "Failed",
                "explanation": "Wrong answer",
                "row_id": str(row.id),
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert "id" in data

        # Verify feedback was created
        feedback = Feedback.objects.get(id=data["id"])
        assert feedback.source == FeedbackSourceChoices.EXPERIMENT.value
        assert feedback.value == "Failed"

    def test_create_feedback_source_is_experiment(
        self,
        auth_client,
        experiment_with_evals,
        user_eval_metric,
        eval_column_per_edt,
        row,
    ):
        response = auth_client.post(
            url(experiment_with_evals.id),
            {
                "source": FeedbackSourceChoices.EXPERIMENT.value,
                "source_id": str(eval_column_per_edt.id),
                "user_eval_metric": str(user_eval_metric.id),
                "value": "Passed",
                "row_id": str(row.id),
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        feedback = Feedback.objects.get(id=response.json()["result"]["id"])
        assert feedback.source == "experiment"

    def test_create_feedback_invalid_data(self, auth_client, experiment):
        response = auth_client.post(
            url(experiment.id),
            {"source": "invalid_source"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_feedback_nonexistent_experiment(self, auth_client):
        response = auth_client.post(
            url(uuid.uuid4()),
            {"source": "experiment", "value": "test"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_feedback_cross_org_experiment(self, auth_client, snapshot_dataset):
        other_org = Organization.objects.create(name="Other Org 2")
        other_ds = Dataset.objects.create(
            name="Other Dataset 2",
            organization=other_org,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_exp = ExperimentsTable.objects.create(
            name="Other Experiment 2",
            dataset=other_ds,
            snapshot_dataset=snapshot_dataset,
            status=StatusType.COMPLETED.value,
        )
        response = auth_client.post(
            url(other_exp.id),
            {"source": "experiment", "value": "test"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_create_feedback_rejects_source_column_outside_snapshot(
        self,
        auth_client,
        experiment_with_evals,
        dataset,
        user_eval_metric,
        row,
    ):
        outside_column = Column.objects.create(
            name="Outside Column",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            status=StatusType.COMPLETED.value,
        )

        response = auth_client.post(
            url(experiment_with_evals.id),
            {
                "source": FeedbackSourceChoices.EXPERIMENT.value,
                "source_id": str(outside_column.id),
                "user_eval_metric": str(user_eval_metric.id),
                "value": "Failed",
                "explanation": "Wrong snapshot",
                "row_id": str(row.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Feedback.objects.filter(explanation="Wrong snapshot").exists()

    def test_create_feedback_rejects_metric_not_attached_to_experiment(
        self, auth_client, experiment, user_eval_metric, eval_column_per_edt, row
    ):
        response = auth_client.post(
            url(experiment.id),
            {
                "source": FeedbackSourceChoices.EXPERIMENT.value,
                "source_id": str(eval_column_per_edt.id),
                "user_eval_metric": str(user_eval_metric.id),
                "value": "Failed",
                "explanation": "Detached metric",
                "row_id": str(row.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Feedback.objects.filter(explanation="Detached metric").exists()

    def test_create_feedback_rejects_non_eval_source_column_in_snapshot(
        self,
        auth_client,
        experiment_with_evals,
        user_eval_metric,
        input_column,
        row,
    ):
        response = auth_client.post(
            url(experiment_with_evals.id),
            {
                "source": FeedbackSourceChoices.EXPERIMENT.value,
                "source_id": str(input_column.id),
                "user_eval_metric": str(user_eval_metric.id),
                "value": "Failed",
                "explanation": "Input column feedback",
                "row_id": str(row.id),
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Feedback.objects.filter(explanation="Input column feedback").exists()


# ==================== Details Tests ====================


@pytest.mark.django_db
class TestExperimentFeedbackDetailsV2:
    def test_get_details_with_metric_and_row(
        self,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        row,
    ):
        response = auth_client.get(
            url(experiment_with_evals.id, "get-feedback-details/"),
            {
                "user_eval_metric_id": str(user_eval_metric.id),
                "row_id": str(row.id),
            },
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["total_count"] == 1
        assert data["feedback"][0]["value"] == "Failed"
        assert data["feedback"][0]["comment"] == "The model hallucinated"

    def test_get_details_metric_only(
        self, auth_client, experiment_with_evals, feedback_per_edt, user_eval_metric
    ):
        response = auth_client.get(
            url(experiment_with_evals.id, "get-feedback-details/"),
            {"user_eval_metric_id": str(user_eval_metric.id)},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["total_count"] >= 1

    def test_get_details_empty_result(self, auth_client, experiment):
        response = auth_client.get(
            url(experiment.id, "get-feedback-details/"),
            {
                "user_eval_metric_id": str(uuid.uuid4()),
                "row_id": str(uuid.uuid4()),
            },
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["total_count"] == 0
        assert data["feedback"] == []

    def test_get_details_nonexistent_experiment(self, auth_client):
        response = auth_client.get(
            url(uuid.uuid4(), "get-feedback-details/"),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_details_cross_org_experiment(self, auth_client, snapshot_dataset):
        other_org = Organization.objects.create(name="Other Org 3")
        other_ds = Dataset.objects.create(
            name="Other Dataset 3",
            organization=other_org,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_exp = ExperimentsTable.objects.create(
            name="Other Experiment 3",
            dataset=other_ds,
            snapshot_dataset=snapshot_dataset,
            status=StatusType.COMPLETED.value,
        )
        response = auth_client.get(
            url(other_exp.id, "get-feedback-details/"),
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_details_excludes_feedback_from_other_snapshot(
        self, auth_client, experiment, organization, user, user_eval_metric
    ):
        other_snapshot = Dataset.objects.create(
            name="Other Snapshot",
            organization=organization,
            source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
        )
        other_row = Row.objects.create(dataset=other_snapshot, order=0)
        other_column = Column.objects.create(
            name="Other Snapshot Eval Column",
            dataset=other_snapshot,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            status=StatusType.COMPLETED.value,
        )
        Feedback.objects.create(
            source=FeedbackSourceChoices.EXPERIMENT.value,
            source_id=str(other_column.id),
            user_eval_metric=user_eval_metric,
            value="Failed",
            explanation="Other snapshot feedback",
            user=user,
            row_id=str(other_row.id),
            organization=organization,
        )

        response = auth_client.get(
            url(experiment.id, "get-feedback-details/"),
            {"user_eval_metric_id": str(user_eval_metric.id)},
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["total_count"] == 0
        assert data["feedback"] == []


# ==================== Submit Feedback Tests ====================


@pytest.mark.django_db
class TestExperimentFeedbackSubmitV2:
    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    def test_submit_retune_success(
        self,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_cell_per_edt,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed = MagicMock()
        mock_embed_cls.return_value = mock_embed

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "retune",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["message"] == "Metric queued for retuning"
        assert data["action_type"] == "retune"
        mock_embed.parallel_process_metadata.assert_called_once()
        mock_embed.close.assert_called_once()

    def test_submit_rejects_metric_that_does_not_match_feedback(
        self,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        organization,
        workspace,
        dataset,
        eval_template,
    ):
        other_metric = UserEvalMetric.objects.create(
            name="Other Same Org Metric",
            organization=organization,
            workspace=workspace,
            template=eval_template,
            dataset=dataset,
            config={"mapping": {}},
            status=StatusType.COMPLETED.value,
        )

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(other_metric.id),
                "action_type": "retune",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    def test_submit_rejects_deleted_feedback(
        self,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
    ):
        feedback_per_edt.delete()

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "retune",
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_runner_cls.assert_not_called()
        mock_embed_cls.assert_not_called()

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_recalculate_row_per_edt_eval(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_column_per_edt,
        eval_cell_per_edt,
        experiment_dataset,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "workflow-123"

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_row",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["message"] == "Row queued for recalculation"
        assert data["workflow_id"] == "workflow-123"

        # Verify workflow was called with eval_only=True and edt_ids
        mock_workflow.assert_called_once()
        call_kwargs = mock_workflow.call_args
        assert call_kwargs.kwargs.get("eval_only") is True or (
            len(call_kwargs.args) == 0 and call_kwargs[1].get("eval_only") is True
        )

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_recalculate_row_base_eval(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_base,
        user_eval_metric,
        eval_column_base,
        eval_cell_base,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "workflow-456"

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_base.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_row",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["message"] == "Row queued for recalculation"

        # Verify base_eval_only was set
        mock_workflow.assert_called_once()
        call_kwargs = mock_workflow.call_args
        assert call_kwargs.kwargs.get("base_eval_only") is True or (
            len(call_kwargs.args) == 0 and call_kwargs[1].get("base_eval_only") is True
        )

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_recalculate_dataset_per_edt(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_column_per_edt,
        eval_cell_per_edt,
        experiment_dataset,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "workflow-789"

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_dataset",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["message"] == "Dataset queued for recalculation"

        # Verify row_ids is empty (all rows)
        mock_workflow.assert_called_once()
        call_kwargs = mock_workflow.call_args
        row_ids = call_kwargs.kwargs.get("row_ids", call_kwargs[1].get("row_ids", []))
        assert row_ids == []

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_recalculate_dataset_base_eval(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_base,
        user_eval_metric,
        eval_column_base,
        eval_cell_base,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "workflow-101"

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_base.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_dataset",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["message"] == "Dataset queued for recalculation"

        mock_workflow.assert_called_once()
        call_kwargs = mock_workflow.call_args
        assert call_kwargs.kwargs.get("base_eval_only") is True or (
            call_kwargs[1].get("base_eval_only") is True
        )
        # Every row by name: without rows the worker skips the scores that this
        # request just emptied.
        row_ids = call_kwargs.kwargs.get("row_ids", call_kwargs[1].get("row_ids", []))
        assert row_ids == [str(row.id)]
        eval_cell_base.refresh_from_db()
        assert eval_cell_base.status == CellStatus.RUNNING.value

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_retune_recalculate_success(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_column_per_edt,
        eval_cell_per_edt,
        experiment_dataset,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "workflow-retune-recalc"

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "retune_recalculate",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()["result"]
        assert data["message"] == "Row queued for recalculation"
        assert data["workflow_id"] == "workflow-retune-recalc"

        # retune_recalculate should behave like recalculate_row (single row)
        mock_workflow.assert_called_once()
        call_kwargs = mock_workflow.call_args
        row_ids = call_kwargs.kwargs.get("row_ids", call_kwargs[1].get("row_ids", []))
        assert len(row_ids) == 1

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_resets_cells_to_running(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_column_per_edt,
        eval_cell_per_edt,
        experiment_dataset,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "wf"

        # Cell starts as PASS
        assert eval_cell_per_edt.status == CellStatus.PASS.value

        auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_row",
            },
            format="json",
        )

        eval_cell_per_edt.refresh_from_db()
        assert eval_cell_per_edt.status == CellStatus.RUNNING.value
        assert eval_cell_per_edt.value == ""

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_resets_columns_to_running(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_column_per_edt,
        eval_cell_per_edt,
        experiment_dataset,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "wf"

        assert eval_column_per_edt.status == StatusType.COMPLETED.value

        auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_row",
            },
            format="json",
        )

        eval_column_per_edt.refresh_from_db()
        assert eval_column_per_edt.status == StatusType.RUNNING.value

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_submit_sets_experiment_status_running(
        self,
        mock_workflow,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_column_per_edt,
        eval_cell_per_edt,
        experiment_dataset,
        row,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed_cls.return_value = MagicMock()
        mock_workflow.return_value = "wf"

        assert experiment_with_evals.status == StatusType.COMPLETED.value

        auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_row",
            },
            format="json",
        )

        experiment_with_evals.refresh_from_db()
        assert experiment_with_evals.status == StatusType.RUNNING.value

    def test_submit_missing_fields(self, auth_client, experiment):
        response = auth_client.post(
            url(experiment.id, "submit-feedback/"),
            {"action_type": "retune"},
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_submit_invalid_action_type(
        self, auth_client, experiment, feedback_per_edt, user_eval_metric
    ):
        response = auth_client.post(
            url(experiment.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "invalid_action",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_submit_nonexistent_feedback(
        self, auth_client, experiment, user_eval_metric
    ):
        response = auth_client.post(
            url(experiment.id, "submit-feedback/"),
            {
                "feedback_id": str(uuid.uuid4()),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "retune",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_submit_nonexistent_experiment(self, auth_client):
        response = auth_client.post(
            url(uuid.uuid4(), "submit-feedback/"),
            {
                "feedback_id": str(uuid.uuid4()),
                "user_eval_metric_id": str(uuid.uuid4()),
                "action_type": "retune",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_submit_cross_org_experiment(
        self, auth_client, snapshot_dataset, feedback_per_edt, user_eval_metric
    ):
        other_org = Organization.objects.create(name="Other Org 4")
        other_ds = Dataset.objects.create(
            name="Other Dataset 4",
            organization=other_org,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_exp = ExperimentsTable.objects.create(
            name="Other Experiment 4",
            dataset=other_ds,
            snapshot_dataset=snapshot_dataset,
            status=StatusType.COMPLETED.value,
        )
        response = auth_client.post(
            url(other_exp.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "retune",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    def test_submit_embedding_manager_called(
        self,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_cell_per_edt,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = (["field1"], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed = MagicMock()
        mock_embed_cls.return_value = mock_embed

        auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "retune",
            },
            format="json",
        )

        mock_embed.parallel_process_metadata.assert_called_once()
        call_kwargs = mock_embed.parallel_process_metadata.call_args
        # Verify the metadatas contain feedback info
        metadatas = call_kwargs.kwargs.get(
            "metadatas", call_kwargs[1].get("metadatas", {})
        )
        assert "feedback_comment" in metadatas
        assert "feedback_value" in metadatas
        mock_embed.close.assert_called_once()


# ==================== StartEvalsProcess (experiment-scoped) Tests ====================


@pytest.mark.django_db
class TestStartEvalsProcessExperimentScoped:
    """Regression tests for POST /develops/<dataset_id>/start_evals_process/
    when called with experiment_id.

    The endpoint delegates to ExperimentRerunCellsV2View, which must match
    per-EDT eval columns whose source_id is
    "{edt_id}-{col_id}-sourceid-{metric_id}".
    """

    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_failed_only_retries_error_cells(
        self,
        mock_workflow,
        auth_client,
        experiment_with_evals,
        user_eval_metric,
        eval_cell_per_edt,
        snapshot_dataset,
    ):
        mock_workflow.return_value = "wf-failed-only"
        failed = Cell.objects.create(
            dataset=snapshot_dataset,
            column=eval_cell_per_edt.column,
            row=Row.objects.create(dataset=snapshot_dataset, order=1),
            value="Failed",
            status=CellStatus.ERROR.value,
        )

        response = auth_client.post(
            f"/model-hub/develops/{snapshot_dataset.id}/start_evals_process/",
            {
                "experiment_id": str(experiment_with_evals.id),
                "user_eval_ids": [str(user_eval_metric.id)],
                "failed_only": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        eval_cell_per_edt.refresh_from_db()
        assert eval_cell_per_edt.status == CellStatus.PASS.value
        assert eval_cell_per_edt.value == "Passed"
        failed.refresh_from_db()
        assert failed.status == CellStatus.RUNNING.value
        assert failed.value == ""
        mock_workflow.assert_called_once()
        assert mock_workflow.call_args.kwargs["failed_only"] is True
        assert mock_workflow.call_args.kwargs["row_ids"] == [str(failed.row_id)]

    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_rerun_matches_per_edt_eval_column(
        self,
        mock_workflow,
        auth_client,
        experiment_with_evals,
        user_eval_metric,
        eval_column_per_edt,
        experiment_dataset,
        snapshot_dataset,
    ):
        mock_workflow.return_value = "wf-per-edt"

        response = auth_client.post(
            f"/model-hub/develops/{snapshot_dataset.id}/start_evals_process/",
            {
                "experiment_id": str(experiment_with_evals.id),
                "user_eval_ids": [str(user_eval_metric.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()

        eval_column_per_edt.refresh_from_db()
        assert eval_column_per_edt.status == StatusType.RUNNING.value
        mock_workflow.assert_called_once()

    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_rerun_matches_base_eval_column(
        self,
        mock_workflow,
        auth_client,
        experiment_with_evals,
        user_eval_metric,
        eval_column_base,
        snapshot_dataset,
    ):
        mock_workflow.return_value = "wf-base"

        response = auth_client.post(
            f"/model-hub/develops/{snapshot_dataset.id}/start_evals_process/",
            {
                "experiment_id": str(experiment_with_evals.id),
                "user_eval_ids": [str(user_eval_metric.id)],
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()

        eval_column_base.refresh_from_db()
        assert eval_column_base.status == StatusType.RUNNING.value
        mock_workflow.assert_called_once()

    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_rerun_missing_user_eval_ids(
        self, mock_workflow, auth_client, experiment_with_evals, snapshot_dataset
    ):
        response = auth_client.post(
            f"/model-hub/develops/{snapshot_dataset.id}/start_evals_process/",
            {"experiment_id": str(experiment_with_evals.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        mock_workflow.assert_not_called()


@pytest.mark.django_db
class TestExperimentRerunCellsV2:
    @patch("tfc.temporal.experiments.start_rerun_cells_v2_workflow")
    def test_rerun_cells_accepts_max_concurrent_rows(
        self,
        mock_workflow,
        auth_client,
        experiment,
        snapshot_dataset,
        output_column,
        row,
    ):
        mock_workflow.return_value = "wf-cell-rerun"
        Cell.objects.create(
            dataset=snapshot_dataset,
            column=output_column,
            row=row,
            value="old output",
            status=CellStatus.PASS.value,
        )

        response = auth_client.post(
            f"{BASE_URL}/{experiment.id}/rerun-cells/",
            {
                "cells": [
                    {
                        "column_id": str(output_column.id),
                        "row_id": str(row.id),
                    }
                ],
                "max_concurrent_rows": 2,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        mock_workflow.assert_called_once()
        assert mock_workflow.call_args.kwargs["max_concurrent_rows"] == 2


START_CELLS = "tfc.temporal.experiments.start_rerun_cells_v2_workflow"


@pytest.fixture
def stopped_experiment(
    experiment_with_evals,
    experiment_dataset,
    output_column,
    snapshot_dataset,
    eval_cell_per_edt,
    eval_cell_base,
    row,
):
    """A stopped experiment with an answer and two scores, all paid for."""
    output_column.source_id = str(experiment_dataset.id)
    output_column.save()
    ExperimentPromptConfig.objects.create(
        experiment_dataset=experiment_dataset, name="Prompt", model="gpt-4o"
    )
    Cell.objects.create(
        dataset=snapshot_dataset,
        column=output_column,
        row=row,
        value="earlier answer",
        value_infos={"reason": "kept"},
        status=CellStatus.PASS.value,
    )
    experiment_with_evals.status = StatusType.CANCELLED.value
    experiment_with_evals.save()
    return experiment_with_evals


def _results(experiment):
    dataset = experiment.snapshot_dataset_id
    cells = Cell.objects.filter(dataset=dataset).order_by("id")
    columns = Column.objects.filter(dataset=dataset).order_by("id")
    return (
        list(cells.values_list("id", "value", "value_infos", "status")),
        list(columns.values_list("id", "status")),
        ExperimentsTable.objects.get(id=experiment.id).status,
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "selection", ["answer", "score", "base score", "evaluation", "whole variant"]
)
def test_a_rerun_that_cannot_start_keeps_every_result(
    selection,
    auth_client,
    stopped_experiment,
    experiment_dataset,
    output_column,
    eval_column_per_edt,
    eval_column_base,
    user_eval_metric,
    row,
):
    def cell_of(column):
        return {"cells": [{"column_id": str(column.id), "row_id": str(row.id)}]}

    body = {
        "answer": cell_of(output_column),
        "score": cell_of(eval_column_per_edt),
        "base score": cell_of(eval_column_base),
        "evaluation": {"user_eval_metric_ids": [str(user_eval_metric.id)]},
        "whole variant": {"source_ids": [str(experiment_dataset.id)]},
    }[selection]
    before = _results(stopped_experiment)

    with patch(START_CELLS, side_effect=RuntimeError("no worker")) as start:
        response = auth_client.post(
            f"{BASE_URL}/{stopped_experiment.id}/rerun-cells/", body, format="json"
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    start.assert_called_once()
    assert _results(stopped_experiment) == before


@pytest.mark.django_db
def test_feedback_whose_rerun_cannot_start_keeps_every_result(
    auth_client, stopped_experiment, feedback_per_edt, user_eval_metric
):
    before = _results(stopped_experiment)

    view = "model_hub.views.experiment_feedback_v2"
    with (
        patch(f"{view}.EmbeddingManager"),
        patch(f"{view}.EvaluationRunner") as runner,
        patch(START_CELLS, side_effect=RuntimeError("no worker")) as start,
    ):
        runner.return_value._get_required_fields_and_mappings.return_value = ([], {})
        response = auth_client.post(
            url(stopped_experiment.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "recalculate_dataset",
            },
            format="json",
        )

    assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    start.assert_called_once()
    assert _results(stopped_experiment) == before


@pytest.mark.django_db(transaction=True)
def test_a_fast_worker_never_reads_the_rerun_as_stopped(
    auth_client, stopped_experiment, output_column, row
):
    """It sees only what is committed, and drops the rerun of a stopped experiment."""
    seen = []

    def started(**_):
        def worker():
            try:
                experiments = ExperimentsTable.no_workspace_objects
                seen.append(experiments.get(id=stopped_experiment.id).status)
            finally:
                connections.close_all()

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(10)
        return "wf-cells"

    with patch(START_CELLS, side_effect=started):
        response = auth_client.post(
            f"{BASE_URL}/{stopped_experiment.id}/rerun-cells/",
            {"cells": [{"column_id": str(output_column.id), "row_id": str(row.id)}]},
            format="json",
        )

    assert response.status_code == status.HTTP_200_OK, response.json()
    assert seen == [StatusType.RUNNING.value]
    answer = Cell.objects.get(column=output_column, row=row)
    assert (answer.value, answer.status) == ("", CellStatus.RUNNING.value)


@pytest.mark.django_db
class TestExperimentDeleteV2:
    @patch("tfc.temporal.experiments.cancel_experiment_workflow")
    def test_delete_soft_deletes_v2_generated_eval_columns(
        self,
        mock_cancel,
        auth_client,
        experiment_with_evals,
        experiment_dataset,
        output_column,
        eval_column_per_edt,
        eval_column_base,
        user_eval_metric,
        snapshot_dataset,
    ):
        per_edt_reason = Column.objects.create(
            name="Per-EDT Eval Reason",
            dataset=snapshot_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_column_per_edt.id}-sourceid-{user_eval_metric.id}",
            status=StatusType.COMPLETED.value,
        )
        base_reason = Column.objects.create(
            name="Base Eval Reason",
            dataset=snapshot_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_column_base.id}-sourceid-{user_eval_metric.id}",
            status=StatusType.COMPLETED.value,
        )
        columns = [
            output_column,
            eval_column_per_edt,
            per_edt_reason,
            eval_column_base,
            base_reason,
        ]
        previous_column_updates = {column.id: column.updated_at for column in columns}
        previous_edt_updated_at = experiment_dataset.updated_at
        previous_experiment_updated_at = experiment_with_evals.updated_at

        response = auth_client.delete(
            f"{BASE_URL}/delete/",
            {"experiment_ids": [str(experiment_with_evals.id)]},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.json()
        mock_cancel.assert_called_once_with(str(experiment_with_evals.id))

        for column in columns:
            column.refresh_from_db()
            assert column.deleted is True, column.name
            assert column.deleted_at is not None, column.name
            assert column.updated_at == column.deleted_at, column.name
            assert column.updated_at > previous_column_updates[column.id], column.name

        experiment_dataset.refresh_from_db()
        assert experiment_dataset.deleted is True
        assert experiment_dataset.deleted_at is not None
        assert experiment_dataset.updated_at == experiment_dataset.deleted_at
        assert experiment_dataset.updated_at > previous_edt_updated_at

        experiment_with_evals.refresh_from_db()
        assert experiment_with_evals.deleted is True
        assert experiment_with_evals.deleted_at is not None
        assert experiment_with_evals.updated_at == experiment_with_evals.deleted_at
        assert experiment_with_evals.updated_at > previous_experiment_updated_at


# ==================== #3278: feedback vector lifecycle ====================


@pytest.mark.django_db
class TestFeedbackVectorLifecycle:
    """Feedback edits/deletes must revoke the vector's retrieval eligibility.

    Regression coverage for #3278: the embed path upserts on a stable
    ``feedback_id`` identity (not the per-embed ``item_id``), and
    ``Feedback.delete()`` tombstones the ClickHouse ``feedbacks`` rows that
    carry the record's identity.
    """

    @patch("model_hub.views.experiment_feedback_v2.EmbeddingManager")
    @patch("model_hub.views.experiment_feedback_v2.EvaluationRunner")
    def test_submit_stamps_feedback_id_in_embedding_metadata(
        self,
        mock_runner_cls,
        mock_embed_cls,
        auth_client,
        experiment_with_evals,
        feedback_per_edt,
        user_eval_metric,
        eval_cell_per_edt,
        input_cell,
    ):
        mock_runner = MagicMock()
        mock_runner._get_required_fields_and_mappings.return_value = ([], {})
        mock_runner_cls.return_value = mock_runner
        mock_embed = MagicMock()
        mock_embed_cls.return_value = mock_embed

        response = auth_client.post(
            url(experiment_with_evals.id, "submit-feedback/"),
            {
                "feedback_id": str(feedback_per_edt.id),
                "user_eval_metric_id": str(user_eval_metric.id),
                "action_type": "retune",
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        metadatas = mock_embed.parallel_process_metadata.call_args.kwargs["metadatas"]
        assert metadatas["feedback_id"] == str(feedback_per_edt.id)

    @patch("agentic_eval.core.database.ch_vector.ClickHouseVectorDB")
    def test_delete_tombstones_feedback_vectors(
        self,
        mock_db_cls,
        db,
        feedback_per_edt,
        user_eval_metric,
        django_capture_on_commit_callbacks,
    ):
        Feedback.objects.filter(pk=feedback_per_edt.pk).update(
            eval_template=user_eval_metric.template
        )
        feedback_per_edt.refresh_from_db()
        mock_client = MagicMock()
        mock_db_cls.return_value = mock_client

        with django_capture_on_commit_callbacks(execute=True):
            feedback_per_edt.delete()

        mock_client.mark_deleted_by_metadata.assert_called_once_with(
            "feedbacks",
            {"feedback_id": str(feedback_per_edt.id)},
        )
        mock_client.close.assert_called_once()
        feedback_per_edt.refresh_from_db()
        assert feedback_per_edt.deleted is True

    @patch("agentic_eval.core.database.ch_vector.ClickHouseVectorDB")
    def test_delete_without_eval_template_tombstones_unscoped(
        self, mock_db_cls, db, feedback_per_edt, django_capture_on_commit_callbacks
    ):
        mock_client = MagicMock()
        mock_db_cls.return_value = mock_client

        with django_capture_on_commit_callbacks(execute=True):
            feedback_per_edt.delete()

        mock_client.mark_deleted_by_metadata.assert_called_once_with(
            "feedbacks",
            {"feedback_id": str(feedback_per_edt.id)},
        )

    @patch("agentic_eval.core.database.ch_vector.ClickHouseVectorDB")
    def test_delete_swallows_clickhouse_failure(
        self, mock_db_cls, db, feedback_per_edt, django_capture_on_commit_callbacks
    ):
        mock_client = MagicMock()
        mock_client.mark_deleted_by_metadata.side_effect = RuntimeError("ch down")
        mock_db_cls.return_value = mock_client

        with django_capture_on_commit_callbacks(execute=True):
            feedback_per_edt.delete()

        feedback_per_edt.refresh_from_db()
        assert feedback_per_edt.deleted is True

    @patch("agentic_eval.core.database.ch_vector.ClickHouseVectorDB")
    def test_queryset_delete_tombstones_via_post_delete(
        self,
        mock_db_cls,
        db,
        feedback_per_edt,
        user_eval_metric,
        django_capture_on_commit_callbacks,
    ):
        """Collector deletes (queryset/cascade) bypass Feedback.delete() and
        fire post_delete — the receiver must tombstone instead."""
        Feedback.objects.filter(pk=feedback_per_edt.pk).update(
            eval_template=user_eval_metric.template
        )
        mock_client = MagicMock()
        mock_db_cls.return_value = mock_client

        with django_capture_on_commit_callbacks(execute=True):
            Feedback.objects.filter(pk=feedback_per_edt.pk).delete()

        mock_client.mark_deleted_by_metadata.assert_called_once_with(
            "feedbacks",
            {"feedback_id": str(feedback_per_edt.id)},
        )


class TestFeedbackUniqueKeySelection:
    """data_formatter picks feedback_id (stable) over item_id (per-embed)."""

    def _manager(self):
        with patch(
            "agentic_eval.core.database.ch_vector.ClickHouseVectorDB.__init__",
            lambda self, *a, **k: None,
        ):
            mgr = EmbeddingManager()
        mgr.db_client = MagicMock()
        mgr.insert_embedding = MagicMock()
        return mgr

    def _run(self, mgr, row_dict):
        with patch(
            "agentic_eval.core.embeddings.embedding_manager.model_manager"
        ) as mock_mm:
            mock_mm._use_serving = False
            mock_mm.text_model = MagicMock()
            mock_mm.text_model.encode.return_value.tolist.return_value = [0.1]
            return mgr.data_formatter(
                row_dict=row_dict,
                inputs_formater=["prompt"],
                table_name="feedbacks",
                insert=True,
                eval_id="eval-1",
                organization_id="org-1",
            )

    def test_uses_feedback_id_when_present(self):
        mgr = self._manager()
        self._run(
            mgr,
            {
                "feedback_id": "fb-123",
                "prompt": "hello",
                "feedback_comment": "x",
                "feedback_value": "Failed",
            },
        )
        mgr.insert_embedding.assert_called_once()
        kwargs = mgr.insert_embedding.call_args.kwargs
        assert kwargs["unique_key"] == ["feedback_id", "feedback_input"]
        assert kwargs["unique_key_value"] == "fb-123"

    def test_falls_back_to_item_id_without_feedback_id(self):
        mgr = self._manager()
        self._run(mgr, {"prompt": "hello", "feedback_comment": "x"})
        mgr.insert_embedding.assert_called_once()
        kwargs = mgr.insert_embedding.call_args.kwargs
        assert kwargs["unique_key"] == "item_id"
        assert kwargs["unique_key_value"]

    def test_multi_input_keeps_one_vector_per_field(self):
        """Two inputs of one submission must not tombstone each other.

        Spies on the real insert_embedding → upsert_vector path: each input
        upserts under (feedback_id, feedback_input), so a later input only
        supersedes its own field's prior vector.
        """
        from agentic_eval.core.database.ch_vector import ClickHouseVectorDB

        with patch.object(ClickHouseVectorDB, "__init__", return_value=None):
            mgr = EmbeddingManager()
        mgr.db_client = MagicMock()

        with patch(
            "agentic_eval.core.embeddings.embedding_manager.model_manager"
        ) as mock_mm:
            mock_mm._use_serving = False
            mock_mm.text_model = MagicMock()
            mock_mm.text_model.encode.return_value.tolist.return_value = [0.1]
            mgr.data_formatter(
                row_dict={
                    "feedback_id": "fb-1",
                    "prompt": "p",
                    "response": "r",
                    "feedback_comment": "x",
                    "feedback_value": "Failed",
                },
                inputs_formater=["prompt", "response"],
                table_name="feedbacks",
                insert=True,
                eval_id="eval-1",
                organization_id="org-1",
            )

        calls = mgr.db_client.upsert_vector.call_args_list
        assert len(calls) == 2
        assert [c.args[4] for c in calls] == [
            ["feedback_id", "feedback_input"],
            ["feedback_id", "feedback_input"],
        ]
        assert [c.args[3]["feedback_input"] for c in calls] == [
            "prompt",
            "response",
        ]
        assert all(c.args[3]["feedback_id"] == "fb-1" for c in calls)


class TestMarkDeletedByMetadata:
    """ch_vector tombstone helper emits a scoped ALTER … UPDATE deleted = 1."""

    def test_scoped_tombstone_sql(self):
        from agentic_eval.core.database.ch_vector import ClickHouseVectorDB

        with patch.object(ClickHouseVectorDB, "__init__", return_value=None):
            db = ClickHouseVectorDB()
        db.client = MagicMock()

        db.mark_deleted_by_metadata(
            "feedbacks", {"feedback_id": "fb-9"}, eval_id="eval-7"
        )

        sql = db.client.execute.call_args.args[0]
        assert sql.startswith("ALTER TABLE feedbacks UPDATE deleted = 1")
        assert "deleted = 0" in sql
        assert "eval_id = 'eval-7'" in sql
        assert "has(metadata.key, 'feedback_id')" in sql
        assert "'fb-9'" in sql
        assert db.client.execute.call_args.kwargs["settings"] == {"mutations_sync": 2}

    def test_unscoped_tombstone_sql(self):
        from agentic_eval.core.database.ch_vector import ClickHouseVectorDB

        with patch.object(ClickHouseVectorDB, "__init__", return_value=None):
            db = ClickHouseVectorDB()
        db.client = MagicMock()

        db.mark_deleted_by_metadata("feedbacks", {"feedback_id": "fb-9"})

        sql = db.client.execute.call_args.args[0]
        assert "eval_id" not in sql
        assert "has(metadata.key, 'feedback_id')" in sql

    def test_tombstone_sql_can_exclude_replacement_revision(self):
        from agentic_eval.core.database.ch_vector import ClickHouseVectorDB

        with patch.object(ClickHouseVectorDB, "__init__", return_value=None):
            db = ClickHouseVectorDB()
        db.client = MagicMock()

        db.mark_deleted_by_metadata(
            "feedbacks",
            {"feedback_id": "fb-9"},
            exclude_filters={"feedback_revision": "revision-1"},
        )

        sql = db.client.execute.call_args.args[0]
        assert "feedback_id" in sql
        assert "NOT (has(metadata.key, 'feedback_revision')" in sql
        assert "'revision-1'" in sql

    def test_empty_filters_cannot_tombstone_the_entire_table(self):
        from agentic_eval.core.database.ch_vector import ClickHouseVectorDB

        with patch.object(ClickHouseVectorDB, "__init__", return_value=None):
            client = ClickHouseVectorDB()
        client.client = MagicMock()

        with pytest.raises(ValueError, match="metadata filter"):
            client.mark_deleted_by_metadata("feedbacks", {})

        client.client.execute.assert_not_called()
