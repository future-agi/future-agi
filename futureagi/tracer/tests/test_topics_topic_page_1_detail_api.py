"""A live topic's page over HTTP: GET /tracer/topics/<topic_id>/ (E10),
.../concentration/ (E10b) and .../units/ (E10u).

Each needs the Topics entitlement (402 without it), answers 404 while
Topics is off, for a project or topic the caller can't read and for an
unknown topic, and 409 before initial discovery. Viewers may read previously
sorted results while processing is paused for credits. Bad windows,
measures, comparisons and attributes are 400. Hub filters narrow through
the filters' reader (faked here through sys.modules). The routes are
mounted here too, so the tests run before the shared urls.py gains them.
"""

from __future__ import annotations

import json
import sys
import types
import uuid
from datetime import timedelta

import pytest
from django.urls import include, path
from django.utils import timezone
from rest_framework import status

from accounts.models.organization import Organization
from tracer.models.topics import (
    TopicAssignment,
    TopicConfig,
    TopicConfigStatus,
    TopicSessionFact,
    TopicStatus,
)
from tracer.services.topics import topic_detail
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_instant_eval_insights_licensing import enterprise
from tracer.views.topics.topic import (
    TopicConcentrationView,
    TopicDetailView,
    TopicUnitsView,
)

urlpatterns = [
    path(
        "tracer/topics/<uuid:topic_id>/",
        TopicDetailView.as_view(),
        name="topics-topic-detail-under-test",
    ),
    path(
        "tracer/topics/<uuid:topic_id>/concentration/",
        TopicConcentrationView.as_view(),
        name="topics-topic-concentration-under-test",
    ),
    path(
        "tracer/topics/<uuid:topic_id>/units/",
        TopicUnitsView.as_view(),
        name="topics-topic-units-under-test",
    ),
    path("", include("tfc.urls")),
]

pytestmark = [pytest.mark.django_db, pytest.mark.urls(__name__)]

ERRORED = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
TOPIC_KEYS = {
    "id",
    "name",
    "lens",
    "parent_id",
    "status",
    "origin",
    "sessions",
    "share",
    "users",
    "outcomes",
    "feelings",
    "measure",
    "cost",
    "sparkline",
    "chips",
    "has_children",
    "position",
    "sorting",
    "why",
    "description",
    "first_seen_at",
    "origin_ref",
    "merged_into",
    "hidden",
    "human_locked",
    "expected_handoff",
    "root_cause",
    "silent_failure",
}
RESULT_KEYS = {
    "topic",
    "lens",
    "unit",
    "unit_label",
    "source",
    "metrics",
    "series",
    "markers",
    "alert",
    "subtopics",
    "cross_lens",
    "signals",
    "concentration",
    "story",
    # The page's own keys beside the contract's.
    "compare",
    "goal",
    "goal_why",
    "count_goal",
    "measure_average",
    "errors",
    "route",
    "outcome_labels",
    "series_days",
}
METRIC_KEYS = {
    "id",
    "label",
    "value",
    "previous",
    "delta",
    "significant",
    "unit",
    "why",
    "higher_is_better",
    "delta_unit",
    "hint",
    "why_metric",
}
CARD_KEYS = {"kind", "property", "answer", "values", "worst", "folded", "note"}
VALUE_KEYS = {
    "v",
    "label",
    "sessions",
    "value",
    "worse",
    "rest",
    "all",
    "is_other",
    "is_unset",
    "cut",
}
PROMPT = {
    "key": "prompt_version",
    "type": "system",
    "value_type": "string",
    "label": "Prompt version",
}


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    # The other chunks' modules stay out: the numbers come from the page.
    monkeypatch.setattr(topic_detail, "_optional", lambda name: None)
    return settings


def get(client, project, topic_id, suffix="", **query):
    return client.get(
        f"/tracer/topics/{topic_id}/{suffix}",
        {"project_id": str(project.id), **query},
    )


def sorted_into(project, into, n=1, *, days_ago=1.0, attrs=None, outcome="resolved"):
    """``n`` readings sorted into ``into``, ``days_ago`` days back; their
    facts, oldest first when ``days_ago`` is a list."""
    ages = days_ago if isinstance(days_ago, list) else [days_ago] * n
    facts = []
    for age in ages:
        at = timezone.now() - timedelta(days=age)
        fact = TopicSessionFact.objects.create(
            project=project,
            unit="sessions",
            unit_id=str(uuid.uuid4()),
            user_id="",
            started_at=at,
            last_seen_at=at,
            summary="Asked where a refund is",
            lens_readings={},
            outcome=outcome,
            sentiment=None,
            feeling="",
            failure_present=False,
            failure_mode="",
            signals={},
            no_tool=False,
            silent_failure=False,
            language="",
            quotes=[],
            broke_turn=None,
            metrics={},
            attrs=dict(attrs or {}),
            evals={},
            embeddings={},
            embed_model="hash-v1",
            reading_mode="model",
            reads=1,
            read_at=at,
        )
        if into is not None:
            TopicAssignment.objects.create(
                project=project,
                lens=into.lens,
                fact=fact,
                unit_id=fact.unit_id,
                started_at=at,
                topic=into,
                distance=0.1,
                assigned_by="centroid",
                taxonomy_version=1,
            )
        facts.append(fact)
    return facts


def fake_scope(monkeypatch, found):
    module = types.ModuleType("tracer.services.topics.scope")
    module.calls = []

    class ScopeUnavailable(ValueError):
        pass

    def matching_unit_ids(project_id, unit, filters, window, limit=50000):
        module.calls.append((project_id, unit, filters, window))
        if isinstance(found, Exception):
            raise found
        return found

    module.ScopeUnavailable = ScopeUnavailable
    module.bound_filters = lambda request, filters: filters
    module.matching_unit_ids = matching_unit_ids
    monkeypatch.setitem(sys.modules, module.__name__, module)
    return module


# ─── Licence, switch, scope, live ────────────────────────────────────────────
@pytest.mark.parametrize("suffix", ["", "units/"])
def test_needs_the_entitlement(auth_client, observe_project, suffix):
    # Neither Topics nor Insights (which carries Topics).
    enterprise("turing_models")
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    response = get(auth_client, observe_project, refunds.id, suffix)

    assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, response.content


def test_not_found_while_topics_is_off(auth_client, observe_project, topics_on):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    topics_on.TOPICS_TAB = False

    assert get(auth_client, observe_project, refunds.id).status_code == 404


def test_other_projects_and_unknown_topics_are_not_found(
    auth_client, observe_project, organization, user
):
    live(observe_project)
    for hidden in (
        elsewhere(organization, user),
        elsewhere(Organization.objects.create(name="Elsewhere"), user),
    ):
        live(hidden)
        theirs = topic(hidden, "Refund status")
        assert get(auth_client, hidden, theirs.id).status_code == 404
        # Their topic, asked through a project the caller can read.
        assert get(auth_client, observe_project, theirs.id).status_code == 404
    assert get(auth_client, observe_project, uuid.uuid4()).status_code == 404


def test_a_topic_of_another_lens_is_not_found_before_it_is_read(
    auth_client, observe_project, monkeypatch
):
    """The page's address names its lens: a topic of another lens answers
    404 at once, without the page's reads."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    assert get(auth_client, observe_project, refunds.id, lens="want").status_code == 200
    monkeypatch.setattr(
        topic_detail, "detail", lambda *a, **k: pytest.fail("read the page")
    )

    response = get(auth_client, observe_project, refunds.id, lens="short")

    assert response.status_code == 404


def test_a_removed_topic_is_not_found_but_a_hidden_one_is(auth_client, observe_project):
    """A topic a person added and then undid (or hid), or a part of an
    undone split, is removed: its page is gone, not "Hidden from the Topics
    list" with Show it. A topic only hidden keeps its page."""
    live(observe_project)
    added = topic(
        observe_project,
        "Flaky test retry",
        status=TopicStatus.HIDDEN,
        origin_ref={"seed": {"unit_ids": ["u1"]}, "removed": True},
    )
    hidden = topic(observe_project, "Warranty claim", status=TopicStatus.HIDDEN)

    assert get(auth_client, observe_project, added.id).status_code == 404
    assert get(auth_client, observe_project, hidden.id).status_code == 200


@pytest.mark.parametrize(
    "config_status",
    [
        None,
        TopicConfigStatus.OFF,
        TopicConfigStatus.BACKFILLING,
        TopicConfigStatus.PREVIEWING,
    ],
)
def test_conflicts_until_topics_is_live(auth_client, observe_project, config_status):
    if config_status is not None:
        TopicConfig.objects.create(
            project=observe_project, enabled=True, status=config_status
        )
    refunds = topic(observe_project, "Refund status")

    response = get(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "topics_off"


@pytest.mark.parametrize(
    "config_status", [TopicConfigStatus.LIVE, TopicConfigStatus.PAUSED_CREDITS]
)
def test_a_viewer_may_read(organization, workspace, observe_project, config_status):
    config = TopicConfig.objects.create(
        project=observe_project, enabled=True, status=config_status
    )
    refunds = topic(observe_project, "Refund status")
    sorted_into(observe_project, refunds, 2)
    client = viewer(organization, workspace)

    response = get(client, observe_project, refunds.id)
    assert response.status_code == 200
    assert response.json()["result"]["topic"]["sessions"] == 2
    assert get(client, observe_project, refunds.id, "units/").status_code == 200
    config.refresh_from_db()
    assert config.status == config_status


@pytest.mark.parametrize(
    "query",
    [
        {"start": "2026-12-08T00:00:00Z", "end": "2026-12-08T00:00:00Z"},
        {"start": "2026-12-09T00:00:00Z", "end": "2026-12-01T00:00:00Z"},
        {"measure": "not_a_measure"},
        {"compare": "yesterday"},
        {"part": "strip"},
    ],
)
def test_bad_requests(auth_client, observe_project, query):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    response = get(auth_client, observe_project, refunds.id, **query)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


# ─── E10 ─────────────────────────────────────────────────────────────────────
def test_the_page_carries_every_contract_key(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status", description="Where is my money")
    sorted_into(observe_project, refunds, 3)

    response = get(auth_client, observe_project, refunds.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert RESULT_KEYS <= set(result)
    assert TOPIC_KEYS <= set(result["topic"])
    assert result["topic"]["id"] == str(refunds.id)
    assert result["topic"]["sessions"] == 3
    assert result["topic"]["description"] == "Where is my money"
    assert result["topic"]["hidden"] is False
    assert result["lens"] == {"id": "want", "name": "What users want"}
    assert result["unit"] == "sessions"
    assert result["unit_label"] == {"one": "session", "many": "sessions"}
    assert result["source"] == "live"
    assert result["story"] in {"silent", "concentrated", "falls_short", "default"}
    assert result["metrics"]
    for cell in result["metrics"]:
        assert METRIC_KEYS <= set(cell)
    # What the changes are measured against, named, and the series' span.
    assert result["compare"]["mode"] == "prev7"
    assert result["compare"]["label"] == "Previous 7 days"
    assert result["series_days"] == 14
    # The whole page is never marked partial.
    assert "partial" not in result


def test_the_head_carries_the_header_and_strip_marked_partial(
    auth_client, observe_project
):
    """part=head: the same row and strip as the whole page, every contract
    key present, the sections below the strip empty and ``partial`` set."""
    live(observe_project)
    refunds = topic(observe_project, "Refund status", description="Where is my money")
    sorted_into(observe_project, refunds, 3, attrs={"prompt_version": "v2.4"})

    whole = get(auth_client, observe_project, refunds.id).json()["result"]
    response = get(auth_client, observe_project, refunds.id, part="head")

    assert response.status_code == status.HTTP_200_OK, response.content
    head = response.json()["result"]
    assert RESULT_KEYS <= set(head)
    assert head["partial"] is True
    assert head["topic"] == whole["topic"]
    assert head["metrics"] == whole["metrics"]
    assert head["signals"] == whole["signals"]
    assert head["series"] == head["concentration"] == head["subtopics"] == []
    assert head["markers"] == [] and head["cross_lens"] == []


def test_a_merged_topic_names_its_target(auth_client, observe_project):
    live(observe_project)
    target = topic(observe_project, "Refund status")
    merged = topic(
        observe_project,
        "Where is my refund",
        status=TopicStatus.MERGED,
        merged_into=target,
    )
    sorted_into(observe_project, target, 2)

    response = get(auth_client, observe_project, merged.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["topic"]["merged_into"] == {
        "id": str(target.id),
        "name": "Refund status",
    }
    assert result["metrics"] == []
    assert result["concentration"] == []
    assert result["subtopics"] == []


def test_a_hidden_topic_reads_in_full(auth_client, observe_project):
    live(observe_project)
    quiet = topic(observe_project, "Refund status", status=TopicStatus.HIDDEN)
    sorted_into(observe_project, quiet, 4)

    response = get(auth_client, observe_project, quiet.id)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["topic"]["hidden"] is True
    assert result["topic"]["sessions"] == 4
    assert result["metrics"]


def test_filters_narrow_through_the_filters_reader(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    kept, dropped = sorted_into(observe_project, refunds, 2)
    scope = fake_scope(monkeypatch, {kept.unit_id})

    response = get(
        auth_client, observe_project, refunds.id, filters=json.dumps([ERRORED])
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["topic"]["sessions"] == 1
    ((project_id, unit, filters, window),) = scope.calls
    assert project_id == str(observe_project.id)
    assert unit == "sessions"
    assert [item["column_id"] for item in filters] == ["status"]
    # The window reaches back over the compare window and the 14-day trend.
    assert window[1] - window[0] >= timedelta(days=14)


def test_with_no_compare_filters_reach_the_month_the_goal_reads(
    auth_client, observe_project, monkeypatch
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    kept, _ = sorted_into(observe_project, refunds, 2)
    scope = fake_scope(monkeypatch, {kept.unit_id})
    end = timezone.now().replace(microsecond=0)
    start = end - timedelta(days=30)

    response = get(
        auth_client,
        observe_project,
        refunds.id,
        start=start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        end=end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        compare="none",
        filters=json.dumps([ERRORED]),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    ((_, _, _, window),) = scope.calls
    # With no compare the goal reads the 30 days before a 30-day window, as
    # the change cards do, so the filters are read over that month too.
    assert window[0] <= start - timedelta(days=30)
    assert window[1] == end


@pytest.mark.parametrize("suffix", ["", "units/", "sessions/"])
def test_missing_scope_never_falls_back_to_the_full_topic(
    auth_client, observe_project, monkeypatch, suffix
):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    sorted_into(observe_project, refunds, 2)
    monkeypatch.setitem(sys.modules, "tracer.services.topics.scope", None)
    response = get(
        auth_client,
        observe_project,
        refunds.id,
        suffix,
        filters=json.dumps([ERRORED]),
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "filters_unreadable"


def test_unreadable_filters_are_refused(auth_client, observe_project, monkeypatch):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    scope = fake_scope(monkeypatch, None)
    scope_error = scope.ScopeUnavailable("These filters can't be read on the server.")

    def refuse(*args, **kwargs):
        raise scope_error

    scope.matching_unit_ids = refuse

    response = get(
        auth_client, observe_project, refunds.id, filters=json.dumps([ERRORED])
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


# ─── E10b ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "prop",
    [
        "not json",
        json.dumps([1, 2]),
        json.dumps({"key": "", "type": "system", "value_type": "string", "label": ""}),
        json.dumps(
            {
                "key": "prompt_version",
                "type": "span",
                "value_type": "string",
                "label": "",
            }
        ),
        json.dumps(
            {
                "key": "prompt_version",
                "type": "system",
                "value_type": "date",
                "label": "",
            }
        ),
    ],
)
def test_a_bad_property_is_refused(auth_client, observe_project, prop):
    live(observe_project)
    failed = topic(observe_project, "Tool failed", lens="short")

    response = get(
        auth_client, observe_project, failed.id, "concentration/", property=prop
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_an_incidence_card_keeps_its_kind(auth_client, observe_project):
    live(observe_project)
    failed = topic(observe_project, "Tool failed", lens="short")
    sorted_into(observe_project, failed, 3, attrs={"prompt_version": "v2.4"})
    sorted_into(observe_project, None, 5, attrs={"prompt_version": "v2.3"})

    response = get(
        auth_client,
        observe_project,
        failed.id,
        "concentration/",
        property=json.dumps(PROMPT),
        kind="incidence",
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    card = response.json()["result"]["card"]
    assert CARD_KEYS <= set(card)
    assert card["kind"] == "incidence"
    assert card["property"]["key"] == "prompt_version"
    values = {v["label"]: v for v in card["values"]}
    for value in card["values"]:
        assert VALUE_KEYS <= set(value)
    assert values["v2.4"]["value"] == pytest.approx(1.0)
    assert values["v2.4"]["all"] == 3


def test_a_measure_card_without_the_split_says_so(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    sorted_into(observe_project, refunds, 2, attrs={"prompt_version": "v2.4"})

    response = get(
        auth_client,
        observe_project,
        refunds.id,
        "concentration/",
        property=json.dumps(PROMPT),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    card = response.json()["result"]["card"]
    assert card["kind"] == "measure"
    assert card["values"] == []


# ─── E10u ────────────────────────────────────────────────────────────────────
def test_units_newest_first_and_truncated_at_the_limit(auth_client, observe_project):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    oldest, newest, middle = sorted_into(observe_project, refunds, days_ago=[3, 1, 2])

    response = get(auth_client, observe_project, refunds.id, "units/", limit=2)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result == {
        "unit": "sessions",
        "unit_ids": [newest.unit_id, middle.unit_id],
        "truncated": True,
    }
    everything = get(auth_client, observe_project, refunds.id, "units/").json()
    assert everything["result"]["truncated"] is False
    assert len(everything["result"]["unit_ids"]) == 3
    assert oldest.unit_id in everything["result"]["unit_ids"]


@pytest.mark.parametrize("limit", [0, 5001])
def test_units_limit_is_bounded(auth_client, observe_project, limit):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")

    response = get(auth_client, observe_project, refunds.id, "units/", limit=limit)

    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_units_respect_the_filters(auth_client, observe_project, monkeypatch):
    live(observe_project)
    refunds = topic(observe_project, "Refund status")
    kept, _ = sorted_into(observe_project, refunds, 2)
    fake_scope(monkeypatch, {kept.unit_id})

    response = get(
        auth_client,
        observe_project,
        refunds.id,
        "units/",
        filters=json.dumps([ERRORED]),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["unit_ids"] == [kept.unit_id]
