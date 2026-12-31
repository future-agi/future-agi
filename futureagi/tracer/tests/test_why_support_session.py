"""A session support started for a person reads change explanations and markers
but writes none of them: it cannot start, mark or save an explanation, nor
record or remove a marker. The same person's own sign-in still can, and a
Viewer keeps the workspace write check's refusal.
"""

from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIRequestFactory

from accounts.permissions import RefusesSupportSession
from accounts.services.sos_service import start_sos_session
from tfc.temporal.why import client as why_client
from tfc.tests.sign_in import SignedInClient, sign_in
from tracer.models.why import ChangeMarker, WhyExplanation
from tracer.services.why import series
from tracer.tests.test_why_expected import _explained
from tracer.tests.test_why_markers import (
    EDITOR,
    VIEWER,
    WRITE_REFUSED,
    _marker,
    _member,
    _question,
    _recent,
    _release,
)
from tracer.views import why as why_views

pytestmark = [pytest.mark.django_db, pytest.mark.api]

EXPLANATIONS = "/tracer/why/explanations/"
MARKERS = "/tracer/why/markers/"
SERIES = "/tracer/why/series/"
# Every write, and what it answers a person who may make it.
WRITES = {
    "start": status.HTTP_200_OK,
    "mark-expected": status.HTTP_201_CREATED,
    "save": status.HTTP_200_OK,
    "unsave": status.HTTP_200_OK,
    "record-marker": status.HTTP_201_CREATED,
    "remove-marker": status.HTTP_200_OK,
}

every_write = pytest.mark.parametrize("write", list(WRITES))


@pytest.fixture(autouse=True)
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


@pytest.fixture(autouse=True)
def explainer_on(settings):
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture(autouse=True)
def started(monkeypatch):
    """Explanation workflow starts, without Temporal."""
    calls: list[str] = []

    def start(explanation_id):
        calls.append(explanation_id)
        return why_client.workflow_id_for(explanation_id)

    monkeypatch.setattr(why_client, "start_why_explanation", start)
    return calls


@pytest.fixture
def editor(organization, workspace):
    return _member(organization, workspace, **EDITOR)


@pytest.fixture
def rows(observe_project, editor):
    """An explanation to mark or save, one already saved, and a marker."""
    return SimpleNamespace(
        project=observe_project,
        found=_explained(observe_project),
        saved=_explained(
            observe_project, label="Kept", saved_at=timezone.now(), saved_by=editor
        ),
        marker=_marker(observe_project),
    )


def support_session(person, *, workspace):
    """A client in a session support started for ``person``."""
    access = start_sos_session(person, source="why-tests")["access"]
    client = SignedInClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {access}",
        HTTP_X_ORGANIZATION_ID=str(workspace.organization_id),
        HTTP_X_WORKSPACE_ID=str(workspace.id),
    )
    return client


def _send(client, write, rows):
    if write == "start":
        return client.post(EXPLANATIONS, _question(rows.project), format="json")
    if write == "mark-expected":
        return client.post(f"{EXPLANATIONS}{rows.found.id}/expected/", format="json")
    if write == "save":
        return client.post(f"{EXPLANATIONS}{rows.found.id}/saved/", format="json")
    if write == "unsave":
        return client.delete(f"{EXPLANATIONS}{rows.saved.id}/saved/")
    if write == "record-marker":
        body = _release(rows.project, _recent(), name="v1.3.0")
        return client.post(MARKERS, body, format="json")
    assert write == "remove-marker"
    return client.delete(f"{MARKERS}{rows.marker.id}/")


def _stored(project):
    """Every explanation and marker of the project, deleted ones included."""
    return [
        list(model.all_objects.filter(project=project).order_by("pk").values())
        for model in (WhyExplanation, ChangeMarker)
    ]


def _assert_support_refused(response):
    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    body = response.json()
    assert body["code"] == "support_session"
    assert body["detail"] == RefusesSupportSession.message


# ─── Writes ──────────────────────────────────────────────────────────────────
@every_write
def test_a_support_session_is_refused_every_write(
    write, editor, workspace, rows, started
):
    before = _stored(rows.project)

    response = _send(support_session(editor, workspace=workspace), write, rows)

    _assert_support_refused(response)
    assert _stored(rows.project) == before
    assert started == []


@every_write
def test_the_same_person_signed_in_can_still_write(
    write, editor, workspace, rows, started
):
    before = _stored(rows.project)

    response = _send(sign_in(editor, workspace=workspace), write, rows)

    assert response.status_code == WRITES[write], response.content
    assert _stored(rows.project) != before
    assert len(started) == (1 if write == "start" else 0)


@every_write
@pytest.mark.parametrize("enter", [sign_in, support_session])
def test_a_viewer_keeps_the_workspace_write_refusal(
    enter, write, organization, workspace, rows, started
):
    """The write check runs while signing in, so a support session for a
    Viewer gets it too, before the support session refusal."""
    viewer = _member(organization, workspace, **VIEWER)
    before = _stored(rows.project)

    response = _send(enter(viewer, workspace=workspace), write, rows)

    assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
    assert WRITE_REFUSED in str(response.data)
    assert response.json()["code"] != "support_session"
    assert _stored(rows.project) == before
    assert started == []


@every_write
@pytest.mark.parametrize(
    "closed, answer",
    [
        ("unlicensed", status.HTTP_402_PAYMENT_REQUIRED),
        ("explainer-off", status.HTTP_404_NOT_FOUND),
    ],
)
def test_a_support_session_is_refused_before_the_licence_and_the_switch(
    closed, answer, write, editor, workspace, rows, licensed, settings, started
):
    if closed == "unlicensed":
        licensed.clear()
    else:
        settings.WHY_EXPLAINER = False
    before = _stored(rows.project)

    own = _send(sign_in(editor, workspace=workspace), write, rows)
    support = _send(support_session(editor, workspace=workspace), write, rows)

    assert own.status_code == answer, own.content
    _assert_support_refused(support)
    assert _stored(rows.project) == before
    assert started == []


def test_a_support_session_is_refused_a_write_method_with_no_handler(editor, workspace):
    own = sign_in(editor, workspace=workspace).put(EXPLANATIONS, {}, format="json")
    support = support_session(editor, workspace=workspace)

    assert own.status_code == status.HTTP_405_METHOD_NOT_ALLOWED, own.content
    _assert_support_refused(support.put(EXPLANATIONS, {}, format="json"))


# ─── Reads ───────────────────────────────────────────────────────────────────
def test_a_support_session_reads_explanations_and_markers(editor, workspace, rows):
    client = support_session(editor, workspace=workspace)
    project = {"project_id": str(rows.project.id)}

    listed = client.get(EXPLANATIONS, project)
    detail = client.get(f"{EXPLANATIONS}{rows.found.id}/")
    markers = client.get(MARKERS, project)

    assert listed.status_code == status.HTTP_200_OK, listed.content
    shown = {row["id"] for row in listed.json()["result"]["explanations"]}
    assert shown == {str(rows.found.id), str(rows.saved.id)}
    assert detail.status_code == status.HTTP_200_OK, detail.content
    assert detail.json()["result"]["id"] == str(rows.found.id)
    assert markers.status_code == status.HTTP_200_OK, markers.content
    shown = [row["id"] for row in markers.json()["result"]["markers"]]
    assert shown == [str(rows.marker.id)]


def test_a_support_session_reads_a_series(
    editor, workspace, observe_project, monkeypatch
):
    """A POST that only reads."""
    built = {"points": [], "unit": "%"}
    monkeypatch.setattr(series, "build", lambda *args, **kwargs: built)
    client = support_session(editor, workspace=workspace)

    response = client.post(SERIES, _question(observe_project), format="json")

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == built


def _refuses_support(view_cls, method):
    view = view_cls()
    view.request = APIRequestFactory().generic(method, "/")
    return any(isinstance(p, RefusesSupportSession) for p in view.get_permissions())


@pytest.mark.parametrize(
    "view_cls",
    [
        why_views.WhyExplanationsView,
        why_views.WhyExplanationExpectedView,
        why_views.WhyExplanationSavedView,
        why_views.WhyMarkersView,
        why_views.WhyMarkerDetailView,
    ],
)
def test_a_view_that_writes_refuses_support_on_writes_only(view_cls):
    refused = {
        method: _refuses_support(view_cls, method)
        for method in ("GET", "HEAD", "OPTIONS", "POST", "DELETE")
    }
    assert refused == {
        "GET": False,
        "HEAD": False,
        "OPTIONS": False,
        "POST": True,
        "DELETE": True,
    }


@pytest.mark.parametrize(
    "view_cls",
    [
        why_views.WhySeriesView,
        why_views.WhyChangePointsView,
        why_views.WhyCompareView,
        why_views.WhyDecomposeView,
        why_views.WhyBehaviourView,
    ],
)
def test_a_post_that_only_reads_stays_open_to_support(view_cls):
    assert not _refuses_support(view_cls, "POST")
