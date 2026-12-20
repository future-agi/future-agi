"""The demo seed's before/after report (``_insights_demo_compare``): a
completed report on the same project that compares the units of a completed
report by the prompt version each ran, measured again over copies of those
units, with what differs between the groups written by the report's own
contrast stage from the numbers, and its findings from those statements."""

from datetime import UTC, datetime, timedelta

import pytest

from tracer.management.commands import _insights_demo_compare as demo_compare
from tracer.models.insights import InsightConfig, InsightRun, InsightUnit

pytestmark = pytest.mark.django_db

QUESTION = "What do Prompt v2.4 sessions do differently from earlier versions?"
TOPS = [
    {
        "id": "refund",
        "name": "Refund status",
        "level": 1,
        "parent_id": None,
        "children": [],
    },
    {
        "id": "track",
        "name": "Track order",
        "level": 1,
        "parent_id": None,
        "children": [],
    },
]
START = datetime(2026, 12, 4, tzinfo=UTC)
END = datetime(2026, 12, 18, tzinfo=UTC)


def _source(project, user):
    config = InsightConfig.no_workspace_objects.create(
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=user,
        name="What do customers need help with?",
        unit="sessions",
        lens="usage",
        question="What do customers need help with?",
        taxonomy={"tops": TOPS, "subs": []},
        scope={
            "preset": "Custom",
            "filters": [],
            "window": [START.isoformat(), END.isoformat()],
        },
    )
    run = InsightRun.no_workspace_objects.create(
        config=config,
        project=project,
        organization_id=project.organization_id,
        workspace_id=project.workspace_id,
        created_by=user,
        status="completed",
        stage="done",
        unit="sessions",
        scope=config.scope,
        settings={"lens": "usage", "question": config.question, "attributes": []},
        population_size=500,
        sample_size=42,
        analysed_count=42,
        result={"taxonomy": {"tops": TOPS, "subs": []}},
        started_at=END - timedelta(minutes=2),
        finished_at=END,
        source_created_at=START,
    )

    def add(n, version, category, outcome):
        return InsightUnit(
            run=run,
            unit_id=f"session-{n}",
            session_id=f"session-{n}",
            time=START + timedelta(hours=n),
            content=f"Customer {n} asks about {category}",
            status="done",
            included=True,
            category_id=category,
            facets={
                "outcome": outcome,
                "failure_present": False,
                "attributes": {"prompt_version": version} if version else {},
            },
            metrics={"turns": 3, "errors": 0},
        )

    units = []
    for i in range(12):
        units.append(add(i, "v2.4", "refund", "unresolved" if i < 10 else "resolved"))
    for i in range(12, 20):
        units.append(add(i, "v2.4", "track", "resolved"))
    for i in range(20, 26):
        units.append(add(i, "v2.3", "refund", "unresolved" if i == 20 else "resolved"))
    for i in range(26, 40):
        units.append(add(i, "v2.3", "track", "resolved"))
    # Two units without a version: in neither group.
    units += [add(40, None, "refund", "resolved"), add(41, None, "track", "resolved")]
    InsightUnit.objects.bulk_create(units)
    return run


def test_the_compare_report_is_seeded_from_a_completed_report(observe_project, user):
    source = _source(observe_project, user)
    run = demo_compare.seed_compare_report(
        source,
        question=QUESTION,
        groups={"a": "Prompt v2.4", "b": "earlier versions"},
        group_of=demo_compare.by_attribute("prompt_version", "v2.4"),
        split={"lane": "prompt", "value": "00000000-0000-4000-8000-0000000000a4"},
    )
    assert run.id == demo_compare.compare_run_id(source.id)
    assert run.status == "completed"
    assert run.config.question == QUESTION
    assert run.scope["compare"] == {
        "a": {"label": "Prompt v2.4"},
        "b": {"label": "earlier versions"},
        "split": {"lane": "prompt", "value": "00000000-0000-4000-8000-0000000000a4"},
    }
    # The copies carry their group; the units without a version are left out.
    groups = dict(
        InsightUnit.objects.filter(run=run).values_list("unit_id", "metrics__group")
    )
    assert len(groups) == 40
    assert list(groups.values()).count("a") == 20
    assert "session-40" not in groups

    contrast = run.result["contrast"]
    assert contrast["status"] == "measured"
    assert contrast["groups"] == {
        "a": {"label": "Prompt v2.4", "n": 20},
        "b": {"label": "earlier versions", "n": 20},
    }
    first = contrast["differences"][0]
    assert first["id"] == "unresolved:refund"
    assert first["evidence"] == {
        "a": ["session-0", "session-1"],
        "b": ["session-21", "session-22"],
    }
    # Number first, as the usage report's findings read.
    assert contrast["statements"][0]["headline"] == (
        "10 of 12 (83%) · Refund status: Prompt v2.4 sessions end unresolved, "
        "vs 1 of 6 (17%) in earlier versions"
    )
    # The findings are the statements, the notable one first and high.
    findings = run.result["summary"]["findings"]
    assert [f["headline"] for f in findings] == [
        s["headline"] for s in contrast["statements"]
    ]
    assert findings[0]["severity"] == "high"
    assert findings[0]["category_ids"] == ["refund"]
    assert run.result["summary"]["status"] == "complete"
    # The categories are measured again over the 40 copies.
    counts = {c["id"]: c["stats"]["count"] for c in run.result["categories"]}
    assert counts == {"refund": 18, "track": 22}


def test_a_reseed_replaces_the_same_report(observe_project, user):
    source = _source(observe_project, user)
    for _ in range(2):
        run = demo_compare.seed_compare_report(
            source,
            question=QUESTION,
            groups={"a": "Prompt v2.4", "b": "earlier versions"},
            group_of=demo_compare.by_attribute("prompt_version", "v2.4"),
            windows={
                "a": [(START + timedelta(days=7)).isoformat(), END.isoformat()],
                "b": [START.isoformat(), (START + timedelta(days=7)).isoformat()],
            },
        )
    assert InsightRun.no_workspace_objects.filter(id=run.id).count() == 1
    assert InsightConfig.no_workspace_objects.filter(id=run.config_id).count() == 1
    assert InsightUnit.objects.filter(run=run).count() == 40


def test_groups_with_neither_a_split_nor_their_days_are_refused(observe_project, user):
    source = _source(observe_project, user)
    with pytest.raises(ValueError):
        demo_compare.seed_compare_report(
            source,
            question=QUESTION,
            groups={"a": "Prompt v2.4", "b": "earlier versions"},
            group_of=demo_compare.by_attribute("prompt_version", "v2.4"),
        )
    assert not InsightRun.no_workspace_objects.filter(
        id=demo_compare.compare_run_id(source.id)
    ).exists()
