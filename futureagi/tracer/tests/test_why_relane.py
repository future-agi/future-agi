"""A saved explanation's lanes read again: one built before its spans were
written takes the lanes the spans connect now, with their changes compared
on the same days, and keeps what it said when the cause stays; one whose
window holds a change someone records or removes reads that change, and
the lanes only recorded changes connect follow them."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from django.utils import timezone
from rest_framework import status

from tracer.models.topics import Topic, TopicConfig
from tracer.models.why import COMPLETED, ChangeMarker, WhyExplanation
from tracer.services.clickhouse.v2.query_builders import why_compare
from tracer.services.why import (
    events,
    explain,
    explanations,
    gate,
    lanes,
    topic_series,
)
from tracer.services.why.collectors import agent, model
from tracer.tests.test_why_markers import EDITOR, _member, _session

MARKERS = "/tracer/why/markers/"
HOUR = timedelta(hours=1)
VERSION = "11111111-1111-4111-8111-111111111111"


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
    """A self-hosted install with the explainer switched on."""
    settings.CLOUD_DEPLOYMENT = ""
    settings.WHY_EXPLAINER = True


def _times():
    """A window of the last six days, moving a day ago: a change in its
    first hours is days before the move."""
    end = timezone.now().replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=6)
    return start, end - timedelta(days=1), end


def _change(start, onset, end):
    return {
        "onset": {"t": onset, "direction": "up", "delta": 20.0, "p": 1e-6},
        "segments": [
            {"start": start, "end": onset - HOUR, "mean": 10.0},
            {"start": onset, "end": end, "mean": 30.0},
        ],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": False,
    }


def _compared(effect, p):
    return {
        "with": {"value": 10.0 + effect, "n": 500, "items": 500, "ci": 1.0},
        "without": {"value": 10.0, "n": 500, "items": 500, "ci": 1.0},
        "effect": effect,
        "p": p,
        "share": 1.0,
        "balance": {"dimension": [], "balanced": True},
        "days": 2,
        "unit": "%",
    }


def _saved(project, claimed):
    """A completed explanation of a rise in error rate that a prompt version
    caused, with the lanes ``claimed`` connected."""
    start, onset, end = _times()
    prompt = lanes.event(
        "prompt",
        VERSION,
        onset - 2 * HOUR,
        "Prompt v2.4",
        "from Prompts",
        VERSION,
        ramp=[{"t": onset - 2 * HOUR, "share": 0.5}],
    )
    change = _change(start, onset, end)
    sources = lanes.source_states(claimed)
    comparisons = {prompt["id"]: _compared(20.0, 1e-6)}
    answer = explain.explain(
        change, sources, [prompt], comparisons, metric="error rate", unit="%"
    )
    metric = {"type": "system_metric", "id": "error_rate"}
    result = {
        **answer,
        "series": {"points": [{"t": start, "value": 10.0, "n": 100}], "unit": "%"},
        "change": change,
        "events": [prompt],
        "lanes": sources,
        "comparisons": comparisons,
        "events_window": {"start": start, "end": end},
    }
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        status=COMPLETED,
        request=explanations.request_for(metric, "Error rate", start, end, "hour"),
        result=explanations.plain(result),
    )


@pytest.mark.django_db
def test_a_snapshot_built_before_its_spans_takes_the_lanes_they_connect(
    observe_project, monkeypatch
):
    saved = _saved(observe_project, {"prompt": "from Prompts"})
    before = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    assert "model" in before["confidence_capped_by"]
    _, onset, _ = _times()
    served = lanes.event(
        "model",
        "openai/gpt-5",
        onset - 3 * HOUR,
        "openai/gpt-5",
        model.FROM_SPANS,
        "openai/gpt-5",
        ramp=[{"t": onset - 3 * HOUR, "share": 0.4}],
    )
    claimed = {"prompt": "from Prompts", "model": model.FROM_SPANS}
    monkeypatch.setattr(
        events,
        "collect",
        lambda *args, **kwargs: {
            "sources": lanes.source_states(claimed),
            "events": [served],
        },
    )
    monkeypatch.setattr(events, "recorded", lambda *args: {"sources": [], "events": []})
    asked = []

    def compare(project, metric, start, end, candidate, balance_on, after=None):
        asked.append(candidate)
        # The model holds none of the rise.
        return _compared(0.2, 0.8)

    module = SimpleNamespace(
        why_compare=why_compare,
        SessionsOnly=type("SessionsOnly", (Exception,), {}),
        default_balance=lambda kind: ["day"],
        prompt_peers=lambda project, value: [],
        compare=compare,
    )
    monkeypatch.setattr(explanations, "_compare", lambda: module)

    assert explanations.relane(str(saved.pk))
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    assert asked == [{"kind": "model", "value": "openai/gpt-5"}]
    states = {row["source"]: row["state"] for row in after["lanes"]}
    assert states["model"] == lanes.CONNECTED
    assert served["id"] in {event["id"] for event in after["events"]}
    rows = {row["source"]: row["state"] for row in after["sources"]}
    assert rows["model"] == explain.NOT_IT
    assert "model" not in after["confidence_capped_by"]
    # The cause and what the page says about it stay as saved.
    assert after["verdict"] == before["verdict"]
    assert after["cause_event_id"] == before["cause_event_id"]
    assert after["checks"] == before["checks"]
    assert after[explanations.LANES_READ_AT]


@pytest.mark.django_db
def test_a_snapshot_built_by_hand_keeps_its_cause_and_reads_the_model(
    observe_project, monkeypatch
):
    # A topic's drop saved as the demo seed builds its flagship: by hand,
    # with no events window, no as_of and no compare stage's reason, and the
    # model lane not read because the spans were not written yet.
    TopicConfig.no_workspace_objects.create(
        project=observe_project, status="live", enabled=True
    )
    topic = Topic.no_workspace_objects.create(
        project=observe_project, lens="want", name="Refund status"
    )
    asked = {
        "type": topic_series.TYPE,
        "id": "resolution_rate",
        "topic_id": str(topic.pk),
        "lens": "want",
    }
    metric = topic_series.resolve(observe_project, asked)
    start, onset, end = _times()
    prompt = lanes.event(
        "prompt",
        VERSION,
        onset - 2 * HOUR,
        "Prompt v2.4",
        "from Prompts",
        VERSION,
        ramp=[{"t": onset, "share": 0.6}],
    )
    change = {
        **_change(start, onset, end),
        "onset": {"t": onset, "direction": "down", "delta": -30.0, "p": 1e-6},
    }
    held = ("prompt", "agent", "tool", "eval", "traffic")
    sources = lanes.source_states(dict.fromkeys(held, "from fixtures"))
    comparisons = {prompt["id"]: _compared(-30.0, 1e-6)}
    answer = explain.explain(
        change, sources, [prompt], comparisons, bucket="day", unit="%"
    )
    saved = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        status=COMPLETED,
        request=explanations.request_for(metric, "Refund status", start, end, "day"),
        result=explanations.plain(
            {
                **answer,
                "series": {"points": [{"t": start, "value": 92.0, "n": 50}]},
                "change": change,
                "events": [prompt],
                "lanes": sources,
                "comparisons": comparisons,
            }
        ),
    )
    before = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    served = lanes.event(
        "model",
        "anthropic/claude-haiku",
        onset - timedelta(days=1),
        "anthropic/claude-haiku",
        model.FROM_SPANS,
        "anthropic/claude-haiku",
        ramp=[{"t": onset - timedelta(days=1), "share": 0.4}],
    )
    # Every lane but the knowledge base and the gateway answers now.
    claimed = {
        lane: "from spans" for lane in lanes.LANES if lane not in ("kb", "gateway")
    }
    monkeypatch.setattr(
        events,
        "collect",
        lambda *args, **kwargs: {
            "sources": lanes.source_states(claimed),
            "events": [served],
        },
    )
    monkeypatch.setattr(events, "recorded", lambda *args: {"sources": [], "events": []})
    # The model's sessions on the same days hold none of the drop.
    monkeypatch.setattr(
        explanations,
        "_topic_reads",
        lambda *args: ({event["id"]: _compared(0.5, 0.7) for event in args[2]}, {}),
    )

    assert explanations.relane(str(saved.pk))
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    assert after["cause_event_id"] == before["cause_event_id"] == prompt["id"]
    assert after["verdict"] == before["verdict"]
    rows = {row["source"]: row["state"] for row in after["sources"]}
    assert rows["model"] == explain.NOT_IT
    assert rows["prompt"] == explain.CAUSE
    assert after["confidence"] == explain.LIKELY
    assert after["confidence_capped_by"] == ["kb", "gateway"]


@pytest.mark.django_db
def test_a_change_recorded_in_the_window_is_read_by_saved_explanations(
    observe_project, monkeypatch
):
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)
    saved = _saved(observe_project, {"prompt": "from Prompts"})
    start, _, _ = _times()
    marker = ChangeMarker.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        name="Agent 4.2",
        at=start + 2 * HOUR,
    )
    assert explanations.recheck_recorded(observe_project, marker.at) == 1
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    states = {row["source"]: (row["state"], row["origin"]) for row in after["lanes"]}
    assert states["agent"] == (lanes.CONNECTED, agent.FROM_MARKERS)
    labels = [event["label"] for event in after["events"]]
    assert labels == ["Agent 4.2", "Prompt v2.4"]
    rows = {row["source"]: row for row in after["sources"]}
    assert rows["agent"]["word"].startswith("Nothing near")
    assert "agent" not in after["confidence_capped_by"]
    # Removed again, the lane it alone connected follows it.
    marker.delete()
    assert explanations.recheck_recorded(observe_project, marker.at) == 1
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    states = {row["source"]: row["state"] for row in after["lanes"]}
    assert states["agent"] == lanes.NOT_CONNECTED
    assert [event["label"] for event in after["events"]] == ["Prompt v2.4"]


def _saved_empty(project):
    """A completed explanation of a window with nothing measured in it."""
    start, _, end = _times()
    change = {
        "onset": None,
        "segments": [],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": True,
    }
    sources = lanes.source_states({"prompt": "from Prompts"})
    answer = explain.explain(change, sources, [], {}, metric="error rate", unit="%")
    answer = {**answer, **explanations._no_data(answer)}
    metric = {"type": "system_metric", "id": "error_rate"}
    result = {
        **answer,
        "series": {"points": [], "unit": "%"},
        "change": change,
        "events": [],
        "lanes": sources,
        "comparisons": {},
    }
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        status=COMPLETED,
        request=explanations.request_for(metric, "Error rate", start, end, "hour"),
        result=explanations.plain(result),
    )


@pytest.mark.django_db
def test_a_window_with_no_data_still_reads_a_change_recorded_in_it(
    observe_project, monkeypatch
):
    """The toast promises every saved explanation re-checks a marked change
    within a minute: one with nothing measured shows the change in its lane
    rows too, and still says there is no data."""
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)
    saved = _saved_empty(observe_project)
    start, _, _ = _times()
    marker = ChangeMarker.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        name="Agent 4.2",
        at=start + 2 * HOUR,
    )
    assert explanations.recheck_recorded(observe_project, marker.at) == 1
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    states = {row["source"]: (row["state"], row["origin"]) for row in after["lanes"]}
    assert states["agent"] == (lanes.CONNECTED, agent.FROM_MARKERS)
    assert [event["label"] for event in after["events"]] == ["Agent 4.2"]
    rows = {row["source"]: row for row in after["sources"]}
    assert rows["agent"]["state"] != lanes.NOT_CONNECTED
    assert after["verdict"]["headline"] == explanations.NO_DATA_HEADLINE
    assert after["confidence"] is None
    assert explanations.LANES_READ_AT in after
    # Spans are never read again for a window with no data.
    assert not explanations.relane(str(saved.pk), spans=True)


@pytest.mark.django_db
def test_a_recorded_release_keeps_the_rollout_its_snapshot_holds(
    observe_project, monkeypatch
):
    monkeypatch.setattr(gate, "enabled_for", lambda organization, user=None: True)
    start, _, _ = _times()
    first = ChangeMarker.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        name="Agent 4.1",
        at=start + HOUR,
    )
    saved = _saved(observe_project, {"prompt": "from Prompts"})
    # The release as the run read it: its marker, with the spans' rollout.
    rolled = lanes.event(
        "agent",
        f"Agent 4.1:{str(first.id)[:8]}",
        first.at,
        "Agent 4.1",
        agent.FROM_MARKERS,
        str(first.id),
        ramp=[{"t": first.at, "share": 0.5}],
    )
    result = dict(saved.result)
    result["events"] = explanations.plain([rolled, *result["events"]])
    WhyExplanation._base_manager.filter(pk=saved.pk).update(result=result)
    second = ChangeMarker.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        name="Agent 4.2",
        at=start + 3 * HOUR,
    )
    assert explanations.recheck_recorded(observe_project, second.at) == 1
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    by_label = {event["label"]: event for event in after["events"]}
    assert set(by_label) == {"Agent 4.1", "Agent 4.2", "Prompt v2.4"}
    assert by_label["Agent 4.1"]["ramp"] == [{"t": first.at.isoformat(), "share": 0.5}]


@pytest.mark.django_db
def test_more_recorded_changes_than_one_read_carries_change_nothing(
    observe_project, monkeypatch
):
    saved = _saved(observe_project, {"prompt": "from Prompts"})
    over = {
        "sources": lanes.source_states({}, unavailable={"agent"}),
        "events": [],
    }
    monkeypatch.setattr(events, "recorded", lambda *args: over)
    assert not explanations.relane(str(saved.pk), spans=False)
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    assert explanations.LANES_READ_AT not in after


@pytest.mark.django_db
def test_a_change_outside_the_window_reads_nothing_again(observe_project):
    saved = _saved(observe_project, {"prompt": "from Prompts"})
    _, _, end = _times()
    assert explanations.recheck_recorded(observe_project, end + HOUR) == 0
    after = WhyExplanation.no_workspace_objects.get(pk=saved.pk).result
    assert explanations.LANES_READ_AT not in after


@pytest.mark.django_db
def test_recording_and_removing_a_change_re_checks_saved_explanations(
    organization, workspace, observe_project, licensed, explainer_on, monkeypatch
):
    rechecked = []
    monkeypatch.setattr(
        explanations,
        "recheck_recorded",
        lambda project, at: rechecked.append((project.pk, at)) or 0,
    )
    editor = _member(organization, workspace, **EDITOR)
    client = _session(editor, organization, workspace)
    at = (timezone.now() - HOUR).replace(microsecond=0)
    body = {
        "project_id": str(observe_project.id),
        "name": "v1.2.0",
        "at": at.isoformat(),
    }
    created = client.post(MARKERS, body, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content
    marker_id = created.json()["result"]["id"]
    removed = client.delete(f"{MARKERS}{marker_id}/")
    assert removed.status_code == status.HTTP_200_OK, removed.content
    assert rechecked == [(observe_project.pk, at)] * 2


@pytest.mark.django_db
def test_a_recheck_that_fails_never_fails_the_marker(
    organization, workspace, observe_project, licensed, explainer_on, monkeypatch
):
    def broken(project, at):
        raise RuntimeError("read failed")

    monkeypatch.setattr(explanations, "recheck_recorded", broken)
    editor = _member(organization, workspace, **EDITOR)
    client = _session(editor, organization, workspace)
    at = datetime.now(UTC).replace(microsecond=0) - HOUR
    body = {
        "project_id": str(observe_project.id),
        "name": "v1.3.0",
        "at": at.isoformat(),
    }
    created = client.post(MARKERS, body, format="json")
    assert created.status_code == status.HTTP_201_CREATED, created.content


@pytest.mark.django_db
def test_relane_bumps_why_lookup_generation_only_when_changed(
    observe_project, monkeypatch, django_capture_on_commit_callbacks
):
    from tracer.services.why import lookup

    bumped = []
    monkeypatch.setattr(lookup, "saved_changed", lambda pid: bumped.append(pid))

    start, onset, end = _times()
    saved = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        status=COMPLETED,
        request={
            "metric": {"type": "system_metric", "id": "latency_p95"},
            "window": {
                "start": start.isoformat(),
                "end": end.isoformat(),
                "bucket": "day",
            },
            "scope": {},
        },
        result=explanations.plain(
            {
                "series": {"points": [{"t": start, "value": 100.0, "n": 50}]},
                "change": _change(start, onset, end),
                "events": [],
                "lanes": lanes.source_states({}),
                "sources": [],
                "comparisons": {},
                "verdict": {"kind": explain.NOISE},
            }
        ),
    )

    monkeypatch.setattr(
        explanations.events,
        "collect",
        lambda *_a, **_kw: {"events": [], "sources": lanes.source_states({})},
    )
    monkeypatch.setattr(
        explanations.events,
        "recorded",
        lambda *_a, **_kw: {"events": [], "sources": []},
    )

    with django_capture_on_commit_callbacks(execute=True):
        changed_first = explanations.relane(str(saved.pk))
    assert changed_first is True
    assert bumped == [observe_project.id]

    bumped.clear()
    with django_capture_on_commit_callbacks(execute=True):
        changed_second = explanations.relane(str(saved.pk))
    assert changed_second is False
    assert bumped == []
