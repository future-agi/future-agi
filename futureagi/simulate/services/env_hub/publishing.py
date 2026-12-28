"""Official Environment Hub manifest loader, publish_version(), and official seed."""

from __future__ import annotations

import hashlib
import io
import json
import re
import tarfile
import tempfile
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from enum import StrEnum
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, TypeVar
from urllib.parse import urlsplit

import structlog
from django.db import IntegrityError, transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from omega_hub import conf as omega_hub_conf
from omega_hub.errors import HubError
from omega_hub.models import AuditEvent, Publisher
from omega_hub.services import audit, blocklist
from omega_hub.services.refs import is_semver, semver_key
from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessReleaseLock,
    HarnessSuiteRelease,
)
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubReviewStatus,
    EnvHubVersion,
    EnvHubVisibility,
    UnknownLicenseSpdx,
)
from simulate.selectors.env_hub import EnvHubAuditAction, EnvHubAuditTarget
from simulate.serializers.env_hub import (
    CatalogDataSource,
    CatalogLicenseScope,
    EnvHubReviewDecision,
    derive_suite_data_source,
)
from simulate.services import harness_releases, harness_storage
from simulate.services.env_hub.licenses import (
    LicenseErrorCode,
    LicenseHosting,
    evaluate_licenses,
)
from simulate.services.harness_releases import register_release
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

OFFICIAL_MANIFEST_SCHEMA = "futureagi.env-hub-official.v1"
OFFICIAL_MANIFEST_PATH = Path(__file__).resolve().with_name("env_hub_official.json")
DEFAULT_READY_ENVIRONMENTS_PATH = (
    Path(__file__).resolve().parent.parent.parent / "ready_environments.json"
)
OFFICIAL_PUBLISHER_HANDLE = "futureagi"
OFFICIAL_PUBLISHER_DISPLAY_NAME = "Future AGI"
OFFICIAL_PUBLISHER_WEBSITE = "https://futureagi.com"
OFFICIAL_OWNER_ORG_NAME = "Future AGI (Official Env Hub)"
OFFICIAL_NAME_OVERRIDES: Mapping[str, str] = MappingProxyType(
    {
        "hr": "hr-operations",
    }
)

_HUB_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,39}\Z")
_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}\Z")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}\Z")
_ReleaseT = TypeVar("_ReleaseT", HarnessEnvironmentRelease, HarnessSuiteRelease)
_FORBIDDEN_MANIFEST_FIELDS = frozenset({"data_source", "task_count", "split_counts"})
_SPLIT_KEYS = ("train", "test")
_UNKNOWN_SPDX_VALUES = frozenset(UnknownLicenseSpdx.values)
_ANSWER_EXPOSURE_VALUES = frozenset(EnvHubAnswerExposure.values)

# Only seed_official() enters this context to authorize linking system releases (organization=None).
_IN_OFFICIAL_SEED: ContextVar[bool] = ContextVar(
    "env_hub_in_official_seed", default=False
)


PULL_URL_TTL_SECONDS = 600
_MAX_YANK_REASON_CHARS = 280
_MAX_MODERATION_NOTE_CHARS = 2000
_MAX_HUB_NAME_CHARS = 40


class OfficialSourceKind(StrEnum):
    READY_ENVIRONMENT = "ready_environment"
    PUBLIC_BENCHMARK = "public_benchmark"


class SuiteDataSource(StrEnum):
    UPSTREAM_PINNED = "upstream_pinned"
    REFERENCE_TASKS = "reference_tasks"


class PublishErrorCode(StrEnum):
    INVALID_MANIFEST = "invalid_manifest"
    INVALID_HUB_NAME = "invalid_hub_name"
    ENTRY_REMOVED = "entry_removed"
    ENTRY_QUARANTINED = "entry_quarantined"
    PUBLISHER_INACTIVE = "publisher_inactive"
    VERSION_YANKED = "version_yanked"
    LICENSE_NOT_ALLOWED = "license_not_allowed"
    SYSTEM_RELEASE_FORBIDDEN = "system_release_forbidden"
    RELEASE_ORG_MISMATCH = "release_org_mismatch"
    EVALUATION_ONLY = "evaluation_only"
    PACKAGE_BLOCKED = "package_blocked"
    RELEASE_UNAVAILABLE = "release_unavailable"
    PUBLISHER_REQUIRED = "publisher_required"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    VERSION_NOT_FOUND = "version_not_found"
    VERSION_NOT_PUBLISHED = "version_not_published"
    VERSION_EXISTS = "version_exists"
    ENTRY_ALREADY_UNLISTED = "entry_already_unlisted"
    ENTRY_ALREADY_LISTED = "entry_already_listed"
    ENTRY_VISIBILITY_CONFLICT = "entry_visibility_conflict"
    REVIEW_REQUIRED = "review_required"
    REVIEW_NOT_ELIGIBLE = "review_not_eligible"
    REVIEW_NOTE_REQUIRED = "review_note_required"
    MODERATION_CATEGORY_INVALID = "moderation_category_invalid"
    MODERATION_NOTE_REQUIRED = "moderation_note_required"


class UnpublishedReason(StrEnum):
    MISSING_PACKAGE_LICENSE = "missing_package_license"
    MISSING_DATA_LICENSES = "missing_data_licenses"
    INVALID_DATA_LICENSE = "invalid_data_license"
    MISSING_ANSWER_EXPOSURE = "missing_answer_exposure"
    MISSING_CONFIRMATION = "missing_confirmation"
    INVALID_CONFIRMATION_DATE = "invalid_confirmation_date"
    LICENSE_NOT_ALLOWED = "license_not_allowed"
    MISSING_LICENSE_NOTICE = "missing_license_notice"
    MISSING_SEALED_SUITE = "missing_sealed_suite"


class ImmutableVersionReason(StrEnum):
    VERSION_CONTENT_CHANGED = "version_content_changed"


_SUITE_DATA_SOURCE_BY_CATALOG: Mapping[CatalogDataSource, SuiteDataSource] = (
    MappingProxyType(
        {
            CatalogDataSource.FULL: SuiteDataSource.UPSTREAM_PINNED,
            CatalogDataSource.REFERENCE_TASKS: SuiteDataSource.REFERENCE_TASKS,
        }
    )
)


class EnvHubPublishError(Exception):
    """Raised when publishing, seeding, or validating an Environment Hub release fails."""

    def __init__(
        self,
        code: PublishErrorCode,
        message: str,
        *,
        license_error: LicenseErrorCode | None = None,
        status_code: int = 400,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.license_error = license_error
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class PullResult:
    version: EnvHubVersion
    environment_url: str
    suite_url: str
    expires_in: int
    expires_at: datetime
    environment_digest: str
    suite_digest: str
    package_digest: str
    archive_sha256: str
    yanked: bool
    yanked_reason: str
    warning: str | None


@dataclass(frozen=True, slots=True)
class SuiteFacts:
    data_source: SuiteDataSource | None
    task_count: int | None
    split_counts: Mapping[str, int]
    environment_digest: str
    suite_digest: str
    certification_status: EnvHubCertification
    certified_at: datetime | None


@dataclass(frozen=True, slots=True)
class OfficialLicenseRecord:
    spdx: str
    holder: str
    source_url: str
    attribution: str


@dataclass(frozen=True, slots=True)
class OfficialRow:
    source_kind: OfficialSourceKind
    source_name: str
    name: str
    version: str
    title: str
    summary: str
    packaging_kind: EnvHubPackaging
    runtime_kind: str
    domain: str
    modalities: tuple[str, ...]
    package_license: OfficialLicenseRecord | None
    data_licenses: tuple[OfficialLicenseRecord, ...]
    data_licenses_present: bool
    license_notice: str
    answer_exposure: EnvHubAnswerExposure | None
    confirmed_by: str | None
    confirmed_on: date | None
    confirmed_on_invalid: bool
    catalogue_metadata: Mapping[str, str]


@dataclass
class SeedOfficialResult:
    published: list[str] = field(default_factory=list)
    unpublished: dict[str, str] = field(default_factory=dict)
    skipped_removed: list[str] = field(default_factory=list)
    skipped_quarantined: list[str] = field(default_factory=list)
    skipped_immutable: dict[str, str] = field(default_factory=dict)
    data_sources: dict[str, SuiteDataSource | None] = field(default_factory=dict)
    task_counts: dict[str, int | None] = field(default_factory=dict)


@contextmanager
def _official_seed_context() -> Iterator[None]:
    token = _IN_OFFICIAL_SEED.set(True)
    try:
        yield
    finally:
        _IN_OFFICIAL_SEED.reset(token)


def official_hub_name(source_name: str) -> str:
    """Map an existing release or benchmark identifier to its canonical Hub entry name."""
    if not isinstance(source_name, str) or not source_name.strip():
        raise EnvHubPublishError(
            PublishErrorCode.INVALID_HUB_NAME,
            f"Source name must be a non-empty string, got {source_name!r}.",
        )
    mapped = OFFICIAL_NAME_OVERRIDES.get(source_name, source_name.replace("_", "-"))
    if not _HUB_NAME_RE.fullmatch(mapped):
        raise EnvHubPublishError(
            PublishErrorCode.INVALID_HUB_NAME,
            f"Invalid Environment Hub name {mapped!r} derived from {source_name!r}.",
        )
    return mapped


def _is_safe_https_url(value: object) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned or len(cleaned) > 1024:
        return False
    if "\\" in cleaned or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return False
    parsed = urlsplit(cleaned)
    return (
        parsed.scheme.lower() == "https"
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def _parse_license_record(raw: object) -> OfficialLicenseRecord | None:
    if not isinstance(raw, Mapping):
        return None
    spdx = raw.get("spdx")
    holder = raw.get("holder")
    source_url = raw.get("source_url")
    attribution = raw.get("attribution")
    return OfficialLicenseRecord(
        spdx=spdx.strip() if isinstance(spdx, str) else "",
        holder=holder.strip() if isinstance(holder, str) else "",
        source_url=source_url.strip() if isinstance(source_url, str) else "",
        attribution=attribution.strip() if isinstance(attribution, str) else "",
    )


def _license_record_complete(record: OfficialLicenseRecord | None) -> bool:
    if record is None:
        return False
    return (
        record.spdx not in _UNKNOWN_SPDX_VALUES
        and bool(record.holder)
        and _is_safe_https_url(record.source_url)
        and bool(record.attribution)
    )


def _parse_confirmation_date(raw: object) -> tuple[date | None, bool]:
    if raw is None:
        return None, False
    if not isinstance(raw, str) or not raw.strip():
        return None, False
    cleaned = raw.strip()
    if not _ISO_DATE_RE.fullmatch(cleaned):
        return None, True
    try:
        return date.fromisoformat(cleaned), False
    except ValueError:
        return None, True


def load_official_manifest(
    path: Path | None = None,
) -> tuple[OfficialRow, ...]:
    """Load and structurally validate `env_hub_official.json`."""
    path = path if path is not None else OFFICIAL_MANIFEST_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EnvHubPublishError(
            PublishErrorCode.INVALID_MANIFEST,
            f"{path.name} is not readable JSON: {exc}",
        ) from exc

    if (
        not isinstance(document, Mapping)
        or document.get("schema_version") != OFFICIAL_MANIFEST_SCHEMA
    ):
        raise EnvHubPublishError(
            PublishErrorCode.INVALID_MANIFEST,
            f"{path.name} must have schema_version {OFFICIAL_MANIFEST_SCHEMA!r}.",
        )

    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list) or not raw_entries:
        raise EnvHubPublishError(
            PublishErrorCode.INVALID_MANIFEST,
            f"{path.name} must contain a non-empty 'entries' list.",
        )

    rows: list[OfficialRow] = []
    seen_names: set[str] = set()
    seen_sources: set[tuple[OfficialSourceKind, str]] = set()

    for index, raw_entry in enumerate(raw_entries):
        if not isinstance(raw_entry, Mapping):
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] must be an object.",
            )

        forbidden_present = sorted(_FORBIDDEN_MANIFEST_FIELDS & set(raw_entry.keys()))
        if forbidden_present:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] must not hand-type {', '.join(forbidden_present)}; "
                "suite facts are read from the sealed suite.",
            )

        raw_source_kind = raw_entry.get("source_kind")
        try:
            source_kind = OfficialSourceKind(str(raw_source_kind))
        except ValueError as exc:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] has invalid source_kind {raw_source_kind!r}.",
            ) from exc

        source_name = raw_entry.get("source_name")
        if not isinstance(source_name, str) or not source_name.strip():
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] requires a non-empty source_name.",
            )
        expected_name = official_hub_name(source_name)
        declared_name = raw_entry.get("name")
        if declared_name != expected_name:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] name {declared_name!r} must equal "
                f"mapped name {expected_name!r} for source_name {source_name!r}.",
            )

        if declared_name in seen_names:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: duplicate entry name {declared_name!r}.",
            )
        source_key = (source_kind, source_name)
        if source_key in seen_sources:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: duplicate source {source_kind.value}:{source_name}.",
            )
        seen_names.add(declared_name)
        seen_sources.add(source_key)

        version = raw_entry.get("version")
        if not is_semver(version):
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] version {version!r} is not strict SemVer.",
            )

        title = raw_entry.get("title")
        summary = raw_entry.get("summary")
        if not isinstance(title, str) or not title.strip() or len(title) > 120:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] requires title (1..120 chars).",
            )
        if not isinstance(summary, str) or len(summary) > 280:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] summary must be <= 280 chars.",
            )

        raw_packaging = raw_entry.get("packaging_kind")
        try:
            packaging_kind = EnvHubPackaging(str(raw_packaging))
        except ValueError as exc:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] has invalid packaging_kind {raw_packaging!r}.",
            ) from exc

        runtime_kind = raw_entry.get("runtime_kind")
        domain = raw_entry.get("domain")
        if (
            not isinstance(runtime_kind, str)
            or not runtime_kind.strip()
            or len(runtime_kind) > 48
        ):
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] requires runtime_kind (1..48 chars).",
            )
        if not isinstance(domain, str) or not domain.strip() or len(domain) > 32:
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] requires domain (1..32 chars).",
            )

        raw_modalities = raw_entry.get("modalities")
        if not isinstance(raw_modalities, list) or not all(
            isinstance(item, str) and item.strip() for item in raw_modalities
        ):
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_MANIFEST,
                f"{path.name}: entries[{index}] modalities must be a list of strings.",
            )

        package_license = _parse_license_record(raw_entry.get("package_license"))
        raw_data_licenses = raw_entry.get("data_licenses")
        if isinstance(raw_data_licenses, list):
            parsed_data_licenses: list[OfficialLicenseRecord] = []
            for item in raw_data_licenses:
                parsed_item = _parse_license_record(item)
                parsed_data_licenses.append(
                    parsed_item
                    if parsed_item is not None
                    else OfficialLicenseRecord(
                        spdx="", holder="", source_url="", attribution=""
                    )
                )
            data_licenses = tuple(parsed_data_licenses)
            data_licenses_present = len(data_licenses) > 0
        else:
            data_licenses = ()
            data_licenses_present = False

        raw_notice = raw_entry.get("license_notice")
        license_notice = raw_notice.strip() if isinstance(raw_notice, str) else ""

        raw_exposure = raw_entry.get("answer_exposure")
        answer_exposure = (
            EnvHubAnswerExposure(raw_exposure)
            if isinstance(raw_exposure, str) and raw_exposure in _ANSWER_EXPOSURE_VALUES
            else None
        )

        raw_confirmed_by = raw_entry.get("confirmed_by")
        confirmed_by = (
            raw_confirmed_by.strip()
            if isinstance(raw_confirmed_by, str) and raw_confirmed_by.strip()
            else None
        )
        confirmed_on, confirmed_on_invalid = _parse_confirmation_date(
            raw_entry.get("confirmed_on")
        )

        raw_catalogue = raw_entry.get("catalogue")
        catalogue_metadata: dict[str, str] = {}
        if isinstance(raw_catalogue, Mapping):
            for key, value in raw_catalogue.items():
                if isinstance(key, str) and isinstance(value, str) and value.strip():
                    catalogue_metadata[key] = value.strip()

        rows.append(
            OfficialRow(
                source_kind=source_kind,
                source_name=source_name,
                name=declared_name,
                version=str(version),
                title=title.strip(),
                summary=summary.strip(),
                packaging_kind=packaging_kind,
                runtime_kind=runtime_kind.strip(),
                domain=domain.strip(),
                modalities=tuple(item.strip() for item in raw_modalities),
                package_license=package_license,
                data_licenses=data_licenses,
                data_licenses_present=data_licenses_present,
                license_notice=license_notice,
                answer_exposure=answer_exposure,
                confirmed_by=confirmed_by,
                confirmed_on=confirmed_on,
                confirmed_on_invalid=confirmed_on_invalid,
                catalogue_metadata=MappingProxyType(catalogue_metadata),
            )
        )

    return tuple(rows)


def _split_counts_from_mapping(raw_splits: object) -> dict[str, int]:
    if not isinstance(raw_splits, Mapping) or not raw_splits:
        return {}
    if all(
        not isinstance(value, bool) and isinstance(value, int) and value >= 0
        for value in raw_splits.values()
    ):
        return {
            split_key: int(raw_splits[split_key])
            for split_key in _SPLIT_KEYS
            if split_key in raw_splits
        }
    if all(isinstance(value, str) for value in raw_splits.values()):
        train_count = sum(1 for value in raw_splits.values() if value == "train")
        test_count = sum(1 for value in raw_splits.values() if value == "test")
        if train_count > 0 or test_count > 0:
            return {"train": train_count, "test": test_count}
    return {}


def _split_counts_from_suite(
    suite_release: HarnessSuiteRelease,
    lock: HarnessReleaseLock | None,
    scenarios: Sequence[object] | None,
) -> dict[str, int]:
    if lock is not None and isinstance(lock.document, Mapping):
        raw_train = lock.document.get("train")
        raw_test = lock.document.get("test")
        if (
            not isinstance(raw_train, bool)
            and isinstance(raw_train, int)
            and raw_train >= 0
            and not isinstance(raw_test, bool)
            and isinstance(raw_test, int)
            and raw_test >= 0
        ):
            return {"train": raw_train, "test": raw_test}

    from_cached = _split_counts_from_mapping(suite_release.splits)
    if from_cached:
        return from_cached

    manifest = (
        suite_release.manifest if isinstance(suite_release.manifest, Mapping) else {}
    )
    raw_metadata = manifest.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, Mapping) else {}
    raw_catalogue = metadata.get("catalogue")
    catalogue = raw_catalogue if isinstance(raw_catalogue, Mapping) else {}
    for candidate in (
        manifest.get("split_counts"),
        metadata.get("split_counts"),
        catalogue.get("split_counts"),
        manifest.get("splits"),
    ):
        parsed = _split_counts_from_mapping(candidate)
        if parsed:
            return parsed

    if scenarios:
        scenario_splits = [
            item.get("split")
            for item in scenarios
            if isinstance(item, Mapping) and isinstance(item.get("split"), str)
        ]
        if scenario_splits:
            return {
                "train": sum(1 for split in scenario_splits if split == "train"),
                "test": sum(1 for split in scenario_splits if split == "test"),
            }

    return {}


def read_suite_facts(
    suite_release: HarnessSuiteRelease | None,
    environment_release: HarnessEnvironmentRelease | None = None,
) -> SuiteFacts:
    """Read `data_source`, `task_count`, `split_counts`, and lock status from a sealed suite."""
    resolved_env = environment_release
    if (
        resolved_env is None
        and suite_release is not None
        and suite_release.environment_id is not None
    ):
        candidate_env = suite_release.environment
        if candidate_env is not None and not candidate_env.deleted:
            resolved_env = candidate_env

    environment_digest = (
        resolved_env.digest
        if resolved_env is not None and not resolved_env.deleted
        else ""
    )

    if suite_release is None or suite_release.deleted:
        return SuiteFacts(
            data_source=None,
            task_count=None,
            split_counts={},
            environment_digest=environment_digest,
            suite_digest="",
            certification_status=EnvHubCertification.NONE,
            certified_at=None,
        )

    catalog_data_source = derive_suite_data_source(suite_release, resolved_env)
    data_source = (
        _SUITE_DATA_SOURCE_BY_CATALOG.get(catalog_data_source)
        if catalog_data_source is not None
        else None
    )

    lock = HarnessReleaseLock.no_workspace_objects.filter(suite=suite_release).first()
    suite_manifest = (
        suite_release.manifest if isinstance(suite_release.manifest, Mapping) else {}
    )
    raw_scenarios = suite_manifest.get("scenarios")
    scenarios = raw_scenarios if isinstance(raw_scenarios, list) else None
    split_counts = _split_counts_from_suite(suite_release, lock, scenarios)

    task_count: int | None
    if scenarios is not None:
        task_count = len(scenarios)
    elif isinstance(suite_release.splits, Mapping) and suite_release.splits:
        task_count = len(suite_release.splits)
    elif split_counts:
        task_count = sum(split_counts.values())
    else:
        task_count = None

    suite_digest = suite_release.digest or ""
    if lock is not None and environment_digest and suite_digest:
        certification_status = EnvHubCertification.CERTIFIED
        certified_at: datetime | None = lock.locked_at
    else:
        certification_status = EnvHubCertification.NONE
        certified_at = None

    return SuiteFacts(
        data_source=data_source,
        task_count=task_count,
        split_counts=MappingProxyType(split_counts),
        environment_digest=environment_digest,
        suite_digest=suite_digest,
        certification_status=certification_status,
        certified_at=certified_at,
    )


def _resolve_official_owner_org(owner_org: Organization | None) -> Organization:
    if owner_org is not None:
        return owner_org

    configured_org_id = omega_hub_conf.maintainer_org_id()
    if configured_org_id:
        configured = Organization.objects.filter(id=configured_org_id).first()
        if configured is not None:
            return configured

    existing_official = (
        Publisher.objects.select_related("owner_org")
        .filter(
            tier=Publisher.Tier.OFFICIAL,
            owner_org__isnull=False,
            suspended_at__isnull=True,
            erased_at__isnull=True,
        )
        .order_by("created_at", "id")
        .first()
    )
    if existing_official is not None and existing_official.owner_org is not None:
        return existing_official.owner_org

    org, _ = Organization.objects.get_or_create(
        name=OFFICIAL_OWNER_ORG_NAME,
        defaults={"display_name": OFFICIAL_PUBLISHER_DISPLAY_NAME},
    )
    return org


@transaction.atomic
def ensure_official_publisher(owner_org: Organization | None = None) -> Publisher:
    """Return the active `@futureagi` official publisher, creating it if absent."""
    existing = (
        Publisher.all_objects.select_for_update()
        .filter(handle=OFFICIAL_PUBLISHER_HANDLE)
        .first()
    )
    if existing is not None:
        if (
            existing.deleted
            or existing.is_erased
            or existing.is_suspended
            or existing.tier != Publisher.Tier.OFFICIAL
            or existing.kind != Publisher.Kind.ORGANIZATION
        ):
            raise EnvHubPublishError(
                PublishErrorCode.PUBLISHER_INACTIVE,
                f"Official publisher @{OFFICIAL_PUBLISHER_HANDLE} is not active and official.",
            )
        return existing

    resolved_org = _resolve_official_owner_org(owner_org)
    return Publisher.objects.create(
        handle=OFFICIAL_PUBLISHER_HANDLE,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=resolved_org,
        display_name=OFFICIAL_PUBLISHER_DISPLAY_NAME,
        tier=Publisher.Tier.OFFICIAL,
        website=OFFICIAL_PUBLISHER_WEBSITE,
        bio="Official Future AGI RL environments and benchmarks.",
    )


def require_non_system_organization(
    organization: Organization | None,
) -> Organization:
    """Refuse `organization=None` outside the official seed path."""
    if organization is None:
        raise EnvHubPublishError(
            PublishErrorCode.SYSTEM_RELEASE_FORBIDDEN,
            "Only the official seed may register or publish releases with organization=None.",
        )
    return organization


def register_hub_release(
    environment_dir: Path,
    suite_dir: Path,
    *,
    organization: Organization | None,
    workspace: Workspace | None = None,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    """Register a sealed release pair for a non-seed Hub publisher (never `organization=None`)."""
    owner_organization = require_non_system_organization(organization)
    return register_release(
        environment_dir,
        suite_dir,
        organization=owner_organization,
        workspace=workspace,
    )


def _check_release_ownership_for_publish(
    entry: EnvHubEntry,
    version: EnvHubVersion,
) -> None:
    publisher = entry.publisher
    seed_system_allowed = (
        _IN_OFFICIAL_SEED.get()
        and entry.visibility == EnvHubVisibility.PUBLIC
        and publisher.handle == OFFICIAL_PUBLISHER_HANDLE
        and publisher.tier == Publisher.Tier.OFFICIAL
    )

    linked_releases = (
        ("environment_release", version.environment_release),
        ("suite_release", version.suite_release),
        ("public_suite_release", version.public_suite_release),
    )
    for field_name, release in linked_releases:
        if release is None:
            continue
        if release.organization_id is None:
            if not seed_system_allowed:
                raise EnvHubPublishError(
                    PublishErrorCode.SYSTEM_RELEASE_FORBIDDEN,
                    f"Cannot publish {field_name} with organization=None outside seed_official().",
                )
            continue

        if (
            entry.visibility == EnvHubVisibility.PRIVATE
            and release.organization_id != entry.owner_org_id
        ):
            raise EnvHubPublishError(
                PublishErrorCode.RELEASE_ORG_MISMATCH,
                f"{field_name} does not belong to private entry owner organization.",
            )
        if (
            entry.visibility == EnvHubVisibility.PUBLIC
            and publisher.owner_org_id is not None
            and release.organization_id != publisher.owner_org_id
        ):
            raise EnvHubPublishError(
                PublishErrorCode.RELEASE_ORG_MISMATCH,
                f"{field_name} does not belong to publisher organization.",
            )


def _sync_entry_latest_version(entry: EnvHubEntry) -> EnvHubVersion | None:
    newest = (
        EnvHubVersion.no_workspace_objects.filter(
            entry=entry,
            published_at__isnull=False,
            yanked_at__isnull=True,
        )
        .order_by("-semver_key", "-published_at", "-id")
        .first()
    )
    newest_id = newest.id if newest is not None else None
    if entry.latest_version_id != newest_id:
        entry.latest_version = newest
        entry.save(update_fields=["latest_version", "updated_at"])
    return newest


@transaction.atomic
def publish_version(
    version: EnvHubVersion,
    *,
    published_at: datetime | None = None,
) -> EnvHubVersion:
    """The single path that sets `published_at` and `entry.latest_version` atomically."""
    entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .select_related("publisher")
        .get(pk=version.entry_id)
    )
    locked_version = (
        EnvHubVersion.all_objects.select_for_update(of=("self",))
        .select_related(
            "environment_release",
            "suite_release",
            "public_suite_release",
        )
        .get(pk=version.pk)
    )
    locked_version.entry = entry

    if entry.deleted or entry.status == EnvHubEntryStatus.REMOVED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_REMOVED,
            f"Entry {entry.name!r} is removed and cannot be published.",
        )
    if entry.status == EnvHubEntryStatus.QUARANTINED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_QUARANTINED,
            f"Entry {entry.name!r} is quarantined and cannot be published.",
        )

    publisher = entry.publisher
    if publisher.deleted or publisher.is_suspended or publisher.is_erased:
        raise EnvHubPublishError(
            PublishErrorCode.PUBLISHER_INACTIVE,
            f"Publisher @{publisher.handle} is inactive and cannot publish.",
        )

    if locked_version.deleted or locked_version.yanked_at is not None:
        raise EnvHubPublishError(
            PublishErrorCode.VERSION_YANKED,
            f"Version {locked_version.version} is yanked or deleted and cannot be published.",
        )

    _check_release_ownership_for_publish(entry, locked_version)

    visibility = EnvHubVisibility(entry.visibility)
    decision = evaluate_licenses(
        locked_version.license_spdx,
        locked_version.data_licenses or (),
    )
    is_public_byo_pointer = (
        visibility is EnvHubVisibility.PUBLIC
        and entry.publisher.handle == "upstream"
        and publisher.tier in (Publisher.Tier.VERIFIED, Publisher.Tier.OFFICIAL)
        and decision.hosting is LicenseHosting.BYO_ONLY
        and decision.byo_only
        and locked_version.byo_only
        and not locked_version.commercial_safe
        and locked_version.object_key == ""
        and locked_version.package_digest == ""
        and locked_version.answer_exposure == EnvHubAnswerExposure.PUBLIC_UPSTREAM.value
        and locked_version.environment_release_id is None
        and locked_version.suite_release_id is None
        and locked_version.public_suite_release_id is None
    )
    if not decision.allows_visibility(visibility) and not is_public_byo_pointer:
        raise EnvHubPublishError(
            PublishErrorCode.LICENSE_NOT_ALLOWED,
            f"Licence {locked_version.license_spdx!r} is not allowed for {visibility.value} publishing.",
            license_error=decision.error_for_visibility(visibility),
        )

    if (
        visibility is EnvHubVisibility.PUBLIC
        and publisher.tier not in (Publisher.Tier.OFFICIAL, Publisher.Tier.VERIFIED)
        and locked_version.review_status
        in (EnvHubReviewStatus.PENDING.value, EnvHubReviewStatus.REJECTED.value)
    ):
        raise EnvHubPublishError(
            PublishErrorCode.REVIEW_REQUIRED,
            f"Public community version {locked_version.version} must be approved in review before publishing.",
            status_code=409,
        )

    if locked_version.published_at is None:
        locked_version.published_at = (
            published_at if published_at is not None else timezone.now()
        )
        locked_version.save(update_fields=["published_at", "updated_at"])

    _sync_entry_latest_version(entry)
    version.published_at = locked_version.published_at
    return locked_version


@transaction.atomic
def unpublish_version(version: EnvHubVersion) -> EnvHubVersion:
    """Clear `published_at` and recompute `entry.latest_version` atomically."""
    entry = EnvHubEntry.all_objects.select_for_update(of=("self",)).get(
        pk=version.entry_id
    )
    locked_version = EnvHubVersion.all_objects.select_for_update(of=("self",)).get(
        pk=version.pk
    )
    locked_version.entry = entry

    if locked_version.published_at is not None:
        locked_version.published_at = None
        locked_version.save(update_fields=["published_at", "updated_at"])

    _sync_entry_latest_version(entry)
    version.published_at = locked_version.published_at
    return locked_version


def _evaluate_official_row_gate(row: OfficialRow) -> UnpublishedReason | None:
    if not _license_record_complete(row.package_license):
        return UnpublishedReason.MISSING_PACKAGE_LICENSE
    if not row.data_licenses_present:
        return UnpublishedReason.MISSING_DATA_LICENSES
    if any(not _license_record_complete(item) for item in row.data_licenses):
        return UnpublishedReason.INVALID_DATA_LICENSE
    if row.answer_exposure is None:
        return UnpublishedReason.MISSING_ANSWER_EXPOSURE
    if row.confirmed_by is None:
        return UnpublishedReason.MISSING_CONFIRMATION
    if row.confirmed_on is None:
        return (
            UnpublishedReason.INVALID_CONFIRMATION_DATE
            if row.confirmed_on_invalid
            else UnpublishedReason.MISSING_CONFIRMATION
        )

    assert row.package_license is not None
    decision = evaluate_licenses(
        row.package_license.spdx,
        [{"spdx": item.spdx} for item in row.data_licenses],
    )
    if not decision.allows_visibility(EnvHubVisibility.PUBLIC):
        return UnpublishedReason.LICENSE_NOT_ALLOWED
    if decision.notice_required and not row.license_notice:
        return UnpublishedReason.MISSING_LICENSE_NOTICE
    return None


def _load_pinned_ready_digests(
    path: Path | None,
) -> dict[str, tuple[str, str]]:
    target = path if path is not None else DEFAULT_READY_ENVIRONMENTS_PATH
    try:
        document = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(document, Mapping):
        return {}
    entries = document.get("environments")
    if not isinstance(entries, list):
        return {}
    digests: dict[str, tuple[str, str]] = {}
    for entry in entries:
        if (
            isinstance(entry, Mapping)
            and isinstance(entry.get("name"), str)
            and isinstance(entry.get("environment"), str)
            and isinstance(entry.get("suite"), str)
        ):
            digests[entry["name"]] = (entry["environment"], entry["suite"])
    return digests


def _resolve_system_releases_for_row(
    row: OfficialRow,
    ready_digests_by_name: Mapping[str, tuple[str, str]],
    *,
    strict_ready_pins: bool = False,
) -> tuple[HarnessEnvironmentRelease | None, HarnessSuiteRelease | None]:
    if row.source_kind == OfficialSourceKind.READY_ENVIRONMENT:
        pinned = ready_digests_by_name.get(row.source_name)
        if pinned is not None:
            env_digest, suite_digest = pinned
            env_release = HarnessEnvironmentRelease.no_workspace_objects.filter(
                organization__isnull=True,
                deleted=False,
                digest=env_digest,
            ).first()
            if env_release is not None:
                suite_release = HarnessSuiteRelease.no_workspace_objects.filter(
                    organization__isnull=True,
                    deleted=False,
                    environment=env_release,
                    digest=suite_digest,
                ).first()
                if suite_release is not None:
                    return env_release, suite_release
            if strict_ready_pins:
                return None, None

        env_release = (
            HarnessEnvironmentRelease.no_workspace_objects.filter(
                organization__isnull=True,
                deleted=False,
                name=row.source_name,
            )
            .order_by("-created_at", "-id")
            .first()
        )
        if env_release is None:
            return None, None
        suites = HarnessSuiteRelease.no_workspace_objects.filter(
            organization__isnull=True,
            deleted=False,
            environment=env_release,
        )
        suite_release = (
            suites.filter(name=f"{row.source_name}_base")
            .order_by("-created_at", "-id")
            .first()
            or suites.filter(parent__isnull=True).order_by("-created_at", "-id").first()
            or suites.order_by("-created_at", "-id").first()
        )
        return env_release, suite_release

    env_release = (
        HarnessEnvironmentRelease.no_workspace_objects.filter(
            organization__isnull=True,
            deleted=False,
            manifest__source="public_benchmark",
            manifest__benchmark_id=row.source_name,
        )
        .order_by("-created_at", "-id")
        .first()
    )
    if env_release is None:
        env_release = (
            HarnessEnvironmentRelease.no_workspace_objects.filter(
                organization__isnull=True,
                deleted=False,
                name=row.source_name,
            )
            .order_by("-created_at", "-id")
            .first()
        )
    if env_release is None:
        return None, None

    suite_release = (
        HarnessSuiteRelease.no_workspace_objects.filter(
            organization__isnull=True,
            deleted=False,
            environment=env_release,
        )
        .order_by("-created_at", "-id")
        .first()
    )
    return env_release, suite_release


def _stored_licenses_for_row(row: OfficialRow) -> list[dict[str, str]]:
    if not row.data_licenses:
        return []
    stored: list[dict[str, str]] = []
    if row.package_license is not None:
        stored.append(
            {
                "scope": CatalogLicenseScope.PACKAGE.value,
                "spdx": row.package_license.spdx,
                "holder": row.package_license.holder,
                "source_url": row.package_license.source_url,
                "attribution": row.package_license.attribution,
            }
        )
    for item in row.data_licenses:
        stored.append(
            {
                "scope": CatalogLicenseScope.DATA.value,
                "spdx": item.spdx,
                "holder": item.holder,
                "source_url": item.source_url,
                "attribution": item.attribution,
            }
        )
    return stored


def _upsert_official_entry(
    publisher: Publisher,
    row: OfficialRow,
    *,
    existing: EnvHubEntry | None,
) -> EnvHubEntry:
    if existing is None:
        return EnvHubEntry.objects.create(
            publisher=publisher,
            name=row.name,
            visibility=EnvHubVisibility.PUBLIC,
            owner_org=None,
            owner_workspace=None,
            title=row.title,
            summary=row.summary,
            status=EnvHubEntryStatus.LISTED,
            latest_version=None,
        )

    changed_fields: list[str] = []
    if existing.title != row.title:
        existing.title = row.title
        changed_fields.append("title")
    if existing.summary != row.summary:
        existing.summary = row.summary
        changed_fields.append("summary")
    if changed_fields:
        existing.save(update_fields=[*changed_fields, "updated_at"])
    return existing


def _allows_published_version_update(
    existing: EnvHubVersion,
    desired_fields: Mapping[str, Any],
    changed_fields: Sequence[str],
) -> bool:
    if not existing.environment_digest or not existing.suite_digest:
        return False
    if existing.certification_status == EnvHubCertification.CERTIFIED.value:
        return False
    if (
        desired_fields["certification_status"] != EnvHubCertification.CERTIFIED.value
        or desired_fields["certified_at"] is None
    ):
        return False
    allowed_fields = (
        {"certification_status", "certified_at", "split_counts"}
        if not existing.split_counts
        else {"certification_status", "certified_at"}
    )
    return set(changed_fields).issubset(allowed_fields)


def _withdraw_official_versions(
    entry: EnvHubEntry,
    row_version: str,
    *,
    refusal: UnpublishedReason,
) -> None:
    published_versions = EnvHubVersion.no_workspace_objects.filter(
        entry=entry,
        published_at__isnull=False,
    )
    if refusal == UnpublishedReason.MISSING_SEALED_SUITE:
        published_versions = published_versions.filter(version=row_version)
    for published_version in published_versions.order_by("id"):
        unpublish_version(published_version)


def _upsert_official_version(
    entry: EnvHubEntry,
    row: OfficialRow,
    *,
    environment_release: HarnessEnvironmentRelease | None,
    suite_release: HarnessSuiteRelease | None,
    suite_facts: SuiteFacts,
) -> tuple[EnvHubVersion | None, ImmutableVersionReason | None]:
    if (
        row.package_license is None
        or row.package_license.spdx in _UNKNOWN_SPDX_VALUES
        or row.answer_exposure is None
    ):
        return None, None

    existing = (
        EnvHubVersion.no_workspace_objects.select_for_update(of=("self",))
        .filter(
            entry=entry,
            version=row.version,
        )
        .first()
    )

    stored_licenses = _stored_licenses_for_row(row)
    decision = evaluate_licenses(
        row.package_license.spdx,
        [{"spdx": item.spdx} for item in row.data_licenses],
    )
    desired_fields: dict[str, Any] = {
        "semver_key": semver_key(row.version),
        "packaging_kind": row.packaging_kind.value,
        "runtime_kind": row.runtime_kind,
        "license_spdx": row.package_license.spdx,
        "license_notice": row.license_notice,
        "data_licenses": stored_licenses,
        "commercial_safe": decision.commercial_safe,
        "byo_only": decision.byo_only,
        "domain": row.domain,
        "modalities": list(row.modalities),
        "task_count": suite_facts.task_count,
        "split_counts": dict(suite_facts.split_counts),
        "certification_status": suite_facts.certification_status.value,
        "certified_at": suite_facts.certified_at,
        "answer_exposure": row.answer_exposure.value,
        "environment_release_id": (
            environment_release.id if environment_release is not None else None
        ),
        "suite_release_id": suite_release.id if suite_release is not None else None,
        "environment_digest": suite_facts.environment_digest,
        "suite_digest": suite_facts.suite_digest,
    }

    if existing is None:
        return (
            EnvHubVersion.objects.create(
                entry=entry,
                version=row.version,
                **desired_fields,
            ),
            None,
        )

    changed_fields = [
        field_name
        for field_name, desired_value in desired_fields.items()
        if getattr(existing, field_name) != desired_value
    ]
    if not changed_fields:
        return existing, None

    if existing.published_at is not None and not _allows_published_version_update(
        existing, desired_fields, changed_fields
    ):
        return existing, ImmutableVersionReason.VERSION_CONTENT_CHANGED

    for field_name in changed_fields:
        setattr(existing, field_name, desired_fields[field_name])
    existing.save(update_fields=[*changed_fields, "updated_at"])
    return existing, None


def seed_official(
    *,
    manifest_path: Path | None = None,
    ready_environments_path: Path | None = None,
    publisher: Publisher | None = None,
) -> SeedOfficialResult:
    """Idempotently seed official `@futureagi/*` Environment Hub rows from `env_hub_official.json`.

    Refuses to publish any row missing package licence, data licences, `answer_exposure`,
    `confirmed_by`, `confirmed_on`, a sealed suite, or failing licence checks (withdrawing any
    previously published version that fails the gate); preserves `REMOVED` and `QUARANTINED`
    entries and immutable published versions on content or metadata drift; reads `data_source`
    and `task_count` strictly from sealed suites; and publishes exclusively via `publish_version()`.
    """
    rows = load_official_manifest(
        manifest_path if manifest_path is not None else OFFICIAL_MANIFEST_PATH
    )
    official_publisher = (
        publisher if publisher is not None else ensure_official_publisher()
    )
    ready_digests_by_name = _load_pinned_ready_digests(ready_environments_path)
    strict_ready_pins = ready_environments_path is not None
    result = SeedOfficialResult()

    for row in rows:
        with transaction.atomic():
            existing_entry = (
                EnvHubEntry.all_objects.select_for_update(of=("self",))
                .filter(
                    publisher=official_publisher,
                    name=row.name,
                )
                .first()
            )
            if existing_entry is not None and (
                existing_entry.deleted
                or existing_entry.status == EnvHubEntryStatus.REMOVED
            ):
                result.skipped_removed.append(row.name)
                continue
            if (
                existing_entry is not None
                and existing_entry.status == EnvHubEntryStatus.QUARANTINED
            ):
                result.skipped_quarantined.append(row.name)
                continue

            environment_release, suite_release = _resolve_system_releases_for_row(
                row,
                ready_digests_by_name,
                strict_ready_pins=strict_ready_pins,
            )
            suite_facts = read_suite_facts(suite_release, environment_release)
            result.data_sources[row.name] = suite_facts.data_source
            result.task_counts[row.name] = suite_facts.task_count

            refusal = _evaluate_official_row_gate(row)
            if refusal is None and (
                suite_release is None
                or suite_release.deleted
                or suite_facts.data_source is None
            ):
                refusal = UnpublishedReason.MISSING_SEALED_SUITE
            if refusal is not None:
                entry = _upsert_official_entry(
                    official_publisher, row, existing=existing_entry
                )
                target_had_published_or_digests = False
                if existing_entry is not None:
                    existing_target = (
                        EnvHubVersion.no_workspace_objects.select_for_update(
                            of=("self",)
                        )
                        .filter(entry=existing_entry, version=row.version)
                        .first()
                    )
                    target_had_published_or_digests = existing_target is not None and (
                        existing_target.published_at is not None
                        or bool(existing_target.environment_digest)
                        or bool(existing_target.suite_digest)
                    )
                    _withdraw_official_versions(entry, row.version, refusal=refusal)
                if not target_had_published_or_digests:
                    _upsert_official_version(
                        entry,
                        row,
                        environment_release=environment_release,
                        suite_release=suite_release,
                        suite_facts=suite_facts,
                    )
                result.unpublished[row.name] = refusal.value
                logger.info(
                    "env_hub_official_row_unpublished",
                    name=row.name,
                    reason=refusal.value,
                )
                continue

            entry = (
                existing_entry
                if existing_entry is not None
                else _upsert_official_entry(official_publisher, row, existing=None)
            )
            version, immutable_reason = _upsert_official_version(
                entry,
                row,
                environment_release=environment_release,
                suite_release=suite_release,
                suite_facts=suite_facts,
            )
            if immutable_reason is not None:
                result.skipped_immutable[row.name] = immutable_reason.value
                logger.warning(
                    "env_hub_official_version_content_changed",
                    name=row.name,
                    version=row.version,
                    reason=immutable_reason.value,
                    stored_environment_digest=(
                        version.environment_digest if version is not None else ""
                    ),
                    resolved_environment_digest=suite_facts.environment_digest,
                    stored_suite_digest=(
                        version.suite_digest if version is not None else ""
                    ),
                    resolved_suite_digest=suite_facts.suite_digest,
                )
                continue
            if version is None:
                if existing_entry is not None:
                    _withdraw_official_versions(
                        entry,
                        row.version,
                        refusal=UnpublishedReason.MISSING_PACKAGE_LICENSE,
                    )
                reason = UnpublishedReason.MISSING_PACKAGE_LICENSE.value
                result.unpublished[row.name] = reason
                logger.info(
                    "env_hub_official_row_unpublished",
                    name=row.name,
                    reason=reason,
                )
                continue
            if existing_entry is not None:
                entry = _upsert_official_entry(
                    official_publisher, row, existing=existing_entry
                )

            with _official_seed_context():
                publish_version(version)
            result.published.append(row.name)

    return result


def _version_digests_for_blocklist(version: EnvHubVersion) -> tuple[str, ...]:
    candidates: list[str] = []
    for raw in (
        version.package_digest,
        version.archive_sha256,
        version.environment_digest,
        version.suite_digest,
    ):
        if raw:
            candidates.append(raw)
    if version.environment_release_id and version.environment_release is not None:
        if version.environment_release.digest:
            candidates.append(version.environment_release.digest)
    if version.suite_release_id and version.suite_release is not None:
        if version.suite_release.digest:
            candidates.append(version.suite_release.digest)
    if version.public_suite_release_id and version.public_suite_release is not None:
        if version.public_suite_release.digest:
            candidates.append(version.public_suite_release.digest)
    return tuple(dict.fromkeys(candidates))


def is_version_blocked(version: EnvHubVersion) -> bool:
    """Return True if any package, archive, or release digest on `version` is blocklisted."""
    for digest in _version_digests_for_blocklist(version):
        bare_hex = digest.removeprefix("sha256:")
        if blocklist.is_blocked(digest=digest) or blocklist.is_blocked(
            bundle_sha256=bare_hex
        ):
            return True
    return False


def _has_zero_train_tasks(version: EnvHubVersion) -> bool:
    splits = version.split_counts
    if not isinstance(splits, Mapping) or "train" not in splits:
        return False
    raw_train = splits.get("train")
    return (
        not isinstance(raw_train, bool)
        and isinstance(raw_train, int)
        and raw_train == 0
    )


def pull_version(
    version: EnvHubVersion,
    *,
    organization: Organization,
    actor: Any = None,
) -> PullResult:
    """Mint 10-minute presigned URLs for a version's environment and train-only public suite."""
    if is_version_blocked(version):
        raise EnvHubPublishError(
            PublishErrorCode.PACKAGE_BLOCKED,
            "This environment or one of its releases is blocked.",
            status_code=410,
        )

    public_suite = (
        version.public_suite_release
        if version.public_suite_release_id is not None
        else None
    )
    if (
        version.byo_only
        or public_suite is None
        or public_suite.deleted
        or _has_zero_train_tasks(version)
    ):
        raise EnvHubPublishError(
            PublishErrorCode.EVALUATION_ONLY,
            "This environment is evaluation-only and has no trainable public suite to pull.",
            status_code=409,
        )

    environment_release = (
        version.environment_release
        if version.environment_release_id is not None
        else None
    )
    if environment_release is None or environment_release.deleted:
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            "Environment release archive is unavailable.",
            status_code=409,
        )

    expires = timedelta(seconds=PULL_URL_TTL_SECONDS)
    environment_url = harness_storage.presigned_private_url(
        environment_release.object_key, expires=expires
    )
    suite_url = harness_storage.presigned_private_url(
        public_suite.object_key, expires=expires
    )
    expires_at = timezone.now() + expires

    yanked = version.yanked_at is not None
    yanked_reason = (version.yanked_reason or "").strip() if yanked else ""
    warning = (
        (
            f"Version {version.version} was yanked: {yanked_reason}"
            if yanked_reason
            else f"Version {version.version} was yanked."
        )
        if yanked
        else None
    )

    entry = version.entry
    publisher = entry.publisher
    audit.record(
        EnvHubAuditAction.VERSION_PULLED.value,
        target_type=EnvHubAuditTarget.VERSION.value,
        target_id=version.id,
        actor=actor,
        publisher=publisher,
        data={
            "ref": f"@{publisher.handle}/{entry.name}",
            "version": version.version,
            "organization_id": str(organization.id),
            "yanked": yanked,
        },
    )

    return PullResult(
        version=version,
        environment_url=environment_url,
        suite_url=suite_url,
        expires_in=PULL_URL_TTL_SECONDS,
        expires_at=expires_at,
        environment_digest=environment_release.digest,
        suite_digest=public_suite.digest,
        package_digest=version.package_digest or "",
        archive_sha256=version.archive_sha256 or "",
        yanked=yanked,
        yanked_reason=yanked_reason,
        warning=warning,
    )


def _safe_extract_tar_gz(archive_bytes: bytes, destination: Path) -> None:
    destination_resolved = destination.resolve()
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.isdir():
                continue
            if not member.isfile():
                raise EnvHubPublishError(
                    PublishErrorCode.RELEASE_UNAVAILABLE,
                    "Release archive contains a non-regular file entry.",
                    status_code=422,
                )
            rel_path = PurePosixPath(member.name)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                raise EnvHubPublishError(
                    PublishErrorCode.RELEASE_UNAVAILABLE,
                    "Release archive contains an unsafe path.",
                    status_code=422,
                )
            target = (destination_resolved / rel_path.as_posix()).resolve()
            if not target.is_relative_to(destination_resolved):
                raise EnvHubPublishError(
                    PublishErrorCode.RELEASE_UNAVAILABLE,
                    "Release archive path escapes target directory.",
                    status_code=422,
                )
            extracted = archive.extractfile(member)
            if extracted is None:
                raise EnvHubPublishError(
                    PublishErrorCode.RELEASE_UNAVAILABLE,
                    "Release archive entry could not be read.",
                    status_code=422,
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(extracted.read())


def _org_release_object_key(organization: Organization, kind: str, digest: str) -> str:
    if not _SHA256_DIGEST_RE.fullmatch(digest):
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            f"{digest!r} is not a valid release digest.",
            status_code=422,
        )
    return (
        f"harness-releases/{organization.id}/{kind}/"
        f"{digest.removeprefix('sha256:')}.tar.gz"
    )


def _verify_archive_manifest(
    directory: Path, manifest_filename: str, expected_digest: str
) -> dict[str, Any]:
    try:
        manifest = json.loads(
            (directory / manifest_filename).read_text(encoding="utf-8")
        )
    except (OSError, ValueError) as exc:
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            f"Could not read {manifest_filename} from release archive.",
            status_code=422,
        ) from exc
    files = manifest.get("files") if isinstance(manifest, dict) else None
    if (
        not isinstance(manifest, dict)
        or not isinstance(files, list)
        or manifest.get("digest") != expected_digest
        or harness_releases.release_manifest_digest(manifest) != expected_digest
    ):
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            "Stored release archive digest does not match registered digest.",
            status_code=422,
        )
    listed = {
        record.get("path"): (record.get("sha256"), record.get("size"))
        for record in files
        if isinstance(record, dict) and isinstance(record.get("path"), str)
    }
    present = {
        path.relative_to(directory).as_posix(): (
            hashlib.sha256(content := path.read_bytes()).hexdigest(),
            len(content),
        )
        for path in sorted(directory.rglob("*"))
        if not path.is_dir()
        and path.relative_to(directory).as_posix() != manifest_filename
    }
    if len(listed) != len(files) or listed != present:
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            f"{manifest_filename}: archive files do not match manifest.",
            status_code=422,
        )
    return manifest


def _restore_or_share_release(
    existing: _ReleaseT,
    workspace: Workspace | None,
    *,
    organization: Organization | None = None,
    kind: str = "",
    archive_bytes: bytes | None = None,
    environment: HarnessEnvironmentRelease | None = None,
) -> _ReleaseT:
    update_fields: list[str] = []
    if existing.deleted:
        existing.deleted = False
        existing.deleted_at = None
        update_fields.extend(["deleted", "deleted_at"])
        if not existing.object_key and organization is not None and kind:
            existing.object_key = _org_release_object_key(
                organization, kind, existing.digest
            )
            update_fields.append("object_key")
        if archive_bytes is not None:
            harness_releases.upload_release_archive(existing.object_key, archive_bytes)
        if (
            environment is not None
            and isinstance(existing, HarnessSuiteRelease)
            and existing.environment_id != environment.id
        ):
            existing.environment = environment
            update_fields.append("environment")
    if existing.workspace_id is not None and existing.workspace_id != getattr(
        workspace, "id", None
    ):
        existing.workspace = None
        update_fields.append("workspace")
    if update_fields:
        existing.save(update_fields=[*update_fields, "updated_at"])
    return existing


def _clone_certified_env_package_releases(
    source_version: EnvHubVersion,
    source_env: HarnessEnvironmentRelease,
    source_suite: HarnessSuiteRelease,
    *,
    env_dir: Path,
    suite_dir: Path,
    env_bytes: bytes,
    suite_bytes: bytes,
    existing_env: HarnessEnvironmentRelease | None,
    existing_suite: HarnessSuiteRelease | None,
    organization: Organization,
    workspace: Workspace | None,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    """Register an already-certified env_package release pair to another organization."""
    if source_version.certification_status != EnvHubCertification.CERTIFIED.value:
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            "Only certified environment package releases may be forked.",
            status_code=409,
        )
    suite_manifest = _verify_archive_manifest(
        suite_dir, "suite.json", source_suite.digest
    )
    env_ref = suite_manifest.get("environment")
    if (
        suite_manifest.get("source") != harness_releases.ENV_PACKAGE_SOURCE
        or (env_ref.get("digest") if isinstance(env_ref, Mapping) else None)
        != source_env.digest
    ):
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            "Suite release does not match source environment digest.",
            status_code=422,
        )

    if existing_env is not None:
        if existing_env.deleted:
            _verify_archive_manifest(env_dir, "release.json", source_env.digest)
        registered_env = _restore_or_share_release(
            existing_env,
            workspace,
            organization=organization,
            kind="environment",
            archive_bytes=env_bytes,
        )
    else:
        try:
            registered_env = harness_releases.register_environment_release(
                env_dir, organization=organization
            )
        except HostedHarnessError as exc:
            raise EnvHubPublishError(
                PublishErrorCode.RELEASE_UNAVAILABLE,
                exc.message,
                status_code=exc.status_code,
            ) from exc
        except IntegrityError:
            concurrent_env = (
                HarnessEnvironmentRelease._base_manager.select_for_update().get(
                    organization=organization, digest=source_env.digest
                )
            )
            registered_env = _restore_or_share_release(
                concurrent_env,
                workspace,
                organization=organization,
                kind="environment",
                archive_bytes=env_bytes,
            )
        else:
            if registered_env.digest != source_env.digest:
                raise EnvHubPublishError(
                    PublishErrorCode.RELEASE_UNAVAILABLE,
                    "Stored release archive digest does not match registered digest.",
                    status_code=422,
                )
            if workspace is not None and registered_env.workspace_id is None:
                registered_env.workspace = workspace
                registered_env.save(update_fields=["workspace", "updated_at"])

    if existing_suite is not None:
        registered_suite = _restore_or_share_release(
            existing_suite,
            workspace,
            organization=organization,
            kind="suite",
            archive_bytes=suite_bytes,
            environment=registered_env,
        )
    else:
        suite_key = _org_release_object_key(organization, "suite", source_suite.digest)
        harness_releases.upload_release_archive(suite_key, suite_bytes)
        try:
            with (
                harness_releases.owned_by_organization(organization),
                transaction.atomic(),
            ):
                registered_suite = HarnessSuiteRelease.no_workspace_objects.create(
                    organization=organization,
                    workspace=workspace,
                    digest=source_suite.digest,
                    name=source_suite.name,
                    environment=registered_env,
                    parent=None,
                    object_key=suite_key,
                    manifest=suite_manifest,
                    personas=source_suite.personas,
                    splits=source_suite.splits,
                )
        except IntegrityError:
            concurrent_suite = (
                HarnessSuiteRelease._base_manager.select_for_update().get(
                    organization=organization, digest=source_suite.digest
                )
            )
            registered_suite = _restore_or_share_release(
                concurrent_suite,
                workspace,
                organization=organization,
                kind="suite",
                archive_bytes=suite_bytes,
                environment=registered_env,
            )

    return registered_env, registered_suite


def _register_fork_release_pair(
    source_version: EnvHubVersion,
    source_env: HarnessEnvironmentRelease,
    source_suite: HarnessSuiteRelease,
    *,
    organization: Organization,
    workspace: Workspace | None,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    owner_org = require_non_system_organization(organization)

    existing_env = (
        HarnessEnvironmentRelease._base_manager.select_for_update()
        .filter(organization=owner_org, digest=source_env.digest)
        .first()
    )
    existing_suite = (
        HarnessSuiteRelease._base_manager.select_for_update()
        .filter(organization=owner_org, digest=source_suite.digest)
        .first()
    )
    if (
        existing_env is not None
        and not existing_env.deleted
        and existing_suite is not None
        and not existing_suite.deleted
    ):
        return (
            _restore_or_share_release(existing_env, workspace),
            _restore_or_share_release(existing_suite, workspace),
        )

    try:
        env_bytes = harness_releases.download_release_archive(source_env.object_key)
        suite_bytes = harness_releases.download_release_archive(source_suite.object_key)
    except HostedHarnessError as exc:
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            exc.message,
            status_code=exc.status_code,
        ) from exc

    with tempfile.TemporaryDirectory(prefix="env-hub-fork-") as scratch:
        scratch_root = Path(scratch)
        env_dir = scratch_root / "environment"
        suite_dir = scratch_root / "suite"
        env_dir.mkdir()
        suite_dir.mkdir()
        _safe_extract_tar_gz(env_bytes, env_dir)
        _safe_extract_tar_gz(suite_bytes, suite_dir)

        suite_source = (
            source_suite.manifest.get("source")
            if isinstance(source_suite.manifest, Mapping)
            else None
        )
        if suite_source == harness_releases.ENV_PACKAGE_SOURCE:
            return _clone_certified_env_package_releases(
                source_version,
                source_env,
                source_suite,
                env_dir=env_dir,
                suite_dir=suite_dir,
                env_bytes=env_bytes,
                suite_bytes=suite_bytes,
                existing_env=existing_env,
                existing_suite=existing_suite,
                organization=owner_org,
                workspace=workspace,
            )

        env_was_deleted = existing_env is not None and existing_env.deleted
        suite_was_deleted = existing_suite is not None and existing_suite.deleted
        if existing_env is not None and env_was_deleted:
            _restore_or_share_release(
                existing_env, workspace, organization=owner_org, kind="environment"
            )
        if existing_suite is not None and suite_was_deleted:
            _restore_or_share_release(
                existing_suite,
                workspace,
                organization=owner_org,
                kind="suite",
                environment=existing_env,
            )

        try:
            registered_env, registered_suite = register_hub_release(
                env_dir,
                suite_dir,
                organization=owner_org,
                workspace=workspace,
            )
        except HostedHarnessError as exc:
            raise EnvHubPublishError(
                PublishErrorCode.RELEASE_UNAVAILABLE,
                exc.message,
                status_code=exc.status_code,
            ) from exc

        if (
            registered_env.digest != source_env.digest
            or registered_suite.digest != source_suite.digest
        ):
            raise EnvHubPublishError(
                PublishErrorCode.RELEASE_UNAVAILABLE,
                "Stored release archive digest does not match registered digest.",
                status_code=422,
            )
        if env_was_deleted:
            harness_releases.upload_release_archive(
                registered_env.object_key, env_bytes
            )
        if suite_was_deleted:
            if registered_suite.environment_id != registered_env.id:
                registered_suite.environment = registered_env
                registered_suite.save(update_fields=["environment", "updated_at"])
            harness_releases.upload_release_archive(
                registered_suite.object_key, suite_bytes
            )
        return registered_env, registered_suite


def _resolve_target_publisher_for_fork(
    organization: Organization,
    target_handle: str | None,
) -> Publisher:
    queryset = Publisher.objects.filter(
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=organization,
        deleted=False,
        suspended_at__isnull=True,
        erased_at__isnull=True,
    )
    if target_handle:
        cleaned_handle = target_handle.strip().removeprefix("@")
        publisher = queryset.filter(handle=cleaned_handle).first()
        if publisher is None:
            raise EnvHubPublishError(
                PublishErrorCode.PUBLISHER_REQUIRED,
                f"Organization publisher '@{cleaned_handle}' was not found for this organization.",
                status_code=403,
            )
        return publisher

    publisher = queryset.order_by("created_at", "id").first()
    if publisher is None:
        raise EnvHubPublishError(
            PublishErrorCode.PUBLISHER_REQUIRED,
            "Claim an organization publisher handle before forking an environment.",
            status_code=400,
        )
    return publisher


def _choose_fork_entry_name(
    target_publisher: Publisher,
    source_name: str,
    requested_name: str | None,
) -> str:
    if requested_name is not None:
        cleaned = requested_name.strip()
        if not _HUB_NAME_RE.fullmatch(cleaned):
            raise EnvHubPublishError(
                PublishErrorCode.INVALID_HUB_NAME,
                f"Invalid Environment Hub name {cleaned!r}.",
                status_code=400,
            )
        return cleaned

    existing_names = set(
        EnvHubEntry.all_objects.filter(publisher=target_publisher).values_list(
            "name", flat=True
        )
    )
    if source_name not in existing_names and _HUB_NAME_RE.fullmatch(source_name):
        return source_name

    base = source_name[: _MAX_HUB_NAME_CHARS - len("-fork")].rstrip("-")
    candidate = f"{base}-fork"
    if candidate not in existing_names and _HUB_NAME_RE.fullmatch(candidate):
        return candidate

    for suffix_num in range(2, 1000):
        suffix = f"-fork-{suffix_num}"
        trimmed_base = source_name[: _MAX_HUB_NAME_CHARS - len(suffix)].rstrip("-")
        numbered = f"{trimmed_base}{suffix}"
        if numbered not in existing_names and _HUB_NAME_RE.fullmatch(numbered):
            return numbered

    raise EnvHubPublishError(
        PublishErrorCode.INVALID_HUB_NAME,
        "Could not generate a unique fork name; pass an explicit name.",
        status_code=409,
    )


def _public_suite_train_count(
    public_suite: HarnessSuiteRelease,
    source_version: EnvHubVersion,
) -> int:
    manifest = (
        public_suite.manifest if isinstance(public_suite.manifest, Mapping) else {}
    )
    scenarios = manifest.get("scenarios")
    if isinstance(scenarios, list):
        return len(scenarios)
    splits = source_version.split_counts
    if isinstance(splits, Mapping) and isinstance(splits.get("train"), int):
        return int(splits["train"])
    return 0


def _fork_request_fingerprint(
    *,
    source_version_id: Any,
    target_handle: str,
    target_name: str | None,
    title: str | None,
    workspace_id: Any,
) -> str:
    payload = {
        "source_version_id": str(source_version_id),
        "target_handle": target_handle,
        "target_name": (target_name or "").strip(),
        "title": (title or "").strip(),
        "workspace_id": str(workspace_id) if workspace_id is not None else "",
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@transaction.atomic
def fork_version(
    source_version: EnvHubVersion,
    *,
    organization: Organization,
    workspace: Workspace | None,
    idempotency_key: str,
    actor: Any = None,
    target_handle: str | None = None,
    target_name: str | None = None,
    title: str | None = None,
) -> tuple[EnvHubVersion, bool]:
    """Fork a visible Hub version into the caller's private org namespace idempotently.

    Registers the same releases to `organization` and `workspace` keeping digests equal,
    and registers ONLY the public (train-only) suite unless the source belongs to `organization`.
    """
    owner_org = require_non_system_organization(organization)
    if is_version_blocked(source_version):
        raise EnvHubPublishError(
            PublishErrorCode.PACKAGE_BLOCKED,
            "This environment or one of its releases is blocked and cannot be forked.",
            status_code=410,
        )

    target_publisher = _resolve_target_publisher_for_fork(owner_org, target_handle)
    target_publisher = Publisher.objects.select_for_update(of=("self",)).get(
        pk=target_publisher.pk
    )

    fingerprint = _fork_request_fingerprint(
        source_version_id=source_version.id,
        target_handle=target_publisher.handle,
        target_name=target_name,
        title=title,
        workspace_id=getattr(workspace, "id", None),
    )

    existing_fork = (
        EnvHubVersion.no_workspace_objects.select_related(
            "entry",
            "entry__publisher",
            "parent_version",
            "parent_version__entry",
            "parent_version__entry__publisher",
            "environment_release",
            "suite_release",
            "public_suite_release",
        )
        .filter(
            entry__owner_org=owner_org,
            entry__visibility=EnvHubVisibility.PRIVATE,
            certification_report__fork__idempotency_key=idempotency_key,
            deleted=False,
            entry__deleted=False,
        )
        .first()
    )
    if existing_fork is not None:
        report = (
            existing_fork.certification_report
            if isinstance(existing_fork.certification_report, Mapping)
            else {}
        )
        raw_fork = report.get("fork")
        fork_meta = raw_fork if isinstance(raw_fork, Mapping) else {}
        if fork_meta.get("request_fingerprint") != fingerprint:
            raise EnvHubPublishError(
                PublishErrorCode.IDEMPOTENCY_CONFLICT,
                "Idempotency-Key was already used for a different fork request.",
                status_code=409,
            )
        return existing_fork, False

    source_entry = source_version.entry
    source_publisher = source_entry.publisher
    is_same_owner_org = source_entry.owner_org_id == owner_org.id or (
        source_publisher.kind == Publisher.Kind.ORGANIZATION
        and source_publisher.owner_org_id == owner_org.id
    )

    source_env = (
        source_version.environment_release
        if source_version.environment_release_id is not None
        else None
    )
    if source_env is None or source_env.deleted:
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            "Source environment release is unavailable for forking.",
            status_code=409,
        )

    source_public_suite = (
        source_version.public_suite_release
        if source_version.public_suite_release_id is not None
        and source_version.public_suite_release is not None
        and not source_version.public_suite_release.deleted
        else None
    )
    source_full_suite = (
        source_version.suite_release
        if is_same_owner_org
        and source_version.suite_release_id is not None
        and source_version.suite_release is not None
        and not source_version.suite_release.deleted
        else None
    )

    if not is_same_owner_org:
        if (
            source_version.byo_only
            or source_public_suite is None
            or _has_zero_train_tasks(source_version)
        ):
            raise EnvHubPublishError(
                PublishErrorCode.EVALUATION_ONLY,
                "Cannot fork an evaluation-only environment without a public train suite.",
                status_code=409,
            )
    elif source_full_suite is None and source_public_suite is None:
        raise EnvHubPublishError(
            PublishErrorCode.RELEASE_UNAVAILABLE,
            "Source suite release is unavailable for forking.",
            status_code=409,
        )

    resolved_name = _choose_fork_entry_name(
        target_publisher, source_entry.name, target_name
    )

    registered_env: HarnessEnvironmentRelease
    registered_full_suite: HarnessSuiteRelease | None = None
    registered_public_suite: HarnessSuiteRelease | None = None

    if is_same_owner_org and source_full_suite is not None:
        registered_env, registered_full_suite = _register_fork_release_pair(
            source_version,
            source_env,
            source_full_suite,
            organization=owner_org,
            workspace=workspace,
        )
        if source_public_suite is not None:
            if source_public_suite.digest == source_full_suite.digest:
                registered_public_suite = registered_full_suite
            else:
                _, registered_public_suite = _register_fork_release_pair(
                    source_version,
                    source_env,
                    source_public_suite,
                    organization=owner_org,
                    workspace=workspace,
                )
    else:
        assert source_public_suite is not None
        registered_env, registered_public_suite = _register_fork_release_pair(
            source_version,
            source_env,
            source_public_suite,
            organization=owner_org,
            workspace=workspace,
        )

    fork_suite_release = (
        registered_full_suite
        if is_same_owner_org and registered_full_suite is not None
        else registered_public_suite
    )
    assert fork_suite_release is not None

    resolved_title = (
        title.strip()
        if isinstance(title, str) and title.strip()
        else source_entry.title
    )[:120]
    existing_entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .filter(publisher=target_publisher, name=resolved_name)
        .first()
    )
    if existing_entry is None:
        fork_entry = EnvHubEntry.objects.create(
            publisher=target_publisher,
            name=resolved_name,
            visibility=EnvHubVisibility.PRIVATE,
            owner_org=owner_org,
            owner_workspace=workspace,
            title=resolved_title,
            summary=source_entry.summary,
            status=EnvHubEntryStatus.LISTED,
        )
    else:
        if existing_entry.deleted or existing_entry.status == EnvHubEntryStatus.REMOVED:
            raise EnvHubPublishError(
                PublishErrorCode.ENTRY_REMOVED,
                f"Entry '@{target_publisher.handle}/{resolved_name}' has been removed.",
                status_code=410,
            )
        if existing_entry.visibility != EnvHubVisibility.PRIVATE.value:
            raise EnvHubPublishError(
                PublishErrorCode.ENTRY_VISIBILITY_CONFLICT,
                f"Entry '@{target_publisher.handle}/{resolved_name}' already exists with {existing_entry.visibility} visibility.",
                status_code=409,
            )
        if existing_entry.owner_org_id != owner_org.id:
            raise EnvHubPublishError(
                PublishErrorCode.RELEASE_ORG_MISMATCH,
                "Target entry belongs to another organization.",
                status_code=403,
            )
        fork_entry = existing_entry

    if EnvHubVersion.all_objects.filter(
        entry=fork_entry, version=source_version.version
    ).exists():
        raise EnvHubPublishError(
            PublishErrorCode.VERSION_EXISTS,
            f"Version {source_version.version} already exists on '@{target_publisher.handle}/{resolved_name}'.",
            status_code=409,
        )

    if is_same_owner_org:
        fork_split_counts = (
            dict(source_version.split_counts)
            if isinstance(source_version.split_counts, Mapping)
            else {}
        )
        fork_task_count = source_version.task_count
        fork_withheld_globs = list(source_version.withheld_globs or [])
    else:
        assert registered_public_suite is not None
        train_count = _public_suite_train_count(registered_public_suite, source_version)
        fork_split_counts = {"train": train_count, "test": 0}
        fork_task_count = train_count
        fork_withheld_globs = []

    fork_cert_report = {
        "fork": {
            "idempotency_key": idempotency_key,
            "request_fingerprint": fingerprint,
            "source_version_id": str(source_version.id),
            "source_ref": f"@{source_publisher.handle}/{source_entry.name}",
            "source_version": source_version.version,
            "same_org": is_same_owner_org,
        }
    }

    try:
        with transaction.atomic():
            forked_version = EnvHubVersion.objects.create(
                entry=fork_entry,
                version=source_version.version,
                semver_key=semver_key(source_version.version),
                package_digest="",
                archive_sha256="",
                packaging_kind=source_version.packaging_kind,
                runtime_kind=source_version.runtime_kind,
                parent_version=source_version,
                license_spdx=source_version.license_spdx,
                license_notice=source_version.license_notice,
                data_licenses=list(source_version.data_licenses or []),
                commercial_safe=source_version.commercial_safe,
                byo_only=False,
                domain=source_version.domain,
                modalities=list(source_version.modalities or []),
                task_count=fork_task_count,
                split_counts=fork_split_counts,
                certification_status=source_version.certification_status,
                certification_report=fork_cert_report,
                certified_at=source_version.certified_at,
                answer_exposure=source_version.answer_exposure,
                withheld_globs=fork_withheld_globs,
                preview=(
                    dict(source_version.preview)
                    if isinstance(source_version.preview, Mapping)
                    else {}
                ),
                environment_release=registered_env,
                suite_release=fork_suite_release,
                public_suite_release=registered_public_suite,
                environment_digest=registered_env.digest,
                suite_digest=fork_suite_release.digest,
                object_key="",
                submitted_by=actor if getattr(actor, "pk", None) else None,
            )
    except IntegrityError as exc:
        raise EnvHubPublishError(
            PublishErrorCode.VERSION_EXISTS,
            f"Version {source_version.version} already exists on '@{target_publisher.handle}/{resolved_name}'.",
            status_code=409,
        ) from exc

    published_fork = publish_version(forked_version)
    published_fork.entry = fork_entry
    fork_entry.publisher = target_publisher
    published_fork.parent_version = source_version
    published_fork.environment_release = registered_env
    published_fork.suite_release = fork_suite_release
    published_fork.public_suite_release = registered_public_suite

    audit.record(
        EnvHubAuditAction.VERSION_FORKED.value,
        target_type=EnvHubAuditTarget.VERSION.value,
        target_id=published_fork.id,
        actor=actor,
        publisher=target_publisher,
        data={
            "ref": f"@{target_publisher.handle}/{fork_entry.name}",
            "version": published_fork.version,
            "source_ref": f"@{source_publisher.handle}/{source_entry.name}",
            "source_version": source_version.version,
            "same_org": is_same_owner_org,
            "environment_digest": registered_env.digest,
            "suite_digest": fork_suite_release.digest,
        },
    )

    return published_fork, True


@transaction.atomic
def yank_hub_version(
    entry: EnvHubEntry,
    *,
    version_str: str | None = None,
    reason: str = "",
    actor: Any = None,
) -> tuple[EnvHubVersion, EnvHubVersion | None]:
    """Yank a published version, recompute `entry.latest_version`, and record an AuditEvent."""
    locked_entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .select_related("publisher")
        .get(pk=entry.pk)
    )
    if locked_entry.deleted or locked_entry.status == EnvHubEntryStatus.REMOVED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_REMOVED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is removed.",
            status_code=410,
        )

    version_qs = EnvHubVersion.no_workspace_objects.select_for_update(
        of=("self",)
    ).filter(
        entry=locked_entry,
        deleted=False,
    )
    if version_str is not None:
        locked_version = version_qs.filter(version=version_str).first()
    elif locked_entry.latest_version_id is not None:
        locked_version = version_qs.filter(id=locked_entry.latest_version_id).first()
    else:
        locked_version = None

    if locked_version is None:
        raise EnvHubPublishError(
            PublishErrorCode.VERSION_NOT_FOUND,
            "Target version was not found.",
            status_code=404,
        )
    if locked_version.published_at is None:
        raise EnvHubPublishError(
            PublishErrorCode.VERSION_NOT_PUBLISHED,
            f"Version {locked_version.version} is not published and cannot be yanked.",
            status_code=409,
        )
    if locked_version.yanked_at is not None:
        raise EnvHubPublishError(
            PublishErrorCode.VERSION_YANKED,
            f"Version {locked_version.version} is already yanked.",
            status_code=409,
        )

    cleaned_reason = reason.strip()[:_MAX_YANK_REASON_CHARS]
    locked_version.yanked_at = timezone.now()
    locked_version.yanked_reason = cleaned_reason
    locked_version.save(update_fields=["yanked_at", "yanked_reason", "updated_at"])

    new_latest = _sync_entry_latest_version(locked_entry)
    locked_version.entry = locked_entry

    audit.record(
        EnvHubAuditAction.VERSION_YANKED.value,
        target_type=EnvHubAuditTarget.VERSION.value,
        target_id=locked_version.id,
        actor=actor,
        publisher=locked_entry.publisher,
        data={
            "ref": f"@{locked_entry.publisher.handle}/{locked_entry.name}@{locked_version.version}",
            "reason": cleaned_reason,
            "latest_version": new_latest.version if new_latest is not None else None,
        },
    )
    return locked_version, new_latest


@transaction.atomic
def unlist_hub_entry(
    entry: EnvHubEntry,
    *,
    reason: str = "",
    actor: Any = None,
) -> EnvHubEntry:
    """Unlist an Environment Hub entry from catalogue listings and record an AuditEvent."""
    locked_entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .select_related("publisher", "latest_version")
        .get(pk=entry.pk)
    )
    if locked_entry.deleted or locked_entry.status == EnvHubEntryStatus.REMOVED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_REMOVED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is removed.",
            status_code=410,
        )
    if locked_entry.status == EnvHubEntryStatus.QUARANTINED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_QUARANTINED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is quarantined.",
            status_code=409,
        )
    if locked_entry.status == EnvHubEntryStatus.UNLISTED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_ALREADY_UNLISTED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is already unlisted.",
            status_code=409,
        )

    cleaned_reason = reason.strip()[:_MAX_YANK_REASON_CHARS]
    locked_entry.status = EnvHubEntryStatus.UNLISTED.value
    locked_entry.save(update_fields=["status", "updated_at"])

    audit.record(
        EnvHubAuditAction.ENTRY_UNLISTED.value,
        target_type=EnvHubAuditTarget.ENTRY.value,
        target_id=locked_entry.id,
        actor=actor,
        publisher=locked_entry.publisher,
        data={
            "ref": f"@{locked_entry.publisher.handle}/{locked_entry.name}",
            "reason": cleaned_reason,
        },
    )
    return locked_entry


def _validated_moderation_category(category: str) -> str:
    try:
        return blocklist.check_category(category)
    except HubError as exc:
        raise EnvHubPublishError(
            PublishErrorCode.MODERATION_CATEGORY_INVALID,
            exc.message or "Invalid moderation category.",
            status_code=400,
        ) from exc


def _block_version_digests(
    version: EnvHubVersion,
    *,
    actor: Any,
    category: str,
    note: str,
) -> list[str]:
    blocked: list[str] = []
    package_digest = (
        version.package_digest
        if version.package_digest and blocklist.DIGEST.match(version.package_digest)
        else None
    )
    raw_archive_hex = (version.archive_sha256 or "").removeprefix("sha256:")
    archive_hex = (
        raw_archive_hex
        if raw_archive_hex and blocklist.SHA256.match(raw_archive_hex)
        else None
    )

    need_pkg = bool(package_digest and not blocklist.is_blocked(digest=package_digest))
    need_archive = bool(
        archive_hex and not blocklist.is_blocked(bundle_sha256=archive_hex)
    )
    if need_pkg and need_archive:
        blocklist.add_bare(
            actor,
            digest=package_digest,
            bundle_sha256=archive_hex,
            category=category,
            note=note,
        )
    elif need_pkg:
        blocklist.add_bare(
            actor,
            digest=package_digest,
            category=category,
            note=note,
        )
    elif need_archive:
        blocklist.add_bare(
            actor,
            bundle_sha256=archive_hex,
            category=category,
            note=note,
        )

    if package_digest:
        blocked.append(package_digest)
    if archive_hex:
        blocked.append(f"sha256:{archive_hex}")

    release_digests: list[str] = []
    for candidate in (
        version.environment_digest,
        (
            version.environment_release.digest
            if version.environment_release_id
            and version.environment_release is not None
            else ""
        ),
        version.suite_digest,
        (
            version.suite_release.digest
            if version.suite_release_id and version.suite_release is not None
            else ""
        ),
        (
            version.public_suite_release.digest
            if version.public_suite_release_id
            and version.public_suite_release is not None
            else ""
        ),
    ):
        if candidate and blocklist.DIGEST.match(candidate):
            release_digests.append(candidate)

    for rel_digest in dict.fromkeys(release_digests):
        if not blocklist.is_blocked(digest=rel_digest):
            blocklist.add_bare(
                actor,
                digest=rel_digest,
                category=category,
                note=note,
            )
        blocked.append(rel_digest)

    return list(dict.fromkeys(blocked))


@transaction.atomic
def review_submission(
    version: EnvHubVersion,
    *,
    decision: EnvHubReviewDecision,
    actor: Any,
    note: str = "",
) -> EnvHubVersion:
    """Approve or reject a certified public community submission awaiting review."""
    cleaned_note = (note or "").strip()[:_MAX_MODERATION_NOTE_CHARS]
    if decision is EnvHubReviewDecision.REJECT and not cleaned_note:
        raise EnvHubPublishError(
            PublishErrorCode.REVIEW_NOTE_REQUIRED,
            "A non-empty note is required when rejecting a submission.",
            status_code=400,
        )

    entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .select_related("publisher")
        .get(pk=version.entry_id)
    )
    locked_version = (
        EnvHubVersion.all_objects.select_for_update(of=("self",))
        .select_related(
            "environment_release",
            "suite_release",
            "public_suite_release",
        )
        .get(pk=version.pk)
    )
    locked_version.entry = entry

    if entry.deleted or entry.status == EnvHubEntryStatus.REMOVED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_REMOVED,
            f"Entry '@{entry.publisher.handle}/{entry.name}' is removed.",
            status_code=409,
        )
    if (
        entry.visibility != EnvHubVisibility.PUBLIC.value
        or entry.publisher.tier != Publisher.Tier.COMMUNITY.value
        or locked_version.deleted
        or locked_version.certification_status != EnvHubCertification.CERTIFIED.value
        or locked_version.review_status != EnvHubReviewStatus.PENDING.value
    ):
        raise EnvHubPublishError(
            PublishErrorCode.REVIEW_NOT_ELIGIBLE,
            "Only certified public community submissions awaiting review can be reviewed.",
            status_code=409,
        )

    now = timezone.now()
    reviewer = actor if getattr(actor, "pk", None) else None

    if decision is EnvHubReviewDecision.APPROVE:
        if entry.status == EnvHubEntryStatus.QUARANTINED:
            raise EnvHubPublishError(
                PublishErrorCode.ENTRY_QUARANTINED,
                f"Entry '@{entry.publisher.handle}/{entry.name}' is quarantined.",
                status_code=409,
            )
        if is_version_blocked(locked_version):
            raise EnvHubPublishError(
                PublishErrorCode.PACKAGE_BLOCKED,
                "Submission digest is blocklisted and cannot be approved.",
                status_code=409,
            )

        locked_version.review_status = EnvHubReviewStatus.APPROVED.value
        locked_version.reviewed_by = reviewer
        locked_version.reviewed_at = now
        locked_version.review_note = cleaned_note
        locked_version.save(
            update_fields=[
                "review_status",
                "reviewed_by",
                "reviewed_at",
                "review_note",
                "updated_at",
            ]
        )
        published = publish_version(locked_version, published_at=now)
        published.entry = entry
        audit.record(
            EnvHubAuditAction.SUBMISSION_APPROVED.value,
            target_type=EnvHubAuditTarget.VERSION.value,
            target_id=published.id,
            actor=actor,
            publisher=entry.publisher,
            data={
                "ref": f"@{entry.publisher.handle}/{entry.name}@{published.version}",
                "decision": decision.value,
                "note": cleaned_note,
            },
        )
        return published

    locked_version.review_status = EnvHubReviewStatus.REJECTED.value
    locked_version.reviewed_by = reviewer
    locked_version.reviewed_at = now
    locked_version.review_note = cleaned_note
    locked_version.save(
        update_fields=[
            "review_status",
            "reviewed_by",
            "reviewed_at",
            "review_note",
            "updated_at",
        ]
    )
    audit.record(
        EnvHubAuditAction.SUBMISSION_REJECTED.value,
        target_type=EnvHubAuditTarget.VERSION.value,
        target_id=locked_version.id,
        actor=actor,
        publisher=entry.publisher,
        data={
            "ref": f"@{entry.publisher.handle}/{entry.name}@{locked_version.version}",
            "decision": decision.value,
            "note": cleaned_note,
        },
    )
    return locked_version


@transaction.atomic
def approve_submission(
    version: EnvHubVersion,
    *,
    actor: Any,
    note: str = "",
) -> EnvHubVersion:
    """Approve and publish a certified public community submission."""
    return review_submission(
        version,
        decision=EnvHubReviewDecision.APPROVE,
        actor=actor,
        note=note,
    )


@transaction.atomic
def reject_submission(
    version: EnvHubVersion,
    *,
    actor: Any,
    note: str,
) -> EnvHubVersion:
    """Reject a certified public community submission with a required note."""
    return review_submission(
        version,
        decision=EnvHubReviewDecision.REJECT,
        actor=actor,
        note=note,
    )


@transaction.atomic
def quarantine_hub_entry(
    entry: EnvHubEntry,
    *,
    category: str,
    note: str = "",
    actor: Any = None,
) -> EnvHubEntry:
    """Quarantine a public entry (410 notice, reversible) and record an AuditEvent."""
    validated_category = _validated_moderation_category(category)
    cleaned_note = (note or "").strip()[:_MAX_MODERATION_NOTE_CHARS]

    locked_entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .select_related("publisher", "latest_version")
        .get(pk=entry.pk)
    )
    if locked_entry.deleted or locked_entry.status == EnvHubEntryStatus.REMOVED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_REMOVED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is removed.",
            status_code=409,
        )
    if locked_entry.status == EnvHubEntryStatus.QUARANTINED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_QUARANTINED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is already quarantined.",
            status_code=409,
        )

    locked_entry.status = EnvHubEntryStatus.QUARANTINED.value
    locked_entry.save(update_fields=["status", "updated_at"])

    audit.record(
        EnvHubAuditAction.ENTRY_QUARANTINED.value,
        target_type=EnvHubAuditTarget.ENTRY.value,
        target_id=locked_entry.id,
        actor=actor,
        publisher=locked_entry.publisher,
        data={
            "ref": f"@{locked_entry.publisher.handle}/{locked_entry.name}",
            "category": validated_category,
            "note": cleaned_note,
        },
    )
    return locked_entry


@transaction.atomic
def remove_hub_entry(
    entry: EnvHubEntry,
    *,
    category: str,
    note: str,
    actor: Any = None,
) -> tuple[EnvHubEntry, list[str]]:
    """Remove a public entry permanently, block all version digests via blocklist.add_bare, and audit."""
    validated_category = _validated_moderation_category(category)
    cleaned_note = (note or "").strip()[:_MAX_MODERATION_NOTE_CHARS]
    if not cleaned_note:
        raise EnvHubPublishError(
            PublishErrorCode.MODERATION_NOTE_REQUIRED,
            "A non-empty moderation note is required to remove an entry.",
            status_code=400,
        )

    locked_entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .select_related("publisher", "latest_version")
        .get(pk=entry.pk)
    )
    if locked_entry.deleted or locked_entry.status == EnvHubEntryStatus.REMOVED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_REMOVED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is already removed.",
            status_code=409,
        )

    locked_entry.status = EnvHubEntryStatus.REMOVED.value
    locked_entry.save(update_fields=["status", "updated_at"])

    blocked_digests: list[str] = []
    versions = (
        EnvHubVersion.all_objects.select_related(
            "environment_release",
            "suite_release",
            "public_suite_release",
        )
        .filter(entry=locked_entry)
        .order_by("created_at", "id")
    )
    for version in versions:
        blocked_digests.extend(
            _block_version_digests(
                version,
                actor=actor,
                category=validated_category,
                note=cleaned_note,
            )
        )
    unique_blocked = list(dict.fromkeys(blocked_digests))

    audit.record(
        EnvHubAuditAction.ENTRY_REMOVED.value,
        target_type=EnvHubAuditTarget.ENTRY.value,
        target_id=locked_entry.id,
        actor=actor,
        publisher=locked_entry.publisher,
        data={
            "ref": f"@{locked_entry.publisher.handle}/{locked_entry.name}",
            "category": validated_category,
            "blocked_digests": unique_blocked,
        },
    )
    return locked_entry, unique_blocked


@transaction.atomic
def restore_hub_entry(
    entry: EnvHubEntry,
    *,
    note: str = "",
    actor: Any = None,
) -> EnvHubEntry:
    """Restore a quarantined or unlisted entry back to LISTED and record an AuditEvent."""
    cleaned_note = (note or "").strip()[:_MAX_MODERATION_NOTE_CHARS]

    locked_entry = (
        EnvHubEntry.all_objects.select_for_update(of=("self",))
        .select_related("publisher", "latest_version")
        .get(pk=entry.pk)
    )
    if locked_entry.deleted or locked_entry.status == EnvHubEntryStatus.REMOVED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_REMOVED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is removed and cannot be restored.",
            status_code=409,
        )
    if locked_entry.status == EnvHubEntryStatus.LISTED:
        raise EnvHubPublishError(
            PublishErrorCode.ENTRY_ALREADY_LISTED,
            f"Entry '@{locked_entry.publisher.handle}/{locked_entry.name}' is already listed.",
            status_code=409,
        )
    publisher = locked_entry.publisher
    if publisher.deleted or publisher.is_suspended or publisher.is_erased:
        raise EnvHubPublishError(
            PublishErrorCode.PUBLISHER_INACTIVE,
            f"Publisher @{publisher.handle} is suspended or inactive.",
            status_code=409,
        )

    previous_status = str(locked_entry.status)
    locked_entry.status = EnvHubEntryStatus.LISTED.value
    locked_entry.save(update_fields=["status", "updated_at"])
    _sync_entry_latest_version(locked_entry)

    audit.record(
        EnvHubAuditAction.ENTRY_RESTORED.value,
        target_type=EnvHubAuditTarget.ENTRY.value,
        target_id=locked_entry.id,
        actor=actor,
        publisher=publisher,
        data={
            "ref": f"@{publisher.handle}/{locked_entry.name}",
            "previous_status": previous_status,
            "note": cleaned_note,
        },
    )
    return locked_entry


def report_hub_entry(
    entry: EnvHubEntry,
    *,
    category: str,
    note: str = "",
    actor: Any = None,
) -> AuditEvent:
    """Record a signed-in user report on a public listed entry without altering entry status."""
    validated_category = _validated_moderation_category(category)
    cleaned_reason = (note or "").strip()[:_MAX_MODERATION_NOTE_CHARS]
    return audit.record(
        EnvHubAuditAction.ENTRY_REPORTED.value,
        target_type=EnvHubAuditTarget.ENTRY.value,
        target_id=entry.id,
        actor=actor,
        publisher=entry.publisher,
        data={
            "ref": f"@{entry.publisher.handle}/{entry.name}",
            "category": validated_category,
            "reason": cleaned_reason,
        },
    )


__all__ = [
    "DEFAULT_READY_ENVIRONMENTS_PATH",
    "OFFICIAL_MANIFEST_PATH",
    "OFFICIAL_MANIFEST_SCHEMA",
    "OFFICIAL_NAME_OVERRIDES",
    "OFFICIAL_OWNER_ORG_NAME",
    "OFFICIAL_PUBLISHER_DISPLAY_NAME",
    "OFFICIAL_PUBLISHER_HANDLE",
    "OFFICIAL_PUBLISHER_WEBSITE",
    "PULL_URL_TTL_SECONDS",
    "EnvHubAuditAction",
    "EnvHubAuditTarget",
    "EnvHubPublishError",
    "ImmutableVersionReason",
    "OfficialLicenseRecord",
    "OfficialRow",
    "OfficialSourceKind",
    "PublishErrorCode",
    "PullResult",
    "SeedOfficialResult",
    "SuiteDataSource",
    "SuiteFacts",
    "UnpublishedReason",
    "approve_submission",
    "ensure_official_publisher",
    "fork_version",
    "is_version_blocked",
    "load_official_manifest",
    "official_hub_name",
    "publish_version",
    "pull_version",
    "quarantine_hub_entry",
    "read_suite_facts",
    "register_hub_release",
    "reject_submission",
    "remove_hub_entry",
    "report_hub_entry",
    "require_non_system_organization",
    "restore_hub_entry",
    "review_submission",
    "seed_official",
    "unlist_hub_entry",
    "unpublish_version",
    "yank_hub_version",
]
