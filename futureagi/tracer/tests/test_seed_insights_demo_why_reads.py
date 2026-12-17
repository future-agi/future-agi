"""The seeded Refund status explanation reads its comparison and its split
from the seeded sessions the way a live run reads them, so the demo's
snapshot carries what a fresh run of the same drop shows: the grid by
model, the other numbers the release moved, the balance check, and the
change split by the attribute it moved most unevenly across with the
other scored splits kept."""

import pytest

from tracer.management.commands import seed_insights_demo as seed
from tracer.models.why import WhyExplanation
from tracer.tests.test_seed_insights_demo import (
    STORY_SCALE,
    _end,
    _fresh_cache,  # noqa: F401  (autouse)
    _project,
    _run,
)

pytestmark = pytest.mark.django_db


def test_the_seeded_explanation_reads_like_a_live_run(organization, workspace):
    _run(organization, workspace, scale=STORY_SCALE, end=_end())
    project = _project(organization, workspace)
    explanation = WhyExplanation.no_workspace_objects.get(
        pk=seed.explanation_id(project.id)
    )
    result = explanation.result
    assert result["verdict"]["kind"] == "cause"
    cause = result["cause_event_id"]
    compared = result["comparisons"][cause]
    # The seeded v2.4 sessions resolve far less than the v2.3 ones on the
    # same days.
    assert compared["with"]["value"] < compared["without"]["value"] - 20
    assert compared["p"] < 0.0001
    # Read live: the grid by model, the other numbers and the balance check.
    grid = compared["interaction_grid"]
    assert grid["by"] == "model"
    levels = {column["level"] for column in grid["columns"]}
    assert levels == {"gpt-5.1-mini", "claude-haiku-5-5"}
    moved = {row["metric"] for row in compared["also_moved"]}
    assert {"escalation_rate", "cost_per_session"} <= moved
    assert [row["name"] for row in compared["balance"]["dimension"]] == [
        "day",
        "model",
    ]
    # The verdict names the topic's measure as one phrase.
    assert "the Refund status resolution rate" in result["verdict"]["sentence"]
    # Split by the attribute it moved most unevenly across, never by the
    # cause's own prompt version, with the others scored and kept.
    split = result["decompose"]
    assert split["segment_key"].startswith("attr:")
    assert split["segment_key"] != "attr:prompt_version"
    scored = [item["key"] for item in split["scored"]]
    assert scored[0] == split["segment_key"]
    assert {"attr:channel", "attr:language", "attr:model"} <= set(scored)
    assert set(split["splits"]) <= set(scored)


def test_the_seeded_explanation_reads_the_sources_a_live_run_finds(
    organization, workspace, monkeypatch
):
    """Saved before any span existed, the snapshot claimed two sources;
    once the spans are written it reads the lanes a live run finds, and its
    "Likely" is capped only by the sources still not connected."""
    from tracer.services.why import events as why_events
    from tracer.services.why import lanes

    _run(organization, workspace, scale=STORY_SCALE, end=_end())
    project = _project(organization, workspace)
    before = WhyExplanation.no_workspace_objects.get(
        pk=seed.explanation_id(project.id)
    ).result
    assert len(before["confidence_capped_by"]) == 6
    live = {lane: "from spans" for lane in ("prompt", "model", "agent", "tool")}
    monkeypatch.setattr(
        why_events,
        "collect",
        lambda project, start, end, **_: {
            "events": [],
            "sources": lanes.source_states(live),
        },
    )
    assert "4 connected sources" in seed.align_lanes(project)
    after = WhyExplanation.no_workspace_objects.get(
        pk=seed.explanation_id(project.id)
    ).result
    assert set(after["confidence_capped_by"]) == {"kb", "gateway", "eval", "traffic"}
    assert after["verdict"]["kind"] == "cause"
    assert after["cause_event_id"] == before["cause_event_id"]
    # Read again, nothing changes.
    assert seed.align_lanes(project) == ""
