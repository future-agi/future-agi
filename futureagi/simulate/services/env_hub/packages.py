"""Static package checks S1-S10 and submission admission for Environment Hub uploads."""

from __future__ import annotations

import functools
import hashlib
import io
import json
import re
import stat
import tarfile
import tomllib
import uuid
import zipfile
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from email.parser import BytesParser
from email.policy import default as email_default_policy
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from jsonschema import Draft202012Validator
from rest_framework import status

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from omega_hub.models import Publisher
from omega_hub.permissions import can_act_for_publisher
from omega_hub.services import blocklist
from omega_hub.services import refs as omega_refs
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubReviewStatus,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.selectors.env_hub import is_public_version
from simulate.serializers.env_hub import CatalogLicenseScope
from simulate.services import harness_releases
from simulate.services.env_hub.importers.catalog_sync import UPSTREAM_PUBLISHER_HANDLE
from simulate.services.env_hub.licenses import (
    LICENSE_TABLE,
    LicenseDecision,
    LicenseErrorCode,
    evaluate_licenses,
)
from simulate.services.harness_versioning import archives
from simulate.services.hosted_harness import HostedHarnessError

MANIFEST_FILENAME = "alk-env.toml"
LOCK_FILENAME = "alk-env.lock.json"
LOCK_SCHEMA_VERSION = "futureagi.env-package-lock.v1"
REQUIREMENTS_LOCK_FILENAME = "requirements.lock"
DEPENDENCY_WHEELS_PREFIX = "wheels/deps/"
MANIFEST_SCHEMA_PATH = Path(__file__).resolve().with_name("alk-env.schema.json")

MAX_PACKAGE_FILES = 20_000
MAX_PYTHON_WHEEL_UNPACKED_BYTES = 64 * 1024 * 1024
PUBLIC_SUBMISSIONS_PER_DAY_LIMIT = 10
PUBLIC_OPEN_SUBMISSIONS_LIMIT = 3

STRIPPED_PROOF_FILENAMES: frozenset[str] = frozenset(
    {
        "runtime-validation.json",
        "scenario-proofs.json",
        "proofs.json",
        "coverage.json",
        "certificate.json",
        "preview.json",
        "env-preview.json",
    }
)

DEFAULT_RUNTIME_KIND_BY_PACKAGING: Mapping[EnvHubPackaging, str] = MappingProxyType(
    {
        EnvHubPackaging.PYTHON_WHEEL: "env_package_world",
        EnvHubPackaging.RELEASE_PAIR: "sealed_release",
        EnvHubPackaging.HARBOR: "harbor",
        EnvHubPackaging.CORPUS: "corpus",
        EnvHubPackaging.BUNDLE_V2: "process_bundle",
    }
)

_FORK_OVERRIDE_TO_ENTRYPOINT: Mapping[str, str] = MappingProxyType(
    {
        "world": "world",
        "tasks": "tasks",
        "verifier": "verifier",
        "tools": "tools",
        "events": "events",
        "persona": "persona",
    }
)

_DEFAULT_LIMITS: Mapping[str, int] = MappingProxyType(
    {
        "max_turns": 20,
        "call_timeout_seconds": 30,
        "memory_mb": 1024,
    }
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}\Z", re.ASCII)
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z", re.ASCII)
_PINNED_SPEC_RE = re.compile(
    r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:==)([A-Za-z0-9][A-Za-z0-9.+!_-]*)\Z",
    re.ASCII,
)
_SHA256_HASH_FLAG_RE = re.compile(r"^--hash=sha256:([0-9a-f]{64})\Z", re.ASCII)
_NORMALIZE_DIST_RE = re.compile(r"[-_.]+")
_LOCK_KEYS = frozenset({"schema_version", "digest", "manifest", "files"})
_FILE_RECORD_KEYS = frozenset({"path", "sha256", "size"})
_NATIVE_EXT_SUFFIXES = (".so", ".pyd", ".dylib", ".dll")
_SDIST_ARCHIVE_SUFFIXES = (".tar.gz", ".tgz", ".tar.bz2", ".tar.xz", ".tar", ".zip")
_UNSPECIFIED_WHEEL_LICENSES = frozenset({"", "UNKNOWN", "NOASSERTION", "NONE"})
_OSI_CLASSIFIER_SPDX: Mapping[str, str] = MappingProxyType(
    {
        "license :: osi approved :: apache software license": "Apache-2.0",
        "license :: osi approved :: mit license": "MIT",
        "license :: osi approved :: bsd license": "BSD-3-Clause",
        "license :: osi approved :: isc license (iscl)": "ISC",
        "license :: cc0 1.0 universal (cc0 1.0) public domain dedication": "CC0-1.0",
    }
)
_ENVIRONMENT_RELEASE_SCHEMA = "futureagi.environment-release.v1"
_BUNDLE_V2_SCHEMA = "futureagi.environment-bundle.v2"
_SUITE_RELEASE_SCHEMA = "futureagi.suite-release.v1"
_RELEASE_JSON_BASENAMES = frozenset(
    {
        "environment.json",
        "release.json",
        "suite.json",
        "environment-release.json",
        "suite-release.json",
        "manifest.json",
        "contract.json",
        "bundle.json",
        "observations.json",
    }
)
_SCENARIO_JSON_BASENAME = "scenario.json"
_OBSERVATIONS_JSON_BASENAME = "observations.json"
_MAX_INSPECTED_JSON_BYTES = 5 * 1024 * 1024

_SECRET_FILENAME_GLOBS: tuple[str, ...] = (
    "**/reviewed-source-job.json",
    "**/reviewed-source-snapshot.json",
    "**/.env*",
    "**/*.env",
    "**/*.env.*",
    "**/.claude",
    "**/.ssh",
    "**/.aws",
    "**/.config/gcloud",
    "**/.authoring-credentials",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/*credential*.json",
    "**/*secret*.json",
    "**/*token*.json",
    "**/*service-account*.json",
    "**/*service_account*.json",
    "**/*serviceaccount*.json",
    "**/*secret*.yaml",
    "**/*secret*.yml",
    "**/*secret*.toml",
    "**/*credential*.yaml",
    "**/*credential*.yml",
    "**/*credential*.toml",
    "**/*secret*.ini",
    "**/*secret*.cfg",
    "**/*secret*.conf",
    "**/*secret*.properties",
    "**/*secret*.xml",
    "**/*credential*.ini",
    "**/*credential*.cfg",
    "**/*credential*.conf",
    "**/*credential*.properties",
    "**/*credential*.xml",
    "**/*firebase-adminsdk*.json",
    "**/*credential*.csv",
    "**/*accesskeys*.csv",
    "**/rootkey*.csv",
    "**/*secret*.txt",
    "**/*credential*.txt",
    "**/secrets/*.txt",
    "**/.secrets",
    "**/.dev.vars",
    "**/.dev.vars.*",
    "**/local.settings.json",
    "**/key.properties",
    "**/keystore.properties",
    "**/*.p8",
    "**/*.pk8",
    "**/*.ppk",
    "**/.config/gh/hosts.yml",
    "**/.databrickscfg",
    "**/.terraformrc",
    "**/.cargo/credentials",
    "**/.gem/credentials",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/*.pfx",
    "**/*.jks",
    "**/*.keystore",
    "**/.kube/config",
    "**/.kube/config.*",
    "**/kubeconfig",
    "**/kubeconfig.yaml",
    "**/kubeconfig.yml",
    "**/*.kubeconfig",
    "**/.docker/config.json",
    "**/.docker/contexts",
    "**/.dockercfg",
    "**/.pgpass",
    "**/.htpasswd",
    "**/.git-credentials",
    "**/.my.cnf",
    "**/.s3cfg",
    "**/.boto",
    "**/.vault-token",
    "**/id_rsa",
    "**/id_dsa",
    "**/id_ecdsa",
    "**/id_ed25519",
    "**/id_ecdsa_sk",
    "**/id_ed25519_sk",
    "**/*.tfstate",
    "**/*.tfstate.backup",
    "**/*.tfstate.*.backup",
    "**/*.tfvars",
    "**/*.tfvars.json",
    "**/*-key.json",
    "**/*_key.json",
    "**/*-sa.json",
)

_SECRET_WITH_BACKUP_GLOBS: tuple[str, ...] = _SECRET_FILENAME_GLOBS + tuple(
    dict.fromkeys(
        f"{glob}.bak"
        for glob in _SECRET_FILENAME_GLOBS
        if "*" not in glob.removeprefix("**/") or glob == "**/*.kubeconfig"
    )
)


def _compile_secret_path_regex(globs: Sequence[str]) -> re.Pattern[str]:
    parts: list[str] = []
    for glob in globs:
        body = glob.removeprefix("**/")
        body_re = "".join("[^/]*" if char == "*" else re.escape(char) for char in body)
        parts.append(f"(^|/){body_re}(/|$)")
    return re.compile("|".join(parts), re.IGNORECASE)


_SECRET_PATH_RE = _compile_secret_path_regex(_SECRET_WITH_BACKUP_GLOBS)
_SECRET_PATH_ANCHORS: tuple[str, ...] = tuple(
    sorted(
        {
            max(glob.removeprefix("**/").split("*"), key=len).lower()
            for glob in _SECRET_WITH_BACKUP_GLOBS
        }
    )
)

# Ellipsis-only documentation examples are skipped; malformed or real keys fail closed.
_SECRET_CONTENT_PATTERNS: tuple[re.Pattern[bytes], ...] = (
    re.compile(
        rb"-----BEGIN (?P<kind>(?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY)-----"
        rb"(?!(?:[ \t\r\n]|\\n)*\.\.\.(?:[ \t\r\n]|\\n)*-----END (?P=kind)-----)"
    ),
    re.compile(rb"\b(?:ghp|gho|ghu|ghs|ghr|github_pat)_[A-Za-z0-9_]{20,}\b"),
    re.compile(rb"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(rb"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{20,}\b"),
    re.compile(rb"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(rb"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(rb"\bnpm_[A-Za-z0-9]{20,}\b"),
)


class PackageCheckId(StrEnum):
    S1 = "S1"
    S2 = "S2"
    S3 = "S3"
    S4 = "S4"
    S5 = "S5"
    S6 = "S6"
    S7 = "S7"
    S8 = "S8"
    S9 = "S9"
    S10 = "S10"


class PackageCheckStatus(StrEnum):
    PASSED = "passed"
    SKIPPED = "skipped"


class ReleaseHandlerMode(StrEnum):
    CUSTOMER_SOURCE = "customer_source"


class ObservationMode(StrEnum):
    NATIVE = "native"
    NATIVE_OBSERVATION = "native_observation"


_NATIVE_OBSERVATION_MODES = frozenset(mode.value for mode in ObservationMode)


class PackageErrorCode(StrEnum):
    PACKAGE_TOO_LARGE = "package_too_large"
    PACKAGE_UNSAFE_PATH = "package_unsafe_path"
    MANIFEST_INVALID = "manifest_invalid"
    LICENSE_UNVERIFIED = "license_unverified"
    LICENSE_BYO_ONLY = "license_byo_only"
    LICENSE_PRIVATE_ONLY = "license_private_only"
    WITHHELD_GLOB_INVALID = "withheld_glob_invalid"
    PACKAGE_CONTAINS_AGENT = "package_contains_agent"
    NATIVE_OBSERVATION_NOT_ALLOWED = "native_observation_not_allowed"
    WHEEL_NOT_SUPPORTED = "wheel_not_supported"
    PACKAGE_CONTAINS_SECRET = "package_contains_secret"
    PACKAGE_BLOCKED = "package_blocked"
    DAILY_SUBMISSION_LIMIT = "daily_submission_limit"
    TOO_MANY_OPEN_SUBMISSIONS = "too_many_open_submissions"
    VERSION_EXISTS = "version_exists"
    USER_PUBLISHER_NOT_ALLOWED = "user_publisher_not_allowed"
    PUBLISHER_NOT_FOUND = "publisher_not_found"
    PUBLISHER_INACTIVE = "publisher_inactive"
    PUBLISHER_FORBIDDEN = "publisher_forbidden"
    BASE_VERSION_NOT_FOUND = "base_version_not_found"
    ENTRY_VISIBILITY_CONFLICT = "entry_visibility_conflict"
    ENTRY_REMOVED = "entry_removed"
    REF_MISMATCH = "ref_mismatch"
    DIGEST_MISMATCH = "digest_mismatch"


_LICENSE_ERROR_TO_PACKAGE_ERROR: Mapping[LicenseErrorCode, PackageErrorCode] = (
    MappingProxyType(
        {
            LicenseErrorCode.LICENSE_BYO_ONLY: PackageErrorCode.LICENSE_BYO_ONLY,
            LicenseErrorCode.LICENSE_UNVERIFIED: PackageErrorCode.LICENSE_UNVERIFIED,
            LicenseErrorCode.LICENSE_PRIVATE_ONLY: PackageErrorCode.LICENSE_PRIVATE_ONLY,
        }
    )
)


class PackageValidationError(Exception):
    """Structured error raised when an Environment Hub upload fails checks or admission."""

    def __init__(
        self,
        code: PackageErrorCode,
        message: str,
        *,
        status_code: int = status.HTTP_422_UNPROCESSABLE_ENTITY,
        check_id: PackageCheckId | None = None,
        path: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.check_id = check_id
        self.path = path


@dataclass(frozen=True, slots=True)
class StaticCheckResult:
    id: PackageCheckId
    status: PackageCheckStatus
    detail: str

    def to_dict(self) -> dict[str, str]:
        return {
            "id": self.id.value,
            "status": self.status.value,
            "detail": self.detail,
        }


@dataclass(frozen=True, slots=True)
class PinnedRequirement:
    name: str
    normalized_name: str
    version: str
    sha256_hashes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ValidatedPackage:
    handle: str
    name: str
    version: str
    visibility: EnvHubVisibility
    packaging_kind: EnvHubPackaging
    runtime_kind: str
    manifest: dict[str, Any]
    package_digest: str
    raw_archive_sha256: str
    archive_sha256: str
    clean_archive_bytes: bytes
    license_decision: LicenseDecision
    stripped_files: tuple[str, ...]
    warnings: tuple[str, ...]
    checks: tuple[StaticCheckResult, ...]
    embedded_digests: tuple[str, ...]


@functools.lru_cache(maxsize=1)
def _load_manifest_schema() -> dict[str, Any]:
    schema: dict[str, Any] = json.loads(
        MANIFEST_SCHEMA_PATH.read_text(encoding="utf-8")
    )
    return schema


@functools.lru_cache(maxsize=1)
def _manifest_validator() -> Draft202012Validator:
    return Draft202012Validator(_load_manifest_schema())


def _sha256_prefixed(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _normalize_dist_name(name: str) -> str:
    return _NORMALIZE_DIST_RE.sub("_", name.strip().lower())


def _has_native_extension(path: str) -> bool:
    lowered = PurePosixPath(path).name.lower()
    return any(lowered.endswith(suffix) for suffix in _NATIVE_EXT_SUFFIXES) or (
        ".so." in lowered
    )


def _is_sdist_archive(path: str) -> bool:
    lowered = path.lower()
    return any(lowered.endswith(suffix) for suffix in _SDIST_ARCHIVE_SUFFIXES)


def _is_secret_path(path: str) -> bool:
    if path.isascii():
        lowered = path.lower()
        if not any(anchor in lowered for anchor in _SECRET_PATH_ANCHORS):
            return False
    return bool(_SECRET_PATH_RE.search(path))


def _contains_secret_bytes(data: bytes) -> bool:
    return any(pattern.search(data) for pattern in _SECRET_CONTENT_PATTERNS)


def _is_stripped_proof(path: str) -> bool:
    return PurePosixPath(path).name in STRIPPED_PROOF_FILENAMES


def _validate_non_blank(value: object, *, field_name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{field_name} must not be empty or whitespace.",
            check_id=PackageCheckId.S3,
        )
    if _CONTROL_CHAR_RE.search(value):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{field_name} must not contain control characters.",
            check_id=PackageCheckId.S3,
        )


def _validate_http_url(value: object, *, field_name: str) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(char.isspace() for char in value)
    ):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{field_name} must be a valid http(s) URL without whitespace.",
            check_id=PackageCheckId.S3,
        )
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{field_name} must be an http:// or https:// URL.",
            check_id=PackageCheckId.S3,
        )


def _validate_relative_posix_path(
    value: object, *, field_name: str, allow_dot: bool = False
) -> None:
    if not isinstance(value, str) or not value or value != value.strip():
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{field_name} must be a non-empty relative POSIX path.",
            check_id=PackageCheckId.S3,
        )
    if "\\" in value or value.startswith("/") or _CONTROL_CHAR_RE.search(value):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{field_name} must be a relative POSIX path.",
            check_id=PackageCheckId.S3,
        )
    segments = [segment for segment in value.split("/") if segment]
    if ".." in segments or (not allow_dot and value == "."):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{field_name} must stay beneath the package root.",
            check_id=PackageCheckId.S3,
        )


def normalize_manifest(raw_manifest: Mapping[str, Any]) -> dict[str, Any]:
    """Return a canonical manifest dict matching ALK's normalized lock representation."""
    normalized: dict[str, Any] = {
        "schema": raw_manifest["schema"],
        "api": raw_manifest["api"],
        "name": raw_manifest["name"],
        "version": raw_manifest["version"],
        "kind": raw_manifest["kind"],
        "title": raw_manifest["title"],
        "summary": raw_manifest["summary"],
        "domain": raw_manifest["domain"],
        "modalities": list(raw_manifest["modalities"]),
        "withheld": list(raw_manifest.get("withheld") or []),
        "answer_exposure": raw_manifest["answer_exposure"],
    }

    raw_license = raw_manifest["license"]
    license_dict: dict[str, Any] = {
        "package": raw_license["package"],
        "data": [
            {
                "spdx": item["spdx"],
                "holder": item["holder"],
                "source_url": item["source_url"],
                "attribution": item["attribution"],
            }
            for item in (raw_license.get("data") or [])
        ],
    }
    for optional_key in ("holder", "source_url", "notice"):
        if raw_license.get(optional_key) is not None:
            license_dict[optional_key] = raw_license[optional_key]
    normalized["license"] = license_dict

    raw_splits = raw_manifest["splits"]
    splits_dict: dict[str, int] = {
        "train": int(raw_splits["train"]),
        "test": int(raw_splits.get("test", 0)),
    }
    if raw_splits.get("validation") is not None:
        splits_dict["validation"] = int(raw_splits["validation"])
    normalized["splits"] = splits_dict

    raw_limits = raw_manifest.get("limits") or {}
    normalized["limits"] = {
        key: int(raw_limits.get(key, default))
        for key, default in _DEFAULT_LIMITS.items()
    }

    raw_base = raw_manifest.get("base")
    if raw_base is not None:
        normalized["base"] = {
            "ref": raw_base["ref"],
            "digest": raw_base["digest"],
            "override": list(raw_base["override"]),
        }

    kind = EnvHubPackaging(raw_manifest["kind"])
    if kind is EnvHubPackaging.PYTHON_WHEEL:
        raw_ep = raw_manifest["entrypoints"]
        entrypoints_dict: dict[str, Any] = {
            "tools": list(raw_ep.get("tools") or []),
        }
        for ep_key in ("world", "tasks", "verifier", "reference", "events", "persona"):
            if raw_ep.get(ep_key) is not None:
                entrypoints_dict[ep_key] = raw_ep[ep_key]
        normalized["entrypoints"] = entrypoints_dict
    elif kind is EnvHubPackaging.RELEASE_PAIR:
        normalized["release"] = {"root": raw_manifest["release"]["root"]}
    elif kind is EnvHubPackaging.HARBOR:
        normalized["harbor"] = {"root": raw_manifest["harbor"]["root"]}
    elif kind is EnvHubPackaging.CORPUS:
        normalized["corpus"] = {"release": raw_manifest["corpus"]["release"]}
    elif kind is EnvHubPackaging.BUNDLE_V2:
        normalized["bundle"] = {"root": raw_manifest["bundle"]["root"]}

    return normalized


def _validate_manifest_document(
    manifest_bytes: bytes,
) -> tuple[dict[str, Any], str, str, str]:
    try:
        toml_text = manifest_bytes.decode("utf-8")
        raw_manifest = tomllib.loads(toml_text)
    except (
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
        ValueError,
        RecursionError,
    ) as exc:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"Invalid TOML in {MANIFEST_FILENAME}: {exc}",
            check_id=PackageCheckId.S3,
        ) from None

    if not isinstance(raw_manifest, dict):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{MANIFEST_FILENAME} must decode to a TOML table.",
            check_id=PackageCheckId.S3,
        )

    errors = sorted(
        _manifest_validator().iter_errors(raw_manifest),
        key=lambda err: list(err.path),
    )
    if errors:
        first = errors[0]
        field_path = ".".join(str(part) for part in first.path) or "<root>"
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{MANIFEST_FILENAME} validation failed at {field_path}: {first.message}",
            check_id=PackageCheckId.S3,
        )

    raw_name = raw_manifest["name"]
    raw_version = raw_manifest["version"]
    if not raw_name.startswith("@"):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{MANIFEST_FILENAME} name must start with '@'.",
            check_id=PackageCheckId.S3,
        )
    ref_match = omega_refs.REF.match(raw_name[1:])
    if ref_match is None or ref_match.group(3) is not None:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{MANIFEST_FILENAME} name {raw_name!r} is not a valid '@handle/name' reference.",
            check_id=PackageCheckId.S3,
        )
    if not omega_refs.is_semver(raw_version):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{MANIFEST_FILENAME} version {raw_version!r} must be strict MAJOR.MINOR.PATCH.",
            check_id=PackageCheckId.S3,
        )

    _validate_non_blank(raw_manifest["title"], field_name="title")
    _validate_non_blank(raw_manifest["summary"], field_name="summary")

    raw_license = raw_manifest["license"]
    _validate_non_blank(raw_license["package"], field_name="license.package")
    if raw_license.get("holder") is not None:
        _validate_non_blank(raw_license["holder"], field_name="license.holder")
    if raw_license.get("notice") is not None:
        _validate_non_blank(raw_license["notice"], field_name="license.notice")
    if raw_license.get("source_url") is not None:
        _validate_http_url(raw_license["source_url"], field_name="license.source_url")
    for idx, data_item in enumerate(raw_license.get("data") or []):
        _validate_non_blank(data_item["spdx"], field_name=f"license.data[{idx}].spdx")
        _validate_non_blank(
            data_item["holder"], field_name=f"license.data[{idx}].holder"
        )
        _validate_http_url(
            data_item["source_url"], field_name=f"license.data[{idx}].source_url"
        )
        _validate_non_blank(
            data_item["attribution"], field_name=f"license.data[{idx}].attribution"
        )

    raw_splits = raw_manifest["splits"]
    total_tasks = (
        int(raw_splits["train"])
        + int(raw_splits.get("test", 0))
        + int(raw_splits.get("validation") or 0)
    )
    if total_tasks < 1:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            "splits must declare at least one task.",
            check_id=PackageCheckId.S3,
        )

    kind = EnvHubPackaging(raw_manifest["kind"])
    if kind is EnvHubPackaging.PYTHON_WHEEL:
        entrypoints = raw_manifest["entrypoints"]
        for ep_key in ("world", "tasks", "verifier", "reference", "events", "persona"):
            ep_val = entrypoints.get(ep_key)
            if ep_val is not None and ep_val.split(":", 1)[0].split(".", 1)[0] == "fi":
                raise PackageValidationError(
                    PackageErrorCode.MANIFEST_INVALID,
                    f"entrypoints.{ep_key} cannot target the reserved 'fi' namespace.",
                    check_id=PackageCheckId.S3,
                )
        for ep_val in entrypoints.get("tools") or []:
            if ep_val.split(":", 1)[0].split(".", 1)[0] == "fi":
                raise PackageValidationError(
                    PackageErrorCode.MANIFEST_INVALID,
                    "entrypoints.tools cannot target the reserved 'fi' namespace.",
                    check_id=PackageCheckId.S3,
                )
        raw_base = raw_manifest.get("base")
        if raw_base is not None:
            for override_item in raw_base["override"]:
                ep_field = _FORK_OVERRIDE_TO_ENTRYPOINT[override_item]
                if not entrypoints.get(ep_field):
                    raise PackageValidationError(
                        PackageErrorCode.MANIFEST_INVALID,
                        f"python_wheel fork overriding {override_item!r} must declare entrypoints.{ep_field}.",
                        check_id=PackageCheckId.S3,
                    )
    elif kind is EnvHubPackaging.RELEASE_PAIR:
        _validate_relative_posix_path(
            raw_manifest["release"]["root"], field_name="release.root", allow_dot=True
        )
    elif kind is EnvHubPackaging.HARBOR:
        _validate_relative_posix_path(
            raw_manifest["harbor"]["root"], field_name="harbor.root", allow_dot=True
        )
    elif kind is EnvHubPackaging.CORPUS:
        _validate_relative_posix_path(
            raw_manifest["corpus"]["release"],
            field_name="corpus.release",
            allow_dot=True,
        )
    elif kind is EnvHubPackaging.BUNDLE_V2:
        _validate_relative_posix_path(
            raw_manifest["bundle"]["root"], field_name="bundle.root", allow_dot=True
        )

    normalized = normalize_manifest(raw_manifest)
    return normalized, ref_match.group(1), ref_match.group(2), raw_version


def _verify_or_compute_package_digest(
    clean_files: Mapping[str, bytes],
    normalized_manifest: Mapping[str, Any],
) -> str:
    shipped_files = {
        path: data for path, data in clean_files.items() if path != LOCK_FILENAME
    }
    actual_records = [
        {
            "path": path,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size": len(data),
        }
        for path, data in sorted(shipped_files.items())
    ]

    lock_bytes = clean_files.get(LOCK_FILENAME)
    if lock_bytes is None:
        unsigned_lock = {
            "schema_version": LOCK_SCHEMA_VERSION,
            "manifest": dict(normalized_manifest),
            "files": actual_records,
        }
        return harness_releases.release_manifest_digest(unsigned_lock)

    try:
        raw_lock = json.loads(lock_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"Invalid JSON in {LOCK_FILENAME}: {exc}",
            check_id=PackageCheckId.S3,
        ) from None

    if not isinstance(raw_lock, dict) or set(raw_lock.keys()) != _LOCK_KEYS:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{LOCK_FILENAME} has an invalid structure.",
            check_id=PackageCheckId.S3,
        )
    if raw_lock["schema_version"] != LOCK_SCHEMA_VERSION:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{LOCK_FILENAME} has unsupported schema_version.",
            check_id=PackageCheckId.S3,
        )
    declared_digest = raw_lock["digest"]
    if (
        not isinstance(declared_digest, str)
        or _DIGEST_RE.fullmatch(declared_digest) is None
    ):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{LOCK_FILENAME} digest is malformed.",
            check_id=PackageCheckId.S3,
        )
    if raw_lock["manifest"] != dict(normalized_manifest):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{LOCK_FILENAME} manifest does not match {MANIFEST_FILENAME}.",
            check_id=PackageCheckId.S3,
        )

    raw_files = raw_lock["files"]
    if not isinstance(raw_files, list):
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{LOCK_FILENAME} files must be a list.",
            check_id=PackageCheckId.S3,
        )
    previous_path: str | None = None
    for item in raw_files:
        if not isinstance(item, dict) or set(item.keys()) != _FILE_RECORD_KEYS:
            raise PackageValidationError(
                PackageErrorCode.MANIFEST_INVALID,
                f"{LOCK_FILENAME} contains a malformed file record.",
                check_id=PackageCheckId.S3,
            )
        rel_path = item["path"]
        sha_hex = item["sha256"]
        size_val = item["size"]
        if (
            not isinstance(rel_path, str)
            or rel_path == LOCK_FILENAME
            or not isinstance(sha_hex, str)
            or _SHA256_HEX_RE.fullmatch(sha_hex) is None
            or type(size_val) is not int
            or size_val < 0
        ):
            raise PackageValidationError(
                PackageErrorCode.MANIFEST_INVALID,
                f"{LOCK_FILENAME} contains an invalid file record.",
                check_id=PackageCheckId.S3,
            )
        if previous_path is not None and rel_path <= previous_path:
            raise PackageValidationError(
                PackageErrorCode.MANIFEST_INVALID,
                f"{LOCK_FILENAME} file records must be strictly sorted and unique.",
                check_id=PackageCheckId.S3,
            )
        previous_path = rel_path

    if raw_files != actual_records:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{LOCK_FILENAME} file list or checksums do not match archive contents.",
            check_id=PackageCheckId.S3,
        )

    computed_digest = harness_releases.release_manifest_digest(raw_lock)
    if computed_digest != declared_digest:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"{LOCK_FILENAME} digest does not match its contents.",
            check_id=PackageCheckId.S3,
        )
    return declared_digest


def _segment_to_regex(segment: str) -> str:
    tokens: list[str] = []
    index = 0
    length = len(segment)
    while index < length:
        char = segment[index]
        if char == "*":
            tokens.append("[^/]*")
            index += 1
        elif char == "?":
            tokens.append("[^/]")
            index += 1
        elif char == "[":
            close = index + 1
            if close < length and segment[close] in ("!", "^"):
                close += 1
            if close < length and segment[close] == "]":
                close += 1
            while close < length and segment[close] != "]":
                close += 1
            if close >= length:
                tokens.append(re.escape(char))
                index += 1
            else:
                body = segment[index + 1 : close]
                if body.startswith("!"):
                    body = "^" + body[1:]
                body = body.replace("\\", "\\\\")
                tokens.append(f"(?!/)[{body}]")
                index = close + 1
        else:
            tokens.append(re.escape(char))
            index += 1
    return "".join(tokens)


def _compile_withheld_glob(pattern: str) -> tuple[str, re.Pattern[str]]:
    if (
        not isinstance(pattern, str)
        or not pattern
        or pattern != pattern.strip()
        or "\\" in pattern
        or pattern.startswith("/")
        or _CONTROL_CHAR_RE.search(pattern)
    ):
        raise PackageValidationError(
            PackageErrorCode.WITHHELD_GLOB_INVALID,
            f"Withheld glob {pattern!r} must be a non-empty relative POSIX pattern.",
            check_id=PackageCheckId.S6,
        )
    normalized = pattern
    while normalized.startswith("./"):
        normalized = normalized[2:]
    if normalized.endswith("/"):
        normalized += "**"

    raw_segments = [segment for segment in normalized.split("/") if segment]
    if not raw_segments or ".." in raw_segments or normalized == ".":
        raise PackageValidationError(
            PackageErrorCode.WITHHELD_GLOB_INVALID,
            f"Withheld glob {pattern!r} must stay beneath the package root.",
            check_id=PackageCheckId.S6,
        )
    if raw_segments[0] == "environment":
        raise PackageValidationError(
            PackageErrorCode.WITHHELD_GLOB_INVALID,
            f"Withheld glob {pattern!r} must not match inside 'environment/'.",
            check_id=PackageCheckId.S6,
        )

    segments: list[str] = []
    for segment in raw_segments:
        if segment == "**" and segments and segments[-1] == "**":
            continue
        segments.append(segment)

    regex_parts: list[str] = ["^"]
    for idx, segment in enumerate(segments):
        is_last = idx == len(segments) - 1
        if segment == "**":
            regex_parts.append(".+" if is_last else "(?:.+/)?")
        else:
            regex_parts.append(_segment_to_regex(segment))
            if not is_last:
                regex_parts.append("/")
    regex_parts.append(r"\Z")
    return normalized, re.compile("".join(regex_parts))


def _check_withheld_globs(
    withheld_globs: Sequence[str],
    clean_files: Mapping[str, bytes],
) -> None:
    candidate_paths = [path for path in clean_files if path != LOCK_FILENAME]
    for pattern in withheld_globs:
        _, compiled = _compile_withheld_glob(pattern)
        matched = [path for path in candidate_paths if compiled.match(path) is not None]
        if any(PurePosixPath(path).parts[0] == "environment" for path in matched):
            raise PackageValidationError(
                PackageErrorCode.WITHHELD_GLOB_INVALID,
                f"Withheld glob {pattern!r} must not match files inside 'environment/'.",
                check_id=PackageCheckId.S6,
            )
        if not matched:
            raise PackageValidationError(
                PackageErrorCode.WITHHELD_GLOB_INVALID,
                f"Withheld glob {pattern!r} matched no files in the package.",
                check_id=PackageCheckId.S6,
            )


def _iter_embedded_release_json(
    clean_files: Mapping[str, bytes],
) -> list[tuple[str, dict[str, Any]]]:
    parsed_docs: list[tuple[str, dict[str, Any]]] = []
    for path, data in sorted(clean_files.items()):
        basename = PurePosixPath(path).name
        if basename not in _RELEASE_JSON_BASENAMES:
            continue
        if len(data) > _MAX_INSPECTED_JSON_BYTES:
            continue
        try:
            doc = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            continue
        if isinstance(doc, dict):
            parsed_docs.append((path, doc))
    return parsed_docs


def _check_no_agent_code(
    packaging_kind: EnvHubPackaging,
    release_docs: Sequence[tuple[str, dict[str, Any]]],
) -> None:
    if packaging_kind is EnvHubPackaging.BUNDLE_V2:
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_CONTAINS_AGENT,
            "Bundle V2 packages contain agent code and are allowed for private submissions only.",
            check_id=PackageCheckId.S7,
        )

    for path, doc in release_docs:
        schema_version = doc.get("schema_version")
        if schema_version == _BUNDLE_V2_SCHEMA:
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_CONTAINS_AGENT,
                f"Public packages cannot contain Bundle V2 manifests ({path}).",
                check_id=PackageCheckId.S7,
            )
        basename = PurePosixPath(path).name
        is_env_release = schema_version == _ENVIRONMENT_RELEASE_SCHEMA or basename in {
            "environment.json",
            "environment-release.json",
            "release.json",
        }
        if not is_env_release:
            continue
        if doc.get("source") is not None:
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_CONTAINS_AGENT,
                f"Public packages cannot include an environment 'source' reference ({path}).",
                check_id=PackageCheckId.S7,
            )
        handlers = doc.get("handlers")
        if isinstance(handlers, Mapping):
            for handler_entry in handlers.values():
                if handler_entry == ReleaseHandlerMode.CUSTOMER_SOURCE.value or (
                    isinstance(handler_entry, Mapping)
                    and handler_entry.get("mode")
                    == ReleaseHandlerMode.CUSTOMER_SOURCE.value
                ):
                    raise PackageValidationError(
                        PackageErrorCode.PACKAGE_CONTAINS_AGENT,
                        f"Public packages cannot include customer_source handlers ({path}).",
                        check_id=PackageCheckId.S7,
                    )
        elif isinstance(handlers, list):
            for handler_entry in handlers:
                if handler_entry == ReleaseHandlerMode.CUSTOMER_SOURCE.value or (
                    isinstance(handler_entry, Mapping)
                    and handler_entry.get("mode")
                    == ReleaseHandlerMode.CUSTOMER_SOURCE.value
                ):
                    raise PackageValidationError(
                        PackageErrorCode.PACKAGE_CONTAINS_AGENT,
                        f"Public packages cannot include customer_source handlers ({path}).",
                        check_id=PackageCheckId.S7,
                    )


def _is_native_mode_value(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() in _NATIVE_OBSERVATION_MODES


def _phase_entry_needs_native_observation(entry: object) -> bool:
    if _is_native_mode_value(entry):
        return True
    if not isinstance(entry, Mapping):
        return False
    for key in ("kind", "mode", "type", "execution", "observation_mode"):
        if _is_native_mode_value(entry.get(key)):
            return True
    if entry.get("native_observation") is True:
        return True
    phase_kind = (
        str(entry.get("kind") or entry.get("type") or entry.get("phase") or "")
        .strip()
        .lower()
    )
    return phase_kind == "observation" and (
        entry.get("native") is True
        or _is_native_mode_value(entry.get("mode"))
        or _is_native_mode_value(entry.get("execution"))
    )


def _document_needs_native_observation(doc: Mapping[str, Any]) -> bool:
    for key in (
        "native_observation",
        "requires_native_observation",
        "requires_native_observations",
    ):
        if doc.get(key) is True:
            return True

    if _is_native_mode_value(doc.get("observation_mode")):
        return True

    native_obs_phases = doc.get("native_observation_phases")
    if native_obs_phases is True or (
        isinstance(native_obs_phases, (list, Mapping)) and bool(native_obs_phases)
    ):
        return True

    for phase_key in ("observation_phases", "phases"):
        raw_phases = doc.get(phase_key)
        if isinstance(raw_phases, list) and any(
            _phase_entry_needs_native_observation(item) for item in raw_phases
        ):
            return True
        if isinstance(raw_phases, Mapping) and any(
            _phase_entry_needs_native_observation(item) for item in raw_phases.values()
        ):
            return True

    state = doc.get("state")
    if isinstance(state, Mapping) and (
        _is_native_mode_value(state.get("kind"))
        or state.get("native_observation") is True
    ):
        return True

    runtime = doc.get("runtime")
    if isinstance(runtime, Mapping):
        if _document_needs_native_observation(runtime):
            return True
        runtime_observations = runtime.get("observations")
        if isinstance(runtime_observations, (Mapping, list)) and bool(
            runtime_observations
        ):
            return True

    for nested_key in ("metadata", "observation", "observations", "execution"):
        nested = doc.get(nested_key)
        if isinstance(nested, Mapping) and _document_needs_native_observation(nested):
            return True

    scenarios = doc.get("scenarios")
    if isinstance(scenarios, list):
        for scenario in scenarios:
            if isinstance(scenario, Mapping) and _document_needs_native_observation(
                scenario
            ):
                return True

    return False


def _check_no_native_observation_phases(
    clean_files: Mapping[str, bytes],
    release_docs: Sequence[tuple[str, dict[str, Any]]],
) -> None:
    for path, data in sorted(clean_files.items()):
        basename = PurePosixPath(path).name
        if basename == _OBSERVATIONS_JSON_BASENAME:
            if len(data) > _MAX_INSPECTED_JSON_BYTES:
                raise PackageValidationError(
                    PackageErrorCode.NATIVE_OBSERVATION_NOT_ALLOWED,
                    f"Public packages cannot require native observation phases ({path}).",
                    check_id=PackageCheckId.S7,
                    path=path,
                )
            try:
                parsed = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                parsed = None
            if parsed is None or (isinstance(parsed, (Mapping, list)) and bool(parsed)):
                raise PackageValidationError(
                    PackageErrorCode.NATIVE_OBSERVATION_NOT_ALLOWED,
                    f"Public packages cannot require native observation phases ({path}).",
                    check_id=PackageCheckId.S7,
                    path=path,
                )
        elif basename == _SCENARIO_JSON_BASENAME:
            if len(data) > _MAX_INSPECTED_JSON_BYTES:
                continue
            try:
                scenario_doc = json.loads(data.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                continue
            if isinstance(scenario_doc, Mapping) and _document_needs_native_observation(
                scenario_doc
            ):
                raise PackageValidationError(
                    PackageErrorCode.NATIVE_OBSERVATION_NOT_ALLOWED,
                    f"Public packages cannot require native observation phases ({path}).",
                    check_id=PackageCheckId.S7,
                    path=path,
                )

    for path, doc in release_docs:
        if _document_needs_native_observation(doc):
            raise PackageValidationError(
                PackageErrorCode.NATIVE_OBSERVATION_NOT_ALLOWED,
                f"Public packages cannot require native observation phases ({path}).",
                check_id=PackageCheckId.S7,
                path=path,
            )


def _parse_requirements_lock(raw_bytes: bytes) -> tuple[PinnedRequirement, ...]:
    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackageValidationError(
            PackageErrorCode.WHEEL_NOT_SUPPORTED,
            f"{REQUIREMENTS_LOCK_FILENAME} must be valid UTF-8 text: {exc}",
            check_id=PackageCheckId.S8,
        ) from None

    logical_lines: list[str] = []
    buffer = ""
    for raw_line in raw_text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            if buffer:
                logical_lines.append(buffer.strip())
                buffer = ""
            continue
        comment_stripped = raw_line.split("#", 1)[0].rstrip()
        if not comment_stripped.strip():
            continue
        if comment_stripped.endswith("\\"):
            buffer = f"{buffer} {comment_stripped[:-1].strip()}".strip()
        else:
            buffer = f"{buffer} {comment_stripped.strip()}".strip()
            logical_lines.append(buffer)
            buffer = ""
    if buffer:
        logical_lines.append(buffer.strip())

    requirements: list[PinnedRequirement] = []
    seen_names: set[str] = set()
    for line in logical_lines:
        tokens = line.split()
        if not tokens:
            continue
        spec_token = tokens[0]
        if (
            spec_token.startswith("-")
            or "://" in spec_token
            or spec_token.startswith((".", "/"))
        ):
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Unsupported option or reference in {REQUIREMENTS_LOCK_FILENAME}: {spec_token!r}.",
                check_id=PackageCheckId.S8,
            )
        spec_match = _PINNED_SPEC_RE.fullmatch(spec_token)
        if spec_match is None:
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Every entry in {REQUIREMENTS_LOCK_FILENAME} must pin an exact 'name==version'.",
                check_id=PackageCheckId.S8,
            )
        dist_name, dist_version = spec_match.group(1), spec_match.group(2)
        hashes: list[str] = []
        for flag in tokens[1:]:
            hash_match = _SHA256_HASH_FLAG_RE.fullmatch(flag)
            if hash_match is None:
                raise PackageValidationError(
                    PackageErrorCode.WHEEL_NOT_SUPPORTED,
                    f"Invalid hash option in {REQUIREMENTS_LOCK_FILENAME} for {dist_name!r}.",
                    check_id=PackageCheckId.S8,
                )
            hashes.append(hash_match.group(1))
        if not hashes:
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Missing --hash=sha256:... pin for {dist_name}=={dist_version} in {REQUIREMENTS_LOCK_FILENAME}.",
                check_id=PackageCheckId.S8,
            )
        normalized = _normalize_dist_name(dist_name)
        if normalized in seen_names:
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Duplicate requirement {dist_name!r} in {REQUIREMENTS_LOCK_FILENAME}.",
                check_id=PackageCheckId.S8,
            )
        seen_names.add(normalized)
        requirements.append(
            PinnedRequirement(
                name=dist_name,
                normalized_name=normalized,
                version=dist_version,
                sha256_hashes=tuple(dict.fromkeys(hashes)),
            )
        )
    return tuple(requirements)


def _parse_wheel_filename(path: str) -> tuple[str, str]:
    filename = PurePosixPath(path).name
    if not filename.endswith(".whl"):
        raise PackageValidationError(
            PackageErrorCode.WHEEL_NOT_SUPPORTED,
            f"Expected a .whl file, got {path!r}.",
            check_id=PackageCheckId.S8,
        )
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        raise PackageValidationError(
            PackageErrorCode.WHEEL_NOT_SUPPORTED,
            f"Invalid wheel filename {filename!r}.",
            check_id=PackageCheckId.S8,
        )
    dist_name = _normalize_dist_name(parts[0])
    dist_version = parts[1]
    abi_tag = parts[-2]
    platform_tag = parts[-1]
    if abi_tag != "none" or platform_tag != "any":
        raise PackageValidationError(
            PackageErrorCode.WHEEL_NOT_SUPPORTED,
            f"Wheel {filename!r} is not pure Python (tags {abi_tag}-{platform_tag}).",
            check_id=PackageCheckId.S8,
        )
    return dist_name, dist_version


def _validate_zip_member_path(wheel_path: str, raw_name: str) -> str:
    if (
        not raw_name
        or raw_name.startswith("/")
        or "\\" in raw_name
        or _CONTROL_CHAR_RE.search(raw_name)
    ):
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_UNSAFE_PATH,
            f"Unsafe wheel member path in {wheel_path!r}.",
            check_id=PackageCheckId.S2,
        )
    cleaned = raw_name.rstrip("/")
    parsed = PurePosixPath(cleaned)
    if not cleaned or parsed.is_absolute() or not parsed.parts or ".." in parsed.parts:
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_UNSAFE_PATH,
            f"Path traversal member in wheel {wheel_path!r}.",
            check_id=PackageCheckId.S2,
        )
    return parsed.as_posix()


def _read_bounded_zip_member(
    stream: Any,
    *,
    remaining_budget: int,
    limit_bytes: int,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > remaining_budget:
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_TOO_LARGE,
                f"Unpacked python_wheel package exceeds the {limit_bytes}-byte limit.",
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                check_id=PackageCheckId.S1,
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _check_wheel_metadata_license(
    wheel_path: str,
    metadata_bytes: bytes | None,
    *,
    visibility: EnvHubVisibility,
) -> str | None:
    if metadata_bytes is None:
        if visibility is EnvHubVisibility.PUBLIC:
            raise PackageValidationError(
                PackageErrorCode.LICENSE_UNVERIFIED,
                f"Bundled wheel {wheel_path!r} is missing .dist-info/METADATA licence declaration.",
                check_id=PackageCheckId.S4,
            )
        return f"Bundled wheel {wheel_path!r} has no .dist-info/METADATA licence declaration."

    headers = BytesParser(policy=email_default_policy).parsebytes(metadata_bytes)
    candidates: list[str] = []
    for field_name in ("License-Expression", "License"):
        raw_value = headers.get(field_name)
        if raw_value is not None:
            cleaned = " ".join(str(raw_value).split()).strip()
            if cleaned and cleaned.upper() not in _UNSPECIFIED_WHEEL_LICENSES:
                candidates.append(cleaned)
    for classifier in headers.get_all("Classifier", []):
        mapped = _OSI_CLASSIFIER_SPDX.get(str(classifier).strip().lower())
        if mapped:
            candidates.append(mapped)

    if not candidates:
        if visibility is EnvHubVisibility.PUBLIC:
            raise PackageValidationError(
                PackageErrorCode.LICENSE_UNVERIFIED,
                f"Bundled wheel {wheel_path!r} has missing or unspecified licence metadata.",
                check_id=PackageCheckId.S4,
            )
        return (
            f"Bundled wheel {wheel_path!r} has missing or unspecified licence metadata."
        )

    for candidate in candidates:
        if candidate in LICENSE_TABLE:
            decision = evaluate_licenses(candidate)
            error_code = decision.error_for_visibility(visibility)
            if error_code is not None:
                raise PackageValidationError(
                    _LICENSE_ERROR_TO_PACKAGE_ERROR[error_code],
                    f"Bundled wheel {wheel_path!r} licence {candidate!r} is not allowed for {visibility.value} publishing.",
                    check_id=PackageCheckId.S4,
                )
            return None

    declared = candidates[0]
    if visibility is EnvHubVisibility.PUBLIC:
        raise PackageValidationError(
            PackageErrorCode.LICENSE_UNVERIFIED,
            f"Bundled wheel {wheel_path!r} declares unlisted licence {declared!r}.",
            check_id=PackageCheckId.S4,
        )
    return f"Bundled wheel {wheel_path!r} declares unlisted licence {declared!r}."


def _validate_python_wheels(
    clean_files: Mapping[str, bytes],
    *,
    visibility: EnvHubVisibility,
    unpacked_limit: int,
) -> tuple[list[tuple[str, bytes]], list[str]]:
    """Validate S8 (pure Python wheels + requirements.lock), S1 64 MiB wheel cap, and wheel licences."""
    for path in sorted(clean_files):
        if _is_sdist_archive(path):
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Source distribution archive {path!r} is not supported; upload pure-Python wheels only.",
                check_id=PackageCheckId.S8,
            )
        if _has_native_extension(path):
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Native extension {path!r} is not supported in python_wheel packages.",
                check_id=PackageCheckId.S8,
            )

    wheel_paths = sorted(path for path in clean_files if path.lower().endswith(".whl"))
    if not wheel_paths:
        raise PackageValidationError(
            PackageErrorCode.WHEEL_NOT_SUPPORTED,
            "python_wheel packages must contain at least one pure-Python .whl file.",
            check_id=PackageCheckId.S8,
        )

    requirements: tuple[PinnedRequirement, ...] = ()
    if REQUIREMENTS_LOCK_FILENAME in clean_files:
        requirements = _parse_requirements_lock(clean_files[REQUIREMENTS_LOCK_FILENAME])
    requirements_by_key = {
        (req.normalized_name, req.version): req for req in requirements
    }

    non_wheel_bytes = sum(
        len(data)
        for path, data in clean_files.items()
        if not path.lower().endswith(".whl")
    )
    if non_wheel_bytes > unpacked_limit:
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_TOO_LARGE,
            f"Unpacked python_wheel package exceeds the {unpacked_limit}-byte limit.",
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            check_id=PackageCheckId.S1,
        )

    remaining_budget = unpacked_limit - non_wheel_bytes
    extracted_wheel_members: list[tuple[str, bytes]] = []
    warnings: list[str] = []
    matched_requirement_keys: set[tuple[str, str]] = set()
    unpinned_package_wheels: list[str] = []

    for wheel_path in wheel_paths:
        wheel_bytes = clean_files[wheel_path]
        dist_name, dist_version = _parse_wheel_filename(wheel_path)
        wheel_sha256 = hashlib.sha256(wheel_bytes).hexdigest()

        try:
            zf = zipfile.ZipFile(io.BytesIO(wheel_bytes), mode="r")
        except (zipfile.BadZipFile, OSError, ValueError):
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Wheel {wheel_path!r} is not a valid ZIP archive.",
                check_id=PackageCheckId.S8,
            ) from None

        with zf:
            infos = zf.infolist()
            if len(infos) > MAX_PACKAGE_FILES:
                raise PackageValidationError(
                    PackageErrorCode.PACKAGE_UNSAFE_PATH,
                    f"Wheel {wheel_path!r} exceeds the {MAX_PACKAGE_FILES}-file member cap.",
                    check_id=PackageCheckId.S2,
                )

            seen_members: set[str] = set()
            wheel_meta_bytes: bytes | None = None
            package_meta_bytes: bytes | None = None
            for info in infos:
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise PackageValidationError(
                        PackageErrorCode.PACKAGE_UNSAFE_PATH,
                        f"Wheel {wheel_path!r} contains a symlink member.",
                        check_id=PackageCheckId.S2,
                    )
                if info.is_dir():
                    continue
                member_path = _validate_zip_member_path(wheel_path, info.filename)
                if member_path in seen_members:
                    raise PackageValidationError(
                        PackageErrorCode.WHEEL_NOT_SUPPORTED,
                        f"Wheel {wheel_path!r} contains duplicate member {member_path!r}.",
                        check_id=PackageCheckId.S8,
                    )
                seen_members.add(member_path)

                parts = PurePosixPath(member_path).parts
                if parts[0] == "fi":
                    raise PackageValidationError(
                        PackageErrorCode.WHEEL_NOT_SUPPORTED,
                        f"Wheel {wheel_path!r} installs into the reserved 'fi' namespace.",
                        check_id=PackageCheckId.S8,
                    )
                if _has_native_extension(member_path):
                    raise PackageValidationError(
                        PackageErrorCode.WHEEL_NOT_SUPPORTED,
                        f"Wheel {wheel_path!r} contains native extension {member_path!r}.",
                        check_id=PackageCheckId.S8,
                    )

                try:
                    with zf.open(info, mode="r") as member_stream:
                        member_bytes = _read_bounded_zip_member(
                            member_stream,
                            remaining_budget=remaining_budget,
                            limit_bytes=unpacked_limit,
                        )
                except (zipfile.BadZipFile, zlib.error, EOFError, OSError):
                    raise PackageValidationError(
                        PackageErrorCode.WHEEL_NOT_SUPPORTED,
                        f"Wheel {wheel_path!r} contains a corrupt member.",
                        check_id=PackageCheckId.S8,
                    ) from None

                remaining_budget -= len(member_bytes)
                extracted_wheel_members.append(
                    (f"{wheel_path}:{member_path}", member_bytes)
                )
                if len(parts) == 2 and parts[0].endswith(".dist-info"):
                    if parts[1] == "WHEEL":
                        wheel_meta_bytes = member_bytes
                    elif parts[1] == "METADATA":
                        package_meta_bytes = member_bytes

        if wheel_meta_bytes is None:
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Wheel {wheel_path!r} is missing .dist-info/WHEEL metadata.",
                check_id=PackageCheckId.S8,
            )
        wheel_headers = BytesParser(policy=email_default_policy).parsebytes(
            wheel_meta_bytes
        )
        root_is_purelib = (
            str(wheel_headers.get("Root-Is-Purelib") or "").strip().lower()
        )
        if root_is_purelib != "true":
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Wheel {wheel_path!r} must declare Root-Is-Purelib: true.",
                check_id=PackageCheckId.S8,
            )

        warning = _check_wheel_metadata_license(
            wheel_path, package_meta_bytes, visibility=visibility
        )
        if warning is not None:
            warnings.append(warning)

        req_key = (dist_name, dist_version)
        requirement = requirements_by_key.get(req_key)
        is_dep_wheel = wheel_path.startswith(DEPENDENCY_WHEELS_PREFIX)
        if requirement is not None:
            if wheel_sha256 not in requirement.sha256_hashes:
                raise PackageValidationError(
                    PackageErrorCode.WHEEL_NOT_SUPPORTED,
                    f"Wheel {wheel_path!r} SHA-256 does not match {REQUIREMENTS_LOCK_FILENAME}.",
                    check_id=PackageCheckId.S8,
                )
            matched_requirement_keys.add(req_key)
        elif is_dep_wheel:
            raise PackageValidationError(
                PackageErrorCode.WHEEL_NOT_SUPPORTED,
                f"Bundled dependency wheel {wheel_path!r} is not pinned in {REQUIREMENTS_LOCK_FILENAME}.",
                check_id=PackageCheckId.S8,
            )
        else:
            unpinned_package_wheels.append(wheel_path)

    if len(unpinned_package_wheels) > 1:
        raise PackageValidationError(
            PackageErrorCode.WHEEL_NOT_SUPPORTED,
            f"Unpinned extra wheel(s) not listed in {REQUIREMENTS_LOCK_FILENAME}: "
            f"{', '.join(unpinned_package_wheels)}.",
            check_id=PackageCheckId.S8,
        )

    missing_requirements = [
        f"{req.name}=={req.version}"
        for req in requirements
        if (req.normalized_name, req.version) not in matched_requirement_keys
    ]
    if missing_requirements:
        raise PackageValidationError(
            PackageErrorCode.WHEEL_NOT_SUPPORTED,
            f"Missing bundled wheel(s) for {REQUIREMENTS_LOCK_FILENAME}: "
            f"{', '.join(missing_requirements)}.",
            check_id=PackageCheckId.S8,
        )

    return extracted_wheel_members, warnings


def _check_secrets(
    clean_files: Mapping[str, bytes],
    wheel_members: Sequence[tuple[str, bytes]],
) -> None:
    for path, data in sorted(clean_files.items()):
        if _is_secret_path(path):
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_CONTAINS_SECRET,
                f"Secret file is not allowed in package: {path}",
                check_id=PackageCheckId.S9,
                path=path,
            )
        if path.lower().endswith(".whl"):
            continue
        if _contains_secret_bytes(data):
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_CONTAINS_SECRET,
                f"Secret material detected in {path}; remove it before uploading.",
                check_id=PackageCheckId.S9,
                path=path,
            )

    for full_member_path, member_bytes in wheel_members:
        _, _, inner_path = full_member_path.partition(":")
        if _is_secret_path(inner_path):
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_CONTAINS_SECRET,
                f"Secret file is not allowed inside wheel: {full_member_path}",
                check_id=PackageCheckId.S9,
                path=full_member_path,
            )
        if _contains_secret_bytes(member_bytes):
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_CONTAINS_SECRET,
                f"Secret material detected in {full_member_path}; remove it before uploading.",
                check_id=PackageCheckId.S9,
                path=full_member_path,
            )


def _extract_embedded_digests(
    normalized_manifest: Mapping[str, Any],
    release_docs: Sequence[tuple[str, dict[str, Any]]],
) -> tuple[str, ...]:
    digests: list[str] = []

    def _add(candidate: object) -> None:
        if isinstance(candidate, str) and _DIGEST_RE.fullmatch(candidate):
            digests.append(candidate)

    base = normalized_manifest.get("base")
    if isinstance(base, Mapping):
        _add(base.get("digest"))

    for _, doc in release_docs:
        for key in ("digest", "environment_digest", "suite_digest", "derived_from"):
            _add(doc.get(key))
        for nested_key in ("extends", "parent", "environment", "provenance", "source"):
            nested = doc.get(nested_key)
            if isinstance(nested, Mapping):
                _add(nested.get("digest"))
                _add(nested.get("derived_from"))

    return tuple(dict.fromkeys(digests))


def _is_any_digest_blocked(digests: Sequence[str]) -> bool:
    for digest in digests:
        if not digest:
            continue
        bare_hex = digest.removeprefix("sha256:")
        prefixed = f"sha256:{bare_hex}" if _SHA256_HEX_RE.fullmatch(bare_hex) else None
        if blocklist.is_blocked(
            digest=prefixed,
            bundle_sha256=bare_hex if _SHA256_HEX_RE.fullmatch(bare_hex) else None,
        ):
            return True
    return False


def validate_package(
    archive_bytes: bytes,
    *,
    visibility: EnvHubVisibility = EnvHubVisibility.PRIVATE,
    check_blocklist: bool = True,
) -> ValidatedPackage:
    """Run static checks S1-S10 on an uploaded package archive without importing or executing anything."""
    max_upload_bytes = int(settings.HARNESS_BUNDLE_UPLOAD_MAX_BYTES)
    max_inflated_bytes = min(
        int(
            getattr(
                settings,
                "HARNESS_BUNDLE_UPLOAD_MAX_INFLATED_BYTES",
                max_upload_bytes,
            )
        ),
        max_upload_bytes,
    )

    # S1: Compressed archive size limit.
    if len(archive_bytes) > max_upload_bytes:
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_TOO_LARGE,
            f"Package exceeds the {max_upload_bytes}-byte compressed upload limit.",
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            check_id=PackageCheckId.S1,
        )
    raw_archive_sha256 = _sha256_prefixed(archive_bytes)

    # S2: Safe tar paths, no symlinks/hardlinks/devices, inflated cap, <= 20,000 files.
    try:
        raw_files = archives.read_archive(
            archive_bytes,
            max_inflated_bytes=max_inflated_bytes,
        )
    except HostedHarnessError as exc:
        if exc.code == "archive_too_large":
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_TOO_LARGE,
                f"Unpacked package exceeds the {max_inflated_bytes}-byte inflated size limit.",
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                check_id=PackageCheckId.S1,
            ) from None
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_UNSAFE_PATH,
            "Package archive contains an unsafe or unreadable member.",
            check_id=PackageCheckId.S2,
        ) from None
    except (
        EOFError,
        OSError,
        tarfile.TarError,
        zlib.error,
        ValueError,
        RecursionError,
    ):
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_UNSAFE_PATH,
            "Package archive could not be read as a valid gzip tar archive.",
            check_id=PackageCheckId.S2,
        ) from None

    if len(raw_files) > MAX_PACKAGE_FILES:
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_UNSAFE_PATH,
            f"Package contains {len(raw_files)} files, exceeding the {MAX_PACKAGE_FILES}-file cap.",
            check_id=PackageCheckId.S2,
        )
    for member_path in raw_files:
        if "\\" in member_path or _CONTROL_CHAR_RE.search(member_path):
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_UNSAFE_PATH,
                "Package contains an unsafe member path.",
                check_id=PackageCheckId.S2,
            )

    # S5: Strip uploaded proofs and previews at any depth (not an error).
    stripped_files: list[str] = []
    clean_files: dict[str, bytes] = {}
    for member_path, data in raw_files.items():
        if _is_stripped_proof(member_path):
            stripped_files.append(member_path)
        else:
            clean_files[member_path] = data
    stripped_files.sort()

    # S3: Parse alk-env.toml and validate strictly against alk-env.schema.json + optional lock.
    manifest_bytes = clean_files.get(MANIFEST_FILENAME)
    if manifest_bytes is None:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"Package archive is missing required {MANIFEST_FILENAME}.",
            check_id=PackageCheckId.S3,
        )
    normalized_manifest, handle, entry_name, version = _validate_manifest_document(
        manifest_bytes
    )
    packaging_kind = EnvHubPackaging(normalized_manifest["kind"])
    runtime_kind = DEFAULT_RUNTIME_KIND_BY_PACKAGING[packaging_kind]
    package_digest = _verify_or_compute_package_digest(clean_files, normalized_manifest)

    # S1 (python_wheel unpacked cap check before deeper inspection).
    if packaging_kind is EnvHubPackaging.PYTHON_WHEEL:
        wheel_unpacked_limit = min(max_inflated_bytes, MAX_PYTHON_WHEEL_UNPACKED_BYTES)
        if sum(len(data) for data in clean_files.values()) > wheel_unpacked_limit:
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_TOO_LARGE,
                f"Unpacked python_wheel package exceeds the {wheel_unpacked_limit}-byte limit.",
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                check_id=PackageCheckId.S1,
            )

    # S4: Licence check via closed table (strictest of package and data licences).
    license_cfg = normalized_manifest["license"]
    license_decision = evaluate_licenses(
        license_cfg["package"],
        license_cfg.get("data") or (),
    )
    license_error = license_decision.error_for_visibility(visibility)
    if license_error is not None:
        raise PackageValidationError(
            _LICENSE_ERROR_TO_PACKAGE_ERROR[license_error],
            f"Declared licence is not allowed for {visibility.value} submissions ({license_error.value}).",
            check_id=PackageCheckId.S4,
        )

    # S6: Every withheld glob matches >= 1 file and none matches inside environment/.
    _check_withheld_globs(normalized_manifest["withheld"], clean_files)

    # S7: Public only — no agent code or native observation phases.
    release_docs = _iter_embedded_release_json(clean_files)
    if visibility is EnvHubVisibility.PUBLIC:
        _check_no_agent_code(packaging_kind, release_docs)
        _check_no_native_observation_phases(clean_files, release_docs)

    # S8: python_wheel — pure-Python wheels, requirements.lock hashes, 64 MiB cap, wheel licences.
    wheel_members: list[tuple[str, bytes]] = []
    warnings: list[str] = []
    if packaging_kind is EnvHubPackaging.PYTHON_WHEEL:
        wheel_unpacked_limit = min(max_inflated_bytes, MAX_PYTHON_WHEEL_UNPACKED_BYTES)
        wheel_members, warnings = _validate_python_wheels(
            clean_files,
            visibility=visibility,
            unpacked_limit=wheel_unpacked_limit,
        )

    # S9: Secret scan across filenames and file/wheel contents (error names path only).
    _check_secrets(clean_files, wheel_members)

    # Repack clean archive deterministically so stripped proofs cannot persist.
    clean_archive_bytes = archives.pack_archive(clean_files)
    clean_archive_sha256 = _sha256_prefixed(clean_archive_bytes)

    # S10: Check blocklist on package_digest, raw/clean archive_sha256, and embedded/base digests.
    embedded_digests = _extract_embedded_digests(normalized_manifest, release_docs)
    if check_blocklist:
        candidate_digests = (
            package_digest,
            raw_archive_sha256,
            clean_archive_sha256,
            *embedded_digests,
        )
        if _is_any_digest_blocked(candidate_digests):
            raise PackageValidationError(
                PackageErrorCode.PACKAGE_BLOCKED,
                "This package or a referenced digest is blocked from submission.",
                check_id=PackageCheckId.S10,
            )

    checks = (
        StaticCheckResult(
            PackageCheckId.S1,
            PackageCheckStatus.PASSED,
            f"Archive within size limits ({len(archive_bytes)} bytes compressed).",
        ),
        StaticCheckResult(
            PackageCheckId.S2,
            PackageCheckStatus.PASSED,
            f"Archive paths verified ({len(raw_files)} regular files).",
        ),
        StaticCheckResult(
            PackageCheckId.S3,
            PackageCheckStatus.PASSED,
            f"Manifest {MANIFEST_FILENAME} validated against schema.",
        ),
        StaticCheckResult(
            PackageCheckId.S4,
            PackageCheckStatus.PASSED,
            f"Licence {license_cfg['package']} permitted ({license_decision.hosting.value}).",
        ),
        StaticCheckResult(
            PackageCheckId.S5,
            PackageCheckStatus.PASSED,
            f"Stripped {len(stripped_files)} uploaded proof/preview file(s).",
        ),
        StaticCheckResult(
            PackageCheckId.S6,
            PackageCheckStatus.PASSED,
            f"Verified {len(normalized_manifest['withheld'])} withheld glob(s).",
        ),
        StaticCheckResult(
            PackageCheckId.S7,
            (
                PackageCheckStatus.PASSED
                if visibility is EnvHubVisibility.PUBLIC
                else PackageCheckStatus.SKIPPED
            ),
            (
                "Verified package contains no agent code or native observation phases."
                if visibility is EnvHubVisibility.PUBLIC
                else "Skipped for private submission."
            ),
        ),
        StaticCheckResult(
            PackageCheckId.S8,
            (
                PackageCheckStatus.PASSED
                if packaging_kind is EnvHubPackaging.PYTHON_WHEEL
                else PackageCheckStatus.SKIPPED
            ),
            (
                "Verified pure-Python wheels and requirements.lock hashes."
                if packaging_kind is EnvHubPackaging.PYTHON_WHEEL
                else f"Not applicable for packaging kind {packaging_kind.value}."
            ),
        ),
        StaticCheckResult(
            PackageCheckId.S9,
            PackageCheckStatus.PASSED,
            "No secret files or secret content detected.",
        ),
        StaticCheckResult(
            PackageCheckId.S10,
            PackageCheckStatus.PASSED,
            "No blocked package, archive, or release digests.",
        ),
    )

    return ValidatedPackage(
        handle=handle,
        name=entry_name,
        version=version,
        visibility=visibility,
        packaging_kind=packaging_kind,
        runtime_kind=runtime_kind,
        manifest=normalized_manifest,
        package_digest=package_digest,
        raw_archive_sha256=raw_archive_sha256,
        archive_sha256=clean_archive_sha256,
        clean_archive_bytes=clean_archive_bytes,
        license_decision=license_decision,
        stripped_files=tuple(stripped_files),
        warnings=tuple(warnings),
        checks=checks,
        embedded_digests=embedded_digests,
    )


def package_object_key(organization_id: uuid.UUID, package_digest: str) -> str:
    """Return the private `harness-releases/` object key for an admitted package upload."""
    digest_hex = package_digest.removeprefix("sha256:")
    return f"harness-releases/{organization_id}/env-hub-packages/{digest_hex}.tar.gz"


def _check_submission_hints(
    validated: ValidatedPackage,
    *,
    expected_ref: str | None,
    expected_package_digest: str | None,
    expected_archive_sha256: str | None,
) -> None:
    if expected_ref:
        raw = expected_ref.strip()
        if raw.startswith("@"):
            raw = raw[1:]
        ref_match = omega_refs.REF.match(raw)
        if ref_match is None:
            raise PackageValidationError(
                PackageErrorCode.REF_MISMATCH,
                f"Invalid submission ref {expected_ref!r}.",
            )
        ref_handle, ref_name, ref_version = (
            ref_match.group(1),
            ref_match.group(2),
            ref_match.group(3),
        )
        if ref_handle != validated.handle or ref_name != validated.name:
            raise PackageValidationError(
                PackageErrorCode.REF_MISMATCH,
                f"Submission ref {expected_ref!r} does not match manifest '@{validated.handle}/{validated.name}'.",
            )
        if ref_version is not None and ref_version != validated.version:
            raise PackageValidationError(
                PackageErrorCode.REF_MISMATCH,
                f"Submission ref version {ref_version!r} does not match manifest version {validated.version!r}.",
            )

    if (
        expected_package_digest
        and expected_package_digest.strip() != validated.package_digest
    ):
        raise PackageValidationError(
            PackageErrorCode.DIGEST_MISMATCH,
            "Submitted package_digest does not match computed package digest.",
        )

    if (
        expected_archive_sha256
        and expected_archive_sha256.strip() != validated.raw_archive_sha256
    ):
        raise PackageValidationError(
            PackageErrorCode.DIGEST_MISMATCH,
            "Submitted archive_sha256 does not match uploaded archive bytes.",
        )


def _authorize_publisher(
    *,
    handle: str,
    user: Any,
    organization: Organization | None,
    workspace: Workspace | None,
    bound_org_id: uuid.UUID | None,
    hub_token_publisher_id: uuid.UUID | None = None,
) -> tuple[Publisher, Organization]:
    publisher = (
        Publisher.objects.select_related("owner_org").filter(handle=handle).first()
    )
    if publisher is None:
        raise PackageValidationError(
            PackageErrorCode.PUBLISHER_NOT_FOUND,
            f"Publisher '@{handle}' does not exist.",
            status_code=status.HTTP_404_NOT_FOUND,
        )
    if publisher.kind == Publisher.Kind.USER:
        raise PackageValidationError(
            PackageErrorCode.USER_PUBLISHER_NOT_ALLOWED,
            "Environment Hub submissions require an organization publisher; personal (kind='user') publishers are not supported.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if publisher.deleted or publisher.is_suspended or publisher.is_erased:
        raise PackageValidationError(
            PackageErrorCode.PUBLISHER_INACTIVE,
            f"Publisher '@{handle}' is suspended or inactive.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    if hub_token_publisher_id is not None:
        if publisher.pk != hub_token_publisher_id:
            raise PackageValidationError(
                PackageErrorCode.PUBLISHER_FORBIDDEN,
                f"This Hub token is not authorized to publish under '@{handle}'.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        resolved_organization = publisher.owner_org
        if resolved_organization is None:
            raise PackageValidationError(
                PackageErrorCode.PUBLISHER_INACTIVE,
                f"Publisher '@{handle}' has no active owning organization.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
    else:
        if organization is None or publisher.owner_org_id != organization.id:
            raise PackageValidationError(
                PackageErrorCode.PUBLISHER_FORBIDDEN,
                f"You are not authorized to publish under '@{handle}'.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        if workspace is not None and workspace.organization_id != organization.id:
            raise PackageValidationError(
                PackageErrorCode.PUBLISHER_FORBIDDEN,
                "Workspace does not belong to the active organization.",
                status_code=status.HTTP_403_FORBIDDEN,
            )
        resolved_organization = organization

    if not can_act_for_publisher(user, publisher, bound_org_id=bound_org_id):
        raise PackageValidationError(
            PackageErrorCode.PUBLISHER_FORBIDDEN,
            f"You are not authorized to act for publisher '@{handle}'.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    return publisher, resolved_organization


def _check_public_abuse_limits(publisher: Publisher) -> None:
    # Platform-owned @upstream mirror publisher holds hundreds of upstream RL
    # environments and is not claimable by external users; exempt it from
    # human/community public spam limits.
    if getattr(publisher, "handle", None) == UPSTREAM_PUBLISHER_HANDLE:
        return

    day_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    daily_count = EnvHubVersion.all_objects.filter(
        entry__publisher=publisher,
        entry__visibility=EnvHubVisibility.PUBLIC.value,
        created_at__gte=day_start,
    ).count()
    if daily_count >= PUBLIC_SUBMISSIONS_PER_DAY_LIMIT:
        raise PackageValidationError(
            PackageErrorCode.DAILY_SUBMISSION_LIMIT,
            f"Publisher '@{publisher.handle}' has reached the daily limit of "
            f"{PUBLIC_SUBMISSIONS_PER_DAY_LIMIT} public submissions.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )

    open_query = Q(
        certification_status__in=(
            EnvHubCertification.PENDING.value,
            EnvHubCertification.CERTIFYING.value,
        )
    ) | Q(
        certification_status=EnvHubCertification.CERTIFIED.value,
        review_status=EnvHubReviewStatus.PENDING.value,
        published_at__isnull=True,
    )
    open_count = (
        EnvHubVersion.no_workspace_objects.filter(
            entry__publisher=publisher,
            entry__visibility=EnvHubVisibility.PUBLIC.value,
            deleted=False,
            entry__deleted=False,
        )
        .filter(open_query)
        .count()
    )
    if open_count >= PUBLIC_OPEN_SUBMISSIONS_LIMIT:
        raise PackageValidationError(
            PackageErrorCode.TOO_MANY_OPEN_SUBMISSIONS,
            f"Publisher '@{publisher.handle}' already has {PUBLIC_OPEN_SUBMISSIONS_LIMIT} "
            "open public submissions; wait for one to finish before pushing another.",
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        )


def _resolve_base_version(
    manifest: Mapping[str, Any],
    *,
    organization: Organization,
    workspace: Workspace | None,
) -> EnvHubVersion | None:
    base_cfg = manifest.get("base")
    if not isinstance(base_cfg, Mapping):
        return None

    base_ref = str(base_cfg["ref"])
    base_digest = str(base_cfg["digest"])
    ref_match = omega_refs.REF.match(base_ref.removeprefix("@"))
    if ref_match is None or ref_match.group(3) is None:
        raise PackageValidationError(
            PackageErrorCode.MANIFEST_INVALID,
            f"Invalid base.ref {base_ref!r}.",
            check_id=PackageCheckId.S3,
        )
    base_handle, base_name, base_ver = (
        ref_match.group(1),
        ref_match.group(2),
        ref_match.group(3),
    )

    candidate = (
        EnvHubVersion.no_workspace_objects.select_related("entry", "entry__publisher")
        .filter(
            entry__publisher__handle=base_handle,
            entry__name=base_name,
            version=base_ver,
            deleted=False,
            entry__deleted=False,
        )
        .filter(
            Q(package_digest=base_digest)
            | Q(environment_digest=base_digest)
            | Q(suite_digest=base_digest)
        )
        .first()
    )
    if candidate is None:
        raise PackageValidationError(
            PackageErrorCode.BASE_VERSION_NOT_FOUND,
            "Base version not found.",
        )

    entry = candidate.entry
    visible_private = (
        entry.visibility == EnvHubVisibility.PRIVATE
        and entry.owner_org_id == organization.id
        and entry.status != EnvHubEntryStatus.REMOVED
        and (
            entry.owner_workspace_id is None
            or (workspace is not None and entry.owner_workspace_id == workspace.id)
        )
    )
    if not (is_public_version(candidate) or visible_private):
        raise PackageValidationError(
            PackageErrorCode.BASE_VERSION_NOT_FOUND,
            "Base version not found.",
        )

    if entry.status in (EnvHubEntryStatus.QUARANTINED, EnvHubEntryStatus.REMOVED):
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_BLOCKED,
            "Base version is quarantined or removed.",
            check_id=PackageCheckId.S10,
        )
    base_digests = [
        digest
        for digest in (
            base_digest,
            candidate.package_digest,
            candidate.archive_sha256,
            candidate.environment_digest,
            candidate.suite_digest,
        )
        if digest
    ]
    if _is_any_digest_blocked(base_digests):
        raise PackageValidationError(
            PackageErrorCode.PACKAGE_BLOCKED,
            "Base version is blocked.",
            check_id=PackageCheckId.S10,
        )
    return candidate


def _stored_data_licenses(manifest: Mapping[str, Any]) -> list[dict[str, str]]:
    license_cfg = manifest["license"]
    records: list[dict[str, str]] = []
    if license_cfg.get("holder") or license_cfg.get("source_url"):
        records.append(
            {
                "scope": CatalogLicenseScope.PACKAGE.value,
                "spdx": license_cfg["package"],
                "holder": str(license_cfg.get("holder") or ""),
                "source_url": str(license_cfg.get("source_url") or ""),
                "attribution": str(license_cfg.get("notice") or ""),
            }
        )
    for item in license_cfg.get("data") or []:
        records.append(
            {
                "scope": CatalogLicenseScope.DATA.value,
                "spdx": item["spdx"],
                "holder": item["holder"],
                "source_url": item["source_url"],
                "attribution": item["attribution"],
            }
        )
    return records


def _acquire_or_create_entry(
    *,
    publisher: Publisher,
    validated: ValidatedPackage,
    organization: Organization,
    workspace: Workspace | None,
) -> EnvHubEntry:
    entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .filter(publisher=publisher, name=validated.name)
        .first()
    )
    if entry is None:
        try:
            with transaction.atomic():
                entry = EnvHubEntry.objects.create(
                    publisher=publisher,
                    name=validated.name,
                    visibility=validated.visibility.value,
                    owner_org=(
                        organization
                        if validated.visibility is EnvHubVisibility.PRIVATE
                        else None
                    ),
                    owner_workspace=(
                        workspace
                        if validated.visibility is EnvHubVisibility.PRIVATE
                        else None
                    ),
                    title=validated.manifest["title"],
                    summary=validated.manifest["summary"],
                    status=EnvHubEntryStatus.LISTED,
                )
        except IntegrityError:
            entry = EnvHubEntry.all_objects.select_for_update(of=("self",)).get(
                publisher=publisher, name=validated.name
            )

    if entry.deleted or entry.status == EnvHubEntryStatus.REMOVED:
        raise PackageValidationError(
            PackageErrorCode.ENTRY_REMOVED,
            f"Entry '@{publisher.handle}/{entry.name}' has been removed.",
            status_code=status.HTTP_410_GONE,
        )
    if entry.visibility != validated.visibility.value:
        conflict_message = (
            f"Entry '@{publisher.handle}/{entry.name}' already exists privately; "
            "a public push needs a different name."
            if validated.visibility is EnvHubVisibility.PUBLIC
            else (
                f"Entry '@{publisher.handle}/{entry.name}' already exists with "
                f"{entry.visibility} visibility; choose a different name."
            )
        )
        raise PackageValidationError(
            PackageErrorCode.ENTRY_VISIBILITY_CONFLICT,
            conflict_message,
            status_code=status.HTTP_409_CONFLICT,
        )
    if (
        validated.visibility is EnvHubVisibility.PRIVATE
        and entry.owner_org_id != organization.id
    ):
        raise PackageValidationError(
            PackageErrorCode.PUBLISHER_FORBIDDEN,
            f"You are not authorized to publish under '@{publisher.handle}'.",
            status_code=status.HTTP_403_FORBIDDEN,
        )
    return entry


def submit_package(
    *,
    archive_bytes: bytes,
    user: Any,
    organization: Organization | None,
    workspace: Workspace | None,
    bound_org_id: uuid.UUID | None = None,
    hub_token_publisher_id: uuid.UUID | None = None,
    visibility: EnvHubVisibility = EnvHubVisibility.PRIVATE,
    expected_ref: str | None = None,
    expected_package_digest: str | None = None,
    expected_archive_sha256: str | None = None,
) -> tuple[EnvHubVersion, ValidatedPackage]:
    """Validate S1-S10, authorize publisher, persist pending EnvHubVersion, and store clean archive."""
    validated = validate_package(archive_bytes, visibility=visibility)
    _check_submission_hints(
        validated,
        expected_ref=expected_ref,
        expected_package_digest=expected_package_digest,
        expected_archive_sha256=expected_archive_sha256,
    )
    publisher, resolved_organization = _authorize_publisher(
        handle=validated.handle,
        user=user,
        organization=organization,
        workspace=workspace,
        bound_org_id=bound_org_id,
        hub_token_publisher_id=hub_token_publisher_id,
    )
    effective_workspace = (
        None
        if (visibility is EnvHubVisibility.PUBLIC or hub_token_publisher_id is not None)
        else workspace
    )
    parent_version = _resolve_base_version(
        validated.manifest,
        organization=resolved_organization,
        workspace=effective_workspace,
    )

    object_key = package_object_key(resolved_organization.id, validated.package_digest)
    splits = validated.manifest["splits"]
    task_count = sum(int(count) for count in splits.values())
    certification_report = {
        "static_checks": [check.to_dict() for check in validated.checks],
        "stripped_files": list(validated.stripped_files),
        "warnings": list(validated.warnings),
    }
    requires_human_review = (
        visibility is EnvHubVisibility.PUBLIC
        and publisher.tier not in (Publisher.Tier.OFFICIAL, Publisher.Tier.VERIFIED)
    )
    initial_review_status = (
        EnvHubReviewStatus.PENDING.value
        if requires_human_review
        else EnvHubReviewStatus.NONE.value
    )

    with transaction.atomic():
        if visibility is EnvHubVisibility.PUBLIC:
            Publisher.objects.select_for_update(of=("self",)).filter(
                pk=publisher.pk
            ).first()
            _check_public_abuse_limits(publisher)

        entry = _acquire_or_create_entry(
            publisher=publisher,
            validated=validated,
            organization=resolved_organization,
            workspace=effective_workspace,
        )
        existing_version = EnvHubVersion.all_objects.filter(
            entry=entry, version=validated.version
        ).first()
        if existing_version is not None:
            if (
                getattr(publisher, "handle", None) == UPSTREAM_PUBLISHER_HANDLE
                and existing_version.certification_status
                in (
                    EnvHubCertification.REJECTED.value,
                    EnvHubCertification.NONE.value,
                )
                and existing_version.published_at is None
            ):
                # Archive the rejected/failed @upstream attempt under a strict
                # semver 0.0.N slot so retrying Import on the same upstream pin
                # succeeds cleanly without violating envhub_version_strict_semver
                # or losing audit history / breaking FKs.
                existing_versions = set(
                    EnvHubVersion.all_objects.filter(entry=entry).values_list(
                        "version", flat=True
                    )
                )
                archive_patch = 1
                while f"0.0.{archive_patch}" in existing_versions:
                    archive_patch += 1
                archived_ver = f"0.0.{archive_patch}"
                existing_version.version = archived_ver
                existing_version.semver_key = omega_refs.semver_key(archived_ver)
                existing_version.deleted = True
                existing_version.save(
                    update_fields=["version", "semver_key", "deleted", "updated_at"]
                )
            else:
                raise PackageValidationError(
                    PackageErrorCode.VERSION_EXISTS,
                    f"Version {validated.version} already exists for '@{publisher.handle}/{entry.name}'.",
                    status_code=status.HTTP_409_CONFLICT,
                )

        try:
            with transaction.atomic():
                version = EnvHubVersion.objects.create(
                    entry=entry,
                    version=validated.version,
                    semver_key=omega_refs.semver_key(validated.version),
                    package_digest=validated.package_digest,
                    archive_sha256=validated.archive_sha256,
                    packaging_kind=validated.packaging_kind.value,
                    runtime_kind=validated.runtime_kind,
                    parent_version=parent_version,
                    license_spdx=validated.manifest["license"]["package"],
                    license_notice=str(
                        validated.manifest["license"].get("notice") or ""
                    ),
                    data_licenses=_stored_data_licenses(validated.manifest),
                    commercial_safe=validated.license_decision.commercial_safe,
                    byo_only=False,
                    domain=validated.manifest["domain"],
                    modalities=list(validated.manifest["modalities"]),
                    task_count=task_count,
                    split_counts=dict(splits),
                    certification_status=EnvHubCertification.PENDING.value,
                    certification_report=certification_report,
                    review_status=initial_review_status,
                    answer_exposure=EnvHubAnswerExposure(
                        validated.manifest["answer_exposure"]
                    ).value,
                    withheld_globs=list(validated.manifest["withheld"]),
                    preview={},
                    object_key=object_key,
                    submitted_by=user if getattr(user, "pk", None) else None,
                    certified_at=None,
                    published_at=None,
                )
        except IntegrityError:
            raise PackageValidationError(
                PackageErrorCode.VERSION_EXISTS,
                f"Version {validated.version} already exists for '@{publisher.handle}/{entry.name}'.",
                status_code=status.HTTP_409_CONFLICT,
            ) from None

        harness_releases.upload_release_archive(
            object_key,
            validated.clean_archive_bytes,
        )
        from simulate.services.env_hub.certification import (
            dispatch_certification_on_commit,
        )

        dispatch_certification_on_commit(version.id)

    version.entry = entry
    entry.publisher = publisher
    return version, validated


__all__ = [
    "DEFAULT_RUNTIME_KIND_BY_PACKAGING",
    "DEPENDENCY_WHEELS_PREFIX",
    "LOCK_FILENAME",
    "LOCK_SCHEMA_VERSION",
    "MANIFEST_FILENAME",
    "MANIFEST_SCHEMA_PATH",
    "MAX_PACKAGE_FILES",
    "MAX_PYTHON_WHEEL_UNPACKED_BYTES",
    "PUBLIC_OPEN_SUBMISSIONS_LIMIT",
    "PUBLIC_SUBMISSIONS_PER_DAY_LIMIT",
    "REQUIREMENTS_LOCK_FILENAME",
    "STRIPPED_PROOF_FILENAMES",
    "ObservationMode",
    "PackageCheckId",
    "PackageCheckStatus",
    "PackageErrorCode",
    "PackageValidationError",
    "PinnedRequirement",
    "StaticCheckResult",
    "ValidatedPackage",
    "normalize_manifest",
    "package_object_key",
    "submit_package",
    "validate_package",
]
