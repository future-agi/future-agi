"""Restore on a change explanation whose cause is a prompt version: which
earlier version it offers, when it offers none, and that the explanation's
read serves the plan only for a completed explanation while the explainer is
on.

Signed-in callers sign in for real, as in test_why_markers.py.
"""

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from model_hub.services.prompt_service import set_default_prompt_version
from tracer.models.why import COMPLETED, RUNNING, WhyExplanation
from tracer.services.why import lanes, lookup, prompt_restore
from tracer.services.why.collectors.prompt import FROM_PROMPTS
from tracer.tests.test_why_markers import _session

pytestmark = pytest.mark.django_db

EXPLANATIONS = "/tracer/why/explanations/"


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
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


@pytest.fixture
def explainer_off(settings):
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = False


def _template(project, user, name="Support", workspace=None):
    return PromptTemplate.objects.create(
        name=name,
        organization=project.organization,
        workspace=workspace or project.workspace,
        created_by=user,
    )


def _version(template, name, hours_ago, *, draft=False, default=False):
    """A version of ``template`` created ``hours_ago`` hours ago."""
    version = PromptVersion.objects.create(
        original_template=template,
        template_version=name,
        is_draft=draft,
        is_default=default,
    )
    PromptVersion.all_objects.filter(pk=version.pk).update(
        created_at=timezone.now() - timedelta(hours=hours_ago)
    )
    version.refresh_from_db()
    return version


def _prompt_event(version_id, key=None):
    """The prompt lane's event for a version, as the collector names it and
    the snapshot keeps it."""
    event = lanes.event(
        "prompt",
        key or str(version_id),
        timezone.now() - timedelta(hours=2),
        "Support v2.4",
        FROM_PROMPTS,
        ref=str(version_id),
    )
    return {**event, "at": event["at"].isoformat()}


def _explained(project, event, **fields):
    result = {
        "family": "agent",
        "verdict": {"kind": "cause", "headline": "Support v2.4 · 30 of 31 points"},
        "cause_event_id": event["id"],
        "events": [event],
        "waterfall": [],
    }
    values = {
        "project": project,
        "organization_id": project.organization_id,
        "workspace_id": project.workspace_id,
        "status": COMPLETED,
        "request": {"label": "Refund status"},
        "result": result,
        "snapshot_at": timezone.now(),
        **fields,
    }
    return WhyExplanation.no_workspace_objects.create(**values)


@pytest.fixture
def story(observe_project, user):
    """Support's versions: v2.1 and v2.3 released before v2.4, a draft
    between them, v2.5 after it, and v2.4 the default that caused the
    change."""
    template = _template(observe_project, user)
    oldest = _version(template, "v2.1", 50)
    _version(template, "v2.2", 40, draft=True)
    earlier = _version(template, "v2.3", 30)
    cause = _version(template, "v2.4", 20, default=True)
    _version(template, "v2.5", 10)
    return {
        "template": template,
        "oldest": oldest,
        "earlier": earlier,
        "cause": cause,
    }


# ─── The plan ────────────────────────────────────────────────────────────────
def test_the_plan_offers_the_newest_earlier_released_version(observe_project, story):
    explanation = _explained(observe_project, _prompt_event(story["cause"].id))
    template, earlier, cause = story["template"], story["earlier"], story["cause"]
    assert prompt_restore.plan(explanation) == {
        "template_id": str(template.id),
        "template_name": "Support",
        "cause": {"id": str(cause.id), "version": "v2.4", "is_default": True},
        "restore": {"id": str(earlier.id), "version": "v2.3", "is_default": False},
    }


def test_a_better_version_that_ran_less_is_not_undone(observe_project, story):
    """The drop came from v2.4 giving way to the version before it: making
    that one the default would add to it."""
    event = _prompt_event(story["cause"].id)
    explanation = _explained(observe_project, event)
    explanation.result["comparisons"] = {
        event["id"]: {"shares": {"before": 0.8, "after": 0.2}}
    }
    assert prompt_restore.plan(explanation) is None
    assert lookup.cause_word(explanation.result) == "Support v2.4 ran less"
    explanation.result["comparisons"][event["id"]]["shares"]["after"] = 1.0
    assert prompt_restore.plan(explanation) is not None
    assert lookup.cause_word(explanation.result) == "Support v2.4"


def test_the_plan_reads_whether_each_version_is_the_default_now(observe_project, story):
    explanation = _explained(observe_project, _prompt_event(story["cause"].id))
    set_default_prompt_version(
        template=story["template"], version_id=story["earlier"].id
    )
    plan = prompt_restore.plan(explanation)
    assert plan is not None
    assert plan["restore"]["is_default"] is True
    assert plan["cause"]["is_default"] is False


def test_only_drafts_before_the_cause_offer_nothing(observe_project, user):
    template = _template(observe_project, user)
    _version(template, "v1", 30, draft=True)
    cause = _version(template, "v2", 20)
    explanation = _explained(observe_project, _prompt_event(cause.id))
    assert prompt_restore.plan(explanation) is None


def test_a_first_version_offers_nothing(observe_project, user):
    template = _template(observe_project, user)
    cause = _version(template, "v1", 20)
    _version(template, "v2", 10)
    explanation = _explained(observe_project, _prompt_event(cause.id))
    assert prompt_restore.plan(explanation) is None


def test_another_templates_versions_are_not_offered(observe_project, user):
    other = _template(observe_project, user, name="Billing")
    _version(other, "v1", 30)
    template = _template(observe_project, user)
    cause = _version(template, "v1", 20)
    explanation = _explained(observe_project, _prompt_event(cause.id))
    assert prompt_restore.plan(explanation) is None


def test_a_version_in_another_workspaces_template_offers_nothing(
    observe_project, organization, user
):
    elsewhere = Workspace.objects.create(
        name="Elsewhere", organization=organization, created_by=user
    )
    hidden = _template(observe_project, user, workspace=elsewhere)
    _version(hidden, "v2.3", 30)
    cause = _version(hidden, "v2.4", 20)
    explanation = _explained(observe_project, _prompt_event(cause.id))
    assert prompt_restore.plan(explanation) is None


def test_a_deleted_earlier_version_is_skipped(observe_project, story):
    PromptVersion.all_objects.filter(pk=story["earlier"].pk).update(deleted=True)
    explanation = _explained(observe_project, _prompt_event(story["cause"].id))
    plan = prompt_restore.plan(explanation)
    assert plan is not None
    assert plan["restore"]["id"] == str(story["oldest"].id)


def test_no_plan_for_a_cause_that_is_not_a_known_prompt_version(observe_project, story):
    cause = story["cause"]
    label_move = _prompt_event(cause.id, key="label-7")
    model = {
        **_prompt_event(cause.id),
        "kind": "model",
        "id": f"model:gpt-4.1:{timezone.now():%Y%m%dT%H%M}",
    }
    for event in (
        label_move,
        model,
        _prompt_event(uuid.uuid4()),
        {**_prompt_event(cause.id), "ref": ""},
        {**_prompt_event(cause.id), "ref": "attr:Support@v2.4"},
        {**_prompt_event(cause.id), "ref": None},
    ):
        explanation = _explained(observe_project, event)
        assert prompt_restore.plan(explanation) is None, event


def test_no_plan_before_the_snapshot_or_without_a_cause(observe_project, story):
    event = _prompt_event(story["cause"].id)
    running = _explained(observe_project, event, status=RUNNING, snapshot_at=None)
    assert prompt_restore.plan(running) is None
    for result in (
        {},
        {"cause_event_id": None, "events": [event]},
        {"cause_event_id": "prompt:gone", "events": [event]},
        {"cause_event_id": event["id"], "events": "not a list"},
        {"cause_event_id": event["id"], "events": [None, "x"]},
    ):
        explanation = _explained(observe_project, event, result=result)
        assert prompt_restore.plan(explanation) is None, result


# ─── The explanation's read ──────────────────────────────────────────────────
def test_the_detail_serves_the_plan_for_a_completed_explanation(
    organization, workspace, user, observe_project, story, licensed, explainer_on
):
    client = _session(user, organization, workspace)
    event = _prompt_event(story["cause"].id)
    completed = _explained(observe_project, event)
    response = client.get(f"{EXPLANATIONS}{completed.id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    plan = response.json()["result"]["prompt_restore"]
    assert plan["restore"] == {
        "id": str(story["earlier"].id),
        "version": "v2.3",
        "is_default": False,
    }
    assert plan["template_id"] == str(story["template"].id)

    running = _explained(observe_project, event, status=RUNNING, snapshot_at=None)
    response = client.get(f"{EXPLANATIONS}{running.id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert "prompt_restore" not in response.json()["result"]

    unknown = _explained(observe_project, _prompt_event(uuid.uuid4()))
    response = client.get(f"{EXPLANATIONS}{unknown.id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["prompt_restore"] is None


def test_the_detail_serves_no_plan_while_the_explainer_is_off(
    organization, workspace, user, observe_project, story, licensed, explainer_off
):
    client = _session(user, organization, workspace)
    explanation = _explained(observe_project, _prompt_event(story["cause"].id))
    response = client.get(f"{EXPLANATIONS}{explanation.id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert "prompt_restore" not in response.json()["result"]
