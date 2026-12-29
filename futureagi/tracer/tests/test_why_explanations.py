"""Saved change explanations: a run goes through every stage on stubbed reads
and saves its snapshot; a completed snapshot never changes while its truth
(still true or recovered) is recomputed; a licence that lapses mid-run fails
the run; and the API starts the run, keeps to the caller's projects, and lets
Viewers read explanations but not start one. The sweeps fail runs whose
workflow stopped and recheck saved changes only while the organization is
licensed.

The compare, decompose and behaviour services are swapped in through the
service module's loaders (``_compare``, ``_decompose``, ``_behaviour``), and
the series and event reads through their modules, so nothing reads
ClickHouse.
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework import status
from structlog.testing import capture_logs
from temporalio.exceptions import ApplicationError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.temporal.eval_tasks.client import WF_CLOSED, WF_PROGRESSING
from tfc.temporal.why import activities, client
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.why import (
    COMPLETED,
    FAILED,
    PENDING,
    RECOVERED,
    RUNNING,
    STILL_TRUE,
    UNKNOWN,
    FrozenSnapshot,
    WhyExplanation,
)
from tracer.services.clickhouse.query_builders.eval_metrics import PASS_FAIL
from tracer.services.why import (
    events,
    explain,
    explanations,
    gate,
    lanes,
    pairs,
    series,
)
from tracer.tests.test_instant_eval_insights_roles import _signed_in
from tracer.tests.test_why_behaviour import (
    BEHAVIOUR,
    MATCHED,
    PAIRED,
    PATHS,
    TRANSCRIPTS,
    reads,
)
from tracer.views import why as why_views

EXPLANATIONS = "/tracer/why/explanations/"
REFUSED = "Write access denied to this workspace"
T0 = datetime(2026, 11, 2, tzinfo=UTC)
ONSET = T0 + timedelta(hours=48)
END = T0 + timedelta(hours=96)
VERSION = str(uuid4())
HEADLINE = "Support v2 · 20 of 20 points"
PROMPT_EVENT = lanes.event(
    "prompt",
    VERSION,
    ONSET - timedelta(hours=2),
    "Support v2",
    "from Prompts",
    VERSION,
    ramp=[{"t": ONSET - timedelta(hours=2), "share": 0.5}],
)
# A label move names a version but ran on no new spans: it is never compared.
LABEL_MOVE = lanes.event(
    "prompt",
    "label-1",
    ONSET - timedelta(hours=1),
    "Production → Support v2",
    "from Prompts",
    ref=VERSION,
)
# A model that came a day after the onset.
MODEL_EVENT = lanes.event(
    "model",
    "openai/gpt-5",
    ONSET + timedelta(days=1),
    "openai/gpt-5",
    "from span model and provider",
    "openai/gpt-5",
    ramp=[{"t": ONSET + timedelta(days=1), "share": 0.2}],
)
COMPARISON = {
    "with": {"value": 30.0, "n": 500, "items": 500, "ci": 1.0},
    "without": {"value": 10.0, "n": 500, "items": 500, "ci": 1.0},
    "effect": 20.0,
    "p": 1e-6,
    "share": 1.0,
    "balance": {"dimension": [], "balanced": True},
    "reweighted_effect": 20.0,
    "also_moved": [],
    "days": 2,
    "unit": "%",
    "skipped_session_rows": 0,
}
RUNS = [
    explanations.read_series,
    explanations.collect_events,
    explanations.compare_candidates,
    explanations.split_change,
    explanations.decide,
    explanations.summarise_behaviour,
    explanations.save,
]


def _points(start=T0, hours=96, before=10.0, after=30.0, at=48):
    """An hourly error rate that steps from ``before`` to ``after``."""
    return [
        {
            "t": start + timedelta(hours=hour),
            "value": (before if hour < at else after) + (0.5 if hour % 2 else -0.5),
            "n": 100,
        }
        for hour in range(hours)
    ]


def _explanation(project, **fields):
    asked = explanations.request_for(
        {"type": "system_metric", "id": "error_rate"}, "error rate", T0, END, "hour"
    )
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=asked,
        **fields,
    )


def _project_elsewhere(user, name="Elsewhere"):
    """A project of a new organization."""
    org = Organization.objects.create(name=name)
    return Project.objects.create(
        name=name,
        organization=org,
        workspace=Workspace.objects.create(
            name=name, organization=org, created_by=user
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


def _flat(value, reads):
    """A series read that records the project and returns an hourly point
    at ``value`` for every hour of the read."""

    def build(project, metric, start, end, bucket, run=None, now=None):
        reads.append(project.id)
        hours = int((end - start) / timedelta(hours=1))
        points = [
            {"t": start + timedelta(hours=hour), "value": value, "n": 10}
            for hour in range(hours)
        ]
        return {"points": points, "unit": "%"}

    return build


def _snapshot_change(before=30.0, after=10.0):
    """A kept change-point result: the metric moved from ``before`` to
    ``after`` at the onset."""
    return explanations.plain(
        {
            "onset": {
                "t": ONSET,
                "direction": "down" if after < before else "up",
                "delta": after - before,
                "p": 0.0,
            },
            "segments": [
                {
                    "start": T0,
                    "end": ONSET - timedelta(hours=1),
                    "mean": before,
                    "ci_lo": before,
                    "ci_hi": before,
                },
                {
                    "start": ONSET,
                    "end": END - timedelta(hours=1),
                    "mean": after,
                    "ci_lo": after,
                    "ci_hi": after,
                },
            ],
            "normal_band": {"lo": None, "hi": None, "method": "none"},
            "is_noise": False,
        }
    )


@pytest.fixture(autouse=True)
def explainer_on(monkeypatch):
    """The explainer's server-side switch is on for every organization here;
    test_why_markers.py covers the switch itself."""
    monkeypatch.setattr(gate, "why_enabled", lambda request: True)


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    allowed = {"insights"}
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(
            allowed=feature_id in allowed, feature_id=feature_id
        ),
    )
    return allowed


@pytest.fixture
def services(monkeypatch):
    """Stub reads: a step in the error rate at ONSET, a new prompt version
    just before it, a label move and a model that came after, and the
    compare, decompose and behaviour services."""
    calls: dict[str, list] = {
        "events": [],
        "compare": [],
        "decompose": [],
        "behaviour": [],
        "outcome": [],
    }

    def build(project, metric, start, end, bucket, run=None, now=None):
        return {"points": _points(), "unit": "%"}

    def collect(project, start, end, kinds=None, run=None):
        calls["events"].append((start, end))
        claimed = {"prompt": "from Prompts", "model": "from span model and provider"}
        return {
            "sources": lanes.source_states(claimed),
            "events": [PROMPT_EVENT, LABEL_MOVE, MODEL_EVENT],
        }

    def compare(project, metric, start, end, candidate, balance_on, after=None):
        calls["compare"].append((metric, start, end, candidate, balance_on))
        # What the change held is counted over the level after the onset.
        assert after == [(ONSET, END)]
        return COMPARISON

    def split(project, metric, before, after, segment_key, top=4, run=None):
        calls["decompose"].append((before, after, segment_key))
        # Two services, so the split has values to compare across.
        rows = [{"kind": "value", "key": name} for name in ("checkout", "search")]
        return {"unit": "%", "delta": 20.0, "even": True, "segments": rows}

    def summarise(project, start, end, candidate, run=None, *, outcome=None):
        calls["behaviour"].append((start, end, candidate))
        calls["outcome"].append(outcome)
        return {
            "a": {"label": "Other versions"},
            "b": {"label": candidate["label"]},
            "rows": [],
            "path": None,
            "traces": {"a": 40, "b": 40},
            "reason": None,
        }

    compare_module = SimpleNamespace(
        why_compare=SimpleNamespace(SYSTEM_METRICS=("error_rate",)),
        SessionsOnly=type("SessionsOnly", (Exception,), {}),
        default_balance=lambda kind: ["day", "model"],
        prompt_peers=lambda project, value: ["peer-1"],
        compare=compare,
    )
    decompose_module = SimpleNamespace(
        why_decompose=SimpleNamespace(SPAN_VALUES={"error_rate": "100 or 0"}),
        TooManySegments=type("TooManySegments", (ValueError,), {}),
        build=split,
    )
    behaviour_module = SimpleNamespace(
        prompt_candidate=lambda project, value: {
            "kind": "prompt",
            "value": value,
            "peers": [],
            "label": "Support v2",
        },
        model_candidate=lambda value: {
            "kind": "model",
            "value": value,
            "peers": [],
            "label": value,
        },
        summarise=summarise,
    )
    monkeypatch.setattr(series, "build", build)
    monkeypatch.setattr(events, "collect", collect)
    monkeypatch.setattr(explanations, "_compare", lambda: compare_module)
    monkeypatch.setattr(explanations, "_decompose", lambda: decompose_module)
    monkeypatch.setattr(explanations, "_behaviour", lambda: behaviour_module)
    return calls


@pytest.fixture
def started(monkeypatch):
    """Workflow starts, without Temporal."""
    calls: list[str] = []

    def start(explanation_id):
        calls.append(explanation_id)
        return client.workflow_id_for(explanation_id)

    monkeypatch.setattr(client, "start_why_explanation", start)
    return calls


def _body(project, **extra):
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    return {
        "project_id": str(project.id),
        "metric": {"type": "system_metric", "id": "error_rate"},
        "start": (end - timedelta(days=7)).isoformat(),
        "end": end.isoformat(),
        **extra,
    }


# ─── The run ─────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_a_run_goes_through_every_stage_and_saves_its_snapshot(
    observe_project, services
):
    explanation = _explanation(observe_project)
    assert (explanation.status, explanation.stage) == (PENDING, "queued")
    seen = []
    assert len(RUNS) == len(explanations.STAGES)
    for run in RUNS:
        run(str(explanation.id))
        # Reloaded between stages: what one stage keeps goes through JSON.
        explanation.refresh_from_db()
        seen.append((explanation.status, explanation.stage, explanation.progress))
    steps = len(explanations.STAGES)
    assert seen[:-1] == [
        (RUNNING, stage, {"step": step, "steps": steps})
        for step, stage in enumerate(explanations.STAGES[:-1], start=1)
    ]
    assert seen[-1] == (COMPLETED, explanations.DONE, {"step": steps, "steps": steps})
    assert explanation.snapshot_at is not None
    assert explanation.truth_status == STILL_TRUE
    assert explanation.truth_checked_at == explanation.snapshot_at

    result = explanation.result
    assert result["change"]["onset"]["t"] == ONSET.isoformat()
    assert result["change"]["onset"]["direction"] == "up"
    assert result["events_window"] == {
        "start": T0.isoformat(),
        "end": END.isoformat(),
    }
    # Only the version that ramped up before the onset is compared: the label
    # move ran on no new spans and the model came after.
    assert list(result["comparisons"]) == [PROMPT_EVENT["id"]]
    assert result["compare_reason"] is None
    assert services["compare"] == [
        (
            {"type": "system_metric", "id": "error_rate"},
            T0,
            END,
            {"kind": "prompt", "value": VERSION, "peers": ["peer-1"]},
            ["day", "model"],
        )
    ]
    assert services["decompose"] == [((T0, ONSET), (ONSET, END), "service_name")]
    assert result["decompose"]["reason"] is None
    assert result["cause_event_id"] == PROMPT_EVENT["id"]
    assert result["family"] == "agent"
    # Six lanes are not connected yet, so the verdict stays at Likely.
    assert result["confidence"] == "likely"
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["prompt"] == "cause"
    assert states["model"] == "after"
    assert states["tool"] == "not_connected"
    assert result["verdict"]["headline"].startswith("Support v2")
    # The same-days check writes the groups' levels in the series' unit.
    same_days = next(check for check in result["checks"] if check["id"] == "same_days")
    assert same_days["text"].startswith("With it 30% vs without 10%, same days,")
    assert [step["kind"] for step in result["waterfall"]] == [
        "anchor",
        "step",
        "rest",
        "anchor",
    ]
    assert result["behaviour"]["event_id"] == PROMPT_EVENT["id"]
    assert result["behaviour"]["summary"]["b"]["label"] == "Support v2"
    assert services["behaviour"][0][:2] == (T0, END)
    # A system metric's pairs flip on the span error flag.
    assert services["outcome"] == [None]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("reverse_output", "pass_fail"), [(False, True), (True, False)]
)
def test_an_eval_explanation_flips_its_pairs_on_the_evals_pass(
    observe_project, eval_template, services, reverse_output, pass_fail
):
    """The behaviour part of an eval explanation flips its matched pairs on
    the eval's pass, as the behaviour page does; a reversed eval has no
    failing side."""
    explanation = _explanation(observe_project)
    behaviour_at = RUNS.index(explanations.summarise_behaviour)
    for run in RUNS[:behaviour_at]:
        run(str(explanation.id))
    # The stages before it lead with the prompt change; the behaviour stage
    # then reads the eval the explanation is about.
    config = _eval_config(observe_project, eval_template)
    metric = {"type": "eval_metric", "id": str(config.id), "output": PASS_FAIL}
    if reverse_output:
        metric["reverse_output"] = True
    explanation.refresh_from_db()
    explanation.request = {**explanation.request, "metric": metric}
    explanation.save(update_fields=["request"])
    explanations.summarise_behaviour(str(explanation.id))
    explanation.refresh_from_db()
    assert explanation.result["behaviour"]["event_id"] == PROMPT_EVENT["id"]
    assert services["outcome"] == [pairs.eval_outcome(config.id, pass_fail)]


# Kept before any test swaps it, so a test can read through the real module.
_real_behaviour = explanations._behaviour


@pytest.mark.django_db
@pytest.mark.parametrize("reverse_output", [False, True])
def test_an_eval_explanation_saves_the_flips_the_behaviour_api_shows(
    auth_client,
    observe_project,
    user,
    eval_template,
    services,
    licensed,
    monkeypatch,
    reverse_output,
):
    """Read through the real behaviour module, the saved explanation's flips
    and example pair are the ones the behaviour API answers for the same
    change and eval: its runs flip on the eval's pass, and a reversed eval
    gives neither on both."""
    monkeypatch.setattr(
        "tfc.ee_gates.trace_retention_cutoff", lambda organization_id, **kwargs: None
    )
    template = PromptTemplate.objects.create(
        name="Support",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        created_by=user,
    )
    PromptVersion.objects.create(
        id=VERSION, original_template=template, template_version="2"
    )
    eval_template.config = {
        **eval_template.config,
        "output": "Pass/Fail",
        "reverse_output": reverse_output,
    }
    eval_template.save()
    config = _eval_config(observe_project, eval_template)
    explanation = _explanation(observe_project)
    behaviour_at = RUNS.index(explanations.summarise_behaviour)
    for stage in RUNS[:behaviour_at]:
        stage(str(explanation.id))
    metric = {"type": "eval_metric", "id": str(config.id), "output": PASS_FAIL}
    if reverse_output:
        metric["reverse_output"] = True
    explanation.refresh_from_db()
    explanation.request = {**explanation.request, "metric": metric}
    explanation.save(update_fields=["request"])
    read, _ = reads(PAIRED, PATHS, MATCHED, TRANSCRIPTS)
    monkeypatch.setattr(events, "connected_rows", read)
    monkeypatch.setattr(explanations, "_behaviour", _real_behaviour)
    explanations.summarise_behaviour(str(explanation.id))
    explanation.refresh_from_db()
    part = explanation.result["behaviour"]
    assert part["event_id"] == PROMPT_EVENT["id"] and part["reason"] is None
    saved = pairs.shown(part["summary"])

    body = {
        "project_id": str(observe_project.id),
        "start": "2026-11-30T00:00:00Z",
        "end": "2026-12-02T00:00:00Z",
        "candidate": {"kind": "prompt", "value": VERSION},
        "metric": {"type": "eval_metric", "id": str(config.id)},
    }
    response = auth_client.post(BEHAVIOUR, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    shown = response.json()["result"]
    assert saved["flips"] == shown["flips"]
    assert saved["pairs_reason"] == shown["pairs_reason"]
    if reverse_output:
        assert saved["flips"] is None and saved["example_pair"] is None
        assert shown["example_pair"] is None
        assert saved["pairs_reason"] == pairs.NOT_PASS_FAIL
        return
    assert saved["flips"]["worse"] == 6 and saved["pairs_reason"] is None
    for side in ("before", "after"):
        mine, theirs = saved["example_pair"][side], shown["example_pair"][side]
        assert mine["label"] == theirs["label"]
        assert mine["trace_id"] == theirs["trace_id"]
    assert saved["example_pair"]["after"]["label"] == "Support 2 · fail"


def _one_a_bucket(observe_project, monkeypatch, values, bucket):
    """What a run saves of an error rate read from one trace of two spans each
    ``bucket``, with no change on any lane."""
    step = explain.STEP[bucket]
    end = T0 + len(values) * step
    points = [
        {"t": T0 + i * step, "value": float(value), "n": 2}
        for i, value in enumerate(values)
    ]
    monkeypatch.setattr(
        series, "build", lambda *args, **how: {"points": points, "unit": "%"}
    )
    monkeypatch.setattr(
        events,
        "collect",
        lambda *args, **how: {"sources": lanes.source_states({}), "events": []},
    )
    explanation = _explanation(observe_project)
    explanation.request = explanations.request_for(
        {"type": "system_metric", "id": "error_rate"}, "error rate", T0, end, bucket
    )
    explanation.save(update_fields=["request"])
    for run in RUNS[:-1]:
        run(str(explanation.id))
    explanations.save(str(explanation.id), now=end + step)
    explanation.refresh_from_db()
    assert explanation.status == COMPLETED
    return explanation


@pytest.mark.django_db
@pytest.mark.parametrize("bucket", ["hour", "day"])
def test_one_trace_an_hour_that_starts_to_fail_is_a_change(
    observe_project, services, monkeypatch, bucket
):
    """Six traces without an error, then six with one: the error rate rose
    from 0% to 100%, and nothing tracked says why."""
    failing = [0] * 6 + [100] * 6
    saved = _one_a_bucket(observe_project, monkeypatch, failing, bucket)
    change, verdict = saved.result["change"], saved.result["verdict"]
    assert change["is_noise"] is False
    assert (change["segments"][0]["mean"], change["onset"]["delta"]) == (0, 100)
    assert (verdict["kind"], verdict["headline"]) == ("unknown", "Not sure yet")
    assert saved.result["family"] is None
    assert saved.truth_status == STILL_TRUE


@pytest.mark.django_db
@pytest.mark.parametrize("bucket", ["hour", "day"])
@pytest.mark.parametrize(
    "values",
    [
        # Two of six fail, then four of six.
        [0, 100, 0, 0, 100, 0, 100, 0, 100, 100, 0, 100],
        # One trace fails and the next ones do not.
        [0, 0, 0, 0, 0, 100, 0, 0, 0, 0, 0, 0],
    ],
)
def test_one_trace_an_hour_that_fails_now_and_then_is_no_change(
    observe_project, services, monkeypatch, bucket, values
):
    saved = _one_a_bucket(observe_project, monkeypatch, values, bucket)
    assert saved.result["change"]["onset"] is None
    verdict = saved.result["verdict"]
    assert (verdict["kind"], verdict["headline"]) == ("noise", "Not a real change")
    assert saved.result["family"] == "noise"
    assert saved.truth_status == UNKNOWN


@pytest.mark.django_db
def test_a_few_good_hours_of_one_trace_do_not_end_a_change(
    observe_project, services, monkeypatch
):
    """Ten traces without an error, ten with one, then three without: the rate
    rose, and three traces are no evidence that it went back."""
    values = [0] * 10 + [100] * 10 + [0] * 3
    saved = _one_a_bucket(observe_project, monkeypatch, values, "hour")
    onset = saved.result["change"]["onset"]
    assert onset["t"] == (T0 + timedelta(hours=10)).isoformat()
    assert (saved.truth_status, saved.recovered_at) == (STILL_TRUE, None)


@pytest.mark.django_db
def test_a_saved_answer_keeps_what_its_events_read_left_unchecked(
    observe_project, services, monkeypatch
):
    """The speech models went unread and nothing else changed: the model lane
    says so, on the saved run as on the read, and the answer never says that
    nothing changed."""
    found = {
        "sources": lanes.source_states(dict.fromkeys(lanes.LANES, "from fixtures")),
        "events": [],
        "unchecked": ["speech"],
    }
    monkeypatch.setattr(events, "collect", lambda *_, **__: dict(found))
    explanation = _explanation(observe_project)
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()
    assert explanation.status == COMPLETED
    kept = {row["source"]: row for row in explanation.result["lanes"]}
    assert kept["model"]["unchecked"] == ["speech"]
    assert "unchecked" not in kept["prompt"]
    words = {row["source"]: row["word"] for row in explanation.result["sources"]}
    assert words["model"] == "No change · speech models not checked"
    assert words["prompt"] == "No change"
    sentence = explanation.result["verdict"]["sentence"]
    assert sentence.endswith("but 1 source could only be read in part.")


@pytest.mark.django_db
def test_a_model_lane_known_only_by_unread_speech_is_not_called_not_connected(
    observe_project, services, monkeypatch
):
    """No LLM span names a model and the voice spans went unread: whether
    the project records speech models is not known, so the lane could not be
    read, counted once, and is not offered to be connected."""
    others = [lane for lane in lanes.LANES if lane != "model"]
    found = {
        "sources": lanes.source_states(dict.fromkeys(others, "from fixtures")),
        "events": [],
        "unchecked": ["speech"],
    }
    monkeypatch.setattr(events, "collect", lambda *_, **__: dict(found))
    explanation = _explanation(observe_project)
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()
    assert explanation.status == COMPLETED
    kept = {row["source"]: row["state"] for row in explanation.result["lanes"]}
    assert kept["model"] == lanes.UNAVAILABLE
    [model] = [r for r in explanation.result["sources"] if r["source"] == "model"]
    assert model["state"] == explain.NOT_TESTED
    assert model["word"] == "Could not be read for this window"
    sentence = explanation.result["verdict"]["sentence"]
    assert sentence.endswith("but 1 source could not be read.")


@pytest.mark.django_db
def test_a_metric_the_reads_cannot_split_is_explained_by_timing_alone(
    observe_project, services
):
    explanation = _explanation(observe_project)
    explanation.request = explanations.request_for(
        {"type": "system_metric", "id": "latency_p95"}, "p95 latency", T0, END, "hour"
    )
    explanation.save(update_fields=["request"])
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()
    assert explanation.status == COMPLETED
    assert services["compare"] == [] and services["decompose"] == []
    assert explanation.result["comparisons"] == {}
    # Both stages keep why they ran no read.
    reason = explanation.result["compare_reason"]
    assert reason == explanations.METRIC_NOT_SUPPORTED
    reason = explanation.result["decompose"]["reason"]
    assert reason == explanations.METRIC_NOT_SUPPORTED
    assert explanation.result["confidence"] == "timing_only"
    assert explanation.result["behaviour"]["reason"] == explanations.NO_LEAD


@pytest.mark.django_db
def test_a_cost_change_saves_its_split_into_factors(
    observe_project, services, monkeypatch
):
    """Cost is split into tokens per trace and price per token, not by
    service. The stage reads it through the real split and saves both
    factors where the page's cost bars read them
    (``result.decompose.split.factors``)."""
    from tracer.services.why import decompose

    reads = []

    def rows(sql, params):
        reads.append(sql)
        # 100 traces before at $0.68 a trace on 10,000 tokens each, and 50
        # after at $0.83 on 10,900.
        return [
            {
                "n0": 100,
                "s0": 68.0,
                "k0": 1_000_000,
                "u0": 0,
                "n1": 50,
                "s1": 41.5,
                "k1": 545_000,
                "u1": 0,
            }
        ]

    monkeypatch.setattr(explanations, "_decompose", lambda: decompose)
    monkeypatch.setattr(events, "connected_rows", rows)
    explanation = _explanation(observe_project)
    explanation.request = explanations.request_for(
        {"type": "system_metric", "id": "cost"}, "cost", T0, END, "hour"
    )
    explanation.save(update_fields=["request"])
    # Up to and including the split stage.
    for run in RUNS[: RUNS.index(explanations.split_change) + 1]:
        run(str(explanation.id))
    explanation.refresh_from_db()
    saved = explanation.result["decompose"]
    assert saved["reason"] is None
    # Cost reads no segment.
    assert saved["segment_key"] is None
    split = saved["split"]
    assert split["before"] == pytest.approx(0.68)
    assert split["after"] == pytest.approx(0.83)
    factors = split["factors"]
    assert set(factors) == {decompose.TOKENS_PER_TRACE, decompose.COST_PER_TOKEN}
    assert factors[decompose.TOKENS_PER_TRACE]["change"] == pytest.approx(0.09)
    assert factors[decompose.COST_PER_TOKEN]["change"] == pytest.approx(
        0.1198, abs=1e-4
    )
    # One read, of the traces' cost and tokens.
    assert len(reads) == 1 and "trace_usage_metrics" in reads[0]
    # The series is a total of each hour, and the answer says so.
    explanations.decide(str(explanation.id))
    explanation.refresh_from_db()
    assert "cost per hour" in explanation.result["verdict"]["sentence"]


@pytest.mark.django_db
def test_a_time_asked_for_is_read_across_rather_than_searched_for(
    observe_project, monkeypatch
):
    """Compare's "Previous 7 days" names the time to split at: the change is
    the days after it against the days before, even where the series steps
    at another time."""
    # The error rate steps at hour 30; the question splits at hour 60.
    monkeypatch.setattr(
        series,
        "build",
        lambda project, metric, start, end, bucket, run=None, now=None: {
            "points": _points(at=30),
            "unit": "%",
        },
    )
    split = T0 + timedelta(hours=60)
    explanation = _explanation(observe_project)
    explanation.request = explanations.request_for(
        {"type": "system_metric", "id": "error_rate"},
        "error rate",
        T0,
        END,
        "hour",
        split_at=split,
    )
    explanation.save(update_fields=["request"])
    explanations.read_series(str(explanation.id), now=END + timedelta(hours=1))
    explanation.refresh_from_db()
    change = explanation.result["change"]
    assert change["onset"]["t"] == split.isoformat()
    assert change["onset"]["direction"] == "up"
    # Hours 0 to 59 against 60 to 95: (30 * 10 + 30 * 30) / 60 = 20 before.
    assert change["segments"][0]["mean"] == pytest.approx(20.0)
    assert change["segments"][1]["mean"] == pytest.approx(30.0)


@pytest.mark.django_db
def test_the_bucket_still_filling_is_left_out_of_the_series(
    observe_project, services, monkeypatch
):
    """A span count asked over a window that ends now. The hour still filling
    holds only part of its spans, so it reads low: it is left out of the saved
    series and the fit, and a flat count is not a real change rather than a
    last point outside its normal range."""
    asked_at = END - timedelta(minutes=30)
    seen_now: list[datetime | None] = []

    def build(project, metric, start, end, bucket, run=None, now=None):
        seen_now.append(now)
        points = _points(before=100.0, after=100.0)
        # The hour from END - 1h has started but not closed.
        points[-1] = {**points[-1], "value": 5.0}
        return {"points": points, "unit": "spans"}

    monkeypatch.setattr(series, "build", build)
    explanation = _explanation(observe_project)
    explanation.request = explanations.request_for(
        {"type": "system_metric", "id": "span_count"}, "span count", T0, END, "hour"
    )
    explanation.save(update_fields=["request"])
    explanations.read_series(str(explanation.id), now=asked_at)
    for run in RUNS[1:]:
        run(str(explanation.id))
    explanation.refresh_from_db()
    assert seen_now == [asked_at]
    kept = explanation.result["series"]["points"]
    assert len(kept) == 95
    assert kept[-1]["t"] == (END - timedelta(hours=2)).isoformat()
    # The numbers cover up to the end of the last closed hour, not the time
    # they were read.
    as_of = (END - timedelta(hours=1)).isoformat()
    assert explanation.result["series"]["as_of"] == as_of
    assert explanation.result["series"]["unit"] == "spans"
    assert explanation.result["change"]["is_noise"]
    # Nothing moved, so nothing was compared or split, and both say why.
    assert explanation.result["compare_reason"] == explanations.NO_CHANGE
    assert explanation.result["decompose"]["reason"] == explanations.NO_CHANGE
    assert explanation.result["verdict"]["headline"] == "Not a real change"
    assert explanation.truth_status == UNKNOWN


@pytest.mark.django_db
def test_a_licence_lapse_fails_the_run(
    auth_client, observe_project, services, licensed
):
    explanation = _explanation(observe_project)
    activities._licensed(explanations.read_series)(str(explanation.id))

    licensed.clear()
    with pytest.raises(ApplicationError) as refused:
        activities._licensed(explanations.collect_events)(str(explanation.id))
    assert refused.value.type == "CapabilityDenied"
    assert refused.value.non_retryable
    assert refused.value.details == (activities.LICENSE_CODE,)
    explanation.refresh_from_db()
    # The stage never ran.
    assert explanation.stage == explanations.SERIES
    assert "events" not in explanation.result
    assert services["events"] == []

    # What the workflow records for the refusal, which needs no licence. The
    # stage the run reached and its progress are kept.
    explanations.fail(str(explanation.id), refused.value.message, "license")
    explanation.refresh_from_db()
    assert (explanation.status, explanation.error) == (FAILED, refused.value.message)
    assert explanation.stage == explanations.SERIES
    steps = len(explanations.STAGES)
    assert explanation.progress == {"step": 1, "steps": steps, "error_code": "license"}
    with pytest.raises(explanations.Stopped):
        explanations.collect_events(str(explanation.id))

    licensed.add("insights")
    detail = auth_client.get(f"{EXPLANATIONS}{explanation.id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.content
    body = detail.json()["result"]
    assert (body["status"], body["error_code"]) == (FAILED, "license")
    assert (body["stage"], body["progress"]) == (
        explanations.SERIES,
        {"step": 1, "steps": steps},
    )
    assert body["result"] == {}


# ─── The snapshot ────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_a_completed_snapshot_never_changes(observe_project, services):
    saved_at = END + timedelta(hours=1)
    explanation = _explanation(
        observe_project,
        status=COMPLETED,
        result={"verdict": {"headline": HEADLINE}},
        snapshot_at=saved_at,
    )
    rows = WhyExplanation.no_workspace_objects.filter(id=explanation.id)
    for name, value in (
        ("result", {"verdict": {"headline": "Rewritten"}}),
        ("snapshot_at", saved_at + timedelta(days=1)),
        ("status", RUNNING),
        ("request", {}),
    ):
        explanation.refresh_from_db()
        setattr(explanation, name, value)
        with pytest.raises(FrozenSnapshot):
            explanation.save()
        with pytest.raises(FrozenSnapshot):
            explanation.save(update_fields=[name])
        with pytest.raises(FrozenSnapshot):
            rows.update(**{name: value})
    explanation.refresh_from_db()
    assert explanation.result == {"verdict": {"headline": HEADLINE}}
    assert (explanation.status, explanation.snapshot_at) == (COMPLETED, saved_at)

    # The stages and a late failure leave it as it is.
    for run in RUNS[:-1]:
        with pytest.raises(explanations.Stopped):
            run(str(explanation.id))
    explanations.save(str(explanation.id))
    explanations.fail(str(explanation.id), "Too late.")
    explanation.refresh_from_db()
    assert (explanation.status, explanation.error) == (COMPLETED, "")
    assert explanation.snapshot_at == saved_at

    # Its truth may still be recomputed, and the row soft-deleted.
    explanation.truth_status = RECOVERED
    explanation.save()
    rows.update(truth_status=STILL_TRUE, truth_checked_at=saved_at)
    explanation.refresh_from_db()
    assert explanation.truth_status == STILL_TRUE
    explanation.delete()
    assert not WhyExplanation.no_workspace_objects.filter(id=explanation.id).exists()


@pytest.mark.django_db
def test_a_running_explanation_keeps_adding_to_its_result(observe_project):
    explanation = _explanation(observe_project, status=RUNNING)
    rows = WhyExplanation.no_workspace_objects.filter(id=explanation.id)
    assert rows.update(result={"series": {"points": []}}) == 1
    explanation.refresh_from_db()
    explanation.result = {**explanation.result, "events": []}
    explanation.save()
    explanation.refresh_from_db()
    assert explanation.result == {"series": {"points": []}, "events": []}


# ─── The truth ───────────────────────────────────────────────────────────────
def test_the_truth_holds_until_the_metric_is_back_past_halfway():
    """The metric dropped from 30 to 10, so halfway is 20. It has recovered
    once the last three closed hours are above 20, from the first of them;
    the hour still open at ``now`` does not count."""
    result = {"change": _snapshot_change(before=30.0, after=10.0)}
    hours = [END + timedelta(hours=hour) for hour in range(11)]
    now = hours[-1] + timedelta(minutes=30)

    def judge(values):
        points = [
            {"t": t, "value": value, "n": 10}
            for t, value in zip(hours, values, strict=True)
        ]
        return explanations.judge(result, "hour", points, now)

    assert judge([10.0] * 11) == (STILL_TRUE, None)
    assert judge([10.0] * 5 + [28.0, 12.0, 29.0, 29.0, 29.0, 10.0]) == (
        RECOVERED,
        hours[7],
    )
    # Two closed hours back and the open one: not yet.
    assert judge([10.0] * 8 + [29.0, 29.0, 29.0]) == (STILL_TRUE, None)
    # A rise that falls back recovers the same way.
    rise = {"change": _snapshot_change(before=10.0, after=30.0)}
    points = [{"t": t, "value": 11.0, "n": 10} for t in hours]
    assert explanations.judge(rise, "hour", points, now) == (RECOVERED, hours[0])
    # With no change in the snapshot there is nothing to recover from.
    noise = {"change": {"onset": None, "segments": [], "is_noise": True}}
    assert explanations.judge(noise, "hour", points, now) == (UNKNOWN, None)


def test_a_quiet_hour_of_a_noisy_rise_is_no_recovery():
    """A cost that rose from 10 to 60 swings far from hour to hour. The truth
    follows the level it holds: three lower hours in a row that swing as the
    others do are not the end of it, and a busy hour once it is back does not
    start it again. It came back where the level did, not at the last run of
    quiet hours."""
    rise = {"change": _snapshot_change(before=10.0, after=60.0)}
    noisy = [60.0, 95.0, 20.0, 88.0, 41.0, 72.0, 18.0, 90.0, 55.0, 66.0, 30.0, 84.0]
    low = [9.0, 12.0, 8.0, 11.0, 10.0, 13.0, 7.0, 10.0, 12.0, 9.0, 11.0, 10.0]

    def judge(values):
        points = [
            {"t": END + timedelta(hours=hour), "value": value, "n": 10}
            for hour, value in enumerate(values)
        ]
        now = END + timedelta(hours=len(values))
        return explanations.judge(rise, "hour", points, now)

    assert judge([*noisy, *noisy, 31.0, 4.0, 33.0]) == (STILL_TRUE, None)
    back = END + timedelta(hours=24)
    assert judge([*noisy, *noisy, *low, *low]) == (RECOVERED, back)
    spike = [*low[:8], 80.0, *low[9:]]
    assert judge([*noisy, *noisy, *low, *spike]) == (RECOVERED, back)
    # Up again and staying there: it stands.
    assert judge([*noisy, *low, *noisy, *noisy]) == (STILL_TRUE, None)


def test_hours_with_no_rows_are_no_evidence_that_a_rise_came_back():
    """A count or a cost that rose reads 0 (or $0) in an hour with no rows:
    such hours never make the number back, so three empty hours at the end
    are not a recovery."""
    rise = {"change": _snapshot_change(before=10.0, after=30.0)}
    hours = [END + timedelta(hours=hour) for hour in range(11)]
    now = hours[-1] + timedelta(minutes=30)
    values = [30.0] * 7 + [0.0, 0.0, 0.0, 0.0]
    rows = [10] * 7 + [0, 0, 0, 0]
    points = [
        {"t": t, "value": value, "n": n}
        for t, value, n in zip(hours, values, rows, strict=True)
    ]
    assert explanations.judge(rise, "hour", points, now) == (STILL_TRUE, None)
    # The same hours with rows in them are back.
    held = [{**point, "n": 10} for point in points]
    assert explanations.judge(rise, "hour", held, now) == (RECOVERED, hours[7])


def test_a_rate_does_not_recover_in_three_days_of_one_session_each():
    """A resolution rate fell from 90% to 56%. Three later days with one
    resolved session each are three sessions, not a recovery; three days of
    forty are, and so are many days of two that hold forty together."""
    drop = {"change": _snapshot_change(before=90.0, after=56.0)}
    down = [(56.0, 40), (54.0, 40), (58.0, 40), (55.0, 40), (57.0, 40)]

    def judge(*later):
        days = [*down, *later]
        points = [
            {"t": ONSET + timedelta(days=i), "value": value, "n": n}
            for i, (value, n) in enumerate(days)
        ]
        now = ONSET + timedelta(days=len(days))
        return explanations.judge(drop, "day", points, now, fewest=5)

    back = ONSET + timedelta(days=5)
    assert judge(*[(100.0, 1)] * 3) == (STILL_TRUE, None)
    assert judge(*[(90.0, 40)] * 3) == (RECOVERED, back)
    assert judge(*[(100.0, 2), (50.0, 2), (100.0, 2), (100.0, 2)] * 5) == (
        RECOVERED,
        back,
    )
    # Many days of one, and one of forty at the level it fell to: most of the
    # sessions since are not back.
    assert judge(*[(100.0, 1)] * 6, (56.0, 40), *[(100.0, 1)] * 6)[0] == STILL_TRUE
    # A quiet day once it is back does not undo it.
    assert judge(*[(90.0, 40)] * 4, (0.0, 1)) == (RECOVERED, back)


@pytest.mark.django_db
def test_a_change_that_came_back_inside_the_window_is_saved_recovered(observe_project):
    """The error rate rose from 10 to 30 at the onset and fell back a day
    later, all inside the window: the snapshot says recovered, from the
    first hour back, not still true."""
    hours = range(96)
    points = [
        {"t": T0 + timedelta(hours=hour), "value": 30.0 if 48 <= hour < 72 else 10.0}
        for hour in hours
    ]
    explanation = _explanation(
        observe_project,
        status=RUNNING,
        stage=explanations.BEHAVIOUR,
        result=explanations.plain(
            {
                "series": {"points": points, "unit": "%"},
                "change": _snapshot_change(before=10.0, after=30.0),
            }
        ),
    )
    saved_at = END + timedelta(hours=1)
    explanations.save(str(explanation.id), now=saved_at)
    explanation.refresh_from_db()
    assert explanation.status == COMPLETED
    assert (explanation.truth_status, explanation.recovered_at) == (
        RECOVERED,
        T0 + timedelta(hours=72),
    )
    assert explanation.truth_checked_at == saved_at

    # One that still stands at the window's end is still true.
    standing = _explanation(
        observe_project,
        status=RUNNING,
        result=explanations.plain(
            {
                "series": {"points": _points(before=10.0, after=30.0)},
                "change": _snapshot_change(before=10.0, after=30.0),
            }
        ),
    )
    explanations.save(str(standing.id), now=saved_at)
    standing.refresh_from_db()
    assert (standing.truth_status, standing.recovered_at) == (STILL_TRUE, None)


@pytest.mark.django_db
def test_a_late_attempt_of_an_earlier_stage_writes_nothing(observe_project):
    """An attempt that outlived its time limit finishes after the next stage
    began: its write is refused, so the next stage's parts stay."""
    explanation = _explanation(observe_project)
    late = explanations._begin(str(explanation.id), explanations.COMPARE)
    explanations._begin(str(explanation.id), explanations.DECOMPOSE)
    WhyExplanation.no_workspace_objects.filter(id=explanation.id).update(
        result={"decompose": {"reason": explanations.NO_CHANGE}}
    )
    with pytest.raises(explanations.Stopped):
        explanations._keep(late, explanations.COMPARE, comparisons={})
    explanation.refresh_from_db()
    assert explanation.result == {"decompose": {"reason": explanations.NO_CHANGE}}


@pytest.mark.django_db
def test_a_recovery_on_record_keeps_its_time_once_older_than_the_read(
    observe_project, monkeypatch
):
    """The truth check reads at most TRUTH_WINDOW back. Once the recovery is
    older than that, every point read is back, and the recovery on record
    keeps its day instead of moving with the read."""
    recovered_at = ONSET + timedelta(days=2)
    explanation = _explanation(
        observe_project,
        status=COMPLETED,
        result={"change": _snapshot_change(before=30.0, after=10.0)},
        snapshot_at=END,
        truth_status=RECOVERED,
        truth_checked_at=END,
        recovered_at=recovered_at,
    )
    reads = []

    def build(project, metric, start, end, bucket, run=None, now=None):
        reads.append(start)
        hours = int((end - start) / timedelta(hours=1))
        points = [
            {"t": start + timedelta(hours=hour), "value": 29.0, "n": 10}
            for hour in range(hours)
        ]
        return {"points": points, "unit": "%"}

    monkeypatch.setattr(series, "build", build)
    for days in (20, 21):
        now = ONSET + timedelta(days=days)
        assert explanations.recheck(explanation, now=now) == RECOVERED
        assert reads[-1] == now - explanations.TRUTH_WINDOW
        explanation.refresh_from_db()
        assert explanation.recovered_at == recovered_at


@pytest.mark.django_db
def test_a_first_recovery_from_before_the_read_claims_no_day(
    observe_project, monkeypatch
):
    """An old window saved still true, whose metric came back more than
    TRUTH_WINDOW before its first recheck. Every point read is back, but the
    run began before the read did, so the start of the read is not taken for
    the recovery day, then or on later rechecks."""
    explanation = _explanation(
        observe_project,
        status=COMPLETED,
        result={"change": _snapshot_change(before=30.0, after=10.0)},
        snapshot_at=END,
        truth_status=STILL_TRUE,
        truth_checked_at=END,
    )
    reads = []

    def build(project, metric, start, end, bucket, run=None, now=None):
        reads.append(start)
        hours = int((end - start) / timedelta(hours=1))
        points = [
            {"t": start + timedelta(hours=hour), "value": 29.0, "n": 10}
            for hour in range(hours)
        ]
        return {"points": points, "unit": "%"}

    monkeypatch.setattr(series, "build", build)
    for days in (20, 21):
        now = ONSET + timedelta(days=days)
        assert explanations.recheck(explanation, now=now) == RECOVERED
        assert reads[-1] == now - explanations.TRUTH_WINDOW
        explanation.refresh_from_db()
        assert explanation.truth_status == RECOVERED
        assert explanation.recovered_at is None


@pytest.mark.django_db
def test_a_recheck_reads_from_the_onset_and_keeps_the_snapshot(
    observe_project, monkeypatch
):
    snapshot = {
        "change": _snapshot_change(before=30.0, after=10.0),
        "verdict": {"headline": HEADLINE},
    }
    explanation = _explanation(
        observe_project,
        status=COMPLETED,
        result=snapshot,
        snapshot_at=END,
        truth_status=STILL_TRUE,
        truth_checked_at=END,
    )
    reads = []
    level = {"value": 29.0}

    def build(project, metric, start, end, bucket, run=None, now=None):
        reads.append((metric["id"], start, end, bucket))
        points = [
            {"t": END + timedelta(hours=hour), "value": level["value"], "n": 10}
            for hour in range(4)
        ]
        return {"points": points, "unit": "%"}

    monkeypatch.setattr(series, "build", build)
    now = END + timedelta(hours=4)
    assert explanations.recheck(explanation, now=now) == RECOVERED
    # From the onset: the same points the save judged, and those since.
    assert reads == [("error_rate", ONSET, now, "hour")]
    explanation.refresh_from_db()
    assert explanation.truth_status == RECOVERED
    assert explanation.recovered_at == END
    assert explanation.truth_checked_at == now
    assert (explanation.result, explanation.snapshot_at) == (snapshot, END)

    # It dropped again: the change holds once more.
    level["value"] = 11.0
    later = now + timedelta(hours=1)
    assert explanations.recheck(explanation, now=later) == STILL_TRUE
    explanation.refresh_from_db()
    assert (explanation.truth_status, explanation.recovered_at) == (STILL_TRUE, None)
    assert explanation.truth_checked_at == later


@pytest.mark.django_db
def test_a_change_still_holds_only_by_what_was_read_since_it_was_saved(
    observe_project, monkeypatch
):
    """The card says "Still true" with the day of the last check. A project
    that went quiet as its explanation was saved has shown nothing since: the
    readings the explanation was made from are no such check."""
    explanation = _explanation(
        observe_project,
        status=COMPLETED,
        result={"change": _snapshot_change(before=30.0, after=10.0)},
        snapshot_at=END,
        truth_status=STILL_TRUE,
        truth_checked_at=END,
    )
    until = {"end": END}

    def build(project, metric, start, end, bucket, run=None, now=None):
        hours = int((until["end"] - start) / timedelta(hours=1))
        points = [
            {"t": start + timedelta(hours=hour), "value": 10.0, "n": 10}
            for hour in range(hours)
        ]
        return {"points": points, "unit": "%"}

    def checked(now):
        assert explanations.recheck(explanation, now=now) == STILL_TRUE
        explanation.refresh_from_db()
        return explanation.truth_checked_at

    monkeypatch.setattr(series, "build", build)
    week = END + timedelta(days=7)
    assert checked(week) == END
    # Two hours of new readings are too few, three show it.
    until["end"] = END + timedelta(hours=2)
    assert checked(week) == END
    held = END + timedelta(hours=3)
    until["end"] = held
    assert checked(held) == held
    # With none after those, that stays the last time it was seen.
    assert checked(week) == held


@pytest.mark.django_db
def test_a_read_too_short_to_judge_leaves_the_truth_as_it_was(
    observe_project, monkeypatch
):
    """A quiet project or eval has no point for an empty bucket. A recheck
    that reads no point, or fewer closed points than a recovery needs, is no
    evidence: a recovery on record keeps its status, its day and its check
    time instead of turning back to still true. Nor are a rate's hours of one
    row each."""
    recovered_at = ONSET + timedelta(days=2)
    explanation = _explanation(
        observe_project,
        status=COMPLETED,
        result={
            "change": _snapshot_change(before=30.0, after=10.0),
            "series": {"unit": "%"},
        },
        snapshot_at=END,
        truth_status=RECOVERED,
        truth_checked_at=END,
        recovered_at=recovered_at,
    )
    now = ONSET + timedelta(days=5)
    reads: list = []
    short: dict[str, list] = {"points": []}

    def build(project, metric, start, end, bucket, run=None, now=None):
        reads.append(start)
        return {"points": short["points"], "unit": "%"}

    monkeypatch.setattr(series, "build", build)
    # No point at all, then two closed hours still at the changed level and
    # the open one, then five closed hours of one row each.
    hours = [now - timedelta(hours=hour, minutes=30) for hour in (2, 1, 0)]
    few = [now - timedelta(hours=hour, minutes=30) for hour in range(5, 0, -1)]
    for points in (
        [],
        [{"t": t, "value": 10.0, "n": 10} for t in hours],
        [{"t": t, "value": 0.0, "n": 1} for t in few],
    ):
        short["points"] = points
        assert explanations.recheck(explanation, now=now) == RECOVERED
        explanation.refresh_from_db()
        assert explanation.truth_status == RECOVERED
        assert explanation.recovered_at == recovered_at
        assert explanation.truth_checked_at == END
    assert len(reads) == 3


@pytest.mark.django_db
def test_an_eval_deleted_after_the_question_is_not_read(
    observe_project, eval_template, monkeypatch
):
    """The eval reads filter on the eval config alone, so the workflow and
    the recheck check again that it is the project's own and not deleted.
    Once it is deleted, a stage stops before it reads and a recheck reads
    nothing and leaves the truth as it was."""
    config = CustomEvalConfig.objects.create(
        name="Helpfulness",
        project=observe_project,
        eval_template=eval_template,
        config={},
        mapping={},
        filters={},
    )
    metric = {"type": "eval_metric", "id": str(config.id), "output": "pass_fail"}
    asked = explanations.request_for(metric, "Helpfulness", T0, END, "hour")
    saved = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=asked,
        status=COMPLETED,
        result={"change": _snapshot_change(before=30.0, after=10.0)},
        snapshot_at=END,
        truth_status=STILL_TRUE,
        truth_checked_at=END,
    )
    reads: list = []
    monkeypatch.setattr(series, "build", _flat(10.0, reads))

    # While the eval is the project's own, the recheck reads it.
    now = ONSET + timedelta(days=5)
    assert explanations.recheck(saved, now=now) == STILL_TRUE
    assert reads == [observe_project.id]
    saved.refresh_from_db()
    assert saved.truth_checked_at == now

    CustomEvalConfig.objects.filter(id=config.id).update(deleted=True)
    later = now + timedelta(hours=2)
    assert explanations.recheck(saved, now=later) == STILL_TRUE
    saved.refresh_from_db()
    assert (saved.truth_status, saved.truth_checked_at) == (STILL_TRUE, now)

    asking = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=asked,
    )
    with pytest.raises(explanations.Stopped):
        explanations.read_series(str(asking.id))
    asking.refresh_from_db()
    assert (asking.status, asking.stage) == (PENDING, "queued")
    assert reads == [observe_project.id]


# ─── The API ─────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_creating_an_explanation_starts_its_run(
    auth_client, observe_project, user, licensed, started
):
    body = _body(observe_project)
    response = auth_client.post(EXPLANATIONS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    created = response.json()["result"]
    assert created["status"] == PENDING
    explanation = WhyExplanation.no_workspace_objects.get(id=created["id"])
    assert started == [str(explanation.id)]
    assert explanation.workflow_id == f"why-explanation-{explanation.id}"
    assert explanation.organization_id == observe_project.organization_id
    assert explanation.workspace_id == observe_project.workspace_id
    assert explanation.created_by_id == user.id
    assert explanation.request["metric"] == body["metric"]
    assert explanation.request["label"] == "error rate"
    assert explanation.request["window"]["bucket"] == "hour"
    assert explanation.request["scope"] == {}

    # The same question while it runs is the same explanation.
    again = auth_client.post(EXPLANATIONS, body, format="json")
    assert again.json()["result"]["id"] == created["id"]
    assert len(started) == 1

    # A run older than any workflow lives is not joined: the question starts
    # a new one.
    old = timezone.now() - explanations.ACTIVE_RUN_WINDOW - timedelta(minutes=1)
    WhyExplanation.no_workspace_objects.filter(id=created["id"]).update(created_at=old)
    later = auth_client.post(EXPLANATIONS, body, format="json")
    assert later.json()["result"]["id"] != created["id"]
    assert len(started) == 2


# ─── The sweeps ──────────────────────────────────────────────────────────────
@pytest.fixture
def workflows_state(monkeypatch):
    """What Temporal answers about each explanation's workflow."""
    state = {"answer": WF_CLOSED, "asked": []}

    def describe(workflow_id):
        state["asked"].append(workflow_id)
        if isinstance(state["answer"], Exception):
            raise state["answer"]
        return state["answer"]

    monkeypatch.setattr(client, "describe_why_explanation_sync", describe)
    return state


@pytest.mark.django_db
def test_a_run_whose_workflow_stopped_is_failed_once(observe_project, workflows_state):
    explanation = _explanation(
        observe_project,
        status=RUNNING,
        stage=explanations.COMPARE,
        progress={"step": 2, "steps": len(explanations.STAGES)},
    )
    rows = WhyExplanation.no_workspace_objects.filter(id=explanation.id)
    # Changed lately: not looked up.
    assert explanations.settle_lost_runs() == 0
    assert workflows_state["asked"] == []

    rows.update(updated_at=timezone.now() - explanations.LOST_AFTER * 2)
    for answer in (WF_PROGRESSING, RuntimeError("unreachable")):
        workflows_state["answer"] = answer
        assert explanations.settle_lost_runs() == 0
    explanation.refresh_from_db()
    assert explanation.status == RUNNING

    workflows_state["answer"] = WF_CLOSED
    assert explanations.settle_lost_runs() == 1
    explanation.refresh_from_db()
    assert (explanation.status, explanation.error) == (FAILED, explanations.LOST_ERROR)
    # Where it stopped is kept.
    assert explanation.stage == explanations.COMPARE
    assert explanation.progress == {"step": 2, "steps": len(explanations.STAGES)}
    assert explanations.settle_lost_runs() == 0
    assert workflows_state["asked"][-1] == client.workflow_id_for(explanation.id)


@pytest.mark.django_db
def test_an_unreachable_temporal_is_logged_with_its_traceback(
    observe_project, workflows_state
):
    explanation = _explanation(
        observe_project, status=RUNNING, stage=explanations.COMPARE
    )
    WhyExplanation.no_workspace_objects.filter(id=explanation.id).update(
        updated_at=timezone.now() - explanations.LOST_AFTER * 2
    )
    workflows_state["answer"] = RuntimeError("unreachable")
    with capture_logs() as logged:
        assert explanations.settle_lost_runs() == 0
    [failed] = [row for row in logged if row["event"] == "why_describe_failed"]
    assert failed["log_level"] == "error"
    assert failed["exc_info"]
    assert failed["explanation_id"] == str(explanation.id)
    explanation.refresh_from_db()
    assert explanation.status == RUNNING


@pytest.mark.django_db
def test_saved_changes_are_rechecked_only_while_licensed(
    observe_project, licensed, monkeypatch
):
    now = timezone.now()
    reads: list = []
    # Still at the level the metric changed to: the change holds.
    monkeypatch.setattr(series, "build", _flat(10.0, reads))
    stale = now - explanations.RECHECK_EVERY - timedelta(minutes=1)
    due = _explanation(
        observe_project,
        status=COMPLETED,
        result={"change": _snapshot_change()},
        snapshot_at=now - timedelta(days=2),
        truth_status=STILL_TRUE,
        truth_checked_at=stale,
    )
    # Checked lately, with no change to recover from, or saved too long ago.
    for fields in (
        {"truth_status": STILL_TRUE, "truth_checked_at": now},
        {"truth_status": UNKNOWN, "truth_checked_at": stale},
        {
            "truth_status": STILL_TRUE,
            "truth_checked_at": stale,
            "snapshot_at": now - explanations.RECHECK_FOR - timedelta(days=1),
        },
    ):
        _explanation(
            observe_project,
            status=COMPLETED,
            result={"change": _snapshot_change()},
            **{"snapshot_at": now - timedelta(days=2), **fields},
        )
    assert [row.id for row in explanations.due_rechecks()] == [due.id]

    licensed.clear()
    assert activities.recheck_due() == 0
    assert reads == []
    due.refresh_from_db()
    assert due.truth_checked_at == stale
    # The refused row gave up its turn: no sweep takes it again within the
    # hour.
    assert due.truth_tried_at is not None
    assert explanations.due_rechecks() == []

    # An hour on.
    rows = WhyExplanation.no_workspace_objects.filter(id=due.id)
    rows.update(truth_tried_at=stale)
    licensed.add("insights")
    assert activities.recheck_due() == 1
    assert reads == [observe_project.id]
    due.refresh_from_db()
    assert due.truth_status == STILL_TRUE
    assert due.truth_checked_at > stale
    assert explanations.due_rechecks() == []


def _saved(project, now, checked_at):
    """A saved change that still holds, due a recheck once ``checked_at`` is
    an hour old."""
    return _explanation(
        project,
        status=COMPLETED,
        result={"change": _snapshot_change()},
        snapshot_at=now - timedelta(days=2),
        truth_status=STILL_TRUE,
        truth_checked_at=checked_at,
    )


@pytest.mark.django_db
def test_rows_a_sweep_cannot_recheck_give_up_their_turn(
    observe_project, user, monkeypatch
):
    """An organization whose licence lapsed has more rows due than a sweep
    reads, all checked longer ago than a licensed organization's row: its
    licence is asked once, its rows cost no read and give up their turn, and
    the licensed row is rechecked in the same sweep. A refused row keeps its
    truth time and is not taken again within the hour."""
    now = timezone.now()
    stale = now - explanations.RECHECK_EVERY - timedelta(minutes=1)
    lapsed = _project_elsewhere(user, "Lapsed")
    refused = {
        str(_saved(lapsed, now, stale - timedelta(hours=hour + 1)).id)
        for hour in range(explanations.MAX_RECHECKED + 1)
    }
    licensed = _saved(observe_project, now, stale)
    asked: list[str] = []

    def require_license(explanation_id):
        asked.append(explanation_id)
        if explanation_id in refused:
            raise ApplicationError("Refused.", "license", non_retryable=True)

    reads: list = []
    monkeypatch.setattr(series, "build", _flat(10.0, reads))
    monkeypatch.setattr(activities, "require_license", require_license)
    assert activities.recheck_due() == 1
    assert reads == [observe_project.id]
    # Once per organization.
    assert len(asked) == 2 and str(licensed.id) in asked
    licensed.refresh_from_db()
    assert licensed.truth_checked_at > stale
    checked = WhyExplanation.no_workspace_objects.filter(id__in=refused)
    assert all(row.truth_checked_at < stale for row in checked)
    assert all(row.truth_tried_at is not None for row in checked)
    assert activities.recheck_due() == 0
    assert len(asked) == 2


@pytest.mark.django_db
def test_organizations_take_turns_in_the_recheck_sweep(
    observe_project, user, licensed, monkeypatch
):
    """One organization has more rows due than a sweep reads, all checked
    longer ago than another organization's one row: the other row is still
    rechecked in the first sweep, because every organization's first row
    comes before any organization's second."""
    now = timezone.now()
    stale = now - explanations.RECHECK_EVERY - timedelta(minutes=1)
    busy = [
        _saved(observe_project, now, stale - timedelta(hours=hour + 1))
        for hour in range(explanations.MAX_RECHECKED + 1)
    ]
    quiet = _saved(_project_elsewhere(user, "Quiet"), now, stale)
    reads: list = []
    monkeypatch.setattr(series, "build", _flat(10.0, reads))
    assert activities.recheck_due() == explanations.MAX_RECHECKED
    assert quiet.project_id in reads
    assert len(reads) == explanations.MAX_RECHECKED
    quiet.refresh_from_db()
    assert quiet.truth_checked_at > stale
    # The busy organization's most recently checked row was not reached: it
    # waits for the next sweep and keeps its turn.
    last = WhyExplanation.no_workspace_objects.get(id=busy[0].id)
    assert (last.truth_checked_at, last.truth_tried_at) == (
        busy[0].truth_checked_at,
        None,
    )


@pytest.mark.django_db
def test_a_run_temporal_never_takes_ends_failed(
    auth_client, observe_project, licensed, monkeypatch
):
    def start(explanation_id):
        raise RuntimeError("temporal unreachable")

    monkeypatch.setattr(client, "start_why_explanation", start)
    response = auth_client.post(EXPLANATIONS, _body(observe_project), format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response.json()["result"]["status"] == FAILED
    explanation = WhyExplanation.no_workspace_objects.get()
    assert explanation.error == why_views.START_FAILED
    assert "temporal" not in explanation.error


@pytest.mark.django_db
def test_an_explanation_needs_a_metric_and_window_it_can_read(
    auth_client, observe_project, licensed, started
):
    unknown_eval = {"type": "eval_metric", "id": str(uuid4())}
    response = auth_client.post(
        EXPLANATIONS, _body(observe_project, metric=unknown_eval), format="json"
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    body = _body(observe_project)
    backwards = {**body, "start": body["end"], "end": body["start"]}
    response = auth_client.post(EXPLANATIONS, backwards, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


def _eval_config(project, template, name="Judge"):
    return CustomEvalConfig.objects.create(
        name=name,
        project=project,
        eval_template=template,
        config={},
        mapping={},
        filters={},
    )


def _asked_at(body: dict, hours: int) -> dict:
    """``body`` with its window starting ``hours`` earlier: a different
    question over the same end."""
    start = datetime.fromisoformat(body["start"]) - timedelta(hours=hours)
    return {**body, "start": start.isoformat()}


@pytest.mark.django_db
def test_an_eval_must_be_the_projects_own_and_not_return_choices(
    auth_client, observe_project, organization, user, eval_template, licensed, started
):
    """The project is the caller's, but the eval config is looked up on that
    project too: an eval of another workspace's project or of another
    organization's project answers 404, with no row and no start. The
    project's own eval that returns choices answers 400; once it returns
    pass/fail it starts a run."""
    eval_template.config = {**eval_template.config, "output": "Pass/Fail"}
    eval_template.save()
    own = _eval_config(observe_project, eval_template)
    other_workspace = Project.objects.create(
        name="Other workspace",
        organization=organization,
        workspace=Workspace.objects.create(
            name="Other", organization=organization, created_by=user
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    for project in (other_workspace, _project_elsewhere(user)):
        config = _eval_config(project, eval_template)
        metric = {"type": "eval_metric", "id": str(config.id)}
        body = _body(observe_project, metric=metric)
        response = auth_client.post(EXPLANATIONS, body, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND, project.name
        assert response.json()["message"] == "Eval not found"
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []

    own_metric = {"type": "eval_metric", "id": str(own.id)}
    body = _body(observe_project, metric=own_metric)
    eval_template.config = {**eval_template.config, "output": "choices"}
    eval_template.save()
    refused = auth_client.post(EXPLANATIONS, body, format="json")
    assert refused.status_code == status.HTTP_400_BAD_REQUEST
    assert "returns choices" in refused.json()["message"]
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []

    eval_template.config = {**eval_template.config, "output": "Pass/Fail"}
    eval_template.save()
    created = auth_client.post(EXPLANATIONS, body, format="json")
    assert created.status_code == status.HTTP_200_OK, created.content
    explanation = WhyExplanation.no_workspace_objects.get()
    assert created.json()["result"]["id"] == str(explanation.id)
    assert started == [str(explanation.id)]
    assert explanation.request["metric"] == {**own_metric, "output": PASS_FAIL}
    assert explanation.request["label"] == "Judge"


@pytest.mark.django_db
def test_a_reversed_eval_is_saved_as_reversed(
    auth_client, observe_project, eval_template, licensed, started
):
    """A pass/fail eval whose verdict is reversed keeps that on the saved
    metric, so the page reads no better side into its pass rate. One that
    is not reversed saves no such key (the test above)."""
    eval_template.config = {
        **eval_template.config,
        "output": "Pass/Fail",
        "reverse_output": True,
    }
    eval_template.save()
    own = _eval_config(observe_project, eval_template)
    metric = {"type": "eval_metric", "id": str(own.id)}
    body = _body(observe_project, metric=metric)
    created = auth_client.post(EXPLANATIONS, body, format="json")
    assert created.status_code == status.HTTP_200_OK, created.content
    explanation = WhyExplanation.no_workspace_objects.get()
    assert explanation.request["metric"] == {
        **metric,
        "output": PASS_FAIL,
        "reverse_output": True,
    }


@pytest.mark.django_db
def test_the_thirty_first_start_in_an_hour_is_refused(
    auth_client, observe_project, licensed, started
):
    """An organization can start 30 explanations an hour. The 31st, a new
    question, answers 429 before any row is made or any run started."""
    assert why_views.EXPLANATIONS_PER_HOUR == 30
    body = _body(observe_project)
    for hours in range(30):
        question = _asked_at(body, hours)
        response = auth_client.post(EXPLANATIONS, question, format="json")
        assert response.status_code == status.HTTP_200_OK, (hours, response.content)
    assert WhyExplanation.no_workspace_objects.count() == 30
    assert len(started) == 30

    refused = auth_client.post(EXPLANATIONS, _asked_at(body, 30), format="json")
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"
    assert WhyExplanation.no_workspace_objects.count() == 30
    assert len(started) == 30


@pytest.mark.django_db
def test_joining_an_open_run_does_not_count_toward_the_limit(
    auth_client, observe_project, licensed, started
):
    """The same question as an open run returns that run before any of the
    hour's starts is spent: joins make no row, start nothing and use none of
    the 30, and the open question is still answered once the limit is
    reached."""
    body = _body(observe_project)
    first = auth_client.post(EXPLANATIONS, body, format="json")
    assert first.status_code == status.HTTP_200_OK, first.content
    first_id = first.json()["result"]["id"]
    for _ in range(3):
        again = auth_client.post(EXPLANATIONS, body, format="json")
        assert again.status_code == status.HTTP_200_OK, again.content
        assert again.json()["result"]["id"] == first_id
    assert WhyExplanation.no_workspace_objects.count() == 1
    assert started == [first_id]

    # The joins took none of the hour's starts: 29 new questions still start.
    for hours in range(1, 30):
        question = _asked_at(body, hours)
        response = auth_client.post(EXPLANATIONS, question, format="json")
        assert response.status_code == status.HTTP_200_OK, (hours, response.content)
    assert len(started) == 30
    refused = auth_client.post(EXPLANATIONS, _asked_at(body, 30), format="json")
    assert refused.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert refused.json()["code"] == "rate_limited"

    # At the limit, the open question is still joined.
    joined = auth_client.post(EXPLANATIONS, body, format="json")
    assert joined.status_code == status.HTTP_200_OK, joined.content
    assert joined.json()["result"]["id"] == first_id
    assert WhyExplanation.no_workspace_objects.count() == 30
    assert len(started) == 30


@pytest.mark.django_db
def test_the_list_and_detail_show_the_snapshot_only_once_saved(
    auth_client, observe_project, licensed
):
    running = _explanation(observe_project, status=RUNNING, stage="compare")
    running.result = {"verdict": {"headline": "Not saved yet"}}
    running.save(update_fields=["result"])
    saved = _explanation(
        observe_project,
        status=COMPLETED,
        result={"verdict": {"headline": HEADLINE}},
        snapshot_at=END,
        truth_status=STILL_TRUE,
    )
    listed = auth_client.get(EXPLANATIONS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    rows = listed.json()["result"]["explanations"]
    assert [row["id"] for row in rows] == [str(saved.id), str(running.id)]
    assert rows[0]["headline"] == HEADLINE
    assert rows[0]["truth_status"] == STILL_TRUE
    assert rows[1]["headline"] is None
    assert "result" not in rows[0]

    detail = auth_client.get(f"{EXPLANATIONS}{running.id}/").json()["result"]
    assert (detail["status"], detail["stage"], detail["result"]) == (
        RUNNING,
        "compare",
        {},
    )
    detail = auth_client.get(f"{EXPLANATIONS}{saved.id}/").json()["result"]
    assert detail["result"]["verdict"]["headline"] == HEADLINE
    assert detail["request"]["label"] == "error rate"


@pytest.mark.django_db
def test_the_detail_marks_which_changes_the_run_splits_traces_by(
    auth_client, observe_project, licensed
):
    """Only a change that ramped up on spans is split by: a label removed
    from a version and a speech model are marked so the page offers no
    same-days check for them. The stored snapshot is not written to."""
    version = str(uuid4())
    ramp = [{"t": T0.isoformat(), "share": 0.5}]
    found = [
        {"id": f"prompt:{version}", "kind": "prompt", "ref": version, "ramp": ramp},
        {"id": "prompt:label-7", "kind": "prompt", "ref": version, "ramp": None},
        {
            "id": "model:nova-3",
            "kind": "model",
            "ref": "deepgram/nova-3",
            "ramp": ramp,
            "diff": {"part": "stt"},
        },
    ]
    saved = _explanation(
        observe_project,
        status=COMPLETED,
        result={"verdict": {"headline": HEADLINE}, "events": found},
        snapshot_at=END,
        truth_status=STILL_TRUE,
    )
    response = auth_client.get(f"{EXPLANATIONS}{saved.id}/")
    assert response.status_code == status.HTTP_200_OK, response.content
    served = response.json()["result"]["result"]["events"]
    assert [event["splits_traces"] for event in served] == [True, False, False]
    saved.refresh_from_db()
    assert all("splits_traces" not in event for event in saved.result["events"])


@pytest.mark.django_db
def test_a_snapshot_saved_as_normal_with_nothing_measured_reads_as_no_data(
    auth_client, observe_project, licensed
):
    """A run saved before a window with nothing measured was told apart said
    normal ups and downs; the list and the page read it as a run answers it
    now. A number counted as zero when nothing arrives, or one with points,
    keeps its verdict, and nothing is written back."""
    legacy = {
        "family": "noise",
        "confidence": "likely",
        "confidence_capped_by": ["kb"],
        "odds": {"p": 0.5, "lo": -4.0, "hi": 5.0},
        "series": {"unit": "%", "points": []},
        "verdict": {
            "kind": "noise",
            "headline": "Not a real change",
            "sentence": "Inside its normal range, -4 to 5.",
        },
        "checks": [{"id": "band", "state": "pass", "text": "Inside its range."}],
    }
    measured_points = [{"t": T0.isoformat(), "value": 1.0, "n": 10}]
    empty = _explanation(
        observe_project,
        status=COMPLETED,
        result=legacy,
        snapshot_at=END,
        truth_status=STILL_TRUE,
    )
    measured = _explanation(
        observe_project,
        status=COMPLETED,
        result={**legacy, "series": {"unit": "%", "points": measured_points}},
        snapshot_at=END,
        truth_status=STILL_TRUE,
    )
    # A completed snapshot is final, so its request is set as it is made.
    counted = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=explanations.request_for(
            {"type": "system_metric", "id": "span_count"},
            "span count",
            T0,
            END,
            "hour",
        ),
        status=COMPLETED,
        result={**legacy, "series": {"unit": "spans", "points": []}},
        snapshot_at=END,
        truth_status=STILL_TRUE,
    )

    listed = auth_client.get(EXPLANATIONS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    rows = {row["id"]: row for row in listed.json()["result"]["explanations"]}
    row = rows[str(empty.id)]
    assert row["headline"] == explanations.NO_DATA_HEADLINE
    assert row["family"] is None and row["confidence"] is None
    for kept in (measured, counted):
        assert rows[str(kept.id)]["headline"] == "Not a real change"
        assert rows[str(kept.id)]["family"] == "noise"

    read = auth_client.get(f"{EXPLANATIONS}{empty.id}/").json()["result"]
    assert read["family"] is None
    result = read["result"]
    assert result["verdict"]["headline"] == explanations.NO_DATA_HEADLINE
    assert result["verdict"]["kind"] == "noise"
    assert "Nothing was measured" in result["verdict"]["sentence"]
    assert result["family"] is None and result["odds"] is None
    assert result["confidence"] is None and result["confidence_capped_by"] == []
    assert result["checks"][0]["state"] == explain.NOT_APPLICABLE
    kept = auth_client.get(f"{EXPLANATIONS}{measured.id}/").json()["result"]
    assert kept["result"]["verdict"]["headline"] == "Not a real change"

    empty.refresh_from_db()
    assert empty.result == legacy


@pytest.mark.django_db
def test_the_list_and_detail_say_when_an_explanation_was_saved(
    auth_client, observe_project, licensed
):
    saved_at = END + timedelta(hours=1)
    kept = _explanation(
        observe_project, status=COMPLETED, snapshot_at=END, saved_at=saved_at
    )
    other = _explanation(observe_project, status=COMPLETED, snapshot_at=END)
    listed = auth_client.get(EXPLANATIONS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    rows = {row["id"]: row for row in listed.json()["result"]["explanations"]}
    assert set(rows) == {str(kept.id), str(other.id)}
    assert all("saved_at" in row for row in rows.values())
    assert datetime.fromisoformat(rows[str(kept.id)]["saved_at"]) == saved_at
    assert rows[str(other.id)]["saved_at"] is None
    detail = auth_client.get(f"{EXPLANATIONS}{kept.id}/").json()["result"]
    assert detail["saved_at"] == rows[str(kept.id)]["saved_at"]
    detail = auth_client.get(f"{EXPLANATIONS}{other.id}/").json()["result"]
    assert detail["saved_at"] is None


@pytest.mark.django_db
def test_the_list_and_detail_say_when_the_topic_is_no_longer_there(
    auth_client, observe_project, licensed
):
    """An erased or removed topic has no page to open, nor has one a change
    of the snapshot names; a hidden one still has its own."""
    from tracer.models.topics import Topic, TopicStatus
    from tracer.tests._topics import topic

    erased = topic(observe_project, "Erased")
    removed = topic(observe_project, "Removed")
    removed.status, removed.origin_ref = TopicStatus.HIDDEN, {"removed": True}
    removed.save()
    hidden = topic(observe_project, "Hidden")
    hidden.status = TopicStatus.HIDDEN
    hidden.save()

    def explained(one):
        metric = {
            "type": "topic_measure",
            "id": "resolution_rate",
            "topic_id": str(one.pk),
            "lens": one.lens,
            "name": one.name,
        }
        named = [
            {
                "id": f"traffic:{t.pk}",
                "kind": "traffic",
                "diff": {"topic_id": str(t.pk)},
            }
            for t in (erased, hidden)
        ]
        row = _explanation(
            observe_project,
            status=COMPLETED,
            result={"verdict": {"headline": HEADLINE}, "events": named},
            snapshot_at=END,
        )
        asked = explanations.request_for(metric, one.name, T0, END, "day")
        WhyExplanation._base_manager.filter(pk=row.pk).update(request=asked)
        return row

    rows = {one.name: explained(one) for one in (erased, removed, hidden)}
    other = _explanation(observe_project, status=COMPLETED, snapshot_at=END)
    Topic._base_manager.filter(pk=erased.pk).delete()

    listed = auth_client.get(EXPLANATIONS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    said = {
        row["id"]: row["topic_gone"] for row in listed.json()["result"]["explanations"]
    }
    assert said == {
        str(rows["Erased"].id): True,
        str(rows["Removed"].id): True,
        str(rows["Hidden"].id): False,
        str(other.id): False,
    }
    detail = auth_client.get(f"{EXPLANATIONS}{rows['Erased'].id}/").json()["result"]
    assert detail["topic_gone"] is True
    detail = auth_client.get(f"{EXPLANATIONS}{rows['Hidden'].id}/").json()["result"]
    assert detail["topic_gone"] is False
    named = [event["diff"]["topic_id"] for event in detail["result"]["events"]]
    assert named == [None, str(hidden.pk)]


@pytest.mark.django_db
def test_explanations_keep_to_the_callers_projects(
    auth_client, observe_project, organization, user, licensed
):
    elsewhere_org = Organization.objects.create(name="Elsewhere")
    for org in (organization, elsewhere_org):
        hidden = Project.objects.create(
            name="Elsewhere",
            organization=org,
            workspace=Workspace.objects.create(
                name="Other", organization=org, created_by=user
            ),
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        theirs = _explanation(hidden, status=COMPLETED, snapshot_at=END)
        detail = auth_client.get(f"{EXPLANATIONS}{theirs.id}/")
        assert detail.status_code == status.HTTP_404_NOT_FOUND
        listed = auth_client.get(EXPLANATIONS, {"project_id": str(hidden.id)})
        assert listed.status_code == status.HTTP_404_NOT_FOUND
        response = auth_client.post(EXPLANATIONS, _body(hidden), format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND
    assert auth_client.get(f"{EXPLANATIONS}{uuid4()}/").status_code == 404
    mine = _explanation(observe_project)
    assert auth_client.get(f"{EXPLANATIONS}{mine.id}/").status_code == 200


@pytest.mark.django_db
def test_explanations_are_refused_without_insights(
    auth_client, observe_project, licensed, started
):
    licensed.clear()
    mine = _explanation(observe_project)
    for response in (
        auth_client.get(EXPLANATIONS, {"project_id": str(observe_project.id)}),
        auth_client.get(f"{EXPLANATIONS}{mine.id}/"),
        auth_client.post(EXPLANATIONS, _body(observe_project), format="json"),
    ):
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED
        assert response.json()["error"]["detail"]["feature"] == "insights"
    assert started == []


@pytest.mark.django_db
def test_viewers_read_explanations_but_cannot_start_one(
    organization, workspace, observe_project, licensed, started
):
    """Real sign-ins, so the authentication class's workspace write check
    runs as it does in the app."""
    viewer = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER_VIEW_ONLY,
        org_level=Level.VIEWER,
        ws_role=OrganizationRoles.WORKSPACE_VIEWER,
        ws_level=Level.WORKSPACE_VIEWER,
    )
    saved = _explanation(observe_project, status=COMPLETED, snapshot_at=END)
    listed = viewer.get(EXPLANATIONS, {"project_id": str(observe_project.id)})
    assert listed.status_code == status.HTTP_200_OK, listed.content
    ids = [row["id"] for row in listed.json()["result"]["explanations"]]
    assert ids == [str(saved.id)]
    detail = viewer.get(f"{EXPLANATIONS}{saved.id}/")
    assert detail.status_code == status.HTTP_200_OK, detail.content

    refused = viewer.post(EXPLANATIONS, _body(observe_project), format="json")
    assert refused.status_code == status.HTTP_403_FORBIDDEN
    assert REFUSED in str(refused.data)
    assert WhyExplanation.no_workspace_objects.count() == 1
    assert started == []

    member = _signed_in(
        organization,
        workspace,
        org_role=OrganizationRoles.MEMBER,
        org_level=Level.MEMBER,
        ws_role=OrganizationRoles.WORKSPACE_MEMBER,
        ws_level=Level.WORKSPACE_MEMBER,
    )
    created = member.post(EXPLANATIONS, _body(observe_project), format="json")
    assert created.status_code == status.HTTP_200_OK, created.content
    assert len(started) == 1


# ─── Inside scope filters ────────────────────────────────────────────────────
SPANISH = {"key": "attr:language", "op": "eq", "value": "Spanish"}
CHECKOUT = {"key": "service_name", "op": "eq", "value": "checkout"}


def _not_loaded():
    raise AssertionError("a scoped question reads no whole-project split")


@pytest.mark.django_db
def test_a_scoped_question_reads_its_series_inside_the_filters_and_nothing_else(
    observe_project, services, monkeypatch
):
    """The series and its recheck read inside the filters. The compare,
    decompose and behaviour reads would be whole-project numbers, so they
    are not loaded and each says why, and the verdict rests on timing."""
    filters_read: list = []

    def build(project, metric, start, end, bucket, run=None, now=None, filters=None):
        filters_read.append(filters)
        return {"points": _points(), "unit": "%"}

    monkeypatch.setattr(series, "build", build)
    for loader in ("_compare", "_decompose", "_behaviour"):
        monkeypatch.setattr(explanations, loader, _not_loaded)
    explanation = _explanation(observe_project)
    explanation.request = explanations.request_for(
        {"type": "system_metric", "id": "error_rate"},
        "error rate",
        T0,
        END,
        "hour",
        filters=[SPANISH],
    )
    explanation.save(update_fields=["request"])
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()
    assert explanation.status == COMPLETED
    assert filters_read == [[SPANISH]]
    result = explanation.result
    assert result["comparisons"] == {}
    assert result["compare_reason"] == explanations.SCOPE_NOT_SUPPORTED
    assert result["decompose"]["split"] is None
    assert result["decompose"]["reason"] == explanations.SCOPE_NOT_SUPPORTED
    assert result["behaviour"]["summary"] is None
    assert result["behaviour"]["reason"] == explanations.SCOPE_NOT_SUPPORTED
    assert services["compare"] == services["decompose"] == []
    assert services["behaviour"] == []
    assert result["confidence"] == "timing_only"

    # The truth check reads once more, inside the same filters.
    filters_read.clear()
    explanations.recheck(explanation, now=END + timedelta(hours=6))
    assert filters_read == [[SPANISH]]


# A model change half an hour after the prompt version, on another lane.
SAME_HOUR_MODEL = lanes.event(
    "model",
    "openai/gpt-5",
    ONSET - timedelta(hours=1, minutes=30),
    "openai/gpt-5",
    "from span model and provider",
    "openai/gpt-5",
    ramp=[{"t": ONSET - timedelta(hours=1, minutes=30), "share": 0.5}],
)


def _scoped(project, metric_id="error_rate", filters=(SPANISH,), compare=None):
    explanation = _explanation(project)
    start, end = T0, END
    if compare is not None:
        start, end = compare["before"]["start"], compare["after"]["end"]
    explanation.request = explanations.request_for(
        {"type": "system_metric", "id": metric_id},
        explanations.metric_label({"type": "system_metric", "id": metric_id}),
        start,
        end,
        "hour",
        compare,
        filters=list(filters),
    )
    explanation.save(update_fields=["request"])
    return explanation


@pytest.mark.django_db
def test_changes_that_landed_together_inside_a_scope_fit_by_timing_only(
    observe_project, services, monkeypatch
):
    """Inside a scope no same-days comparison is read, so two changes on
    different lanes in the same hour are timing context: neither is given a
    part of the change, nor said to have run in the same sessions."""

    def collect(project, start, end, kinds=None, run=None):
        claimed = {"prompt": "from Prompts", "model": "from span model and provider"}
        return {
            "sources": lanes.source_states(claimed),
            "events": [PROMPT_EVENT, SAME_HOUR_MODEL],
        }

    def build(project, metric, start, end, bucket, run=None, now=None, filters=None):
        return {"points": _points(), "unit": "%"}

    monkeypatch.setattr(events, "collect", collect)
    monkeypatch.setattr(series, "build", build)
    for loader in ("_compare", "_decompose", "_behaviour"):
        monkeypatch.setattr(explanations, loader, _not_loaded)
    explanation = _scoped(observe_project)
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()
    result = explanation.result
    assert explanation.status == COMPLETED
    assert result["confidence"] == explain.TIMING_ONLY
    assert result["family"] is None and result["cause_event_id"] is None
    steps = [step for step in result["waterfall"] if step["kind"] != "anchor"]
    # The whole change is left unexplained: no joint step, no measured part.
    assert [step["kind"] for step in steps] == ["rest"]
    delta = result["change"]["onset"]["delta"]
    assert steps[0]["d"] == pytest.approx(delta)
    assert explain.PARTLY not in {row["state"] for row in result["sources"]}
    said = [result["verdict"]["sentence"], *(c["text"] for c in result["checks"])]
    assert not any("sessions" in text for text in said), said


# Kept before any test swaps it, so a test can read through the real builder.
_real_series_build = series.build


def _cluster_answers(monkeypatch, rows=()):
    """The cluster read answers ``rows`` to every series read, through the
    real series builder."""
    monkeypatch.setattr(series, "build", _real_series_build)
    monkeypatch.setattr(events, "connected_rows", lambda sql, params: list(rows))


NO_MATCH = "No matching spans in this window"
NOT_REAL = "Not a real change"
FLAT_ROWS = [
    {"t": T0 + timedelta(hours=hour), "value": 5.0, "units": 10} for hour in range(96)
]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "metric_id,filters,rows,headline",
    [
        # A scoped rate with no span measured has nothing to read.
        ("error_rate", (SPANISH,), (), NO_MATCH),
        ("latency_p95", (CHECKOUT,), (), NO_MATCH),
        # A measured flat series inside the scope held steady.
        ("error_rate", (SPANISH,), FLAT_ROWS, NOT_REAL),
        # A count is zero when no span arrives: zero is a value.
        ("span_count", (SPANISH,), (), NOT_REAL),
        ("span_count", (), (), NOT_REAL),
        # The whole project with nothing measured has no number either: it
        # is not normal ups and downs.
        ("error_rate", (), (), explanations.NO_DATA_HEADLINE),
        ("error_rate", (), FLAT_ROWS, NOT_REAL),
    ],
)
def test_a_scoped_rate_with_no_matching_spans_says_so(
    observe_project, services, monkeypatch, metric_id, filters, rows, headline
):
    _cluster_answers(monkeypatch, rows)
    explanation = _scoped(observe_project, metric_id, filters)
    explanations.read_series(str(explanation.id), now=END + timedelta(hours=1))
    for run in RUNS[1:]:
        run(str(explanation.id))
    explanation.refresh_from_db()
    result = explanation.result
    assert explanation.status == COMPLETED
    assert result["verdict"]["headline"] == headline
    if headline in (NO_MATCH, explanations.NO_DATA_HEADLINE):
        assert result["family"] is None and result["confidence"] is None
        assert result["checks"][0]["state"] == explain.NOT_APPLICABLE
    if headline == explanations.NO_DATA_HEADLINE:
        assert "Nothing was measured" in result["verdict"]["sentence"]
        assert result["odds"] is None


@pytest.mark.django_db
def test_a_scoped_question_around_a_release_reads_inside_the_filters(
    observe_project, services, monkeypatch
):
    """Both sides of the release are read inside the filters: the saved
    points are the selected service's, not the whole project's."""
    reads: list = []

    def connected_rows(sql, params):
        reads.append(params)
        selected = params.get("scope_service_0") == "checkout"
        return [
            {
                "t": T0 + timedelta(hours=hour),
                "value": (10.0 if hour < 48 else 30.0) if selected else 50.0,
                "units": 10,
            }
            for hour in range(96)
        ]

    monkeypatch.setattr(series, "build", _real_series_build)
    monkeypatch.setattr(events, "connected_rows", connected_rows)
    marker = SimpleNamespace(id=uuid4(), name="Release 12", at=ONSET)
    compare = explanations.before_marker(marker, timedelta(hours=48), END)
    explanation = _scoped(observe_project, filters=(CHECKOUT,), compare=compare)
    explanations.read_series(str(explanation.id), now=END + timedelta(hours=2))
    explanation.refresh_from_db()
    assert len(reads) == 1 and reads[0]["scope_service_0"] == "checkout"
    points = explanation.result["series"]["points"]
    before = {p["value"] for p in points if explanations._at(p["t"]) < ONSET}
    after = {p["value"] for p in points if explanations._at(p["t"]) >= ONSET}
    assert before == {10.0} and after == {30.0}
    sides = explanation.result["change"]["sides"]
    assert sides["before"]["n"] == 48 and sides["after"]["n"] == 48


@pytest.mark.django_db
def test_an_unscoped_question_reads_as_before(observe_project, services, monkeypatch):
    calls: list = []

    def build(project, metric, start, end, bucket, run=None, now=None, **extra):
        calls.append(extra)
        return {"points": _points(), "unit": "%"}

    monkeypatch.setattr(series, "build", build)
    explanation = _explanation(observe_project)
    assert explanation.request["scope"] == {}
    assert explanations.scope_filters(explanation.request) == []
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()
    # No filters argument at all, and every split read ran.
    assert calls == [{}]
    assert explanation.result["compare_reason"] is None
    assert len(services["compare"]) == 1 and len(services["decompose"]) == 1


@pytest.mark.django_db
def test_creating_a_scoped_explanation_keeps_its_filters(
    auth_client, observe_project, licensed, started
):
    body = _body(observe_project, scope={"filters": [SPANISH, CHECKOUT]})
    response = auth_client.post(EXPLANATIONS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    created = response.json()["result"]["id"]
    explanation = WhyExplanation.no_workspace_objects.get(id=created)
    # Kept in key order, so the same filters ask the same question.
    assert explanation.request["scope"] == {"filters": [SPANISH, CHECKOUT]}

    swapped = {**body, "scope": {"filters": [CHECKOUT, SPANISH]}}
    again = auth_client.post(EXPLANATIONS, swapped, format="json")
    assert again.json()["result"]["id"] == created
    # The whole project is another question.
    whole = auth_client.post(EXPLANATIONS, _body(observe_project), format="json")
    assert whole.json()["result"]["id"] != created
    assert len(started) == 2
    detail = auth_client.get(f"{EXPLANATIONS}{created}/").json()["result"]
    assert detail["request"]["scope"]["filters"] == [SPANISH, CHECKOUT]


@pytest.mark.django_db
@pytest.mark.parametrize(
    "scope",
    [
        {"filters": [{**SPANISH, "key": "language"}]},
        {"filters": [{**SPANISH, "key": "service_name OR 1=1"}]},
        {"filters": [{**SPANISH, "key": "attr:"}]},
        {"filters": [{**SPANISH, "key": "attr:" + "x" * 4097}]},
        {"filters": [{**SPANISH, "op": "contains"}]},
        {"filters": [{**SPANISH, "value": ""}]},
        {"filters": [SPANISH, {**SPANISH, "value": "English"}]},
        {"filters": [{**SPANISH, "key": f"attr:k{i}"} for i in range(4)]},
        # The value is text, as sent: a number or a null is not.
        {"filters": [{**SPANISH, "value": 3}]},
        {"filters": [{**SPANISH, "value": None}]},
        # Members the scope does not support are refused, not dropped.
        {"filter": [SPANISH]},
        {"filters": [SPANISH], "match": "any"},
        {"filters": [{**SPANISH, "negate": True}]},
    ],
)
def test_scope_filters_are_checked_before_anything_is_made(
    auth_client, observe_project, licensed, started, scope
):
    response = auth_client.post(
        EXPLANATIONS, _body(observe_project, scope=scope), format="json"
    )
    assert response.status_code == status.HTTP_400_BAD_REQUEST, scope
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


@pytest.mark.django_db
def test_an_empty_scope_asks_about_the_whole_project(
    auth_client, observe_project, licensed, started
):
    body = _body(observe_project)
    whole = auth_client.post(EXPLANATIONS, body, format="json")
    assert whole.status_code == status.HTTP_200_OK, whole.content
    created = whole.json()["result"]["id"]
    for scope in ({}, {"filters": []}):
        again = auth_client.post(EXPLANATIONS, {**body, "scope": scope}, format="json")
        assert again.status_code == status.HTTP_200_OK, (scope, again.content)
        assert again.json()["result"]["id"] == created
    assert len(started) == 1


@pytest.mark.django_db
def test_scope_filters_work_with_system_metrics_only(
    auth_client, observe_project, eval_template, licensed, started
):
    eval_template.config = {**eval_template.config, "output": "Pass/Fail"}
    eval_template.save()
    config = _eval_config(observe_project, eval_template)
    metric = {"type": "eval_metric", "id": str(config.id)}
    body = _body(observe_project, metric=metric, scope={"filters": [SPANISH]})
    response = auth_client.post(EXPLANATIONS, body, format="json")
    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


@pytest.mark.django_db
def test_a_scoped_question_is_refused_while_the_explainer_is_off(
    auth_client, observe_project, licensed, started, monkeypatch
):
    monkeypatch.setattr(gate, "why_enabled", lambda request: False)
    body = _body(observe_project, scope={"filters": [SPANISH]})
    response = auth_client.post(EXPLANATIONS, body, format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


@pytest.mark.django_db
def test_save_bumps_why_lookup_generation_only_when_completing_run(
    observe_project, monkeypatch, django_capture_on_commit_callbacks
):
    from tracer.services.why import lookup

    bumped = []
    monkeypatch.setattr(lookup, "saved_changed", lambda pid: bumped.append(pid))

    now = timezone.now()
    start = now - timedelta(days=7)
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        status=RUNNING,
        stage=explanations.SAVE,
        request={
            "metric": {"type": "system_metric", "id": "latency_p95"},
            "window": {
                "start": start.isoformat(),
                "end": now.isoformat(),
                "bucket": "day",
            },
            "scope": {},
        },
        result={"verdict": {"kind": explain.NOISE}, "series": {"points": []}},
    )

    with django_capture_on_commit_callbacks(execute=True):
        explanations.save(str(explanation.id))
    assert bumped == [observe_project.id]

    bumped.clear()
    with django_capture_on_commit_callbacks(execute=True):
        explanations.save(str(explanation.id))
    assert bumped == []
