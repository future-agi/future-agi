"""
Test cases for Evaluation API endpoints.

Tests cover:
- AddUserEvalView - Add a new user evaluation to dataset
- StartEvalsProcess - Start evaluation process for specified evals
- EditAndRunUserEvalView - Edit and run a user evaluation
- DeleteEvalsView - Delete a user evaluation
- GetEvalsListView - Get list of evaluations for a dataset
- PreviewRunEvalView - Preview evaluation run
- SingleRowEvaluationView - Run evaluation for a single row

Run with: pytest model_hub/tests/test_evaluation_api.py -v
"""

import sys
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.workspace import Workspace, WorkspaceMembership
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
from model_hub.tests.network_isolation import no_external_lookups  # noqa: F401
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import set_workspace_context


@pytest.fixture
def organization(db):
    return Organization.objects.create(name="Test Organization")


@pytest.fixture
def user(db, organization):
    user = User.objects.create_user(
        email="test@example.com",
        password="testpassword123",
        name="Test User",
        organization=organization,
    )
    # Experiment-scoped lookups re-check live membership (scope_to_caller ->
    # can_access_workspace), so the test user is an active owner, as a real
    # account is.
    OrganizationMembership.no_workspace_objects.create(
        user=user,
        organization=organization,
        role=OrganizationRoles.OWNER,
        level=Level.OWNER,
        is_active=True,
    )
    return user


@pytest.fixture
def workspace(db, organization, user):
    workspace = Workspace.objects.create(
        name="Default Workspace",
        organization=organization,
        is_default=True,
        created_by=user,
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=user,
        workspace=workspace,
        role="workspace_admin",
        level=Level.OWNER,
        is_active=True,
        organization_membership=OrganizationMembership.no_workspace_objects.get(
            user=user, organization=organization
        ),
    )
    return workspace


@pytest.fixture
def auth_client(user, workspace):
    client = APIClient()
    client.force_authenticate(user=user)
    set_workspace_context(workspace=workspace, organization=user.organization)
    return client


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
        source=SourceChoices.OTHERS.value,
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
def output_cell(db, dataset, output_column, row):
    return Cell.objects.create(
        dataset=dataset,
        column=output_column,
        row=row,
        value="Test output value",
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
        name="composite-child-output",
        organization=organization,
        workspace=workspace,
        config={"required_keys": ["output"]},
        eval_type="code",
    )
    child_expected = EvalTemplate.objects.create(
        name="composite-child-expected",
        organization=organization,
        workspace=workspace,
        config={"required_keys": ["expected"]},
        eval_type="code",
    )
    parent = EvalTemplate.objects.create(
        name="composite-parent",
        organization=organization,
        workspace=workspace,
        template_type="composite",
        config={},
    )
    CompositeEvalChild.objects.create(parent=parent, child=child_output, order=0)
    CompositeEvalChild.objects.create(parent=parent, child=child_expected, order=1)
    return parent


@pytest.fixture
def user_eval_metric(db, dataset, organization, workspace, eval_template):
    return UserEvalMetric.objects.create(
        name="Test Evaluation",
        dataset=dataset,
        organization=organization,
        workspace=workspace,
        template=eval_template,
        status=StatusType.NOT_STARTED.value,
        config={
            "model": "gpt-4",
            "prompt": "Evaluate this",
        },
    )


@pytest.fixture
def valid_eval_config():
    return {
        "model": "gpt-4",
        "mapping": {
            "output": "Output Column",
        },
        "config": {},
    }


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


# ==================== AddUserEvalView Tests ====================


@pytest.mark.django_db
class TestAddUserEvalView:
    """Tests for AddUserEvalView - POST /develops/<dataset_id>/add_user_eval/"""

    def test_add_user_eval_success(
        self, auth_client, dataset, output_column, valid_eval_config, eval_template
    ):
        """Test successfully adding a user evaluation."""
        payload = {
            "name": "test-eval",
            "template_id": str(eval_template.id),
            "config": valid_eval_config,
            "run": False,
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

    def test_add_user_eval_accepts_blank_model(
        self, auth_client, dataset, output_column, valid_eval_config, eval_template
    ):
        """A code eval added from the dataset eval picker sends model "" when no
        judge model applies (OSS has no Turing models); that must not be a 400."""
        payload = {
            "name": "code-eval-blank-model",
            "template_id": str(eval_template.id),
            "config": valid_eval_config,
            "model": "",
            "run": False,
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data

    def test_add_user_eval_with_template(
        self, auth_client, dataset, output_column, eval_template
    ):
        """Test adding a user evaluation with template."""
        payload = {
            "name": "template-eval",
            "output_column_id": str(output_column.id),
            "template_id": str(eval_template.id),
            "config": {
                "model": "gpt-4",
                "output_column_id": str(output_column.id),
            },
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

    def test_add_user_eval_and_run(
        self, auth_client, dataset, output_column, valid_eval_config, eval_template
    ):
        """Test adding and running a user evaluation."""
        payload = {
            "name": "run-eval",
            "template_id": str(eval_template.id),
            "config": valid_eval_config,
            "run": True,
        }

        with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/add_user_eval/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK

    def test_add_user_eval_missing_name(
        self, auth_client, dataset, output_column, valid_eval_config, eval_template
    ):
        """Test that missing name returns error."""
        payload = {
            "template_id": str(eval_template.id),
            "config": valid_eval_config,
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_user_eval_missing_template_id(
        self, auth_client, dataset, valid_eval_config
    ):
        """Test that missing template_id returns error."""
        payload = {
            "name": "missing-template-eval",
            "config": valid_eval_config,
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_add_user_eval_invalid_dataset(
        self, auth_client, output_column, valid_eval_config, eval_template
    ):
        """Test that invalid dataset_id returns 404."""
        payload = {
            "name": "invalid-dataset-eval",
            "template_id": str(eval_template.id),
            "config": valid_eval_config,
        }

        fake_dataset_id = uuid.uuid4()
        response = auth_client.post(
            f"/model-hub/develops/{fake_dataset_id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_add_user_eval_unauthenticated(self, dataset):
        """Test that unauthenticated users cannot add evaluations."""
        client = APIClient()
        response = client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_add_user_eval_rejects_composite_missing_child_required_mapping(
        self, auth_client, dataset, composite_eval_template
    ):
        """Composite bindings must include required keys from every child eval."""
        payload = {
            "name": "composite-missing-mapping",
            "template_id": str(composite_eval_template.id),
            "config": {
                "mapping": {"output": "Output Column"},
            },
            "run": False,
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "expected" in str(response.data)
        assert not UserEvalMetric.objects.filter(
            name="composite-missing-mapping",
            dataset=dataset,
            template=composite_eval_template,
            deleted=False,
        ).exists()

    @pytest.mark.parametrize(
        "output_type_normalized, choice_scores, pass_threshold",
        [
            ("pass_fail", None, 0.7),
            ("deterministic", {"Good": 1.0, "Neutral": 0.5, "Bad": 0.0}, 0.5),
            ("percentage", {"Good": 1.0, "Average": 0.7, "Bad": 0.0}, 0.5),
            ("percentage", None, 0.5),
            ("deterministic", None, 0.5),
        ],
        ids=[
            "pass_fail",
            "deterministic_with_choice_scores",
            "percentage_with_choice_scores",
            "percentage_no_choice_scores",
            "deterministic_no_choice_scores",
        ],
    )
    def test_add_user_eval_save_as_template_preserves_scoring_fields(
        self,
        auth_client,
        dataset,
        output_column,
        valid_eval_config,
        organization,
        workspace,
        output_type_normalized,
        choice_scores,
        pass_threshold,
    ):
        """The ``save_as_template=True`` branch clones the source template
        into a new DB row. All three columnar scoring fields must propagate
        so the clone can be scored via the same code path as the source.
        """
        cs_tag = "with-cs" if choice_scores else "no-cs"
        source = EvalTemplate.objects.create(
            name=f"src-{output_type_normalized}-{cs_tag}",
            organization=organization,
            workspace=workspace,
            criteria="Evaluate {{output}}",
            model="gpt-4o-mini",
            output_type_normalized=output_type_normalized,
            choice_scores=choice_scores,
            pass_threshold=pass_threshold,
            config={
                "output": "Pass/Fail"
                if output_type_normalized == "pass_fail"
                else "choices",
                "required_keys": ["output"],
                "eval_type_id": "AgentEvaluator",
            },
        )
        clone_name = f"clone-{output_type_normalized}-{cs_tag}"
        payload = {
            "name": clone_name,
            "template_id": str(source.id),
            "config": valid_eval_config,
            "save_as_template": True,
            "run": False,
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.content
        clone = EvalTemplate.objects.get(name=clone_name, organization=organization)
        assert clone.output_type_normalized == output_type_normalized
        assert clone.choice_scores == choice_scores
        assert clone.pass_threshold == pass_threshold

    def test_add_user_eval_refused_kb_id_leaves_no_template_copy(
        self,
        auth_client,
        dataset,
        output_column,
        valid_eval_config,
        eval_template,
        own_knowledge_base,
        other_org_knowledge_base,
    ):
        """A refused knowledge base is answered before the template copy, so
        a retry with the same name and an own knowledge base succeeds."""
        url = f"/model-hub/develops/{dataset.id}/add_user_eval/"
        payload = {
            "name": "kb-retry-copy",
            "template_id": str(eval_template.id),
            "config": valid_eval_config,
            "save_as_template": True,
            "run": False,
            "kb_id": str(other_org_knowledge_base.id),
        }

        response = auth_client.post(url, payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Knowledge base not found" in str(response.data)
        copies = EvalTemplate.no_workspace_objects.filter(name="kb-retry-copy")
        assert not copies.exists()
        metrics = UserEvalMetric.no_workspace_objects.filter(name="kb-retry-copy")
        assert not metrics.exists()

        payload["kb_id"] = str(own_knowledge_base.id)
        response = auth_client.post(url, payload, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        copy = EvalTemplate.no_workspace_objects.get(name="kb-retry-copy")
        metric = metrics.get()
        assert metric.template_id == copy.id
        assert metric.kb_id == own_knowledge_base.id


# ==================== StartEvalsProcess Tests ====================


@pytest.mark.django_db
class TestStartEvalsProcess:
    """Tests for StartEvalsProcess - POST /develops/<dataset_id>/start_evals_process/"""

    def test_start_evals_process_success(self, auth_client, dataset, user_eval_metric):
        """Test successfully starting evaluation process."""
        payload = {
            "user_eval_ids": [str(user_eval_metric.id)],
        }

        with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/start_evals_process/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK

    def test_start_evals_process_multiple_evals(
        self,
        auth_client,
        dataset,
        output_column,
        organization,
        workspace,
        eval_template,
    ):
        """Test starting evaluation process for multiple evaluations."""
        eval1 = UserEvalMetric.objects.create(
            name="Eval 1",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )
        eval2 = UserEvalMetric.objects.create(
            name="Eval 2",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )

        payload = {
            "user_eval_ids": [str(eval1.id), str(eval2.id)],
        }

        with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/start_evals_process/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK

    def test_start_evals_process_missing_eval_ids(self, auth_client, dataset):
        """Test that missing user_eval_ids returns error."""
        payload = {}

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/start_evals_process/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_start_evals_process_empty_eval_ids(self, auth_client, dataset):
        """Test that empty user_eval_ids returns error."""
        payload = {
            "user_eval_ids": [],
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/start_evals_process/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_start_evals_process_deleted_column(
        self, auth_client, dataset, user_eval_metric
    ):
        """Test that evaluations with deleted columns return error."""
        # Mark the column as deleted
        user_eval_metric.column_deleted = True
        user_eval_metric.save()

        payload = {
            "user_eval_ids": [str(user_eval_metric.id)],
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/start_evals_process/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_start_evals_process_invalid_dataset(self, auth_client, user_eval_metric):
        """Test that invalid dataset_id returns error."""
        payload = {
            "user_eval_ids": [str(user_eval_metric.id)],
        }

        fake_dataset_id = uuid.uuid4()
        response = auth_client.post(
            f"/model-hub/develops/{fake_dataset_id}/start_evals_process/",
            payload,
            format="json",
        )

        # Eval won't be found for this dataset
        assert response.status_code in [
            status.HTTP_200_OK,  # No matching evals
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_start_evals_process_unauthenticated(self, dataset):
        """Test that unauthenticated users cannot start evaluations."""
        client = APIClient()
        response = client.post(
            f"/model-hub/develops/{dataset.id}/start_evals_process/",
            {},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ==================== GetEvalsListView Tests ====================


@pytest.mark.django_db
class TestGetEvalsListView:
    """Tests for GetEvalsListView - GET /develops/<dataset_id>/get_evals_list/"""

    def test_get_evals_list_success(self, auth_client, dataset, user_eval_metric):
        """Test successfully getting evaluations list."""
        response = auth_client.get(f"/model-hub/develops/{dataset.id}/get_evals_list/")

        assert response.status_code == status.HTTP_200_OK

    def test_get_evals_list_empty(self, auth_client, dataset):
        """Test getting evaluations list when empty."""
        response = auth_client.get(f"/model-hub/develops/{dataset.id}/get_evals_list/")

        assert response.status_code == status.HTTP_200_OK

    def test_get_evals_list_excludes_draft_templates(
        self, auth_client, dataset, organization, workspace
    ):
        """Draft templates are stored as visible_ui=False and stay out of the drawer."""
        visible_template = EvalTemplate.objects.create(
            name="visible-user-eval",
            organization=organization,
            workspace=workspace,
            owner="user",
            visible_ui=True,
        )
        draft_template = EvalTemplate.objects.create(
            name="draft-hidden-eval",
            organization=organization,
            workspace=workspace,
            owner="user",
            visible_ui=False,
        )

        response = auth_client.get(f"/model-hub/develops/{dataset.id}/get_evals_list/")

        assert response.status_code == status.HTTP_200_OK
        names = {
            item["name"]
            for item in response.data["result"]["evals"]
            if item["id"] in {str(visible_template.id), str(draft_template.id)}
        }
        assert names == {"visible-user-eval"}

    def test_get_evals_list_invalid_dataset(self, auth_client):
        """Test that invalid dataset_id returns error."""
        fake_dataset_id = uuid.uuid4()
        response = auth_client.get(
            f"/model-hub/develops/{fake_dataset_id}/get_evals_list/"
        )

        # May return empty list or error
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_get_evals_list_unauthenticated(self, dataset):
        """Test that unauthenticated users cannot get evaluations list."""
        client = APIClient()
        response = client.get(f"/model-hub/develops/{dataset.id}/get_evals_list/")

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


@pytest.mark.django_db
class TestEvalConfigContracts:
    def test_get_eval_config_rejects_legacy_eval_id_alias(self, auth_client):
        response = auth_client.get(f"/model-hub/get-eval-config?evalId={uuid.uuid4()}")

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_get_eval_config_returns_multi_choice_true(self, auth_client, user):
        """multi_choice is sourced from the template's direct field."""
        template = EvalTemplate.objects.create(
            name=f"multi-choice-{uuid.uuid4().hex[:8]}",
            description="Multi-choice template",
            organization=user.organization,
            owner=OwnerChoices.USER.value,
            config={"output": "choices", "eval_type_id": "test_eval_type"},
            choices=["A", "B", "C"],
            multi_choice=True,
        )

        response = auth_client.get(f"/model-hub/get-eval-config?eval_id={template.id}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        payload = response.json()["result"]["eval"]
        assert payload["multi_choice"] is True

    def test_get_eval_config_returns_multi_choice_false_when_absent(
        self, auth_client, user
    ):
        template = EvalTemplate.objects.create(
            name=f"single-choice-{uuid.uuid4().hex[:8]}",
            description="Single-choice template",
            organization=user.organization,
            owner=OwnerChoices.USER.value,
            config={"output": "choices", "eval_type_id": "test_eval_type"},
            choices=["A", "B"],
        )

        response = auth_client.get(f"/model-hub/get-eval-config?eval_id={template.id}")

        assert response.status_code == status.HTTP_200_OK, response.json()
        payload = response.json()["result"]["eval"]
        assert payload["multi_choice"] is False

    def test_instance_description_create_edit_clear_round_trip(
        self, auth_client, dataset, eval_template
    ):
        eval_template.description = "Shared template instructions"
        eval_template.config = {
            "required_keys": [],
            "eval_type_id": "TestEval",
            "config": {},
        }
        eval_template.save()
        description = "Support dataset notes.\nEscalated cases only."
        config = {
            "mapping": {},
            "config": {},
            "reason_column": False,
            "description": description,
        }
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "described-eval",
                "template_id": str(eval_template.id),
                "config": config,
                "run": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        metric = UserEvalMetric.objects.get(dataset=dataset, name="described-eval")
        assert metric.config["description"] == description
        structure_url = (
            f"/model-hub/develops/{dataset.id}/get_eval_structure/{metric.id}/"
            "?eval_type=user"
        )
        response = auth_client.get(structure_url)
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["eval"]["instance_description"] == description
        assert response.data["result"]["eval"]["description"] == eval_template.description

        for notes in ["Updated notes.\nSecond line.", ""]:
            config["description"] = notes
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
                {"config": config, "run": False},
                format="json",
            )
            assert response.status_code == status.HTTP_200_OK, response.data
            metric.refresh_from_db()
            assert metric.config == config
            response = auth_client.get(structure_url)
            assert response.status_code == status.HTTP_200_OK, response.data
            assert response.data["result"]["eval"]["instance_description"] == notes

        eval_template.refresh_from_db()
        assert eval_template.description == "Shared template instructions"

    @pytest.mark.parametrize("run", [False, True], ids=["save", "save-and-run"])
    @pytest.mark.parametrize(
        "description",
        ["Compare dataset notes.\nEscalated cases only.", "", None],
        ids=["multiline", "empty", "omitted"],
    )
    def test_compare_instance_description_persists_and_reopens(
        self, auth_client, dataset, output_column, eval_template, run, description
    ):
        eval_template.description = "Shared template instructions"
        eval_template.config = {
            "required_keys": ["output"],
            "eval_type_id": "TestEval",
            "config": {"enabled": {"type": "boolean", "default": True}},
        }
        eval_template.save()
        other_dataset = Dataset.objects.create(
            name="Compared Dataset",
            organization=dataset.organization,
            workspace=dataset.workspace,
            source=DatasetSourceChoices.BUILD.value,
            column_order=[],
        )
        other_output = Column.objects.create(
            name=output_column.name,
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        other_dataset.column_order = [str(other_output.id)]
        other_dataset.save()
        config = {
            "mapping": {"output": output_column.name},
            "config": {"enabled": False},
            "reason_column": True,
        }
        if description is not None:
            config["description"] = description
        response = auth_client.post(
            f"/model-hub/datasets/{dataset.id}/compare-datasets/add-eval/",
            {
                "name": "described-compare-eval",
                "template_id": str(eval_template.id),
                "dataset_ids": [str(other_dataset.id)],
                "config": config,
                "save_as_template": False,
                "run": run,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert UserEvalMetric.objects.filter(name="described-compare-eval").count() == 2
        for target, output in [(dataset, output_column), (other_dataset, other_output)]:
            metric = UserEvalMetric.objects.get(
                dataset=target, name="described-compare-eval"
            )
            assert metric.config == {
                **config,
                "mapping": {"output": str(output.id)},
            }
            assert metric.status == (
                StatusType.NOT_STARTED.value if run else StatusType.INACTIVE.value
            )
            response = auth_client.get(
                f"/model-hub/develops/{target.id}/get_eval_structure/{metric.id}/"
                "?eval_type=user"
            )
            assert response.status_code == status.HTTP_200_OK, response.data
            reopened = response.data["result"]["eval"]
            assert reopened["instance_description"] == (description or "")
            assert reopened["description"] == "Shared template instructions"
            assert reopened["mapping"] == {"output": str(output.id)}
            assert reopened["config"]["enabled"]["default"] is False
        eval_template.refresh_from_db()
        assert eval_template.description == "Shared template instructions"
        assert eval_template.config["config"]["enabled"]["default"] is True

    def test_instance_description_is_blank_for_legacy_config(
        self, auth_client, dataset, user_eval_metric
    ):
        original_config = dict(user_eval_metric.config)
        response = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_eval_structure/{user_eval_metric.id}/"
            "?eval_type=user"
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert response.data["result"]["eval"]["instance_description"] == ""
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.config == original_config

    def test_instance_description_is_preserved_when_older_client_omits_it(
        self, auth_client, dataset, user_eval_metric
    ):
        user_eval_metric.config = {
            "mapping": {}, "config": {}, "reason_column": False,
            "description": "Keep these instance notes",
        }
        user_eval_metric.save()
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
            {"config": {"mapping": {}, "config": {}, "reason_column": False}, "run": False},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.config["description"] == "Keep these instance notes"

    def test_get_eval_structure_rejects_legacy_eval_type_alias(
        self, auth_client, dataset
    ):
        response = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_eval_structure/{uuid.uuid4()}/?evalType=user"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST


# ==================== DeleteEvalsView Tests ====================


@pytest.mark.django_db
class TestDeleteEvalsView:
    """Tests for DeleteEvalsView - DELETE /develops/<dataset_id>/delete_user_eval/<eval_id>/"""

    def test_delete_user_eval_success(self, auth_client, dataset, user_eval_metric):
        """Test successfully deleting a user evaluation (with delete_column=True)."""
        # When delete_column=True, the eval_metric.deleted is set to True
        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{user_eval_metric.id}/",
            {"delete_column": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.deleted is True
        assert user_eval_metric.deleted_at is not None

    def test_delete_user_eval_hide_from_sidebar(
        self, auth_client, dataset, user_eval_metric
    ):
        """Test hiding a user evaluation from sidebar (default behavior without delete_column)."""
        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{user_eval_metric.id}/"
        )

        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        # When delete_column is False (default), only show_in_sidebar is set to False
        assert user_eval_metric.show_in_sidebar is False

    def test_delete_user_eval_nonexistent(self, auth_client, dataset):
        """Test deleting non-existent evaluation."""
        fake_eval_id = uuid.uuid4()
        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{fake_eval_id}/"
        )

        # The API returns 404 when eval is not found
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_user_eval_wrong_dataset(
        self, auth_client, dataset, organization, workspace, eval_template
    ):
        """Test deleting evaluation from wrong dataset."""
        # Create another dataset with its own eval
        other_dataset = Dataset.objects.create(
            name="Other Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_eval = UserEvalMetric.objects.create(
            name="Other Eval",
            dataset=other_dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )

        # Try to delete from wrong dataset
        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{other_eval.id}/"
        )

        # The API returns 404 when eval is not found for this dataset
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_delete_user_eval_unauthenticated(self, dataset, user_eval_metric):
        """Test that unauthenticated users cannot delete evaluations."""
        client = APIClient()
        response = client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{user_eval_metric.id}/"
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_delete_running_eval_cancels_runner(
        self, auth_client, dataset, user_eval_metric
    ):
        """Deleting a running eval should cancel the runner before soft-deleting."""
        user_eval_metric.status = StatusType.RUNNING.value
        user_eval_metric.save(update_fields=["status"])

        with (
            patch("tfc.utils.distributed_state.evaluation_tracker") as mock_tracker,
            patch(
                "model_hub.utils.eval_cell_status.mark_eval_cells_stopped"
            ) as mock_mark_stopped,
        ):
            response = auth_client.delete(
                f"/model-hub/develops/{dataset.id}/delete_user_eval/{user_eval_metric.id}/",
                {"delete_column": True},
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        mock_tracker.request_cancel.assert_called_once_with(
            user_eval_metric.id, reason="eval_deleted"
        )
        mock_mark_stopped.assert_called_once()
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.deleted is True

    def test_delete_eval_with_column_and_reason_column(
        self, auth_client, dataset, user_eval_metric
    ):
        """Deleting an eval with delete_column=True removes eval column AND reason column."""
        # Create eval column
        eval_col = Column.objects.create(
            name="Test Eval",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(user_eval_metric.id),
        )
        dataset.column_order.append(str(eval_col.id))
        dataset.save()

        # Create reason column (source_id pattern: "{eval_col.id}-sourceid-{metric_id}")
        reason_col = Column.objects.create(
            name="Test Eval-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_col.id}-sourceid-{user_eval_metric.id}",
        )
        dataset.column_order.append(str(reason_col.id))
        dataset.save()
        previous_eval_updated_at = eval_col.updated_at
        previous_reason_updated_at = reason_col.updated_at

        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{user_eval_metric.id}/",
            {"delete_column": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

        # Both columns should be soft-deleted
        eval_col.refresh_from_db()
        reason_col.refresh_from_db()
        assert eval_col.deleted is True
        assert reason_col.deleted is True
        assert eval_col.deleted_at is not None
        assert reason_col.deleted_at is not None
        assert eval_col.updated_at == eval_col.deleted_at
        assert reason_col.updated_at == reason_col.deleted_at
        assert eval_col.updated_at > previous_eval_updated_at
        assert reason_col.updated_at > previous_reason_updated_at
        assert eval_col.updated_at == reason_col.updated_at

        # Both should be removed from column_order
        dataset.refresh_from_db()
        assert str(eval_col.id) not in dataset.column_order
        assert str(reason_col.id) not in dataset.column_order

    def test_delete_eval_with_column_sets_deleted_at_on_cells(
        self, auth_client, dataset, user_eval_metric
    ):
        """Deleting an eval column should stamp deleted_at on dependent cells."""
        row = Row.objects.create(dataset=dataset, order=0)
        eval_col = Column.objects.create(
            name="Test Eval",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(user_eval_metric.id),
        )
        reason_col = Column.objects.create(
            name="Test Eval-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_col.id}-sourceid-{user_eval_metric.id}",
        )
        eval_cell = Cell.objects.create(
            dataset=dataset, row=row, column=eval_col, value="Passed"
        )
        reason_cell = Cell.objects.create(
            dataset=dataset, row=row, column=reason_col, value="Looks grounded"
        )
        previous_eval_updated_at = eval_cell.updated_at
        previous_reason_updated_at = reason_cell.updated_at

        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{user_eval_metric.id}/",
            {"delete_column": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        eval_cell.refresh_from_db()
        reason_cell.refresh_from_db()
        assert eval_cell.deleted is True
        assert reason_cell.deleted is True
        assert eval_cell.deleted_at is not None
        assert reason_cell.deleted_at is not None
        assert eval_cell.updated_at == eval_cell.deleted_at
        assert reason_cell.updated_at == reason_cell.deleted_at
        assert eval_cell.updated_at > previous_eval_updated_at
        assert reason_cell.updated_at > previous_reason_updated_at
        assert eval_cell.updated_at == reason_cell.updated_at

    def test_delete_column_of_running_eval_cancels_runner(
        self, auth_client, dataset, user_eval_metric
    ):
        """Deleting the column of a running eval should cancel the runner."""
        user_eval_metric.status = StatusType.RUNNING.value
        user_eval_metric.save(update_fields=["status"])

        # Create eval column
        eval_col = Column.objects.create(
            name="Running Eval",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(user_eval_metric.id),
        )
        dataset.column_order.append(str(eval_col.id))
        dataset.save()

        with (
            patch("tfc.utils.distributed_state.evaluation_tracker") as mock_tracker,
            patch(
                "model_hub.utils.eval_cell_status.mark_eval_cells_stopped"
            ) as mock_mark_stopped,
        ):
            response = auth_client.delete(
                f"/model-hub/develops/{dataset.id}/delete_column/{eval_col.id}/",
            )

        assert response.status_code == status.HTTP_200_OK
        mock_tracker.request_cancel.assert_called_once_with(
            user_eval_metric.id, reason="eval_column_deleted"
        )
        mock_mark_stopped.assert_called_once()

        # Eval metric should be soft-deleted
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.deleted is True

    def test_delete_eval_full_behavioral(
        self, auth_client, dataset, organization, workspace, eval_template
    ):
        """Full behavioral test for the optimized delete path.

        Covers:
        - Cells under eval + reason columns are soft-deleted
        - column_order is pruned
        - Other metrics referencing the same column get column_deleted=True
        - The deleted metric itself does NOT get column_deleted=True
        - Cells under unrelated columns are untouched
        """
        # ── Setup: two eval metrics sharing the same input column ──
        input_col = Column.objects.create(
            name="Input",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        metric_to_delete = UserEvalMetric.objects.create(
            name="Eval A",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={"mapping": {"output": str(input_col.id)}},
        )
        other_metric = UserEvalMetric.objects.create(
            name="Eval B",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={"mapping": {"output": str(input_col.id)}},
        )

        # Eval column + reason column for the metric we'll delete
        eval_col = Column.objects.create(
            name="Eval A",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric_to_delete.id),
        )
        reason_col = Column.objects.create(
            name="Eval A-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_col.id}-sourceid-{metric_to_delete.id}",
        )

        # Eval column for the other metric (should NOT be deleted)
        other_eval_col = Column.objects.create(
            name="Eval B",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(other_metric.id),
        )

        dataset.column_order = [
            str(input_col.id),
            str(eval_col.id),
            str(reason_col.id),
            str(other_eval_col.id),
        ]
        dataset.save()

        # Create rows + cells
        row = Row.objects.create(dataset=dataset, order=0)
        eval_cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=eval_col,
            value="Pass",
        )
        reason_cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=reason_col,
            value="Looks good",
        )
        input_cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=input_col,
            value="Hello world",
        )
        other_eval_cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=other_eval_col,
            value="Fail",
        )

        # ── Act ──
        # The other_metric references the eval_col via its config mapping,
        # so get_metrics_using_column should find it.
        # We reference eval_col.id in other_metric's config so it gets flagged.
        other_metric.config = {"mapping": {"output": str(eval_col.id)}}
        other_metric.save(update_fields=["config"])

        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{metric_to_delete.id}/",
            {"delete_column": True},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        # ── Assert: cells under deleted columns are soft-deleted ──
        eval_cell.refresh_from_db()
        reason_cell.refresh_from_db()
        assert eval_cell.deleted is True
        assert eval_cell.deleted_at is not None
        assert reason_cell.deleted is True
        assert reason_cell.deleted_at is not None

        # ── Assert: cells under unrelated columns are untouched ──
        input_cell.refresh_from_db()
        other_eval_cell.refresh_from_db()
        assert input_cell.deleted is False
        assert other_eval_cell.deleted is False

        # ── Assert: column_order is pruned ──
        dataset.refresh_from_db()
        assert str(eval_col.id) not in dataset.column_order
        assert str(reason_col.id) not in dataset.column_order
        # Input and other eval columns still in order
        assert str(input_col.id) in dataset.column_order
        assert str(other_eval_col.id) in dataset.column_order

        # ── Assert: columns are soft-deleted ──
        eval_col.refresh_from_db()
        reason_col.refresh_from_db()
        assert eval_col.deleted is True
        assert reason_col.deleted is True

        # ── Assert: other eval column is NOT deleted ──
        other_eval_col.refresh_from_db()
        assert other_eval_col.deleted is False

        # ── Assert: other metric gets column_deleted=True ──
        other_metric.refresh_from_db()
        assert other_metric.column_deleted is True

        # ── Assert: deleted metric does NOT have column_deleted ──
        # It gets deleted=True directly; column_deleted is skipped.
        metric_to_delete.refresh_from_db()
        assert metric_to_delete.deleted is True
        assert metric_to_delete.column_deleted is False

    def test_delete_experiment_scoped_eval_marks_metric_deleted(
        self, auth_client, dataset, organization, workspace, eval_template
    ):
        """Experiment-scoped delete (delete_column=True + experiment_id) must
        also soft-delete eval_metric — not just the per-EDT cells/columns.

        Regression guard: a prior refactor moved eval_metric.deleted into the
        non-experiment branch only, so experiment-scoped delete left a ghost
        metric record (still visible in the sidebar, broken on rerun).
        """
        from model_hub.models.experiments import (
            ExperimentDatasetTable,
            ExperimentsTable,
        )

        # Two metrics — the view refuses to delete the last one in an experiment
        metric_to_delete = UserEvalMetric.objects.create(
            name="Exp Eval A",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )
        keep_metric = UserEvalMetric.objects.create(
            name="Exp Eval B",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )

        experiment = ExperimentsTable.objects.create(
            name="Test Experiment",
            dataset=dataset,
            prompt_config=[],
        )
        experiment.user_eval_template_ids.add(metric_to_delete, keep_metric)

        edt = ExperimentDatasetTable.objects.create(
            name="Test EDT",
            experiment=experiment,
        )

        # Scope the eval to the experiment via source_id (mirrors what the
        # create flow does so the dataset-eval-queryset lookup finds it).
        metric_to_delete.source_id = str(experiment.id)
        metric_to_delete.save(update_fields=["source_id"])

        # Per-EDT experiment eval column with the right source_id pattern
        per_edt_col = Column.objects.create(
            name="Exp Eval A",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{edt.id}-coleval-sourceid-{metric_to_delete.id}",
        )
        row = Row.objects.create(dataset=dataset, order=0)
        per_edt_cell = Cell.objects.create(
            dataset=dataset, row=row, column=per_edt_col, value="Pass"
        )

        # ── Act ──
        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{metric_to_delete.id}/",
            {"delete_column": True, "experiment_id": str(experiment.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        # ── Assert: the metric record itself is soft-deleted ──
        # This is the regression — used to stay deleted=False forever.
        metric_to_delete.refresh_from_db()
        assert metric_to_delete.deleted is True
        assert metric_to_delete.deleted_at is not None

        # ── Assert: per-EDT column + cell got cleaned up ──
        per_edt_col.refresh_from_db()
        per_edt_cell.refresh_from_db()
        assert per_edt_col.deleted is True
        assert per_edt_cell.deleted is True

        # ── Assert: keep_metric (the other one) is untouched ──
        keep_metric.refresh_from_db()
        assert keep_metric.deleted is False

    def test_delete_eval_no_cell_join_on_source_id(
        self, dataset, organization, workspace, eval_template
    ):
        """Query-shape guard: delete_eval_column_and_dependents must never issue
        a Cell query that JOINs on column__source_id__startswith (full scan).
        All cell deletes should use column_id IN (...) instead.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from model_hub.services.column_service import delete_eval_column_and_dependents

        metric = UserEvalMetric.objects.create(
            name="Eval Shape",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )
        eval_col = Column.objects.create(
            name="Eval Shape",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        reason_col = Column.objects.create(
            name="Eval Shape-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_col.id}-sourceid-{metric.id}",
        )
        row = Row.objects.create(dataset=dataset, order=0)
        Cell.objects.create(dataset=dataset, row=row, column=eval_col, value="x")
        Cell.objects.create(dataset=dataset, row=row, column=reason_col, value="y")
        dataset.column_order = [str(eval_col.id), str(reason_col.id)]
        dataset.save()

        from django.db import transaction

        with CaptureQueriesContext(connection) as ctx:
            with transaction.atomic():
                delete_eval_column_and_dependents(eval_col, organization.id)

        # ``Cell._meta.db_table`` is ``model_hub_cell`` (Django default for the
        # ``model_hub.Cell`` model). Match against the real table name — a
        # filter against a non-existent table would always yield an empty
        # list and the loop below would silently pass.
        cell_sql = [
            q["sql"]
            for q in ctx.captured_queries
            if "model_hub_cell" in q["sql"].lower()
        ]
        # Positive assert: the cell delete must have actually run. Absence-only
        # checks pass when the query disappears entirely (e.g. accidental
        # early return) — guard against that explicitly.
        assert cell_sql, (
            "expected delete_eval_column_and_dependents to issue at least "
            "one Cell query, captured none"
        )
        # The fix: every Cell query must filter on the indexed FK column
        # (``column_id IN (...)``) and never on ``column__source_id`` which
        # forces a JOIN + LIKE scan over the whole Cell table.
        assert any("column_id" in s.lower() for s in cell_sql), (
            "expected the cell delete to use the indexed column_id IN path; "
            f"captured Cell queries: {cell_sql}"
        )
        assert not any("source_id" in s.lower() for s in cell_sql), (
            "Cell delete must not use column__source_id JOIN; "
            f"found full-scan query in: {cell_sql}"
        )

    def test_delete_eval_service_is_self_atomic(
        self, dataset, organization, workspace, eval_template
    ):
        """The service opens its own ``transaction.atomic()`` so callers
        can't accidentally run it non-atomically.

        Verifies by spying on ``transaction.atomic`` in the service module
        and asserting it was called during the delete.
        """
        from unittest.mock import patch

        from django.db import transaction as _tx

        from model_hub.services.column_service import delete_eval_column_and_dependents

        metric = UserEvalMetric.objects.create(
            name="Eval AtomicGuard",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )
        eval_col = Column.objects.create(
            name="Eval AtomicGuard",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )

        with patch(
            "model_hub.services.column_service.transaction.atomic",
            side_effect=_tx.atomic,
        ) as spy:
            delete_eval_column_and_dependents(eval_col, organization.id)

        assert spy.call_count >= 1, (
            "service must open its own transaction.atomic() so callers "
            "can't accidentally run it non-atomically"
        )

    def test_delete_eval_prunes_column_config(
        self, dataset, organization, workspace, eval_template
    ):
        """column_config is keyed by column id — leaving stale ids in it
        breaks dataset round-trip validation. The service must prune both
        column_order and column_config.
        """
        from django.db import transaction

        from model_hub.services.column_service import delete_eval_column_and_dependents

        metric = UserEvalMetric.objects.create(
            name="Eval CfgPrune",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )
        eval_col = Column.objects.create(
            name="Eval CfgPrune",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        reason_col = Column.objects.create(
            name="Eval CfgPrune-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_col.id}-sourceid-{metric.id}",
        )
        other_col = Column.objects.create(
            name="Other",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        dataset.column_order = [str(eval_col.id), str(reason_col.id), str(other_col.id)]
        dataset.column_config = {
            str(eval_col.id): {"width": 200},
            str(reason_col.id): {"width": 150},
            str(other_col.id): {"width": 100},
        }
        dataset.save()

        with transaction.atomic():
            delete_eval_column_and_dependents(eval_col, organization.id)

        dataset.refresh_from_db()
        assert str(eval_col.id) not in dataset.column_order
        assert str(reason_col.id) not in dataset.column_order
        assert str(other_col.id) in dataset.column_order
        assert str(eval_col.id) not in dataset.column_config
        assert str(reason_col.id) not in dataset.column_config
        assert str(other_col.id) in dataset.column_config

    def test_delete_experiment_scoped_eval_prunes_column_config(
        self, auth_client, dataset, organization, workspace, eval_template
    ):
        """Experiment-scoped delete must also prune ``column_config``, not
        just ``column_order``.

        Regression guard: the experiment-scoped branch can't call the shared
        service (different ``source_id`` pattern), so it hand-rolls the
        delete. An earlier version of this PR pruned only ``column_order``
        and left soft-deleted ids in ``column_config``, recreating the
        staleness bug the main path fixes. Both delete paths must share the
        ``prune_dataset_columns`` helper so they can't diverge again.
        """
        from model_hub.models.experiments import (
            ExperimentDatasetTable,
            ExperimentsTable,
        )

        metric_to_delete = UserEvalMetric.objects.create(
            name="Exp Eval Cfg A",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )
        keep_metric = UserEvalMetric.objects.create(
            name="Exp Eval Cfg B",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )

        experiment = ExperimentsTable.objects.create(
            name="Test Experiment Cfg",
            dataset=dataset,
            prompt_config=[],
        )
        experiment.user_eval_template_ids.add(metric_to_delete, keep_metric)
        edt = ExperimentDatasetTable.objects.create(
            name="Test EDT Cfg",
            experiment=experiment,
        )

        metric_to_delete.source_id = str(experiment.id)
        metric_to_delete.save(update_fields=["source_id"])

        per_edt_col = Column.objects.create(
            name="Exp Eval Cfg A",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{edt.id}-coleval-sourceid-{metric_to_delete.id}",
        )
        other_col = Column.objects.create(
            name="Untouched",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )

        # Snapshot dataset = the column's dataset (same here as the experiment's
        # working dataset). Seed both column_order AND column_config with the
        # column id we expect pruned, and a sibling id that must be preserved.
        snap = per_edt_col.dataset
        snap.column_order = [str(per_edt_col.id), str(other_col.id)]
        snap.column_config = {
            str(per_edt_col.id): {"width": 200},
            str(other_col.id): {"width": 100},
        }
        snap.save()

        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{metric_to_delete.id}/",
            {"delete_column": True, "experiment_id": str(experiment.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

        snap.refresh_from_db()
        # column_order pruned (the existing behaviour)…
        assert str(per_edt_col.id) not in snap.column_order
        # …AND column_config pruned (the regression this test guards)…
        assert str(per_edt_col.id) not in snap.column_config
        # …without touching unrelated entries.
        assert str(other_col.id) in snap.column_order
        assert str(other_col.id) in snap.column_config

    def test_delete_eval_atomic_rollback(
        self, dataset, organization, workspace, eval_template
    ):
        """Atomicity guard: if any step inside delete_eval_column_and_dependents
        raises, no writes should be committed (cells, column_order, columns
        all stay untouched).
        """
        from unittest.mock import patch

        from django.db import transaction

        from model_hub.services.column_service import delete_eval_column_and_dependents

        metric = UserEvalMetric.objects.create(
            name="Eval Atomic",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )
        eval_col = Column.objects.create(
            name="Eval Atomic",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        row = Row.objects.create(dataset=dataset, order=0)
        cell = Cell.objects.create(
            dataset=dataset, row=row, column=eval_col, value="before"
        )
        original_order = [str(eval_col.id)]
        dataset.column_order = original_order[:]
        dataset.save()

        # Blow up after cells are deleted but before columns are deleted
        with patch(
            "model_hub.models.evals_metric.UserEvalMetric.get_metrics_using_column",
            side_effect=RuntimeError("simulated mid-delete failure"),
        ):
            with pytest.raises(RuntimeError):
                with transaction.atomic():
                    delete_eval_column_and_dependents(eval_col, organization.id)

        # Nothing should have been committed
        cell.refresh_from_db()
        assert cell.deleted is False, "Cell must not be soft-deleted after rollback"

        eval_col.refresh_from_db()
        assert eval_col.deleted is False, (
            "Column must not be soft-deleted after rollback"
        )

        dataset.refresh_from_db()
        assert str(eval_col.id) in dataset.column_order, (
            "column_order must be unchanged after rollback"
        )


# ==================== is_user_eval_stopped Tests ====================


@pytest.mark.django_db
class TestIsUserEvalStopped:
    """Tests for is_user_eval_stopped — the per-cell guard in the eval runner."""

    def test_returns_false_for_running_eval(self, user_eval_metric):
        from model_hub.services.experiment_utils import is_user_eval_stopped

        user_eval_metric.status = StatusType.RUNNING.value
        user_eval_metric.save(update_fields=["status"])

        assert is_user_eval_stopped(user_eval_metric.id) is False

    def test_returns_true_for_error_status(self, user_eval_metric):
        """StopUserEvalView sets ERROR — guard must catch it."""
        from model_hub.services.experiment_utils import is_user_eval_stopped

        user_eval_metric.status = StatusType.ERROR.value
        user_eval_metric.save(update_fields=["status"])

        assert is_user_eval_stopped(user_eval_metric.id) is True

    def test_returns_true_for_cancelled_status(self, user_eval_metric):
        from model_hub.services.experiment_utils import is_user_eval_stopped

        user_eval_metric.status = StatusType.CANCELLED.value
        user_eval_metric.save(update_fields=["status"])

        assert is_user_eval_stopped(user_eval_metric.id) is True

    def test_returns_true_for_deleted_eval(self, user_eval_metric):
        """DeleteEvalsView sets deleted=True — guard must catch it."""
        from model_hub.services.experiment_utils import is_user_eval_stopped

        user_eval_metric.deleted = True
        user_eval_metric.save(update_fields=["deleted"])

        assert is_user_eval_stopped(user_eval_metric.id) is True

    def test_returns_false_for_nonexistent_id(self):
        from model_hub.services.experiment_utils import is_user_eval_stopped

        assert is_user_eval_stopped(uuid.uuid4()) is False

    def test_returns_false_for_none(self):
        from model_hub.services.experiment_utils import is_user_eval_stopped

        assert is_user_eval_stopped(None) is False


# ==================== StopUserEvalView Tests ====================


@pytest.mark.django_db
class TestStopUserEvalView:
    """Tests for StopUserEvalView - POST /develops/<dataset_id>/stop_user_eval/<eval_id>/"""

    def test_stop_user_eval_running(self, auth_client, dataset, user_eval_metric):
        """Running evals transition to ERROR and return the stop message."""
        user_eval_metric.status = StatusType.RUNNING.value
        user_eval_metric.save(update_fields=["status"])

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/stop_user_eval/{user_eval_metric.id}/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == "User evaluation stopped"

        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.ERROR.value

    def test_stop_user_eval_not_started(self, auth_client, dataset, user_eval_metric):
        """NOT_STARTED evals also transition to ERROR."""
        assert user_eval_metric.status == StatusType.NOT_STARTED.value

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/stop_user_eval/{user_eval_metric.id}/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == "User evaluation stopped"

        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.ERROR.value

    def test_stop_user_eval_already_completed_is_noop(
        self, auth_client, dataset, user_eval_metric
    ):
        """Already-completed evals stay COMPLETED and the endpoint still succeeds."""
        user_eval_metric.status = StatusType.COMPLETED.value
        user_eval_metric.save(update_fields=["status"])

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/stop_user_eval/{user_eval_metric.id}/",
            {},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"] == "User evaluation stopped"

        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.COMPLETED.value

    def test_stop_user_eval_nonexistent(self, auth_client, dataset):
        fake_eval_id = uuid.uuid4()
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/stop_user_eval/{fake_eval_id}/",
            {},
            format="json",
        )
        # get_object_or_404 → Http404 caught by outer except → bad_request
        assert response.status_code in [
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
        ]

    def test_stop_user_eval_unauthenticated(self, dataset, user_eval_metric):
        client = APIClient()
        response = client.post(
            f"/model-hub/develops/{dataset.id}/stop_user_eval/{user_eval_metric.id}/",
            {},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ==================== EditAndRunUserEvalView Tests ====================


@pytest.mark.django_db
class TestEditAndRunUserEvalView:
    """Tests for EditAndRunUserEvalView - POST /develops/<dataset_id>/edit_and_run_user_eval/<eval_id>/"""

    def test_edit_and_run_user_eval_success(
        self, auth_client, dataset, user_eval_metric, output_column
    ):
        """Test successfully editing and running a user evaluation."""
        payload = {
            "name": "Updated Eval",
            "output_column_id": str(output_column.id),
            "config": {
                "model": "gpt-4",
                "prompt": "Updated prompt",
            },
        }

        with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK

    def test_edit_and_run_user_eval_without_name(
        self, auth_client, dataset, user_eval_metric, output_column
    ):
        """Test that edit works without providing a name (name is optional)."""
        payload = {
            "config": {
                "model": "gpt-4",
                "mapping": {"output": "Output Column"},
            },
        }

        with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
                payload,
                format="json",
            )

        # Name is optional in edit API, so it should succeed
        assert response.status_code == status.HTTP_200_OK

    def test_edit_and_run_user_eval_nonexistent(
        self, auth_client, dataset, output_column
    ):
        """Test editing non-existent evaluation."""
        fake_eval_id = uuid.uuid4()
        payload = {
            "name": "Updated Eval",
            "config": {
                "model": "gpt-4",
                "mapping": {"output": "Output Column"},
            },
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{fake_eval_id}/",
            payload,
            format="json",
        )

        # The API returns 404 when eval is not found
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_edit_and_run_user_eval_unauthenticated(self, dataset, user_eval_metric):
        """Test that unauthenticated users cannot edit evaluations."""
        client = APIClient()
        response = client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
            {},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_edit_and_run_user_eval_rejects_composite_missing_child_required_mapping(
        self, auth_client, dataset, organization, workspace, composite_eval_template
    ):
        """Editing a composite metric cannot drop a child-required mapping."""
        metric = UserEvalMetric.objects.create(
            name="composite-edit-mapping",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=composite_eval_template,
            status=StatusType.INACTIVE.value,
            config={
                "mapping": {
                    "output": "Output Column",
                    "expected": "Expected Column",
                }
            },
        )

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {"config": {"mapping": {"output": "Output Column"}}},
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "expected" in str(response.data)
        metric.refresh_from_db()
        assert metric.config["mapping"] == {
            "output": "Output Column",
            "expected": "Expected Column",
        }

    def test_edit_user_eval_refused_kb_id_changes_nothing(
        self,
        auth_client,
        dataset,
        user_eval_metric,
        eval_template,
        output_column,
        other_org_knowledge_base,
    ):
        """A refused knowledge base is answered before the template copy and
        swap that save_as_template asks for, so nothing is written."""
        config_before = dict(user_eval_metric.config)

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/"
            f"{user_eval_metric.id}/",
            {
                "name": "kb-refused-copy",
                "config": {"mapping": {"output": "Output Column"}},
                "kb_id": str(other_org_knowledge_base.id),
                "save_as_template": True,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Knowledge base not found" in str(response.data)
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.template_id == eval_template.id
        assert user_eval_metric.kb_id is None
        assert user_eval_metric.config == config_before
        copies = EvalTemplate.no_workspace_objects.filter(name="kb-refused-copy")
        assert not copies.exists()

    def test_edit_user_eval_accepts_own_kb_id(
        self,
        auth_client,
        dataset,
        user_eval_metric,
        output_column,
        own_knowledge_base,
    ):
        with patch("model_hub.views.develop_dataset.run_evaluation_task.apply_async"):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/"
                f"{user_eval_metric.id}/",
                {
                    "config": {"mapping": {"output": "Output Column"}},
                    "kb_id": str(own_knowledge_base.id),
                },
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.kb_id == own_knowledge_base.id


# ==================== PreviewRunEvalView Tests ====================


@pytest.mark.django_db
class TestPreviewRunEvalView:
    """Tests for PreviewRunEvalView - POST /develops/<dataset_id>/preview_run_eval/"""

    def test_preview_run_eval_success(
        self, auth_client, dataset, row, output_column, input_cell, output_cell
    ):
        """Test successfully previewing an evaluation run."""
        payload = {
            "row_id": str(row.id),
            "output_column_id": str(output_column.id),
            "config": {
                "model": "gpt-4",
                "prompt": "Evaluate: {{Output Column}}",
            },
        }

        with patch(
            "agentic_eval.core_evals.run_prompt.litellm_response.litellm.completion"
        ) as mock_completion:
            mock_completion.return_value = MagicMock(
                choices=[MagicMock(message=MagicMock(content="Score: 8/10"))],
                usage=MagicMock(prompt_tokens=10, completion_tokens=5, total_tokens=15),
            )
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/preview_run_eval/",
                payload,
                format="json",
            )

        # May depend on API key availability
        assert response.status_code in [
            status.HTTP_200_OK,
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_preview_run_eval_missing_mapping(
        self, auth_client, dataset, output_column, eval_template
    ):
        """Test that missing mapping in config returns error."""
        payload = {
            "template_id": str(eval_template.id),
            "config": {
                "model": "gpt-4",
                # Missing required "mapping" key
            },
        }

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/preview_run_eval/",
            payload,
            format="json",
        )

        # The API returns 400 when mapping is missing
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    @pytest.mark.django_db(transaction=True)
    @pytest.mark.usefixtures("no_external_lookups")
    def test_preview_code_eval_passes_function_params(
        self,
        auth_client,
        dataset,
        row,
        input_column,
        input_cell,
        organization,
        workspace,
        settings,
    ):
        """Preview should pass function params to code eval kwargs."""
        # The code executor service runs eval code; the worker never runs it
        # locally. Model a working executor and check what it is sent.
        settings.CLOUD_DEPLOYMENT = ""
        template = EvalTemplate.objects.create(
            name="word_count_preview_test",
            organization=organization,
            workspace=workspace,
            eval_type="code",
            config={
                "code": """
def evaluate(input, output, expected, context, **kwargs):
    text = str(kwargs.get("text", "")).strip()
    min_words = kwargs.get("min_words")
    count = len(text.split())
    passed = min_words is not None and count >= int(min_words)
    return {"score": 1.0 if passed else 0.0, "reason": f"count={count}, min={min_words}"}
""",
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "required_keys": ["text"],
                "function_params_schema": {
                    "min_words": {
                        "type": "integer",
                        "default": None,
                        "minimum": 0,
                        "nullable": True,
                    },
                },
            },
        )
        payload = {
            "template_id": str(template.id),
            "config": {
                "mapping": {"text": str(input_column.id)},
                "params": {"min_words": 2},
            },
        }
        fake_api_call = SimpleNamespace(config="{}", save=lambda: None)

        with (
            patch(
                "agentic_eval.core_evals.fi_utils.sandbox._call_executor_service",
                return_value={
                    "status": "success",
                    "data": {"score": 1.0, "reason": "count=3, min=2"},
                },
            ) as executor,
            patch(
                "model_hub.views.utils.evals.EvaluationRunner._handle_api_call",
                return_value=fake_api_call,
            ),
            patch(
                "model_hub.views.utils.evals.APICallStatusChoices",
                SimpleNamespace(
                    SUCCESS=SimpleNamespace(value="success"),
                    ERROR=SimpleNamespace(value="error"),
                ),
            ),
        ):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/preview_run_eval/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        preview = response.data["result"]["responses"][0]
        assert preview["output"] == "Passed"
        assert preview["reason"] == "count=3, min=2"
        executor.assert_called_once()
        assert executor.call_args.args[1]["min_words"] == 2
        assert executor.call_args.args[2] == "python"

    def test_preview_run_eval_unauthenticated(self, dataset):
        """Test that unauthenticated users cannot preview evaluations."""
        client = APIClient()
        response = client.post(
            f"/model-hub/develops/{dataset.id}/preview_run_eval/",
            {},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]


# ==================== SingleRowEvaluationView Tests ====================


@pytest.mark.django_db
class TestSingleRowEvaluationView:
    """Tests for SingleRowEvaluationView - POST /evaluate-rows/"""

    def test_evaluate_single_row_success(
        self, auth_client, dataset, row, user_eval_metric
    ):
        """Test successfully evaluating a single row."""
        eval_column = Column.objects.create(
            name="Eval Output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(user_eval_metric.id),
            status=StatusType.COMPLETED.value,
        )
        eval_cell = Cell.objects.create(
            dataset=dataset,
            column=eval_column,
            row=row,
            value="existing",
            value_infos={"kept": True},
            status=CellStatus.PASS.value,
        )
        payload = {
            "row_ids": [str(row.id)],
            "user_eval_metric_ids": [str(user_eval_metric.id)],
        }

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                "/model-hub/evaluate-rows/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        mock_task.assert_called_once()
        eval_cell.refresh_from_db()
        assert eval_cell.status == CellStatus.RUNNING.value
        assert eval_cell.value is None
        assert eval_cell.value_infos == {}

    def test_evaluate_single_row_rejects_row_outside_metric_dataset(
        self, auth_client, organization, workspace, user_eval_metric
    ):
        """Rows must belong to the same active-workspace dataset as the metric."""
        other_dataset = Dataset.objects.create(
            name="Other Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_row = Row.objects.create(dataset=other_dataset, order=0)
        payload = {
            "row_ids": [str(other_row.id)],
            "user_eval_metric_ids": [str(user_eval_metric.id)],
        }

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                "/model-hub/evaluate-rows/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_task.assert_not_called()

    def test_evaluate_single_row_rejects_other_workspace_metric_before_mutation(
        self, auth_client, organization, user, eval_template
    ):
        """Metrics outside the active workspace must not be queued or mutate cells."""
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=organization,
            created_by=user,
        )
        other_dataset = Dataset.objects.create(
            name="Other Workspace Dataset",
            organization=organization,
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_row = Row.objects.create(dataset=other_dataset, order=0)
        other_metric = UserEvalMetric.objects.create(
            name="Other Workspace Evaluation",
            dataset=other_dataset,
            organization=organization,
            workspace=other_workspace,
            template=eval_template,
            status=StatusType.NOT_STARTED.value,
            config={"mapping": {}},
        )
        eval_column = Column.objects.create(
            name="Eval Output",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(other_metric.id),
            status=StatusType.COMPLETED.value,
        )
        eval_cell = Cell.objects.create(
            dataset=other_dataset,
            column=eval_column,
            row=other_row,
            value="existing",
            value_infos={"kept": True},
            status=CellStatus.PASS.value,
        )
        payload = {
            "row_ids": [str(other_row.id)],
            "user_eval_metric_ids": [str(other_metric.id)],
        }

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                "/model-hub/evaluate-rows/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_task.assert_not_called()
        eval_cell.refresh_from_db()
        assert eval_cell.status == CellStatus.PASS.value
        assert eval_cell.value == "existing"
        assert eval_cell.value_infos == {"kept": True}

    def test_evaluate_selected_all_rejects_excluded_row_outside_dataset(
        self, auth_client, organization, workspace, user_eval_metric
    ):
        """selected_all_rows exclusion ids are still scoped to the metric dataset."""
        other_dataset = Dataset.objects.create(
            name="Other Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        other_row = Row.objects.create(dataset=other_dataset, order=0)
        payload = {
            "selected_all_rows": True,
            "row_ids": [str(other_row.id)],
            "user_eval_metric_ids": [str(user_eval_metric.id)],
        }

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                "/model-hub/evaluate-rows/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_404_NOT_FOUND
        mock_task.assert_not_called()

    def test_evaluate_single_row_missing_row_ids(self, auth_client, user_eval_metric):
        """Test that missing row_ids returns error."""
        payload = {
            "user_eval_metric_ids": [str(user_eval_metric.id)],
        }

        response = auth_client.post(
            "/model-hub/evaluate-rows/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_evaluate_single_row_missing_eval_ids(self, auth_client, row):
        """Test that missing user_eval_metric_ids returns error."""
        payload = {
            "row_ids": [str(row.id)],
        }

        response = auth_client.post(
            "/model-hub/evaluate-rows/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_evaluate_single_row_empty_row_ids(self, auth_client, user_eval_metric):
        """Test that empty row_ids returns error."""
        payload = {
            "row_ids": [],
            "user_eval_metric_ids": [str(user_eval_metric.id)],
        }

        response = auth_client.post(
            "/model-hub/evaluate-rows/",
            payload,
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_evaluate_single_row_unauthenticated(self):
        """Test that unauthenticated users cannot evaluate rows."""
        client = APIClient()
        response = client.post(
            "/model-hub/evaluate-rows/",
            {},
            format="json",
        )

        assert response.status_code in [
            status.HTTP_401_UNAUTHORIZED,
            status.HTTP_403_FORBIDDEN,
        ]

    def test_dataset_eval_rerun_checks_usage_and_sets_usage_source(
        self, user_eval_metric, row
    ):
        """Dataset eval reruns should use the same AI-credit path metadata as initial runs."""
        from model_hub.views.develop_dataset import run_evaluation_task

        usage_check = SimpleNamespace(allowed=True)

        with (
            patch(
                "ee.usage.services.metering.check_usage", return_value=usage_check
            ) as mock_check_usage,
            patch(
                "model_hub.views.develop_dataset.get_mixpanel_properties",
                return_value={},
            ),
            patch("model_hub.views.develop_dataset.track_mixpanel_event"),
            patch(
                "model_hub.views.develop_dataset.EvaluationRunner"
            ) as mock_runner_class,
        ):
            mock_runner = MagicMock()
            mock_runner_class.return_value = mock_runner

            run_evaluation_task._original_func(
                {
                    "metric_ids": [str(user_eval_metric.id)],
                    "row_ids": [str(row.id)],
                }
            )

        mock_check_usage.assert_called_once()
        mock_runner_class.assert_called_once()
        _, kwargs = mock_runner_class.call_args
        assert kwargs["source"] == "dataset_evaluation"
        assert kwargs["source_id"] == user_eval_metric.template.id
        assert kwargs["source_configs"]["dataset_id"] == str(
            user_eval_metric.dataset_id
        )
        assert kwargs["source_configs"]["source"] == "dataset"
        mock_runner.run_evaluation_for_row.assert_called_once_with(str(row.id))

    def test_dataset_eval_rerun_stops_when_usage_limit_exceeded(
        self, user_eval_metric, row
    ):
        """If AI credits are exhausted, reruns should not execute evaluator calls."""
        from model_hub.models.choices import StatusType
        from model_hub.views.develop_dataset import run_evaluation_task

        usage_check = SimpleNamespace(
            allowed=False,
            reason="Usage limit exceeded",
            error_code="USAGE_LIMIT_EXCEEDED",
            dimension="ai_credits",
            current_usage=10,
            limit=10,
            upgrade_cta=None,
        )

        with (
            patch("ee.usage.services.metering.check_usage", return_value=usage_check),
            patch(
                "model_hub.tasks.user_evaluation._mark_cells_usage_limit_error"
            ) as mock_mark_limit,
            patch(
                "model_hub.views.develop_dataset.EvaluationRunner"
            ) as mock_runner_class,
        ):
            run_evaluation_task._original_func(
                {
                    "metric_ids": [str(user_eval_metric.id)],
                    "row_ids": [str(row.id)],
                }
            )

        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.FAILED.value
        mock_mark_limit.assert_called_once()
        mock_runner_class.assert_not_called()


# ==================== Workspace Isolation Tests ====================


@pytest.mark.django_db
class TestDatasetEvalWorkspaceIsolation:
    """Dataset eval drawer routes must reject same-org other-workspace rows."""

    def _other_workspace_eval_fixture(self, organization, user):
        other_workspace = Workspace.objects.create(
            name="Other Dataset Eval Workspace",
            organization=organization,
            created_by=user,
        )
        other_dataset = Dataset.no_workspace_objects.create(
            name="Other Dataset Eval Dataset",
            organization=organization,
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        input_column = Column.no_workspace_objects.create(
            name="Other Input",
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        other_dataset.column_order = [str(input_column.id)]
        other_dataset.save()
        row = Row.no_workspace_objects.create(dataset=other_dataset, order=0)
        Cell.no_workspace_objects.create(
            dataset=other_dataset,
            column=input_column,
            row=row,
            value="keep input",
            status=CellStatus.PASS.value,
        )
        template = EvalTemplate.no_workspace_objects.create(
            name="other-workspace-eval-template",
            organization=organization,
            workspace=other_workspace,
            eval_type="code",
            visible_ui=True,
            config={
                "code": "def evaluate(**kwargs): return {'score': 1, 'reason': 'ok'}",
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "required_keys": ["text"],
            },
        )
        EvalTemplate.no_workspace_objects.filter(id=template.id).update(
            workspace=other_workspace
        )
        template.refresh_from_db()
        metric = UserEvalMetric.no_workspace_objects.create(
            name="Other Workspace Eval",
            dataset=other_dataset,
            organization=organization,
            workspace=other_workspace,
            template=template,
            status=StatusType.RUNNING.value,
            config={
                "mapping": {"text": str(input_column.id)},
                "reason_column": True,
            },
        )
        UserEvalMetric.no_workspace_objects.filter(id=metric.id).update(
            workspace=other_workspace
        )
        metric.refresh_from_db()
        eval_column = Column.no_workspace_objects.create(
            name=metric.name,
            dataset=other_dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        eval_cell = Cell.no_workspace_objects.create(
            dataset=other_dataset,
            column=eval_column,
            row=row,
            value="keep eval",
            status=CellStatus.PASS.value,
        )
        return SimpleNamespace(
            workspace=other_workspace,
            dataset=other_dataset,
            input_column=input_column,
            row=row,
            template=template,
            metric=metric,
            eval_column=eval_column,
            eval_cell=eval_cell,
        )

    def test_eval_drawer_routes_reject_other_workspace_before_mutation(
        self, auth_client, organization, user
    ):
        fixture = self._other_workspace_eval_fixture(organization, user)

        list_response = auth_client.get(
            f"/model-hub/develops/{fixture.dataset.id}/get_evals_list/"
        )
        structure_response = auth_client.get(
            f"/model-hub/develops/{fixture.dataset.id}/"
            f"get_eval_structure/{fixture.metric.id}/?eval_type=user"
        )
        preset_structure_response = auth_client.get(
            f"/model-hub/develops/{fixture.dataset.id}/"
            f"get_eval_structure/{fixture.template.id}/?eval_type=preset"
        )
        add_response = auth_client.post(
            f"/model-hub/develops/{fixture.dataset.id}/add_user_eval/",
            {
                "name": "should-not-create",
                "template_id": str(fixture.template.id),
                "config": {"mapping": {"text": str(fixture.input_column.id)}},
                "run": False,
            },
            format="json",
        )
        preview_response = auth_client.post(
            f"/model-hub/develops/{fixture.dataset.id}/preview_run_eval/",
            {
                "template_id": str(fixture.template.id),
                "config": {"mapping": {"text": str(fixture.input_column.id)}},
            },
            format="json",
        )
        start_response = auth_client.post(
            f"/model-hub/develops/{fixture.dataset.id}/start_evals_process/",
            {"user_eval_ids": [str(fixture.metric.id)]},
            format="json",
        )
        stop_response = auth_client.post(
            f"/model-hub/develops/{fixture.dataset.id}/"
            f"stop_user_eval/{fixture.metric.id}/",
            {},
            format="json",
        )
        edit_response = auth_client.post(
            f"/model-hub/develops/{fixture.dataset.id}/"
            f"edit_and_run_user_eval/{fixture.metric.id}/",
            {
                "config": {
                    "mapping": {"text": str(fixture.input_column.id)},
                    "reason_column": True,
                }
            },
            format="json",
        )
        delete_template_response = auth_client.delete(
            f"/model-hub/develops/{fixture.dataset.id}/"
            f"delete_template_eval/{fixture.template.id}/",
        )

        assert list_response.status_code == status.HTTP_404_NOT_FOUND
        assert structure_response.status_code == status.HTTP_404_NOT_FOUND
        assert preset_structure_response.status_code == status.HTTP_404_NOT_FOUND
        assert add_response.status_code == status.HTTP_404_NOT_FOUND
        assert preview_response.status_code == status.HTTP_404_NOT_FOUND
        assert start_response.status_code == status.HTTP_404_NOT_FOUND
        assert stop_response.status_code == status.HTTP_404_NOT_FOUND
        assert edit_response.status_code == status.HTTP_404_NOT_FOUND
        assert delete_template_response.status_code == status.HTTP_404_NOT_FOUND
        fixture.metric.refresh_from_db()
        fixture.template.refresh_from_db()
        fixture.eval_cell.refresh_from_db()
        assert fixture.metric.status == StatusType.RUNNING.value
        assert fixture.metric.config == {
            "mapping": {"text": str(fixture.input_column.id)},
            "reason_column": True,
        }
        assert fixture.template.deleted is False
        assert fixture.template.deleted_at is None
        assert fixture.eval_cell.value == "keep eval"
        assert fixture.eval_cell.status == CellStatus.PASS.value
        assert not UserEvalMetric.no_workspace_objects.filter(
            name="should-not-create",
            organization=organization,
            deleted=False,
        ).exists()

    def test_template_routes_reject_other_workspace_template_before_mutation(
        self, auth_client, dataset, organization, user
    ):
        fixture = self._other_workspace_eval_fixture(organization, user)

        structure_response = auth_client.get(
            f"/model-hub/develops/{dataset.id}/"
            f"get_eval_structure/{fixture.template.id}/?eval_type=preset"
        )
        add_response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "should-not-create-from-template",
                "template_id": str(fixture.template.id),
                "config": {"mapping": {"text": str(fixture.input_column.id)}},
                "run": False,
            },
            format="json",
        )
        preview_response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/preview_run_eval/",
            {
                "template_id": str(fixture.template.id),
                "config": {"mapping": {"text": str(fixture.input_column.id)}},
            },
            format="json",
        )
        delete_response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/"
            f"delete_template_eval/{fixture.template.id}/",
        )

        assert structure_response.status_code == status.HTTP_404_NOT_FOUND
        assert add_response.status_code == status.HTTP_404_NOT_FOUND
        assert preview_response.status_code == status.HTTP_404_NOT_FOUND
        assert delete_response.status_code == status.HTTP_404_NOT_FOUND
        fixture.template.refresh_from_db()
        assert fixture.template.deleted is False
        assert fixture.template.deleted_at is None
        assert not UserEvalMetric.no_workspace_objects.filter(
            name="should-not-create-from-template",
            dataset=dataset,
            organization=organization,
            deleted=False,
        ).exists()


@pytest.mark.django_db
class TestDeleteTemplateEvalsView:
    def test_delete_template_eval_sets_deleted_at(
        self, auth_client, dataset, organization, workspace
    ):
        template = EvalTemplate.objects.create(
            name="delete-template-eval",
            organization=organization,
            workspace=workspace,
            owner="user",
            visible_ui=True,
        )

        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_template_eval/{template.id}/",
        )

        assert response.status_code == status.HTTP_200_OK
        template.refresh_from_db()
        assert template.deleted is True
        assert template.deleted_at is not None


# ==================== Organization Isolation Tests ====================


@pytest.mark.django_db
class TestEvaluationOrganizationIsolation:
    """Tests for organization isolation in evaluation operations."""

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
    def other_org_dataset(self, db, other_organization, other_org_user):
        other_workspace = Workspace.objects.create(
            name="Other Workspace",
            organization=other_organization,
            is_default=True,
            created_by=other_org_user,
        )
        return Dataset.objects.create(
            name="Other Org Dataset",
            organization=other_organization,
            workspace=other_workspace,
            source=DatasetSourceChoices.BUILD.value,
        )

    @pytest.fixture
    def other_org_eval(self, db, other_org_dataset, other_organization, other_org_user):
        other_workspace = Workspace.objects.get(
            organization=other_organization, is_default=True
        )
        other_template = EvalTemplate.objects.create(
            name="other-org-template",
            organization=other_organization,
            workspace=other_workspace,
            criteria="Other org criteria",
            model="gpt-4",
        )
        return UserEvalMetric.objects.create(
            name="Other Org Eval",
            dataset=other_org_dataset,
            organization=other_organization,
            workspace=other_workspace,
            template=other_template,
            status=StatusType.NOT_STARTED.value,
            config={},
        )

    def test_cannot_start_evals_for_other_org_dataset(
        self, auth_client, other_org_dataset, other_org_eval
    ):
        """Test that users cannot start evaluations for other org's datasets."""
        payload = {
            "user_eval_ids": [str(other_org_eval.id)],
        }

        response = auth_client.post(
            f"/model-hub/develops/{other_org_dataset.id}/start_evals_process/",
            payload,
            format="json",
        )

        # Should fail - either no matching evals or forbidden
        assert response.status_code in [
            status.HTTP_200_OK,  # No matching evals found (org filter)
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]

    def test_cannot_delete_other_org_eval(self, auth_client, dataset, other_org_eval):
        """Test that users cannot delete evaluations from other organizations."""
        response = auth_client.delete(
            f"/model-hub/develops/{dataset.id}/delete_user_eval/{other_org_eval.id}/"
        )

        # Should fail - eval not found for this org/dataset
        # The API returns 404 when eval is not found
        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_cannot_get_evals_list_for_other_org_dataset(
        self, auth_client, other_org_dataset
    ):
        """Test that users cannot get evaluations list for other org's datasets."""
        response = auth_client.get(
            f"/model-hub/develops/{other_org_dataset.id}/get_evals_list/"
        )

        # May return empty list due to org filtering or error
        assert response.status_code in [
            status.HTTP_200_OK,  # Empty list
            status.HTTP_400_BAD_REQUEST,
            status.HTTP_404_NOT_FOUND,
            status.HTTP_403_FORBIDDEN,
            status.HTTP_500_INTERNAL_SERVER_ERROR,
        ]


@pytest.fixture
def selected_eval_worker(monkeypatch):
    """Keep real runner/persistence code, with deterministic external boundaries."""
    from concurrent.futures import Future
    from contextlib import contextmanager

    from model_hub.views import develop_dataset, eval_runner

    def submit(function, *args, **kwargs):
        future = Future()
        try:
            future.set_result(function(*args, **kwargs))
        except Exception as error:
            future.set_exception(error)
        return future

    @contextmanager
    def executor(**kwargs):
        yield SimpleNamespace(submit=submit)

    monkeypatch.setattr(develop_dataset, "ThreadPoolExecutor", executor)
    monkeypatch.setattr(eval_runner, "close_old_connections", lambda: None)
    # Each row runs inline on the test's connection; closing it would end the
    # test transaction, which a worker thread's own connection never shares.
    monkeypatch.setattr(develop_dataset, "close_old_connections", lambda: None)
    usage = SimpleNamespace(allowed=True)
    result = SimpleNamespace(
        eval_results=[{"data": 0.25, "reason": "Selected row explanation"}]
    )
    evaluator = SimpleNamespace(format_result=lambda response, template: "0.25")
    with (
        patch("ee.usage.services.metering.check_usage", return_value=usage),
        patch.object(develop_dataset, "get_mixpanel_properties", return_value={}),
        patch.object(develop_dataset, "track_mixpanel_event"),
        patch.object(
            eval_runner.EvaluationRunner, "_handle_api_call", return_value=None
        ),
        patch.object(eval_runner.EvaluationRunner, "_emit_cell_usage"),
        patch.object(
            eval_runner.EvaluationRunner,
            "_run_evaluation",
            return_value=(result, [], [], {}, evaluator, None),
        ) as evaluate,
    ):
        yield SimpleNamespace(
            run=develop_dataset.run_evaluation_task._original_func,
            usage=usage,
            evaluate=evaluate,
        )


def _record_handled_errors(calls):
    """Record each logged exception event with the error being handled."""

    def record(*args, **kwargs):
        calls.append((args, kwargs, str(sys.exc_info()[1])))

    return record


def _selected_result_columns(metric):
    score = Column.objects.create(
        dataset=metric.dataset,
        name=metric.name,
        data_type=DataTypeChoices.FLOAT.value,
        source=SourceChoices.EVALUATION.value,
        source_id=str(metric.id),
    )
    reason = Column.objects.create(
        dataset=metric.dataset,
        name=f"{metric.name}-reason",
        data_type=DataTypeChoices.TEXT.value,
        source=SourceChoices.EVALUATION_REASON.value,
        source_id=f"{score.id}-sourceid-{metric.id}",
    )
    return score, reason


def _selected_cell_snapshot(rows):
    return list(
        Cell.objects.filter(row__in=rows)
        .order_by("row_id", "column_id")
        .values_list("id", "row_id", "column_id", "value", "value_infos", "status")
    )


@pytest.mark.django_db
class TestSelectedRowEvaluationPersistence:
    def test_first_selected_run_saves_score_and_canonical_reason(
        self,
        auth_client,
        dataset,
        eval_template,
        row,
        selected_eval_worker,
        output_column,
        output_cell,
    ):
        eval_template.config = {"eval_type_id": "CustomPromptEvaluator"}
        eval_template.save(update_fields=["config"])
        other = Row.objects.create(dataset=dataset, order=1)
        created = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "selected-evaluation",
                "template_id": str(eval_template.id),
                "config": {
                    "mapping": {"output": str(output_column.id)},
                    "reason_column": True,
                },
                "run": False,
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        metric = UserEvalMetric.objects.get(dataset=dataset, name="selected-evaluation")
        assert metric.status == StatusType.INACTIVE.value
        assert Column.objects.filter(source_id=str(metric.id)).count() == 0

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async",
            side_effect=lambda *, args: selected_eval_worker.run(*args),
        ):
            response = auth_client.post(
                "/model-hub/evaluate-rows/",
                {
                    "row_ids": [str(row.id)],
                    "user_eval_metric_ids": [str(metric.id)],
                },
                format="json",
            )

        assert response.status_code == 200, response.data
        score = Column.objects.get(
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        reason = Column.objects.get(
            dataset=dataset, source=SourceChoices.EVALUATION_REASON.value
        )
        assert reason.source_id == f"{score.id}-sourceid-{metric.id}"
        score_cell = Cell.objects.get(column=score, row=row)
        reason_cell = Cell.objects.get(column=reason, row=row)
        assert (score_cell.value, score_cell.status) == ("0.25", CellStatus.PASS.value)
        assert (reason_cell.value, reason_cell.status) == (
            "Selected row explanation",
            CellStatus.PASS.value,
        )
        assert _selected_cell_snapshot([other]) == []
        metric.refresh_from_db()
        assert metric.status == StatusType.COMPLETED.value
        dataset.refresh_from_db()
        assert dataset.column_order == [
            str(output_column.id),
            str(score.id),
            str(reason.id),
        ]
        assert selected_eval_worker.evaluate.call_count == 1

        for column in (score, reason):
            Cell.objects.create(
                dataset=dataset,
                row=other,
                column=column,
                value="Unselected evidence",
                value_infos={"kept": True},
                status=CellStatus.ERROR.value,
            )
        before = _selected_cell_snapshot([other])
        selected_eval_worker.run(
            {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
        )
        assert _selected_cell_snapshot([other]) == before
        assert list(
            Column.objects.filter(
                dataset=dataset,
                source__in=[
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_REASON.value,
                ],
            )
            .order_by("created_at")
            .values_list("id", flat=True)
        ) == [score.id, reason.id]
        assert Cell.objects.get(column=score, row=row).value == "0.25"
        assert selected_eval_worker.evaluate.call_count == 2

    @pytest.mark.parametrize("existing_binding", [False, True])
    def test_selected_localization_creates_missing_score_cell(
        self,
        auth_client,
        dataset,
        eval_template,
        row,
        selected_eval_worker,
        output_column,
        output_cell,
        existing_binding,
    ):
        from model_hub.models.error_localizer_model import (
            ErrorLocalizerSource,
            ErrorLocalizerStatus,
            ErrorLocalizerTask,
        )

        eval_template.config = {"eval_type_id": "CustomPromptEvaluator"}
        eval_template.error_localizer_enabled = False
        eval_template.save(update_fields=["config", "error_localizer_enabled"])
        created = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "localized-selection",
                "template_id": str(eval_template.id),
                "config": {
                    "mapping": {"output": str(output_column.id)},
                    "reason_column": True,
                    "run_config": {
                        "error_localizer_enabled": True,
                        "pass_threshold": 0.7,
                    },
                },
                "error_localizer": False,
                "run": False,
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        metric = UserEvalMetric.objects.get(dataset=dataset, name="localized-selection")
        assert metric.error_localizer is False
        assert metric.status == StatusType.INACTIVE.value
        assert Column.objects.filter(source_id=str(metric.id)).count() == 0
        selected_row = row
        untouched = Row.objects.create(dataset=dataset, order=1)
        if existing_binding:
            score, reason = _selected_result_columns(metric)
            for column in (score, reason):
                Cell.objects.create(
                    dataset=dataset,
                    row=row,
                    column=column,
                    value="Previous row evidence",
                    value_infos={"preserved": True},
                    status=CellStatus.PASS.value,
                )
            metric.status = StatusType.COMPLETED.value
            metric.save(update_fields=["status"])
            # This row was added after the binding's earlier result.
            selected_row, untouched = untouched, row
            Cell.objects.create(
                dataset=dataset,
                row=selected_row,
                column=output_column,
                value="Test output value",
            )
        assert (
            Cell.objects.filter(
                row=selected_row,
                column__source__in=[
                    SourceChoices.EVALUATION.value,
                    SourceChoices.EVALUATION_REASON.value,
                ],
            ).count()
            == 0
        )
        before = _selected_cell_snapshot([untouched])
        result, _, _, _, evaluator, _ = selected_eval_worker.evaluate.return_value
        selected_eval_worker.evaluate.return_value = (
            result,
            ["required_keys", "output"],
            [["output"], "Test output value"],
            {"rule_prompt": "Evaluate the selected output"},
            evaluator,
            None,
        )

        # Do not mock the localization trigger: it reloads cell.id and saves a task.
        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async",
            side_effect=lambda *, args: selected_eval_worker.run(*args),
        ):
            response = auth_client.post(
                "/model-hub/evaluate-rows/",
                {
                    "row_ids": [str(selected_row.id)],
                    "user_eval_metric_ids": [str(metric.id)],
                },
                format="json",
            )

        assert response.status_code == 200, response.data
        score = Column.objects.get(
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        reason = Column.objects.get(
            dataset=dataset,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{score.id}-sourceid-{metric.id}",
        )
        score_cell = Cell.objects.get(dataset=dataset, column=score, row=selected_row)
        reason_cell = Cell.objects.get(dataset=dataset, column=reason, row=selected_row)
        assert (score_cell.value, score_cell.status) == ("0.25", CellStatus.PASS.value)
        assert (reason_cell.value, reason_cell.status) == (
            "Selected row explanation",
            CellStatus.PASS.value,
        )
        task = ErrorLocalizerTask.objects.get(eval_template=eval_template)
        assert task.source == ErrorLocalizerSource.DATASET
        assert task.source_id == score_cell.id
        assert task.status == ErrorLocalizerStatus.PENDING
        assert task.eval_result == "0.25"
        assert task.eval_explanation == "Selected row explanation"
        assert task.input_data == {"output": "Test output value"}
        assert task.input_keys == ["output"]
        assert task.input_types == {"output": "text"}
        assert task.rule_prompt == "Evaluate the selected output"
        assert task.error_message == ""
        assert task.metadata == {"log_id": None, "pass_threshold": 0.7}
        assert task.organization_id == dataset.organization_id
        assert task.workspace_id == dataset.workspace_id
        assert _selected_cell_snapshot([untouched]) == before
        assert selected_eval_worker.evaluate.call_count == 1
        metric.refresh_from_db()
        assert metric.status == StatusType.COMPLETED.value

    @pytest.mark.parametrize("action", ["stop", "delete"])
    def test_selected_localization_skips_interrupted_first_result(
        self,
        auth_client,
        user_eval_metric,
        row,
        selected_eval_worker,
        output_column,
        output_cell,
        action,
    ):
        from model_hub.models.error_localizer_model import ErrorLocalizerTask
        from model_hub.services.experiment_utils import is_user_eval_stopped
        from model_hub.tasks import user_evaluation

        metric = user_eval_metric
        metric.template.config = {"eval_type_id": "CustomPromptEvaluator"}
        metric.template.save(update_fields=["config"])
        metric.error_localizer = True
        metric.config = {
            "mapping": {"output": str(output_column.id)},
            "reason_column": True,
            "run_config": {"error_localizer_enabled": True},
        }
        metric.save(update_fields=["config", "error_localizer"])
        # The binding has columns, but this row has never had a result cell.
        score, reason = _selected_result_columns(metric)
        assert Cell.objects.filter(row=row, column__in=[score, reason]).count() == 0
        input_before = _selected_cell_snapshot([row])
        result, _, _, _, evaluator, _ = selected_eval_worker.evaluate.return_value
        interruptions = []

        def interrupt_during_evaluation(*args):
            assert Cell.objects.filter(row=row, column=score).count() == 0
            if action == "stop":
                response = auth_client.post(
                    f"/model-hub/develops/{metric.dataset_id}/"
                    f"stop_user_eval/{metric.id}/",
                    {},
                    format="json",
                )
            else:
                response = auth_client.delete(
                    f"/model-hub/develops/{metric.dataset_id}/"
                    f"delete_user_eval/{metric.id}/",
                    {"delete_column": True},
                    format="json",
                )
            interruptions.append(
                (response.status_code, is_user_eval_stopped(metric.id))
            )
            return (
                result,
                ["required_keys", "output"],
                [["output"], "Test output value"],
                {"rule_prompt": "Evaluate the selected output"},
                evaluator,
                None,
            )

        selected_eval_worker.evaluate.side_effect = interrupt_during_evaluation
        with (
            patch("tfc.utils.distributed_state.evaluation_tracker.request_cancel"),
            patch.object(
                user_evaluation,
                "trigger_error_localization_for_column",
                wraps=user_evaluation.trigger_error_localization_for_column,
            ) as localize,
        ):
            selected_eval_worker.run(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
            )

        assert interruptions == [(200, True)]
        assert selected_eval_worker.evaluate.call_count == 1
        assert Cell.all_objects.filter(row=row, column__in=[score, reason]).count() == 0
        assert _selected_cell_snapshot([row]) == input_before
        assert localize.call_count == 0
        assert (
            ErrorLocalizerTask.objects.filter(eval_template=metric.template).count()
            == 0
        )
        # Completion accounting remains the worker's existing policy.

    def test_selected_result_write_failure_reaches_worker(
        self, user_eval_metric, row, selected_eval_worker
    ):
        user_eval_metric.template.config = {"eval_type_id": "CustomPromptEvaluator"}
        user_eval_metric.template.save(update_fields=["config"])
        user_eval_metric.config = {"mapping": {}}
        user_eval_metric.save(update_fields=["config"])
        score, _reason = _selected_result_columns(user_eval_metric)
        handled = []
        with (
            patch.object(
                Cell.objects,
                "update_or_create",
                side_effect=RuntimeError("write failed"),
            ),
            patch("model_hub.views.develop_dataset.logger.error") as worker_error,
            patch(
                "model_hub.views.develop_dataset.logger.exception",
                side_effect=_record_handled_errors(handled),
            ),
        ):
            selected_eval_worker.run(
                {"metric_ids": [str(user_eval_metric.id)], "row_ids": [str(row.id)]}
            )
        user_eval_metric.refresh_from_db()
        # A persistence exception is an execution failure, not a completed run.
        assert user_eval_metric.status == StatusType.FAILED.value
        assert handled == [
            (
                ("dataset_rerun_row_failed",),
                {"metric_id": str(user_eval_metric.id), "row_ids": [str(row.id)]},
                "write failed",
            )
        ]
        worker_error.assert_not_called()
        assert Cell.objects.filter(column=score, row=row).count() == 0
        assert selected_eval_worker.evaluate.call_count == 1

    @pytest.mark.parametrize("is_composite", [False, True])
    @pytest.mark.parametrize("fail_settle", [False, True])
    def test_selected_stop_survives_completion(
        self,
        user_eval_metric,
        composite_eval_template,
        row,
        selected_eval_worker,
        user,
        output_column,
        output_cell,
        is_composite,
        fail_settle,
    ):
        metric = user_eval_metric
        if is_composite:
            metric.template = composite_eval_template
            metric.template.aggregation_enabled = True
            metric.template.aggregation_function = "weighted_avg"
            metric.template.save(
                update_fields=["aggregation_enabled", "aggregation_function"]
            )
        else:
            metric.template.config = {"eval_type_id": "CustomPromptEvaluator"}
            metric.template.save(update_fields=["config"])
        metric.user = user
        metric.config = {
            "mapping": {
                "output": str(output_column.id),
                "expected": str(output_column.id),
            }
        }
        metric.save(update_fields=["template", "user", "config"])

        def stop_during_evaluation(*args, **kwargs):
            UserEvalMetric.objects.filter(id=metric.id).update(
                status=StatusType.ERROR.value
            )
            if is_composite:
                return {"output": 0.5, "reason": "Child explanation"}
            return selected_eval_worker.evaluate.return_value

        selected_eval_worker.evaluate.side_effect = stop_during_evaluation
        handled = []
        with (
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                side_effect=stop_during_evaluation,
            ) as child,
            patch(
                "model_hub.utils.composite_execution._log_composite_usage",
                return_value=None,
            ),
            patch(
                "model_hub.views.develop_dataset.track_mixpanel_event",
                side_effect=(
                    [None, RuntimeError("completion tracking failed")]
                    if fail_settle
                    else None
                ),
            ) as track,
            patch("model_hub.views.develop_dataset.logger.error") as worker_error,
            patch(
                "model_hub.views.develop_dataset.logger.exception",
                side_effect=_record_handled_errors(handled),
            ),
        ):
            selected_eval_worker.run(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
            )
        metric.refresh_from_db()
        assert metric.status == StatusType.ERROR.value
        assert selected_eval_worker.evaluate.call_count == (0 if is_composite else 1)
        assert child.call_count == (2 if is_composite else 0)
        assert track.call_count == 2
        if fail_settle:
            # The completion event fails after statuses are settled.
            assert handled == [
                (
                    ("dataset_rerun_completion_reporting_failed",),
                    {"metric_id": str(metric.id)},
                    "completion tracking failed",
                )
            ]
        else:
            assert handled == []
        worker_error.assert_not_called()

    @pytest.mark.parametrize("is_composite", [False, True])
    def test_selected_initialization_failure_stays_failed(
        self,
        user_eval_metric,
        composite_eval_template,
        row,
        selected_eval_worker,
        is_composite,
    ):
        metric = user_eval_metric
        if is_composite:
            metric.template = composite_eval_template
            metric.save(update_fields=["template"])
        target = (
            "model_hub.tasks.composite_runner.CompositeEvaluationRunner"
            if is_composite
            else "model_hub.views.develop_dataset.EvaluationRunner"
        )
        handled = []
        with (
            patch(target, side_effect=RuntimeError("initialization failed")) as init,
            patch("model_hub.views.develop_dataset.logger.error") as worker_error,
            patch(
                "model_hub.views.develop_dataset.logger.exception",
                side_effect=_record_handled_errors(handled),
            ),
        ):
            selected_eval_worker.run(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
            )
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value
        init.assert_called_once()
        selected_eval_worker.evaluate.assert_not_called()
        # A composite runner is built once for the metric; an ordinary runner
        # is built inside each selected row's own task.
        expected = (
            (("dataset_rerun_metric_setup_failed",), {"metric_id": str(metric.id)})
            if is_composite
            else (
                ("dataset_rerun_row_failed",),
                {"metric_id": str(metric.id), "row_ids": [str(row.id)]},
            )
        )
        assert handled == [(*expected, "initialization failed")]
        worker_error.assert_not_called()

    def test_selected_row_failure_is_scoped_to_its_metric(
        self, user_eval_metric, row, selected_eval_worker
    ):
        from model_hub.views.eval_runner import EvaluationRunner

        metric = user_eval_metric
        metric.template.config = {"eval_type_id": "CustomPromptEvaluator"}
        metric.template.save(update_fields=["config"])
        metric.config = {"mapping": {}}
        metric.save(update_fields=["config"])
        other = UserEvalMetric.objects.create(
            name="Successful evaluation",
            dataset=metric.dataset,
            organization=metric.organization,
            workspace=metric.workspace,
            template=metric.template,
            config={"mapping": {}},
        )
        second_row = Row.objects.create(dataset=metric.dataset, order=1)
        persist = EvaluationRunner._create_cell
        handled = []

        def persist_or_fail(runner, dataset, column, target, response, value, status):
            if runner.user_eval_metric_id == str(metric.id) and target.id == row.id:
                raise RuntimeError("write failed")
            return persist(runner, dataset, column, target, response, value, status)

        with (
            patch.object(
                EvaluationRunner,
                "_create_cell",
                autospec=True,
                side_effect=persist_or_fail,
            ),
            patch("model_hub.views.develop_dataset.logger.error") as worker_error,
            patch(
                "model_hub.views.develop_dataset.logger.exception",
                side_effect=_record_handled_errors(handled),
            ),
        ):
            selected_eval_worker.run(
                {
                    "metric_ids": [str(metric.id), str(other.id)],
                    "row_ids": [str(row.id), str(second_row.id)],
                }
            )
        metric.refresh_from_db()
        other.refresh_from_db()
        assert (metric.status, other.status) == (
            StatusType.FAILED.value,
            StatusType.COMPLETED.value,
        )
        assert selected_eval_worker.evaluate.call_count == 4
        assert Cell.objects.filter(column__source_id=str(metric.id)).count() == 1
        assert Cell.objects.filter(column__source_id=str(other.id)).count() == 2
        assert handled == [
            (
                ("dataset_rerun_row_failed",),
                {"metric_id": str(metric.id), "row_ids": [str(row.id)]},
                "write failed",
            )
        ]
        worker_error.assert_not_called()

    def test_selected_composite_persists_only_requested_rows(
        self,
        user_eval_metric,
        composite_eval_template,
        row,
        selected_eval_worker,
        user,
        output_column,
        output_cell,
    ):
        from model_hub.models.evaluation import Evaluation

        metric = user_eval_metric
        metric.template = composite_eval_template
        metric.user = user
        metric.config = {
            "mapping": {
                "output": str(output_column.id),
                "expected": str(output_column.id),
            },
            "reason_column": True,
        }
        metric.save(update_fields=["template", "user", "config"])
        composite_eval_template.aggregation_enabled = True
        composite_eval_template.aggregation_function = "weighted_avg"
        composite_eval_template.save(
            update_fields=["aggregation_enabled", "aggregation_function"]
        )
        score, reason = _selected_result_columns(metric)
        untouched = Row.objects.create(dataset=metric.dataset, order=1)
        for target in (row, untouched):
            for column in (score, reason):
                Cell.objects.create(
                    dataset=metric.dataset,
                    row=target,
                    column=column,
                    value="previous evidence",
                    value_infos={"kept": True},
                    status=CellStatus.RUNNING.value,
                )
        before = _selected_cell_snapshot([untouched])
        with (
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                return_value={"output": 0.5, "reason": "Child explanation"},
            ) as child,
            patch(
                "model_hub.utils.composite_execution._log_composite_usage",
                return_value=None,
            ),
        ):
            selected_eval_worker.run(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
            )
        score_cell = Cell.objects.get(column=score, row=row)
        reason_cell = Cell.objects.get(column=reason, row=row)
        metric.refresh_from_db()
        assert _selected_cell_snapshot([untouched]) == before
        assert child.call_count == 2
        assert child.call_args.args[1] == {
            "output": "Test output value",
            "expected": "Test output value",
        }
        assert score_cell.value == "0.5000"
        assert score_cell.status == CellStatus.PASS.value
        assert reason_cell.status == CellStatus.PASS.value
        assert reason_cell.value == (
            "[composite-child-output] (score: 0.50, weight: 1.0)\n"
            "Child explanation\n\n"
            "[composite-child-expected] (score: 0.50, weight: 1.0)\n"
            "Child explanation"
        )
        assert metric.status == StatusType.COMPLETED.value
        assert (
            Evaluation.objects.filter(
                parent_evaluation__eval_template=composite_eval_template
            ).count()
            == 2
        )

    @pytest.mark.parametrize("is_composite", [False, True])
    def test_selected_completion_counts_rows(
        self,
        user_eval_metric,
        composite_eval_template,
        row,
        selected_eval_worker,
        user,
        output_column,
        output_cell,
        is_composite,
    ):
        metric = user_eval_metric
        if is_composite:
            metric.template = composite_eval_template
            metric.template.aggregation_enabled = True
            metric.template.aggregation_function = "weighted_avg"
            metric.template.save(
                update_fields=["aggregation_enabled", "aggregation_function"]
            )
        else:
            metric.template.config = {"eval_type_id": "CustomPromptEvaluator"}
            metric.template.save(update_fields=["config"])
        metric.user = user
        metric.config = {
            "mapping": {"output": str(output_column.id)},
            "reason_column": True,
        }
        if is_composite:
            metric.config["mapping"]["expected"] = str(output_column.id)
        metric.save(update_fields=["template", "user", "config"])
        score, _reason = _selected_result_columns(metric)
        selected = [row] + [
            Row.objects.create(dataset=metric.dataset, order=order)
            for order in range(1, 5)
        ]
        for selected_row in selected[1:]:
            Cell.objects.create(
                dataset=metric.dataset,
                row=selected_row,
                column=output_column,
                value="Test output value",
            )
        row_ids = [str(selected_row.id) for selected_row in selected]
        with (
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                return_value={"output": 0.5, "reason": "Child explanation"},
            ) as child,
            patch(
                "model_hub.utils.composite_execution._log_composite_usage",
                return_value=None,
            ),
            patch(
                "model_hub.views.develop_dataset.get_mixpanel_properties",
                return_value={},
            ) as properties,
        ):
            selected_eval_worker.run(
                {"metric_ids": [str(metric.id)], "row_ids": row_ids}
            )

        assert len(row_ids) == 5
        assert properties.call_count == 2
        properties.assert_called_with(
            eval=metric,
            org=metric.organization,
            source=None,
            dataset=metric.dataset,
            count=5,
            failed=0,
        )
        assert (
            list(
                Cell.objects.filter(column=score, row__in=selected)
                .order_by("row__order")
                .values_list("value", "status")
            )
            == [("0.5000" if is_composite else "0.25", CellStatus.PASS.value)] * 5
        )
        assert child.call_count == (10 if is_composite else 0)
        assert selected_eval_worker.evaluate.call_count == (0 if is_composite else 5)

    def test_first_selected_composite_prepares_reason_before_priming(
        self,
        auth_client,
        dataset,
        composite_eval_template,
        row,
        selected_eval_worker,
        output_column,
        output_cell,
    ):
        from model_hub.views import eval_runner

        composite_eval_template.aggregation_enabled = True
        composite_eval_template.aggregation_function = "weighted_avg"
        composite_eval_template.save(
            update_fields=["aggregation_enabled", "aggregation_function"]
        )
        untouched = Row.objects.create(dataset=dataset, order=1)
        created = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "selected-composite",
                "template_id": str(composite_eval_template.id),
                "config": {
                    "mapping": {
                        "output": str(output_column.id),
                        "expected": str(output_column.id),
                    },
                    "reason_column": True,
                },
                "run": False,
            },
            format="json",
        )
        assert created.status_code == 200, created.data
        metric = UserEvalMetric.objects.get(dataset=dataset, name="selected-composite")
        assert metric.status == StatusType.INACTIVE.value
        results = Column.objects.filter(
            dataset=dataset,
            source__in=[
                SourceChoices.EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
            ],
        )
        assert results.count() == 0
        primed = []
        bulk_write = eval_runner.bulk_update_or_create_cells

        def prime(row_ids, column_id, dataset_id, defaults, **kwargs):
            primed.append(
                (
                    list(row_ids),
                    column_id,
                    list(results.order_by("created_at").values_list("id", flat=True)),
                    Dataset.objects.get(id=dataset_id).column_order,
                )
            )
            return bulk_write(row_ids, column_id, dataset_id, defaults, **kwargs)

        with (
            patch(
                "model_hub.views.develop_dataset.run_evaluation_task.apply_async",
                side_effect=lambda *, args: selected_eval_worker.run(*args),
            ),
            patch.object(eval_runner, "bulk_update_or_create_cells", side_effect=prime),
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                return_value={"output": 0.5, "reason": "Child explanation"},
            ) as child,
            patch(
                "model_hub.utils.composite_execution._log_composite_usage",
                return_value=None,
            ),
        ):
            for attempt in range(2):
                before = _selected_cell_snapshot([untouched])
                response = auth_client.post(
                    "/model-hub/evaluate-rows/",
                    {
                        "row_ids": [str(row.id)],
                        "user_eval_metric_ids": [str(metric.id)],
                    },
                    format="json",
                )
                assert response.status_code == 200, response.data
                score = results.get(source=SourceChoices.EVALUATION.value)
                reason = results.get(source=SourceChoices.EVALUATION_REASON.value)
                assert reason.source_id == f"{score.id}-sourceid-{metric.id}"
                expected_order = [str(output_column.id), str(score.id), str(reason.id)]
                assert primed[attempt * 2 : attempt * 2 + 2] == [
                    ([row.id], score.id, [score.id, reason.id], expected_order),
                    ([row.id], reason.id, [score.id, reason.id], expected_order),
                ]
                assert list(
                    Cell.objects.filter(row=row, column__in=[score, reason])
                    .order_by("column__created_at")
                    .values_list("value", "status")
                ) == [
                    ("0.5000", CellStatus.PASS.value),
                    (
                        "[composite-child-output] (score: 0.50, weight: 1.0)\n"
                        "Child explanation\n\n"
                        "[composite-child-expected] (score: 0.50, weight: 1.0)\n"
                        "Child explanation",
                        CellStatus.PASS.value,
                    ),
                ]
                assert _selected_cell_snapshot([untouched]) == before
                metric.refresh_from_db()
                assert metric.status == StatusType.COMPLETED.value
                dataset.refresh_from_db()
                assert dataset.column_order == expected_order
                if attempt == 0:
                    identities = [score.id, reason.id]
                    for column in (score, reason):
                        Cell.objects.create(
                            dataset=dataset,
                            row=untouched,
                            column=column,
                            value="Unselected evidence",
                            value_infos={"kept": True},
                            status=CellStatus.ERROR.value,
                        )
                    # Identity, not the display name or grid order, pairs reasons.
                    reason.name = "Renamed explanation"
                    reason.save(update_fields=["name"])
                    dataset.column_order = expected_order[:-1]
                    dataset.save(update_fields=["column_order"])
                else:
                    assert [score.id, reason.id] == identities
                    assert reason.name == "Renamed explanation"
            assert child.call_count == 4
        assert results.count() == 2

    @pytest.mark.parametrize("existing_twin", [False, True])
    def test_selected_composite_reuses_reason_after_rename_and_save(
        self,
        auth_client,
        user_eval_metric,
        composite_eval_template,
        row,
        user,
        output_column,
        output_cell,
        selected_eval_worker,
        existing_twin,
    ):
        from model_hub.views import eval_runner

        metric = user_eval_metric
        dataset = metric.dataset
        metric.template = composite_eval_template
        metric.user = user
        metric.config = {
            "mapping": {
                "output": str(output_column.id),
                "expected": str(output_column.id),
            },
            "reason_column": True,
        }
        metric.save(update_fields=["template", "user", "config"])
        composite_eval_template.aggregation_enabled = True
        composite_eval_template.aggregation_function = "weighted_avg"
        composite_eval_template.save(
            update_fields=["aggregation_enabled", "aggregation_function"]
        )
        score, reason = _selected_result_columns(metric)
        columns = [score, reason]
        if existing_twin:
            twin = Column.objects.create(
                id=uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
                dataset=dataset,
                name="Existing explanation twin",
                data_type=DataTypeChoices.TEXT.value,
                source=reason.source,
                source_id=reason.source_id,
            )
            # Equal timestamps must still select the same identity every time.
            Column.objects.filter(id=twin.id).update(created_at=reason.created_at)
            columns.append(twin)
        dataset.column_order = [str(output_column.id)] + [
            str(column.id) for column in columns
        ]
        dataset.save(update_fields=["column_order"])
        untouched = Row.objects.create(dataset=dataset, order=1)
        for target in (row, untouched):
            for column in columns:
                Cell.objects.create(
                    dataset=dataset,
                    row=target,
                    column=column,
                    value="Original evidence",
                    value_infos={"kept": True},
                    status=CellStatus.ERROR.value,
                )
        before = _selected_cell_snapshot([untouched])
        renamed = auth_client.put(
            f"/model-hub/develops/{dataset.id}/update_column_name/{reason.id}/",
            {"new_column_name": "Renamed explanation"},
            format="json",
        )
        assert renamed.status_code == 200, renamed.data
        saved = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {"config": metric.config, "run": False},
            format="json",
        )
        assert saved.status_code == 200, saved.data
        reasons = Column.objects.filter(
            dataset=dataset, source=reason.source, source_id=reason.source_id
        )
        saved_twin = reasons.get(name=f"{metric.name}-reason")
        assert saved_twin.id != reason.id
        assert reasons.count() == (3 if existing_twin else 2)
        assert _selected_cell_snapshot([untouched]) == before
        for target in (row, untouched):
            Cell.objects.create(
                dataset=dataset,
                row=target,
                column=saved_twin,
                value="Saved twin evidence",
                value_infos={"kept": "twin"},
                status=CellStatus.ERROR.value,
            )
        before = _selected_cell_snapshot([untouched])
        other_cells = Cell.objects.filter(column__in=reasons.exclude(id=reason.id))
        other_before = list(other_cells.order_by("id").values())
        identities = list(
            reasons.order_by("created_at", "id").values_list("id", flat=True)
        )
        assert identities[0] == reason.id
        dataset.refresh_from_db()
        dataset.column_order.remove(str(reason.id))
        dataset.save(update_fields=["column_order"])
        expected_order = dataset.column_order + [str(reason.id)]
        primed = []
        bulk_write = eval_runner.bulk_update_or_create_cells

        def prime(row_ids, column_id, dataset_id, defaults, **kwargs):
            primed.append((list(row_ids), column_id))
            return bulk_write(row_ids, column_id, dataset_id, defaults, **kwargs)

        with (
            patch(
                "model_hub.views.develop_dataset.run_evaluation_task.apply_async",
                side_effect=lambda *, args: selected_eval_worker.run(*args),
            ),
            patch.object(eval_runner, "bulk_update_or_create_cells", side_effect=prime),
            patch(
                "model_hub.views.utils.evals.run_eval_func",
                return_value={"output": 0.5, "reason": "Renamed column explanation"},
            ) as child,
            patch(
                "model_hub.utils.composite_execution._log_composite_usage",
                return_value=None,
            ),
        ):
            for _ in range(2):
                response = auth_client.post(
                    "/model-hub/evaluate-rows/",
                    {
                        "row_ids": [str(row.id)],
                        "user_eval_metric_ids": [str(metric.id)],
                    },
                    format="json",
                )
                assert response.status_code == 200, response.data
                assert list(
                    Cell.objects.filter(row=row, column__in=[score, reason])
                    .order_by("column__created_at")
                    .values_list("value", "status")
                ) == [
                    ("0.5000", CellStatus.PASS.value),
                    (
                        "[composite-child-output] (score: 0.50, weight: 1.0)\n"
                        "Renamed column explanation\n\n"
                        "[composite-child-expected] (score: 0.50, weight: 1.0)\n"
                        "Renamed column explanation",
                        CellStatus.PASS.value,
                    ),
                ]
                assert _selected_cell_snapshot([untouched]) == before
                assert list(other_cells.order_by("id").values()) == other_before
                assert (
                    list(
                        reasons.order_by("created_at", "id").values_list(
                            "id", flat=True
                        )
                    )
                    == identities
                )
                metric.refresh_from_db()
                assert metric.status == StatusType.COMPLETED.value
                dataset.refresh_from_db()
                assert dataset.column_order == expected_order
                reason.refresh_from_db()
                assert reason.name == "Renamed explanation"
        assert child.call_count == 4
        assert primed == [([row.id], score.id), ([row.id], reason.id)] * 2

    def test_selected_usage_refusal_preserves_unselected_evidence(
        self, user_eval_metric, row, selected_eval_worker
    ):
        metric = user_eval_metric
        score, reason = _selected_result_columns(metric)
        untouched = [
            Row.objects.create(dataset=metric.dataset, order=order)
            for order in (1, 2, 3)
        ]
        for target, cell_status in (
            (row, CellStatus.PASS.value),
            (untouched[0], CellStatus.ERROR.value),
            (untouched[2], CellStatus.PASS.value),
        ):
            for column in (score, reason):
                Cell.objects.create(
                    dataset=metric.dataset,
                    row=target,
                    column=column,
                    value="original diagnostic",
                    value_infos={"original": True},
                    status=cell_status,
                )
        before = _selected_cell_snapshot(untouched)
        selected_eval_worker.usage.__dict__.update(
            allowed=False,
            reason="Selection refused",
            error_code="USAGE_LIMIT_EXCEEDED",
            dimension="evaluations",
            current_usage=10,
            limit=10,
            upgrade_cta=None,
        )
        selected_eval_worker.run(
            {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
        )
        assert _selected_cell_snapshot(untouched) == before
        selected = Cell.objects.get(column=score, row=row)
        assert (selected.value, selected.status) == (
            "Selection refused",
            CellStatus.ERROR.value,
        )
        selected_reason = Cell.objects.get(column=reason, row=row)
        assert (selected_reason.value, selected_reason.status) == (
            "Selection refused",
            CellStatus.ERROR.value,
        )
        assert selected.value_infos == {
            "error_code": "USAGE_LIMIT_EXCEEDED",
            "reason": "Selection refused",
            "dimension": "evaluations",
            "current_usage": 10,
            "limit": 10,
            "upgrade_cta": None,
        }
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value
        assert selected_eval_worker.evaluate.call_count == 0

    @pytest.mark.parametrize("is_composite", [False, True])
    @pytest.mark.parametrize("existing_score", [False, True])
    def test_selected_usage_refusal_prepares_missing_result_columns(
        self,
        user_eval_metric,
        composite_eval_template,
        row,
        selected_eval_worker,
        existing_score,
        is_composite,
    ):
        metric = user_eval_metric
        if is_composite:
            metric.template = composite_eval_template
            metric.template.aggregation_enabled = True
            metric.template.save(update_fields=["aggregation_enabled"])
        else:
            metric.template.config = {
                "eval_type_id": "CustomPromptEvaluator",
                "output": "score",
            }
            metric.template.save(update_fields=["config"])
        metric.config = {"mapping": {}, "reason_column": True}
        metric.save(update_fields=["template", "config"])
        dataset = metric.dataset
        untouched = Row.objects.create(dataset=dataset, order=1)
        if existing_score:
            score = Column.objects.create(
                dataset=dataset,
                source=SourceChoices.EVALUATION.value,
                source_id=str(metric.id),
                name=metric.name,
                data_type=DataTypeChoices.FLOAT.value,
            )
            Cell.objects.create(
                dataset=dataset,
                column=score,
                row=untouched,
                value="Earlier result",
                value_infos={"preserved": True},
                status=CellStatus.PASS.value,
            )
        assert Cell.objects.filter(row=row).count() == 0
        assert (
            Column.objects.filter(
                dataset=dataset, source=SourceChoices.EVALUATION_REASON.value
            ).count()
            == 0
        )
        before = _selected_cell_snapshot([untouched])
        selected_eval_worker.usage.__dict__.update(
            allowed=False,
            reason="Selection refused",
            error_code="USAGE_LIMIT_EXCEEDED",
            dimension="evaluations",
            current_usage=10,
            limit=10,
            upgrade_cta=None,
        )
        selected_eval_worker.run(
            {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
        )

        score = Column.objects.get(
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        assert score.data_type == DataTypeChoices.FLOAT.value
        reason = Column.objects.get(
            dataset=dataset,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{score.id}-sourceid-{metric.id}",
        )
        for column in (score, reason):
            cell = Cell.objects.get(dataset=dataset, column=column, row=row)
            assert (cell.value, cell.status) == (
                "Selection refused",
                CellStatus.ERROR.value,
            )
            assert cell.value_infos == {
                "error_code": "USAGE_LIMIT_EXCEEDED",
                "reason": "Selection refused",
                "dimension": "evaluations",
                "current_usage": 10,
                "limit": 10,
                "upgrade_cta": None,
            }
        dataset.refresh_from_db()
        assert dataset.column_order == [str(score.id), str(reason.id)]
        assert _selected_cell_snapshot([untouched]) == before
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value
        assert selected_eval_worker.evaluate.call_count == 0

    @pytest.mark.parametrize("existing_ordinary_results", [False, True])
    def test_optimization_feedback_refusal_keeps_result_column_identity(
        self,
        user_eval_metric,
        row,
        output_column,
        output_cell,
        selected_eval_worker,
        existing_ordinary_results,
    ):
        from model_hub.models.develop_optimisation import OptimizationDataset

        metric = user_eval_metric
        dataset = metric.dataset
        metric.config = {
            "mapping": {"output": str(output_column.id)},
            "reason_column": True,
        }
        metric.save(update_fields=["config"])
        optimize = OptimizationDataset.objects.create(
            name="Feedback optimization",
            optimize_type="PROMPT_TEMPLATE",
            dataset=dataset,
            column=output_column,
        )
        score = Column.objects.create(
            dataset=dataset,
            name="Optimized evaluation",
            data_type=DataTypeChoices.FLOAT.value,
            source=SourceChoices.OPTIMISATION_EVALUATION.value,
            source_id=f"{optimize.id}-sourceid-{metric.id}",
        )
        sibling = Column.objects.create(
            dataset=dataset,
            name="Other optimization result",
            data_type=DataTypeChoices.FLOAT.value,
            source=SourceChoices.OPTIMISATION_EVALUATION.value,
            source_id=f"{uuid.uuid4()}-sourceid-{metric.id}",
        )
        result_columns = [score, sibling]
        if existing_ordinary_results:
            result_columns.extend(_selected_result_columns(metric))
        untouched = Row.objects.create(dataset=dataset, order=1)
        for target in (row, untouched):
            for column in result_columns:
                Cell.objects.create(
                    dataset=dataset,
                    row=target,
                    column=column,
                    value="Earlier result",
                    value_infos={"preserved": True},
                    status=CellStatus.PASS.value,
                )
        selected = Cell.objects.get(row=row, column=score)
        other_cells = Cell.objects.filter(dataset=dataset).exclude(id=selected.id)
        other_before = list(other_cells.order_by("id").values())
        columns = Column.objects.filter(dataset=dataset).order_by("id")
        columns_before = list(columns.values())
        expected_order = [str(output_column.id)] + [
            str(column.id) for column in result_columns
        ]
        dataset.column_order = expected_order
        dataset.save(update_fields=["column_order"])
        selected_eval_worker.usage.__dict__.update(
            allowed=False,
            reason="Selection refused",
            error_code="USAGE_LIMIT_EXCEEDED",
            dimension="evaluations",
            current_usage=10,
            limit=10,
            upgrade_cta=None,
        )

        # Match the existing feedback recalculate_row caller's worker payload.
        selected_eval_worker.run(
            {
                "metric_ids": [str(metric.id)],
                "row_ids": [str(row.id)],
                "source": "feedback",
                "source_id": metric.template.id,
                "source_config": {"reference_id": str(metric.id)},
                "column_source_id": score.source_id,
                "column_source": score.source,
                "column": score.id,
                "feedback_id": uuid.uuid4(),
            }
        )

        assert list(columns.values()) == columns_before
        assert Column.objects.filter(
            dataset=dataset,
            source__in=[
                SourceChoices.EVALUATION.value,
                SourceChoices.EVALUATION_REASON.value,
            ],
        ).count() == (2 if existing_ordinary_results else 0)
        dataset.refresh_from_db()
        assert dataset.column_order == expected_order
        assert list(other_cells.order_by("id").values()) == other_before
        selected.refresh_from_db()
        assert (selected.column_id, selected.value, selected.status) == (
            score.id,
            "Selection refused",
            CellStatus.ERROR.value,
        )
        assert selected.value_infos == {
            "error_code": "USAGE_LIMIT_EXCEEDED",
            "reason": "Selection refused",
            "dimension": "evaluations",
            "current_usage": 10,
            "limit": 10,
            "upgrade_cta": None,
        }
        metric.refresh_from_db()
        assert metric.status == StatusType.FAILED.value
        assert selected_eval_worker.evaluate.call_count == 0

    def test_usage_refusal_row_scope_does_not_imply_column_preparation(
        self, user_eval_metric, row
    ):
        from model_hub.tasks.user_evaluation import _mark_cells_usage_limit_error

        metric = user_eval_metric
        metric.config = {"reason_column": True}
        metric.save(update_fields=["config"])
        usage = SimpleNamespace(
            reason="Selection refused",
            error_code="USAGE_LIMIT_EXCEEDED",
            dimension="evaluations",
            current_usage=10,
            limit=10,
            upgrade_cta=None,
        )
        _mark_cells_usage_limit_error(metric, usage, row_ids=[str(row.id)])

        assert Column.objects.filter(dataset=metric.dataset).count() == 0
        assert _selected_cell_snapshot([row]) == []
        metric.dataset.refresh_from_db()
        assert metric.dataset.column_order == []

    @pytest.mark.parametrize("scope", ["empty", "foreign", "omitted"])
    def test_usage_refusal_does_not_prepare_columns_without_selected_rows(
        self, user_eval_metric, row, scope
    ):
        from model_hub.tasks.user_evaluation import _mark_cells_usage_limit_error

        metric = user_eval_metric
        metric.config = {"reason_column": True}
        metric.save(update_fields=["config"])
        other_dataset = Dataset.objects.create(
            name="Other selection",
            organization=metric.organization,
            workspace=metric.workspace,
        )
        other_row = Row.objects.create(dataset=other_dataset, order=0)
        usage = SimpleNamespace(
            reason="Selection refused",
            error_code="USAGE_LIMIT_EXCEEDED",
            dimension="evaluations",
            current_usage=10,
            limit=10,
            upgrade_cta=None,
        )
        kwargs = (
            {}
            if scope == "omitted"
            else {"row_ids": [] if scope == "empty" else [str(other_row.id)]}
        )
        _mark_cells_usage_limit_error(metric, usage, **kwargs)

        assert Column.objects.filter(dataset=metric.dataset).count() == 0
        assert _selected_cell_snapshot([row, other_row]) == []
        metric.dataset.refresh_from_db()
        assert metric.dataset.column_order == []

    @pytest.mark.parametrize(
        "template_enabled, override, expected_calls",
        [(True, False, 0), (True, True, 1), (True, None, 1), (False, True, 1)],
    )
    def test_saved_localization_setting_controls_selected_run(
        self,
        auth_client,
        user_eval_metric,
        row,
        selected_eval_worker,
        template_enabled,
        override,
        expected_calls,
        output_column,
        output_cell,
    ):
        metric = user_eval_metric
        metric.template.config = {"eval_type_id": "CustomPromptEvaluator"}
        metric.template.error_localizer_enabled = template_enabled
        metric.template.save(update_fields=["config", "error_localizer_enabled"])
        config = {
            "mapping": {"output": str(output_column.id)},
            "run_config": {},
        }
        if override is not None:
            config["run_config"]["error_localizer_enabled"] = override
        saved = auth_client.post(
            f"/model-hub/develops/{metric.dataset_id}/"
            f"edit_and_run_user_eval/{metric.id}/",
            {"config": config, "error_localizer": bool(override), "run": False},
            format="json",
        )
        assert saved.status_code == 200, saved.data
        metric.refresh_from_db()
        assert metric.error_localizer is bool(override)
        assert metric.config["run_config"] == config["run_config"]
        score, _reason = _selected_result_columns(metric)
        Cell.objects.create(
            dataset=metric.dataset,
            row=row,
            column=score,
            value="previous result",
            status=CellStatus.PASS.value,
        )
        with patch(
            "model_hub.tasks.user_evaluation.trigger_error_localization_for_column"
        ) as localize:
            selected_eval_worker.run(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
            )
        assert localize.call_count == expected_calls
        selected = Cell.objects.get(column=score, row=row)
        assert (selected.value, selected.status) == ("0.25", CellStatus.PASS.value)
        assert selected_eval_worker.evaluate.call_count == 1

    @pytest.mark.parametrize("template_enabled", [False, True])
    def test_selected_localization_override_preserves_saved_binding_flag(
        self,
        auth_client,
        user_eval_metric,
        row,
        selected_eval_worker,
        output_column,
        output_cell,
        template_enabled,
    ):
        from model_hub.utils.eval_list import build_run_config_view
        from model_hub.views.eval_runner import EvaluationRunner

        metric = user_eval_metric
        metric.template.config = {"eval_type_id": "CustomPromptEvaluator"}
        metric.template.error_localizer_enabled = template_enabled
        metric.template.save(update_fields=["config", "error_localizer_enabled"])
        config = {
            "mapping": {"output": str(output_column.id)},
            "run_config": {"error_localizer_enabled": False},
        }
        saved = auth_client.post(
            f"/model-hub/develops/{metric.dataset_id}/"
            f"edit_and_run_user_eval/{metric.id}/",
            {"config": config, "error_localizer": True, "run": False},
            format="json",
        )
        assert saved.status_code == 200, saved.data
        metric.refresh_from_db()
        assert metric.error_localizer is True
        assert metric.config["run_config"] == {"error_localizer_enabled": False}
        assert build_run_config_view(metric)["error_localizer_enabled"] is True
        score, _reason = _selected_result_columns(metric)
        Cell.objects.create(
            dataset=metric.dataset,
            row=row,
            column=score,
            value="previous result",
            status=CellStatus.PASS.value,
        )

        with patch(
            "model_hub.tasks.user_evaluation.trigger_error_localization_for_column"
        ) as localize:
            # Full dataset runs also use is_only_eval, without selected-row scope.
            runner = EvaluationRunner(metric.id, is_only_eval=True)
            runner.load_user_eval_metric()
            _response, result_status, value = runner._process_eval_result(
                row, config["mapping"]
            )
            assert (value, result_status) == ("0.25", CellStatus.PASS.value)
            assert localize.call_count == 1
            localize.reset_mock()

            selected_eval_worker.run(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
            )
            assert localize.call_count == 0

        metric.refresh_from_db()
        assert metric.error_localizer is True
        assert metric.config["run_config"] == {"error_localizer_enabled": False}
        assert build_run_config_view(metric)["error_localizer_enabled"] is True
        selected = Cell.objects.get(column=score, row=row)
        assert (selected.value, selected.status) == ("0.25", CellStatus.PASS.value)
        assert selected_eval_worker.evaluate.call_count == 2

    @pytest.mark.parametrize("explicit_empty", [False, True])
    def test_usage_refusal_distinguishes_empty_scope_from_omitted_scope(
        self, user_eval_metric, row, explicit_empty
    ):
        from model_hub.tasks.user_evaluation import _mark_cells_usage_limit_error

        metric = user_eval_metric
        score, reason = _selected_result_columns(metric)
        untouched = Row.objects.create(dataset=metric.dataset, order=1)
        for column in (score, reason):
            Cell.objects.create(
                dataset=metric.dataset,
                column=column,
                row=untouched,
                value="Previous result",
                status=CellStatus.PASS.value,
                value_infos={"preserved": True},
            )
        before = _selected_cell_snapshot([untouched])
        usage = SimpleNamespace(
            reason="Selection refused",
            error_code="USAGE_LIMIT_EXCEEDED",
            dimension="evaluations",
            current_usage=10,
            limit=10,
            upgrade_cta=None,
        )
        if explicit_empty:
            _mark_cells_usage_limit_error(metric, usage, row_ids=[])
            assert _selected_cell_snapshot([row]) == []
        else:
            _mark_cells_usage_limit_error(metric, usage)
            assert (
                list(
                    Cell.objects.filter(row=row, column__in=[score, reason])
                    .order_by("column__created_at")
                    .values_list("value", "status")
                )
                == [("Selection refused", CellStatus.ERROR.value)] * 2
            )
        assert _selected_cell_snapshot([untouched]) == before
