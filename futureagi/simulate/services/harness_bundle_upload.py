"""Cheap admission checks for untrusted Bundle V2 uploads; certification stays in the guest."""

from __future__ import annotations

import hashlib
import json
import re
import tarfile
import zlib
from dataclasses import dataclass
from uuid import UUID, uuid4

from django.conf import settings
from minio.error import S3Error

from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError
from simulate.types import BundleJobMetadata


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
    return f"harness-bundle-uploads/{organization_id}/{workspace_id or 'none'}/{artifact_id}.tar.gz"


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
