"""The demo seed's conversation map: groups that stay apart in the top-down
view, Other as a loose cloud with the Review queue's suggestions carved out
of it, a few hollow dots, a failing part and the behaviour regions, read back
through the map's own read."""

import random
from collections import Counter
from datetime import UTC, datetime, timedelta
from io import StringIO

import pytest
from django.core.cache import cache
from django.core.management import call_command

from tracer.management.commands import seed_insights_demo as seed
from tracer.models.project import Project
from tracer.models.topics import TopicConfig, TopicMapPoint, TopicReviewItem

np = pytest.importorskip("numpy")
map_layout = pytest.importorskip("ee.agenthub.topics.map_layout")

# The size the story holds at: the catch-all topic keeps units of its own
# (below it, the story topics' floors take them all), and over a quarter of
# them get map vectors, so every suggestion has dots.
SCALE = 0.05
MAPPED = 5000
SUGGESTED = {
    "Loyalty points balance",
    "Order arrived damaged",
    "Price match request",
}
# What the AI did: each support group's region in the design (SPEC §4.1).
SPEC_REGIONS = {
    "said-done-pending": "failed_quietly",
    "retry-done": "failed_quietly",
    "discount-loop": "loops",
    "cant-no-next": "dead_ends",
    "repeat-reply": "loops",
    "kept-answering": "hand_over",
    "asked-again": "loops",
    "old-policy": "dead_ends",
    "handoff-1": "hand_over",
    "lookup-answer": "worked",
    "kb-answer": "worked",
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


def _support_want(count: int):
    """``count`` support units as the seed reads them in "What users want":
    by this week's volumes, each suggestion carved out of the catch-all
    topic. ``(groups, vectors, starts)``, a start being where the layout
    starts the unit."""
    writer = _writer()
    volumes = seed.daily_volumes(seed.SUPPORT, 1.0)
    week = {key: sum(days[seed.WEEK :]) for key, days in volumes.items()}
    absorb = next(topic for topic in seed.SUPPORT.want if topic.absorb)
    choices = [(topic.key, topic, None) for topic in seed.SUPPORT.want]
    weights = [week[topic.key] for topic in seed.SUPPORT.want]
    for suggestion in seed.SUGGESTIONS["support"]:
        n = sum(suggestion.daily[seed.WEEK :])
        weights[-1] -= n
        choices.append((f"sug:{suggestion.key}", absorb, suggestion))
        weights.append(n)
    rng = random.Random("map-layout-test")
    groups, vectors = [], []
    for i in range(count):
        key, topic, suggestion = rng.choices(choices, weights=weights)[0]
        sub = None
        if topic.subtopics and suggestion is None:
            subs = range(len(topic.subtopics))
            sub = rng.choices(subs, weights=seed.SUB_WEIGHTS[: len(subs)])[0]
        failure = key == "refund-status" and rng.random() < 0.2
        read = writer._embeddings(
            i, topic, sub, None, "neutral", "kb-answer", failure, suggestion
        )
        vectors.append(read["want"])
        groups.append("other" if topic.absorb and suggestion is None else key)
    sizes = Counter(groups)
    largest = max(sizes.values())
    starts = []
    for i, group in enumerate(groups):
        spread = seed.map_spread(sizes[group], largest)
        starts.append(seed.map_prior("support", "want", group, i, spread))
    return groups, np.asarray(vectors), np.asarray(starts)


def _apart(coords, groups, k: int = 10) -> float:
    """The share of each dot's ``k`` nearest dots, seen from above, in its
    own group; Other is left out, being loose on purpose."""
    keep = [i for i, group in enumerate(groups) if group != "other"]
    xy = np.asarray(coords)[keep, :2]
    labels = np.asarray([groups[i] for i in keep])
    gaps = ((xy[:, None, :] - xy[None, :, :]) ** 2).sum(-1)
    np.fill_diagonal(gaps, np.inf)
    nearest = np.argpartition(gaps, k, axis=1)[:, :k]
    return float((labels[nearest] == labels[:, None]).mean())


def _own_centre(coords, groups) -> float:
    """The share of dots, seen from above, nearer their own group's centre
    than any other group's: a group drawn as one blob, not scattered
    islands under other groups' halos. Other is left out."""
    names = sorted({group for group in groups if group != "other"})
    xy = np.asarray(coords)[:, :2]
    centres = np.asarray(
        [xy[[i for i, g in enumerate(groups) if g == name]].mean(0) for name in names]
    )
    keep = [i for i, group in enumerate(groups) if group != "other"]
    own = np.asarray([names.index(groups[i]) for i in keep])
    gaps = ((xy[keep][:, None, :] - centres[None, :, :]) ** 2).sum(-1)
    return float((gaps.argmin(1) == own).mean())


def _in_place(coords, groups) -> float:
    """The share of groups whose centre, seen from above, sits nearer its
    own place in the design than any other group's place (the layout is
    turned and scaled onto the start, so its places carry over)."""
    names = sorted({group for group in groups if group != "other"})
    places = np.asarray([seed.map_place("support", "want", n)[:2] for n in names])
    xy = np.asarray(coords)[:, :2]
    hits = 0
    for n, name in enumerate(names):
        centre = xy[[i for i, group in enumerate(groups) if group == name]].mean(0)
        hits += int(((places - centre) ** 2).sum(1).argmin() == n)
    return hits / len(names)


def _planar(weight):
    """A direction per group that carries the group's place in the design
    (``weight`` times it, over the first three axes) plus its own random
    part."""
    original = seed.ProjectSeed._direction

    def direction(self, *key):
        raw = original(self, *key)
        if key[0] not in ("want", "suggestion"):
            return raw
        group = key[1] if key[0] == "want" else f"sug:{key[1]}"
        x, y, z = seed.map_place("support", "want", group)
        head = [weight * x / 10, weight * y / 10, weight * z / 10]
        out = head + list(raw[3:])
        norm = sum(v * v for v in out) ** 0.5
        return [v / norm for v in out]

    return direction


def test_groups_start_where_the_design_puts_them_and_stay_apart(monkeypatch):
    notes = []
    for name, weight in (("random", None), ("planar2", 2.0), ("planar4", 4.0)):
        if weight is not None:
            monkeypatch.setattr(seed.ProjectSeed, "_direction", _planar(weight))
        groups, vectors, starts = _support_want(1500)
        runs = [("fresh", map_layout.layout(vectors))]
        if weight is None:
            runs.append(("start", map_layout.layout(vectors, starts)))
        for how, laid in runs:
            notes.append(
                f"{name}/{how}: apart {_apart(laid, groups):.3f} "
                f"own {_own_centre(laid, groups):.3f} "
                f"placed {_in_place(laid, groups):.2f}"
            )
    pytest.fail(" | ".join(notes))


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
    call_command(
        "seed_insights_demo",
        org_id=str(organization.id),
        workspace_id=str(workspace.id),
        stdout=StringIO(),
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
    # No starting position outlives the layout.
    priors = TopicMapPoint._base_manager.filter(
        project=project, layout_version=seed.PRIOR_VERSION
    )
    assert not priors.exists()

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
    assert all(c["dots"] and c["since"] for c in islands), note
    assert other["kind"] == "other" and other["dots"] > 0, note
    named = [c["name"] for c in want["clusters"] if c["kind"] == "topic"]
    assert "Other" not in named
    placed = sum(p["placed"] for p in want["points"]) / len(want["points"])
    assert placed <= 0.03, f"hollow share {placed:.3f}"
    refunds = next(c for c in want["clusters"] if c["name"] == "Refund status")
    highlights = [h["kind"] for h in want["meta"]["highlights"]]
    assert refunds["lobes"], f"refund lobes none; highlights {highlights}"
    assert highlights, "no highlights"
    # Seen from above, the dots sit with their own group.
    groups = [p["cluster_id"] for p in want["points"]]
    coords = [(p["x"], p["y"]) for p in want["points"]]
    apart = _apart(coords, groups)
    assert apart >= 0.85, f"want apart {apart:.2f}"

    did = read("did")
    keys = {name: key for key, name, *_ in seed.DID_SPECS["support"].behaviours}
    regions = {}
    for cluster in did["clusters"]:
        if cluster["name"] in keys:
            regions[keys[cluster["name"]]] = cluster["region"]
    wrong = {
        key[:6]: (regions.get(key) or "-")[:4]
        for key, region in SPEC_REGIONS.items()
        if regions.get(key) != region
    }
    assert not wrong, f"regions off: {wrong}"
