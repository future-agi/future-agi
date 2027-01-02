"""The single public serializer producing `futureagi.env-catalog.v1`."""

from __future__ import annotations

import functools
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict
from urllib.parse import urlsplit

from django.utils import timezone
from jsonschema import Draft202012Validator, FormatChecker
from rest_framework import serializers

from omega_hub.models import Publisher
from omega_hub.services import blocklist
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubEvalCard,
    EnvHubPackaging,
    EnvHubReplay,
    EnvHubReviewStatus,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.harness_release import (
    HarnessEnvironmentRelease,
    HarnessSuiteRelease,
)
from simulate.selectors.env_hub import is_public_version, public_moderation_category
from simulate.services.env_hub.preview import (
    ALLOWED_WITHHELD_KINDS,
    CANONICAL_WITHHELD_KIND_ORDER,
    MAX_PREVIEW_BYTES,
    EnvPreview,
    PreviewSplit,
    WithheldKind,
    WithheldSummary,
    build_withheld_summary,
    preview_json_bytes,
    validate_preview,
)
from simulate.services.harness_releases import is_public_benchmark_suite
from simulate.services.public_benchmark_runtime import (
    SOURCE_MODE_BUNDLED_SUITE,
    SOURCE_MODE_PINNED_ARCHIVE,
    SOURCE_MODE_UPSTREAM_CHECKOUT,
    VERIFICATION_MODE_BUNDLED_SUITE,
)
from simulate.services.rl_sessions import READY_NAME_SEPARATOR
from tfc.utils.api_serializers import ViewerReadOnlyErrorSerializer
from tfc.utils.serializer_fields import JsonValueField

CATALOG_SCHEMA_ID = "futureagi.env-catalog.v1"
CATALOG_SCHEMA_PATH = (
    Path(__file__).resolve().parent.parent
    / "services"
    / "env_hub"
    / "env-catalog.v1.schema.json"
)
DEFAULT_APP_BASE_URL = "https://app.futureagi.com"

_NOTICE_STATUSES = frozenset({EnvHubEntryStatus.QUARANTINED, EnvHubEntryStatus.REMOVED})
_RFC3339_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\Z"
)
_GLOB_TOKEN_SPLIT_RE = re.compile(r"[^a-z0-9]+")
_VERIFIER_GLOB_TOKENS = frozenset({"verifier", "verifiers", "grader", "graders"})
_SOLUTION_GLOB_TOKENS = frozenset(
    {"solution", "solutions", "reference", "references", "answer", "answers"}
)
_HELD_OUT_GLOB_TOKENS = frozenset({"held", "heldout", "test", "tests", "eval"})
_SPLIT_COUNT_KEYS: tuple[Literal["train", "test"], ...] = ("train", "test")
_DEFAULT_NOTICE_VERSION = "0.0.0"


class CatalogTier(StrEnum):
    OFFICIAL = "official"
    COMMUNITY = "community"


class CatalogGroup(StrEnum):
    ENVIRONMENTS = "environments"
    BENCHMARK_PREVIEW = "benchmark_preview"


class CatalogEntryStatus(StrEnum):
    LISTED = "listed"
    QUARANTINED = "quarantined"
    REMOVED = "removed"


class CatalogHosting(StrEnum):
    HOSTED = "hosted"
    BYO_ONLY = "byo_only"


class CatalogDataSource(StrEnum):
    FULL = "full"
    REFERENCE_TASKS = "reference_tasks"


class CatalogLicenseScope(StrEnum):
    PACKAGE = "package"
    DATA = "data"


_DATA_SOURCE_BY_RAW_VALUE: dict[str, CatalogDataSource] = {
    CatalogDataSource.FULL.value: CatalogDataSource.FULL,
    "upstream_pinned": CatalogDataSource.FULL,
    SOURCE_MODE_PINNED_ARCHIVE: CatalogDataSource.FULL,
    SOURCE_MODE_UPSTREAM_CHECKOUT: CatalogDataSource.FULL,
    CatalogDataSource.REFERENCE_TASKS.value: CatalogDataSource.REFERENCE_TASKS,
    SOURCE_MODE_BUNDLED_SUITE: CatalogDataSource.REFERENCE_TASKS,
}


class CatalogValidationError(ValueError):
    """Raised when a serialized catalog entry or envelope fails schema validation."""


class CatalogLicense(TypedDict):
    scope: str
    spdx: str
    holder: str
    source_url: str
    attribution: str


class CatalogSplitCounts(TypedDict, total=False):
    train: int
    test: int


class CatalogCertification(TypedDict):
    status: str
    certified_at: str | None


class CatalogWithheld(TypedDict):
    test_tasks: int
    kinds: list[str]


class CatalogDigests(TypedDict):
    package_digest: str
    environment_digest: str
    suite_digest: str


class CatalogForkedFrom(TypedDict):
    ref: str
    version: str
    package_digest: str


class CatalogLinks(TypedDict):
    page: str
    open_in_app: str
    upstream: NotRequired[str]


class CatalogEntry(TypedDict):
    ref: str
    handle: str
    name: str
    ors_name: str | None
    title: str
    summary: str
    tier: str
    group: str
    status: str
    version: str
    packaging: str
    runtime: str
    domain: str
    modalities: list[str]
    licenses: list[CatalogLicense]
    notice: str
    hosting: str
    data_source: str
    task_count: int | None
    upstream_task_count: int | None
    split_counts: CatalogSplitCounts
    certification: CatalogCertification
    answer_exposure: str
    withheld: CatalogWithheld
    digests: CatalogDigests
    forked_from: CatalogForkedFrom | None
    preview: EnvPreview
    eval_cards: list[dict[str, Any]]
    replays: list[dict[str, Any]]
    links: CatalogLinks


class CatalogDocument(TypedDict):
    schema: str
    generated_at: str
    entries: list[CatalogEntry]


def _build_format_checker() -> FormatChecker:
    checker = FormatChecker()

    @checker.checks("date-time", ValueError)
    def _check_date_time(value: object) -> bool:
        if not isinstance(value, str):
            return True
        if not _RFC3339_DATETIME_RE.match(value):
            raise ValueError(f"{value!r} is not an RFC 3339 date-time")
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True

    return checker


@functools.lru_cache(maxsize=1)
def load_catalog_schema() -> dict[str, Any]:
    """Load the in-repo copy of `env-catalog.v1.schema.json`."""
    schema: dict[str, Any] = json.loads(CATALOG_SCHEMA_PATH.read_text(encoding="utf-8"))
    return schema


@functools.lru_cache(maxsize=1)
def _document_validator() -> Draft202012Validator:
    return Draft202012Validator(
        load_catalog_schema(),
        format_checker=_build_format_checker(),
    )


@functools.lru_cache(maxsize=1)
def _entry_validator() -> Draft202012Validator:
    schema = load_catalog_schema()
    entry_schema = {
        "$schema": schema["$schema"],
        "$defs": schema["$defs"],
        "$ref": "#/$defs/entry",
    }
    return Draft202012Validator(
        entry_schema,
        format_checker=_build_format_checker(),
    )


def _format_validation_error(
    validator: Draft202012Validator, instance: object
) -> str | None:
    errors = sorted(validator.iter_errors(instance), key=lambda err: list(err.path))
    if not errors:
        return None
    first = errors[0]
    path = ".".join(str(part) for part in first.path) or "<root>"
    return f"{path}: {first.message}"


def validate_catalog_entry(entry: Mapping[str, Any]) -> None:
    """Validate a single entry against `env-catalog.v1.schema.json` and the 256 KiB preview cap."""
    error_message = _format_validation_error(_entry_validator(), entry)
    if error_message is not None:
        raise CatalogValidationError(error_message)
    preview = entry.get("preview")
    if isinstance(preview, Mapping) and preview_json_bytes(preview) > MAX_PREVIEW_BYTES:
        raise CatalogValidationError(
            f"preview exceeds {MAX_PREVIEW_BYTES} bytes (256 KiB)"
        )


def validate_catalog_document(document: Mapping[str, Any]) -> None:
    """Validate a full `futureagi.env-catalog.v1` envelope against the JSON schema."""
    error_message = _format_validation_error(_document_validator(), document)
    if error_message is not None:
        raise CatalogValidationError(error_message)
    for index, entry in enumerate(document.get("entries", ())):
        if isinstance(entry, Mapping):
            preview = entry.get("preview")
            if (
                isinstance(preview, Mapping)
                and preview_json_bytes(preview) > MAX_PREVIEW_BYTES
            ):
                raise CatalogValidationError(
                    f"entries.{index}.preview exceeds {MAX_PREVIEW_BYTES} bytes (256 KiB)"
                )


def _format_datetime(value: datetime) -> str:
    utc_value = (
        value.astimezone(UTC) if value.tzinfo is not None else value.replace(tzinfo=UTC)
    )
    return utc_value.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _safe_https_url(raw_url: object) -> str | None:
    if not isinstance(raw_url, str):
        return None
    cleaned = raw_url.strip()
    if not cleaned or len(cleaned) > 1024:
        return None
    if "\\" in cleaned or any(
        ord(char) <= 0x20 or ord(char) == 0x7F for char in cleaned
    ):
        return None
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme.lower() != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return cleaned


def _tier_for_publisher(publisher: Publisher) -> CatalogTier:
    if publisher.tier == Publisher.Tier.OFFICIAL:
        return CatalogTier.OFFICIAL
    return CatalogTier.COMMUNITY


def manifest_sources_for_releases(
    suite_release: HarnessSuiteRelease | None,
    environment_release: HarnessEnvironmentRelease | None = None,
) -> tuple[Mapping[str, Any], ...]:
    """Return non-deleted release manifest mappings in suite-then-environment precedence order."""
    sources: list[Mapping[str, Any]] = []
    for release in (suite_release, environment_release):
        if release is None or getattr(release, "deleted", False):
            continue
        manifest = getattr(release, "manifest", None)
        if not isinstance(manifest, Mapping):
            continue
        sources.append(manifest)
        for nested_key in ("metadata", "parity"):
            nested = manifest.get(nested_key)
            if isinstance(nested, Mapping):
                sources.append(nested)
    return tuple(sources)


def derive_suite_data_source(
    suite_release: HarnessSuiteRelease | None,
    environment_release: HarnessEnvironmentRelease | None = None,
) -> CatalogDataSource | None:
    """Derive a sealed suite's catalog data source, or None when absent or unrecognized."""
    if suite_release is None or getattr(suite_release, "deleted", False):
        return None

    resolved_env: HarnessEnvironmentRelease | None = None
    if environment_release is not None and not getattr(
        environment_release, "deleted", False
    ):
        resolved_env = environment_release
    elif getattr(suite_release, "environment_id", None) is not None:
        candidate_env = getattr(suite_release, "environment", None)
        if candidate_env is not None and not getattr(candidate_env, "deleted", False):
            resolved_env = candidate_env

    manifest_sources = manifest_sources_for_releases(suite_release, resolved_env)

    for source in manifest_sources:
        for key in ("data_source", "source_mode"):
            raw_value = source.get(key)
            if raw_value is None:
                continue
            if isinstance(raw_value, str):
                if raw_value in _DATA_SOURCE_BY_RAW_VALUE:
                    return _DATA_SOURCE_BY_RAW_VALUE[raw_value]
                if raw_value:
                    return None

    for source in manifest_sources:
        if source.get("verification_mode") == VERIFICATION_MODE_BUNDLED_SUITE:
            return CatalogDataSource.REFERENCE_TASKS

    if is_public_benchmark_suite(suite_release):
        return CatalogDataSource.REFERENCE_TASKS
    return CatalogDataSource.FULL


def _version_releases(
    version: EnvHubVersion,
) -> tuple[HarnessSuiteRelease | None, HarnessEnvironmentRelease | None]:
    suite_release = (
        version.suite_release if version.suite_release_id is not None else None
    )
    environment_release = (
        version.environment_release
        if version.environment_release_id is not None
        else None
    )
    return suite_release, environment_release


def _manifest_sources(version: EnvHubVersion) -> tuple[Mapping[str, Any], ...]:
    suite_release, environment_release = _version_releases(version)
    return manifest_sources_for_releases(suite_release, environment_release)


def _derive_upstream_task_count(
    manifest_sources: Sequence[Mapping[str, Any]],
) -> int | None:
    for source in manifest_sources:
        for key in ("upstream_task_count", "upstream_total_tasks"):
            raw_value = source.get(key)
            if (
                not isinstance(raw_value, bool)
                and isinstance(raw_value, int)
                and raw_value >= 0
            ):
                return raw_value
    return None


def _derive_split_counts(raw_split_counts: object) -> CatalogSplitCounts:
    split_counts: CatalogSplitCounts = {}
    if not isinstance(raw_split_counts, Mapping):
        return split_counts
    for split_key in _SPLIT_COUNT_KEYS:
        raw_value = raw_split_counts.get(split_key)
        if (
            not isinstance(raw_value, bool)
            and isinstance(raw_value, int)
            and raw_value >= 0
        ):
            split_counts[split_key] = raw_value
    return split_counts


def _derive_ors_name(
    version: EnvHubVersion,
    *,
    data_source: CatalogDataSource,
    split_counts: CatalogSplitCounts,
    manifest_sources: Sequence[Mapping[str, Any]],
) -> str | None:
    if data_source == CatalogDataSource.REFERENCE_TASKS or version.byo_only:
        return None

    for source in manifest_sources:
        if "ors_name" in source:
            explicit = source["ors_name"]
            if explicit is None:
                return None
            if isinstance(explicit, str) and explicit.strip():
                return explicit.strip()

    for source in manifest_sources:
        if source.get("test_only") is True or source.get("rl_allowed") is False:
            return None

    if split_counts and split_counts.get("train", 0) == 0:
        return None

    suite_release = (
        version.suite_release if version.suite_release_id is not None else None
    )
    if suite_release is None or suite_release.deleted:
        return None

    environment_release = (
        version.environment_release
        if version.environment_release_id is not None
        else getattr(suite_release, "environment", None)
    )
    if environment_release is None or environment_release.deleted:
        return None

    if not environment_release.name or not suite_release.name:
        return None
    return f"{environment_release.name}{READY_NAME_SEPARATOR}{suite_release.name}"


def _derive_package_license_defaults(
    version: EnvHubVersion,
    publisher: Publisher,
    manifest_sources: Sequence[Mapping[str, Any]],
) -> CatalogLicense:
    manifest_license: Mapping[str, Any] = {}
    for source in manifest_sources:
        candidate = source.get("license")
        if isinstance(candidate, Mapping):
            manifest_license = candidate
            break

    holder = manifest_license.get("holder")
    source_url = manifest_license.get("source_url")
    attribution = manifest_license.get("attribution")

    return CatalogLicense(
        scope=CatalogLicenseScope.PACKAGE.value,
        spdx=version.license_spdx,
        holder=holder if isinstance(holder, str) and holder else publisher.display_name,
        source_url=source_url if isinstance(source_url, str) else publisher.website,
        attribution=(
            attribution if isinstance(attribution, str) else version.license_notice
        ),
    )


def _derive_licenses(
    version: EnvHubVersion,
    publisher: Publisher,
    manifest_sources: Sequence[Mapping[str, Any]],
) -> list[CatalogLicense]:
    package_entry: CatalogLicense | None = None
    data_entries: list[CatalogLicense] = []

    raw_licenses = (
        version.data_licenses if isinstance(version.data_licenses, list) else []
    )
    for item in raw_licenses:
        if not isinstance(item, Mapping):
            continue
        raw_scope = item.get("scope")
        if raw_scope == CatalogLicenseScope.PACKAGE.value:
            if package_entry is None:
                raw_spdx = item.get("spdx")
                package_entry = CatalogLicense(
                    scope=CatalogLicenseScope.PACKAGE.value,
                    spdx=(
                        raw_spdx
                        if isinstance(raw_spdx, str) and raw_spdx
                        else version.license_spdx
                    ),
                    holder=str(item.get("holder") or ""),
                    source_url=str(item.get("source_url") or ""),
                    attribution=str(item.get("attribution") or ""),
                )
        elif raw_scope in (None, CatalogLicenseScope.DATA.value):
            data_entries.append(
                CatalogLicense(
                    scope=CatalogLicenseScope.DATA.value,
                    spdx=str(item.get("spdx") or ""),
                    holder=str(item.get("holder") or ""),
                    source_url=str(item.get("source_url") or ""),
                    attribution=str(item.get("attribution") or ""),
                )
            )

    if package_entry is None:
        package_entry = _derive_package_license_defaults(
            version, publisher, manifest_sources
        )

    return [package_entry, *data_entries]


def _classify_withheld_globs(withheld_globs: object) -> set[str]:
    classified: set[str] = set()
    if not isinstance(withheld_globs, list):
        return classified
    for raw_glob in withheld_globs:
        if not isinstance(raw_glob, str):
            continue
        tokens = set(_GLOB_TOKEN_SPLIT_RE.split(raw_glob.lower()))
        if tokens & _VERIFIER_GLOB_TOKENS:
            classified.add(WithheldKind.VERIFIER_CODE.value)
        if tokens & _SOLUTION_GLOB_TOKENS:
            classified.add(WithheldKind.REFERENCE_SOLUTIONS.value)
        if tokens & _HELD_OUT_GLOB_TOKENS:
            classified.add(WithheldKind.HELD_OUT_TASKS.value)
    return classified


def _derive_withheld(
    version: EnvHubVersion,
    *,
    split_counts: CatalogSplitCounts,
    manifest_sources: Sequence[Mapping[str, Any]],
) -> CatalogWithheld:
    test_tasks = split_counts.get("test", 0)
    kinds: set[str] = set()
    if test_tasks > 0:
        kinds.add(WithheldKind.HELD_OUT_TASKS.value)
    kinds.update(_classify_withheld_globs(version.withheld_globs))
    for source in manifest_sources:
        raw_kinds = source.get("withheld_kinds")
        if isinstance(raw_kinds, list):
            for kind in raw_kinds:
                if isinstance(kind, str) and kind in ALLOWED_WITHHELD_KINDS:
                    kinds.add(kind)
    ordered_kinds = [kind for kind in CANONICAL_WITHHELD_KIND_ORDER if kind in kinds]
    return CatalogWithheld(test_tasks=test_tasks, kinds=ordered_kinds)


def withheld_summary_for_version(version: EnvHubVersion) -> WithheldSummary:
    """Return a validated WithheldSummary (counts, kinds, exposure) without leaking globs."""
    split_counts = _derive_split_counts(version.split_counts)
    manifest_sources = _manifest_sources(version)
    withheld = _derive_withheld(
        version,
        split_counts=split_counts,
        manifest_sources=manifest_sources,
    )
    return build_withheld_summary(
        test_tasks=withheld["test_tasks"],
        kinds=withheld["kinds"],
        answer_exposure=version.answer_exposure,
    )


def _derive_digests(version: EnvHubVersion) -> CatalogDigests:
    environment_digest = version.environment_digest or ""
    if not environment_digest and "environment_release" in version._state.fields_cache:
        environment_release = version._state.fields_cache["environment_release"]
        if environment_release is not None and not environment_release.deleted:
            environment_digest = environment_release.digest or ""

    suite_digest = version.suite_digest or ""
    if not suite_digest and "suite_release" in version._state.fields_cache:
        suite_release = version._state.fields_cache["suite_release"]
        if suite_release is not None and not suite_release.deleted:
            suite_digest = suite_release.digest or ""

    return CatalogDigests(
        package_digest=version.package_digest or "",
        environment_digest=environment_digest,
        suite_digest=suite_digest,
    )


def _derive_forked_from(version: EnvHubVersion) -> CatalogForkedFrom | None:
    if version.parent_version_id is None:
        return None
    parent = version.parent_version
    if not is_public_version(parent):
        return None
    assert parent is not None
    parent_entry = parent.entry
    parent_publisher = parent_entry.publisher
    return CatalogForkedFrom(
        ref=f"@{parent_publisher.handle}/{parent_entry.name}",
        version=parent.version,
        package_digest=parent.package_digest or "",
    )


def _derive_upstream_link(
    manifest_sources: Sequence[Mapping[str, Any]],
    licenses: Sequence[CatalogLicense],
) -> str | None:
    for source in manifest_sources:
        candidate = _safe_https_url(source.get("upstream_url"))
        if candidate is not None:
            return candidate
    for item in licenses:
        if item["scope"] == CatalogLicenseScope.DATA.value:
            candidate = _safe_https_url(item["source_url"])
            if candidate is not None:
                return candidate
    return None


def serialize_eval_card(card: EnvHubEvalCard) -> dict[str, Any]:
    """Serialize a published, non-withdrawn EnvHubEvalCard into a public dict."""
    return {
        "id": str(card.id),
        "model_label": card.model_label,
        "mean": card.mean,
        "ci95_low": card.ci95_low,
        "ci95_high": card.ci95_high,
        "delta": card.delta,
        "delta_low": card.delta_low,
        "delta_high": card.delta_high,
        "graded": int(card.graded),
        "planned": int(card.planned),
        "published_at": (
            _format_datetime(card.published_at)
            if card.published_at is not None
            else None
        ),
        "document": dict(card.document) if isinstance(card.document, Mapping) else {},
    }


def serialize_replay(replay: EnvHubReplay) -> dict[str, Any]:
    """Serialize a published, non-withdrawn EnvHubReplay without internal storage keys."""
    return {
        "id": str(replay.id),
        "task_id": replay.task_id,
        "outcome": replay.outcome,
        "reward": replay.reward,
        "published_at": (
            _format_datetime(replay.published_at)
            if replay.published_at is not None
            else None
        ),
        "document": (
            dict(replay.document) if isinstance(replay.document, Mapping) else {}
        ),
    }


def _resolve_eval_cards(
    version: EnvHubVersion,
    eval_cards: Sequence[EnvHubEvalCard | Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    items: Sequence[EnvHubEvalCard | Mapping[str, Any]]
    if eval_cards is not None:
        items = eval_cards
    else:
        prefetched = getattr(version, "_prefetched_objects_cache", {})
        items = prefetched.get("eval_cards", ())

    serialized: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, EnvHubEvalCard):
            if (
                item.published_at is None
                or item.withdrawn_at is not None
                or item.deleted
            ):
                continue
            serialized.append(serialize_eval_card(item))
        elif isinstance(item, Mapping):
            serialized.append(dict(item))
    return serialized


def _resolve_replays(
    version: EnvHubVersion,
    replays: Sequence[EnvHubReplay | Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    items: Sequence[EnvHubReplay | Mapping[str, Any]]
    if replays is not None:
        items = replays
    else:
        prefetched = getattr(version, "_prefetched_objects_cache", {})
        items = prefetched.get("replays", ())

    serialized: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, EnvHubReplay):
            if (
                item.published_at is None
                or item.withdrawn_at is not None
                or item.deleted
            ):
                continue
            serialized.append(serialize_replay(item))
        elif isinstance(item, Mapping):
            serialized.append(dict(item))
    return serialized


def serialize_notice_entry(
    entry: EnvHubEntry,
    *,
    version: EnvHubVersion | None = None,
    validate: bool = True,
) -> CatalogEntry:
    """Serialize a quarantined or removed entry as a notice with all content fields emptied."""
    if entry.status not in _NOTICE_STATUSES:
        raise ValueError(
            f"serialize_notice_entry requires quarantined or removed status, got {str(entry.status)!r}"
        )

    publisher = entry.publisher
    ref = f"@{publisher.handle}/{entry.name}"
    resolved_version = version or (
        entry.latest_version if entry.latest_version_id is not None else None
    )
    version_number = (
        resolved_version.version
        if resolved_version is not None
        else _DEFAULT_NOTICE_VERSION
    )
    packaging = (
        resolved_version.packaging_kind
        if resolved_version is not None
        else EnvHubPackaging.RELEASE_PAIR.value
    )

    payload = CatalogEntry(
        ref=ref,
        handle=publisher.handle,
        name=entry.name,
        ors_name=None,
        title="",
        summary="",
        tier=_tier_for_publisher(publisher).value,
        group=CatalogGroup.ENVIRONMENTS.value,
        status=str(entry.status),
        version=version_number,
        packaging=str(packaging),
        runtime="",
        domain="",
        modalities=[],
        licenses=[],
        notice="",
        hosting=CatalogHosting.HOSTED.value,
        data_source=CatalogDataSource.FULL.value,
        task_count=None,
        upstream_task_count=None,
        split_counts={},
        certification=CatalogCertification(
            status=EnvHubCertification.NONE.value,
            certified_at=None,
        ),
        answer_exposure=EnvHubAnswerExposure.WITHHELD.value,
        withheld=CatalogWithheld(test_tasks=0, kinds=[]),
        digests=CatalogDigests(
            package_digest="",
            environment_digest="",
            suite_digest="",
        ),
        forked_from=None,
        preview=EnvPreview(tasks=[]),
        eval_cards=[],
        replays=[],
        links=CatalogLinks(
            page=f"/rl-environments/{ref}/",
            open_in_app="",
        ),
    )
    if validate:
        validate_catalog_entry(payload)
    return payload


def serialize_catalog_entry(
    version: EnvHubVersion,
    *,
    include_preview: bool = False,
    eval_cards: Sequence[EnvHubEvalCard | Mapping[str, Any]] | None = None,
    replays: Sequence[EnvHubReplay | Mapping[str, Any]] | None = None,
    app_base_url: str = DEFAULT_APP_BASE_URL,
    validate: bool = True,
) -> CatalogEntry:
    """Serialize one EnvHubVersion into a closed `futureagi.env-catalog.v1` entry.

    When `include_preview` is False (list mode), `version.preview` and
    `version.certification_report` are never accessed so deferred queries trigger zero SQL.
    """
    entry = version.entry
    if entry.status in _NOTICE_STATUSES:
        return serialize_notice_entry(entry, version=version, validate=validate)
    if entry.status != EnvHubEntryStatus.LISTED:
        raise ValueError(
            f"Cannot serialize entry with status {str(entry.status)!r} into the public catalog"
        )

    publisher = entry.publisher
    ref = f"@{publisher.handle}/{entry.name}"
    suite_release, environment_release = _version_releases(version)
    manifest_sources = manifest_sources_for_releases(suite_release, environment_release)
    derived_data_source = derive_suite_data_source(suite_release, environment_release)
    data_source = (
        derived_data_source
        if derived_data_source is not None
        else CatalogDataSource.REFERENCE_TASKS
    )
    group = (
        CatalogGroup.BENCHMARK_PREVIEW
        if data_source == CatalogDataSource.REFERENCE_TASKS
        else CatalogGroup.ENVIRONMENTS
    )
    split_counts = _derive_split_counts(version.split_counts)
    licenses = _derive_licenses(version, publisher, manifest_sources)
    hosting = CatalogHosting.BYO_ONLY if version.byo_only else CatalogHosting.HOSTED
    ors_name = _derive_ors_name(
        version,
        data_source=data_source,
        split_counts=split_counts,
        manifest_sources=manifest_sources,
    )
    withheld = _derive_withheld(
        version,
        split_counts=split_counts,
        manifest_sources=manifest_sources,
    )

    links = CatalogLinks(
        page=f"/rl-environments/{ref}/",
        open_in_app=(
            f"{app_base_url.rstrip('/')}/dashboard/simulate/environments/templates"
            f"?hub={ref}&intent=open"
        ),
    )
    upstream_url = _derive_upstream_link(manifest_sources, licenses)
    if upstream_url is not None:
        links["upstream"] = upstream_url

    if include_preview:
        raw_preview = version.preview
        if not raw_preview:
            preview = EnvPreview(tasks=[])
        else:
            preview = validate_preview(raw_preview)
    else:
        preview = EnvPreview(tasks=[])

    payload = CatalogEntry(
        ref=ref,
        handle=publisher.handle,
        name=entry.name,
        ors_name=ors_name,
        title=entry.title,
        summary=entry.summary,
        tier=_tier_for_publisher(publisher).value,
        group=group.value,
        status=CatalogEntryStatus.LISTED.value,
        version=version.version,
        packaging=str(version.packaging_kind),
        runtime=version.runtime_kind,
        domain=version.domain,
        modalities=[str(item) for item in (version.modalities or ())],
        licenses=licenses,
        notice=version.license_notice,
        hosting=hosting.value,
        data_source=data_source.value,
        task_count=(
            int(version.task_count) if version.task_count is not None else None
        ),
        upstream_task_count=_derive_upstream_task_count(manifest_sources),
        split_counts=split_counts,
        certification=CatalogCertification(
            status=str(version.certification_status),
            certified_at=(
                _format_datetime(version.certified_at)
                if version.certified_at is not None
                else None
            ),
        ),
        answer_exposure=str(version.answer_exposure),
        withheld=withheld,
        digests=_derive_digests(version),
        forked_from=_derive_forked_from(version),
        preview=preview,
        eval_cards=_resolve_eval_cards(version, eval_cards),
        replays=_resolve_replays(version, replays),
        links=links,
    )
    if validate:
        validate_catalog_entry(payload)
    return payload


def serialize_catalog(
    versions: Iterable[EnvHubVersion],
    *,
    include_preview: bool = False,
    generated_at: datetime | None = None,
    app_base_url: str = DEFAULT_APP_BASE_URL,
    validate: bool = True,
) -> CatalogDocument:
    """Serialize an iterable of EnvHubVersion rows into `futureagi.env-catalog.v1`."""
    timestamp = generated_at if generated_at is not None else timezone.now()
    entries = [
        serialize_catalog_entry(
            version,
            include_preview=include_preview,
            app_base_url=app_base_url,
            validate=False,
        )
        for version in versions
    ]
    document = CatalogDocument(
        schema=CATALOG_SCHEMA_ID,
        generated_at=_format_datetime(timestamp),
        entries=entries,
    )
    if validate:
        validate_catalog_document(document)
    return document


class EnvHubStaticCheckSerializer(serializers.Serializer):
    id = serializers.CharField()
    status = serializers.CharField()
    detail = serializers.CharField()


class SubmissionCheckGroup(StrEnum):
    STATIC = "static"
    CERTIFICATION = "certification"


class SubmissionCheckStatus(StrEnum):
    WAITING = "waiting"
    PASSED = "passed"
    FAILED = "failed"
    NOT_CHECKED = "not_checked"


class EnvHubReviewDecision(StrEnum):
    APPROVE = "approve"
    REJECT = "reject"


class EnvHubModerationAction(StrEnum):
    YANK = "yank"
    UNLIST = "unlist"
    QUARANTINE = "quarantine"
    REMOVE = "remove"
    RESTORE = "restore"
    REPORT = "report"


_STATIC_CHECK_SPECS: tuple[tuple[str, str], ...] = (
    ("S1", "Archive size limits"),
    ("S2", "Safe archive paths"),
    ("S3", "Manifest schema"),
    ("S4", "Licence check"),
    ("S5", "Uploaded proofs stripped"),
    ("S6", "Withheld globs"),
    ("S7", "No agent code (public only)"),
    ("S8", "Python wheel validation"),
    ("S9", "Secret scan"),
    ("S10", "Digest blocklist"),
)

_CERT_CHECK_SPECS: tuple[tuple[str, str], ...] = (
    ("C1", "Schema and tools"),
    ("C2", "Reference passes"),
    ("C3", "Baselines fail"),
    ("C4", "Held-out material absent"),
    ("C5", "No text leak"),
    ("C6", "Deterministic seal"),
    ("C7", "Task splits"),
    ("C8", "Public preview"),
)

_SAMPLED_CERT_CHECKS: frozenset[str] = frozenset({"C2", "C3", "C5"})

_CHECK_FIX_HINTS: dict[str, str] = {
    "S1": "Reduce compressed and unpacked archive size within upload limits.",
    "S2": "Remove symlinks, special files, and unsafe or traversal paths from the archive.",
    "S3": "Fix alk-env.toml so it matches alk-env.schema.json with no unknown fields.",
    "S4": "Declare an allowed SPDX package and data licence.",
    "S5": "Remove pre-generated proof files before pushing.",
    "S6": "Ensure every withheld glob matches at least one file outside environment/.",
    "S7": "Remove agent code and customer_source handlers before publishing publicly.",
    "S8": "Ship pure-Python wheels matching requirements.lock hashes within 64 MiB unpacked.",
    "S9": "Remove secret files and credentials from the package archive.",
    "S10": "Do not push a package or release digest that has been blocklisted.",
    "C1": "Ensure every declared tool has a valid JSON schema matching the served tool list.",
    "C2": "Fix the environment or reference solver so three consecutive reference runs pass.",
    "C3": "Ensure untouched and nop baselines do not score 1.0.",
    "C4": "Exclude all withheld files from the environment release, public suite, and preview.",
    "C5": "Remove leaked held-out answers from prompts, tool descriptions, observations, and task cards.",
    "C6": "Remove non-deterministic state so sealing twice yields the exact same digest.",
    "C7": "Assign every task to exactly one split (train, validation, or test).",
    "C8": "Ensure the generated preview uses only allowlisted train task fields within 256 KiB.",
}

_CODE_FIX_HINTS: dict[str, str] = {
    "reference_fails": _CHECK_FIX_HINTS["C2"],
    "flaky": _CHECK_FIX_HINTS["C2"],
    "vacuous_nop": _CHECK_FIX_HINTS["C3"],
    "bundle_changed_by_certification": _CHECK_FIX_HINTS["C6"],
    "env_hub_preview_invalid": _CHECK_FIX_HINTS["C8"],
    "env_hub_release_digest_mismatch": _CHECK_FIX_HINTS["C6"],
    "env_hub_release_source_invalid": "Seal releases with source='env_package' via alk env certify.",
    "env_hub_certify_retries_exhausted": "Retry submission after confirming sandbox isolation is healthy.",
}

_RAW_STATUS_MAP: dict[str, SubmissionCheckStatus] = {
    "passed": SubmissionCheckStatus.PASSED,
    "pass": SubmissionCheckStatus.PASSED,
    "ok": SubmissionCheckStatus.PASSED,
    "failed": SubmissionCheckStatus.FAILED,
    "fail": SubmissionCheckStatus.FAILED,
    "error": SubmissionCheckStatus.FAILED,
    "waiting": SubmissionCheckStatus.WAITING,
    "pending": SubmissionCheckStatus.WAITING,
    "running": SubmissionCheckStatus.WAITING,
    "not_checked": SubmissionCheckStatus.NOT_CHECKED,
    "skipped": SubmissionCheckStatus.NOT_CHECKED,
    "unmeasured": SubmissionCheckStatus.NOT_CHECKED,
}


def _optional_non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _normalize_check_status(
    raw_status: object,
    *,
    default: SubmissionCheckStatus,
) -> SubmissionCheckStatus:
    if isinstance(raw_status, str):
        mapped = _RAW_STATUS_MAP.get(raw_status.strip().lower())
        if mapped is not None:
            return mapped
    return default


def _extract_check_sample(
    raw_check: Mapping[str, Any] | None,
    *,
    check_id: str,
    check_status: SubmissionCheckStatus,
    top_checked: int | None,
    top_total: int | None,
) -> tuple[int | None, int | None]:
    if check_status in (
        SubmissionCheckStatus.WAITING,
        SubmissionCheckStatus.NOT_CHECKED,
    ):
        return None, None
    checked: int | None = None
    total: int | None = None
    if raw_check is not None:
        nested_sample = raw_check.get("sample")
        if isinstance(nested_sample, Mapping):
            checked = _optional_non_negative_int(nested_sample.get("checked"))
            total = _optional_non_negative_int(nested_sample.get("total"))
        if checked is None:
            checked = _optional_non_negative_int(raw_check.get("checked"))
        if total is None:
            total = _optional_non_negative_int(raw_check.get("total"))
    if (
        checked is None
        and total is None
        and check_id in _SAMPLED_CERT_CHECKS
        and (top_checked is not None or top_total is not None)
    ):
        return top_checked, top_total
    return checked, total


def _resolve_fix_hint(
    *,
    check_id: str | None = None,
    code: str = "",
    raw_fix: object = None,
) -> str:
    if isinstance(raw_fix, str) and raw_fix.strip():
        return raw_fix.strip()
    if code and code in _CODE_FIX_HINTS:
        return _CODE_FIX_HINTS[code]
    if check_id and check_id in _CHECK_FIX_HINTS:
        return _CHECK_FIX_HINTS[check_id]
    return "Inspect the check failure detail, fix the package locally with alk env certify, and push a new version."


def _build_structured_checks(
    specs: Sequence[tuple[str, str]],
    *,
    group: SubmissionCheckGroup,
    recorded_by_id: Mapping[str, Mapping[str, Any]],
    default_status: SubmissionCheckStatus,
    top_checked: int | None,
    top_total: int | None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for check_id, label in specs:
        raw = recorded_by_id.get(check_id)
        check_status = (
            _normalize_check_status(raw.get("status"), default=default_status)
            if raw is not None
            else default_status
        )
        code = str(raw.get("code") or "").strip() if raw is not None else ""
        detail = str(raw.get("detail") or "").strip() if raw is not None else ""
        checked, total = _extract_check_sample(
            raw,
            check_id=check_id,
            check_status=check_status,
            top_checked=top_checked,
            top_total=top_total,
        )
        not_checked_count = (
            _optional_non_negative_int(raw.get("not_checked_count"))
            if raw is not None
            else None
        )
        if check_status is SubmissionCheckStatus.FAILED:
            raw_reason = raw.get("reason") if raw is not None else None
            reason: str | None = (
                raw_reason.strip()
                if isinstance(raw_reason, str) and raw_reason.strip()
                else (detail or f"Check {check_id} failed.")
            )
            raw_fix = (
                (raw.get("fix") or raw.get("fix_hint")) if raw is not None else None
            )
            fix: str | None = _resolve_fix_hint(
                check_id=check_id,
                code=code,
                raw_fix=raw_fix,
            )
        else:
            reason = None
            fix = None

        items.append(
            {
                "id": check_id,
                "group": group.value,
                "label": label,
                "status": check_status.value,
                "code": code,
                "detail": detail,
                "reason": reason,
                "fix": fix,
                "checked": checked,
                "total": total,
                "not_checked_count": not_checked_count,
            }
        )
    return items


def serialize_submission_status(
    version: EnvHubVersion,
    *,
    features: Mapping[str, bool],
    can_review: bool = False,
    can_moderate: bool = False,
) -> dict[str, Any]:
    """Serialize live submission status (S1-S10, C1-C8, sample, failure, digests, features)."""
    entry = version.entry
    publisher = entry.publisher
    report = (
        version.certification_report
        if isinstance(version.certification_report, Mapping)
        else {}
    )

    static_recorded: dict[str, Mapping[str, Any]] = {}
    for raw_item in report.get("static_checks") or ():
        if isinstance(raw_item, Mapping) and isinstance(raw_item.get("id"), str):
            static_recorded[raw_item["id"].upper()] = raw_item

    cert_recorded: dict[str, Mapping[str, Any]] = {}
    for raw_item in report.get("checks") or ():
        if isinstance(raw_item, Mapping) and isinstance(raw_item.get("id"), str):
            cert_recorded[raw_item["id"].upper()] = raw_item

    raw_sample = report.get("sample")
    sample = raw_sample if isinstance(raw_sample, Mapping) else {}
    top_checked = _optional_non_negative_int(sample.get("checked"))
    top_total = _optional_non_negative_int(sample.get("total"))

    cert_state = EnvHubCertification(version.certification_status)
    in_flight = cert_state in (
        EnvHubCertification.PENDING,
        EnvHubCertification.CERTIFYING,
    )
    default_static = (
        SubmissionCheckStatus.WAITING
        if in_flight
        else SubmissionCheckStatus.NOT_CHECKED
    )
    default_cert = (
        SubmissionCheckStatus.WAITING
        if in_flight
        else SubmissionCheckStatus.NOT_CHECKED
    )

    static_checks = _build_structured_checks(
        _STATIC_CHECK_SPECS,
        group=SubmissionCheckGroup.STATIC,
        recorded_by_id=static_recorded,
        default_status=default_static,
        top_checked=None,
        top_total=None,
    )
    certification_checks = _build_structured_checks(
        _CERT_CHECK_SPECS,
        group=SubmissionCheckGroup.CERTIFICATION,
        recorded_by_id=cert_recorded,
        default_status=default_cert,
        top_checked=top_checked,
        top_total=top_total,
    )

    raw_failure = (
        report.get("failure") if isinstance(report.get("failure"), Mapping) else None
    )
    first_failed = next(
        (
            item
            for item in (*static_checks, *certification_checks)
            if item["status"] == SubmissionCheckStatus.FAILED.value
        ),
        None,
    )
    failure_payload: dict[str, Any] | None = None
    if (
        raw_failure is not None
        or first_failed is not None
        or cert_state is EnvHubCertification.REJECTED
    ):
        failure_code = (
            str(raw_failure.get("code") or "").strip()
            if raw_failure is not None
            else ""
        ) or (
            str(first_failed["code"])
            if first_failed is not None
            else "certification_rejected"
        )
        failure_reason = (
            str(raw_failure.get("message") or raw_failure.get("reason") or "").strip()
            if raw_failure is not None
            else ""
        ) or (
            str(first_failed["reason"])
            if first_failed is not None and first_failed["reason"]
            else "Certification did not pass."
        )
        failure_fix = _resolve_fix_hint(
            check_id=first_failed["id"] if first_failed is not None else None,
            code=failure_code,
            raw_fix=(
                (raw_failure.get("fix") or raw_failure.get("fix_hint"))
                if raw_failure is not None
                else None
            ),
        )
        failure_payload = {
            "code": failure_code,
            "reason": failure_reason,
            "fix": failure_fix,
        }

    public_suite_digest = ""
    if (
        version.public_suite_release_id is not None
        and version.public_suite_release is not None
    ):
        if not version.public_suite_release.deleted:
            public_suite_digest = version.public_suite_release.digest or ""

    return {
        "id": str(version.id),
        "ref": f"@{publisher.handle}/{entry.name}",
        "handle": publisher.handle,
        "name": entry.name,
        "title": entry.title,
        "summary": entry.summary,
        "version": version.version,
        "visibility": str(entry.visibility),
        "entry_status": str(entry.status),
        "packaging_kind": str(version.packaging_kind),
        "runtime_kind": version.runtime_kind,
        "certification_status": str(version.certification_status),
        "certified_at": (
            _format_datetime(version.certified_at)
            if version.certified_at is not None
            else None
        ),
        "published_at": (
            _format_datetime(version.published_at)
            if version.published_at is not None
            else None
        ),
        "yanked_at": (
            _format_datetime(version.yanked_at)
            if version.yanked_at is not None
            else None
        ),
        "yanked_reason": version.yanked_reason or "",
        "created_at": (
            _format_datetime(version.created_at)
            if version.created_at is not None
            else None
        ),
        "review_status": str(version.review_status),
        "reviewed_at": (
            _format_datetime(version.reviewed_at)
            if version.reviewed_at is not None
            else None
        ),
        "review_note": version.review_note or "",
        "can_review": bool(can_review),
        "can_moderate": bool(can_moderate),
        "moderation_category": public_moderation_category(entry),
        "license_spdx": version.license_spdx or "",
        "license_notice": version.license_notice or "",
        "data_licenses": (
            list(version.data_licenses)
            if isinstance(version.data_licenses, list)
            else []
        ),
        "answer_exposure": str(version.answer_exposure),
        "parent_version_id": (
            str(version.parent_version_id) if version.parent_version_id else None
        ),
        "digests": {
            "package_digest": version.package_digest or "",
            "archive_sha256": version.archive_sha256 or "",
            "environment_digest": version.environment_digest or "",
            "suite_digest": version.suite_digest or "",
            "public_suite_digest": public_suite_digest,
        },
        "sample": {
            "checked": top_checked,
            "total": top_total,
        },
        "static_checks": static_checks,
        "certification_checks": certification_checks,
        "checks": [*static_checks, *certification_checks],
        "failure": failure_payload,
        "stripped_files": list(report.get("stripped_files") or []),
        "warnings": list(report.get("warnings") or []),
        "features": {
            "private_registry": bool(features.get("private_registry", False)),
            "community_hub": bool(features.get("community_hub", False)),
        },
    }


class EnvHubPullRequestSerializer(serializers.Serializer):
    version = serializers.CharField(required=False, allow_blank=True, max_length=32)


class EnvHubForkRequestSerializer(serializers.Serializer):
    version = serializers.CharField(required=False, allow_blank=True, max_length=32)
    handle = serializers.CharField(required=False, allow_blank=True, max_length=40)
    name = serializers.CharField(required=False, allow_blank=True, max_length=40)
    title = serializers.CharField(required=False, allow_blank=True, max_length=120)


class EnvHubReviewRequestSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(
        choices=tuple(item.value for item in EnvHubReviewDecision)
    )
    note = serializers.CharField(
        required=False, allow_blank=True, default="", max_length=2000
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        decision = EnvHubReviewDecision(attrs["decision"])
        note = (attrs.get("note") or "").strip()
        if decision is EnvHubReviewDecision.REJECT and not note:
            raise serializers.ValidationError(
                {"note": "A non-empty note is required when rejecting a submission."}
            )
        attrs["note"] = note
        return attrs


class EnvHubModerateRequestSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=tuple(action.value for action in EnvHubModerationAction)
    )
    version = serializers.CharField(required=False, allow_blank=True, max_length=32)
    category = serializers.CharField(required=False, allow_blank=True, max_length=64)
    note = serializers.CharField(required=False, allow_blank=True, max_length=2000)
    reason = serializers.CharField(required=False, allow_blank=True, max_length=2000)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        action = EnvHubModerationAction(attrs["action"])
        raw_category = (attrs.get("category") or "").strip()
        raw_note = (attrs.get("note") or "").strip()
        raw_reason = (attrs.get("reason") or "").strip()

        if action in (EnvHubModerationAction.YANK, EnvHubModerationAction.UNLIST):
            if len(raw_reason) > 280:
                raise serializers.ValidationError(
                    {"reason": "Ensure this field has no more than 280 characters."}
                )
            return attrs

        if action in (
            EnvHubModerationAction.QUARANTINE,
            EnvHubModerationAction.REMOVE,
            EnvHubModerationAction.REPORT,
        ):
            if raw_category not in blocklist.CATEGORIES:
                allowed = ", ".join(blocklist.CATEGORIES)
                raise serializers.ValidationError(
                    {"category": f"category must be one of: {allowed}."}
                )

        if action is EnvHubModerationAction.REMOVE and not (raw_note or raw_reason):
            raise serializers.ValidationError(
                {"note": "A non-empty note is required to remove an entry."}
            )

        attrs["category"] = raw_category
        attrs["note"] = raw_note
        attrs["reason"] = raw_reason
        return attrs


class EnvHubPublisherClaimRequestSerializer(serializers.Serializer):
    handle = serializers.CharField(max_length=40)
    display_name = serializers.CharField(max_length=60)
    kind = serializers.ChoiceField(
        choices=(Publisher.Kind.ORGANIZATION.value,),
        required=False,
        default=Publisher.Kind.ORGANIZATION.value,
    )


def serialize_pull_result(result: Any) -> dict[str, Any]:
    """Serialize a `PullResult` with 10-minute presigned URLs and digests."""
    version = result.version
    entry = version.entry
    publisher = entry.publisher
    return {
        "ref": f"@{publisher.handle}/{entry.name}",
        "handle": publisher.handle,
        "name": entry.name,
        "version": version.version,
        "expires_in": int(result.expires_in),
        "expires_at": _format_datetime(result.expires_at),
        "yanked": bool(result.yanked),
        "yanked_reason": result.yanked_reason,
        "warning": result.warning,
        "urls": {
            "environment": result.environment_url,
            "suite": result.suite_url,
        },
        "digests": {
            "environment_digest": result.environment_digest,
            "suite_digest": result.suite_digest,
            "package_digest": result.package_digest,
            "archive_sha256": result.archive_sha256,
        },
    }


def serialize_fork_result(
    version: EnvHubVersion,
    *,
    created: bool,
) -> dict[str, Any]:
    """Serialize a forked private Environment Hub version and its registered release ids."""
    entry = version.entry
    publisher = entry.publisher
    parent = version.parent_version if version.parent_version_id is not None else None
    forked_from: dict[str, str] | None = None
    if parent is not None:
        parent_entry = parent.entry
        parent_publisher = parent_entry.publisher
        forked_from = {
            "ref": f"@{parent_publisher.handle}/{parent_entry.name}",
            "version": parent.version,
            "package_digest": parent.package_digest or "",
        }

    public_suite = (
        version.public_suite_release
        if version.public_suite_release_id is not None
        else None
    )
    return {
        "created": bool(created),
        "entry_id": str(entry.id),
        "version_id": str(version.id),
        "ref": f"@{publisher.handle}/{entry.name}",
        "handle": publisher.handle,
        "name": entry.name,
        "version": version.version,
        "title": entry.title,
        "visibility": str(entry.visibility),
        "parent_version_id": (
            str(version.parent_version_id) if version.parent_version_id else None
        ),
        "forked_from": forked_from,
        "environment_release_id": (
            str(version.environment_release_id)
            if version.environment_release_id
            else None
        ),
        "suite_release_id": (
            str(version.suite_release_id) if version.suite_release_id else None
        ),
        "public_suite_release_id": (
            str(version.public_suite_release_id)
            if version.public_suite_release_id
            else None
        ),
        "digests": {
            "environment_digest": version.environment_digest or "",
            "suite_digest": version.suite_digest or "",
            "public_suite_digest": (
                public_suite.digest
                if public_suite is not None and not public_suite.deleted
                else ""
            ),
        },
    }


def serialize_review_result(
    version: EnvHubVersion,
    *,
    decision: EnvHubReviewDecision,
) -> dict[str, Any]:
    """Serialize the result of a maintainer community review decision."""
    entry = version.entry
    publisher = entry.publisher
    return {
        "id": str(version.id),
        "ref": f"@{publisher.handle}/{entry.name}",
        "handle": publisher.handle,
        "name": entry.name,
        "version": version.version,
        "decision": decision.value,
        "review_status": str(version.review_status),
        "reviewed_at": (
            _format_datetime(version.reviewed_at)
            if version.reviewed_at is not None
            else None
        ),
        "review_note": version.review_note or "",
        "published_at": (
            _format_datetime(version.published_at)
            if version.published_at is not None
            else None
        ),
        "entry_status": str(entry.status),
    }


def serialize_moderation_result(
    *,
    action: EnvHubModerationAction,
    entry: EnvHubEntry,
    version: EnvHubVersion | None,
    latest_version: EnvHubVersion | None,
    category: str | None = None,
    blocked_digests: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Serialize the outcome of a moderation or report action without exposing private notes."""
    publisher = entry.publisher
    payload: dict[str, Any] = {
        "action": action.value,
        "ref": f"@{publisher.handle}/{entry.name}",
        "handle": publisher.handle,
        "name": entry.name,
        "status": str(entry.status),
        "version": version.version if version is not None else None,
        "yanked_at": (
            _format_datetime(version.yanked_at)
            if version is not None and version.yanked_at is not None
            else None
        ),
        "yanked_reason": (version.yanked_reason or "" if version is not None else ""),
        "latest_version": (
            latest_version.version if latest_version is not None else None
        ),
    }
    if category is not None:
        payload["category"] = category
    if blocked_digests is not None:
        payload["blocked_digests"] = list(blocked_digests)
    return payload


def serialize_claimed_publisher(publisher: Publisher) -> dict[str, Any]:
    """Serialize a newly claimed organization publisher for the Environment Hub."""
    return {
        "id": str(publisher.pk),
        "handle": publisher.handle,
        "display_name": publisher.display_name,
        "kind": str(publisher.kind),
        "tier": str(publisher.tier),
        "organization_id": (
            str(publisher.owner_org_id) if publisher.owner_org_id else None
        ),
        "public_profile_notice": (
            "Your organization handle and display name are publicly readable."
        ),
    }


class EnvHubSubmissionUploadSerializer(serializers.Serializer):
    file = serializers.FileField(help_text="Environment Hub package tar.gz archive.")
    visibility = serializers.ChoiceField(
        choices=EnvHubVisibility.values,
        required=False,
        default=EnvHubVisibility.PRIVATE.value,
    )
    ref = serializers.CharField(required=False, allow_blank=True, max_length=120)
    package_digest = serializers.CharField(
        required=False, allow_blank=True, max_length=71
    )
    archive_sha256 = serializers.CharField(
        required=False, allow_blank=True, max_length=71
    )


class EnvHubSubmissionResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    version = serializers.CharField()
    visibility = serializers.ChoiceField(choices=EnvHubVisibility.values)
    packaging_kind = serializers.ChoiceField(choices=EnvHubPackaging.values)
    runtime_kind = serializers.CharField()
    package_digest = serializers.CharField()
    archive_sha256 = serializers.CharField()
    certification_status = serializers.ChoiceField(choices=EnvHubCertification.values)
    parent_version_id = serializers.UUIDField(allow_null=True)
    checks = EnvHubStaticCheckSerializer(many=True)
    stripped_files = serializers.ListField(child=serializers.CharField())
    warnings = serializers.ListField(child=serializers.CharField())
    created_at = serializers.CharField(allow_null=True)


class EnvHubForbiddenErrorSerializer(ViewerReadOnlyErrorSerializer):
    """403 response for a Viewer role refusal or publisher authorization refusal."""

    code = serializers.CharField(  # type: ignore[assignment]
        required=False, allow_blank=True, allow_null=True
    )
    detail = serializers.CharField(required=False, allow_blank=True, allow_null=True)


class EnvHubSubmissionCheckSerializer(serializers.Serializer):
    id = serializers.CharField()
    group = serializers.ChoiceField(
        choices=tuple(group.value for group in SubmissionCheckGroup)
    )
    label = serializers.CharField()  # type: ignore[assignment]
    status = serializers.ChoiceField(
        choices=tuple(item.value for item in SubmissionCheckStatus)
    )
    code = serializers.CharField(allow_blank=True)
    detail = serializers.CharField(allow_blank=True)
    reason = serializers.CharField(allow_null=True, allow_blank=True)
    fix = serializers.CharField(allow_null=True, allow_blank=True)
    checked = serializers.IntegerField(allow_null=True)
    total = serializers.IntegerField(allow_null=True)
    not_checked_count = serializers.IntegerField(allow_null=True)


class EnvHubSubmissionDigestsSerializer(serializers.Serializer):
    package_digest = serializers.CharField(allow_blank=True)
    archive_sha256 = serializers.CharField(allow_blank=True)
    environment_digest = serializers.CharField(allow_blank=True)
    suite_digest = serializers.CharField(allow_blank=True)
    public_suite_digest = serializers.CharField(allow_blank=True)


class EnvHubSubmissionSampleSerializer(serializers.Serializer):
    checked = serializers.IntegerField(allow_null=True)
    total = serializers.IntegerField(allow_null=True)


class EnvHubSubmissionFailureSerializer(serializers.Serializer):
    code = serializers.CharField(allow_blank=True)
    reason = serializers.CharField(allow_blank=True)
    fix = serializers.CharField(allow_blank=True)


class EnvHubFeatureFlagsSerializer(serializers.Serializer):
    private_registry = serializers.BooleanField()
    community_hub = serializers.BooleanField()


class EnvHubSubmissionStatusResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    summary = serializers.CharField(allow_blank=True)
    version = serializers.CharField()
    visibility = serializers.ChoiceField(choices=EnvHubVisibility.values)
    entry_status = serializers.ChoiceField(choices=EnvHubEntryStatus.values)
    packaging_kind = serializers.ChoiceField(choices=EnvHubPackaging.values)
    runtime_kind = serializers.CharField(allow_blank=True)
    certification_status = serializers.ChoiceField(choices=EnvHubCertification.values)
    certified_at = serializers.CharField(allow_null=True)
    published_at = serializers.CharField(allow_null=True)
    yanked_at = serializers.CharField(allow_null=True)
    yanked_reason = serializers.CharField(allow_blank=True)
    created_at = serializers.CharField(allow_null=True)
    review_status = serializers.ChoiceField(choices=EnvHubReviewStatus.values)
    reviewed_at = serializers.CharField(allow_null=True)
    review_note = serializers.CharField(allow_blank=True)
    can_review = serializers.BooleanField()
    can_moderate = serializers.BooleanField()
    moderation_category = serializers.CharField(allow_blank=True)
    license_spdx = serializers.CharField(allow_blank=True)
    license_notice = serializers.CharField(allow_blank=True)
    data_licenses = serializers.ListField(
        child=serializers.DictField(child=JsonValueField())
    )
    answer_exposure = serializers.ChoiceField(choices=EnvHubAnswerExposure.values)
    parent_version_id = serializers.UUIDField(allow_null=True)
    digests = EnvHubSubmissionDigestsSerializer()
    sample = EnvHubSubmissionSampleSerializer()
    static_checks = EnvHubSubmissionCheckSerializer(many=True)
    certification_checks = EnvHubSubmissionCheckSerializer(many=True)
    checks = EnvHubSubmissionCheckSerializer(many=True)
    failure = EnvHubSubmissionFailureSerializer(allow_null=True)
    stripped_files = serializers.ListField(child=serializers.CharField())
    warnings = serializers.ListField(child=serializers.CharField())
    features = EnvHubFeatureFlagsSerializer()


class EnvHubPullUrlsSerializer(serializers.Serializer):
    environment = serializers.CharField()
    suite = serializers.CharField()


class EnvHubPullDigestsSerializer(serializers.Serializer):
    environment_digest = serializers.CharField(allow_blank=True)
    suite_digest = serializers.CharField(allow_blank=True)
    package_digest = serializers.CharField(allow_blank=True)
    archive_sha256 = serializers.CharField(allow_blank=True)


class EnvHubPullResponseSerializer(serializers.Serializer):
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    version = serializers.CharField()
    expires_in = serializers.IntegerField()
    expires_at = serializers.CharField()
    yanked = serializers.BooleanField()
    yanked_reason = serializers.CharField(allow_blank=True)
    warning = serializers.CharField(allow_null=True, allow_blank=True)
    urls = EnvHubPullUrlsSerializer()
    digests = EnvHubPullDigestsSerializer()


class EnvHubForkedFromSerializer(serializers.Serializer):
    ref = serializers.CharField()
    version = serializers.CharField()
    package_digest = serializers.CharField(allow_blank=True)


class EnvHubForkDigestsSerializer(serializers.Serializer):
    environment_digest = serializers.CharField(allow_blank=True)
    suite_digest = serializers.CharField(allow_blank=True)
    public_suite_digest = serializers.CharField(allow_blank=True)


class EnvHubForkResponseSerializer(serializers.Serializer):
    created = serializers.BooleanField()
    entry_id = serializers.UUIDField()
    version_id = serializers.UUIDField()
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    version = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    visibility = serializers.ChoiceField(choices=EnvHubVisibility.values)
    parent_version_id = serializers.UUIDField(allow_null=True)
    forked_from = EnvHubForkedFromSerializer(allow_null=True)
    environment_release_id = serializers.UUIDField(allow_null=True)
    suite_release_id = serializers.UUIDField(allow_null=True)
    public_suite_release_id = serializers.UUIDField(allow_null=True)
    digests = EnvHubForkDigestsSerializer()


class EnvHubReviewResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    version = serializers.CharField()
    decision = serializers.ChoiceField(
        choices=tuple(item.value for item in EnvHubReviewDecision)
    )
    review_status = serializers.ChoiceField(choices=EnvHubReviewStatus.values)
    reviewed_at = serializers.CharField(allow_null=True)
    review_note = serializers.CharField(allow_blank=True)
    published_at = serializers.CharField(allow_null=True)
    entry_status = serializers.ChoiceField(choices=EnvHubEntryStatus.values)


class EnvHubModerationResponseSerializer(serializers.Serializer):
    action = serializers.ChoiceField(
        choices=tuple(item.value for item in EnvHubModerationAction)
    )
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    status = serializers.ChoiceField(choices=EnvHubEntryStatus.values)
    version = serializers.CharField(allow_null=True)
    yanked_at = serializers.CharField(allow_null=True)
    yanked_reason = serializers.CharField(allow_blank=True)
    latest_version = serializers.CharField(allow_null=True)
    category = serializers.CharField(required=False, allow_blank=True, allow_null=True)
    blocked_digests = serializers.ListField(
        child=serializers.CharField(), required=False
    )


class EnvHubPublisherClaimResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    handle = serializers.CharField()
    display_name = serializers.CharField()
    kind = serializers.ChoiceField(choices=Publisher.Kind.values)
    tier = serializers.ChoiceField(choices=Publisher.Tier.values)
    organization_id = serializers.UUIDField(allow_null=True)
    public_profile_notice = serializers.CharField()


class EnvHubCatalogLicenseSerializer(serializers.Serializer):
    scope = serializers.ChoiceField(
        choices=tuple(item.value for item in CatalogLicenseScope)
    )
    spdx = serializers.CharField(allow_blank=True)
    holder = serializers.CharField(allow_blank=True)
    source_url = serializers.CharField(allow_blank=True)
    attribution = serializers.CharField(allow_blank=True)


class EnvHubCatalogSplitCountsSerializer(serializers.Serializer):
    train = serializers.IntegerField(required=False)
    test = serializers.IntegerField(required=False)


class EnvHubCatalogCertificationSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=EnvHubCertification.values)
    certified_at = serializers.CharField(allow_null=True)


class EnvHubCatalogWithheldSerializer(serializers.Serializer):
    test_tasks = serializers.IntegerField()
    kinds = serializers.ListField(child=serializers.CharField())


class EnvHubCatalogDigestsSerializer(serializers.Serializer):
    package_digest = serializers.CharField(allow_blank=True)
    environment_digest = serializers.CharField(allow_blank=True)
    suite_digest = serializers.CharField(allow_blank=True)


class EnvHubCatalogLinksSerializer(serializers.Serializer):
    page = serializers.CharField()
    open_in_app = serializers.CharField(allow_blank=True)
    upstream = serializers.CharField(required=False, allow_blank=True)


class EnvHubPublicTaskCardSerializer(serializers.Serializer):
    id = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    split = serializers.ChoiceField(choices=(PreviewSplit.TRAIN.value,))
    instruction = serializers.CharField(allow_blank=True)
    category = serializers.CharField(allow_blank=True)
    modalities = serializers.ListField(child=serializers.CharField())
    tools = serializers.ListField(child=serializers.CharField())


class EnvHubPublicPreviewSerializer(serializers.Serializer):
    tasks = EnvHubPublicTaskCardSerializer(many=True)


class EnvHubPublicEvalCardSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    model_label = serializers.CharField()
    mean = serializers.FloatField(allow_null=True)
    ci95_low = serializers.FloatField(allow_null=True)
    ci95_high = serializers.FloatField(allow_null=True)
    delta = serializers.FloatField(allow_null=True)
    delta_low = serializers.FloatField(allow_null=True)
    delta_high = serializers.FloatField(allow_null=True)
    graded = serializers.IntegerField()
    planned = serializers.IntegerField()
    published_at = serializers.CharField(allow_null=True)
    document = serializers.DictField(child=JsonValueField())


class EnvHubPublicReplaySerializer(serializers.Serializer):
    id = serializers.UUIDField()
    task_id = serializers.CharField()
    outcome = serializers.CharField()
    reward = serializers.FloatField(allow_null=True)
    published_at = serializers.CharField(allow_null=True)
    document = serializers.DictField(child=JsonValueField())


class EnvHubCatalogEntrySerializer(serializers.Serializer):
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    ors_name = serializers.CharField(allow_null=True)
    title = serializers.CharField(allow_blank=True)
    summary = serializers.CharField(allow_blank=True)
    tier = serializers.ChoiceField(choices=tuple(item.value for item in CatalogTier))
    group = serializers.ChoiceField(choices=tuple(item.value for item in CatalogGroup))
    status = serializers.ChoiceField(
        choices=tuple(item.value for item in CatalogEntryStatus)
    )
    version = serializers.CharField()
    packaging = serializers.ChoiceField(choices=EnvHubPackaging.values)
    runtime = serializers.CharField(allow_blank=True)
    domain = serializers.CharField(allow_blank=True)
    modalities = serializers.ListField(child=serializers.CharField())
    licenses = EnvHubCatalogLicenseSerializer(many=True)
    notice = serializers.CharField(allow_blank=True)
    hosting = serializers.ChoiceField(
        choices=tuple(item.value for item in CatalogHosting)
    )
    data_source = serializers.ChoiceField(
        choices=tuple(item.value for item in CatalogDataSource)
    )
    task_count = serializers.IntegerField(allow_null=True)
    upstream_task_count = serializers.IntegerField(allow_null=True)
    split_counts = EnvHubCatalogSplitCountsSerializer()
    certification = EnvHubCatalogCertificationSerializer()
    answer_exposure = serializers.ChoiceField(choices=EnvHubAnswerExposure.values)
    withheld = EnvHubCatalogWithheldSerializer()
    digests = EnvHubCatalogDigestsSerializer()
    forked_from = EnvHubForkedFromSerializer(allow_null=True)
    preview = EnvHubPublicPreviewSerializer()
    eval_cards = EnvHubPublicEvalCardSerializer(many=True)
    replays = EnvHubPublicReplaySerializer(many=True)
    links = EnvHubCatalogLinksSerializer()


class EnvHubPublicCatalogFacetsSerializer(serializers.Serializer):
    domain = serializers.DictField(child=serializers.IntegerField())
    modality = serializers.DictField(child=serializers.IntegerField())
    source = serializers.DictField(  # type: ignore[assignment]
        child=serializers.IntegerField()
    )
    license = serializers.DictField(child=serializers.IntegerField())
    certified = serializers.DictField(child=serializers.IntegerField())


class EnvHubPublicEnvironmentListResponseSerializer(serializers.Serializer):
    schema = serializers.CharField()
    generated_at = serializers.CharField()
    entries = EnvHubCatalogEntrySerializer(many=True)
    total = serializers.IntegerField()
    page = serializers.IntegerField()
    page_size = serializers.IntegerField()
    facets = EnvHubPublicCatalogFacetsSerializer()


class EnvHubPublicVersionSummarySerializer(serializers.Serializer):
    version = serializers.CharField()
    published_at = serializers.CharField(allow_null=True)
    yanked_at = serializers.CharField(allow_null=True)
    yanked_reason = serializers.CharField(allow_blank=True)
    is_latest = serializers.BooleanField()
    certification = EnvHubCatalogCertificationSerializer()
    digests = EnvHubCatalogDigestsSerializer()


class EnvHubPublicForkEntrySerializer(serializers.Serializer):
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    version = serializers.CharField()
    title = serializers.CharField(allow_blank=True)
    package_digest = serializers.CharField(allow_blank=True)


class EnvHubPublicForkGraphSerializer(serializers.Serializer):
    parent = EnvHubForkedFromSerializer(allow_null=True)
    forks = EnvHubPublicForkEntrySerializer(many=True)


class EnvHubPublicEnvironmentDetailResponseSerializer(serializers.Serializer):
    schema = serializers.CharField()
    entry = EnvHubCatalogEntrySerializer()
    versions = EnvHubPublicVersionSummarySerializer(many=True)
    fork_graph = EnvHubPublicForkGraphSerializer()
    eval_cards = EnvHubPublicEvalCardSerializer(many=True)


class EnvHubPublicWithheldSummarySerializer(serializers.Serializer):
    test_tasks = serializers.IntegerField()
    kinds = serializers.ListField(child=serializers.CharField())
    answer_exposure = serializers.ChoiceField(choices=EnvHubAnswerExposure.values)


class EnvHubPublicEnvironmentTasksResponseSerializer(serializers.Serializer):
    schema = serializers.CharField()
    ref = serializers.CharField()
    version = serializers.CharField()
    tasks = EnvHubPublicTaskCardSerializer(many=True)
    withheld = EnvHubPublicWithheldSummarySerializer()


class EnvHubPublicEnvironmentReplaysResponseSerializer(serializers.Serializer):
    schema = serializers.CharField()
    ref = serializers.CharField()
    version = serializers.CharField()
    replay = EnvHubPublicReplaySerializer(required=False)
    replays = EnvHubPublicReplaySerializer(many=True, required=False)


class EnvHubPublicNoticeGoneResponseSerializer(serializers.Serializer):
    schema = serializers.CharField()
    status = serializers.ChoiceField(choices=EnvHubEntryStatus.values)
    category = serializers.CharField()
    ref = serializers.CharField()
    handle = serializers.CharField()
    name = serializers.CharField()
    notice = EnvHubCatalogEntrySerializer()


def serialize_submission(
    version: EnvHubVersion,
    *,
    checks: Sequence[Mapping[str, Any]] | None = None,
    stripped_files: Sequence[str] | None = None,
    warnings: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Serialize an admitted EnvHubVersion submission without exposing internal storage keys."""
    entry = version.entry
    publisher = entry.publisher
    report = (
        version.certification_report
        if isinstance(version.certification_report, Mapping)
        else {}
    )
    resolved_checks = (
        [dict(item) for item in checks]
        if checks is not None
        else list(report.get("static_checks") or [])
    )
    resolved_stripped = (
        list(stripped_files)
        if stripped_files is not None
        else list(report.get("stripped_files") or [])
    )
    resolved_warnings = (
        list(warnings) if warnings is not None else list(report.get("warnings") or [])
    )
    payload = {
        "id": version.id,
        "ref": f"@{publisher.handle}/{entry.name}",
        "handle": publisher.handle,
        "name": entry.name,
        "version": version.version,
        "visibility": str(entry.visibility),
        "packaging_kind": str(version.packaging_kind),
        "runtime_kind": version.runtime_kind,
        "package_digest": version.package_digest or "",
        "archive_sha256": version.archive_sha256 or "",
        "certification_status": str(version.certification_status),
        "parent_version_id": version.parent_version_id,
        "checks": resolved_checks,
        "stripped_files": resolved_stripped,
        "warnings": resolved_warnings,
        "created_at": (
            _format_datetime(version.created_at)
            if version.created_at is not None
            else None
        ),
    }
    return EnvHubSubmissionResponseSerializer(payload).data


__all__ = [
    "CATALOG_SCHEMA_ID",
    "CATALOG_SCHEMA_PATH",
    "CatalogCertification",
    "CatalogDataSource",
    "CatalogDigests",
    "CatalogDocument",
    "CatalogEntry",
    "CatalogEntryStatus",
    "CatalogForkedFrom",
    "CatalogGroup",
    "CatalogHosting",
    "CatalogLicense",
    "CatalogLicenseScope",
    "CatalogLinks",
    "CatalogSplitCounts",
    "CatalogTier",
    "CatalogValidationError",
    "CatalogWithheld",
    "DEFAULT_APP_BASE_URL",
    "EnvHubCatalogCertificationSerializer",
    "EnvHubCatalogDigestsSerializer",
    "EnvHubCatalogEntrySerializer",
    "EnvHubCatalogLicenseSerializer",
    "EnvHubCatalogLinksSerializer",
    "EnvHubCatalogSplitCountsSerializer",
    "EnvHubCatalogWithheldSerializer",
    "EnvHubFeatureFlagsSerializer",
    "EnvHubForbiddenErrorSerializer",
    "EnvHubForkDigestsSerializer",
    "EnvHubForkRequestSerializer",
    "EnvHubForkResponseSerializer",
    "EnvHubForkedFromSerializer",
    "EnvHubModerateRequestSerializer",
    "EnvHubModerationAction",
    "EnvHubModerationResponseSerializer",
    "EnvHubPublicCatalogFacetsSerializer",
    "EnvHubPublicEnvironmentDetailResponseSerializer",
    "EnvHubPublicEnvironmentListResponseSerializer",
    "EnvHubPublicEnvironmentReplaysResponseSerializer",
    "EnvHubPublicEnvironmentTasksResponseSerializer",
    "EnvHubPublicEvalCardSerializer",
    "EnvHubPublicForkEntrySerializer",
    "EnvHubPublicForkGraphSerializer",
    "EnvHubPublicNoticeGoneResponseSerializer",
    "EnvHubPublicPreviewSerializer",
    "EnvHubPublicReplaySerializer",
    "EnvHubPublicTaskCardSerializer",
    "EnvHubPublicVersionSummarySerializer",
    "EnvHubPublicWithheldSummarySerializer",
    "EnvHubPublisherClaimRequestSerializer",
    "EnvHubPublisherClaimResponseSerializer",
    "EnvHubPullDigestsSerializer",
    "EnvHubPullRequestSerializer",
    "EnvHubPullResponseSerializer",
    "EnvHubPullUrlsSerializer",
    "EnvHubReviewDecision",
    "EnvHubReviewRequestSerializer",
    "EnvHubReviewResponseSerializer",
    "EnvHubStaticCheckSerializer",
    "EnvHubSubmissionCheckSerializer",
    "EnvHubSubmissionDigestsSerializer",
    "EnvHubSubmissionFailureSerializer",
    "EnvHubSubmissionResponseSerializer",
    "EnvHubSubmissionSampleSerializer",
    "EnvHubSubmissionStatusResponseSerializer",
    "EnvHubSubmissionUploadSerializer",
    "SubmissionCheckGroup",
    "SubmissionCheckStatus",
    "derive_suite_data_source",
    "load_catalog_schema",
    "manifest_sources_for_releases",
    "serialize_catalog",
    "serialize_catalog_entry",
    "serialize_claimed_publisher",
    "serialize_eval_card",
    "serialize_fork_result",
    "serialize_moderation_result",
    "serialize_notice_entry",
    "serialize_pull_result",
    "serialize_replay",
    "serialize_review_result",
    "serialize_submission",
    "serialize_submission_status",
    "validate_catalog_document",
    "validate_catalog_entry",
    "withheld_summary_for_version",
]
