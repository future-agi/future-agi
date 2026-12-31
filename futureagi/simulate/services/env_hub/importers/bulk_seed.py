"""Resumable one-time bulk 5-ecosystem catalog seeder & Tier 1 S3 materializer.

Discovers pinned upstream RL environments across up to 5 ecosystems
(Harbor, MiMo, NeMo Gym, Verifiers, SkyRL/verl), deduplicates by
``(ecosystem, repo, subpath, revision)``, indexes metadata-only pointers via
``index_probe(..., eager_materialize=False)`` (ZERO server bytes for Tier 3 BYO
and refused repos), and optionally seals commercial-safe Tier 1 pins into
Platform private S3 with concurrency control and JSONL checkpoint/resume.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from django.db import connections, transaction
from django.utils import timezone

from simulate.models.env_hub import EnvHubCertification, EnvHubVersion
from simulate.models.env_hub_upstream import (
    EnvHubUpstreamPin,
    UpstreamPinState,
    UpstreamStorageTier,
)
from simulate.services.env_hub.importers import get_materializer
from simulate.services.env_hub.importers.contracts import (
    Ecosystem,
    StorageTier,
    UpstreamErrorCode,
    UpstreamIndexError,
    UpstreamProbe,
    UpstreamRef,
    UpstreamSource,
)
from simulate.services.env_hub.importers.indexer import index_probe
from simulate.services.env_hub.importers.materialize import canonical_cli_ref
from simulate.services.env_hub.importers.state import sanitize_prepare_error
from simulate.services.env_hub.importers.sources import (
    _normalize_ecosystems,
    get_bulk_discovery_sources,
)
from simulate.services.env_hub.importers.tiers import (
    classify_tier,
    normalize_spdx,
    upstream_import_enabled,
)
from simulate.services.env_hub.licenses import LicenseHosting

logger = structlog.get_logger(__name__)

PinDedupKey = tuple[str, str, str, str]


@dataclass
class EcosystemSeedStats:
    discovered: int = 0
    indexed: int = 0
    tier1_featured: int = 0
    tier2_long_tail: int = 0
    tier3_byo: int = 0
    refused: int = 0
    sealed: int = 0
    certifying: int = 0
    skipped_checkpoint: int = 0
    failed: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "discovered": self.discovered,
            "indexed": self.indexed,
            "tier1_featured": self.tier1_featured,
            "tier2_long_tail": self.tier2_long_tail,
            "tier3_byo": self.tier3_byo,
            "refused": self.refused,
            "sealed": self.sealed,
            "certifying": self.certifying,
            "skipped_checkpoint": self.skipped_checkpoint,
            "failed": self.failed,
        }


@dataclass
class BulkSeedSummary:
    """Structured manifest returned by ``bulk_seed_catalog()``."""

    dry_run: bool
    seal_to_s3: bool
    ecosystems: tuple[str, ...]
    discovered: int = 0
    deduplicated: int = 0
    indexed: int = 0
    tier1_featured: int = 0
    tier2_long_tail: int = 0
    tier3_byo: int = 0
    refused: int = 0
    sealed: int = 0
    certifying: int = 0
    skipped_checkpoint: int = 0
    failed: int = 0
    elapsed_seconds: float = 0.0
    by_ecosystem: dict[str, EcosystemSeedStats] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    entries: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "seal_to_s3": self.seal_to_s3,
            "ecosystems": list(self.ecosystems),
            "discovered": self.discovered,
            "deduplicated": self.deduplicated,
            "indexed": self.indexed,
            "tier1_featured": self.tier1_featured,
            "tier2_long_tail": self.tier2_long_tail,
            "tier3_byo": self.tier3_byo,
            "refused": self.refused,
            "sealed": self.sealed,
            "certifying": self.certifying,
            "skipped_checkpoint": self.skipped_checkpoint,
            "failed": self.failed,
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "by_ecosystem": {
                eco: stats.to_dict()
                for eco, stats in sorted(self.by_ecosystem.items())
            },
            "errors": list(self.errors),
            "entries": list(self.entries),
        }


def _dedup_key(ref: UpstreamRef) -> PinDedupKey:
    return (ref.ecosystem.value, ref.repo, ref.subpath, ref.revision)


def checkpoint_key_for_pin(pin: EnvHubUpstreamPin) -> str:
    return f"{pin.ecosystem}:{pin.repo}#{pin.subpath}@{pin.revision}"


def _load_completed_checkpoint(checkpoint_path: Path | None) -> set[str]:
    completed: set[str] = set()
    if checkpoint_path is None or not checkpoint_path.exists():
        return completed
    for line in checkpoint_path.read_text(encoding="utf-8").splitlines():
        cleaned = line.strip()
        if not cleaned:
            continue
        try:
            record = json.loads(cleaned)
        except json.JSONDecodeError:
            continue
        if not isinstance(record, dict):
            continue
        key = record.get("key")
        status = record.get("status")
        if isinstance(key, str) and status in ("sealed", "certifying"):
            completed.add(key)
    return completed


def _append_checkpoint_record(
    checkpoint_path: Path | None,
    lock: threading.Lock,
    record: dict[str, Any],
) -> None:
    if checkpoint_path is None:
        return
    with lock:
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        with checkpoint_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
            fh.flush()


def _classify_probe_dry_run(
    probe: UpstreamProbe,
) -> tuple[str, int | None, str, str]:
    """Return ``(bucket, tier_int, normalized_spdx, reason)`` without touching DB."""
    normalized_spdx = normalize_spdx(probe.card_license)
    if probe.gated or probe.private:
        return "refused", int(StorageTier.BYO), normalized_spdx, "gated_or_private_local_only"
    try:
        tier, decision = classify_tier(
            normalized_spdx,
            featured=probe.featured,
            gated=probe.gated,
            private=probe.private,
        )
    except UpstreamIndexError as exc:
        if exc.code is UpstreamErrorCode.LICENSE_REFUSED:
            return (
                "refused",
                int(StorageTier.BYO),
                normalized_spdx,
                f"license_refused:{normalized_spdx or 'unknown'}",
            )
        raise

    if decision.hosting is LicenseHosting.PRIVATE:
        return (
            "refused",
            int(StorageTier.BYO),
            normalized_spdx,
            f"license_private_refused:{normalized_spdx or 'proprietary'}",
        )
    if tier is StorageTier.FEATURED:
        return "tier1_featured", int(tier), normalized_spdx, "ok"
    if tier is StorageTier.LONG_TAIL:
        return "tier2_long_tail", int(tier), normalized_spdx, "ok"
    return "tier3_byo", int(tier), normalized_spdx, "byo_zero_bytes"


def _seal_one_pin(
    pin: EnvHubUpstreamPin,
    materializer: Any,
    *,
    close_connections: bool,
) -> tuple[str, str | None]:
    """Materialize and seal a single Tier 1 commercial-safe pin to Platform private S3."""
    if int(pin.tier) != int(UpstreamStorageTier.FEATURED):
        raise UpstreamIndexError(
            UpstreamErrorCode.LICENSE_REFUSED,
            f"Refusing to seal non-Tier-1 pin {pin.id} (tier={pin.tier}).",
            status_code=409,
        )
    try:
        if hasattr(materializer, "execute_materialization"):
            with transaction.atomic():
                locked = (
                    EnvHubUpstreamPin.no_workspace_objects.select_for_update()
                    .filter(pk=pin.pk, deleted=False)
                    .first()
                )
                if locked is None:
                    return "skipped", None
                if (
                    int(locked.tier) != int(UpstreamStorageTier.FEATURED)
                    or locked.state
                    in (UpstreamPinState.TOMBSTONED, UpstreamPinState.REFUSED)
                    or locked.tombstoned_at is not None
                ):
                    pin.state = locked.state
                    return "skipped", None
                if locked.state == UpstreamPinState.SEALED:
                    pin.state = locked.state
                    return (
                        "sealed",
                        str(locked.sealed_version_id)
                        if locked.sealed_version_id
                        else None,
                    )
                if locked.state == UpstreamPinState.CERTIFYING:
                    pin.state = locked.state
                    return (
                        "certifying",
                        str(locked.certifying_version_id)
                        if locked.certifying_version_id
                        else None,
                    )
                if locked.state == UpstreamPinState.MATERIALIZING:
                    pin.state = locked.state
                    return "skipped", None

                now = timezone.now()
                locked.state = UpstreamPinState.MATERIALIZING
                locked.materialize_attempts = int(locked.materialize_attempts or 0) + 1
                locked.last_used_at = now
                locked.prepare_started_at = now
                locked.last_error_code = ""
                locked.last_error_message = ""
                locked.save(
                    update_fields=[
                        "state",
                        "materialize_attempts",
                        "last_used_at",
                        "prepare_started_at",
                        "last_error_code",
                        "last_error_message",
                        "updated_at",
                    ]
                )
                pin.state = locked.state
                pin.materialize_attempts = locked.materialize_attempts
                pin.last_used_at = locked.last_used_at
                pin.prepare_started_at = locked.prepare_started_at
                pin.last_error_code = ""
                pin.last_error_message = ""

            try:
                version = materializer.execute_materialization(locked)
            except Exception as exc:
                err_code, err_msg = sanitize_prepare_error(
                    exc,
                    default_code="MATERIALIZATION_FAILED",
                )
                EnvHubUpstreamPin.no_workspace_objects.filter(
                    pk=locked.pk,
                    state=UpstreamPinState.MATERIALIZING,
                ).update(
                    state=UpstreamPinState.FAILED,
                    last_error_code=err_code,
                    last_error_message=err_msg,
                    updated_at=timezone.now(),
                )
                pin.state = UpstreamPinState.FAILED
                pin.last_error_code = err_code
                pin.last_error_message = err_msg
                raise

            in_memory_sealed = locked.state == UpstreamPinState.SEALED
            try:
                locked.refresh_from_db()
            except EnvHubUpstreamPin.DoesNotExist:
                pass
            pin.state = locked.state
            pin.sealed_version_id = locked.sealed_version_id
            pin.certifying_version_id = locked.certifying_version_id
            is_sealed = (
                in_memory_sealed
                or locked.state == UpstreamPinState.SEALED
                or (
                    isinstance(version, EnvHubVersion)
                    and version.certification_status
                    == EnvHubCertification.CERTIFIED.value
                )
            )
            version_id = (
                str(version.pk)
                if isinstance(version, EnvHubVersion)
                else (
                    str(locked.sealed_version_id)
                    if locked.sealed_version_id
                    else (
                        str(locked.certifying_version_id)
                        if locked.certifying_version_id
                        else None
                    )
                )
            )
            return ("sealed" if is_sealed else "certifying"), version_id

        workflow_id = materializer.request(pin)
        return "certifying", str(workflow_id)
    finally:
        if close_connections:
            connections.close_all()


def bulk_seed_catalog(
    *,
    ecosystems: Sequence[Ecosystem | str] | None = None,
    sources: Sequence[UpstreamSource] | None = None,
    include_github: bool = True,
    include_harbor_registry: bool = True,
    include_spaces: bool = True,
    max_envs: int | None = None,
    max_per_source: int | None = None,
    seal_to_s3: bool = False,
    seal_limit: int | None = None,
    concurrency: int = 1,
    batch_size: int = 50,
    dry_run: bool = False,
    checkpoint_path: str | Path | None = None,
    manifest_out: str | Path | None = None,
    materializer: Any | None = None,
) -> BulkSeedSummary:
    """Discover, classify, index, and optionally seal Tier 1 upstream environments into S3.

    - Deduplicates probes across sources by ``(ecosystem, repo, subpath, revision)``.
    - In ``dry_run=True``, classifies every discovered probe into Tier 1 / Tier 2 /
      Tier 3 BYO / Refused and writes the optional manifest without mutating DB.
    - In ``dry_run=False``, indexes each probe via ``index_probe(..., eager_materialize=False)``
      in batches (zero bytes stored for Tier 3 BYO or refused repos).
    - When ``seal_to_s3=True`` (and ``dry_run=False``), seals Tier 1 commercial-safe
      pins into Platform private S3 with JSONL checkpoint/resume support.
    """
    started_monotonic = time.monotonic()

    if concurrency < 1:
        raise UpstreamIndexError(
            UpstreamErrorCode.GUARD_TRIPPED,
            f"concurrency must be >= 1, got {concurrency!r}.",
            status_code=400,
        )
    if max_envs is not None and max_envs < 0:
        raise UpstreamIndexError(
            UpstreamErrorCode.GUARD_TRIPPED,
            f"max_envs must be >= 0, got {max_envs!r}.",
            status_code=400,
        )
    if seal_limit is not None and seal_limit < 0:
        raise UpstreamIndexError(
            UpstreamErrorCode.GUARD_TRIPPED,
            f"seal_limit must be >= 0, got {seal_limit!r}.",
            status_code=400,
        )
    if not dry_run and not upstream_import_enabled():
        raise UpstreamIndexError(
            UpstreamErrorCode.MATERIALIZATION_UNAVAILABLE,
            "Upstream import is disabled (ENV_HUB_UPSTREAM_IMPORT is off).",
            status_code=503,
        )

    selected_ecosystems = _normalize_ecosystems(ecosystems)
    selected_names = tuple(sorted(eco.value for eco in selected_ecosystems))

    summary = BulkSeedSummary(
        dry_run=dry_run,
        seal_to_s3=seal_to_s3,
        ecosystems=selected_names,
        by_ecosystem={name: EcosystemSeedStats() for name in selected_names},
    )

    resolved_sources: list[UpstreamSource]
    if sources is not None:
        resolved_sources = list(sources)
    else:
        resolved_sources = get_bulk_discovery_sources(
            ecosystems=selected_names,
            include_github=include_github,
            include_harbor_registry=include_harbor_registry,
            include_spaces=include_spaces,
            max_per_source=max_per_source,
        )

    # 1. Metadata discovery + deduplication by (ecosystem, repo, subpath, revision).
    unique_probes: dict[PinDedupKey, UpstreamProbe] = {}
    probe_order: list[PinDedupKey] = []

    for source in resolved_sources:
        if max_envs is not None and len(probe_order) >= max_envs:
            break
        try:
            for probe in source.discover():
                if not isinstance(probe, UpstreamProbe):
                    summary.errors.append(f"invalid_probe: {probe!r}")
                    summary.failed += 1
                    continue
                if probe.ref.ecosystem not in selected_ecosystems:
                    continue

                key = _dedup_key(probe.ref)
                if key in unique_probes:
                    summary.deduplicated += 1
                    existing_probe = unique_probes[key]
                    if probe.featured and not existing_probe.featured:
                        unique_probes[key] = probe
                    continue

                if max_envs is not None and len(probe_order) >= max_envs:
                    break

                unique_probes[key] = probe
                probe_order.append(key)
                summary.discovered += 1
                eco_stats = summary.by_ecosystem.setdefault(
                    probe.ref.ecosystem.value, EcosystemSeedStats()
                )
                eco_stats.discovered += 1
        except Exception as exc:
            summary.errors.append(f"source:{type(source).__name__}: {exc}")
            summary.failed += 1
            logger.warning(
                "env_hub_bulk_seed_source_failed",
                source=type(source).__name__,
                error=str(exc),
            )
            continue

    # 2. Dry-run classification (zero DB mutations).
    if dry_run:
        for key in probe_order:
            probe = unique_probes[key]
            eco_name = probe.ref.ecosystem.value
            eco_stats = summary.by_ecosystem.setdefault(eco_name, EcosystemSeedStats())
            try:
                bucket, tier_int, norm_spdx, reason = _classify_probe_dry_run(probe)
            except Exception as exc:
                summary.failed += 1
                eco_stats.failed += 1
                summary.errors.append(f"{canonical_cli_ref(probe.ref)}: {exc}")
                continue

            if bucket == "tier1_featured":
                summary.tier1_featured += 1
                eco_stats.tier1_featured += 1
            elif bucket == "tier2_long_tail":
                summary.tier2_long_tail += 1
                eco_stats.tier2_long_tail += 1
            elif bucket == "tier3_byo":
                summary.tier3_byo += 1
                eco_stats.tier3_byo += 1
            else:
                summary.refused += 1
                eco_stats.refused += 1

            summary.entries.append(
                {
                    "ecosystem": eco_name,
                    "source_kind": probe.ref.source_kind.value,
                    "repo": probe.ref.repo,
                    "subpath": probe.ref.subpath,
                    "revision": probe.ref.revision,
                    "canonical_ref": canonical_cli_ref(probe.ref),
                    "license_spdx": norm_spdx,
                    "tier": tier_int,
                    "bucket": bucket,
                    "reason": reason,
                    "would_seal": bool(seal_to_s3 and bucket == "tier1_featured"),
                }
            )

        summary.elapsed_seconds = time.monotonic() - started_monotonic
        _write_manifest_if_requested(manifest_out, summary)
        return summary

    # 3. Live indexing in batches via index_probe(..., eager_materialize=False).
    tier1_pins: list[EnvHubUpstreamPin] = []
    effective_batch = max(1, int(batch_size))

    for offset in range(0, len(probe_order), effective_batch):
        batch_keys = probe_order[offset : offset + effective_batch]
        for key in batch_keys:
            probe = unique_probes[key]
            eco_name = probe.ref.ecosystem.value
            eco_stats = summary.by_ecosystem.setdefault(eco_name, EcosystemSeedStats())
            cli_ref = canonical_cli_ref(probe.ref)
            try:
                pin = index_probe(probe, eager_materialize=False)
            except Exception as exc:
                summary.failed += 1
                eco_stats.failed += 1
                summary.errors.append(f"index:{cli_ref}: {exc}")
                logger.warning(
                    "env_hub_bulk_seed_index_failed",
                    ref=cli_ref,
                    ecosystem=eco_name,
                    error=str(exc),
                )
                continue

            if pin.state == UpstreamPinState.REFUSED:
                summary.refused += 1
                eco_stats.refused += 1
                bucket = "refused"
            else:
                summary.indexed += 1
                eco_stats.indexed += 1
                if int(pin.tier) == int(UpstreamStorageTier.FEATURED):
                    summary.tier1_featured += 1
                    eco_stats.tier1_featured += 1
                    tier1_pins.append(pin)
                    bucket = "tier1_featured"
                elif int(pin.tier) == int(UpstreamStorageTier.LONG_TAIL):
                    summary.tier2_long_tail += 1
                    eco_stats.tier2_long_tail += 1
                    bucket = "tier2_long_tail"
                else:
                    summary.tier3_byo += 1
                    eco_stats.tier3_byo += 1
                    bucket = "tier3_byo"

            summary.entries.append(
                {
                    "pin_id": str(pin.id),
                    "ecosystem": eco_name,
                    "source_kind": str(pin.source_kind),
                    "repo": pin.repo,
                    "subpath": pin.subpath,
                    "revision": pin.revision,
                    "canonical_ref": cli_ref,
                    "license_spdx": pin.upstream_license_spdx,
                    "tier": int(pin.tier),
                    "state": str(pin.state),
                    "bucket": bucket,
                    "pointer_version_id": (
                        str(pin.pointer_version_id) if pin.pointer_version_id else None
                    ),
                }
            )

    # 4. Optional resumable Tier 1 S3 sealing (strictly commercial-safe Tier 1 only!).
    if seal_to_s3 and tier1_pins:
        ckpt_path = Path(checkpoint_path) if checkpoint_path else None
        completed_keys = _load_completed_checkpoint(ckpt_path)
        ckpt_lock = threading.Lock()
        resolved_materializer = (
            materializer if materializer is not None else get_materializer()
        )

        to_seal: list[EnvHubUpstreamPin] = []
        for pin in tier1_pins:
            if int(pin.tier) != int(UpstreamStorageTier.FEATURED):
                continue
            if (
                pin.state in (UpstreamPinState.REFUSED, UpstreamPinState.TOMBSTONED)
                or pin.tombstoned_at is not None
            ):
                continue
            ckpt_key = checkpoint_key_for_pin(pin)
            if (
                pin.state
                in (
                    UpstreamPinState.SEALED,
                    UpstreamPinState.MATERIALIZING,
                    UpstreamPinState.CERTIFYING,
                )
                or ckpt_key in completed_keys
            ):
                summary.skipped_checkpoint += 1
                eco_stats = summary.by_ecosystem.setdefault(
                    str(pin.ecosystem), EcosystemSeedStats()
                )
                eco_stats.skipped_checkpoint += 1
                continue
            if seal_limit is not None and len(to_seal) >= seal_limit:
                break
            to_seal.append(pin)

        def _record_seal_outcome(
            pin: EnvHubUpstreamPin,
            outcome: str | None,
            version_or_wf: str | None,
            err: Exception | None,
        ) -> None:
            eco_stats = summary.by_ecosystem.setdefault(
                str(pin.ecosystem), EcosystemSeedStats()
            )
            ckpt_key = checkpoint_key_for_pin(pin)
            ts = datetime.now(tz=UTC).isoformat()
            if err is not None:
                summary.failed += 1
                eco_stats.failed += 1
                summary.errors.append(f"seal:{ckpt_key}: {err}")
                _append_checkpoint_record(
                    ckpt_path,
                    ckpt_lock,
                    {
                        "key": ckpt_key,
                        "pin_id": str(pin.id),
                        "ecosystem": str(pin.ecosystem),
                        "status": "failed",
                        "error": str(err)[:500],
                        "timestamp": ts,
                    },
                )
                return

            if outcome == "skipped":
                summary.skipped_checkpoint += 1
                eco_stats.skipped_checkpoint += 1
                return

            if outcome == "sealed":
                summary.sealed += 1
                eco_stats.sealed += 1
            else:
                summary.certifying += 1
                eco_stats.certifying += 1

            _append_checkpoint_record(
                ckpt_path,
                ckpt_lock,
                {
                    "key": ckpt_key,
                    "pin_id": str(pin.id),
                    "ecosystem": str(pin.ecosystem),
                    "status": outcome or "certifying",
                    "version_id": version_or_wf,
                    "timestamp": ts,
                },
            )

        if concurrency == 1 or len(to_seal) <= 1:
            for pin in to_seal:
                try:
                    outcome, version_or_wf = _seal_one_pin(
                        pin, resolved_materializer, close_connections=False
                    )
                    _record_seal_outcome(pin, outcome, version_or_wf, None)
                except Exception as exc:
                    _record_seal_outcome(pin, None, None, exc)
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as executor:
                future_to_pin = {
                    executor.submit(
                        _seal_one_pin,
                        pin,
                        resolved_materializer,
                        close_connections=True,
                    ): pin
                    for pin in to_seal
                }
                for future in as_completed(future_to_pin):
                    pin = future_to_pin[future]
                    try:
                        outcome, version_or_wf = future.result()
                        _record_seal_outcome(pin, outcome, version_or_wf, None)
                    except Exception as exc:
                        _record_seal_outcome(pin, None, None, exc)

    summary.elapsed_seconds = time.monotonic() - started_monotonic
    _write_manifest_if_requested(manifest_out, summary)
    return summary


def _write_manifest_if_requested(
    manifest_out: str | Path | None,
    summary: BulkSeedSummary,
) -> None:
    if not manifest_out:
        return
    path = Path(manifest_out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(summary.to_dict(), indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


__all__ = [
    "BulkSeedSummary",
    "EcosystemSeedStats",
    "bulk_seed_catalog",
    "checkpoint_key_for_pin",
]
