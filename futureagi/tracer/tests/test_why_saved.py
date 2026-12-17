"""Saving an explanation to the project's changes: who may save and unsave
one, that only a completed one can be saved, that saving is repeatable and
leaves the snapshot alone, and that the list keeps a saved explanation past
its newest rows.

Signed-in callers sign in for real, as in test_why_markers.py.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.why import COMPLETED, PENDING, RUNNING, WhyExplanation
from tracer.tests.test_why_expected import _ask_answer_request, _explained
from tracer.tests.test_why_markers import (
    EDITOR,
    VIEWER,
    WRITE_REFUSED,
    _key,
    _key_client,
    _member,
    _other_organization,
    _other_workspace,
    _project_in,
    _session,
)
from tracer.views import why as why_views

pytestmark = pytest.mark.django_db

EXPLANATIONS = "/tracer/why/explanations/"


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


@pytest.fixture
def explainer_on(settings):
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture
def explainer_off(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = False


def _url(explanation_id):
    return f"{EXPLANATIONS}{explanation_id}/saved/"


def _save(client, explanation):
    return client.post(_url(explanation.id), format="json")


def _unsave(client, explanation):
    return client.delete(_url(explanation.id))


def _listed(client, project):
    response = client.get(EXPLANATIONS, {"project_id": str(project.id)})
    assert response.status_code == status.HTTP_200_OK, response.content
    rows: list[dict] = response.json()["result"]["explanations"]
    return rows


def _detail(client, explanation):
    response = client.get(f"{EXPLANATIONS}{explanation.id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    detail: dict = response.json()["result"]
    return detail


def _stored(explanation):
    return WhyExplanation.no_workspace_objects.get(pk=explanation.pk)


# ─── Saving ──────────────────────────────────────────────────────────────────
def test_an_editor_saves_a_completed_explanation_once_and_unsaves_it(
    organization, workspace, observe_project, licensed, explainer_on
):
    editor = _member(organization, workspace, **EDITOR)
    client = _session(editor, organization, workspace)
    explanation = _explained(observe_project)
    before = _stored(explanation)
    assert _detail(client, explanation)["saved_at"] is None

    saved = _save(client, explanation)
    assert saved.status_code == status.HTTP_200_OK, saved.content
    shown = saved.json()["result"]
    assert shown["id"] == str(explanation.id)
    assert shown["saved_at"] is not None
    row = _stored(explanation)
    assert row.saved_at is not None and row.saved_by_id == editor.id
    # The snapshot is what it was.
    assert (row.status, row.request, row.result, row.snapshot_at) == (
        before.status,
        before.request,
        before.result,
        before.snapshot_at,
    )

    # Saving again keeps the first save's time and person.
    first_saved_at = row.saved_at
    again = _save(client, explanation)
    assert again.status_code == status.HTTP_200_OK, again.content
    assert again.json()["result"]["saved_at"] == shown["saved_at"]
    assert _stored(explanation).saved_at == first_saved_at

    # The detail and the list row both say it is saved.
    assert _detail(client, explanation)["saved_at"] == shown["saved_at"]
    (listed,) = _listed(client, observe_project)
    assert listed["saved_at"] == shown["saved_at"]

    removed = _unsave(client, explanation)
    assert removed.status_code == status.HTTP_200_OK, removed.content
    assert removed.json()["result"] == {"id": str(explanation.id), "saved_at": None}
    row = _stored(explanation)
    assert (row.saved_at, row.saved_by_id) == (None, None)
    assert row.result == before.result
    assert _detail(client, explanation)["saved_at"] is None
    # Unsaving one that is not saved is the same answer.
    assert _unsave(client, explanation).status_code == status.HTTP_200_OK


@pytest.mark.parametrize("state", [PENDING, RUNNING])
def test_an_unfinished_explanation_cannot_be_saved(
    organization, workspace, user, observe_project, licensed, explainer_on, state
):
    client = _session(user, organization, workspace)
    explanation = _explained(observe_project, status=state, snapshot_at=None)
    refused = _save(client, explanation)
    assert refused.status_code == status.HTTP_400_BAD_REQUEST, refused.content
    assert "hasn't finished yet" in refused.content.decode()
    assert _stored(explanation).saved_at is None


def test_a_viewer_reads_the_saved_mark_but_cannot_save_or_unsave(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    owner = _session(user, organization, workspace)
    person = _member(organization, workspace, **VIEWER)
    viewer = _session(person, organization, workspace)
    explanation = _explained(observe_project)

    refused = _save(viewer, explanation)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert WRITE_REFUSED in str(refused.data)
    assert _stored(explanation).saved_at is None

    assert _save(owner, explanation).status_code == status.HTTP_200_OK
    assert _detail(viewer, explanation)["saved_at"] is not None
    refused = _unsave(viewer, explanation)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert _stored(explanation).saved_at is not None


def test_an_explanation_outside_the_callers_scope_answers_404(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    _, theirs = _other_organization()
    elsewhere = _project_in(organization, _other_workspace(organization, user))
    editor = _member(organization, workspace, **EDITOR)
    client = _session(editor, organization, workspace)
    hidden = (_explained(theirs), _explained(elsewhere))
    for explanation in hidden:
        assert _save(client, explanation).status_code == status.HTTP_404_NOT_FOUND
        assert _unsave(client, explanation).status_code == status.HTTP_404_NOT_FOUND
        assert _stored(explanation).saved_at is None
    missing = client.post(_url(uuid.uuid4()), format="json")
    assert missing.status_code == status.HTTP_404_NOT_FOUND


def test_an_api_key_cannot_save(organization, observe_project, licensed, explainer_on):
    client = _key_client(_key(organization))
    explanation = _explained(observe_project)
    refused = _save(client, explanation)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    refused = _unsave(client, explanation)
    assert refused.status_code == status.HTTP_403_FORBIDDEN, refused.content
    assert _stored(explanation).saved_at is None


def test_saving_answers_404_while_the_explainer_is_off(
    organization, workspace, user, observe_project, licensed, explainer_off
):
    client = _session(user, organization, workspace)
    explanation = _explained(observe_project)
    assert _save(client, explanation).status_code == status.HTTP_404_NOT_FOUND
    assert _unsave(client, explanation).status_code == status.HTTP_404_NOT_FOUND
    assert _stored(explanation).saved_at is None


def test_saving_is_refused_without_insights(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    explanation = _explained(observe_project)
    licensed.clear()
    response = _save(client, explanation)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert _stored(explanation).saved_at is None


def test_saving_an_ask_answers_explanation_needs_instant_eval(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    explanation = _explained(observe_project, request=_ask_answer_request())
    refused = _save(client, explanation)
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED, refused.content
    assert _stored(explanation).saved_at is None
    licensed.add("instant_eval")
    assert _save(client, explanation).status_code == status.HTTP_200_OK


# ─── The list ────────────────────────────────────────────────────────────────
def test_the_list_keeps_a_saved_explanation_older_than_the_newest(
    organization, workspace, user, observe_project, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    now = timezone.now()
    kept = _explained(observe_project, label="Kept")
    dropped = _explained(observe_project, label="Dropped")
    newest = [
        _explained(observe_project, label=f"Tone v{index}")
        for index in range(why_views.MAX_LISTED)
    ]
    # Older than every newest row, the kept one older still.
    for explanation, days in ((kept, 3), (dropped, 2)):
        WhyExplanation.no_workspace_objects.filter(pk=explanation.pk).update(
            created_at=now - timedelta(days=days)
        )
    for index, explanation in enumerate(newest):
        WhyExplanation.no_workspace_objects.filter(pk=explanation.pk).update(
            created_at=now - timedelta(minutes=index)
        )
    assert _save(client, kept).status_code == status.HTTP_200_OK

    rows = _listed(client, observe_project)
    ids = [row["id"] for row in rows]
    assert ids[: why_views.MAX_LISTED] == [str(row.id) for row in newest]
    # The saved one follows the newest; the unsaved older one is left out.
    assert ids[why_views.MAX_LISTED :] == [str(kept.id)]
    assert str(dropped.id) not in ids
    assert rows[-1]["saved_at"] is not None
    assert all(row["saved_at"] is None for row in rows[:-1])

    # Unsaved, it is listed only while among the newest.
    assert _unsave(client, kept).status_code == status.HTTP_200_OK
    assert str(kept.id) not in [row["id"] for row in _listed(client, observe_project)]


def test_saved_rows_past_the_newest_come_most_recently_saved_first_up_to_the_cap(
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    explainer_on,
    monkeypatch,
):
    monkeypatch.setattr(why_views, "MAX_LISTED", 1)
    monkeypatch.setattr(why_views, "MAX_SAVED_LISTED", 2)
    client = _session(user, organization, workspace)
    now = timezone.now()
    rows = [_explained(observe_project, label=f"Tone v{index}") for index in range(4)]
    newest, first, second, third = rows
    for index, explanation in enumerate(rows):
        WhyExplanation.no_workspace_objects.filter(pk=explanation.pk).update(
            created_at=now - timedelta(hours=index)
        )
    for explanation, minutes in ((first, 30), (second, 10), (third, 20)):
        WhyExplanation.no_workspace_objects.filter(pk=explanation.pk).update(
            saved_at=now - timedelta(minutes=minutes), saved_by=user
        )
    # The newest row is listed first, saved or not.
    WhyExplanation.no_workspace_objects.filter(pk=newest.pk).update(
        saved_at=now, saved_by=user
    )
    ids = [row["id"] for row in _listed(client, observe_project)]
    assert ids == [str(newest.id), str(second.id), str(third.id)]


def test_an_ask_answers_saved_row_keeps_its_words_hidden_without_instant_eval(
    organization, workspace, user, observe_project, licensed, explainer_on, monkeypatch
):
    monkeypatch.setattr(why_views, "MAX_LISTED", 1)
    client = _session(user, organization, workspace)
    now = timezone.now()
    asked = _explained(
        observe_project,
        request=_ask_answer_request(),
        saved_at=now,
        saved_by=user,
        result={
            "family": "agent",
            "verdict": {"kind": "cause", "headline": "“No” answers · 9 of 10"},
        },
    )
    newer = _explained(observe_project)
    WhyExplanation.no_workspace_objects.filter(pk=asked.pk).update(
        created_at=now - timedelta(days=1)
    )
    rows = _listed(client, observe_project)
    assert [row["id"] for row in rows] == [str(newer.id), str(asked.id)]
    hidden = rows[1]
    assert (hidden["label"], hidden["headline"]) == ("", None)
    assert "label" not in hidden["metric"]
    assert hidden["saved_at"] is not None
    assert hidden["status"] == COMPLETED
