"""Support sessions can read an environment's scenario tags but not change them."""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.test import APIRequestFactory

from accounts.authentication import bearer_is_support_session
from accounts.key_scopes import SCOPE_FULL
from accounts.models.user import OrgApiKey
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from simulate.models import HostedHarnessJob, HostedHarnessScenario
from simulate.models.evidence_import import HarnessScenarioLabel
from simulate.models.harness_scenario_tags import HarnessScenarioTags
from simulate.services.harness_scenario_tags import tags_by_key
from simulate.views.harness_scenario_tags import HarnessScenarioTagViewSet
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

KEYS = ["one", "two"]

# Each change with the tags the scenarios carry once it is saved.
CHANGES = {
    "add": (
        "post",
        "change/",
        {"scenario_keys": KEYS, "add": ["regression"]},
        {"one": ["billing", "regression"], "two": ["imported", "regression"]},
    ),
    "remove": (
        "post",
        "change/",
        {"scenario_keys": KEYS, "remove": ["billing", "imported"]},
        {},
    ),
    "replace": (
        "put",
        "scenarios/two/",
        {"tags": ["refunds"]},
        {"one": ["billing"], "two": ["refunds"]},
    ),
    "clear": (
        "put",
        "scenarios/one/",
        {"tags": []},
        {"two": ["imported"]},
    ),
}

every_change = pytest.mark.parametrize(
    ("method", "path", "body", "saved"),
    list(CHANGES.values()),
    ids=list(CHANGES),
)


@pytest.fixture
def environment(user, workspace):
    """Two scenarios: one tagged by a person, one with a tag from its import."""
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        run_id=uuid.uuid4(),
        idempotency_key=uuid.uuid4().hex,
        request_digest=uuid.uuid4().hex,
        schema_version="1.6",
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=timezone.now() + timedelta(hours=1),
        scenario_count=len(KEYS),
        payload={"metadata": {}, "runtime": {"max_duration_seconds": 600}},
    )
    for number, key in enumerate(KEYS, start=1):
        HostedHarnessScenario.no_workspace_objects.create(
            job=job, scenario_key=key, name=key, number=number
        )
    HarnessScenarioTags.no_workspace_objects.create(
        environment=job, scenario_key="one", tags=["billing"]
    )
    HarnessScenarioLabel.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        environment=job,
        scenario_key="two",
        suite="Imported calls",
        tags=["imported"],
    )
    return job


def _support_client(user, workspace):
    access = start_sos_session(user, source="test")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _api_key_client(user, workspace):
    key = OrgApiKey.no_workspace_objects.create(
        name="Scenario tags key",
        organization=workspace.organization,
        workspace=workspace,
        type="user",
        scope=SCOPE_FULL,
        user=user,
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _url(environment, path=""):
    return f"/simulate/api/harness-environments/{environment.id}/scenario-tags/{path}"


def _stored_rows():
    """Every stored tag row, whether a person or an import added it."""
    return [
        list(model.no_workspace_objects.order_by("pk").values())
        for model in (HarnessScenarioTags, HarnessScenarioLabel)
    ]


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


@every_change
def test_support_session_cannot_change_tags(
    user, workspace, environment, method, path, body, saved
):
    client = _support_client(user, workspace)
    before = _stored_rows()

    response = getattr(client, method)(_url(environment, path), body, format="json")

    _assert_support_refused(response)
    assert _stored_rows() == before


@pytest.mark.parametrize("path", ["", "change/", "scenarios/one/"])
@pytest.mark.parametrize("method", ["patch", "delete"])
def test_support_session_is_refused_on_unsupported_writes(
    user, workspace, environment, method, path
):
    client = _support_client(user, workspace)
    before = _stored_rows()

    response = getattr(client, method)(_url(environment, path), {}, format="json")

    _assert_support_refused(response)
    assert _stored_rows() == before


def test_support_session_can_list_tags(user, workspace, environment):
    client = _support_client(user, workspace)

    response = client.get(_url(environment))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json() == {"tags": ["billing", "imported"]}


@pytest.mark.parametrize("method", ["head", "options"])
def test_support_session_keeps_other_safe_methods(user, workspace, environment, method):
    client = _support_client(user, workspace)

    response = getattr(client, method)(_url(environment))

    assert response.status_code == status.HTTP_200_OK, response.content


@every_change
@pytest.mark.parametrize("caller", ["signed-in", "api-key"])
def test_writer_can_change_tags(
    user, workspace, environment, caller, method, path, body, saved
):
    if caller == "api-key":
        client = _api_key_client(user, workspace)
    else:
        client = sign_in(user, workspace=workspace)

    response = getattr(client, method)(_url(environment, path), body, format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert tags_by_key(environment, KEYS) == saved
    listed = client.get(_url(environment))
    assert listed.status_code == status.HTTP_200_OK, listed.content
    names = {tag for tags in saved.values() for tag in tags}
    assert listed.json() == {"tags": sorted(names)}


def test_permissions_without_a_request():
    view = HarnessScenarioTagViewSet()
    assert [type(p) for p in view.get_permissions()] == [IsAuthenticated]

    view.request = None
    assert [type(p) for p in view.get_permissions()] == [IsAuthenticated]


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("GET", [IsAuthenticated]),
        ("HEAD", [IsAuthenticated]),
        ("OPTIONS", [IsAuthenticated]),
        ("POST", [IsAuthenticated, RefusesSupportSession]),
        ("PUT", [IsAuthenticated, RefusesSupportSession]),
        ("PATCH", [IsAuthenticated, RefusesSupportSession]),
        ("DELETE", [IsAuthenticated, RefusesSupportSession]),
    ],
)
def test_permissions_by_method(method, expected):
    view = HarnessScenarioTagViewSet()
    view.request = APIRequestFactory().generic(method, "/")

    assert [type(p) for p in view.get_permissions()] == expected
