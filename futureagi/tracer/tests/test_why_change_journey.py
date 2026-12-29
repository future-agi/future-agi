"""A change and a later recovery must keep independent, scoped evidence."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tracer.models.topics import TopicAssignment, TopicSessionFact
from tracer.models.why import (
    COMPLETED,
    EXPECTED,
    RECOVERED,
    STILL_TRUE,
    ChangeMarker,
    WhyExplanation,
)
from tracer.services.why import change_journey as journey
from tracer.services.why import (
    change_points,
    deployment_sample,
    explanations,
    pairs,
    series,
    topic_series,
)
from tracer.tests._topics import live, topic
from tracer.tests.test_why_topic_series import URL
from tracer.tests.test_why_topic_series import enabled as enabled

HOUR = timedelta(hours=1)
START = datetime(2026, 11, 15, tzinfo=UTC)
ONSET = START + HOUR
RECOVERY = ONSET + 3 * HOUR
ERROR = {"type": series.SYSTEM_METRIC, "id": "error_rate"}


def _point(t, value, n=10):
    return {"t": t, "n": n, "value": value}


def _issue(project, metric=None, *, delta=40, filters=None):
    request = explanations.request_for(
        metric or ERROR,
        "Booking",
        START,
        RECOVERY + HOUR,
        "hour",
        filters=filters,
    )
    result = explanations.plain(
        {
            "change": {
                "onset": {"t": ONSET, "delta": delta},
                "segments": [{"start": START, "end": ONSET, "mean": 10}],
            },
            "verdict": {"headline": "Not sure yet"},
        }
    )
    return SimpleNamespace(project=project, request=request, result=result)


def _block(t, version, n, failed, **attrs):
    return [
        {"time": t, "attrs": {"model": version, **attrs}, "failed": i < failed}
        for i in range(n)
    ]


def test_concurrent_versions_use_common_weights_and_exclude_missing_controls():
    # Aggregate failures go up (10/35 to 16/35), while rates fall in both
    # matched hours. Equal exposure on each side weights the hours 5:10.
    before = _block(START, "a", 30, 6) + _block(START, "b", 10, 1)
    after = _block(ONSET, "a", 5, 4) + _block(ONSET, "b", 25, 15)
    # No b in this environment. It may count towards rollout, never overlap.
    before += _block(START, "a", 7, 7, environment="test")
    [change] = journey.differences(before, after, "hour")["changes"]
    assert change["key"] == "model"
    matched = change["overlap"]
    assert matched["overlap"] == 15
    assert matched["strata"] == 2
    assert matched["old_rate"] == pytest.approx(40)
    assert matched["new_rate"] == pytest.approx(100 * 4 / 15)


def test_coincident_releases_and_small_cells_have_no_matched_evidence():
    a = _block(START, "old", 20, 2, code_sha="a" * 40)
    b = _block(START, "new", 20, 15, code_sha="b" * 40)
    changes = journey.differences(a, b, "hour")["changes"]
    assert {c["key"] for c in changes} == {"model", "code_sha"}
    assert all(change["overlap"] is None for change in changes)
    sparse = journey.differences(a[:4], b, "hour")
    assert sparse["changes"] == [] and sparse["stable"] == []
    missing = _block(ONSET, "old", 10, 1)
    missing[0]["attrs"].clear()
    assert journey.differences(a, missing, "hour")["stable"] == []


def _fact(project, subject, t, attrs, failed=False):
    fact = TopicSessionFact.no_workspace_objects.create(
        project=project,
        unit_id=str(uuid4()),
        started_at=t,
        summary="private customer message",
        metrics={"error_count": int(failed)},
        attrs={**attrs, "raw": "private body", "user_id": "private-user"},
    )
    TopicAssignment.no_workspace_objects.create(
        project=project,
        topic=subject,
        lens=subject.lens,
        unit_id=fact.unit_id,
        fact=fact,
        started_at=t,
    )
    return fact.unit_id


@pytest.mark.django_db
def test_same_filtered_topic_explains_both_transitions_without_private_content(
    observe_project, project, monkeypatch
):
    live(observe_project)
    subject = topic(observe_project, "Change booking")
    other = topic(observe_project, "Cancel booking")
    metric = topic_series.resolve(
        observe_project,
        {"type": topic_series.TYPE, "id": "error_share", "topic_id": str(subject.pk)},
    )
    issue = _issue(observe_project, metric)
    filters = [{"column_id": "session_id"}]
    issue.request["scope"]["topic_filters"] = filters
    points, keep = [], set()
    for instant, version, misses in [
        (START, "a", 1),
        (ONSET, "b", 5),
        (RECOVERY, "c", 0),
    ]:
        attrs = {
            "git.commit.sha": version * 40,
            "model": "model-" + version,
            "config.version": "policy-" + version,
            "tool.version": "api-" + version,
            "tool.name": "booking.preview" if version == "b" else "booking.update",
            "prompt.version": "steady",
        }
        points.append(_point(instant, misses * 10))
        for i in range(10):
            keep.add(_fact(observe_project, subject, instant, attrs, failed=i < misses))
    keep.add(_fact(observe_project, other, START, {"model": "wrong-topic"}))
    keep.add(_fact(project, topic(project, "Foreign"), START, {"model": "foreign"}))
    _fact(observe_project, subject, START, {"model": "filtered-out"})

    def matches(pid, unit, data, window, *, limit):
        assert pid == str(observe_project.pk) and unit == "sessions"
        assert data == filters and limit == 50_001
        return keep

    monkeypatch.setattr(topic_series.scope, "matching_unit_ids", matches)
    result = journey.build(issue, points[::-1], RECOVERY)
    first, second = result["transitions"]
    assert [first["kind"], second["kind"]] == ["regression", "recovery"]
    for step, old, new in [(first, "a", "b"), (second, "b", "c")]:
        assert step["quality"] == "observed"
        changed = {c["key"]: c for c in step["changes"]}
        assert {
            "config_version",
            "code_sha",
            "tool_name",
            "tool_version",
            "model",
        } <= changed.keys()
        assert changed["code_sha"]["before"]["label"] == old * 40
        assert changed["code_sha"]["after"]["label"] == new * 40
        assert changed["model"]["coverage"] == [10, 10]
        assert {"key": "prompt_version", "label": "steady"} in step["stable"]
    assert first["after"]["n"] == second["before"]["n"] == 10
    assert first["after"]["value"] == second["before"]["value"] == 50
    assert second["after"]["value"] == 0
    assert first["changes"][0]["after"]["misses"] == 5
    assert second["changes"][0]["after"]["misses"] == 0
    serialized = json.dumps(explanations.plain(result))
    assert all(
        key not in serialized
        for key in ("private", "wrong-topic", "foreign", "filtered-out", *keep)
    )


@pytest.mark.django_db
@pytest.mark.parametrize(
    "mode,quality",
    [
        ("prescan", "too_large"),
        ("actual", "too_large"),
        ("changed", "population_changed"),
        ("offline", "unavailable"),
        ("untagged", "no_versions"),
    ],
)
def test_missing_evidence_never_substitutes_a_different_population(
    observe_project, monkeypatch, mode, quality
):
    case = _issue(observe_project)
    points = [_point(START, 10), _point(ONSET, 50)]
    if mode == "prescan":
        # One hour beside the change holds more than a read takes.
        points[0]["n"] = journey.ROW_LIMIT

    def read(*args):
        if mode == "prescan":
            pytest.fail("Too many records must be refused before retrieval")
        if mode == "offline":
            raise TimeoutError("private")
        if mode == "actual":
            return [{}] * (journey.ROW_LIMIT + 1)
        if mode == "changed":
            return _block(START, "v1", 9, 1) + _block(ONSET, "v2", 11, 5)
        return [
            {"time": t, "attrs": {}, "failed": None}
            for t in (START, ONSET)
            for _ in range(10)
        ]

    monkeypatch.setattr(deployment_sample, "sample", read)
    [step] = journey.build(case, points)["transitions"]
    assert step["quality"] == quality
    assert not step["changes"] and not step["stable"]
    assert step["before"]["value"] == 10 and step["after"]["value"] == 50


@pytest.mark.django_db
@pytest.mark.parametrize(
    "metric,kind",
    [
        ({"type": series.SYSTEM_METRIC, "id": "latency_p95"}, "improvement"),
        ({"type": series.SYSTEM_METRIC, "id": "span_count"}, "movement"),
        (
            {
                "type": series.EVAL_METRIC,
                "id": "test",
                "output": "PASS_FAIL",
                "reverse_output": True,
            },
            "movement",
        ),
        (
            {"type": series.EVAL_METRIC, "id": "test", "output": "SCORE"},
            "movement",
        ),
    ],
)
def test_non_failure_metrics_do_not_reinterpret_error_rows(
    observe_project, monkeypatch, metric, kind
):
    case = _issue(observe_project, metric, delta=-10)
    points = [_point(START, 20), _point(ONSET, 10)]

    def read(*args):
        return _block(START, "m1", 10, 0) + _block(ONSET, "m2", 10, 9)

    monkeypatch.setattr(deployment_sample, "sample", read)
    monkeypatch.setattr(deployment_sample, "sample_eval", read)
    [step] = journey.build(case, points)["transitions"]
    assert step["kind"] == kind
    assert step["changes"][0]["after"]["misses"] is None
    assert step["changes"][0]["after"]["measured"] == 0


@pytest.mark.django_db
def test_eval_failure_metric_follows_the_matched_pairs_rule(
    observe_project, monkeypatch
):
    metric = {"type": series.EVAL_METRIC, "id": "test", "output": "PASS_FAIL"}
    assert pairs.flips_on_pass(metric)
    case = _issue(observe_project, metric, delta=-10)
    points = [_point(START, 20), _point(ONSET, 10)]

    def read(*args):
        return _block(START, "m1", 10, 0) + _block(ONSET, "m2", 10, 9)

    monkeypatch.setattr(deployment_sample, "sample_eval", read)
    [step] = journey.build(case, points)["transitions"]
    assert step["kind"] == "regression"
    assert step["changes"][0]["after"]["misses"] == 9
    assert step["changes"][0]["after"]["measured"] == 10


def _row(project, **fields):
    return WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        **fields,
    )


@pytest.mark.django_db
def test_return_rechecks_keep_the_frozen_onset_and_reject_a_slow_worker(
    observe_project, monkeypatch
):
    filters = [{"key": "service_name", "op": "eq", "value": "orders"}]
    incident = [_point(ONSET + i * HOUR, 50) for i in range(3)]
    recovered = [_point(RECOVERY + i * HOUR, 10) for i in range(3)]
    case = _issue(observe_project, filters=filters)
    case.result["series"] = explanations.plain(
        {"points": [_point(START, 10), *incident], "unit": "%"}
    )
    row = _row(observe_project, request=case.request, result=case.result)

    def sample(project, start, end, scope, limit):
        assert project.pk == observe_project.pk and scope == filters
        assert limit == journey.ROW_LIMIT + 1
        return [
            r
            for point in [_point(START, 10), *incident, *recovered]
            if start <= point["t"] < end
            for r in _block(
                point["t"],
                "bad" if point in incident else "good",
                10,
                int(point["value"] / 10),
            )
        ]

    monkeypatch.setattr(deployment_sample, "sample", sample)
    explanations.save(str(row.pk), now=RECOVERY)
    row.refresh_from_db()
    assert row.status == COMPLETED and row.truth_status == STILL_TRUE
    initial = deepcopy(row.result)
    [first] = initial["change_journey"]["transitions"]
    assert first["changes"][0]["after"]["label"] == "bad"
    stale = WhyExplanation.no_workspace_objects.get(pk=row.pk)
    now = RECOVERY + 3 * HOUR
    current = [*incident, *recovered, _point(now, 90)]  # open hour must be ignored
    monkeypatch.setattr(
        series, "build", lambda *a, **kw: {"points": current, "unit": "%"}
    )
    assert explanations.recheck(row, now=now) == RECOVERED
    row.refresh_from_db()
    evidence = deepcopy(row.recovery_evidence)
    [followup] = evidence["transitions"]
    assert followup["kind"] == "recovery" and followup["after"]["n"] == 30
    assert followup["changes"][0]["after"]["label"] == "good"
    assert row.recovered_at == RECOVERY
    assert row.result == initial and row.snapshot_at == RECOVERY
    current[:] = incident
    assert explanations.recheck(stale, now=now - HOUR) == RECOVERED
    assert stale.recovery_evidence == evidence and stale.truth_checked_at == now
    current[:] = [*incident, *recovered, _point(now, 90)]
    assert explanations.recheck(row, now=now + HOUR) == STILL_TRUE
    row.refresh_from_db()
    assert row.recovery_evidence is None and row.recovered_at is None
    assert row.result == initial and row.snapshot_at == RECOVERY


@pytest.mark.django_db
def test_detail_loads_current_markers_for_this_project_only(
    auth_client, observe_project, project
):
    transitions = explanations.plain([{"at": ONSET}, {"at": RECOVERY}])
    issue = _issue(observe_project)
    issue.result["change_journey"] = {"transitions": transitions, "bucket": "hour"}
    row = _row(
        observe_project,
        status=COMPLETED,
        request=issue.request,
        result=issue.result,
        snapshot_at=RECOVERY,
    )

    def marker(label, at, owner=observe_project, kind="release", **extra):
        return ChangeMarker.no_workspace_objects.create(
            project=owner,
            organization_id=owner.organization_id,
            workspace_id=owner.workspace_id,
            at=at,
            name=label,
            source="api",
            kind=kind,
            **extra,
        )

    marker("Foreign", ONSET, owner=project)
    marker("Expected", ONSET, kind=EXPECTED)
    marker("Far", ONSET - timedelta(days=2))
    marker("Gone", ONSET, deleted=True)
    first = marker(
        "Deployment",
        ONSET - timedelta(minutes=1),
        metadata={
            "component": "checkout",
            "previous": "release1",
            "current": "release2",
            "summary": "Removed write step",
            "extra": "private details",
        },
    )
    marker("After", RECOVERY + timedelta(minutes=4), kind="tool")
    url = f"{URL}{row.pk}/"
    response = auth_client.get(url)
    assert response.status_code == 200, response.content
    result = response.json()["result"]
    context = result["change_context"]
    assert [
        (item["name"], item["transition"], item["after_boundary"]) for item in context
    ] == [("Deployment", 0, False), ("After", 1, True)]
    assert context[0]["summary"] == "Removed write step"
    assert "private" not in json.dumps(result)
    ChangeMarker.no_workspace_objects.filter(pk=first.pk).update(deleted=True)
    assert [
        item["name"] for item in auth_client.get(url).json()["result"]["change_context"]
    ] == ["After"]
    row.refresh_from_db()
    assert row.result == issue.result and "Deployment" not in json.dumps(row.result)


@pytest.mark.django_db
@pytest.mark.parametrize("output", ["SCORE", "PASS_FAIL"])
def test_sparse_topic_eval_filters_before_limit(observe_project, monkeypatch, output):

    # Lower the cap to exercise an oversized source population with only
    # ten valid readings. Use the matching output column in both periods.
    monkeypatch.setattr(journey, "ROW_LIMIT", 10)
    live(observe_project)
    subject = topic(observe_project, "Reschedule")
    key = str(uuid4())
    metric = {
        "type": topic_series.TYPE,
        "id": f"eval:{key}",
        "output": output,
        "higher_is_better": True if output == "PASS_FAIL" else None,
        "topic_id": str(subject.pk),
        "lens": "want",
        "unit": "sessions",
    }
    for t, model in ((START, "previous"), (ONSET, "current")):
        for invalid in ({}, {"passed": "yes", "score": True}, {"score": 22}):
            uid = _fact(observe_project, subject, t, {"model": "excluded"})
            TopicSessionFact.no_workspace_objects.filter(
                project=observe_project, unit_id=uid
            ).update(evals={key: invalid})
        for _ in range(5):
            uid = _fact(observe_project, subject, t, {"model": model})
            TopicSessionFact.no_workspace_objects.filter(
                project=observe_project, unit_id=uid
            ).update(
                evals={
                    key: {"passed": t == START, "score": 0.75 if t == START else 0.25}
                }
            )
    points = topic_series.build(observe_project, metric, START, ONSET + HOUR, "hour")[
        "points"
    ]
    assert [p["n"] for p in points] == [5, 5]
    assert [p["value"] for p in points] == (
        [100, 0] if output == "PASS_FAIL" else [75, 25]
    )
    case = _issue(observe_project, metric, delta=-50)
    [step] = journey.build(case, points)["transitions"]
    assert step["quality"] == "observed"
    assert step["changes"][0]["coverage"] == [5, 5]
    assert step["changes"][0]["after"]["label"] == "current"
    assert step["symptoms"] == (
        [{"key": "evaluation_failed", "before": 0, "after": 5}]
        if output == "PASS_FAIL"
        else []
    )


@pytest.mark.django_db
def test_one_hour_incident_and_recovery_have_separate_recorded_symptoms(
    observe_project, monkeypatch
):
    case = _issue(observe_project)
    points = [
        _point(START, 0),
        _point(ONSET, 70),
        *[_point(ONSET + i * HOUR, 0) for i in (1, 2, 3)],
    ]
    rows = [
        row
        for point in points
        for row in _block(point["t"], "steady", 10, 7 if point["t"] == ONSET else 0)
    ]
    monkeypatch.setattr(deployment_sample, "sample", lambda *args: rows)
    start, end = journey.build(case, points, ONSET + HOUR)["transitions"]
    assert start["after"]["buckets"] == end["before"]["buckets"] == 1
    assert start["symptoms"] == [{"key": "span_error", "before": 0, "after": 7}]
    assert end["symptoms"] == [{"key": "span_error", "before": 7, "after": 0}]
    assert not start["changes"] and not end["changes"]


@pytest.mark.django_db
def test_the_period_after_a_change_is_the_level_its_title_names(
    observe_project, monkeypatch
):
    """The title gives the level the number moved to. What came after that
    level, a later one or the way back, is not averaged into it; the return
    is still set against everything since the change."""
    monkeypatch.setattr(deployment_sample, "sample", lambda *args: [])
    levels = [10] * 4 + [70] * 4 + [40] * 4 + [10] * 4
    points = [_point(START + i * HOUR, value) for i, value in enumerate(levels)]
    onset, later, back = (points[i]["t"] for i in (4, 8, 12))
    case = _issue(observe_project, delta=60)
    case.result["change"] = explanations.plain(
        {
            "onset": {"t": onset, "delta": 60},
            "segments": [
                {"start": START, "end": onset - HOUR, "mean": 10},
                {"start": onset, "end": later - HOUR, "mean": 70},
                {"start": later, "end": points[-1]["t"], "mean": 25},
            ],
        }
    )
    [only] = journey.build(case, points)["transitions"]
    assert (only["before"]["value"], only["after"]["value"]) == (10, 70)
    assert (only["after"]["start"], only["after"]["end"]) == (onset, later)

    first, second = journey.build(case, points, back)["transitions"]
    assert first["after"]["value"] == 70 and first["after"]["buckets"] == 4
    assert (second["before"]["start"], second["before"]["end"]) == (onset, back)
    assert second["before"]["value"] == 55 and second["after"]["value"] == 10


@pytest.mark.django_db
def test_a_rates_return_is_not_averaged_with_hours_of_a_row_or_two(
    observe_project, monkeypatch
):
    """An error rate of 70% came back to 10%, but for one hour whose only row
    failed: the level after the return is the share of all its rows, in which
    that one weighs as one of 41, not as an hour among five."""
    monkeypatch.setattr(deployment_sample, "sample", lambda *args: [])
    levels = [10] * 4 + [70] * 4 + [10] * 4
    points = [_point(START + i * HOUR, value) for i, value in enumerate(levels)]
    points.append(_point(START + 12 * HOUR, 100, n=1))
    case = _issue(observe_project, delta=60)
    case.result["series"] = {"unit": "%"}
    case.result["change"] = {"onset": {"t": points[4]["t"].isoformat(), "delta": 60}}
    _, back = journey.build(case, points, points[8]["t"])["transitions"]
    assert back["after"]["n"] == 41
    assert back["after"]["value"] == pytest.approx((10 * 40 + 100) / 41)

    few = [*points[:8], _point(points[8]["t"], 0, n=3), _point(points[9]["t"], 40, n=1)]
    _, back = journey.build(case, few, points[8]["t"])["transitions"]
    assert back["after"]["value"] == 10


@pytest.mark.django_db
def test_the_period_before_a_change_is_the_level_it_moved_from(
    observe_project, monkeypatch
):
    """The largest shift is asked about, so the page's first level starts at
    the shift before it: an older level is not averaged into the baseline."""
    monkeypatch.setattr(deployment_sample, "sample", lambda *args: [])
    levels = [40] * 6 + [10, 11] * 3 + [70, 71] * 3
    points = [_point(START + i * HOUR, value) for i, value in enumerate(levels)]
    case = _issue(observe_project, delta=60)
    change = change_points.detect(points, largest=True)
    assert len(change["earlier"]) == 1 and change["onset"]["t"] == points[12]["t"]
    case.result["change"] = explanations.plain(change)

    [step] = journey.build(case, points)["transitions"]
    assert (step["before"]["value"], step["after"]["value"]) == (10.5, 70.5)
    assert (step["before"]["start"], step["before"]["n"]) == (points[6]["t"], 60)


@pytest.mark.django_db
def test_versions_are_read_nearest_the_change_when_there_are_too_many_records(
    observe_project, monkeypatch
):
    """More records than one read takes: the versions come from the hours
    nearest the change, whole hours only, and the step says how many records
    they were read from. The levels still count every hour."""
    monkeypatch.setattr(journey, "ROW_LIMIT", 60)
    case = _issue(observe_project)
    # 80 records before the change, 20 after it.
    before = [_point(ONSET - (8 - i) * HOUR, 10) for i in range(8)]
    points = [*before, _point(ONSET, 50), _point(ONSET + HOUR, 50)]
    case.result["change"]["segments"][0]["start"] = before[0]["t"].isoformat()
    asked = []

    def read(project, start, end, scope, limit):
        asked.append((start, end))
        return [
            row
            for point in points
            if start <= point["t"] < end
            for row in _block(point["t"], "v1" if point["t"] < ONSET else "v2", 10, 1)
        ]

    monkeypatch.setattr(deployment_sample, "sample", read)
    [step] = journey.build(case, points)["transitions"]
    # All 20 after it, and the 40 before it that still fit.
    assert asked == [(ONSET - 4 * HOUR, ONSET + 2 * HOUR)]
    assert step["quality"] == "observed"
    assert step["read"] == {"before": 40, "after": 20}
    assert (step["before"]["n"], step["after"]["n"]) == (80, 20)
    [model] = step["changes"]
    assert (model["before"]["label"], model["after"]["label"]) == ("v1", "v2")

    # With room for every record nothing is left out, and nothing says so.
    monkeypatch.setattr(journey, "ROW_LIMIT", 100)
    [step] = journey.build(case, points)["transitions"]
    assert asked[1:] == [(before[0]["t"], ONSET + 2 * HOUR)]
    assert "read" not in step


def test_symptoms_are_safe_ranked_rates_not_inferences_from_raw_failure_mode():
    metric = {"id": "error_share", "higher_is_better": False}

    def record(**kwargs):
        return journey._topic_row(
            metric,
            {
                "started_at": START,
                "failure_mode": "private customer text",
                "metrics": {"error_count": 0},
                "failure_present": True,
                **kwargs,
            },
        )

    before = [record(outcome="escalated") for _ in range(5)] + [
        record() for _ in range(5)
    ]
    after = [record(outcome="escalated", no_tool=True) for _ in range(10)] + [
        record(outcome="unresolved", silent_failure=i < 8) for i in range(10)
    ]
    symptoms = journey._symptoms(before, after)
    # Escalations doubled while their rate stayed flat. The binary failure
    # flag and free text do not establish a tool error or even a span error.
    assert {s["key"] for s in symptoms} == {"silent_failure", "no_tool", "unresolved"}
    assert symptoms[-1] == {"key": "silent_failure", "before": 0, "after": 8}
    assert "private" not in json.dumps(explanations.plain(after))


@pytest.mark.parametrize(
    "raw",
    [
        "http://example.test/report",
        "https://user:pass@example.test/report",
        "https://example.test/report?data=private",
        "https://example.test/report#private",
        "https://example.test/report?",
        "https://example.test/#",
        "https://user@example.test",
        "https://example.test:invalid/path",
        "https://[invalid",
        "https://wrong.test\\@right.test/",
        "https:///report",
        "https://example.test/\n",
        None,
    ],
)
def test_marker_url_must_be_public_and_complete(raw):
    assert journey._marker_url(raw) is None


@pytest.mark.django_db
def test_dense_calendar_selects_nearest_at_each_boundary_and_preserves_safe_links(
    observe_project, django_assert_num_queries
):
    issue = _issue(observe_project)
    row = _row(observe_project, request=issue.request, result=issue.result)
    valid_link = "https://code.example.test/compare/" + ("a" * 250)

    def marker(name, at, link=None):
        return ChangeMarker(
            project=observe_project,
            workspace_id=observe_project.workspace_id,
            organization_id=observe_project.organization_id,
            source="api",
            name=name,
            metadata={"url": link} if link else {},
            at=at,
        )

    # The 101 oldest rows must never crowd out either of the closest two.
    ChangeMarker.no_workspace_objects.bulk_create(
        [
            *(
                marker(f"Deploy {i}", ONSET - timedelta(minutes=i + 1))
                for i in range(135)
            ),
            marker("Onset", ONSET, "https://user:private@example.test/report"),
            marker("Recovery", RECOVERY, valid_link),
            marker(
                "After",
                RECOVERY + timedelta(seconds=10),
                "https://example.test/#private",
            ),
        ]
    )
    with django_assert_num_queries(4):
        context = journey.context(row, [{"at": ONSET}, {"at": RECOVERY}])
    early = [m for m in context if m["transition"] == 0]
    late = [m for m in context if m["transition"] == 1]
    assert len(early) == journey.MAX_MARKERS and early[0]["name"] == "Onset"
    assert [m["name"] for m in late] == ["Recovery", "After"]
    assert late[0]["url"] == valid_link
    assert "url" not in early[0] and "url" not in late[1]
    assert "private" not in json.dumps(explanations.plain(context))
