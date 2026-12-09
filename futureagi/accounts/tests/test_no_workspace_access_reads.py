"""Reads by an organization member who has no workspace seat.

Authentication resolves no workspace for a member below organization Admin
with no seat in the organization and marks the request with
``no_workspace_access``. Such a request is refused with that code on every
route off the allowlist in accounts.no_workspace_access, and the workspace
list answers with an empty list. A marked request on an allowlisted route
still reads no workspace rows, through the shared viewset mixin or through the
request-bound workspace filters. Organization Admins and Owners with no
workspace keep reading every workspace, and reads without a request (tasks)
are unchanged.
"""

import importlib
import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory, force_authenticate

from accounts.authentication import APIKeyAuthentication
from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from model_hub.models.prompt_base_template import PromptBaseTemplate
from model_hub.models.prompt_folders import PromptFolder
from model_hub.models.run_prompt import PromptTemplate
from model_hub.utils.workspace_scope import request_workspace_filter, workspace_filter
from model_hub.views.prompt_base_template import PromptBaseTemplateViewSet
from model_hub.views.prompt_folder import PromptFolderViewSet
from model_hub.views.prompt_template import (
    PromptExecutionViewSet,
    PromptTemplateViewSet,
)
from simulate.models import Persona
from simulate.views.persona import PersonaViewSet, accessible_persona_queryset
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.middleware.workspace_context import clear_workspace_context

pytestmark = pytest.mark.django_db

# The request attribute authentication sets (tfc.utils.base_viewset).
NO_WORKSPACE_ACCESS = "no_workspace_access"
PASSWORD = "testpassword123"
PRIVATE_FILTER = "_request_workspace_filter"

SEATLESS = [
    pytest.param(Level.MEMBER, OrganizationRoles.MEMBER, id="member"),
    pytest.param(Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY, id="viewer"),
    # The older stored organization row ("workspace_admin", 8), which reads
    # as Member: below organization Admin.
    pytest.param(Level.ADMIN, OrganizationRoles.WORKSPACE_ADMIN, id="sub_admin"),
]

# Each request-bound workspace filter that answers a request with no
# workspace: (module, function or "Class.method").
REQUEST_FILTERS = {
    "workspace_scope": ("model_hub.utils.workspace_scope", "request_workspace_filter"),
    "run_test_scoping": ("simulate.views.scoping", "run_test_workspace_filter"),
    "dataset_optimization": ("model_hub.views.dataset_optimization", PRIVATE_FILTER),
    "add_rows.existing_dataset": (
        "model_hub.views.datasets.add_rows.existing_dataset",
        PRIVATE_FILTER,
    ),
    "add_rows.huggingface": (
        "model_hub.views.datasets.add_rows.huggingface",
        PRIVATE_FILTER,
    ),
    "add_rows.synthetic": (
        "model_hub.views.datasets.add_rows.synthetic",
        PRIVATE_FILTER,
    ),
    "create.dataset_from_experiment": (
        "model_hub.views.datasets.create.dataset_from_experiment",
        PRIVATE_FILTER,
    ),
    "create.file_upload": (
        "model_hub.views.datasets.create.file_upload",
        PRIVATE_FILTER,
    ),
    "create.synthetic": ("model_hub.views.datasets.create.synthetic", PRIVATE_FILTER),
    "develop_dataset": ("model_hub.views.develop_dataset", PRIVATE_FILTER),
    "dynamic_columns": ("model_hub.views.dynamic_columns", PRIVATE_FILTER),
    "eval_runner": ("model_hub.views.eval_runner", PRIVATE_FILTER),
    "experiments": ("model_hub.views.experiments", PRIVATE_FILTER),
    "run_prompt": ("model_hub.views.run_prompt", PRIVATE_FILTER),
    "separate_evals": ("model_hub.views.separate_evals", PRIVATE_FILTER),
    "develop_annotations": (
        "model_hub.views.develop_annotations",
        "AnnotationsViewSet._workspace_filter",
    ),
    "prompt_base_template": (
        "model_hub.views.prompt_base_template",
        "PromptBaseTemplateViewSet._workspace_filter",
    ),
}


def _org_user(organization, level, role, workspaces=()):
    """Synthetic organization user with seats in ``workspaces`` only."""
    user = User.objects.create_user(
        email=f"no-seat-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Synthetic Seat User",
        organization=organization,
        organization_role=role,
    )
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=user,
        organization=organization,
        defaults={"role": role, "level": level, "is_active": True},
    )
    for workspace in workspaces:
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


def _workspace(organization, creator, label):
    return Workspace.objects.create(
        name=f"Synthetic {label} {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=creator,
    )


@pytest.fixture
def scope(organization, user, workspace):
    """Two workspaces of one organization with a prompt template, a prompt
    folder and a persona in each, prompt templates in the default workspace
    and with no workspace, and an organization Admin and Owner."""
    workspace_a = _workspace(organization, user, "A")
    workspace_b = _workspace(organization, user, "B")
    rows = SimpleNamespace(
        org=organization,
        default=workspace,
        owner=user,
        admin=_org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN),
    )
    for label, target in (("a", workspace_a), ("b", workspace_b)):
        template = PromptTemplate.no_workspace_objects.create(
            name=f"Synthetic template {label} {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=target,
            created_by=user,
        )
        folder = PromptFolder.no_workspace_objects.create(
            name=f"Synthetic folder {label} {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=target,
            created_by=user,
        )
        persona = Persona.no_workspace_objects.create(
            persona_type=Persona.PersonaType.WORKSPACE,
            organization=organization,
            workspace=target,
            name=f"Synthetic persona {label}",
            description="Synthetic persona for workspace reads",
        )
        base_template = PromptBaseTemplate.no_workspace_objects.create(
            name=f"Synthetic base template {label} {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=target,
            created_by=user,
        )
        setattr(rows, f"template_{label}", str(template.id))
        setattr(rows, f"folder_{label}", str(folder.id))
        setattr(rows, f"persona_{label}", str(persona.id))
        setattr(rows, f"base_template_{label}", str(base_template.id))
    # Prompt templates in the default workspace and with no workspace: a read
    # that falls back to the default workspace would show them.
    for label, target in (("default", workspace), ("unassigned", None)):
        clear_workspace_context()
        template = PromptTemplate.no_workspace_objects.create(
            name=f"Synthetic template {label} {uuid.uuid4().hex[:8]}",
            organization=organization,
            workspace=target,
            created_by=user,
        )
        setattr(rows, f"template_{label}", str(template.id))
    clear_workspace_context()
    yield rows
    clear_workspace_context()


def _signed_in_request(user, organization, query=None):
    """A GET as authentication leaves it: organization header, no workspace.

    It goes to the workspace list, a route a member with no seat still
    reaches, so a marked request gets through and the layers below it are
    what the test reads."""
    path = "/accounts/workspace/list/"
    clear_workspace_context()
    request = Request(
        APIRequestFactory().get(
            path, query or {}, HTTP_X_ORGANIZATION_ID=str(organization.id)
        )
    )
    APIKeyAuthentication()._set_workspace_context(request, user)
    request.user = user
    return request


def _no_workspace_request(user, organization):
    """A request that resolved the organization and no workspace, unmarked."""
    clear_workspace_context()
    return SimpleNamespace(user=user, organization=organization, workspace=None)


def _signed_in_client(user, organization):
    """Sign in through /accounts/token/ and send the organization only."""
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {login.data['access']}",
        HTTP_X_ORGANIZATION_ID=str(organization.id),
    )
    return client


def _view_get(view, path, user, organization):
    """GET ``view`` with the organization and no workspace on the request."""
    clear_workspace_context()
    request = APIRequestFactory().get(path)
    request.organization = organization
    request.workspace = None
    force_authenticate(request, user=user)
    try:
        return view(request)
    finally:
        clear_workspace_context()


def _templates(user, organization):
    response = _view_get(
        PromptTemplateViewSet.as_view({"get": "list"}),
        "/model-hub/prompt-templates/",
        user,
        organization,
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return {str(row["id"]) for row in response.data["results"]}


def _folders(user, organization):
    response = _view_get(
        PromptFolderViewSet.as_view({"get": "list"}),
        "/model-hub/prompt-folders/",
        user,
        organization,
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return {str(row["id"]) for row in response.data["result"]}


def _workspace_personas(user, organization):
    response = _view_get(
        PersonaViewSet.as_view({"get": "workspace_personas"}),
        "/simulate/api/personas/workspace/",
        user,
        organization,
    )
    assert response.status_code == status.HTTP_200_OK, response.data
    return {str(row["id"]) for row in response.data["result"]}


def _base_templates(request):
    view = PromptBaseTemplateViewSet()
    view.request = request
    view.format_kwarg = None
    view.kwargs = {}
    return _ids(view.get_queryset())


def _workspace_q(target, request):
    """The filter ``target`` builds for ``request`` on a ``workspace`` field."""
    module_name, attribute = target
    module = importlib.import_module(module_name)
    class_name, _, name = attribute.rpartition(".")
    if class_name:
        method = getattr(getattr(module, class_name), name)
        return method(SimpleNamespace(request=request), "workspace")
    function = getattr(module, name)
    if name == "run_test_workspace_filter":
        return function(request)
    return function(request, field_name="workspace")


def _ids(queryset):
    return {str(row_id) for row_id in queryset.values_list("id", flat=True)}


def _template_ids(q, organization):
    queryset = PromptTemplate.no_workspace_objects.filter(q, organization=organization)
    return _ids(queryset)


@pytest.mark.parametrize("level, role", SEATLESS)
def test_sign_in_without_a_seat_marks_the_request(scope, level, role):
    seatless = _org_user(scope.org, level, role)

    request = _signed_in_request(seatless, scope.org)

    assert request.organization == scope.org
    assert request.workspace is None
    assert getattr(request, NO_WORKSPACE_ACCESS, False) is True


def test_sign_in_with_a_seat_in_the_default_workspace_reads_there(scope):
    member = _org_user(
        scope.org, Level.MEMBER, OrganizationRoles.MEMBER, (scope.default,)
    )

    request = _signed_in_request(member, scope.org)

    assert request.workspace == scope.default
    assert getattr(request, NO_WORKSPACE_ACCESS, False) is False


def test_admin_without_any_workspace_is_not_marked():
    organization = Organization.objects.create(name="Synthetic no workspace org")
    admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    clear_workspace_context()
    request = Request(APIRequestFactory().get("/model-hub/prompt-templates/"))
    # An organization-bound sign-in resolves no default workspace on its own.
    request.auth_scope = SimpleNamespace(org_id=organization.id)

    APIKeyAuthentication()._set_workspace_context(request, admin)

    assert request.organization == organization
    assert request.workspace is None
    assert getattr(request, NO_WORKSPACE_ACCESS, False) is False
    clear_workspace_context()


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_is_refused_templates_and_folders(scope, level, role):
    client = _signed_in_client(_org_user(scope.org, level, role), scope.org)

    for path in ("/model-hub/prompt-templates/", "/model-hub/prompt-folders/"):
        response = client.get(path)
        clear_workspace_context()
        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert response.json()["code"] == "no_workspace_access", path


@pytest.mark.parametrize("level, role", SEATLESS)
def test_signed_in_seatless_caller_gets_an_empty_workspace_list(scope, level, role):
    client = _signed_in_client(_org_user(scope.org, level, role), scope.org)

    response = client.get("/accounts/workspace/list/")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["results"] == []


@pytest.mark.parametrize("level, role", SEATLESS)
def test_viewset_reads_nothing_without_a_workspace_below_admin(scope, level, role):
    seatless = _org_user(scope.org, level, role)

    assert _templates(seatless, scope.org) == set()
    assert _folders(seatless, scope.org) == set()


@pytest.mark.parametrize("reader", ["admin", "owner"])
def test_admin_and_owner_without_a_workspace_read_every_workspace(scope, reader):
    user = getattr(scope, reader)

    assert {scope.template_a, scope.template_b} <= _templates(user, scope.org)
    assert {scope.folder_a, scope.folder_b} <= _folders(user, scope.org)


@pytest.mark.parametrize(
    "target", list(REQUEST_FILTERS.values()), ids=list(REQUEST_FILTERS)
)
def test_request_bound_filters_read_nothing_for_a_seatless_caller(scope, target):
    for level, role in (
        (Level.MEMBER, OrganizationRoles.MEMBER),
        (Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY),
        (Level.ADMIN, OrganizationRoles.WORKSPACE_ADMIN),
    ):
        seatless = _org_user(scope.org, level, role)
        marked = _signed_in_request(seatless, scope.org)
        assert _template_ids(_workspace_q(target, marked), scope.org) == set()
        unmarked = _no_workspace_request(seatless, scope.org)
        assert _template_ids(_workspace_q(target, unmarked), scope.org) == set()

    expected = {scope.template_a, scope.template_b}
    for reader in (scope.admin, scope.owner):
        request = _no_workspace_request(reader, scope.org)
        assert expected <= _template_ids(_workspace_q(target, request), scope.org)
    clear_workspace_context()


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_lists_no_prompts_with_send_all(scope, level, role):
    seatless = _org_user(scope.org, level, role)
    view = PromptExecutionViewSet()
    view.request = _signed_in_request(seatless, scope.org, {"send_all": "true"})
    view.format_kwarg = None
    view.kwargs = {}

    assert list(view.get_queryset()) == []
    clear_workspace_context()


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_reads_no_personas(scope, level, role):
    seatless = _org_user(scope.org, level, role)

    marked = accessible_persona_queryset(_signed_in_request(seatless, scope.org))
    unmarked = accessible_persona_queryset(_no_workspace_request(seatless, scope.org))

    assert list(marked) == []
    assert list(unmarked) == []
    assert _workspace_personas(seatless, scope.org) == set()


@pytest.mark.parametrize("level, role", SEATLESS)
def test_seatless_caller_reads_no_base_templates(scope, level, role):
    seatless = _org_user(scope.org, level, role)

    assert _base_templates(_signed_in_request(seatless, scope.org)) == set()
    assert _base_templates(_no_workspace_request(seatless, scope.org)) == set()
    clear_workspace_context()


@pytest.mark.parametrize("reader", ["admin", "owner"])
def test_admin_and_owner_without_a_workspace_read_personas_and_base_templates(
    scope, reader
):
    user = getattr(scope, reader)
    personas = {scope.persona_a, scope.persona_b}
    base_templates = {scope.base_template_a, scope.base_template_b}

    request = _no_workspace_request(user, scope.org)
    assert personas <= _ids(accessible_persona_queryset(request))
    assert personas <= _workspace_personas(user, scope.org)
    assert base_templates <= _base_templates(_no_workspace_request(user, scope.org))
    clear_workspace_context()


def test_reads_without_a_request_are_unchanged(scope):
    clear_workspace_context()
    expected = {scope.template_a, scope.template_b}

    direct = _template_ids(workspace_filter(None), scope.org)
    no_request = _template_ids(request_workspace_filter(), scope.org)
    managed = _ids(PromptTemplate.objects.filter(organization=scope.org))

    assert expected <= direct
    assert expected <= no_request
    assert expected <= managed
