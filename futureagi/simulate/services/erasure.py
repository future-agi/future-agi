"""Organization erasure cleanup for simulation environment object storage.

Soft-deleting a harness environment leaves its stored objects intact. Only
hard-erasing the owning organization (via ``hard_erase_organization`` or
``Organization.delete()``) enqueues durable, resumable background tasks after
transaction commit to purge the organization's stored environment objects,
including chunked per-execution
``harness-bundles/hosted-runner-jobs/<test_execution_id>/`` prefixes,
per-project ``call-recordings/<project_id>/`` prefixes, and call-scoped
recording prefixes derived from call IDs, and provider call IDs that pass
the ownership check.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Iterable, Iterator
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from minio.deleteobjects import DeleteObject
from minio.error import MinioException, S3Error
from urllib3.exceptions import HTTPError

from tfc.utils.private_storage import resolve_private_bucket
from tfc.utils.storage_client import PRIVATE_PREFIXES, get_storage_client
from tracer.models.observability_provider import ProviderChoices

logger = logging.getLogger(__name__)

# S3 DeleteObjects accepts at most 1,000 keys per request.
DEFAULT_BATCH_SIZE = 1000
DEFAULT_MAX_BATCHES = 50
HOSTED_RUNNER_JOB_ERASE_CHUNK_SIZE = 2000
_BULK_VALIDATION_CHUNK_SIZE = 1000

# Execution-keyed hosted-runner bundle prefix: objects live under
# ``harness-bundles/hosted-runner-jobs/<test_execution_id>/...``.
HOSTED_RUNNER_JOBS_PREFIX = "harness-bundles/hosted-runner-jobs/"
ALK_SIM_RECORDINGS_PREFIX = "alk-sim/recordings/"
CALL_RECORDINGS_PREFIX = "call-recordings/"
UNKNOWN_PROJECT_RECORDING_SEGMENT = "unknown-project"
UNKNOWN_PROJECT_RECORDING_PROVIDERS: tuple[str, ...] = tuple(
    dict.fromkeys(
        [
            *(str(choice).lower() for choice in ProviderChoices.values),
            "unknown-provider",
        ]
    )
)
# Size recording chunks so a chunk of all-empty listings stays around ~500
# list calls and completes well within the 300-second task time limit.
_RECORDING_EMPTY_LIST_BUDGET = 500
PROJECT_RECORDING_ERASE_CHUNK_SIZE = _RECORDING_EMPTY_LIST_BUDGET
CALL_RECORDING_ERASE_CHUNK_SIZE = max(
    1,
    _RECORDING_EMPTY_LIST_BUDGET // (2 + len(UNKNOWN_PROJECT_RECORDING_PROVIDERS)),
)
PROVIDER_CALL_RECORDING_ERASE_CHUNK_SIZE = _RECORDING_EMPTY_LIST_BUDGET
_SAFE_PROVIDER_CALL_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")

# Org-keyed object-key roots where simulation environment artifacts are stored
# under ``<prefix><organization_id>/...``. Roots in ``PRIVATE_PREFIXES`` live in
# the private bucket (older objects may still be in UPLOAD_BUCKET_NAME); the
# rest live in UPLOAD_BUCKET_NAME.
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
    "harness-build-checkpoints/",
    "harness-design-documents/",
    "harness-trial-media/",
    "alk-harness/",
    "environment-source-imports/",
    "environment-source-snapshots/",
    "environment-contracts/",
    "rl-logs/",
    ALK_SIM_RECORDINGS_PREFIX,
    CALL_RECORDINGS_PREFIX,
)

# Private prefixes from ``tfc.utils.storage_client.PRIVATE_PREFIXES`` that are
# intentionally outside simulation environment storage, with ownership rationale.
NON_ENVIRONMENT_PRIVATE_PREFIXES: dict[str, str] = {
    "agent-fix/": "Agent fix-run artifacts owned by the agent-fix service.",
    "code-archives/": "Connected repository and uploaded agent code archives.",
    "falcon-ai/": "Falcon AI assistant uploads owned by ee.falcon_ai.",
    "agent-contracts/": "Agent contract artifacts owned by agent contracts.",
    "knowledge-base/": "Knowledge base documents owned by model_hub.",
    "compare/": "Dataset comparison page snapshots owned by model_hub.",
}

_MISSING_OBJECT_CODES = frozenset({"NoSuchBucket", "NoSuchKey"})
_STORAGE_ERRORS = (S3Error, MinioException, HTTPError, OSError)


class EnvironmentStoragePurgeError(RuntimeError):
    """Raised after a purge window finishes when one or more targets reported storage errors."""

    def __init__(
        self,
        message: str,
        *,
        result: dict[str, int | bool | None],
        failed_prefixes: tuple[str, ...] = (),
    ) -> None:
        super().__init__(message)
        self.result = result
        self.failed_prefixes = failed_prefixes


def _clean_segment(value: object) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    text = str(value).strip()
    if not text or "/" in text or "\\" in text or text in (".", ".."):
        return None
    return text


def _safe_provider_call_id(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    if not _SAFE_PROVIDER_CALL_ID_RE.fullmatch(value):
        return None
    if value == UNKNOWN_PROJECT_RECORDING_SEGMENT:
        return None
    return value


def _parse_uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(value)
    except (ValueError, AttributeError, TypeError):
        return None


def _filter_owned_provider_call_ids(
    org_key: str,
    candidates: list[str],
    *,
    using: str,
) -> list[str]:
    """Validate candidate ``service_provider_call_id`` values in bulk.

    Always use this before deleting by a provider call ID. Drops any ID that
    matches an existing organization, project, call execution, or call snapshot
    ID, or that is referenced by a call outside ``org_key``.
    """
    if not candidates:
        return []

    from accounts.models.organization import Organization
    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot
    from tracer.models.project import Project

    uuid_by_candidate: dict[str, uuid.UUID] = {}
    unique_uuids: list[uuid.UUID] = []
    seen_uuids: set[uuid.UUID] = set()
    for candidate in candidates:
        parsed = _parse_uuid(candidate)
        if parsed is not None:
            uuid_by_candidate[candidate] = parsed
            if parsed not in seen_uuids:
                seen_uuids.add(parsed)
                unique_uuids.append(parsed)

    blocked_uuids: set[uuid.UUID] = set()
    for offset in range(0, len(unique_uuids), _BULK_VALIDATION_CHUNK_SIZE):
        chunk = unique_uuids[offset : offset + _BULK_VALIDATION_CHUNK_SIZE]
        blocked_uuids.update(
            Organization._base_manager.using(using)
            .filter(id__in=chunk)
            .values_list("id", flat=True)
        )
        blocked_uuids.update(
            Project.with_simulation.using(using)
            .filter(id__in=chunk)
            .values_list("id", flat=True)
        )
        blocked_uuids.update(
            CallExecution._base_manager.using(using)
            .filter(id__in=chunk)
            .values_list("id", flat=True)
        )
        blocked_uuids.update(
            CallExecutionSnapshot._base_manager.using(using)
            .filter(id__in=chunk)
            .values_list("id", flat=True)
        )
        blocked_uuids.update(
            CallExecutionSnapshot._base_manager.using(using)
            .filter(call_execution_id__in=chunk)
            .values_list("call_execution_id", flat=True)
        )

    remaining = [
        candidate
        for candidate in candidates
        if uuid_by_candidate.get(candidate) not in blocked_uuids
    ]
    if not remaining:
        return []

    other_org_call_q = Q(test_execution__run_test__organization_id__isnull=True) | ~Q(
        test_execution__run_test__organization_id=org_key
    )
    other_org_snap_q = Q(
        call_execution__test_execution__run_test__organization_id__isnull=True
    ) | ~Q(call_execution__test_execution__run_test__organization_id=org_key)

    shared_ids: set[str] = set()
    for offset in range(0, len(remaining), _BULK_VALIDATION_CHUNK_SIZE):
        id_chunk = remaining[offset : offset + _BULK_VALIDATION_CHUNK_SIZE]
        shared_ids.update(
            value
            for value in CallExecution._base_manager.using(using)
            .filter(service_provider_call_id__in=id_chunk)
            .filter(other_org_call_q)
            .values_list("service_provider_call_id", flat=True)
            if isinstance(value, str)
        )
        shared_ids.update(
            value
            for value in CallExecutionSnapshot._base_manager.using(using)
            .filter(service_provider_call_id__in=id_chunk)
            .filter(other_org_snap_q)
            .values_list("service_provider_call_id", flat=True)
            if isinstance(value, str)
        )

    return [candidate for candidate in remaining if candidate not in shared_ids]


def _collect_call_recording_ids(
    org_id: object,
    *,
    using: str,
) -> tuple[list[str], list[str]]:
    """Collect call IDs, and provider call IDs that pass the ownership check, before cascade delete."""
    org_key = _clean_segment(org_id)
    if not org_key:
        return [], []

    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    call_ids: list[str] = []
    seen_calls: set[str] = set()
    provider_candidates: list[str] = []
    seen_providers: set[str] = set()

    def _add_provider_candidate(raw_value: object) -> None:
        safe = _safe_provider_call_id(raw_value)
        if safe and safe not in seen_providers:
            seen_providers.add(safe)
            provider_candidates.append(safe)

    call_rows = (
        CallExecution._base_manager.using(using)
        .filter(test_execution__run_test__organization_id=org_key)
        .values_list("id", "service_provider_call_id")
        .iterator(chunk_size=1000)
    )
    for raw_call_id, provider_call_id in call_rows:
        call_id = _clean_segment(raw_call_id)
        if call_id and call_id not in seen_calls:
            seen_calls.add(call_id)
            call_ids.append(call_id)
        _add_provider_candidate(provider_call_id)

    snapshot_provider_ids = (
        CallExecutionSnapshot._base_manager.using(using)
        .filter(call_execution__test_execution__run_test__organization_id=org_key)
        .exclude(service_provider_call_id__isnull=True)
        .exclude(service_provider_call_id="")
        .values_list("service_provider_call_id", flat=True)
        .iterator(chunk_size=1000)
    )
    for provider_call_id in snapshot_provider_ids:
        _add_provider_candidate(provider_call_id)

    owned_provider_ids = _filter_owned_provider_call_ids(
        org_key, provider_candidates, using=using
    )
    return call_ids, owned_provider_ids


def hosted_runner_job_prefixes(test_execution_ids: Iterable[object]) -> tuple[str, ...]:
    """Return deduplicated hosted-runner-jobs prefixes for ``test_execution_ids``."""
    prefixes: list[str] = []
    seen_execs: set[str] = set()
    for exec_id in test_execution_ids or ():
        exec_key = str(exec_id or "").strip()
        if exec_key and exec_key not in seen_execs:
            seen_execs.add(exec_key)
            prefixes.append(f"{HOSTED_RUNNER_JOBS_PREFIX}{exec_key}/")
    return tuple(prefixes)


def project_recording_prefixes(project_ids: Iterable[object]) -> tuple[str, ...]:
    """Return deduplicated project-scoped call-recording prefixes for ``project_ids``."""
    prefixes: list[str] = []
    seen_projects: set[str] = set()
    for project_id in project_ids or ():
        project_key = _clean_segment(project_id)
        if project_key and project_key not in seen_projects:
            seen_projects.add(project_key)
            prefixes.append(f"{CALL_RECORDINGS_PREFIX}{project_key}/")
    return tuple(prefixes)


def call_recording_prefixes(call_ids: Iterable[object]) -> tuple[str, ...]:
    """Return deduplicated call-scoped recording prefixes for ``call_ids``."""
    prefixes: list[str] = []
    seen_calls: set[str] = set()
    for raw_call_id in call_ids or ():
        call_key = _clean_segment(raw_call_id)
        if not call_key or call_key in seen_calls:
            continue
        seen_calls.add(call_key)
        prefixes.append(f"{ALK_SIM_RECORDINGS_PREFIX}{call_key}/")
        prefixes.append(f"{CALL_RECORDINGS_PREFIX}{call_key}/")
        for provider in UNKNOWN_PROJECT_RECORDING_PROVIDERS:
            prefixes.append(
                f"{CALL_RECORDINGS_PREFIX}{UNKNOWN_PROJECT_RECORDING_SEGMENT}/{provider}/{call_key}/"
            )
    return tuple(prefixes)


def provider_call_recording_prefixes(
    provider_call_ids: Iterable[object],
) -> tuple[str, ...]:
    """Return deduplicated provider-call recording prefixes for validated IDs."""
    prefixes: list[str] = []
    seen_ids: set[str] = set()
    for raw_id in provider_call_ids or ():
        provider_key = _safe_provider_call_id(raw_id)
        if provider_key and provider_key not in seen_ids:
            seen_ids.add(provider_key)
            prefixes.append(f"{CALL_RECORDINGS_PREFIX}{provider_key}/")
    return tuple(prefixes)


def organization_environment_prefixes(
    organization_id: object,
    test_execution_ids: Iterable[object] = (),
    project_ids: Iterable[object] = (),
    call_ids: Iterable[object] = (),
    provider_call_ids: Iterable[object] = (),
) -> tuple[str, ...]:
    """Return all object-key prefixes to purge for ``organization_id``."""
    org_key = str(organization_id or "").strip()
    if not org_key:
        return ()
    prefixes = [f"{prefix}{org_key}/" for prefix in ENVIRONMENT_STORAGE_PREFIXES]
    prefixes.extend(hosted_runner_job_prefixes(test_execution_ids))
    prefixes.extend(project_recording_prefixes(project_ids))
    prefixes.extend(call_recording_prefixes(call_ids))
    prefixes.extend(provider_call_recording_prefixes(provider_call_ids))
    return tuple(prefixes)


def _erasure_targets(prefixes: tuple[str, ...]) -> list[tuple[str, str]]:
    """``(bucket, prefix)`` pairs to purge, in order.

    Private prefixes are purged from the private bucket and, when it is a
    different bucket, from UPLOAD_BUCKET_NAME too: objects written before the
    private bucket existed stay there until backfilled, whatever the read
    fallback setting is, and erasure has to remove them as well.
    """
    upload_bucket = str(getattr(settings, "UPLOAD_BUCKET_NAME", "") or "").strip()
    private_bucket = ""
    if any(prefix.startswith(PRIVATE_PREFIXES) for prefix in prefixes):
        private_bucket = resolve_private_bucket()
    targets: list[tuple[str, str]] = []
    for prefix in prefixes:
        if prefix.startswith(PRIVATE_PREFIXES):
            buckets = [private_bucket] if private_bucket else []
            if upload_bucket and upload_bucket.lower() != private_bucket.lower():
                buckets.append(upload_bucket)
        else:
            buckets = [upload_bucket] if upload_bucket else []
        targets.extend((bucket, prefix) for bucket in buckets)
    return targets


def _listed_objects(client: Any, bucket: str, prefix: str) -> Iterator[Any]:
    """Objects under ``prefix``; none when the bucket or prefix is missing.

    The listing is lazy, so a missing bucket is reported while iterating: catch
    it there, so a private bucket that does not exist yet does not stop the
    purge before it reaches the upload bucket.
    """
    try:
        yield from client.list_objects(bucket, prefix=prefix, recursive=True)
    except S3Error as exc:
        if exc.code not in _MISSING_OBJECT_CODES:
            raise


def _delete_batch(
    client: Any, bucket: str, keys: list[str], organization_id: object
) -> tuple[int, int]:
    """Delete a batch of keys via ``remove_objects``. Returns ``(removed, errors)``."""
    if not keys:
        return 0, 0
    delete_list = [DeleteObject(key) for key in keys]
    error_count = 0
    try:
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
    except _STORAGE_ERRORS as exc:
        if isinstance(exc, S3Error) and exc.code in _MISSING_OBJECT_CODES:
            return len(keys), 0
        logger.warning(
            "simulate_environment_erasure_remove_batch_failed organization_id=%s bucket=%s batch_size=%s",
            organization_id,
            bucket,
            len(keys),
            exc_info=True,
        )
        return 0, len(keys)
    return len(keys) - error_count, error_count


def purge_organization_environment_storage(
    organization_id: object,
    *,
    include_org_prefixes: bool = True,
    test_execution_ids: Iterable[object] = (),
    project_ids: Iterable[object] = (),
    call_ids: Iterable[object] = (),
    provider_call_ids: Iterable[object] = (),
    prefix_cursor: int = 0,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, int | bool | None]:
    """Delete stored environment objects for ``organization_id`` in bounded batches.

    Uses paginated ``list_objects`` + batch ``remove_objects`` with a
    ``prefix_cursor`` so large organizations drain across multiple resumable
    task invocations without starving later prefixes. A partial batch failure
    records the error and continues deleting later batches in the same prefix;
    a prefix stops early only when an entire batch fails or listing fails,
    while remaining prefixes continue cleaning and
    ``EnvironmentStoragePurgeError`` is raised at the end of the window.
    """
    all_prefixes: list[str] = []
    if include_org_prefixes:
        all_prefixes.extend(organization_environment_prefixes(organization_id))
    all_prefixes.extend(hosted_runner_job_prefixes(test_execution_ids))
    all_prefixes.extend(project_recording_prefixes(project_ids))
    all_prefixes.extend(call_recording_prefixes(call_ids))
    all_prefixes.extend(provider_call_recording_prefixes(provider_call_ids))

    targets = _erasure_targets(tuple(all_prefixes))
    start_index = max(0, int(prefix_cursor))
    if start_index >= len(targets):
        return {
            "removed": 0,
            "errors": 0,
            "has_more": False,
            "next_prefix_cursor": None,
        }

    client = get_storage_client()
    effective_batch_size = max(1, min(int(batch_size), DEFAULT_BATCH_SIZE))
    effective_max_batches = max(1, int(max_batches))

    removed = 0
    errors = 0
    batches_used = 0
    has_more = False
    next_prefix_cursor: int | None = None
    failed_prefixes: list[str] = []

    for idx in range(start_index, len(targets)):
        bucket, prefix = targets[idx]
        if batches_used >= effective_max_batches:
            has_more = True
            next_prefix_cursor = idx
            break

        prefix_failed = False
        stop_prefix = False
        chunk: list[str] = []
        try:
            for item in _listed_objects(client, bucket, prefix):
                object_name = getattr(item, "object_name", None)
                if not isinstance(object_name, str) or not object_name.startswith(
                    prefix
                ):
                    continue
                chunk.append(object_name)
                if len(chunk) >= effective_batch_size:
                    if batches_used >= effective_max_batches:
                        has_more = True
                        next_prefix_cursor = idx
                        chunk = []
                        break
                    batch_removed, batch_errors = _delete_batch(
                        client, bucket, chunk, organization_id
                    )
                    removed += batch_removed
                    errors += batch_errors
                    batches_used += 1
                    chunk = []
                    if batch_errors > 0:
                        prefix_failed = True
                        if batch_removed == 0:
                            stop_prefix = True
                            break
        except _STORAGE_ERRORS:
            errors += 1
            prefix_failed = True
            stop_prefix = True
            chunk = []
            logger.warning(
                "simulate_environment_erasure_list_failed organization_id=%s bucket=%s prefix=%s",
                organization_id,
                bucket,
                prefix,
                exc_info=True,
            )

        if chunk and not stop_prefix:
            if batches_used >= effective_max_batches:
                has_more = True
                next_prefix_cursor = idx
            else:
                batch_removed, batch_errors = _delete_batch(
                    client, bucket, chunk, organization_id
                )
                removed += batch_removed
                errors += batch_errors
                batches_used += 1
                if batch_errors > 0:
                    prefix_failed = True

        if prefix_failed:
            failed_prefixes.append(prefix)

        if has_more:
            break

    result: dict[str, int | bool | None] = {
        "removed": removed,
        "errors": errors,
        "has_more": has_more,
        "next_prefix_cursor": next_prefix_cursor,
    }
    logger.info(
        "simulate_environment_storage_purged organization_id=%s removed=%s errors=%s failed_prefixes=%s has_more=%s next_prefix_cursor=%s",
        organization_id,
        removed,
        errors,
        len(failed_prefixes),
        has_more,
        next_prefix_cursor,
    )
    if errors > 0:
        raise EnvironmentStoragePurgeError(
            f"Failed to remove {errors} environment storage object(s) for organization {organization_id}",
            result=result,
            failed_prefixes=tuple(dict.fromkeys(failed_prefixes)),
        )
    return result


def _enqueue_chunked_purge(
    organization_id: str,
    *,
    scope: str,
    arg_name: str,
    items: list[str],
    chunk_size: int,
) -> None:
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    step = max(1, int(chunk_size))
    for offset in range(0, len(items), step):
        chunk = items[offset : offset + step]
        try:
            purge_organization_environment_storage_task.delay(
                organization_id,
                include_org_prefixes=False,
                **{arg_name: chunk},
            )
            logger.info(
                "simulate_environment_storage_erasure_enqueued organization_id=%s scope=%s chunk_size=%s offset=%s",
                organization_id,
                scope,
                len(chunk),
                offset,
            )
        except Exception:  # noqa: BLE001 - continue enqueueing remaining chunks
            logger.exception(
                "simulate_environment_storage_erasure_enqueue_failed organization_id=%s scope=%s offset=%s",
                organization_id,
                scope,
                offset,
            )


def _enqueue_organization_environment_purge(
    organization_id: str,
    test_execution_ids: list[str] | None = None,
    *,
    project_ids: list[str] | None = None,
    call_ids: list[str] | None = None,
    provider_call_ids: list[str] | None = None,
) -> None:
    """Enqueue durable background tasks to purge org, execution, project, and call recording prefixes.

    Always enqueues the org-keyed prefixes task independently so large
    execution or call counts never starve or block org-keyed cleanup, then
    enqueues bounded chunks for per-execution, per-project, per-call, and
    per-provider-call prefixes.
    """
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    try:
        purge_organization_environment_storage_task.delay(organization_id)
        logger.info(
            "simulate_environment_storage_erasure_enqueued organization_id=%s scope=org",
            organization_id,
        )
    except Exception:  # noqa: BLE001 - log visibly without breaking post-commit
        logger.exception(
            "simulate_environment_storage_erasure_enqueue_failed organization_id=%s scope=org",
            organization_id,
        )

    exec_ids = list(test_execution_ids or ())
    if exec_ids:
        _enqueue_chunked_purge(
            organization_id,
            scope="hosted_runner_jobs",
            arg_name="test_execution_ids",
            items=exec_ids,
            chunk_size=HOSTED_RUNNER_JOB_ERASE_CHUNK_SIZE,
        )

    proj_ids = list(project_ids or ())
    if proj_ids:
        _enqueue_chunked_purge(
            organization_id,
            scope="project_recordings",
            arg_name="project_ids",
            items=proj_ids,
            chunk_size=PROJECT_RECORDING_ERASE_CHUNK_SIZE,
        )

    rec_call_ids = list(call_ids or ())
    if rec_call_ids:
        _enqueue_chunked_purge(
            organization_id,
            scope="call_recordings",
            arg_name="call_ids",
            items=rec_call_ids,
            chunk_size=CALL_RECORDING_ERASE_CHUNK_SIZE,
        )

    rec_provider_ids = list(provider_call_ids or ())
    if rec_provider_ids:
        _enqueue_chunked_purge(
            organization_id,
            scope="provider_call_recordings",
            arg_name="provider_call_ids",
            items=rec_provider_ids,
            chunk_size=PROVIDER_CALL_RECORDING_ERASE_CHUNK_SIZE,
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
    from tracer.models.project import Project

    test_execution_ids = [
        str(exec_id)
        for exec_id in TestExecution._base_manager.using(using)
        .filter(run_test__organization_id=org_id)
        .values_list("id", flat=True)
    ]
    project_ids = [
        str(project_id)
        for project_id in Project.with_simulation.using(using)
        .filter(organization_id=org_id)
        .values_list("id", flat=True)
    ]
    call_ids, provider_call_ids = _collect_call_recording_ids(org_id, using=using)
    org_id_str = str(org_id)
    transaction.on_commit(
        lambda: _enqueue_organization_environment_purge(
            org_id_str,
            test_execution_ids=test_execution_ids,
            project_ids=project_ids,
            call_ids=call_ids,
            provider_call_ids=provider_call_ids,
        ),
        using=using,
    )
