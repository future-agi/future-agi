"""A group comparison: one group of sessions against another over the same
days ("Spanish vs English"). The gap reads in the change point's shape, a
same-days test decides whether it is real, a topic's gap is split by what the
groups ran, and the verdict names the lane that explains it, its waterfall's
ends named by the groups."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.models.why import UNKNOWN, WhyExplanation
from tracer.services.why import (
    events,
    explain,
    explanations,
    groups,
    lanes,
    topic_series,
)

DAY = datetime(2025, 8, 1, tzinfo=UTC)
END = DAY + timedelta(days=14)
SPLIT = {"key": "attr:language", "a": "Spanish", "b": "English"}
ENGLISH_OLD = {"language": "English", "model": "m-old", "prompt_version": "v1"}
SPANISH_NEW = {"language": "Spanish", "model": "m-new", "prompt_version": "v1"}
SPANISH_OLD = {"language": "Spanish", "model": "m-old", "prompt_version": "v1"}


def points(values, n=20, start=DAY):
    return [
        {"t": start + timedelta(days=i), "value": value, "n": n}
        for i, value in enumerate(values)
    ]


# ---------------------------------------------------------------- the gap


def test_a_real_gap_reads_as_a_change_from_b_to_a():
    found = groups.read(points([55.0] * 14), points([90.0] * 14), SPLIT, unit="%")
    # Group b is the before side and group a the after side, so the page's
    # change reads 90% -> 55%, a gap of -35 points.
    assert [segment["group"] for segment in found["segments"]] == ["b", "a"]
    assert found["segments"][0]["mean"] == pytest.approx(90.0)
    assert found["segments"][1]["mean"] == pytest.approx(55.0)
    assert found["segments"][0]["value"] == "English"
    assert found["is_noise"] is False
    assert found["onset"]["delta"] == pytest.approx(-35.0)
    assert found["onset"]["direction"] == "down"
    assert found["onset"]["p"] < groups.ALPHA
    # The onset is only where the points start: nothing happened at a time.
    assert found["onset"]["t"] == DAY
    assert found["groups"]["a"] == {"value": "Spanish", "level": 55.0, "n": 280}
    assert found["groups"]["b"]["n"] == 280


def test_levels_weigh_each_point_by_its_units():
    a = [
        {"t": DAY, "value": 50.0, "n": 30},
        {"t": DAY + timedelta(days=1), "value": 100.0, "n": 10},
    ]
    value, units = groups.level(a)
    assert value == pytest.approx(62.5)
    assert units == 40
    # A total per bucket is the mean of its buckets.
    assert groups.level(a, totals=True)[0] == pytest.approx(75.0)
    assert groups.level([]) == (None, 0)


def test_a_gap_chance_could_make_is_no_change():
    found = groups.read(points([52.0] * 14), points([50.0] * 14), SPLIT, unit="%")
    assert found["is_noise"] is True
    assert found["onset"] is None
    assert found["groups"]["p"] > groups.ALPHA


def test_groups_too_small_have_no_real_gap():
    found = groups.read(points([10.0], n=5), points([90.0], n=5), SPLIT, unit="%")
    assert found["is_noise"] is True
    assert found["groups"]["a"]["n"] < groups.MIN_UNITS


def test_any_other_number_is_tested_on_its_paired_buckets():
    slow = [1200.0 + (i % 3) * 10 for i in range(14)]
    fast = [800.0 + (i % 2) * 10 for i in range(14)]
    found = groups.read(points(slow), points(fast), SPLIT, unit="ms")
    assert found["is_noise"] is False
    assert found["onset"]["delta"] == pytest.approx(sum(slow) / 14 - sum(fast) / 14)
    # Too few buckets both groups have to test.
    few = groups.read(points(slow[:3]), points(fast[:3]), SPLIT, unit="ms")
    assert few["is_noise"] is True
    assert few["groups"]["p"] is None
    assert few["groups"]["buckets"] == 3
    assert found["groups"]["buckets"] == 14


def test_a_handful_of_paired_buckets_needs_a_t_tail_not_a_normal_one():
    # Five buckets whose gaps average three of their standard errors: a
    # normal tail would read p 0.003, under ALPHA; a t with 4 df reads 0.04.
    gaps = [1.0, 2.0, 3.0, 4.0, 5.0]
    mean = sum(gaps) / 5
    spread = (sum((gap - mean) ** 2 for gap in gaps) / 4) ** 0.5
    shift = 3 * spread / 5**0.5 - mean
    a = points([100.0 + gap + shift for gap in gaps])
    b = points([100.0] * 5)
    p = groups.paired_p(a, b)
    assert p == pytest.approx(0.0400, abs=0.001)
    found = groups.read(a, b, SPLIT, unit="ms")
    assert found["onset"] is None
    assert found["is_noise"] is True


def test_a_two_proportion_test_separates_clear_gaps_only():
    assert groups.rate_p(55.0, 280, 90.0, 280) < 1e-6
    assert groups.rate_p(51.0, 100, 50.0, 100) > 0.5
    assert groups.rate_p(50.0, 0, 50.0, 10) is None


# ---------------------------------------------------------------- the verdict


def every_lane():
    return lanes.source_states(dict.fromkeys(lanes.LANES, "from fixtures"))


def gap():
    return groups.read(points([55.0] * 14), points([90.0] * 14), SPLIT, unit="%")


def by_model():
    """English all on m-old at 90%; Spanish 80% on m-new at 50% and 20% on
    m-old at 75%: the model mix carries 32 of the 35 points."""
    return {
        "m-old": [280, 25200.0, 2520000.0, 56, 4200.0, 420000.0],
        "m-new": [0, 0.0, 0.0, 224, 11200.0, 1120000.0],
    }


def same_prompt():
    return {"v1": [280, 25200.0, 2520000.0, 280, 15400.0, 1540000.0]}


def decomposed(cells=None, prompt=True):
    found = groups.lane_split(cells or by_model(), rate=True)
    listed = [{"lane": "model", "mix": found["mix_part"]}]
    if prompt:
        mix = groups.lane_split(same_prompt(), rate=True)["mix_part"]
        listed.insert(0, {"lane": "prompt", "mix": mix})
    return {
        "segment_key": "attr:model",
        "split": found,
        "lanes": listed,
        "lane": "model",
        "word": "Model",
        "reason": None,
    }


def test_the_lane_mix_splits_the_gap():
    found = groups.lane_split(by_model(), rate=True)
    assert found["before"] == pytest.approx(90.0)
    assert found["after"] == pytest.approx(55.0)
    assert found["mix_part"] == pytest.approx(-32.0)
    assert found["behaviour_part"] == pytest.approx(-3.0)
    assert found["shared"] is True
    assert found["values"] == 2
    # Groups that never share a model cannot be told apart from it.
    apart = {
        "m-old": [280, 25200.0, 2520000.0, 0, 0.0, 0.0],
        "m-new": [0, 0.0, 0.0, 280, 15400.0, 1540000.0],
    }
    assert groups.lane_split(apart, rate=True)["shared"] is False


def test_the_lane_that_carries_the_gap_is_its_cause():
    result = groups.decide(
        gap(),
        decomposed(),
        every_lane(),
        [],
        metric="the Reschedule resolution rate",
        unit="%",
    )
    verdict = result["verdict"]
    assert verdict["kind"] == explain.CAUSE
    assert result["family"] == explain.AGENT
    assert result["confidence"] == explain.LIKELY
    # The prompt lane holds none of the gap, so the design's "Not the
    # prompt." leads; the points read as the page parses a cause's.
    assert verdict["headline"] == (
        "Not the prompt. Spanish on Model m-new · 32 of 35 points"
    )
    assert verdict["sentence"].startswith(
        "Not the prompt. The Reschedule resolution rate is 55% on Spanish and "
        "90% on English over the same days. 80% of Spanish sessions ran Model "
        "m-new, against 0% of English sessions"
    )
    # The waterfall runs from English to Spanish, its ends named by them.
    steps = result["waterfall"]
    assert [step["kind"] for step in steps] == ["anchor", "step", "rest", "anchor"]
    assert steps[0]["label"] == "English"
    assert steps[-1]["label"] == "Spanish"
    assert steps[0]["value"] == pytest.approx(90.0)
    assert steps[-1]["value"] == pytest.approx(55.0)
    assert steps[1]["label"] == "Model m-new"
    assert steps[1]["source"] == "model"
    assert steps[1]["d"] + steps[2]["d"] == pytest.approx(-35.0)
    checks = {check["id"]: check for check in result["checks"]}
    assert checks["same_days"]["state"] == explain.PASS
    assert checks["same_days"]["text"] == (
        "Spanish 55% vs English 90%, same days, 280 vs 280 sessions."
    )
    assert checks["timing"]["state"] == explain.NOT_APPLICABLE
    # No change is timed: no cause event, and every lane reads its state.
    assert result["cause_event_id"] is None
    assert {row["source"] for row in result["sources"]} == set(lanes.LANES)


def test_without_the_prompt_read_nothing_is_said_of_it():
    result = groups.decide(gap(), decomposed(prompt=False), every_lane(), [], unit="%")
    assert result["verdict"]["headline"] == "Spanish on Model m-new · 32 of 35 points"


def test_a_lane_carrying_a_little_of_the_gap_is_a_part():
    cells = {
        "m-old": [280, 25200.0, 2520000.0, 224, 13440.0, 1344000.0],
        "m-new": [0, 0.0, 0.0, 56, 1960.0, 196000.0],
    }
    result = groups.decide(gap(), decomposed(cells), every_lane(), [], unit="%")
    assert result["verdict"]["kind"] == explain.PARTIAL


def test_a_real_gap_no_lane_explains_is_not_known():
    empty = {"segment_key": None, "split": None, "lanes": [], "reason": "no_segments"}
    result = groups.decide(gap(), empty, every_lane(), [], metric="error rate")
    assert result["verdict"]["kind"] == explain.UNKNOWN
    assert result["verdict"]["headline"] == "Spanish vs English: 55 vs 90"
    assert "No prompt version, model or release" in result["verdict"]["sentence"]
    assert result["waterfall"] == []
    assert result["family"] is None


def test_a_gap_chance_could_make_is_normal_ups_and_downs():
    noise = groups.read(points([52.0] * 14), points([50.0] * 14), SPLIT, unit="%")
    result = groups.decide(noise, None, every_lane(), [], unit="%")
    assert result["verdict"]["kind"] == explain.NOISE
    assert result["verdict"]["headline"] == "No real gap"
    assert result["family"] == explain.NOISE
    checks = {check["id"]: check for check in result["checks"]}
    assert checks["same_days"]["state"] == explain.FAIL


def test_groups_too_small_to_test_say_so_not_that_chance_made_it():
    small = groups.read(points([10.0], n=5), points([90.0], n=5), SPLIT, unit="%")
    result = groups.decide(small, None, every_lane(), [], unit="%")
    verdict = result["verdict"]
    assert verdict["kind"] == explain.UNKNOWN
    assert verdict["headline"] == "Too few readings yet"
    assert verdict["sentence"].startswith("Too few sessions to tell the groups")
    assert "chance" not in verdict["sentence"]
    assert result["family"] is None
    assert result["odds"] is None
    checks = {check["id"]: check for check in result["checks"]}
    assert checks["same_days"]["state"] == explain.NOT_AVAILABLE


def test_too_few_shared_buckets_to_pair_is_no_test_not_chance():
    slow = [1200.0, 1210.0, 1220.0]
    fast = [800.0, 810.0, 800.0]
    few = groups.read(points(slow, n=40), points(fast, n=40), SPLIT, unit="ms")
    assert few["groups"]["p"] is None
    result = groups.decide(few, None, every_lane(), [], metric="latency", unit="ms")
    verdict = result["verdict"]
    assert verdict["kind"] == explain.UNKNOWN
    assert verdict["headline"] == "Too few readings yet"
    assert "only 3 of the window's time buckets" in verdict["sentence"]
    assert "chance" not in verdict["sentence"]
    assert result["family"] is None
    checks = {check["id"]: check for check in result["checks"]}
    assert checks["same_days"]["state"] == explain.NOT_AVAILABLE


def test_the_lane_whose_mix_goes_the_gaps_way_is_picked():
    # A gap of -35: the model's mix carries -30 of it, the release's +32
    # pulls against it, so the model is the lane that explains the gap.
    def lane(key, mix):
        split = {"delta": -35.0, "mix_part": mix, "shared": True, "values": 2}
        return {"key": key, "lane": key, "word": key, "split": split}

    model, release = lane("model", -30.0), lane("service_version", 32.0)
    assert groups.pick_lane([release, model]) is model
    # A lane that only pulls against the gap explains none of it.
    assert groups.pick_lane([release]) is None
    # A lane the groups share no value of is never picked.
    apart = lane("prompt_version", -34.0)
    apart["split"]["shared"] = False
    assert groups.pick_lane([apart, model]) is model


def test_a_group_with_nothing_measured_has_nothing_to_compare():
    found = groups.read([], points([90.0] * 14), SPLIT, unit="%")
    result = groups.decide(found, None, every_lane(), [], unit="%")
    assert result["verdict"]["headline"] == "Nothing to compare"
    assert result["verdict"]["sentence"].startswith("Spanish has no sessions")


def test_a_kept_request_says_it_compares_groups():
    metric = {"type": "system_metric", "id": "error_rate"}
    asked = explanations.request_for(
        metric,
        "Error rate",
        DAY,
        END,
        "day",
        groups.compare_part(),
        split=SPLIT,
    )
    assert asked["compare"] == {"mode": groups.GROUPS}
    assert asked["split"] == SPLIT
    assert groups.is_groups(asked)
    assert not groups.is_groups({"compare": {"mode": explanations.BEFORE_MARKER}})
    assert groups.side_filters(asked, "b") == [
        {"key": "attr:language", "op": "eq", "value": "English"}
    ]


# ---------------------------------------------------------------- the reads


def _topic(project):
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    return Topic.no_workspace_objects.create(
        project=project, lens="want", name="Reschedule"
    )


def _session(project, topic, at, resolved, attrs):
    unit_id = str(uuid4())
    fact = TopicSessionFact.no_workspace_objects.create(
        project=project,
        unit_id=unit_id,
        started_at=at,
        outcome="resolved" if resolved else "unresolved",
        attrs=attrs,
    )
    TopicAssignment.no_workspace_objects.create(
        project=project,
        lens="want",
        fact=fact,
        unit_id=unit_id,
        started_at=at,
        topic=topic,
    )


def _seed(project):
    """Two weeks of Reschedule: each day 20 English calls on m-old resolve
    18; 16 Spanish calls on m-new resolve 8 and 4 on m-old resolve 3. Every
    call ran prompt v1."""
    topic = _topic(project)
    for day in range(14):
        at = DAY + timedelta(days=day, hours=12)
        for i in range(20):
            _session(project, topic, at, i < 18, ENGLISH_OLD)
        for i in range(16):
            _session(project, topic, at, i < 8, SPANISH_NEW)
        for i in range(4):
            _session(project, topic, at, i < 3, SPANISH_OLD)
    return topic


def _metric(project, topic):
    return topic_series.resolve(
        project,
        {
            "type": topic_series.TYPE,
            "id": "resolution_rate",
            "topic_id": str(topic.pk),
        },
    )


@pytest.mark.django_db
def test_a_topic_group_comparison_runs_every_stage(
    observe_project, monkeypatch, auth_client, opened
):
    topic = _seed(observe_project)
    metric = _metric(observe_project, topic)
    monkeypatch.setattr(
        events,
        "collect",
        lambda *args, **kwargs: {"events": [], "sources": every_lane()},
    )
    monkeypatch.setattr(
        events,
        "recorded",
        lambda *args, **kwargs: {"events": [], "sources": []},
    )
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=explanations.request_for(
            metric,
            "Reschedule · Resolution rate",
            DAY,
            END,
            "day",
            groups.compare_part(),
            split=SPLIT,
        ),
    )
    pk = str(explanation.pk)
    now = END + timedelta(days=2)
    explanations.read_series(pk, now=now)
    for stage in (
        explanations.collect_events,
        explanations.compare_candidates,
        explanations.split_change,
        explanations.decide,
        explanations.summarise_behaviour,
    ):
        stage(pk)
    explanations.save(pk, now=now)
    saved = WhyExplanation.no_workspace_objects.get(pk=pk)
    assert saved.status == "completed"
    result = saved.result
    # The series is Spanish, with English as its reference line.
    assert [round(p["value"]) for p in result["series"]["points"]] == [55] * 14
    reference = result["series"]["reference"]
    assert reference["label"] == "English"
    assert [round(p["value"]) for p in reference["points"]] == [90] * 14
    assert reference["level"] == pytest.approx(90.0)
    assert result["change"]["onset"]["delta"] == pytest.approx(-35.0)
    assert result["compare_reason"] == explanations.GROUPS
    # The gap splits by model, the lane the groups share and differ in.
    assert result["decompose"]["segment_key"] == "attr:model"
    assert result["decompose"]["split"]["mix_part"] == pytest.approx(-32.0)
    assert result["verdict"]["kind"] == explain.CAUSE
    assert result["verdict"]["headline"] == (
        "Not the prompt. Spanish on Model m-new · 32 of 35 points"
    )
    assert result["waterfall"][0]["label"] == "English"
    assert result["waterfall"][-1]["label"] == "Spanish"
    # A gap between groups is not a change over time: no truth to check.
    assert saved.truth_status == UNKNOWN
    assert "change_journey" not in result
    assert explanations.recheck(saved, now=now) == UNKNOWN
    assert explanations.relane(pk) is False
    # The page reads both groups from the detail, as saved.
    detail = auth_client.get(f"/tracer/why/explanations/{pk}/")
    assert detail.status_code == 200, detail.content
    served = detail.json()["result"]
    assert served["request"]["compare"] == {"mode": groups.GROUPS}
    assert served["request"]["split"] == SPLIT
    assert served["result"]["series"]["reference"]["label"] == "English"
    assert served["result"]["change"]["groups"]["a"]["value"] == "Spanish"


@pytest.mark.django_db
def test_a_topic_group_reads_only_its_sessions(observe_project):
    topic = _seed(observe_project)
    metric = _metric(observe_project, topic)
    asked = {"split": SPLIT}
    english = groups.side_metric(metric, asked, "b")
    found = topic_series.build(observe_project, english, DAY, END, "day")
    assert [point["n"] for point in found["points"]] == [20] * 14
    assert [round(point["value"]) for point in found["points"]] == [90] * 14


def _seed_two(project, key, a, b, model=None):
    """Two weeks where each day 10 sessions with ``key`` = ``a`` resolve 8 and
    10 with ``key`` = ``b`` resolve 5, the attribute stored as given."""
    topic = _topic(project)
    for day in range(14):
        at = DAY + timedelta(days=day, hours=12)
        for i in range(10):
            extra = {"model": model} if model else {}
            _session(project, topic, at, i < 8, {key: a, **extra})
            _session(project, topic, at, i < 5, {key: b, **extra})
    return topic


def _side(project, topic, split, side):
    metric = groups.side_metric(_metric(project, topic), {"split": split}, side)
    return topic_series.build(project, metric, DAY, END, "day")["points"]


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("stored_a", "stored_b", "typed_a", "typed_b"),
    [
        (2, 1, "2", "1"),
        (True, False, "true", "false"),
        ("Spanish", "English", "spanish", "ENGLISH"),
        ("ÉTÉ", "HIVER", "ÉTÉ", "HIVER"),
        ("ÉTÉ", "HIVER", "été", "hiver"),
    ],
)
def test_a_topic_group_matches_its_value_as_text_ignoring_case(
    observe_project, stored_a, stored_b, typed_a, typed_b
):
    topic = _seed_two(observe_project, "tier", stored_a, stored_b)
    split = {"key": "attr:tier", "a": typed_a, "b": typed_b}
    a = _side(observe_project, topic, split, "a")
    b = _side(observe_project, topic, split, "b")
    assert [point["n"] for point in a] == [10] * 14
    assert [round(point["value"]) for point in a] == [80] * 14
    assert [point["n"] for point in b] == [10] * 14
    assert [round(point["value"]) for point in b] == [50] * 14


@pytest.mark.django_db
def test_lane_cells_reads_a_number_group(observe_project):
    topic = _seed_two(observe_project, "tier", 2, 1, model="m-1")
    metric = _metric(observe_project, topic)
    asked = {"split": {"key": "attr:tier", "a": "2", "b": "1"}}
    cells = groups.lane_cells(observe_project, metric, asked, (DAY, END), "model")
    n0, _, _, n1, _, _ = cells["m-1"]
    assert (n0, n1) == (140, 140)


# ---------------------------------------------------------------- the API


@pytest.fixture
def opened(monkeypatch, settings):
    """Insights, Topics and the explainer on, with no workflow started."""
    from tfc.capabilities import service
    from tfc.capabilities.service import CapabilityDecision
    from tracer.services.why import gate
    from tracer.views import why

    settings.TOPICS_LIVE = settings.TOPICS_TAB = settings.TOPICS_EXPLORE = True
    monkeypatch.setattr(service, "_configured", True)
    monkeypatch.setattr(
        service,
        "check",
        lambda feature_id, **_: CapabilityDecision(allowed=True, feature_id=feature_id),
    )
    monkeypatch.setattr(gate, "why_enabled", lambda request: True)
    monkeypatch.setattr(why, "_start", lambda row: None)
    monkeypatch.setattr(why, "_spend", lambda org: True)


def _body(project, metric, **changed):
    return {
        "project_id": str(project.id),
        "metric": metric,
        "bucket": "day",
        "start": DAY.isoformat(),
        "end": END.isoformat(),
        "compare": groups.GROUPS,
        "split": SPLIT,
        **changed,
    }


@pytest.mark.django_db
def test_a_group_comparison_can_be_asked_of_a_topic(
    auth_client, observe_project, opened
):
    topic = _topic(observe_project)
    metric = {
        "type": topic_series.TYPE,
        "id": "resolution_rate",
        "topic_id": str(topic.pk),
    }
    response = auth_client.post(
        "/tracer/why/explanations/", _body(observe_project, metric), format="json"
    )
    assert response.status_code == 200, response.data
    saved = WhyExplanation.no_workspace_objects.get(pk=response.json()["result"]["id"])
    assert saved.request["compare"] == {"mode": groups.GROUPS}
    assert saved.request["split"] == SPLIT
    # The same question while it runs joins the same run.
    again = auth_client.post(
        "/tracer/why/explanations/", _body(observe_project, metric), format="json"
    )
    assert again.json()["result"]["id"] == str(saved.pk)
    # A topic's sessions keep attributes, not service names.
    refused = auth_client.post(
        "/tracer/why/explanations/",
        _body(observe_project, metric, split={**SPLIT, "key": "service_name"}),
        format="json",
    )
    assert refused.status_code == 400


@pytest.mark.django_db
def test_a_group_comparison_names_two_different_groups(
    auth_client, observe_project, opened
):
    metric = {"type": "system_metric", "id": "error_rate"}
    ok = auth_client.post(
        "/tracer/why/explanations/", _body(observe_project, metric), format="json"
    )
    assert ok.status_code == 200, ok.data
    same_key = {"filters": [{"key": "attr:language", "op": "eq", "value": "Hindi"}]}
    for changed in (
        {"split": None},
        {"split": {**SPLIT, "b": "spanish"}},
        {"split": {**SPLIT, "a": 3}},
        {"split": {**SPLIT, "extra": "x"}},
        {"compare": explanations.AUTO},
        {"scope": same_key},
    ):
        body = _body(observe_project, metric, **changed)
        if changed.get("split", "") is None:
            body.pop("split")
        refused = auth_client.post("/tracer/why/explanations/", body, format="json")
        assert refused.status_code == 400, (changed, refused.data)
