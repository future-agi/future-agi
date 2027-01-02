"""A FUNCTION ``template_id`` resolves only from the caller's own templates.

Custom eval create and the eval test endpoint copy the stored config of the
FUNCTION template they are given. That template is read from the system
templates or from the caller's organization as seen from the current
workspace. Any other id answers 404 with a fixed message, and nothing is
saved.
"""

import uuid
from unittest.mock import patch

import pytest

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.choices import OwnerChoices
from model_hub.models.evals_metric import EvalTemplate

pytestmark = pytest.mark.django_db

CREATE_URL = "/model-hub/create_custom_evals/"
TEST_URL = "/model-hub/test-evaluation/"
NOT_FOUND_MESSAGE = "Evaluation template not found."


@pytest.fixture
def other_org_workspace(user):
    other_organization = Organization.objects.create(name="Other organization")
    return Workspace.no_workspace_objects.create(
        name="Other organization workspace",
        organization=other_organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


@pytest.fixture
def sibling_workspace(organization, user):
    return Workspace.no_workspace_objects.create(
        name="Sibling workspace",
        organization=organization,
        created_by=user,
        is_default=False,
        is_active=True,
    )


def function_template(name, *, organization, workspace, owner=OwnerChoices.USER.value):
    """A FUNCTION template whose config carries a marker unique to it."""
    marker = f"marker-{uuid.uuid4().hex}"
    template = EvalTemplate.no_workspace_objects.create(
        name=name,
        description="Function template fixture",
        organization=organization,
        workspace=workspace,
        owner=owner,
        eval_type="code",
        config={
            "required_keys": ["text"],
            "eval_type_id": "Contains",
            "output": "Pass/Fail",
            "config": {"keywords": {"type": "array"}},
            "function_eval": True,
            "fixture_marker": marker,
        },
        eval_tags=["FUNCTION"],
    )
    return template, marker


def system_function_template(name):
    template, marker = function_template(
        name,
        organization=None,
        workspace=None,
        owner=OwnerChoices.SYSTEM.value,
    )
    # A system template belongs to no organization and no workspace.
    EvalTemplate.no_workspace_objects.filter(id=template.id).update(
        organization=None, workspace=None
    )
    return template, marker


def create_payload(name, template_id):
    return {
        "name": name,
        "template_type": "Function",
        "template_id": str(template_id),
        "output_type": "Pass/Fail",
        "required_keys": ["text"],
        "criteria": "Check {{text}}",
        "config": {"config": {"keywords": ["hello"]}},
    }


def stored_with(marker):
    rows = EvalTemplate.no_workspace_objects.filter(config__fixture_marker=marker)
    return list(rows.values_list("id", flat=True))


def assert_not_found(response, template):
    assert response.status_code == 404
    assert response.data["code"] == "not_found"
    assert response.data["message"] == NOT_FOUND_MESSAGE
    body = str(response.data)
    assert str(template.id) not in body
    assert template.name not in body


def test_create_answers_404_for_function_template_of_another_organization(
    auth_client, organization, workspace, other_org_workspace
):
    source, marker = function_template(
        "other-org-function",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
    )

    response = auth_client.post(
        CREATE_URL, create_payload("other-org-copy", source.id), format="json"
    )

    assert_not_found(response, source)
    assert not EvalTemplate.no_workspace_objects.filter(name="other-org-copy").exists()
    assert stored_with(marker) == [source.id]


def test_create_answers_404_for_function_template_of_sibling_workspace(
    auth_client, organization, workspace, sibling_workspace
):
    source, marker = function_template(
        "sibling-workspace-function",
        organization=organization,
        workspace=sibling_workspace,
    )

    response = auth_client.post(
        CREATE_URL, create_payload("sibling-copy", source.id), format="json"
    )

    assert_not_found(response, source)
    assert not EvalTemplate.no_workspace_objects.filter(name="sibling-copy").exists()
    assert stored_with(marker) == [source.id]


def test_eval_test_answers_404_for_function_template_of_another_organization(
    auth_client, organization, workspace, other_org_workspace
):
    source, _ = function_template(
        "other-org-test-function",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
    )
    payload = {
        "name": "scope-test-run",
        "template_type": "Function",
        "template_id": str(source.id),
        "eval_type_id": "Contains",
        "model": "",
        "output_type": "Pass/Fail",
        "required_keys": ["text"],
        "input_data_types": {"text": "text"},
        "config": {
            "mapping": {"text": "hello"},
            "config": {"keywords": ["hello"]},
        },
    }

    with patch("model_hub.views.separate_evals.run_eval_func") as run_eval:
        response = auth_client.post(TEST_URL, payload, format="json")

    assert_not_found(response, source)
    run_eval.assert_not_called()


def test_create_copies_function_template_from_own_workspace(
    auth_client, organization, workspace
):
    source, marker = function_template(
        "own-workspace-function", organization=organization, workspace=workspace
    )

    response = auth_client.post(
        CREATE_URL, create_payload("own-workspace-copy", source.id), format="json"
    )

    assert response.status_code == 200
    created = EvalTemplate.no_workspace_objects.get(
        id=response.data["result"]["eval_template_id"]
    )
    assert created.organization_id == organization.id
    assert created.owner == OwnerChoices.USER.value
    assert created.config["fixture_marker"] == marker
    assert created.config["function_eval"] is True
    assert created.config["config"] == {"keywords": ["hello"]}


def test_create_copies_system_function_template(auth_client, organization, workspace):
    source, marker = system_function_template("system-function-fixture")

    response = auth_client.post(
        CREATE_URL, create_payload("system-copy", source.id), format="json"
    )

    assert response.status_code == 200
    created = EvalTemplate.no_workspace_objects.get(
        id=response.data["result"]["eval_template_id"]
    )
    assert created.organization_id == organization.id
    assert created.owner == OwnerChoices.USER.value
    assert created.config["fixture_marker"] == marker
    assert created.config["function_eval"] is True


def test_eval_test_answers_404_for_function_template_of_sibling_workspace(
    auth_client, organization, workspace, sibling_workspace
):
    source, _ = function_template(
        "sibling-workspace-test-function",
        organization=organization,
        workspace=sibling_workspace,
    )
    payload = {
        "name": "sibling-scope-test-run",
        "template_type": "Function",
        "template_id": str(source.id),
        "eval_type_id": "Contains",
        "model": "",
        "output_type": "Pass/Fail",
        "required_keys": ["text"],
        "input_data_types": {"text": "text"},
        "config": {
            "mapping": {"text": "hello"},
            "config": {"keywords": ["hello"]},
        },
    }

    with patch("model_hub.views.separate_evals.run_eval_func") as run_eval:
        response = auth_client.post(TEST_URL, payload, format="json")

    assert_not_found(response, source)
    run_eval.assert_not_called()


def test_caller_without_a_workspace_cannot_use_another_organizations_template(
    user, organization, other_org_workspace
):
    """With no current workspace the organization's templates and the
    built-in ones are visible, never another organization's."""
    from rest_framework.test import APIClient
    from rest_framework.views import APIView

    client = APIClient()
    client.force_authenticate(user=user)
    source, marker = function_template(
        "other-org-no-workspace-function",
        organization=other_org_workspace.organization,
        workspace=other_org_workspace,
    )
    original_initial = APIView.initial

    def bind_org_without_workspace(view_self, request, *args, **kwargs):
        request.organization = organization
        request.workspace = None
        request._authenticated_request_scope = (organization, None)
        return original_initial(view_self, request, *args, **kwargs)

    with patch.object(APIView, "initial", bind_org_without_workspace):
        response = client.post(
            CREATE_URL, create_payload("no-workspace-copy", source.id), format="json"
        )

    assert_not_found(response, source)
    assert not EvalTemplate.no_workspace_objects.filter(
        name="no-workspace-copy"
    ).exists()
    assert stored_with(marker) == [source.id]


@pytest.mark.parametrize("saved_in", ["own workspace", "other organization"])
def test_a_saved_row_with_the_default_owner_is_not_a_built_in_function(
    auth_client, organization, workspace, other_org_workspace, saved_in
):
    """ "system" is also the default owner, so a saved row can carry it by accident.

    Without a template_id only the built-in may supply the function's rules, also
    when a saved row with the same engine is newer.
    """
    _, built_in = system_function_template("system-contains-fixture")
    target = workspace if saved_in == "own workspace" else other_org_workspace
    _, saved = function_template(
        "saved-with-the-default-owner",
        organization=target.organization,
        workspace=target,
        owner=OwnerChoices.SYSTEM.value,
    )
    payload = {
        "name": "built-in-run",
        "template_type": "Function",
        "eval_type_id": "Contains",
        "model": "",
        "output_type": "Pass/Fail",
        "required_keys": ["text"],
        "input_data_types": {"text": "text"},
        "config": {
            "mapping": {"text": "hello"},
            "config": {"keywords": ["hello"]},
        },
    }

    with (
        patch("model_hub.views.separate_evals.run_eval_func", return_value={}),
        patch(
            "model_hub.views.separate_evals.has_function_params_schema",
            return_value=False,
        ) as rules,
    ):
        auth_client.post(TEST_URL, payload, format="json")

    markers = {call.args[0].get("fixture_marker") for call in rules.call_args_list}
    assert built_in in markers
    assert saved not in markers
