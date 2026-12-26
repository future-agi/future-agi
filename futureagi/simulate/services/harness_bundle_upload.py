"""Cheap admission checks for untrusted Bundle V2 uploads; certification stays in the guest."""

from __future__ import annotations

import hashlib
import heapq
import itertools
import json
import re
import tarfile
import zlib
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import structlog
from django.conf import settings
from minio.error import S3Error

from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.types import BundleJobMetadata

logger = structlog.get_logger(__name__)

BUNDLE_UPLOAD_PREFIX = "harness-bundle-uploads/"
DEFAULT_BUNDLE_UPLOAD_TTL_SECONDS = 30 * 24 * 60 * 60
DEFAULT_BUNDLE_CLEANUP_MAX_SCANNED = 1000
DEFAULT_BUNDLE_CLEANUP_MAX_DELETED = 200


@dataclass(frozen=True)
class UploadedBundle:
    digest: str
    source_digest: str
    generator_version: str
    files: int

    def job_metadata(self) -> BundleJobMetadata:
        """The admitted provenance; uploaded metadata cannot override these keys."""
        return {
            "provided_bundle": True,
            "bundle_digest": self.digest,
            "generator_version": self.generator_version,
            "bundle_source_digest": self.source_digest,
        }


@dataclass(frozen=True)
class StoredBundle:
    """Workspace-scoped upload identity and the validated manifest provenance."""

    bundle_artifact_id: str
    digest: str
    source_digest: str
    generator_version: str


def _error(code):
    return HostedHarnessError(
        code, "The uploaded bundle failed validation", status_code=422
    )


def _read(archive):
    if len(archive) > settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES:
        raise _error("bundle_too_large")
    try:
        return archives.read_archive(
            archive,
            max_inflated_bytes=min(
                settings.HARNESS_BUNDLE_UPLOAD_MAX_INFLATED_BYTES,
                settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES,
            ),
            forbidden_roots=("runs", "generic-harness"),
        )
    except HostedHarnessError as exc:
        code = {
            "archive_too_large": "bundle_too_large",
            "archive_unexpected_path": "bundle_unexpected_path",
            "archive_invalid": "bundle_archive_invalid",
        }.get(exc.code, "bundle_unsafe_path")
        raise _error(code) from None
    except (
        EOFError,
        OSError,
        tarfile.TarError,
        zlib.error,
        ValueError,
        RecursionError,
    ):
        raise _error("bundle_archive_invalid") from None


def _canonical(value):
    try:
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    except (UnicodeError, ValueError, RecursionError):
        raise _error("bundle_schema_unsupported") from None


def check_uploaded_bundle(archive: bytes) -> UploadedBundle:
    """Check the archive's seal and file records before guest certification."""
    return _check_tree(_read(archive))


def _check_tree(tree: dict[str, bytes]) -> UploadedBundle:
    if "contract.json" not in tree:
        raise _error("bundle_authoring_missing")
    files = {
        path.removeprefix("environment-bundle/"): data
        for path, data in tree.items()
        if path.startswith("environment-bundle/")
        and path.rsplit("/", 1)[-1] != "runtime-validation.json"
    }
    try:
        manifest = json.loads(files.get("manifest.json", b""))
    except (ValueError, UnicodeError, RecursionError):
        raise _error("bundle_schema_unsupported") from None
    if (
        not isinstance(manifest, dict)
        or manifest.get("schema_version") != "futureagi.environment-bundle.v2"
    ):
        raise _error("bundle_schema_unsupported")
    digest = manifest.get("digest")
    provenance = manifest.get("provenance")
    records = manifest.get("files")
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
        or not isinstance(provenance, dict)
        or not isinstance(records, list)
        or not isinstance(provenance.get("source_digest"), str)
        or not re.fullmatch(r"[0-9a-f]{64}", provenance["source_digest"])
        or not isinstance(provenance.get("generator_version"), str)
        or not provenance["generator_version"]
    ):
        raise _error("bundle_file_mismatch")
    actual = {
        path: (hashlib.sha256(data).hexdigest(), len(data))
        for path, data in files.items()
    }
    listed = set()
    core = {
        key: value for key, value in manifest.items() if key not in {"digest", "files"}
    }
    sealed = hashlib.sha256(_canonical(core))
    for record in records:
        if not isinstance(record, dict) or set(record) != {"path", "sha256", "size"}:
            raise _error("bundle_file_mismatch")
        path = record["path"]
        if (
            not isinstance(path, str)
            or path in listed
            or path in {"manifest.json", "runtime-validation.json"}
            or type(record["size"]) is not int
            or actual.get(path) != (record["sha256"], record["size"])
        ):
            raise _error("bundle_file_mismatch")
        listed.add(path)
        encoded = _canonical(record)
        sealed.update(len(encoded).to_bytes(8, "big"))
        sealed.update(encoded)
    if set(files) - listed - {"manifest.json", "runtime-validation.json"}:
        raise _error("bundle_unlisted_file")
    if digest != "sha256:" + sealed.hexdigest():
        raise _error("bundle_file_mismatch")
    return UploadedBundle(
        digest,
        provenance["source_digest"],
        provenance["generator_version"],
        len(listed),
    )


def _index_key(
    organization_id: UUID, workspace_id: UUID | None, artifact_id: UUID | str
) -> str:
    artifact_id = str(UUID(str(artifact_id)))
    workspace = workspace_id or "none"
    return f"{BUNDLE_UPLOAD_PREFIX}{organization_id}/{workspace}/{artifact_id}.tar.gz"


def store_uploaded_bundle(
    *, organization_id: UUID, workspace_id: UUID | None, archive: bytes
) -> StoredBundle:
    """Admit an upload and store a sanitized archive behind a scoped artifact ID."""
    files = _read(archive)
    bundle = _check_tree(files)
    files = {
        path: data
        for path, data in files.items()
        if path.rsplit("/", 1)[-1] != "runtime-validation.json"
        and path not in {"scenario-proofs.json", "proofs.json", "coverage.json"}
    }
    body = archives.pack_archive(files)
    artifact_id = str(uuid4())
    key = archives.sealed_key(organization_id, workspace_id or "none", body)
    archives.put_archive(key, body)
    archives.put_archive(
        _index_key(organization_id, workspace_id, artifact_id),
        archives.pack_archive({"object_key": key.encode()}),
    )
    return StoredBundle(
        bundle_artifact_id=artifact_id,
        digest=bundle.digest,
        source_digest=bundle.source_digest,
        generator_version=bundle.generator_version,
    )


def load_uploaded_bundle(
    organization_id: UUID, workspace_id: UUID | None, artifact_id: UUID | str
) -> bytes:
    """Resolve an admitted artifact only within its organization and workspace."""
    try:
        index = archives.read_archive(
            archives.get_archive(_index_key(organization_id, workspace_id, artifact_id))
        )
        return archives.get_archive(index["object_key"].decode())
    except S3Error as exc:
        if exc.code != "NoSuchKey":
            raise
        raise HostedHarnessError(
            "bundle_not_found", "Uploaded bundle not found", status_code=404
        ) from None
    except (ValueError, KeyError):
        raise HostedHarnessError(
            "bundle_not_found", "Uploaded bundle not found", status_code=404
        ) from None


def prepare_bundle_job(
    *,
    organization_id: UUID,
    workspace_id: UUID | None,
    bundle_artifact_id: UUID | str,
) -> UploadedBundle:
    """Resolve this workspace's upload and preserve its authoring archive unchanged."""
    body = load_uploaded_bundle(organization_id, workspace_id, bundle_artifact_id)
    bundle = check_uploaded_bundle(body)
    accepted = settings.HARNESS_BUNDLE_GENERATOR_VERSIONS
    if not accepted:
        raise HostedHarnessError(
            "bundle_version_unconfigured",
            "The accepted bundle generator versions are not configured",
            status_code=503,
        )
    if bundle.generator_version not in accepted:
        raise HostedHarnessError(
            "bundle_version_mismatch",
            "Rebuild the bundle with an accepted bundle generator version",
            status_code=409,
            details={"expected": list(accepted), "got": bundle.generator_version},
        )
    return bundle


def store_bundle_authoring(
    organization_id: UUID,
    workspace_id: UUID | None,
    artifact_id: UUID | str,
    job_id: UUID,
) -> str:
    """File the uploaded authoring archive under the job's own path, the only place
    a launch reads it from (archives.own_authoring_key)."""
    body = load_uploaded_bundle(
        organization_id,
        workspace_id,
        artifact_id,
    )
    key = archives.pair_key(organization_id, job_id, body)
    archives.put_archive(key, body)
    return key


def _parse_index_key(object_name: str) -> tuple[UUID, str] | None:
    if not object_name.startswith(BUNDLE_UPLOAD_PREFIX) or not object_name.endswith(
        ".tar.gz"
    ):
        return None
    parts = object_name.removeprefix(BUNDLE_UPLOAD_PREFIX).split("/")
    if len(parts) != 3:
        return None
    org_raw, workspace_raw, filename = parts
    try:
        org_id = UUID(org_raw)
        if workspace_raw != "none":
            UUID(workspace_raw)
        artifact_id = str(UUID(filename.removesuffix(".tar.gz")))
    except ValueError:
        return None
    return org_id, artifact_id


_BUNDLE_CLEANUP_CURSOR_CACHE_KEY = "simulate:harness_bundle_upload_cleanup:start_after"
_BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY = "simulate:harness_bundle_upload_cleanup:first_run"


def _cleanup_first_run(now: datetime) -> datetime:
    """When the clean-up first ran on this install. Uploads made before it had no time
    limit, so they are kept. A lost or unreadable value starts again at ``now``, which
    can only keep more."""
    from django.core.cache import cache

    try:
        return datetime.fromisoformat(cache.get(_BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY))
    except (TypeError, ValueError):
        cache.set(_BUNDLE_CLEANUP_FIRST_RUN_CACHE_KEY, now.isoformat(), timeout=None)
        return now


def _referenced_artifact_ids(
    organization_id: UUID, artifact_ids: Sequence[str]
) -> set[str]:
    from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob

    ids = list(artifact_ids)
    if not ids:
        return set()
    job_refs = {
        str(value)
        for value in HostedHarnessJob.all_objects.filter(
            organization_id=organization_id,
            payload__source__bundle_artifact_id__in=ids,
        ).values_list("payload__source__bundle_artifact_id", flat=True)
        if value
    }
    version_refs = {
        str(value)
        for value in HarnessAgentVersionRuntime.no_workspace_objects.filter(
            organization_id=organization_id,
            agent_version__deleted=False,
            source__bundle_artifact_id__in=ids,
        ).values_list("source__bundle_artifact_id", flat=True)
        if value
    }
    return job_refs | version_refs


def cleanup_unused_uploaded_bundles(
    *,
    ttl_seconds: int | None = None,
    max_scanned: int = DEFAULT_BUNDLE_CLEANUP_MAX_SCANNED,
    max_deleted: int = DEFAULT_BUNDLE_CLEANUP_MAX_DELETED,
    now: datetime | None = None,
    start_after: str | None = None,
) -> dict[str, int]:
    """Delete unreferenced bundle upload index objects older than the configured TTL.

    Bounded by ``max_scanned`` listed objects and ``max_deleted`` removals per run,
    using a wrap-around ``start_after`` cursor so leading referenced or malformed keys
    cannot starve later objects across runs. Any upload still referenced by a
    ``HostedHarnessJob`` payload (including soft-deleted jobs) or an active
    ``HarnessAgentVersionRuntime`` is preserved, and so is any upload made before the
    clean-up first ran on this install.

    Only removes unreferenced upload-index objects under ``harness-bundle-uploads/``;
    sealed archives copied to job/version paths via ``store_bundle_authoring`` follow
    their own job and agent-version retention lifecycle.

    Index objects are written to the private bucket. Ones written before the
    private bucket existed are still in the upload bucket, so both buckets are
    scanned as one key-ordered listing and each object is removed from every
    bucket that holds it.
    """
    from django.core.cache import cache

    from tfc.utils.private_storage import resolve_private_bucket, upload_bucket_name
    from tfc.utils.storage_client import get_storage_client

    effective_ttl = (
        getattr(
            settings,
            "HARNESS_BUNDLE_UPLOAD_TTL_SECONDS",
            DEFAULT_BUNDLE_UPLOAD_TTL_SECONDS,
        )
        if ttl_seconds is None
        else ttl_seconds
    )
    if effective_ttl < 0:
        raise ValueError("ttl_seconds must be non-negative")
    stats = {
        "scanned": 0,
        "expired": 0,
        "kept_referenced": 0,
        "deleted": 0,
        "errors": 0,
    }
    if max_scanned <= 0 or max_deleted <= 0:
        return stats

    reference_now = now or datetime.now(UTC)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=UTC)
    cutoff = reference_now - timedelta(seconds=effective_ttl)
    first_run = _cleanup_first_run(reference_now)

    if start_after is None:
        cached_cursor = cache.get(_BUNDLE_CLEANUP_CURSOR_CACHE_KEY)
        cursor: str | None = (
            cached_cursor if isinstance(cached_cursor, str) and cached_cursor else None
        )
    else:
        cursor = start_after or None

    client = get_storage_client()
    private_bucket = resolve_private_bucket()
    upload_bucket = upload_bucket_name()
    buckets = [private_bucket]
    if upload_bucket and upload_bucket.lower() != private_bucket.lower():
        buckets.append(upload_bucket)
    expired_by_org: dict[UUID, list[tuple[str, str, list[str]]]] = {}
    last_scanned_key: str | None = None
    hit_scan_limit = False

    def _bucket_objects(
        bucket: str, pass_start_after: str | None
    ) -> Iterator[tuple[str, str, object]]:
        try:
            for obj in client.list_objects(
                bucket,
                prefix=BUNDLE_UPLOAD_PREFIX,
                recursive=True,
                start_after=pass_start_after,
            ):
                yield getattr(obj, "object_name", "") or "", bucket, obj
        except S3Error as exc:
            if exc.code != "NoSuchBucket":
                raise

    def _merged_objects(
        pass_start_after: str | None,
    ) -> Iterator[tuple[str, list[str], datetime | None]]:
        """Each key once, in key order, with the buckets holding it and its newest
        modification time."""
        merged = heapq.merge(
            *(_bucket_objects(bucket, pass_start_after) for bucket in buckets),
            key=lambda item: item[0],
        )
        for object_name, group in itertools.groupby(merged, key=lambda item: item[0]):
            holders: list[str] = []
            newest: datetime | None = None
            for _, bucket, obj in group:
                holders.append(bucket)
                modified = getattr(obj, "last_modified", None)
                if modified is None:
                    continue
                if modified.tzinfo is None:
                    modified = modified.replace(tzinfo=UTC)
                if newest is None or modified > newest:
                    newest = modified
            yield object_name, holders, newest

    def _scan_pass(pass_start_after: str | None, stop_at: str | None = None) -> None:
        nonlocal last_scanned_key, hit_scan_limit
        for object_name, holders, last_modified in _merged_objects(pass_start_after):
            if stop_at is not None and object_name > stop_at:
                break
            if stats["scanned"] >= max_scanned:
                hit_scan_limit = True
                break
            stats["scanned"] += 1
            last_scanned_key = object_name
            parsed = _parse_index_key(object_name)
            if parsed is None:
                continue
            if last_modified is None:
                continue
            if last_modified > cutoff or last_modified <= first_run:
                continue
            stats["expired"] += 1
            org_id, artifact_id = parsed
            expired_by_org.setdefault(org_id, []).append(
                (object_name, artifact_id, holders)
            )

    _scan_pass(cursor)
    if cursor and not hit_scan_limit and stats["scanned"] < max_scanned:
        _scan_pass(None, stop_at=cursor)

    if start_after is None:
        if hit_scan_limit and last_scanned_key:
            cache.set(
                _BUNDLE_CLEANUP_CURSOR_CACHE_KEY,
                last_scanned_key,
                timeout=None,
            )
        else:
            cache.delete(_BUNDLE_CLEANUP_CURSOR_CACHE_KEY)

    deleted_keys: list[str] = []
    for org_id, items in expired_by_org.items():
        if stats["deleted"] >= max_deleted:
            break
        referenced = _referenced_artifact_ids(
            org_id, [artifact_id for _, artifact_id, _ in items]
        )
        for object_name, artifact_id, holders in items:
            if stats["deleted"] >= max_deleted:
                break
            if artifact_id in referenced:
                stats["kept_referenced"] += 1
                continue
            removed_any = False
            failed = False
            for bucket in holders:
                try:
                    client.remove_object(bucket, object_name)
                except S3Error as exc:
                    if exc.code != "NoSuchKey":
                        failed = True
                        logger.warning(
                            "harness_bundle_upload_cleanup_delete_failed",
                            object_key=object_name,
                            error=exc.code,
                        )
                    continue
                removed_any = True
            if failed:
                stats["errors"] += 1
                continue
            if not removed_any:
                continue
            stats["deleted"] += 1
            deleted_keys.append(object_name)

    if deleted_keys:
        logger.info(
            "harness_bundle_upload_cleanup_deleted",
            deleted_count=len(deleted_keys),
            deleted_keys=deleted_keys,
        )

    return stats
