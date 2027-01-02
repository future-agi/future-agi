"""The setup preview V2 (E03 POST and E04 GET /tracer/topics/setup/preview/).

E03 returns the same running or done preview of the same project, scope and
unit for six hours, with no new workflow and no place taken in the hourly
bound it shares with the grouping preview. E04 adds the units per day
(filled once, under a lock, on the first read), the outcome buckets, the
first thing Topics would flag and the credit estimate.

ClickHouse and Temporal are never reached: counts and starts are stubbed."""

from __future__ import annotations

import sys

import pytest
from django.core.cache import cache
from rest_framework import status

from tracer.services import instant_eval_rows as rows
from tracer.services.topics import setup_preview
from tracer.tests._topics import switch_on
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import enable as enable_views
from tracer.views.topics import setup as setup_views

pytestmark = pytest.mark.django_db

PREVIEW = "/tracer/topics/setup/preview/"
GROUPS = "/tracer/topics/lenses/preview-groups/"


def absent(monkeypatch, dotted: str) -> None:
    parent, _, name = dotted.rpartition(".")
    monkeypatch.setitem(sys.modules, dotted, None)
    if parent in sys.modules and sys.modules[parent] is not None:
        monkeypatch.delattr(sys.modules[parent], name, raising=False)


def billing_module(monkeypatch, *, price=2.0, applies=True):
    module = type(sys)("ee.agenthub.topics.billing")
    module.applies = lambda organization: applies
    module.price_per_1k = lambda reading_model, org_id: price
    monkeypatch.setitem(sys.modules, "ee.agenthub.topics.billing", module)
    parent = sys.modules.get("ee.agenthub.topics")
    if parent is not None:
        monkeypatch.setattr(parent, "billing", module, raising=False)
    return module


class Counts:
    def __init__(self, monkeypatch, per_day=10):
        self.per_day = per_day
        self.calls = 0
        monkeypatch.setattr(rows, "count_population", self.count_population)

    def count_population(self, project_id, unit, filters, **kwargs):
        self.calls += 1
        return rows.Population(self.per_day, False, None, None, filters)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    from ee.usage.deployment import DeploymentMode

    switch_on(settings, monkeypatch, "turing_models")
    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: False))
    monkeypatch.setattr(setup_preview, "default_unit", lambda project: "sessions")
    absent(monkeypatch, "ee.agenthub.topics.billing")
    cache.clear()
    return settings


@pytest.fixture
def started(monkeypatch):
    calls = []
    monkeypatch.setattr(setup_views, "_start", calls.append)
    return calls


def start_preview(client, project, **body):
    return client.post(PREVIEW, {"project_id": str(project.id), **body}, format="json")


def bound_count(organization) -> int:
    return cache.get(f"topics-hourly-setup_preview:{organization.id}") or 0


# ─── E03 ─────────────────────────────────────────────────────────────────────
def test_the_same_preview_is_returned_again(
    auth_client, observe_project, organization, started
):
    first = start_preview(auth_client, observe_project)
    again = start_preview(auth_client, observe_project)

    assert first.status_code == status.HTTP_200_OK, first.content
    assert again.json()["result"]["preview_id"] == first.json()["result"]["preview_id"]
    assert len(started) == 1
    assert bound_count(organization) == 1
    entry = setup_preview.get(first.json()["result"]["preview_id"])
    assert entry["kind"] == "setup"
    assert entry["unit"] == "sessions"


def test_another_scope_is_a_new_preview(auth_client, observe_project, started):
    errored = {
        "column_id": "status",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "text",
            "filter_op": "equals",
            "filter_value": "ERROR",
        },
    }
    first = start_preview(auth_client, observe_project)
    other = start_preview(auth_client, observe_project, scope_filters=[errored])

    assert other.json()["result"]["preview_id"] != first.json()["result"]["preview_id"]
    assert len(started) == 2


def test_a_failed_preview_is_not_reused(auth_client, observe_project, started):
    first = start_preview(auth_client, observe_project).json()["result"]["preview_id"]
    setup_preview.fail(first, setup_preview.FAILED_CODE)

    again = start_preview(auth_client, observe_project).json()["result"]["preview_id"]

    assert again != first
    assert len(started) == 2


def test_setup_and_grouping_previews_share_the_hourly_bound(
    auth_client, observe_project, started, monkeypatch
):
    Counts(monkeypatch)
    monkeypatch.setattr(enable_views, "_start_lens_groups_preview", lambda i: "wf")
    assert start_preview(auth_client, observe_project).status_code == 200
    body = {
        "project_id": str(observe_project.id),
        "name": "Plan",
        "question": "Which plan is the user on?",
    }
    for _ in range(setup_views.PREVIEWS_PER_HOUR - 1):
        response = auth_client.post(GROUPS, body, format="json")
        assert response.status_code == status.HTTP_200_OK, response.content

    refused = auth_client.post(GROUPS, body, format="json")

    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"


# ─── E04: the service ────────────────────────────────────────────────────────
def test_units_per_day_are_filled_once(observe_project, organization, monkeypatch):
    counts = Counts(monkeypatch, per_day=7)
    preview_id = setup_preview.start(
        organization_id=organization.id, project_id=observe_project.id
    )

    filled = setup_preview.ensure_daily(preview_id)
    again = setup_preview.ensure_daily(preview_id)

    assert counts.calls == setup_preview.DAILY_DAYS
    assert len(filled["daily"]) == setup_preview.DAILY_DAYS
    assert filled["daily"][0]["sessions"] == 7
    assert filled["daily"][0]["date"] < filled["daily"][-1]["date"]
    assert filled["sessions_per_month"] == 7 * setup_preview.DAILY_DAYS
    assert again["daily"] == filled["daily"]


def test_a_grouping_preview_has_no_units_per_day(
    observe_project, organization, monkeypatch
):
    counts = Counts(monkeypatch)
    preview_id = setup_preview.start(
        organization_id=organization.id,
        project_id=observe_project.id,
        kind=setup_preview.LENS,
        sessions_per_month=900,
    )

    entry = setup_preview.ensure_daily(preview_id)

    assert counts.calls == 0
    assert entry["daily"] == []
    assert setup_preview.first_finding(entry) is None


def test_a_slow_count_leaves_the_days_empty(observe_project, monkeypatch):
    def unread(project_id, unit, filters, **kwargs):
        raise rows.PopulationUnavailable("no")

    monkeypatch.setattr(rows, "count_population", unread)

    assert setup_preview.daily_population(observe_project.id, "sessions", []) == []


def test_outcomes_are_shown_in_the_api_buckets():
    assert setup_preview.outcome_buckets(
        {
            "resolved": 3,
            "partially_resolved": 2,
            "unresolved": 1,
            "abandoned": 4,
            "escalated": 0,
        }
    ) == {"resolved": 3, "partial": 2, "unresolved": 5}


def _entry(topics, sampled=500):
    return {"kind": "setup", "sampled": sampled, "topics": topics}


def test_the_first_finding_ends_badly_most_among_big_topics():
    topics = [
        {
            "lens": "want",
            "name": "Refund status",
            "sessions": 100,
            "outcomes": {"resolved": 61, "unresolved": 30, "escalated": 9},
        },
        {
            "lens": "want",
            "name": "Tiny but bad",
            "sessions": 12,
            "outcomes": {"unresolved": 12},
        },
        {
            "lens": "want",
            "name": "Track an order",
            "sessions": 200,
            "outcomes": {"resolved": 190, "unresolved": 10},
        },
        {"lens": "short", "name": "Refused", "sessions": 80, "outcomes": {}},
        {
            "lens": "want",
            "name": "Other",
            "sessions": 90,
            "outcomes": {"unresolved": 90},
        },
    ]

    finding = setup_preview.first_finding(_entry(topics))

    assert finding == {
        "lens": "want",
        "name": "Refund status",
        "sessions": 100,
        "share": 0.2,
        "text": "Refund status · 61% resolved",
    }


def test_the_estimate_caps_the_first_sort(monkeypatch, organization):
    billing_module(monkeypatch, price=2.0)
    entry = {"sessions_per_month": 100_000, "daily": []}

    estimate = setup_preview.estimate(
        entry, organization=organization, reading_model="fast", coverage_rate=1.0
    )

    assert estimate["sessions_per_month"] == 100_000
    # 20,000 at 2 credits per 1,000.
    assert estimate["credits_30_days"] == 40
    assert estimate["credits_per_month"] == 40
    # A week is 7/30 of the month without daily counts: 23,333 → 47.
    assert estimate["credits_per_week"] == 47


def test_no_price_gives_no_credits(monkeypatch, organization):
    billing_module(monkeypatch, price=None)
    entry = {"sessions_per_month": 1000, "daily": [{"date": "d", "sessions": 5}]}

    estimate = setup_preview.estimate(
        entry, organization=organization, reading_model="fast", coverage_rate=1.0
    )

    assert estimate["credits_30_days"] is None
    assert estimate["credits_per_week"] is None


# ─── E04: the view ───────────────────────────────────────────────────────────
def test_a_done_preview_reads_back_with_its_v2_fields(
    auth_client, observe_project, organization, monkeypatch
):
    Counts(monkeypatch, per_day=3)
    preview_id = setup_preview.start(
        organization_id=organization.id, project_id=observe_project.id
    )
    setup_preview.finish(
        preview_id,
        {
            "population": 90,
            "sampled": 90,
            "topics": [
                {
                    "lens": "want",
                    "name": "Refunds",
                    "sessions": 60,
                    "outcomes": {
                        "resolved": 40,
                        "partially_resolved": 5,
                        "abandoned": 15,
                    },
                    "session_ids": ["s1"],
                }
            ],
        },
        sessions_per_month=None,
    )

    response = auth_client.get(f"{PREVIEW}{preview_id}/")

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["kind"] == "setup"
    assert len(result["daily"]) == setup_preview.DAILY_DAYS
    assert result["topics"][0]["outcomes"] == {
        "resolved": 40,
        "partial": 5,
        "unresolved": 15,
    }
    assert result["first_finding"]["name"] == "Refunds"
    assert result["first_finding"]["text"] == "Refunds · 67% resolved"
    assert result["estimate"]["credits_per_week"] is None
    assert result["estimate"]["credits_30_days"] is None
    assert result["estimate"]["sessions_per_month"] == 90
    # The session ids never leave the server.
    assert "session_ids" not in result["topics"][0]
    assert result["judged"] is True


@pytest.mark.parametrize("known", [False, None])
def test_a_preview_read_without_a_model_judges_nothing(
    auth_client, observe_project, organization, monkeypatch, known
):
    """The free preview groups by shared words: a session with a failed step
    reads unresolved and every other one unclear, so there is no share
    resolved to show and nothing to flag."""
    Counts(monkeypatch, per_day=3)
    preview_id = setup_preview.start(
        organization_id=organization.id, project_id=observe_project.id
    )
    outcomes = {"unclear": 57, "unresolved": 3} if known is False else {"unclear": 60}
    topics = [{"lens": "want", "name": "refund", "sessions": 60, "outcomes": outcomes}]
    found = {"population": 90, "sampled": 90, "topics": topics}
    judged = {"judged": known} if known is not None else {}
    setup_preview.finish(preview_id, found, sessions_per_month=None, **judged)

    result = auth_client.get(f"{PREVIEW}{preview_id}/").json()["result"]

    assert result["judged"] is False
    assert result["first_finding"] is None
    assert result["topics"][0]["sessions"] == 60


def test_the_preview_says_whether_a_model_read_it(
    observe_project, organization, monkeypatch
):
    from types import SimpleNamespace

    from tfc.temporal.topics import activities
    from tfc.temporal.topics.types import TopicSetupInput
    from tracer.models.topics import TopicConfig

    monkeypatch.setattr(activities, "require_license", lambda organization_id: None)
    want = {"lens": "want", "name": "Refunds", "sessions": 4}
    found = {
        "population": 4,
        "sampled": 4,
        "summarised": 4,
        "topics": [{**want, "outcomes": {"unresolved": 4}}],
        "reading_mode": "model",
    }
    library = SimpleNamespace(
        discover=lambda *a, **k: found,
        scope_with_window=lambda scope, window: [*scope, "window"],
        EmbeddingsUnavailable=type("EmbeddingsUnavailable", (Exception,), {}),
    )

    def previewed() -> bool:
        preview_id = setup_preview.start(
            organization_id=organization.id, project_id=observe_project.id
        )
        asked = TopicSetupInput(
            preview_id=preview_id,
            organization_id=str(organization.id),
            project_id=str(observe_project.id),
            scope_filters=[],
            sample_size=10,
        )
        activities.run_preview(asked, library)
        return setup_preview.is_judged(setup_preview.get(preview_id))

    # A project not set up yet is read without a model.
    assert previewed() is False
    TopicConfig.objects.create(project=observe_project, basic_only=False)
    assert previewed() is True
    # Set up to read with one, which refused: its units were read without.
    found["reading_mode"] = "basic"
    assert previewed() is False
