"""Make every collector forget which trajectory items it has stored.

Run after restoring ClickHouse to an earlier point: the collectors' seen sets
may still list items persisted after the backup, and a collector trusting them
would write spans that point at items the restore removed.

It sets a new ``traj:epoch`` (collectors that read the epoch stop reusing
anything seen under the old one within seconds), then removes every
``traj:seen:*`` key with SCAN and UNLINK. Prints counts only. After it, each
active item is written once more, which costs storage, not data.

It runs only as an operator one-shot (model_hub.apps refuses it otherwise):

    SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py trajectory_seen_reset
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from tracer.services.trajectory_seen_contract import (
    count_seen_keys,
    open_seen_redis,
    reset_seen_store,
    seen_redis_target,
)


class Command(BaseCommand):
    help = "Start a new trajectory seen-store epoch and clear all seen sets."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help=(
                "Print target and matching seen-set key count without "
                "modifying Redis."
            ),
        )

    def handle(self, *args, **options):
        client = open_seen_redis()
        target = seen_redis_target(client)
        try:
            if options.get("dry_run"):
                matched = count_seen_keys(client)
                self.stdout.write(
                    f"Dry run ({target}): would set new seen-store epoch and "
                    f"remove {matched} seen-set keys."
                )
                return
            _epoch, removed = reset_seen_store(client)
        finally:
            client.close()
        self.stdout.write(
            f"Target ({target}): New seen-store epoch set; removed {removed} "
            "seen-set keys."
        )
