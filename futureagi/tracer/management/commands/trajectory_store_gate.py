"""Open the collectors' trajectory dedup gate, or show it.

The collectors write pointer (``items_v1``) rows only while the Redis key
``fi:trajectory:dedup_allowed`` exists (``DefaultGateKey`` in
``fi-collector/pkg/trajectory/gate.go``). The gate checks the key's presence
only; it is set to ``"1"`` with no expiry, as the collector's own tests set
it. Deleting the key is the stop button: the collectors close within one
gate interval (60 s).

``--open`` sets the key only when the app's read state is READY, decided by
the readers' own schema probe (``trajectory_hydration.probe_read_state``) on
the CH25 endpoint, across every replica when
``FI_TRAJECTORY_READ_PROBE_CLUSTER`` is set. The probe runs fresh in this
process: no cached or pinned state, no ``hasColumnInTable`` second-chance
probe, no READY assumed from a true flag. NOT_READY, KILLED, a partial schema
or a failed probe refuse with a non-zero exit and leave the key as it is.

``--status`` prints whether the key exists and the read state, and changes
nothing.

The key is written to the ``REDIS_URL`` host, database
``FI_TRAJECTORY_SEEN_REDIS_DB`` (whatever database ``REDIS_URL`` names),
opened as ``trajectory_seen_reset`` opens it. That must be the Redis the
collectors read, their ``FI_AUTH_REDIS_ADDR``: this command cannot check it,
and on a different Redis ``--open`` succeeds while the collectors never see
the key (the gate stays closed). Both actions print the host, port and
database they used, with no credentials, to compare with the collectors'
``FI_AUTH_REDIS_ADDR``. Other backend processes probe on their own, so run
``--open`` only once every backend process runs a hydrating image, and at
least 15 s after 040 was applied (a reader caches a pre-040 NOT_READY for up
to 15 s).
"""

from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError

from tracer.services.clickhouse.v2 import trajectory_hydration
from tracer.services.trajectory_seen_contract import open_seen_redis

# DefaultGateKey in fi-collector/pkg/trajectory/gate.go.
GATE_KEY = "fi:trajectory:dedup_allowed"
# The gate reads presence only; this is the value the collector's tests set.
GATE_VALUE = "1"


def _read_state() -> tuple[str, str]:
    """The app read state's value, or ``""`` and the refusal code."""
    try:
        return trajectory_hydration.probe_read_state().value, ""
    except trajectory_hydration.TrajectoryHydrationUnavailable as exc:
        return "", exc.code


def _redis_target(client) -> str:
    """``host:port db=N`` (or the socket path) of the client, with no
    credentials: compare it with the collectors' ``FI_AUTH_REDIS_ADDR``."""
    pool = getattr(client, "connection_pool", None)
    kwargs = getattr(pool, "connection_kwargs", None) or {}
    if kwargs.get("path"):
        where = f"unix:{kwargs['path']}"
    else:
        where = f"{kwargs.get('host', '?')}:{kwargs.get('port', '?')}"
    return f"redis={where} db={kwargs.get('db', '?')}"


class Command(BaseCommand):
    help = (
        "Open the collectors' trajectory dedup gate, only while the app read "
        "state is READY, or show the gate and the read state."
    )

    def add_arguments(self, parser):
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument(
            "--status",
            action="store_true",
            help="Print whether the gate key exists and the app read state.",
        )
        action.add_argument(
            "--open",
            action="store_true",
            help="Set the gate key; refused unless the app read state is READY.",
        )

    def handle(self, *args, **options):
        state, error = _read_state()
        shown = state or f"unavailable ({error})"
        client = open_seen_redis()
        # Printed first, so a refused --open shows it too.
        self.stdout.write(
            f"{_redis_target(client)} (must be the collectors' FI_AUTH_REDIS_ADDR)"
        )
        try:
            present = bool(client.exists(GATE_KEY))
            if options["status"]:
                self.stdout.write(
                    f"gate_key={'present' if present else 'absent'} "
                    f"read_state={shown}"
                )
                return
            if state != trajectory_hydration.TrajectoryReadState.READY.value:
                raise CommandError(
                    f"trajectory dedup gate not opened: the app read state is "
                    f"{shown}, and the gate opens only at ready. The gate key "
                    f"is {'present' if present else 'absent'} and was left as "
                    "it is."
                )
            client.set(GATE_KEY, GATE_VALUE)
        finally:
            client.close()
        self.stdout.write(
            "Trajectory dedup gate key set (app read state ready"
            f"{', key was already present' if present else ''}). Each collector "
            "opens at its next gate check once its own schema checks pass."
        )
