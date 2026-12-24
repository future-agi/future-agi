"""A yank, or its undo, at the same moment as the publisher's unlist: two real transactions."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from django.db import connection, connections, transaction

from omega_hub.models import Entry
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
