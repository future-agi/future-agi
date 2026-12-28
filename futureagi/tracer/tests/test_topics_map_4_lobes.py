"""Failing parts of map groups: ``map_lobes.lobes_for`` (map-4, F201).

Clusters are built by hand. Every fixture's numbers were worked out so that
each rejection case fails exactly one threshold:

- the base part (20 dots at 80% bad against 40 at 10% bad) passes with
  ratio 8, gap 0.70 and z ≈ 5.4;
- each rejection keeps the other thresholds passing (noted per case).
"""

from __future__ import annotations

import copy
import math
import types

import pytest

from tracer.services.topics import map_lobes

pytestmark = pytest.mark.unit

REAL_UNIT_MANY = map_lobes._unit_many
REAL_TOPIC_NAMES = map_lobes._topic_names
BAD = "unresolved"
OK = "resolved"
DAYS = [f"2026-11-{d:02d}" for d in range(18, 31)] + ["2026-12-01"]
TID = "5f0c2a8e-1f4b-4c39-9d1e-2b7f6a1c0d11"
LINK_NAME = "Said done while the tool said pending"


@pytest.fixture(autouse=True)
def no_database(monkeypatch):
    monkeypatch.setattr(map_lobes, "_unit_many", lambda project: "sessions")
    monkeypatch.setattr(map_lobes, "_topic_names", lambda project, ids: {})


def pt(
    pid, cid, *, outcome=OK, attrs=None, day=10, x=0.0, y=0.0, links=None, sessions=90
):
    return {
        "id": pid,
        "cluster_id": cid,
        "day": day,
        "outcome": outcome,
        "attrs": dict(attrs or {}),
        "x": x,
        "y": y,
        "z": 0.0,
        "sessions": sessions,
        "lobe_id": None,
        "links": dict(links or {}),
    }


def ring(i, n, radius=2.0):
    angle = 2 * math.pi * i / n
    return radius * math.cos(angle), radius * math.sin(angle)


def base_cluster(cid="A", *, s_day=lambda i: 10, r_day=lambda i: 10):
    """20 dots on Prompt v2.4 (16 bad) packed at (5, 5); 40 on v2.3 (4 bad)
    spread on a ring around the origin."""
    points = []
    for i in range(20):
        points.append(
            pt(
                f"{cid}-s{i}",
                cid,
                outcome=BAD if i < 16 else OK,
                attrs={"prompt_version": "v2.4"},
                day=s_day(i),
                x=5 + (i % 5) * 0.02,
                y=5 + (i // 5) * 0.02,
            )
        )
    for i in range(40):
        x, y = ring(i, 40)
        points.append(
            pt(
                f"{cid}-r{i}",
                cid,
                outcome=BAD if i < 4 else OK,
                attrs={"prompt_version": "v2.3"},
                day=r_day(i),
                x=x,
                y=y,
            )
        )
    return points


def part_cluster(
    s_n, s_bad, r_n, r_bad, *, key="prompt_version", value="v2.4", rest_attrs=None
):
    points = [
        pt(f"s{i}", "A", outcome=BAD if i < s_bad else OK, attrs={key: value})
        for i in range(s_n)
    ]
    for i in range(r_n):
        attrs = rest_attrs(i) if rest_attrs else {}
        points.append(pt(f"r{i}", "A", outcome=BAD if i < r_bad else OK, attrs=attrs))
    return {"A": points}


# ─── Parts ───────────────────────────────────────────────────────────────────
def test_a_failing_part_is_found_named_and_measured():
    points = base_cluster()
    found = map_lobes.lobes_for(None, "want", {"A": points})

    assert list(found) == ["A"]
    (lobe,) = found["A"]
    assert lobe["id"] == "A:fail"
    assert lobe["name"] == "Prompt v2.4 part"
    assert lobe["whole"] is False
    assert lobe["whole_share"] is None
    assert lobe["size"] == 20 * 90
    assert lobe["dots"] == 20
    assert lobe["outcome_mix"] == {
        "resolved": 4 * 90,
        "partial": 0,
        "escalated": 0,
        "unresolved": 16 * 90,
        "unclear": 0,
    }
    assert lobe["why"].startswith("Prompt v2.4 100% here vs")
    assert lobe["why"] == "Prompt v2.4 100% here vs 33% overall · 80% failed"
    assert lobe["rule"] == {"source": "attr", "key": "prompt_version", "v": "v2.4"}
    assert lobe["scattered"] is False
    assert lobe["radius"] == 0.4
    assert lobe["top_attrs"][0] == {
        "key": "prompt_version",
        "label": "Prompt",
        "v": "v2.4",
        "v_label": "Prompt v2.4",
        "share": 1.0,
        "rest": 0.0,
        "lift": 9.9,
        "overall": 0.333,
    }
    assert lobe["since_day"] == 10


def test_membership_covers_every_day_and_only_the_value():
    points = base_cluster()
    points += [
        pt(f"old-s{i}", "A", attrs={"prompt_version": "v2.4"}, day=3) for i in range(3)
    ]
    points += [
        pt(f"old-r{i}", "A", attrs={"prompt_version": "v2.3"}, day=3) for i in range(3)
    ]

    found = map_lobes.lobes_for(None, "want", {"A": points})

    tagged = {p["id"] for p in points if p["lobe_id"] == "A:fail"}
    carrying = {p["id"] for p in points if p["attrs"]["prompt_version"] == "v2.4"}
    assert tagged == carrying
    assert len(tagged) == 23
    assert all(
        p["lobe_id"] is None for p in points if p["attrs"]["prompt_version"] == "v2.3"
    )
    # Statistics stay on this week's dots; membership reaches last week.
    assert found["A"][0]["dots"] == 20
    assert found["A"][0]["since_day"] == 3
    assert sorted(found["A"][0]["unit_ids"]) == sorted(tagged)
    assert " · since" not in found["A"][0]["why"]


def test_the_why_line_says_since_when_days_are_given():
    points = base_cluster(s_day=lambda i: 9 + i % 5, r_day=lambda i: 7 + i % 7)

    with_days = map_lobes.lobes_for(
        None, "want", {"A": copy.deepcopy(points)}, days=DAYS
    )
    without = map_lobes.lobes_for(None, "want", {"A": copy.deepcopy(points)})

    assert with_days["A"][0]["since_day"] == 9
    assert with_days["A"][0]["why"].endswith(" · since Nov 27")
    assert "since" not in without["A"][0]["why"]


def test_a_part_as_old_as_its_group_never_says_since():
    # The caller sends this week only (days 7–13), and the part is there from
    # day 7 like the rest of the group: no "since".
    points = base_cluster(s_day=lambda i: 7 + i % 7, r_day=lambda i: 7 + i % 7)

    found = map_lobes.lobes_for(None, "want", {"A": points}, days=DAYS)

    assert found["A"][0]["since_day"] == 7
    assert "since" not in found["A"][0]["why"]


def _earlier(cid="A", *, v24_days=(), v23_days=range(7)):
    return {
        cid: [
            pt(f"e24-{n}", cid, attrs={"prompt_version": "v2.4"}, day=d)
            for n, d in enumerate(v24_days)
        ]
        + [
            pt(f"e23-{n}", cid, attrs={"prompt_version": "v2.3"}, day=d)
            for n, d in enumerate(v23_days)
        ]
    }


def test_the_week_before_dates_a_part_from_the_day_it_began():
    # The part began the day before this week (a release on day 6): its
    # "since" is that day, not the first day of the week received.
    points = base_cluster(s_day=lambda i: 7 + i % 7, r_day=lambda i: 7 + i % 7)
    earlier = _earlier(v24_days=(6, 6))

    found = map_lobes.lobes_for(None, "want", {"A": points}, days=DAYS, earlier=earlier)

    (lobe,) = found["A"]
    assert lobe["since_day"] == 6
    assert lobe["why"].endswith(" · since Nov 24")
    # The earlier dots only date the part: never members, never counted.
    assert all(p["lobe_id"] is None for p in earlier["A"])
    assert lobe["dots"] == 20


def test_a_part_is_dated_by_its_first_units_own_date():
    # QA: Refund's v2.4 part (released 23:59 on Dec 12) read "since Dec 14",
    # the name of the map's day that runs from the evening of Dec 13, where
    # its first units started. It is dated by those units' own date.
    points = base_cluster(s_day=lambda i: 7 + i % 7, r_day=lambda i: 7 + i % 7)
    earlier = _earlier(v24_days=(6, 6))
    for point, date in zip(earlier["A"][:2], ("2026-11-23", "2026-11-24"), strict=True):
        point["date"] = date

    found = map_lobes.lobes_for(None, "want", {"A": points}, days=DAYS, earlier=earlier)

    (lobe,) = found["A"]
    assert lobe["since_day"] == 6
    assert lobe["since_date"] == "2026-11-23"
    assert lobe["why"].endswith(" · since Nov 23")


def test_a_stray_early_dot_never_dates_a_part():
    # Two lone v2.4 dots last week: the part still begins this week, the
    # first day its share reaches half its share now, two days running.
    points = base_cluster(s_day=lambda i: 7 + i % 7, r_day=lambda i: 7 + i % 7)

    found = map_lobes.lobes_for(
        None, "want", {"A": points}, days=DAYS, earlier=_earlier(v24_days=(0, 3))
    )

    assert found["A"][0]["since_day"] == 7
    assert found["A"][0]["why"].endswith(" · since Nov 25")


def test_a_part_there_from_the_start_of_the_range_has_no_since():
    points = base_cluster(s_day=lambda i: 7 + i % 7, r_day=lambda i: 7 + i % 7)
    earlier = _earlier(v24_days=tuple(range(7)), v23_days=tuple(range(7)) * 2)

    found = map_lobes.lobes_for(None, "want", {"A": points}, days=DAYS, earlier=earlier)

    assert found["A"][0]["since_day"] is None
    assert "since" not in found["A"][0]["why"]


@pytest.mark.parametrize(
    ("key", "value", "name"),
    [
        ("prompt_version", "v2.4", "Prompt v2.4 part"),
        ("gen_ai.agent.version", "1.9", "Agent 1.9 part"),
        ("org_plan", "plus", "Plus plan part"),
        ("service_version", "Concierge 3.1", "On Concierge 3.1"),
        ("model", "claude-sonnet-5-5", "Model claude-sonnet-5-5"),
        ("metadata.repo_language", "Go", "Repo language Go"),
    ],
)
def test_a_part_named_by_a_bare_value_carries_its_attribute(key, value, name):
    assert map_lobes._part_name(key, value) == name


@pytest.mark.parametrize(
    ("case", "clusters"),
    [
        # ratio 0.70 / 0.50 = 1.4; gap 0.20, z ≈ 3.5, 100 dots, share 0.25 pass
        ("ratio below 1.5", part_cluster(100, 70, 300, 150)),
        # gap 0.20 - 0.10 = 0.10; ratio 2, z ≈ 3.9, share 0.2 pass
        ("gap below 15 points", part_cluster(200, 40, 800, 80)),
        # 9 dots; share 0.15, ratio and gap unbounded, z ≈ 7.7 pass
        ("fewer than 10 dots", part_cluster(9, 9, 51, 0)),
        # z ≈ 1.95; ratio 5, gap 0.40, share 0.5 pass
        ("z below 2.5", part_cluster(10, 5, 10, 1)),
        # share 10 / 250 = 0.04; everything else passes (z ≈ 15.8)
        ("share below 5%", part_cluster(10, 10, 240, 0)),
        ("user ids", part_cluster(20, 16, 40, 4, key="user_id", value="u-1")),
        # 61 distinct values across the lens; the part itself would pass
        (
            "a key with more than 50 values",
            part_cluster(
                20, 16, 60, 6, rest_attrs=lambda i: {"prompt_version": f"u{i}"}
            ),
        ),
        ("number values", part_cluster(20, 16, 40, 4, value=2.4)),
        ("integer values", part_cluster(20, 16, 40, 4, value=24)),
    ],
)
def test_parts_that_miss_one_threshold_are_rejected(case, clusters):
    found = map_lobes.lobes_for(None, "want", clusters)

    assert found == {}, case
    assert all(p["lobe_id"] is None for p in clusters["A"]), case


def test_the_same_part_passes_when_every_threshold_holds():
    clusters = part_cluster(20, 16, 40, 4)

    assert [
        lobe["name"] for lobe in map_lobes.lobes_for(None, "want", clusters)["A"]
    ] == ["Prompt v2.4 part"]


# ─── Whole groups ────────────────────────────────────────────────────────────
def whole_lens(spanish_in_rest, bad_spanish_rest, bad_english_rest):
    group = [
        pt(
            f"M{i}",
            "M",
            outcome=BAD if i < 28 else OK,
            attrs={"language": "Spanish" if i < 38 else "English"},
        )
        for i in range(40)
    ]
    rest = []
    for i in range(60):
        spanish = i < spanish_in_rest
        bad = (
            (i < bad_spanish_rest)
            if spanish
            else (i - spanish_in_rest < bad_english_rest)
        )
        rest.append(
            pt(
                f"N{i}",
                "N",
                outcome=BAD if bad else OK,
                attrs={"language": "Spanish" if spanish else "English"},
            )
        )
    return {"M": group, "N": rest}


def test_a_value_on_almost_all_of_a_failing_group_marks_the_whole_group(monkeypatch):
    monkeypatch.setattr(map_lobes, "_unit_many", lambda project: "calls")
    # M: 38 of 40 Spanish, 70% bad. N (the rest of the lens): 6 of 60
    # Spanish, 10% bad. Lift 0.95 / 0.10 = 9.5; z ≈ 6.2.
    clusters = whole_lens(6, 3, 3)

    found = map_lobes.lobes_for(None, "short", clusters)

    assert list(found) == ["M"]
    (lobe,) = found["M"]
    assert lobe["id"] == "M:fail"
    assert lobe["whole"] is True
    assert lobe["whole_share"] == 0.95
    assert lobe["name"] == "Spanish calls"
    assert lobe["scattered"] is False
    assert lobe["size"] == 38 * 90
    assert lobe["rule"] == {"source": "attr", "key": "language", "v": "Spanish"}
    assert lobe["top_attrs"][0]["share"] == 0.95
    assert lobe["top_attrs"][0]["rest"] == 0.1
    assert lobe["top_attrs"][0]["lift"] == 9.5
    assert lobe["why"].startswith("Spanish 95% here vs")


def test_a_whole_group_needs_the_value_to_be_rarer_elsewhere(monkeypatch):
    monkeypatch.setattr(map_lobes, "_unit_many", lambda project: "calls")
    # N is 36 of 60 Spanish: lift 0.95 / 0.60 ≈ 1.6. N's own parts fail the
    # ratio (4/36 against 2/24).
    clusters = whole_lens(36, 4, 2)

    assert map_lobes.lobes_for(None, "short", clusters) == {}


# ─── Cross-lens parts ────────────────────────────────────────────────────────
def test_a_part_defined_by_the_paired_lens_takes_that_groups_name(monkeypatch):
    monkeypatch.setattr(
        map_lobes, "_topic_names", lambda project, ids: {TID: LINK_NAME}
    )
    points = [
        pt(
            f"s{i}",
            "A",
            outcome=BAD if i < 16 else OK,
            links={"short": TID, "want": "A"},
        )
        for i in range(20)
    ]
    points += [
        pt(
            f"r{i}",
            "A",
            outcome=BAD if i < 4 else OK,
            links={"short": None, "want": "A"},
        )
        for i in range(40)
    ]

    found = map_lobes.lobes_for(None, "want", {"A": points})

    (lobe,) = found["A"]
    assert lobe["name"] == LINK_NAME
    assert lobe["rule"] == {"source": "link", "key": "short", "v": TID}
    assert lobe["why"].startswith(f"{LINK_NAME} 100% here vs")


def test_other_lenses_pair_with_what_users_want(monkeypatch):
    monkeypatch.setattr(
        map_lobes, "_topic_names", lambda project, ids: {TID: "Refund status"}
    )
    points = [
        pt(f"s{i}", "A", outcome=BAD if i < 16 else OK, links={"want": TID})
        for i in range(20)
    ]
    points += [
        pt(f"r{i}", "A", outcome=BAD if i < 4 else OK, links={"want": "other"})
        for i in range(40)
    ]

    found = map_lobes.lobes_for(None, "short", {"A": points})

    assert found["A"][0]["rule"] == {"source": "link", "key": "want", "v": TID}
    assert found["A"][0]["name"] == "Refund status"


# ─── Choosing ────────────────────────────────────────────────────────────────
def test_at_most_two_parts_per_group():
    # Tools a, b, c: 20 dots each at 90% bad; tool d: 60 dots, none bad.
    # Each of a, b, c: 0.90 against 0.36, z ≈ 4.4; equal scores, so ties
    # break on the value.
    points = []
    for tool in ("a", "b", "c"):
        points += [
            pt(
                f"{tool}{i}",
                "A",
                outcome=BAD if i < 18 else OK,
                attrs={"tool_name": tool},
            )
            for i in range(20)
        ]
    points += [pt(f"d{i}", "A", attrs={"tool_name": "d"}) for i in range(60)]

    found = map_lobes.lobes_for(None, "want", {"A": points})

    assert [lobe["id"] for lobe in found["A"]] == ["A:fail", "A:fail2"]
    assert [lobe["name"] for lobe in found["A"]] == ["Tool a part", "Tool b part"]
    assert all(
        p["lobe_id"] is None for p in points if p["attrs"]["tool_name"] in ("c", "d")
    )


def test_overlapping_parts_keep_only_the_best():
    points = [
        pt(
            f"s{i}",
            "A",
            outcome=BAD if i < 16 else OK,
            attrs={"prompt_version": "v2.4", "tool_name": "refund"},
        )
        for i in range(20)
    ]
    points += [
        pt(
            f"r{i}",
            "A",
            outcome=BAD if i < 4 else OK,
            attrs={"prompt_version": "v2.3", "tool_name": "lookup"},
        )
        for i in range(40)
    ]

    found = map_lobes.lobes_for(None, "want", {"A": points})

    assert [lobe["name"] for lobe in found["A"]] == ["Prompt v2.4 part"]
    # The overlapping value still shows as a row of what stands out.
    assert found["A"][0]["top_attrs"][1]["v_label"] == "Tool refund"


def test_a_part_spread_across_its_group_is_scattered():
    points = []
    for i in range(60):
        x, y = ring(i, 60)
        member = i % 3 == 0
        rank = i // 3 if member else i - i // 3 - 1
        bad = rank < 16 if member else rank < 4
        points.append(
            pt(
                f"p{i}",
                "A",
                outcome=BAD if bad else OK,
                attrs={"prompt_version": "v2.4" if member else "v2.3"},
                x=x,
                y=y,
            )
        )

    (lobe,) = map_lobes.lobes_for(None, "want", {"A": points})["A"]

    assert lobe["name"] == "Prompt v2.4 part"
    assert lobe["scattered"] is True


def test_a_catch_all_value_never_names_a_part():
    """An attribute whose value is itself "Other" says nothing a part could
    be named by: it is never a candidate."""
    point = {"attrs": {"clinic": "Other", "language": "Spanish", "plan": " other "}}
    assert list(map_lobes._attr_values(point, set())) == [("language", "Spanish")]


def test_other_and_suggestions_are_never_given_parts():
    clusters = {"other": base_cluster("other"), "sug:x": base_cluster("sug:x")}

    assert map_lobes.lobes_for(None, "want", clusters) == {}
    assert all(p["lobe_id"] is None for pts in clusters.values() for p in pts)


def test_the_same_input_gives_the_same_output():
    clusters = {"A": base_cluster("A"), "B": base_cluster("B")}
    first_in = copy.deepcopy(clusters)
    second_in = copy.deepcopy(clusters)

    first = map_lobes.lobes_for(None, "want", first_in, days=DAYS)
    second = map_lobes.lobes_for(None, "want", second_in, days=DAYS)

    assert first == second
    assert [p["lobe_id"] for pts in first_in.values() for p in pts] == [
        p["lobe_id"] for pts in second_in.values() for p in pts
    ]


def test_an_earlier_lobe_id_is_never_overwritten():
    points = base_cluster()
    points[0]["lobe_id"] = "A:earlier"

    found = map_lobes.lobes_for(None, "want", {"A": points})

    assert points[0]["lobe_id"] == "A:earlier"
    assert "A-s0" not in found["A"][0]["unit_ids"]


# ─── Helpers ─────────────────────────────────────────────────────────────────
def test_z_edges():
    assert map_lobes._z(0, 0, 3, 10) == 0.0
    assert map_lobes._z(3, 10, 0, 0) == 0.0
    assert map_lobes._z(5, 10, 5, 10) == 0.0
    assert map_lobes._z(16, 20, 4, 40) == pytest.approx(5.422, abs=0.01)


@pytest.mark.parametrize(
    ("key", "value", "label"),
    [
        ("prompt_version", "v2.4", "Prompt v2.4"),
        ("service_version", "1.9", "Version 1.9"),
        ("gen_ai.agent.version", "1.9", "Agent 1.9"),
        ("tool_name", "refund", "Tool refund"),
        ("metadata.plan_tier", "business", "Business plan"),
        ("metadata.org_plan", "team", "Team plan"),
        ("environment", "production", "Production"),
        ("annotation.quality", "poor", "quality: poor"),
        ("metadata.is_vip", True, "Is vip"),
        ("language", "Spanish", "Spanish"),
    ],
)
def test_value_labels(key, value, label):
    assert map_lobes._value_label(key, value) == label


@pytest.mark.parametrize(
    ("key", "value", "words"),
    [
        ("language", "Spanish", "in Spanish"),
        ("language", "pt-BR", "with language: pt-BR"),
        ("geo.country", "China", "from China"),
        ("model", "gpt-4-0613", "on gpt-4-0613"),
        ("environment", "production", "in production"),
        ("prompt_version", "v2.4", "Prompt v2.4"),
        ("metadata.plan_tier", "business", "Business plan"),
        ("annotation.quality", "poor", "with quality: poor"),
        ("channel", "web", "with channel: web"),
        ("metadata.is_vip", True, "with vip: yes"),
        ("metadata.is_vip", "False", "with vip: no"),
        ("retries", 0, "with retries: 0"),
        ("retries", 2.0, "with retries: 2"),
        ("score", 0.123456, "with score: 0.12"),
        # Nothing recorded, a long text, an id, a time.
        ("channel", "", None),
        ("channel", "  ", None),
        ("country", "Unknown", None),
        ("prompt_version", "None", None),
        ("note", "word " * 12, None),
        ("run", "3f2b8c1e-7a64-4c0e-9d0a-51f2f6f6a001", None),
        ("started", 1766627000000, None),
        ("started", "1766627000000", None),
        ("__", "web", None),
    ],
)
def test_a_value_is_said_with_its_property_or_not_at_all(key, value, words):
    assert map_lobes.said_value(key, value) == words


def test_unit_words_without_a_database():
    traces = types.SimpleNamespace(
        topic_config=types.SimpleNamespace(unit="traces"), source="observe"
    )
    voice = types.SimpleNamespace(
        topic_config=types.SimpleNamespace(unit="traces"), source="simulator"
    )

    assert REAL_UNIT_MANY(types.SimpleNamespace()) == "sessions"
    assert REAL_UNIT_MANY(traces) == "runs"
    assert REAL_UNIT_MANY(voice) == "calls"
    assert REAL_TOPIC_NAMES(None, [TID]) == {}
    assert REAL_TOPIC_NAMES(object(), ["other", None, "not-a-uuid"]) == {}


@pytest.mark.django_db
def test_names_and_unit_words_come_from_the_database(observe_project):
    from tracer.models.topics import TopicConfig
    from tracer.tests._topics import topic

    refund = topic(observe_project, "Refund status")
    pending = topic(observe_project, "Said done while pending", lens="short")

    names = REAL_TOPIC_NAMES(
        observe_project, [str(refund.id), str(pending.id), "other", None]
    )

    assert names == {
        str(refund.id): "Refund status",
        str(pending.id): "Said done while pending",
    }

    observe_project.source = "simulator"
    observe_project.save(update_fields=["source"])
    TopicConfig.objects.create(project=observe_project, unit="traces")

    assert REAL_UNIT_MANY(observe_project) == "calls"


# ─── The support story's failing part ────────────────────────────────────────
def release_group():
    """Refund status after a release: 85 of 100 dots on Prompt v2.4, 15 on
    v2.3. 30 of the v2.4 dots said done while the tool said pending (27
    bad); the other 55 v2.4 dots fail 5 times, v2.3 once."""
    points = []
    for i in range(30):
        points.append(
            pt(
                f"done{i}",
                "A",
                outcome=BAD if i < 27 else OK,
                attrs={"prompt_version": "v2.4"},
                links={"short": TID},
            )
        )
    for i in range(55):
        points.append(
            pt(
                f"new{i}",
                "A",
                outcome=BAD if i < 5 else OK,
                attrs={"prompt_version": "v2.4"},
                links={"short": None},
            )
        )
    for i in range(15):
        points.append(
            pt(
                f"old{i}",
                "A",
                outcome=BAD if i < 1 else OK,
                attrs={"prompt_version": "v2.3"},
                links={"short": None},
            )
        )
    return points


def test_a_value_on_most_of_a_group_is_its_body_not_a_part(monkeypatch):
    monkeypatch.setattr(
        map_lobes, "_topic_names", lambda project, ids: {TID: LINK_NAME}
    )
    points = release_group()

    found = map_lobes.lobes_for(None, "want", {"A": points})

    # Prompt v2.4 is on 85% of the group: the failing part is the slice that
    # said done while pending, and every one of its dots is drawn in it.
    (lobe,) = found["A"]
    assert lobe["name"] == LINK_NAME
    assert lobe["rule"] == {"source": "link", "key": "short", "v": TID}
    assert lobe["dots"] == 30
    tagged = {p["id"] for p in points if p["lobe_id"] == "A:fail"}
    assert tagged == {f"done{i}" for i in range(30)}
    # Its fact is the attribute on all of its dots, against the whole map.
    assert lobe["why"] == "Prompt v2.4 100% here vs 85% overall · 90% failed"
    lead = next(r for r in lobe["top_attrs"] if r["key"] == "prompt_version")
    assert lead["share"] == 1.0 and lead["overall"] == 0.85


def test_parts_rank_by_how_much_more_they_fail():
    # Tool a: 40 dots, 60% bad against 20% (3×, the bigger score). Tool b:
    # 12 dots, all bad against 27% (3.7×). Tool c: 48 dots, none bad.
    points = [
        pt(f"a{i}", "A", outcome=BAD if i < 24 else OK, attrs={"tool_name": "a"})
        for i in range(40)
    ]
    points += [
        pt(f"b{i}", "A", outcome=BAD, attrs={"tool_name": "b"}) for i in range(12)
    ]
    points += [pt(f"c{i}", "A", attrs={"tool_name": "c"}) for i in range(48)]

    found = map_lobes.lobes_for(None, "want", {"A": points})

    assert [lobe["name"] for lobe in found["A"]] == ["Tool b part", "Tool a part"]
    assert all(p["lobe_id"] == "A:fail" for p in points if p["id"].startswith("b"))
    assert all(p["lobe_id"] == "A:fail2" for p in points if p["id"].startswith("a"))


def test_a_part_inside_a_better_part_is_dropped():
    # Tool refund: 30 dots, 27 bad. Its 12 email dots all fail, but every one
    # is inside the refund part, so drawing it would show no dots of its own.
    points = []
    for i in range(30):
        channel = "email" if i < 12 else "chat"
        points.append(
            pt(
                f"r{i}",
                "A",
                outcome=BAD if i < 27 else OK,
                attrs={"tool_name": "refund", "channel": channel},
            )
        )
    for i in range(70):
        points.append(
            pt(
                f"l{i}",
                "A",
                outcome=BAD if i < 7 else OK,
                attrs={"tool_name": "lookup", "channel": "chat"},
            )
        )

    found = map_lobes.lobes_for(None, "want", {"A": points})

    assert [lobe["name"] for lobe in found["A"]] == ["Tool refund part"]


def test_a_hand_over_is_not_a_failure_where_it_is_expected():
    # 30 dots that all escalate against 70 that escalate 20 times.
    points = [
        pt(f"h{i}", "H", outcome="escalated", attrs={"tool_name": "chat"})
        for i in range(30)
    ]
    points += [
        pt(
            f"o{i}",
            "H",
            outcome="escalated" if i < 20 else OK,
            attrs={"tool_name": "lookup"},
        )
        for i in range(70)
    ]

    assert map_lobes.lobes_for(None, "want", {"H": copy.deepcopy(points)})
    assert map_lobes.lobes_for(None, "want", {"H": points}, handoff={"H"}) == {}
