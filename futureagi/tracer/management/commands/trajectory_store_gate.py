"""Open, close or show the trajectory dedup gate (``fi:trajectory:dedup_allowed``).

    python manage.py trajectory_store_gate --status
    python manage.py trajectory_store_gate --open --expect-collectors 3 [--cluster <name>]
    python manage.py trajectory_store_gate --close

``--close`` is the stop button: it deletes the key, reads nothing first, and
every collector writes rows exactly as with dedup off within 60 s, with no
deploy. Rows already written keep hydrating.

``--open`` refuses (and writes nothing) unless the readers on this backend's
ClickHouse endpoint would be READY, at least ``--expect-collectors``
collectors wrote the reuse contract key within the last 75 minutes, and no
legacy seen-store key exists. On hosted production it also needs the probe
cluster (``--cluster`` or FI_TRAJECTORY_READ_PROBE_CLUSTER), so every replica
is checked. The collectors write the contract key only once their dedup mode
is canary or on, so set the mode first, then open the gate.

Prints one JSON report. Exits non-zero when --open is refused.
"""

from __future__ import annotations

import getpass
import json
import os

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from tracer.services import trajectory_gate
from tracer.services.clickhouse.v2.schema_topology import is_hosted_production
from tracer.services.trajectory_seen_contract import open_seen_redis


def _hosted_production() -> bool:
    return is_hosted_production(
        os.environ.get("ENV_TYPE", str(getattr(settings, "ENV_TYPE", ""))),
        os.environ.get(
            "CLOUD_DEPLOYMENT", str(getattr(settings, "CLOUD_DEPLOYMENT", ""))
        ),
    )


def _operator() -> str:
    try:
        return getpass.getuser()
    except (KeyError, OSError):  # no passwd entry in a distroless pod
        return ""


class Command(BaseCommand):
    help = "Open, close or show the gate that lets collectors write trajectory pointer rows."

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(
            "--open",
            action="store_true",
            help="Set the gate key if every check passes.",
        )
        action.add_argument(
            "--close", action="store_true", help="Delete the gate key (stop button)."
        )
        action.add_argument(
            "--status",
            action="store_true",
            help="Show the key, contract writers and read state.",
        )
        parser.add_argument(
            "--expect-collectors",
            type=int,
            default=None,
            help="With --open: how many collector pods run now; each must have "
            "written the reuse contract key within the last 75 minutes.",
        )
        parser.add_argument(
            "--cluster",
            default=None,
            help="ClickHouse cluster whose every replica must have the 040 schema "
            "(default: FI_TRAJECTORY_READ_PROBE_CLUSTER).",
        )

    def handle(self, *args, **options):
        if options["open"] and options.get("expect_collectors") is None:
            raise CommandError(
                "--open needs --expect-collectors N (the collector pods running now)"
            )
        if (
            options.get("expect_collectors") is not None
            and options["expect_collectors"] < 1
        ):
            raise CommandError("--expect-collectors must be at least 1")
        client = open_seen_redis()
        try:
            if options["close"]:
                report = trajectory_gate.close_gate(client)
            elif options["open"]:
                report = trajectory_gate.open_gate(
                    client=client,
                    probe=trajectory_gate.backend_read_probe(),
                    expect_collectors=options["expect_collectors"],
                    cluster=options.get("cluster"),
                    require_cluster=_hosted_production(),
                    opened_by=_operator(),
                )
            else:
                report = trajectory_gate.gate_status(
                    client=client,
                    probe=trajectory_gate.backend_read_probe(),
                    cluster=options.get("cluster"),
                )
        finally:
            client.close()
        self.stdout.write(json.dumps(report.as_dict(), sort_keys=True, default=str))
        if report.status == "refused":
            raise CommandError(
                "trajectory gate not opened: " + ", ".join(report.refusals)
            )
