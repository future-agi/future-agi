"""The demo seed's scenarios (``_insights_demo_scenarios``): the evals that
score every unit (Evals vs users and the eval-change line read them), the
release's rollout ramp, the falls-short topic's sub-topics, the tool the
release's explanation rules out, and the release topic's sessions spanned
over the whole week."""

import dataclasses
from datetime import UTC, datetime, timedelta
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.utils import timezone

from tracer.management.commands import _insights_demo_scenarios as scenarios
from tracer.management.commands import _insights_demo_spans as demo_spans
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.custom_eval_config import CustomEvalConfig
from tracer.models.project import Project
from tracer.models.topics import Topic, TopicAssignment, TopicSessionFact
from tracer.models.why import WhyExplanation
from tracer.services.why import explain

# Large enough for every story topic to clear the readers' 30-unit minimums.
STORY_SCALE = 0.05
HOUR = timedelta(hours=1)


def _end() -> datetime:
    """Yesterday at 15:30 UTC, as the main seed tests run it."""
    yesterday = timezone.now().astimezone(UTC) - timedelta(days=1)
    return yesterday.replace(hour=15, minute=30, second=0, microsecond=0)


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


def _run(organization, workspace, end) -> None:
    call_command(
        "seed_insights_demo",
        org_id=str(organization.id),
        workspace_id=str(workspace.id),
        scale=STORY_SCALE,
        end=end,
        span_units=0,
        map_units=0,
        stdout=StringIO(),
    )


def _project(organization, workspace, key="support") -> Project:
    return Project._base_manager.get(
        pk=seed.project_id(organization.id, workspace.id, key)
    )


# ── Pure parts ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize("scale", [1.0, 0.3, STORY_SCALE])
def test_the_rollout_ramps_up_and_keeps_its_weekly_share(scale):
    volumes = seed.daily_volumes(seed.SUPPORT, scale)
    counts = volumes[seed.SUPPORT.release.topic][seed.WEEK :]
    news = scenarios.ramp_news(counts, seed.SUPPORT.release.share)
    assert sum(news) == round(sum(counts) * seed.SUPPORT.release.share)
    assert all(0 <= new <= n for new, n in zip(news, counts, strict=True))
    shares = [new / n for new, n in zip(news, counts, strict=True)]
    # Under a third at first, more each day, and the version before keeps
    # about one unit in eight at the end.
    assert shares[0] < 0.4 < shares[1] < shares[2] < shares[3]
    assert 0.8 < shares[-1] < 0.9
    # The dose chart needs three shares at least 5 points apart.
    levels = []
    for share in sorted(shares):
        if not levels or share - levels[-1] >= 0.05:
            levels.append(share)
    assert len(levels) >= 3


def test_the_ramp_never_puts_more_on_a_day_than_it_holds():
    assert scenarios.ramp_news([1] * 7, 0.85) == [0, 1, 1, 1, 1, 1, 1]
    assert sum(scenarios.ramp_news([0, 0, 3, 0, 0, 0, 0], 0.85)) == 3
    assert scenarios.ramp_news([0] * 7, 0.85) == [0] * 7


def test_the_refund_split_holds_under_the_ramp():
    line = seed.Timeline(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    writer = seed.ProjectSeed(
        seed.SUPPORT, None, line, scale=1.0, batch=seed.DEFAULT_BATCH, user=None
    )
    refund = next(t for t in seed.SUPPORT.want if t.key == "refund-status")
    days = writer._week(refund, 1)
    after = [item for day in days for item in day]
    on = [item for item in after if item[1]]
    assert len(on) / len(after) == pytest.approx(0.75, abs=0.002)
    shares = [sum(flag for _, flag in day) / len(day) for day in days]
    assert shares[0] < shares[2] < shares[-1]


def test_the_falls_short_subtopic_follows_the_request():
    index = scenarios.short_sub_index
    assert scenarios.short_subtopics("support", "tool-failed") == (
        "Refund still pending",
        "Subscription still active",
        "Order change not saved",
    )
    assert index("support", "tool-failed", "refund-status") == 0
    assert index("support", "tool-failed", "cancel-sub") == 1
    assert index("support", "tool-failed", "track-order") == 2
    assert index("support", "repeated", "refund-status") is None
    assert index("coding", "tool-failed", "refund-status") is None
    # One falls-short topic of every project is split by what it left undone.
    for spec in seed.PROJECTS:
        assert any(scenarios.short_subtopics(spec.key, s.key) for s in spec.short)
    assert index("coding", "fake-api", "upgrade-dep") == 0
    assert index("voice", "misheard", "insurance") == 2


def test_the_refund_tool_slows_down_the_morning_after_the_release():
    """Each refund tool call takes as long as the tool did that day: its
    slowest 1 in 20 is 1.2 s before the step and 3.1 s from it, the step the
    release explanation's tool lane names."""
    line = seed.Timeline(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    step = scenarios.tool_step_at(line)
    assert step.minute == 0 and step > line.marker_at()

    def p95(at):
        calls = sorted(
            scenarios.tool_call_ms("support", i, at, step) for i in range(2000)
        )
        return calls[int(0.95 * len(calls))]

    assert p95(step - HOUR) == pytest.approx(scenarios.TOOL_P95[0], rel=0.1)
    assert p95(step) == pytest.approx(scenarios.TOOL_P95[1], rel=0.1)


def test_eval_shares_follow_the_story():
    line = seed.Timeline(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    task, tone = scenarios.EVALS["support"]
    before = line.day_start(5)
    share = scenarios.eval_share
    # The eval passes most of the refunds the release broke.
    assert share(task, "refund-status", False, True, before, line) == 0.81
    assert share(task, "refund-status", False, False, before, line) == 0.22
    assert share(task, "cancel-sub", False, False, before, line) == 0.29
    # Tone v4 scores the same replies 12 points lower from when it went live.
    live = scenarios.changed_at(tone, line)
    assert live == line.day_start(9) + timedelta(hours=10, minutes=30)
    assert share(tone, "login", True, False, live - HOUR, line) == 0.95
    assert share(tone, "login", True, False, live, line) == pytest.approx(0.83)
    assert scenarios.changed_at(task, line) is None


def test_drift_moves_resolved_units_to_unresolved():
    assert scenarios.drifted((0.66, 0.13, 0.07, 0.14), 0.05) == pytest.approx(
        (0.61, 0.13, 0.07, 0.19)
    )
    assert scenarios.drifted((0.5, 0.2, 0.2, 0.1), 0.0) == (0.5, 0.2, 0.2, 0.1)
    assert seed.CODING.release.drift == 0.08
    assert seed.SUPPORT.release.drift == 0.0


def test_cost_steps_apply_from_their_time_to_their_topics():
    line = seed.Timeline(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    factor = scenarios.cost_factor
    fixes = line.day_start(9) + timedelta(hours=10)
    assert factor("support", "product-questions", fixes - HOUR, line) == 1.0
    assert factor("support", "product-questions", fixes, line) == 1.25
    assert factor("support", "refund-status", fixes, line) == 1.0
    assert factor("coding", "product-questions", fixes, line) == 1.0
    # voice-concierge's calls on its cache release cost 15% less; it
    # reaches more of the calls each day after it went live.
    live = line.day_start(scenarios.CACHE_DAY) + timedelta(hours=9)
    release = scenarios.unit_release
    assert release("voice", 1, live - HOUR, line) == (scenarios.CACHE_PREVIOUS, 1.0)
    assert release("coding", 1, live, line) == (None, 1.0)
    later = [release("voice", i, live + timedelta(days=2), line) for i in range(400)]
    on = [cost for name, cost in later if name == scenarios.CACHE_RELEASE]
    assert set(on) == {scenarios.CACHE_COST}
    assert 0.65 < len(on) / len(later) < 0.85
    # And more of its calls are sorted out; the rest end as they would.
    better = scenarios.better_bucket
    calls = [(i, live + timedelta(days=2)) for i in range(400)]
    sorted_out = [
        better("voice", i, "escalated", at, line) == "resolved" for i, at in calls
    ]
    assert 0.4 < sum(sorted_out) / len(calls) < 0.65
    assert better("voice", 1, "escalated", live - HOUR, line) == "escalated"
    assert better("coding", 1, "escalated", live, line) == "escalated"
    assert better("voice", 1, "resolved", live, line) == "resolved"


@pytest.mark.parametrize("key", ["coding", "voice"])
@pytest.mark.parametrize("scale", [1.0, 0.3, STORY_SCALE])
def test_a_storys_room_comes_on_top_of_other(key, scale):
    spec = next(spec for spec in seed.PROJECTS if spec.key == key)
    volumes = seed.daily_volumes(spec, scale)
    roomy = next(topic for topic in spec.want if topic.room)
    assert sum(volumes[roomy.key][seed.WEEK :]) >= roomy.room
    # Other, and the suggestions it holds, keeps what it would have had.
    other = next(topic for topic in spec.want if topic.absorb)
    natural = seed.daily_volumes(
        dataclasses.replace(
            spec,
            want=tuple(dataclasses.replace(t, room=0) for t in spec.want),
        ),
        scale,
    )
    assert volumes[other.key] == natural[other.key]
    if scale >= 0.3:
        # At the demo's and the QA org's scale, Other is never emptied.
        assert sum(volumes[other.key][seed.WEEK :]) > 0


def test_the_stories_ask_about_seeded_topics_and_measures():
    for story in scenarios.STORIES:
        spec = next(spec for spec in seed.PROJECTS if spec.key == story.project)
        wants = {topic.key: topic for topic in spec.want}
        # No topic: the measure over every topic (story C).
        assert not story.topic or story.topic in wants
        if story.split_new:
            # Read across the day a new kind of request was first seen.
            assert wants[story.split_new].new_since is not None
        if story.measure.startswith("eval:"):
            keys = {e.key for e in scenarios.EVALS[story.project]}
            assert story.measure.removeprefix("eval:") in keys
    # Two marked changes land within the same hour: they cannot be split.
    fixes = [c for c in scenarios.MARKED if c.project == "support"]
    assert {c.kind for c in fixes} == {"model", "prompt"}
    assert abs(fixes[0].hour - fixes[1].hour) < 1


def test_a_spread_picker_keeps_the_topic_over_the_week():
    picker = demo_spans.Picker({"a": 1, "b": 1}, pool=0, spread=("a", 2))
    base = datetime(2026, 12, 1, tzinfo=UTC)
    for i in range(6):
        topic = "a" if i < 5 else "b"
        picker.offer(
            {"unit_id": f"u{i}", "index": i, "topic": topic, "time": base + i * HOUR}
        )
    kept = [entry["unit_id"] for entry in picker.chosen()]
    # Every second unit of "a", its newest, and the newest of "b".
    assert kept == ["u0", "u2", "u4", "u5"]


# ── Seeded ──────────────────────────────────────────────────────────────────
@pytest.mark.django_db
def test_evals_score_every_unit_and_miss_the_refund_drop(
    organization, workspace, settings
):
    from tracer.services.topics.explore import evals as view

    # The eval lane, which names the eval's change, reads only with the
    # explainer on.
    settings.WHY_EXPLAINER = True
    end = _end()
    _run(organization, workspace, end)
    project = _project(organization, workspace)
    configs = {
        config.name: config
        for config in CustomEvalConfig.objects.filter(project=project, deleted=False)
    }
    assert {"Task completion", "Tone"} <= set(configs)
    options = {option["label"]: option for option in view.eval_options(project)}
    assert options["Task completion"]["output"] == "pass_fail"
    assert options["Tone"]["output"] == "pass_fail"
    task = str(configs["Task completion"].id)
    facts = TopicSessionFact.no_workspace_objects.filter(project=project)
    assert not facts.exclude(evals__has_key=task).exists()

    window = (end - timedelta(days=7), end)
    out = view.compute(
        project,
        lens="want",
        window=window,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={"eval_id": task},
        source="live",
    )
    chips = {item["name"]: item["chip"] for item in out["items"]}
    assert chips["Refund status"] == "eval_missed"
    assert chips["Cancel subscription"] == "both_low"
    assert chips["Change delivery address"] == "both_low"
    assert chips["Talk to a human"] == "handoff_expected"
    assert out["items"][0]["chip"] == "eval_missed"
    refund = next(item for item in out["items"] if item["name"] == "Refund status")
    assert refund["eval_rate"] > refund["outcome_rate"] + 0.2

    # Tone's v4 went live in the window: its chart names the change.
    tone = str(configs["Tone"].id)
    changed = view.eval_changed_for(project, window[0] - timedelta(days=7), end, tone)
    assert changed is not None and changed["label"] == "Tone v4"
    live = scenarios.changed_at(scenarios.EVALS["support"][1], seed.Timeline(end))
    rates = []
    for side in (facts.filter(started_at__lt=live), facts.filter(started_at__gte=live)):
        n = side.count()
        rates.append(side.filter(**{f"evals__{tone}__passed": True}).count() / n)
    # 12 points from the rubric, a little more from Cancel subscription, new
    # this week, which scores low on Tone.
    assert rates[0] - rates[1] == pytest.approx(0.13, abs=0.04)


@pytest.mark.django_db
def test_coding_scores_diff_quality_and_voice_empathy(organization, workspace):
    from tracer.services.topics.explore import evals as view

    _run(organization, workspace, _end())
    coding = _project(organization, workspace, "coding")
    voice = _project(organization, workspace, "voice")
    assert [(o["label"], o["output"]) for o in view.eval_options(coding)] == [
        ("Diff quality", "score")
    ]
    assert [(o["label"], o["output"]) for o in view.eval_options(voice)] == [
        ("Empathy", "pass_fail")
    ]
    config = str(scenarios.eval_config_id(coding.id, "diffquality"))
    fact = TopicSessionFact.no_workspace_objects.filter(project=coding).first()
    assert 0 <= fact.evals[config]["score"] <= 100


@pytest.mark.django_db
def test_the_falls_short_topic_has_subtopics(organization, workspace):
    _run(organization, workspace, _end())
    project = _project(organization, workspace)
    parent = Topic.no_workspace_objects.get(
        pk=seed.seed_id(project.id, "topic", "short", "tool-failed")
    )
    subs = Topic.no_workspace_objects.filter(parent=parent).order_by("name")
    assert [sub.name for sub in subs] == sorted(
        scenarios.short_subtopics("support", "tool-failed")
    )
    assigned = TopicAssignment.no_workspace_objects.filter(
        project_id=project.id, lens="short", topic=parent
    )
    assert assigned.exists()
    assert not assigned.filter(sub_topic__isnull=True).exists()
    # Most of what the release broke was a refund left pending.
    subs = [
        seed.seed_id(project.id, "subtopic", "short", "tool-failed", j)
        for j in (0, 1, 2)
    ]
    counts = [assigned.filter(sub_topic_id=sub).count() for sub in subs]
    assert counts[0] == max(counts) and sum(counts) == assigned.count()


@pytest.mark.django_db
def test_the_release_and_eval_stories_read_as_written(
    organization, workspace, settings, monkeypatch
):
    from types import SimpleNamespace

    from tracer.services.why import events

    settings.WHY_EXPLAINER = True
    # The span lanes read nothing here, as for a project with no spans.
    monkeypatch.setattr(events, "clickhouse_rows", lambda *args, **kwargs: [])
    end = _end()
    _run(organization, workspace, end)
    by_key = {story.key: story for story in scenarios.STORIES}
    for key in ("release", "eval-changed"):
        story = by_key[key]
        project = _project(organization, workspace, story.project)
        WhyExplanation._base_manager.filter(
            pk=scenarios.story_id(project.id, key)
        ).delete()
        topic = seed.seed_id(project.id, "topic", "want", story.topic)
        writer = SimpleNamespace(
            spec=next(spec for spec in seed.PROJECTS if spec.key == story.project),
            project=project,
            timeline=seed.Timeline(end),
            user=None,
            topic_ids={("want", story.topic): topic},
        )
        saved = scenarios.seed_story(writer, story)
        result = saved.result
        assert saved.status == "completed"
        assert result["verdict"]["kind"] in story.kinds, result["verdict"]
        events = {event["id"]: event for event in result["events"]}
        if key == "eval-changed":
            cause = events[result["cause_event_id"]]
            assert cause["label"] == "Tone v4"
            assert cause["diff"]["old_version"] == 3
            continue
        # Agent 1.9 is compared over the topic's runs: its notes and tools,
        # what else moved, and the part it does not explain, whose open lead
        # is the model change nobody checked.
        step = next(
            step
            for step in result["waterfall"]
            if step["kind"] == "step" and step["source"] == "agent"
        )
        release = events[step["event_id"]]
        assert release["metadata"]["tools_added"] == "code_search"
        compared = result["comparisons"][release["id"]]
        assert compared["with"]["value"] < compared["without"]["value"]
        assert compared["also_moved"]
        rest = next(step for step in result["waterfall"] if step["kind"] == "rest")
        assert abs(rest["d"]) >= 0.15 * abs(result["change"]["onset"]["delta"])
        assert rest["leads"]["state"] == "not_tested"
        assert "model" in rest["leads"]["sources"]


@pytest.mark.django_db
def test_the_marked_changes_and_the_release_tools(organization, workspace):
    from tracer.models.why import ChangeMarker

    _run(organization, workspace, _end())
    coding = _project(organization, workspace, "coding")
    voice = _project(organization, workspace, "voice")
    names = set(
        ChangeMarker.no_workspace_objects.filter(project=coding).values_list(
            "name", flat=True
        )
    )
    assert names == {"Agent 1.9"} | {
        c.name for c in scenarios.MARKED if c.project == "coding"
    }
    release = ChangeMarker.no_workspace_objects.get(project=coding, kind="release")
    assert release.metadata["tools_added"] == "code_search"
    assert release.metadata["tools_removed"] == "docs_lookup"
    cache = ChangeMarker.no_workspace_objects.get(project=voice)
    assert (cache.kind, cache.name) == ("release", scenarios.CACHE_RELEASE)
    assert cache.metadata["previous"] == scenarios.CACHE_PREVIOUS
    versions = set(
        TopicSessionFact.no_workspace_objects.filter(project=voice).values_list(
            "attrs__service_version", flat=True
        )
    )
    assert versions == {scenarios.CACHE_PREVIOUS, scenarios.CACHE_RELEASE}


@pytest.mark.django_db
def test_the_release_explanation_rules_out_the_slower_tool(organization, workspace):
    _run(organization, workspace, _end())
    project = _project(organization, workspace)
    result = WhyExplanation.no_workspace_objects.get(
        pk=seed.explanation_id(project.id)
    ).result
    assert result["verdict"]["kind"] == explain.CAUSE
    states = {row["source"]: row["state"] for row in result["lanes"]}
    assert states["tool"] == "connected"
    tool = next(event for event in result["events"] if event["kind"] == "tool")
    assert tool["label"] == f"{scenarios.TOOL_NAME} slower"
    diff = tool["diff"]
    assert diff["before"]["p95_ms"] < 1500 < 2500 < diff["after"]["p95_ms"]
    assert diff["series"]
    row = next(row for row in result["sources"] if row["source"] == "tool")
    assert row["state"] == explain.NOT_IT
    # The release reached the traffic over the week's first days.
    cause = next(e for e in result["events"] if e["id"] == result["cause_event_id"])
    shares = [point["share"] for point in cause["ramp"]]
    assert shares[0] < 0.7 < shares[-1]


@pytest.mark.django_db
def test_tone_versions_carry_their_own_rubric_and_judge(organization, workspace):
    """Tone v3 and v4 each keep the rubric and judge model they judged by,
    so the eval lane says what v4 changed in how Tone judges."""
    from model_hub.models.evals_metric import EvalTemplateVersion
    from tracer.services.why.collectors.eval import rubric_diff

    _run(organization, workspace, _end())
    project = _project(organization, workspace)
    old, new = (
        EvalTemplateVersion.objects.get(
            pk=scenarios.eval_version_id(project.id, "tone", number)
        )
        for number in (3, 4)
    )
    assert (old.criteria, old.model) == (scenarios.TONE_V3, "gpt-5.1-mini")
    assert (new.criteria, new.model) == (scenarios.TONE_V4, "claude-haiku-5-5")
    lines, judge = rubric_diff(
        {"criteria": old.criteria, "model": old.model},
        {"criteria": new.criteria, "model": new.model},
    )
    assert {"op": "+", "text": "Penalise apologies without action."} in lines
    assert judge == {"old": "gpt-5.1-mini", "new": "claude-haiku-5-5"}


@pytest.mark.django_db
def test_the_eval_story_marks_its_change_and_its_monitor_skips_it(
    organization, workspace
):
    """The eval story's change, marked as expected from it as the page marks
    it, keeps the Observe monitor on Tone quiet over that step; a reset
    takes the mark, the monitor and the explanation out."""
    from types import SimpleNamespace

    from tracer.models.monitor import UserAlertMonitor
    from tracer.services.topics.alerts import eval_expected_step

    end = _end()
    _run(organization, workspace, end)
    project = _project(organization, workspace)
    config = CustomEvalConfig.objects.select_related("eval_template").get(
        pk=scenarios.eval_config_id(project.id, "tone")
    )
    tone = next(e for e in scenarios.EVALS["support"] if e.key == "tone")
    at = scenarios.changed_at(tone, seed.Timeline(end))
    metric = scenarios._eval_metric(config)
    assert metric["type"] == "eval_metric" and metric["id"] == str(config.pk)
    lead = "eval:tone-v4"
    saved = WhyExplanation.no_workspace_objects.create(
        id=scenarios.eval_story_id(project.id),
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        status="completed",
        request={"metric": metric, "label": "Tone"},
        result={
            "cause_event_id": lead,
            "events": [
                {"id": lead, "kind": "eval", "label": "Tone v4", "at": at.isoformat()}
            ],
        },
    )
    assert scenarios._mark_expected(saved)
    scenarios._eval_monitor(SimpleNamespace(project=project, user=None), config)
    monitor = UserAlertMonitor.no_workspace_objects.get(
        pk=scenarios.eval_monitor_id(project.id)
    )
    assert (monitor.metric_type, monitor.threshold_type) == (
        "evaluation_metrics",
        "percentage_change",
    )
    assert eval_expected_step(project, monitor.metric, at - HOUR, at + HOUR)
    assert not eval_expected_step(project, monitor.metric, at + HOUR, at + 2 * HOUR)

    call_command(
        "seed_insights_demo",
        org_id=str(organization.id),
        workspace_id=str(workspace.id),
        scale=STORY_SCALE,
        end=end + timedelta(minutes=5),
        span_units=0,
        map_units=0,
        reset=True,
        stdout=StringIO(),
    )
    for model, ids in scenarios.eval_story_rows({"support": project}).items():
        assert not model._base_manager.filter(pk__in=ids).exists(), model
