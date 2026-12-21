"""Unit tests for the P3b id-remap SQL helpers (``id_remap_sql``).

These assert the EMITTED SQL STRUCTURE — the survivor-collapse contract that
fixes the gate-C2 many-old→one-new fan-out (a post-flip ``new_X`` span fanning
across every duplicate remap row → user split + double-count). The end-to-end
behavioural proof (gate C2 reads ONE row / 450 tok, gate C straddler still 514,
gate B no-op on the real 1:1 baseline) is the ch_rehearsal harness; this file is
the fast regression guard so the structure can't silently revert.
"""

from __future__ import annotations

import unittest

from tracer.services.clickhouse.v2.id_remap_sql import (
    NIL_UUID,
    REMAP_ALIAS,
    bounded_survivor_map_subquery,
    empty_survivor_map_subquery,
    remap_left_join,
    resolved_id_expr,
    seeded_survivor_map_subquery,
    single_seed_survivor_map_subquery,
    survivor_map_subquery,
)


class ResolvedIdExprTests(unittest.TestCase):
    def test_resolves_to_survivor_id_not_old_id(self):
        # The resolved value is the survivor map's `survivor_id` (the canonical
        # old id of the span's group), NOT the raw remap `old_id` — that switch
        # is what collapses a consolidation group to ONE row.
        expr = resolved_id_expr("rs.end_user_id", "eu_remap")
        self.assertIn("eu_remap.survivor_id", expr)
        self.assertNotIn("eu_remap.old_id", expr)
        self.assertNotIn("eu_remap.new_id", expr)

    def test_zero_uuid_guard_preserved(self):
        # Unmatched LEFT JOIN fills a non-nullable UUID with the zero-uuid (not
        # NULL); the guard must fall back to the span's own id (gate-B no-op).
        expr = resolved_id_expr("rs.end_user_id", "eu_remap")
        self.assertIn(f"toUUID('{NIL_UUID}')", expr)
        self.assertIn("IS NULL", expr)
        # Falls back to the span's own id when there is no survivor.
        self.assertIn("rs.end_user_id", expr)

    def test_default_alias(self):
        self.assertIn(f"{REMAP_ALIAS}.survivor_id", resolved_id_expr("end_user_id"))


class RemapLeftJoinTests(unittest.TestCase):
    def test_bounded_map_deduplicates_ids_shared_by_touched_groups(self):
        sql = bounded_survivor_map_subquery(
            "end_user_id_remap",
            candidate_param="candidate_user_ids",
        )

        self.assertIn("old_id IN %(candidate_user_ids)s", sql)
        self.assertIn("new_id IN %(candidate_user_ids)s", sql)
        self.assertIn("WHERE new_id IN (", sql)
        self.assertIn("GROUP BY any_id", sql)
        self.assertIn(
            "argMin(survivor_id, toString(survivor_id)) AS survivor_id",
            sql,
        )
        self.assertNotIn("OVER (PARTITION BY new_id)", sql)

    def test_joins_survivor_map_on_any_id(self):
        # The join target is the derived survivor map (NOT the raw table), and
        # the ON key is `any_id` — the union of {every old id} ∪ {every new id},
        # each appearing exactly once, so a span matches AT MOST one row → the
        # fan-out is structurally impossible.
        join = remap_left_join("rs.end_user_id", "end_user_id_remap", "eu_remap")
        self.assertIn("LEFT JOIN (", join)
        self.assertTrue(join.rstrip().endswith("ON rs.end_user_id = eu_remap.any_id"))
        # NOT the legacy direct `... ON span = remap.new_id` single-table join.
        self.assertNotIn("AS eu_remap FINAL ON", join)

    def test_survivor_map_has_both_arms(self):
        join = remap_left_join("s.end_user_id", "end_user_id_remap")
        # Window arm: every old_id → its group's survivor (folds non-survivor olds).
        self.assertIn("OVER (PARTITION BY new_id)", join)
        # Group arm: every new_id → its group's survivor (post-flip new ids).
        self.assertIn("GROUP BY new_id", join)
        self.assertIn("UNION ALL", join)
        # Survivor selector = lexicographically-smallest UUID *string* (NOT
        # min(uuid): CH's native UUID order is byte-swapped & non-reproducible).
        self.assertIn("argMin(old_id, toString(old_id))", join)
        # FINAL collapses the ReplacingMergeTree on both arms.
        self.assertEqual(join.count("end_user_id_remap FINAL"), 2)

    def test_outer_dedup_guards_carveout_identity_rows(self):
        # The outer `GROUP BY any_id` (+ `min(survivor_id)`) guarantees ONE row
        # per id — the carve-out fan-out guard: the Session §3.1 carve-out is an
        # identity remap row (old_id == new_id == K) that BOTH arms emit; without
        # the dedup a span carrying K matches both → fan-out → double-count (the
        # gate-C2 bug reintroduced). With it, K resolves once, to itself.
        join = remap_left_join(
            "rs.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        self.assertIn("min(survivor_id) AS survivor_id", join)
        self.assertIn("GROUP BY any_id", join)
        # The dedup wraps the two-arm union (any_id appears before the arms).
        self.assertLess(join.index("GROUP BY new_id"), join.index("GROUP BY any_id"))

    def test_distinct_aliases_do_not_collide(self):
        # A dual eu+ts read joins both remaps off the same row; the aliases and
        # their table names must be independent.
        eu = remap_left_join("rs.end_user_id", "end_user_id_remap", "eu_remap")
        ts = remap_left_join(
            "rs.trace_session_id", "trace_session_id_remap", "ts_remap"
        )
        self.assertIn("AS eu_remap", eu)
        self.assertIn("AS ts_remap", ts)
        self.assertIn("end_user_id_remap FINAL", eu)
        self.assertNotIn("trace_session_id_remap", eu)
        self.assertIn("trace_session_id_remap FINAL", ts)

    def test_table_name_is_unqualified(self):
        # DB-agnostic: the table is unqualified so CH25_DATABASE is the single
        # dev/test/prod switch (no hard-coded `default.`).
        join = remap_left_join("s.end_user_id", "end_user_id_remap")
        self.assertNotIn("default.", join)


class SeededSurvivorMapTests(unittest.TestCase):
    def seeded(self, seed_cte="eu_remap_seed", seed_column="seed_end_user_id"):
        return seeded_survivor_map_subquery(
            "end_user_id_remap", seed_cte=seed_cte, seed_column=seed_column
        )

    def test_one_full_read_per_arm_and_no_window(self):
        sql = self.seeded()
        # FINAL stays on both reads: the inner key-filtered read and the outer
        # read of the touched groups. No window sort over the whole table.
        self.assertEqual(sql.count("end_user_id_remap FINAL"), 2)
        self.assertNotIn("OVER (", sql)
        self.assertNotIn("UNION ALL", sql)
        # The outer step is the global map's aggregator, not argMin(toString).
        self.assertIn("SELECT any_id, min(survivor_id) AS survivor_id FROM (", sql)
        self.assertIn("argMin(old_id, toString(old_id)) AS survivor_id", sql)
        self.assertIn("arrayDistinct(arrayConcat(groupArray(old_id), [new_id]))", sql)
        seed = "SELECT seed_end_user_id FROM eu_remap_seed"
        self.assertIn(f"WHERE old_id IN ({seed})", sql)
        self.assertIn(f"OR new_id IN ({seed})", sql)
        # The old_id filter sits on the inner read only; the outer read filters
        # new_id after the merge.
        inner = sql.split("WHERE new_id IN (", 1)[1]
        self.assertTrue(inner.startswith("SELECT new_id FROM end_user_id_remap FINAL"))
        self.assertTrue(sql.rstrip().endswith("GROUP BY new_id) GROUP BY any_id"))

    def test_exact_text(self):
        self.assertEqual(
            self.seeded(),
            "SELECT any_id, min(survivor_id) AS survivor_id FROM ("
            "SELECT arrayJoin(arrayDistinct(arrayConcat(groupArray(old_id), "
            "[new_id]))) AS any_id, argMin(old_id, toString(old_id)) AS survivor_id "
            "FROM end_user_id_remap FINAL "
            "WHERE new_id IN (SELECT new_id FROM end_user_id_remap FINAL "
            "WHERE old_id IN (SELECT seed_end_user_id FROM eu_remap_seed)) "
            "OR new_id IN (SELECT seed_end_user_id FROM eu_remap_seed) "
            "GROUP BY new_id) GROUP BY any_id",
        )

    def test_bad_seed_names_raise(self):
        for bad in ("", "eu-remap-seed", "seed; DROP", "two words", "seed)", "a.b"):
            with self.subTest(seed_cte=bad), self.assertRaises(ValueError):
                self.seeded(seed_cte=bad)
            with self.subTest(seed_column=bad), self.assertRaises(ValueError):
                self.seeded(seed_column=bad)

    def test_global_map_is_unchanged(self):
        # The pinned historical builders import this helper from installed code
        # (tests/fixtures/base_list_parity); its text must not move.
        self.assertEqual(
            survivor_map_subquery("end_user_id_remap"),
            "SELECT any_id, min(survivor_id) AS survivor_id FROM ("
            "SELECT old_id AS any_id, "
            "argMin(old_id, toString(old_id)) OVER (PARTITION BY new_id) "
            "AS survivor_id FROM end_user_id_remap FINAL "
            "UNION ALL "
            "SELECT new_id AS any_id, argMin(old_id, toString(old_id)) "
            "AS survivor_id FROM end_user_id_remap FINAL "
            "GROUP BY new_id) GROUP BY any_id",
        )


class SingleSeedSurvivorMapTests(unittest.TestCase):
    def single(self, seed_cte="eu_remap_seed", seed_column="seed_end_user_id"):
        return single_seed_survivor_map_subquery(
            "end_user_id_remap", seed_cte=seed_cte, seed_column=seed_column
        )

    def test_names_its_seed_once(self):
        # ClickHouse inlines a CTE at each reference: one reference, one scan
        # of the seed's spans arm.
        sql = self.single()
        self.assertEqual(sql.count("eu_remap_seed"), 1)
        self.assertEqual(sql.count("end_user_id_remap FINAL"), 2)
        self.assertNotIn("OVER (", sql)
        self.assertNotIn("UNION ALL", sql)

    def test_differs_from_the_seeded_map_only_in_its_touched_group_read(self):
        # The outer read and both aggregations are the seeded map's, byte for
        # byte; only the inner read that finds the touched groups changed.
        seeded = seeded_survivor_map_subquery(
            "end_user_id_remap",
            seed_cte="eu_remap_seed",
            seed_column="seed_end_user_id",
        )
        head = "WHERE new_id IN (SELECT new_id FROM end_user_id_remap FINAL "
        tail = " GROUP BY new_id) GROUP BY any_id"
        self.assertEqual(self.single().split(head)[0], seeded.split(head)[0])
        self.assertTrue(self.single().endswith(tail) and seeded.endswith(tail))

    def test_exact_text(self):
        self.assertEqual(
            self.single(),
            "SELECT any_id, min(survivor_id) AS survivor_id FROM ("
            "SELECT arrayJoin(arrayDistinct(arrayConcat(groupArray(old_id), "
            "[new_id]))) AS any_id, argMin(old_id, toString(old_id)) AS survivor_id "
            "FROM end_user_id_remap FINAL "
            "WHERE new_id IN (SELECT new_id FROM end_user_id_remap FINAL "
            "ARRAY JOIN [old_id, new_id] AS seed_probe_id "
            "WHERE seed_probe_id IN (SELECT seed_end_user_id FROM eu_remap_seed)) "
            "GROUP BY new_id) GROUP BY any_id",
        )

    def test_bad_seed_names_raise(self):
        for bad in ("", "eu-remap-seed", "seed; DROP", "two words", "seed)", "a.b"):
            with self.subTest(seed_cte=bad), self.assertRaises(ValueError):
                self.single(seed_cte=bad)
            with self.subTest(seed_column=bad), self.assertRaises(ValueError):
                self.single(seed_column=bad)


class EmptySurvivorMapTests(unittest.TestCase):
    def test_typed_and_empty(self):
        # No parameter array: an empty one would bind as Array(Nothing).
        self.assertEqual(
            empty_survivor_map_subquery(),
            "SELECT any_id, any_id AS survivor_id "
            "FROM (SELECT arrayJoin(CAST([], 'Array(UUID)')) AS any_id)",
        )
        self.assertNotIn("%(", empty_survivor_map_subquery())


if __name__ == "__main__":
    unittest.main()
