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

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models import Organization, User
from accounts.models.workspace import Workspace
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
    EvalTemplateVersion,
    UserEvalMetric,
)
from model_hub.models.experiments import ExperimentsTable
from model_hub.serializers.contracts import ModelHubErrorResponseSerializer
from model_hub.serializers.eval_runner import UserEvalSerializer
from tfc.constants.api_calls import (
    DATASET_EVALUATION_SOURCE,
    FIX_CHECK_RUN_EVAL_SOURCE,
)
from tfc.middleware.workspace_context import set_workspace_context
from tfc.tests import usage_refusal_fixtures
from tfc.utils.parse_errors import parse_serialized_errors

usage_refusals = usage_refusal_fixtures.usage_refusals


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
    set_workspace_context(
        workspace=workspace, organization=user.organization, user=user
    )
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


@pytest.mark.parametrize("name", ["a", "eval-2_score", "a" * 50, "  quality  "])
def test_valid_user_eval_name(name):
    serializer = UserEvalSerializer(
        data={"name": name, "template_id": "template", "config": {}}
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["name"] == name.strip()


@pytest.mark.parametrize("name", ["Bad ev", "a!b", "a\nb", "_score", "end-", "a-_b"])
def test_invalid_eval_name_takes_priority_over_invalid_weights(name):
    serializer = UserEvalSerializer(
        data={
            "name": name,
            "template_id": "template",
            "config": {},
            "composite_weight_overrides": {"x" * 250: -1},
        }
    )
    assert not serializer.is_valid()
    assert "composite_weight_overrides" in serializer.errors
    assert parse_serialized_errors(serializer) == {"name": serializer.errors["name"]}


def test_other_serializers_keep_their_error_list():
    serializer = SimpleNamespace(errors={"name": ["This field is required."]})
    assert isinstance(parse_serialized_errors(serializer), list)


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

    @pytest.fixture
    def add_mapped(self, auth_client, dataset, eval_template):
        """Attach an evaluation with this mapping; the answer and the stored mapping."""

        def add(mapping):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/add_user_eval/",
                {
                    "name": "mapped-eval",
                    "template_id": str(eval_template.id),
                    "config": {"mapping": mapping, "config": {}},
                    "run": False,
                },
                format="json",
            )
            metric = UserEvalMetric.objects.filter(
                name="mapped-eval", dataset=dataset
            ).first()
            return response, metric and metric.config["mapping"]

        return add

    def test_add_user_eval_takes_the_name_of_a_column(
        self, add_mapped, dataset, input_column, output_column
    ):
        """A name was stored as it came, and the run then failed on every row."""
        dotted = Column.objects.create(
            name="answer.v2 [0]",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        response, stored = add_mapped(
            {
                "output": "Output Column",
                "path": "Input Column.user.name",
                "index": "Input Column[2]",
                "whole": "answer.v2 [0]",
                "several": ["Output Column", str(input_column.id)],
                "id": str(output_column.id),
                "id_path": f"{output_column.id}.text",
                "empty": "",
                "call_type": "conversation",
            }
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        assert stored == {
            "output": str(output_column.id),
            "path": f"{input_column.id}.user.name",
            "index": f"{input_column.id}[2]",
            "whole": str(dotted.id),
            "several": [str(output_column.id), str(input_column.id)],
            "id": str(output_column.id),
            "id_path": f"{output_column.id}.text",
            "empty": "",
            "call_type": "conversation",
        }

    def test_add_user_eval_takes_a_column_called_output(self, add_mapped, dataset):
        """ "output" means something else in an experiment only."""
        column = Column.objects.create(
            name="output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        response, stored = add_mapped({"output": "output"})
        assert response.status_code == status.HTTP_200_OK, response.data
        assert stored == {"output": str(column.id)}

    def test_add_user_eval_persists_selected_pinned_version(
        self,
        auth_client,
        dataset,
        output_column,
        valid_eval_config,
        eval_template,
        user,
        organization,
        workspace,
    ):
        version = EvalTemplateVersion.objects.create_version(
            eval_template=eval_template,
            criteria="Version two: {{output}}",
            model="gpt-4o-mini",
            config_snapshot={
                "eval_type_id": "CustomPromptEvaluator",
                "rule_prompt": "Version two",
            },
            user=user,
            organization=organization,
            workspace=workspace,
        )

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "pinned-add-eval",
                "template_id": str(eval_template.id),
                "config": valid_eval_config,
                "pinned_version_id": str(version.id),
                "run": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK, response.data
        metric = UserEvalMetric.objects.get(name="pinned-add-eval", dataset=dataset)
        assert metric.pinned_version_id == version.id

    def test_add_user_eval_rejects_unknown_pinned_version(
        self, auth_client, dataset, output_column, valid_eval_config, eval_template
    ):
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "invalid-pinned-eval",
                "template_id": str(eval_template.id),
                "config": valid_eval_config,
                "pinned_version_id": str(uuid.uuid4()),
                "run": False,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Selected version not found" in str(response.data)
        assert not UserEvalMetric.objects.filter(
            name="invalid-pinned-eval", dataset=dataset
        ).exists()

    def test_add_user_eval_persists_instance_description(
        self, auth_client, dataset, eval_template
    ):
        """Instance notes travel inside config and come back apart from the template."""
        eval_template.description = "Template blurb"
        eval_template.config = {"config": {}, "required_keys": []}
        eval_template.save(update_fields=["description", "config"])

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "noted-eval",
                "template_id": str(eval_template.id),
                "config": {
                    "mapping": {},
                    "config": {},
                    "description": "Checks this dataset's replies",
                    "reason_column": False,
                },
                "run": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data

        metric = UserEvalMetric.objects.get(name="noted-eval", dataset=dataset)
        assert metric.config["description"] == "Checks this dataset's replies"

        structure = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_eval_structure/{metric.id}/",
            {"eval_type": "user"},
        )
        assert structure.status_code == status.HTTP_200_OK, structure.data
        eval_payload = structure.data["result"]["eval"]
        assert eval_payload["description"] == "Template blurb"
        assert eval_payload["instance_description"] == "Checks this dataset's replies"

        edited = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {
                "name": "noted-eval",
                "config": {
                    "mapping": {},
                    "config": {},
                    "description": "",
                    "reason_column": False,
                },
                "run": False,
            },
            format="json",
        )
        assert edited.status_code == status.HTTP_200_OK, edited.data
        metric.refresh_from_db()
        assert metric.config["description"] == ""

        listed = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_evals_list/",
            {"eval_type": "user"},
        )
        assert listed.status_code == status.HTTP_200_OK, listed.data
        match = next(
            item
            for item in listed.data["result"]["evals"]
            if item["name"] == "noted-eval"
        )
        assert match["description"] == "Template blurb"
        assert match["instance_description"] == ""

    def test_add_user_eval_without_description_leaves_config_key_absent(
        self, auth_client, dataset, eval_template
    ):
        """A save that omits the note must not invent a blank description key."""
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": "plain-eval",
                "template_id": str(eval_template.id),
                "config": {"mapping": {}, "config": {}, "reason_column": False},
                "run": False,
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK, response.data
        metric = UserEvalMetric.objects.get(name="plain-eval", dataset=dataset)
        assert "description" not in (metric.config or {})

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

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/add_user_eval/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK

    @pytest.mark.parametrize(
        "name, code, message",
        [
            (
                "Bad name!",
                "invalid",
                "Name can only contain lowercase letters, numbers, "
                "hyphens (-), or underscores (_). No spaces allowed.",
            ),
            (
                "score-",
                "invalid",
                "Name cannot end with hyphens (-) or underscores (_).",
            ),
            (
                "a_-b",
                "invalid",
                "Name cannot contain consecutive separators (_- or -_).",
            ),
            ("", "blank", "This field may not be blank."),
            (" \t ", "blank", "This field may not be blank."),
            (
                "a" * 51,
                "max_length",
                "Ensure this field has no more than 50 characters.",
            ),
            (None, "null", "This field may not be null."),
            (True, "invalid", "Not a valid string."),
            ([], "invalid", "Not a valid string."),
        ],
    )
    def test_invalid_name_returns_field_error(
        self,
        auth_client,
        dataset,
        eval_template,
        valid_eval_config,
        name,
        code,
        message,
    ):
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/add_user_eval/",
            {
                "name": name,
                "template_id": str(eval_template.id),
                "config": valid_eval_config,
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["status"] is False
        assert body["type"] == "validation_error"
        assert body["code"] == code
        assert body["attr"] == "name"
        assert body["details"] == {"name": [message]}
        for key in ("detail", "message", "error", "result"):
            assert body[key] == f"name: {message}"
            assert len(body[key]) <= 220
            assert body[key].splitlines() == [body[key]]
        contract = ModelHubErrorResponseSerializer(data=body)
        assert contract.is_valid(), contract.errors
        assert not UserEvalMetric.objects.filter(dataset=dataset).exists()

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
        self, auth_client, dataset, output_column, composite_eval_template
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

    def test_failed_only_requires_experiment_before_reset(
        self, auth_client, dataset, user_eval_metric
    ):
        user_eval_metric.status = StatusType.FAILED.value
        user_eval_metric.save(update_fields=["status"])
        column = Column.objects.create(
            dataset=dataset,
            name="Eval Output",
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(user_eval_metric.id),
        )
        for order, state in enumerate((CellStatus.PASS, CellStatus.ERROR)):
            Cell.objects.create(
                dataset=dataset,
                column=column,
                row=Row.objects.create(dataset=dataset, order=order),
                status=state.value,
                value=f"original-{order}",
            )
        cells = Cell.objects.filter(dataset=dataset).values_list(
            "id", "status", "value"
        )
        before = set(cells)

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/start_evals_process/",
                {"user_eval_ids": [str(user_eval_metric.id)], "failed_only": True},
                format="json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "failed_only"
        assert "experiment_id" in response.json()["details"]["failed_only"][0]
        mock_task.assert_not_called()
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.FAILED.value
        assert set(cells.all()) == before

    @pytest.mark.parametrize("options", [{}, {"failed_only": False}])
    def test_start_evals_process_success(
        self, auth_client, dataset, user_eval_metric, options
    ):
        user_eval_metric.status = StatusType.COMPLETED.value
        user_eval_metric.save(update_fields=["status"])

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/start_evals_process/",
            {"user_eval_ids": [str(user_eval_metric.id)], **options},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.NOT_STARTED.value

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

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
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
            "name": "updated-eval",
            "output_column_id": str(output_column.id),
            "config": {
                "model": "gpt-4",
                "prompt": "Updated prompt",
            },
        }

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.name == "updated-eval"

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

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
        ) as mock_task:
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
                payload,
                format="json",
            )

        # Name is optional in edit API, so it should succeed
        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.name == "Test Evaluation"

    def test_edit_and_run_user_eval_with_blank_name_keeps_existing_name(
        self, auth_client, dataset, user_eval_metric, output_column
    ):
        """A blank optional name must not overwrite the saved eval name."""
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
            {
                "name": "",
                "config": {
                    "model": "gpt-4",
                    "mapping": {"output": "Output Column"},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.name == "Test Evaluation"

    def test_edit_and_run_user_eval_rejects_invalid_name(
        self, auth_client, dataset, user_eval_metric, output_column
    ):
        """Invalid names are rejected before the eval binding is modified."""
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
            {
                "name": "My Eval!",
                "config": {
                    "model": "gpt-4",
                    "mapping": {"output": "Output Column"},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Name can only contain lowercase letters" in str(response.data)
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.name == "Test Evaluation"

    def test_edit_and_run_user_eval_rejects_duplicate_dataset_name(
        self,
        auth_client,
        dataset,
        user_eval_metric,
        output_column,
        organization,
        workspace,
        eval_template,
    ):
        """A rename cannot duplicate an active eval name in the same dataset."""
        UserEvalMetric.objects.create(
            name="existing-eval",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            config={"model": "gpt-4"},
        )

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
            {
                "name": "existing-eval",
                "config": {
                    "model": "gpt-4",
                    "mapping": {"output": "Output Column"},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.name == "Test Evaluation"

    def test_edit_and_run_user_eval_renames_dataset_columns_without_rerun(
        self, auth_client, dataset, user_eval_metric, output_column, row
    ):
        """Renaming a dataset eval keeps its existing values and cell states."""
        eval_column = Column.objects.create(
            name=user_eval_metric.name,
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(user_eval_metric.id),
        )
        reason_column = Column.objects.create(
            name=f"{user_eval_metric.name}-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_column.id}-sourceid-{user_eval_metric.id}",
        )
        eval_cell = Cell.objects.create(
            dataset=dataset,
            column=eval_column,
            row=row,
            value="0.9",
            status=CellStatus.PASS.value,
        )
        reason_cell = Cell.objects.create(
            dataset=dataset,
            column=reason_column,
            row=row,
            value="Existing reason",
            status=CellStatus.PASS.value,
        )

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
            {
                "name": "renamed-eval",
                "config": {
                    "model": "gpt-4",
                    "mapping": {"output": "Output Column"},
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        eval_column.refresh_from_db()
        reason_column.refresh_from_db()
        eval_cell.refresh_from_db()
        reason_cell.refresh_from_db()
        assert user_eval_metric.name == "renamed-eval"
        assert eval_column.name == "renamed-eval"
        assert reason_column.name == "renamed-eval-reason"
        assert eval_cell.status == CellStatus.PASS.value
        assert reason_cell.status == CellStatus.PASS.value

    def test_edit_and_run_user_eval_renames_experiment_columns(
        self, auth_client, dataset, organization, workspace, eval_template
    ):
        """Renaming an experiment eval renames its per-EDT eval and reason
        columns, which carry the metric name as a prefix."""
        from model_hub.models.experiments import (
            ExperimentDatasetTable,
            ExperimentsTable,
        )

        metric = UserEvalMetric.objects.create(
            name="exp-eval",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.COMPLETED.value,
            config={},
        )
        other_metric = UserEvalMetric.objects.create(
            name="exp-eval-two",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.COMPLETED.value,
            config={},
        )
        experiment = ExperimentsTable.objects.create(
            name="Rename Experiment",
            dataset=dataset,
            prompt_config=[],
        )
        experiment.user_eval_template_ids.add(metric, other_metric)
        edt = ExperimentDatasetTable.objects.create(
            name="Rename EDT", experiment=experiment
        )
        metric.source_id = str(experiment.id)
        metric.save(update_fields=["source_id"])

        eval_column = Column.objects.create(
            name="exp-eval-output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{edt.id}-outcol-sourceid-{metric.id}",
        )
        reason_column = Column.objects.create(
            name="exp-eval-output-reason",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION_REASON.value,
            source_id=f"{eval_column.id}-sourceid-{metric.id}",
        )
        # Base eval column on the experiment's eval dataset.
        base_column = Column.objects.create(
            name="exp-eval",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
        )
        # Another metric whose name shares the prefix must be left alone.
        other_column = Column.objects.create(
            name="exp-eval-two-output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.EXPERIMENT_EVALUATION.value,
            source_id=f"{edt.id}-outcol-sourceid-{other_metric.id}",
        )

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {
                "name": "renamed-exp-eval",
                "experiment_id": str(experiment.id),
                "config": {"model": "gpt-4"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        metric.refresh_from_db()
        eval_column.refresh_from_db()
        reason_column.refresh_from_db()
        other_column.refresh_from_db()
        base_column.refresh_from_db()
        assert metric.name == "renamed-exp-eval"
        assert base_column.name == "renamed-exp-eval"
        assert eval_column.name == "renamed-exp-eval-output"
        assert reason_column.name == "renamed-exp-eval-output-reason"
        assert other_column.name == "exp-eval-two-output"

        def reason_names():
            return sorted(
                Column.objects.filter(
                    source=SourceChoices.EVALUATION_REASON.value,
                    source_id=f"{eval_column.id}-sourceid-{metric.id}",
                    deleted=False,
                ).values_list("name", flat=True)
            )

        # No reason column keeps a copy of the old name anywhere, including
        # the "{metric}-{eval column}-reason" one this view creates.
        after_rename = reason_names()
        assert all(
            name.count("exp-eval") == name.count("renamed-exp-eval")
            for name in after_rename
        ), after_rename

        # A later edit that keeps the name finds the renamed reason columns
        # instead of creating new ones next to them.
        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {
                "name": "renamed-exp-eval",
                "experiment_id": str(experiment.id),
                "config": {"model": "gpt-4"},
            },
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK
        assert reason_names() == after_rename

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
        user,
        workspace,
        dataset,
        user_eval_metric,
        eval_template,
        output_column,
        other_org_knowledge_base,
    ):
        """A refused knowledge base is answered before the template copy and
        swap that save_as_template asks for, so nothing is written."""
        from conftest import WorkspaceAwareAPIClient

        config_before = dict(user_eval_metric.config)
        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        try:
            response = client.post(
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
        finally:
            client.stop_workspace_injection()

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
        user,
        workspace,
        dataset,
        user_eval_metric,
        output_column,
        own_knowledge_base,
    ):
        from conftest import WorkspaceAwareAPIClient

        client = WorkspaceAwareAPIClient()
        client.force_authenticate(user=user)
        client.set_workspace(workspace)
        try:
            with patch(
                "model_hub.views.develop_dataset.run_evaluation_task.apply_async"
            ):
                response = client.post(
                    f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/"
                    f"{user_eval_metric.id}/",
                    {
                        "config": {"mapping": {"output": "Output Column"}},
                        "kb_id": str(own_knowledge_base.id),
                    },
                    format="json",
                )
        finally:
            client.stop_workspace_injection()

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
        monkeypatch,
    ):
        """Preview should pass function params to code eval kwargs."""
        # No code-executor runs under pytest; let the eval use the local runner.
        from agentic_eval.core_evals.fi_utils.tests._local_sandbox_harness import (
            patch_local_executor,
        )

        patch_local_executor(monkeypatch)
        settings.CODE_EXECUTOR_LOCAL_FALLBACK = True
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

    @pytest.mark.parametrize(
        "request_source",
        [FIX_CHECK_RUN_EVAL_SOURCE, "dataset_optimization", "", None],
        ids=["fix-check-run", "other-source", "blank", "absent"],
    )
    def test_preview_records_the_server_usage_source(
        self,
        auth_client,
        dataset,
        row,
        input_column,
        input_cell,
        organization,
        workspace,
        request_source,
    ):
        """The preview records its own usage source whatever source the request
        names, so the call counts towards the organization's eval rate limits."""
        template = EvalTemplate.objects.create(
            name="preview_usage_source_test",
            organization=organization,
            workspace=workspace,
            eval_type="code",
            config={
                "code": "def evaluate(text, **kwargs):\n    return 1.0\n",
                "output": "Pass/Fail",
                "eval_type_id": "CustomCodeEval",
                "required_keys": ["text"],
            },
        )
        payload = {
            "template_id": str(template.id),
            "config": {"mapping": {"text": str(input_column.id)}},
        }
        if request_source is not None:
            payload["source"] = request_source
        evaluated_rows = []

        def evaluate(runner, user, evaluated_row, *args, organization=None):
            evaluated_rows.append(evaluated_row.id)
            return {"row_id": str(evaluated_row.id)}

        with (
            patch("model_hub.views.develop_dataset.EvaluationRunner") as runner_class,
            patch(
                "model_hub.views.develop_dataset.process_eval_for_single_row",
                evaluate,
            ),
        ):
            response = auth_client.post(
                f"/model-hub/develops/{dataset.id}/preview_run_eval/",
                payload,
                format="json",
            )

        assert response.status_code == status.HTTP_200_OK, response.content
        assert evaluated_rows == [row.id]
        assert runner_class.call_count == 1
        assert runner_class.call_args.kwargs["source"] == DATASET_EVALUATION_SOURCE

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
        assert eval_cell.value == "existing"
        assert eval_cell.value_infos == {"kept": True}

    def test_an_evaluation_that_cannot_start_keeps_the_results(
        self, auth_client, dataset, row, user_eval_metric
    ):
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
            value_infos={"reason": "kept"},
            status=CellStatus.PASS.value,
        )

        with patch(
            "model_hub.views.develop_dataset.run_evaluation_task.apply_async",
            side_effect=RuntimeError("the job queue is down"),
        ):
            response = auth_client.post(
                "/model-hub/evaluate-rows/",
                {
                    "row_ids": [str(row.id)],
                    "user_eval_metric_ids": [str(user_eval_metric.id)],
                },
                format="json",
            )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        eval_cell.refresh_from_db()
        assert eval_cell.status == CellStatus.PASS.value
        assert eval_cell.value == "existing"
        assert eval_cell.value_infos == {"reason": "kept"}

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
        self, user_eval_metric, row, usage_refusals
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
        usage_refusals.assert_one_warning(
            user_eval_metric.organization_id,
            "USAGE_LIMIT_EXCEEDED",
            current_usage=10,
            limit=10,
        )

    def test_dataset_eval_rerun_goes_on_after_a_refused_metric(
        self, user_eval_metric, row, usage_refusals
    ):
        """A refused metric fails alone: the next one in the rerun still runs."""
        from model_hub.views.develop_dataset import run_evaluation_task

        allowed_metric = UserEvalMetric.objects.create(
            name="Allowed Evaluation",
            dataset=user_eval_metric.dataset,
            organization=user_eval_metric.organization,
            workspace=user_eval_metric.workspace,
            template=user_eval_metric.template,
            config=user_eval_metric.config,
        )
        refused = SimpleNamespace(
            allowed=False,
            reason="Usage is paused",
            error_code="BUDGET_PAUSED",
            dimension="ai_credits",
            current_usage=0,
            limit=0,
            upgrade_cta=None,
        )

        with (
            patch(
                "ee.usage.services.metering.check_usage",
                side_effect=[refused, SimpleNamespace(allowed=True)],
            ),
            patch(
                "model_hub.views.develop_dataset.get_mixpanel_properties",
                return_value={},
            ),
            patch("model_hub.views.develop_dataset.track_mixpanel_event"),
            patch(
                "model_hub.views.develop_dataset.EvaluationRunner"
            ) as mock_runner_class,
        ):
            run_evaluation_task._original_func(
                {
                    "metric_ids": [str(user_eval_metric.id), str(allowed_metric.id)],
                    "row_ids": [str(row.id)],
                }
            )

        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.FAILED.value
        mock_runner_class.assert_called_once()
        assert str(mock_runner_class.call_args.kwargs["user_eval_metric_id"]) == str(
            allowed_metric.id
        )
        usage_refusals.assert_one_warning(user_eval_metric.organization_id)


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


@pytest.mark.django_db(transaction=True)
class TestMissingMappingAndColumnCompletionStatus:
    """Missing-key validation, all-error/partial column status, and Answer Similarity hydration."""

    def test_missing_required_mapping_refused_across_run_endpoints(
        self, auth_client, organization, workspace, dataset, row
    ):
        tpl = EvalTemplate.objects.create(
            name="groundedness-missing-check",
            organization=organization,
            workspace=workspace,
            eval_type="agent",
            config={
                "required_keys": ["output", "input", "context"],
                "optional_keys": ["input"],
                "eval_type_id": "CustomPromptEvaluator",
                "output": "Pass/Fail",
            },
        )
        in_col = Column.objects.create(
            name="question",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        out_col = Column.objects.create(
            name="generated answer",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        Cell.objects.create(dataset=dataset, row=row, column=in_col, value="Q?")
        Cell.objects.create(dataset=dataset, row=row, column=out_col, value="A.")

        metric = UserEvalMetric.objects.create(
            name="Groundedness Bad Mapping",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=tpl,
            config={"mapping": {"input": str(in_col.id), "output": str(out_col.id)}},
            status=StatusType.COMPLETED.value,
        )

        # StartEvalsProcess refuses 400 naming missing key 'context'.
        r_start = auth_client.post(
            f"/model-hub/develops/{dataset.id}/start_evals_process/",
            {"user_eval_ids": [str(metric.id)]},
            format="json",
        )
        assert r_start.status_code == status.HTTP_400_BAD_REQUEST
        assert "context" in str(r_start.data).lower()

        # EditAndRunUserEvalView with run=True & missing-key config refuses 400 naming 'context'.

        r_edit_bad_cfg = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {
                "run": True,
                "config": {
                    "mapping": {"input": str(in_col.id), "output": str(out_col.id)}
                },
            },
            format="json",
        )
        assert r_edit_bad_cfg.status_code == status.HTTP_400_BAD_REQUEST
        assert "context" in str(r_edit_bad_cfg.data).lower()

        # SingleRowEvaluationView refuses 400 naming 'context'.
        r_single = auth_client.post(
            "/model-hub/evaluate-rows/",
            {"user_eval_metric_ids": [str(metric.id)], "row_ids": [str(row.id)]},
            format="json",
        )
        assert r_single.status_code == status.HTTP_400_BAD_REQUEST
        assert "context" in str(r_single.data).lower()

    def test_all_error_and_partial_column_status_and_get_evals_list(
        self, auth_client, organization, workspace, dataset, row
    ):
        from model_hub.views.develop_dataset import run_evaluation_task
        from model_hub.views.eval_runner import EvaluationRunner

        tpl = EvalTemplate.objects.create(
            name="status-test-tpl",
            organization=organization,
            workspace=workspace,
            eval_type="agent",
            config={
                "required_keys": ["output"],
                "eval_type_id": "CustomPromptEvaluator",
            },
        )
        in_col = Column.objects.create(
            name="output",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        Cell.objects.create(dataset=dataset, row=row, column=in_col, value="hello")

        metric = UserEvalMetric.objects.create(
            name="All Error Eval",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=tpl,
            config={"mapping": {"output": str(in_col.id)}, "reason_column": True},
            status=StatusType.RUNNING.value,
        )
        eval_col = Column.objects.create(
            name="All Error Eval",
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
            data_type=DataTypeChoices.TEXT.value,
            status=StatusType.RUNNING.value,
        )
        eval_cell = Cell.objects.create(
            dataset=dataset,
            row=row,
            column=eval_col,
            status=CellStatus.PASS.value,
            value="old score",
        )

        import json

        class _FailingEval:
            def run(self, **kwargs):
                raise ValueError("Missing required key in kwargs: context")

        # All rows fail -> Column and UserEvalMetric become Failed (not Completed)
        # and cell stores actionable "Mapping is missing 'context'" reason.
        with (
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=SimpleNamespace(allowed=True),
            ),
            patch(
                "model_hub.views.develop_dataset.get_mixpanel_properties",
                return_value={},
            ),
            patch("model_hub.views.develop_dataset.track_mixpanel_event"),
            patch("evaluations.engine.registry.get_eval_class", return_value=object),
            patch(
                "evaluations.engine.instance.create_eval_instance",
                return_value=(_FailingEval(), None),
            ),
        ):
            run_evaluation_task._original_func(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row.id)]}
            )

        eval_col.refresh_from_db()
        eval_cell.refresh_from_db()
        reason_col = Column.objects.get(
            dataset=dataset, source=SourceChoices.EVALUATION_REASON.value, deleted=False
        )
        reason_cell = Cell.objects.get(dataset=dataset, row=row, column=reason_col)
        assert eval_col.status == StatusType.FAILED.value
        assert eval_cell.status == CellStatus.ERROR.value
        assert (
            json.loads(eval_cell.value_infos)["reason"]
            == "Mapping is missing 'context'"
        )
        assert reason_cell.value == "Mapping is missing 'context'"

        r_list = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_evals_list/?eval_type=user"
        )
        assert r_list.status_code == status.HTTP_200_OK
        item = next(
            e for e in r_list.data["result"]["evals"] if str(e["id"]) == str(metric.id)
        )
        assert item["status"] == StatusType.FAILED.value

        # The run itself finished, so the metric is COMPLETED; the grid header
        # must still say Failed and how many cells errored (OME-2650 item 4).
        metric.refresh_from_db()
        assert metric.status == StatusType.COMPLETED.value

        def grid_eval_column(**params):
            r_grid = auth_client.get(
                f"/model-hub/develops/{dataset.id}/get-dataset-table/", params
            )
            assert r_grid.status_code == status.HTTP_200_OK
            return next(
                c
                for c in r_grid.data["result"]["column_config"]
                if c["id"] == str(eval_col.id)
            )

        for params in ({}, {"column_config_only": "true"}):
            grid_col = grid_eval_column(**params)
            assert grid_col["status"] == StatusType.FAILED.value
            assert grid_col["metadata"]["error_count"] == 1
            assert grid_col["metadata"]["cell_count"] == 1

        # Now add a second passing row while leaving first cell ERROR -> PartialCompleted
        row2 = Row.objects.create(dataset=dataset, order=1)
        Cell.objects.create(dataset=dataset, row=row2, column=in_col, value="world")
        Cell.objects.create(
            dataset=dataset,
            row=row2,
            column=eval_col,
            status=CellStatus.RUNNING.value,
        )
        with (
            patch(
                "ee.usage.services.metering.check_usage",
                return_value=SimpleNamespace(allowed=True),
            ),
            patch(
                "model_hub.views.develop_dataset.get_mixpanel_properties",
                return_value={},
            ),
            patch("model_hub.views.develop_dataset.track_mixpanel_event"),
            patch.object(
                EvaluationRunner,
                "_process_eval_result",
                return_value=({"reason": "ok"}, CellStatus.PASS.value, "Passed"),
            ),
        ):
            run_evaluation_task._original_func(
                {"metric_ids": [str(metric.id)], "row_ids": [str(row2.id)]}
            )

        eval_col.refresh_from_db()
        assert eval_col.status == StatusType.PARTIAL_COMPLETED.value
        r_list2 = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_evals_list/?eval_type=user"
        )
        item2 = next(
            e for e in r_list2.data["result"]["evals"] if str(e["id"]) == str(metric.id)
        )
        assert item2["status"] == StatusType.PARTIAL_COMPLETED.value

        for params in ({}, {"column_config_only": "true"}):
            grid_col = grid_eval_column(**params)
            assert grid_col["status"] == StatusType.PARTIAL_COMPLETED.value
            assert grid_col["metadata"]["error_count"] == 1
            assert grid_col["metadata"]["cell_count"] == 2

    @pytest.mark.parametrize(
        ("metric_status", "column_status", "expected"),
        [
            (
                StatusType.COMPLETED.value,
                StatusType.FAILED.value,
                StatusType.FAILED.value,
            ),
            (
                StatusType.COMPLETED.value,
                StatusType.PARTIAL_COMPLETED.value,
                StatusType.PARTIAL_COMPLETED.value,
            ),
            (
                StatusType.COMPLETED.value,
                StatusType.COMPLETED.value,
                StatusType.COMPLETED.value,
            ),
            # A re-run in progress keeps showing as running, even though the
            # column still holds the previous run's FAILED.
            (
                StatusType.RUNNING.value,
                StatusType.FAILED.value,
                StatusType.RUNNING.value,
            ),
            (
                StatusType.FAILED.value,
                StatusType.PARTIAL_COMPLETED.value,
                StatusType.FAILED.value,
            ),
        ],
    )
    def test_grid_eval_column_status_prefers_errored_column_once_completed(
        self, metric_status, column_status, expected
    ):
        from model_hub.views.develop_dataset import grid_eval_column_status

        assert grid_eval_column_status(metric_status, column_status) == expected

    def test_grid_header_running_rerun_of_failed_column_sends_no_error_count(
        self, auth_client, organization, workspace, dataset, row
    ):
        tpl = EvalTemplate.objects.create(
            name="grid-rerun-status-tpl",
            organization=organization,
            workspace=workspace,
            eval_type="agent",
            config={"required_keys": ["output"]},
        )
        metric = UserEvalMetric.objects.create(
            name="Rerun Eval",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=tpl,
            config={"mapping": {}},
            status=StatusType.RUNNING.value,
        )
        eval_col = Column.objects.create(
            name="Rerun Eval",
            dataset=dataset,
            source=SourceChoices.EVALUATION.value,
            source_id=str(metric.id),
            data_type=DataTypeChoices.TEXT.value,
            status=StatusType.FAILED.value,
        )
        Cell.objects.create(
            dataset=dataset, row=row, column=eval_col, status=CellStatus.ERROR.value
        )

        def grid_col():
            r_grid = auth_client.get(
                f"/model-hub/develops/{dataset.id}/get-dataset-table/"
            )
            assert r_grid.status_code == status.HTTP_200_OK
            return next(
                c
                for c in r_grid.data["result"]["column_config"]
                if c["id"] == str(eval_col.id)
            )

        running = grid_col()
        assert running["status"] == StatusType.RUNNING.value
        assert "error_count" not in running["metadata"]

        UserEvalMetric.objects.filter(id=metric.id).update(
            status=StatusType.COMPLETED.value
        )
        done = grid_col()
        assert done["status"] == StatusType.FAILED.value
        assert done["metadata"]["error_count"] == 1
        assert done["metadata"]["cell_count"] == 1

    def test_answer_similarity_visibility_and_comparator_preservation(
        self, auth_client, organization, workspace, dataset, row
    ):
        from model_hub.utils.function_eval_params import merge_code_eval_kwargs

        tpl = EvalTemplate.objects.create(
            name="answer_similarity",
            organization=organization,
            workspace=workspace,
            eval_type="code",
            visible_ui=False,
            owner=OwnerChoices.SYSTEM.value,
            config={
                "required_keys": ["expected_response", "response"],
                "eval_type_id": "CustomCodeEval",
                "output": "score",
                "config": {
                    "comparator": {"type": "option", "default": "CosineSimilarity"},
                    "failure_threshold": {"type": "float", "default": 0.5},
                },
            },
        )
        ans_col = Column.objects.create(
            name="answer",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        gen_col = Column.objects.create(
            name="generated answer",
            dataset=dataset,
            data_type=DataTypeChoices.TEXT.value,
            source=SourceChoices.OTHERS.value,
        )
        metric = UserEvalMetric.objects.create(
            name="Answer Similarity",
            dataset=dataset,
            organization=organization,
            workspace=workspace,
            template=tpl,
            config={
                "mapping": {
                    "expected_response": str(ans_col.id),
                    "response": str(gen_col.id),
                },
                "config": {
                    "comparator": "JaccardSimilarity",
                    "failure_threshold": 0.7,
                },
                "reason_column": True,
            },
            status=StatusType.COMPLETED.value,
        )

        # Remains visible in get_evals_list despite answer_similarity being in NOT_UI_EVALS
        r_list = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_evals_list/?eval_type=user"
        )
        assert r_list.status_code == status.HTTP_200_OK
        assert any(
            str(e["id"]) == str(metric.id) for e in r_list.data["result"]["evals"]
        )

        # GetEvalStructureView returns saved comparator without mutating template.config
        r_struct = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_eval_structure/{metric.id}/?eval_type=user"
        )
        assert r_struct.status_code == status.HTTP_200_OK, r_struct.data
        tpl.refresh_from_db()
        assert tpl.config["config"]["comparator"]["default"] == "CosineSimilarity"
        assert (
            r_struct.data["result"]["eval"]["config"]["comparator"]["default"]
            == "JaccardSimilarity"
        )
        assert r_struct.data["result"]["eval"]["mapping"] == {
            "expected_response": str(ans_col.id),
            "response": str(gen_col.id),
        }

        # merge_code_eval_kwargs preserves configured comparator & (expected_response, response)
        merged = merge_code_eval_kwargs(
            {"expected_response": "ref text", "response": "hyp text"},
            tpl,
            metric.config,
        )
        assert merged["comparator"] == "JaccardSimilarity"
        assert merged["failure_threshold"] == 0.7
        assert merged["expected_response"] == "ref text"
        assert merged["response"] == "hyp text"


@pytest.fixture
def experiment_eval_scope(
    db, dataset, organization, workspace, eval_template, output_column
):
    """An experiment whose evals live on its snapshot dataset, as the create flow writes them."""
    snapshot = Dataset.objects.create(
        name="[Snapshot] Test Dataset",
        organization=organization,
        workspace=workspace,
        source=DatasetSourceChoices.EXPERIMENT_SNAPSHOT.value,
    )
    experiment = ExperimentsTable.objects.create(
        name="Test Experiment",
        dataset=dataset,
        column=output_column,
        status=StatusType.COMPLETED.value,
        snapshot_dataset=snapshot,
    )

    def add_eval(name, on_dataset=None):
        metric = UserEvalMetric.objects.create(
            name=name,
            dataset=on_dataset or snapshot,
            organization=organization,
            workspace=workspace,
            template=eval_template,
            status=StatusType.EXPERIMENT_EVALUATION.value,
            source_id=str(experiment.id),
            config={},
        )
        experiment.user_eval_template_ids.add(metric)
        return metric

    return SimpleNamespace(
        dataset=dataset,
        snapshot=snapshot,
        experiment=experiment,
        add_eval=add_eval,
    )


@pytest.mark.django_db
class TestExperimentScopedEvalLookup:
    """Experiment evals are reachable from the dataset id the experiment page carries."""

    def test_configure_eval_opens_for_an_experiment_eval(
        self, auth_client, experiment_eval_scope
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")

        response = auth_client.get(
            f"/model-hub/develops/{scope.dataset.id}/get_eval_structure/{metric.id}/"
            f"?eval_type=user&experiment_id={scope.experiment.id}"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["eval"]["id"] == str(metric.id)

    def test_configure_eval_still_opens_for_a_dataset_eval(
        self, auth_client, dataset, user_eval_metric
    ):
        response = auth_client.get(
            f"/model-hub/develops/{dataset.id}/get_eval_structure/{user_eval_metric.id}/"
            f"?eval_type=user"
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["eval"]["id"] == str(user_eval_metric.id)

    def test_configure_eval_refuses_an_experiment_on_another_dataset(
        self, auth_client, experiment_eval_scope, organization, workspace, output_column
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")
        unrelated_dataset = Dataset.objects.create(
            name="Unrelated Dataset",
            organization=organization,
            workspace=workspace,
            source=DatasetSourceChoices.BUILD.value,
        )
        unrelated_experiment = ExperimentsTable.objects.create(
            name="Unrelated Experiment",
            dataset=unrelated_dataset,
            status=StatusType.COMPLETED.value,
        )

        response = auth_client.get(
            f"/model-hub/develops/{scope.dataset.id}/get_eval_structure/{metric.id}/"
            f"?eval_type=user&experiment_id={unrelated_experiment.id}"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_configure_eval_refuses_an_eval_from_a_different_experiment(
        self, auth_client, experiment_eval_scope, output_column
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")
        sibling_experiment = ExperimentsTable.objects.create(
            name="Sibling Experiment",
            dataset=scope.dataset,
            column=output_column,
            status=StatusType.COMPLETED.value,
        )

        response = auth_client.get(
            f"/model-hub/develops/{scope.dataset.id}/get_eval_structure/{metric.id}/"
            f"?eval_type=user&experiment_id={sibling_experiment.id}"
        )

        assert response.status_code == status.HTTP_404_NOT_FOUND

    def test_a_malformed_experiment_id_is_a_bad_request_not_an_error(
        self, auth_client, experiment_eval_scope
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")

        response = auth_client.delete(
            f"/model-hub/develops/{scope.dataset.id}/delete_user_eval/{metric.id}/",
            {"delete_column": False, "experiment_id": "not-a-uuid"},
            format="json",
        )

        # The request contract types experiment_id as a UUID: a malformed id
        # is a 400 validation error, never a 500, and the eval is kept.
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert UserEvalMetric.objects.filter(id=metric.id, deleted=False).exists()

    def test_stopping_an_experiment_eval_finds_it(
        self, auth_client, experiment_eval_scope
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")

        response = auth_client.post(
            f"/model-hub/develops/{scope.dataset.id}/stop_user_eval/{metric.id}/",
            {"experiment_id": str(scope.experiment.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

    def test_editing_an_experiment_eval_finds_it(
        self, auth_client, experiment_eval_scope
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")

        response = auth_client.post(
            f"/model-hub/develops/{scope.dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {"config": {}, "experiment_id": str(scope.experiment.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK

    def test_deleting_an_experiment_eval_finds_it(
        self, auth_client, experiment_eval_scope
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")
        scope.add_eval("Second Experiment Eval")

        response = auth_client.delete(
            f"/model-hub/develops/{scope.dataset.id}/delete_user_eval/{metric.id}/",
            {"delete_column": True, "experiment_id": str(scope.experiment.id)},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        metric.refresh_from_db()
        assert metric.deleted is True

    def test_an_eval_written_on_the_experiment_dataset_is_still_found(
        self, auth_client, experiment_eval_scope
    ):
        # Eval groups, the MCP add_experiment_eval tool and the additional
        # evaluations view write experiment evals against experiment.dataset
        # even when the experiment has a snapshot.
        scope = experiment_eval_scope
        metric = scope.add_eval("Group Eval", on_dataset=scope.dataset)

        response = auth_client.get(
            f"/model-hub/develops/{scope.dataset.id}/get_eval_structure/{metric.id}/"
            f"?eval_type=user&experiment_id={scope.experiment.id}"
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["result"]["eval"]["id"] == str(metric.id)

        response = auth_client.post(
            f"/model-hub/develops/{scope.dataset.id}/stop_user_eval/{metric.id}/",
            {"experiment_id": str(scope.experiment.id)},
            format="json",
        )
        assert response.status_code == status.HTTP_200_OK

    def test_edit_and_run_queues_an_experiment_eval_for_the_experiment_runner(
        self, auth_client, experiment_eval_scope
    ):
        scope = experiment_eval_scope
        metric = scope.add_eval("Experiment Eval")

        response = auth_client.post(
            f"/model-hub/develops/{scope.dataset.id}/edit_and_run_user_eval/{metric.id}/",
            {"config": {}, "experiment_id": str(scope.experiment.id), "run": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        metric.refresh_from_db()
        assert metric.status == StatusType.EXPERIMENT_EVALUATION.value

    def test_edit_and_run_queues_a_dataset_eval_as_not_started(
        self, auth_client, dataset, user_eval_metric
    ):
        user_eval_metric.status = StatusType.COMPLETED.value
        user_eval_metric.save(update_fields=["status"])

        response = auth_client.post(
            f"/model-hub/develops/{dataset.id}/edit_and_run_user_eval/{user_eval_metric.id}/",
            {"config": {}, "run": True},
            format="json",
        )

        assert response.status_code == status.HTTP_200_OK
        user_eval_metric.refresh_from_db()
        assert user_eval_metric.status == StatusType.NOT_STARTED.value
