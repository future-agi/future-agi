"""Plan, copy, reconcile and cut-over-check a move into the cluster database.

    python manage.py ch25_cluster_migrate --source-host OLD --source-database DB   # --plan (default)
    python manage.py ch25_cluster_migrate ... --backfill --checkpoint FILE
    python manage.py ch25_cluster_migrate ... --reconcile
    python manage.py ch25_cluster_migrate ... --cutover-check --checkpoint FILE --watermark ISO
    python manage.py ch25_cluster_migrate ... --rollback-plan [--watermark ISO]

The target is this process's own ClickHouse configuration (``CH25_*`` / the
cluster env). The source password is read from the environment variable named
by ``--source-password-env``; it is never accepted on the command line or
printed. Source statements are SELECT only (server-enforced ``readonly=2``).
No mode drops, truncates, alters or switches anything. See
docs/CLICKHOUSE_CLUSTER.rst, "Migration tooling".
"""

from __future__ import annotations

import os

from django.core.management.base import BaseCommand, CommandError

MODES = ("plan", "backfill", "reconcile", "cutover_check", "rollback_plan")


class Command(BaseCommand):
    help = "Non-destructive, resumable migration of native v2 tables into the cluster database."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument(
            "--plan", action="store_true", help="Read-only plan (default)."
        )
        mode.add_argument(
            "--backfill", action="store_true", help="Copy pending chunks."
        )
        mode.add_argument(
            "--reconcile", action="store_true", help="Compare counts/fingerprints."
        )
        mode.add_argument(
            "--cutover-check",
            action="store_true",
            help="Verify reconcile, watermark, endpoints and cluster health; switches nothing.",
        )
        mode.add_argument(
            "--rollback-plan", action="store_true", help="Print exact reversible steps."
        )
        parser.add_argument("--source-host", required=True)
        parser.add_argument(
            "--source-port", type=int, default=8123, help="Source HTTP port."
        )
        parser.add_argument("--source-user", default="default")
        parser.add_argument(
            "--source-password-env",
            default="CH_MIGRATION_SOURCE_PASSWORD",
            help="Name of the environment variable holding the source password.",
        )
        parser.add_argument("--source-database", required=True)
        parser.add_argument("--project-id", action="append", default=[])
        parser.add_argument("--table", action="append", default=[])
        parser.add_argument("--since", default=None, help="ISO-8601 lower bound (UTC).")
        parser.add_argument("--until", default=None, help="ISO-8601 upper bound (UTC).")
        parser.add_argument("--window-hours", type=int, default=24)
        parser.add_argument(
            "--batch-rows",
            type=int,
            default=10_000,
            help="Expected rows per copied bucket (one Native block held in memory).",
        )
        parser.add_argument("--checkpoint", default=None)
        parser.add_argument("--watermark", default=None)

    def handle(self, *args, **opts):
        from tracer.services.clickhouse.v2.cluster_commands import quiet_driver_errors

        with quiet_driver_errors():
            return self._handle(*args, **opts)

    def _handle(self, *args, **opts):
        import clickhouse_connect

        from tracer.services.clickhouse.v2.cluster_commands import (
            TRANSPORT_ERRORS,
            close_operator_client,
        )

        from tracer.services.clickhouse.v2 import cluster_migrate as migrate
        from tracer.services.clickhouse.v2 import get_v2_config
        from tracer.services.clickhouse.v2.cluster_runtime import cluster_enabled
        from tracer.services.clickhouse.v2.cluster_schema import (
            ClusterTopology,
            native_plan,
        )

        mode = next((name for name in MODES[1:] if opts[name]), "plan")
        cfg = get_v2_config()
        target_endpoint = (cfg["host"], cfg["database"])
        source_endpoint = (opts["source_host"], opts["source_database"])
        if (opts["source_host"], int(opts["source_port"]), opts["source_database"]) == (
            cfg["host"],
            int(cfg["http_port"]),
            cfg["database"],
        ):
            raise CommandError("source and target are the same database")
        if mode == "backfill":
            from model_hub.apps import explicit_management_mutation_authorized

            if not explicit_management_mutation_authorized(
                ["manage.py", "ch25_cluster_migrate"]
            ):
                raise CommandError(
                    "--backfill requires an authorized operator process (it writes the target)"
                )
        if mode in {"backfill", "cutover_check"} and not opts["checkpoint"]:
            raise CommandError(f"--{mode.replace('_', '-')} requires --checkpoint")
        if mode == "cutover_check" and opts["watermark"] is None:
            raise CommandError("--cutover-check requires --watermark")
        if mode == "cutover_check" and not cluster_enabled():
            raise CommandError(
                "--cutover-check verifies a cluster target; CH_CLUSTER_ENABLED is off"
            )
        try:
            # The packaged plan supplies the table list and MV layout; a
            # non-cluster (staging) target only needs a placeholder topology.
            topology = (
                ClusterTopology.from_env(cfg["database"])
                if cluster_enabled()
                else ClusterTopology(cfg["database"], "staging_target", "/staging")
            )
            steps = native_plan(topology)
            migrate.validate_plan_arguments(
                steps=steps,
                source_database=opts["source_database"],
                target_database=cfg["database"],
                window_hours=opts["window_hours"],
                batch_rows=opts["batch_rows"],
                since=opts["since"],
                until=opts["until"],
                tables=opts["table"] or None,
            )
            migrate.validate_timestamp(opts["watermark"], "watermark")
        except ValueError as exc:
            raise CommandError(str(exc)) from None

        source_raw = target = None
        unavailable = f"source {opts['source_host']}:{opts['source_port']}"
        try:
            source_raw = clickhouse_connect.get_client(
                host=opts["source_host"],
                port=opts["source_port"],
                username=opts["source_user"],
                password=os.environ.get(opts["source_password_env"], ""),
                send_receive_timeout=600,
                autogenerate_session_id=False,
            )
            unavailable = f"target {cfg['host']}:{cfg['http_port']}"
            target = clickhouse_connect.get_client(
                host=cfg["host"],
                port=cfg["http_port"],
                username=cfg["user"],
                password=cfg["password"] or "",
                send_receive_timeout=600,
                autogenerate_session_id=False,
            )
            unavailable = (
                f"source {opts['source_host']}:{opts['source_port']} or "
                f"target {cfg['host']}:{cfg['http_port']}"
            )
            source = migrate.ReadOnlySource(source_raw)
            # Validate the source and resolve optional-table exclusions before
            # declaring copy destinations. Planning is read-only; authorization
            # still precedes every target copy and cutover endorsement in _run.
            plan = migrate.build_plan(
                source,
                target,
                steps=steps,
                source_database=opts["source_database"],
                target_database=cfg["database"],
                window_hours=opts["window_hours"],
                batch_rows=opts["batch_rows"],
                projects=opts["project_id"],
                since=opts["since"],
                until=opts["until"],
                tables=opts["table"] or None,
            )
            if cluster_enabled() and mode in {"backfill", "cutover_check"}:
                from tracer.services.clickhouse.v2.cluster_apply import (
                    Principal,
                    http_session_factory,
                    preflight,
                )
                from tracer.services.clickhouse.v2.cluster_commands import (
                    application_principals,
                )

                preflight(
                    target,
                    topology,
                    principals=[
                        *application_principals(),
                        Principal(
                            "migration-writer",
                            cfg["user"],
                            cfg["password"] or "",
                            writes=True,
                            insert_destinations=tuple(
                                (topology.database, name) for name in plan.tables
                            ),
                        ),
                    ],
                    connect=http_session_factory(cfg["host"], cfg["http_port"]),
                )
            return self._run(
                mode,
                migrate,
                plan,
                source,
                target,
                topology,
                opts,
                source_endpoint,
                target_endpoint,
            )
        except TRANSPORT_ERRORS:
            raise CommandError(
                f"{unavailable} unavailable; migration plan, reconciliation, "
                "cutover and rollback safety were NOT checked. Check endpoint "
                "reachability and credentials, then retry."
            ) from None
        except migrate.MigrationError as exc:
            raise CommandError(str(exc)) from None
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        finally:
            for client in (source_raw, target):
                close_operator_client(client)

    def _run(
        self,
        mode,
        migrate,
        plan,
        source,
        target,
        topology,
        opts,
        source_endpoint,
        target_endpoint,
    ):
        out = self.stdout.write
        if mode == "plan":
            out(
                f"plan {plan.identity}: {plan.source_database} -> {plan.target_database}"
            )
            for name, spec in plan.tables.items():
                windows = [w for w in plan.windows if w.table == name]
                out(
                    f"  copy {name}: mode={spec.mode} key=({spec.sorting_key}) "
                    f"windows={len(windows)} rows={sum(w.rows for w in windows)} "
                    f"chunks={sum(w.buckets for w in windows)}"
                )
            for name, why in sorted(plan.excluded.items()):
                out(f"  skip {name}: {why}")
            out("read-only: nothing was written.")
            return
        if mode == "backfill":
            checkpoint = migrate.Checkpoint(opts["checkpoint"], plan.identity)
            stats = migrate.backfill(source, target, plan, checkpoint, log=out)
            out(f"backfill complete: {stats}")
            return
        if mode == "reconcile":
            results = migrate.reconcile(source, target, plan)
            bad = [r for r in results if not r[3]]
            for key, left, right, equal in results:
                if not equal:
                    out(f"  MISMATCH {key}: source={left} target={right}")
            out(f"reconcile: {len(results) - len(bad)}/{len(results)} window(s) equal")
            if bad:
                raise CommandError(f"{len(bad)} window(s) differ")
            return
        endpoints = _client_endpoints()
        if mode == "cutover_check":
            checkpoint = migrate.Checkpoint(opts["checkpoint"], plan.identity)
            ok, report = migrate.cutover_check(
                source,
                target,
                plan,
                checkpoint,
                watermark=opts["watermark"],
                endpoints=endpoints,
                topology=topology,
                source_endpoint=source_endpoint,
                target_endpoint=target_endpoint,
            )
            for line in report:
                out(f"  {line}")
            if not ok:
                raise CommandError("cutover check failed; nothing was switched")
            out("cutover check passed; nothing was switched.")
            return
        for line in migrate.rollback_plan(
            target,
            plan,
            watermark=opts["watermark"],
            endpoints=endpoints,
            source_endpoint=source_endpoint,
        ):
            out(line)


def _client_endpoints():
    """(host, database) of every ClickHouse client configured in this process."""
    from django.conf import settings

    from tracer.services.clickhouse.v2 import get_v2_config

    cfg = get_v2_config()
    legacy = getattr(settings, "CLICKHOUSE", {}) or {}
    endpoints = {
        "CH25 (v2 readers/writers)": (cfg["host"], cfg["database"]),
        "CLICKHOUSE (legacy client)": (
            legacy.get("CH_HOST"),
            legacy.get("CH_DATABASE"),
        ),
    }
    env = os.environ
    for name, host_key, database_key in (
        ("outbox CDC destination", "DST_CH_HOST", "DST_CH_DB"),
        ("collector", "FI_CH_URL", "FI_CH_DATABASE"),
    ):
        host = env.get(host_key)
        if host:
            if "://" in host:
                host = host.split("://", 1)[1].split("/", 1)[0].rsplit(":", 1)[0]
            endpoints[name] = (host, env.get(database_key))
    catalog_host = getattr(settings, "PROPERTY_CATALOG_CH_HOST", None)
    if catalog_host:
        # The catalog lives in its own database on the same cluster endpoint.
        endpoints["property catalog (host)"] = (catalog_host, cfg["database"])
    return {name: value for name, value in endpoints.items() if value[0]}
