"""A marked request reaches only the allowlisted routes.

Authentication marks a request by a member below organization Admin who has
no seat in a workspace of the organization. That request reads only the routes
whose resolved URL name is in ``NO_WORKSPACE_ALLOWED_URL_NAMES`` and writes
only those in ``NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES``; every other one
answers 403 with the code ``no_workspace_access`` before its view runs, and
the allowed ones reach their views. Admins, Owners and seated members are
never marked, and code without a request, as in tasks, never authenticates.
All data here is synthetic.
"""

import base64
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pyotp
import pytest
from django.urls import (
    NoReverseMatch,
    ResolverMatch,
    URLPattern,
    URLResolver,
    get_resolver,
    reverse,
)
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from accounts.authentication import WORKSPACE_WRITE_DENIED, APIKeyAuthentication
from accounts.invite_tokens import invite_token_generator
from accounts.models import OrgApiKey
from accounts.models.auth_token import AuthToken
from accounts.models.organization import Organization
from accounts.models.organization_invite import InviteStatus
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.recovery_code import RecoveryCode
from accounts.models.totp_device import UserTOTPDevice
from accounts.models.user import User
from accounts.models.workspace import Workspace, WorkspaceMembership
from accounts.no_workspace_access import (
    NO_WORKSPACE_ACCESS_CODE,
    NO_WORKSPACE_ALLOWED_URL_NAMES,
    NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES,
)
from accounts.services.recovery_service import generate_recovery_codes
from accounts.services.totp_service import create_totp_device
from accounts.tests.test_e2e_resend_reactivate import (
    ACCEPT_BODY,
    _accept_url,
    _invite_token,
    _pending_invite,
)
from accounts.views.organization_selection import SwitchOrganizationView
from agent_playground.models.graph import Graph
from model_hub.models.ai_model import AIModel
from model_hub.models.choices import OwnerChoices
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate
from model_hub.models.run_prompt import PromptTemplate
from simulate.models.scenarios import Scenarios
from tfc.capabilities import service as capability_service
from tfc.capabilities import testing as capability_testing
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.licensing.types import DeploymentFlavor, DeploymentLocation
from tfc.middleware.workspace_context import (
    clear_workspace_context,
    no_workspace_access_bound,
    set_workspace_context,
)
from tfc.utils.base_viewset import NO_WORKSPACE_ACCESS
from tracer.models.project import Project

pytestmark = pytest.mark.django_db

preserve_capability_service = capability_testing.preserve_capability_service

PASSWORD = "testpassword123"

SEATLESS = [
    pytest.param(Level.MEMBER, OrganizationRoles.MEMBER, id="member"),
    pytest.param(Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY, id="viewer"),
    # The older stored organization row ("workspace_admin", 8), which reads
    # as Member: below organization Admin.
    pytest.param(Level.ADMIN, OrganizationRoles.WORKSPACE_ADMIN, id="sub_admin"),
]

#: The methods tried on a route whose view does not list its own.
EVERY_METHOD = ("get", "post", "put", "patch", "delete", "head", "options")

#: The methods that only read; a request with any other method writes.
READ_METHODS = ("get", "head", "options")


def _named_routes():
    """Every named route of the root URL resolver, simulate, tracer, sdk and
    the skills hub included, by view name (namespace included), with the
    resolver match Django attaches to a request for it."""
    routes = {}

    def walk(patterns, namespaces, app_names):
        for entry in patterns:
            if isinstance(entry, URLResolver):
                walk(
                    entry.url_patterns,
                    (namespaces + [entry.namespace]) if entry.namespace else namespaces,
                    (app_names + [entry.app_name]) if entry.app_name else app_names,
                )
            elif isinstance(entry, URLPattern) and entry.name:
                match = ResolverMatch(
                    entry.callback,
                    (),
                    {},
                    url_name=entry.name,
                    app_names=app_names,
                    namespaces=namespaces,
                )
                routes.setdefault(match.view_name, []).append(match)

    walk(get_resolver().url_patterns, [], [])
    return routes


ROUTES = _named_routes()


def _route_methods(match):
    """The HTTP methods the view of ``match`` answers, lowercase: a viewset's
    mapped actions, a view class's handlers, else every method."""
    callback = match.func
    actions = getattr(callback, "actions", None)
    if isinstance(actions, dict) and actions:
        return sorted(actions)
    view_class = getattr(callback, "cls", None) or getattr(callback, "view_class", None)
    if view_class is not None:
        methods = [
            method
            for method in getattr(view_class, "http_method_names", EVERY_METHOD)
            if hasattr(view_class, method)
        ]
        if methods:
            return methods
    return list(EVERY_METHOD)


def _route_path(view_name):
    """The path of a route that takes no arguments, else ``/``; the resolver
    match, not the path, names the route."""
    try:
        return reverse(view_name)
    except NoReverseMatch:
        return "/"


@pytest.fixture(autouse=True)
def _ungated(monkeypatch):
    # Licence gates are not what these tests check.
    monkeypatch.setattr("tfc.ee_gating.check_ee_feature", lambda *a, **k: None)


@pytest.fixture(autouse=True)
def _clean_context():
    clear_workspace_context()
    yield
    clear_workspace_context()


def _marker(label):
    return f"Synthetic {label} {uuid.uuid4().hex[:12]}"


def _org_user(organization, level, role, workspaces=()):
    """Synthetic organization user with seats in ``workspaces`` only."""
    user = User.objects.create_user(
        email=f"deny-{uuid.uuid4().hex[:8]}@futureagi.com",
        password=PASSWORD,
        name="Synthetic Deny User",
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


@pytest.fixture
def team(organization, user):
    """A second, non-default workspace of the organization."""
    workspace = Workspace.no_workspace_objects.create(
        name=f"Synthetic team {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    clear_workspace_context()
    return workspace


@pytest.fixture
def seatless(organization):
    return _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)


@pytest.fixture
def seeded(organization, user, workspace):
    """One row of each resource the refused routes read, in the
    organization's default workspace and with no workspace: tracer projects,
    datasets, prompt templates, eval templates and agent playground graphs.
    ``names`` and ``ids`` list what none of the refusals may show."""
    clear_workspace_context()
    rows = SimpleNamespace(names=[], ids=[], default=SimpleNamespace())
    for label, target in (("default", workspace), ("unassigned", None)):
        created = {
            "project": Project.no_workspace_objects.create(
                name=_marker(f"project {label}"),
                organization=organization,
                workspace=target,
                model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                trace_type="observe",
            ),
            "dataset": Dataset.no_workspace_objects.create(
                name=_marker(f"dataset {label}"),
                organization=organization,
                workspace=target,
                user=user,
            ),
            "template": PromptTemplate.no_workspace_objects.create(
                name=_marker(f"template {label}"),
                organization=organization,
                workspace=target,
                created_by=user,
            ),
            "eval_template": EvalTemplate.no_workspace_objects.create(
                name=f"synthetic-{label}-{uuid.uuid4().hex[:12]}",
                organization=organization,
                workspace=target,
                owner=OwnerChoices.USER.value,
            ),
            "graph": Graph.no_workspace_objects.create(
                name=_marker(f"graph {label}"),
                organization=organization,
                workspace=target,
                created_by=user,
            ),
        }
        for kind, row in created.items():
            rows.names.append(row.name)
            rows.ids.append(str(row.id))
            if label == "default":
                setattr(rows.default, kind, row)
    clear_workspace_context()
    return rows


def _authenticate(
    user, organization, match=None, path="/", workspace=None, method="get"
):
    """Run the real binding for a request, as authentication does. ``match``
    is the resolver match Django attaches before the view; without one the
    path is resolved."""
    clear_workspace_context()
    headers = {"HTTP_X_ORGANIZATION_ID": str(organization.id)}
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    http_request = APIRequestFactory().generic(method.upper(), path, **headers)
    if match is not None:
        http_request.resolver_match = match
    request = Request(http_request)
    APIKeyAuthentication()._set_workspace_context(request, user)
    return request


def _refusal_code(user, organization, match, path, method):
    """The code of the refusal authentication raises, or None."""
    try:
        _authenticate(user, organization, match, path=path, method=method)
    except PermissionDenied as refused:
        return refused.get_codes()
    return None


def _signed_in_client(user, organization, workspace=None):
    """Sign in through /accounts/token/ and send the organization, and the
    workspace when one is given."""
    clear_workspace_context()
    client = APIClient()
    login = client.post(
        "/accounts/token/",
        {"email": user.email, "password": PASSWORD},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK, login.data
    headers = {
        "HTTP_AUTHORIZATION": f"Bearer {login.data['access']}",
        "HTTP_X_ORGANIZATION_ID": str(organization.id),
    }
    if workspace is not None:
        headers["HTTP_X_WORKSPACE_ID"] = str(workspace.id)
    client.credentials(**headers)
    return client


def _call(client, method, path, data=None, **extra):
    """Call through the real authentication. The context it binds is cleared
    afterwards, as the request-end middleware does."""
    try:
        return getattr(client, method)(path, data or {}, format="json", **extra)
    finally:
        clear_workspace_context()


def _get(client, path, data=None, **extra):
    try:
        return client.get(path, data or {}, **extra)
    finally:
        clear_workspace_context()


def _refused(response, *markers):
    """Whether ``response`` is the ``no_workspace_access`` 403 and names none
    of ``markers``."""
    return (
        response.status_code == status.HTTP_403_FORBIDDEN
        and response.json().get("code") == NO_WORKSPACE_ACCESS_CODE
        and not any(str(marker) in response.content.decode() for marker in markers)
    )


def _result(response):
    body = response.json()
    return body.get("result", body)


# --- the deny check over every named route and method -----------------------


def test_the_resolver_walk_reaches_every_included_app():
    # One known route of each: simulate (namespaced), tracer, sdk, the skills
    # hub, model hub and the agent playground.
    for name in (
        "simulate:persona-list",
        "resolve-shared-link",
        "standalone-eval",
        "skills-list",
        "eval-template-usage",
        "graph-list",
    ):
        assert name in ROUTES, name


def test_every_allowlisted_name_names_exactly_one_route():
    for name in NO_WORKSPACE_ALLOWED_URL_NAMES:
        assert len(ROUTES.get(name, [])) == 1, name


def test_the_write_allowlist_is_part_of_the_allowlist():
    assert NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES <= NO_WORKSPACE_ALLOWED_URL_NAMES


@pytest.mark.parametrize("view_name", sorted(ROUTES))
def test_a_marked_request_reaches_only_allowlisted_routes(
    organization, seatless, view_name
):
    path = _route_path(view_name)

    for match in ROUTES[view_name]:
        for method in _route_methods(match):
            allowed = view_name in (
                NO_WORKSPACE_ALLOWED_URL_NAMES
                if method in READ_METHODS
                else NO_WORKSPACE_ALLOWED_WRITE_URL_NAMES
            )
            code = _refusal_code(seatless, organization, match, path, method)
            if allowed:
                # Reached: an allowlisted write skips the write check.
                assert code is None, method
            else:
                assert code == NO_WORKSPACE_ACCESS_CODE, method
                # Refused before the scope is bound: nothing marks the
                # context either.
                assert not no_workspace_access_bound(), method


def test_marked_writes_pass_only_by_exact_route_name(organization, seatless):
    """A write to a route that shares a path prefix with a write-allowlisted
    route, sits under a path the unmarked write check exempts, or is only
    read-allowlisted, is refused to a marked request."""
    for path in (
        "/accounts/organizations/create/",
        "/accounts/organizations/new/",
        "/accounts/organizations/update/",
        "/accounts/organizations/switch/extra/",
        "/accounts/onboarding/extra/",
        "/accounts/2fa/recovery-codes/",
        "/accounts/2fa/verify/recovery/",
        "/accounts/passkeys/",
        "/accounts/workspace/switch/",
        "/accounts/workspace/list/",
        "/accounts/user-info/",
    ):
        for method in ("post", "put", "patch", "delete"):
            code = _refusal_code(seatless, organization, None, path, method)
            assert code == NO_WORKSPACE_ACCESS_CODE, (method, path)


def test_an_allowlisted_read_binds_the_mark(organization, seatless):
    request = _authenticate(seatless, organization, path="/accounts/user-info/")

    assert request.no_workspace_access is True
    assert request.workspace is None
    assert no_workspace_access_bound()


def test_a_marked_request_to_a_path_with_no_route_is_refused(organization, seatless):
    for method in EVERY_METHOD:
        code = _refusal_code(seatless, organization, None, "/no-such-route/", method)
        assert code == NO_WORKSPACE_ACCESS_CODE, method


@pytest.mark.parametrize(
    "path",
    ["/tracer/project/", "/agent-playground/graphs/", "/simulate/scenarios/"],
)
def test_admin_owner_and_seated_members_are_never_marked(
    organization, user, team, path
):
    admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    seated = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (team,))

    for caller, workspace in ((admin, None), (user, None), (seated, team)):
        request = _authenticate(caller, organization, path=path, workspace=workspace)
        assert request.no_workspace_access is False, caller.email


# --- the wiring through real sign-in ----------------------------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_signed_in_seatless_caller_is_refused_and_shown_nothing(
    organization, seeded, level, role
):
    client = _signed_in_client(_org_user(organization, level, role), organization)
    default = seeded.default

    reads = (
        "/tracer/project/",
        "/tracer/project/list_project_ids/",
        f"/tracer/project/{default.project.id}/",
        "/model-hub/develops/get-datasets/",
        "/model-hub/develops/get-datasets-names/",
        f"/model-hub/develops/{default.dataset.id}/get-dataset-table/",
        "/model-hub/prompt-templates/",
        f"/model-hub/prompt-templates/{default.template.id}/",
        "/agent-playground/graphs/",
        f"/agent-playground/graphs/{default.graph.id}/",
        "/simulate/run-tests/",
    )
    for path in reads:
        response = _get(client, path)
        assert _refused(response, *seeded.names, *seeded.ids), (path, response.content)

    # The eval template list, names and charts read with POST.
    posts = (
        ("/model-hub/eval-templates/list/", {}),
        ("/model-hub/eval-templates/list-charts/", {"template_ids": []}),
        ("/model-hub/get-eval-template-names", {}),
    )
    for path, body in posts:
        response = _call(client, "post", path, body)
        assert _refused(response, *seeded.names, *seeded.ids), (path, response.content)


def test_the_owner_reads_the_seeded_rows(organization, user, seeded):
    """The positive control: the rows the refusals keep back are there."""
    client = _signed_in_client(user, organization)

    projects = _get(client, "/tracer/project/")
    datasets = _get(client, "/model-hub/develops/get-datasets/")

    assert projects.status_code == status.HTTP_200_OK, projects.content
    assert seeded.default.project.name in projects.content.decode()
    assert datasets.status_code == status.HTTP_200_OK, datasets.content
    assert seeded.default.dataset.name in datasets.content.decode()


def test_breaker_routes_are_refused_to_a_signed_in_seatless_caller(
    organization, seatless, seeded
):
    client = _signed_in_client(seatless, organization)
    graph = seeded.default.graph.id
    version, node, execution = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    template = seeded.default.eval_template.id

    paths = {
        # Agent playground graphs, nodes, executions and dataset rows.
        "graphs": "/agent-playground/graphs/",
        "graph": f"/agent-playground/graphs/{graph}/",
        "versions": f"/agent-playground/graphs/{graph}/versions/",
        "node": f"/agent-playground/graphs/{graph}/versions/{version}/nodes/{node}/",
        "executions": f"/agent-playground/graphs/{graph}/executions/",
        "execution": f"/agent-playground/graphs/{graph}/executions/{execution}/",
        "node_execution": f"/agent-playground/executions/{execution}/nodes/{node}/",
        "dataset_rows": f"/agent-playground/graphs/{graph}/dataset/",
        # Annotation tasks.
        "annotation_tasks": "/model-hub/annotation-tasks/",
        "annotation_task": f"/model-hub/annotation-tasks/{uuid.uuid4()}/",
        # Eval template usage.
        "eval_template_usage": f"/model-hub/eval-templates/{template}/usage/",
    }
    for name, path in paths.items():
        response = _get(client, path)
        assert _refused(response, *seeded.names, *seeded.ids), (name, response.content)


def test_a_seated_member_still_reaches_the_breaker_routes(organization, team):
    seated = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (team,))
    client = _signed_in_client(seated, organization, team)

    # Each view gives its own answer: the two lists, and the usage of a
    # template that does not exist.
    for path, expected in (
        ("/agent-playground/graphs/", status.HTTP_200_OK),
        ("/model-hub/annotation-tasks/", status.HTTP_200_OK),
        (
            f"/model-hub/eval-templates/{uuid.uuid4()}/usage/",
            status.HTTP_404_NOT_FOUND,
        ),
    ):
        response = _get(client, path)
        assert response.status_code == expected, (path, response.content)


def test_a_seatless_members_api_key_is_refused_data_routes(organization, seatless):
    key = OrgApiKey.objects.create(
        name="Synthetic seatless key",
        organization=organization,
        type="user",
        user=seatless,
    )
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    refused = _get(client, "/tracer/project/")
    written = _call(client, "post", "/model-hub/eval-templates/list/", {})
    listed = _get(client, "/accounts/workspace/list/")

    assert _refused(refused), refused.content
    assert _refused(written), written.content
    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert listed.json()["results"] == []


def test_a_seatless_members_key_over_basic_auth_is_refused(organization, seatless):
    key = OrgApiKey.objects.create(
        name="Synthetic seatless basic key",
        organization=organization,
        type="user",
        user=seatless,
    )
    pair = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode()

    response = _get(
        APIClient(), "/api/public/traces", HTTP_AUTHORIZATION=f"Basic {pair}"
    )

    assert _refused(response), response.content


def test_writes_off_the_allowlist_are_refused_at_the_mark(organization, seatless):
    client = _signed_in_client(seatless, organization)

    for method in ("post", "put", "patch", "delete"):
        response = _call(client, method, "/simulate/run-tests/create/", {})
        assert _refused(response), (method, response.content)


def test_a_marked_organization_create_is_refused_at_the_mark(organization, seatless):
    client = _signed_in_client(seatless, organization)
    organizations = Organization.objects.count()

    for path in ("/accounts/organizations/create/", "/accounts/organizations/new/"):
        response = _call(client, "post", path, {"name": _marker("organization")})
        assert _refused(response), (path, response.content)

    assert Organization.objects.count() == organizations


def test_a_seated_viewers_organization_writes_meet_the_write_check(organization, team):
    """Unmarked callers keep the existing write check: a Viewer seated in a
    workspace is refused organization writes there, as before."""
    viewer = _org_user(
        organization, Level.VIEWER, OrganizationRoles.MEMBER_VIEW_ONLY, (team,)
    )
    seat = WorkspaceMembership.no_workspace_objects.filter(user=viewer, workspace=team)
    seat.update(role=OrganizationRoles.WORKSPACE_VIEWER, level=Level.WORKSPACE_VIEWER)

    for path in (
        "/accounts/organizations/create/",
        "/accounts/organizations/new/",
        "/accounts/organizations/update/",
    ):
        with pytest.raises(PermissionDenied) as refused:
            _authenticate(
                viewer, organization, path=path, workspace=team, method="post"
            )
        assert str(refused.value.detail) == WORKSPACE_WRITE_DENIED, path


# --- the allowlisted routes answer as before --------------------------------


@pytest.mark.parametrize("level, role", SEATLESS)
def test_allowlisted_routes_answer_a_seatless_caller(organization, level, role):
    seatless = _org_user(organization, level, role)
    client = _signed_in_client(seatless, organization)

    workspaces = _get(client, "/accounts/workspace/list/")
    user_info = _get(client, "/accounts/user-info/")
    organizations = _get(client, "/accounts/organizations/")
    profile = _get(client, "/accounts/get-user-profile-details/")
    onboarding = _get(client, "/accounts/onboarding/")
    health = _get(client, "/health/")
    capabilities = _get(client, "/api/capabilities/")

    assert workspaces.status_code == status.HTTP_200_OK, workspaces.content
    assert workspaces.json()["results"] == []
    assert user_info.status_code == status.HTTP_200_OK, user_info.content
    assert user_info.json()["default_workspace_id"] is None
    assert organizations.status_code == status.HTTP_200_OK, organizations.content
    assert profile.status_code == status.HTTP_200_OK, profile.content
    assert profile.json()["email"] == seatless.email
    assert onboarding.status_code == status.HTTP_200_OK, onboarding.content
    assert health.status_code == status.HTTP_200_OK, health.content
    assert capabilities.status_code == status.HTTP_200_OK, capabilities.content
    assert set(capabilities.json()) == CAPABILITY_FLAG_KEYS


def test_the_own_profile_update_answers_a_seatless_caller(organization, seatless):
    client = _signed_in_client(seatless, organization)

    renamed = _call(
        client,
        "post",
        "/accounts/update-user-full-name/",
        {"name": "Synthetic Renamed"},
    )

    assert renamed.status_code == status.HTTP_200_OK, renamed.content
    assert User.objects.get(pk=seatless.pk).name == "Synthetic Renamed"


def test_invite_accept_reaches_its_view_for_a_seatless_caller(organization, seatless):
    client = _signed_in_client(seatless, organization)
    uidb64 = urlsafe_base64_encode(force_bytes(uuid.uuid4()))

    response = _get(client, f"/accounts/accept-invitation/{uidb64}/synthetic/")

    # The view's own answer for a link that names no account.
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_a_seatless_caller_manages_their_own_second_factor(
    organization, user, seatless
):
    # The Owner has ten unused recovery codes and the caller three.
    generate_recovery_codes(user)
    generate_recovery_codes(seatless, count=3)
    client = _signed_in_client(seatless, organization)
    client.raise_request_exception = False

    second_factor = _get(client, "/accounts/2fa/status/")
    remaining = _get(client, "/accounts/2fa/recovery-codes/")
    setup = _call(client, "post", "/accounts/2fa/totp/setup/")
    confirmed = _call(client, "post", "/accounts/2fa/totp/confirm/", {"code": "000000"})
    regenerated = _call(client, "post", "/accounts/2fa/recovery-codes/regenerate/")
    disabled = _call(client, "delete", "/accounts/2fa/totp/", {"code": "000000"})

    assert second_factor.status_code == status.HTTP_200_OK, second_factor.content
    assert second_factor.json()["two_factor_enabled"] is False
    # Only the caller's own count: three, not the Owner's ten or both.
    assert remaining.status_code == status.HTTP_200_OK, remaining.content
    assert remaining.json()["remaining"] == 3
    assert setup.status_code == status.HTTP_200_OK, setup.content
    assert setup.json()["secret"]
    # Each view gives its own answer for a code that does not match, or for
    # an account with no second factor yet: not the refusal.
    for response in (confirmed, regenerated, disabled):
        assert not _refused(response), response.content
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def _second_factor_rows(account):
    """The account's authenticator app rows and recovery code rows."""
    return (
        list(
            UserTOTPDevice.all_objects.filter(user=account).values_list(
                "id", "secret_encrypted", "confirmed", "last_used_at", "deleted"
            )
        ),
        sorted(
            RecoveryCode.all_objects.filter(user=account).values_list(
                "id", "code_hash", "is_used", "deleted"
            )
        ),
    )


def test_a_marked_callers_second_factor_calls_leave_another_account_untouched(
    organization, user, seatless
):
    # The Owner has a confirmed authenticator app and recovery codes.
    _device, _uri, owner_secret = create_totp_device(user)
    UserTOTPDevice.objects.filter(user=user).update(confirmed=True)
    owner_codes = generate_recovery_codes(user)
    owner_before = _second_factor_rows(user)
    client = _signed_in_client(seatless, organization)
    owner_code = pyotp.TOTP(owner_secret).now()

    second_factor = _get(client, "/accounts/2fa/status/")
    setup = _call(client, "post", "/accounts/2fa/totp/setup/")
    confirmed = _call(
        client, "post", "/accounts/2fa/totp/confirm/", {"code": owner_code}
    )
    regenerated = _call(
        client, "post", "/accounts/2fa/recovery-codes/regenerate/", {"code": owner_code}
    )
    disabled = _call(client, "delete", "/accounts/2fa/totp/", {"code": owner_codes[0]})

    # The caller reads and sets up only their own second factor.
    assert second_factor.status_code == status.HTTP_200_OK, second_factor.content
    assert second_factor.json()["two_factor_enabled"] is False
    assert second_factor.json()["recovery_codes_remaining"] is None
    assert setup.status_code == status.HTTP_200_OK, setup.content
    assert setup.json()["secret"] != owner_secret
    # The Owner's codes count for nothing on the caller's account.
    for response in (confirmed, regenerated, disabled):
        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert _second_factor_rows(user) == owner_before


#: The keys of the capabilities answer that carry deployment and feature flags,
#: and the keys of each feature.
CAPABILITY_FLAG_KEYS = {
    "deployment_flavor",
    "display_mode",
    "license_state",
    "features",
    "run_limits",
    "metrics_enabled",
    "coding_agent_attempts_enabled",
    # The kinds of "already running" sources this server can run.
    "experiment_run_sources",
    "voice_provider_import_enabled",
    "experiment_run_sources",
}
CAPABILITY_FEATURE_KEYS = {
    "display_name",
    "allowed",
    "reason_code",
    "requires_network",
    "oss_baseline",
}
# A service-state entry (kind "service") may also carry kind and, when off,
# the sentence a person reads (tfc/capabilities/contracts.py).
CAPABILITY_FEATURE_OPTIONAL_KEYS = {"kind", "reason"}


def test_capabilities_answer_a_marked_caller_with_flags_only(
    organization, workspace, team, preserve_capability_service
):
    # Staff accounts below organization Admin, which the admin view counts.
    seatless = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
    seated = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (team,))
    User.objects.filter(pk__in=[seatless.pk, seated.pk]).update(is_staff=True)
    marked_client = _signed_in_client(seatless, organization)
    unmarked_client = _signed_in_client(seated, organization, team)
    # A self-hosted deployment, where the capabilities answer adds the license
    # and instance details for an admin view.
    capability_service.configure(
        flavor=DeploymentFlavor.SELF_HOSTED_EE,
        location=DeploymentLocation.SELF_HOSTED,
    )

    marked = _get(marked_client, "/api/capabilities/")
    unmarked = _get(unmarked_client, "/api/capabilities/")

    assert marked.status_code == status.HTTP_200_OK, marked.content
    body = marked.json()
    assert set(body) == CAPABILITY_FLAG_KEYS
    for feature_id, feature in body["features"].items():
        assert (
            CAPABILITY_FEATURE_KEYS
            <= set(feature)
            <= CAPABILITY_FEATURE_KEYS | CAPABILITY_FEATURE_OPTIONAL_KEYS
        ), feature_id
    for value in (organization.id, workspace.id, team.id, team.name):
        assert str(value) not in marked.content.decode(), value
    # The positive control: the same deployment shows a seated staff member
    # the admin view.
    assert unmarked.status_code == status.HTTP_200_OK, unmarked.content
    assert {"license", "instance_id"} <= set(unmarked.json())
    # The marked caller's run-source report names no workspace; the seated
    # caller's names the workspace it sent and offers the sources this server
    # runs.
    assert body["experiment_run_sources"]["workspace_id"] is None
    seated_sources = unmarked.json()["experiment_run_sources"]
    assert seated_sources["workspace_id"] == str(team.id)
    from model_hub.services.voice_experiment_source import CALLS_NOT_PLACED

    for kind in ("prompt", "http", "traces"):
        assert seated_sources["sources"][kind] == {
            "available": True,
            "reason": None,
        }, kind
    assert seated_sources["sources"]["voice"] == {
        "available": False,
        "reason": CALLS_NOT_PLACED,
    }


def _account_rows():
    """How many organizations, workspaces, organization memberships and
    workspace memberships exist."""
    return (
        Organization.objects.count(),
        Workspace.no_workspace_objects.count(),
        OrganizationMembership.no_workspace_objects.count(),
        WorkspaceMembership.no_workspace_objects.count(),
    )


def test_onboarding_read_by_a_seatless_caller_creates_nothing(organization, seatless):
    client = _signed_in_client(seatless, organization)
    before = _account_rows()

    response = _get(client, "/accounts/onboarding/")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert set(_result(response)) == {"role", "goals", "completed"}
    assert _account_rows() == before


def test_onboarding_save_by_a_seatless_caller_writes_only_their_own_record(
    organization, user, seatless
):
    client = _signed_in_client(seatless, organization)
    owner_before = User.objects.values("role", "goals").get(pk=user.pk)
    before = _account_rows()

    response = _call(
        client,
        "post",
        "/accounts/onboarding/",
        {"role": "Data Scientist", "goals": ["Evaluations"]},
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    saved = User.objects.get(pk=seatless.pk)
    assert saved.role == "Data Scientist"
    assert saved.goals == ["Evaluations"]
    assert saved.config.get("onboarding_completed_at")
    assert User.objects.values("role", "goals").get(pk=user.pk) == owner_before
    assert _account_rows() == before


def _other_rows(caller):
    """Every other account's name, role, goals and settings, and every
    organization's names."""
    accounts = User.objects.exclude(pk=caller.pk).order_by("pk")
    organizations = Organization.objects.order_by("pk")
    return (
        list(accounts.values_list("pk", "name", "role", "goals", "config")),
        list(organizations.values_list("pk", "name", "display_name")),
    )


def test_own_account_writes_by_a_marked_caller_change_only_their_own_rows(
    organization, user, seatless
):
    client = _signed_in_client(seatless, organization)
    before = (_other_rows(seatless), _account_rows())

    writes = {
        "switch": _switch(client, organization),
        "select": _call(
            client,
            "post",
            "/accounts/organizations/",
            {"organization_id": str(organization.id)},
        ),
        "name": _call(
            client,
            "post",
            "/accounts/update-user-full-name/",
            {"name": "Synthetic Renamed"},
        ),
        "onboarding": _call(
            client,
            "post",
            "/accounts/onboarding/",
            {"role": "Data Scientist", "goals": ["Evaluations"]},
        ),
    }

    for name, response in writes.items():
        assert response.status_code == status.HTTP_200_OK, (name, response.content)
    assert (_other_rows(seatless), _account_rows()) == before
    saved = User.objects.get(pk=seatless.pk)
    assert saved.name == "Synthetic Renamed"
    assert saved.role == "Data Scientist"
    assert saved.config["currentOrganizationId"] == str(organization.id)


# --- invite accept by the invite's own account ------------------------------


def _invite_state(account, organization):
    """The account's activity, password and tokens, and each of its membership
    rows in the organization with its active and deleted flags."""
    return (
        User.objects.values_list("is_active", "password").get(pk=account.pk),
        AuthToken.objects.filter(user=account).count(),
        sorted(
            OrganizationMembership._base_manager.filter(
                user=account, organization=organization
            ).values_list("id", "is_active", "deleted")
        ),
        sorted(
            WorkspaceMembership._base_manager.filter(
                user=account, workspace__organization=organization
            ).values_list("id", "is_active", "deleted")
        ),
    )


def test_a_marked_caller_accepts_their_own_invite_and_is_seated(
    organization, user, workspace, seatless
):
    client = _signed_in_client(seatless, organization)
    # Made after sign-in, which itself accepts a pending invite.
    invite = _pending_invite(organization, user, workspace, seatless.email)
    url = _accept_url(seatless, _invite_token(User.objects.get(pk=seatless.pk)))
    password = User.objects.get(pk=seatless.pk).password

    response = _call(client, "post", url, ACCEPT_BODY)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["access"]
    # The account was already active: the link accepts the invite and leaves
    # its password as it was.
    assert User.objects.get(pk=seatless.pk).password == password
    invite.refresh_from_db()
    assert invite.status == InviteStatus.ACCEPTED
    assert invite.accepted_by_id == seatless.id
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=seatless, workspace=workspace, is_active=True
    ).exists()


@pytest.mark.parametrize("caller", ["seated", "marked", "signed_out"])
def test_an_expired_invite_activates_nothing_and_issues_no_tokens(
    organization, user, workspace, team, caller
):
    """An expired invite is refused with the invalid link answer for a seated
    signed-in caller, a marked one and a signed-out one alike: inactive
    memberships stay inactive, none is created and no tokens are issued."""
    if caller == "signed_out":
        # Invited and never active: both membership rows wait, turned off.
        account = User.objects.create_user(
            email=f"deny-{uuid.uuid4().hex[:8]}@futureagi.com",
            password=PASSWORD,
            name="Synthetic Invitee",
            is_active=False,
            organization=organization,
            invited_by=user,
        )
        membership = OrganizationMembership.no_workspace_objects.create(
            user=account,
            organization=organization,
            role=OrganizationRoles.MEMBER,
            level=Level.MEMBER,
            is_active=False,
        )
        WorkspaceMembership.no_workspace_objects.create(
            user=account,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=membership,
            is_active=False,
        )
        client = APIClient()
    else:
        # A turned-off seat in the default workspace; the seated caller also
        # has an active seat in ``team``.
        seats = (team, workspace) if caller == "seated" else (workspace,)
        account = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, seats)
        WorkspaceMembership.no_workspace_objects.filter(
            user=account, workspace=workspace
        ).update(is_active=False)
        client = _signed_in_client(
            account, organization, team if caller == "seated" else None
        )
    expired = timezone.now() - timedelta(days=30)
    _pending_invite(organization, user, workspace, account.email, created_at=expired)
    stored = User.objects.get(pk=account.pk)
    token = _invite_token(stored)
    # The link itself is valid: only the invite has expired.
    assert invite_token_generator.check_token(stored, token)
    before = (_invite_state(account, organization), _account_rows())

    response = _call(client, "post", _accept_url(account, token), ACCEPT_BODY)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    body = response.json()
    assert body["message"] == "Invitation link is invalid or has expired."
    assert "access" not in body
    assert "refresh" not in body
    assert (_invite_state(account, organization), _account_rows()) == before


# --- the organization switch --------------------------------------------------


def _switch(client, organization):
    return _call(
        client,
        "post",
        "/accounts/organizations/switch/",
        {"organization_id": str(organization.id)},
    )


def _workspace_selection(user):
    config = User.objects.get(pk=user.pk).config or {}
    return config.get("currentWorkspaceId"), config.get("orgWorkspaceMap")


@pytest.mark.parametrize("level, role", SEATLESS)
def test_a_seatless_switch_names_no_workspace_and_seats_nobody(
    organization, user, workspace, team, level, role
):
    # ``user`` (the Owner) brings the organization's default workspace, and
    # ``team`` is a second workspace the caller has no seat in either.
    seatless = _org_user(organization, level, role)
    client = _signed_in_client(seatless, organization)
    seats = WorkspaceMembership.no_workspace_objects.count()
    workspaces = Workspace.no_workspace_objects.count()
    selection = _workspace_selection(seatless)

    switched = _switch(client, organization)
    after = _get(client, "/tracer/project/")

    assert switched.status_code == status.HTTP_200_OK, switched.content
    result = _result(switched)
    assert "workspace" not in result
    assert result["workspace_role"] is None
    assert str(workspace.id) not in switched.content.decode()
    assert str(team.id) not in switched.content.decode()
    assert WorkspaceMembership.no_workspace_objects.count() == seats
    assert Workspace.no_workspace_objects.count() == workspaces
    assert _workspace_selection(seatless) == selection
    # The caller stays marked: the next data read is still refused.
    assert _refused(after), after.content


def test_a_seated_members_switch_lands_in_their_only_seat(
    organization, user, workspace, team
):
    """A member whose only seat is a non-default workspace switches into it,
    though their last-used workspace names the default one they cannot use."""
    seated = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER, (team,))
    seated.update_config(orgWorkspaceMap={str(organization.id): str(workspace.id)})
    client = _signed_in_client(seated, organization, team)
    seats = WorkspaceMembership.no_workspace_objects.count()
    workspaces = Workspace.no_workspace_objects.count()

    switched = _switch(client, organization)

    assert switched.status_code == status.HTTP_200_OK, switched.content
    result = _result(switched)
    assert result["workspace"]["id"] == str(team.id)
    assert result["workspace"]["is_default"] is False
    assert result["workspace_role"] is not None
    assert _workspace_selection(seated) == (
        str(team.id),
        {str(organization.id): str(team.id)},
    )
    assert WorkspaceMembership.no_workspace_objects.count() == seats
    assert Workspace.no_workspace_objects.count() == workspaces


def test_a_switch_picks_the_seat_created_first_then_the_lowest_id(
    organization, user, workspace
):
    """With the default workspace out of reach, the switch names the member's
    own seat in a fixed order: the workspace created first, then lowest id."""
    first, second = (
        Workspace.no_workspace_objects.create(
            name=f"Synthetic seat {label} {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        for label in ("first", "second")
    )
    clear_workspace_context()
    member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (first, second)
    )
    resolve_workspace = SwitchOrganizationView()._resolve_workspace_for_org
    now = timezone.now()
    Workspace.no_workspace_objects.filter(pk=first.pk).update(created_at=now)
    Workspace.no_workspace_objects.filter(pk=second.pk).update(
        created_at=now - timedelta(hours=1)
    )

    assert resolve_workspace(member, organization) == second

    Workspace.no_workspace_objects.filter(pk__in=[first.pk, second.pk]).update(
        created_at=now
    )
    lowest = min((first, second), key=lambda candidate: candidate.id)

    assert resolve_workspace(member, organization) == lowest


def test_a_switch_after_losing_the_last_used_seat_lands_in_the_remaining_one(
    organization, user, workspace
):
    """A member with seats in A (created first) and B, whose last-used
    workspace is B, is removed from B: the switch names A, never B, stores A
    as the selection and creates nothing."""
    first, second = (
        Workspace.no_workspace_objects.create(
            name=f"Synthetic seat {label} {uuid.uuid4().hex[:8]}",
            organization=organization,
            is_default=False,
            is_active=True,
            created_by=user,
        )
        for label in ("A", "B")
    )
    clear_workspace_context()
    now = timezone.now()
    Workspace.no_workspace_objects.filter(pk=first.pk).update(
        created_at=now - timedelta(hours=1)
    )
    Workspace.no_workspace_objects.filter(pk=second.pk).update(created_at=now)
    member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (first, second)
    )
    member.update_config(orgWorkspaceMap={str(organization.id): str(second.id)})
    client = _signed_in_client(member, organization, first)

    # The positive control: while the seat in B is there, the switch names B.
    seated = _switch(client, organization)
    assert seated.status_code == status.HTTP_200_OK, seated.content
    assert _result(seated)["workspace"]["id"] == str(second.id)

    # Removed from B as the workspace member removal does it.
    WorkspaceMembership.no_workspace_objects.get(
        user=member, workspace=second, is_active=True
    ).delete()
    before = _account_rows()

    switched = _switch(client, organization)

    assert switched.status_code == status.HTTP_200_OK, switched.content
    result = _result(switched)
    assert result["workspace"]["id"] == str(first.id)
    assert result["workspace_role"] is not None
    assert str(second.id) not in switched.content.decode()
    assert _workspace_selection(member) == (
        str(first.id),
        {str(organization.id): str(first.id)},
    )
    assert _account_rows() == before
    assert not WorkspaceMembership.no_workspace_objects.filter(
        user=member, workspace=second
    ).exists()


@pytest.mark.parametrize(
    "seat", ["inactive", "other_organization", "deleted_workspace"]
)
def test_a_switch_never_names_a_seat_the_member_cannot_use(
    organization, user, workspace, seat
):
    """A member whose only seat is inactive, in another organization, or in a
    deleted workspace, though their last-used workspace names it, switches
    into no workspace, and nothing is created."""
    home = organization
    if seat == "other_organization":
        home = Organization.objects.create(name=_marker("organization"))
    seated_in = Workspace.no_workspace_objects.create(
        name=f"Synthetic seat {uuid.uuid4().hex[:8]}",
        organization=home,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    clear_workspace_context()
    member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
    membership, _ = OrganizationMembership.no_workspace_objects.update_or_create(
        user=member,
        organization=home,
        defaults={
            "role": OrganizationRoles.MEMBER,
            "level": Level.MEMBER,
            "is_active": True,
        },
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=seated_in,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=seat != "inactive",
    )
    if seat == "deleted_workspace":
        seated_in.delete()
    member.update_config(orgWorkspaceMap={str(organization.id): str(seated_in.id)})
    client = _signed_in_client(member, organization)
    before = _account_rows()
    selection = _workspace_selection(member)

    switched = _switch(client, organization)

    assert switched.status_code == status.HTTP_200_OK, switched.content
    result = _result(switched)
    assert "workspace" not in result
    assert result["workspace_role"] is None
    assert str(seated_in.id) not in switched.content.decode()
    assert _account_rows() == before
    assert _workspace_selection(member) == selection
    # With no usable seat, the member reads nothing outside the allowlist.
    assert _refused(_get(client, "/tracer/project/"), seated_in.id)


@pytest.mark.parametrize("level, role", SEATLESS)
def test_a_seatless_switch_into_an_organization_with_no_workspace_creates_nothing(
    level, role
):
    empty = Organization.objects.create(name=_marker("organization"))
    seatless = _org_user(empty, level, role)
    client = _signed_in_client(seatless, empty)
    seats = WorkspaceMembership.no_workspace_objects.count()

    switched = _switch(client, empty)
    after = _get(client, "/tracer/project/")

    assert switched.status_code == status.HTTP_200_OK, switched.content
    assert "workspace" not in _result(switched)
    assert not Workspace.no_workspace_objects.filter(organization=empty).exists()
    assert WorkspaceMembership.no_workspace_objects.count() == seats
    assert _refused(after), after.content


def test_an_admin_switch_into_an_organization_with_no_workspace_bootstraps_it():
    empty = Organization.objects.create(name=_marker("organization"))
    admin = _org_user(empty, Level.ADMIN, OrganizationRoles.ADMIN)

    workspace = SwitchOrganizationView()._resolve_workspace_for_org(admin, empty)

    assert workspace is not None
    assert workspace.organization_id == empty.id
    assert workspace.is_default
    assert WorkspaceMembership.no_workspace_objects.filter(
        user=admin, workspace=workspace, is_active=True
    ).exists()


def test_an_admin_switch_names_the_default_workspace(organization, user, workspace):
    admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
    client = _signed_in_client(admin, organization)

    switched = _switch(client, organization)

    assert switched.status_code == status.HTTP_200_OK, switched.content
    assert _result(switched)["workspace"]["id"] == str(workspace.id)


# --- Admin, Owner and seated members are unchanged --------------------------


SAMPLE_ROUTES = (
    "/tracer/project/",
    "/model-hub/develops/get-datasets/",
    "/simulate/scenarios/",
)


@pytest.mark.parametrize("caller", ["admin", "owner", "seated"])
def test_admin_owner_and_seated_members_read_as_before(
    organization, user, team, caller
):
    if caller == "admin":
        admin = _org_user(organization, Level.ADMIN, OrganizationRoles.ADMIN)
        client = _signed_in_client(admin, organization)
    elif caller == "owner":
        client = _signed_in_client(user, organization)
    else:
        seated = _org_user(
            organization, Level.MEMBER, OrganizationRoles.MEMBER, (team,)
        )
        client = _signed_in_client(seated, organization, team)

    for path in SAMPLE_ROUTES:
        response = _get(client, path)
        assert response.status_code == status.HTTP_200_OK, (path, response.content)


# --- code without a request -------------------------------------------------


def test_a_task_binding_reads_as_before(organization, team):
    """A Temporal activity binds the organization and no workspace
    (tracer/utils/eval.py); no authentication runs, so nothing is marked or
    refused, and the managers read every workspace of the organization."""
    scenario = Scenarios.no_workspace_objects.create(
        name=f"Synthetic task scenario {uuid.uuid4().hex[:8]}",
        source="synthetic",
        organization=organization,
        workspace=team,
    )
    clear_workspace_context()

    set_workspace_context(workspace=None, organization=organization)

    assert not no_workspace_access_bound()
    assert Scenarios.objects.filter(id=scenario.id).exists()


def test_a_seat_in_a_deleted_workspace_reads_as_no_seat(organization, user):
    """A member whose only seat is in a deleted workspace has no workspace:
    data routes answer 403 with no_workspace_access."""
    seated_in = Workspace.no_workspace_objects.create(
        name=f"Synthetic seat {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    clear_workspace_context()
    member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
    membership = OrganizationMembership.no_workspace_objects.get(
        user=member, organization=organization
    )
    WorkspaceMembership.no_workspace_objects.create(
        user=member,
        workspace=seated_in,
        role=OrganizationRoles.WORKSPACE_MEMBER,
        level=Level.WORKSPACE_MEMBER,
        organization_membership=membership,
        is_active=True,
    )
    seated_in.delete()
    client = _signed_in_client(member, organization)

    for path in ("/tracer/project/", "/model-hub/prompt-templates/"):
        assert _refused(_get(client, path), seated_in.id), path


def _seat_in_a_workspace_to_delete(organization, user):
    """A member whose only seat is in a new workspace, and that workspace."""
    seated_in = Workspace.no_workspace_objects.create(
        name=f"Synthetic seat {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    clear_workspace_context()
    member = _org_user(
        organization, Level.MEMBER, OrganizationRoles.MEMBER, (seated_in,)
    )
    return member, seated_in


def _key_bound_to(workspace, member):
    return OrgApiKey.objects.create(
        name="Synthetic workspace key",
        organization=workspace.organization,
        workspace=workspace,
        type="user",
        user=member,
    )


def _selection_unavailable(response, *markers):
    """Whether ``response`` is the 403 for a workspace that is no longer
    available (``tenant_selection_unavailable``) and names none of
    ``markers``."""
    return (
        response.status_code == status.HTTP_403_FORBIDDEN
        and response.json().get("code") == "tenant_selection_unavailable"
        and not any(str(marker) in response.content.decode() for marker in markers)
    )


def test_a_key_bound_to_a_deleted_workspace_reads_as_no_seat(organization, user):
    """A member's API key bound to a workspace deleted afterwards no longer
    reads it: a key acts only in its own workspace, so with that workspace
    gone every route answers 403 as an unavailable workspace and shows
    nothing of it."""
    member, seated_in = _seat_in_a_workspace_to_delete(organization, user)
    key = _key_bound_to(seated_in, member)
    seated_in.delete()
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    for path in ("/tracer/project/", "/model-hub/prompt-templates/"):
        assert _selection_unavailable(_get(client, path), seated_in.id), path


def test_a_key_bound_to_a_deleted_workspace_over_basic_auth_reads_as_no_seat(
    organization, user
):
    """The same key sent over Basic auth does not read the deleted workspace
    either."""
    member, seated_in = _seat_in_a_workspace_to_delete(organization, user)
    key = _key_bound_to(seated_in, member)
    seated_in.delete()
    pair = base64.b64encode(f"{key.api_key}:{key.secret_key}".encode()).decode()

    response = _get(
        APIClient(), "/api/public/traces", HTTP_AUTHORIZATION=f"Basic {pair}"
    )

    assert _selection_unavailable(response, seated_in.id), response.content


def test_a_key_bound_to_a_live_workspace_still_binds_it(organization, user):
    """A member's key bound to a live workspace where they have a seat reads
    there."""
    member, seated_in = _seat_in_a_workspace_to_delete(organization, user)
    key = _key_bound_to(seated_in, member)
    client = APIClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)

    response = _get(client, "/tracer/project/")

    assert response.status_code == status.HTTP_200_OK, response.content


def test_an_organization_bound_sign_in_reads_a_deleted_seat_as_no_seat(
    organization, user
):
    """An organization-bound sign-in whose only seat is in a deleted
    workspace resolves no workspace: a data route answers no_workspace_access
    and an allowlisted read binds the mark."""
    member, seated_in = _seat_in_a_workspace_to_delete(organization, user)
    seated_in.delete()
    clear_workspace_context()

    try:
        data = Request(APIRequestFactory().get("/tracer/project/"))
        data.auth_scope = SimpleNamespace(org_id=organization.id)
        with pytest.raises(PermissionDenied) as refused:
            APIKeyAuthentication()._set_workspace_context(data, member)
        assert refused.value.get_codes() == NO_WORKSPACE_ACCESS_CODE

        listed = Request(APIRequestFactory().get("/accounts/workspace/list/"))
        listed.auth_scope = SimpleNamespace(org_id=organization.id)
        APIKeyAuthentication()._set_workspace_context(listed, member)
        assert listed.organization == organization
        assert listed.workspace is None
        assert getattr(listed, NO_WORKSPACE_ACCESS, False) is True
    finally:
        clear_workspace_context()


def test_a_deleted_seat_is_not_counted_when_another_workspace_is_requested(
    organization, user, team
):
    """A member whose only seat is in a deleted workspace is a member with no
    seat: asking for a live workspace they have no seat in is refused, and
    without a selection the allowlisted reads answer and data routes answer
    no_workspace_access."""
    member, seated_in = _seat_in_a_workspace_to_delete(organization, user)
    seated_in.delete()

    selecting = _signed_in_client(member, organization, team)
    for path in ("/accounts/workspace/list/", "/tracer/project/"):
        asked = _get(selecting, path)
        assert asked.status_code == status.HTTP_403_FORBIDDEN, asked.content
        assert "Access denied to this workspace" in asked.content.decode()

    client = _signed_in_client(member, organization)
    listed = _get(client, "/accounts/workspace/list/")
    refused = _get(client, "/tracer/project/")

    assert listed.status_code == status.HTTP_200_OK, listed.content
    assert listed.json()["results"] == []
    assert _refused(refused, team.id), refused.content


# Seat ids ordered so that, unfiltered, the first seat by primary key is the
# one in the deleted workspace.
_DELETED_SEAT_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")
_LIVE_SEAT_ID = uuid.UUID("ffffffff-ffff-4fff-bfff-fffffffffffe")


def _seats_in_a_deleted_and_a_live_workspace(organization, user, team):
    """A member seated in ``team`` and in a workspace deleted afterwards,
    and that deleted workspace."""
    seated_in = Workspace.no_workspace_objects.create(
        name=f"Synthetic seat {uuid.uuid4().hex[:8]}",
        organization=organization,
        is_default=False,
        is_active=True,
        created_by=user,
    )
    clear_workspace_context()
    member = _org_user(organization, Level.MEMBER, OrganizationRoles.MEMBER)
    membership = OrganizationMembership.no_workspace_objects.get(
        user=member, organization=organization
    )
    for seat_id, workspace in ((_DELETED_SEAT_ID, seated_in), (_LIVE_SEAT_ID, team)):
        WorkspaceMembership.no_workspace_objects.create(
            id=seat_id,
            user=member,
            workspace=workspace,
            role=OrganizationRoles.WORKSPACE_MEMBER,
            level=Level.WORKSPACE_MEMBER,
            organization_membership=membership,
            is_active=True,
        )
    seated_in.delete()
    clear_workspace_context()
    return member, seated_in


def _organization_bound_request(organization, **headers):
    request = Request(APIRequestFactory().get("/tracer/project/", **headers))
    request.auth_scope = SimpleNamespace(org_id=organization.id)
    return request


def test_an_organization_bound_sign_in_reads_in_the_live_seat(organization, user, team):
    """An organization-bound sign-in seated in a deleted workspace and in a
    live one reads in the live one."""
    member, _ = _seats_in_a_deleted_and_a_live_workspace(organization, user, team)
    request = _organization_bound_request(organization)

    try:
        APIKeyAuthentication()._set_workspace_context(request, member)

        assert request.workspace == team
        assert getattr(request, NO_WORKSPACE_ACCESS, False) is False
    finally:
        clear_workspace_context()


def test_an_organization_bound_request_for_a_deleted_workspace_is_refused(
    organization, user, team
):
    """An organization-bound sign-in that asks for its deleted workspace by
    X-Workspace-Id is refused as a selection outside the session."""
    member, seated_in = _seats_in_a_deleted_and_a_live_workspace(
        organization, user, team
    )
    request = _organization_bound_request(
        organization, HTTP_X_WORKSPACE_ID=str(seated_in.id)
    )

    try:
        with pytest.raises(PermissionDenied) as refused:
            APIKeyAuthentication()._set_workspace_context(request, member)
        assert refused.value.get_codes() == "saml_scope_conflict"
    finally:
        clear_workspace_context()


def test_a_request_for_a_deleted_workspace_reads_in_the_live_seat(
    organization, user, team
):
    """A sign-in seated in a deleted workspace and in a live one: asking for
    the deleted one by X-Workspace-Id is refused as an unavailable selection,
    and without a selection it reads in the live one."""
    member, seated_in = _seats_in_a_deleted_and_a_live_workspace(
        organization, user, team
    )

    try:
        with pytest.raises(PermissionDenied) as refused:
            _authenticate(
                member, organization, path="/tracer/project/", workspace=seated_in
            )
        assert refused.value.get_codes() == "tenant_selection_unavailable"

        request = _authenticate(member, organization, path="/tracer/project/")

        assert request.workspace == team
        assert getattr(request, NO_WORKSPACE_ACCESS, False) is False
    finally:
        clear_workspace_context()
