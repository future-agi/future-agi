"""Read-only runtime health of the sharded ClickHouse cluster.

    python manage.py ch25_cluster_health                  # human report
    python manage.py ch25_cluster_health --json           # machine report
    python manage.py ch25_cluster_health --fail-on critical --threshold skew_warn_pct=15
    python manage.py ch25_cluster_health --diagnose-skew spans --window-hours 24

Exit status: 0 healthy (or only findings below ``--fail-on``), 1 a warning
breach, 2 a critical breach. Every statement is a SELECT over system tables
(or, for ``--diagnose-skew``, the logical table) sent with ``readonly=2``.
Nothing is repaired, reloaded or resharded. See docs/CLICKHOUSE_CLUSTER.rst,
"Operating a sharded cluster".
"""

from __future__ import annotations

import json

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = (
        "Read-only health report (and shard-skew diagnosis) of the ClickHouse cluster."
    )

    def add_arguments(self, parser):
        parser.add_argument("--json", action="store_true", help="Print JSON.")
        parser.add_argument(
            "--fail-on",
            choices=("warning", "critical"),
            default="warning",
            help="Lowest severity that makes the exit status non-zero.",
        )
        parser.add_argument(
            "--threshold",
            action="append",
            default=[],
            metavar="NAME=VALUE",
            help="Override one threshold (repeatable); see the docs for names.",
        )
        parser.add_argument(
            "--sample-seconds",
            type=float,
            default=5.0,
            help="Sample the delayed/rejected INSERT counters over this window (0 = skip).",
        )
        parser.add_argument(
            "--no-schema",
            action="store_true",
            help="Skip the schema/receipt drift check against the packaged plan.",
        )
        parser.add_argument(
            "--diagnose-skew",
            metavar="TABLE",
            default=None,
            help="Explain one logical table's shard skew instead of the health report.",
        )
        parser.add_argument("--window-hours", type=int, default=24)
        parser.add_argument("--top", type=int, default=10)

    def handle(self, *args, **opts):
        from tracer.services.clickhouse.v2.cluster_commands import quiet_driver_errors

        with quiet_driver_errors():
            return self._handle(*args, **opts)

    def _handle(self, *args, **opts):
        from tracer.services.clickhouse.v2 import cluster_health as health
        from tracer.services.clickhouse.v2 import get_v2_config
        from tracer.services.clickhouse.v2.cluster_runtime import cluster_enabled
        from tracer.services.clickhouse.v2.cluster_schema import (
            ClusterTopology,
            native_plan,
        )

        if not cluster_enabled():
            raise CommandError(
                "ch25_cluster_health inspects a sharded cluster; CH_CLUSTER_ENABLED is off"
            )
        if not 0 <= opts["sample_seconds"] <= 60:
            raise CommandError("--sample-seconds must be between 0 and 60")
        cfg = get_v2_config()
        try:
            topology = ClusterTopology.from_env(cfg["database"])
            thresholds = health.Thresholds.from_env(
                overrides=health.parse_threshold_overrides(opts["threshold"])
            )
            steps = None if opts["no_schema"] else native_plan(topology)
        except ValueError as exc:
            raise CommandError(str(exc)) from None
        import clickhouse_connect

        from tracer.services.clickhouse.v2.cluster_commands import (
            TRANSPORT_ERRORS,
            close_operator_client,
        )

        client = None
        try:
            client = clickhouse_connect.get_client(
                host=cfg["host"],
                port=cfg["http_port"],
                username=cfg["user"],
                password=cfg["password"] or "",
                send_receive_timeout=330,
                autogenerate_session_id=False,
            )
            if opts["diagnose_skew"]:
                return self._diagnose(health, client, topology, thresholds, opts)
            report = health.check_health(
                client,
                topology,
                thresholds=thresholds,
                steps=steps,
                sample_seconds=opts["sample_seconds"],
            )
        except health.HealthError as exc:
            raise CommandError(str(exc)) from None
        except TRANSPORT_ERRORS:
            # No inventory was obtained: do not invent node identities or
            # claim that the remaining conditions were evaluated.
            report = health.unavailable_initiator_report(
                topology, f"{cfg['host']}:{cfg['http_port']}", thresholds
            )
        finally:
            close_operator_client(client)
        if opts["json"]:
            self.stdout.write(json.dumps(report.as_dict(), indent=2, sort_keys=True))
        else:
            for line in health.render_text(report):
                self.stdout.write(line)
        breaches = report.breaches(opts["fail_on"])
        if breaches:
            worst = max(breaches, key=lambda f: f.severity == health.CRITICAL)
            raise CommandError(
                f"{len(breaches)} health finding(s) at or above {opts['fail_on']}",
                returncode=2 if worst.severity == health.CRITICAL else 1,
            )

    def _diagnose(self, health, client, topology, thresholds, opts):
        diagnosis = health.diagnose_skew(
            client,
            topology,
            opts["diagnose_skew"],
            window_hours=opts["window_hours"],
            top=opts["top"],
            thresholds=thresholds,
        )
        procedure = health.resharding_procedure(diagnosis.table)
        if opts["json"]:
            payload = {**diagnosis.as_dict(), "resharding_procedure": procedure}
            self.stdout.write(json.dumps(payload, indent=2, sort_keys=True))
        else:
            for line in [*diagnosis.explanation, "", *procedure]:
                self.stdout.write(line)
        if diagnosis.verdict == "routing_violation":
            raise CommandError(
                "routing violation: keys found on several shards", returncode=2
            )
