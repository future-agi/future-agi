"""A live pass of Topics on spans stored in a real ClickHouse: the sweep finds
the session that ended, the drain loads its text and its numbers through the
real readers, and it is read once, from what ClickHouse really gives back
(times without a zone, among them). Only the model, the embedding and the
licence are stand-ins."""

from __future__ import annotations

import copy
import uuid
from datetime import UTC, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from django.utils import timezone

from ee.agenthub.insights import llm
from ee.agenthub.topics import drain as reading
from ee.agenthub.topics import summarise
from tfc.temporal.topics import drain as live
from tracer.models.topics import TopicConfig, TopicConfigStatus, TopicSessionFact
from tracer.tests._ch_seed import seed_ch_spans

pytestmark = [pytest.mark.integration, pytest.mark.django_db]

REPLY = {
    "summary": "The user asked about a parcel and got its delivery day.",
    "lenses": {
        "want": {
            "answer": "The user wanted the agent to find their parcel",
            "label": "Find a parcel",
        },
        "short": {"answer": "none", "label": "No shortfall"},
        "feel": {"answer": "Pleased with the clear answer", "label": "Pleased"},
    },
    "outcome": "resolved",
    "sentiment": 5,
    "failure_present": False,
    "failure_basis": "none",
    "failure_mode": "none",
    "language": "English",
    "evidence": [{"quote": "It arrives on Friday.", "supports": "summary"}],
    "signals": {},
    "feeling": "satisfied",
    "feeling_quote": "Perfect, thank you!",
}


def _turn(project, session, at, asked, answered):
    trace_id = str(uuid.uuid4())
    return SimpleNamespace(
        id=uuid.uuid4().hex[:16],
        trace_id=trace_id,
        project_id=project.id,
        project=project,
        parent_span_id=None,
        trace_session_id=session,
        name="chat",
        observation_type="agent",
        operation_name="chat",
        status="OK",
        start_time=at,
        end_time=at + timedelta(seconds=2),
        created_at=at,
        updated_at=at,
        latency_ms=2000,
        input=asked,
        output=answered,
        resource_attributes={"service.name": "chat"},
    )


@pytest.fixture
def world(monkeypatch, observe_project):
    asked = []

    def answer(system, user, **_kwargs):
        asked.append(user)
        return copy.deepcopy(REPLY)

    monkeypatch.setattr(summarise, "chat_json", answer)
    monkeypatch.setattr(llm, "check_setup", lambda: None)
    monkeypatch.setattr(reading, "_gate_denied", lambda _organization_id: False)
    monkeypatch.setattr(reading, "_map_on", lambda _organization: False)
    monkeypatch.setattr(reading, "_billing", lambda: None)
    monkeypatch.setattr(
        reading.embed,
        "embed_texts",
        lambda texts, **_kwargs: (np.ones((len(texts), 3)), "test-embedding"),
    )
    monkeypatch.setattr(live, "require_topics", lambda _organization: None)
    now = timezone.now()
    config = TopicConfig.objects.create(
        project=observe_project,
        enabled=True,
        status=TopicConfigStatus.LIVE,
        readiness_s=600,
        enabled_at=now - timedelta(hours=6),
        last_swept_at=now - timedelta(hours=6),
    )
    return SimpleNamespace(
        project=observe_project, config=config, now=now, prompts=asked
    )


def test_a_live_batch_reads_a_session_that_ended_and_waits_for_one_that_has_not(world):
    ended, going_on = str(uuid.uuid4()), str(uuid.uuid4())
    first = world.now - timedelta(hours=2)
    last = world.now - timedelta(hours=1)
    long_answer = "It is on its way. " * 60 + "It arrives on Friday."
    seed_ch_spans(
        [
            _turn(world.project, ended, first, "Where is my parcel?", long_answer),
            _turn(world.project, ended, last, "Perfect, thank you!", "Any time."),
            _turn(
                world.project,
                going_on,
                world.now - timedelta(minutes=1),
                "Hello?",
                "Hi!",
            ),
        ]
    )

    result = live.run_drain_batch(
        {
            "project_id": str(world.project.id),
            "unit_ids": [ended, going_on],
            "reason": "live",
        }
    )

    assert (result["read"], result["failed"]) == (1, 0)
    (prompt,) = world.prompts
    # The reply is longer than one a reading used to cut: all of it is sent.
    assert f"[Turn 1] User: Where is my parcel?\nAssistant: {long_answer}" in prompt
    fact = TopicSessionFact.objects.get(project=world.project)
    assert fact.unit_id == ended
    assert (fact.reads, fact.reading_mode) == (1, "model")
    assert abs(fact.started_at - first) < timedelta(seconds=1)
    assert abs(fact.last_seen_at - (last + timedelta(seconds=2))) < timedelta(seconds=1)
    assert fact.last_seen_at.tzinfo is not None and fact.started_at.tzinfo is not None
    assert fact.metrics["turns"] == 2
    assert fact.lens_readings["short"] == {"answer": "", "label": ""}
    assert fact.feeling == "satisfied"

    # Read already, and nothing new since: the next pass pays for nothing.
    again = live.run_drain_batch(
        {
            "project_id": str(world.project.id),
            "unit_ids": [ended],
            "reason": "live",
        }
    )
    assert again["read"] == 0 and len(world.prompts) == 1

    # A turn after the reading: read once more, with it.
    later = world.now - timedelta(minutes=20)
    seed_ch_spans(
        [_turn(world.project, ended, later, "Can I change the address?", "Yes.")]
    )
    live.run_drain_batch(
        {
            "project_id": str(world.project.id),
            "unit_ids": [ended],
            "reason": "live",
        }
    )
    fact.refresh_from_db()
    assert fact.reads == 2 and fact.metrics["turns"] == 3
    assert "Can I change the address?" in world.prompts[-1]


def test_the_sweep_hands_the_session_that_ended_to_the_drain(world):
    ended, going_on = str(uuid.uuid4()), str(uuid.uuid4())
    seed_ch_spans(
        [
            _turn(
                world.project,
                ended,
                world.now - timedelta(hours=1),
                "Where is my parcel?",
                "It arrives on Friday.",
            ),
            _turn(
                world.project,
                going_on,
                world.now - timedelta(minutes=1),
                "Hello?",
                "Hi!",
            ),
        ]
    )

    found = live.run_sweep_candidates({"project_id": str(world.project.id)})

    assert found["unit_ids"] == [ended]
    assert found["watermark"]
    result = live.run_drain_batch(
        {"project_id": str(world.project.id), "unit_ids": found["unit_ids"]}
    )
    assert (result["read"], result["failed"]) == (1, 0)
    stored = TopicSessionFact.objects.get(project=world.project)
    assert stored.unit_id == ended and stored.last_seen_at.tzinfo == UTC


def test_a_project_far_behind_is_read_for_its_last_two_days(world):
    """The sessions of a long pause are left out but for the last two days,
    and a session without text is offered once."""
    mark = world.now - timedelta(days=6)
    TopicConfig.objects.filter(pk=world.config.pk).update(last_swept_at=mark)
    old, recent, silent = (str(uuid.uuid4()) for _ in range(3))
    seed_ch_spans(
        [
            _turn(world.project, old, world.now - timedelta(days=4), "One?", "Yes."),
            _turn(world.project, recent, world.now - timedelta(hours=1), "Two?", "No."),
            _turn(world.project, silent, world.now - timedelta(hours=2), "", ""),
        ]
    )
    project = {"project_id": str(world.project.id)}

    waited = live.run_sweep_candidates(project)
    assert set(waited["unit_ids"]) == {recent, silent}
    result = live.run_drain_batch({**project, "unit_ids": [silent]})
    assert result["read"] == 0
    found = live.run_sweep_candidates(project)
    assert found["unit_ids"] == [recent]
    assert found["watermark"]
