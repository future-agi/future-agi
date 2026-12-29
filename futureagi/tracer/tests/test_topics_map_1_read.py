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

from tracer.services.topics import map_explain, map_read
from tracer.services.topics.map_read import (
    MIN_DOTS,
    MIN_DOTS_LAST,
    answer,
    color_indexes,
    plan_dots,
    quota,
    sessions_per_point,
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


def test_a_small_read_caps_its_dots_past_the_last_step():
    """A tile asks for 100 dots of a map whose groups' floors alone add up
    to more: no more than 100 are drawn, every group keeps a dot this week,
    a bigger group keeps more, and last week's dots go first."""
    from tracer.services.topics.map_read import _cap_quotas

    q_this = {f"g{i}": MIN_DOTS for i in range(30)}
    q_this["big"] = 400
    q_last = {f"g{i}": MIN_DOTS_LAST for i in range(30)}
    this, last = _cap_quotas(q_this, q_last, 100)
    assert sum(this.values()) + sum(last.values()) <= 100
    assert all(n >= 1 for n in this.values())
    assert this["big"] > this["g0"]
    assert sum(last.values()) < sum(q_last.values())
    # Within the room, the quotas stay as they are.
    assert _cap_quotas({"a": 5}, {"a": 2}, 100) == ({"a": 5}, {"a": 2})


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


def test_a_long_summary_ends_at_a_word_and_says_it_was_cut():
    short = "Asked for a refund on a late parcel."
    assert map_read.short_summary(short) == short
    assert map_read.short_summary(None) == ""
    told = "The user asked the agent to finish a story, and the answer " * 4
    cut = map_read.short_summary(told)
    assert cut.endswith("…") and len(cut) <= map_read.SUMMARY_CHARS + 1
    assert told.startswith(cut[:-1]) and told[len(cut) - 1] in " ,"
    # No space to end at: the whole room is used.
    written = "请帮我把这个故事写完" * 30
    assert map_read.short_summary(written) == f"{written[: map_read.SUMMARY_CHARS]}…"


def test_a_dots_summary_ends_with_a_sentence():
    first = (
        "The user asked for a script that renames 3.5 thousand photos by the day "
        "they were taken and keeps the originals."
    )
    second = "The agent wrote one and said it had run it, which it cannot do."
    third = "The user thanked it and left without trying the script."
    told = f"{first} {second} {third}"
    assert map_read.SUMMARY_CHARS < len(told) <= map_read.SENTENCES_CHARS
    # One that fits is whole, its last sentence with it, also when it is one.
    assert map_read.dot_summary(told) == told
    alone = (
        "The user asked the agent to cancel a premium subscription and refund the "
        "last invoice, and the agent said it was done although the refund tool had "
        "returned a pending status for the request."
    )
    assert map_read.SUMMARY_CHARS < len(alone) <= map_read.SENTENCES_CHARS
    assert map_read.dot_summary(alone) == alone
    # A sentence that ends too late is left out.
    late = "The same user came back a day later with the same question."
    assert map_read.dot_summary(f"{told} {late}") == told
    # A short one is whole, and one that ends no sentence in time is cut.
    assert map_read.dot_summary(first) == first
    endless = "The user asked for one thing and then for another, and " * 6
    assert map_read.dot_summary(endless) == map_read.short_summary(endless)
    assert map_read.dot_summary(endless).endswith("…")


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
    # 7 of 23 are too few to call bad: the worst of those with enough is
    # named, and with none of them only the biggest.
    few = _c("access", 23, share=0.03)
    few["outcome_mix"].update(resolved=16, unresolved=7)
    assert answer("want", [*clusters, few], UNITS) == result
    assert answer("want", [few], UNITS) == {
        "text": "Access · 23 sessions",
        "bad": None,
        "cluster_id": "access",
    }


def test_the_short_answer_prefers_a_failing_part_and_growth():
    # Its share says what it is a share of (mapdata.js answerOf): the
    # request the shortfall mostly came from, not a bare "20%".
    refund = {"lens": "want", "cluster_id": "x", "name": "Refund status", "share": 0.4}
    clusters = [
        _c("big", 300, share=0.6),
        _c(
            "lobed",
            100,
            share=0.2,
            prev_size=50,
            lobes=[{"id": "lobed:fail"}],
            links=[refund],
        ),
    ]
    # Twice last week says so only where that is growth (``_flag_growth``).
    result = answer("short", clusters, UNITS)
    assert result["text"] == "Lobed · 40% Refund status"
    clusters[1]["flags"]["grew"] = True
    result = answer("short", clusters, UNITS)
    assert result["text"] == "Lobed · 40% Refund status · 2.0x last week"
    result = answer("short", clusters, UNITS, all_change="all sessions +20%")
    assert result["text"].endswith(" · 2.0x last week · all sessions +20%")
    assert result["bad"] == "40% Refund status"
    assert result["cluster_id"] == "lobed"


def test_the_short_answer_names_the_value_nearly_all_of_it_carries():
    whole = {
        "id": "lobed:fail",
        "whole": True,
        "whole_share": 0.95,
        "top_attrs": [{"key": "language", "v": "Spanish", "v_label": "Spanish"}],
    }
    clusters = [_c("misheard", 100, share=0.2, lobes=[whole])]
    result = answer("short", clusters, UNITS)
    assert result["text"] == "Misheard · 95% in Spanish"
    assert result["bad"] == "95% in Spanish"
    # A part named after a request is that request's name.
    whole["top_attrs"] = [{"key": "want", "v": "x", "v_label": "Refund status"}]
    assert answer("short", clusters, UNITS)["bad"] == "95% Refund status"
    # A value no plain words fit is left out: the line counts the group.
    whole["top_attrs"] = [{"key": "channel", "v": "unknown", "v_label": "unknown"}]
    assert answer("short", clusters, UNITS)["bad"] == "100 sessions"


def test_the_answer_writes_a_long_name_in_full():
    name = "Ignored Explicit Instructions and Constraints"
    group = _c("ignored", 139, share=0.36)
    group.update(name=name, short_name="Ignored instructions")
    assert answer("short", [group], UNITS)["text"] == f"{name} · 139 sessions"
    assert answer("did", [group], UNITS)["text"] == f"{name} · 139 sessions"


def test_the_short_answer_leads_with_the_groups_stand_out_value():
    """mapdata.js answerOf: the group's over-represented value leads the
    share, even with no part on 90% of it, before the request it came from."""
    refund = {"lens": "want", "cluster_id": "x", "name": "Refund status", "share": 0.4}
    clusters = [
        _c("big", 300, share=0.6),
        _c("lobed", 100, share=0.2, lobes=[{"id": "lobed:fail"}], links=[refund]),
    ]
    lead = {"key": "prompt_version", "v_label": "Prompt v2.4", "share": 0.71}
    standouts = {"lobed": lead}
    result = answer("short", clusters, UNITS, standouts)
    assert result["text"] == "Lobed · 71% Prompt v2.4"


def test_a_stand_out_value_is_one_clearly_more_common_in_the_group():
    def dot(cid, version, i):
        return {
            "id": f"{cid}{i}",
            "cluster_id": cid,
            "sessions": 10,
            "attrs": {"prompt_version": version},
        }

    # "loop": 20 dots, 18 on v2.4 (36% of the map's 200). "even" holds its
    # values near the map's own shares (30% v2.4, 70% v2.3 against 36% and
    # 64%), so nothing stands out there.
    loop = [dot("loop", "v2.4" if i < 18 else "v2.3", i) for i in range(20)]
    even = [dot("even", "v2.4" if i < 54 else "v2.3", i) for i in range(180)]
    found = map_read._standouts(loop + even, ["prompt_version"])

    assert set(found) == {"loop"}
    assert found["loop"]["v"] == "v2.4"
    assert found["loop"]["share"] == 0.9


@pytest.mark.parametrize(
    "key, value, other, sessions, words",
    [
        ("turn_number", 1, 4, True, "ended after one turn"),
        ("turn_number", 3.0, 1, True, "ended after 3 turns"),
        # Turns numbered from 0, and a run's own place in its conversation.
        ("turn_number", 1, 0, True, "with turn number: 1"),
        ("turn_number", 1, 4, False, "with turn number: 1"),
        ("shop.returning_customer", True, False, True, "with returning customer: yes"),
        ("shop.returning_customer", False, True, True, "with returning customer: no"),
        ("language", "English", "Spanish", True, "in English"),
        ("prompt_version", "v2.4", "v2.3", True, "Prompt v2.4"),
    ],
)
def test_a_stand_out_value_is_said_with_its_property(
    key, value, other, sessions, words
):
    def dot(cid, held, i):
        return {"id": f"{cid}{i}", "cluster_id": cid, "attrs": {key: held}}

    dots = [dot("loop", value if i < 18 else other, i) for i in range(20)]
    dots += [dot("even", value if i < 54 else other, i) for i in range(180)]
    found = map_read._standouts(dots, [key], sessions=sessions)
    assert found["loop"]["v_label"] == words
    result = answer("short", [_c("loop", 20)], UNITS, found)
    assert result["text"] == f"Loop · 90% {words}"


def test_a_value_with_no_plain_words_never_leads():
    """A blank stands out most in the group; the language, with less of a
    lead, is said instead, and with nothing else to say no value is."""

    def dot(cid, blank, language, i):
        attrs = {"channel": blank, "language": language}
        return {"id": f"{cid}{i}", "cluster_id": cid, "attrs": attrs}

    dots = [
        dot("loop", "" if i < 19 else "web", "Spanish" if i < 15 else "English", i)
        for i in range(20)
    ]
    dots += [
        dot("even", "" if i < 9 else "web", "Spanish" if i < 45 else "English", i)
        for i in range(180)
    ]
    found = map_read._standouts(dots, ["channel", "language"])
    assert found["loop"]["v_label"] == "in Spanish"
    assert "loop" not in map_read._standouts(dots, ["channel"])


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
    # The answer is about the frustrated even where another feeling is
    # bigger (mapdata.js answerOf), as the demo's Satisfied 52% is.
    clusters.append(_c("satisfied-most", 500, kind="feeling", share=0.5))
    result = answer("feel", clusters, UNITS)
    assert result["text"] == "Frustrated 30% · mostly Refund status"
    assert result["cluster_id"] == "frustrated"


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
    calls = {"one": "call", "many": "calls"}
    # The calls that failed so, not every call of the two groups.
    quiet = {"n": 90, "name": "Refund status", "share": 0.62}
    result = answer("did", clusters, calls, quiet=quiet)
    assert result["text"] == "Failed quietly · 90 calls · 62% Refund status"
    assert result["bad"] == "90"
    assert result["cluster_id"] == "said-done"
    untold = answer("did", clusters, calls, quiet={"n": 9, "name": None, "share": 0.5})
    assert untold["text"] == "Failed quietly · 9 calls"
    # Groups named so from their words alone, with no call that did.
    none = answer("did", clusters, calls, quiet={"n": 0, "name": None, "share": 0.0})
    assert none["text"] == "Lookup · 900 calls"
    without = answer("did", clusters[2:], calls)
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
@pytest.mark.parametrize("first, grew", [(10, False), (20, True)])
def test_a_group_grew_only_against_a_last_week_that_is_held(
    live_project, no_map_lobes, first, grew
):
    """60 sessions a week after 30 is growth, unless the project's sessions
    begin partway through the week before: then it says that only a part of
    that week is there, for the map's badge and its panel."""
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Said done", lens="short")
    layout(live_project, "short")
    group(live_project, "short", refunds, 60, prefix="r")
    group(live_project, "short", refunds, 30, prefix="r-last", days_ago=10)
    for i in range(170):
        # The sessions that fell short in no topic: as many in both weeks.
        fact(live_project, f"other-{i}", NOW - timedelta(days=1))
        fact(live_project, f"other-last-{i}", NOW - timedelta(days=10))
    if first > 14:
        group(live_project, "short", refunds, 1, prefix="r-old", days_ago=first)

    result = model_for(live_project, "short")

    (cluster,) = result["clusters"]
    assert (cluster["prev_size"], cluster["size"]) == (30, 60)
    assert cluster["flags"]["grew"] is grew
    assert cluster["flags"]["part_before"] is not grew
    assert ("last week" in result["meta"]["answer"]["text"]) is grew
    # The panel's words for its change.
    change = map_explain._change(cluster)
    assert change == ({"label": "+100%", "dir": "up"} if grew else None)
    fewer = map_explain._change({**cluster, "size": 15})
    assert fewer == {"label": "−50%", "dir": "down"}
    # All sessions rose 15% (200 to 230), which a part of a week can't say.
    said = result["meta"]["all_change"]
    assert said == ("all sessions +15%" if grew else None)


@pytest.mark.django_db
def test_a_group_that_rose_with_all_sessions_did_not_grow(live_project, no_map_lobes):
    """As the Topics list's Grew chip: twice as many sessions, while there are
    twice as many of every kind."""
    from tracer.tests._topics import topic

    broke = topic(live_project, "Said done", lens="short")
    slow = topic(live_project, "Too slow", lens="short")
    layout(live_project, "short")
    for owner, prefix, before, now in ((broke, "b", 40, 80), (slow, "s", 40, 160)):
        group(live_project, "short", owner, now, prefix=prefix)
        group(live_project, "short", owner, before, prefix=f"{prefix}-l", days_ago=10)
        group(live_project, "short", owner, 1, prefix=f"{prefix}-old", days_ago=20)
    for i in range(80):
        fact(live_project, f"other-{i}", NOW - timedelta(days=1))
        fact(live_project, f"other-last-{i}", NOW - timedelta(days=10))

    result = model_for(live_project, "short")

    grew = {c["name"]: c["flags"]["grew"] for c in result["clusters"]}
    assert grew == {"Said done": False, "Too slow": True}
    assert result["meta"]["all_change"] == "all sessions +100%"
    assert result["meta"]["answer"]["text"] == (
        "Too slow · 100% Other · 4.0x last week · all sessions +100%"
    )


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
    # When the first of them begins, so a range of days can be worded by the
    # dates it touches: the 14 days end where the read's window does.
    begins = datetime.fromisoformat(meta["starts_at"])
    assert map_read.day_names(begins) == meta["days"]
    assert begins.utcoffset() == timedelta(0)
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
    said_fine(group(live_project, "short", None, 10, prefix="fine"))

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


def said_fine(facts, answers=("", "none", "None")):
    """The reading found nothing wrong in these, in each of the words a stored
    one says it."""
    for i, f in enumerate(facts):
        f.lens_readings = {"short": {"answer": answers[i % len(answers)]}}
        f.save(update_fields=["lens_readings"])


@pytest.mark.django_db
def test_short_counts_the_shortfalls_in_no_topic(live_project, no_map_lobes):
    """On real sessions the line said 157 went wrong where 384 had: those like
    none of the topics were left out without a word, and a report on the same
    week showed twice the failures."""
    from tracer.services.topics import analytics
    from tracer.tests._topics import topic

    wrong = topic(live_project, "Said done while pending", lens="short")
    layout(live_project, "short")
    group(live_project, "short", wrong, 5, prefix="s", outcomes=("unresolved",))
    said_fine(
        group(live_project, "short", None, 3, prefix="odd"), ("Gave a wrong date",)
    )
    said_fine(group(live_project, "short", None, 7, prefix="fine"))
    # The week before is no part of the week's line.
    said_fine(
        group(live_project, "short", None, 4, prefix="old", days_ago=9),
        ("Gave a wrong date",),
    )

    result = model_for(live_project, "short")

    assert result["meta"]["total"] == 5
    assert (
        result["meta"]["caption"]
        == "Only sessions where something went wrong · 8 of 15 · 3 in no topic, not drawn"
    )
    # As the Topics list counts them: its topics' sessions and its Other's.
    listed = analytics.overview(
        live_project,
        "short",
        window=WINDOW,
        compare="prev7",
        measure_id="ended_badly",
        unit_ids=None,
        sort=None,
        with_why=False,
    )
    rows = sum(row["sessions"] for row in listed["topics"])
    assert (rows, listed["other"]["sessions"]) == (5, 3)
    assert listed["no_problem"]["sessions"] == 7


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
def test_a_user_who_showed_no_feeling_is_not_drawn_as_other(live_project):
    """Most users show no feeling in their words and are in no topic because
    of it. The map draws those who did, and says how many it leaves out; a
    feeling's share stays of every session."""
    from tracer.services.topics import analytics
    from tracer.tests._topics import topic

    frustrated = topic(live_project, "Ignored what I said", lens="feel")
    layout(live_project, "feel")

    def sessions(held, n, prefix, feeling, **where):
        group(live_project, "feel", held, n, prefix=prefix, feeling=feeling, **where)

    sessions(frustrated, 4, "f", "frustrated")
    # In no topic though the words showed a feeling: Other.
    sessions(None, 2, "s", "satisfied", centre=(5.0, 5.0))
    sessions(None, 13, "n", "neutral", centre=(9.0, 0.0))
    sessions(None, 1, "b", "", centre=(9.0, 0.0))
    sessions(None, 5, "l", "neutral", centre=(9.0, 0.0), days_ago=9)

    result = model_for(live_project, "feel")

    meta = result["meta"]
    sizes = {c["name"]: (c["size"], c["prev_size"]) for c in result["clusters"]}
    assert sizes == {"Ignored what I said": (4, 0), "Other": (2, 0)}
    assert {p["feeling"] for p in result["points"]} == {"frustrated", "satisfied"}
    assert (meta["total"], meta["total_all"]) == (6, 20)
    assert meta["caption"] == "14 of 20 sessions showed no feeling, not drawn"
    held = next(c for c in result["clusters"] if c["id"] == str(frustrated.id))
    assert held["share"] == 0.2
    # As the Topics list counts them.
    listed = analytics.overview(
        live_project,
        "feel",
        window=WINDOW,
        compare="prev7",
        measure_id="resolution_rate",
        unit_ids=None,
        sort=None,
        with_why=False,
    )
    assert (listed["no_feeling"]["sessions"], listed["other"]["sessions"]) == (14, 2)
    # A filter matches among what is drawn.
    matched = model_for(live_project, "feel", unit_ids={"f-000", "s-000", "n-000"})
    assert matched["meta"]["matched"] == 2


@pytest.mark.django_db
def test_what_the_ai_did_writes_its_names_in_full(live_project):
    """On the map and in its Show me links, as What users want does, unless a
    group was given a short name of its own."""
    from tracer.tests._topics import topic

    long = "Declined or Redirected the Request"
    declined = topic(live_project, long, lens="did")
    said_done = topic(
        live_project,
        "Said done while the tool said pending",
        lens="did",
        origin_ref={"short_name": "Said done, was pending"},
    )
    layout(live_project, "did")
    group(
        live_project,
        "did",
        declined,
        12,
        prefix="d",
        outcomes=("unresolved",),
        no_tool=True,
    )
    group(live_project, "did", said_done, 8, prefix="s", centre=(5.0, 5.0))

    result = model_for(live_project, "did")

    names = {c["name"]: c["short_name"] for c in result["clusters"]}
    assert names[long] == long
    given = "Said done, was pending"
    assert names["Said done while the tool said pending"] == given
    assert [link["label"] for link in result["meta"]["highlights"]] == [long]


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

    def lobes_for(project, lens, cluster_points, *, days=None, **_dating):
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
def test_failed_quietly_counts_the_sessions_that_did(live_project):
    """A group is painted Failed quietly from a part of its sessions. The line
    counts every session that failed quietly, in whatever group and in none,
    and says which request most of them came with, whatever the largest group
    mostly holds. Each group says how many of its own did."""
    from tracer.tests._topics import topic

    wrote = topic(live_project, "Wrote code", lens="did")
    listed = topic(live_project, "Made lists", lens="did")
    lookup = topic(live_project, "Looked up and answered", lens="did")
    code = topic(live_project, "Fix my code")
    plans = topic(live_project, "Plan my week")
    layout(live_project, "did")

    def sessions(did, prefix, n, asked, *, silent, centre=(0.0, 0.0)):
        for f in group(
            live_project,
            "did",
            did,
            n,
            prefix=prefix,
            centre=centre,
            silent_failure=silent,
        ):
            assign(live_project, "want", f, asked)

    # 20 sessions, 8 of them quiet, all but one of the 20 about code.
    sessions(wrote, "w-quiet", 7, code, silent=True)
    sessions(wrote, "w-plan", 1, plans, silent=True)
    sessions(wrote, "w-fine", 12, code, silent=False)
    # 14 sessions, 12 of them quiet, about plans.
    sessions(listed, "p-quiet", 12, plans, silent=True, centre=(5.0, 5.0))
    sessions(listed, "p-fine", 2, plans, silent=False, centre=(5.0, 5.0))
    # One quiet failure in a group that mostly works, and four in no group.
    sessions(lookup, "l-quiet", 1, code, silent=True, centre=(9.0, 0.0))
    sessions(lookup, "l-fine", 20, code, silent=False, centre=(9.0, 0.0))
    sessions(None, "o-quiet", 4, plans, silent=True, centre=(0.0, 9.0))

    result = model_for(live_project, "did")

    regions = {c["name"]: c["region"] for c in result["clusters"]}
    assert regions["Wrote code"] == regions["Made lists"] == "failed_quietly"
    assert regions["Looked up and answered"] == "worked"
    told = result["meta"]["answer"]
    assert told["text"] == "Failed quietly · 25 sessions · 68% Plan my week"
    assert told["bad"] == "25"
    assert told["cluster_id"] == str(wrote.id)
    assert {c["name"]: c["quiet"] for c in result["clusters"]} == {
        "Wrote code": 8,
        "Made lists": 12,
        "Looked up and answered": 1,
        "Other": 4,
    }


@pytest.mark.django_db
def test_the_quiet_failures_are_counted_beside_the_maps_other_counts(
    live_project, monkeypatch
):
    """A pass over the week's sessions: after the others, it made the map of
    What the AI did wait for it alone."""
    from tracer.services.topics import analytics
    from tracer.tests._topics import topic

    wrote = topic(live_project, "Wrote code", lens="did")
    layout(live_project, "did")
    group(live_project, "did", wrote, 9, prefix="w", silent_failure=True)
    inside, counted = [], []
    prefetch, short_counts = analytics.prefetch, map_read._short_counts

    def at_once(calls, **kwargs):
        inside.append(len(calls))
        try:
            return prefetch(calls, **kwargs)
        finally:
            inside.pop()

    def short(project, window):
        counted.append(list(inside))
        return short_counts(project, window)

    monkeypatch.setattr(analytics, "prefetch", at_once)
    monkeypatch.setattr(map_read, "_short_counts", short)

    def told():
        cache.delete_many(_built(live_project))
        return model_for(live_project, "did")["meta"]["answer"]["text"]

    # Nothing says yet that a group failed quietly: once the dots do.
    assert told().startswith("Failed quietly · 9 sessions")
    assert counted == [[]]
    # From then on once, as one of three reads at once.
    counted.clear()
    assert told().startswith("Failed quietly · 9 sessions")
    assert counted == [[3]]


def _built(project):
    """Where the builds of the map of What the AI did are kept."""
    kept = cache.get(f"{map_read.NEWEST_BUILDS}:{project.id}:did") or {}
    return list(kept.values())


@pytest.mark.django_db
@pytest.mark.parametrize("named", [False, True])
def test_a_map_without_a_quiet_failure_does_not_count_them(
    live_project, monkeypatch, named
):
    """Unless a behaviour was named for it: then it is counted at once."""
    from tracer.tests._topics import topic

    wrote = topic(live_project, "Wrote code", lens="did")
    if named:
        pending = topic(live_project, "Said done while pending", lens="did")
        pending.origin_ref = {"region": map_read.QUIET}
        pending.save(update_fields=["origin_ref"])
    layout(live_project, "did")
    group(live_project, "did", wrote, 9, prefix="w", silent_failure=False)
    counted = []
    monkeypatch.setattr(
        map_read, "_short_counts", lambda *asked: counted.append(asked) or []
    )

    result = model_for(live_project, "did")

    assert {c["name"]: c["region"] for c in result["clusters"]}["Wrote code"] == (
        "worked"
    )
    assert len(counted) == int(named)


@pytest.mark.django_db
def test_a_group_named_for_failing_quietly_counts_all_that_fell_short(live_project):
    """Its name says how its sessions failed, so each that did counts, also
    one merged into it; the ones that went well do not."""
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    said = topic(
        live_project,
        "Said done while it said pending",
        lens="did",
        origin_ref={"region": "failed_quietly"},
    )
    merged = topic(
        live_project,
        "Said refunded",
        lens="did",
        status="merged",
        merged_into=said,
    )
    layout(live_project, "did")
    for held, n, prefix, outcome in (
        (said, 9, "s-short", "unresolved"),
        (merged, 2, "m-short", "unresolved"),
        (said, 4, "s-fine", "resolved"),
    ):
        for f in group(
            live_project, "did", held, n, prefix=prefix, outcomes=(outcome,)
        ):
            assign(live_project, "want", f, refunds)

    told = model_for(live_project, "did")["meta"]["answer"]

    assert told["text"] == "Failed quietly · 11 sessions · 100% Refund status"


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


# ─── Dots that keep the group's own numbers ──────────────────────────────────
def test_largest_remainder_adds_up_exactly():
    split = map_read.largest_remainder(
        10, {"resolved": 61, "partial": 4, "escalated": 3, "unresolved": 32}
    )
    # 6.1, 0.4, 0.3 and 3.2: the one left over goes to the largest remainder.
    assert split == {"resolved": 6, "partial": 1, "escalated": 0, "unresolved": 3}
    assert map_read.largest_remainder(7, {"a": 1, "b": 1, "c": 1}) == {
        "a": 3,
        "b": 2,
        "c": 2,
    }
    assert map_read.largest_remainder(0, {"a": 1}) == {"a": 0}
    assert map_read.largest_remainder(5, {"a": 0, "b": 0}) == {"a": 0, "b": 0}


@pytest.mark.django_db
def test_dots_are_drawn_per_outcome_in_the_groups_own_shares(live_project):
    from tracer.services.topics import store
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    # 40 mapped units, half unresolved; the group's exact mix this week is
    # 75% resolved and 25% unresolved (most of its units have no position).
    group(
        live_project,
        "want",
        refunds,
        40,
        prefix="r",
        outcomes=("resolved", "unresolved"),
    )
    window = (NOW - timedelta(days=14), NOW)
    base = store.assignments(live_project, "want", window=window)

    rows = map_read._sample(
        base,
        live_project,
        "want",
        "v1",
        [str(refunds.id)],
        (NOW - timedelta(days=7), NOW),
        8,
        map_read.POINT_FIELDS,
        mix={"resolved": 300, "unresolved": 100},
    )

    outcomes = [row["fact__outcome"] for row in rows]
    assert len(rows) == 8
    assert outcomes.count("resolved") == 6 and outcomes.count("unresolved") == 2
    # Each outcome's dots are its first units in md5 order, and so is the
    # whole list.
    hashes = [row["order_hash"] for row in rows]
    assert hashes == sorted(hashes)


@pytest.mark.django_db
def test_an_outcome_short_of_mapped_units_leaves_its_dots_to_the_rest(live_project):
    from tracer.services.topics import store
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")
    window = (NOW - timedelta(days=14), NOW)
    base = store.assignments(live_project, "want", window=window)

    rows = map_read._sample(
        base,
        live_project,
        "want",
        "v1",
        [str(refunds.id)],
        (NOW - timedelta(days=7), NOW),
        6,
        map_read.POINT_FIELDS,
        mix={"resolved": 1, "unresolved": 1},
    )

    assert len(rows) == 6
    assert {row["fact__outcome"] for row in rows} == {"resolved"}


@pytest.mark.parametrize(
    "hour, first, last",
    [
        # A window ending at 20:00: each day runs 20:00 to 20:00 and is
        # mostly the next date, so it is named by it (the newest day is
        # Dec 18, not Dec 17).
        (20, "2026-12-05", "2026-12-18"),
        # Ending at 10:00, a day is mostly its own date.
        (10, "2026-12-04", "2026-12-17"),
        # Half and half keeps the date it starts on.
        (12, "2026-12-04", "2026-12-17"),
    ],
)
def test_the_maps_days_are_named_by_the_date_that_holds_most_of_them(hour, first, last):
    end = datetime(2026, 12, 18, hour, tzinfo=UTC)
    days = map_read.day_names(end - timedelta(days=14))
    assert len(days) == 14
    assert (days[0], days[-1]) == (first, last)
    assert len(set(days)) == 14


def test_since_is_the_date_a_group_was_first_seen_on():
    # A read ending at 10:00 runs its days from 10:00. A group first seen
    # at 03:00 on Dec 12 is still "since Dec 12", as its topic page and its
    # Per day bars say, not the date its day of the 14 starts on.
    end = datetime(2026, 12, 17, 10, tzinfo=UTC)
    day0 = end - timedelta(days=14)
    days = map_read.day_names(day0)
    night = datetime(2026, 12, 12, 3, tzinfo=UTC)
    noon = datetime(2026, 12, 12, 11, tzinfo=UTC)
    before = datetime(2026, 11, 2, tzinfo=UTC)
    assert map_read.since_label(night, day0, days) == "Dec 12"
    assert map_read.since_label(noon, day0, days) == "Dec 12"
    assert map_read.since_label(before, day0, days) == "Nov 2"


def test_a_suggestions_first_seen_is_its_own_date_after_midnight():
    # The read ends at 02:00, so its last day runs 02:00 to 02:00. A
    # suggestion first seen at 00:28 on Dec 15 keeps Dec 15, the date of its
    # first Per day count.
    end = datetime(2026, 12, 20, 2, tzinfo=UTC)
    day0 = end - timedelta(days=14)
    days = map_read.day_names(day0)
    item = types.SimpleNamespace(
        first_seen=datetime(2026, 12, 15, 0, 28, tzinfo=UTC), daily=[]
    )
    assert map_read._seen_day(item, day0, days) == "2026-12-15"
    assert map_read._island_since(item, day0, days) == "Dec 15"


def test_a_suggestions_per_day_counts_stay_on_their_own_dates():
    # QA: read a day after the demo wrote it, Price match request said
    # "since Dec 15" over bars of "Dec 15: 0, Dec 16: 150": its 14 counts
    # had been lined up with the map's last 14 days, a day on.
    end = datetime(2026, 12, 20, 17, tzinfo=UTC)
    days = map_read.day_names(end - timedelta(days=14))
    assert days[-1] == "2026-12-20"
    counts = [0] * 9 + [150, 200, 230, 290, 310]
    # The demo seed's counts end on the day it wrote them (Dec 19).
    seeded = types.SimpleNamespace(
        daily=counts,
        first_seen=datetime(2026, 12, 15, tzinfo=UTC),
        updated_at=datetime(2026, 12, 19, 16, 36, tzinfo=UTC),
    )
    daily = map_read._padded_daily(seeded, days)
    assert daily[days.index("2026-12-15")] == 150
    assert daily[days.index("2026-12-14")] == 0
    assert daily[days.index("2026-12-19")] == 310
    assert daily[-1] == 0
    # Reopened two days on (a save that moves updated_at): still its dates.
    reopened = types.SimpleNamespace(
        daily=counts,
        first_seen=datetime(2026, 12, 15, tzinfo=UTC),
        created_at=datetime(2026, 12, 19, 16, 36, tzinfo=UTC),
        updated_at=datetime(2026, 12, 21, 9, tzinfo=UTC),
    )
    daily = map_read._padded_daily(reopened, days)
    assert daily[days.index("2026-12-15")] == 150
    assert daily[days.index("2026-12-19")] == 310
    # The nightly run's end the day before it ran (emerging.daily_counts).
    nightly = types.SimpleNamespace(
        daily=counts,
        first_seen=datetime(2026, 12, 14, 9, tzinfo=UTC),
        updated_at=datetime(2026, 12, 20, 2, tzinfo=UTC),
    )
    daily = map_read._padded_daily(nightly, days)
    assert daily[days.index("2026-12-15")] == 150
    assert daily[-1] == 0
    # No write time, or one none of the counts' dates reaches: as they are.
    bare = types.SimpleNamespace(daily=counts, first_seen=None)
    assert map_read._padded_daily(bare, days) == counts
    old = types.SimpleNamespace(
        daily=counts, first_seen=None, updated_at=datetime(2026, 11, 1, tzinfo=UTC)
    )
    assert map_read._padded_daily(old, days) == counts


def test_a_dots_date_is_its_units_own():
    assert map_read._date_of(datetime(2026, 12, 15, 0, 28, tzinfo=UTC)) == (
        "2026-12-15"
    )
    assert map_read._date_of("2026-12-13T01:40:00Z") == "2026-12-13"
    assert map_read._date_of(None) is None


def test_groups_side_by_side_never_share_a_colour():
    clusters = [
        _c("a", 100, centroid=[0.0, 0.0, 0.0], radius=1.0, dots=10),
        _c("b", 90, centroid=[2.5, 0.0, 0.0], radius=1.0, dots=10),
        _c("c", 80, centroid=[20.0, 0.0, 0.0], radius=1.0, dots=10),
    ]
    color_indexes(clusters)
    by_id = {c["id"]: c["color_index"] for c in clusters}
    # a and b are not listed as neighbours, but their halos nearly touch.
    assert by_id["a"] != by_id["b"]
    # Far away, c takes a colour not used yet rather than repeating a.
    assert by_id["c"] not in (by_id["a"], by_id["b"])


def test_groups_side_by_side_never_take_colours_that_look_alike():
    """Amber and orange read as one colour side by side: near groups never
    take both, while every group keeps a colour of its own."""
    look_alike = {4, 6}
    for n in range(2, 7):
        ids = [f"g{i}" for i in range(n)]
        clusters = [
            _c(cid, 100 - i, neighbors=[o for o in ids if o != cid])
            for i, cid in enumerate(ids)
        ]
        color_indexes(clusters)
        colours = [c["color_index"] for c in clusters]
        assert len(set(colours)) == n
        if n <= len(map_read.CAT_SEQ) - 1:
            assert not look_alike <= set(colours), (n, colours)


def test_islands_keep_the_order_of_their_sizes_on_one_scale():
    """The demo's three suggestions (1,180, 860 and 410 sessions) all fell
    under the floor and were drawn alike; on one scale, raised together,
    they keep the order of their sizes, the smallest at the floor."""
    topics = [
        _c(f"t{i}", 100, radius=r, share=s, dots=50)
        for i, (r, s) in enumerate(
            [(0.956, 0.26), (0.68, 0.12), (0.623, 0.0677), (0.6, 0.05)]
        )
    ]
    islands = [
        _c("sug:a", 1180, kind="emerging", radius=0.2, share=0.0064, dots=13),
        _c("sug:b", 860, kind="emerging", radius=0.9, share=0.0047, dots=10),
        _c("sug:c", 410, kind="emerging", radius=0.1, share=0.0022, dots=10),
    ]
    clusters = topics + islands

    map_read._island_radii(clusters, {"sug:a", "sug:b", "sug:c"})

    a, b, c = (island["radius"] for island in islands)
    assert a > b > c == map_read.PART_RADIUS_MIN
    assert a / c == pytest.approx((0.0064 / 0.0022) ** 0.5, rel=0.01)
    # The groups around them keep theirs.
    assert [t["radius"] for t in topics] == [0.956, 0.68, 0.623, 0.6]


def test_story_attributes_come_from_the_failing_parts():
    def lobe(lid, failing, rows):
        return {
            "id": lid,
            "outcome_mix": {"unresolved": failing, "escalated": 0},
            "top_attrs": rows,
        }

    linked = {"key": "short", "v": "x", "share": 1.0, "lift": 9.9}
    prompt = {"key": "prompt_version", "v": "v2.4", "share": 1.0, "lift": 1.2}
    channel = {"key": "channel", "v": "email", "share": 0.4, "lift": 2.0}
    language = {"key": "repo_language", "v": "Go", "share": 0.8, "lift": 4.0}
    refund = lobe("refund:fail", 90, [linked, prompt, channel])
    upgrade = lobe("upgrade:fail", 40, [language])
    clusters = [
        _c("refund", 100, lobes=[refund]),
        _c("upgrade", 100, lobes=[upgrade]),
    ]
    for cluster in clusters:
        cluster["flags"] = {"handoff_expected": False}

    keys, values = map_read._stories(clusters, "country")

    assert keys == ["prompt_version", "repo_language", "country"]
    assert values == {"prompt_version": "v2.4", "repo_language": "Go"}
    assert map_read._stories([], None) == ([], {})
    # One failing part's attribute, then the attributes with a clearly
    # worse value fill Colour by's suggestions, up to three.
    keys, _ = map_read._stories(
        clusters[:1], ["prompt_version", "channel", "model", "country"]
    )
    assert keys == ["prompt_version", "channel", "model"]


def test_every_attribute_with_a_clearly_worse_value_is_suggested():
    points = []
    for i in range(120):
        version = "v2.4" if i < 60 else "v2.3"
        channel = "email" if i % 3 == 0 else "chat"
        bad = (version == "v2.4" and i % 4 != 0) or (channel == "email" and i % 2)
        points.append(
            {
                "outcome": "unresolved" if bad else "resolved",
                "attrs": {
                    "prompt_version": version,
                    "channel": channel,
                    "plan": "business" if i % 2 else "free",
                },
            }
        )
    keys = map_read._attr_keys(points)

    ranked = map_read._gap_keys(points, keys)

    # v2.4 fails 58 points more often; email 25 points more often than chat.
    assert ranked[0] == "prompt_version"
    assert "channel" in ranked
    assert map_read._widest_gap(points, "channel") == pytest.approx(0.25)
    assert map_read._story_key(points, keys) == "prompt_version"
    assert map_read._widest_gap(points, "missing") == 0.0


@pytest.mark.django_db
def test_other_and_islands_each_keep_their_own_outcomes(live_project, no_map_lobes):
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
        daily=[0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2, 2],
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
        outcomes=("unresolved",),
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
    other = clusters["other"]
    assert island["outcome_mix"]["unresolved"] == 4
    assert sum(island["outcome_mix"].values()) == island["size"] == 4
    # Other's own units only: the island's 4 unresolved units left it.
    assert other["outcome_mix"]["unresolved"] == 0
    assert sum(other["outcome_mix"].values()) == other["size"] == 6
    # The island's first day with units names its since.
    assert island["emerging"]["first_seen"] == result["meta"]["days"][12]


@pytest.mark.django_db
def test_a_suggestion_just_added_draws_as_a_sorting_island(live_project, no_map_lobes):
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
        daily=[2, 2],
        quotes=[],
        centroid=[0.0, 1.0, 0.0],
        embed_model="hash-v1",
        state="accepted",
    )
    added = topic(
        live_project,
        "Gift cards",
        status="active",
        origin="review",
        origin_ref={"review_id": str(item.id)},
        first_seen_at=item.first_seen,
        sort_progress={"done": 0, "total": None, "started_at": NOW.isoformat()},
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
    gift = clusters[str(added.id)]
    assert gift["kind"] == "added"
    assert gift["flags"]["sorting"] is True
    assert gift["size"] == 4 and gift["dots"] == 4
    assert gift["color_index"] == map_read.EMERGING_COLOR
    # A topic now: it opens its own page, not the suggestion.
    assert gift["emerging"] is None
    assert gift["since"] == "Dec 7"
    drawn = {p["id"] for p in result["points"] if p["cluster_id"] == str(added.id)}
    assert drawn == {f"near-{i:03d}" for i in range(4)}
    assert all(
        p["topic_id"] == str(added.id)
        for p in result["points"]
        if p["cluster_id"] == str(added.id)
    )
    assert clusters["other"]["size"] == 6
    assert not any(c["kind"] == "emerging" for c in result["clusters"])


@pytest.mark.django_db
def test_an_added_suggestion_draws_the_units_it_took_while_sorting(
    live_project, no_map_lobes
):
    # Adding a suggestion moves the units it was found in into the new
    # topic at once. While the last 30 days sort in, those are its dots:
    # it is drawn with a solid ring and "Sorting", never as an empty topic.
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
        daily=[2, 2],
        quotes=[],
        centroid=[0.0, 1.0, 0.0],
        embed_model="hash-v1",
        state="accepted",
    )
    added = topic(
        live_project,
        "Gift cards",
        status="active",
        origin="review",
        origin_ref={"review_id": str(item.id)},
        first_seen_at=item.first_seen,
        sort_progress={"done": 0, "total": None, "started_at": NOW.isoformat()},
    )
    group(
        live_project,
        "want",
        added,
        4,
        prefix="took",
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
    gift = clusters[str(added.id)]
    assert gift["kind"] == "added"
    assert gift["flags"]["sorting"] is True
    assert gift["size"] == 4 and gift["dots"] == 4
    drawn = {p["id"] for p in result["points"] if p["cluster_id"] == str(added.id)}
    assert drawn == {f"took-{i:03d}" for i in range(4)}
    assert all(p["date"] for p in result["points"])
    # Other keeps its own six units.
    assert clusters["other"]["size"] == 6


@pytest.mark.django_db
def test_a_topic_added_then_undone_is_not_drawn(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    undone = topic(
        live_project,
        "Refund status (part)",
        status="hidden",
        origin_ref={"removed": True},
    )
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")
    group(live_project, "want", undone, 3, prefix="u", centre=(5.0, 5.0))

    result = model_for(live_project)

    clusters = {c["id"]: c for c in result["clusters"]}
    assert str(undone.id) not in clusters
    assert clusters["other"]["size"] == 3
    drawn = {p["cluster_id"] for p in result["points"] if p["id"].startswith("u-")}
    assert drawn == {"other"}


@pytest.mark.django_db
def test_a_grouping_sorted_again_waits_for_its_sort(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    progress = {"done": 25, "total": 100, "started_at": NOW.isoformat()}
    a = topic(live_project, "Refund status", sort_progress=progress)
    b = topic(live_project, "Track an order", sort_progress=progress)
    topic(live_project, "Login")
    layout(live_project, "want")
    group(live_project, "want", a, 5, prefix="a")
    group(live_project, "want", b, 5, prefix="b")

    result = model_for(live_project)

    assert result["meta"]["state"] == "sorting"
    assert result["meta"]["sorting_pct"] == 0.25
    assert result["points"] == []


@pytest.mark.django_db
def test_a_renamed_topic_reads_its_new_name_at_once(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    group(live_project, "want", refunds, 10, prefix="r")
    first = model_for(live_project)
    refunds.name = "Refund questions"
    refunds.save(update_fields=["name", "updated_at"])

    again = model_for(live_project)

    def name(result):
        return next(c["name"] for c in result["clusters"] if c["id"] == str(refunds.id))

    assert name(first) == "Refund status"
    assert name(again) == "Refund questions"


@pytest.mark.django_db
def test_a_topic_made_after_the_layout_is_flagged_so(live_project, no_map_lobes):
    """Only a topic made after the nightly layout ran is flagged: a topic
    first seen this week that the layout drew is not (its halo follows its
    dots)."""
    from tracer.models.topics import Topic
    from tracer.tests._topics import topic

    drawn = topic(live_project, "Cancel subscription")
    late = topic(live_project, "Price match request")
    layout(live_project, "want")  # computed 3 h before NOW
    Topic.objects.filter(id=drawn.id).update(created_at=NOW - timedelta(days=2))
    Topic.objects.filter(id=late.id).update(created_at=NOW - timedelta(hours=1))
    group(live_project, "want", drawn, 10, prefix="c")
    group(live_project, "want", late, 6, prefix="p", centre=(3.0, 3.0))

    result = model_for(live_project)
    flags = {c["id"]: c["flags"] for c in result["clusters"]}

    assert flags[str(drawn.id)]["since_layout"] is False
    assert flags[str(late.id)]["since_layout"] is True


@pytest.mark.django_db
def test_smaller_reads_and_topic_pages_draw_from_one_build(live_project, no_map_lobes):
    from tracer.models.topics import TopicAssignment
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    login = topic(live_project, "Login")
    sub = topic(live_project, "Refund late", parent=refunds)
    layout(live_project, "want")
    made = group(live_project, "want", refunds, 30, prefix="r")
    TopicAssignment.objects.filter(fact__in=made[:5]).update(sub_topic=sub)
    group(live_project, "want", login, 12, prefix="l", centre=(4.0, 0.0))

    full = model_for(live_project)
    small = model_for(live_project, max_points=100)
    page = model_for(live_project, topic_id=str(refunds.id))

    def refund_of(result):
        return next(c for c in result["clusters"] if c["id"] == str(refunds.id))

    # The tile's read keeps every group's exact size and mix, in fewer dots.
    assert len(small["points"]) <= 100
    assert refund_of(small)["size"] == 30
    assert refund_of(small)["outcome_mix"] == refund_of(full)["outcome_mix"]
    # A topic page: one dot stands for as many units as on the hub's map,
    # with the topic's subtopics.
    spp = full["meta"]["sessions_per_point"]
    assert page["meta"]["sessions_per_point"] == spp
    expected = [{"id": str(sub.id), "name": "Refund late", "sessions": 5}]
    assert refund_of(page)["subtopics"] == expected
    assert "subtopics" not in refund_of(full)


@pytest.mark.django_db
def test_a_topic_pages_failing_part_is_counted_as_its_breakdown_counts_it(
    live_project,
):
    """The dots' weights only estimate a failing part. On a topic page, a
    part named after a topic of the paired grouping carries the week's units
    in both topics, as the page's Breakdown counts that pair; a part named
    after an attribute keeps its estimate."""
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    failed = topic(live_project, "Said done but the tool failed", lens="short")
    made = group(live_project, "want", refunds, 12, prefix="r")
    for f in made[:7]:
        assign(live_project, "short", f, failed)
    # In the failing topic, but not this week: not counted.
    old = fact(live_project, "r-old", NOW - timedelta(days=9))
    assign(live_project, "want", old, refunds)
    assign(live_project, "short", old, failed)
    link = {"source": "link", "key": "short", "v": str(failed.id)}
    attr = {"source": "attr", "key": "model", "v": "x"}
    focus = {
        "id": str(refunds.id),
        "lobes": [
            {"id": "l1", "size": 9, "rule": link},
            {"id": "l2", "size": 4, "rule": attr},
        ],
    }

    map_read._counted_parts(live_project, "want", focus, str(refunds.id), WINDOW)

    assert [lobe["size"] for lobe in focus["lobes"]] == [7, 4]


@pytest.mark.django_db
def test_the_hub_counts_a_linked_failing_part_as_the_topic_page_does(
    live_project, monkeypatch
):
    """The same failing part reads one number on the hub's map and on the
    topic page: a part named after a topic of the paired grouping is
    counted on both, not added up from its dots' weights on the hub."""
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    failed = topic(live_project, "Said done but the tool failed", lens="short")
    layout(live_project, "want")
    made = group(live_project, "want", refunds, 12, prefix="r")
    for f in made[:7]:
        assign(live_project, "short", f, failed)
    cid = str(refunds.id)
    link = {"source": "link", "key": "short", "v": str(failed.id)}

    def lobes_for(project, lens, cluster_points, **_kw):
        mix = {"resolved": 3, "partial": 0, "escalated": 0, "unresolved": 6}
        return {
            cid: [{"id": f"{cid}:fail", "size": 9, "rule": link, "outcome_mix": mix}]
        }

    parts = types.ModuleType("tracer.services.topics.map_lobes")
    parts.lobes_for = lobes_for
    parts.regions_for = lambda clusters: {}
    parts.highlights = lambda model: []
    monkeypatch.setitem(sys.modules, "tracer.services.topics.map_lobes", parts)

    hub = model_for(live_project)
    page = model_for(live_project, topic_id=cid)

    def part_of(result):
        cluster = next(c for c in result["clusters"] if c["id"] == cid)
        return cluster["lobes"][0]

    assert part_of(hub)["size"] == 7
    assert part_of(page)["size"] == part_of(hub)["size"]
    # Its outcome mix is scaled to the counted 7, so its "N% failed" is
    # taken on the same sessions as its count (6 of 9 → 5 of 7, not 6 of 7).
    mix = part_of(hub)["outcome_mix"]
    assert sum(mix.values()) == 7
    assert mix == {"resolved": 2, "partial": 0, "escalated": 0, "unresolved": 5}


# ─── The units a dot stands for ──────────────────────────────────────────────
def scattered(project, lens, topic, n, *, prefix, offset=0.0):
    """``n`` units of ``topic`` placed apart from each other (no two at the
    same distance from a third), started a day before NOW."""
    made = []
    for i in range(n):
        f = fact(project, f"{prefix}-{i:03d}", NOW - timedelta(days=1, minutes=i))
        assign(project, lens, f, topic)
        place(
            project,
            lens,
            f,
            offset + (i * 0.6180339887) % 1.0 * 4,
            (i * 0.7548776662) % 1.0 * 4,
            (i * 0.5698402910) % 1.0,
        )
        made.append(f)
    return made


@pytest.mark.django_db
def test_a_dot_stands_for_the_units_of_its_group_nearest_it(
    live_project, no_map_lobes, monkeypatch
):
    """Each unit of a group and week is stood for by the group's dot nearest
    it: picked dots give their own units first, then every unit of their
    group nearer them than any other dot of it, and none of another group."""
    from tracer.models.topics import TopicMapPoint
    from tracer.tests._topics import topic

    # One dot for every 5 units.
    monkeypatch.setattr(map_read, "sessions_per_point", lambda total: 5)
    refunds = topic(live_project, "Refund status")
    login = topic(live_project, "Login")
    layout(live_project, "want")
    scattered(live_project, "want", refunds, 100, prefix="r")
    scattered(live_project, "want", login, 30, prefix="l", offset=0.5)
    points = model_for(live_project)["points"]
    dots = [p for p in points if p["cluster_id"] == str(refunds.id)]
    assert len(dots) == 20
    picked = [dots[0]["id"], dots[7]["id"]]

    stood = map_read.represented_units(live_project, "want", picked, end=NOW)

    where = {
        p.unit_id: (p.x, p.y, p.z)
        for p in TopicMapPoint.objects.filter(project=live_project, lens="want")
    }

    def nearest(unit_id):
        x, y, z = where[unit_id]
        return min(
            dots,
            key=lambda d: (d["x"] - x) ** 2 + (d["y"] - y) ** 2 + (d["z"] - z) ** 2,
        )["id"]

    expected = {u for u in where if u.startswith("r-") and nearest(u) in picked}
    assert stood[:2] == picked
    assert set(stood) == expected
    assert len(stood) > len(picked)
    assert not any(u.startswith("l-") for u in stood)
    # At most ``limit``, the picked dots' own first.
    limited = map_read.represented_units(live_project, "want", picked, end=NOW, limit=3)
    assert limited == stood[:3]


@pytest.mark.django_db
def test_units_the_layout_did_not_place_are_shared_out_among_the_dots(
    live_project, no_map_lobes, monkeypatch
):
    """The layout places a sample: a group's units with no place on the map
    are still stood for, each by exactly one of its dots, so the dots picked
    move about what the selection bar counts, not only the placed units
    nearest them (QA moved 322 of 2,520 sessions selected)."""
    from tracer.tests._topics import topic

    monkeypatch.setattr(map_read, "sessions_per_point", lambda total: 5)
    refunds = topic(live_project, "Refund status")
    layout(live_project, "want")
    scattered(live_project, "want", refunds, 60, prefix="r")
    unplaced = set()
    for i in range(90):
        f = fact(live_project, f"u-{i:03d}", NOW - timedelta(days=1, minutes=i))
        assign(live_project, "want", f, refunds)
        unplaced.add(f.unit_id)
    # Other: a few placed, the rest not (the islands are carved from those).
    scattered(live_project, "want", None, 20, prefix="o", offset=6.0)
    for i in range(40):
        f = fact(live_project, f"ou-{i:03d}", NOW - timedelta(days=1, minutes=i))
        assign(live_project, "want", f, None)
    points = model_for(live_project)["points"]
    dots = [p["id"] for p in points if p["cluster_id"] == str(refunds.id)]
    assert len(dots) > 2
    others = [p["id"] for p in points if p["cluster_id"] == map_read.OTHER]
    assert others
    # Other's dots stand for its placed units only.
    from_other = map_read.represented_units(live_project, "want", others, end=NOW)
    assert from_other
    assert not [u for u in from_other if u.startswith("ou-") and u not in others]

    each = [
        set(map_read.represented_units(live_project, "want", [dot], end=NOW))
        for dot in dots
    ]

    every = {f"r-{i:03d}" for i in range(60)} | unplaced
    assert set().union(*each) == every
    # Each unit is stood for by one dot only.
    assert sum(len(stood) for stood in each) == len(every)
    picked = map_read.represented_units(live_project, "want", dots[:2], end=NOW)
    assert unplaced & set(picked)
    assert set(picked) == each[0] | each[1]


@pytest.mark.django_db
def test_a_dot_with_no_drawn_map_stands_for_itself(live_project, no_map_lobes):
    from tracer.tests._topics import topic

    refunds = topic(live_project, "Refund status")
    scattered(live_project, "want", refunds, 12, prefix="r")

    stood = map_read.represented_units(
        live_project, "want", ["r-001", "r-002"], end=NOW
    )

    # No layout yet: nothing is drawn, so only the units named move.
    assert stood == ["r-001", "r-002"]
