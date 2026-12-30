"""Who owns the Hub bucket (HUB-19): provisioning, verification and reconciliation.

The request path never calls a bucket-admin API, so Hub object credentials can stay object-scoped
(ops/iam/app-policy.json). The bucket is made ready by three callers, all through `provision`:

- `post_migrate` (omega_hub.apps): every shipped bootstrap path runs `migrate` (the Helm bootstrap
  job's bootstrap_install, the compose entrypoint's SERVICE_TYPE=bootstrap, the standalone
  bootstrap and omega-local), so a fresh deploy is provisioned before its first upload;
- the five-minute `omega-hub-operations-check` Temporal activity, which repairs what bootstrap could
  not (storage not up yet at migrate time, the standalone bootstrap skipping an unchanged migrate)
  and pages the maintainers when the bucket is still not ready;
- `manage.py omega_hub_storage provision` in an operator job.

`provision` only writes what is missing, so a bucket that infrastructure code already configured
needs read access to its configuration and nothing more. On S3 and MinIO the bucket must have
object lock (bundles are written under a GOVERNANCE retention). GCS buckets are created by
Terraform, as for the rest of the platform (tfc.utils.storage_client.ensure_bucket); the S3 interop
API has no object lock there, so the Hub verifies the bucket and its versioning and the retention
is the bucket's own retention policy.

The object store bundled in the Standalone image (VersityGW, `storage_client.BUNDLED_VERSITYGW`)
has object lock and versioning but no bucket lifecycle: it answers NotImplemented. On that store,
and only there, the raw lifecycle rule is run by the app instead (`expire_noncurrent_raw`, from the
nightly `omega_hub_retention`), and a bucket that predates the Hub's settings (one the object store
migration copied over) gets object lock added, which that store allows once versioning is on.
"""

from __future__ import annotations

import socket
import ssl
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from django.core.exceptions import ImproperlyConfigured

from omega_hub import conf

logger = structlog.get_logger(__name__)

RAW_LIFECYCLE_RULE_ID = "omega-hub-raw-noncurrent-expiry"
RAW_PREFIX = "raw/"
RAW_NONCURRENT_DAYS = 1
# How the raw rule is carried out (status()["rawRetention"]): by the bucket's lifecycle, or by the
# app's nightly sweep where the bundled store has no lifecycle.
RETENTION_LIFECYCLE = "lifecycle"
RETENTION_APP = "app"
BOOTSTRAP_TIMEOUT_SECONDS = 60
RECONCILE_TIMEOUT_SECONDS = 30
# How many times the operations check tries an endpoint that refuses or resets
# connections, so a store that is only restarting does not pause uploads until the next
# check. A count, not a time: the storage client's own retries already take several
# seconds per attempt. RECONCILE_TIMEOUT_SECONDS still bounds the whole check.
CHECK_ATTEMPTS = 3
# The last verdict on the bucket, shared by every process through the cache: the operations check
# and the operator's status/provision commands write it; intake and the checker's claim read it.
# An hour covers twelve missed checks; after that the verdict is unknown again, never stale.
STATUS_CACHE_KEY = "omega_hub:storage-status"
STATUS_TTL = 3600
NOT_READY_LOG_KEY_PREFIX = "omega_hub:storage-not-ready-logged"
NOT_READY_LOG_COOLDOWN_SECONDS = 3600


class StorageNotProvisioned(ImproperlyConfigured):
    """The bucket is missing something the Hub needs and this process cannot add it."""


def _not_ready_log_key(bucket: str) -> str:
    return f"{NOT_READY_LOG_KEY_PREFIX}:{bucket}"


def _should_log_not_ready(bucket: str) -> bool:
    from django.core.cache import cache

    try:
        return bool(
            cache.add(
                _not_ready_log_key(bucket),
                True,
                timeout=NOT_READY_LOG_COOLDOWN_SECONDS,
            )
        )
    except Exception:  # noqa: BLE001 - a cache outage must never fail reconcile
        return True


def _clear_not_ready_log(bucket: str) -> None:
    from django.core.cache import cache

    try:
        cache.delete(_not_ready_log_key(bucket))
    except Exception:  # noqa: BLE001 - best-effort cooldown reset on recovery
        logger.debug(
            "omega_hub_storage_not_ready_cache_clear_failed",
            bucket=bucket,
        )


def remember(result: dict[str, Any]) -> None:
    from django.core.cache import cache

    ready = bool(result.get("ready"))
    cache.set(STATUS_CACHE_KEY, ready, timeout=STATUS_TTL)
    bucket = result.get("bucket")
    if ready and isinstance(bucket, str) and bucket:
        _clear_not_ready_log(bucket)


def known_unready() -> bool:
    """True only when the last check found the bucket not ready. Unknown (no check yet, or the
    cache unreachable) is not unready: the write itself then answers a typed 503."""
    from django.core.cache import cache

    try:
        return cache.get(STATUS_CACHE_KEY) is False
    except Exception:  # noqa: BLE001 - a cache outage must not refuse uploads by itself
        return False


def require_ready() -> None:
    """Refuse new work up front while the bucket is known not ready, so the Hub never accepts an
    upload it could not take to approval (a bucket without object lock takes raw uploads but
    refuses every bundle)."""
    from omega_hub.errors import HubError

    if known_unready():
        raise HubError(
            "OMEGA_HUB_STORAGE_NOT_PROVISIONED",
            503,
            message="Hub storage is not ready, so uploads are paused. Try again later.",
            headers={"Retry-After": "300"},
        )


def backend() -> str:
    from tfc.utils import storage_client

    return storage_client.STORAGE_BACKEND


def object_lock_supported() -> bool:
    """S3 and MinIO carry object lock on the S3 API; GCS interop does not."""
    return backend() != "gcs"


def _code(exc: Exception) -> str:
    return getattr(exc, "code", "") or exc.__class__.__name__


def bundled_store() -> bool:
    """The Standalone image's own object store (VersityGW), not an operator's S3 or MinIO."""
    from tfc.utils import storage_client

    return bool(getattr(storage_client, "BUNDLED_VERSITYGW", False))


def _lifecycle_unsupported(exc: Exception) -> bool:
    """The bundled store says it has no bucket lifecycle. Any other store, or any other answer,
    is not this case: an external S3 that refuses lifecycle stays not ready."""
    return _code(exc) == "NotImplemented" and bundled_store()


def status(client, bucket: str) -> dict[str, Any]:
    """Read-only view of the bucket: what is configured and what is missing."""
    from minio.error import S3Error
    from minio.versioningconfig import ENABLED

    result: dict[str, Any] = {
        "bucket": bucket,
        "backend": backend(),
        "exists": False,
        "versioning": False,
        "objectLock": None,
        "rawLifecycle": None,
        "rawRetention": None,
        "problems": [],
    }
    if not client.bucket_exists(bucket):
        result["problems"].append(f"bucket {bucket} does not exist")
        result["ready"] = False
        return result
    result["exists"] = True
    result["versioning"] = (
        getattr(client.get_bucket_versioning(bucket), "status", None) == ENABLED
    )
    if not result["versioning"]:
        result["problems"].append("versioning is not enabled")
    if object_lock_supported():
        try:
            client.get_object_lock_config(bucket)
            result["objectLock"] = True
        except S3Error as exc:
            if _code(exc) != "ObjectLockConfigurationNotFoundError":
                raise
            result["objectLock"] = False
            result["problems"].append("object lock is not enabled")
        try:
            lifecycle = client.get_bucket_lifecycle(bucket)
        except S3Error as exc:
            if not _lifecycle_unsupported(exc):
                raise
            # The bundled store: the nightly retention run expires raw versions instead.
            result["rawLifecycle"] = False
            result["rawRetention"] = RETENTION_APP
        else:
            rules = list(getattr(lifecycle, "rules", None) or [])
            result["rawLifecycle"] = any(
                getattr(rule, "rule_id", None) == RAW_LIFECYCLE_RULE_ID
                for rule in rules
            )
            if result["rawLifecycle"]:
                result["rawRetention"] = RETENTION_LIFECYCLE
            else:
                result["problems"].append(
                    f"lifecycle rule {RAW_LIFECYCLE_RULE_ID} is missing"
                )
    result["ready"] = not result["problems"]
    return result


def _raw_rule():
    from minio.commonconfig import ENABLED, Filter
    from minio.lifecycleconfig import NoncurrentVersionExpiration, Rule

    # Bounded non-current raw versions once retention has erased the current raw object. Bundles
    # are excluded so a pin can be restored from any retained version.
    return Rule(
        ENABLED,
        rule_filter=Filter(prefix=RAW_PREFIX),
        rule_id=RAW_LIFECYCLE_RULE_ID,
        noncurrent_version_expiration=NoncurrentVersionExpiration(
            noncurrent_days=RAW_NONCURRENT_DAYS
        ),
    )


def provision(client, bucket: str) -> dict[str, Any]:
    """Create or complete the bucket's configuration; idempotent; writes only what is missing."""
    from minio.lifecycleconfig import LifecycleConfig
    from minio.objectlockconfig import ObjectLockConfig
    from minio.versioningconfig import ENABLED, VersioningConfig

    current = status(client, bucket)
    if current["ready"]:
        return current
    if not object_lock_supported():
        raise StorageNotProvisioned(
            f"Omega Hub bucket {bucket} on GCS is not ready ({'; '.join(current['problems'])}). GCS buckets are "
            "created by Terraform: create it with object versioning and a retention policy (ops/RUNBOOK.md)."
        )
    if not current["exists"]:
        client.make_bucket(bucket, object_lock=True)
        logger.info("omega_hub_bucket_created", bucket=bucket)
        current = status(client, bucket)
    if current["objectLock"] is False and bundled_store():
        # A bucket the object store migration copied over (it creates buckets plainly). The
        # bundled store enables object lock on a versioned bucket, as S3 and MinIO do not.
        if not current["versioning"]:
            client.set_bucket_versioning(bucket, VersioningConfig(ENABLED))
        client.set_object_lock_config(bucket, ObjectLockConfig(None, None, None))
        logger.info("omega_hub_bucket_object_lock_enabled", bucket=bucket)
        current = status(client, bucket)
    if current["objectLock"] is False:
        raise StorageNotProvisioned(
            f"Omega Hub bucket {bucket} exists without object lock, and S3 and MinIO enable object lock only "
            "when a bucket is created. Create a new bucket with object lock (or let the Hub create it: "
            "point OMEGA_HUB_BUCKET at a name that does not exist yet) and move the objects across."
        )
    if not current["versioning"]:
        client.set_bucket_versioning(bucket, VersioningConfig(ENABLED))
    if not current["rawLifecycle"] and current["rawRetention"] != RETENTION_APP:
        existing = client.get_bucket_lifecycle(bucket)
        rules = [
            rule
            for rule in (getattr(existing, "rules", None) or [])
            if rule.rule_id != RAW_LIFECYCLE_RULE_ID
        ]
        client.set_bucket_lifecycle(bucket, LifecycleConfig([*rules, _raw_rule()]))
    final = status(client, bucket)
    if not final["ready"]:
        raise StorageNotProvisioned(
            f"Omega Hub bucket {bucket} is not ready: {'; '.join(final['problems'])}"
        )
    logger.info("omega_hub_bucket_ready", bucket=bucket, backend=final["backend"])
    return final


_EPOCH = datetime.fromtimestamp(0, UTC)


def _is_latest(item) -> bool:
    return str(getattr(item, "is_latest", "")).lower() == "true"


def expire_noncurrent_raw(
    client, bucket: str, *, now: datetime | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """The raw lifecycle rule (`_raw_rule`), run by the app on a store without lifecycle: delete
    every version under raw/ that has been noncurrent for RAW_NONCURRENT_DAYS, that is, whose next
    newer version (or delete marker) was written that long ago. Current versions and delete
    markers stay, as the rule keeps them; bundles are never listed. One version's error is logged
    and counted, and the rest still run."""
    from minio.error import S3Error

    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=RAW_NONCURRENT_DAYS)
    by_key: dict[str, list] = {}
    for item in client.list_objects(
        bucket, prefix=RAW_PREFIX, recursive=True, include_version=True
    ):
        if item.object_name.startswith(RAW_PREFIX):
            by_key.setdefault(item.object_name, []).append(item)
    expired = failed = 0
    for key, items in by_key.items():
        # Newest first: the current version, then the others by the time they were written.
        items.sort(
            key=lambda item: (_is_latest(item), item.last_modified or _EPOCH),
            reverse=True,
        )
        for newer, item in zip(items, items[1:], strict=False):
            if (
                _is_latest(item)
                or getattr(item, "is_delete_marker", False)
                or not item.version_id
                or newer.last_modified is None
                or newer.last_modified > cutoff
            ):
                continue
            if dry_run:
                expired += 1
                continue
            try:
                client.remove_object(bucket, key, version_id=item.version_id)
            except S3Error as exc:
                failed += 1
                logger.error(
                    "omega_hub_raw_version_expiry_failed",
                    key=key,
                    error=f"{_code(exc)}: {exc}"[:300],
                )
                continue
            expired += 1
    return {"expired": expired, "failed": failed}


def sweep_raw_versions(store, *, now=None, dry_run: bool = False) -> dict[str, Any]:
    """`omega_hub_retention`'s step for a bucket whose raw rule the app runs (status()
    rawRetention "app"); a no-op anywhere else."""
    client = getattr(store, "client", None)
    bucket = getattr(store, "bucket", None)
    if client is None or not bucket or not bundled_store():
        return {"applies": False, "expired": 0, "failed": 0}
    current = status(client, bucket)
    if current.get("rawRetention") != RETENTION_APP:
        return {"applies": False, "expired": 0, "failed": 0}
    return {
        "applies": True,
        **expire_noncurrent_raw(client, bucket, now=now, dry_run=dry_run),
    }


def _bounded(fn, timeout: float):
    """Run `fn` with a wall-clock bound. The platform storage client waits up to 300 s per connect
    with five retries, which must not hold a bootstrap job or the operations check hostage."""
    outcome: dict[str, Any] = {}

    def run():
        try:
            outcome["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 - re-raised in the caller's thread
            outcome["error"] = exc

    worker = threading.Thread(target=run, name="omega-hub-storage", daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(f"object storage did not answer within {timeout:g} s")
    if "error" in outcome:
        raise outcome["error"]
    return outcome["value"]


def _unreachable(exc: Exception) -> bool:
    """Storage not listening yet (connection refused or reset), as opposed to an answer."""
    from urllib3.exceptions import HTTPError as Urllib3Error

    return isinstance(exc, (ConnectionError, Urllib3Error)) and not hasattr(exc, "code")


def _refused(exc: Exception) -> bool:
    """A refused or reset connection, and nothing else, is behind this error.

    urllib3 wraps the socket error, so the whole chain is read. A timeout, name lookup,
    TLS or proxy failure anywhere in it wins: a retry would only delay the page.
    """
    from urllib3 import exceptions as urllib3_errors

    refused = False
    seen: set[int] = set()
    pending: list[object] = [exc]
    while pending:
        error = pending.pop()
        if not isinstance(error, BaseException) or id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(
            error,
            (
                socket.gaierror,
                ssl.SSLError,
                urllib3_errors.NameResolutionError,
                urllib3_errors.ProxyError,
                urllib3_errors.SSLError,
            ),
        ):
            return False
        # urllib3 derives NewConnectionError, its wrapper for a refused connection, from
        # its timeout errors. Its cause says which failure it was.
        timed_out = isinstance(error, (TimeoutError, urllib3_errors.TimeoutError))
        if timed_out and not isinstance(error, urllib3_errors.NewConnectionError):
            return False
        if isinstance(error, (ConnectionRefusedError, ConnectionResetError)):
            refused = True
        pending += [error.__cause__, error.__context__, *error.args]
        pending.append(getattr(error, "reason", None))
    return refused


def reconcile(
    *,
    timeout: float = RECONCILE_TIMEOUT_SECONDS,
    client=None,
    wait_for_storage: bool = False,
) -> dict[str, Any]:
    """Make the configured bucket ready if this process may; report, never raise.

    `wait_for_storage` retries while the endpoint refuses connections, within `timeout`: the
    standalone image starts its MinIO beside the bootstrap, which does not wait for it.
    Without it (the operations check) a refused or reset connection is tried
    `CHECK_ATTEMPTS` times, also within `timeout`. Any other failure, a timeout
    included, is reported at once.
    """
    kind = conf.storage_kind()
    if kind != "object":
        return {"ready": True, "kind": kind}
    bucket = conf.bucket()
    deadline = time.monotonic() + timeout
    attempt = 0
    while True:
        attempt += 1
        try:
            if client is None:
                from tfc.utils.storage_client import get_storage_client

                client = get_storage_client()
            result = _bounded(
                lambda c=client: provision(c, bucket),
                max(deadline - time.monotonic(), 0.1),
            )
            _clear_not_ready_log(bucket)
            return {"kind": kind, **result}
        except Exception as exc:  # noqa: BLE001 - every failure is reported as "not ready"
            retry = wait_for_storage or (attempt < CHECK_ATTEMPTS and _refused(exc))
            if retry and _unreachable(exc) and time.monotonic() + 2 < deadline:
                time.sleep(2)
                continue
            if isinstance(exc, TimeoutError):
                problem = f"object storage did not answer within {timeout:g} s"
            elif isinstance(exc, StorageNotProvisioned):
                problem = str(exc)
            else:
                problem = f"{_code(exc)}: {exc}"
            if _should_log_not_ready(bucket):
                logger.warning(
                    "omega_hub_storage_not_ready",
                    bucket=bucket,
                    problem=problem[:500],
                )
            return {
                "ready": False,
                "kind": kind,
                "bucket": bucket,
                "problems": [problem[:500]],
            }


def provision_after_migrate(sender=None, **kwargs) -> dict[str, Any] | None:
    """`post_migrate` receiver: provision the bucket in the bootstrap step of every deploy shape.

    A failure does not fail the migration (the rest of the platform does not depend on the Hub's
    bucket); it is printed with the bootstrap output, and the operations check retries and pages.
    """
    from django.conf import settings

    if (
        getattr(settings, "TESTING", False)
        or not conf.profile_enabled()
        or conf.storage_kind() != "object"
    ):
        # The test settings provision nothing at test-database creation; tests call this directly.
        return None
    result = reconcile(timeout=BOOTSTRAP_TIMEOUT_SECONDS, wait_for_storage=True)
    stdout = kwargs.get("stdout")
    if stdout is not None and kwargs.get("verbosity", 1):
        if result["ready"]:
            stdout.write(
                f"Omega Hub storage: bucket {result['bucket']} is ready (versioned, object lock).\n"
            )
        else:
            stdout.write(
                f"Omega Hub storage NOT ready: {'; '.join(result['problems'])}. Uploads answer 503 until it "
                "is fixed; the operations check retries every 5 minutes and pages the maintainers.\n"
            )
    if result["ready"]:
        result["bundleLocks"] = _renew_bundle_locks(
            stdout if kwargs.get("verbosity", 1) else None
        )
    return result


def _renew_bundle_locks(stdout) -> dict[str, Any]:
    """Renew live bundles' locks at bootstrap, so a deploy that adds renewal (or restores a database)
    is not paged `omega_hub_bundle_lock_renewal_overdue` until the first nightly retention run. Like
    provisioning, a failure never fails the migration: the nightly run retries and the page stands."""
    from omega_hub.services import bundle_locks

    try:
        locks = bundle_locks.renew_due()
    except Exception as exc:  # noqa: BLE001 - before the tables exist, or storage refusing; retried nightly
        logger.warning(
            "omega_hub_bundle_lock_bootstrap_failed",
            error=f"{exc.__class__.__name__}: {exc}"[:300],
        )
        return {
            "renewed": 0,
            "failed": 0,
            "applies": None,
            "error": exc.__class__.__name__,
        }
    if stdout is not None and locks["applies"]:
        failed = (
            f" ({locks['failed']} failed; the nightly retention run retries)"
            if locks["failed"]
            else ""
        )
        stdout.write(
            f"Omega Hub storage: renewed the lock on {locks['renewed']} live bundles{failed}.\n"
        )
    return locks
