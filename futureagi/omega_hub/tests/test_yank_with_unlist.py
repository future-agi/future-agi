"""A yank, or its undo, at the same moment as another change of the entry or its publisher: two
real transactions."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, connections, transaction

from omega_hub.models import AuditEvent, Entry, Publisher
from omega_hub.tests.flows import publish
from omega_hub.tests.helpers import session_client

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]

ENTRY = "/omega-hub/v1/entries/future-agi/first-agent"
REVIEW = "/omega-hub/v1/review/versions/future-agi/first-agent/1.0.0"


def _somebody_waits() -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT count(*) FROM pg_stat_activity "
            "WHERE datname = current_database() AND wait_event_type = 'Lock'"
        )
        return bool(cursor.fetchone()[0])


def _overlapping(first, second):
    """Start the second request when the first has answered but is not yet committed."""
    answered, commit = threading.Event(), threading.Event()

    def held():
        try:
            with transaction.atomic():
                answer = first()
                answered.set()
                commit.wait(20)
            return answer
        finally:
            answered.set()
            connections.close_all()

    def other():
        try:
            return second()
        finally:
            connections.close_all()

    with ThreadPoolExecutor(2) as pool:
        one = pool.submit(held)
        assert answered.wait(20)
        two = pool.submit(other)
        end = time.monotonic() + 10
        while time.monotonic() < end and not two.done() and not _somebody_waits():
            time.sleep(0.01)
        commit.set()
        return one.result(20), two.result(20)


@pytest.mark.parametrize("action", ["yank", "unyank"])
def test_the_unlist_is_not_lost(world, action):
    publish(world, "first-agent")
    publish(world, "first-agent", manifest={"version": "1.1.0"})
    owner, maintainer = session_client(world.maint_a), session_client(world.maint_b)
    data = {"reason": "It holds a key.", "note": "The wrong version."}
    if action == "unyank":
        assert maintainer.post(f"{REVIEW}/yank", data, format="json").status_code == 200
    unlisted, acted = _overlapping(
        lambda: owner.post(f"{ENTRY}/unlist", {}, format="json"),
        lambda: maintainer.post(f"{REVIEW}/{action}", data, format="json"),
    )
    assert (unlisted.status_code, acted.status_code) == (200, 200)
    assert Entry.objects.get().status == "unlisted"
    assert world.c.get(ENTRY).status_code == 410


CAROLS = "/omega-hub/v1/review/versions/c-test/first-agent/1.0.0"
OWN = "/omega-hub/v1/entries/c-test/first-agent"
PUBLISHER = "/omega-hub/v1/review/publishers/c-test"
MOVE = "/omega-hub/v1/review/entries/c-test/first-agent/move"
NOTE = {"reason": "It holds a key.", "note": "The wrong version."}
ACTIONS = ["yank", "unyank", "unlist"]


def _carols_entry(world, action):
    """An entry of a publisher that can be suspended, the request for the action (a maintainer
    yanks and undoes it, the publisher unlists), and another maintainer."""
    publish(world, "first-agent", token=world.token_c, publisher="c-test")
    one, two = session_client(world.maint_a), session_client(world.maint_b)
    if action == "unyank":
        assert one.post(f"{CAROLS}/yank", NOTE, format="json").status_code == 200
    if action == "unlist":
        owner = session_client(world.carol)
        return lambda: owner.post(f"{OWN}/unlist", {}, format="json"), two
    return lambda: one.post(f"{CAROLS}/{action}", NOTE, format="json"), two


@pytest.mark.parametrize("action", ACTIONS)
@pytest.mark.parametrize(
    ("change", "data"), [("suspend", {}), ("rename", {"toHandle": "carol-labs"})]
)
def test_a_change_of_the_publisher_waits_for_it(world, action, change, data):
    act, other = _carols_entry(world, action)
    acted, changed = _overlapping(
        act,
        lambda: other.post(f"{PUBLISHER}/{change}", {**NOTE, **data}, format="json"),
    )
    assert (acted.status_code, changed.status_code) == (200, 200), changed.content
    entry = Entry.objects.get()
    if change == "suspend":
        assert entry.status == "removed" and entry.publisher.suspended_at
    else:
        assert entry.ref == "carol-labs/first-agent"


@pytest.mark.parametrize("action", ACTIONS)
def test_an_entry_that_has_just_moved_is_refused_with_words(world, action):
    act, other = _carols_entry(world, action)
    before = Entry.objects.get().versions.get().status
    moved, acted = _overlapping(
        lambda: other.post(MOVE, {"toPublisher": "future-agi", **NOTE}, format="json"),
        act,
    )
    assert (moved.status_code, acted.status_code) == (200, 409), acted.content
    assert "has just moved" in acted.json()["error"]["message"]
    entry = Entry.objects.get()
    assert (entry.ref, entry.status) == ("future-agi/first-agent", "listed")
    assert entry.versions.get().status == before


REMOVE = "/omega-hub/v1/review/entries/c-test/first-agent/remove"
RESTORE = "/omega-hub/v1/review/entries/c-test/first-agent/restore"
MOVE_IN = "/omega-hub/v1/review/entries/future-agi/first-agent/move"
WHY = {**NOTE, "category": "security issue"}


@pytest.mark.parametrize("how", ["remove", "move"])
def test_a_suspension_passes_over_an_entry_that_has_just_gone(world, how):
    _, other = _carols_entry(world, "yank")
    one = session_client(world.maint_a)
    path, data = (MOVE, {"toPublisher": "future-agi", **NOTE})
    if how == "remove":
        path, data = REMOVE, WHY
    gone, suspended = _overlapping(
        lambda: one.post(path, data, format="json"),
        lambda: other.post(f"{PUBLISHER}/suspend", NOTE, format="json"),
    )
    assert (gone.status_code, suspended.status_code) == (200, 200), suspended.content
    entry = Entry.objects.get()
    assert Publisher.objects.get(handle="c-test").suspended_at
    if how == "remove":
        assert (entry.status, entry.removed_category) == ("removed", "security issue")
        assert AuditEvent.objects.filter(action="entry.removed").count() == 1
    else:
        assert (entry.ref, entry.status) == ("future-agi/first-agent", "listed")


@pytest.mark.parametrize("how", ["restore", "move"])
@pytest.mark.parametrize("suspension", ["first", "last"])
def test_no_entry_comes_back_under_a_suspended_publisher(world, how, suspension):
    one, other = session_client(world.maint_a), session_client(world.maint_b)
    if how == "restore":
        publish(world, "first-agent", token=world.token_c, publisher="c-test")
        assert one.post(REMOVE, WHY, format="json").status_code == 200
        path, data = RESTORE, NOTE
    else:
        publish(world, "first-agent")
        path, data = MOVE_IN, {"toPublisher": "c-test", **NOTE}

    def back():
        return one.post(path, data, format="json")

    def suspend():
        return other.post(f"{PUBLISHER}/suspend", NOTE, format="json")

    pair = (suspend, back) if suspension == "first" else (back, suspend)
    answers = _overlapping(*pair)
    entry = Entry.objects.get()
    assert Publisher.objects.get(handle="c-test").suspended_at
    if suspension == "last":
        assert [a.status_code for a in answers] == [200, 200], answers[1].content
        assert (entry.ref, entry.status) == ("c-test/first-agent", "removed")
        return
    assert [a.status_code for a in answers] == [200, 409], answers[1].content
    assert answers[1].json()["error"]["code"] == "OMEGA_HUB_PUBLISHER_SUSPENDED"
    if how == "restore":
        assert entry.status == "removed"
    else:
        assert (entry.ref, entry.status) == ("future-agi/first-agent", "listed")


def test_an_entry_and_its_publisher_get_new_names_together(world):
    _, other = _carols_entry(world, "yank")
    one = session_client(world.maint_a)
    renamed, moved = _overlapping(
        lambda: one.post(
            f"{PUBLISHER}/rename", {"toHandle": "carol-labs", **NOTE}, format="json"
        ),
        lambda: other.post(MOVE, {"toName": "weather-agent", **NOTE}, format="json"),
    )
    assert (renamed.status_code, moved.status_code) == (200, 200), moved.content
    entry = Entry.objects.get()
    assert entry.ref == "carol-labs/weather-agent"
    assert "c-test" not in entry.search_text


def test_the_second_yank_is_refused_with_words(world):
    act, other = _carols_entry(world, "yank")
    first, second = _overlapping(
        act, lambda: other.post(f"{CAROLS}/yank", NOTE, format="json")
    )
    assert (first.status_code, second.status_code) == (200, 409), second.content
    assert second.json()["error"]["message"] == "This version is already yanked."


def test_two_lifts_at_once_are_recorded_once(world):
    """One maintainer presses twice, or two of them press at the same moment."""
    one, two = session_client(world.maint_a), session_client(world.maint_b)
    data = {"category": "security issue", "note": "It sends keys away."}
    blocked = one.post(
        "/omega-hub/v1/review/blocklist",
        {**data, "digest": "sha256:" + "a" * 64},
        format="json",
    )
    assert blocked.status_code == 201, blocked.content
    lift = f"/omega-hub/v1/review/blocklist/{blocked.json()['id']}/lift"
    first, second = _overlapping(
        lambda: one.post(lift, {}, format="json"),
        lambda: two.post(lift, {}, format="json"),
    )
    assert (first.status_code, second.status_code) == (200, 200)
    assert AuditEvent.objects.filter(action="blocklist.lifted").count() == 1
