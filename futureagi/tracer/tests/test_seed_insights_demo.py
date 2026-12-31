"""The Insights demo seed: the live Topics overview, its attention cards, the
saved explanation and the report all read the seeded story back, and a reset
rebuilds the same rows without touching anything else."""

import importlib.util
import math
import re
import uuid
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from model_hub.models.ai_model import AIModel
from model_hub.models.run_prompt import PromptVersion
from tracer.management.commands import _insights_demo_scenarios as scenarios
from tracer.management.commands import seed_insights_demo as seed
from tracer.models.insights import InsightRun, InsightUnit
from tracer.models.project import Project
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicMapLayout,
    TopicMapPoint,
    TopicReadingVerdict,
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
    cases need no ClickHouse (``test_seed_insights_demo_spans`` covers it);
    without ``map_units`` it writes no map vectors and lays out no map (the
    map cases below ask for them)."""
    out = StringIO()
    options.setdefault("scale", SMALL_SCALE)
    options.setdefault("end", _end())
    options.setdefault("span_units", 0)
    options.setdefault("map_units", 0)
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
    # Login and password keeps its 8% of the week, with its share of the
    # day's sessions stepping up on day 11.
    assert week["login"] == round(0.08 * 184_230)
    login = volumes["login"]
    assert min(login[11:]) > 2 * max(login[seed.WEEK : 11])


def test_no_session_of_the_week_before_reaches_into_this_week(organization, workspace):
    """A session of the week before ends before this week's window starts,
    so a view of the last seven days that reads any of a session's spans
    (Ask's sampler) reads exactly the sessions Topics counts this week."""
    end = _end()
    _run(organization, workspace, scale=STORY_SCALE, end=end)
    line = seed.Timeline(end)
    week_start = line.this_week()[0]
    facts = TopicSessionFact.no_workspace_objects.filter(
        project=_project(organization, workspace), started_at__lt=week_start
    )
    assert facts.exists()
    # It ends by the whole hour before, so the hour the window starts in
    # (which an hourly rollup reads whole) holds none of it either.
    ends = line.week_before_ends()
    assert ends <= week_start and ends.minute == ends.second == 0
    assert not facts.filter(last_seen_at__gte=ends).exists()


def test_login_share_steps_where_no_story_reads(organization, workspace):
    """The traffic lane reads Login and password's share stepping on day 11,
    away from the days the Why stories read (the release, the new request,
    the marked changes), so none of them gains a change."""
    from tracer.services.why.collectors import traffic

    end = _end()
    _run(organization, workspace, scale=STORY_SCALE, end=end)
    project = _project(organization, workspace)
    timeline = seed.Timeline(end)
    found = traffic.share_shifts(project, timeline.day_start(0), end, set())
    login = [e for e in found if e["label"].startswith("Login and password share")]
    assert len(login) == 1
    assert login[0]["at"] == timeline.day_start(11)
    assert login[0]["diff"]["after"] - login[0]["diff"]["before"] >= 5


def test_movers_have_a_rise_and_a_moving_hand_off():
    """Biggest movers always has a rise to show (coding-agent's Write unit
    tests got better), and a hand-off that moved (Speak to a nurse), which
    it leaves out."""
    tests = next(t for t in seed.CODING.want if t.key == "unit-tests")
    assert tests.prev_rates[0] < tests.rates[0]
    nurse = next(t for t in seed.VOICE.want if t.key == "nurse")
    assert nurse.handoff and nurse.prev_rates[0] - nurse.rates[0] >= 0.1


def test_map_places_read_as_the_design_draws_them():
    """The app's map draws a stored y downwards, the design's upwards: the
    seed stores it negated, so loops sit at the top of What the AI did and
    dead ends and hand-overs below, as SPEC-v9-map lays them out."""
    for key in ("discount-loop", "repeat-reply", "asked-again"):
        assert seed.map_place("support", "did", key)[1] < 0
    for key in ("cant-no-next", "old-policy", "kept-answering", "handoff-1"):
        assert seed.map_place("support", "did", key)[1] > 0
    # Left and right stay as designed: what worked left, failures right.
    assert seed.map_place("support", "did", "lookup-answer")[0] < 0
    assert seed.map_place("support", "did", "said-done-pending")[0] > 0
    # Change delivery address sits top left of What users want.
    x, y, _ = seed.map_place("support", "want", "change-address")
    assert x < 0 and y < 0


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
    # The release ramps up over the week (``scenarios.RAMP``): 75% of it.
    assert resolved(on_release) == pytest.approx(0.507, abs=0.005)
    assert len(on_release) / len(after) == pytest.approx(0.75, abs=0.002)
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
    # The project's release; the changes marked by hand are not releases.
    marker = ChangeMarker.no_workspace_objects.get(project=project, kind="release")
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
    # The yes/no question Ask about it asks, Yes being the problem, and the
    # names Track as topic gives its Yes and No sessions.
    assert refund.root_cause["question"] == (
        "Did the agent say a refund was done while the tool said pending?"
    )
    assert refund.root_cause["track"] == [
        "said done while pending",
        "status reported correctly",
    ]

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
    # The lanes the project's own rows hold read as a live run reads them:
    # Topics' kinds of requests is connected, never offered as Connect.
    states = {row["source"]: row["state"] for row in result["lanes"]}
    assert states["traffic"] == "connected"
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

    marker = ChangeMarker.no_workspace_objects.get(project=project, kind="release")
    assert (marker.kind, marker.name) == ("release", "Prompt v2.4")
    assert end - timedelta(days=7) <= marker.at < end

    run = InsightRun.no_workspace_objects.get(pk=seed.report_run_id(project.id))
    assert run.status == "completed"
    units = set(InsightUnit.objects.filter(run=run).values_list("unit_id", flat=True))
    assert run.sample_size == len(units)
    summary = run.result["summary"]
    assert len(summary["findings"]) == 3
    assert all(finding["action"] for finding in summary["findings"])
    # Each headline leads with its number, "<n> of <N> (<p>%) · <what>", as
    # the report writes one; the counts are the sample's, and the detail
    # says so.
    for item in summary["findings"]:
        found = re.match(r"^([\d,]+) of ([\d,]+) \((\d+)%\) · \S", item["headline"])
        assert found, item["headline"]
        n, total = (int(part.replace(",", "")) for part in found.groups()[:2])
        assert int(found.group(3)) == round(100 * n / total)
        assert "sampled conversation" in item["detail"]
    refund_line = summary["findings"][0]["headline"]
    assert re.search(r": v2\.4 \d+% vs v2\.3 \d+%$", refund_line), refund_line
    # It counts every outcome short of resolved, so it says "not resolved":
    # the table's Unresolved % (and finding 2's "unresolved") counts fewer.
    assert " · not resolved: " in refund_line, refund_line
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
    # Each highlight carries a card title of six words at most, so the card
    # never cuts its full title mid-phrase.
    for item in summary["highlights"]:
        assert 0 < len(item["short_title"].split()) <= 6, item
        assert item["short_title"] != item["title"]
    categories = {item["id"]: item for item in run.result["categories"]}
    assert categories["refund-status-1"]["parent_id"] == "refund-status"

    # The report comparing the release's topic by version reads that topic
    # only, so its findings are the release's story: each about the topic
    # or one of its subtopics, number first in a finding's few words, and
    # the unresolved rate of the topic, or of the subtopic that carries it,
    # among the differences, higher on the release.
    from tracer.management.commands import _insights_demo_compare as compare

    release = seed.SUPPORT.release
    compared = InsightRun.no_workspace_objects.get(pk=compare.compare_run_id(run.id))
    assert compared.status == "completed"
    assert compared.scope["compare"]["a"]["label"] == release.name
    topic = release.topic
    subtopics = [k for k, c in categories.items() if c.get("parent_id") == topic]
    topic_ids = {topic, *subtopics}
    findings = compared.result["summary"]["findings"]
    assert findings
    for item in findings:
        assert set(item["category_ids"]) <= topic_ids, item
        assert re.match(r"^\d+ of \d+ \(\d+%\) · \S", item["headline"]), item
        assert len(item["headline"].split()) <= 10, item["headline"]
    unresolved = [
        d
        for d in compared.result["contrast"]["differences"]
        if d.get("rate") == "unresolved" and d["category_id"] in topic_ids
    ]
    assert unresolved, compared.result["contrast"]["differences"]
    assert unresolved[0]["a"]["value"] > unresolved[0]["b"]["value"]


def test_track_an_order_has_a_cheaper_route(organization, workspace):
    """The design's cheaper route (Cut the cost, the Cheaper model step,
    Spend's Could run cheaper): on Track an order the smaller model already
    serves part of the traffic as well as the rest, for far less a unit."""
    from tracer.services.topics import changes

    end = _end()
    _run(organization, workspace, scale=STORY_SCALE, end=end)
    project = _project(organization, workspace)
    track = Topic._base_manager.get(
        project=project, lens="want", name="Track an order", parent__isnull=True
    )
    window = (end - timedelta(days=30), end)
    rows = TopicAssignment._base_manager.filter(
        project=project,
        lens="want",
        topic=track,
        started_at__gte=window[0],
        started_at__lte=window[1],
    )
    n = rows.count()
    resolution = rows.filter(fact__outcome="resolved").count() / n
    costs = [float(c) for c in rows.values_list("fact__metrics__cost_usd", flat=True)]
    per = sum(costs) / len(costs)

    cheaper = changes.cheaper_model(
        project, "want", str(track.id), window, None, resolution, per
    )

    assert cheaper is not None
    assert cheaper["model"] == "claude-haiku-5-5"
    assert cheaper["resolution"] >= resolution - changes.COST_GUARD
    # About 60% lower than the topic's mix, well past the 20% a route needs.
    assert 1 - cheaper["cost"] / per >= 0.5

    # Its page offers the route (Cut the cost, the Cheaper model step) by
    # topic_detail._route's rule, and Spend tags it by the same rule; a
    # well-served topic with no cheaper model serving it gets neither.
    from tracer.services.topics.explore import spend
    from tracer.services.topics.topic_detail import ROUTE_MIN_SAVING

    lens_units = TopicAssignment._base_manager.filter(
        project=project,
        lens="want",
        started_at__gte=window[0],
        started_at__lte=window[1],
    ).count()
    assert resolution >= changes.COST_RESOLUTION
    assert n / lens_units >= changes.COST_SHARE
    assert 1 - cheaper["cost"] / per >= ROUTE_MIN_SAVING
    out = spend.compute(
        project,
        lens="want",
        window=window,
        compare="none",
        measure_id="resolution_rate",
        unit_ids=None,
        topic_id=None,
        params={},
        source="live",
    )
    cheaper_tags = {i["name"] for i in out["items"] if i["could_run_cheaper"]}
    assert cheaper_tags == {"Track an order"}


def test_a_topic_whose_rate_held_reads_as_normal_ups_and_downs(organization, workspace):
    _run(organization, workspace, scale=STORY_SCALE)
    project = _project(organization, workspace)
    release = WhyExplanation.no_workspace_objects.get(
        pk=seed.explanation_id(project.id)
    )
    steady = WhyExplanation.no_workspace_objects.get(
        pk=seed.steady_explanation_id(project.id)
    )
    assert steady.status == "completed"
    metric = steady.request["metric"]
    assert metric["type"] == "topic_measure"
    assert metric["id"] == "resolution_rate"
    assert metric["lens"] == "want"
    # Not the release's topic, nor any topic whose rates the story moves.
    moved = {
        str(seed.seed_id(project.id, "topic", "want", topic.key))
        for topic in seed.SUPPORT.want
        if topic.prev_rates is not None
    }
    assert metric["topic_id"] != release.request["metric"]["topic_id"]
    assert metric["topic_id"] not in moved

    result = steady.result
    # The explainer's own change-point test found no break in its days.
    assert result["change"]["is_noise"] is True
    assert result["change"]["onset"] is None
    assert result["family"] == explain.NOISE
    assert result["verdict"]["kind"] == explain.NOISE
    assert result["verdict"]["headline"] in (
        "Not a real change",
        "Not a lasting change",
    )
    assert "normal" in result["verdict"]["sentence"]
    assert result["cause_event_id"] is None
    assert result["waterfall"] == []
    assert result["series"]["unit"] == "%"
    points = result["series"]["points"]
    assert len(points) == seed.DAYS
    assert all(0 <= point["value"] <= 100 and point["n"] > 0 for point in points)
    # The same changes as the release's explanation, none of them a cause.
    assert [e["id"] for e in result["events"]] == [
        e["id"] for e in release.result["events"]
    ]
    assert all(row["state"] != explain.CAUSE for row in result["sources"])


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
    # Both releases, and the changes the scenarios marked by hand.
    assert counts["markers"] == 2 + len(scenarios.MARKED)
    # The release topic's drop, a topic whose rate held, and support's Why
    # stories (``scenarios.STORIES``).
    stories = [story for story in scenarios.STORIES if story.project == "support"]
    assert counts["explanations"] == 2 + len(stories)
    # The usage report, and the report comparing its units by prompt version.
    assert counts["runs"] == 2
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


def _statements(captured, table: str) -> list[str]:
    return [
        query["sql"].lstrip()
        for query in captured.captured_queries
        if f'"{table}"' in query["sql"]
    ]


def test_a_reset_deletes_the_topics_rows_through_the_orm(organization, workspace):
    """A reset deletes a seeded project's map points, assignments and what
    people said of its readings through the ORM in one statement each, reading
    none of their rows, and its facts, which the cascade reads, a batch at a time by id. Another
    project's rows stay."""
    seeded, other = (
        Project.no_workspace_objects.create(
            name=name,
            organization=organization,
            workspace=workspace,
            model_type=AIModel.ModelTypes.GENERATIVE_LLM,
            trace_type="observe",
        )
        for name in ("seeded", "other")
    )
    for project in (seeded, other):
        for n in range(5):
            fact = TopicSessionFact.no_workspace_objects.create(
                project=project, unit_id=f"unit-{n}"
            )
            for model in (TopicAssignment, TopicMapPoint):
                model._base_manager.create(
                    project=project, lens="want", fact=fact, unit_id=fact.unit_id
                )
            TopicReadingVerdict.objects.create(
                project=project,
                lens="want",
                fact=fact,
                verdict="right",
                read_at=fact.read_at,
            )
    for model, table in (
        (TopicReadingVerdict, "tracer_topic_reading_verdict"),
        (TopicMapPoint, "tracer_topic_map_point"),
        (TopicAssignment, "tracer_topic_assignment"),
    ):
        with CaptureQueriesContext(connection) as captured:
            assert seed._delete_project_rows(model, seeded.pk, 2) == 5
        statements = _statements(captured, table)
        assert len(statements) == 1
        assert statements[0].upper().startswith("DELETE")
    with CaptureQueriesContext(connection) as captured:
        assert seed._delete_project_rows(TopicSessionFact, seeded.pk, 2) == 5
    removals = [
        sql
        for sql in _statements(captured, "tracer_topic_session_fact")
        if sql.upper().startswith("DELETE")
    ]
    # Five facts two at a time: three batches.
    assert len(removals) == 3
    for model in (
        TopicReadingVerdict,
        TopicMapPoint,
        TopicAssignment,
        TopicSessionFact,
    ):
        assert not _n(model, project_id=seeded.pk)
        assert _n(model, project_id=other.pk) == 5


# The update-safety gate (scripts/check_update_safety.py) asks a person to
# review any changed file holding a schema or mutation statement.
REPO_ROOT = Path(__file__).resolve().parents[3]
SEED_SOURCES = sorted(
    (REPO_ROOT / "futureagi/tracer/management/commands").glob("*insights_demo*.py")
)


def _update_safety():
    spec = importlib.util.spec_from_file_location(
        "check_update_safety_for_seed_tests",
        REPO_ROOT / "scripts/check_update_safety.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_no_seed_module_holds_a_schema_or_removal_statement():
    """The gate's own scan, docstrings included, finds no statement in any
    seed module: the Postgres Topics rows go through the ORM, and ClickHouse
    rows are only ever inserted."""
    gate = _update_safety()
    names = {path.name for path in SEED_SOURCES}
    assert {"seed_insights_demo.py", "_insights_demo_spans.py"} <= names
    for path in SEED_SOURCES:
        assert gate.schema_statements(path.read_bytes()) == [], path.name
        # Nor the words of one, however its text would be put together.
        words = path.read_text(encoding="utf-8")
        assert not re.search(r"\b(DELETE|TRUNCATE|DROP|ALTER)\b", words), path.name


def _copies(organization, workspace, spec) -> dict[int, Project]:
    """Every copy of a seeded project, retired or not, by generation."""
    found = {}
    for generation in range(5):
        pk = seed.project_id(organization.id, workspace.id, spec.key, generation)
        project = Project._base_manager.filter(pk=pk).first()
        if project is not None:
            found[generation] = project
    return found


def _replace(organization, workspace, spec) -> Project:
    project = seed.ensure_project(spec, organization, workspace, None)
    return seed.replace_project(spec, project, workspace, None)


def test_the_first_copy_keeps_the_id_it_always_had(organization, workspace):
    project = seed.ensure_project(seed.SUPPORT, organization, workspace, None)
    assert project.pk == seed.seed_id(
        organization.id, workspace.id, "project", "support"
    )
    assert project.metadata == {"seeded_by": seed.SEED_MARK}


def test_a_replaced_project_is_soft_deleted_and_its_next_copy_takes_over(
    auth_client, organization, workspace
):
    spec = seed.SUPPORT
    second = _replace(organization, workspace, spec)
    third = _replace(organization, workspace, spec)
    copies = _copies(organization, workspace, spec)
    assert sorted(copies) == [0, 1, 2]
    assert [copies[g].deleted for g in (0, 1, 2)] == [True, True, False]
    assert copies[0].deleted_at and copies[1].deleted_at
    assert (second.pk, third.pk) == (copies[1].pk, copies[2].pk)
    assert {copy.name for copy in copies.values()} == {spec.name}
    assert third.metadata == {"seeded_by": seed.SEED_MARK, "seed_generation": 2}
    # The next run finds the newest copy, as do the app's lists.
    found = seed.ensure_project(spec, organization, workspace, None)
    assert found.pk == third.pk
    listed = auth_client.get("/tracer/project/list_projects/")
    assert listed.status_code == 200, listed.content
    body = listed.content.decode()
    assert str(third.pk) in body
    assert str(copies[0].pk) not in body and str(second.pk) not in body
    assert auth_client.get(f"/tracer/project/{second.pk}/").status_code != 200


def test_an_earlier_copy_missing_does_not_bring_its_id_back(organization, workspace):
    """The generation is read from the copy itself, so an id whose
    ClickHouse rows may still be there is not handed out again."""
    second = _replace(organization, workspace, seed.SUPPORT)
    first = seed.project_id(organization.id, workspace.id, "support")
    Project._base_manager.filter(pk=first).delete()
    found = seed.ensure_project(seed.SUPPORT, organization, workspace, None)
    assert found.pk == second.pk
    third = _replace(organization, workspace, seed.SUPPORT)
    assert seed.generation_of(third) == 2


def test_a_copy_without_the_seeds_mark_is_never_taken_over(organization, workspace):
    first = seed.ensure_project(seed.SUPPORT, organization, workspace, None)
    Project._base_manager.filter(pk=first.pk).update(metadata={}, name="Mine now")
    with pytest.raises(CommandError, match="already exists"):
        seed.ensure_project(seed.SUPPORT, organization, workspace, None)
    kept = Project._base_manager.get(pk=first.pk)
    assert (kept.name, kept.metadata, kept.deleted) == ("Mine now", {}, False)


def test_the_help_says_earlier_trajectdb_rows_stay():
    parser = seed.Command().create_parser("manage.py", "seed_insights_demo")
    text = " ".join(parser.format_help().split())
    assert "TrajectDB rows of earlier runs are never removed" in text
    assert "keep costing storage" in text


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
        map_units=0,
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
    with pytest.raises(CommandError, match="--map-units"):
        _run(organization, workspace, map_units=seed.MAX_MAP_UNITS + 1)
    with pytest.raises(CommandError, match="--map-units"):
        _run(organization, workspace, map_units=-1)
    assert not Project._base_manager.filter(
        pk=seed.project_id(organization.id, workspace.id, "support")
    ).exists()


def test_the_held_lanes_are_read_as_a_live_run_reads_them(monkeypatch):
    from tracer.services.why import events as why_events

    asked = []

    def collect(project_, start, end, kinds=None, **_):
        asked.append(kinds)
        return {
            "sources": [
                {"source": "traffic", "state": "connected", "origin": "from Topics"},
                {"source": "eval", "state": "not_connected", "origin": ""},
            ],
            "events": [
                {"id": "traffic:t1:20261212T0000", "kind": "traffic"},
                {"id": "eval:c1:20261212T0000", "kind": "eval"},
            ],
        }

    monkeypatch.setattr(why_events, "collect", collect)
    start = datetime(2026, 12, 4, tzinfo=UTC)
    held = seed.postgres_lanes(Project(), start, start + timedelta(days=14))
    assert asked == [seed.HELD_LANES]
    # Only a lane the read found connected is claimed, with its changes.
    assert held["claimed"] == {"traffic": "from Topics"}
    assert [event["id"] for event in held["events"]] == ["traffic:t1:20261212T0000"]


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


# ── The conversation map ────────────────────────────────────────────────────
MAP_UNITS = 300


def _cos(a, b) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _pairs(vectors) -> float:
    """The mean cosine of every pair."""
    found = [_cos(a, b) for n, a in enumerate(vectors) for b in vectors[n + 1 :]]
    return sum(found) / len(found)


def _within_and_across(groups: dict) -> tuple[float, float]:
    """(mean cosine of pairs inside a group, mean cosine of pairs across
    two groups)."""
    within = [_pairs(vectors) for vectors in groups.values()]
    keys = sorted(groups)
    across = [
        _cos(a, b)
        for n, key in enumerate(keys)
        for other in keys[n + 1 :]
        for a in groups[key]
        for b in groups[other]
    ]
    return sum(within) / len(within), sum(across) / len(across)


def test_what_the_ai_did_follows_the_designed_rules():
    support, coding, voice = (
        seed.DID_SPECS[key] for key in ("support", "coding", "voice")
    )
    pick = support.pick
    assert pick("refund-status", "tool-failed", "unresolved") == "said-done-pending"
    assert pick("track-order", "timeout", "partial") == "retry-done"
    assert pick("cancel-sub", "repeated", "unresolved") == "discount-loop"
    assert pick("cancel-sub", "", "resolved") == "kb-answer"
    assert pick("login", "wrong-policy", "unresolved") == "old-policy"
    # A falls-short topic with no group of its own stays in Other.
    assert pick("login", "other", "unresolved") == ""
    assert pick("promo-code", "", "escalated") == "handoff-1"
    assert pick("refund-status", "", "resolved") == "lookup-answer"
    assert pick("product-questions", "", "resolved") == "kb-answer"
    assert coding.pick("explain", "", "resolved") == "explain-only"
    assert coding.pick("fix-test", "fake-api", "unresolved") == "made-up-api"
    assert coding.pick("fix-test", "", "escalated") == "handed-back"
    assert voice.pick("book", "", "resolved") == "calendar-booked"
    assert voice.pick("hours", "misheard", "partial") == "readback-no"
    assert support.said("said-done-pending", 3) == (
        "it said it was refunded but the tool said pending"
    )
    assert support.name("") == "Other"
    # Every group a rule can pick has a name of its own.
    named = {key for key, *_ in support.behaviours}
    picked = {group for _, group in support.from_short} | {
        support.escalated,
        support.tool,
        support.fallback,
    }
    assert picked <= named


def test_map_vectors_gather_by_group_and_the_release_failures_together():
    line = seed.Timeline(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))

    def writer():
        return seed.ProjectSeed(
            seed.SUPPORT, None, line, scale=1.0, batch=seed.DEFAULT_BATCH, user=None
        )

    support = writer()
    topics = {topic.key: topic for topic in seed.SUPPORT.want}
    shorts = {short.key: short for short in seed.SUPPORT.short}

    def vectors(index, topic, *, sub=None, short=None, feeling="neutral", **rest):
        return support._embeddings(
            index,
            topics[topic],
            sub,
            shorts.get(short or ""),
            feeling,
            rest.get("did", "kb-answer"),
            rest.get("release", False),
        )

    want = {
        key: [vectors(n * 100 + i, key)["want"] for i in range(20)]
        for n, key in enumerate(("track-order", "refund-status", "login", "warranty"))
    }
    within, across = _within_and_across(want)
    assert within > across + 0.4
    feel = {
        feeling: [
            vectors(500 + n * 100 + i, "track-order", feeling=feeling)["feel"]
            for i in range(20)
        ]
        for n, feeling in enumerate(seed.FEELINGS)
    }
    within, across = _within_and_across(feel)
    assert within > across + 0.4
    did = {
        group: [
            vectors(1000 + n * 100 + i, "login", did=group)["did"] for i in range(20)
        ]
        for n, group in enumerate(("lookup-answer", "handoff-1", "repeat-reply"))
    }
    within, across = _within_and_across(did)
    assert within > across + 0.4
    # Units in no group are spread out, as Other is.
    other = [vectors(2000 + i, "login", did="")["did"] for i in range(20)]
    assert _pairs(other) < _pairs(did["lookup-answer"]) - 0.3

    # The release's refund failures sit closer together than other refund
    # failures, in each grouping they are read in.
    def failure(index, release):
        return vectors(
            index,
            "refund-status",
            sub=0,
            short="tool-failed",
            feeling="frustrated",
            did="said-done-pending",
            release=release,
        )

    plain = [failure(3000 + i, False) for i in range(20)]
    release = [failure(4000 + i, True) for i in range(20)]
    for lens in ("want", "short", "did"):
        assert _pairs([v[lens] for v in release]) > _pairs([v[lens] for v in plain])

    # Unit length, the seed's width, and the same vectors for the same unit.
    one = plain[0]
    assert set(one) == {"want", "short", "feel", "did"}
    for vector in one.values():
        assert len(vector) == seed.EMBED_DIMS
        assert math.isclose(math.sqrt(_cos(vector, vector)), 1.0, abs_tol=1e-3)
    again = writer()._embeddings(
        3000,
        topics["refund-status"],
        0,
        shorts["tool-failed"],
        "frustrated",
        "said-done-pending",
        False,
    )
    assert again == one
    assert "short" not in vectors(9000, "login")


def test_the_seed_gives_map_vectors_and_lays_out_every_grouping(
    organization, workspace
):
    from tracer.services.topics import analytics, map_read

    end = _end()
    out = _run(organization, workspace, end=end, map_units=MAP_UNITS)
    project = _project(organization, workspace)
    config = TopicConfig._base_manager.get(project=project)
    assert list(config.lenses) == ["want", "short", "feel"]
    facts = TopicSessionFact._base_manager.filter(project=project)
    total = facts.count()
    mapped = facts.exclude(embed_model="")
    # An even hash-picked share of about MAP_UNITS units.
    assert abs(mapped.count() - min(MAP_UNITS, total)) <= 0.2 * MAP_UNITS
    assert not facts.filter(embed_model="").exclude(embeddings={}).exists()

    short_facts = set(
        TopicAssignment._base_manager.filter(project=project, lens="short").values_list(
            "fact_id", flat=True
        )
    )
    for fact_id, embeddings, model in mapped.values_list(
        "id", "embeddings", "embed_model"
    ):
        assert model == seed.EMBED_MODEL
        lenses = {"want", "feel", "did"}
        if fact_id in short_facts:
            lenses.add("short")
        assert set(embeddings) == lenses
        assert all(len(vector) == seed.EMBED_DIMS for vector in embeddings.values())

    # Every unit is read in the two groupings the map adds.
    for lens, topics in (
        ("feel", len(seed.FEEL_TOPICS)),
        ("did", len(seed.DID_SPECS["support"].behaviours)),
    ):
        assert Topic._base_manager.filter(project=project, lens=lens).count() == topics
        assert (
            TopicAssignment._base_manager.filter(project=project, lens=lens).count()
            == total
        )

    # Each grouping is laid out: one position per unit that carries the
    # grouping's vector, and the map reads them back.
    window = (end - timedelta(days=14), end)
    for lens in seed.MAP_LENSES:
        layout = TopicMapLayout._base_manager.get(project=project, lens=lens)
        points = TopicMapPoint._base_manager.filter(
            project=project, lens=lens, layout_version=layout.layout_version
        )
        assert points.count() == mapped.filter(embeddings__has_key=lens).count()
        model = map_read.map_model(
            project,
            lens,
            window=window,
            unit_ids=None,
            topic_id=None,
            max_points=6000,
            compare=False,
        )
        assert model["meta"]["state"] == "ok"
        assert model["points"]
        assert any(cluster["dots"] for cluster in model["clusters"])
    assert "Map of support-agent: want" in out

    # "How it feels" reads as a grouping of the Topics tab.
    feel = analytics.overview(
        project,
        "feel",
        window=(end - timedelta(days=7), end),
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        sort=None,
        with_why=False,
    )
    assert feel["topics"]
    assert {row["name"] for row in feel["topics"]} <= set(seed.FEEL_NAMES.values())
    assert feel["other"]["sessions"] == 0

    # A reset writes the same vectors again and replaces the layouts.
    before = dict(mapped.values_list("id", "embeddings"))
    _run(organization, workspace, end=end, map_units=MAP_UNITS, reset=True)
    after = dict(facts.exclude(embed_model="").values_list("id", "embeddings"))
    assert after == before
    assert TopicMapLayout._base_manager.filter(project=project).count() == len(
        seed.MAP_LENSES
    )


def test_no_map_units_write_no_vectors_and_no_layout(organization, workspace):
    out = _run(organization, workspace, map_units=0)
    ids = [
        seed.project_id(organization.id, workspace.id, spec.key)
        for spec in seed.PROJECTS
    ]
    assert (
        not TopicSessionFact._base_manager.filter(project_id__in=ids)
        .exclude(embed_model="")
        .exists()
    )
    assert not TopicMapLayout._base_manager.filter(project_id__in=ids).exists()
    assert "Map of" not in out
