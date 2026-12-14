"""``manage.py api_secrets backfill`` and ``manage.py api_secrets status``.

backfill
    Writes ``secret_hash`` for every API key that has a plaintext secret and no
    hash of it under the current pepper: keys saved before the pepper was set
    or by a process without it, keys whose secret changed outside
    ``OrgApiKey.save()``, and every key after a pepper rotation. All key types,
    soft-deleted keys too. Keys are read in primary-key order, a batch at a
    time, and the scan repeats until a pass writes nothing, so a key another
    process inserts behind the cursor is still hashed. Each write applies only
    if the secret is still the one that was hashed. A key that cannot be
    written is reported by id and makes the command fail.

status
    Counts the keys of each type: hashed, unhashed, stale (a hash that does not
    match the secret under the current pepper), hash_only (no plaintext) and
    unusable (neither). Fails when any key is unhashed or stale.

The bootstrap runs both after every migrate (bootstrap_install.api_secret_gate).
Without FI_API_SECRET_PEPPER both report that and succeed. Neither prints a
secret or the pepper. See docs/runbooks/api-key-hashing.md.
"""

from __future__ import annotations

from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from accounts.models.user import OrgApiKey
from accounts.services.api_key_hash import PEPPER_ENV, hash_secret, pepper
from tfc.routers import primary_required

ACTIONS = ("backfill", "status")
DEFAULT_BATCH_SIZE = 500
# Each pass after the first only picks up keys written while the previous one
# ran; a scan that never settles is a process rewriting secrets in a loop.
MAX_PASSES = 10
FAILING = ("unhashed", "stale")
COLUMNS = ("total", "hashed", "unhashed", "stale", "hash_only", "unusable")


def _keys():
    # Every row: soft-deleted keys can be restored, and no workspace filter.
    return OrgApiKey._base_manager.all()


@primary_required
def backfill(key: bytes, batch_size: int) -> tuple[int, dict[str, str]]:
    """Hash every plaintext secret under ``key``.

    Returns the number of keys written and, for each key that could not be,
    its id and the error type.
    """
    written = 0
    failed: dict[str, str] = {}
    for _ in range(MAX_PASSES):
        pass_written = 0
        cursor = None
        while True:
            batch = _keys().exclude(secret_key="").order_by("pk")
            if cursor is not None:
                batch = batch.filter(pk__gt=cursor)
            rows = list(
                batch.values_list("pk", "secret_key", "secret_hash")[:batch_size]
            )
            if not rows:
                break
            cursor = rows[-1][0]
            for pk, secret, stored in rows:
                try:
                    expected = hash_secret(secret, key)
                    updated = 0
                    if stored != expected:
                        # Only if the secret is still the one hashed here.
                        updated = (
                            _keys()
                            .filter(pk=pk, secret_key=secret)
                            .update(secret_hash=expected)
                        )
                except Exception as exc:  # noqa: BLE001 - reported per key below
                    failed[str(pk)] = type(exc).__name__
                    continue
                failed.pop(str(pk), None)
                pass_written += updated
        written += pass_written
        if not pass_written:
            break
    return written, failed


@primary_required
def status(key: bytes) -> dict[str, Counter]:
    """Per key type, how many keys are in each state under ``key``.

    Read on the primary, as backfill is: a lagging replica would report keys
    backfill has just hashed as unhashed.
    """
    counts: dict[str, Counter] = {}
    rows = _keys().values_list("type", "secret_key", "secret_hash")
    for key_type, secret, stored in rows.iterator(chunk_size=2000):
        row = counts.setdefault(key_type, Counter())
        row["total"] += 1
        if secret:
            if stored is None:
                row["unhashed"] += 1
            elif stored == hash_secret(secret, key):
                row["hashed"] += 1
            else:
                row["stale"] += 1
        elif stored:
            row["hash_only"] += 1
        else:
            row["unusable"] += 1
    return counts


class Command(BaseCommand):
    help = (
        "Hash API key secrets under FI_API_SECRET_PEPPER (backfill), or report "
        "how many are hashed and fail when any is not (status)."
    )

    def add_arguments(self, parser):
        # Optional to argparse so that call_command(..., action=...) works; a
        # missing action is refused in handle().
        parser.add_argument("action", nargs="?", choices=ACTIONS)
        parser.add_argument(
            "--batch-size",
            type=int,
            default=DEFAULT_BATCH_SIZE,
            help=f"Keys read per query by backfill (default {DEFAULT_BATCH_SIZE}).",
        )

    def handle(self, *args, **options):
        action = options.get("action")
        if action not in ACTIONS:
            raise CommandError(
                "Say what to do: api_secrets backfill or api_secrets status."
            )
        batch_size = options.get("batch_size") or DEFAULT_BATCH_SIZE
        if batch_size < 1:
            raise CommandError("--batch-size must be at least 1.")
        key = pepper()
        if key is None:
            self.stdout.write(
                f"api_secrets {action}: pepper not configured ({PEPPER_ENV} is "
                "unset); nothing is hashed and keys authenticate by their "
                "plaintext secret."
            )
            return
        if action == "backfill":
            self._backfill(key, batch_size)
        else:
            self._status(key)

    def _backfill(self, key: bytes, batch_size: int) -> None:
        written, failed = backfill(key, batch_size)
        self.stdout.write(f"api_secrets backfill: hashed {written} key(s).")
        if failed:
            for pk, error in sorted(failed.items()):
                self.stderr.write(f"api_secrets backfill: key {pk} failed ({error})")
            raise CommandError(
                f"api_secrets backfill: {len(failed)} key(s) could not be hashed."
            )

    def _status(self, key: bytes) -> None:
        counts = status(key)
        total: Counter[str] = Counter()
        self.stdout.write("type " + " ".join(COLUMNS))
        for key_type in sorted(counts):
            row = counts[key_type]
            total.update(row)
            self.stdout.write(
                f"{key_type} " + " ".join(str(row[column]) for column in COLUMNS)
            )
        self.stdout.write("all " + " ".join(str(total[column]) for column in COLUMNS))
        failing = sum(total[column] for column in FAILING)
        if failing:
            raise CommandError(
                f"api_secrets status: {failing} key(s) have no hash of their "
                "current secret under the pepper (unhashed or stale). Run "
                "`manage.py api_secrets backfill`."
            )
