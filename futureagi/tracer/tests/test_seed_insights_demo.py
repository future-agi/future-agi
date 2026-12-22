"""The Insights demo seed: the live Topics overview, its attention cards, the
saved explanation and the report all read the seeded story back, and a reset
rebuilds the same rows without touching anything else."""

import re
import uuid
from datetime import UTC, datetime, timedelta
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptVersion
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicSessionFact,
)
from tracer.models.why import ChangeMarker, WhyExplanation
from tracer.services.why import explain

pytestmark = pytest.mark.django_db

# Large enough that every story topic clears the readers' 30-unit minimums
# and the release has ten units a day on each version.
STORY_SCALE = 0.05
SMALL_SCALE = 0.01


def _end() -> datetime:
    """Yesterday at 15:30 UTC: a fixed time of day, well inside the 30 days
    the readers look back over."""
    yesterday = timezone.now().astimezone(UTC) - timedelta(days=1)
    return yesterday.replace(hour=15, minute=30, second=0, microsecond=0)


@pytest.fixture(autouse=True)
def _fresh_cache():
    # The overview, release attribution and why lookup all cache their reads.
    cache.clear()
    yield
    cache.clear()


def _run(organization, workspace, **options) -> str:
    """Runs the seed. Without ``span_units`` it writes no spans, so these
    cases need no ClickHouse (``test_seed_insights_demo_spans`` covers it)."""
    out = StringIO()
    options.setdefault("scale", SMALL_SCALE)
    options.setdefault("end", _end())
    options.setdefault("span_units", 0)
    call_command(
        "seed_insights_demo",
        org_id=str(organization.id),
        workspace_id=str(workspace.id),
        stdout=out,
        **options,
    )
    # The seed's rows are uncommitted, so autovacuum never counts them. Without
    # statistics the planner expects one row, and the readers' joins of facts
    # to assignments take minutes as nested loops.
    with connection.cursor() as cur:
        cur.execute("ANALYZE tracer_topic_session_fact")
        cur.execute("ANALYZE tracer_topic_assignment")
    return out.getvalue()


def _project(organization, workspace, key="support") -> Project:
    return Project._base_manager.get(
        pk=seed.project_id(organization.id, workspace.id, key)
    )


def _n(model, **filters) -> int:
    return model._base_manager.filter(**filters).count()


def _counts(organization, workspace) -> dict:
    ids = [
        seed.project_id(organization.id, workspace.id, spec.key)
        for spec in seed.PROJECTS
    ]
    support = ids[0]
    template = seed.prompt_template_id(support)
    return {
        "projects": _n(Project, pk__in=ids),
        "configs": _n(TopicConfig, project_id__in=ids),
        "topics": _n(Topic, project_id__in=ids),
        "facts": _n(TopicSessionFact, project_id__in=ids),
        "assignments": _n(TopicAssignment, project_id__in=ids),
        "markers": _n(ChangeMarker, project_id__in=ids),
        "explanations": _n(WhyExplanation, project_id=support),
        "runs": _n(InsightRun, project_id=support),
        "units": _n(InsightUnit, run__project_id=support),
        "prompt_versions": _n(PromptVersion, original_template_id=template),
    }


# ── Pure parts ──────────────────────────────────────────────────────────────
def test_allocate_adds_up_exactly():
    assert seed.allocate(10, [1, 1, 1]) == [4, 3, 3]
    assert sum(seed.allocate(12_480, (0.61, 0.045, 0.031, 0.3141))) == 12_480
    assert seed.allocate(5, [0, 0]) == [5, 0]
    assert seed.allocate(0, [1, 2]) == [0, 0]


def test_timeline_keeps_each_week_whole_until_midnight():
    end = datetime(2026, 12, 1, 9, 45, tzinfo=UTC)
    line = seed.Timeline(end)
    assert line.day_start(seed.DAYS - 1).date() == end.date()
    for later in (timedelta(0), timedelta(hours=6), timedelta(hours=14, minutes=13)):
        view = end + later
        this_week = (view - timedelta(days=7), view)
        week_before = (view - timedelta(days=14), view - timedelta(days=7))
        for k in range(seed.DAYS):
            low, high = this_week if k >= seed.WEEK else week_before
            for fraction in (0.0, 0.5, 0.999999999):
                assert low <= line.at(k, fraction) < high
        # The release stays inside the window the overview reads.
        assert this_week[0] <= line.marker_at() < this_week[1]
    with pytest.raises(ValueError):
        seed.Timeline(datetime(2026, 12, 1, 0, 0, 30, tzinfo=UTC))


def test_full_scale_volumes_match_the_design():
    volumes = seed.daily_volumes(seed.SUPPORT, 1.0)
    week = {key: sum(days[seed.WEEK :]) for key, days in volumes.items()}
    assert len(volumes) == 14
    assert sum(week.values()) == 184_230
    assert week["track-order"] == 47_900
    assert week["product-questions"] == 22_108
    assert week["refund-status"] == 12_480
    assert week["change-address"] == 3_410
    assert volumes["cancel-sub"][: seed.WEEK + 1] == [0] * (seed.WEEK + 1)
    assert volumes["cancel-sub"][-1] == 1_240


def test_refund_outcomes_split_by_version():
    line = seed.Timeline(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    writer = seed.ProjectSeed(
        seed.SUPPORT, None, line, scale=1.0, batch=seed.DEFAULT_BATCH, user=None
    )
    refund = next(topic for topic in seed.SUPPORT.want if topic.key == "refund-status")
    after = [item for day in writer._week(refund, 1) for item in day]
    before = [item for day in writer._week(refund, 0) for item in day]

    def resolved(items):
        return sum(bucket == "resolved" for bucket, _ in items) / len(items)

    on_release = [item for item in after if item[1]]
    off_release = [item for item in after if not item[1]]
    assert len(after) == 12_480
    assert resolved(after) == pytest.approx(0.61, abs=0.001)
    assert resolved(before) == pytest.approx(0.92, abs=0.001)
    assert resolved(off_release) == pytest.approx(0.92, abs=0.002)
    assert resolved(on_release) == pytest.approx(0.555, abs=0.005)
    assert len(on_release) / len(after) == pytest.approx(0.85, abs=0.002)
    assert not any(on for _, on in before)


def _entry(**changes) -> dict:
    """A report unit as the seed keeps it, with only what a transcript
    reads."""
    entry = {
        "ask": "Where is my order?",
        "reply": "",
        "failed": False,
        "bucket": "resolved",
        "outcome": "resolved",
        "broke_turn": None,
        "pushback": "",
        "answer": "It arrives Thursday.",
        "metrics": {"turns": 3},
    }
    entry.update(changes)
    return entry


def _turns(content: str) -> list[tuple[str, str, str]]:
    """(turn number, customer line, agent line) for each turn."""
    return re.findall(r"\[Turn (\d+)\] Customer: (.*)\nAgent: (.*)", content)


def test_report_transcripts_hold_as_many_turns_as_the_unit_counts():
    for turns in range(1, 10):
        found = _turns(seed._transcript(_entry(metrics={"turns": turns})))
        assert [number for number, _, _ in found] == [
            str(n) for n in range(1, turns + 1)
        ]
        assert found[0][1] == "Where is my order?"
        assert found[max(1, turns - 1) - 1][2] == "It arrives Thursday."
        if turns > 1:
            assert found[-1][1:] == seed.CHAT_THANKS
    endings = (
        ("partial", "partially_resolved"),
        ("escalated", "escalated"),
        ("unresolved", "unresolved"),
        ("unresolved", "abandoned"),
    )
    for turns in range(4, 10):
        broke = 2 if turns < 6 else 3
        for bucket, outcome in endings:
            found = _turns(
                seed._transcript(
                    _entry(
                        failed=True,
                        bucket=bucket,
                        outcome=outcome,
                        reply="Done, it's refunded.",
                        broke_turn=broke,
                        pushback="It still shows as pending.",
                        metrics={"turns": turns},
                    )
                )
            )
            assert [number for number, _, _ in found] == [
                str(n) for n in range(1, turns + 1)
            ]
            assert found[0][1] == "Where is my order?"
            # The reply it broke on sits on its broke turn, and the user
            # answers it next.
            assert found[broke - 1][2] == "Done, it's refunded."
            assert found[broke][1] == "It still shows as pending."
            if bucket == "unresolved":
                assert found[broke][2] == "Done, it's refunded."
            ending = seed.CHAT_AFTER[bucket][2]
            if outcome == "abandoned":
                assert found[-1][1:] != ending
            else:
                assert found[-1][1:] == ending


def test_a_handover_reply_is_not_said_twice_in_a_row():
    handover = seed.CHAT_AFTER["escalated"][1][0]
    found = _turns(
        seed._transcript(
            _entry(
                failed=True,
                bucket="escalated",
                outcome="escalated",
                reply=handover,
                broke_turn=2,
                metrics={"turns": 5},
            )
        )
    )
    assert len(found) == 5
    assert found[1][2] == handover
    assert handover not in {agent for _, _, agent in found[2:]}


# ── The story, through the readers ──────────────────────────────────────────
def test_live_overview_and_cards_read_the_seeded_story(organization, workspace):
    from tracer.services.topics import analytics, changes

    end = _end()
    _run(organization, workspace, scale=STORY_SCALE, end=end)
    project = _project(organization, workspace)
    window = (end - timedelta(days=7), end)
    explanation = WhyExplanation.no_workspace_objects.get(
        pk=seed.explanation_id(project.id)
    )

    result = analytics.overview(
        project,
        "want",
        window=window,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        sort=None,
        with_why=True,
    )
    rows = {row["name"]: row for row in result["topics"]}
    assert len(result["topics"]) == 14
    assert set(rows) == {topic.name for topic in seed.SUPPORT.want}
    assert [row["name"] for row in result["topics"][:5]] == [
        "Track an order",
        "Product questions",
        "Return an item",
        "Login and password",
        "Refund status",
    ]
    in_window = TopicSessionFact.no_workspace_objects.filter(
        project=project, started_at__gte=window[0], started_at__lt=window[1]
    ).count()
    assert result["totals"]["sessions"] == in_window
    assert result["other"]["sessions"] == 0

    refund = rows["Refund status"]
    assert refund["measure"]["value"] == pytest.approx(0.61, abs=0.005)
    assert refund["measure"]["previous"] == pytest.approx(0.92, abs=0.005)
    assert refund["measure"]["significant"] is True
    assert refund["why"]["explanation_id"] == str(explanation.pk)
    flagged = [name for name, row in rows.items() if "got_worse" in row["chips"]]
    assert flagged == ["Refund status"]
    assert "new" in rows["Cancel subscription"]["chips"]
    address = rows["Change delivery address"]
    assert "no_tool" in address["chips"]
    assert address["measure"]["value"] == pytest.approx(0.04, abs=0.02)
    assert "costs_most" not in rows["Track an order"]["chips"]

    found = changes.cards(
        project,
        "want",
        window=window,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    )
    cards = found["cards"]
    assert [card["kind"] for card in cards] == ["regression", "new", "unmet"]
    hero, new, unmet = cards
    assert found["hero_id"] == hero["id"]
    assert hero["title"] == "Refund status dropped after v2.4"
    assert hero["goal"] == pytest.approx(0.9)
    assert hero["value"]["now"] == pytest.approx(0.61, abs=0.005)
    assert hero["value"]["delta"] == pytest.approx(-0.31, abs=0.01)
    assert hero["marker"]["name"] == "Prompt v2.4"
    assert hero["why"]["explanation_id"] == str(explanation.pk)
    assert hero["action"]["id"] == "simulate_fix"
    assert new["title"] == "New: Cancel subscription"
    assert new["series"][-1]["sessions"] == round(1240 * STORY_SCALE)
    # A card that counts still carries the measure a day.
    assert new["series"][-1]["measure"] is not None
    assert unmet["title"] == "Unmet: Change delivery address"
    assert unmet["chip"] == "no_tool"


def test_the_prompt_release_is_found_on_the_units_by_its_prompt_version(
    organization, workspace
):
    from tracer.services.topics import changes, release_attribution

    end = _end()
    _run(organization, workspace, scale=STORY_SCALE, end=end)
    project = _project(organization, workspace)
    # The release is on the units as their prompt version, not as a service
    # version named after it.
    facts = TopicSessionFact.no_workspace_objects.filter(project=project)
    assert not facts.filter(attrs__has_key="service_version").exists()
    assert facts.filter(attrs__prompt_version="v2.4").exists()
    marker = ChangeMarker.no_workspace_objects.get(project=project)
    assert marker.metadata["version"] == "v2.4"
    window = (end - timedelta(days=7), end)
    found = release_attribution.markers_in(project, window)
    named = [(item["name"], item["version"]) for item in found]
    assert named == [("Prompt v2.4", "v2.4")]
    # Over the past 24 hours the drop still names the release its chart
    # shows.
    day = changes.cards(
        project,
        "want",
        window=(end - timedelta(days=1), end),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        filters=[],
    )
    refund = next(
        card for card in day["cards"] if card["title"].startswith("Refund status")
    )
    assert refund["title"] == "Refund status dropped after v2.4"
    assert refund["marker"]["name"] == "Prompt v2.4"
    # The other projects' releases have no prompt version: they stay on the
    # units as their service version.
    coding = _project(organization, workspace, "coding")
    coding_facts = TopicSessionFact._base_manager.filter(project=coding)
    assert coding_facts.exists()
    assert not coding_facts.exclude(attrs__has_key="service_version").exists()


def test_refund_explanation_names_the_prompt_and_the_report_cites_units(
    organization, workspace
):
    from tracer.services.why.lookup import lookup

    end = _end()
    _run(organization, workspace, scale=STORY_SCALE, end=end)
    project = _project(organization, workspace)
    refund = Topic.no_workspace_objects.get(
        pk=seed.seed_id(project.id, "topic", "want", "refund-status")
    )
    assert refund.root_cause["evidence"]

    explanation = WhyExplanation.no_workspace_objects.get(
        pk=seed.explanation_id(project.id)
    )
    asked = explanation.request
    assert asked["metric"]["type"] == "topic_measure"
    assert asked["metric"]["id"] == "resolution_rate"
    assert asked["scope"]["topic_id"] == str(refund.pk)
    assert not asked["scope"].get("filters")
    assert explanation.status == "completed"
    result = explanation.result
    assert result["verdict"]["kind"] == "cause"
    assert result["change"]["onset"]["direction"] == "down"
    cause = next(
        event for event in result["events"] if event["id"] == result["cause_event_id"]
    )
    assert cause["kind"] == "prompt"
    version = PromptVersion.no_workspace_objects.get(pk=cause["ref"])
    assert version.template_version == "v2.4"
    # The release names the prompt version, so the two are one change: the
    # release is folded into the prompt version rather than listed again.
    labels = [event["label"] for event in result["events"]]
    assert labels.count("Prompt v2.4") == 1
    assert all(event["kind"] != "agent" for event in result["events"])
    assert cause[explain.FOLDED]["kind"] == "agent"
    assert cause[explain.FOLDED]["label"] == "Prompt v2.4"
    # The same-days check writes the groups' levels as percentages.
    same_days = next(check for check in result["checks"] if check["id"] == "same_days")
    assert re.match(r"With it \d+% vs without \d+%, same days", same_days["text"])
    # Each group carries its own days, as compare() stores them on each side:
    # UTC midnights of this week, each over the floor of traces.
    from tracer.services.why import compare

    compared = result["comparisons"][result["cause_event_id"]]
    midnight = end.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    for side in ("with", "without"):
        points = compared[side]["daily"]
        days = [datetime.fromisoformat(point["t"]) for point in points]
        assert days == sorted(set(days))
        for day in days:
            assert day.utcoffset() == timedelta(0)
            assert day == day.replace(hour=0, minute=0, second=0, microsecond=0)
            assert midnight - timedelta(days=6) <= day <= end
        assert all(point["n"] >= compare.MIN_TRACES for point in points)
        assert sum(point["items"] for point in points) <= compared[side]["items"]
    assert len(compared["with"]["daily"]) == 7
    # At this scale a day off the release can fall under the floor, so only
    # some of its days are drawn.
    assert compared["without"]["daily"]
    assert all(
        point["value"] < compared["without"]["value"]
        for point in compared["with"]["daily"]
    )

    refs = lookup(
        project,
        [
            {
                "key": "refund",
                "metric": {"type": "topic_measure", "id": "resolution_rate"},
                "topic_id": str(refund.pk),
                "lens": "want",
                "start": end - timedelta(days=7),
                "end": end,
            }
        ],
    )
    assert refs["refund"]["explanation_id"] == str(explanation.pk)

    marker = ChangeMarker.no_workspace_objects.get(project=project)
    assert (marker.kind, marker.name) == ("release", "Prompt v2.4")
    assert end - timedelta(days=7) <= marker.at < end

    run = InsightRun.no_workspace_objects.get(pk=seed.report_run_id(project.id))
    assert run.status == "completed"
    units = set(InsightUnit.objects.filter(run=run).values_list("unit_id", flat=True))
    assert run.sample_size == len(units)
    summary = run.result["summary"]
    assert len(summary["findings"]) == 3
    assert all(finding["action"] for finding in summary["findings"])
    # The findings count the sample, not every unit, and say so.
    assert all(
        "sampled conversation" in item["headline"] for item in summary["findings"]
    )
    cited = {ref["unit_id"] for item in summary["findings"] for ref in item["refs"]}
    assert cited and cited <= units

    # Each unit's conversation has as many turns as its metrics count, and a
    # quoted reply sits on the turn where the unit broke.
    by_id = {unit.unit_id: unit for unit in InsightUnit.objects.filter(run=run)}
    for unit in by_id.values():
        numbers = re.findall(r"\[Turn (\d+)\]", unit.content)
        assert numbers == [str(n) for n in range(1, unit.metrics["turns"] + 1)]
        broke = unit.facets["broke_at_turn"]
        assert (broke is not None) == unit.facets["failure_present"]
    quoted = [item for finding in summary["findings"] for item in finding["evidence"]]
    assert quoted
    for item in quoted:
        unit = by_id[item["unit_id"]]
        turn = unit.content.split("\n\n")[unit.facets["broke_at_turn"] - 1]
        assert f"Agent: {item['quote']}" in turn
    assert summary["highlights"]
    assert {item["unit_id"] for item in summary["highlights"]} <= units
    categories = {item["id"]: item for item in run.result["categories"]}
    assert categories["refund-status-1"]["parent_id"] == "refund-status"


def test_coding_and_voice_projects_read_as_traces(organization, workspace):
    from tracer.services.topics import analytics

    end = _end()
    _run(organization, workspace, end=end)
    coding = _project(organization, workspace, "coding")
    voice = _project(organization, workspace, "voice")
    assert voice.source == "simulator"
    for project in (coding, voice):
        config = TopicConfig._base_manager.get(project=project)
        assert (config.unit, config.status, config.enabled) == ("traces", "live", True)
        facts = TopicSessionFact._base_manager.filter(project=project)
        assert facts.exists()
        assert not facts.exclude(unit="traces").exists()
    result = analytics.overview(
        voice,
        "want",
        window=(end - timedelta(days=7), end),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        sort=None,
        with_why=False,
    )
    assert result["unit_label"] == {"one": "call", "many": "calls"}
    assert len(result["topics"]) == len(seed.VOICE.want)
    assert result["totals"]["sessions"] > 0
    assert ChangeMarker.no_workspace_objects.filter(
        project=coding, name="Agent 1.9"
    ).exists()


# ── Runs, resets and refusals ───────────────────────────────────────────────
def test_reset_rebuilds_the_same_rows_and_leaves_the_rest(organization, workspace):
    other = Project.no_workspace_objects.create(
        name="My own agent",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    own_topic = Topic.no_workspace_objects.create(
        project=other, lens="want", name="Mine"
    )
    own_fact = TopicSessionFact.no_workspace_objects.create(
        project=other, unit_id="mine-1"
    )
    own_marker = ChangeMarker.no_workspace_objects.create(
        project=other,
        organization=organization,
        workspace=workspace,
        kind="release",
        name="Mine 1.0",
        at=timezone.now(),
        source="api",
    )
    end = _end()

    first = _run(organization, workspace, end=end)
    assert "support-agent" in first
    counts = _counts(organization, workspace)
    assert counts["projects"] == 3
    assert counts["configs"] == 3
    assert counts["markers"] == 2
    assert counts["explanations"] == 1
    assert counts["runs"] == 1
    assert counts["prompt_versions"] == 2
    assert counts["facts"] > 0 and counts["units"] > 0
    facts = TopicSessionFact._base_manager.filter(
        project_id=seed.project_id(organization.id, workspace.id, "support")
    )
    fact_ids = set(facts.values_list("pk", flat=True))

    with pytest.raises(CommandError, match="--reset"):
        _run(organization, workspace, end=end)
    assert _counts(organization, workspace) == counts

    again = _run(organization, workspace, end=end, reset=True)
    assert "Removed" in again
    assert _counts(organization, workspace) == counts
    assert set(facts.values_list("pk", flat=True)) == fact_ids

    assert Project.no_workspace_objects.filter(pk=other.pk).exists()
    assert Topic.no_workspace_objects.filter(pk=own_topic.pk).exists()
    assert TopicSessionFact.no_workspace_objects.filter(pk=own_fact.pk).exists()
    assert ChangeMarker.no_workspace_objects.filter(pk=own_marker.pk).exists()


def test_a_project_of_the_same_name_is_never_taken_over(organization, workspace):
    Project.no_workspace_objects.create(
        name="support-agent",
        organization=organization,
        workspace=workspace,
        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
        trace_type="observe",
    )
    with pytest.raises(CommandError, match="already exists"):
        _run(organization, workspace)
    for spec in seed.PROJECTS:
        assert not Project._base_manager.filter(
            pk=seed.project_id(organization.id, workspace.id, spec.key)
        ).exists()
    assert not TopicSessionFact._base_manager.filter(
        project__organization=organization
    ).exists()


def test_email_finds_the_organization_and_its_default_workspace(
    user, organization, workspace
):
    out = StringIO()
    call_command(
        "seed_insights_demo",
        email=user.email,
        scale=SMALL_SCALE,
        end=_end(),
        span_units=0,
        stdout=out,
    )
    project = _project(organization, workspace)
    assert project.workspace_id == workspace.id
    assert TopicConfig._base_manager.get(project=project).created_by_id == user.id
    assert user.email not in out.getvalue()


def test_scope_and_scale_are_checked(organization, workspace):
    with pytest.raises(CommandError, match="--email"):
        call_command("seed_insights_demo", stdout=StringIO())
    with pytest.raises(CommandError, match="--scale"):
        _run(organization, workspace, scale=0)
    with pytest.raises(CommandError, match="Workspace not found"):
        call_command(
            "seed_insights_demo",
            org_id=str(organization.id),
            workspace_id=str(uuid.uuid4()),
            stdout=StringIO(),
        )
    with pytest.raises(CommandError, match="--end"):
        _run(organization, workspace, end="not a time")
    assert not Project._base_manager.filter(
        pk=seed.project_id(organization.id, workspace.id, "support")
    ).exists()


def test_the_explanation_takes_the_id_the_live_read_gives_its_cause(
    organization, workspace, monkeypatch
):
    from tracer.services.why import events as why_events

    _run(organization, workspace, scale=STORY_SCALE)
    project = _project(organization, workspace)
    explanation = WhyExplanation._base_manager.get(pk=seed.explanation_id(project.id))
    old = explanation.result["cause_event_id"]
    assert old in explanation.result["comparisons"]
    release = seed.SUPPORT.release
    template = seed.prompt_template_id(project.id)
    prompt = {
        "template": template,
        release.version: seed.prompt_version_id(template, release.version),
    }
    live = f"prompt:{prompt[release.version]}:20261208T0900"
    asked = []

    def collect(project_, start, end, kinds=None, **_):
        asked.append((project_.pk, kinds))
        return {
            "events": [
                {"id": "prompt:other:20261201T0000", "ref": "other"},
                {"id": live, "ref": str(prompt[release.version])},
            ]
        }

    monkeypatch.setattr(why_events, "collect", collect)
    assert live in seed.align_cause(project, prompt)
    assert asked == [(project.pk, {"prompt"})]
    explanation.refresh_from_db()
    assert explanation.result["cause_event_id"] == live
    assert live in explanation.result["comparisons"]
    assert old not in explanation.result["comparisons"]
    # A second run finds the ids already agree and changes nothing.
    assert seed.align_cause(project, prompt) == ""
