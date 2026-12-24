"""The public lists on a Hub with many entries: a page reads itself, not the whole Hub, and the pages
together are the list: every entry once, in the order the page names."""

import copy
import random
import uuid
from datetime import timedelta

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from omega_hub.models import DownloadDaily, Entry, Publisher, Submission, Version
from omega_hub.services import cache_keys
from omega_hub.tests.flows import publish

pytestmark = pytest.mark.django_db
ENTRIES = "/omega-hub/v1/entries"
PUBLISHERS = "/omega-hub/v1/publishers"


def _copies(entry, names, *, publisher=None, remix_of=None):
    """More entries like this one, with the rows an approved upload leaves behind."""
    version = entry.latest_version
    entries, versions, submissions = [], [], []
    for name in names:
        one, its, sent = (
            copy.copy(row) for row in (entry, version, version.submission)
        )
        for row in (one, its, sent):
            row._state = copy.copy(row._state)
            row.pk = uuid.uuid4()
        one.name, one.publisher, one.latest_version = (
            name,
            publisher or entry.publisher,
            None,
        )
        its.entry, its.submission, its.remix_of = one, sent, remix_of
        entries.append(one)
        versions.append(its)
        submissions.append(sent)
    Submission.objects.bulk_create(submissions)
    Entry.objects.bulk_create(entries)
    Version.objects.bulk_create(versions)
    for one, its in zip(entries, versions, strict=True):
        one.latest_version = its
    Entry.objects.bulk_update(entries, ["latest_version"])
    return entries


@pytest.fixture
def hub(world):
    """25 entries of two publishers whose likes, installs and dates have ties and gaps."""
    first = publish(world, "first-agent")
    entries = [first, *_copies(first, [f"agent-{n:02}" for n in range(16)])]
    plugin = publish(world, "notes-plugin", token=world.token_c, publisher="c-test")
    entries += [plugin, *_copies(plugin, [f"notes-{n:02}" for n in range(7)])]
    now = timezone.now()
    for n, entry in enumerate(entries):
        entry.like_count = n % 3
        entry.ranked = n % 8 != 7
        entry.first_published_at = None if n % 9 == 4 else now - timedelta(days=n % 5)
        Version.objects.filter(pk=entry.latest_version_id).update(
            approved_at=now - timedelta(hours=n * 7 % 10)
        )
        if n % 4 == 1:
            DownloadDaily.objects.create(
                version=entry.latest_version,
                day=now.date(),
                source="cli",
                count=n % 3 + 1,
            )
    random.Random(7).shuffle(entries)
    Entry.objects.bulk_update(entries, ["like_count", "ranked", "first_published_at"])
    cache_keys.invalidate_listing()
    return world


def _pages(client, url, params, size):
    """The refs of every page, and the number of entries that each page names."""
    refs, page = [], 1
    while True:
        body = client.get(url, {**params, "page": page, "page_size": size}).json()
        refs += [row.get("ref") or row["handle"] for row in body["results"]]
        if body["next"] is None:
            assert body["count"] == len(refs)
            return refs
        assert len(body["results"]) == size
        page += 1


def _published(entry):
    return -(entry.first_published_at.timestamp() if entry.first_published_at else 0)


def _newest(entry):
    return -entry.latest_version.approved_at.timestamp(), _published(entry)


def _installs(entry):
    return sum(row.count for row in DownloadDaily.objects.filter(version__entry=entry))


ORDERS = {
    "new": _published,
    "likes": lambda e: (-e.like_count, _newest(e)),
    "installs": lambda e: (-_installs(e), _newest(e)),
    "trending": lambda e: (-_installs(e), _newest(e)),
}


@pytest.mark.parametrize("sort", ORDERS)
def test_the_pages_together_are_the_whole_list_in_order(hub, sort):
    refs = _pages(hub.c, ENTRIES, {"sort": sort}, 4)
    ranked = {
        entry.ref: entry
        for entry in Entry.objects.select_related("publisher", "latest_version").filter(
            ranked=True
        )
    }
    assert sorted(refs) == sorted(ranked)
    keys = [ORDERS[sort](ranked[ref]) for ref in refs]
    assert keys == sorted(keys)
    assert refs == _pages(hub.c, ENTRIES, {"sort": sort}, 60)


def test_the_pages_of_a_search_put_unranked_entries_last(hub):
    refs = _pages(hub.c, ENTRIES, {"q": "agent"}, 4)
    found = {
        entry.ref: entry.ranked
        for entry in Entry.objects.select_related("publisher").filter(
            name__icontains="agent"
        )
    }
    assert set(found) <= set(refs) and len(refs) == len(set(refs))
    unranked = [not Entry.objects.get(name=ref.split("/")[1]).ranked for ref in refs]
    assert unranked == sorted(unranked) and any(unranked)
    assert refs == _pages(hub.c, ENTRIES, {"q": "agent"}, 60)


@pytest.mark.parametrize("page", ["99", str(10**30)])
def test_a_page_after_the_last_one_is_empty(hub, page):
    for url in (ENTRIES, f"{ENTRIES}?q=agent", PUBLISHERS):
        body = hub.c.get(url, {"page": page}).json()
        assert body["results"] == [] and body["next"] is None and body["count"] > 0


def test_a_page_costs_as_many_queries_on_a_large_hub(hub):
    first = Entry.objects.get(name="first-agent")
    urls = [
        ENTRIES,
        *(f"{ENTRIES}?sort={sort}" for sort in ORDERS),
        f"{ENTRIES}?q=weather",
        f"{ENTRIES}?kind=agent",
        f"{PUBLISHERS}",
        f"{PUBLISHERS}?sort=new",
        "/omega-hub/v1/tags",
        f"{ENTRIES}/future-agi/first-agent",
        f"{ENTRIES}/future-agi/first-agent/remixes",
        f"{PUBLISHERS}/future-agi",
    ]

    def queries():
        counted = {}
        for url in urls:
            cache_keys.invalidate_listing()
            with CaptureQueriesContext(connection) as captured:
                assert hub.c.get(url).status_code == 200
            counted[url] = len(captured)
        return counted

    _copies(first, ["remix-one"], remix_of=first.latest_version)
    queries()  # the first request of a session also looks up who is asking
    before = queries()
    _copies(first, [f"remix-{n}" for n in range(40)], remix_of=first.latest_version)
    assert queries() == before
    assert hub.c.get(f"{ENTRIES}/future-agi/first-agent").json()["remixCount"] == 41


def test_publishers_are_ordered_by_installs_and_only_ranked_entries_count(hub):
    rows = hub.c.get(PUBLISHERS).json()["results"]
    for row in rows:
        entries = Entry.objects.select_related("latest_version").filter(
            publisher__handle=row["handle"]
        )
        ranked = [entry for entry in entries if entry.ranked]
        assert row["entryCount"] == len(entries)
        assert row["likes"] == sum(entry.like_count for entry in ranked)
        assert row["installs30d"] == sum(_installs(entry) for entry in ranked)
    installs = [row["installs30d"] for row in rows]
    assert installs == sorted(installs, reverse=True) and installs[0] > installs[-1]
    Publisher.objects.filter(handle="c-test").update(
        first_published_at=timezone.now() + timedelta(days=1)
    )
    newest = _pages(hub.c, PUBLISHERS, {"sort": "new"}, 1)
    assert newest[0] == "c-test" and len(newest) == len(rows)
