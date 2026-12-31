"""Workspace scope of the prompt label actions that change a prompt.

``remove``, ``assign-label-by-id`` and ``set-default`` change prompts of the
request's organization and workspace. A default workspace also covers prompts
with no workspace, and an organization Admin with no workspace covers every
workspace of the organization.

The signed-in tests go through the real authentication. The view tests set the
scope on the request only and bind none for the model managers, so they check
that the actions read their scope from the request.
"""

import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from rest_framework import status
from rest_framework.test import APIRequestFactory, force_authenticate

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.prompt_label import (
    LabelTypeChoices,
    PromptLabel,
    PromptLabelEvent,
)
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.views.prompt_labels import PromptLabelViewSet
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context
from tfc.tests.sign_in import sign_in

pytestmark = pytest.mark.django_db

BASE_URL = "/model-hub/prompt-labels"
ACTIONS = ("remove", "assign", "set_default")
VIEW_METHODS = {
    "remove": "remove_label_from_version",
    "assign": "assign_label_by_id",
    "set_default": "set_default",
}
# How each action answers for a prompt outside the request's scope.
REFUSED = {
    "remove": status.HTTP_400_BAD_REQUEST,
    "assign": status.HTTP_404_NOT_FOUND,
    "set_default": status.HTTP_404_NOT_FOUND,
}
# Every prompt starts with v1 as its default and the label on v1.
UNCHANGED = {"default": ["v1"], "labelled": ["v1"]}
CHANGED = {
    "remove": {"default": ["v1"], "labelled": []},
    "assign": {"default": ["v1"], "labelled": ["v2"]},
    "set_default": {"default": ["v2"], "labelled": ["v1"]},
}


def _create_user(organization, role, level, workspace=None):
    user = User.objects.create_user(
        email=f"label-scope-{uuid.uuid4().hex[:8]}@futureagi.com",
        password="testpassword123",
        name="Label Scope User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    if workspace is not None:
        WorkspaceMembership.no_workspace_objects.update_or_create(
            user=user,
            workspace=workspace,
            defaults={
                "role": OrganizationRoles.WORKSPACE_MEMBER,
                "level": Level.WORKSPACE_MEMBER,
                "organization_membership": membership,
                "is_active": True,
            },
        )
    return user


def _create_workspace(organization, creator, name, *, is_default=False):
    return Workspace.no_workspace_objects.create(
        name=name,
        organization=organization,
        is_default=is_default,
        is_active=True,
        created_by=creator,
    )


def _create_prompt(organization, workspace, label, name):
    template = PromptTemplate.no_workspace_objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        variable_names=[],
    )
    first = PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v1",
        prompt_config_snapshot=[{"role": "user", "content": "v1"}],
        is_default=True,
    )
    PromptVersion.no_workspace_objects.create(
        original_template=template,
        template_version="v2",
        prompt_config_snapshot=[{"role": "user", "content": "v2"}],
        is_default=False,
    )
    first.labels.add(label)
    return template


@pytest.fixture
def scope(db):
    """One organization with three workspaces and one prompt in each of them,
    plus a prompt with no workspace. The member has a seat in ``alpha`` only."""
    clear_workspace_context()
    organization = Organization.objects.create(name="Label Scope Org")
    admin = _create_user(organization, OrganizationRoles.ADMIN, Level.ADMIN)
    default = _create_workspace(organization, admin, "Default", is_default=True)
    alpha = _create_workspace(organization, admin, "Alpha")
    beta = _create_workspace(organization, admin, "Beta")
    PromptLabel.create_default_system_labels(organization)
    # Any member who can write to a workspace may move Staging.
    label = PromptLabel.no_workspace_objects.get(
        name="Staging",
        organization__isnull=True,
        type=LabelTypeChoices.SYSTEM.value,
    )
    return SimpleNamespace(
        organization=organization,
        admin=admin,
        member=_create_user(
            organization, OrganizationRoles.MEMBER, Level.MEMBER, workspace=alpha
        ),
        workspaces={"default": default, "alpha": alpha, "beta": beta, None: None},
        label=label,
        prompts={
            "default": _create_prompt(organization, default, label, "default prompt"),
            "alpha": _create_prompt(organization, alpha, label, "alpha prompt"),
            "beta": _create_prompt(organization, beta, label, "beta prompt"),
            "no_workspace": _create_prompt(
                organization, None, label, "no workspace prompt"
            ),
        },
    )


def _call(action, prompt, label):
    """The path, body and URL arguments of ``action`` for ``prompt``."""
    if action == "remove":
        first = PromptVersion.no_workspace_objects.get(
            original_template=prompt, template_version="v1"
        )
        body = {"label_id": str(label.id), "version_id": str(first.id)}
        return f"{BASE_URL}/remove/", body, {}
    if action == "assign":
        ids = {"template_id": str(prompt.id), "label_id": str(label.id)}
        path = f"{BASE_URL}/{prompt.id}/{label.id}/assign-label-by-id/"
        return path, {"version": "v2"}, ids
    return (
        f"{BASE_URL}/set-default/",
        {"template_name": prompt.name, "version": "v2"},
        {},
    )


def _post(client, action, prompt, label):
    path, body, _ = _call(action, prompt, label)
    return client.post(path, body, format="json")


def _post_to_view(action, prompt, label, *, user, organization, workspace):
    """Call the action with its scope on the request and none bound for the
    model managers."""
    path, body, url_kwargs = _call(action, prompt, label)
    request = APIRequestFactory().post(path, body, format="json")
    request.organization = organization
    request.workspace = workspace
    force_authenticate(request, user=user)
    view = PromptLabelViewSet.as_view({"post": VIEW_METHODS[action]})
    clear_workspace_context()
    try:
        return view(request, **url_kwargs)
    finally:
        clear_workspace_context()


def _state(prompt, label):
    versions = PromptVersion.no_workspace_objects.filter(original_template=prompt)
    labelled = PromptVersion.labels.through.objects.filter(
        promptversion__original_template=prompt, promptlabel_id=label.id
    )
    return {
        "default": list(
            versions.filter(is_default=True).values_list("template_version", flat=True)
        ),
        "labelled": list(
            labelled.values_list("promptversion__template_version", flat=True)
        ),
    }


def _label_events(prompt):
    return PromptLabelEvent.objects.filter(version__original_template=prompt).count()


@pytest.mark.parametrize("action", ACTIONS)
def test_member_changes_a_prompt_of_their_workspace(scope, action):
    client = sign_in(scope.member, workspace=scope.workspaces["alpha"])

    response = _post(client, action, scope.prompts["alpha"], scope.label)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _state(scope.prompts["alpha"], scope.label) == CHANGED[action]


@pytest.mark.parametrize("target", ["beta", "default", "no_workspace"])
@pytest.mark.parametrize("action", ACTIONS)
def test_member_cannot_change_a_prompt_outside_their_workspace(scope, action, target):
    client = sign_in(scope.member, workspace=scope.workspaces["alpha"])
    prompt = scope.prompts[target]

    response = _post(client, action, prompt, scope.label)

    assert response.status_code == REFUSED[action], response.content
    assert _state(prompt, scope.label) == UNCHANGED
    assert _label_events(prompt) == 0


@pytest.mark.parametrize("action", ["remove", "assign"])
def test_member_cannot_use_a_label_of_another_workspace(scope, action):
    prompt = scope.prompts["alpha"]
    beta_label = PromptLabel.no_workspace_objects.create(
        name="beta label",
        type=LabelTypeChoices.CUSTOM.value,
        organization=scope.organization,
        workspace=scope.workspaces["beta"],
    )
    first = PromptVersion.no_workspace_objects.get(
        original_template=prompt, template_version="v1"
    )
    first.labels.add(beta_label)
    client = sign_in(scope.member, workspace=scope.workspaces["alpha"])

    response = _post(client, action, prompt, beta_label)

    assert response.status_code == REFUSED[action], response.content
    assert _state(prompt, beta_label) == UNCHANGED
    assert _label_events(prompt) == 0


@pytest.mark.parametrize("target", ["default", "alpha", "beta", "no_workspace"])
@pytest.mark.parametrize("action", ACTIONS)
def test_admin_without_a_workspace_changes_any_prompt_of_the_organization(
    scope, action, target
):
    client = sign_in(scope.admin, organization=scope.organization)
    prompt = scope.prompts[target]

    with patch(
        "accounts.authentication.APIKeyAuthentication._get_or_create_default_workspace",
        return_value=None,
    ):
        response = _post(client, action, prompt, scope.label)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert _state(prompt, scope.label) == CHANGED[action]


@pytest.mark.parametrize(
    "caller, selected, target",
    [
        ("member", "alpha", "beta"),
        ("member", "alpha", "no_workspace"),
        ("member", None, "alpha"),
        ("admin", "alpha", "beta"),
        ("admin", "default", "alpha"),
    ],
)
@pytest.mark.parametrize("action", ACTIONS)
def test_request_scope_refuses_a_prompt_outside_it(
    scope, action, caller, selected, target
):
    prompt = scope.prompts[target]

    response = _post_to_view(
        action,
        prompt,
        scope.label,
        user=getattr(scope, caller),
        organization=scope.organization,
        workspace=scope.workspaces[selected],
    )

    assert response.status_code == REFUSED[action], response.data
    assert _state(prompt, scope.label) == UNCHANGED
    assert _label_events(prompt) == 0


@pytest.mark.parametrize(
    "caller, selected, target",
    [
        ("member", "alpha", "alpha"),
        ("admin", "default", "default"),
        ("admin", "default", "no_workspace"),
        ("admin", None, "alpha"),
        ("admin", None, "no_workspace"),
    ],
)
@pytest.mark.parametrize("action", ACTIONS)
def test_request_scope_covers_its_own_prompts(scope, action, caller, selected, target):
    prompt = scope.prompts[target]

    response = _post_to_view(
        action,
        prompt,
        scope.label,
        user=getattr(scope, caller),
        organization=scope.organization,
        workspace=scope.workspaces[selected],
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert _state(prompt, scope.label) == CHANGED[action]


def test_set_default_by_name_picks_the_prompt_of_the_request_workspace(scope):
    alpha = _create_prompt(
        scope.organization, scope.workspaces["alpha"], scope.label, "shared name"
    )
    beta = _create_prompt(
        scope.organization, scope.workspaces["beta"], scope.label, "shared name"
    )

    response = _post_to_view(
        "set_default",
        alpha,
        scope.label,
        user=scope.member,
        organization=scope.organization,
        workspace=scope.workspaces["alpha"],
    )

    assert response.status_code == status.HTTP_200_OK, response.data
    assert response.data["result"]["template_id"] == str(alpha.id)
    assert _state(alpha, scope.label) == CHANGED["set_default"]
    assert _state(beta, scope.label) == UNCHANGED
