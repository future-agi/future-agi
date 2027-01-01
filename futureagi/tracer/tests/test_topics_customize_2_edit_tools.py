"""The topic edit tools: POST /tracer/topics/split-suggest/ (E27) and POST
/tracer/topics/add-preview/ (E28).

A split suggestion needs Topics live (409), the model gate (402) and a place
in the organization's hourly bound (429); it is kept per topic and taxonomy
version, so asking again spends nothing, and its spend is charged as Topics
credits. The add preview needs Topics live and its own hourly bound, and is
not charged.

The suggestion, the preview and the Topics store are stubbed.
"""

from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from rest_framework import status

pytest.importorskip("ee.agenthub.topics")

from ee.agenthub.topics import split_suggest  # noqa: E402
from model_hub.models.ai_model import AIModel  # noqa: E402
from tfc.constants.levels import Level  # noqa: E402
from tfc.constants.roles import OrganizationRoles  # noqa: E402
from tracer.models.project import Project  # noqa: E402
from tracer.models.topics import TopicConfig, TopicStatus  # noqa: E402
from tracer.services.topics import add_preview, store  # noqa: E402
from tracer.tests._topics import live, switch_on, topic, viewer  # noqa: E402
from tracer.tests.test_instant_eval_insights_licensing import (  # noqa: E402
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise  # noqa: E402
from tracer.tests.test_instant_eval_insights_roles import _signed_in  # noqa: E402
from tracer.views.topics import edit_tools  # noqa: E402

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

SPLIT = "/tracer/topics/split-suggest/"
PREVIEW = "/tracer/topics/add-preview/"
OUTCOMES = {
    "u1": "resolved",
    "u2": "partially_resolved",
    "u3": "abandoned",
    "u4": "escalated",
    "u5": "unclear",
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights", "turing_models")
    monkeypatch.setattr(edit_tools, "credits_refused", lambda *args, **kwargs: None)
    cache.clear()
    yield settings
    cache.clear()


@pytest.fixture(autouse=True)
def config(observe_project):
    return live(observe_project)


class Split:
    """The stubbed split, the store it reads and the charges made."""

    def __init__(self, monkeypatch):
        self.asked = []
        self.charged = []
        self.parts = [
            {
                "name": "Late refunds",
                "unit_ids": ["u1", "u2", "u3"],
                "sessions": 3,
                "from": "cluster",
            },
            {
                "name": "Refund status",
                "unit_ids": [f"x{i}" for i in range(250)],
                "sessions": 250,
                "from": "subtopic",
            },
        ]
        monkeypatch.setattr(split_suggest, "propose_split", self.propose)
        monkeypatch.setattr(edit_tools, "charge", self.charge)
        monkeypatch.setattr(store, "facts", self.facts)
        monkeypatch.setattr(store, "assignments", self.assignments)

    def propose(self, project, topic, *, spend):
        self.asked.append(str(topic.id))
        return self.parts

    def charge(self, organization, spend, source, source_id, *, workspace_id=None):
        self.charged.append((source, str(source_id)))

    def facts(self, project, *, unit=None, window=None, unit_ids=None):
        return [
            SimpleNamespace(unit_id=unit_id, outcome=OUTCOMES.get(unit_id, "resolved"))
            for unit_id in (unit_ids or [])
        ]

    def assignments(
        self,
        project,
        lens,
        *,
        window=None,
        topic_ids=None,
        unit_ids=None,
        include_other=True,
    ):
        return [SimpleNamespace(unit_id=f"a{i}") for i in range(1000)]


@pytest.fixture
def split(monkeypatch):
    return Split(monkeypatch)


def suggest(client, project, topic_id):
    return client.post(
        SPLIT,
        {"project_id": str(project.id), "topic_id": str(topic_id)},
        format="json",
    )


def preview(client, project, lens="want", **body):
    return client.post(
        PREVIEW,
        {"project_id": str(project.id), "lens": lens, "name": "Price match", **body},
        format="json",
    )


# ─── Split suggestion ────────────────────────────────────────────────────────
def test_a_suggestion_carries_outcomes_shares_and_a_sample(
    auth_client, observe_project, split
):
    refunds = topic(observe_project, "Refunds")

    response = suggest(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    late, refund_status = response.json()["result"]["suggestions"]
    assert late == {
        "name": "Late refunds",
        "sessions": 3,
        "share": 0.003,
        "outcomes": {
            "resolved": 1,
            "partial": 1,
            "escalated": 0,
            "unresolved": 1,
            "unclear": 0,
        },
        "unit_ids_sample": ["u1", "u2", "u3"],
        "from": "cluster",
    }
    assert refund_status["share"] == 0.25
    # What the shares are of: the topic's last 30 days, which heads the
    # drawer in place of the page's own window.
    assert response.json()["result"]["total"] == 1000
    assert len(refund_status["unit_ids_sample"]) == 200
    assert refund_status["from"] == "subtopic"
    assert split.charged == [("topics", str(refunds.id))]


def test_asking_again_reads_the_kept_suggestion(auth_client, observe_project, split):
    refunds = topic(observe_project, "Refunds")
    first = suggest(auth_client, observe_project, refunds.id).json()
    second = suggest(auth_client, observe_project, refunds.id).json()
    assert first == second
    assert split.asked == [str(refunds.id)]
    assert len(split.charged) == 1


def test_a_suggestion_needs_the_model_gate(auth_client, observe_project, split):
    enterprise("topics")
    refunds = topic(observe_project, "Refunds")
    response = suggest(auth_client, observe_project, refunds.id)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert split.asked == []


def test_suggestions_past_the_hourly_bound_are_refused(
    auth_client, observe_project, split, monkeypatch
):
    assert edit_tools.SPLIT_SUGGESTS_PER_HOUR == 30
    monkeypatch.setattr(edit_tools, "SPLIT_SUGGESTS_PER_HOUR", 1)
    refunds = topic(observe_project, "Refunds")
    orders = topic(observe_project, "Orders")
    assert suggest(auth_client, observe_project, refunds.id).status_code == 200
    refused = suggest(auth_client, observe_project, orders.id)
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert split.asked == [str(refunds.id)]


def test_a_suggestion_needs_topics_live(auth_client, observe_project, split):
    TopicConfig.objects.filter(project=observe_project).update(status="off")
    refunds = topic(observe_project, "Refunds")
    response = suggest(auth_client, observe_project, refunds.id)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"


def test_a_merged_or_unknown_topic_is_not_found(auth_client, observe_project, split):
    target = topic(observe_project, "Orders")
    merged = topic(
        observe_project, "Old", status=TopicStatus.MERGED, merged_into=target
    )
    for topic_id in (merged.id, "00000000-0000-0000-0000-000000000009"):
        response = suggest(auth_client, observe_project, topic_id)
        assert response.status_code == status.HTTP_404_NOT_FOUND
    assert split.asked == []


def test_a_topic_still_sorting_gets_no_suggestion(auth_client, observe_project, split):
    fresh = topic(
        observe_project,
        "Fresh",
        sort_progress={"started_at": "2026-12-01T00:00:00+00:00", "finished_at": None},
    )
    response = suggest(auth_client, observe_project, fresh.id)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "still_sorting"


# ─── Add preview ─────────────────────────────────────────────────────────────
def _result():
    today = date(2026, 12, 9)
    return {
        "weekly_matches": 70,
        "daily": [
            {"date": today - timedelta(days=13 - i), "sessions": 10} for i in range(14)
        ],
        "sorted_today": [{"topic_id": None, "name": "Other", "sessions": 70}],
        "examples": [
            {"unit_id": f"u{i}", "excerpt": "Can you match it?", "from_topic": None}
            for i in range(5)
        ],
    }


@pytest.fixture
def previews(monkeypatch):
    calls = []

    def fake(project, config, lens, *, name, description, examples, now=None):
        calls.append({"lens": lens, "name": name, "examples": examples})
        return _result()

    monkeypatch.setattr(add_preview, "preview", fake)
    return calls


def test_a_preview_has_fourteen_days_and_five_examples(
    auth_client, observe_project, previews
):
    response = preview(auth_client, observe_project, examples=["Do you price match?"])
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert len(result["daily"]) == 14
    assert len(result["examples"]) == 5
    assert result["weekly_matches"] == 70
    assert previews == [
        {"lens": "want", "name": "Price match", "examples": ["Do you price match?"]}
    ]


def test_a_preview_needs_some_text(auth_client, observe_project, previews):
    response = preview(auth_client, observe_project, name=" ", examples=["a"])
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert previews == []


USER_LIMIT = "You've used this hour's previews. Try again in 60 min."
ORG_LIMIT = "Your organization has used this hour's previews. Try again in 60 min."


@pytest.fixture
def teammate(organization, workspace):
    """A second Member of the organization and a live project of their own."""
    project = Project.objects.create(
        name="Second Observe Project",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live(project)
    client = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    return client, project


def test_previews_past_the_hourly_bound_are_refused(
    auth_client, observe_project, previews, monkeypatch
):
    assert edit_tools.ADD_PREVIEWS_PER_USER_PER_HOUR == 200
    assert edit_tools.ADD_PREVIEWS_PER_HOUR == 1000
    monkeypatch.setattr(edit_tools, "ADD_PREVIEWS_PER_USER_PER_HOUR", 1)
    assert preview(auth_client, observe_project).status_code == 200
    refused = preview(auth_client, observe_project)
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert refused.json()["message"] == USER_LIMIT
    assert len(previews) == 1


def test_one_persons_previews_leave_a_teammate_theirs(
    auth_client, observe_project, previews, teammate, monkeypatch
):
    monkeypatch.setattr(edit_tools, "ADD_PREVIEWS_PER_USER_PER_HOUR", 1)
    assert preview(auth_client, observe_project).status_code == 200
    assert preview(auth_client, observe_project).status_code == 429
    client, project = teammate
    response = preview(client, project)
    assert response.status_code == status.HTTP_200_OK, response.content
    assert len(previews) == 2


def test_the_organizations_ceiling_spends_no_ones_own_previews(
    auth_client, observe_project, previews, teammate, monkeypatch
):
    monkeypatch.setattr(edit_tools, "ADD_PREVIEWS_PER_USER_PER_HOUR", 2)
    monkeypatch.setattr(edit_tools, "ADD_PREVIEWS_PER_HOUR", 1)
    assert preview(auth_client, observe_project).status_code == 200
    client, project = teammate
    refused = preview(client, project)
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert refused.json()["message"] == ORG_LIMIT
    monkeypatch.setattr(edit_tools, "ADD_PREVIEWS_PER_HOUR", 1000)
    assert preview(client, project).status_code == 200
    assert preview(client, project).status_code == 200
    assert len(previews) == 3


def test_a_preview_needs_topics_live(auth_client, observe_project, previews):
    TopicConfig.objects.filter(project=observe_project).update(status="off")
    response = preview(auth_client, observe_project)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "topics_off"


def test_a_preview_without_comparable_vectors_says_so(
    auth_client, observe_project, monkeypatch
):
    def unavailable(*args, **kwargs):
        raise add_preview.PreviewUnavailable()

    monkeypatch.setattr(add_preview, "preview", unavailable)
    response = preview(auth_client, observe_project)
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "embeddings_unavailable"


def test_a_list_lens_has_no_preview(auth_client, observe_project, config, previews):
    config.lenses = [
        "want",
        {
            "id": "reason",
            "name": "Reason",
            "question": "Why?",
            "mode": "list",
            "labels": ["Late", "Lost"],
        },
    ]
    config.save(update_fields=["lenses"])
    response = preview(auth_client, observe_project, lens="reason")
    assert response.status_code == status.HTTP_409_CONFLICT
    assert response.json()["code"] == "list_lens"
    assert previews == []


def test_a_viewer_can_use_neither_tool(
    organization, workspace, observe_project, split, previews
):
    client = viewer(organization, workspace)
    refunds = topic(observe_project, "Refunds")
    assert suggest(client, observe_project, refunds.id).status_code == 403
    assert preview(client, observe_project).status_code == 403
    assert split.asked == []
    assert previews == []
