"""The All projects page: GET /tracer/topics/org-overview/ (E21).

Every Observe project the caller can see in its organization and workspace,
with its units, the last 7 days, how its conversations ended, its
resolution rate, the one thing worth a look and its new topics; the topics
two or more projects share by name; and the five biggest movers. Facts are
real rows; the overview's analytics and the filter read are stand-ins.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.core.cache import cache
from django.urls import include, path
from rest_framework import status

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tracer.models.project import Project
from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicReviewItem
from tracer.serializers.topics_org import TopicsOrgOverviewResponseSerializer
from tracer.services.topics import org_overview, scope
from tracer.tests._topics import (
    elsewhere,
    live,
    member,
    switch_on,
    topic,
    viewer,
    without_workspace,
)
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.org import TopicsOrgOverviewView

urlpatterns = [
    path(
        "tracer/topics/org-overview/",
        TopicsOrgOverviewView.as_view(),
        name="topics-org-overview",
    ),
    path("", include("tfc.urls")),
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

URL = "/tracer/topics/org-overview/"
END = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
START = END - timedelta(days=7)
ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}


def iso(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def query(**extra) -> dict:
    return {"start": iso(START), "end": iso(END), **extra}


class FakeOverview:
    """The overview's analytics, change cards, measures and stats."""

    def __init__(self):
        self.rows: dict[tuple[str, str], list[dict]] = {}
        self.card_sets: dict[str, dict] = {}
        self.topic_rows_calls: list[tuple] = []
        self.daily_calls: list[tuple] = []

    # analytics
    def compare_window(self, project, window, compare):
        start, end = window
        return {
            "mode": compare,
            "label": "Previous 7 days",
            "start": start - (end - start),
            "end": start,
            "marker": None,
        }

    def topic_rows(
        self,
        project,
        lens,
        *,
        window,
        compare,
        measure_id,
        unit_ids,
        topic_ids=None,
        with_why=False,
        filters=None,
        prev_unit_ids=None,
    ):
        self.topic_rows_calls.append(
            (str(project.id), lens, unit_ids, filters, prev_unit_ids)
        )
        return list(self.rows.get((str(project.id), lens), []))

    def daily(self, project, lens, topic_ids, *, window, measure_id, unit_ids):
        self.daily_calls.append((str(project.id), tuple(topic_ids), window))
        return {
            topic_id: [
                {
                    "date": f"2026-11-{day:02d}",
                    "sessions": 10,
                    "measure": 0.5 + day / 100,
                }
                for day in range(1, 15)
            ]
            for topic_id in topic_ids
        }

    # changes
    def cards(self, project, lens, *, window, compare, measure_id, unit_ids, filters):
        return self.card_sets.get(str(project.id), {"hero_id": None, "cards": []})

    # measures
    def value(self, measure_id, facts):
        total = facts.count()
        return facts.filter(outcome="resolved").count() / total if total else None

    # stats
    def significant_rate_change(self, k1, n1, k0, n0, **kwargs):
        return True


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch, "insights")
    cache.clear()
    yield settings
    cache.clear()


@pytest.fixture
def fake(monkeypatch):
    overview = FakeOverview()
    monkeypatch.setattr(
        org_overview,
        "_modules",
        lambda: SimpleNamespace(
            analytics=overview, changes=overview, measures=overview, stats=overview
        ),
    )
    monkeypatch.setattr(scope, "matching_unit_ids", lambda *args, **kwargs: None)
    monkeypatch.setattr(scope, "bound_filters", lambda request, filters: filters)
    return overview


def _project(organization, workspace, name, **fields) -> Project:
    return Project.objects.create(
        name=name,
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type=fields.pop("trace_type", "observe"),
        **fields,
    )


def _fact(project, unit_id, started_at, outcome="resolved"):
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=unit_id,
        user_id="",
        started_at=started_at,
        last_seen_at=started_at + timedelta(minutes=5),
        summary="",
        lens_readings={},
        outcome=outcome,
        failure_present=outcome != "resolved",
        signals={},
        no_tool=False,
        silent_failure=False,
        quotes=[],
        metrics={},
        attrs={},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        read_at=started_at + timedelta(minutes=10),
    )


def _row(
    topic_id,
    name,
    sessions,
    *,
    lens="want",
    value=0.6,
    previous=0.8,
    significant=True,
    chips=(),
    outcomes=None,
):
    return {
        "id": str(topic_id),
        "name": name,
        "lens": lens,
        "status": "active",
        "sessions": sessions,
        "outcomes": outcomes
        or {
            "resolved": sessions // 2,
            "partial": 0,
            "escalated": 0,
            "unresolved": sessions - sessions // 2,
            "unclear": 0,
        },
        "measure": {
            "value": value,
            "previous": previous,
            "delta": None if value is None or previous is None else value - previous,
            "significant": significant,
        },
        "chips": list(chips),
    }


def _result(response) -> dict:
    assert response.status_code == status.HTTP_200_OK, response.content
    body = response.json()
    serializer = TopicsOrgOverviewResponseSerializer(data=body)
    assert serializer.is_valid(), serializer.errors
    return body["result"]


def _by_id(result) -> dict:
    return {row["project_id"]: row for row in result["projects"]}


# ─── Who sees what ───────────────────────────────────────────────────────────
def test_only_observe_projects_of_the_callers_workspace(
    auth_client, organization, workspace, user, observe_project, project, fake
):
    live(observe_project)
    other = elsewhere(organization, user)
    live(other)

    rows = _by_id(_result(auth_client.get(URL, query())))

    assert str(observe_project.id) in rows
    assert str(other.id) not in rows
    assert str(project.id) not in rows  # not an Observe project


def test_a_member_in_no_workspace_sees_no_project(
    monkeypatch, organization, observe_project, fake
):
    live(observe_project)
    client = without_workspace(monkeypatch, organization, member(organization))

    result = _result(client.get(URL, query()))

    assert result["projects"] == []
    assert result["total"] == {"sessions": 0, "matched_sessions": 0}


def test_a_viewer_reads_it(organization, workspace, observe_project, fake):
    live(observe_project)
    response = viewer(organization, workspace).get(URL, query())
    assert response.status_code == status.HTTP_200_OK, response.content


# ─── One project ─────────────────────────────────────────────────────────────
def test_a_project_without_topics_has_no_numbers(auth_client, observe_project, fake):
    TopicConfig.objects.create(project=observe_project, status=TopicConfigStatus.OFF)

    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["topics_live"] is False
    assert row["status"] == "off"
    for key in (
        "sessions",
        "previous_sessions",
        "daily",
        "outcomes",
        "measure",
        "new_topics",
    ):
        assert row[key] is None


def test_outcomes_use_the_api_buckets(auth_client, observe_project, fake):
    live(observe_project)
    for index, outcome in enumerate(
        [
            "resolved",
            "partially_resolved",
            "abandoned",
            "unresolved",
            "escalated",
            "unclear",
        ]
    ):
        _fact(observe_project, f"s-{index}", END - timedelta(hours=2 + index), outcome)

    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["sessions"] == 6
    assert row["outcomes"] == {
        "resolved": 1,
        "partial": 1,
        "escalated": 1,
        "unresolved": 2,
        "unclear": 1,
    }


def test_a_row_says_the_share_its_counts_are_of(auth_client, observe_project, fake):
    live(observe_project)
    TopicConfig.objects.filter(project=observe_project).update(coverage_rate=0.7)

    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["coverage_rate"] == 0.7


def test_the_last_seven_days_are_zero_filled(auth_client, observe_project, fake):
    live(observe_project)
    _fact(observe_project, "today-1", END - timedelta(hours=1))
    _fact(observe_project, "today-2", END - timedelta(hours=2))
    _fact(observe_project, "three-days", END - timedelta(days=3, hours=1))
    _fact(observe_project, "before", END - timedelta(days=9))

    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["daily"] == [0, 0, 0, 1, 0, 0, 2]
    assert row["previous_sessions"] == 1
    assert row["measure"]["id"] == "resolution_rate"
    assert row["measure"]["value"] == pytest.approx(1.0)


def test_the_daily_bars_cover_the_counted_week(auth_client, observe_project, fake):
    """A window ending just after midnight: the bars are the seven 24-hour
    spans ending at its end, so they add up to the week's count and the last
    bar is a whole day, not the hour of today."""
    live(observe_project)
    end = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
    _fact(observe_project, "just-now", end - timedelta(minutes=30))
    _fact(observe_project, "last-night", end - timedelta(hours=2))
    _fact(observe_project, "first-hour", end - timedelta(days=6, hours=23))
    _fact(observe_project, "too-old", end - timedelta(days=7, hours=1))

    window = {"start": iso(end - timedelta(days=7)), "end": iso(end)}
    [row] = _result(auth_client.get(URL, query(**window)))["projects"]

    assert row["sessions"] == 3
    assert row["daily"] == [1, 0, 0, 0, 0, 0, 2]
    assert sum(row["daily"]) == row["sessions"]


def test_a_project_week_tests_a_one_point_move(
    auth_client, observe_project, fake, monkeypatch
):
    """A project's whole week is big enough that a few points' move can be
    real: the change is tested from a one-point floor, not five."""
    live(observe_project)
    _fact(observe_project, "now", END - timedelta(hours=1))
    _fact(observe_project, "before", END - timedelta(days=9))
    asked = []

    def significant(k1, n1, k0, n0, **kwargs):
        asked.append(kwargs)
        return True

    monkeypatch.setattr(fake, "significant_rate_change", significant)
    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["measure"]["significant"] is True
    assert asked == [{"min_points": 0.01}]


def test_new_topics_and_suggestions_are_counted(auth_client, observe_project, fake):
    live(observe_project)
    _fact(observe_project, "s-1", END - timedelta(hours=1))
    fake.rows[(str(observe_project.id), "want")] = [
        _row(uuid.uuid4(), "Refund status", 10, chips=["new"]),
        _row(uuid.uuid4(), "Cancel", 5),
    ]
    fake.rows[(str(observe_project.id), "short")] = [
        _row(
            uuid.uuid4(),
            "Said done but failed",
            4,
            lens="short",
            chips=["new", "no_tool"],
        ),
    ]
    TopicReviewItem.objects.create(
        project=observe_project, lens="want", proposed_name="Price match"
    )

    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["new_topics"] == 2
    assert row["suggested"] == 1


# ─── Across projects ─────────────────────────────────────────────────────────
def test_shared_topics_match_names_across_projects_only(
    auth_client, organization, workspace, observe_project, fake
):
    second = _project(organization, workspace, "Voice line")
    live(observe_project)
    live(second)
    first_id, second_id = str(observe_project.id), str(second.id)
    refund = topic(observe_project, "Refund status")
    refund_too = topic(second, "  refund STATUS ", description="")
    refund.description = "Where a refund is"
    refund.save()
    billing_want = topic(observe_project, "Billing")
    billing_short = topic(observe_project, "billing", lens="short")
    fake.rows[(first_id, "want")] = [
        _row(refund.id, "Refund status", 300),
        _row(billing_want.id, "Billing", 50),
    ]
    fake.rows[(first_id, "short")] = [
        _row(billing_short.id, "billing", 40, lens="short")
    ]
    fake.rows[(second_id, "want")] = [_row(refund_too.id, "  refund STATUS ", 120)]

    shared = _result(auth_client.get(URL, query()))["shared_topics"]

    assert [group["name"] for group in shared] == ["Refund status"]
    [group] = shared
    assert group["description"] == "Where a refund is"
    assert [part["project_id"] for part in group["per_project"]] == [
        first_id,
        second_id,
    ]
    assert group["per_project"][0]["resolved_rate"] == pytest.approx(0.5)


def test_shared_topics_leave_out_other_and_never_mix_lenses(
    auth_client, organization, workspace, observe_project, fake
):
    second = _project(organization, workspace, "Voice line")
    live(observe_project)
    live(second)
    first_id, second_id = str(observe_project.id), str(second.id)
    others = [topic(project, "Other") for project in (observe_project, second)]
    loops = [
        topic(observe_project, "Going in circles"),
        topic(second, "going in circles", lens="short"),
    ]
    fake.rows[(first_id, "want")] = [
        _row(others[0].id, "Other", 600),
        _row(loops[0].id, "Going in circles", 90),
    ]
    fake.rows[(second_id, "want")] = [_row(others[1].id, "Other", 200)]
    fake.rows[(second_id, "short")] = [
        _row(loops[1].id, "going in circles", 70, lens="short")
    ]

    shared = _result(auth_client.get(URL, query()))["shared_topics"]

    assert shared == []


def test_shared_topics_group_one_need_named_differently_by_its_centroids(
    auth_client, organization, workspace, observe_project, fake
):
    """Each project names the same need its own way ("Talk to a human",
    "Speak to a nurse"): their centroids, built with one embedding model,
    put them in one group, named by its largest part; a need that only
    sounds alike, or one built with another model, stays out."""
    from tracer.models.topics import TopicCentroid

    second = _project(organization, workspace, "Voice line")
    live(observe_project)
    live(second)
    first_id, second_id = str(observe_project.id), str(second.id)
    human = topic(observe_project, "Talk to a human")
    nurse = topic(second, "Speak to a nurse")
    bills = topic(observe_project, "Update payment method")
    copay = topic(second, "Co-pay question")
    elsewhere_model = topic(second, "Ask for a person")

    def centre(item, vector, version=1, model="text-embed-1"):
        TopicCentroid.objects.create(
            project=item.project,
            lens="want",
            taxonomy_version=version,
            topic=item,
            vector=vector,
            embed_model=model,
        )

    centre(human, [1.0, 0.1, 0.0])
    # An older version points elsewhere; the newest is read.
    centre(nurse, [0.0, 0.0, 1.0], version=1)
    centre(nurse, [0.9, 0.2, 0.05], version=2)
    centre(bills, [0.0, 1.0, 0.0])
    centre(copay, [0.6, 0.0, 0.8])
    centre(elsewhere_model, [1.0, 0.1, 0.0], model="other-embed")
    fake.rows[(first_id, "want")] = [
        _row(human.id, "Talk to a human", 300),
        _row(bills.id, "Update payment method", 200),
    ]
    fake.rows[(second_id, "want")] = [
        _row(nurse.id, "Speak to a nurse", 120),
        _row(copay.id, "Co-pay question", 90),
        _row(elsewhere_model.id, "Ask for a person", 80),
    ]

    shared = _result(auth_client.get(URL, query()))["shared_topics"]

    [group] = shared
    assert group["name"] == "Talk to a human"
    named = [(part["project_id"], part["name"]) for part in group["per_project"]]
    assert named == [(first_id, "Talk to a human"), (second_id, "Speak to a nurse")]


def test_at_most_six_shared_groups(
    auth_client, organization, workspace, observe_project, fake
):
    second = _project(organization, workspace, "Voice line")
    live(observe_project)
    live(second)
    for index in range(8):
        a = topic(observe_project, f"Need {index}")
        b = topic(second, f"need {index}")
        fake.rows.setdefault((str(observe_project.id), "want"), []).append(
            _row(a.id, f"Need {index}", 100 + index)
        )
        fake.rows.setdefault((str(second.id), "want"), []).append(
            _row(b.id, f"need {index}", 100 + index)
        )

    shared = _result(auth_client.get(URL, query()))["shared_topics"]

    assert len(shared) == 6
    assert shared[0]["name"] == "Need 7"


def test_movers_rank_moves_of_a_point_on_300_units_without_hand_offs(
    auth_client, observe_project, fake
):
    """The design's floor (a point or more, on 300 units or more), not the
    significance test: significance only colours a change."""
    live(observe_project)
    rows = [
        _row(
            uuid.uuid4(), f"Worse {index}", 400, value=0.9 - 0.1 * index, previous=0.95
        )
        for index in range(6)
    ]
    rows += [
        _row(
            uuid.uuid4(),
            "Talk to a human",
            400,
            value=0.1,
            previous=0.9,
            chips=["expected_handoff"],
        ),
        _row(uuid.uuid4(), "Noise", 400, value=0.905, previous=0.9),
        _row(uuid.uuid4(), "Thin", 299, value=0.2, previous=0.9),
        _row(uuid.uuid4(), "Other", 400, value=0.1, previous=0.9),
        _row(uuid.uuid4(), "Better", 400, value=0.6, previous=0.58, significant=False),
        _row(uuid.uuid4(), "Unknown before", 400, value=0.6, previous=None),
    ]
    fake.rows[(str(observe_project.id), "want")] = rows

    movers = _result(auth_client.get(URL, query()))["movers"]

    names = [mover["name"] for mover in movers]
    assert len(movers) == 5
    assert "Talk to a human" not in names
    assert "Noise" not in names
    assert "Thin" not in names
    assert "Other" not in names
    assert "Unknown before" not in names
    # Four largest drops, and the improvement in the last place.
    assert names[:4] == ["Worse 5", "Worse 4", "Worse 3", "Worse 2"]
    assert movers[4]["name"] == "Better"
    assert movers[4]["improved"] is True
    # The page draws an arrow and a colour on the first four only.
    assert [mover["significant"] for mover in movers] == [True] * 4 + [False]
    assert movers[0]["from"] == pytest.approx(0.95)
    assert movers[0]["to"] == pytest.approx(0.4)
    assert movers[0]["lens_name"] == "What users want"
    assert len(movers[0]["sparkline"]) == 14
    [(project_id, topic_ids, window)] = fake.daily_calls
    assert window == (END - timedelta(days=14), END)


def test_a_hand_off_topic_is_never_a_mover_even_without_its_chip(
    auth_client, observe_project, fake
):
    live(observe_project)
    nurse = topic(observe_project, "Ask for a nurse", expected_handoff=True)
    # Two other chips crowd the hand-off chip out of the row.
    fake.rows[(str(observe_project.id), "want")] = [
        _row(
            nurse.id,
            "Ask for a nurse",
            400,
            value=0.1,
            previous=0.9,
            chips=["new", "got_worse"],
        ),
        _row(uuid.uuid4(), "Refund status", 400, value=0.6, previous=0.8),
    ]

    movers = _result(auth_client.get(URL, query()))["movers"]

    assert [mover["name"] for mover in movers] == ["Refund status"]


# ─── Filters ─────────────────────────────────────────────────────────────────
def test_filters_narrow_the_counts_and_drop_the_regression_change(
    auth_client, observe_project, fake, monkeypatch
):
    live(observe_project)
    for index in range(5):
        _fact(observe_project, f"s-{index}", END - timedelta(hours=1 + index))
    fake.card_sets[str(observe_project.id)] = {
        "hero_id": "c1",
        "cards": [
            {
                "id": "c1",
                "kind": "regression",
                "topic_id": "00000000-0000-0000-0000-000000000001",
                "title": "Refund status dropped",
                "tooltip": "Fell 31 points",
                "value": {"now": 0.61, "before": 0.92, "unit": "pct", "delta": -0.31},
            }
        ],
    }

    [unfiltered] = _result(auth_client.get(URL, query()))["projects"]
    assert unfiltered["worth_a_look"]["delta"] == pytest.approx(-0.31)

    seen = []

    def matching(project_id, unit, filters, window, limit=50000):
        seen.append(filters)
        return {"s-0", "s-1"} if filters else None

    monkeypatch.setattr(scope, "matching_unit_ids", matching)
    result = _result(auth_client.get(URL, query(filters=json.dumps([ERRORED]))))

    [row] = result["projects"]
    assert result["total"] == {"sessions": 5, "matched_sessions": 2}
    assert (row["sessions"], row["sessions_all"]) == (2, 5)
    assert row["worth_a_look"]["text"] == "Refund status dropped"
    assert row["worth_a_look"]["delta"] is None
    assert seen and seen[0][0]["column_id"] == "status"
    # The topics are read on the filtered units, before and now.
    _, _, unit_ids, filters, prev_ids = fake.topic_rows_calls[-1]
    assert unit_ids == {"s-0", "s-1"}
    assert filters[0]["column_id"] == "status"
    assert prev_ids == {"s-0", "s-1"}


def test_a_release_of_another_project_compares_with_the_week_before(
    auth_client, observe_project, fake, monkeypatch
):
    live(observe_project)
    asked = []
    original = fake.compare_window

    def compare_window(project, window, compare):
        asked.append(compare)
        if compare.startswith("release:"):
            raise ValueError("unknown_release")
        return original(project, window, compare)

    monkeypatch.setattr(fake, "compare_window", compare_window)
    release = f"release:{uuid.uuid4()}"

    response = auth_client.get(URL, query(compare=release))

    assert response.status_code == status.HTTP_200_OK, response.content
    assert asked == [release, "prev7"]


# ─── Switch, licence, cache ──────────────────────────────────────────────────
def test_is_not_found_while_topics_is_off(
    auth_client, observe_project, topics_on, fake
):
    topics_on.TOPICS_TAB = False
    assert auth_client.get(URL, query()).status_code == status.HTTP_404_NOT_FOUND


def test_needs_the_insights_entitlement(auth_client, observe_project, fake):
    enterprise("turing_models")
    response = auth_client.get(URL, query())
    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert response.json()["error"]["detail"]["feature"] == "insights"


def test_an_insights_licence_alone_opens_it(auth_client, observe_project, fake):
    enterprise("insights")
    assert auth_client.get(URL, query()).status_code == status.HTTP_200_OK


def test_a_second_read_within_five_minutes_is_not_recomputed(
    auth_client, observe_project, fake
):
    live(observe_project)
    first = _result(auth_client.get(URL, query()))
    calls = len(fake.topic_rows_calls)
    again = _result(auth_client.get(URL, query()))

    assert calls > 0
    assert len(fake.topic_rows_calls) == calls
    assert first == again


def test_a_range_that_ends_before_it_starts_is_refused(
    auth_client, observe_project, fake
):
    response = auth_client.get(URL, {"start": iso(END), "end": iso(START)})
    assert response.status_code == status.HTTP_400_BAD_REQUEST


def test_without_the_analytics_the_counts_still_show(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    _fact(observe_project, "s-1", END - timedelta(hours=1))
    monkeypatch.setattr(org_overview, "_modules", lambda: None)
    monkeypatch.setattr(scope, "matching_unit_ids", lambda *args, **kwargs: None)

    result = _result(auth_client.get(URL, query()))

    [row] = result["projects"]
    assert row["sessions"] == 1
    assert result["shared_topics"] == []
    assert result["movers"] == []


def test_each_lens_is_read_on_its_data_stamp_beside_the_topics_list(
    auth_client, observe_project, monkeypatch
):
    """A project's topic rows are read with the lens's data stamp, as the
    Topics list reads its own: the two share their grouped reads' copies."""
    import functools

    from tracer.services.topics import analytics

    live(observe_project)
    _fact(observe_project, "s-1", END - timedelta(hours=1))
    monkeypatch.setattr(scope, "matching_unit_ids", lambda *args, **kwargs: None)
    stamps: dict = {}
    real = analytics.topic_rows

    @functools.wraps(real)
    def recording(project, lens, **kwargs):
        stamps[lens] = (kwargs.get("_context") or {}).get("stamp")
        return real(project, lens, **kwargs)

    monkeypatch.setattr(analytics, "topic_rows", recording)

    [row] = _result(auth_client.get(URL, query()))["projects"]

    assert row["sessions"] == 1
    assert set(stamps) == {"want", "short"}
    for lens, stamp in stamps.items():
        assert stamp == analytics.data_stamp(
            analytics._latest_read(observe_project),
            analytics._taxonomy_version(observe_project, lens),
            analytics.topics_stamp(observe_project, lens),
        )


def test_another_workspace_member_project_is_hidden(
    auth_client, organization, user, fake
):
    hidden = Project.objects.create(
        name="Hidden",
        organization=organization,
        workspace=Workspace.objects.create(
            name="Private", organization=organization, created_by=user
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    live(hidden)
    result = _result(auth_client.get(URL, query()))
    assert str(hidden.id) not in _by_id(result)


def test_each_project_names_the_rate_in_its_own_words():
    """coding-agent's own page calls the rate "Task completed": its row and
    its movers say so too, not "Resolution rate"."""
    sessions = {"one": "session", "many": "sessions"}
    assert org_overview.measure_label_for(sessions) == "Resolution rate"
    runs = {"one": "run", "many": "runs"}
    assert org_overview.measure_label_for(runs) == "Task completed"
    calls = {"one": "call", "many": "calls"}
    assert org_overview.measure_label_for(calls) == "Call resolved"
    assert org_overview.measure_label_for(None) == "Resolution rate"


def test_a_longer_compare_is_counted_at_the_windows_length():
    # Previous 30 days on a week: the 30 days' count is set against a week.
    end = datetime(2026, 12, 17, tzinfo=UTC)
    week = (end - timedelta(days=7), end)
    month_before = (week[0] - timedelta(days=30), week[0])
    assert org_overview._compare_scale(week, month_before) == pytest.approx(7 / 30)
    # As long as the window, or none: counts as they are.
    week_before = (week[0] - timedelta(days=7), week[0])
    assert org_overview._compare_scale(week, week_before) == 1
    assert org_overview._compare_scale(week, None) == 1
