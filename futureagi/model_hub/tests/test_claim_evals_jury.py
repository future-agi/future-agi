"""Missing composite endpoint proofs for the evals.jury launch claim.

The dedicated jury routes are covered by test_composite_jury.py. These tests
cover the adjacent create/PATCH/adhoc routes used by the composite editor.
Only the evaluator boundary is stubbed; routing, validation, scoping, child
execution orchestration and aggregation use the real implementation.
"""

from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)
from model_hub.models.evaluation import Evaluation

pytestmark = pytest.mark.django_db

CREATE = "/model-hub/eval-templates/create-composite/"
ADHOC = "/model-hub/eval-templates/composite/execute-adhoc/"


def _templates(organization, workspace, prefix):
    # Same model setup as test_composite_jury.jury; auth_client is the shared
    # WorkspaceAwareAPIClient from conftest, not an unscoped DRF APIClient.
    child = EvalTemplate.no_workspace_objects.create(
        name=f"{prefix}-child",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        config={"output": "score"},
        output_type_normalized="percentage",
        pass_threshold=0.5,
    )
    parent = EvalTemplate.no_workspace_objects.create(
        name=f"{prefix}-parent",
        description="Keep this description",
        organization=organization,
        workspace=workspace,
        owner=OwnerChoices.USER.value,
        template_type="composite",
        config={},
        aggregation_enabled=True,
        aggregation_function="weighted_avg",
        pass_threshold=0.5,
    )
    CompositeEvalChild.objects.create(parent=parent, child=child, order=0, weight=1)
    return parent, child


@pytest.fixture
def local_templates(organization, workspace):
    return _templates(organization, workspace, "claim-jury-local")


@pytest.fixture(params=["organization", "workspace"])
def foreign_templates(request, organization, user):
    # Mirrors the foreign/sibling workspace setup in test_composite_eval.py.
    foreign_org = (
        Organization.objects.create(name="Claim jury foreign organization")
        if request.param == "organization"
        else organization
    )
    foreign_workspace = Workspace.objects.create(
        name="Claim jury foreign workspace",
        organization=foreign_org,
        created_by=user,
        is_default=request.param == "organization",
        is_active=True,
    )
    return _templates(foreign_org, foreign_workspace, "claim-jury-foreign")


def _definition_counts():
    return (
        EvalTemplate.no_workspace_objects.count(),
        CompositeEvalChild.no_workspace_objects.count(),
        EvalTemplateVersion.no_workspace_objects.count(),
        Evaluation.no_workspace_objects.count(),
    )


def test_create_refuses_foreign_child_without_writing(
    auth_client, local_templates, foreign_templates
):
    _, local_child = local_templates
    _, foreign_child = foreign_templates
    before = _definition_counts()
    response = auth_client.post(
        CREATE,
        {
            "name": "claim-jury-refused-create",
            "child_template_ids": [str(local_child.id), str(foreign_child.id)],
        },
        format="json",
    )
    assert response.status_code == 400, response.data
    assert "invalid or not accessible" in str(response.data)
    assert _definition_counts() == before
    assert not EvalTemplate.no_workspace_objects.filter(
        name="claim-jury-refused-create"
    ).exists()


def test_patch_foreign_parent_returns_404_without_changes(
    auth_client, foreign_templates
):
    parent, child = foreign_templates
    before = _definition_counts()
    response = auth_client.patch(
        f"/model-hub/eval-templates/{parent.id}/composite/",
        {"description": "Must not be written", "aggregation_enabled": False},
        format="json",
    )
    assert response.status_code == 404, response.data
    parent.refresh_from_db()
    assert parent.description == "Keep this description"
    assert parent.aggregation_enabled is True
    assert list(
        CompositeEvalChild.no_workspace_objects.filter(parent=parent).values_list(
            "child_id", flat=True
        )
    ) == [child.id]
    assert _definition_counts() == before


def test_patch_refuses_foreign_child_without_replacing_links(
    auth_client, local_templates, foreign_templates
):
    parent, local_child = local_templates
    _, foreign_child = foreign_templates
    original_link = CompositeEvalChild.no_workspace_objects.get(parent=parent)
    before = _definition_counts()
    response = auth_client.patch(
        f"/model-hub/eval-templates/{parent.id}/composite/",
        {"child_template_ids": [str(local_child.id), str(foreign_child.id)]},
        format="json",
    )
    assert response.status_code == 400, response.data
    assert "invalid or not accessible" in str(response.data)
    original_link.refresh_from_db()
    assert original_link.deleted is False
    assert list(
        CompositeEvalChild.no_workspace_objects.filter(parent=parent).values_list(
            "id", flat=True
        )
    ) == [original_link.id]
    assert _definition_counts() == before


def test_adhoc_refuses_foreign_child_before_evaluation(
    auth_client, local_templates, foreign_templates
):
    _, local_child = local_templates
    _, foreign_child = foreign_templates
    before = _definition_counts()
    with patch("model_hub.views.utils.evals.run_eval_func") as judge:
        response = auth_client.post(
            ADHOC,
            {
                "child_template_ids": [str(local_child.id), str(foreign_child.id)],
                "mapping": {"output": "claim input"},
            },
            format="json",
        )
    assert response.status_code == 400, response.data
    assert "invalid or not accessible" in str(response.data)
    judge.assert_not_called()
    assert _definition_counts() == before


def test_adhoc_success_aggregates_without_saving_definition(
    auth_client, local_templates, organization, workspace
):
    _, first = local_templates
    _, second = _templates(organization, workspace, "claim-jury-second")
    before = _definition_counts()
    mapping = {"output": "claim input"}
    with patch(
        "model_hub.views.utils.evals.run_eval_func",
        side_effect=[
            {"output": 0.25, "reason": "first score"},
            {"output": 0.75, "reason": "second score"},
        ],
    ) as judge:
        response = auth_client.post(
            ADHOC,
            {
                "child_template_ids": [str(first.id), str(second.id)],
                "child_weights": {str(first.id): 1, str(second.id): 3},
                "aggregation_enabled": True,
                "aggregation_function": "weighted_avg",
                "mapping": mapping,
            },
            format="json",
        )
    assert response.status_code == 200, response.data
    assert response.data["status"] is True
    result = response.data["result"]
    assert result["composite_id"] == ""
    assert result["evaluation_id"] is None
    assert result["total_children"] == result["completed_children"] == 2
    assert result["failed_children"] == 0
    assert result["aggregate_score"] == 0.625
    assert result["aggregate_pass"] is True
    assert [item["child_id"] for item in result["children"]] == [
        str(first.id),
        str(second.id),
    ]
    assert [item["score"] for item in result["children"]] == [0.25, 0.75]
    assert [item["weight"] for item in result["children"]] == [1, 3]
    assert judge.call_count == 2
    for call in judge.call_args_list:
        assert call.args[1] == mapping
        assert call.args[3] == organization
        assert call.kwargs["workspace"] == workspace
        assert call.kwargs["source"] == "composite_eval_adhoc"
    assert _definition_counts() == before
