"""The end of a suspension at the same moment as another change of an entry that it brings back:
two real transactions."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connections

from omega_hub.models import BlockedDigest, Entry, Publisher, Version
from omega_hub.services import blocklist, moderation
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import session_client
from omega_hub.tests.test_yank_with_unlist import _overlapping, _somebody_waits

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

REVIEW = "/omega-hub/v1/review"
NOTE = {"note": "The wrong publisher."}


@pytest.fixture
def moved(world):
    """c-test is suspended, and its two entries were moved to d-test in the meantime."""
    for name in ("first-agent", "notes-plugin"):
        publish(world, name, token=world.token_c, publisher="c-test")
    for handle in ("d-test", "e-test"):
        Publisher.objects.create(
            handle=handle,
            kind="organization",
            owner_org=world.maint_org,
            display_name=handle,
        )
    one = session_client(world.maint_a)
    _done(one, "publishers/c-test/suspend")
    for name in ("first-agent", "notes-plugin"):
        _done(one, f"entries/c-test/{name}/move", toPublisher="d-test")
    return world


def _post(client, path, **data):
    return client.post(f"{REVIEW}/{path}", {**NOTE, **data}, format="json")


def _done(client, path, **data):
    answer = _post(client, path, **data)
    assert answer.status_code == 200, answer.content
    return answer


def _end(client):
    return _post(client, "publishers/c-test/unsuspend", restoreEntries=True)


def _entry(name="first-agent") -> Entry:
    return Entry.objects.select_related("publisher").get(name=name)


@pytest.mark.parametrize("first", ["the end", "the suspension"])
def test_nothing_is_public_under_a_publisher_suspended_at_that_moment(moved, first):
    one, two = session_client(moved.maint_a), session_client(moved.maint_b)
    pair = [lambda: _end(one), lambda: _post(two, "publishers/d-test/suspend")]
    answers = _overlapping(*(pair if first == "the end" else reversed(pair)))
    assert [a.status_code for a in answers] == [200, 200], answers[1].content
    assert Publisher.objects.get(handle="d-test").suspended_at
    assert Publisher.objects.get(handle="c-test").suspended_at is None
    for name in ("first-agent", "notes-plugin"):
        assert _entry(name).status == "removed"


def test_an_entry_removed_again_for_its_own_reason_stays_removed(moved):
    one, two = session_client(moved.maint_a), session_client(moved.maint_b)

    def again():
        _done(two, "entries/d-test/first-agent/restore")
        return _post(
            two, "entries/d-test/first-agent/remove", category="security issue"
        )

    removed, ended = _overlapping(again, lambda: _end(one))
    assert (removed.status_code, ended.status_code) == (200, 200), ended.content
    entry = _entry()
    assert (entry.status, entry.removed_category) == ("removed", "security issue")
    assert _entry("notes-plugin").status == "listed"
    blocked = moved.c.get("/omega-hub/v1/blocklist").json()["entries"]
    assert [row["ref"] for row in blocked] == ["d-test/first-agent"]


def test_an_entry_that_is_moved_on_comes_back_where_it_is(moved):
    one, two = session_client(moved.maint_a), session_client(moved.maint_b)
    path = "entries/d-test/first-agent/move"
    on, ended = _overlapping(
        lambda: _post(two, path, toPublisher="e-test"), lambda: _end(one)
    )
    assert (on.status_code, ended.status_code) == (200, 200), ended.content
    assert (_entry().ref, _entry().status) == ("e-test/first-agent", "listed")


def test_a_rename_of_the_new_publisher_waits_for_the_end(moved, monkeypatch):
    """The end took the entries by name and a rename takes them by key. In the other order of the
    two they stopped each other, and one of the requests ended in an error 500."""
    low, high = Entry.objects.filter(publisher__handle="d-test").order_by("pk")
    Entry.objects.filter(pk=low.pk).update(name="z-agent")
    Entry.objects.filter(pk=high.pk).update(name="a-agent")
    started, real = threading.Event(), moderation.refresh_entry

    def slowly(entry):
        if not started.is_set():
            started.set()
            stop = time.monotonic() + 10
            while time.monotonic() < stop and not _somebody_waits():
                time.sleep(0.01)
        return real(entry)

    monkeypatch.setattr(moderation, "refresh_entry", slowly)
    one, two = session_client(moved.maint_a), session_client(moved.maint_b)

    def apart(request):
        try:
            return request()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        end = pool.submit(apart, lambda: _end(one))
        assert started.wait(20)
        rename = pool.submit(
            apart, lambda: _post(two, "publishers/d-test/rename", toHandle="d-labs")
        )
        answers = [end.result(30), rename.result(30)]
    assert [a.status_code for a in answers] == [200, 200], answers[1].content
    for name in ("a-agent", "z-agent"):
        assert (_entry(name).ref, _entry(name).status) == (f"d-labs/{name}", "listed")


def test_two_ends_at_once_with_the_same_files(world):
    """Each saw the suspension of the other one, and both entries stayed removed."""
    one, two = _suspended_with_the_same_files(world)
    first, second = _overlapping(
        lambda: _end(one),
        lambda: _post(two, "publishers/d-test/unsuspend", restoreEntries=True),
    )
    assert (first.status_code, second.status_code) == (200, 200), second.content
    assert (_entry().status, _entry("notes-plugin").status) == ("removed", "listed")
    assert _done(one, "entries/c-test/first-agent/restore").json()["status"] == "listed"


def _both_suspended(moved, first):
    """c-test and d-test, where the entries are now, are suspended. Gives the end of `first` and
    that of the other one, each by its own maintainer, and the handle of the other one."""
    one, two = session_client(moved.maint_a), session_client(moved.maint_b)
    _done(one, "publishers/d-test/suspend")
    second = "d-test" if first == "c-test" else "c-test"

    def end(client, handle):
        return lambda **data: _post(client, f"publishers/{handle}/unsuspend", **data)

    return end(one, first), end(two, second), second


@pytest.mark.parametrize("first", ["c-test", "d-test"])
def test_two_ends_at_once_with_moved_entries(moved, first):
    """Each left the entries to the other one, and nothing named them afterwards."""
    end, other, _ = _both_suspended(moved, first)
    answers = _overlapping(
        lambda: end(restoreEntries=True), lambda: other(restoreEntries=True)
    )
    assert [a.status_code for a in answers] == [200, 200], answers[1].content
    assert {_entry().status, _entry("notes-plugin").status} == {"listed"}


@pytest.mark.parametrize("first", ["c-test", "d-test"])
def test_the_later_of_two_ends_shows_the_moved_entries(moved, first):
    """As the page posts it: neither box had an entry to bring back."""
    end, other, second = _both_suspended(moved, first)
    answers = _overlapping(lambda: end(shownEntries=[]), lambda: other(shownEntries=[]))
    assert [a.status_code for a in answers] == [200, 409], answers[1].content
    rows = session_client(moved.maint_a).get(f"{REVIEW}/publishers").json()
    row = next(row for row in rows if row["handle"] == second)
    assert row["suspended"]
    assert row["removedBySuspension"] == [
        name if second == "d-test" else f"d-test/{name}"
        for name in ("first-agent", "notes-plugin")
    ]
    shown = row["removedBySuspension"]
    assert other(shownEntries=shown, restoreEntries=True).status_code == 200
    assert {_entry().status, _entry("notes-plugin").status} == {"listed"}


def _suspended_with_the_same_files(world):
    """first-agent of c-test and notes-plugin of d-test, and two maintainers."""
    for name in ("first-agent", "notes-plugin"):
        publish(world, name, token=world.token_c, publisher="c-test")
    files = Version.objects.get(entry__name="first-agent")
    Version.objects.filter(entry__name="notes-plugin").update(
        digest=files.digest, bundle_sha256=files.bundle_sha256
    )
    other = Publisher.objects.create(
        handle="d-test", kind="organization", owner_org=world.maint_org
    )
    Entry.objects.filter(name="notes-plugin").update(publisher=other)
    one, two = session_client(world.maint_a), session_client(world.maint_b)
    for handle in ("c-test", "d-test"):
        _done(one, f"publishers/{handle}/suspend")
    return one, two


def test_two_restores_that_lift_the_same_blocks(world, monkeypatch):
    """Both entries have the same files, and neither block was forgotten when the suspensions ended.
    Each restore lifts the blocks of both entries."""
    one, two = _suspended_with_the_same_files(world)
    with monkeypatch.context() as patch:
        patch.setattr(blocklist, "_forgotten", lambda rows: [])
        for handle in ("c-test", "d-test"):
            _done(one, f"publishers/{handle}/unsuspend", restoreEntries=True)
    assert {_entry().status, _entry("notes-plugin").status} == {"removed"}
    both, real = threading.Barrier(2, timeout=20), blocklist._others_with_the_files_of

    def together(entries):
        rows = real(entries)
        both.wait()
        return rows

    monkeypatch.setattr(blocklist, "_others_with_the_files_of", together)

    def restore(client, ref):
        try:
            return _post(client, f"entries/{ref}/restore")
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        requests = [
            pool.submit(restore, one, "c-test/first-agent"),
            pool.submit(restore, two, "d-test/notes-plugin"),
        ]
        answers = [request.result(30) for request in requests]
    assert [answer.status_code for answer in answers] == [200, 200]
    assert not BlockedDigest.objects.filter(lifted_at__isnull=True).exists()
