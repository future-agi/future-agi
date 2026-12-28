"""Everything the Topics API answers, before, during and after a nightly run.

A project with sessions in every pair of topics of its four groupings. The run
makes a topic with a subtopic in each grouping and sorts sessions into the
topics there were, through the writers the nightly run and the reader of new
sessions use. While it is under way every page, map, breakdown, link, count and
list built from nothing is the one from before it; once it is over they all
show what it did.
"""

from __future__ import annotations

import json
import uuid
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from ee.agenthub.topics import assign, design, grow
from tracer.models.topics import (
    Topic,
    TopicAssignment,
    TopicConfig,
    TopicReviewItem,
    TopicTaxonomyVersion,
)
from tracer.services.topics import explore, night, store
from tracer.services.why import topic_mix
from tracer.services.why.collectors import traffic
from tracer.tests import test_topics_map_1_read as maps
from tracer.tests._topics import live, topic
from tracer.tests.test_topics_org_admin_1_permissions import (
    _keep_service_state as _keep_service_state,
)
from tracer.tests.test_topics_org_admin_1_permissions import (
    everything_on as everything_on,
)
from tracer.tests.test_why_topic_mix import _all_topics

pytestmark = pytest.mark.django_db(transaction=True)

LENSES = ("want", "short", "feel", "did")
LISTED = LENSES[:3]
SESSIONS = 160
THIS_WEEK = 112
OUTCOMES = ("resolved", "unresolved", "resolved", "escalated", "resolved")
# In the name of everything the run makes, and nowhere else.
TONIGHT = "Nightfall"
# Differs between two reads of the same data.
CLOCKS = {"computed_at", "refreshed_at"}
# The number of a grouping's newest version, and when that was made: the run
# writes its own from its first step on. They name and count no topic.
NUMBERS = {"version", "current_at", "taxonomy_versions"}


def _began(i: int, now):
    """Never on the edge of a day or of a window."""
    days = i % 7 if i < THIS_WEEK else 7 + i % 7
    return now - timedelta(days=days, hours=2 + i % 19, minutes=17)


@pytest.fixture
def world(observe_project):
    """Sessions of two weeks: in each grouping three of eight are in the first
    topic (some in its subtopic), two in the second and three in none. A
    ``suggestion`` is open, an island of those in none on the map."""
    cache.clear()
    project = observe_project
    config = live(project, embed_model="hash-v1", unit="sessions")
    now = timezone.now().replace(minute=0, second=0, microsecond=0)
    old = now - timedelta(days=60)
    first, sub, second = {}, {}, {}
    for lens in LENSES:
        TopicTaxonomyVersion.objects.create(project=project, lens=lens, version=1)
        first[lens] = topic(project, f"First {lens}", lens, first_seen_at=old)
        sub[lens] = topic(
            project, f"Part {lens}", lens, parent=first[lens], first_seen_at=old
        )
        second[lens] = topic(project, f"Second {lens}", lens, first_seen_at=old)
        rows = [
            {"topic_id": str(first[lens].pk), "vector": [1.0, 0.0, 0.0]},
            {"topic_id": str(second[lens].pk), "vector": [0.0, 1.0, 0.0]},
        ]
        store.write_centroids(project, lens, 1, rows, "hash-v1")
        maps.layout(project, lens)
    unsorted: dict[str, list] = {lens: [] for lens in LENSES}
    for i in range(SESSIONS):
        outcome = OUTCOMES[i % 5]
        fact = store.upsert_fact(
            project,
            "sessions",
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"night-{i}")),
            user_id=f"u{i % 37}",
            started_at=_began(i, now),
            last_seen_at=_began(i, now),
            read_at=now - timedelta(hours=1),
            summary=f"Session {i}",
            lens_readings={
                lens: {"label": "", "answer": f"{lens} {i % 24}"} for lens in LENSES
            },
            outcome=outcome,
            sentiment=i % 3 - 1,
            feeling=("frustrated", "satisfied", "confused")[i % 3],
            failure_present=True,
            silent_failure=i % 4 == 0,
            signals={"reasked": int(i % 3 == 0), "corrected": int(i % 5 == 0)},
            metrics={"cost_usd": 0.01 * (1 + i % 7), "latency_ms": 100.0 + i},
            attrs={
                "prompt_version": "v2" if i % 2 else "v1",
                "model": "big" if i % 3 else "small",
            },
            embeddings={lens: [0.0, 0.0, 1.0] for lens in LENSES},
            embed_model="hash-v1",
        )
        for at, lens in enumerate(LENSES):
            spot = (i // (at + 1) + at) % 8
            home = first[lens] if spot < 3 else second[lens] if spot < 5 else None
            part = sub[lens] if spot == 0 else None
            store.assign(
                project,
                lens,
                fact,
                str(home.pk) if home else None,
                sub_topic_id=str(part.pk) if part else None,
                assigned_by="centroid",
                taxonomy_version=1,
            )
            if home is None:
                unsorted[lens].append(fact)
            maps.place(
                project, lens, fact, 3.0 * at + spot + 0.01 * (i % 9), 0.02 * (i % 13)
            )
    suggestion = TopicReviewItem.objects.create(
        project=project,
        lens="want",
        proposed_name="Ask by phone",
        sessions=9,
        centroid=[0.0, 0.0, 1.0],
        embed_model="hash-v1",
    )
    return {
        "project": project,
        "config": config,
        "now": now,
        "first": first,
        "sub": sub,
        "second": second,
        "unsorted": unsorted,
        "suggestion": suggestion,
    }


def _night_sorts(world) -> dict[str, dict]:
    """What the run writes: in every grouping a topic with a subtopic from a
    third of the sessions in none, another third in the topics there were, and
    two sessions read meanwhile that go to the new topic; and a possible new
    topic. The one that was open is nearest to the topic it made now. For each
    grouping the topic it ``made`` and how many sessions each topic has
    ``held`` after it."""
    project, config = world["project"], world["config"]
    got = {}
    for lens in LENSES:
        facts = [
            grow._Fact(
                fact.pk, {}, None, fact.embed_model, fact.started_at, fact.language
            )
            for fact in world["unsorted"][lens]
        ]
        third = len(facts) // 3
        fresh, known, rest = facts[:third], facts[third : 2 * third], facts[2 * third :]
        draft = design.Draft(f"{TONIGHT} {lens}", "Found tonight.")
        part = design.Draft(f"{TONIGHT} part of {lens}")
        old = {
            str(world["sub"][lens].pk): known[: third // 2],
            str(world["second"][lens].pk): known[third // 2 :],
        }
        found = [(draft, fresh, [(part, fresh[:5])])]
        was = {of: _held(world, lens, world[of][lens]) for of in ("first", "second")}
        grow._write(project, config, lens, found, old, timezone.now())
        made = Topic.no_workspace_objects.get(project=project, name=draft.name)
        by_id = {fact.pk: fact for fact in world["unsorted"][lens]}
        late = [by_id[one.id] for one in rest[:2]]
        for fact in late:
            with transaction.atomic():
                store.lock_project(project)
                chosen = {lens: {str(fact.unit_id): (str(made.pk), None)}}
                assign.assign_fact(project, fact, [{"id": lens}], chosen=chosen)
        got[lens] = {
            "made": made,
            "held": {
                made: len(fresh) + len(late),
                world["first"][lens]: was["first"] + third // 2,
                world["second"][lens]: was["second"] + len(known) - third // 2,
            },
        }
    TopicReviewItem.objects.create(
        project=project,
        lens="want",
        proposed_name=f"{TONIGHT} by phone",
        sessions=40,
        merge_suggestion=got["want"]["made"],
    )
    known_before = TopicReviewItem.objects.get(pk=world["suggestion"].pk)
    known_before.merge_suggestion = got["want"]["made"]
    known_before.save(update_fields=["merge_suggestion", "updated_at"])
    night.note_moved(project)
    return got


def _held(world, lens: str, in_topic) -> int:
    rows = store.assignments(world["project"], lens, topic_ids=[str(in_topic.pk)])
    count: int = rows.count()
    return count


def _routes(world) -> dict[str, tuple[str, str, dict]]:
    """Every read of the Topics API that names or counts topics."""
    project, now = world["project"], world["now"]
    pid = str(project.pk)
    window = {
        "start": (now - timedelta(days=7)).isoformat(),
        "end": now.isoformat(),
    }
    scope = {"project_id": pid, **window}
    posted = {**scope, "measure": "resolution_rate", "filters": []}
    live_scope = {**posted, "source": "live", "run_id": None}
    model = {"key": "model", "type": "system", "value_type": "string", "label": "Model"}
    routes: dict[str, tuple[str, str, dict]] = {
        "all projects": ("get", "/tracer/topics/org-overview/", window),
        "suggestions": ("get", "/tracer/topics/review/", {"project_id": pid}),
        "settings": ("get", "/tracer/topics/config/", {"project_id": pid}),
        "simulations": ("get", "/tracer/topics/simulations/", {"project_id": pid}),
        "small map of the suggestion": (
            "get",
            "/tracer/topics/map/mini/",
            {"project_id": pid, "review_id": str(world["suggestion"].pk)},
        ),
        "the topics of sessions": (
            "post",
            "/tracer/topics/assignments/lookup/",
            {
                "project_id": pid,
                "unit_ids": [
                    str(fact.unit_id)
                    for lens in LENSES
                    for fact in world["unsorted"][lens][:40]
                ],
                "lenses": None,
            },
        ),
    }
    for lens in LENSES:
        first = str(world["first"][lens].pk)
        by_lens = {**scope, "lens": lens}
        routes[f"map of {lens}"] = ("get", "/tracer/topics/map/", by_lens)
        routes[f"map of {lens}, one topic"] = (
            "get",
            "/tracer/topics/map/",
            {**by_lens, "topic_id": first},
        )
        about = {"a topic": first, "Other": "other"}
        if lens == "short":
            # Its map draws no Other.
            del about["Other"]
        if lens == "want":
            about["the suggestion"] = f"sug:{world['suggestion'].pk}"
        for group, cluster in about.items():
            routes[f"map of {lens}, about {group}"] = (
                "post",
                "/tracer/topics/map/explain/",
                {
                    "project_id": pid,
                    "lens": lens,
                    "layout_version": "v1",
                    "target": {"cluster_id": cluster},
                    "window": "this",
                },
            )
        for of in ("first", "sub") if lens == "want" else ("first",):
            path = f"/tracer/topics/{world[of][lens].pk}/"
            routes[f"page of {of} {lens}"] = ("get", path, scope)
            for tab in ("sessions", "errors", "units"):
                routes[f"{tab} of {of} {lens}"] = ("get", f"{path}{tab}/", scope)
    for lens in LISTED:
        by_lens = {**scope, "lens": lens}
        routes |= {
            f"list of {lens}": (
                "get",
                "/tracer/topics/overview/",
                {**by_lens, "with_why": True, "daily_measure": True},
            ),
            f"API list of {lens}": (
                "get",
                f"/tracer/v1/projects/{pid}/topics/",
                {**window, "lens": lens},
            ),
            f"cards of {lens}": ("get", "/tracer/topics/changes/", by_lens),
            f"history of {lens}": (
                "get",
                "/tracer/topics/edits/",
                {"project_id": pid, "lens": lens},
            ),
            f"rate of {lens}": ("get", "/tracer/topics/rate/", by_lens),
            f"split of {lens}": (
                "post",
                "/tracer/topics/split/",
                {**live_scope, "lens": lens, "topic_ids": None, "property": model},
            ),
            f"splits suggested of {lens}": (
                "post",
                "/tracer/topics/split/suggest/",
                {**live_scope, "lens": lens, "topic_id": None},
            ),
            f"grid of {lens}": (
                "post",
                "/tracer/topics/grid/",
                {
                    **posted,
                    "lens": lens,
                    "topic_id": str(world["first"][lens].pk),
                    "x": {"key": "model", "type": "system"},
                    "y": {"key": "prompt_version", "type": "attribute"},
                },
            ),
        }
        for view in explore.VIEWS:
            routes[f"explore {view} of {lens}"] = (
                "get",
                f"/tracer/topics/explore/{view}/",
                {**by_lens, "grid": True},
            )
        for other in LISTED:
            if other == lens:
                continue
            routes[f"cross of {lens} and {other}"] = (
                "post",
                "/tracer/topics/cross/",
                {**scope, "rows_lens": lens, "cols_lens": other, "filters": []},
            )
            routes[f"cell of {lens} and {other}"] = (
                "post",
                "/tracer/topics/cross/cell/",
                {
                    **scope,
                    "row_topic_id": str(world["first"][lens].pk),
                    "col_topic_id": str(world["first"][other].pk),
                    "filters": [],
                },
            )
    return routes


def _plain(value):
    """An answer without the times it was worked out at and the ``NUMBERS``, a
    map's dots in one order, and sums without their last digits."""
    if isinstance(value, dict):
        left_out = CLOCKS | NUMBERS
        plain = {k: _plain(v) for k, v in value.items() if k not in left_out}
        if isinstance(plain.get("points"), list):
            plain["points"].sort(key=lambda point: str(point.get("id")))
        return plain
    if isinstance(value, list | tuple):
        return [_plain(one) for one in value]
    return round(value, 9) if isinstance(value, float) else value


def _anew(project, read):
    """What ``read`` answers with no copy of anything kept: but for what says
    that a run is under way, which is all that is left of the cache."""
    names = (night._mark_key, night._sign_key, night._moved_key)
    said = cache.get_many([name(project) for name in names])
    cache.clear()
    cache.set_many(said, 3600)
    return read()


@pytest.fixture
def pages(world, auth_client):
    """Everything there is to read, as it is now: {what: the answer}."""
    project, now = world["project"], world["now"]

    def asked(method, path, given):
        found = getattr(auth_client, method)(
            path, given, **({"format": "json"} if method == "post" else {})
        )
        return [found.status_code, _plain(json.loads(found.content))]

    def mix():
        week, all_topics = timedelta(days=7), _all_topics(project)
        sides = (now - 2 * week, now - week), (now - week, now)
        return [200, _plain(topic_mix.split(project, all_topics, *sides))]

    def days():
        rows = traffic._day_counts(project, now - timedelta(days=7), now)
        return [200, sorted([str(day), str(topic_id), n] for day, topic_id, n in rows)]

    def every():
        found = {
            what: _anew(project, lambda route=route: asked(*route))
            for what, route in _routes(world).items()
        }
        found["the topics a change is split by"] = _anew(project, mix)
        found["the topics of a day"] = _anew(project, days)
        return found

    return every


def test_every_page_stays_as_it_was_through_the_run_and_follows_at_its_end(
    world, pages
):
    project = world["project"]
    before = pages()
    assert {what: found for what, found in before.items() if found[0] != 200} == {}
    # The open suggestion is on the map, and would merge into no topic yet.
    island = f"sug:{world['suggestion'].pk}"
    assert _drawn(before, "want")[island]["emerging"]["merge_into"] is None

    night.begin(project)
    got = _night_sorts(world)
    during = pages()
    assert night.mark_of(project) is not None

    # Nothing it made is named, linked or counted, by any of them.
    hidden = Topic.no_workspace_objects.filter(
        project=project, origin_ref__has_key="night"
    )
    marks = [TONIGHT, *(str(pk) for pk in hidden.values_list("pk", flat=True))]
    assert len(marks) == 1 + len(LENSES) * 4
    told = {
        what: [mark for mark in marks if mark in json.dumps(found, default=str)]
        for what, found in during.items()
    }
    assert {what: found for what, found in told.items() if found} == {}
    assert _different(before, during) == {}

    assert night.settle(project)
    night.end(project)
    after = pages()
    for lens in LENSES:
        made = got[lens]["made"]
        assert _drawn(after, lens)[str(made.pk)]["name"] == made.name
        for home, sessions in got[lens]["held"].items():
            assert _held(world, lens, home) == sessions, home.name
    for lens in LISTED:
        name = got[lens]["made"].name
        listed = after[f"list of {lens}"][1]["result"]["topics"]
        sizes = {row["name"]: row["sessions"] for row in listed}
        assert sizes.keys() == {f"First {lens}", f"Second {lens}", name}
        assert sizes[name] > 0
    # The pages that name the topics of another grouping too.
    name = got["want"]["made"].name
    assert name in json.dumps(after["page of first short"])
    assert name in json.dumps(after["map of short"])
    # Both suggestions would merge into the topic it made, wherever they are.
    into = {"topic_id": str(got["want"]["made"].pk), "name": name}
    listed = after["suggestions"][1]["result"]["items"]
    assert {item["name"]: item["merge_suggestion"] for item in listed} == {
        f"{TONIGHT} by phone": into,
        "Ask by phone": into,
    }
    assert _drawn(after, "want")[island]["emerging"]["merge_into"] == into
    assert after["settings"][1]["result"]["review_count"] == 2
    # Nothing is left of the run.
    assert not Topic.no_workspace_objects.filter(origin_ref__has_key="night").exists()
    rows = TopicAssignment.no_workspace_objects.filter(project=project, topic=None)
    assert not rows.filter(sub_topic__isnull=False).exists()


def _drawn(found: dict, lens: str) -> dict[str, dict]:
    """{id: group} of the grouping's map."""
    groups = found[f"map of {lens}"][1]["result"]["clusters"]
    return {group["id"]: group for group in groups}


def _different(before: dict, after: dict) -> dict:
    """{what: the first few places where its answer is another now}."""
    found = {}
    for what, was in before.items():
        places = list(_places(was, after[what]))
        if places:
            found[what] = places[:4]
    return found


def _places(was, now, at=""):
    if isinstance(was, dict) and isinstance(now, dict):
        for key in sorted({*was, *now}, key=str):
            if was.get(key) != now.get(key):
                yield from _places(was.get(key), now.get(key), f"{at}.{key}")
    elif isinstance(was, list) and isinstance(now, list) and len(was) == len(now):
        for index, (one, other) in enumerate(zip(was, now, strict=True)):
            if one != other:
                yield from _places(one, other, f"{at}[{index}]")
    elif was != now:
        yield f"{at}: {str(was)[:80]} -> {str(now)[:80]}"


def test_a_session_read_in_the_run_is_in_no_topic_of_it_until_its_end(world):
    """One that arrives while the run is under way is sorted into the topics it
    made so far, as every later one will be: nobody is shown them yet."""
    project, lens = world["project"], "want"
    config = TopicConfig.objects.get(project=project)
    night.begin(project)
    made = _night_sorts({**world, "config": config})[lens]["made"]
    rows = TopicAssignment.no_workspace_objects.filter(project=project)
    assert not rows.filter(topic=made).exists()
    assert not rows.filter(topic__origin_ref__has_key="night").exists()
