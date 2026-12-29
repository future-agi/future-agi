"""A number over every topic, its change split by kind of request: the
split (``topic_mix``) adds up as Explore's "What moved" does, a new kind of
request that carries most of the change is the users verdict, and a whole
run over Topics' own rows names it."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.models.why import WhyExplanation
from tracer.services.why import (
    events,
    explain,
    explanations,
    lanes,
    topic_mix,
    topic_series,
)
from tracer.views import why as why_views

DAY = datetime(2025, 8, 1, tzinfo=UTC)
END = DAY + timedelta(days=14)
ONSET = DAY + timedelta(days=7)
CANCEL = "c-cancel"
MOSTLY_CANCEL = "Mostly a new kind of request: Cancel subscription"


def cells():
    """Refund status and Order status before and after, and Cancel
    subscription new after: 70% before, 60% after."""
    return {
        "a-refund": [100, 9000.0, 900000.0, 100, 8800.0, 880000.0],
        "b-order": [100, 5000.0, 500000.0, 80, 4000.0, 400000.0],
        CANCEL: [0, 0.0, 0.0, 50, 1000.0, 100000.0],
    }


NAMES = {"a-refund": "Refund status", "b-order": "Order status", CANCEL: "Cancel"}


def mixed():
    return topic_mix.mix_of(cells(), {**NAMES, CANCEL: "Cancel subscription"}, True)


def test_the_split_by_topic_adds_up_as_what_moved_does():
    found = mixed()
    mix = found["mix"]
    assert mix["before"] == pytest.approx(70.0)
    assert mix["after"] == pytest.approx(60.0)
    assert mix["delta"] == pytest.approx(-10.0)
    # The new topic carries w1 (r1 - before); the others their rate and mix.
    by_topic = {step["topic_id"]: step for step in mix["steps"]}
    assert by_topic[CANCEL]["d"] == pytest.approx(50 / 230 * (20 - 70))
    assert by_topic[CANCEL]["new"] is True
    assert by_topic["b-order"]["new"] is False
    assert mix["new_part"] == pytest.approx(50 / 230 * (20 - 70))
    assert mix["same_part"] == pytest.approx(-10.0 - mix["new_part"])
    assert mix["counterfactual"] == pytest.approx(60.0 - mix["new_part"])
    total = sum(step["d"] for step in mix["steps"]) + mix["rest"]
    assert total == pytest.approx(mix["delta"])
    # The shown steps add up to the shown change.
    shown = sum(step["d_display"] for step in mix["steps"]) + mix["rest_display"]
    assert shown == pytest.approx(mix["delta_display"])
    # Largest first.
    assert [step["topic_id"] for step in mix["steps"]][0] == CANCEL
    assert mix["new_topics"][0]["topic_id"] == CANCEL
    shares = {row["topic_id"]: row for row in mix["shares"]}
    assert shares[CANCEL]["before"] == 0
    assert shares[CANCEL]["after"] == pytest.approx(100 * 50 / 230)
    # The split's rows are named by topic, and say which one is new.
    rows = {row["topic_id"]: row for row in found["split"]["segments"]}
    assert rows[CANCEL]["key"] == "Cancel subscription"
    assert rows[CANCEL]["new"] is True


def test_a_new_kind_of_request_leads_which_requests_however_small():
    """The new request the verdict names is the design's first share row
    ("Cancel subscription 0% → 6%"), even when five larger topics would
    otherwise fold it into Other."""
    big = {f"t{i}": [100, 7000.0, 700000.0, 100, 7000.0, 700000.0] for i in range(6)}
    found = topic_mix.mix_of(
        {**big, CANCEL: [0, 0.0, 0.0, 30, 600.0, 60000.0]},
        {**{key: key.upper() for key in big}, CANCEL: "Cancel subscription"},
        True,
    )
    shares = found["mix"]["shares"]
    assert shares[0]["topic_id"] == CANCEL and shares[0]["new"] is True
    assert shares[0]["before"] == 0
    assert shares[0]["after"] == pytest.approx(100 * 30 / 630)
    assert len(shares) == topic_mix.MAX_SHARES + 1
    assert shares[-1]["name"] == topic_mix.OTHER_TOPICS


def test_unassigned_sessions_are_never_a_new_kind_of_request():
    found = topic_mix.mix_of({**cells(), None: [0, 0.0, 0.0, 30, 0.0, 0.0]}, NAMES)
    assert all(row["topic_id"] is not None for row in found["mix"]["new_topics"])
    assert all(step["topic_id"] is not None for step in found["mix"]["steps"])


def test_a_side_with_no_session_has_no_mix():
    found = topic_mix.mix_of({CANCEL: [0, 0.0, 0.0, 50, 1000.0, 100000.0]}, NAMES)
    assert found["mix"] is None


def change(delta=-10.0, before=70.0):
    return {
        "onset": {"t": ONSET, "direction": "down", "delta": delta, "p": 1e-6},
        "segments": [
            {"start": DAY, "end": ONSET - timedelta(days=1), "mean": before},
            {"start": ONSET, "end": END, "mean": before + delta},
        ],
        "normal_band": {"lo": None, "hi": None, "method": "none"},
        "is_noise": False,
    }


def every_lane():
    return lanes.source_states(dict.fromkeys(lanes.LANES, "from fixtures"))


def new_request(at=ONSET - timedelta(hours=2), topic=CANCEL):
    return lanes.event(
        "traffic", topic, at, "Cancel subscription", "from Topics", topic
    )


def test_a_new_kind_of_request_that_carries_the_change_is_the_users_verdict():
    found = mixed()
    traffic = new_request()
    result = explain.explain(
        change(),
        every_lane(),
        [traffic],
        {},
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix=found["mix"],
    )
    assert result["family"] == explain.USERS
    assert result["verdict"]["kind"] == explain.MIX
    # Named with its points as a cause is; the page writes "New request: ".
    assert result["verdict"]["headline"] == "Cancel subscription · 10.9 of 10 points"
    assert result["verdict"]["sentence"].startswith(
        f"{MOSTLY_CANCEL} (10.9 of 10 points)."
    )
    assert result["cause_event_id"] == traffic["id"]
    assert result["confidence"] == explain.LIKELY
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["traffic"] == explain.CAUSE
    checks = {check["id"]: check for check in result["checks"]}
    assert checks["timing"]["state"] == explain.PASS
    assert checks["same_days"]["label"] == explain.USERS_CHECK
    assert checks["same_days"]["state"] == explain.PASS
    assert checks["same_days"]["text"].startswith("New topics -10.9 points")
    assert checks["replay"]["state"] == explain.NOT_APPLICABLE
    # The waterfall is the split by topic, from before to after.
    steps = result["waterfall"]
    assert steps[0]["value"] == pytest.approx(70.0)
    assert steps[-1]["value"] == pytest.approx(60.0)
    moved = sum(step["d"] for step in steps[1:-1])
    assert steps[0]["value"] + moved == pytest.approx(steps[-1]["value"])
    cause = [step for step in steps if step.get("event_id") == traffic["id"]]
    assert cause and cause[0]["topic_id"] == CANCEL and cause[0]["new"] is True
    assert steps[-2]["label"] == explain.OTHER_TOPICS
    assert result["odds"] is None


def test_about_half_reads_so():
    found = mixed()
    mix = {**found["mix"], "new_topics": [{"topic_id": CANCEL, "d": -4.5}]}
    result = explain.explain(
        change(),
        every_lane(),
        [new_request()],
        {},
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix=mix,
    )
    assert result["verdict"]["sentence"].startswith(
        "About half is a new kind of request: Cancel subscription (4.5 of 10"
    )
    assert len(result["verdict"]["headline"].split()) <= explain.HEADLINE_WORDS


def test_the_users_verdict_writes_rate_points_at_one_decimal():
    """The design writes the split at one decimal ("2.5 of 4.4 points"),
    as the page draws its bars, never three significant digits: 2.98 of
    5.11 points reads "3 of 5.1"."""
    event = new_request()
    users = {"event": event, "d": -2.98, "share": 0.58, "total": -5.11}
    mix = {"delta": -5.11, "steps": [], "same_part": -2.13}
    verdict = explain._users_verdict(users, mix, [], "%")
    assert verdict["headline"] == "Cancel subscription · 3 of 5.1 points"
    assert verdict["sentence"] == (
        f"{MOSTLY_CANCEL} (3 of 5.1 points). Existing topics moved it -2.1 points."
    )
    checks = explain._users_checks(
        users, {"new_part": -2.98, "same_part": -2.13}, ONSET, "resolution rate", "%"
    )
    same_days = next(check for check in checks if check["id"] == "same_days")
    assert same_days["text"] == "New topics -3 points, existing topics -2.1 points."
    # Half up, and nothing left of a part that rounds to 0.
    assert explain._tenths(0.25) == "0.3"
    assert explain._tenths(-0.04, True) == "0"


def test_a_small_new_kind_of_request_is_not_the_verdict():
    found = mixed()
    mix = {**found["mix"], "new_topics": [{"topic_id": CANCEL, "d": -2.0}]}
    result = explain.explain(
        change(),
        every_lane(),
        [new_request()],
        {},
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix=mix,
    )
    assert result["verdict"]["kind"] != explain.MIX
    assert result["family"] != explain.USERS


def test_a_new_topic_no_change_names_is_not_the_verdict():
    result = explain.explain(
        change(),
        every_lane(),
        [new_request(topic="another")],
        {},
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix=mixed()["mix"],
    )
    assert result["verdict"]["kind"] != explain.MIX


def test_a_new_kind_of_request_that_landed_after_the_onset_is_not_the_verdict():
    result = explain.explain(
        change(),
        every_lane(),
        [new_request(at=ONSET + timedelta(days=2))],
        {},
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix=mixed()["mix"],
    )
    assert result["verdict"]["kind"] != explain.MIX


def test_a_measured_agent_change_that_carries_more_stays_the_cause():
    prompt = lanes.event("prompt", "v2", ONSET - timedelta(hours=3), "Prompt v2.4", "x")
    comparisons = {
        prompt["id"]: {
            "with": {"value": 50.0, "n": 900},
            "without": {"value": 70.0, "n": 100},
            "effect": -20.0,
            "p": 1e-9,
            "share": 0.9,
            "balance": {"balanced": True},
        }
    }
    # About half the change, but less than the prompt version's part.
    mix = {**mixed()["mix"], "new_topics": [{"topic_id": CANCEL, "d": -9.0}]}
    result = explain.explain(
        change(-20.0),
        every_lane(),
        [prompt, new_request()],
        comparisons,
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix={**mix, "delta": -20.0},
    )
    assert result["verdict"]["kind"] == explain.CAUSE
    assert result["cause_event_id"] == prompt["id"]


def test_a_measured_agent_change_stays_a_part_beside_the_new_request():
    prompt = lanes.event("prompt", "v2", ONSET - timedelta(hours=3), "Prompt v2.4", "x")
    comparisons = {
        prompt["id"]: {
            "with": {"value": 66.0, "n": 500},
            "without": {"value": 70.0, "n": 500},
            "effect": -4.0,
            "p": 1e-9,
            "share": 0.5,
            "balance": {"balanced": True},
        }
    }
    traffic = new_request()
    result = explain.explain(
        change(),
        every_lane(),
        [prompt, traffic],
        comparisons,
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix=mixed()["mix"],
    )
    assert result["verdict"]["kind"] == explain.MIX
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["prompt"] == explain.PARTLY
    assert states["traffic"] == explain.CAUSE
    assert "The rest is mostly Prompt v2.4." in result["verdict"]["sentence"]


def test_unmeasured_overlapping_changes_stay_open_leads_under_mix_verdict():
    prompt = lanes.event("prompt", "v2", ONSET - timedelta(hours=3), "Prompt v2.4", "x")
    model = lanes.event(
        "model", "gpt-5", ONSET - timedelta(hours=3, minutes=20), "gpt-5", "x"
    )
    traffic = new_request()
    result = explain.explain(
        change(),
        every_lane(),
        [prompt, model, traffic],
        {},
        bucket="day",
        metric="resolution rate",
        unit="%",
        mix=mixed()["mix"],
    )
    assert result["verdict"]["kind"] == explain.MIX
    states = {row["source"]: row["state"] for row in result["sources"]}
    assert states["traffic"] == explain.CAUSE
    assert states["prompt"] == explain.NOT_TESTED
    assert states["model"] == explain.NOT_TESTED
    assert "Prompt v2.4" not in result["verdict"]["sentence"]
    assert "gpt-5" not in result["verdict"]["sentence"]


# ---------------------------------------------------------------- the reads


def _topics(project):
    TopicConfig.no_workspace_objects.create(
        project=project, status="live", enabled=True
    )
    return {
        name: Topic.no_workspace_objects.create(project=project, lens="want", name=name)
        for name in ("Refund status", "Order status", "Cancel subscription")
    }


def _session(project, topic, at, resolved):
    unit_id = str(uuid4())
    fact = TopicSessionFact.no_workspace_objects.create(
        project=project,
        unit_id=unit_id,
        started_at=at,
        outcome="resolved" if resolved else "unresolved",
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
    """Two weeks: Refund status resolves 9 in 10 and Order status 5 in 10
    every day; Cancel subscription comes in from the second week and
    resolves 1 in 10. 70% falls to 50%."""
    topics = _topics(project)
    for day in range(14):
        at = DAY + timedelta(days=day, hours=12)
        for i in range(10):
            _session(project, topics["Refund status"], at, i < 9)
            _session(project, topics["Order status"], at, i < 5)
            if day >= 7:
                _session(project, topics["Cancel subscription"], at, i < 1)
    return topics


def _all_topics(project):
    return topic_series.resolve(
        project,
        {"type": topic_series.TYPE, "id": "resolution_rate", "lens": "want"},
    )


@pytest.mark.django_db
def test_every_topic_of_a_lens_resolves_to_all_topics(observe_project):
    _topics(observe_project)
    metric = _all_topics(observe_project)
    assert metric["name"] == topic_series.ALL_TOPICS
    assert metric["lens"] == "want"
    assert not metric.get("topic_id")
    assert topic_series.is_all_topics(metric)
    wrong = {"type": topic_series.TYPE, "id": "resolution_rate", "lens": "nope"}
    assert topic_series.resolve(observe_project, wrong) is None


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


@pytest.mark.django_db
def test_the_split_api_splits_every_topic_by_its_topics(
    auth_client, observe_project, opened
):
    topics = _seed(observe_project)
    every = {"type": topic_series.TYPE, "id": "resolution_rate", "lens": "want"}
    body = {
        "project_id": str(observe_project.id),
        "metric": every,
        "before": {"start": DAY.isoformat(), "end": ONSET.isoformat()},
        "after": {"start": ONSET.isoformat(), "end": END.isoformat()},
        "segment_key": topic_mix.SEGMENT_KEY,
    }
    response = auth_client.post("/tracer/why/decompose/", body, format="json")
    assert response.status_code == 200, response.data
    found = response.json()["result"]
    assert found["delta"] == pytest.approx(-20.0)
    assert found["mix"]["new_part"] == pytest.approx(-20.0)
    rows = {row["key"]: row for row in found["segments"] if row["kind"] == "value"}
    assert rows["Cancel subscription"]["new"] is True
    # A topic measure over all topics splits by topic only, only it splits by
    # topic, and one topic's measure has no topics to split by: each is
    # refused in plain words.
    one = str(topics["Refund status"].pk)
    for changed, words in (
        ({"segment_key": "attr:channel"}, why_views.ALL_TOPICS_SPLIT),
        (
            {"metric": {"type": "system_metric", "id": "error_rate"}},
            why_views.TOPIC_SPLIT_ONLY,
        ),
        ({"metric": {**every, "topic_id": one}}, why_views.ONE_TOPIC_SPLIT),
    ):
        refused = auth_client.post(
            "/tracer/why/decompose/", {**body, **changed}, format="json"
        )
        assert refused.status_code == 400, refused.data
        assert words.encode() in refused.content


@pytest.mark.django_db
def test_an_explanation_of_every_topic_can_be_asked(
    auth_client, observe_project, opened
):
    _topics(observe_project)
    body = {
        "project_id": str(observe_project.id),
        "metric": {"type": topic_series.TYPE, "id": "resolution_rate", "lens": "want"},
        "bucket": "day",
        "start": DAY.isoformat(),
        "end": END.isoformat(),
    }
    response = auth_client.post("/tracer/why/explanations/", body, format="json")
    assert response.status_code == 200, response.data
    saved = WhyExplanation.no_workspace_objects.get(pk=response.json()["result"]["id"])
    assert saved.request["label"] == "All topics · Resolution rate"
    assert saved.request["scope"] == {"lens": "want", "name": topic_series.ALL_TOPICS}
    # Neither a lens alone without a measure, nor a lens Topics lacks.
    for metric in (
        {"type": topic_series.TYPE, "lens": "want"},
        {"type": topic_series.TYPE, "id": "resolution_rate", "lens": "nope"},
    ):
        refused = auth_client.post(
            "/tracer/why/explanations/", {**body, "metric": metric}, format="json"
        )
        assert refused.status_code in (400, 404)


@pytest.mark.django_db
def test_all_topics_reads_every_session(observe_project):
    _seed(observe_project)
    metric = _all_topics(observe_project)
    points = topic_series.build(observe_project, metric, DAY, END, "day")["points"]
    assert [round(point["value"]) for point in points] == [70] * 7 + [50] * 7
    assert [point["n"] for point in points] == [20] * 7 + [30] * 7


@pytest.mark.django_db
def test_the_split_by_topic_reads_the_lens_in_one_read(
    observe_project, django_assert_max_num_queries
):
    topics = _seed(observe_project)
    metric = _all_topics(observe_project)
    with django_assert_max_num_queries(4):
        found = topic_mix.split(observe_project, metric, (DAY, ONSET), (ONSET, END))
    mix = found["mix"]
    assert found["segment_key"] == topic_mix.SEGMENT_KEY
    assert mix["delta"] == pytest.approx(-20.0)
    cancel = str(topics["Cancel subscription"].pk)
    assert mix["new_topics"][0]["topic_id"] == cancel
    assert mix["new_part"] == pytest.approx(-20.0)
    assert mix["counterfactual"] == pytest.approx(70.0)


@pytest.mark.django_db
def test_a_run_over_all_topics_names_the_new_kind_of_request(
    observe_project, monkeypatch
):
    topics = _seed(observe_project)
    cancel = topics["Cancel subscription"]
    metric = _all_topics(observe_project)
    traffic = {
        **lanes.event(
            "traffic", str(cancel.pk), ONSET, cancel.name, "from Topics", str(cancel.pk)
        ),
        "diff": {"topic_id": str(cancel.pk), "lens": "want", "new": True},
    }
    monkeypatch.setattr(
        events,
        "collect",
        lambda *args, **kwargs: {"events": [traffic], "sources": every_lane()},
    )
    explanation = WhyExplanation.no_workspace_objects.create(
        project=observe_project,
        organization_id=observe_project.organization_id,
        workspace_id=observe_project.workspace_id,
        request=explanations.request_for(
            metric, "All topics · Resolution rate", DAY, END, "day", split_at=ONSET
        ),
    )
    pk = str(explanation.pk)
    explanations.read_series(pk, now=END + timedelta(days=2))
    for stage in (
        explanations.collect_events,
        explanations.compare_candidates,
        explanations.split_change,
        explanations.decide,
        explanations.summarise_behaviour,
    ):
        stage(pk)
    explanations.save(pk, now=END + timedelta(days=2))
    saved = WhyExplanation.no_workspace_objects.get(pk=pk)
    assert saved.status == "completed"
    assert saved.request["scope"]["name"] == topic_series.ALL_TOPICS
    result = saved.result
    assert result["decompose"]["segment_key"] == topic_mix.SEGMENT_KEY
    assert result["verdict"]["kind"] == explain.MIX
    assert result["family"] == explain.USERS
    assert result["cause_event_id"] == traffic["id"]
    assert result["verdict"]["headline"] == "Cancel subscription · 20 of 20 points"
    assert result["verdict"]["sentence"].startswith(MOSTLY_CANCEL)
