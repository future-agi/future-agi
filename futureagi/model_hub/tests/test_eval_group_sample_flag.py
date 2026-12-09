"""Eval group ``is_sample`` is read-only through the eval group API.

Sample eval groups are shown to every organization. A group created through
the API stores ``is_sample`` as ``False``, and an update keeps the stored
value whatever the request body says. Built-in sample groups, which belong to
no organization and no workspace, stay listed and can be applied by any
organization.
"""

import pytest
from rest_framework import status

from model_hub.models.choices import OwnerChoices
from model_hub.models.eval_groups import EvalGroup
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptEvalConfig

pytestmark = pytest.mark.django_db

GROUPS_URL = "/model-hub/eval-groups/"


@pytest.fixture
def system_template(user, workspace):
    return EvalTemplate.objects.create(
        name="sample_flag_recall_template",
        description="Recall@K template for the sample flag tests",
        owner=OwnerChoices.SYSTEM.value,
        eval_tags=["FUNCTION", "RAG"],
        config={
            "required_keys": ["hypothesis", "reference"],
            "output": "score",
            "eval_type_id": "RecallAtK",
            "function_eval": True,
            "function_params_schema": {
                "k": {
                    "type": "integer",
                    "default": None,
                    "nullable": True,
                    "minimum": 1,
                }
            },
        },
    )


def _own_group(user, workspace, name, *, is_sample=False):
    return EvalGroup.objects.create(
        name=name,
        description="Own eval group.",
        organization=user.organization,
        workspace=workspace,
        created_by=user,
        is_sample=is_sample,
    )


def _built_in_sample_group(name, template):
    group = EvalGroup.no_workspace_objects.create(
        name=name,
        description="Built-in sample eval group.",
        is_sample=True,
    )
    # A built-in sample group belongs to no organization and no workspace.
    EvalGroup.no_workspace_objects.filter(id=group.id).update(
        organization=None, workspace=None
    )
    group.refresh_from_db()
    assert group.organization_id is None
    assert group.workspace_id is None
    group.eval_templates.add(template)
    return group


def test_create_with_is_sample_true_stores_false(
    auth_client, user, workspace, system_template
):
    response = auth_client.post(
        GROUPS_URL,
        {
            "name": "sample_flag_create_group",
            "description": "Created with is_sample in the body.",
            "eval_template_ids": [str(system_template.id)],
            "is_sample": True,
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["is_sample"] is False
    group = EvalGroup.no_workspace_objects.get(id=result["id"])
    assert group.is_sample is False
    assert group.organization == user.organization
    assert group.workspace == workspace


@pytest.mark.parametrize("method", ["patch", "put"])
def test_update_with_is_sample_true_keeps_own_group_false(
    auth_client, user, workspace, method
):
    group = _own_group(user, workspace, f"sample_flag_{method}_group")
    new_name = f"sample_flag_{method}_group_renamed"

    response = getattr(auth_client, method)(
        f"{GROUPS_URL}{group.id}/",
        {"name": new_name, "is_sample": True},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["name"] == new_name
    assert result["is_sample"] is False
    group.refresh_from_db()
    assert group.name == new_name
    assert group.is_sample is False


def test_patch_with_is_sample_false_keeps_own_sample_row(auth_client, user, workspace):
    group = _own_group(user, workspace, "sample_flag_own_sample_row", is_sample=True)

    response = auth_client.patch(
        f"{GROUPS_URL}{group.id}/",
        {"is_sample": False},
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["is_sample"] is True
    group.refresh_from_db()
    assert group.is_sample is True


def test_patch_on_built_in_sample_is_refused_and_keeps_its_flag(
    auth_client, system_template
):
    group = _built_in_sample_group("sample_flag_built_in_patch", system_template)

    response = auth_client.patch(
        f"{GROUPS_URL}{group.id}/",
        {"is_sample": False},
        format="json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    group.refresh_from_db()
    assert group.is_sample is True
    assert group.organization_id is None


def test_built_in_sample_is_listed_for_a_caller_organization(
    auth_client, user, system_template
):
    group = _built_in_sample_group("sample_flag_built_in_list", system_template)
    assert group.organization_id != user.organization.id

    response = auth_client.get(GROUPS_URL, {"page_size": 200, "page_number": 0})

    assert response.status_code == status.HTTP_200_OK, response.content
    rows = {row["id"]: row for row in response.json()["result"]["data"]}
    assert str(group.id) in rows
    assert rows[str(group.id)]["is_sample"] is True


def test_built_in_sample_applies_to_a_caller_prompt_template(
    auth_client, user, workspace, system_template, prompt_template
):
    group = _built_in_sample_group("sample_flag_built_in_apply", system_template)
    mapping = {
        "hypothesis": "retrieved_contexts",
        "reference": "ground_truth_contexts",
    }

    response = auth_client.post(
        f"{GROUPS_URL}apply-eval-group/",
        {
            "eval_group_id": str(group.id),
            "page_id": "PROMPT",
            "filters": {"prompt_template_id": str(prompt_template.id)},
            "mapping": mapping,
            "params": {"k": 5},
        },
        format="json",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    stored = PromptEvalConfig.objects.get(
        eval_group=group,
        prompt_template=prompt_template,
        eval_template=system_template,
        deleted=False,
    )
    assert stored.mapping == mapping
    group.refresh_from_db()
    assert group.is_sample is True
