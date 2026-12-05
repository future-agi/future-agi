"""Focused real-server regressions; single node, not proof of live 3x2 behaviour."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import _ch_test_owned_database, _open_ch_test_http_client
from tracer.services.clickhouse.v2 import cluster_apply as apply
from tracer.services.clickhouse.v2 import cluster_migrate as migrate
from tracer.services.clickhouse.v2 import cluster_schema as schema

pytestmark = pytest.mark.integration
PREFIX = "test_urgent_cluster_patch_r3_"
FIXTURES = Path(__file__).parent / "fixtures" / "cluster_metrics_43d15fe7"


@pytest.mark.parametrize("already_receipted", [False, True])
def test_compiled_view_upgrades_refresh_projection_and_preserve_receipts(
    tmp_path, monkeypatch, already_receipted
):
    with _ch_test_owned_database(PREFIX + "views_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            baseline = tmp_path / "baseline"
            baseline.mkdir()
            (baseline / "001.sql").write_text(
                "CREATE TABLE IF NOT EXISTS tracer_eval_logger_v2 (id UUID) ENGINE=MergeTree ORDER BY id;"
            )
            topology = schema.ClusterTopology(
                database,
                "default",
                "/test_urgent_cluster_patch_views",
                shards=1,
                replicas=2,
                insert_quorum=1,
            )
            steps = schema.native_plan(
                topology, baseline_dir=baseline, schema_dir=FIXTURES
            )
            # The test server's built-in cluster has ONE node. Execute the real
            # compiler/apply/ledger code on that node; only the production 2+
            # replica preflight is bypassed. Hosted acceptance owns that proof.
            one = SimpleNamespace(
                **{**vars(topology), "replicas": 1},
                on_cluster=topology.on_cluster,
                identity=topology.identity,
            )
            monkeypatch.setattr(apply, "preflight", lambda *a, **k: 1)
            # Receipt inserts deliberately require quorum="auto". A singleton
            # ledger timed out on the pinned server (code 319), so provide a
            # second real table replica on this SAME server, as the replication
            # health tests do. Do not lower the production receipt quorum. This
            # proves receipts/replication, not separate-node availability.
            client.command(
                f"CREATE TABLE {database}.receipt_peer "
                "(identity String, step String, sha256 FixedString(64), applied_at DateTime64(6) DEFAULT now64(6)) "
                f"ENGINE = ReplicatedMergeTree('{topology.keeper_prefix}/{database}/schema-ledger', 'test-peer') "
                "ORDER BY (identity, step, applied_at)"
            )
            before = [s for s in steps if s.key.startswith(("001/", "028_"))]
            through29 = [s for s in steps if not s.key.startswith("030_")]
            repair = next(s for s in steps if s.key.startswith("030_"))
            assert apply.apply_plan(client, one, before) == len(before)

            def columns():
                return {
                    r[0]
                    for r in client.query(
                        f"DESCRIBE TABLE {database}.derived_metrics"
                    ).result_rows
                }

            assert "ci_low" not in columns()
            assert apply.apply_plan(client, one, through29) == len(through29) - len(
                before
            )
            assert {"ci_low", "ci_high", "ci_status", "effective_n"} <= columns()
            if already_receipted:
                # Reproduce a historical 029 receipt with a stale view on a node.
                client.command(
                    f"CREATE OR REPLACE VIEW {database}.derived_metrics AS SELECT result_id FROM {database}.derived_metric_results"
                )
                assert "ci_low" not in columns()
            receipts = client.query(
                f"SELECT step,sha256 FROM {database}.cluster_schema_versions ORDER BY step"
            ).result_rows
            real_command = client.command

            def fail(sql, **kwargs):
                if sql == repair.sql:
                    raise RuntimeError("injected replacement failure")
                return real_command(sql, **kwargs)

            monkeypatch.setattr(client, "command", fail)
            with pytest.raises(RuntimeError, match="injected replacement failure"):
                apply.apply_plan(client, one, steps)
            assert (
                client.query(
                    f"SELECT step,sha256 FROM {database}.cluster_schema_versions ORDER BY step"
                ).result_rows
                == receipts
            )
            monkeypatch.setattr(client, "command", real_command)
            assert apply.apply_plan(client, one, steps) == 1
            assert {"ci_low", "ci_high", "ci_status", "effective_n"} <= columns()
            assert apply.apply_plan(client, one, steps) == 0
            after = client.query(
                f"SELECT step,sha256 FROM {database}.cluster_schema_versions ORDER BY step"
            ).result_rows
            assert after[:-1] == receipts
            assert after[-1][0] == repair.key
            client.command(f"SYSTEM SYNC REPLICA {database}.receipt_peer")
            assert (
                client.query(
                    f"SELECT step,sha256 FROM {database}.receipt_peer ORDER BY step"
                ).result_rows
                == after
            )
        finally:
            client.close()


def test_source_merge_between_checkpoint_and_restart_keeps_chunks(
    tmp_path, monkeypatch
):
    with _ch_test_owned_database(PREFIX + "resume_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            # Tiny real RMT+MV fixture: two identities with old/new versions in
            # separate parts. No expensive application projections or indexes.
            for name in ("src", "dst"):
                client.command(
                    f"CREATE TABLE {database}.{name} (id UInt64, version UInt64) ENGINE=ReplacingMergeTree(version) ORDER BY id"
                )
            client.command(
                f"CREATE TABLE {database}.counts (n UInt64) ENGINE=SummingMergeTree ORDER BY tuple()"
            )
            client.command(
                f"CREATE MATERIALIZED VIEW {database}.mv TO {database}.counts AS SELECT count() AS n FROM {database}.dst"
            )
            client.command(f"SYSTEM STOP MERGES {database}.src")
            # Select two keys in different buckets deterministically.
            ids = client.query(
                "SELECT min(number), modulo(cityHash64(number),2) AS b FROM numbers(100) GROUP BY b ORDER BY b"
            ).result_rows
            for version in (1, 2):
                client.insert(
                    f"{database}.src",
                    [[r[0], version] for r in ids],
                    column_names=["id", "version"],
                )
            assert client.query(f"SELECT count() FROM {database}.src").first_row[0] == 4
            source_spec = migrate.TableSpec(
                "src", ("id", "version"), "id", "latest", "version", None, None, True
            )
            plan = migrate.MigrationPlan(
                database, database, 24, 1, tables={"src": source_spec}
            )
            reader = migrate.ReadOnlySource(client)
            plan.windows = migrate.discover(reader, plan)
            assert plan.windows[0].buckets == 2

            # Route only the target relation to dst. Source SQL, latest selection,
            # fingerprints, checkpoint and backfill remain production code.
            class Target:
                def query(self, sql, **kwargs):
                    return client.query(
                        sql.replace(f"{database}.`src`", f"{database}.`dst`"), **kwargs
                    )

                def raw_insert(self, table, **kwargs):
                    return client.raw_insert(f"{database}.dst", **kwargs)

            target = Target()
            monkeypatch.setattr(migrate, "reload_dictionaries", lambda *a, **k: [])
            actual = migrate.durable_raw_insert
            calls = []

            def fail_second(*a, **kw):
                calls.append(1)
                if len(calls) == 2:
                    raise RuntimeError("interrupt after checkpoint")
                return actual(*a, **kw)

            monkeypatch.setattr(migrate, "durable_raw_insert", fail_second)
            path = tmp_path / "resume.jsonl"
            with pytest.raises(RuntimeError, match="interrupt after checkpoint"):
                migrate.backfill(
                    reader,
                    target,
                    plan,
                    migrate.Checkpoint(path, plan.identity),
                    log=lambda _: None,
                )
            assert len(migrate.Checkpoint(path, plan.identity).done) == 1
            client.command(f"SYSTEM START MERGES {database}.src")
            client.command(f"OPTIMIZE TABLE {database}.src FINAL")
            assert client.query(f"SELECT count() FROM {database}.src").first_row[0] == 2
            restarted = migrate.MigrationPlan(
                database, database, 24, 1, tables={"src": source_spec}
            )
            restarted.windows = migrate.discover(reader, restarted)
            assert restarted.windows == plan.windows
            assert restarted.identity == plan.identity
            monkeypatch.setattr(migrate, "durable_raw_insert", actual)
            stats = migrate.backfill(
                reader,
                target,
                restarted,
                migrate.Checkpoint(path, restarted.identity),
                log=lambda _: None,
            )
            assert stats["skipped_done"] == 1 and stats["inserted_chunks"] == 1
            assert (
                client.query(f"SELECT sum(n) FROM {database}.counts").first_row[0] == 2
            )
            assert all(eq for *_, eq in migrate.reconcile(reader, target, restarted))
        finally:
            client.close()


@pytest.mark.parametrize(
    "layout", ["missing", "empty", "unrelated", "incomplete", "supported_empty"]
)
def test_source_schema_validation_on_real_metadata(layout):
    with _ch_test_owned_database(PREFIX + "source_") as database:
        client = _open_ch_test_http_client(database=database)
        try:
            db = database + "_missing" if layout == "missing" else database
            if layout in ("unrelated", "incomplete"):
                table = "unrelated" if layout == "unrelated" else "traces"
                client.command(
                    f"CREATE TABLE {database}.{table} (id UInt64) ENGINE=MergeTree ORDER BY id"
                )
            if layout == "supported_empty":
                client.command(
                    f"CREATE TABLE {database}.end_user_id_remap (old_id UUID,new_id UUID,version UInt64) ENGINE=ReplacingMergeTree(version) ORDER BY old_id"
                )
            kwargs = {
                "steps": schema.native_plan(
                    schema.ClusterTopology(database, "default", "/unused")
                ),
                "source_database": db,
                "target_database": database,
            }
            if layout == "supported_empty":
                # A distinct target: copying a database onto itself is refused.
                with _ch_test_owned_database(PREFIX + "target_") as target:
                    client.command(
                        f"CREATE TABLE {target}.end_user_id_remap (old_id UUID,new_id UUID,version UInt64) ENGINE=ReplacingMergeTree(version) ORDER BY old_id"
                    )
                    plan = migrate.build_plan(
                        migrate.ReadOnlySource(client),
                        client,
                        **{**kwargs, "target_database": target},
                        tables=["end_user_id_remap"],
                    )
                    assert set(plan.tables) == {"end_user_id_remap"}
                    assert plan.windows == []
                    with pytest.raises(
                        migrate.MigrationError, match="same physical storage"
                    ):
                        migrate.build_plan(
                            migrate.ReadOnlySource(client),
                            client,
                            **kwargs,
                            tables=["end_user_id_remap"],
                        )
            else:
                with pytest.raises(
                    migrate.MigrationError, match="source database|required source"
                ):
                    migrate.build_plan(migrate.ReadOnlySource(client), client, **kwargs)
        finally:
            client.close()
