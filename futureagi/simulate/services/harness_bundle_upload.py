"""Cheap admission checks for untrusted Bundle V2 uploads; certification stays in the guest."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
from dataclasses import dataclass
from uuid import UUID, uuid4

from django.conf import settings
from minio.error import S3Error

from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError


@dataclass(frozen=True)
class UploadedBundle:
    digest: str
    source_digest: str
    generator_version: str
    files: int


def _error(code):
    return HostedHarnessError(
        code, "The uploaded bundle failed validation", status_code=422
    )


def _read(archive):
    if len(archive) > getattr(
        settings, "HARNESS_BUNDLE_UPLOAD_MAX_BYTES", 200 * 1024 * 1024
    ):
        raise _error("bundle_too_large")
    try:
        files = archives.read_archive(archive)
        # Include empty directory entries, which read_archive intentionally omits.
        with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
            for member in tar:
                path = archives._member_path(member.name)
                if path.split("/", 1)[0] in {"runs", "generic-harness"}:
                    raise _error("bundle_unexpected_path")
        return files
    except HostedHarnessError as exc:
        if exc.code == "bundle_unexpected_path":
            raise
        raise _error(
            "bundle_too_large"
            if exc.code == "archive_too_large"
            else "bundle_unsafe_path"
        ) from None


def _canonical(value):
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()


def check_uploaded_bundle(archive: bytes) -> UploadedBundle:
    tree = _read(archive)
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
    except (ValueError, UnicodeDecodeError):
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


def _index_key(organization_id, workspace_id, artifact_id):
    artifact_id = str(UUID(str(artifact_id)))
    return f"harness-bundle-uploads/{organization_id}/{workspace_id or 'none'}/{artifact_id}.tar.gz"


def store_uploaded_bundle(organization_id, workspace_id, archive: bytes) -> dict:
    bundle = check_uploaded_bundle(archive)
    files = _read(archive)
    files = {
        path: data
        for path, data in files.items()
        if path.rsplit("/", 1)[-1] != "runtime-validation.json"
    }
    body = archives.pack_archive(files)
    artifact_id = str(uuid4())
    key = archives.sealed_key(organization_id, workspace_id or "none", body)
    archives.put_archive(key, body)
    archives.put_archive(
        _index_key(organization_id, workspace_id, artifact_id),
        archives.pack_archive({"object_key": key.encode()}),
    )
    return {
        "bundle_artifact_id": artifact_id,
        "digest": bundle.digest,
        "source_digest": bundle.source_digest,
        "generator_version": bundle.generator_version,
    }


def load_uploaded_bundle(organization_id, workspace_id, artifact_id) -> bytes:
    try:
        index = archives.read_archive(
            archives.get_archive(_index_key(organization_id, workspace_id, artifact_id))
        )
        return archives.get_archive(index["object_key"].decode())
    except (ValueError, KeyError, S3Error):
        raise HostedHarnessError(
            "bundle_not_found", "Uploaded bundle not found", status_code=404
        ) from None


def prepare_bundle_job(organization_id, workspace_id, payload: dict) -> UploadedBundle:
    """Resolve this workspace's upload and preserve its authoring archive unchanged."""
    body = load_uploaded_bundle(
        organization_id, workspace_id, payload["source"]["bundle_artifact_id"]
    )
    bundle = check_uploaded_bundle(body)
    accepted = settings.HARNESS_BUNDLE_GENERATOR_VERSIONS
    expected = ",".join(accepted)
    if not expected:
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
            details={"expected": expected, "got": bundle.generator_version},
        )
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "provided_bundle": True,
        "bundle_digest": bundle.digest,
        "generator_version": bundle.generator_version,
        "bundle_source_digest": bundle.source_digest,
    }
    return bundle


def store_bundle_authoring(job) -> None:
    """File the uploaded authoring archive under the job's own path, the only place
    a launch reads it from (archives.own_authoring_key)."""
    body = load_uploaded_bundle(
        job.organization_id,
        job.workspace_id,
        job.payload["source"]["bundle_artifact_id"],
    )
    key = archives.pair_key(job.organization_id, job.id, body)
    archives.put_archive(key, body)
    job.payload["metadata"]["authoring_object_key"] = key
