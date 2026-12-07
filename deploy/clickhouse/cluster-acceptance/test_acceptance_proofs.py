"""Service-free checks of the hosted acceptance proof helpers (no Docker)."""

import sys
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import acceptance  # noqa: E402


class _Result:
    def __init__(self, rows):
        self.result_rows = rows

    @property
    def first_row(self):
        return self.result_rows[0]


class FakeShardedCluster:
    """Three shards; answers the cross-shard proof queries from inserted rows.

    Routing mirrors the schema (project, trace). ``merge=False`` returns one
    partial row per shard and group, as a Distributed GROUP BY would without
    the coordinator merge; ``rollup_factor`` multiplies rollup states.
    """

    def __init__(self, merge=True, rollup_factor=1):
        self.merge, self.rollup_factor = merge, rollup_factor
        self.rows, self.commands = [], []

    def insert(self, table, rows, column_names):
        assert table == "acceptance_v1.spans", table
        self.rows += [dict(zip(column_names, row)) for row in rows]

    def command(self, sql):
        self.commands.append(sql)

    @staticmethod
    def _shard(row):
        return uuid.UUID(row["trace_id"]).int % 3 + 1

    def _groups(self, column, factor=1, traces=False):
        per_shard = {}
        for row in self.rows:
            entry = per_shard.setdefault((row[column], self._shard(row)), [0, set()])
            entry[0] += factor
            entry[1].add(row["trace_id"])
        if not self.merge:
            return [
                (key, n, len(t)) if traces else (key, n)
                for (key, _), (n, t) in sorted(per_shard.items())
            ]
        totals = {}
        for (key, _), (n, t) in per_shard.items():
            entry = totals.setdefault(key, [0, set()])
            entry[0] += n
            entry[1] |= t
        return [
            (key, n, len(t)) if traces else (key, n) for key, (n, t) in totals.items()
        ]

    def min_shards_per_group(self, column="trace_session_id"):
        shards = {}
        for row in self.rows:
            shards.setdefault(row[column], set()).add(self._shard(row))
        return min(len(s) for s in shards.values())

    def query(self, sql, parameters=None):
        if "uniqExact(_shard_num)" in sql:
            column = "end_user_id" if "span_user_rollup" in sql else "trace_session_id"
            return _Result([(self.min_shards_per_group(column),)])
        if "spans_per_session" in sql:
            return _Result(self._groups("trace_session_id", self.rollup_factor))
        if "span_user_rollup" in sql:
            return _Result(self._groups("end_user_id", self.rollup_factor, traces=True))
        if "GROUP BY trace_session_id" in sql:
            return _Result(self._groups("trace_session_id"))
        if "GROUP BY end_user_id" in sql:
            return _Result(self._groups("end_user_id"))
        raise AssertionError(f"unexpected proof query: {sql}")


class Replica:
    """One replica after recovery: copies of the quorum=1 row, rollup states."""

    def __init__(self, copies, session_state, user_state):
        self.copies, self.states = copies, (session_state, user_state)
        self.log = []

    def command(self, sql):
        self.log.append(sql)

    def query(self, sql, parameters=None):
        self.log.append(sql)
        if "spans_local " in sql:
            return _Result([("id", "trace", "session", "user")] * self.copies)
        if "spans_per_session_local" in sql:
            return _Result([("session", self.states[0])])
        if "span_user_rollup_local" in sql:
            return _Result([("user", self.states[1])])
        raise AssertionError(f"unexpected proof query: {sql}")


class ProofHelperTests(unittest.TestCase):
    def test_engine_arguments_skip_quoted_commas(self):
        args = acceptance._engine_arguments(
            "ReplicatedReplacingMergeTree('/a/b,{shard}/t_local', '{replica}', _version, is_deleted) "
            "PARTITION BY toDate(start_time) ORDER BY (a, b)"
        )
        self.assertEqual(args, ["'/a/b,{shard}/t_local'", "'{replica}'", "_version", "is_deleted"])

    def test_replacement_uses_identity_columns_and_a_tombstone(self):
        columns = [
            ("project_id", "UUID"),
            ("id", "UUID"),
            ("created_at", "DateTime64(6, 'UTC')"),
            ("name", "Nullable(String)"),
            ("_version", "UInt64"),
            ("is_deleted", "UInt8"),
        ]
        statements, identity = acceptance.replacement_statements(
            "traces", columns, "project_id, id", "_version", "is_deleted"
        )
        self.assertEqual(len(statements), 3)
        self.assertIn("(project_id, id, _version)", statements[0])
        self.assertIn("CAST(2 AS UInt64)", statements[1])
        self.assertIn("is_deleted", statements[2])
        self.assertEqual(
            identity,
            "project_id = CAST(defaultValueOfTypeName('UUID') AS UUID) AND "
            "id = CAST(defaultValueOfTypeName('UUID') AS UUID)",
        )
        self.assertNotIn("name", statements[0])

    def test_nullable_identity_columns_get_a_non_null_value(self):
        # tracer_eval_logger_v2 orders by a Nullable(UUID): NULL = NULL never
        # matches, so the identity must use a concrete value of the base type.
        columns = [
            ("custom_eval_config_id", "Nullable(UUID)"),
            ("created_at", "DateTime64(6, 'UTC')"),
            ("id", "UUID"),
            ("label", "LowCardinality(Nullable(String))"),
            ("_version", "UInt64"),
            ("is_deleted", "UInt8"),
        ]
        _, identity = acceptance.replacement_statements(
            "tracer_eval_logger_v2",
            columns,
            "custom_eval_config_id, created_at, id, label",
            "_version",
            "is_deleted",
        )
        self.assertIn(
            "custom_eval_config_id = CAST(defaultValueOfTypeName('UUID') AS Nullable(UUID))",
            identity,
        )
        self.assertIn(
            "label = CAST('00000000-0000-0000-0000-000000000000' AS LowCardinality(Nullable(String)))",
            identity,
        )
        self.assertNotIn("defaultValueOfTypeName('Nullable", identity)
        self.assertEqual(acceptance._base_type("Nullable(LowCardinality(String))"), "String")

    def test_ddl_queue_scan_rejects_secrets_and_unbound_dictionaries(self):
        secret = "f" * 48
        good = [
            ("query-0000000001", "version: 5\nquery: CREATE DICTIONARY IF NOT EXISTS d.x SOURCE(CLICKHOUSE(NAME futureagi_dictionary_source DB 'd' TABLE 't'))\n"),
            ("query-0000000002", "version: 5\nquery: CREATE USER IF NOT EXISTS u IDENTIFIED WITH sha256_hash BY 'ab' SALT 'cd' HOST ANY\n"),
            ("shared", ""),
        ]
        self.assertEqual(acceptance.ddl_queue_problems(good, secret), [])
        leaked = good + [
            ("query-0000000003", f"query: CREATE DICTIONARY d.y SOURCE(CLICKHOUSE(USER 'default' PASSWORD '{secret}' TABLE 't'))")
        ]
        problems = acceptance.ddl_queue_problems(leaked, secret)
        self.assertIn("a replicated DDL entry carries the server password", problems)
        self.assertIn("a replicated dictionary is not bound to the named collection", problems)
        plaintext = good + [
            ("query-0000000004", "query: ALTER USER u IDENTIFIED WITH sha256_password BY 'x'")
        ]
        self.assertIn(
            "a replicated login is not created from a salted digest",
            acceptance.ddl_queue_problems(plaintext, secret),
        )
        self.assertTrue(acceptance.ddl_queue_problems([], secret))

    def test_replacement_proof_requires_every_listed_table(self):
        class Admin:
            def query(self, sql, parameters=None):
                class Result:
                    result_rows = []
                return Result()

        with self.assertRaises(AssertionError):
            acceptance.prove_rmt_replacement(Admin(), {"spans"})

    def test_replacement_refuses_a_version_inside_the_identity(self):
        with self.assertRaises(AssertionError):
            acceptance.replacement_statements("t", [("v", "UInt64")], "v", "v", None)

    def test_cross_shard_dataset_spreads_sessions_and_users_over_traces(self):
        project, sessions, users, rows = acceptance.cross_shard_dataset("stamp")
        self.assertEqual(len({row[2] for row in rows}), len(rows))  # one trace per span
        self.assertEqual({row[3] for row in rows}, set(sessions))
        self.assertEqual({row[4] for row in rows}, set(users))
        self.assertEqual(len(rows) % len(sessions), 0)
        self.assertEqual(len(rows) % len(users), 0)

    def test_cross_shard_groups_pass_only_when_shards_are_merged(self):
        merged = FakeShardedCluster()
        evidence = acceptance.prove_cross_shard_groups(merged, [merged, merged], "stamp")
        self.assertEqual(
            evidence, {"session_user_merged_groups": True, "user_rollup_trace_uniq": True}
        )
        # Every replica is synced for the raw table and both rollups first.
        synced = [sql for sql in merged.commands if sql.startswith("SYSTEM SYNC REPLICA")]
        for table in ("spans_local", "spans_per_session_local", "span_user_rollup_local"):
            self.assertEqual(sum(sql.endswith("." + table) for sql in synced), 2, table)
        self.assertGreaterEqual(merged.min_shards_per_group(), 2)
        # Shards answering a GROUP BY unmerged (local concatenation) must fail,
        # even though every per-shard row is individually correct.
        with self.assertRaises(AssertionError):
            unmerged = FakeShardedCluster(merge=False)
            acceptance.prove_cross_shard_groups(unmerged, [unmerged], "stamp")
        # A rollup that double-counts (e.g. an MV fired once per replica).
        with self.assertRaises(AssertionError):
            doubled = FakeShardedCluster(rollup_factor=2)
            acceptance.prove_cross_shard_groups(doubled, [doubled], "stamp")

    def test_recovery_convergence_requires_exact_input_contribution_on_both_replicas(self):
        row = ["id", "project", "trace", "session", "user"]
        good = [Replica(1, 1, 1), Replica(1, 1, 1)]
        self.assertEqual(
            acceptance.prove_recovery_convergence(good + [Replica(0, 0, 0)], row, ["id"]),
            {"post_recovery_convergence": True},
        )
        for replica in good:
            # Synced before any read, for the raw table and both rollups.
            self.assertEqual(
                replica.log[:3],
                [
                    "SYSTEM SYNC REPLICA acceptance_v1.spans_local",
                    "SYSTEM SYNC REPLICA acceptance_v1.spans_per_session_local",
                    "SYSTEM SYNC REPLICA acceptance_v1.span_user_rollup_local",
                ],
            )
        for broken in (
            [Replica(1, 0, 0), Replica(1, 0, 0)],  # both missed it
            [Replica(1, 2, 2), Replica(1, 2, 2)],  # both doubled it
            [Replica(1, 1, 1), Replica(0, 1, 1)],  # quorum=1 row never replicated
            [Replica(1, 1, 1), Replica(1, 0, 1)],  # session rollup diverged
            [Replica(1, 1, 1), Replica(1, 1, 2)],  # user rollup diverged
        ):
            with self.assertRaises(AssertionError):
                acceptance.prove_recovery_convergence(broken, row, ["id"])

    def test_each_live_coordinator_must_have_no_pending_or_broken_files(self):
        from unittest.mock import Mock

        for files in ((0, 2), (1, 0)):
            healthy, unhealthy = Mock(), Mock()
            healthy.query.return_value = _Result([(0, 0)])
            unhealthy.query.return_value = _Result([files])
            with self.assertRaises(AssertionError):
                acceptance.check_distribution_files([healthy, unhealthy])
            self.assertIn("sum(broken_data_files)", unhealthy.query.call_args.args[0])

    def test_bundled_outage_ack_requires_foreground_profile_and_physical_row(self):
        from unittest.mock import Mock

        for profile, copies, queued, passes in (
            ((1, 1, 0), 1, 0, True), ((2, 1, 0), 1, 0, False),
            ((1, 0, 0), 1, 0, False), ((1, 1, 1), 1, 0, False),
            ((1, 1, 0), 0, 0, False), ((1, 1, 0), 1, 1, False),
        ):
            with self.subTest(profile=profile, copies=copies, queued=queued):
                router, survivor = Mock(), Mock()
                router.query.side_effect = [_Result([profile]), _Result([(queued,)])]
                survivor.query.return_value = _Result([(copies,)])
                if passes:
                    acceptance.prove_bundled_outage_insert(router, survivor, ["new"], ["id"])
                    router.insert.assert_called_once_with("acceptance_v1.spans", [["new"]], column_names=["id"])
                else:
                    with self.assertRaises(AssertionError):
                        acceptance.prove_bundled_outage_insert(router, survivor, ["new"], ["id"])

    def test_every_new_proof_is_required_by_the_hosted_gate(self):
        workflow = (HERE.parents[2] / ".github/workflows/clickhouse-cluster-ci.yml").read_text()
        for flag in (
            "session_user_merged_groups",
            "user_rollup_trace_uniq",
            "rmt_replacement_all_identity_tables",
            "dictionary_named_collection",
            "ddl_queue_secret_free",
            "post_recovery_convergence",
            "bundled_default_write_during_replica_loss",
            "collector_bundled_storage_confirmed", "backend_bundled_storage_confirmed",
            "collector_strict_unconfirmed", "backend_strict_unconfirmed",
            "fault_rollups_exact_on_survivor_and_recovered", "no_pending_or_broken_files",
            # existing proofs stay required
            "schema_replay",
            "capture_update_delete",
            "observed_catalog_bootstrap",
            "post_bootstrap_additive_upgrade",
            "local_mv_fanout",
            "eval_insert",
            "rmt_update",
            "curated_dimension_updates",
            "global_membership",
            "replica_loss",
            "strict_quorum_refused_unsafe_ack",
            "explicit_availability_mode",
            # runtime health (ch25_cluster_health library)
            "cluster_health_baseline",
            "health_detected_replica_loss",
            "cluster_health_after_recovery",
        ):
            self.assertIn(f"'{flag}'", workflow, flag)
        # Every native identity table and every CDC mirror must be proven.
        self.assertIn("NATIVE_IDENTITY_TABLES", workflow)
        self.assertIn("evidence['cdc_tables']", workflow)
        self.assertIn("evidence['health_detection_seconds'] <= 60", workflow)


# ---------------------------------------------------------------------------
# Runtime health proofs against a fake 3x2 that answers the REAL health SQL.
# Needs the backend import root (the hosted job runs this file with the
# backend venv); the health library itself is imported, not mocked.
# ---------------------------------------------------------------------------

sys.path.insert(0, str(HERE.parents[2] / "futureagi"))


class FakeHealthCluster:
    """A 3x2 'acceptance' cluster answering the exact health statements.

    ``down`` holds stopped (shard, replica) slots: they never answer
    clusterAllReplicas and their shard peers report one inactive replica.
    ``readonly_polls`` keeps one replica read-only for that many polls.
    """

    def __init__(self, down=(), readonly_polls=0, disk_free_pct=50):
        from tracer.services.clickhouse.v2 import cluster_health

        self.health = cluster_health
        self.statements = {sql: name for name, sql in cluster_health._sql("acceptance").items()}
        self.down, self.readonly_polls, self.disk = set(down), readonly_polls, disk_free_pct
        self.settings = []
        self.polls = 0

    def hosts(self):
        return [
            (f"ch{s}{r}", s, r)
            for s in (1, 2, 3)
            for r in (1, 2)
            if (s, r) not in self.down
        ]

    def query(self, sql, parameters=None, settings=None):
        self.settings.append(settings)
        if "cluster_schema_versions" in sql:
            return _Result([["identity", "v1/spans_local", "sum"]])
        section = self.statements.get(sql)
        if section is None:
            raise AssertionError(f"unexpected health statement: {sql}")
        if section == "expected":
            self.polls += 1
            return _Result([[s, r, f"ch{s}{r}", 0] for s in (1, 2, 3) for r in (1, 2)])
        up = self.hosts()
        rows = {
            "answered": [[h, s, r, "25.3.14.14", "UTC", 60] for h, s, r in up],
            "parts": [[h, "spans_local", 3, 2, 30, 4096] for h, _, _ in up],
            "merge_tree_settings": [
                [h, name, value]
                for h, _, _ in up
                for name, value in (("parts_to_delay_insert", "1000"), ("parts_to_throw_insert", "3000"))
            ],
            "replicas": [
                [
                    h,
                    "spans_local",
                    int(self.polls <= self.readonly_polls and (s, r) == (2, 1)),
                    0,
                    0,
                    0,
                    0,
                    2,
                    2 - sum((s, peer) in self.down for peer in (1, 2)),
                    0,
                ]
                for h, s, r in up
            ]
            # The schema receipt ledger: one replication group over all 6 nodes.
            + [
                [h, "cluster_schema_versions", 0, 0, 0, 0, 0, 6, 6 - len(self.down), 0]
                for h, _, _ in up
            ],
            "keeper": [[h, "default", 0] for h, _, _ in up],
            "keeper_read": [[4]],
            "events": [],
            "metrics": [[h, 0] for h, _, _ in up],
            "distribution": [],
            "ddl": [],
            "disks": [[h, "default", self.disk, 100] for h, _, _ in up],
            "routing": [
                [
                    "spans",
                    (
                        "Distributed('acceptance', 'acceptance_v1', 'spans_local', "
                        "cityHash64(project_id, trace_id))"
                    ),
                ]
            ],
        }
        return _Result(rows[section])


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class HealthProofTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock

        from tracer.services.clickhouse.v2 import cluster_apply, cluster_health

        self.topology = type(
            "Topology",
            (),
            {
                "database": "acceptance_v1",
                "cluster": "acceptance",
                "shards": 3,
                "replicas": 2,
                "identity": "identity",
            },
        )()
        step = type("Step", (), {"key": "v1/spans_local", "checksum": "sum"})()
        self.steps = [step]
        # The live engine verifier is proven elsewhere; here it passes.
        patches = [
            mock.patch.object(cluster_apply, "verify", lambda *a, **k: None),
            # No 1 s counter sampling in unit tests (real check_health otherwise).
            mock.patch.object(
                acceptance,
                "health_report",
                lambda client, topology, steps=None, sample_seconds=0: cluster_health.check_health(
                    client, topology, steps=steps, sample_seconds=0
                ),
            ),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.clock = _Clock()
        self.wait = {"clock": self.clock, "sleep": self.clock.sleep, "interval_s": 2}

    def test_baseline_and_recovery_require_every_condition_healthy(self):
        cluster = FakeHealthCluster()
        self.assertEqual(
            acceptance.prove_health_baseline(cluster, self.topology, self.steps, **self.wait),
            {"cluster_health_baseline": True, "health_baseline_seconds": 0.0},
        )
        evidence = acceptance.prove_health_after_recovery(
            cluster, self.topology, self.steps, **self.wait
        )
        self.assertTrue(evidence["cluster_health_after_recovery"])
        self.assertEqual(set(evidence["health_conditions"].values()), {"ok"})
        # Read-only statements only, unreachable nodes skipped (not fatal).
        self.assertTrue(all(s["readonly"] == 2 for s in cluster.settings))

    def test_recovery_waits_for_a_transient_readonly_replica(self):
        cluster = FakeHealthCluster(readonly_polls=3)
        evidence = acceptance.prove_health_after_recovery(
            cluster, self.topology, self.steps, **self.wait
        )
        self.assertEqual(evidence["health_recovery_seconds"], 6.0)  # three 2 s polls

    def test_recovery_fails_while_a_problem_persists(self):
        for cluster in (
            FakeHealthCluster(readonly_polls=10**6),  # replica never leaves read-only
            FakeHealthCluster(down={(1, 1)}),  # replica never returns
            FakeHealthCluster(disk_free_pct=5),  # critical disk is never waived
        ):
            with self.assertRaises(AssertionError):
                acceptance.prove_health_after_recovery(
                    cluster, self.topology, self.steps, deadline_s=10, **self.wait
                )

    def test_an_unchecked_condition_is_not_healthy(self):
        with self.assertRaisesRegex(AssertionError, "schema_drift not checked"):
            acceptance.prove_health_after_recovery(
                FakeHealthCluster(), self.topology, None, deadline_s=0, **self.wait
            )

    def test_runner_disk_warnings_are_recorded_not_waived_silently(self):
        evidence = acceptance.prove_health_after_recovery(
            FakeHealthCluster(disk_free_pct=15), self.topology, self.steps, **self.wait
        )
        self.assertEqual(evidence["health_conditions"]["disk_free"], "warning")
        self.assertEqual(len(evidence["health_environment_findings"]), 6)

    def test_replica_loss_is_detected_and_timed(self):
        cluster = FakeHealthCluster(down={(1, 1)})
        evidence = acceptance.prove_health_detects_replica_loss(
            cluster, self.topology, (1, 1), **self.wait
        )
        self.assertTrue(evidence["health_detected_replica_loss"])
        self.assertEqual(evidence["health_detection_seconds"], 0.0)
        self.assertIn("node_unreachable", evidence["health_detection_conditions"])
        self.assertIn("replica_inactive", evidence["health_detection_conditions"])

    def test_detection_does_not_pass_on_a_healthy_or_wrong_shard(self):
        for cluster, stopped in (
            (FakeHealthCluster(), (1, 1)),  # nothing is down
            (FakeHealthCluster(down={(2, 1)}), (1, 1)),  # another node is down
        ):
            with self.assertRaises(AssertionError):
                acceptance.prove_health_detects_replica_loss(
                    cluster, self.topology, stopped, deadline_s=6, **self.wait
                )


if __name__ == "__main__":
    unittest.main()
