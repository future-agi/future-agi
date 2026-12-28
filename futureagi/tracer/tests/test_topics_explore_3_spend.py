"""Explore ``spend`` (E19, F170): where the money (or the call time) goes."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.topics.explore.spend import compute, shape_spend, share_text

pytestmark = [pytest.mark.unit]

SESSIONS = {"one": "session", "many": "sessions"}
CALLS = {"one": "call", "many": "calls"}
END = datetime(2026, 12, 9, tzinfo=UTC)
WINDOW = (END - timedelta(days=7), END)


def _row(
    n,
    cost=0.0,
    *,
    resolved=0,
    escalated=0,
    no_tool=0,
    unserved=0.0,
    dur=0.0,
    unserved_dur=0.0,
):
    return {
        "n": n,
        "cost": cost,
        "cost_n": n if cost else 0,
        "dur": dur,
        "dur_n": n if dur else 0,
        "resolved": resolved,
        "escalated": escalated,
        "no_tool": no_tool,
        "unserved_cost": unserved,
        "unserved_dur": unserved_dur,
    }


def _shape(per_topic, totals, topics, *, voice=False, units=SESSIONS):
    return shape_spend(
        per_topic=per_topic,
        totals=totals,
        topics=topics,
        voice=voice,
        row_lens_id="want",
        lens_label="What users want",
        units=units,
    )


TOPICS = {
    "refund": {"name": "Refund status"},
    "track": {"name": "Track order"},
    "cancel": {"name": "Cancel subscription"},
    "promo": {"name": "Promo code"},
    "human": {"name": "Talk to a human", "expected_handoff": True},
}


def test_shares_ratio_overspend_and_could_run_cheaper():
    # 1,000 sessions, $10,000 in all (Other included in the totals): $400 of
    # what went unresolved was in no topic.
    totals = _row(1000, 10_000, unserved=1_500)
    per_topic = {
        # 7% of sessions, 21% of spend: 3x its traffic.
        "refund": _row(70, 2_100, resolved=40, unserved=600),
        # Big, well served, cheap per session: could run cheaper.
        "track": _row(400, 3_000, resolved=380, no_tool=10),
        "cancel": _row(200, 1_400, resolved=150),
        "promo": _row(100, 700, resolved=60, unserved=200),
        "human": _row(50, 400, escalated=40, unserved=300),
    }
    out = _shape(per_topic, totals, TOPICS)
    by = {i["topic_id"]: i for i in out["items"]}
    assert by["refund"]["session_share"] == pytest.approx(0.07)
    assert by["refund"]["spend_share"] == pytest.approx(0.21)
    assert by["refund"]["ratio"] == pytest.approx(3.0)
    assert by["refund"]["overspend"] is True
    assert by["track"]["overspend"] is False
    assert by["track"]["could_run_cheaper"] is True
    # Rank 3 but only 75% resolved.
    assert by["cancel"]["could_run_cheaper"] is False
    # Overspend never runs cheaper.
    assert by["refund"]["could_run_cheaper"] is False
    # A hand-off topic counts nothing unserved.
    assert by["human"]["unserved_spend_usd"] == 0
    assert by["human"]["handoff_expected"] is True
    # Sorted by spend.
    assert [i["topic_id"] for i in out["items"]] == [
        "track",
        "refund",
        "cancel",
        "promo",
        "human",
    ]
    assert out["extra"]["spend_usd"] == 10_000
    # Everything unresolved, in a topic or not, but the expected hand-offs.
    assert out["extra"]["unresolved_spend_usd"] == pytest.approx(1_200)
    assert out["extra"]["unresolved_share"] == pytest.approx(0.12)
    # What the rows leave out is named, so that their shares add up.
    assert out["extra"]["other"] == {
        "sessions": 180,
        "session_share": pytest.approx(0.18),
        "spend_share": pytest.approx(0.24),
    }
    assert out["answer"]["text"] == "Refund status · 21% of spend · 7% of sessions"
    assert out["answer"]["tone"] == "bad"
    assert out["title"] == "Where the money goes"


def test_what_a_session_costs_is_over_those_with_a_cost():
    """As the Topics list says it: 40 sessions cost $20, at 50 cents each,
    beside 60 whose cost is not known."""
    known = {**_row(100, 20.0, resolved=95), "cost_n": 40}
    out = _shape({"track": known}, {**_row(1000, 100.0), "cost_n": 250}, TOPICS)
    assert out["items"][0]["per_unit"] == pytest.approx(0.5)
    assert out["extra"]["avg_per_unit"] == pytest.approx(0.4)


def test_overspend_needs_two_percent_of_spend():
    totals = _row(1000, 10_000)
    out = _shape({"promo": _row(5, 150, resolved=5)}, totals, TOPICS)
    item = out["items"][0]
    assert item["ratio"] == pytest.approx(3.0)
    assert item["overspend"] is False
    assert out["answer"]["text"] == "Spend follows traffic"
    assert out["answer"]["tone"] == "good"


def test_cheaper_needs_low_no_tool_and_thirty_sessions():
    totals = _row(1000, 10_000)
    no_tool = _shape(
        {"track": _row(400, 3_000, resolved=380, no_tool=50)}, totals, TOPICS
    )
    assert no_tool["items"][0]["could_run_cheaper"] is False
    small = _shape({"track": _row(20, 150, resolved=20)}, totals, TOPICS)
    assert small["items"][0]["could_run_cheaper"] is False


def test_session_share_under_ten_percent_keeps_a_decimal():
    assert share_text(0.073) == "7.3%"
    assert share_text(0.07) == "7%"
    assert share_text(0.214) == "21%"


def test_voice_reads_call_hours_and_most_escalated():
    hour = 3_600_000
    totals = _row(1000, dur=1000 * hour)
    per_topic = {
        "refund": _row(70, dur=210 * hour, escalated=20, no_tool=50),
        "track": _row(400, dur=300 * hour, escalated=40),
        "human": _row(50, dur=40 * hour, escalated=45),
    }
    out = _shape(per_topic, totals, TOPICS, voice=True, units=CALLS)
    assert out["title"] == "Where call time goes"
    assert out["extra"]["voice"] is True
    assert out["extra"]["call_hours"] == pytest.approx(1000)
    assert out["extra"]["spend_usd"] is None
    by = {i["topic_id"]: i for i in out["items"]}
    assert by["refund"]["spend_usd"] is None
    assert by["refund"]["call_hours"] == pytest.approx(210)
    assert by["refund"]["could_run_cheaper"] is False
    # The hand-off topic is skipped for "most escalated".
    assert out["extra"]["most_escalated"]["topic_id"] == "refund"
    assert out["extra"]["most_escalated"]["no_tool"] is True
    assert out["answer"]["text"] == "Refund status · 21% of call time, 7% of calls"


def test_no_cost_recorded_cannot_draw():
    out = _shape({"track": _row(10)}, _row(100), TOPICS)
    assert out["state"] == "cannot_draw"
    assert out["answer"]["text"] == "No cost recorded for these sessions"


# ---------------------------------------------------------------- live (DB)


def _fact(project, at, outcome, cost, *, no_tool=False):
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=str(uuid.uuid4()),
        user_id="",
        started_at=at,
        last_seen_at=at,
        summary="",
        lens_readings={},
        outcome=outcome,
        sentiment=None,
        feeling="",
        failure_present=False,
        failure_mode="",
        signals={},
        no_tool=no_tool,
        silent_failure=False,
        language="",
        quotes=[],
        broke_turn=None,
        metrics={"cost_usd": cost},
        attrs={},
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )


def _assign(project, fact, topic):
    from tracer.models.topics import TopicAssignment

    TopicAssignment.objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=fact.unit_id,
        started_at=fact.started_at,
        topic=topic,
        assigned_by="centroid",
        taxonomy_version=1,
    )


@pytest.mark.django_db
def test_live_totals_include_other_and_unserved_counts_no_tool_escalations(
    observe_project,
):
    from tracer.models.topics import Topic, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    at = END - timedelta(days=2)
    # Refund: 10 sessions at $2: 4 unresolved, 1 abandoned, 2 escalated (1 with no tool).
    outcomes = (
        ["unresolved"] * 4 + ["abandoned", "escalated", "escalated"] + ["resolved"] * 3
    )
    for i, outcome in enumerate(outcomes):
        fact = _fact(project, at, outcome, 2.0, no_tool=(i == 5))
        _assign(project, fact, refund)
    # Other: 30 sessions at $1, never listed but in the totals; 5 unresolved.
    for i in range(30):
        fact = _fact(project, at, "unresolved" if i < 5 else "resolved", 1.0)
        _assign(project, fact, None)

    out = compute(
        project,
        lens="want",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    item = out["items"][0]
    assert item["name"] == "Refund status"
    assert item["spend_usd"] == pytest.approx(20)
    assert item["unserved_spend_usd"] == pytest.approx(12)
    assert item["session_share"] == pytest.approx(10 / 40)
    assert item["spend_share"] == pytest.approx(20 / 50)
    assert out["extra"]["spend_usd"] == pytest.approx(50)
    assert out["extra"]["total"] == 40
    assert out["extra"]["unresolved_spend_usd"] == pytest.approx(17)
    assert out["extra"]["other"]["sessions"] == 30
    assert out["extra"]["other"]["spend_share"] == pytest.approx(30 / 50)
