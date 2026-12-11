"""Make every collector forget which trajectory items it has stored.

Run after restoring ClickHouse to an earlier point: the collectors' seen sets
may still list items persisted after the backup, and a collector trusting them
would write spans that point at items the restore removed.

It sets a new ``traj:epoch`` (collectors that read the epoch stop reusing
anything seen under the old one within seconds), then removes every
``traj:seen:*`` key with SCAN and UNLINK. Prints counts only. After it, each
active item is written once more, which costs storage, not data.

It acts on the seen store's own Redis when it has one
(``FI_TRAJECTORY_SEEN_REDIS_URL``), else on the collectors' Redis, and
prints which (host, port and database, no credentials). It changes nothing
and exits non-zero when the running collectors name another seen store
(``check_seen_store_location``): a reset there would leave theirs in place.

It runs only as an operator one-shot (model_hub.apps refuses it otherwise):

    SERVICE_TYPE=bootstrap STARTUP_DB_MUTATION_MODE=operator python manage.py trajectory_seen_reset
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from tracer.services.trajectory_seen_contract import (
    check_seen_store_location,
    open_seen_redis,
    open_separate_seen_redis,
    redis_target,
    reset_seen_store,
)

_REFUSED = {
    "seen_store_location_mismatch": (
        "the running collectors keep their seen store on another Redis: set "
        "FI_TRAJECTORY_SEEN_REDIS_URL to the collectors' "
        "FI_TRAJECTORY_SEEN_REDIS_ADDR (or unset both) and run it again"
    ),
    "seen_store_location_split": (
        "the running collectors name different seen-store Redis instances (a "
        "repoint in progress?): run it again once they all use one"
    ),
    "seen_store_location_unreadable": (
        "the collectors' Redis or the seen store's Redis could not be read"
    ),
}


class Command(BaseCommand):
    help = "Start a new trajectory seen-store epoch and clear all seen sets."

    def handle(self, *args, **options):
        shared = open_seen_redis()
        store = None
        try:
            store = open_separate_seen_redis()
            client = shared if store is None else store
            target = redis_target(client)
            problem, _detail = check_seen_store_location(shared, client)
            if problem:
                raise CommandError(
                    f"seen store not reset on {target}: {problem}: {_REFUSED[problem]}"
                )
            _epoch, removed = reset_seen_store(client)
        finally:
            shared.close()
            if store is not None:
                store.close()
        self.stdout.write(
            f"New seen-store epoch set on {target}; removed {removed} seen-set keys."
        )
