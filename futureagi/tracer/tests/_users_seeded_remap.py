"""Revert the seeded survivor map out of a Users candidate statement.

The seeded-map optimization changed the unseeded, witness-free candidate page in two places: the
global ``end_user_id_remap`` survivor map became the ``eu_remap_seed`` CTE plus
the seeded map, and the statement's SETTINGS clause gained
``optimize_move_to_prewhere_if_final = 0``. ``base_ref_sql`` removes exactly
those two edits, byte for byte, from a v2 statement. Two independent pins
check that the result is the pre-change statement:

- ``test_user_list_base_statements``: the numbered page against the pinned
  8ddeb72ab0 oracle builder (whitespace-normal);
- ``test_users_matching_walk``: the unfiltered cursor page against the sha256
  it had on dev 4334051f (byte-exact).

No pin covers the label, search or keyset cursor shapes against a pre-change
statement. For those the revert rests on the edit being independent of the
page shape (``_candidate_page_ctes`` only selects the map and emits the CTE).
"""

from tracer.services.clickhouse.query_builders.user_list import (
    _SEEDED_REMAP_READ_SETTINGS,
)
from tracer.services.clickhouse.v2.id_remap_sql import (
    seeded_survivor_map_subquery,
    survivor_map_subquery,
)

GLOBAL_MAP = survivor_map_subquery("end_user_id_remap")
SEEDED_MAP = seeded_survivor_map_subquery(
    "end_user_id_remap", seed_cte="eu_remap_seed", seed_column="seed_end_user_id"
)
# The builder puts the pin on its own line; the v2 boundary then merges its
# settings into that clause. Without the pin it opens a clause of its own.
SEEDED_SETTINGS_HEAD = f"\n        {_SEEDED_REMAP_READ_SETTINGS}, "
BASE_SETTINGS_HEAD = "\nSETTINGS "


def seed_cte_bounds(sql):
    """``(start, opening, closing)`` of the ``eu_remap_seed`` CTE in ``sql``."""

    start = sql.index("eu_remap_seed AS (")
    opening = sql.index("(", start)
    depth = 0
    for position in range(opening, len(sql)):
        depth += (sql[position] == "(") - (sql[position] == ")")
        if depth == 0:
            return start, opening, position
    raise AssertionError("unclosed eu_remap_seed CTE")


def base_ref_sql(sql):
    """The statement before the seeded-map optimization: no seed CTE, global map, no pin."""

    assert sql.count("eu_remap_seed AS (") == 1
    start, _, closing = seed_cte_bounds(sql)
    assert sql[closing + 1] == ","
    # The CTE opens on its own line: drop that line break and indent too.
    line = sql.rindex("\n", 0, start)
    assert not sql[line:start].strip()
    reverted = sql[:line] + sql[closing + 2 :]
    assert reverted.count(SEEDED_MAP) == 1
    reverted = reverted.replace(SEEDED_MAP, GLOBAL_MAP)
    assert reverted.count(SEEDED_SETTINGS_HEAD) == 1
    reverted = reverted.replace(SEEDED_SETTINGS_HEAD, BASE_SETTINGS_HEAD)
    assert "eu_remap_seed" not in reverted
    assert "optimize_move_to_prewhere_if_final" not in reverted
    return reverted


# The base_rows projection now treats an empty hash as no hash; this is the
# only change to the statement since the pins.
ORACLE_USER_ID_HASH_REGION = "eu.user_id_hash AS user_id_hash"
NULLABLE_USER_ID_HASH_REGION = "nullIf(eu.user_id_hash, '') AS user_id_hash"


def with_nullable_hash(sql: str) -> str:
    """A pinned oracle statement with the head's base_rows hash projection."""

    assert sql.count(ORACLE_USER_ID_HASH_REGION) == 1
    return sql.replace(ORACLE_USER_ID_HASH_REGION, NULLABLE_USER_ID_HASH_REGION)


def without_nullable_hash(sql: str) -> str:
    """A head statement with the pinned oracle's base_rows hash projection."""

    assert sql.count(NULLABLE_USER_ID_HASH_REGION) == 1
    return sql.replace(NULLABLE_USER_ID_HASH_REGION, ORACLE_USER_ID_HASH_REGION)
