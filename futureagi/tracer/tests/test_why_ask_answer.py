"""Explaining a change in an Ask answer's share: the hourly share of one
answer among a run's answered rows, read from Postgres and kept to the run's
own window and the caller's project; the series and explanation APIs accept
the metric, refuse another project's run, a user question and a malformed
metric, and read it only while the explainer is on; an explanation of it
is decided by timing alone, since the compare and decompose reads cannot
split it; and the share has recovered only on enough answered rows.

Only the events read (ClickHouse) is stubbed: the series is read from rows
written here.
"""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import numpy as np
import pytest
from django.utils import timezone
from rest_framework import status
from temporalio.exceptions import ApplicationError

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from tfc.temporal.why import activities, client
from tracer.models.eval_task import EvalTask, EvalTaskStatus, RunType
from tracer.models.instant_eval import InstantEvalAnswer, InstantEvalRow, InstantEvalRun
from tracer.models.project import Project
from tracer.models.why import COMPLETED, RECOVERED, STILL_TRUE, WhyExplanation
from tracer.services.why import change_points, events, explanations, gate, lanes, series
from tracer.tests.test_instant_eval_scale import _question
from tracer.tests.test_why_explanations import _flat, _snapshot_change

SERIES = "/tracer/why/series/"
EXPLANATIONS = "/tracer/why/explanations/"
T0 = datetime(2026, 11, 2, tzinfo=UTC)
HOURS = 96
ONSET = T0 + timedelta(hours=48)
END = T0 + timedelta(hours=HOURS)
PER_HOUR = 20
RUNS = [
    explanations.read_series,
    explanations.collect_events,
    explanations.compare_candidates,
    explanations.split_change,
    explanations.decide,
    explanations.summarise_behaviour,
    explanations.save,
]


@pytest.fixture(autouse=True)
def explainer_on(monkeypatch):
    """The explainer's server-side switch is on unless a test turns it off;
    test_why_markers.py covers the switch itself."""
    switch = {"on": True}
    monkeypatch.setattr(gate, "why_enabled", lambda request: switch["on"])
    return switch


@pytest.fixture
def licensed(monkeypatch):
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision

    # An Ask answer's share needs Instant eval as well as Insights.
    allowed = {"insights", "instant_eval"}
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
def started(monkeypatch):
    """Workflow starts, without Temporal."""
    calls: list[str] = []

    def start(explanation_id):
        calls.append(explanation_id)
        return client.workflow_id_for(explanation_id)

    monkeypatch.setattr(client, "start_why_explanation", start)
    return calls


def _no_count(hour: int) -> int:
    """How many of an hour's answered rows say "No": about 10% before the
    onset and about 60% after it."""
    return (2 if hour < 48 else 12) + hour % 2


def _ask_run(project, config, *, unit="traces", hours=HOURS, start=T0, per_hour=None):
    """A finished Ask run over ``hours`` hours from ``start``: each hour has
    ``per_hour(hour)``, ``(answered rows, how many say "No")``, by default
    PER_HOUR and ``_no_count``, and one row Jev could not answer."""
    per_hour = per_hour or (lambda hour: (PER_HOUR, _no_count(hour)))
    shape = {hour: per_hour(hour) for hour in range(hours)}
    task = EvalTask.objects.create(
        project=project,
        name="Instant eval · why",
        filters={},
        sampling_rate=100,
        run_type=RunType.HISTORICAL,
        row_type="traces",
        status=EvalTaskStatus.COMPLETED,
    )
    task.evals.set([config])
    InstantEvalRun.objects.create(
        eval_task=task,
        project=project,
        organization=project.organization,
        unit=unit,
        row_type="traces",
        date_from=start,
        date_to=start + timedelta(hours=hours),
        answers_synced=True,
    )
    slots = [(hour, n) for hour in range(hours) for n in range(shape[hour][0] + 1)]
    rows = InstantEvalRow.objects.bulk_create(
        [
            InstantEvalRow(
                task_id=task.id,
                row_id=f"row-{hour}-{n}",
                unit="traces",
                sample_rank=rank,
                time=start + timedelta(hours=hour, seconds=n),
            )
            for rank, (hour, n) in enumerate(slots)
        ]
    )

    def label(row):
        hour, n = (int(part) for part in row.row_id.split("-")[1:])
        answered, no = shape[hour]
        if n == answered:
            return "__error__"
        return "No" if n < no else "Yes"

    InstantEvalAnswer.objects.bulk_create(
        [
            InstantEvalAnswer(
                task_id=task.id,
                row_id=row.id,
                config_id=config.id,
                label=label(row),
                confidence=0.9,
                time=row.time,
            )
            for row in rows
        ]
    )
    return task


def _metric(task, config, label="No"):
    return {
        "type": "ask_answer",
        "task_id": str(task.id),
        "config_id": str(config.id),
        "label": label,
    }


def _body(project, metric, start=T0, end=END):
    return {
        "project_id": str(project.id),
        "metric": metric,
        "start": start.isoformat(),
        "end": end.isoformat(),
    }


def _project_elsewhere(user):
    org = Organization.objects.create(name="Elsewhere")
    return Project.objects.create(
        name="Elsewhere",
        organization=org,
        workspace=Workspace.objects.create(
            name="Elsewhere", organization=org, created_by=user
        ),
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )


# ─── The series ──────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_the_share_is_read_per_hour_from_the_runs_answered_rows(
    observe_project, eval_template
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config)
    # Another question of the same run: its answers are not this share's.
    other = _question(observe_project, eval_template, "Was the user polite?")
    task.evals.add(other)
    InstantEvalAnswer.objects.bulk_create(
        [
            InstantEvalAnswer(
                task_id=task.id, row_id=row.id, config_id=other.id, label="No"
            )
            for row in InstantEvalRow.objects.filter(task_id=task.id)
        ]
    )

    found = series.build(observe_project, _metric(task, config), T0, END, "hour")
    assert found["unit"] == "%"
    points = found["points"]
    assert [point["t"] for point in points] == [
        T0 + timedelta(hours=hour) for hour in range(HOURS)
    ]
    # The row Jev could not answer counts in neither side of the share.
    assert all(point["n"] == PER_HOUR for point in points)
    assert points[0]["value"] == pytest.approx(100 * 2 / PER_HOUR)
    assert points[1]["value"] == pytest.approx(100 * 3 / PER_HOUR)
    assert points[48]["value"] == pytest.approx(100 * 12 / PER_HOUR)

    yes = series.build(observe_project, _metric(task, config, "Yes"), T0, END, "hour")
    assert yes["points"][0]["value"] == pytest.approx(100 * 18 / PER_HOUR)

    days = series.build(observe_project, _metric(task, config), T0, END, "day")
    assert [point["n"] for point in days["points"]] == [24 * PER_HOUR] * 4


@pytest.mark.django_db
def test_the_share_keeps_to_the_asked_and_the_runs_window(
    observe_project, eval_template
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config)
    metric = _metric(task, config)

    later = T0 + timedelta(hours=10)
    asked = series.build(observe_project, metric, later, END, "hour")
    assert asked["points"][0]["t"] == later

    # The run read its first two days only: rows outside them are not read.
    InstantEvalRun.objects.filter(eval_task=task).update(
        date_to=T0 + timedelta(hours=48)
    )
    kept = series.build(observe_project, metric, T0, END, "hour")
    assert kept["points"][-1]["t"] == T0 + timedelta(hours=47)

    # A task of another project is never read, even when named.
    elsewhere = Project.objects.create(
        name="Other",
        organization=observe_project.organization,
        workspace=observe_project.workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    assert series.build(elsewhere, metric, T0, END, "hour")["points"] == []
    # Nor a deleted one.
    EvalTask.objects.filter(id=task.id).update(deleted=True)
    assert series.build(observe_project, metric, T0, END, "hour")["points"] == []


@pytest.mark.django_db
def test_a_run_is_readable_only_as_its_projects_own_question(
    observe_project, eval_template, user
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, hours=2)
    assert series.ask_question_readable(observe_project.id, _metric(task, config))

    elsewhere = _project_elsewhere(user)
    assert not series.ask_question_readable(elsewhere.id, _metric(task, config))

    # A question the run did not ask.
    other = _question(observe_project, eval_template, "Was the user polite?")
    assert not series.ask_question_readable(observe_project.id, _metric(task, other))

    # A user question's page counts users, not the sessions the share reads.
    users = _ask_run(observe_project, config, unit="users", hours=2)
    assert not series.ask_question_readable(observe_project.id, _metric(users, config))

    # A "Keep answering" task answers new traces as they arrive and has no
    # Ask run, so it has no answer share to explain: its card offers no
    # "Why?" until a live answer series exists.
    live = EvalTask.objects.create(
        project=observe_project,
        name="Instant eval · live",
        filters={},
        sampling_rate=100,
        run_type=RunType.CONTINUOUS,
        row_type="traces",
        status=EvalTaskStatus.RUNNING,
    )
    live.evals.set([config])
    assert not series.ask_question_readable(observe_project.id, _metric(live, config))


# ─── The API ─────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_the_series_api_reads_an_ask_answer_only_while_the_explainer_is_on(
    auth_client, observe_project, eval_template, licensed, explainer_on
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config)
    body = _body(observe_project, _metric(task, config))

    response = auth_client.post(SERIES, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    result = response.json()["result"]
    assert result["unit"] == "%"
    assert len(result["points"]) == HOURS
    assert result["points"][0]["n"] == PER_HOUR

    explainer_on["on"] = False
    response = auth_client.post(SERIES, body, format="json")
    assert response.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_another_projects_run_answers_404(
    auth_client, observe_project, eval_template, user, licensed, started
):
    elsewhere = _project_elsewhere(user)
    config = _question(elsewhere, eval_template, "Was the refund done?")
    theirs = _ask_run(elsewhere, config, hours=2)
    body = _body(observe_project, _metric(theirs, config))

    for path in (SERIES, EXPLANATIONS):
        response = auth_client.post(path, body, format="json")
        assert response.status_code == status.HTTP_404_NOT_FOUND, path
        assert response.json()["message"] == "Question not found"
    # A task id that names no run at all.
    unknown = {**_metric(theirs, config), "task_id": str(uuid4())}
    response = auth_client.post(
        EXPLANATIONS, _body(observe_project, unknown), format="json"
    )
    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


@pytest.mark.django_db
def test_an_ask_answer_needs_instant_eval_as_well_as_insights(
    auth_client, observe_project, eval_template, licensed, started
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, hours=2)
    body = _body(observe_project, _metric(task, config))
    licensed.discard("instant_eval")

    for path in (SERIES, EXPLANATIONS):
        response = auth_client.post(path, body, format="json")
        assert response.status_code == status.HTTP_402_PAYMENT_REQUIRED, path
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []

    # A system metric needs Insights alone.
    system = {"type": "system_metric", "id": "error_rate"}
    response = auth_client.post(
        EXPLANATIONS, _body(observe_project, system), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content


@pytest.mark.django_db
def test_an_ask_metric_must_name_its_run_question_and_answer(
    auth_client, observe_project, eval_template, licensed, started
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, hours=2)
    metric = _metric(task, config)
    refused = [
        # Each part is required.
        {key: value for key, value in metric.items() if key != "task_id"},
        {key: value for key, value in metric.items() if key != "config_id"},
        {key: value for key, value in metric.items() if key != "label"},
        {**metric, "label": ""},
        # Not an id, and not a label that is no answer.
        {**metric, "id": "error_rate"},
        {**metric, "label": "__error__"},
        {**metric, "task_id": "not-a-uuid"},
        # The Ask parts are for an Ask answer only.
        {"type": "system_metric", "id": "error_rate", "task_id": str(task.id)},
        {"type": "eval_metric", "id": str(config.id), "label": "No"},
        # A system metric still needs its id.
        {"type": "system_metric"},
    ]
    for bad in refused:
        response = auth_client.post(
            EXPLANATIONS, _body(observe_project, bad), format="json"
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST, bad
    assert not WhyExplanation.no_workspace_objects.exists()
    assert started == []


@pytest.mark.django_db
def test_explaining_an_answers_share_is_decided_by_timing_alone(
    auth_client, observe_project, eval_template, licensed, started, monkeypatch
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config)
    metric = _metric(task, config)

    response = auth_client.post(
        EXPLANATIONS, _body(observe_project, metric), format="json"
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    explanation = WhyExplanation.no_workspace_objects.get(
        id=response.json()["result"]["id"]
    )
    assert started == [str(explanation.id)]
    assert explanation.request["metric"] == metric
    assert explanation.request["label"] == "“No” answers"

    version = str(uuid4())
    prompt = lanes.event(
        "prompt",
        version,
        ONSET - timedelta(hours=2),
        "Support v2",
        "from Prompts",
        version,
        ramp=[{"t": ONSET - timedelta(hours=2), "share": 0.5}],
    )

    def collect(project, start, end, kinds=None, run=None):
        claimed = {"prompt": "from Prompts", "model": "from span model and provider"}
        return {"sources": lanes.source_states(claimed), "events": [prompt]}

    # An Ask answer's run never loads the compare, decompose or behaviour
    # services: loading any of them fails the test.
    loaded: list[str] = []

    def never_loaded(name):
        def load():
            loaded.append(name)
            raise AssertionError(f"the {name} service was loaded")

        return load

    monkeypatch.setattr(events, "collect", collect)
    for name in ("compare", "decompose", "behaviour"):
        monkeypatch.setattr(explanations, f"_{name}", never_loaded(name))

    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()

    assert explanation.status == COMPLETED
    assert explanation.truth_status == STILL_TRUE
    result = explanation.result
    # The real series, read from the rows: the share stepped up at the onset.
    assert len(result["series"]["points"]) == HOURS
    assert result["series"]["unit"] == "%"
    assert result["change"]["onset"]["t"] == ONSET.isoformat()
    assert result["change"]["onset"]["direction"] == "up"
    # Neither split was read, nor its service loaded: both say why.
    assert loaded == []
    assert result["comparisons"] == {}
    assert result["compare_reason"] == explanations.METRIC_NOT_SUPPORTED
    assert result["decompose"]["reason"] == explanations.METRIC_NOT_SUPPORTED
    assert result["confidence"] == "timing_only"


def _uneven(hour: int) -> tuple[int, int]:
    """10% "No" over 20 rows an hour before the onset. After it, busy hours
    of 100 rows at 30% "No" take turns with quiet hours of 2 rows and no
    "No": by rows the share is 720 of 2,448, about 29%, though the hours'
    own shares average 15%."""
    if hour < 48:
        return 20, 2
    return (100, 30) if hour % 2 == 0 else (2, 0)


@pytest.mark.django_db
def test_the_step_the_ask_page_found_is_read_by_rows_across_its_time(
    auth_client, observe_project, eval_template, licensed, started
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, per_hour=_uneven)
    metric = _metric(task, config)
    body = {**_body(observe_project, metric), "split_at": ONSET.isoformat()}

    response = auth_client.post(EXPLANATIONS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    explanation = WhyExplanation.no_workspace_objects.get(
        id=response.json()["result"]["id"]
    )
    assert explanation.request["split_at"] == ONSET.isoformat()
    explanations.read_series(str(explanation.id))
    explanation.refresh_from_db()

    change = explanation.result["change"]
    assert change["onset"]["t"] == ONSET.isoformat()
    assert change["onset"]["direction"] == "up"
    # By rows, as the Ask page counts them, not by the hours' own shares.
    assert change["onset"]["delta"] == pytest.approx(100 * 720 / 2448 - 10)
    assert change["segments"][0]["mean"] == pytest.approx(10)
    assert change["segments"][1]["mean"] == pytest.approx(100 * 720 / 2448)

    # The step's time is inside the window. Any metric may name one: Compare's
    # "Previous 7 days" splits a system metric the same way.
    for bad in (
        {**body, "split_at": END.isoformat()},
        {**body, "split_at": (T0 - timedelta(hours=1)).isoformat()},
    ):
        response = auth_client.post(EXPLANATIONS, bad, format="json")
        assert response.status_code == status.HTTP_400_BAD_REQUEST, bad
    system = {"type": "system_metric", "id": "error_rate"}
    response = auth_client.post(
        EXPLANATIONS,
        {**_body(observe_project, system), "split_at": ONSET.isoformat()},
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content


@pytest.mark.django_db
def test_an_answers_share_over_too_few_rows_says_so(
    auth_client, observe_project, eval_template, licensed, started, monkeypatch
):
    """Asked over days that hold only a handful of the run's answered rows
    (nine here), the share has no change or normal range to read: the
    answer says there are too few readings, not that it held steady."""
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(
        observe_project, config, hours=9, per_hour=lambda hour: (1, hour % 2)
    )
    metric = _metric(task, config)
    response = auth_client.post(
        EXPLANATIONS,
        _body(observe_project, metric, end=T0 + timedelta(hours=12)),
        format="json",
    )
    assert response.status_code == status.HTTP_200_OK, response.content
    explanation = WhyExplanation.no_workspace_objects.get(
        id=response.json()["result"]["id"]
    )

    def collect(project, start, end, kinds=None, run=None):
        return {"sources": lanes.source_states({}), "events": []}

    monkeypatch.setattr(events, "collect", collect)
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()

    assert explanation.status == COMPLETED
    verdict = explanation.result["verdict"]
    assert verdict["headline"] == explanations.TOO_FEW_HEADLINE
    assert verdict["sentence"].startswith("Only 9 answered rows fall in this window")
    assert explanation.result["confidence"] is None


def test_a_change_with_too_few_rows_on_one_side_reads_as_too_few():
    """A sparse question's "rise" from 0% read off the window's first five
    answered rows is no change: each side of it needs SHARE_MIN_SIDE answered
    rows, as the Ask page's own split does, or the answer says there are too
    few readings."""

    def points(hours_before, hours_after):
        before = [
            {"t": (T0 + timedelta(hours=h)).isoformat(), "value": 0.0, "n": 1}
            for h in range(hours_before)
        ]
        after = [
            {"t": (ONSET + timedelta(hours=h)).isoformat(), "value": 15.6, "n": 3}
            for h in range(hours_after)
        ]
        return before + after

    change = {"onset": {"t": ONSET.isoformat(), "delta": 15.6}}
    assert explanations._thin_side(points(5, 60), change) == (5, "before")
    assert explanations._thin_side(points(40, 5), change) == (15, "after")
    assert explanations._thin_side(points(40, 20), change) is None
    assert explanations._thin_side(points(5, 60), {"onset": None}) is None

    found = explanations._too_few_answers(
        {"verdict": {"kind": "timing"}, "checks": [{"state": "fits"}]}, 5, "before"
    )
    assert found["verdict"]["headline"] == explanations.TOO_FEW_HEADLINE
    assert found["verdict"]["sentence"].startswith(
        "Only 5 answered rows fall before the change"
    )
    assert found["confidence"] is None


def test_a_share_split_holds_only_by_the_ask_pages_rule():
    """At least 8 points, counted on whole rows, 3 standard errors and 30
    answered rows a side."""
    at = T0 + timedelta(hours=4)

    def points(before, after, n):
        return [
            {"t": T0 + timedelta(hours=hour), "value": share, "n": n}
            for hour, share in enumerate([before] * 4 + [after] * 3)
        ]

    # Exactly 8 points over 1,000 rows an hour, either way: 10% then 18%,
    # and 18% then 10%.
    held = change_points.share_split(points(10.0, 18.0, 1000), at)
    assert held["onset"]["t"] == at and held["onset"]["direction"] == "up"
    fell = change_points.share_split(points(18.0, 10.0, 1000), at)
    assert fell["onset"]["t"] == at and fell["onset"]["direction"] == "down"
    assert fell["onset"]["delta"] == pytest.approx(-8)
    # Just under 8 points, however sure, either way.
    assert change_points.share_split(points(10.0, 17.9, 1000), at)["onset"] is None
    assert change_points.share_split(points(17.9, 10.0, 1000), at)["onset"] is None
    # A wide gap on too few rows a side.
    assert change_points.share_split(points(0.0, 100.0, 5), at)["onset"] is None


def _sparse_by_day(auth_client, project, eval_template, monkeypatch, day):
    """A question answered once an hour, about 15% "No" over its first two
    days and about 8% over the next two (7 of 48 rows, then 4 of 48), read
    by whole days, with the series test stubbed to find a drop at the start
    of ``day`` (as a test that weighs each day the same can), through every
    stage. Returns the explanation."""
    config = _question(project, eval_template, "Was the refund done?")
    task = _ask_run(
        project,
        config,
        per_hour=lambda hour: (
            1,
            int(hour % 7 == 0) if hour < 48 else int(hour % 12 == 0),
        ),
    )
    body = {**_body(project, _metric(task, config)), "bucket": "day"}
    response = auth_client.post(EXPLANATIONS, body, format="json")
    assert response.status_code == status.HTTP_200_OK, response.content
    explanation = WhyExplanation.no_workspace_objects.get(
        id=response.json()["result"]["id"]
    )

    def detect(points, same_weekday=True, largest=False, fewest=0):
        # Each side's segment as the series test keeps it, from the days'
        # own shares.
        values = np.array([float(p["value"]) for p in points])
        bounds = [(0, day), (day, len(points))]
        return {
            "onset": {
                "t": points[day]["t"],
                "direction": "down",
                "delta": -7.0,
                "p": 0.003,
            },
            "segments": [
                change_points._segment(points, values, lo, hi) for lo, hi in bounds
            ],
            "normal_band": change_points.NO_BAND,
            "is_noise": False,
        }

    def collect(project, start, end, kinds=None, run=None):
        return {"sources": lanes.source_states({}), "events": []}

    monkeypatch.setattr(change_points, "detect", detect)
    monkeypatch.setattr(events, "collect", collect)
    for run in RUNS:
        run(str(explanation.id))
    explanation.refresh_from_db()
    assert explanation.status == COMPLETED
    return explanation


@pytest.mark.django_db
def test_a_break_found_in_a_sparse_share_by_day_stands_only_by_the_ask_pages_rule(
    auth_client, observe_project, eval_template, licensed, started, monkeypatch
):
    """The break at the third day is checked on the rows across it, as the
    Ask page's own split is: 14.6% then 8.3% on 48 rows a side is about 1
    standard error and 6 points apart, so it is normal ups and downs, not a
    drop."""
    explanation = _sparse_by_day(
        auth_client, observe_project, eval_template, monkeypatch, 2
    )
    change = explanation.result["change"]
    assert change["onset"] is None
    assert change["is_noise"] is True
    # Each side's share is read from its rows.
    means = [segment["mean"] for segment in change["segments"]]
    assert means == [pytest.approx(100 * 7 / 48), pytest.approx(100 * 4 / 48)]
    # Normal ups and downs: no move to ask why about.
    verdict = explanation.result["verdict"]
    assert verdict["kind"] == "noise"
    assert verdict["headline"] in {"Not a real change", "Not a lasting change"}


@pytest.mark.django_db
def test_a_sparse_break_by_day_with_a_thin_side_still_says_too_few(
    auth_client, observe_project, eval_template, licensed, started, monkeypatch
):
    """A break after the first day leaves 24 answered rows before it: the
    answer says there are too few readings there, as it did before the
    rows' check."""
    explanation = _sparse_by_day(
        auth_client, observe_project, eval_template, monkeypatch, 1
    )
    verdict = explanation.result["verdict"]
    assert verdict["headline"] == explanations.TOO_FEW_HEADLINE
    assert verdict["sentence"].startswith(
        "Only 24 answered rows fall before the change"
    )
    assert explanation.result["confidence"] is None


def _quiet_end(rows: int):
    """10% "No" over 20 rows an hour before the onset and 30% over 100 rows
    an hour after it, then no "No" in the run's last three hours, which hold
    ``rows`` answered rows each."""

    def shape(hour: int) -> tuple[int, int]:
        if hour < 48:
            return 20, 2
        return (100, 30) if hour < HOURS - 3 else (rows, 0)

    return shape


@pytest.mark.django_db
@pytest.mark.parametrize(("rows", "truth"), [(1, STILL_TRUE), (20, RECOVERED)])
def test_an_answers_share_is_back_only_on_enough_rows(
    observe_project, eval_template, rows, truth
):
    """The last hours sitting back past halfway count as a recovery only
    when, together, they hold SHARE_MIN_SIDE answered rows: three hours of
    one row each read 0% by chance."""
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, per_hour=_quiet_end(rows))
    asked = explanations.request_for(
        _metric(task, config), "“No” answers", T0, END, "hour", split_at=ONSET
    )
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=asked,
    )

    explanations.read_series(str(explanation.id))
    explanations.save(str(explanation.id))
    explanation.refresh_from_db()

    assert explanation.result["change"]["onset"]["direction"] == "up"
    assert explanation.truth_status == truth
    back = T0 + timedelta(hours=HOURS - 3)
    assert explanation.recovered_at == (back if truth == RECOVERED else None)


@pytest.mark.django_db
def test_a_run_deleted_after_the_question_is_not_read(
    observe_project, eval_template, monkeypatch
):
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, hours=2)
    metric = _metric(task, config)
    asked = explanations.request_for(metric, "“No” answers", T0, END, "hour")
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=asked,
    )
    reads: list = []
    monkeypatch.setattr(series, "build", lambda *args, **kwargs: reads.append(args))

    EvalTask.objects.filter(id=task.id).update(deleted=True)
    with pytest.raises(explanations.Stopped):
        explanations.read_series(str(explanation.id))
    assert reads == []


def _saved(project, metric, checked_at, now, headline=None):
    """A saved change that still holds, due a recheck; with ``headline``, its
    verdict's headline."""
    label = explanations.metric_label(metric)
    result: dict = {"change": _snapshot_change()}
    if headline is not None:
        result["verdict"] = {"headline": headline}
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=explanations.request_for(metric, label, T0, END, "hour"),
        status=COMPLETED,
        result=result,
        snapshot_at=now - timedelta(days=2),
        truth_status=STILL_TRUE,
        truth_checked_at=checked_at,
    )


@pytest.mark.django_db
def test_a_saved_ask_answer_is_not_read_once_instant_eval_lapses(
    observe_project, eval_template, licensed, monkeypatch
):
    """The worker checks Instant eval for an Ask answer at every stage and
    recheck. In the same organization a system metric, which needs Insights
    alone, is still rechecked in the same sweep."""
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, hours=2)
    now = timezone.now()
    stale = now - explanations.RECHECK_EVERY - timedelta(minutes=1)
    # The Ask answer was checked longest ago, so the sweep reaches it first.
    ask = _saved(
        observe_project, _metric(task, config), stale - timedelta(hours=1), now
    )
    system = _saved(
        observe_project, {"type": "system_metric", "id": "error_rate"}, stale, now
    )
    reads: list = []
    monkeypatch.setattr(series, "build", _flat(10.0, reads))
    licensed.discard("instant_eval")

    with pytest.raises(ApplicationError) as refused:
        activities.require_license(str(ask.id))
    assert refused.value.type == "CapabilityDenied"
    assert refused.value.non_retryable
    assert refused.value.details == (activities.LICENSE_CODE,)
    activities.require_license(str(system.id))

    assert activities.recheck_due(now) == 1
    assert reads == [observe_project.id]
    ask.refresh_from_db()
    system.refresh_from_db()
    assert ask.truth_checked_at == stale - timedelta(hours=1)
    assert system.truth_checked_at == now


@pytest.mark.django_db
def test_a_saved_ask_answer_is_not_shown_once_instant_eval_lapses(
    auth_client, observe_project, eval_template, licensed
):
    """Reading an Ask answer's explanation needs Instant eval, as asking it
    did. In the same organization an explanation of a system metric, which
    needs Insights alone, still reads."""
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, hours=2)
    now = timezone.now()
    ask = _saved(observe_project, _metric(task, config), now, now)
    system = _saved(
        observe_project, {"type": "system_metric", "id": "error_rate"}, now, now
    )
    for saved in (ask, system):
        response = auth_client.get(f"{EXPLANATIONS}{saved.id}/")
        assert response.status_code == status.HTTP_200_OK, response.content

    licensed.discard("instant_eval")
    refused = auth_client.get(f"{EXPLANATIONS}{ask.id}/")
    assert refused.status_code == status.HTTP_402_PAYMENT_REQUIRED
    kept = auth_client.get(f"{EXPLANATIONS}{system.id}/")
    assert kept.status_code == status.HTTP_200_OK, kept.content


@pytest.mark.django_db
def test_the_list_leaves_out_an_ask_answers_words_once_instant_eval_lapses(
    auth_client, observe_project, eval_template, licensed
):
    """Without Instant eval the list still names an Ask answer's explanation
    by its id and run, but not the answer, its label or its headline. In the
    same organization a system metric's row, which needs Insights alone,
    reads as before."""
    config = _question(observe_project, eval_template, "Was the refund done?")
    task = _ask_run(observe_project, config, hours=2)
    now = timezone.now()
    answer = "Refund refused"
    headline = f"“{answer}” answers rose from 10% to 60%"
    ask = _saved(
        observe_project, _metric(task, config, answer), now, now, headline=headline
    )
    system = {"type": "system_metric", "id": "error_rate"}
    other = _saved(observe_project, system, now, now, headline="Error rate rose")
    query = {"project_id": str(observe_project.id)}

    def listed():
        response = auth_client.get(EXPLANATIONS, query)
        assert response.status_code == status.HTTP_200_OK, response.content
        rows = response.json()["result"]["explanations"]
        return response.content.decode(), {row["id"]: row for row in rows}

    _, rows = listed()
    assert rows[str(ask.id)]["headline"] == headline
    assert rows[str(ask.id)]["label"] == f"“{answer}” answers"

    licensed.discard("instant_eval")
    body, rows = listed()
    assert answer not in body
    hidden = rows[str(ask.id)]
    assert (hidden["status"], hidden["label"], hidden["headline"]) == (
        COMPLETED,
        "",
        None,
    )
    assert hidden["metric"] == {
        "type": "ask_answer",
        "task_id": str(task.id),
        "config_id": str(config.id),
    }
    shown = rows[str(other.id)]
    assert (shown["label"], shown["headline"]) == ("error rate", "Error rate rose")
