"""Initial snapshots and editor options use the real API and database.

These tests require the normal isolated Django/PostgreSQL test environment.
They are not an extracted-code or mocked-transaction substitute for that runtime.
"""

import copy

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import (
    CompositeEvalChild,
    EvalTemplate,
    EvalTemplateVersion,
)

pytestmark = pytest.mark.django_db
CREATE = "/model-hub/eval-templates/create-v2/"
COMPOSITE = "/model-hub/eval-templates/create-composite/"


def payload(**overrides):
    return {
        "name": "reference-judge",
        "eval_type": "llm",
        "instructions": "Assess {{answer}}",
        "model": "fixture-model",
        "output_type": "percentage",
        "pass_threshold": 0.65,
        "error_localizer_enabled": True,
        "messages": [
            {"role": "system", "content": "Assess {{answer}}"},
            {"role": "user", "content": "Answer: {{answer}}"},
        ],
        "few_shot_examples": [{"id": "reference", "name": "Reference answers"}],
        **overrides,
    }


def create(client, **overrides):
    response = client.post(CREATE, payload(**overrides), format="json")
    assert response.status_code == 200, response.data
    return EvalTemplate.no_workspace_objects.get(id=response.data["result"]["id"])


def update_url(template):
    return f"/model-hub/eval-templates/{template.pk}/update/"


@pytest.mark.parametrize("operation", ["create", "publish", "composite"])
@pytest.mark.parametrize("after_write", [False, True])
def test_snapshot_failure_rolls_back_all_related_writes(
    auth_client, monkeypatch, operation, after_write
):
    if operation == "publish":
        template = create(auth_client, is_draft=True)
        original_config = copy.deepcopy(template.config)
        original_name = template.name
        path = update_url(template)
        body = {"publish": True, "name": "published-judge", "pass_threshold": 0.8}
        method = auth_client.put
    elif operation == "composite":
        child = create(auth_client, name="child-judge")
        path = COMPOSITE
        body = {
            "name": "weighted-judge",
            "child_template_ids": [str(child.pk)],
            "child_weights": {str(child.pk): 2.5},
        }
        method = auth_client.post
    else:
        path, body, method = CREATE, payload(), auth_client.post

    templates_before = set(
        EvalTemplate.no_workspace_objects.values_list("id", flat=True)
    )
    versions_before = set(
        EvalTemplateVersion.no_workspace_objects.values_list("id", flat=True)
    )
    links_before = set(
        CompositeEvalChild.no_workspace_objects.values_list("id", flat=True)
    )
    original = EvalTemplateVersion.objects.create_version

    def fail_snapshot(*args, **kwargs):
        if after_write:
            original(*args, **kwargs)
        raise RuntimeError("private snapshot failure")

    monkeypatch.setattr(EvalTemplateVersion.objects, "create_version", fail_snapshot)
    response = method(path, body, format="json")
    assert response.status_code == 400
    assert "private snapshot failure" not in str(response.data)
    assert (
        set(EvalTemplate.no_workspace_objects.values_list("id", flat=True))
        == templates_before
    )
    assert (
        set(EvalTemplateVersion.no_workspace_objects.values_list("id", flat=True))
        == versions_before
    )
    assert (
        set(CompositeEvalChild.no_workspace_objects.values_list("id", flat=True))
        == links_before
    )
    if operation == "publish":
        template.refresh_from_db()
        assert template.visible_ui is False
        assert template.name == original_name
        assert template.config == original_config
        assert template.pass_threshold == 0.65


@pytest.mark.parametrize("operation", ["create", "publish", "composite"])
def test_initial_snapshot_preserves_exact_editor_options(auth_client, operation):
    template = create(auth_client, is_draft=operation == "publish")
    if operation == "publish":
        response = auth_client.put(
            update_url(template), {"publish": True}, format="json"
        )
        assert response.status_code == 200, response.data
        template.refresh_from_db()
    elif operation == "composite":
        response = auth_client.post(
            COMPOSITE,
            {
                "name": "weighted-judge",
                "child_template_ids": [str(template.pk)],
                "child_weights": {str(template.pk): 2.5},
                "aggregation_function": "weighted_avg",
                "composite_child_axis": "percentage",
            },
            format="json",
        )
        assert response.status_code == 200, response.data
        child = template
        template = EvalTemplate.no_workspace_objects.get(
            id=response.data["result"]["id"]
        )
        link = CompositeEvalChild.no_workspace_objects.get(parent=template)
        assert link.child_id == child.pk
        assert link.weight == 2.5

    version = EvalTemplateVersion.no_workspace_objects.get(eval_template=template)
    assert version.version_number == 1
    assert version.is_default is True
    assert version.organization_id == template.organization_id
    assert version.workspace_id == template.workspace_id
    if operation == "composite":
        assert version.config_snapshot["aggregation_function"] == "weighted_avg"
        assert version.config_snapshot["children"][0]["child_id"] == str(child.pk)
        assert version.config_snapshot["children"][0]["weight"] == 2.5
    else:
        assert version.config_snapshot == template.config
        assert version.prompt_messages == payload()["messages"]
        assert (
            version.config_snapshot["few_shot_examples"]
            == payload()["few_shot_examples"]
        )
        assert version.output_type_normalized == "percentage"
        assert version.pass_threshold == 0.65
        assert version.error_localizer_enabled is True


@pytest.mark.parametrize("boundary", ["organization", "workspace"])
@pytest.mark.parametrize("method", ["get", "put"])
def test_foreign_template_cannot_be_read_or_changed(
    auth_client, user, organization, boundary, method
):
    own = create(auth_client)
    foreign_org = (
        Organization.objects.create(name="Other organization")
        if boundary == "organization"
        else organization
    )
    foreign_workspace = Workspace.no_workspace_objects.create(
        name="Other workspace", organization=foreign_org, created_by=user
    )
    foreign = EvalTemplate.no_workspace_objects.create(
        name="foreign-judge",
        organization=foreign_org,
        workspace=foreign_workspace,
        owner=OwnerChoices.USER.value,
        config={"rule_prompt": "Foreign {{answer}}"},
        criteria="Foreign {{answer}}",
        visible_ui=False,
    )
    if method == "get":

        def path(row):
            return f"/model-hub/eval-templates/{row.pk}/detail/"

        body = {}
    else:
        path = update_url
        body = {"publish": True, "instructions": "Changed {{answer}}"}
    positive = getattr(auth_client, method)(path(own), body, format="json")
    assert positive.status_code == 200, positive.data
    denied = getattr(auth_client, method)(path(foreign), body, format="json")
    assert denied.status_code == 404, denied.data
    assert foreign.name not in str(denied.data)
    foreign.refresh_from_db()
    assert foreign.visible_ui is False
    assert foreign.criteria == "Foreign {{answer}}"
    assert not EvalTemplateVersion.no_workspace_objects.filter(
        eval_template=foreign
    ).exists()


@pytest.mark.parametrize("operation", ["create", "publish", "composite"])
def test_editor_writes_reject_unknown_fields(auth_client, operation):
    template = create(auth_client, is_draft=True)
    path, body, method = CREATE, payload(name="unknown-field-judge"), auth_client.post
    if operation == "publish":
        path, body, method = update_url(template), {"publish": True}, auth_client.put
    elif operation == "composite":
        path = COMPOSITE
        body = {"name": "unknown-field-group", "child_template_ids": [str(template.pk)]}
    response = method(path, {**body, "unexpected_option": True}, format="json")
    assert response.status_code == 400, response.data
    assert not EvalTemplateVersion.no_workspace_objects.filter(
        eval_template=template
    ).exists()


def test_repeated_publication_keeps_the_initial_snapshot(auth_client):
    template = create(auth_client, is_draft=True)
    for _ in range(2):
        response = auth_client.put(
            update_url(template), {"publish": True}, format="json"
        )
        assert response.status_code == 200, response.data
    versions = EvalTemplateVersion.no_workspace_objects.filter(eval_template=template)
    assert list(versions.values_list("version_number", "is_default")) == [(1, True)]
