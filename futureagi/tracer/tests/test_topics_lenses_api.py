"""A project's own lenses: POST /tracer/topics/lenses/ and POST
/tracer/topics/lenses/preview/.

Trying a lens reads a few sessions through it and stores nothing; a list
lens answers with its labels. It needs the model gate (402) and a place in
the organization's hourly bound (429), and its model spend is charged on
Cloud. Adding a lens needs Topics live for the project (409 until then).

The sample, the session text and every model reply are stubbed: nothing
reads ClickHouse or leaves the process.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from rest_framework import status

pytest.importorskip("ee.agenthub.topics")

from ee.agenthub.insights import units  # noqa: E402
from ee.agenthub.insights.units import UnitText  # noqa: E402
from ee.agenthub.topics import summarise  # noqa: E402
from tracer.models.topics import Topic, TopicConfig, TopicEdit  # noqa: E402
from tracer.services import instant_eval_rows as rows  # noqa: E402
from tracer.tests._topics import live, switch_on, viewer  # noqa: E402
from tracer.tests.test_instant_eval_insights_licensing import (  # noqa: E402
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise  # noqa: E402
from tracer.views.topics import lenses as lens_views  # noqa: E402

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

LENSES = "/tracer/topics/lenses/"
PREVIEW = "/tracer/topics/lenses/preview/"
START = datetime(2026, 11, 1, tzinfo=UTC)
END = datetime(2026, 12, 1, tzinfo=UTC)
SESSION_IDS = [f"s{i}" for i in range(20)]
REASONS = ["Late", "Damaged", "Wrong size"]
QUESTION = "Why did the user ask for a refund?"


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    from ee.usage.deployment import DeploymentMode

    switch_on(settings, monkeypatch, "turing_models")
    # Not billed: off Cloud nothing is priced or charged.
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: False))
    return settings


class Sessions:
    """The stubbed sample, session text and fast-model replies."""

    def __init__(self, monkeypatch):
        self.prompts = []
        self.picked = []
        monkeypatch.setattr(rows, "count_population", self.count_population)
        monkeypatch.setattr(rows, "pick_rows", self.pick_rows)
        monkeypatch.setattr(units, "load_sessions", self.load_sessions)
        monkeypatch.setattr(summarise, "chat_json", self.reply)

    def count_population(self, project_id, unit, filters, **kwargs):
        return rows.Population(len(SESSION_IDS), False, START, END, filters)

    def pick_rows(self, project_id, unit, filters, *, n, after, **kwargs):
        self.picked.append(n)
        return [(sid, index) for index, sid in enumerate(SESSION_IDS[:n])]

    def load_sessions(self, project_id, session_ids, **kwargs):
        # s1 has nothing to read; the rest come back out of order.
        return {
            sid: UnitText(
                unit_id=sid,
                session_id=sid,
                content="" if sid == "s1" else f"User: refund please (case {sid})",
                excerpt=f"refund please ({sid})",
            )
            for sid in reversed(list(session_ids))
        }

    def reply(self, system, user, **kwargs):
        self.prompts.append(user)
        case = int(re.search(r"\(case s(\d+)\)", user).group(1))
        spend = kwargs.get("spend")
        if spend is not None:
            spend.add(0.002, 400, 40)
        # One answer is none of the lens's labels.
        label = "Lost" if case == 4 else REASONS[case % 3]
        return {
            "summary": f"Case {case}.",
            "lenses": {"q1": {"answer": f"Because {label}.", "label": label}},
            "outcome": "resolved",
        }


@pytest.fixture
def sessions(monkeypatch):
    return Sessions(monkeypatch)


def try_lens(client, project, **body):
    return client.post(
        PREVIEW,
        {"project_id": str(project.id), "question": QUESTION, **body},
        format="json",
    )


def add_lens(client, project, **body):
    lens = {"name": "Refund reason", "question": QUESTION, **body}
    return client.post(LENSES, {"project_id": str(project.id), **lens}, format="json")


# ─── Trying a lens ───────────────────────────────────────────────────────────
def test_a_preview_labels_five_sessions_and_stores_nothing(
    auth_client, observe_project, sessions
):
    response = try_lens(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    # In the sample's order, past the session with nothing to read.
    assert [row["session_id"] for row in result["rows"]] == [
        "s0",
        "s2",
        "s3",
        "s4",
        "s5",
    ]
    assert result["rows"][0] == {
        "session_id": "s0",
        "excerpt": "refund please (s0)",
        "label": "Late",
    }
    assert len(sessions.prompts) == 5
    assert all(QUESTION in prompt for prompt in sessions.prompts)
    assert not TopicConfig.objects.exists()
    assert not Topic.objects.exists()
    assert not TopicEdit.objects.exists()


def test_a_list_lens_answers_with_its_labels(auth_client, observe_project, sessions):
    response = try_lens(auth_client, observe_project, mode="list", labels=REASONS)

    assert response.status_code == status.HTTP_200_OK, response.content
    rows_shown = response.json()["result"]["rows"]
    labels = {row["session_id"]: row["label"] for row in rows_shown}
    assert labels == {
        "s0": "Late",
        "s2": "Wrong size",
        "s3": "Late",
        # An answer outside the labels is Other.
        "s4": "Other",
        "s5": "Wrong size",
    }
    assert all('"Damaged"' in prompt for prompt in sessions.prompts)


@pytest.mark.parametrize(
    "body",
    [
        {"question": ""},
        {"mode": "list"},
        {"mode": "list", "labels": ["Late", "Late"]},
        {"mode": "auto", "labels": ["Late"]},
        {"sample_size": 50},
    ],
)
def test_a_preview_refuses_an_invalid_lens(
    auth_client, observe_project, sessions, body
):
    response = try_lens(auth_client, observe_project, **body)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert sessions.prompts == []


def test_a_preview_redacts_what_it_shows_when_the_project_redacts(
    auth_client, observe_project, sessions, monkeypatch
):
    TopicConfig.objects.create(project=observe_project, redact_pii=True)
    one = UnitText(
        unit_id="s0",
        session_id="s0",
        content="User: refund jane@example.com (case s0)",
        excerpt="refund jane@example.com",
    )
    monkeypatch.setattr(units, "load_sessions", lambda *a, **k: {"s0": one})

    response = try_lens(auth_client, observe_project, sample_size=1)

    assert response.status_code == status.HTTP_200_OK, response.content
    (row,) = response.json()["result"]["rows"]
    assert "jane@example.com" not in row["excerpt"]
    assert "jane@example.com" not in sessions.prompts[0]


def test_a_preview_needs_the_model_gate(auth_client, observe_project, sessions):
    enterprise("topics")
    response = try_lens(auth_client, observe_project)
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["code"] == "CAPABILITY_DENIED"
    assert sessions.prompts == []


def test_previews_past_the_hourly_bound_are_refused(
    auth_client, observe_project, sessions, monkeypatch
):
    monkeypatch.setattr(lens_views, "LENS_PREVIEWS_PER_HOUR", 1)
    assert try_lens(auth_client, observe_project).status_code == status.HTTP_200_OK
    refused = try_lens(auth_client, observe_project)
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert len(sessions.prompts) == 5


def test_a_preview_is_charged_on_cloud(
    auth_client, observe_project, sessions, monkeypatch
):
    from decimal import Decimal

    from ee.usage.deployment import DeploymentMode
    from ee.usage.schemas.billing_config import BillingConfigSchema
    from ee.usage.schemas.events import CheckResult
    from ee.usage.services.config import BillingConfig

    config = BillingConfig(
        BillingConfigSchema(
            plans={},
            dimensions={},
            pricing_tiers={},
            entitlements={},
            api_call_types={},
            ee_bands={},
            ai_credit_models={},
            ai_cost_markup=Decimal("1.2"),
            eval_per_run_fee=Decimal("0.0005"),
        )
    )
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    monkeypatch.setattr(BillingConfig, "get", staticmethod(lambda: config))
    monkeypatch.setattr(
        "ee.usage.services.metering.check_usage",
        lambda org_id, event_type, amount=1: CheckResult(allowed=True),
    )
    events = []
    monkeypatch.setattr("ee.usage.services.emitter.emit", events.append)

    response = try_lens(auth_client, observe_project)

    assert response.status_code == status.HTTP_200_OK, response.content
    (event,) = events
    assert event.properties["source"] == "topics_lens_preview"
    assert event.properties["source_id"] == str(observe_project.id)
    assert event.properties["workspace_id"] == str(observe_project.workspace_id)
    assert event.properties["model_calls"] == 5
    assert event.amount > 0


def test_a_viewer_cannot_try_a_lens(organization, workspace, observe_project, sessions):
    response = try_lens(viewer(organization, workspace), observe_project)
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert sessions.prompts == []


# ─── Adding a lens ───────────────────────────────────────────────────────────
def test_adding_a_lens_needs_topics_live(auth_client, observe_project):
    refused = add_lens(auth_client, observe_project)
    assert refused.status_code == status.HTTP_409_CONFLICT, refused.content
    assert refused.json()["code"] == "topics_off"
    assert not TopicConfig.objects.exists()

    TopicConfig.objects.create(project=observe_project)
    refused = add_lens(auth_client, observe_project)
    assert refused.status_code == status.HTTP_409_CONFLICT
    assert TopicConfig.objects.get(project=observe_project).lenses == []


def test_a_lens_is_added_to_a_live_project(auth_client, observe_project, monkeypatch):
    starts = []
    monkeypatch.setattr(
        "tracer.views.topics.lenses._start_lens_backfill",
        lambda *args: starts.append(args),
    )
    config = live(observe_project)

    response = add_lens(auth_client, observe_project, mode="list", labels=REASONS)

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"] == {
        "lens_id": "refund-reason",
        "status": "sorting",
        "estimate": {"sessions_per_month": 0, "credits_per_month": None},
    }
    assert starts[0][0] == str(observe_project.id)
    config.refresh_from_db()
    assert config.lenses == [
        "want",
        "short",
        "feel",
        {
            "id": "refund-reason",
            "enabled": True,
            "name": "Refund reason",
            "question": QUESTION,
            "mode": "list",
            "labels": REASONS,
        },
    ]
    # The same name again gets its own id.
    again = add_lens(auth_client, observe_project)
    assert again.json()["result"]["lens_id"] == "refund-reason-2"


def test_a_viewer_cannot_add_a_lens(organization, workspace, observe_project):
    live(observe_project)
    response = add_lens(viewer(organization, workspace), observe_project)
    assert response.status_code == status.HTTP_403_FORBIDDEN
    assert TopicConfig.objects.get(project=observe_project).lenses == []


def test_both_routes_need_the_topics_feature(auth_client, observe_project, sessions):
    enterprise("turing_models")
    live(observe_project)
    for response in (
        try_lens(auth_client, observe_project),
        add_lens(auth_client, observe_project),
    ):
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error"]["detail"]["feature"] == "insights"
    assert sessions.prompts == []


def test_both_routes_are_not_found_while_topics_is_off(
    auth_client, observe_project, sessions, topics_on
):
    topics_on.TOPICS_TAB = False
    live(observe_project)
    assert try_lens(auth_client, observe_project).status_code == 404
    assert add_lens(auth_client, observe_project).status_code == 404
    assert sessions.prompts == []
