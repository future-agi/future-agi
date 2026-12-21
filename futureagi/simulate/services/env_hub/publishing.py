"""Official Environment Hub manifest loader, publish_version(), and official seed."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.db import transaction
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from omega_hub import conf as omega_hub_conf
from omega_hub.models import Publisher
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
    EnvHubVersion,
    EnvHubVisibility,
    UnknownLicenseSpdx,
)
from simulate.serializers.env_hub import (
    CatalogDataSource,
    CatalogLicenseScope,
    derive_suite_data_source,
)
from simulate.services.env_hub.licenses import LicenseErrorCode, evaluate_licenses
from simulate.services.harness_releases import register_release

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
_FORBIDDEN_MANIFEST_FIELDS = frozenset({"data_source", "task_count", "split_counts"})
_SPLIT_KEYS = ("train", "test")
_UNKNOWN_SPDX_VALUES = frozenset(UnknownLicenseSpdx.values)
_ANSWER_EXPOSURE_VALUES = frozenset(EnvHubAnswerExposure.values)

# Only seed_official() enters this context to authorize linking system releases (organization=None).
_IN_OFFICIAL_SEED: ContextVar[bool] = ContextVar(
    "env_hub_in_official_seed", default=False
)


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
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.license_error = license_error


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
    metadata = (
        manifest.get("metadata")
        if isinstance(manifest.get("metadata"), Mapping)
        else {}
    )
    catalogue = (
        metadata.get("catalogue")
        if isinstance(metadata.get("catalogue"), Mapping)
        else {}
    )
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
    if not decision.allows_visibility(visibility):
        raise EnvHubPublishError(
            PublishErrorCode.LICENSE_NOT_ALLOWED,
            f"Licence {locked_version.license_spdx!r} is not allowed for {visibility.value} publishing.",
            license_error=decision.error_for_visibility(visibility),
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


__all__ = [
    "DEFAULT_READY_ENVIRONMENTS_PATH",
    "OFFICIAL_MANIFEST_PATH",
    "OFFICIAL_MANIFEST_SCHEMA",
    "OFFICIAL_NAME_OVERRIDES",
    "OFFICIAL_OWNER_ORG_NAME",
    "OFFICIAL_PUBLISHER_DISPLAY_NAME",
    "OFFICIAL_PUBLISHER_HANDLE",
    "OFFICIAL_PUBLISHER_WEBSITE",
    "EnvHubPublishError",
    "ImmutableVersionReason",
    "OfficialLicenseRecord",
    "OfficialRow",
    "OfficialSourceKind",
    "PublishErrorCode",
    "SeedOfficialResult",
    "SuiteDataSource",
    "SuiteFacts",
    "UnpublishedReason",
    "ensure_official_publisher",
    "load_official_manifest",
    "official_hub_name",
    "publish_version",
    "read_suite_facts",
    "register_hub_release",
    "require_non_system_organization",
    "seed_official",
    "unpublish_version",
]
