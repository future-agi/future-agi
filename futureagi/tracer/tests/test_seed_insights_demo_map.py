"""The demo seed's conversation map: groups that stay apart in the top-down
view, Other as a loose cloud with the Review queue's suggestions carved out
of it, a few hollow dots, a failing part and the behaviour regions, read back
through the map's own read."""

import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command

from tracer.management.commands import seed_insights_demo as seed
from tracer.models.project import Project
from tracer.models.topics import (
    TopicConfig,
    TopicMapLayout,
    TopicMapPoint,
    TopicReviewItem,
)

# The size the story holds at: the catch-all topic keeps units of its own
# (below it, the story topics' floors take them all), and a good share of
# them get map vectors, so every suggestion has dots.
SCALE = 0.05
MAPPED = 4000
SUGGESTED = {
    "Loyalty points balance",
    "Order arrived damaged",
    "Price match request",
}


@pytest.fixture(autouse=True)
def _fresh_cache():
    cache.clear()
    yield
    cache.clear()


def _writer():
    line = seed.Timeline(datetime(2026, 12, 1, 12, 0, tzinfo=UTC))
    return seed.ProjectSeed(
        seed.SUPPORT, None, line, scale=1.0, batch=seed.DEFAULT_BATCH, user=None
    )


def _nearest_own(coords, groups, k: int = 10, most: int = 900) -> float:
    """The share of each dot's ``k`` nearest dots, seen from above, in its
    own group, over an even sample of at most ``most`` dots; Other is left
    out, being loose on purpose."""
    keep = [i for i, group in enumerate(groups) if group != "other"]
    keep = keep[:: max(1, len(keep) // most)]
    near = 0
    for i in keep:
        x, y = coords[i]
        gaps = sorted(
            ((coords[j][0] - x) ** 2 + (coords[j][1] - y) ** 2, groups[j])
            for j in keep
            if j != i
        )[:k]
        near += sum(group == groups[i] for _, group in gaps)
    return near / (len(keep) * k)


def _row(index, groups, **extra):
    return {
        "index": index,
        "groups": groups,
        "sub": None,
        "subs": 0,
        "lobes": set(),
        **extra,
    }


def test_every_group_sits_apart_at_its_place_in_the_design():
    volumes = seed.daily_volumes(seed.SUPPORT, 1.0)
    week = {key: sum(days[seed.WEEK :]) for key, days in volumes.items()}
    for suggestion in seed.SUGGESTIONS["support"]:
        size = sum(suggestion.daily[seed.WEEK :])
        week[f"sug:{suggestion.key}"] = size
        week["other"] -= size
    largest = max(week.values())
    total = sum(week.values())
    subs = {t.key: len(t.subtopics) for t in seed.SUPPORT.want}
    groups, coords = [], []
    for group, size in week.items():
        dots = max(10, round(2000 * size / total))
        for n in range(dots):
            sub = n % subs[group] if subs.get(group) else None
            row = _row(
                len(groups),
                {"want": group},
                sub=sub,
                subs=subs.get(group, 0),
            )
            spread = seed.map_spread(size, largest)
            x, y, z = seed.map_point("support", "want", row, spread)
            assert abs(x) <= 10 and abs(y) <= 10 and abs(z) <= 3
            groups.append(group)
            coords.append((x, y))
    assert _nearest_own(coords, groups) >= 0.97
    # Each group's centre is nearest its own place in the design.
    names = sorted(set(groups) - {"other"})
    places = {name: seed.map_place("support", "want", name) for name in names}
    for name in names:
        mine = [coords[i] for i, g in enumerate(groups) if g == name]
        cx = sum(x for x, _ in mine) / len(mine)
        cy = sum(y for _, y in mine) / len(mine)
        nearest = min(
            names,
            key=lambda other: (
                (places[other][0] - cx) ** 2 + (places[other][1] - cy) ** 2
            ),
        )
        assert nearest == name


def test_the_release_part_sits_tight_beside_its_topic():
    groups = {"want": "refund-status"}

    def point(row):
        return seed.map_point("support", "want", row, 0.5)

    plain = [point(_row(i, groups)) for i in range(60)]
    part = [point(_row(i, groups, lobes={"want"})) for i in range(60)]

    def centre(points):
        return (
            sum(p[0] for p in points) / len(points),
            sum(p[1] for p in points) / len(points),
        )

    def reach(points):
        cx, cy = centre(points)
        return sum(((p[0] - cx) ** 2 + (p[1] - cy) ** 2) ** 0.5 for p in points)

    assert centre(part)[0] > centre(plain)[0] + 0.3
    assert reach(part) < reach(plain) / 2
    # A feeling leans towards what its units asked for.
    feel = {"want": "refund-status", "feel": "frustrated"}
    lean = seed.map_point("support", "feel", _row(1, feel), 0.0)
    away = seed.map_point(
        "support", "feel", _row(1, {**feel, "want": "track-order"}), 0.0
    )
    assert lean[0] > away[0]


def test_the_story_part_is_the_units_that_fell_short_the_story_way():
    assert seed.story_lobe("support", "refund-status", "tool-failed")
    assert not seed.story_lobe("support", "refund-status", "")
    assert not seed.story_lobe("support", "refund-status", "timeout")
    assert not seed.story_lobe("support", "track-order", "tool-failed")
    assert seed.story_lobe("coding", "upgrade-dep", "fake-api")
    assert seed.story_lobe("voice", "reschedule", "misheard")


def test_the_story_units_carry_the_story_value():
    attrs = {"repo_language": "Python", "model": "x"}
    tagged = [
        seed.story_attrs("coding", i, "fake-api", attrs)["repo_language"]
        for i in range(400)
    ]
    # Most made-up-API runs are Go; the rest keep what they drew.
    assert 0.7 < tagged.count("Go") / len(tagged) < 0.9
    assert set(tagged) == {"Go", "Python"}
    assert seed.story_attrs("coding", 3, "lint-loop", attrs) == attrs
    calls = [
        seed.story_attrs("voice", i, "misheard", {"language": "English"})
        for i in range(200)
    ]
    assert sum(c["language"] == "Spanish" for c in calls) >= 180
    assert seed.story_attrs("support", 1, "tool-failed", attrs) == attrs
    # The same unit always gets the same value, and the input is untouched.
    first = seed.story_attrs("coding", 5, "fake-api", attrs)
    assert seed.story_attrs("coding", 5, "fake-api", attrs) == first
    assert attrs == {"repo_language": "Python", "model": "x"}


def test_every_behaviour_has_its_region_and_short_label():
    regions = {"failed_quietly", "loops", "dead_ends", "hand_over", "worked"}
    # The design's tables (SPEC-v9-map §4.1): a voice agent never says it
    # did what it didn't, so voice has no quiet failures.
    expected = {
        "support": regions,
        "coding": regions,
        "voice": regions - {"failed_quietly"},
    }
    for key, spec in seed.DID_SPECS.items():
        shapes = seed.DID_SHAPES[key]
        assert {b[0] for b in spec.behaviours} == set(shapes), key
        assert {region for region, _ in shapes.values()} == expected[key], key
        assert all(len(label) <= 30 for _, label in shapes.values()), key
    assert seed.did_ref("loops", "Asked again") == {
        "region": "loops",
        "short_name": "Asked again",
    }
    assert seed.did_ref("", "") == {}


def test_each_feeling_has_lobes_for_its_biggest_requests():
    rows = []
    wants = ["refund"] * 6 + ["track"] * 5 + ["login"] * 4 + ["promo"] * 2
    for i, want in enumerate(wants + ["other"] * 9 + ["sug:x"] * 9):
        rows.append(_row(i, {"want": want, "feel": "frustrated"}))
    rows.append(_row(99, {"want": "promo", "feel": "satisfied"}))

    lobes = seed.feel_lobes(rows)

    assert lobes == {
        ("frustrated", "refund"),
        ("frustrated", "track"),
        ("frustrated", "login"),
        ("satisfied", "promo"),
    }
    # A lobe's units sit out towards what they asked for, tighter.
    groups = {"want": "refund-status", "feel": "frustrated"}
    plain = [seed.map_point("support", "feel", _row(i, groups), 0.6) for i in range(60)]
    lobe = [
        seed.map_point("support", "feel", _row(i, groups), 0.6, lobe=True)
        for i in range(60)
    ]
    home = seed.map_place("support", "feel", "frustrated")
    want = seed.map_place("support", "want", "refund-status")
    towards = (want[0] - home[0], want[1] - home[1])

    def centre(points):
        return (
            sum(p[0] for p in points) / len(points),
            sum(p[1] for p in points) / len(points),
        )

    moved = (centre(lobe)[0] - centre(plain)[0], centre(lobe)[1] - centre(plain)[1])
    assert moved[0] * towards[0] + moved[1] * towards[1] > 0
    assert math.hypot(*moved) > 0.6


def test_suggestions_take_units_of_the_catch_all_topic_without_moving_counts():
    writer = _writer()
    absorb = next(topic for topic in seed.SUPPORT.want if topic.absorb)
    volumes = seed.daily_volumes(seed.SUPPORT, 1.0)
    taken = Counter()
    for k in range(seed.DAYS):
        for _ in range(volumes[absorb.key][k]):
            suggestion = writer._suggestion(k)
            if suggestion is not None and k >= seed.WEEK:
                taken[suggestion.key] += 1
    expected = {"price-match": 1180, "damaged-item": 860, "loyalty-points": 410}
    assert dict(taken) == expected
    # The catch-all topic still holds what the others leave of the week.
    assert sum(volumes[absorb.key][seed.WEEK :]) > sum(taken.values())

    price = seed.SUGGESTIONS["support"][0]
    centre = writer._suggestion_centre(price)
    read = writer._embeddings(7, absorb, None, None, "neutral", "", False, price)
    loose = writer._embeddings(8, absorb, None, None, "neutral", "", False)
    # A suggestion's units sit near its centre, well inside the map's carve
    # (cosine 0.55); the rest of the catch-all topic does not.
    assert sum(a * b for a, b in zip(read["want"], centre, strict=True)) > 0.8
    assert sum(a * b for a, b in zip(loose["want"], centre, strict=True)) < 0.55


def _project(organization, workspace, key="support") -> Project:
    return Project._base_manager.get(
        pk=seed.project_id(organization.id, workspace.id, key)
    )


@pytest.mark.django_db
def test_the_map_reads_the_seeded_story(organization, workspace):
    from tracer.services.topics import map_read

    yesterday = datetime.now(UTC) - timedelta(days=1)
    end = yesterday.replace(hour=15, minute=30, second=0, microsecond=0)
    out = StringIO()
    call_command(
        "seed_insights_demo",
        org_id=str(organization.id),
        workspace_id=str(workspace.id),
        stdout=out,
        scale=SCALE,
        end=end,
        span_units=0,
        map_units=MAPPED,
    )
    project = _project(organization, workspace)
    config = TopicConfig._base_manager.get(project=project)
    assert config.embed_model == seed.EMBED_MODEL
    items = TopicReviewItem._base_manager.filter(project=project, state="open")
    assert set(items.values_list("proposed_name", flat=True)) == SUGGESTED
    price = items.get(proposed_name="Price match request")
    assert price.merge_suggestion.name == "Promo code not working"
    assert len(price.daily) == seed.DAYS and price.sessions == sum(price.daily[7:])
    assert all(quote["session_id"] for quote in price.quotes)
    # One layout per grouping, dated just before its hollow dots.
    for lens in seed.MAP_LENSES:
        layout = TopicMapLayout._base_manager.get(project=project, lens=lens)
        assert layout.scheme == seed.MAP_SCHEME
        hollow = TopicMapPoint._base_manager.filter(
            project=project, lens=lens, placed=True
        )
        assert not hollow.filter(fact__read_at__lt=layout.computed_at).exists()
    assert "Map of support-agent: want" in out.getvalue()

    def read(lens):
        return map_read.map_model(
            project,
            lens,
            window=(end - timedelta(days=7), end),
            unit_ids=None,
            topic_id=None,
            max_points=6000,
            compare=False,
        )

    want = read("want")
    clusters = {c["id"]: c for c in want["clusters"]}
    islands = [c for c in want["clusters"] if c["kind"] == "emerging"]
    other = clusters["other"]
    note = f"kinds {dict(Counter(c['kind'] for c in want['clusters']))}"
    assert {c["name"] for c in islands} == SUGGESTED, note
    assert all(c["since"] for c in islands), note
    assert sum(c["dots"] for c in islands) > 0, note
    assert other["kind"] == "other" and other["dots"] > 0, note
    named = [c["name"] for c in want["clusters"] if c["kind"] == "topic"]
    assert "Other" not in named
    placed = sum(p["placed"] for p in want["points"]) / len(want["points"])
    assert placed <= 0.03, f"hollow share {placed:.3f}"
    groups = [p["cluster_id"] for p in want["points"]]
    coords = [(p["x"], p["y"]) for p in want["points"]]
    apart = _nearest_own(coords, groups)
    assert apart >= 0.9, f"want apart {apart:.2f}"
    refunds = next(c for c in want["clusters"] if c["name"] == "Refund status")
    highlights = [h["kind"] for h in want["meta"]["highlights"]]
    assert highlights, "no highlights"
    assert refunds["lobes"], f"refund lobes none; highlights {highlights}"
    # The failing part is the units that said done while the tool said
    # pending (named after that shortfall), with dots of its own, and its
    # fact is the release they all carry.
    lobe = refunds["lobes"][0]
    assert lobe["rule"]["source"] == "link", lobe["name"]
    lobed = [p for p in want["points"] if p["lobe_id"] == lobe["id"]]
    assert len(lobed) >= 10
    assert lobe["why"].startswith("Prompt v2.4 "), lobe["why"]
    assert "prompt_version" in want["meta"]["story_keys"]

    did = read("did")
    regions = {c["region"] for c in did["clusters"] if c["region"]}
    expected = {"worked", "failed_quietly", "loops", "dead_ends", "hand_over"}
    assert regions == expected, f"regions {sorted(regions)}"
    shorts = {c["short_name"] for c in did["clusters"]}
    assert "Said done, was pending" in shorts

    feel = read("feel")
    lobed = [c for c in feel["clusters"] if c["kind"] == "feeling" and c["parts"]]
    assert lobed, "no feeling has parts"
