"""Catalog synchronization for upstream RL environment pins under `@upstream`."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection, Mapping
from types import MappingProxyType

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from omega_hub import conf as omega_hub_conf
from omega_hub.models import Publisher
from omega_hub.services.refs import semver_key
from simulate.models.env_hub import (
    EnvHubAnswerExposure,
    EnvHubCertification,
    EnvHubEntry,
    EnvHubEntryStatus,
    EnvHubPackaging,
    EnvHubVersion,
    EnvHubVisibility,
)
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
)
from simulate.services.env_hub.importers.tiers import (
    classify_tier,
    normalize_spdx,
    upstream_import_enabled,
)
from simulate.services.env_hub.licenses import LicenseHosting
from simulate.services.env_hub.publishing import (
    EnvHubPublishError,
    PublishErrorCode,
    publish_version,
    yank_hub_version,
)
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles

UPSTREAM_PUBLISHER_HANDLE = "upstream"
UPSTREAM_PUBLISHER_DISPLAY_NAME = "Upstream Mirrors"
UPSTREAM_PUBLISHER_WEBSITE = "https://futureagi.com"
UPSTREAM_OWNER_ORG_NAME = "Future AGI (Upstream Mirrors)"
UPSTREAM_IMPORTER_USER_EMAIL = "upstream-importer@system.futureagi.invalid"

_HUB_NAME_RE = re.compile(r"^[a-z][a-z0-9-]{2,39}\Z")
_SLUG_SEP_RE = re.compile(r"[^a-z0-9]+")
_POINTER_VERSION_RE = re.compile(r"^0\.([1-9][0-9]*)\.0\Z")
_MAX_SLUG_LEN = 40
_HASH_SUFFIX_LEN = 6
_SPLIT_KEYS = ("train", "test")

_PACKAGING_BY_ECOSYSTEM: Mapping[Ecosystem, tuple[EnvHubPackaging, str]] = (
    MappingProxyType(
        {
            Ecosystem.HARBOR: (EnvHubPackaging.HARBOR, "harbor"),
            Ecosystem.MIMO: (EnvHubPackaging.PYTHON_WHEEL, "mimo"),
            Ecosystem.NEMO_GYM: (EnvHubPackaging.PYTHON_WHEEL, "nemo_gym"),
            Ecosystem.VERIFIERS: (EnvHubPackaging.PYTHON_WHEEL, "verifiers"),
            Ecosystem.SKYRL_VERL: (EnvHubPackaging.CORPUS, "skyrl_verl"),
        }
    )
)


def _resolve_upstream_owner_org(owner_org: Organization | None) -> Organization:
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
        name=UPSTREAM_OWNER_ORG_NAME,
        defaults={"display_name": UPSTREAM_PUBLISHER_DISPLAY_NAME},
    )
    return org


@transaction.atomic
def ensure_upstream_publisher(owner_org: Organization | None = None) -> Publisher:
    """Idempotently return the `@upstream` publisher at `Publisher.Tier.VERIFIED`."""
    existing = (
        Publisher.all_objects.select_for_update()
        .filter(handle=UPSTREAM_PUBLISHER_HANDLE)
        .first()
    )
    if existing is not None:
        if (
            existing.deleted
            or existing.is_erased
            or existing.is_suspended
            or existing.tier != Publisher.Tier.VERIFIED
        ):
            raise UpstreamIndexError(
                UpstreamErrorCode.PIN_CONFLICT,
                f"Upstream publisher @{UPSTREAM_PUBLISHER_HANDLE} is inactive or not VERIFIED.",
                status_code=409,
            )
        return existing

    resolved_org = _resolve_upstream_owner_org(owner_org)
    return Publisher.objects.create(
        handle=UPSTREAM_PUBLISHER_HANDLE,
        kind=Publisher.Kind.ORGANIZATION,
        owner_org=resolved_org,
        display_name=UPSTREAM_PUBLISHER_DISPLAY_NAME,
        tier=Publisher.Tier.VERIFIED,
        verified_at=timezone.now(),
        website=UPSTREAM_PUBLISHER_WEBSITE,
        bio="Pinned external RL environment mirrors indexed by Future AGI.",
    )


@transaction.atomic
def ensure_upstream_service_actor(publisher: Publisher) -> User:
    """Idempotently return the dedicated service-account admin user for `@upstream`.

    Never selects a human organization admin and never touches non-existent
    ``first_name``/``last_name`` fields (``accounts.User`` uses ``name``).
    """
    owner_org = publisher.owner_org
    if owner_org is None:
        raise UpstreamIndexError(
            UpstreamErrorCode.FETCH_DENIED,
            f"Upstream publisher @{publisher.handle} is missing an owner_org.",
            status_code=503,
        )

    actor_user, _ = User.objects.get_or_create(
        email=UPSTREAM_IMPORTER_USER_EMAIL,
        defaults={
            "name": "Upstream Importer",
            "is_active": True,
        },
    )
    if not actor_user.is_active:
        actor_user.is_active = True
        actor_user.save(update_fields=["is_active"])

    membership, created = OrganizationMembership.no_workspace_objects.get_or_create(
        user=actor_user,
        organization=owner_org,
        defaults={
            "role": OrganizationRoles.ADMIN,
            "level": Level.ADMIN,
            "is_active": True,
        },
    )
    if not created and (
        not membership.is_active
        or membership.role != OrganizationRoles.ADMIN
        or membership.level != Level.ADMIN
    ):
        membership.role = OrganizationRoles.ADMIN
        membership.level = Level.ADMIN
        membership.is_active = True
        membership.save(update_fields=["role", "level", "is_active", "updated_at"])

    return actor_user


def make_upstream_slug(
    ecosystem: Ecosystem | str,
    repo: str,
    *,
    subpath: str = "",
    existing_slugs: Collection[str] | None = None,
) -> str:
    """Build a valid `<=40` char Env Hub slug (`<eco>-<slug>`, 6-hex suffix on truncation/collision)."""
    eco_val = ecosystem.value if isinstance(ecosystem, Ecosystem) else str(ecosystem)
    eco_prefix = _SLUG_SEP_RE.sub("-", eco_val.lower()).strip("-")
    if not eco_prefix or not eco_prefix[0].isalpha():
        eco_prefix = f"env-{eco_prefix}".rstrip("-")

    raw_body = f"{repo}-{subpath}" if subpath else repo
    body = _SLUG_SEP_RE.sub("-", raw_body.lower()).strip("-")
    candidate = f"{eco_prefix}-{body}" if body else eco_prefix

    taken = set(existing_slugs) if existing_slugs else set()
    if (
        len(candidate) <= _MAX_SLUG_LEN
        and _HUB_NAME_RE.fullmatch(candidate)
        and candidate not in taken
    ):
        return candidate

    identity = f"{eco_val}:{repo}#{subpath}" if subpath else f"{eco_val}:{repo}"
    digest_full = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    suffix = digest_full[:_HASH_SUFFIX_LEN]
    max_base = _MAX_SLUG_LEN - 1 - _HASH_SUFFIX_LEN
    base = candidate[:max_base].rstrip("-") or eco_prefix[:max_base].rstrip("-")
    hashed = f"{base}-{suffix}"

    if hashed not in taken and _HUB_NAME_RE.fullmatch(hashed):
        return hashed

    for width in (8, 10):
        alt_suffix = digest_full[:width]
        alt_base = candidate[: _MAX_SLUG_LEN - 1 - width].rstrip("-") or eco_prefix
        alt = f"{alt_base}-{alt_suffix}"
        if alt not in taken and _HUB_NAME_RE.fullmatch(alt):
            return alt

    raise UpstreamIndexError(
        UpstreamErrorCode.PIN_CONFLICT,
        f"Unable to allocate unique Env Hub slug for {identity!r}.",
        status_code=409,
    )


def _next_pointer_version(entry: EnvHubEntry) -> str:
    existing_versions = EnvHubVersion.all_objects.filter(entry=entry).values_list(
        "version", flat=True
    )
    max_minor = 0
    for version_str in existing_versions:
        match = _POINTER_VERSION_RE.fullmatch(version_str)
        if match:
            max_minor = max(max_minor, int(match.group(1)))
    return f"0.{max_minor + 1}.0"


def _extract_split_counts(probe: UpstreamProbe) -> tuple[dict[str, int], int | None]:
    clean_splits: dict[str, int] = {}
    total = 0
    has_any = False
    for key, raw_value in probe.split_counts.items():
        if isinstance(raw_value, bool) or not isinstance(raw_value, int) or raw_value < 0:
            continue
        has_any = True
        total += raw_value
        if key in _SPLIT_KEYS:
            clean_splits[key] = raw_value
    return clean_splits, (total if has_any else None)


def _resolve_or_create_entry(
    publisher: Publisher,
    pin: EnvHubUpstreamPin,
    probe: UpstreamProbe,
) -> EnvHubEntry:
    # 1. Reuse entry already attached to any sibling pin of the same (ecosystem, repo, subpath).
    sibling_pin = (
        EnvHubUpstreamPin.no_workspace_objects.select_related(
            "sealed_version__entry", "pointer_version__entry"
        )
        .filter(
            ecosystem=pin.ecosystem,
            repo=pin.repo,
            subpath=pin.subpath,
        )
        .filter(Q(sealed_version__isnull=False) | Q(pointer_version__isnull=False))
        .order_by("-created_at", "-id")
        .first()
    )
    existing_entry: EnvHubEntry | None = None
    if sibling_pin is not None:
        linked_version = sibling_pin.sealed_version or sibling_pin.pointer_version
        if linked_version is not None and linked_version.entry_id is not None:
            existing_entry = (
                EnvHubEntry.all_objects.select_for_update(of=("self",))
                .filter(pk=linked_version.entry_id, publisher=publisher)
                .first()
            )

    if existing_entry is None:
        taken_slugs: set[str] = set()
        while True:
            slug = make_upstream_slug(
                probe.ref.ecosystem,
                probe.ref.repo,
                subpath=probe.ref.subpath,
                existing_slugs=taken_slugs,
            )
            candidate = (
                EnvHubEntry.all_objects.select_for_update(of=("self",))
                .filter(publisher=publisher, name=slug)
                .first()
            )
            if candidate is None:
                break
            # Verify whether this entry already belongs to a DIFFERENT (ecosystem, repo, subpath).
            other_owner_exists = (
                EnvHubUpstreamPin.no_workspace_objects.filter(
                    Q(pointer_version__entry=candidate)
                    | Q(sealed_version__entry=candidate)
                )
                .exclude(
                    ecosystem=pin.ecosystem,
                    repo=pin.repo,
                    subpath=pin.subpath,
                )
                .exists()
            )
            if other_owner_exists:
                taken_slugs.add(slug)
                continue
            existing_entry = candidate
            break

    title = (probe.title.strip() or probe.ref.repo)[:120]
    summary = (
        probe.summary.strip()
        or f"Pinned upstream {probe.ref.ecosystem.value} environment from {probe.ref.repo}."
    )[:280]

    if existing_entry is None:
        return EnvHubEntry.objects.create(
            publisher=publisher,
            name=slug,
            visibility=EnvHubVisibility.PUBLIC,
            owner_org=None,
            owner_workspace=None,
            title=title,
            summary=summary,
            status=EnvHubEntryStatus.LISTED,
        )

    if existing_entry.deleted or existing_entry.status in (
        EnvHubEntryStatus.REMOVED,
        EnvHubEntryStatus.QUARANTINED,
    ):
        raise UpstreamIndexError(
            UpstreamErrorCode.PIN_CONFLICT,
            f"Entry '@{publisher.handle}/{existing_entry.name}' is {existing_entry.status} and cannot be synced.",
            status_code=409,
        )

    changed_fields: list[str] = []
    if probe.title.strip() and existing_entry.title != title:
        existing_entry.title = title
        changed_fields.append("title")
    if probe.summary.strip() and existing_entry.summary != summary:
        existing_entry.summary = summary
        changed_fields.append("summary")
    if changed_fields:
        existing_entry.save(update_fields=[*changed_fields, "updated_at"])
    return existing_entry


def _publish_pointer_cleanly(version: EnvHubVersion) -> EnvHubVersion:
    """Publish a pointer version solely through ``publish_version()``."""
    try:
        return publish_version(version)
    except EnvHubPublishError as exc:
        err_code = (
            UpstreamErrorCode.LICENSE_REFUSED
            if exc.code == PublishErrorCode.LICENSE_NOT_ALLOWED
            else UpstreamErrorCode.PIN_CONFLICT
        )
        raise UpstreamIndexError(
            err_code,
            f"Failed to publish pointer version {version.version}: {exc.message}",
            status_code=exc.status_code,
        ) from exc


@transaction.atomic
def upsert_pointer_version(
    pin: EnvHubUpstreamPin,
    probe: UpstreamProbe,
) -> EnvHubVersion:
    """Create or return the pointer `EnvHubVersion` (`0.<k>.0`) for an upstream pin."""
    if not upstream_import_enabled():
        raise UpstreamIndexError(
            UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
            "Upstream import is disabled (ENV_HUB_UPSTREAM_IMPORT is off).",
            status_code=503,
        )

    if probe.gated or probe.private:
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            f"Refusing to index gated or private upstream repo {probe.ref.repo!r} on the server.",
            status_code=403,
        )

    normalized_spdx = normalize_spdx(probe.card_license or pin.upstream_license_spdx)
    tier, decision = classify_tier(
        normalized_spdx,
        featured=probe.featured or pin.featured,
        gated=probe.gated,
        private=probe.private,
    )
    if decision.hosting is LicenseHosting.PRIVATE:
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            f"Proprietary licence {normalized_spdx!r} cannot be published publicly.",
            status_code=403,
        )

    locked_pin = (
        EnvHubUpstreamPin.all_objects.select_for_update(of=("self",))
        .select_related(
            "pointer_version",
            "pointer_version__entry",
            "pointer_version__entry__publisher",
        )
        .get(pk=pin.pk)
    )

    if (
        locked_pin.pointer_version is not None
        and not locked_pin.pointer_version.deleted
    ):
        existing_pointer = locked_pin.pointer_version
        if existing_pointer.published_at is None and existing_pointer.yanked_at is None:
            existing_pointer = _publish_pointer_cleanly(existing_pointer)
        if locked_pin.state == UpstreamPinState.DISCOVERED:
            locked_pin.state = UpstreamPinState.POINTER
            locked_pin.save(update_fields=["state", "updated_at"])
        pin.pointer_version = existing_pointer
        pin.state = locked_pin.state
        return existing_pointer

    publisher = ensure_upstream_publisher()
    entry = _resolve_or_create_entry(publisher, locked_pin, probe)
    version_str = _next_pointer_version(entry)

    packaging_kind, runtime_kind = _PACKAGING_BY_ECOSYSTEM[probe.ref.ecosystem]
    split_counts, task_count = _extract_split_counts(probe)

    is_byo = tier is StorageTier.BYO or decision.byo_only
    commercial_safe = False if is_byo else decision.commercial_safe
    holder = probe.ref.repo.split("/", 1)[0]
    upstream_url = probe.ref.upstream_url
    data_licenses = [
        {
            "spdx": normalized_spdx,
            "holder": holder,
            "source_url": upstream_url,
            "attribution": (
                f"Upstream {probe.ref.ecosystem.value} repository "
                f"{probe.ref.repo} pinned at {probe.ref.revision}."
            ),
        }
    ]
    domain = (probe.domain.strip() or "general")[:32]
    modalities = [m.strip() for m in probe.modalities if isinstance(m, str) and m.strip()]
    if not modalities:
        modalities = ["text"]

    pointer_version = EnvHubVersion.objects.create(
        entry=entry,
        version=version_str,
        semver_key=semver_key(version_str),
        package_digest="",
        archive_sha256="",
        packaging_kind=packaging_kind,
        runtime_kind=runtime_kind,
        license_spdx=normalized_spdx,
        license_notice=f"Upstream {probe.ref.repo} ({normalized_spdx}) — {upstream_url}",
        data_licenses=data_licenses,
        commercial_safe=commercial_safe,
        byo_only=is_byo,
        domain=domain,
        modalities=modalities,
        task_count=task_count,
        split_counts=split_counts,
        certification_status=EnvHubCertification.NONE,
        answer_exposure=EnvHubAnswerExposure.PUBLIC_UPSTREAM,
        preview={},
        object_key="",
    )

    published = _publish_pointer_cleanly(pointer_version)
    published.entry = entry

    locked_pin.pointer_version = published
    locked_pin.upstream_license_spdx = normalized_spdx
    locked_pin.tier = int(tier)
    update_fields = ["pointer_version", "upstream_license_spdx", "tier", "updated_at"]
    if locked_pin.state == UpstreamPinState.DISCOVERED:
        locked_pin.state = UpstreamPinState.POINTER
        update_fields.append("state")
    locked_pin.save(update_fields=update_fields)

    pin.pointer_version = published
    pin.upstream_license_spdx = locked_pin.upstream_license_spdx
    pin.tier = locked_pin.tier
    pin.state = locked_pin.state
    return published


@transaction.atomic
def promote_sealed_version(
    pin: EnvHubUpstreamPin,
    sealed_version: EnvHubVersion,
) -> EnvHubUpstreamPin:
    """Atomically promote a pin to `SEALED` and yank its superseded pointer version."""
    locked_pin = (
        EnvHubUpstreamPin.all_objects.select_for_update(of=("self",))
        .select_related(
            "pointer_version",
            "pointer_version__entry",
            "sealed_version",
        )
        .get(pk=pin.pk)
    )

    if locked_pin.tier == UpstreamStorageTier.BYO:
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            "Tier 3 (BYO) pins cannot be promoted to a sealed version.",
            status_code=409,
        )
    if locked_pin.state in (UpstreamPinState.REFUSED, UpstreamPinState.TOMBSTONED):
        raise UpstreamIndexError(
            UpstreamErrorCode.UPSTREAM_GONE,
            f"Cannot promote upstream pin in terminal state {locked_pin.state!r}.",
            status_code=410,
        )

    now = timezone.now()
    locked_pin.sealed_version = sealed_version
    locked_pin.certifying_version = None
    locked_pin.state = UpstreamPinState.SEALED
    locked_pin.last_used_at = now
    locked_pin.last_error_code = ""
    locked_pin.last_error_message = ""
    locked_pin.save(
        update_fields=[
            "sealed_version",
            "certifying_version",
            "state",
            "last_used_at",
            "last_error_code",
            "last_error_message",
            "updated_at",
        ]
    )

    pointer = locked_pin.pointer_version
    if (
        pointer is not None
        and pointer.pk != sealed_version.pk
        and not pointer.deleted
        and pointer.published_at is not None
        and pointer.yanked_at is None
    ):
        try:
            yank_hub_version(
                pointer.entry,
                version_str=pointer.version,
                reason="superseded_by_sealed",
            )
        except EnvHubPublishError as exc:
            if exc.code != PublishErrorCode.VERSION_YANKED:
                raise

    pin.sealed_version = locked_pin.sealed_version
    pin.state = locked_pin.state
    pin.last_used_at = locked_pin.last_used_at
    return locked_pin


__all__ = [
    "UPSTREAM_IMPORTER_USER_EMAIL",
    "UPSTREAM_OWNER_ORG_NAME",
    "UPSTREAM_PUBLISHER_DISPLAY_NAME",
    "UPSTREAM_PUBLISHER_HANDLE",
    "UPSTREAM_PUBLISHER_WEBSITE",
    "ensure_upstream_publisher",
    "ensure_upstream_service_actor",
    "make_upstream_slug",
    "promote_sealed_version",
    "upsert_pointer_version",
]
