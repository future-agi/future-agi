"""A release the spans name is compared on the same days, as a prompt version
or a model is: the traces whose spans name it against those on another
release, balanced on the model. A marked release counts once the spans show
it rolling out; a release no span names, or a note marked by hand, stays a
timing fit."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from tracer.models.why import WhyExplanation
from tracer.services.clickhouse.v2.query_builders import why_compare, why_events
from tracer.services.why import compare, explanations, lanes
from tracer.services.why.collectors import agent

T0 = datetime(2026, 11, 2, tzinfo=UTC)
ONSET = T0 + timedelta(hours=48)
END = T0 + timedelta(hours=96)
RAMP = [{"t": ONSET - timedelta(hours=2), "share": 0.6}]


def from_spans(name="agent-1.9", ramp=RAMP):
    at = ONSET - timedelta(hours=2)
    return lanes.event(
        "agent", f"version:{name}", at, name, agent.FROM_SPANS, name, ramp
    )


def marked(name="Agent 1.9", ramp=RAMP, origin=agent.FROM_MARKERS):
    at = ONSET - timedelta(hours=3)
    found = lanes.event("agent", f"{name}:abcd1234", at, name, origin, "a-uuid", ramp)
    if ramp:
        # The spans' own name, as the agent lane keeps it with their ramp.
        found[agent.SPAN_NAME] = "agent 1.9"
    return found


def test_a_release_the_spans_name_is_split_by_that_name():
    assert explanations.span_release(from_spans()) == "agent-1.9"
    # A marked release, by the name its spans give it, not the marker's.
    assert explanations.span_release(marked()) == "agent 1.9"
    # A release no span named, and a note marked by hand, are not.
    assert explanations.span_release(marked(ramp=None)) is None
    assert explanations.span_release(marked(origin="from marked changes")) is None
    assert explanations.span_release(from_spans(ramp=[])) is None


def test_a_release_that_rolled_out_is_a_candidate():
    picked = explanations.candidates([from_spans(), marked(ramp=None)], ONSET, "hour")
    assert [event["id"] for event in picked] == [from_spans()["id"]]


def test_a_release_is_balanced_on_the_model():
    assert compare.other_lane(why_compare.RELEASE) == why_compare.MODEL
    balance = compare.default_balance(why_compare.RELEASE)
    assert balance == [why_compare.DAY, why_compare.MODEL]
    # The other lanes keep their pairing.
    assert compare.other_lane(why_compare.PROMPT) == why_compare.MODEL
    assert compare.other_lane(why_compare.MODEL) == why_compare.PROMPT


def test_the_comparison_reads_traces_by_their_spans_releases():
    sql, params = why_compare.compare_query(
        "p1",
        {"type": "system_metric", "id": "error_rate"},
        T0,
        END,
        {"kind": why_compare.RELEASE, "value": "agent-1.9"},
        [why_compare.DAY, why_compare.MODEL],
    )
    assert "notEmpty(releases)" in sql
    assert "has(releases, %(value)s)" in sql
    assert params["value"] == "agent-1.9"


@pytest.mark.parametrize(
    "metric",
    (
        {"type": "system_metric", "id": "error_rate"},
        {"type": "eval_metric", "id": "e1", "output": "SCORE"},
    ),
)
@pytest.mark.parametrize("kind", why_compare.KINDS)
def test_only_a_release_comparison_reads_the_release_column(kind, metric):
    sql, _ = why_compare.compare_query(
        "p1", metric, T0, END, {"kind": kind, "value": "v"}, [why_compare.DAY]
    )
    # Both branches of the spans read, or neither.
    reads = 0 if kind == why_compare.RELEASE else 2
    assert sql.count("'' AS release, is_deleted") == reads


@pytest.mark.parametrize(
    "metric",
    (
        {"type": "system_metric", "id": "error_rate"},
        {"type": "eval_metric", "id": "e1", "output": "SCORE"},
    ),
)
@pytest.mark.parametrize(
    "kind,ceiling",
    (
        (why_compare.PROMPT, 4 * 1024**3),
        (why_compare.MODEL, 4 * 1024**3),
        (why_compare.RELEASE, why_events.MAX_READ_BYTES),
    ),
)
def test_a_prompt_or_model_comparison_may_read_a_larger_window(kind, ceiling, metric):
    sql, params = why_compare.compare_query(
        "p1", metric, T0, END, {"kind": kind, "value": "v"}, [why_compare.DAY]
    )
    assert "max_bytes_to_read = %(read_bytes)s" in sql
    assert params["read_bytes"] == ceiling
    # One lane's ramp keeps its own ceiling.
    _, ramp = why_events.model_ramp_query("p1", T0, END)
    assert ramp["read_bytes"] == why_events.MAX_READ_BYTES == 1024**3


def _change():
    return {
        "onset": {"t": ONSET, "direction": "up", "delta": 20.0, "p": 1e-6},
        "segments": [
            {"start": T0, "end": ONSET - timedelta(hours=1), "mean": 10.0},
            {"start": ONSET, "end": END, "mean": 30.0},
        ],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": False,
    }


@pytest.mark.django_db
def test_the_compare_stage_compares_a_release_by_its_span_name(
    observe_project, monkeypatch
):
    calls = []

    def compared(project, metric, start, end, candidate, balance_on, after=None):
        calls.append((candidate, balance_on))
        return {"with": {"n": 1}, "without": {"n": 1}}

    module = SimpleNamespace(
        why_compare=why_compare,
        SessionsOnly=type("SessionsOnly", (Exception,), {}),
        default_balance=compare.default_balance,
        prompt_peers=lambda project, value: [],
        compare=compared,
    )
    monkeypatch.setattr(explanations, "_compare", lambda: module)
    metric = {"type": "system_metric", "id": "error_rate"}
    release = from_spans()
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=explanations.request_for(metric, "Error rate", T0, END, "hour"),
        result=explanations.plain({"change": _change(), "events": [release]}),
    )
    explanations.compare_candidates(str(explanation.pk))
    expected = {"kind": why_compare.RELEASE, "value": "agent-1.9"}
    assert calls == [(expected, [why_compare.DAY, why_compare.MODEL])]
    saved = WhyExplanation.no_workspace_objects.get(pk=explanation.pk)
    assert release["id"] in saved.result["comparisons"]


@pytest.mark.django_db
def test_a_marker_no_span_comes_up_for_ends_nothing_a_release_held(
    observe_project, monkeypatch
):
    """The marker of a rollback names a release the spans knew already, so
    what the release before it held is counted over the whole level after; a
    release that comes up on the spans later is in neither group, and what the
    first held before it came counts too."""
    calls = []

    def compared(project, metric, start, end, candidate, balance_on, after=None):
        calls.append((candidate.get("later"), after))
        return {"with": {"n": 1}, "without": {"n": 1}}

    module = SimpleNamespace(
        why_compare=why_compare,
        SessionsOnly=type("SessionsOnly", (Exception,), {}),
        default_balance=compare.default_balance,
        compare=compared,
    )
    monkeypatch.setattr(explanations, "_compare", lambda: module)
    metric = {"type": "system_metric", "id": "error_rate"}
    release, back_at = from_spans(), ONSET + timedelta(hours=12)
    back = {**marked("agent-1.8", ramp=None), "at": back_at}
    newer = {**from_spans("agent-2.0"), "at": back_at}
    for later in (back, newer):
        explanation = WhyExplanation.no_workspace_objects.create(
            project=observe_project,
            organization_id=observe_project.organization_id,
            workspace_id=observe_project.workspace_id,
            request=explanations.request_for(metric, "Error rate", T0, END, "hour"),
            result=explanations.plain(
                {"change": _change(), "events": [release, later]}
            ),
        )
        explanations.compare_candidates(str(explanation.pk))
    whole, before_it = (ONSET, END), (ONSET, back_at)
    assert calls == [(None, [whole]), (["agent-2.0"], [whole, before_it])]
