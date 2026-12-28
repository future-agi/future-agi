"""POST /tracer/why/check/: one change's same-days check, run from its chip
("Check it"). It runs the explanation's own compare read for that one
change and answers the two groups; a change it cannot compare answers 400,
one the explanation never collected or an explanation out of scope 404, and
nothing answers while the explainer is off. A Viewer may run it: it reads.

Signed-in callers sign in for real, as in test_why_markers.py.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.why import COMPLETED, WhyExplanation
from tracer.services.why import explanations
from tracer.tests.test_why_markers import (
    EDITOR,
    VIEWER,
    _member,
    _other_organization,
    _other_workspace,
    _project_in,
    _session,
)
from tracer.views import why_check

pytestmark = pytest.mark.django_db

CHECK = "/tracer/why/check/"
ONSET = datetime(2026, 12, 12, tzinfo=UTC)
MODEL = "model:claude-haiku-5-5:20261210T0600"


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id == "insights", feature_id=feature_id
        ),
    )


@pytest.fixture
def explainer_on(settings):
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture
def explainer_off(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = False


def _event():
    return {
        "id": MODEL,
        "kind": "model",
        "at": "2026-12-10T06:00:00+00:00",
        "label": "anthropic/claude-haiku-5-5",
        "ramp": None,
        "origin": "span model and provider",
        "ref": "anthropic/claude-haiku-5-5",
        "diff": None,
    }


def _explained(project, metric=None):
    """A completed topic explanation whose model change nobody checked."""
    result = {
        "change": {
            "onset": {"t": ONSET.isoformat(), "delta": -31.0, "direction": "down"},
            "segments": [],
        },
        "events": [_event()],
        "sources": [
            {"source": "model", "state": "not_tested", "event_id": MODEL},
        ],
    }
    topic = {"type": "topic_measure", "id": "resolution_rate", "topic_id": "t1"}
    request = {
        "metric": metric or topic,
        "window": {
            "start": (ONSET - timedelta(days=7)).isoformat(),
            "end": (ONSET + timedelta(days=7)).isoformat(),
            "bucket": "day",
        },
    }
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        status=COMPLETED,
        request=request,
        result=result,
        snapshot_at=timezone.now(),
    )


@pytest.fixture
def compared(monkeypatch):
    """The compare read, without ClickHouse or the topic's sessions: what it
    was asked, and the comparison it answers (none when ``found`` is
    emptied)."""
    calls = []
    found = {
        MODEL: {
            "with": {"value": 56.2, "n": 10608, "ci": 1.1, "daily": []},
            "without": {"value": 91.8, "n": 1872, "ci": 2.0, "daily": []},
            "effect": -35.6,
            "p": 0.0001,
            "share": 0.85,
            "days": 7,
            "unit": "%",
            "also_moved": [],
        }
    }

    def read(explanation, change, added):
        calls.append((explanation.id, change, added))
        return dict(found)

    monkeypatch.setattr(explanations, "_compare_added", read)
    monkeypatch.setattr(explanations, "_metric_readable", lambda _: True)
    return {"calls": calls, "found": found}


def _check(client, explanation_id, event_id=MODEL):
    return client.post(
        CHECK,
        {"explanation_id": str(explanation_id), "event_id": event_id},
        format="json",
    )


def test_a_viewer_runs_one_changes_check_and_reads_both_groups(
    organization, workspace, observe_project, licensed, explainer_on, compared
):
    person = _member(organization, workspace, **VIEWER)
    viewer = _session(person, organization, workspace)
    explanation = _explained(observe_project)

    response = _check(viewer, explanation.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "with": {"value": 56.2, "n": 10608},
        "without": {"value": 91.8, "n": 1872},
        "effect": -35.6,
        "p": 0.0001,
        "days": 7,
        "unit": "%",
    }
    # The explanation's own read, for that one change, with the times the
    # compare stage reads.
    [(asked, change, added)] = compared["calls"]
    assert asked == explanation.id
    assert change["onset"]["t"] == ONSET
    assert [event["id"] for event in added] == [MODEL]
    assert added[0]["at"] == datetime(2026, 12, 10, 6, tzinfo=UTC)


def test_a_change_that_cannot_be_compared_answers_400(
    organization, workspace, observe_project, licensed, explainer_on, compared
):
    person = _member(organization, workspace, **EDITOR)
    editor = _session(person, organization, workspace)
    compared["found"].clear()

    response = _check(editor, _explained(observe_project).id)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert why_check.NOT_COMPARABLE in str(response.content, "utf-8")


def test_a_change_the_explanation_never_collected_answers_404(
    organization, workspace, user, observe_project, licensed, explainer_on, compared
):
    client = _session(user, organization, workspace)

    response = _check(client, _explained(observe_project).id, "kb:docs:1")

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert compared["calls"] == []


def test_an_explanation_outside_the_callers_scope_answers_404(
    organization, workspace, user, observe_project, licensed, explainer_on, compared
):
    _, theirs = _other_organization()
    elsewhere = _project_in(organization, _other_workspace(organization, user))
    person = _member(organization, workspace, **EDITOR)
    editor = _session(person, organization, workspace)
    hidden = (_explained(theirs).id, _explained(elsewhere).id, uuid.uuid4())
    for explanation_id in hidden:
        response = _check(editor, explanation_id)
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert compared["calls"] == []


def test_a_number_that_can_no_longer_be_read_answers_404(
    organization,
    workspace,
    user,
    observe_project,
    licensed,
    explainer_on,
    compared,
    monkeypatch,
):
    monkeypatch.setattr(explanations, "_metric_readable", lambda _: False)
    client = _session(user, organization, workspace)

    response = _check(client, _explained(observe_project).id)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert compared["calls"] == []


def test_nothing_answers_while_the_explainer_is_off(
    organization, workspace, user, observe_project, licensed, explainer_off, compared
):
    client = _session(user, organization, workspace)

    response = _check(client, _explained(observe_project).id)

    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content
    assert compared["calls"] == []


def test_a_change_with_no_same_day_answers_no_values(
    organization, workspace, observe_project, licensed, explainer_on, compared
):
    compared["found"][MODEL] = {
        "with": {"value": 60.0, "n": 30, "ci": None, "daily": []},
        "without": {"value": 10.0, "n": 30, "ci": None, "daily": []},
        "effect": None,
        "p": None,
        "share": None,
        "days": 0,
        "unit": "%",
        "also_moved": [],
    }
    person = _member(organization, workspace, **VIEWER)
    viewer = _session(person, organization, workspace)
    explanation = _explained(observe_project)

    response = _check(viewer, explanation.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "with": {"value": None, "n": 0},
        "without": {"value": None, "n": 0},
        "effect": None,
        "p": None,
        "days": 0,
        "unit": "%",
    }


def test_the_answer_keeps_only_what_the_chip_shows():
    found = {
        "with": {"value": None, "n": None},
        "without": {"value": 60.4},
        "effect": None,
        "p": None,
        "days": 7,
        "unit": None,
        "also_moved": [{"label": "Cost"}],
    }
    assert why_check.answer(found) == {
        "with": {"value": None, "n": 0},
        "without": {"value": 60.4, "n": 0},
        "effect": None,
        "p": None,
        "days": 7,
        "unit": "",
    }
    no_same_days = {
        "with": {"value": 60.0, "n": 30},
        "without": {"value": 10.0, "n": 30},
        "effect": None,
        "p": None,
        "days": 0,
        "unit": "%",
    }
    assert why_check.answer(no_same_days) == {
        "with": {"value": None, "n": 0},
        "without": {"value": None, "n": 0},
        "effect": None,
        "p": None,
        "days": 0,
        "unit": "%",
    }
