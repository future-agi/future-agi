"""The conversation map read (map_read, E33).

Pure rules first (dot steps and quotas, names, colours, answers, story
attributes, the suggestion carve), then the model over seeded facts,
assignments, a layout and its points.
"""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta

import pytest
from django.core.cache import cache

from tracer.services.topics import map_read
from tracer.services.topics.map_read import (
    MIN_DOTS,
    MIN_DOTS_LAST,
    answer,
    color_indexes,
    plan_dots,
    quota,
    sessions_per_point,
    short_name,
)

NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)
WINDOW = (NOW - timedelta(days=7), NOW)


# ─── Pure rules ──────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "total, spp",
    [(0, 1), (500, 1), (2100, 1), (3000, 2), (184230, 90), (10_000_000, 150)],
)
def test_sessions_per_point_steps(total, spp):
    assert sessions_per_point(total) == spp


def test_small_groups_get_a_floor_of_dots():
    assert quota(4, 90, MIN_DOTS) == 4
    assert quota(400, 90, MIN_DOTS) == MIN_DOTS
    assert quota(9000, 90, MIN_DOTS) == 100
    assert quota(2, 90, MIN_DOTS_LAST) == 2
    assert quota(50, 90, MIN_DOTS_LAST) == MIN_DOTS_LAST
    assert quota(0, 90, MIN_DOTS) == 0


def test_max_points_raises_the_step():
    this = {f"t{i}": 3000 for i in range(30)}
    last = {f"t{i}": 3000 for i in range(30)}
    # 90k a week draws at 1 dot per 50; both weeks then need 3,600 dots.
    assert sessions_per_point(sum(this.values())) == 50
    spp, q_this, q_last = plan_dots(this, last, 2000)
    assert sum(q_this.values()) + sum(q_last.values()) <= 2000
    assert spp == 90
    unbounded, *_ = plan_dots(this, last, 1_000_000)
    assert unbounded == sessions_per_point(sum(this.values()))


def test_short_names_cut_at_a_word():
    assert short_name("Refund status") == "Refund status"
    cut = short_name("Asked about the refund status of an order placed abroad")
    assert cut.endswith("…")
    assert len(cut) <= 29
    assert not cut[:-1].endswith(" ")


def _c(
    cid, size, *, kind="topic", neighbors=(), merged=False, merged_into=None, **extra
):
    return {
        "id": cid,
        "kind": kind,
        "name": cid.title(),
        "short_name": cid.title(),
        "size": size,
        "prev_size": extra.pop("prev_size", 0),
        "share": extra.pop("share", 0.0),
        "outcome_mix": extra.pop(
            "outcome_mix",
            {
                "resolved": size,
                "partial": 0,
                "escalated": 0,
                "unresolved": 0,
                "unclear": 0,
            },
        ),
        "flags": {"merged": merged},
        "neighbors": list(neighbors),
        "merged_into": merged_into,
        "color_index": None,
        "links": extra.pop("links", []),
        "lobes": extra.pop("lobes", []),
        "region": extra.pop("region", None),
        **extra,
    }


def test_neighbours_get_different_colours():
    clusters = [
        _c("a", 100, neighbors=["b", "c", "d"]),
        _c("b", 90, neighbors=["a", "c", "d"]),
        _c("c", 80, neighbors=["a", "b", "d"]),
        _c("d", 70, neighbors=["a", "b", "c"]),
        _c("sug:1", 10, kind="emerging"),
        _c("other", 500, kind="other"),
        _c("gone", 0, merged=True, merged_into="b"),
    ]
    color_indexes(clusters)
    by_id = {c["id"]: c["color_index"] for c in clusters}
    assert len({by_id[k] for k in "abcd"}) == 4
    assert all(by_id[k] in map_read.CAT_SEQ for k in "abcd")
    assert by_id["a"] == map_read.CAT_SEQ[0]
    assert by_id["sug:1"] == 1
    assert by_id["other"] == 8
    assert by_id["gone"] == by_id["b"]


UNITS = {"one": "session", "many": "sessions"}


def test_the_want_answer_names_the_worst_topic():
    def mix(u):
        return {
            "resolved": 100 - u,
            "partial": 0,
            "escalated": 0,
            "unresolved": u,
            "unclear": 0,
        }

    clusters = [
        _c("refund", 100, share=0.4, outcome_mix=mix(34)),
        _c("billing", 100, share=0.4, outcome_mix=mix(10)),
        _c("tiny", 100, share=0.001, outcome_mix=mix(90)),
        _c("sug:1", 20, kind="emerging"),
        _c("sug:2", 20, kind="emerging"),
    ]
    result = answer("want", clusters, UNITS)
    assert result == {
        "text": "Refund · 34% unresolved · 2 suggested",
        "bad": "34% unresolved",
        "cluster_id": "refund",
    }


def test_the_short_answer_prefers_a_failing_part_and_growth():
    clusters = [
        _c("big", 300, share=0.6),
        _c("lobed", 100, share=0.2, prev_size=50, lobes=[{"id": "lobed:fail"}]),
    ]
    result = answer("short", clusters, UNITS)
    assert result["text"] == "Lobed · 20% · 2.0x last week"
    assert result["bad"] == "20%"
    assert result["cluster_id"] == "lobed"


def test_the_feel_answer_names_the_largest_feeling_and_its_top_request():
    clusters = [
        _c(
            "frustrated",
            300,
            kind="feeling",
            share=0.3,
            links=[
                {
                    "lens": "want",
                    "cluster_id": "x",
                    "name": "Refund status",
                    "share": 0.4,
                }
            ],
        ),
        _c("satisfied", 200, kind="feeling", share=0.2),
    ]
    result = answer("feel", clusters, UNITS)
    assert result["text"] == "Frustrated 30% · mostly Refund status"
    assert result["bad"] == "30%"


def test_the_did_answer_leads_with_failed_quietly():
    clusters = [
        _c(
            "said-done",
            120,
            kind="behaviour",
            region="failed_quietly",
            links=[
                {
                    "lens": "want",
                    "cluster_id": "x",
                    "name": "Refund status",
                    "share": 0.71,
                }
            ],
        ),
        _c("retry", 30, kind="behaviour", region="failed_quietly"),
        _c("lookup", 900, kind="behaviour", region="worked"),
    ]
    result = answer("did", clusters, {"one": "call", "many": "calls"})
    assert result["text"] == "Failed quietly · 150 calls · 71% Refund status"
    assert result["bad"] == "150"
    without = answer("did", clusters[2:], {"one": "call", "many": "calls"})
    assert without["text"] == "Lookup · 900 calls"


def test_attr_keys_and_story_key():
    points = []
    for i in range(80):
        version = "v2.4" if i < 40 else "v2.3"
        bad = i < 36  # nearly all of v2.4 fails
        points.append(
            {
                "outcome": "unresolved" if bad else "resolved",
                "attrs": {
                    "prompt_version": version,
                    "user_id": f"u{i}",
                    "session_id": f"s{i}",
                    "plan": "business" if i % 2 else "free",
                    "rare": "x" if i < 10 else None,
                },
            }
        )
    keys = map_read._attr_keys(points)
    assert "prompt_version" in keys and "plan" in keys
    assert "user_id" not in keys and "session_id" not in keys and "rare" not in keys
    assert map_read._story_key(points, keys) == "prompt_version"


def test_attr_keys_never_pick_a_skill_file_read_key():
    # Every key is on every dot with two or three values, so each would
    # otherwise be picked.
    points = [
        {
            "outcome": "resolved",
            "attrs": {
                "plan": "business" if i % 2 else "free",
                "fi.skill": "pdf-tools" if i % 2 else "csv-tools",
                "fi.skill.files_read.dropped_count": i % 3,
            },
        }
        for i in range(40)
    ]
    assert map_read._attr_keys(points) == ["plan"]


def test_other_is_carved_into_suggestions_by_nearest_centroid():
    islands = [{"id": "sug:1", "vector": [1.0, 0.0]}]
    rows = [{"unit_id": f"n{i}", "vector": [1.0, 0.05]} for i in range(3)] + [
        {"unit_id": f"f{i}", "vector": [0.0, 1.0]} for i in range(4)
    ]
    carved = map_read._carve_other(rows, islands, {"sug:1": 2, "other": 3}, 0.55)
    assert [r["unit_id"] for r in carved["sug:1"]] == ["n0", "n1"]
    assert [r["unit_id"] for r in carved["other"]] == ["f0", "f1", "f2"]


# ─── Seeded models ───────────────────────────────────────────────────────────
def fact(
    project,
    unit_id,
    started_at,
    *,
    outcome="resolved",
    embeddings=None,
    attrs=None,
    feeling="",
    no_tool=False,
    **fields,
):
    from tracer.models.topics import TopicSessionFact

    return TopicSessionFact.objects.create(
        project=project,
        unit="sessions",
        unit_id=unit_id,
        started_at=started_at,
        last_seen_at=started_at,
        summary=f"Summary of {unit_id}",
        lens_readings={},
        outcome=outcome,
        feeling=feeling,
        failure_present=outcome in ("unresolved", "escalated"),
        signals=fields.pop("signals", {}),
        no_tool=no_tool,
        silent_failure=fields.pop("silent_failure", False),
        quotes=[],
        metrics={},
        attrs=attrs or {},
        evals={},
        embeddings=embeddings if embeddings is not None else {"want": [1.0, 0.0, 0.0]},
        embed_model=fields.pop("embed_model", "hash-v1"),
        reading_mode="model",
        read_at=started_at,
        **fields,
    )


def assign(project, lens, f, topic, sub_topic=None):
    from tracer.models.topics import TopicAssignment

    return TopicAssignment.objects.create(
        project=project,
        lens=lens,
        fact=f,
        unit_id=f.unit_id,
        started_at=f.started_at,
        topic=topic,
        sub_topic=sub_topic,
        assigned_by="centroid",
        taxonomy_version=1,
    )


def layout(project, lens, version="v1"):
    from tracer.models.topics import TopicMapLayout

    return TopicMapLayout.objects.create(
        project=project,
        lens=lens,
        layout_version=version,
        scheme="test",
        computed_at=NOW - timedelta(hours=3),
        point_count=0,
        sessions_per_point=0,
        bounds={"min": [-10.0, -10.0, -3.0], "max": [10.0, 10.0, 3.0]},
    )


def place(project, lens, f, x, y, z=0.0, version="v1", placed=False):
    from tracer.models.topics import TopicMapPoint

    return TopicMapPoint.objects.create(
        project=project,
        lens=lens,
        fact=f,
        unit_id=f.unit_id,
        x=x,
        y=y,
        z=z,
        placed=placed,
        layout_version=version,
    )


def group(
    project,
    lens,
    topic,
    n,
    *,
    prefix,
    centre=(0.0, 0.0),
    days_ago=1,
    outcomes=("resolved",),
    version="v1",
    facts=None,
    **fact_fields,
):
    """``n`` units of ``topic`` (None: Other) started ``days_ago`` days
    before NOW, laid out around ``centre``."""
    made = []
    for i in range(n):
        unit_id = f"{prefix}-{i:03d}"
        f = (facts or {}).get(unit_id) or fact(
            project,
            unit_id,
            NOW - timedelta(days=days_ago, minutes=i),
            outcome=outcomes[i % len(outcomes)],
            **fact_fields,
        )
        assign(project, lens, f, topic)
        place(
            project,
            lens,
            f,
            centre[0] + (i % 5) * 0.1,
            centre[1] + (i // 5) * 0.1,
            version=version,
        )
        made.append(f)
    return made


@pytest.fixture
def live_project(db, observe_project):
    from tracer.tests._topics import live

    cache.clear()
    live(observe_project, embed_model="hash-v1")
    return observe_project


def model_for(project, lens="want", **kwargs):
    kwargs.setdefault("unit_ids", None)
    kwargs.setdefault("topic_id", None)
    kwargs.setdefault("max_points", 6000)
    kwargs.setdefault("compare", False)
    return map_read.map_model(project, lens, window=WINDOW, **kwargs)


@pytest.fixture
def no_map_lobes(monkeypatch):
    # The optional parts module is absent: every hook falls back.
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_lobes", None)


@pytest.mark.django_db
def test_no_layout_asks_for_one_at_most_hourly(live_project, monkeypatch):
    started = []
    starters = types.ModuleType("tfc.temporal.topics.starters")
    starters.start_layout = lambda *args, **kwargs: started.append(args) or "wf"
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", starters)
    fact(live_project, "u-1", NOW - timedelta(days=1))

    first = model_for(live_project)
    second = model_for(live_project)

    for result in (first, second):
        assert result["meta"]["state"] == "no_layout"
        assert result["meta"]["layout_queued"] is True
        assert result["meta"]["reason"] is None
        assert result["points"] == [] and result["clusters"] == []
    assert started == [
        (str(live_project.id), str(live_project.organization_id), "want")
    ]


@pytest.mark.django_db
def test_no_layout_without_readings_asks_for_nothing(live_project, monkeypatch):
    starters = types.ModuleType("tfc.temporal.topics.starters")
    starters.start_layout = lambda *a, **k: pytest.fail("no layout to ask for")
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", starters)
    result = model_for(live_project)
    assert result["meta"]["state"] == "no_layout"
    assert result["meta"]["layout_queued"] is False
    assert result["meta"]["reason"] == "no_vectors"


@pytest.mark.django_db
def test_no_layout_without_embeddings_says_so(live_project, monkeypatch):
    starters = types.ModuleType("tfc.temporal.topics.starters")
    starters.start_layout = lambda *a, **k: pytest.fail("no layout to ask for")
    monkeypatch.setitem(sys.modules, "tfc.temporal.topics.starters", starters)
    # Read, but with no embedding for this lens.
    fact(live_project, "u-1", NOW - timedelta(days=1), embeddings={})
    fact(live_project, "u-2", NOW - timedelta(days=2), embeddings={"short": [1.0]})

    result = model_for(live_project)

    assert result["meta"]["state"] == "no_layout"
    assert result["meta"]["layout_queued"] is False
    assert result["meta"]["reason"] == "no_vectors"


@pytest.mark.django_db
def test_no_did_topics_is_sorting(live_project, monkeypatch):
    from tracer.services.topics import store

    layout(live_project, "did")
    monkeypatch.setattr(
        store,
        "coverage",
        lambda project: {"sorting": {"done": 41, "total": 100, "pct": 0.41}},
    )
    result = model_for(live_project, "did")
    assert result["meta"]["state"] == "sorting"
    assert result["meta"]["sorting_pct"] == 0.41
    assert result["meta"]["caption"] == map_read.DID_CAPTION


@pytest.mark.django_db
def test_sizes_and_outcome_mix_are_exact(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    group(
        live_project,
        "want",
        refunds,
        20,
        prefix="r",
        outcomes=("resolved", "unresolved", "escalated", "abandoned"),
    )
    group(live_project, "want", refunds, 6, prefix="r-last", days_ago=10)
    group(live_project, "want", None, 4, prefix="o", centre=(6.0, 6.0))

    result = model_for(live_project)

    meta = result["meta"]
    assert meta["state"] == "ok"
    assert meta["sessions_per_point"] == 1
    assert meta["total"] == 24
    assert meta["total_all"] == 24
    assert len(meta["days"]) == 14
    assert meta["window"] == {"this": [7, 13], "last": [0, 6]}
    clusters = {c["id"]: c for c in result["clusters"]}
    cluster = clusters[str(refunds.id)]
    assert cluster["kind"] == "topic"
    assert cluster["size"] == 20
    assert cluster["prev_size"] == 6
    assert cluster["outcome_mix"] == {
        "resolved": 5,
        "partial": 0,
        "escalated": 5,
        "unresolved": 10,
        "unclear": 0,
    }
    assert cluster["dots"] == 20
    assert cluster["share"] == pytest.approx(20 / 24, abs=1e-3)
    assert clusters["other"]["kind"] == "other"
    assert clusters["other"]["size"] == 4
    # Every unit is drawn at this size; last week's too.
    days = [p["day"] for p in result["points"] if p["cluster_id"] == str(refunds.id)]
    assert sum(1 for d in days if d >= 7) == 20
    assert sum(1 for d in days if d < 7) == 6
    point = next(p for p in result["points"] if p["id"] == "r-000")
    assert point["outcome"] == "resolved"
    assert point["matches"] is True
    assert point["lobe_id"] is None
    assert point["summary"] == "Summary of r-000"
    assert result["layout_version"] == "v1"
    # Optional parts are absent: no lobes, no highlights.
    assert cluster["lobes"] == [] and meta["highlights"] == []
    assert meta["answer"]["cluster_id"] == str(refunds.id)


@pytest.mark.django_db
def test_short_drops_other_and_builds_the_caption(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    wrong = topic(live_project, "Said done while pending", lens="short")
    layout(live_project, "short")
    group(live_project, "short", wrong, 5, prefix="s", outcomes=("unresolved",))
    group(live_project, "short", None, 10, prefix="fine")

    result = model_for(live_project, "short")

    ids = [c["id"] for c in result["clusters"]]
    assert ids == [str(wrong.id)]
    assert {p["cluster_id"] for p in result["points"]} == {str(wrong.id)}
    assert result["meta"]["total"] == 5
    assert result["meta"]["total_all"] == 15
    assert (
        result["meta"]["caption"]
        == "Only sessions where something went wrong · 5 of 15"
    )


@pytest.mark.django_db
def test_feel_parts_are_the_top_three_want_topics(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    frustrated = topic(live_project, "Frustrated", lens="feel")
    wants = [
        topic(live_project, name) for name in ("Refunds", "Delivery", "Login", "Promo")
    ]
    layout(live_project, "feel")
    facts = group(
        live_project, "feel", frustrated, 12, prefix="f", feeling="frustrated"
    )
    for f, want in zip(facts, [0] * 5 + [1] * 4 + [2] * 2 + [3], strict=True):
        assign(live_project, "want", f, wants[want])

    result = model_for(live_project, "feel")

    cluster = next(c for c in result["clusters"] if c["id"] == str(frustrated.id))
    assert cluster["kind"] == "feeling"
    assert [p["name"] for p in cluster["parts"]] == ["Refunds", "Delivery", "Login"]
    assert [p["dots"] for p in cluster["parts"]] == [5, 4, 2]
    assert cluster["parts"][0]["id"] == f"{frustrated.id}:want:{wants[0].id}"
    assert cluster["links"][0]["name"] == "Refunds"
    point = next(p for p in result["points"] if p["id"] == "f-000")
    assert point["links"]["want"] == str(wants[0].id)


@pytest.mark.django_db
def test_did_clusters_are_behaviours_with_regions_lobes_and_highlights(
    live_project, monkeypatch
):
    from tracer.tests._topics import topic

    said_done = topic(live_project, "Said done while pending", lens="did")
    lookup = topic(live_project, "Looked up and answered", lens="did")
    layout(live_project, "did")
    group(
        live_project,
        "did",
        said_done,
        8,
        prefix="d",
        outcomes=("unresolved",),
        silent_failure=True,
    )
    group(live_project, "did", lookup, 12, prefix="l", centre=(5.0, 5.0))
    seen = {}

    def lobes_for(project, lens, cluster_points, *, days=None):
        seen["days"] = days
        seen["lobes"] = {cid: len(points) for cid, points in cluster_points.items()}
        cid = str(said_done.id)
        return {
            cid: [
                {
                    "id": f"{cid}:fail",
                    "name": "Failing part",
                    "unit_ids": ["d-000", "d-001"],
                }
            ]
        }

    def regions_for(clusters):
        seen["private"] = {c["id"]: c.get("_silent_share") for c in clusters}
        return {str(said_done.id): "failed_quietly", str(lookup.id): "worked"}

    def highlights(model):
        return [
            {
                "id": f"h{i}",
                "kind": "lobe",
                "label": "x",
                "cluster_id": None,
                "lobe_id": None,
            }
            for i in range(5)
        ]

    parts = types.ModuleType("tracer.services.topics.map_lobes")
    parts.lobes_for, parts.regions_for, parts.highlights = (
        lobes_for,
        regions_for,
        highlights,
    )
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_lobes", parts)

    result = model_for(live_project, "did")

    clusters = {c["id"]: c for c in result["clusters"]}
    done = clusters[str(said_done.id)]
    assert done["kind"] == "behaviour"
    assert done["region"] == "failed_quietly"
    assert clusters[str(lookup.id)]["region"] == "worked"
    assert done["lobes"] == [{"id": f"{said_done.id}:fail", "name": "Failing part"}]
    lobed = {p["id"] for p in result["points"] if p["lobe_id"]}
    assert lobed == {"d-000", "d-001"}
    assert seen["lobes"] == {str(said_done.id): 8, str(lookup.id): 12}
    assert seen["days"] == result["meta"]["days"]
    # Private signals reach regions_for and never the response.
    assert seen["private"][str(said_done.id)] == 1.0
    assert "_silent_share" not in done
    assert len(result["meta"]["highlights"]) == 3
    assert result["meta"]["caption"] == map_read.DID_CAPTION
    assert result["meta"]["answer"]["text"].startswith("Failed quietly · 8 sessions")


@pytest.mark.django_db
def test_suggestions_are_carved_out_of_other(live_project, no_map_lobes):
    from tracer.models.topics import TopicReviewItem
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")
    item = TopicReviewItem.objects.create(
        project=live_project,
        lens="want",
        proposed_name="Gift cards",
        sessions=4,
        first_seen=NOW - timedelta(days=2),
        daily=[1, 1, 2],
        quotes=[],
        centroid=[0.0, 1.0, 0.0],
        embed_model="hash-v1",
    )
    group(
        live_project,
        "want",
        None,
        4,
        prefix="near",
        centre=(-5.0, 0.0),
        embeddings={"want": [0.0, 1.0, 0.0]},
    )
    group(
        live_project,
        "want",
        None,
        6,
        prefix="far",
        centre=(5.0, -5.0),
        embeddings={"want": [0.0, 0.0, 1.0]},
    )

    result = model_for(live_project)

    clusters = {c["id"]: c for c in result["clusters"]}
    island = clusters[f"sug:{item.id}"]
    assert island["kind"] == "emerging"
    assert island["size"] == 4
    assert island["topic_id"] is None
    assert island["emerging"]["review_id"] == str(item.id)
    assert island["emerging"]["sessions"] == 4
    assert len(island["emerging"]["daily"]) == 14
    assert island["color_index"] == 1
    assert clusters["other"]["size"] == 6
    carved = {p["id"] for p in result["points"] if p["cluster_id"] == f"sug:{item.id}"}
    assert carved == {f"near-{i:03d}" for i in range(4)}
    assert "1 suggested" in result["meta"]["answer"]["text"]


@pytest.mark.django_db
def test_filters_fade_dots_and_count_matches(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")

    result = model_for(live_project, unit_ids={"r-000", "r-001", "r-002"})

    matches = {p["id"]: p["matches"] for p in result["points"]}
    assert matches["r-000"] is True and matches["r-009"] is False
    assert result["meta"]["matched"] == 3


@pytest.mark.django_db
def test_dot_ids_are_deterministic_and_shared_across_lenses(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    want = topic(live_project, "Refund status")
    short = topic(live_project, "Said done while pending", lens="short")
    layout(live_project, "want")
    layout(live_project, "short")
    facts = group(live_project, "want", want, 15, prefix="u")
    group(
        live_project,
        "short",
        short,
        15,
        prefix="u",
        facts={f.unit_id: f for f in facts},
    )

    first = [p["id"] for p in model_for(live_project)["points"]]
    cache.clear()
    again = [p["id"] for p in model_for(live_project)["points"]]
    short_ids = [p["id"] for p in model_for(live_project, "short")["points"]]

    assert first == again
    assert set(first) == set(short_ids)
