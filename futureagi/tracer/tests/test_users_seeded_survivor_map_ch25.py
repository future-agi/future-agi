"""Live ClickHouse checks of the seeded survivor map.

The Users candidate page builds its end-user survivor map only from the remap
groups its seed touches. For every seeded id that map must return exactly the
row the global map returns. These checks run the actual helpers on
``end_user_id_remap`` with the production Users read settings: a randomized
lemma check, and the fixed stale-mover case with a negative control proving the
fixture really holds a stale version the remap filter must not see.

Runs only against the test ClickHouse sidecar (see ``conftest``), inside a
uniquely named database that is dropped afterwards. CI runs a floating 25.3
image, so each case records ``SELECT version()``.
"""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from conftest import _ch_test_native_client, _ch_test_owned_database
from tracer.services.clickhouse.v2.id_remap_sql import (
    seeded_survivor_map_subquery,
    single_seed_survivor_map_subquery,
    survivor_map_subquery,
)
from tracer.services.users_list_manager import _page_read_settings

pytestmark = pytest.mark.integration

V1 = datetime(2026, 10, 1, 12, tzinfo=UTC)
V2 = V1 + timedelta(seconds=1)
GLOBAL_MAP = survivor_map_subquery("end_user_id_remap")
SEEDED_MAP = seeded_survivor_map_subquery(
    "end_user_id_remap", seed_cte="eu_remap_seed", seed_column="seed_end_user_id"
)
# The shape the Users page's survivor-map statement reads its seed once with.
SINGLE_SEED_MAP = single_seed_survivor_map_subquery(
    "end_user_id_remap", seed_cte="eu_remap_seed", seed_column="seed_end_user_id"
)
# The seeded map with its outer new_id filter moved before the FINAL merge by
# hand. Only the negative control uses it: it must see the stale version.
PREWHERE_MAP = SEEDED_MAP.replace(
    "FROM end_user_id_remap FINAL WHERE new_id IN (SELECT new_id",
    "FROM end_user_id_remap FINAL PREWHERE new_id IN (SELECT new_id",
    1,
)


@pytest.fixture
def remap_client():
    with (
        _ch_test_owned_database("_test_users_seeded_remap_") as database,
        _ch_test_native_client(database=database) as client,
    ):
        # Schema 019's table, with small granules so key pruning has granules
        # to skip and touched groups land in different granules.
        client.execute(
            """
            CREATE TABLE end_user_id_remap (
                old_id UUID,
                new_id UUID,
                version DateTime64(6, 'UTC') DEFAULT now64(6, 'UTC')
            ) ENGINE = ReplacingMergeTree(version)
            ORDER BY old_id
            SETTINGS index_granularity = 64
            """
        )
        # Every insert stays its own part: stale versions survive until FINAL.
        client.execute("SYSTEM STOP MERGES end_user_id_remap")
        yield client


def _insert(client, rows):
    client.execute(
        "INSERT INTO end_user_id_remap (old_id, new_id, version) VALUES",
        rows,
        types_check=True,
    )


def _active_parts(client):
    return client.execute(
        "SELECT count() FROM system.parts WHERE database = currentDatabase() "
        "AND table = 'end_user_id_remap' AND active"
    )[0][0]


def _resolve(client, map_sql, seed):
    """``{any_id: survivor_id}`` of ``map_sql`` for the ids of ``seed``."""

    rows = client.execute(
        "WITH eu_remap_seed AS ("
        "SELECT toUUID(seed) AS seed_end_user_id "
        "FROM (SELECT arrayJoin(%(seed)s) AS seed)"
        f") SELECT any_id, survivor_id FROM ({map_sql}) "
        "WHERE any_id IN (SELECT seed_end_user_id FROM eu_remap_seed) "
        "ORDER BY any_id",
        {"seed": sorted({str(value) for value in seed})},
        settings=_page_read_settings(max_result_rows=1_000_000),
    )
    resolved = {str(any_id): str(survivor) for any_id, survivor in rows}
    assert len(resolved) == len(rows), "a survivor map fanned out"
    return resolved


def test_stale_mover_cannot_join_a_seeded_group(remap_client, record_property):
    client = remap_client
    version = client.execute("SELECT version()")[0][0]
    record_property("server_version", version)
    a = UUID("10000000-0000-4000-8000-00000000000a")
    b = UUID("20000000-0000-4000-8000-00000000000b")
    n1 = UUID("30000000-0000-5000-8000-0000000000c1")
    n2 = UUID("40000000-0000-5000-8000-0000000000c2")
    assert str(a) < str(b)
    # Part 1 at v1: a and b share n1. Part 2 at v2: a moved to n2.
    _insert(client, [(a, n1, V1), (b, n1, V1)])
    _insert(client, [(a, n2, V2)])
    parts = _active_parts(client)
    record_property("active_parts", parts)
    assert parts >= 2, f"server {version}: the stale version was merged away"

    seeded = _resolve(client, SEEDED_MAP, [b])
    global_map = _resolve(client, GLOBAL_MAP, [b])
    assert seeded == global_map == {str(b): str(b)}, f"server {version}"
    single = _resolve(client, SINGLE_SEED_MAP, [b])
    assert single == global_map, f"server {version}"
    # Negative control: the same filter applied before the merge reads a's
    # stale (a, n1) row, puts a back in n1's group and resolves b to a.
    assert PREWHERE_MAP != SEEDED_MAP and "PREWHERE new_id IN" in PREWHERE_MAP
    stale = _resolve(client, PREWHERE_MAP, [b])
    assert stale == {str(b): str(a)}, f"server {version}: control did not go stale"


def _random_remap(rng):
    """Remap versions and per-id projects for the lemma check.

    Groups of 1-5 old ids; identity rows ``(X, X)``; chains (a group's new id is
    another group's old id); cycles: ``(x, y), (y, x)``, a 3-cycle, and a
    2-cycle one of whose groups has a second old id; groups whose old ids
    belong to different projects (the remap table has no project); later
    versions in separate parts that move old ids into other groups (the stale
    movers), one of them at an equal version (an engine check only: the remap
    writer never writes such ties). Movers and the tie never move a cycle
    member, so every cycle is still in the latest versions.
    """

    def fresh():
        return UUID(int=rng.getrandbits(128))

    first, olds_by_group, project = [], {}, {}

    def group(olds, new):
        for old in olds:
            project[old] = rng.choice(("P", "OTHER"))
            first.append((old, new, V1))
        olds_by_group.setdefault(new, []).extend(olds)

    for _ in range(300):
        olds = [fresh() for _ in range(rng.randint(1, 5))]
        kind = rng.random()
        if kind < 0.2:
            new = olds[0]
        elif kind < 0.45 and project:
            new = rng.choice(sorted(project))
        else:
            new = fresh()
        group(olds, new)
    cycles = []
    # (x, y), (y, x).
    x, y = fresh(), fresh()
    group([x], y)
    group([y], x)
    cycles.append([x, y])
    # (x, y), (y, z), (z, x).
    x, y, z = fresh(), fresh(), fresh()
    group([x], y)
    group([y], z)
    group([z], x)
    cycles.append([x, y, z])
    # (x, y), (w, y), (y, x): x and w share y's group, and y is x's group.
    x, y, w = fresh(), fresh(), fresh()
    group([x, w], y)
    group([y], x)
    cycles.append([x, y, w])
    in_cycle = {member for cycle in cycles for member in cycle}
    groups = sorted(olds_by_group)
    movers = []
    for old in rng.sample(sorted(set(project) - in_cycle), 12):
        target = rng.choice(groups)
        movers.append((old, target, V2, olds_by_group[target]))
    tie_old = rng.choice(sorted(set(project) - in_cycle))
    tie = (tie_old, rng.choice(groups), V1)
    return first, movers, tie, project, cycles


@pytest.mark.parametrize("data_seed", [1, 2, 3])
def test_seeded_map_equals_global_map_on_every_seeded_id(
    remap_client, record_property, data_seed
):
    client = remap_client
    version = client.execute("SELECT version()")[0][0]
    record_property("server_version", version)
    rng = random.Random(data_seed)
    first, movers, tie, project, cycles = _random_remap(rng)
    # Not vacuous: the latest versions hold a 2-cycle (an old id whose new id
    # maps straight back to it) and the 3-cycle.
    latest = {old: new for old, new, _ in first}
    assert any(old != new and latest.get(new) == old for old, new in latest.items())
    x, y, z = cycles[1]
    assert (latest[x], latest[y], latest[z]) == (y, z, x)
    _insert(client, first)
    _insert(client, [mover[:3] for mover in movers])
    _insert(client, [tie])
    parts = _active_parts(client)
    record_property("active_parts", parts)
    assert parts >= 3, f"server {version}: stale versions were merged away"

    in_project = sorted(old for old, owner in project.items() if owner == "P")
    new_ids = sorted({row[1] for row in first})
    seeds = []
    for size in (1, 3, 10, 40, 1, 3, 10, 40):
        seed = set(rng.sample(in_project, size))
        seed |= set(rng.sample(new_ids, max(1, size // 4)))
        seed.add(UUID(int=rng.getrandbits(128)))  # an id in no group
        seeds.append(seed)
    # Stale movers outside the seed: the seed touches the group the mover's
    # stale version still points at, or the group its latest version joined.
    original = {old: new for old, new, _ in first}
    for mover, target, _, members in movers[:4]:
        left = [old for old, new in original.items() if new == original[mover]]
        for group in (left, members):
            seed = {member for member in group if member != mover}
            seeds.append(seed or {target})
    # Seeds holding exactly one member of a cycle, then a whole cycle.
    for cycle in cycles:
        seeds.extend({member} for member in cycle)
        seeds.append(set(cycle))

    folded = 0
    for seed in seeds:
        global_map = _resolve(client, GLOBAL_MAP, seed)
        seeded = _resolve(client, SEEDED_MAP, seed)
        assert seeded == global_map, f"server {version}, seed {sorted(map(str, seed))}"
        single = _resolve(client, SINGLE_SEED_MAP, seed)
        assert single == global_map, f"server {version}, seed {sorted(map(str, seed))}"
        folded += sum(any_id != survivor for any_id, survivor in seeded.items())
    # Not vacuous: some seeded ids resolve to another id of their group.
    assert folded > 0
