"""Organization erasure cleanup for simulation environment object storage.

Soft-deleting a harness environment leaves its stored objects intact. Only
hard-erasing the owning organization (via ``hard_erase_organization`` or
``Organization.delete()``) enqueues durable, resumable background tasks after
transaction commit to purge the organization's stored environment objects,
including chunked per-execution
``harness-bundles/hosted-runner-jobs/<test_execution_id>/`` prefixes,
per-project ``call-recordings/<project_id>/`` prefixes, and older call-scoped
recording keys collected before cascade deletion.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import urlparse

from django.conf import settings
from django.db import transaction
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from minio.deleteobjects import DeleteObject
from minio.error import MinioException, S3Error
from urllib3.exceptions import HTTPError

from tfc.utils.private_storage import resolve_private_bucket
from tfc.utils.storage_client import (
    PRIVATE_PREFIXES,
    extract_object_key,
    get_storage_client,
)

logger = logging.getLogger(__name__)

# S3 DeleteObjects accepts at most 1,000 keys per request.
DEFAULT_BATCH_SIZE = 1000
DEFAULT_MAX_BATCHES = 50
HOSTED_RUNNER_JOB_ERASE_CHUNK_SIZE = 2000
RECORDING_KEYS_ERASE_CHUNK_SIZE = 2000

# Execution-keyed hosted-runner bundle prefix: objects live under
# ``harness-bundles/hosted-runner-jobs/<test_execution_id>/...``.
HOSTED_RUNNER_JOBS_PREFIX = "harness-bundles/hosted-runner-jobs/"
ALK_SIM_RECORDINGS_PREFIX = "alk-sim/recordings/"
CALL_RECORDINGS_PREFIX = "call-recordings/"
_ENCODED_SEPARATORS = ("%2f", "%5c", "%2e")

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


def _is_safe_recording_key(key: object) -> bool:
    if not isinstance(key, str) or not key or key != key.strip():
        return False
    if "?" in key or "\\" in key:
        return False
    lowered = key.lower()
    if any(code in lowered for code in _ENCODED_SEPARATORS):
        return False
    parts = key.split("/")
    return not any(part in ("", ".", "..") for part in parts)


def _recording_key_from_url(url: object, upload_bucket: str) -> str | None:
    if not isinstance(url, str) or not url.strip() or not upload_bucket:
        return None
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme in {"s3", "gs"}:
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.query or parsed.fragment:
            return None
        key = parsed.path.lstrip("/")
        if parsed.netloc == upload_bucket and _is_safe_recording_key(key):
            return key
        return None
    if scheme in {"http", "https"}:
        http_key = extract_object_key(cleaned, upload_bucket)
        if http_key and _is_safe_recording_key(http_key):
            return http_key
    return None


def _livekit_room_name(payload: object) -> str | None:
    if not isinstance(payload, Mapping):
        return None
    livekit = payload.get("livekit")
    if isinstance(livekit, Mapping):
        return _clean_segment(livekit.get("room_name"))
    return None


def _is_legacy_owned_recording_key(
    key: str,
    *,
    org_id: str,
    project_id_set: set[str],
    call_id: str,
    call_identifiers: set[str],
) -> bool:
    """Return True for a safe legacy recording key owned by this call and not already
    covered by org- or project-scoped prefixes."""
    if not _is_safe_recording_key(key):
        return False
    if key.startswith(f"{ALK_SIM_RECORDINGS_PREFIX}{org_id}/") or key.startswith(
        f"{CALL_RECORDINGS_PREFIX}{org_id}/"
    ):
        return False
    parts = key.split("/")
    if parts[0] == "call-recordings":
        if len(parts) >= 3 and parts[1] in project_id_set:
            return False
        if len(parts) == 5 and parts[1] == "unknown-project":
            return parts[3] in call_identifiers
        if len(parts) in (3, 4):
            return parts[1] in call_identifiers
        return False
    if len(parts) >= 4 and parts[0] == "alk-sim" and parts[1] == "recordings":
        return parts[2] == call_id
    return False


def _collect_legacy_recording_keys(
    org_id: object,
    project_ids: Iterable[object],
    *,
    using: str,
) -> list[str]:
    """Collect older recording object keys without an org or project segment before cascade delete."""
    org_key = _clean_segment(org_id)
    if not org_key:
        return []
    upload_bucket = str(getattr(settings, "UPLOAD_BUCKET_NAME", "") or "").strip()
    project_id_set = {
        segment for pid in project_ids if (segment := _clean_segment(pid)) is not None
    }

    from simulate.models.test_execution import CallExecution, CallExecutionSnapshot

    collected: list[str] = []
    seen: set[str] = set()
    call_identifiers_by_id: dict[str, set[str]] = {}

    def _record_key(key: str | None, call_id: str, identifiers: set[str]) -> None:
        if (
            key
            and key not in seen
            and _is_legacy_owned_recording_key(
                key,
                org_id=org_key,
                project_id_set=project_id_set,
                call_id=call_id,
                call_identifiers=identifiers,
            )
        ):
            seen.add(key)
            collected.append(key)

    call_rows = (
        CallExecution._base_manager.using(using)
        .filter(test_execution__run_test__organization_id=org_key)
        .values_list(
            "id",
            "service_provider_call_id",
            "customer_call_id",
            "recording_url",
            "stereo_recording_url",
            "call_metadata",
            "provider_call_data",
        )
        .iterator(chunk_size=1000)
    )
    for (
        raw_call_id,
        provider_call_id,
        customer_call_id,
        recording_url,
        stereo_recording_url,
        call_metadata,
        provider_call_data,
    ) in call_rows:
        call_id = _clean_segment(raw_call_id)
        if not call_id:
            continue
        identifiers = {call_id}
        for candidate in (
            _clean_segment(provider_call_id),
            _clean_segment(customer_call_id),
            _livekit_room_name(provider_call_data),
            _livekit_room_name(call_metadata),
        ):
            if candidate:
                identifiers.add(candidate)
        call_identifiers_by_id[call_id] = identifiers
        _record_key(
            _recording_key_from_url(recording_url, upload_bucket), call_id, identifiers
        )
        _record_key(
            _recording_key_from_url(stereo_recording_url, upload_bucket),
            call_id,
            identifiers,
        )
        if isinstance(call_metadata, Mapping):
            artifacts = call_metadata.get("alk_recording_artifacts")
            if isinstance(artifacts, Mapping):
                for entry in artifacts.values():
                    if not isinstance(entry, Mapping):
                        continue
                    artifact_key = entry.get("object_key")
                    if isinstance(artifact_key, str):
                        _record_key(artifact_key, call_id, identifiers)
                    else:
                        _record_key(
                            _recording_key_from_url(
                                entry.get("recording_url"), upload_bucket
                            ),
                            call_id,
                            identifiers,
                        )

    snapshot_rows = (
        CallExecutionSnapshot._base_manager.using(using)
        .filter(call_execution__test_execution__run_test__organization_id=org_key)
        .values_list(
            "call_execution_id",
            "service_provider_call_id",
            "customer_call_id",
            "recording_url",
            "stereo_recording_url",
            "provider_call_data",
        )
        .iterator(chunk_size=1000)
    )
    for (
        raw_call_id,
        provider_call_id,
        customer_call_id,
        recording_url,
        stereo_recording_url,
        provider_call_data,
    ) in snapshot_rows:
        call_id = _clean_segment(raw_call_id)
        if not call_id:
            continue
        identifiers = set(call_identifiers_by_id.get(call_id, (call_id,)))
        for candidate in (
            _clean_segment(provider_call_id),
            _clean_segment(customer_call_id),
            _livekit_room_name(provider_call_data),
        ):
            if candidate:
                identifiers.add(candidate)
        _record_key(
            _recording_key_from_url(recording_url, upload_bucket), call_id, identifiers
        )
        _record_key(
            _recording_key_from_url(stereo_recording_url, upload_bucket),
            call_id,
            identifiers,
        )

    return collected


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


def _dedupe_safe_recording_keys(recording_keys: Iterable[str]) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for key in recording_keys or ():
        if (
            isinstance(key, str)
            and key not in seen
            and _is_safe_recording_key(key)
            and (
                key.startswith(ALK_SIM_RECORDINGS_PREFIX)
                or key.startswith(CALL_RECORDINGS_PREFIX)
            )
        ):
            seen.add(key)
            cleaned.append(key)
    return cleaned


def organization_environment_prefixes(
    organization_id: object,
    test_execution_ids: Iterable[object] = (),
    project_ids: Iterable[object] = (),
) -> tuple[str, ...]:
    """Return all object-key prefixes to purge for ``organization_id``."""
    org_key = str(organization_id or "").strip()
    if not org_key:
        return ()
    prefixes = [f"{prefix}{org_key}/" for prefix in ENVIRONMENT_STORAGE_PREFIXES]
    prefixes.extend(hosted_runner_job_prefixes(test_execution_ids))
    prefixes.extend(project_recording_prefixes(project_ids))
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
    recording_keys: Iterable[str] = (),
    prefix_cursor: int = 0,
    recording_key_cursor: int = 0,
    batch_size: int = DEFAULT_BATCH_SIZE,
    max_batches: int = DEFAULT_MAX_BATCHES,
) -> dict[str, int | bool | None]:
    """Delete stored environment objects for ``organization_id`` in bounded batches.

    Uses paginated ``list_objects`` + batch ``remove_objects`` with a
    ``prefix_cursor`` so large organizations drain across multiple resumable
    task invocations without starving later prefixes. A storage error in one
    prefix is logged and recorded while remaining prefixes continue to be
    cleaned; ``EnvironmentStoragePurgeError`` is raised at the end of the window
    so the caller retries the failed prefix while still requeueing later work.
    """
    all_prefixes: list[str] = []
    if include_org_prefixes:
        all_prefixes.extend(organization_environment_prefixes(organization_id))
    all_prefixes.extend(hosted_runner_job_prefixes(test_execution_ids))
    all_prefixes.extend(project_recording_prefixes(project_ids))

    targets = _erasure_targets(tuple(all_prefixes))
    clean_recording_keys = _dedupe_safe_recording_keys(recording_keys)
    upload_bucket = str(getattr(settings, "UPLOAD_BUCKET_NAME", "") or "").strip()

    start_index = max(0, int(prefix_cursor))
    key_start_index = max(0, int(recording_key_cursor))
    has_prefix_work = start_index < len(targets)
    has_recording_key_work = bool(upload_bucket) and key_start_index < len(
        clean_recording_keys
    )
    if not has_prefix_work and not has_recording_key_work:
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
    next_recording_key_cursor: int | None = None
    failed_prefixes: list[str] = []

    for idx in range(start_index, len(targets)):
        bucket, prefix = targets[idx]
        if batches_used >= effective_max_batches:
            has_more = True
            next_prefix_cursor = idx
            break

        prefix_failed = False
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
                        break
        except _STORAGE_ERRORS:
            errors += 1
            prefix_failed = True
            chunk = []
            logger.warning(
                "simulate_environment_erasure_list_failed organization_id=%s bucket=%s prefix=%s",
                organization_id,
                bucket,
                prefix,
                exc_info=True,
            )

        if chunk and not prefix_failed:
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

    if not has_more and has_recording_key_work:
        cursor = key_start_index
        while cursor < len(clean_recording_keys):
            if batches_used >= effective_max_batches:
                has_more = True
                next_prefix_cursor = len(targets)
                next_recording_key_cursor = cursor
                break
            batch_keys = clean_recording_keys[cursor : cursor + effective_batch_size]
            batch_removed, batch_errors = _delete_batch(
                client, upload_bucket, batch_keys, organization_id
            )
            removed += batch_removed
            errors += batch_errors
            batches_used += 1
            cursor += len(batch_keys)

    result: dict[str, int | bool | None] = {
        "removed": removed,
        "errors": errors,
        "has_more": has_more,
        "next_prefix_cursor": next_prefix_cursor,
    }
    if next_recording_key_cursor is not None:
        result["next_recording_key_cursor"] = next_recording_key_cursor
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
    recording_keys: list[str] | None = None,
) -> None:
    """Enqueue durable background tasks to purge org, execution, project, and legacy recording storage.

    Always enqueues the org-keyed prefixes task independently so large
    execution or recording counts never starve or block org-keyed cleanup, then
    enqueues bounded chunks for per-execution, per-project, and legacy keys.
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
            chunk_size=HOSTED_RUNNER_JOB_ERASE_CHUNK_SIZE,
        )

    rec_keys = list(recording_keys or ())
    if rec_keys:
        _enqueue_chunked_purge(
            organization_id,
            scope="legacy_recordings",
            arg_name="recording_keys",
            items=rec_keys,
            chunk_size=RECORDING_KEYS_ERASE_CHUNK_SIZE,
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
    recording_keys = _collect_legacy_recording_keys(org_id, project_ids, using=using)
    org_id_str = str(org_id)
    transaction.on_commit(
        lambda: _enqueue_organization_environment_purge(
            org_id_str,
            test_execution_ids=test_execution_ids,
            project_ids=project_ids,
            recording_keys=recording_keys,
        ),
        using=using,
    )
