"""Organization erasure cleanup for simulation environment object storage.

Soft-deleting a harness environment leaves its stored objects intact. Only
hard-erasing the owning organization (via ``hard_erase_organization`` or
``Organization.delete()``) enqueues a durable, resumable background task after
transaction commit to purge the organization's stored environment objects,
including per-execution ``harness-bundles/hosted-runner-jobs/<test_execution_id>/``
prefixes collected before cascade deletion.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from minio.deleteobjects import DeleteObject
from minio.error import S3Error

from tfc.utils.storage_client import get_storage_client

logger = logging.getLogger(__name__)

# S3 DeleteObjects accepts at most 1,000 keys per request.
DEFAULT_BATCH_SIZE = 1000
DEFAULT_MAX_BATCHES = 50

# Execution-keyed hosted-runner bundle prefix: objects live under
# ``harness-bundles/hosted-runner-jobs/<test_execution_id>/...``.
HOSTED_RUNNER_JOBS_PREFIX = "harness-bundles/hosted-runner-jobs/"

# Org-keyed object-key roots in UPLOAD_BUCKET_NAME where simulation environment
# artifacts are stored under ``<prefix><organization_id>/...``.
ENVIRONMENT_STORAGE_PREFIXES: tuple[str, ...] = (
    "harness-customizations/",
    "harness-environments/",
    "harness-suites/",
    "harness-authoring/",
    "harness-assembled/",
    "harness-sealed/",
    "harness-bundles/",
    "harness-bundle-uploads/",
    "harness-releases/",
    "harness-sources/",
    "harness-conversations/",
    "harness-diagnostics/",
    "harness-design-documents/",
    "harness-trial-media/",
    "alk-harness/",
    "environment-source-imports/",
    "environment-source-snapshots/",
    "environment-contracts/",
    "rl-logs/",
)

# Private prefixes from ``tfc.utils.storage_client.PRIVATE_PREFIXES`` that are
# intentionally outside simulation environment storage, with ownership rationale.
NON_ENVIRONMENT_PRIVATE_PREFIXES: dict[str, str] = {
    "agent-fix/": "Agent fix-run artifacts owned by the agent-fix service.",
    "code-archives/": "Connected repository and uploaded agent code archives.",
    "falcon-ai/": "Falcon AI assistant uploads owned by ee.falcon_ai.",
    "agent-contracts/": "Agent contract artifacts owned by agent contracts.",
    "knowledge-base/": "Knowledge base documents owned by model_hub.",
}

_MISSING_OBJECT_CODES = frozenset({"NoSuchBucket", "NoSuchKey"})


def organization_environment_prefixes(
    organization_id: object,
    test_execution_ids: Iterable[object] = (),
) -> tuple[str, ...]:
    """Return all object-key prefixes to purge for ``organization_id``."""
    org_key = str(organization_id or "").strip()
    if not org_key:
        return ()
    prefixes = [f"{prefix}{org_key}/" for prefix in ENVIRONMENT_STORAGE_PREFIXES]
    seen_execs: set[str] = set()
    for exec_id in test_execution_ids or ():
        exec_key = str(exec_id or "").strip()
        if exec_key and exec_key not in seen_execs:
            seen_execs.add(exec_key)
            prefixes.append(f"{HOSTED_RUNNER_JOBS_PREFIX}{exec_key}/")
    return tuple(prefixes)


def _delete_batch(
    client: Any, bucket: str, keys: list[str], organization_id: object
) -> tuple[int, int]:
    """Delete a batch of keys via ``remove_objects``. Returns ``(removed, errors)``."""
    if not keys:
        return 0, 0
    delete_list = [DeleteObject(key) for key in keys]
    error_count = 0
    for delete_err in client.remove_objects(bucket, delete_list):
        code = getattr(delete_err, "code", None)
        if code in _MISSING_OBJECT_CODES:
            continue
        error_count += 1
        logger.warning(
            "simulate_environment_erasure_remove_failed organization_id=%s key=%s code=%s",
            organization_id,
            getattr(delete_err, "name", None),
            code,
        )
    return len(keys) - error_count, error_count


def purge_organization_environment_storage(
    organization_id: object,
    *,
    test_execution_ids: Iterable[object] = (),
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, int | bool]:
    """Delete stored environment objects for ``organization_id`` in bounded batches.

    Uses paginated ``list_objects`` + batch ``remove_objects`` so large
    organizations can be drained across multiple resumable task invocations.
    Raises on transient storage errors so the caller's retry policy re-runs.
    """
    prefixes = organization_environment_prefixes(
        organization_id, test_execution_ids=test_execution_ids
    )
    if not prefixes:
        return {"removed": 0, "errors": 0, "has_more": False}

    bucket = getattr(settings, "UPLOAD_BUCKET_NAME", None)
    if not bucket:
        return {"removed": 0, "errors": 0, "has_more": False}

    client = get_storage_client()
    effective_batch_size = max(1, min(int(batch_size), DEFAULT_BATCH_SIZE))
    effective_max_batches = max(1, int(max_batches))

    removed = 0
    errors = 0
    batches_used = 0
    has_more = False

    for prefix in prefixes:
        if batches_used >= effective_max_batches:
            has_more = True
            break

        try:
            objects = client.list_objects(bucket, prefix=prefix, recursive=True)
        except S3Error as exc:
            if exc.code in _MISSING_OBJECT_CODES:
                continue
            raise

        chunk: list[str] = []
        for item in objects:
            object_name = getattr(item, "object_name", None)
            if not isinstance(object_name, str) or not object_name.startswith(prefix):
                continue
            chunk.append(object_name)
            if len(chunk) >= effective_batch_size:
                if batches_used >= effective_max_batches:
                    has_more = True
                    chunk = []
                    break
                batch_removed, batch_errors = _delete_batch(
                    client, bucket, chunk, organization_id
                )
                removed += batch_removed
                errors += batch_errors
                batches_used += 1
                chunk = []

        if chunk:
            if batches_used >= effective_max_batches:
                has_more = True
            else:
                batch_removed, batch_errors = _delete_batch(
                    client, bucket, chunk, organization_id
                )
                removed += batch_removed
                errors += batch_errors
                batches_used += 1

        if has_more:
            break

    result: dict[str, int | bool] = {
        "removed": removed,
        "errors": errors,
        "has_more": has_more,
    }
    logger.info(
        "simulate_environment_storage_purged organization_id=%s removed=%s errors=%s has_more=%s",
        organization_id,
        removed,
        errors,
        has_more,
    )
    if errors > 0:
        raise RuntimeError(
            f"Failed to remove {errors} environment storage object(s) for organization {organization_id}"
        )
    return result


def _enqueue_organization_environment_purge(
    organization_id: str,
    test_execution_ids: list[str] | None = None,
) -> None:
    """Enqueue the durable background task to purge environment storage."""
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    try:
        purge_organization_environment_storage_task.delay(
            organization_id,
            test_execution_ids=test_execution_ids or [],
        )
        logger.info(
            "simulate_environment_storage_erasure_enqueued organization_id=%s executions=%s",
            organization_id,
            len(test_execution_ids or ()),
        )
    except Exception:  # noqa: BLE001 - log visibly without breaking post-commit
        logger.exception(
            "simulate_environment_storage_erasure_enqueue_failed organization_id=%s",
            organization_id,
        )


@receiver(
    pre_delete,
    sender="accounts.Organization",
    dispatch_uid="simulate_erase_organization_environment_storage",
)
def erase_organization_environment_storage(sender, instance, using, **kwargs) -> None:
    """Schedule durable post-commit removal of environment storage on org erase."""
    org_id = getattr(instance, "pk", None)
    if not org_id:
        return
    from simulate.models.test_execution import TestExecution

    test_execution_ids = [
        str(exec_id)
        for exec_id in TestExecution._base_manager.using(using)
        .filter(run_test__organization_id=org_id)
        .values_list("id", flat=True)
    ]
    org_id_str = str(org_id)
    transaction.on_commit(
        lambda: _enqueue_organization_environment_purge(
            org_id_str, test_execution_ids=test_execution_ids
        ),
        using=using,
    )
