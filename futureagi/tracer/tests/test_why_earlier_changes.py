"""Changes Postgres holds earlier in an explanation's window than the days
it checks: a release marked days before the move stays on the explanation,
its lane reads its last change ("Nothing near Nov 28 · last change Nov 24")
rather than "No change", and a lane that read nothing in the checked days
is connected by it."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.models.why import ChangeMarker, WhyExplanation
from tracer.services.why import events, explain, explanations, gate, lanes
from tracer.services.why.collectors import agent

START = datetime(2026, 11, 24, tzinfo=UTC)
ONSET = START + timedelta(days=4)
END = START + timedelta(days=6)
EARLY = START + timedelta(hours=2)


@pytest.fixture
def why_on(monkeypatch):
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)


def _release(at=EARLY):
    return lanes.event(
        "agent", "Agent 4.2:abcd1234", at, "Agent 4.2", agent.FROM_MARKERS, "abcd"
    )


def _change():
    return {
        "onset": {"t": ONSET, "direction": "down", "delta": -10.0, "p": 1e-6},
        "segments": [
            {"start": START, "end": ONSET - timedelta(hours=1), "mean": 80.0},
            {"start": ONSET, "end": END, "mean": 70.0},
        ],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": False,
    }


def test_earlier_changes_join_the_events_and_connect_their_lane():
    later = lanes.event("prompt", "v2", ONSET, "Prompt v2.4", "from Prompts", "v2")
    found = {
        "sources": lanes.source_states({"prompt": "from Prompts"}),
        "events": [later],
    }
    earlier = {
        "sources": lanes.source_states({"agent": agent.FROM_MARKERS}),
        "events": [_release(), later],
    }
    merged = explanations._with_recorded(found, earlier)
    ids = [event["id"] for event in merged["events"]]
    assert ids == [_release()["id"], later["id"]]
    states = {row["source"]: (row["state"], row["origin"]) for row in merged["sources"]}
    assert states["agent"] == (lanes.CONNECTED, agent.FROM_MARKERS)
    assert states["prompt"] == (lanes.CONNECTED, "from Prompts")
    assert states["kb"] == (lanes.NOT_CONNECTED, "")


def test_a_lane_with_a_change_earlier_in_the_window_reads_its_last_change():
    claimed = {lane: "from fixtures" for lane in lanes.LANES}
    result = explain.explain(
        _change(), lanes.source_states(claimed), [_release()], {}, bucket="hour"
    )
    row = next(row for row in result["sources"] if row["source"] == "agent")
    assert row["state"] == explain.NO_CHANGE
    assert row["word"] == "Nothing near Nov 28 · last change Nov 24"


@pytest.mark.django_db
def test_a_release_marked_before_the_days_checked_stays_on_the_explanation(
    observe_project, why_on, monkeypatch
):
    ChangeMarker.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        name="Agent 4.2",
        at=EARLY,
    )
    read = events.recorded(observe_project, START, ONSET - explain.FIT_BEFORE)
    assert [event["label"] for event in read["events"]] == ["Agent 4.2"]
    # The checked days hold no change: the lanes read there say nothing.
    monkeypatch.setattr(
        events,
        "collect",
        lambda *args, **kwargs: {"sources": lanes.source_states({}), "events": []},
    )
    metric = {"type": "system_metric", "id": "error_rate"}
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=explanations.request_for(metric, "Error rate", START, END, "hour"),
        result=explanations.plain({"change": _change()}),
    )
    explanations.collect_events(str(explanation.pk))
    saved = WhyExplanation.no_workspace_objects.get(pk=explanation.pk).result
    assert [event["label"] for event in saved["events"]] == ["Agent 4.2"]
    states = {row["source"]: row["state"] for row in saved["lanes"]}
    assert states["agent"] == lanes.CONNECTED
    assert saved["events_window"]["start"] == (ONSET - explain.FIT_BEFORE).isoformat()
