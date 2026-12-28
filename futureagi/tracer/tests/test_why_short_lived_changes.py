"""What a change explains of the move it caused, whatever came after it.

A topic's sessions, a few every hour, run one model after another, and the
question is asked days later, read and decided as a run reads and decides it:
a model taken back after two and a half days, or followed by another, good or
bad, is named with nearly the whole move on whatever day the question is
asked, also when the return is recorded as a release or comes through another
provider, and so is a prompt version or a release at whatever hour it ships; a
switch on a Friday is not ruled out by a weekend with no session of its own;
one that a third version replaced before the number moved gets no part of the
move; and a question that sets two weeks apart counts the whole second."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import connection

from model_hub.models.run_prompt import PromptTemplate, PromptVersion
from tracer.models.topics import Topic, TopicAssignment, TopicConfig, TopicSessionFact
from tracer.models.why import ChangeMarker, WhyExplanation
from tracer.services.clickhouse.v2.query_builders import why_compare
from tracer.services.why import compare, explain, explanations, lanes, topic_series
from tracer.services.why.collectors import agent as agent_lane
from tracer.services.why.collectors import model as model_lane

pytestmark = pytest.mark.django_db

# A Monday.
START = datetime(2026, 11, 2, tzinfo=UTC)
HOURLY = 20
# The change ships at 06:00 on the second Monday and is gone at 18:00 on the
# Wednesday.
SHIPPED = 7 * 24 + 6
GONE = 9 * 24 + 18
OLD, NEW = "gpt-4o", "gpt-5.1"
VERSIONS = ("v1", "v2", "v3")
RELEASES = ("Agent 1.8", "Agent 1.9")
# What a session keeps each lane's value under.
KEYS = {"prompt": "prompt_version", "agent": "service_version", "model": "model"}


def _hour(offset):
    return START + timedelta(hours=offset)


def _one_after_another(*runs):
    """``ran`` for ``_topic``: HOURLY sessions an hour on whichever of ``runs``,
    ``(first hour, value)``, started last."""

    def ran(hour):
        return [([value for first, value in runs if first <= hour][-1], HOURLY)]

    return ran


def _topic(project, key, ran, passing, days=14, lost=lambda hour: 0):
    """The resolution rate of a topic, as a question reads it. ``ran(hour)``
    gives the sessions of an hour, ``[(value, sessions)]``: each keeps its
    value under ``key``, and about ``passing[value]`` in HOURLY of them
    resolve, one more on some hours, as no two days are quite alike, and
    ``lost(hour)`` fewer whatever they ran."""
    TopicConfig.no_workspace_objects.get_or_create(
        project=project, defaults={"status": "live", "enabled": True}
    )
    name = f"Refunds {uuid4()}"
    topic = Topic.no_workspace_objects.create(project=project, lens="want", name=name)
    facts = []
    for hour in range(days * 24):
        off = (hour * 7 + hour // 24) % 5 // 3 - lost(hour)
        for value, sessions in ran(hour):
            resolved = (passing[value] + off) * sessions / HOURLY
            facts += [
                TopicSessionFact(
                    project=project,
                    unit_id=str(uuid4()),
                    started_at=_hour(hour) + timedelta(minutes=i),
                    outcome="resolved" if i < resolved else "unresolved",
                    attrs={key: value},
                )
                for i in range(sessions)
            ]
    TopicSessionFact.no_workspace_objects.bulk_create(facts, batch_size=2000)
    TopicAssignment.no_workspace_objects.bulk_create(
        [
            TopicAssignment(
                project=project,
                lens="want",
                fact=fact,
                unit_id=fact.unit_id,
                started_at=fact.started_at,
                topic=topic,
            )
            for fact in facts
        ],
        batch_size=2000,
    )
    # Without fresh statistics the planner joins a topic's sessions to its
    # assignments row by row.
    with connection.cursor() as cursor:
        for model in (TopicSessionFact, TopicAssignment):
            table = connection.ops.quote_name(model._meta.db_table)
            cursor.execute(f"ANALYZE {table}")
    asked = {
        "type": topic_series.TYPE,
        "id": "resolution_rate",
        "topic_id": str(topic.pk),
        "lens": "want",
    }
    return topic_series.resolve(project, asked)


def _models(ran, days, served=lambda hour: "openai"):
    """The model lane's events over the first ``days``, read off the hours as
    it reads the spans, each hour's models from the provider ``served`` it."""
    rows = [
        {"hour": _hour(hour), "provider": served(hour), "model": value, "n": sessions}
        for hour in range(days * 24)
        for value, sessions in ran(hour)
    ]
    return model_lane._changes(rows, START)


def _versions(organization, user, workspace):
    """Three versions of one prompt, each one's id by its name."""
    template = PromptTemplate.objects.create(
        name="Support", organization=organization, workspace=workspace, created_by=user
    )
    return {
        version: str(
            PromptVersion.objects.create(
                original_template=template, template_version=version
            ).id
        )
        for version in VERSIONS
    }


def _shipped(lane, refs, version, hour):
    """The event of a prompt version (its ids in ``refs``) or of a release
    named ``version``, as its lane reads it off the spans."""
    at = _hour(hour)
    if lane == "prompt":
        ref = refs[version]
        return lanes.event(lane, ref, at, f"Prompt {version}", "from Prompts", ref)
    name = f"version:{version}"
    return lanes.event(lane, name, at, version, agent_lane.FROM_SPANS, version)


def _rolled_back(project, sent, shipped, gone):
    """The release markers of the second of RELEASES and of going back to the
    first: the page's own (``sent`` "from the page") says it is a rollback, a
    deploy's does not."""
    old, new = RELEASES
    rollback = {"kind_note": "rollback", "previous": new, "current": old}
    by_page = sent == "from the page"
    for name, hour, source, notes in (
        (new, shipped, "api", {"previous": old, "current": new}),
        (old, gone, "ui" if by_page else "api", rollback if by_page else {}),
    ):
        ChangeMarker.no_workspace_objects.create(
            project=project,
            organization_id=project.organization_id,
            workspace_id=project.workspace_id,
            kind="release",
            name=name,
            at=_hour(hour),
            source=source,
            metadata=notes,
        )


def _asked(project, metric, lane, found, days, bucket="day", **asked):
    """The question asked at the end of ``days``, read, compared and decided."""
    end = _hour(days * 24)
    explanation = WhyExplanation.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        request=explanations.request_for(
            metric, "Refunds · Resolution rate", START, end, bucket, **asked
        ),
    )
    explanations.read_series(str(explanation.pk), now=end)
    explanation.refresh_from_db()
    sources = lanes.source_states({lane: "from spans"})
    explanation.result.update(explanations.plain({"events": found, "lanes": sources}))
    explanation.save(update_fields=["result"])
    explanations.compare_candidates(str(explanation.pk))
    explanations.decide(str(explanation.pk))
    explanation.refresh_from_db()
    return explanation.result


def _explained(result, event):
    """How much of the move ``event`` explains, from 0 to 1."""
    steps = [
        step for step in result["waterfall"] if step.get("event_id") == event["id"]
    ]
    return sum(step["d"] for step in steps) / result["change"]["onset"]["delta"]


@pytest.mark.parametrize(
    ("then", "passing"),
    [(OLD, 18), ("gpt-5.2", 18), ("gpt-5.2", 12)],
    ids=["taken back", "followed by a good one", "followed by as bad a one"],
)
def test_a_model_of_two_days_is_named_with_the_whole_move_on_any_day(
    observe_project, then, passing
):
    ran = _one_after_another((0, OLD), (SHIPPED, NEW), (GONE, then))
    rates = {OLD: 18, NEW: 12, then: passing}
    metric = _topic(observe_project, "model", ran, rates)
    told = {}
    for bucket in ("hour", "day"):
        for days in range(10, 15):
            found = _models(ran, days)
            switch = found[0]
            assert switch["at"] == _hour(SHIPPED)
            assert switch["diff"]["replaces"] == f"openai/{OLD}"
            result = _asked(observe_project, metric, "model", found, days, bucket)
            onset = result["change"]["onset"]
            # Read by the day, a drop of three days that came back is no
            # lasting change, so there is nothing to explain.
            if onset is None and bucket == "day":
                continue
            told[bucket, days] = (
                onset["direction"],
                result["cause_event_id"] == switch["id"],
                round(_explained(result, switch), 2),
            )
    # Every day by the hour, and by the day at least before it came back.
    assert {("hour", days) for days in range(10, 15)} | {("day", 10)} <= set(told)
    assert {(way, named) for way, named, _ in told.values()} == {("down", True)}, told
    assert min(part for _, _, part in told.values()) >= 0.9, told


@pytest.mark.parametrize("sent", ["from the page", "by a deploy"])
def test_a_release_rolled_back_is_named_once_the_rollback_is_recorded(
    observe_project, sent
):
    """The team goes back to Agent 1.8 after two and a half days of 1.9, and
    the release marker of the rollback is named for 1.8: the page's own says
    it is a rollback, one that a pipeline sends for each deploy does not."""
    old, new = RELEASES
    ran = _one_after_another((0, old), (SHIPPED, new), (GONE, old))
    metric = _topic(observe_project, "service_version", ran, {old: 18, new: 12})
    _rolled_back(observe_project, sent, SHIPPED, GONE)
    told = {}
    for days in range(10, 15):
        _, found = agent_lane.collect(observe_project, START, _hour(days * 24), None)
        assert [event["label"] for event in found] == [new, old]
        result = _asked(observe_project, metric, "agent", found, days, "hour")
        compared = result["comparisons"][found[0]["id"]]
        told[days] = (
            result["cause_event_id"] == found[0]["id"],
            round(_explained(result, found[0]), 2),
            round(compared["effect"] or 0),
        )
    assert {named for named, _, _ in told.values()} == {True}, told
    assert min(part for _, part, _ in told.values()) >= 0.9, told
    assert {gap for _, _, gap in told.values()} == {-30}, told


@pytest.mark.parametrize("sent", ["from the page", "by a deploy"])
def test_a_release_rolled_back_within_hours_is_not_all_of_a_worse_week(
    observe_project, sent
):
    """Agent 1.9 ran for four hours of the Monday before the team went back to
    1.8, and a tool fails from that evening on. Read by the day the drop
    starts on the Monday, and 1.9 held 4 of the week's 168 hours: the time of
    the rollback cuts the week no shorter, however it was recorded."""
    old, new = RELEASES
    shipped, gone = 7 * 24 + 10, 7 * 24 + 14
    ran = _one_after_another((0, old), (shipped, new), (gone, old))
    metric = _topic(
        observe_project,
        "service_version",
        ran,
        {old: 18, new: 12},
        lost=lambda hour: 3 if hour >= 7 * 24 + 17 else 0,
    )
    _rolled_back(observe_project, sent, shipped, gone)
    _, found = agent_lane.collect(observe_project, START, _hour(14 * 24), None)
    result = _asked(observe_project, metric, "agent", found, 14)
    assert result["change"]["onset"]["t"] == _hour(7 * 24).isoformat()
    held = result["comparisons"][found[0]["id"]]["later_share"]
    assert held == pytest.approx(4 / 168)
    assert result["cause_event_id"] is None
    assert 0 < _explained(result, found[0]) < 0.1


def test_a_model_gone_back_to_through_another_provider_keeps_the_comparison(
    observe_project,
):
    """gpt-4o answers again after two and a half days, now served by Azure: the
    model lane reads a new model, and the sessions read the old one."""
    ran = _one_after_another((0, OLD), (SHIPPED, NEW), (GONE, OLD))
    metric = _topic(observe_project, "model", ran, {OLD: 18, NEW: 12})
    told = {}
    for days in range(10, 15):
        found = _models(ran, days, lambda hour: "azure" if hour >= GONE else "openai")
        switch, back = found
        assert back["ref"] == f"azure/{OLD}" and not model_lane.is_return(back)
        result = _asked(observe_project, metric, "model", found, days, "hour")
        told[days] = (
            result["cause_event_id"] == switch["id"],
            round(_explained(result, switch), 2),
        )
    assert {named for named, _ in told.values()} == {True}, told
    assert min(part for _, part in told.values()) >= 0.9, told


def test_what_ran_before_a_change_is_not_first_seen_after_it():
    """A return is known by what recorded it, by an earlier change of the same
    name, or by the model the change took the place of; a model's name counts
    without its provider."""

    def release(name, hour, **notes):
        event = lanes.event(
            "agent", name, _hour(hour), name, agent_lane.FROM_MARKERS, name
        )
        return {**event, "metadata": notes}

    def model(ref, hour, **diff):
        event = lanes.event("model", ref, _hour(hour), ref, "from spans", ref)
        return {**event, "diff": {**diff, "model": ref} if diff else None}

    def first_seen(event, *lane):
        return [other["label"] for other in explanations._first_seen(event, lane)]

    shipped = release("Agent 1.9", 10)
    later = [release("Agent 1.8", 20), release("Agent 2.0", 30)]
    assert first_seen(shipped, *later) == ["Agent 1.8", "Agent 2.0"]
    assert first_seen(shipped, release("Agent 1.8", 1), *later) == ["Agent 2.0"]
    rolled_back = release("Agent 1.8", 20, kind_note="rollback")
    assert first_seen(shipped, rolled_back, later[1]) == ["Agent 2.0"]

    switch = model("openai/gpt-5.1", 10, replaces="openai/gpt-4o")
    azure, newer = model("azure/gpt-4o", 20), model("openai/gpt-5.2", 30)
    assert first_seen(switch, azure, newer) == ["openai/gpt-5.2"]
    back = model("openai/gpt-4.1", 20, change=model_lane.BACK)
    assert first_seen(switch, back, newer) == ["openai/gpt-5.2"]
    # A model an earlier change of the lane replaced ran before this one too.
    before = model("openai/gpt-4o", 1, replaces="openai/gpt-4.1")
    assert first_seen(switch, before, model("azure/gpt-4.1", 20), newer) == [
        "openai/gpt-5.2"
    ]


@pytest.mark.parametrize("lane", ["prompt", "agent"])
def test_a_version_or_a_release_is_credited_alike_at_whatever_hour_it_ships(
    observe_project, organization, user, workspace, lane
):
    """A prompt version and a release reach every session at once, at 01:00 or
    at 18:00, and hold for a week or are followed the next day by another as
    bad: each is named with nearly the whole move, as a model is."""
    refs = _versions(organization, user, workspace)

    def shipped(version, hour):
        return _shipped(lane, refs, version, hour)

    key = KEYS[lane]
    told = {}
    for hour in (1, 18):
        first = 7 * 24 + hour
        for followed in (False, True):
            runs = [(0, "v1"), (first, "v2")]
            runs += [(first + 24, "v3")] if followed else []
            ran = _one_after_another(*runs)
            metric = _topic(observe_project, key, ran, {"v1": 18, "v2": 12, "v3": 12})
            found = [shipped(version, at) for at, version in runs[1:]]
            result = _asked(observe_project, metric, lane, found, 14, "hour")
            told[hour, followed] = (
                result["cause_event_id"] == found[0]["id"],
                round(_explained(result, found[0]), 2),
            )
    assert {named for named, _ in told.values()} == {True}, told
    assert min(part for _, part in told.values()) >= 0.9, told


def test_a_model_that_reaches_a_few_more_each_day_is_all_of_what_moved(
    observe_project,
):
    """A quarter of the sessions the first day, half the second, then all of
    them; and one that stays at a quarter, whose move is a quarter as big."""

    def ran(reached):
        def sessions(hour):
            day = max(0, (hour - SHIPPED) // 24)
            new = 0 if hour < SHIPPED else reached[min(day, len(reached) - 1)]
            return [(OLD, HOURLY - new)] * (new < HOURLY) + [(NEW, new)] * (new > 0)

        return sessions

    for reached in ((5, 10, HOURLY), (5,)):
        rollout = ran(reached)
        metric = _topic(observe_project, "model", rollout, {OLD: 20, NEW: 8})
        found = [event for event in _models(rollout, 14) if event["ref"].endswith(NEW)]
        result = _asked(observe_project, metric, "model", found, 14, "hour")
        assert result["cause_event_id"] == found[0]["id"], reached
        assert _explained(result, found[0]) >= 0.9, reached


def test_a_weekend_without_the_agent_does_not_rule_out_a_switch_on_friday(
    observe_project,
):
    """The agent works on weekdays; another one's job runs every night, on a
    model of its own. Asked on the Monday, the days after the switch hold
    only that job."""
    friday = 11 * 24
    job = "gpt-4o-mini"

    def ran(hour):
        at = _hour(hour)
        agent = OLD if hour < friday + 6 else NEW
        works = [(agent, HOURLY)] if at.weekday() < 5 else []
        return works + ([(job, 10)] if at.hour == 2 else [])

    metric = _topic(observe_project, "model", ran, {OLD: 18, NEW: 12, job: 18})
    found = _models(ran, 14)
    [switch] = [event for event in found if model_lane.replaced(event)]
    assert switch["at"] == _hour(friday + 6)
    result = _asked(observe_project, metric, "model", found, 14, "hour")
    assert result["change"]["onset"]["direction"] == "down"
    assert result["cause_event_id"] == switch["id"]
    assert _explained(result, switch) >= 0.9


@pytest.mark.parametrize("asked", ["the two weeks", "the drop"])
@pytest.mark.parametrize("ran_by", ["model", "older model", "prompt", "agent"])
def test_a_change_replaced_before_the_number_moved_gets_no_part_of_it(
    observe_project, organization, user, workspace, ran_by, asked
):
    """A worse version ships on the Friday and a third, as good as the first
    or an older one used again, takes its place on the Sunday. A tool fails
    from the Monday on, when neither the worse one nor the one it replaced
    runs: the worse one held none of that week, which is not the same as not
    read."""
    lane = ran_by.split()[-1]
    monday, shipped, replaced = 7 * 24, 4 * 24 + 6, 6 * 24
    first, worse, third = (OLD, NEW, "gpt-5.2") if lane == "model" else VERSIONS
    runs = [(0, first), (shipped, worse), (replaced, third)]
    if ran_by == "older model":
        third = "gpt-4.1"
        runs = [(0, third), (24, first), (shipped, worse), (replaced, third)]
    ran = _one_after_another(*runs)
    metric = _topic(
        observe_project,
        KEYS[lane],
        ran,
        {first: 18, worse: 14, third: 18},
        lost=lambda hour: 5 if hour >= monday else 0,
    )
    if lane == "model":
        found = _models(ran, 14)
    else:
        refs = _versions(organization, user, workspace)
        found = [_shipped(lane, refs, version, at) for at, version in runs[1:]]
    [change] = [event for event in found if event["at"] == _hour(shipped)]
    split = {"split_at": _hour(monday)} if asked == "the two weeks" else {}
    result = _asked(observe_project, metric, lane, found, 14, "hour", **split)
    onset = result["change"]["onset"]
    assert (onset["t"], onset["direction"]) == (_hour(monday).isoformat(), "down")
    compared = result["comparisons"][change["id"]]
    assert round(compared["effect"]) == -20
    assert compared["later_share"] == 0.0
    assert result["cause_event_id"] != change["id"]
    assert _explained(result, change) == 0


def test_a_project_number_is_split_knowing_what_came_after_the_change(
    observe_project,
):
    """The project's traces are read by the names in the candidate: what was
    first seen after it is in neither group, and for a model that took
    another's place every later one, new or not, tells that its lane ran."""
    calls = []

    def compared(project, metric, start, end, candidate, balance_on, after=None):
        calls.append(candidate)
        return {}

    refs = {version: str(uuid4()) for version in VERSIONS}
    module = SimpleNamespace(
        why_compare=why_compare,
        SessionsOnly=type("SessionsOnly", (Exception,), {}),
        default_balance=compare.default_balance,
        prompt_peers=lambda project, value: [refs["v1"], refs["v3"]],
        compare=compared,
    )
    ran = _one_after_another((0, OLD), (SHIPPED, NEW), (GONE, OLD), (GONE + 48, "o5"))
    models = _models(ran, 14, lambda hour: "azure" if hour >= GONE else "openai")
    prompts = [
        _shipped("prompt", refs, version, hour)
        for version, hour in (("v2", SHIPPED), ("v3", GONE))
    ]
    metric = {"type": "system_metric", "id": "error_rate"}
    end = _hour(14 * 24)
    for found in (models, prompts):
        explanation = WhyExplanation(
            project=observe_project,
            request=explanations.request_for(metric, "Errors", START, end, "hour"),
            result=explanations.plain({"events": found}),
        )
        explanations._project_reads(
            explanation, metric, module, found[:1], found[0]["at"], (START, end)
        )
    assert calls == [
        {
            "kind": "model",
            "value": f"openai/{NEW}",
            "replaces": f"openai/{OLD}",
            "later": ["azure/o5"],
            "successors": [f"azure/{OLD}", "azure/o5"],
        },
        {
            "kind": "prompt",
            "value": refs["v2"],
            "peers": [refs["v1"]],
            "later": [refs["v3"]],
        },
    ]


def test_a_week_set_against_the_one_before_counts_the_whole_of_it(observe_project):
    """The second week holds the model for 60 of its 168 hours, and its level
    is as much lower, so the model is all of it."""
    ran = _one_after_another((0, OLD), (SHIPPED, NEW), (GONE, OLD))
    metric = _topic(observe_project, "model", ran, {OLD: 18, NEW: 12})
    found = _models(ran, 14)
    result = _asked(observe_project, metric, "model", found, 14, split_at=_hour(7 * 24))
    switch, back = found[0], found[1]
    assert switch["at"] == _hour(SHIPPED) and back["at"] == _hour(GONE)
    held = result["comparisons"][switch["id"]]["later_share"]
    assert held == pytest.approx((GONE - SHIPPED) / 168)
    assert result["cause_event_id"] == switch["id"]
    assert _explained(result, switch) >= 0.9
    states = {row["event_id"]: row["state"] for row in result["sources"]}
    assert states[switch["id"]] == explain.CAUSE
