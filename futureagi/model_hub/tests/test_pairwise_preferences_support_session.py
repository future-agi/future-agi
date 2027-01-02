"""Pairwise preferences refuse writes from a session support started.

Such a session signs in as the user. It may read the ordered run-pair summary
via GET, which only reads. It may not record or overwrite a human preference
vote via POST. The user's own sign-in keeps every write.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from rest_framework import status
from rest_framework.views import APIView

from accounts.authentication import bearer_is_support_session
from accounts.models.auth_token import SOS_ORIGIN, AuthToken
from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from accounts.tests.test_rbac_regressions import _make_workspace_user
from agentcc.permissions import RefusesSupportWritesMixin
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Dataset
from model_hub.models.experiments import ExperimentRun, ExperimentsTable
from model_hub.models.pairwise_preferences import PairwisePreference
from model_hub.views import pairwise_preferences as pairwise_views
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.tests.sign_in import SignedInClient, sign_in

pytestmark = [pytest.mark.django_db, pytest.mark.api]


def _preference_url(experiment_id) -> str:
    return f"/model-hub/experiments/v2/{experiment_id}/pairwise/"


def _summary_url(experiment_id) -> str:
    return f"/model-hub/experiments/v2/{experiment_id}/pairwise/summary/"


def _vote_body(scene, *, row_index=0, winner="a", note="A is clearer"):
    return {
        "run_a": str(scene.runs[0].pk),
        "run_b": str(scene.runs[1].pk),
        "row_id": str(scene.examples[row_index]),
        "winner": winner,
        "note": note,
    }


def _summary_params(scene):
    return {"run_a": str(scene.runs[0].pk), "run_b": str(scene.runs[1].pk)}


def _snapshot(experiment):
    return list(
        PairwisePreference.objects.filter(experiment=experiment)
        .order_by("id")
        .values_list(
            "id",
            "run_a_id",
            "run_b_id",
            "row_id",
            "created_by_id",
            "winner",
            "source",
            "note",
        )
    )


def _support_client(user, workspace):
    access = start_sos_session(user, source="pairwise-preferences-tests")["access"]
    assert bearer_is_support_session(user, access) is True
    tokens = AuthToken.no_workspace_objects.filter(user=user, auth_origin=SOS_ORIGIN)
    assert tokens.count() == 1
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _assert_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    payload = response.json()
    assert payload["code"] == "support_session"
    assert payload["detail"] == RefusesSupportSession.message


@pytest.fixture
def member(organization, workspace):
    return _make_workspace_user(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
        prefix="pairwise-pref-member",
    )


@pytest.fixture
def scene(organization, workspace, user):
    dataset = Dataset.no_workspace_objects.create(
        name="Pairwise Review Dataset",
        organization=organization,
        workspace=workspace,
        user=user,
        column_order=[],
        column_config={},
    )
    experiment = ExperimentsTable.no_workspace_objects.create(
        name="Pairwise Review Experiment",
        dataset=dataset,
        user=user,
    )
    versions = [
        DatasetVersion.no_workspace_objects.create(dataset=dataset) for _ in range(2)
    ]
    examples = [uuid.uuid4() for _ in range(2)]
    for version in versions:
        for example_id in examples:
            DatasetVersionItem.no_workspace_objects.create(
                dataset_version=version,
                example_id=example_id,
            )
    runs = [
        ExperimentRun.no_workspace_objects.create(
            experiment=experiment,
            dataset_version=version,
        )
        for version in versions
    ]
    return SimpleNamespace(experiment=experiment, runs=runs, examples=examples)


def test_support_session_cannot_create_pairwise_preference(user, workspace, scene):
    client = _support_client(user, workspace)
    before = _snapshot(scene.experiment)

    response = client.post(
        _preference_url(scene.experiment.pk),
        _vote_body(scene),
        format="json",
    )

    _assert_refused(response)
    assert _snapshot(scene.experiment) == before

    # Refusal runs in DRF permission checks before serializer validation.
    empty = client.post(_preference_url(scene.experiment.pk), {}, format="json")
    _assert_refused(empty)
    assert _snapshot(scene.experiment) == before


def test_support_session_can_read_summary_but_cannot_overwrite_preference(
    user, workspace, scene
):
    owner_client = sign_in(user, workspace=workspace)
    created = owner_client.post(
        _preference_url(scene.experiment.pk),
        _vote_body(scene, row_index=0, winner="a", note="A is clearer"),
        format="json",
    )
    assert created.status_code == status.HTTP_204_NO_CONTENT, created.content

    support = _support_client(user, workspace)
    before = _snapshot(scene.experiment)

    summary = support.get(_summary_url(scene.experiment.pk), _summary_params(scene))
    assert summary.status_code == status.HTTP_200_OK, summary.content
    assert summary.json() == {
        "a_wins": 1,
        "b_wins": 0,
        "ties": 0,
        "rows_reviewed": 1,
        "rows_total": 2,
        "mine": {str(scene.examples[0]): "a"},
    }
    assert _snapshot(scene.experiment) == before

    overwrite = support.post(
        _preference_url(scene.experiment.pk),
        _vote_body(scene, row_index=0, winner="b", note="Support overwrite"),
        format="json",
    )
    _assert_refused(overwrite)
    assert _snapshot(scene.experiment) == before

    second_row = support.post(
        _preference_url(scene.experiment.pk),
        _vote_body(scene, row_index=1, winner="tie", note="Second row vote"),
        format="json",
    )
    _assert_refused(second_row)
    assert _snapshot(scene.experiment) == before


@pytest.mark.parametrize("role", ["owner", "member"])
def test_owner_and_member_own_sign_in_can_create_and_update_preferences(
    role, user, member, workspace, scene
):
    actor = user if role == "owner" else member
    client = sign_in(actor, workspace=workspace)

    created = client.post(
        _preference_url(scene.experiment.pk),
        _vote_body(scene, winner="a", note=f"Saved by {role}"),
        format="json",
    )
    assert created.status_code == status.HTTP_204_NO_CONTENT, created.content

    preference = PairwisePreference.objects.get(
        experiment=scene.experiment, created_by=actor
    )
    assert preference.winner == "a"
    assert preference.source == "human"
    assert preference.note == f"Saved by {role}"

    updated = client.post(
        _preference_url(scene.experiment.pk),
        _vote_body(scene, winner="b", note=f"Updated by {role}"),
        format="json",
    )
    assert updated.status_code == status.HTTP_204_NO_CONTENT, updated.content

    preference.refresh_from_db()
    count = PairwisePreference.objects.filter(
        experiment=scene.experiment, created_by=actor
    ).count()
    assert count == 1
    assert preference.winner == "b"
    assert preference.note == f"Updated by {role}"

    summary = client.get(_summary_url(scene.experiment.pk), _summary_params(scene))
    assert summary.status_code == status.HTTP_200_OK, summary.content
    assert summary.json() == {
        "a_wins": 0,
        "b_wins": 1,
        "ties": 0,
        "rows_reviewed": 1,
        "rows_total": 2,
        "mine": {str(scene.examples[0]): "b"},
    }


def test_every_view_in_pairwise_preferences_puts_support_mixin_first():
    discovered = {
        obj
        for obj in vars(pairwise_views).values()
        if isinstance(obj, type)
        and obj.__module__ == pairwise_views.__name__
        and issubclass(obj, APIView)
    }

    view = pairwise_views.PairwisePreferenceView
    assert discovered == {view}
    assert view.__bases__[0] is RefusesSupportWritesMixin
    assert "get_permissions" not in view.__dict__
    assert "handle_exception" not in view.__dict__
