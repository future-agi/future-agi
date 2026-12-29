"""The "Show all pairs" heat grid of Who is hit hardest (E19 hurt grid=1,
F162 and the grid half of F163)."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from tracer.services.topics import measures
from tracer.services.topics.explore import hurt_grid
from tracer.services.topics.explore.hurt_grid import (
    OTHER,
    UNSET,
    bucketize,
    build_grid,
    cells_gap,
    cells_ratio,
    grid_for,
    measure_of,
    prop_of,
    quartile_cuts,
)

pytestmark = [pytest.mark.unit]

UNITS = {"one": "session", "many": "sessions"}
END = datetime(2026, 12, 9, tzinfo=UTC)
WINDOW = (END - timedelta(days=7), END)


@pytest.fixture(autouse=True)
def _split_rules(monkeypatch):
    # The grid follows Split view's rule; pin it so these cases do not
    # depend on filters-split-3's module being present.
    monkeypatch.setattr(hurt_grid, "_split_rules", lambda: (30, 0.08))


def _facts(topic, n, hits, values):
    """``n`` facts in ``topic``; the first ``hits`` count for the measure;
    ``values`` is a dict or a function of the index."""
    out = []
    for i in range(n):
        vals = values(i) if callable(values) else dict(values)
        out.append({"topic_id": topic, "hit": i < hits, "values": vals})
    return out


def _gap(facts, topics, attributes, **kw):
    return build_grid(
        facts,
        topics,
        attributes,
        mode="gap",
        measure_id="resolution_rate",
        hib=True,
        units=UNITS,
        **kw,
    )


# ---------------------------------------------------------------- cells


def test_gap_cells_are_worse_at_eight_points_and_thirty_sessions():
    cell = cells_gap(
        n=60,
        hits=30,
        topic_n=200,
        topic_hits=156,
        hib=True,
        folded=False,
        min_cell=30,
        worse_points=0.08,
    )
    assert cell["value"] == pytest.approx(0.5)
    assert cell["rest"] == pytest.approx(126 / 140)
    assert cell["gap"] == pytest.approx(0.4)
    assert cell["worse"] is True
    assert cell["sev"] == pytest.approx(1.0)
    assert cell["extra"] == pytest.approx(60 * 0.4)

    small_gap = cells_gap(
        n=60,
        hits=50,
        topic_n=200,
        topic_hits=176,
        hib=True,
        folded=False,
        min_cell=30,
        worse_points=0.08,
    )
    assert (
        small_gap["gap"] < 0.08
        and small_gap["worse"] is False
        and small_gap["sev"] is None
    )

    few = cells_gap(
        n=20,
        hits=0,
        topic_n=200,
        topic_hits=150,
        hib=True,
        folded=False,
        min_cell=30,
        worse_points=0.08,
    )
    assert few["too_few"] is True and few["worse"] is False

    folded = cells_gap(
        n=60,
        hits=0,
        topic_n=200,
        topic_hits=140,
        hib=True,
        folded=True,
        min_cell=30,
        worse_points=0.08,
    )
    assert folded["worse"] is False

    # Lower is better: a higher value is worse.
    lower = cells_gap(
        n=60,
        hits=30,
        topic_n=200,
        topic_hits=44,
        hib=False,
        folded=False,
        min_cell=30,
        worse_points=0.08,
    )
    assert lower["gap"] == pytest.approx(0.5 - 14 / 140)
    assert lower["worse"] is True


def test_ratio_cells_are_worse_at_one_and_a_half_times():
    cell = cells_ratio(
        n=90, group_total=300, topic_n=120, all_n=1000, folded=False, min_cell=30
    )
    assert cell["value"] == pytest.approx(0.3)
    assert cell["rest_rate"] == pytest.approx(30 / 700)
    assert cell["ratio"] == pytest.approx(7.0)
    assert cell["worse"] is True
    assert cell["group_total"] == 300
    assert cell["sev"] == pytest.approx(1.0)
    assert cell["extra"] == pytest.approx(90 - 300 * 120 / 1000)

    calm = cells_ratio(
        n=40, group_total=300, topic_n=120, all_n=1000, folded=False, min_cell=30
    )
    assert calm["ratio"] < 1.5 and calm["worse"] is False
    assert (
        cells_ratio(
            n=90, group_total=300, topic_n=120, all_n=1000, folded=True, min_cell=30
        )["worse"]
        is False
    )


def test_bucketize_top_values_other_unset_and_quarters():
    top = {"v2.4", "v2.3"}
    assert bucketize("v2.4", "string", top=top) == "v2.4"
    assert bucketize("v1.0", "string", top=top) == OTHER
    assert bucketize(None, "string", top=top) == UNSET
    assert bucketize(True, "bool", top={"true", "false"}) == "true"
    cuts = quartile_cuts([float(x) for x in range(1, 101)])
    assert bucketize(1, "number", cuts=cuts) == "q1"
    assert bucketize(40, "number", cuts=cuts) == "q2"
    assert bucketize(70, "number", cuts=cuts) == "q3"
    assert bucketize(100, "number", cuts=cuts) == "q4"
    assert bucketize("n/a", "number", cuts=cuts) == UNSET


def test_measure_falls_back_to_resolution_for_behaviour_and_cost():
    for measure in ("signal_reasked", "cost_per_session", "latency_p95", "", None):
        assert measure_of(measure) == "resolution_rate"
    for measure in ("escalation_rate", "ended_badly", "eval:abc", "attr:thumbs_down"):
        assert measure_of(measure) == measure


def test_prop_of_accepts_dicts_and_bare_keys():
    assert prop_of("prompt_version") == {
        "key": "prompt_version",
        "type": "system",
        "value_type": None,
        "label": "Prompt version",
    }
    assert prop_of("metadata.plan_tier")["label"] == "Plan tier"
    assert prop_of("annotation.quality")["type"] == "annotation"
    assert prop_of({"key": "eval:e1", "label": "Tone"})["type"] == "eval"
    assert (
        prop_of(
            {
                "key": "plan",
                "type": "attribute",
                "value_type": "string",
                "label": "Plan",
            }
        )["label"]
        == "Plan"
    )


def test_a_fact_value_never_holds_skill_file_read_evidence():
    path = "/srv/skills/pdf-tools/SKILL.md"
    attrs = {
        "fi.skill": json.dumps({"name": "pdf-tools"}),
        "fi.skill.files_read.used": True,
        "agent.fi.skill": json.dumps(
            {"name": "pdf-tools", "files_read": {"path": path}}
        ),
        "plan": "business",
    }

    assert hurt_grid.raw_value(prop_of("plan"), attrs, {}) == "business"
    assert hurt_grid.raw_value(prop_of("fi.skill"), attrs, {}) is None
    cleaned = hurt_grid.raw_value(prop_of("agent.fi.skill"), attrs, {})
    assert cleaned == '{"name": "pdf-tools"}'
    assert hurt_grid.hit_of("attr:fi.skill.files_read.used", "", {}, {}, attrs) is None


def test_hit_of_outcome_measures_follow_the_measure_catalogue():
    outcomes = (
        "resolved",
        "partially_resolved",
        "escalated",
        "unresolved",
        "abandoned",
        "unclear",
        "",
    )
    for measure in measures.RATE_OUTCOMES:
        for outcome in outcomes:
            assert hurt_grid.hit_of(measure, outcome, {}, {}, {}) == (
                outcome in measures.RATE_OUTCOMES[measure]
            ), (measure, outcome)
    assert hurt_grid.hit_of("ended_badly", "partially_resolved", {}, {}, {}) is False


# ---------------------------------------------------------------- the grid


def _two_topics():
    refund = _facts("refund", 60, 30, {"prompt_version": "v2.4"}) + _facts(
        "refund", 140, 126, {"prompt_version": "v2.3"}
    )
    track = _facts("track", 50, 45, {"prompt_version": "v2.4"}) + _facts(
        "track", 50, 45, {"prompt_version": "v2.3"}
    )
    topics = [
        {"topic_id": "refund", "name": "Refund status"},
        {"topic_id": "track", "name": "Track"},
    ]
    return refund + track, topics


def test_rows_and_columns_without_a_worse_cell_are_pruned():
    facts, topics = _two_topics()
    grid = _gap(facts, topics, ["prompt_version"])
    assert grid["mode"] == "gap"
    assert [c["v"] for c in grid["columns"]] == ["v2.4"]
    assert grid["columns"][0]["key_label"] == "Prompt version"
    assert grid["attributes"] == [
        {
            "key": "prompt_version",
            "label": "Prompt version",
            "type": "system",
            "kind": "enum",
        }
    ]
    rows = {r["topic_id"]: r for r in grid["rows"]}
    assert rows["refund"]["quiet"] is False
    assert rows["track"]["quiet"] is True
    assert grid["quiet_count"] == 1
    cell = rows["refund"]["cells"][0]
    assert cell["worse"] is True and cell["sessions"] == 60
    assert cell["value"] == pytest.approx(0.5)
    assert rows["refund"]["all"] == pytest.approx(156 / 200)
    assert rows["refund"]["sessions"] == 200
    assert grid["measure"] == {
        "id": "resolution_rate",
        "label": "Resolution rate",
        "unit": "pct",
        "higher_is_better": True,
    }
    assert grid["unit_label"] == UNITS


def test_the_measure_takes_the_project_words():
    assert hurt_grid.measure_label("resolution_rate", UNITS) == "Resolution rate"
    runs = {"one": "run", "many": "runs"}
    calls = {"one": "call", "many": "calls"}
    assert hurt_grid.measure_label("resolution_rate", runs) == "Task completed"
    assert hurt_grid.measure_label("resolution_rate", calls) == "Call resolved"
    assert hurt_grid.measure_label("escalation_rate", calls) == "Transfer rate"
    assert hurt_grid.measure_label("ended_badly", runs) == "Ended badly"


def test_all_low_marks_a_topic_ten_points_under_the_project():
    facts = _facts("bad", 100, 50, {"k": "a"}) + _facts("good", 400, 380, {"k": "a"})
    topics = [{"topic_id": "good", "name": "Good"}, {"topic_id": "bad", "name": "Bad"}]
    grid = _gap(facts, topics, ["k"])
    rows = {r["topic_id"]: r for r in grid["rows"]}
    assert rows["bad"]["all_low"] is True
    assert rows["good"]["all_low"] is False


def test_other_and_not_set_are_never_called_out():
    def values(i):
        # 11 named values: the 11th folds into Other; every 5th is unset.
        if i % 5 == 0:
            return {}
        return {"plan": f"p{i % 11}"}

    facts = _facts("t", 400, 200, values)
    grid = _gap(facts, [{"topic_id": "t", "name": "T"}], ["plan"])
    assert all(not c["is_other"] and not c["is_unset"] for c in grid["columns"])


def test_numbers_split_into_quarters_per_topic_with_ranges():
    facts = _facts("t", 200, 0, lambda i: {"latency_ms": float(i + 1)})
    # The lowest quarter (1–50) fails, everything above resolves.
    for f in facts:
        f["hit"] = f["values"]["latency_ms"] > 50
    prop = prop_of(
        {
            "key": "latency_ms",
            "type": "attribute",
            "value_type": "number",
            "label": "Latency",
        }
    )
    full = hurt_grid._attribute_grid(
        prop,
        facts,
        [{"topic_id": "t"}],
        mode="gap",
        hib=True,
        min_cell=30,
        worse_points=0.08,
    )
    assert [c["label"] for c in full["columns"]] == [
        "Lowest",
        "Low-mid",
        "High-mid",
        "Highest",
    ]
    assert all(c["range"] for c in full["columns"])
    first = full["cells"]["t"][0]
    assert first["range"] == {"lo": 1.0, "hi": 50.0}
    assert first["worse"] is True
    assert first["filter"]["filter_config"]["filter_op"] == "between"

    grid = _gap(facts, [{"topic_id": "t", "name": "T"}], [prop])
    assert [c["label"] for c in grid["columns"]] == ["Lowest"]
    assert grid["attributes"][0]["kind"] == "buckets"


def test_ratio_mode_compares_against_everyone_project_wide():
    facts = _facts("slow", 90, 0, {"plan": "free"}) + _facts(
        "slow", 30, 0, {"plan": "pro"}
    )
    facts += [
        {"topic_id": None, "hit": None, "values": {"plan": "free"}} for _ in range(210)
    ]
    facts += [
        {"topic_id": None, "hit": None, "values": {"plan": "pro"}} for _ in range(670)
    ]
    grid = build_grid(
        facts,
        [{"topic_id": "slow", "name": "Slow replies"}],
        ["plan"],
        mode="ratio",
        measure_id="resolution_rate",
        hib=True,
        units=UNITS,
    )
    assert grid["mode"] == "ratio"
    assert [c["v"] for c in grid["columns"]] == ["free"]
    cell = grid["rows"][0]["cells"][0]
    assert cell["group_total"] == 300
    assert cell["ratio"] == pytest.approx(7.0)
    assert grid["rows"][0]["all"] == pytest.approx(120 / 1000)


def test_at_most_three_attributes_within_the_column_cap_first_kept():
    def values(i):
        # Four attributes, each with one failing value on the first 60 units.
        bad = i < 60
        return {
            "a": "bad" if bad else "ok",
            "b": "bad" if bad else "ok",
            "c": "bad" if bad else "ok",
            "d": "bad" if i < 40 else "ok",
        }

    facts = _facts("t", 300, 0, values)
    for f in facts:
        f["hit"] = f["values"]["a"] == "ok"
    topics = [{"topic_id": "t", "name": "T"}]
    grid = _gap(facts, topics, ["a", "b", "c", "d"])
    assert len(grid["attributes"]) == 3

    # A cap of one column keeps only the best attribute.
    capped = _gap(facts, topics, ["a", "b", "c", "d"], max_columns=1)
    assert len(capped["attributes"]) == 1


def test_a_key_no_fact_carries_gives_no_columns_and_every_row_quiet():
    facts, topics = _two_topics()
    grid = _gap(facts, topics, ["nope"])
    assert grid["columns"] == []
    assert grid["attributes"] == []
    assert all(r["quiet"] for r in grid["rows"])
    assert grid["quiet_count"] == 2


def test_cell_filters_follow_the_property():
    facts, topics = _two_topics()
    grid = _gap(
        facts, topics, [{"key": "plan_tier", "type": "attribute", "label": "Plan tier"}]
    )
    assert grid["columns"] == []  # no values: nothing to filter
    model = hurt_grid.wire_filter(prop_of("model"), "gpt-5", "string", None)
    assert model["filter_config"] == {
        "col_type": "SYSTEM_METRIC",
        "filter_type": "text",
        "filter_op": "in",
        "filter_value": ["gpt-5"],
    }
    # Prompt version has no Observe column, so no value filter.
    assert (
        hurt_grid.wire_filter(prop_of("prompt_version"), "v2.4", "string", None) is None
    )
    assert hurt_grid.wire_filter(prop_of("model"), OTHER, "string", None) is None


# ---------------------------------------------------------------- grid_for (DB)


def _fact(project, at, outcome, attrs):
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=str(uuid.uuid4()),
        user_id="",
        started_at=at,
        last_seen_at=at,
        summary="",
        lens_readings={},
        outcome=outcome,
        sentiment=None,
        feeling="",
        failure_present=False,
        failure_mode="",
        signals={},
        no_tool=False,
        silent_failure=False,
        language="",
        quotes=[],
        broke_turn=None,
        metrics={},
        attrs=attrs,
        evals={},
        embeddings={},
        embed_model="hash-v1",
        reading_mode="model",
        reads=1,
        read_at=at,
    )


@pytest.mark.django_db
def test_grid_for_works_with_the_contract_keywords_only(observe_project):
    from tracer.models.topics import Topic, TopicAssignment, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    handoff = Topic.objects.create(project=project, lens="want", name="Talk to a human")
    Topic.objects.filter(id=handoff.id).update(expected_handoff=True)
    at = END - timedelta(days=2)
    rows = [("v2.4", 60, 30), ("v2.3", 140, 126)]
    for version, n, resolved in rows:
        for i in range(n):
            fact = _fact(
                project,
                at,
                "resolved" if i < resolved else "unresolved",
                {"prompt_version": version},
            )
            TopicAssignment.objects.create(
                project=project,
                lens="want",
                fact=fact,
                unit_id=fact.unit_id,
                started_at=at,
                topic=refund,
                assigned_by="centroid",
                taxonomy_version=1,
            )
    for _ in range(40):
        fact = _fact(project, at, "escalated", {"prompt_version": "v2.4"})
        TopicAssignment.objects.create(
            project=project,
            lens="want",
            fact=fact,
            unit_id=fact.unit_id,
            started_at=at,
            topic=handoff,
            assigned_by="centroid",
            taxonomy_version=1,
        )

    grid = grid_for(
        project,
        lens="want",
        window=WINDOW,
        unit_ids=None,
        attributes=[
            {
                "key": "prompt_version",
                "type": "system",
                "value_type": "string",
                "label": "Prompt version",
            }
        ],
    )
    assert grid["mode"] == "gap"
    assert grid["sampled"] is False
    assert [r["name"] for r in grid["rows"]] == ["Refund status"]
    assert [c["v"] for c in grid["columns"]] == ["v2.4"]
    assert grid["rows"][0]["cells"][0]["worse"] is True

    # A cost measure falls back to resolution rate.
    fallback = grid_for(
        project,
        lens="want",
        window=WINDOW,
        unit_ids=None,
        attributes=["prompt_version"],
        measure_id="cost_per_session",
    )
    assert fallback["measure"]["id"] == "resolution_rate"


@pytest.mark.django_db
@pytest.mark.parametrize("measure", ["resolution_rate", "ended_badly", "error_share"])
def test_grid_for_counts_every_fact_as_each_fact_read_on_its_own(
    observe_project, measure
):
    """The grouped read gives the grid the facts read one by one give: every
    fact, its topic (or none), whether it counts and each attribute's value
    (text, empty, yes/no, numbers, missing)."""
    from tracer.models.topics import (
        Topic,
        TopicAssignment,
        TopicConfig,
        TopicSessionFact,
    )

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    track = Topic.objects.create(project=project, lens="want", name="Track")
    at = END - timedelta(days=2)
    outcomes = [
        "resolved",
        "unresolved",
        "escalated",
        "abandoned",
        "unclear",
        "partially_resolved",
    ]
    for i in range(260):
        attrs = {
            "prompt_version": "v2.4" if i % 3 else "v2.3",
            "plan": ["free", "team", "", True][i % 4],
            "retries": (i % 7) * 1.5,
        }
        if i % 11 == 0:
            del attrs["plan"]
        fact = _fact(project, at, outcomes[i % len(outcomes)], attrs)
        TopicSessionFact.objects.filter(id=fact.id).update(
            metrics={"error_count": i % 3}
        )
        if i % 13:
            TopicAssignment.objects.create(
                project=project,
                lens="want",
                fact=fact,
                unit_id=fact.unit_id,
                started_at=at,
                topic=refund if i % 2 else track,
                assigned_by="centroid",
                taxonomy_version=1,
            )
    attributes = [
        prop_of("prompt_version"),
        {"key": "plan", "type": "attribute", "value_type": None, "label": "Plan"},
        {
            "key": "retries",
            "type": "attribute",
            "value_type": "number",
            "label": "Retries",
        },
    ]
    placed = {
        a.fact_id: str(a.topic_id)
        for a in TopicAssignment.objects.filter(project=project, lens="want")
    }
    facts = [
        {
            "topic_id": placed.get(f.id),
            "hit": hurt_grid.hit_of(measure, f.outcome, f.metrics, f.evals, f.attrs),
            "values": {
                p["key"]: hurt_grid.raw_value(p, f.attrs, f.evals) for p in attributes
            },
        }
        for f in TopicSessionFact.objects.filter(project=project)
    ]
    sizes = {
        tid: sum(1 for f in facts if f["topic_id"] == tid)
        for tid in (str(refund.id), str(track.id))
    }
    topics = sorted(
        (
            {"topic_id": str(t.id), "name": t.name}
            for t in (refund, track)
            if sizes[str(t.id)]
        ),
        key=lambda t: (-sizes[t["topic_id"]], t["name"].lower()),
    )
    expected = build_grid(
        facts,
        topics,
        attributes,
        mode="gap",
        measure_id=measure,
        hib=hurt_grid.higher_is_better(measure),
        units=UNITS,
    )

    grid = grid_for(
        project,
        lens="want",
        window=WINDOW,
        unit_ids=None,
        attributes=attributes,
        measure_id=measure,
    )

    assert grid == expected
    assert sum(row["sessions"] for row in grid["rows"]) == sum(sizes.values())


@pytest.mark.django_db
def test_grid_for_reads_no_skill_file_read_evidence(observe_project):
    """The grouped read never reads a key whose values are never read back
    (no column), and reads each value without the evidence, as each fact
    read on its own reads it: a value that reads as nothing is not set."""
    from tracer.models.topics import Topic, TopicAssignment, TopicConfig

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    at = END - timedelta(days=2)
    path = "/srv/skills/pdf-tools/SKILL.md"
    # Cut short, so nothing of it can be shown free of evidence.
    cut_short = '{"files_read": {"path": "' + path + '"'
    named = json.dumps({"name": "pdf-tools", "files_read": {"path": path}})
    stored = []
    for i in range(120):
        attrs = {"fi.skill": "pdf-tools", "agent.fi.skill": [cut_short, named][i % 2]}
        if i % 3 == 0:
            attrs["agent.fi.skill"] = "csv-tools"
        outcome = "unresolved" if attrs["agent.fi.skill"] == named else "resolved"
        fact = _fact(project, at, outcome, attrs)
        stored.append(fact)
        TopicAssignment.objects.create(
            project=project,
            lens="want",
            fact=fact,
            unit_id=fact.unit_id,
            started_at=at,
            topic=refund,
            assigned_by="centroid",
            taxonomy_version=1,
        )
    readable = [prop_of("agent.fi.skill")]
    facts = [
        {
            "topic_id": str(refund.id),
            "hit": hurt_grid.hit_of("resolution_rate", f.outcome, {}, {}, f.attrs),
            "values": {p["key"]: hurt_grid.raw_value(p, f.attrs, {}) for p in readable},
        }
        for f in stored
    ]
    expected = build_grid(
        facts,
        [{"topic_id": str(refund.id), "name": refund.name}],
        readable,
        mode="gap",
        measure_id="resolution_rate",
        hib=True,
        units=UNITS,
    )

    grid = grid_for(
        project,
        lens="want",
        window=WINDOW,
        unit_ids=None,
        attributes=[prop_of("fi.skill"), *readable],
    )

    assert grid == expected
    assert [a["key"] for a in grid["attributes"]] == ["agent.fi.skill"]
    assert '{"name": "pdf-tools"}' in [c["v"] for c in grid["columns"]]
    assert path not in json.dumps(grid)


@pytest.mark.django_db
def test_grid_for_ended_badly_does_not_count_partially_resolved(observe_project):
    """Ended badly counts the outcomes the measure catalogue counts, so a
    partially resolved group is not called out and the topic's value is the
    ranked rows'."""
    from tracer.models.topics import (
        Topic,
        TopicAssignment,
        TopicConfig,
        TopicSessionFact,
    )

    project = observe_project
    TopicConfig.objects.create(project=project, enabled=True, status="live")
    refund = Topic.objects.create(project=project, lens="want", name="Refund status")
    at = END - timedelta(days=2)
    for plan, outcome in (("free", "partially_resolved"), ("pro", "escalated")):
        for _ in range(30):
            fact = _fact(project, at, outcome, {"plan": plan})
            TopicAssignment.objects.create(
                project=project,
                lens="want",
                fact=fact,
                unit_id=fact.unit_id,
                started_at=at,
                topic=refund,
                assigned_by="centroid",
                taxonomy_version=1,
            )

    grid = grid_for(
        project,
        lens="want",
        window=WINDOW,
        unit_ids=None,
        attributes=[
            {"key": "plan", "type": "attribute", "value_type": None, "label": "Plan"}
        ],
        measure_id="ended_badly",
    )

    assert grid["mode"] == "gap"
    assert grid["project_value"] == pytest.approx(0.5)
    assert [c["v"] for c in grid["columns"]] == ["pro"]
    row = grid["rows"][0]
    assert row["topic_id"] == str(refund.id)
    assert row["quiet"] is False
    assert [cell["v"] for cell in row["cells"]] == ["pro"]
    pro = row["cells"][0]
    assert pro["worse"] is True
    assert pro["value"] == pytest.approx(1.0)
    assert pro["rest"] == pytest.approx(0.0)
    assert pro["sessions"] == 30

    # The topic's value is the ranked rows' (the measure catalogue's count).
    in_topic = TopicSessionFact.objects.filter(
        project=project,
        id__in=TopicAssignment.objects.filter(
            project=project, lens="want", topic=refund
        ).values("fact_id"),
    )
    assert row["all"] == pytest.approx(measures.value("ended_badly", in_topic))
    assert row["all"] == pytest.approx(0.5)
