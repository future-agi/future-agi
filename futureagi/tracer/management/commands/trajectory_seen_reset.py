"""Make every collector forget which trajectory items it has stored.

Run after restoring ClickHouse to an earlier point: the collectors' seen sets
may still list items persisted after the backup, and a collector trusting them
would write spans that point at items the restore removed.

It sets a new ``traj:epoch`` (collectors that read the epoch stop reusing
anything seen under the old one within seconds), then removes every
``traj:seen:*`` key with SCAN and UNLINK. It prints the Redis it acted on
(host, port and database, no credentials), whether that Redis was verified
as the collectors' seen store, and a count. After it, each active item is
written once more, which costs storage, not data.

It acts on the seen store's own Redis when it has one
(``FI_TRAJECTORY_SEEN_REDIS_URL``), else on the collectors' Redis. It
changes nothing and exits non-zero when the collectors name another seen
store: running, or, with them stopped as the restore runbook has them, the
last store one named (``check_seen_store_location``). A separate Redis is
also refused while no collector has ever named a store, since nothing then
shows it is theirs. Starting the collectors once makes them name their
store within a minute.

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

_START_ONCE = (
    "start the collectors once, so they name their store within a minute, "
    "and run it again"
)
_REFUSED = {
    "seen_store_location_mismatch": (
        "the collectors keep their seen store on another Redis: set "
        "FI_TRAJECTORY_SEEN_REDIS_URL to the collectors' "
        "FI_TRAJECTORY_SEEN_REDIS_ADDR (or unset both) and run it again"
    ),
    "seen_store_location_split": (
        "the running collectors name different seen-store Redis instances (a "
        "repoint in progress?): run it again once they all use one"
    ),
    "seen_store_id_unreadable": (
        "a running collector could not read its seen store's id (its seen "
        "Redis down or full?): fix that Redis and run it again"
    ),
    "seen_store_has_no_id": (
        "this Redis holds no seen-store id: it is not the collectors' store, or "
        "it was emptied, and an emptied store needs no reset. If it is theirs, "
        + _START_ONCE
    ),
    "seen_store_location_unverified": (
        "no collector has named its seen store, so nothing shows this separate "
        "Redis is theirs: " + _START_ONCE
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
            problem, detail = check_seen_store_location(shared, client)
            basis = detail["location_basis"]
            if not problem and basis == "none" and store is not None:
                problem = "seen_store_location_unverified"
            if problem:
                raise CommandError(
                    f"seen store not reset on {target}: {problem}: {_REFUSED[problem]}"
                )
            _epoch, removed = reset_seen_store(client)
        finally:
            shared.close()
            if store is not None:
                store.close()
        status = {
            "fresh": "verified: the running collectors name it",
            "last": "verified: the last store a collector named",
        }.get(basis, "unverified: no collector named a store")
        self.stdout.write(
            f"New seen-store epoch set on {target} ({status}); "
            f"removed {removed} seen-set keys."
        )
