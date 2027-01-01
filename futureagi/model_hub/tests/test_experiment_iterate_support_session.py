"""Support sessions can read an iteration draft but not save one or start a run."""

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.authentication import WORKSPACE_WRITE_DENIED, bearer_is_support_session
from accounts.key_scopes import SCOPE_FULL
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.personal_keys import personal_key_for
from accounts.tests.test_rbac_regressions import _make_workspace_user
from model_hub.models.develop_dataset import Column, Dataset
from model_hub.models.experiments import (
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentsTable,
)
from model_hub.models.run_prompt import PromptVersion
from model_hub.services.experiment_iterate import stage_iteration
from model_hub.tests.test_native_run_binding import bind, make_native_world
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

VIEWS = "model_hub.views.experiment_iterate"
DRAFT = {"tab": "model", "trials": 2}
NEW_PROMPT = "Hello again"
WRITTEN_MODELS = (
    Column,
    Dataset,
    ExperimentDatasetTable,
    ExperimentPromptConfig,
    ExperimentRun,
    ExperimentsTable,
    PromptVersion,
)

every_write = pytest.mark.parametrize("write", ["save-draft", "start-run"])


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="experiment-iterate-member",
    )


@pytest.fixture
def viewer(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
        prefix="experiment-iterate-viewer",
    )


@pytest.fixture
def parent_run(organization, workspace, user, prompt_version):
    """A completed prompt run that can be iterated on."""
    run = bind(make_native_world(organization, workspace, user, prompt_version))
    ExperimentRun.no_workspace_objects.filter(pk=run.pk).update(
        status=ExperimentRun.Status.COMPLETED, completed_at=timezone.now()
    )
    return ExperimentRun.no_workspace_objects.get(pk=run.pk)


@pytest.fixture
def services():
    """Staging still writes to the database; no workflow is started."""
    with (
        patch(f"{VIEWS}.stage_iteration", wraps=stage_iteration) as stage,
        patch(f"{VIEWS}.admit_submission") as admit,
    ):
        yield SimpleNamespace(stage=stage, admit=admit)


def _support_client(user, workspace):
    access = start_sos_session(user, source="experiment-iterate-tests")["access"]
    assert bearer_is_support_session(user, access) is True
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _api_key_client(user, workspace):
    key = personal_key_for(
        user, workspace.organization, workspace=workspace, scope=SCOPE_FULL
    )
    client = SignedInClient()
    client.credentials(HTTP_X_API_KEY=key.api_key, HTTP_X_SECRET_KEY=key.secret_key)
    return client


def _runs_url(experiment_id):
    return f"/model-hub/experiments/v2/{experiment_id}/runs/"


def _draft_url(experiment_id, run):
    return f"{_runs_url(experiment_id)}{run.pk}/session/"


def _send(client, write, run, *, experiment_id=None, body=None):
    experiment_id = experiment_id or run.experiment_id
    if write == "save-draft":
        url = _draft_url(experiment_id, run)
        return client.post(url, body or {"draft": DRAFT}, format="json")
    iteration = {
        "parent_run_id": str(run.pk),
        "kind": "iteration",
        "changes": [{"axis": "prompt", "field": "messages.0", "value": NEW_PROMPT}],
        "scope": {"type": "all"},
        "trials": 1,
        "carry_over": False,
    }
    return client.post(_runs_url(experiment_id), body or iteration, format="json")


def _stored_state():
    """Every stored row that saving a draft or starting a run can change."""
    return [
        list(model.no_workspace_objects.order_by("pk").values())
        for model in WRITTEN_MODELS
    ]


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def _assert_nothing_written(services, state):
    services.stage.assert_not_called()
    services.admit.assert_not_called()
    assert _stored_state() == state


@every_write
@pytest.mark.parametrize("role", ["owner", "member"])
def test_support_session_cannot_save_a_draft_or_start_a_run(
    role, write, user, member, workspace, parent_run, services
):
    state = _stored_state()
    client = _support_client(user if role == "owner" else member, workspace)

    response = _send(client, write, parent_run)

    _assert_support_refused(response)
    _assert_nothing_written(services, state)


@every_write
def test_support_session_is_refused_before_the_body_is_validated(
    write, user, workspace, parent_run, services
):
    state = _stored_state()
    body = {"unexpected": True}

    support = _send(_support_client(user, workspace), write, parent_run, body=body)
    signed_in = _send(sign_in(user, workspace=workspace), write, parent_run, body=body)

    _assert_support_refused(support)
    assert signed_in.status_code == status.HTTP_400_BAD_REQUEST, signed_in.content
    _assert_nothing_written(services, state)


@every_write
def test_support_session_is_refused_before_the_experiment_is_looked_up(
    write, user, workspace, parent_run, services
):
    state = _stored_state()
    unknown = uuid4()

    support = _send(
        _support_client(user, workspace), write, parent_run, experiment_id=unknown
    )
    signed_in = _send(
        sign_in(user, workspace=workspace), write, parent_run, experiment_id=unknown
    )

    _assert_support_refused(support)
    assert signed_in.status_code == status.HTTP_404_NOT_FOUND, signed_in.content
    _assert_nothing_written(services, state)


def test_support_session_can_read_the_saved_draft(user, workspace, parent_run):
    saved = _send(sign_in(user, workspace=workspace), "save-draft", parent_run)
    assert saved.status_code == status.HTTP_200_OK, saved.content

    response = _support_client(user, workspace).get(
        _draft_url(parent_run.experiment_id, parent_run)
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "experiment_id": str(parent_run.experiment_id),
        "run_id": str(parent_run.pk),
        "draft": DRAFT,
    }


@pytest.mark.parametrize("make_client", [sign_in, _api_key_client])
def test_workspace_member_can_save_a_draft(make_client, member, workspace, parent_run):
    client = make_client(member, workspace=workspace)

    response = _send(client, "save-draft", parent_run)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["draft"] == DRAFT
    saved = ExperimentRun.no_workspace_objects.get(pk=parent_run.pk)
    assert saved.metadata == {**parent_run.metadata, "iterate_session": DRAFT}


@pytest.mark.parametrize("make_client", [sign_in, _api_key_client])
def test_workspace_member_can_start_a_run(
    make_client, member, workspace, parent_run, services
):
    client = make_client(member, workspace=workspace)

    response = _send(client, "start-run", parent_run)

    assert response.status_code == status.HTTP_200_OK, response.content
    services.stage.assert_called_once()
    services.admit.assert_called_once()
    runs = ExperimentRun.no_workspace_objects.exclude(pk=parent_run.pk)
    new_run = runs.get()
    assert response.json()["result"] == {
        "experiment_id": str(parent_run.experiment_id),
        "run_id": str(new_run.pk),
    }
    assert new_run.experiment_id == parent_run.experiment_id
    version = PromptVersion.no_workspace_objects.get(pk=new_run.prompt_version_id)
    assert version.prompt_config_snapshot["messages"][0]["content"] == NEW_PROMPT


@every_write
@pytest.mark.parametrize("make_client", [sign_in, _support_client])
def test_viewer_keeps_the_workspace_write_refusal(
    make_client, write, viewer, workspace, parent_run, services
):
    state = _stored_state()

    response = _send(make_client(viewer, workspace=workspace), write, parent_run)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "permission_denied"
    assert body["detail"] == WORKSPACE_WRITE_DENIED
    _assert_nothing_written(services, state)


@every_write
def test_unauthenticated_write_is_unauthorized(write, parent_run, services):
    state = _stored_state()

    response = _send(SignedInClient(), write, parent_run)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content
    _assert_nothing_written(services, state)
