"""Canary report for the trajectory store (the hourly schedule runs the same).

    SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator \\
    python manage.py trajectory_canary_report --projects <uuid>[,<uuid>...] \\
        [--window-minutes 60] [--sample 200] [--healthz host:port,...] \\
        [--no-alerts] [--no-state]

Per project over the window: unresolved item references, a sample of
``items_v1`` spans hydrated and checksum-verified, ``items_v1`` and inline
counts; then the ``trajectory_items`` partitions, replica delay, the readers'
hydration query p95 and error rate, every collector pod's /healthz
trajectory counters, and (EE) the canary organisations' dedup billing.
ClickHouse is read with SELECT only (readonly=2).

Prints one JSON report. Alerts are logged and posted to Slack
(FI_TRAJECTORY_CANARY_ALERT_WEBHOOK, else the internal alerts channel) unless
--no-alerts; the command then exits non-zero. Each alert carries its
response: ``manage.py trajectory_store_gate --close`` (an operator one-shot:
SERVICE_TYPE=bootstrap, STARTUP_DB_MUTATION_MODE=operator) for a fault; an hour
with nothing deduplicated to check also alerts (it is not clean) but needs no
close.
"""

from __future__ import annotations

import json
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tracer.services.clickhouse.v2 import trajectory_canary as canary


class Command(BaseCommand):
    help = "Report trajectory store canary health (SELECT-only on ClickHouse)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--projects",
            default=None,
            help="Comma-separated project UUIDs (default: FI_TRAJECTORY_CANARY_PROJECTS).",
        )
        parser.add_argument("--window-minutes", type=int, default=60)
        parser.add_argument("--sample", type=int, default=canary.DEFAULT_SAMPLE)
        parser.add_argument(
            "--healthz",
            default=None,
            help="Collector admin host:port list (default: FI_TRAJECTORY_COLLECTOR_HEALTHZ).",
        )
        parser.add_argument(
            "--cluster",
            default=None,
            help="ClickHouse cluster read on every replica "
            "(default: FI_TRAJECTORY_CH_CLUSTER, then FI_TRAJECTORY_READ_PROBE_CLUSTER).",
        )
        parser.add_argument(
            "--no-alerts", action="store_true", help="Print only; post nothing."
        )
        parser.add_argument(
            "--no-state",
            action="store_true",
            help="Do not read or keep the previous collector scrape (lifetime rates).",
        )

    def handle(self, *args, **options):
        raw = options.get("projects")
        if raw is None:
            raw = str(getattr(settings, "FI_TRAJECTORY_CANARY_PROJECTS", "") or "")
        try:
            projects = canary.parse_projects(raw)
            canary.parse_targets(options.get("healthz") or "")
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if not projects:
            raise CommandError(
                "--projects (or FI_TRAJECTORY_CANARY_PROJECTS) names no project"
            )
        if options["window_minutes"] < 15 or options["sample"] < 1:
            raise CommandError(
                "--window-minutes must be at least 15 and --sample at least 1"
            )
        report = canary.run(
            projects=projects,
            window=timedelta(minutes=options["window_minutes"]),
            sample=options["sample"],
            cluster=options.get("cluster"),
            healthz=options.get("healthz"),
            keep_state=not options["no_state"],
            alerts=not options["no_alerts"],
        )
        self.stdout.write(json.dumps(report.as_dict(), sort_keys=True, default=str))
        if not report.clean:
            raise CommandError(
                "trajectory canary alerts: "
                + ", ".join(sorted({a.code for a in report.alerts}))
            )
