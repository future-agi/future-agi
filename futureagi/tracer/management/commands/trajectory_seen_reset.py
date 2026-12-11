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
changes nothing and exits non-zero, saying why and what to do, when that
Redis is not shown to be the collectors' seen store
(``check_seen_store_location``): the collectors name another store,
running or, with them stopped as the restore runbook has them, the last
one named; the Redis holds no store id; running collectors name different
stores, or one could not read its own; or, for a separate Redis, no
collector has ever named a store.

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

_CHECK_SETTING = (
    "check that FI_TRAJECTORY_SEEN_REDIS_URL names the Redis of the "
    "collectors' FI_TRAJECTORY_SEEN_REDIS_ADDR (or unset both, for a store on "
    "the collectors' own Redis) and run it again"
)
# Starting the collectors makes them name their store, but with the gate
# open they would write pointer rows against seen sets not yet reset.
_NAME_WITH_GATE_CLOSED = (
    "If this is their store, close the gate (trajectory_store_gate --close), "
    "start the collectors with dedup on until they name it (about a minute), "
    "run the reset, then open the gate again"
)
_REFUSED = {
    ("seen_store_location_mismatch", "fresh"): (
        "the running collectors keep their seen store on another Redis: "
        f"{_CHECK_SETTING}"
    ),
    ("seen_store_location_mismatch", "last"): (
        "the collectors last named another Redis as their seen store: "
        f"{_CHECK_SETTING}"
    ),
    ("seen_store_has_no_id", "fresh"): (
        "this Redis holds no seen-store id, so it is not the store the running "
        f"collectors use: {_CHECK_SETTING}. If it is theirs and was just "
        "emptied, they name it again within a minute: run it again then"
    ),
    ("seen_store_has_no_id", "last"): (
        "this Redis holds no seen-store id, and the collectors last named "
        f"another: {_CHECK_SETTING}. {_NAME_WITH_GATE_CLOSED}"
    ),
    ("seen_store_location_unverified", "none"): (
        "no collector has named its seen store, so nothing shows this separate "
        f"Redis is theirs: {_CHECK_SETTING}. {_NAME_WITH_GATE_CLOSED}"
    ),
    ("seen_store_location_split", "fresh"): (
        "the running collectors name different seen-store Redis instances (a "
        "repoint in progress?): run it again once they all use one"
    ),
    ("seen_store_id_unreadable", "fresh"): (
        "a running collector could not read its own seen store's id (that "
        "Redis was unreachable or answered with an error): check it and run it "
        "again"
    ),
}


def _refusal(problem: str, basis: str) -> str:
    return _REFUSED.get(
        (problem, basis),
        "the collectors' Redis or the seen store's Redis could not be read",
    )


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
                    f"seen store not reset on {target}: {problem}: "
                    f"{_refusal(problem, basis)}"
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
