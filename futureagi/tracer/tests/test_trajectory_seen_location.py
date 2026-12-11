"""Which Redis holds the seen store: the backend's check of the collectors'
``traj:store:location`` fields (fi-collector ``SeenStore.WriteLocation``)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from redis.exceptions import ConnectionError as RedisDown

from tracer.services.trajectory_seen_contract import (
    LOCATION_FRESHNESS,
    STORE_ID_KEY,
    STORE_LOCATION_KEY,
    check_seen_store_location,
)
from tracer.tests.trajectory_ops_support import FakeRedis

REPO_ROOT = Path(__file__).resolve().parents[3]
SEEN_GO = REPO_ROOT / "fi-collector" / "pkg" / "trajectory" / "seen.go"
NOW = 1_800_000_000
MISMATCH = "seen_store_location_mismatch"
SPLIT = "seen_store_location_split"


@pytest.mark.parametrize(
    ("fields", "target", "problem"),
    [
        # No running collector names a store: nothing to compare.
        ([], "store-a", ""),
        ([("a", "store-a", 0), ("b", "store-a", 30)], "store-a", ""),
        ([("a", "store-b", 0)], "store-a", MISMATCH),
        ([("a", "store-b", 0)], None, MISMATCH),
        ([("a", "store-a", 0), ("b", "store-b", 0)], "store-a", SPLIT),
        # A stopped collector's field is ignored.
        ([("a", "store-a", 0), ("b", "store-b", 6 * 60)], "store-a", ""),
    ],
)
def test_check_seen_store_location(fields, target, problem):
    shared, store = FakeRedis(), FakeRedis()
    for writer, store_id, age_s in fields:
        body = {"store": store_id, "written_at": NOW - age_s}
        shared.hset(STORE_LOCATION_KEY, writer, json.dumps(body))
    if target is not None:
        store.set(STORE_ID_KEY, target)
    got, detail = check_seen_store_location(shared, store, now_s=NOW)
    assert got == problem
    assert set(detail) == {"fresh_location_writers"}


def test_unreadable_fields_are_skipped_and_redis_errors_refuse():
    shared, store = FakeRedis(), FakeRedis()
    shared.hset(STORE_LOCATION_KEY, "a", "not json")
    assert check_seen_store_location(shared, store, now_s=NOW)[0] == ""

    class Down(FakeRedis):
        def hgetall(self, key):
            raise RedisDown("down")

    problem, detail = check_seen_store_location(Down(), store, now_s=NOW)
    assert problem == "seen_store_location_unreadable"
    assert detail == {}


def test_location_keys_match_the_collector():
    if not SEEN_GO.exists():
        pytest.skip("fi-collector source not present")
    source = SEEN_GO.read_text()
    pattern = r'\b(SeenStoreIDKey|SeenStoreLocationKey)\s*=\s*"([^"]+)"'
    consts = dict(re.findall(pattern, source))
    assert consts["SeenStoreIDKey"] == STORE_ID_KEY
    assert consts["SeenStoreLocationKey"] == STORE_LOCATION_KEY
    # LOCATION_FRESHNESS allows a few missed refreshes of one minute each.
    assert re.search(r"\bSeenLocationRefresh\s*=\s*time\.Minute\b", source)
    assert LOCATION_FRESHNESS.total_seconds() >= 3 * 60
