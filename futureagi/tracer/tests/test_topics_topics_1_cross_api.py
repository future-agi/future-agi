"""Which requests hit which failures: POST /tracer/topics/cross/ (E17) and
POST /tracer/topics/cross/cell/ (E18).

E17 crosses the want lens's topics (rows) with the short lens's (columns):
each cell counts the units sorted into both, as a share of the row. Hidden
want topics count under Other (last), merged topics count into their
target, and a short-lens assignment with no topic is never counted. E18
reads one pair: how many units, how they ended, and up to 3 examples.

Both need the topics entitlement, answer 404 while Topics is off or for a
project or topic the caller can't read, 409 until Topics is live, and are
open to Viewers (reads in a POST body). Hub filters narrow the units through
scope.matching_unit_ids.
"""

from __future__ import annotations

import itertools
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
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
from tracer.tests._topics import elsewhere, live, switch_on, topic, viewer
from tracer.tests.test_instant_eval_insights_licensing import (
    _keep_service_state as _keep_service_state,
)
from tracer.views.topics import cross as cross_views

pytestmark = pytest.mark.django_db

CROSS = "/tracer/topics/cross/"
CELL = "/tracer/topics/cross/cell/"
LOAD_SESSIONS = "ee.agenthub.insights.units.load_sessions"
# The filter shape the Topics config tests already send.
FILTER = {
    "column_id": "status",
    "filter_config": {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "equals",
        "filter_value": "ERROR",
    },
}
# A short-lens row is left out entirely.
NO_ROW = object()
_numbers = itertools.count(1)


@pytest.fixture(autouse=True)
def topics_on(_keep_service_state, settings, monkeypatch):
    switch_on(settings, monkeypatch)
    return settings


def sid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def post(client, path, project, **body):
    return client.post(path, {"project_id": str(project.id), **body}, format="json")


def reading(
    project,
    *,
    outcome="resolved",
    days_ago=1.0,
    broke_turn=None,
    quotes=(),
    attrs=None,
    summary="Asked where a refund is",
    user_id="",
) -> TopicSessionFact:
    n = next(_numbers)
    at = timezone.now() - timedelta(days=days_ago, seconds=n)
    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=sid(n),
        user_id=user_id,
        started_at=at,
        last_seen_at=at,
        summary=summary,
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
        quotes=list(quotes),
        broke_turn=broke_turn,
        metrics={},
        attrs=attrs or {},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )


def sorted_as(project, fact, lens, into) -> None:
    TopicAssignment.objects.create(
        project=project,
        lens=lens,
        fact=fact,
        unit_id=fact.unit_id,
        started_at=fact.started_at,
        topic=into,
        distance=0.1 if into is not None else None,
        assigned_by="centroid",
        taxonomy_version=1,
    )


def seed(project, count, *, want, short=NO_ROW, **fields) -> list[TopicSessionFact]:
    """``count`` units sorted into ``want`` and ``short`` (None: in no topic
    of that lens; NO_ROW: no short-lens row at all)."""
    facts = []
    for _ in range(count):
        fact = reading(project, **fields)
        sorted_as(project, fact, "want", want)
        if short is not NO_ROW:
            sorted_as(project, fact, "short", short)
        facts.append(fact)
    return facts


def row(t, sessions):
    return {
        "topic_id": str(t.id) if t else None,
        "name": t.name if t else "Other",
        "sessions": sessions,
    }


def pair(r, c, sessions, share):
    return {
        "row": str(r.id) if r else None,
        "col": str(c.id),
        "sessions": sessions,
        "share_of_row": share,
    }


# ── E17 counts ──────────────────────────────────────────────────────────────
def test_counts_shares_and_the_other_row_last(auth_client, observe_project):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    billing = topic(p, "Billing")
    said_done = topic(p, "Said done but tool failed", lens="short")
    no_tool = topic(p, "No tool for it", lens="short")
    seed(p, 6, want=refund, short=said_done)
    seed(p, 1, want=refund, short=no_tool)
    # Fell short no way: counted in the row, in no cell.
    seed(p, 3, want=refund, short=None)
    seed(p, 2, want=billing, short=said_done)
    seed(p, 3, want=billing, short=None)
    seed(p, 1, want=None, short=no_tool)
    seed(p, 3, want=None, short=None)
    # Outside the default seven days.
    seed(p, 5, want=refund, short=said_done, days_ago=20)

    response = post(auth_client, CROSS, p)

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["rows"] == [row(refund, 10), row(billing, 5), row(None, 4)]
    assert result["cols"] == [row(said_done, 8), row(no_tool, 2)]
    assert result["cells"] == [
        pair(refund, said_done, 6, 0.6),
        pair(refund, no_tool, 1, 0.1),
        pair(billing, said_done, 2, 0.4),
        pair(None, no_tool, 1, 0.25),
    ]
    assert result["top_pairs"] == []
    assert result["no_standout_rows"] == 0
    assert result["min_share"] == 0.04


def test_a_hidden_request_counts_under_other(auth_client, observe_project):
    p = observe_project
    live(p)
    old = topic(p, "Old request", status=TopicStatus.HIDDEN)
    said_done = topic(p, "Said done but tool failed", lens="short")
    seed(p, 2, want=old, short=said_done)
    seed(p, 1, want=old, short=None)

    result = post(auth_client, CROSS, p).json()["result"]

    assert result["rows"] == [row(None, 3)]
    assert result["cells"] == [pair(None, said_done, 2, 0.6667)]
    assert result["no_standout_rows"] == 0


def test_a_merged_failure_counts_into_its_target(auth_client, observe_project):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    target = topic(p, "Said done but tool failed", lens="short")
    merged = topic(
        p,
        "Tool said OK",
        lens="short",
        status=TopicStatus.MERGED,
        merged_into=target,
    )
    seed(p, 2, want=refund, short=target)
    seed(p, 2, want=refund, short=merged)

    result = post(auth_client, CROSS, p).json()["result"]

    assert result["cols"] == [row(target, 4)]
    assert result["cells"] == [pair(refund, target, 4, 1.0)]


def test_a_failure_assignment_with_no_topic_is_in_no_cell(auth_client, observe_project):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    seed(p, 4, want=refund, short=None)

    result = post(auth_client, CROSS, p).json()["result"]

    assert result["rows"] == [row(refund, 4)]
    assert result["cols"] == []
    assert result["cells"] == []
    assert result["no_standout_rows"] == 1


def test_top_pairs_and_requests_with_no_standout(auth_client, observe_project):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    billing = topic(p, "Billing")
    greeting = topic(p, "Greeting")
    account = topic(p, "Account access")
    said_done = topic(p, "Said done but tool failed", lens="short")
    no_tool = topic(p, "No tool for it", lens="short")
    wrong = topic(p, "Wrong answer", lens="short")
    seed(p, 15, want=refund, short=said_done)
    seed(p, 12, want=refund, short=no_tool)
    seed(p, 3, want=refund, short=None)
    seed(p, 11, want=billing, short=said_done)
    # 12.5% of Billing, but only 5 sessions: no tile.
    seed(p, 5, want=billing, short=no_tool)
    seed(p, 24, want=billing, short=None)
    # 1 of 30: under 4%, so Greeting has no standout.
    seed(p, 1, want=greeting, short=said_done)
    seed(p, 29, want=greeting, short=None)
    # Other is never a tile.
    seed(p, 20, want=None, short=said_done)
    # A fourth hot pair, cut by the cap of three.
    seed(p, 10, want=account, short=wrong)

    result = post(auth_client, CROSS, p).json()["result"]

    assert result["top_pairs"] == [
        pair(refund, said_done, 15, 0.5),
        pair(refund, no_tool, 12, 0.4),
        pair(billing, said_done, 11, 0.275),
    ]
    assert result["no_standout_rows"] == 1
    assert result["min_share"] == 0.04


def test_filters_narrow_the_units_through_scope(
    auth_client, observe_project, monkeypatch
):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    said_done = topic(p, "Said done but tool failed", lens="short")
    kept = seed(p, 2, want=refund, short=said_done)
    seed(p, 3, want=refund, short=said_done)
    seen = []

    def matching(project_id, unit, filters, window, limit=50000):
        seen.append((project_id, unit, filters, window))
        return {fact.unit_id for fact in kept}

    monkeypatch.setattr(cross_views, "matching_unit_ids", matching)

    narrowed = post(auth_client, CROSS, p, filters=[FILTER])

    assert narrowed.status_code == status.HTTP_200_OK, narrowed.content
    assert narrowed.json()["result"]["rows"] == [row(refund, 2)]
    [(project_id, unit, filters, window)] = seen
    assert project_id == str(p.id)
    assert unit == "sessions"
    assert filters[0]["column_id"] == "status"
    assert window[0] < window[1]

    # No filters: nothing narrows and scope is not asked.
    seen.clear()
    whole = post(auth_client, CROSS, p)
    assert whole.json()["result"]["rows"] == [row(refund, 5)]
    assert seen == []


# ── Gates, roles and validation ─────────────────────────────────────────────
def test_conflicts_until_topics_is_live(auth_client, observe_project):
    first = post(auth_client, CROSS, observe_project)
    assert first.status_code == status.HTTP_409_CONFLICT, first.content
    assert first.json()["code"] == "topics_off"
    TopicConfig.objects.create(
        project=observe_project, enabled=False, status=TopicConfigStatus.OFF
    )
    off = post(auth_client, CROSS, observe_project)
    assert off.status_code == status.HTTP_409_CONFLICT, off.content


def test_not_found_while_topics_is_off(auth_client, observe_project, topics_on):
    live(observe_project)
    topics_on.TOPICS_TAB = False
    assert post(auth_client, CROSS, observe_project).status_code == 404
    refund = topic(observe_project, "Refund status")
    said_done = topic(observe_project, "Said done", lens="short")
    response = post(
        auth_client,
        CELL,
        observe_project,
        row_topic_id=str(refund.id),
        col_topic_id=str(said_done.id),
    )
    assert response.status_code == 404


def test_projects_the_caller_cannot_read_are_not_found(auth_client, organization, user):
    for hidden in (
        elsewhere(organization, user),
        elsewhere(Organization.objects.create(name="Elsewhere"), user),
    ):
        live(hidden)
        response = post(auth_client, CROSS, hidden)
        assert response.status_code == status.HTTP_404_NOT_FOUND, response.content


def test_the_same_lens_twice_is_refused(auth_client, observe_project):
    live(observe_project)
    response = post(
        auth_client, CROSS, observe_project, rows_lens="want", cols_lens="want"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_a_grouping_that_is_off_is_refused(auth_client, observe_project):
    live(
        observe_project,
        lenses=[
            {"id": "want"},
            {"id": "short", "enabled": False},
            "feel",
        ],
    )
    response = post(auth_client, CROSS, observe_project)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
    assert response.json()["code"] == "lens_unavailable"
    # The two that are on can be crossed.
    ok = post(auth_client, CROSS, observe_project, cols_lens="feel")
    assert ok.status_code == status.HTTP_200_OK, ok.content


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-12-08T00:00:00Z", "2026-12-08T00:00:00Z"),
        ("2026-12-09T00:00:00Z", "2026-12-01T00:00:00Z"),
        ("2026-08-01T00:00:00Z", "2026-12-01T00:00:00Z"),
        # One day over the hub's longest range.
        ("2026-08-30T00:00:00Z", "2026-12-02T00:00:00Z"),
    ],
)
def test_a_bad_range_is_refused(auth_client, observe_project, start, end):
    live(observe_project)
    response = post(auth_client, CROSS, observe_project, start=start, end=end)
    assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content


def test_the_hub_s_past_three_months_fits(auth_client, observe_project):
    # "Past 3M" runs three calendar months back to the next local midnight:
    # up to 93 days.
    live(observe_project)
    response = post(
        auth_client,
        CROSS,
        observe_project,
        start="2026-08-31T00:00:00Z",
        end="2026-12-02T00:00:00Z",
    )
    assert response.status_code == status.HTTP_200_OK, response.content


def test_a_viewer_may_read_both(organization, workspace, observe_project):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    said_done = topic(p, "Said done but tool failed", lens="short")
    seed(p, 2, want=refund, short=said_done)
    client = viewer(organization, workspace)

    crossed = post(client, CROSS, p)
    assert crossed.status_code == status.HTTP_200_OK, crossed.content
    one = post(
        client, CELL, p, row_topic_id=str(refund.id), col_topic_id=str(said_done.id)
    )
    assert one.status_code == status.HTTP_200_OK, one.content


# ── E18 ─────────────────────────────────────────────────────────────────────
@pytest.fixture
def no_text(monkeypatch):
    calls = []

    def load_sessions(project_id, session_ids, **kwargs):
        calls.append({"project_id": project_id, "ids": list(session_ids), **kwargs})
        return {}

    monkeypatch.setattr(LOAD_SESSIONS, load_sessions)
    return calls


def test_the_cell_counts_the_pair_and_buckets_its_outcomes(
    auth_client, observe_project, no_text
):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    billing = topic(p, "Billing")
    said_done = topic(p, "Said done but tool failed", lens="short")
    no_tool = topic(p, "No tool for it", lens="short")
    for outcome in (
        "resolved",
        "partially_resolved",
        "escalated",
        "unresolved",
        "abandoned",
        "unclear",
    ):
        seed(p, 1, want=refund, short=said_done, outcome=outcome)
    # Not the pair.
    seed(p, 2, want=refund, short=no_tool)
    seed(p, 2, want=billing, short=said_done)
    seed(p, 2, want=refund, short=None)

    response = post(
        auth_client,
        CELL,
        p,
        row_topic_id=str(refund.id),
        col_topic_id=str(said_done.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["row"] == {"topic_id": str(refund.id), "name": "Refund status"}
    assert result["col"] == {
        "topic_id": str(said_done.id),
        "name": "Said done but tool failed",
    }
    assert result["sessions"] == 6
    assert result["outcomes"] == {
        "resolved": 1,
        "partial": 1,
        "escalated": 1,
        "unresolved": 2,
        "unclear": 1,
    }
    assert len(result["examples"]) == 3


def test_examples_put_a_break_first_then_failing_then_newest(
    auth_client, observe_project, monkeypatch
):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    said_done = topic(p, "Said done but tool failed", lens="short")
    [newest_fine] = seed(p, 1, want=refund, short=said_done, days_ago=0.1)
    [older_failing] = seed(
        p, 1, want=refund, short=said_done, outcome="escalated", days_ago=3
    )
    [newer_failing] = seed(
        p, 1, want=refund, short=said_done, outcome="unresolved", days_ago=2
    )
    [broke] = seed(
        p,
        1,
        want=refund,
        short=said_done,
        days_ago=5,
        broke_turn=2,
        quotes=[
            {"quote": "Let me check that for you.", "turn": 1},
            {"quote": "Your refund is done.", "turn": 2},
        ],
        attrs={
            "prompt_version": "v2.4",
            "plan_tier": "business",
            "model": "gpt-5.1-mini",
            "environment": "production",
            "service_version": "1.8.0",
        },
        user_id="user-7",
    )
    calls = []

    def load_sessions(project_id, session_ids, **kwargs):
        calls.append({"project_id": project_id, "ids": list(session_ids), **kwargs})
        return {broke.unit_id: SimpleNamespace(excerpt="Where is my refund?")}

    monkeypatch.setattr(LOAD_SESSIONS, load_sessions)

    response = post(
        auth_client,
        CELL,
        p,
        row_topic_id=str(refund.id),
        col_topic_id=str(said_done.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    examples = response.json()["result"]["examples"]
    assert [e["unit_id"] for e in examples] == [
        broke.unit_id,
        newer_failing.unit_id,
        older_failing.unit_id,
    ]
    assert newest_fine.unit_id not in {e["unit_id"] for e in examples}
    first = examples[0]
    assert first["outcome"] == "resolved"
    assert first["user_id"] == "user-7"
    assert first["ask"] == "Where is my refund?"
    assert first["broke_reply"] == "Your refund is done."
    assert first["broke_turn"] == 2
    assert first["summary"] == "Asked where a refund is"
    assert first["moved_out"] is False
    assert first["chips"] == [
        {"key": "prompt_version", "label": "Prompt version", "value": "v2.4"},
        {"key": "model", "label": "Model", "value": "gpt-5.1-mini"},
        {"key": "service_version", "label": "Version", "value": "1.8.0"},
    ]
    assert examples[1]["outcome"] == "unresolved"
    assert examples[1]["ask"] == ""
    assert examples[1]["broke_reply"] == ""
    assert examples[2]["outcome"] == "escalated"
    # One bounded read: these three ids of this project, without steps.
    [call] = calls
    assert call["project_id"] == str(p.id)
    assert sorted(call["ids"]) == sorted(e["unit_id"] for e in examples)
    assert call["read_steps"] is False


def test_the_ask_is_empty_when_the_text_cannot_be_read(
    auth_client, observe_project, monkeypatch
):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    said_done = topic(p, "Said done but tool failed", lens="short")
    seed(p, 1, want=refund, short=said_done)

    def down(*args, **kwargs):
        raise RuntimeError("clickhouse down")

    monkeypatch.setattr(LOAD_SESSIONS, down)

    response = post(
        auth_client,
        CELL,
        p,
        row_topic_id=str(refund.id),
        col_topic_id=str(said_done.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    [example] = response.json()["result"]["examples"]
    assert example["ask"] == ""
    assert example["summary"] == "Asked where a refund is"


def test_a_unit_whose_full_content_cannot_be_read_gives_no_ask(
    auth_client, observe_project, monkeypatch
):
    from ee.agenthub.insights.units import UnitText

    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    said_done = topic(p, "Said done but tool failed", lens="short")
    [gone] = seed(p, 1, want=refund, short=said_done, outcome="unresolved")
    [kept] = seed(p, 1, want=refund, short=said_done, days_ago=2)

    def load_sessions(project_id, session_ids, **kwargs):
        # A root whose content could not be read: no text at all, never its
        # preview.
        lost = UnitText(unit_id=gone.unit_id)
        lost.content_unavailable = True
        return {
            gone.unit_id: lost,
            kept.unit_id: UnitText(unit_id=kept.unit_id, excerpt="Refund please"),
        }

    monkeypatch.setattr(LOAD_SESSIONS, load_sessions)

    from tracer.services.topics import cross as cross_service

    asks = cross_service._asks(p, "sessions", [gone.unit_id, kept.unit_id])
    assert asks == {kept.unit_id: "Refund please"}

    response = post(
        auth_client,
        CELL,
        p,
        row_topic_id=str(refund.id),
        col_topic_id=str(said_done.id),
    )

    assert response.status_code == status.HTTP_200_OK, response.content
    examples = {e["unit_id"]: e for e in response.json()["result"]["examples"]}
    # No ask read: the card falls back to its reading's summary.
    assert examples[gone.unit_id]["ask"] == ""
    assert examples[gone.unit_id]["summary"] == "Asked where a refund is"
    assert examples[kept.unit_id]["ask"] == "Refund please"


def test_an_examples_long_summary_ends_at_a_word_and_says_it_was_cut(
    auth_client, observe_project, no_text
):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    said_done = topic(p, "Said done but tool failed", lens="short")
    told = "The user asked the agent to finish a story, and the answer " * 9
    seed(p, 1, want=refund, short=said_done, summary=told)

    response = post(
        auth_client,
        CELL,
        p,
        row_topic_id=str(refund.id),
        col_topic_id=str(said_done.id),
    )

    [example] = response.json()["result"]["examples"]
    cut = example["summary"]
    assert cut.endswith("…") and 300 < len(cut) <= 401
    assert told.startswith(cut[:-1]) and told[len(cut) - 1] in " ,"


def test_the_cell_needs_two_known_topics_of_two_lenses(
    auth_client, observe_project, no_text
):
    p = observe_project
    live(p)
    refund = topic(p, "Refund status")
    billing = topic(p, "Billing")
    unknown = post(
        auth_client,
        CELL,
        p,
        row_topic_id=str(refund.id),
        col_topic_id=str(uuid.uuid4()),
    )
    assert unknown.status_code == status.HTTP_404_NOT_FOUND, unknown.content
    same = post(
        auth_client,
        CELL,
        p,
        row_topic_id=str(refund.id),
        col_topic_id=str(billing.id),
    )
    assert same.status_code == status.HTTP_400_BAD_REQUEST, same.content


def test_another_project_s_topic_is_not_found(
    auth_client, observe_project, organization, user, no_text
):
    live(observe_project)
    refund = topic(observe_project, "Refund status")
    other = elsewhere(organization, user)
    theirs = topic(other, "Said done", lens="short")
    response = post(
        auth_client,
        CELL,
        observe_project,
        row_topic_id=str(refund.id),
        col_topic_id=str(theirs.id),
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND, response.content


def test_the_cell_conflicts_until_topics_is_live(auth_client, observe_project):
    refund = topic(observe_project, "Refund status")
    said_done = topic(observe_project, "Said done", lens="short")
    response = post(
        auth_client,
        CELL,
        observe_project,
        row_topic_id=str(refund.id),
        col_topic_id=str(said_done.id),
    )
    assert response.status_code == status.HTTP_409_CONFLICT, response.content
    assert response.json()["code"] == "topics_off"
