"""Service-free checks of the hosted acceptance proof helpers (no Docker)."""

import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import acceptance  # noqa: E402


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

    def test_every_new_proof_is_required_by_the_hosted_gate(self):
        workflow = (HERE.parents[2] / ".github/workflows/clickhouse-cluster-ci.yml").read_text()
        for flag in (
            "session_user_merged_groups",
            "user_rollup_trace_uniq",
            "rmt_replacement_all_identity_tables",
            "dictionary_named_collection",
            "ddl_queue_secret_free",
            "post_recovery_convergence",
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
        ):
            self.assertIn(f"'{flag}'", workflow, flag)
        # Every native identity table and every CDC mirror must be proven.
        self.assertIn("NATIVE_IDENTITY_TABLES", workflow)
        self.assertIn("evidence['cdc_tables']", workflow)


if __name__ == "__main__":
    unittest.main()
