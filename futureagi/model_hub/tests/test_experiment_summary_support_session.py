"""Support sessions can read summary evaluators and scores but not create them."""

import inspect
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.views import APIView

from accounts.authentication import WORKSPACE_WRITE_DENIED, bearer_is_support_session
from accounts.key_scopes import SCOPE_FULL
from accounts.models.workspace import Workspace
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.personal_keys import personal_key_for
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.permissions import RefusesSupportWritesMixin
from model_hub.models.dataset_versions import DatasetVersion
from model_hub.models.develop_dataset import Dataset
from model_hub.models.evals_metric import EvalTemplate, EvalTemplateVersion
from model_hub.models.experiment_summary import (
    ExperimentSummaryBinding,
    ExperimentSummaryResult,
)
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.services.experiment_summary import create_binding, request_summary
from model_hub.views import experiment_summary as summary_views
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]

VIEWS = "model_hub.views.experiment_summary"
MAPPING = {"rows": "input.rows"}
NEW_NAME = "Second accuracy"

every_write = pytest.mark.parametrize("write", ["add-evaluator", "score-run"])


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="experiment-summary-member",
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
        prefix="experiment-summary-viewer",
    )


@pytest.fixture
def summary(organization, workspace, user):
    """A completed run of an experiment with one summary evaluator, not yet scored."""
    dataset = Dataset.no_workspace_objects.create(
        name="Summary cases",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Summary experiment", dataset=dataset, user=user
    )
    run = ExperimentRun.no_workspace_objects.create(
        experiment=experiment,
        dataset_version=DatasetVersion.no_workspace_objects.create(dataset=dataset),
        status="completed",
        completed_at=timezone.now(),
    )
    template = EvalTemplate.no_workspace_objects.create(
        name="aggregate_correctness",
        owner="user",
        eval_type="code",
        template_type="single",
        visible_ui=True,
        organization=organization,
        workspace=workspace,
        config={"eval_type_id": "CustomCodeEval", "code": "original"},
        output_type_normalized="percentage",
    )
    version = EvalTemplateVersion.objects.create_version(
        eval_template=template,
        config_snapshot=template.config,
        user=user,
        organization=organization,
        workspace=workspace,
    )
    binding = create_binding(
        experiment=experiment,
        template=template,
        version=version,
        name="Whole-run accuracy",
        mapping=MAPPING,
    )
    return SimpleNamespace(
        dataset=dataset,
        experiment=experiment,
        run=run,
        template=template,
        version=version,
        binding=binding,
    )


@pytest.fixture
def services():
    """The services the views call, recorded but still writing to the database."""
    with (
        patch(f"{VIEWS}.create_binding", wraps=create_binding) as add_evaluator,
        patch(f"{VIEWS}.request_summary", wraps=request_summary) as score_run,
    ):
        yield SimpleNamespace(add_evaluator=add_evaluator, score_run=score_run)


def _support_client(user, workspace):
    access = start_sos_session(user, source="experiment-summary-tests")["access"]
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


def _evaluators_url(summary):
    return f"/model-hub/experiments/v2/{summary.experiment.id}/summary-evaluators/"


def _scores_url(summary):
    return (
        f"/model-hub/experiments/v2/{summary.experiment.id}"
        f"/runs/{summary.run.id}/summary-scores/"
    )


def _url_for(write, summary):
    if write == "add-evaluator":
        return _evaluators_url(summary)
    return _scores_url(summary)


def _send(client, write, summary):
    if write == "add-evaluator":
        body = {
            "name": NEW_NAME,
            "template_id": str(summary.template.id),
            "version_id": str(summary.version.id),
            "mapping": MAPPING,
        }
        return client.post(_evaluators_url(summary), body, format="json")
    body = {"binding_id": str(summary.binding.id)}
    return client.post(_scores_url(summary), body, format="json")


def _move_to_another_workspace(summary, user):
    other_workspace = Workspace.no_workspace_objects.create(
        organization=user.organization, name="Other workspace", created_by=user
    )
    Dataset.no_workspace_objects.filter(pk=summary.dataset.pk).update(
        workspace=other_workspace
    )


def _stored_rows():
    """Every stored summary evaluator and score."""
    return (
        list(ExperimentSummaryBinding.objects.order_by("pk").values()),
        list(ExperimentSummaryResult.objects.order_by("pk").values()),
    )


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


def _assert_nothing_written(services, rows):
    services.add_evaluator.assert_not_called()
    services.score_run.assert_not_called()
    assert _stored_rows() == rows


def test_all_experiment_summary_views_put_support_mixin_first():
    views = {
        name: cls
        for name, cls in inspect.getmembers(summary_views, inspect.isclass)
        if issubclass(cls, APIView) and cls.__module__ == summary_views.__name__
    }
    assert set(views) == {"SummaryBindingView", "SummaryScoresView"}
    for cls in views.values():
        assert cls.__bases__[0] is RefusesSupportWritesMixin
        for hook in ("get_permissions", "initial", "handle_exception"):
            assert hook not in cls.__dict__
        get_view = cls()
        get_view.request = SimpleNamespace(method="GET")
        post_view = cls()
        post_view.request = SimpleNamespace(method="POST")
        assert not any(
            isinstance(perm, RefusesSupportSession)
            for perm in get_view.get_permissions()
        )
        assert any(
            isinstance(perm, RefusesSupportSession)
            for perm in post_view.get_permissions()
        )


@every_write
@pytest.mark.parametrize("role", ["owner", "member"])
def test_support_session_cannot_add_an_evaluator_or_score_a_run(
    role, write, user, member, workspace, summary, services
):
    rows = _stored_rows()
    client = _support_client(user if role == "owner" else member, workspace)

    response = _send(client, write, summary)

    _assert_support_refused(response)
    _assert_nothing_written(services, rows)


@every_write
@pytest.mark.parametrize(
    "invalid_body",
    [
        {},
        {"unknown_field": "unexpected"},
        {"name": "", "template_id": "not-a-uuid", "binding_id": "not-a-uuid"},
    ],
)
def test_support_session_refused_before_body_validation(
    write, invalid_body, user, workspace, summary, services
):
    rows = _stored_rows()
    url = _url_for(write, summary)

    support = _support_client(user, workspace).post(url, invalid_body, format="json")
    signed_in = sign_in(user, workspace=workspace).post(
        url, invalid_body, format="json"
    )

    _assert_support_refused(support)
    assert signed_in.status_code == status.HTTP_400_BAD_REQUEST, signed_in.content
    _assert_nothing_written(services, rows)


def test_support_session_cannot_retry_a_failed_score(
    user, workspace, summary, services
):
    ExperimentSummaryResult.objects.create(
        run=summary.run,
        binding=summary.binding,
        version=summary.version,
        status="failed",
        error_code="evaluation_failed",
        attempt=1,
        dispatched=True,
    )
    rows = _stored_rows()

    response = _support_client(user, workspace).post(
        _scores_url(summary),
        {"binding_id": str(summary.binding.id), "retry_failed": True},
        format="json",
    )

    _assert_support_refused(response)
    _assert_nothing_written(services, rows)


def test_support_session_can_read_evaluators_and_scores(user, workspace, summary):
    result = request_summary(run=summary.run, binding=summary.binding)
    client = _support_client(user, workspace)

    evaluators = client.get(_evaluators_url(summary))
    scores = client.get(_scores_url(summary))

    assert evaluators.status_code == status.HTTP_200_OK, evaluators.content
    [evaluator] = evaluators.json()["result"]["bindings"]
    assert evaluator["id"] == str(summary.binding.id)
    assert scores.status_code == status.HTTP_200_OK, scores.content
    [score] = scores.json()["result"]["scores"]
    assert score["id"] == str(result.id)
    assert score["binding_id"] == str(summary.binding.id)


def test_support_session_cannot_read_another_workspaces_experiment(
    user, workspace, summary
):
    _move_to_another_workspace(summary, user)
    client = _support_client(user, workspace)

    for url in (_evaluators_url(summary), _scores_url(summary)):
        response = client.get(url)

        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content


@every_write
def test_writes_to_another_workspaces_experiment_stay_refused(
    write, user, workspace, summary, services
):
    _move_to_another_workspace(summary, user)
    rows = _stored_rows()

    support = _send(_support_client(user, workspace), write, summary)
    signed_in = _send(sign_in(user, workspace=workspace), write, summary)

    _assert_support_refused(support)
    assert signed_in.status_code == status.HTTP_404_NOT_FOUND, signed_in.content
    _assert_nothing_written(services, rows)


@pytest.mark.parametrize("make_client", [sign_in, _api_key_client])
def test_workspace_writer_can_add_an_evaluator_and_score_a_run(
    make_client, member, workspace, summary
):
    client = make_client(member, workspace=workspace)

    added = _send(client, "add-evaluator", summary)
    scored = _send(client, "score-run", summary)

    assert added.status_code == status.HTTP_201_CREATED, added.content
    evaluator = ExperimentSummaryBinding.objects.get(name=NEW_NAME)
    assert added.json()["result"]["id"] == str(evaluator.id)
    assert evaluator.experiment_id == summary.experiment.id
    assert evaluator.version_id == summary.version.id
    assert scored.status_code == status.HTTP_202_ACCEPTED, scored.content
    result = ExperimentSummaryResult.objects.get()
    assert scored.json()["result"]["id"] == str(result.id)
    assert result.run_id == summary.run.id
    assert result.binding_id == summary.binding.id
    assert result.status == "pending"


@every_write
@pytest.mark.parametrize("make_client", [sign_in, _support_client])
def test_viewer_keeps_the_workspace_write_refusal(
    make_client, write, viewer, workspace, summary, services
):
    rows = _stored_rows()

    response = _send(make_client(viewer, workspace=workspace), write, summary)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] != "support_session"
    assert body["detail"] == WORKSPACE_WRITE_DENIED
    _assert_nothing_written(services, rows)


@every_write
def test_unauthenticated_write_is_unauthorized(write, summary, services):
    rows = _stored_rows()

    response = _send(SignedInClient(), write, summary)

    assert response.status_code == status.HTTP_401_UNAUTHORIZED, response.content
    _assert_nothing_written(services, rows)
