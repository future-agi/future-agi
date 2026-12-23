"""Which Redis holds the seen store: the backend's check of the collectors'
``traj:store:location`` fields and ``traj:store:last`` (fi-collector
``SeenStore.WriteLocation``)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from redis.exceptions import ConnectionError as RedisDown

from tracer.services.trajectory_seen_contract import (
    LOCATION_FRESHNESS,
    STORE_ID_KEY,
    STORE_LAST_KEY,
    STORE_LOCATION_KEY,
    check_seen_store_location,
)
from tracer.tests.trajectory_ops_support import FakeRedis

REPO_ROOT = Path(__file__).resolve().parents[3]
SEEN_GO = REPO_ROOT / "fi-collector" / "pkg" / "trajectory" / "seen.go"
NOW = 1_800_000_000
MISMATCH = "seen_store_location_mismatch"
SPLIT = "seen_store_location_split"
NO_ID = "seen_store_has_no_id"
UNREAD = "seen_store_id_unreadable"


@pytest.mark.parametrize(
    ("fields", "last", "target", "problem", "basis"),
    [
        # No collector of this release ever named a store: unverified.
        ([], None, "store-a", "", "none"),
        (
            [("a", "store-a", 0), ("b", "store-a", 30)],
            "store-a",
            "store-a",
            "",
            "fresh",
        ),
        ([("a", "store-b", 0)], "store-b", "store-a", MISMATCH, "fresh"),
        # A Redis with no id (or an empty one) is not their store, or emptied.
        ([("a", "store-b", 0)], "store-b", None, NO_ID, "fresh"),
        ([("a", "store-b", 0)], "store-b", "", NO_ID, "fresh"),
        ([], "store-a", None, NO_ID, "last"),
        (
            [("a", "store-a", 0), ("b", "store-b", 0)],
            "store-b",
            "store-a",
            SPLIT,
            "fresh",
        ),
        # A collector that could not read its store's id names none: said as
        # such, alone or beside collectors that did.
        ([("a", "", 0)], "store-a", "store-a", UNREAD, "fresh"),
        ([("a", "", 0), ("b", "store-a", 0)], "store-a", "store-a", UNREAD, "fresh"),
        # Collectors stopped (their fields removed or stale): the last store
        # one named decides.
        ([], "store-a", "store-a", "", "last"),
        ([], "store-b", "store-a", MISMATCH, "last"),
        ([("a", "store-a", 6 * 60)], "store-b", "store-a", MISMATCH, "last"),
    ],
)
def test_check_seen_store_location(fields, last, target, problem, basis):
    shared, store = FakeRedis(), FakeRedis()
    for writer, store_id, age_s in fields:
        body = {"store": store_id, "written_at": NOW - age_s}
        shared.hset(STORE_LOCATION_KEY, writer, json.dumps(body))
    if last is not None:
        shared.set(STORE_LAST_KEY, last)
    if target is not None:
        store.set(STORE_ID_KEY, target)
    got, detail = check_seen_store_location(shared, store, now_s=NOW)
    assert got == problem
    assert detail["location_basis"] == basis
    assert set(detail) == {"location_basis", "fresh_location_writers"}


def test_freshness_is_read_on_the_collectors_redis_clock():
    """Without ``now_s`` the window is measured with that Redis's TIME, the
    clock the collectors stamp their fields with, not this process's: here
    the two are years apart, and the field is fresh only by the Redis clock."""
    shared, store = FakeRedis(), FakeRedis()
    shared.clock = 1_700_000_000.0
    body = {"store": "store-b", "written_at": 1_700_000_000 - 60}
    shared.hset(STORE_LOCATION_KEY, "a", json.dumps(body))
    store.set(STORE_ID_KEY, "store-a")
    problem, detail = check_seen_store_location(shared, store)
    assert (problem, detail["location_basis"]) == (MISMATCH, "fresh")
    assert detail["fresh_location_writers"] == 1


def test_unreadable_fields_are_skipped_and_redis_errors_refuse():
    shared, store = FakeRedis(), FakeRedis()
    shared.hset(STORE_LOCATION_KEY, "a", "not json")
    assert check_seen_store_location(shared, store, now_s=NOW)[0] == ""

    class Down(FakeRedis):
        def hgetall(self, key):
            raise RedisDown("down")

    problem, detail = check_seen_store_location(Down(), store, now_s=NOW)
    assert problem == "seen_store_location_unreadable"
    assert detail["fresh_location_writers"] == 0


def test_location_keys_match_the_collector():
    if not SEEN_GO.exists():
        pytest.skip("fi-collector source not present")
    source = SEEN_GO.read_text()
    pattern = r'\b(SeenStore(?:ID|Location|Last)Key)\s*=\s*"([^"]+)"'
    consts = dict(re.findall(pattern, source))
    assert consts["SeenStoreIDKey"] == STORE_ID_KEY
    assert consts["SeenStoreLocationKey"] == STORE_LOCATION_KEY
    assert consts["SeenStoreLastKey"] == STORE_LAST_KEY
    # LOCATION_FRESHNESS allows a few missed refreshes of one minute each.
    assert re.search(r"\bSeenLocationRefresh\s*=\s*time\.Minute\b", source)
    assert LOCATION_FRESHNESS.total_seconds() >= 3 * 60
