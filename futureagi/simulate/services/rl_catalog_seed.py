"""Idempotent RL catalog seeding from ALK's exported ``rl_catalog_manifest.json``.

Mirrors ``simulate.services.ready_environments`` in structure:
- Reads the pinned ``futureagi.catalog-manifest.v1`` document without recomputing counts.
- Enforces the commercial hosting legal gate (only SPDX IDs in ``HOSTABLE_CORPUS_LICENSES``
  with canonical SPDX SHA-256 hashes may be marked ``commercial_use=True``).
- Checks ``registered(entry)`` before writing so unchanged entries go to ``seeded.present``
  with zero DB writes (safe on every install and upgrade).
- Isolates per-entry failures so one malformed row never aborts the remaining entries.
"""

from __future__ import annotations

import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import structlog
from django.db import DatabaseError, transaction
from django.utils.dateparse import parse_datetime

from simulate.models import HarnessSuiteRelease, RlCatalogEntry
from simulate.models.rl_catalog import HOSTABLE_CORPUS_LICENSES

logger = structlog.get_logger(__name__)

PINNED_MANIFEST_PATH = Path(__file__).resolve().parents[1] / "rl_catalog_manifest.json"
CANONICAL_SPDX_FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "data" / "license_text_sha256.json"
)
SCHEMA_VERSION = "futureagi.catalog-manifest.v1"

# Canonical SPDX license text SHA-256 digests (LF line endings, synced with ALK & data fixture).
CANONICAL_SPDX_SHA256: dict[str, str] = {
    "Apache-2.0": "074e6e32c86a4c0ef8b3ed25b721ca23aca83df277cd88106ef7177c354615ff",
    "CC-BY-4.0": "d557539df68e771cc1eedcc91d13f70fca930e508d11eedcafa4b15db49e3744",
    "CC-BY-NC-4.0": "cc97a2c4ff7723a1f25179dc7c18f676fa84191bbb36ea7d0061acaf3c102559",
    "CC-BY-SA-4.0": "cde7883b9050a1104f4ac19a1572aafd6e5d7323b68351aaf51fbf4beba54966",
    "CC0-1.0": "a2010f343487d3f7618affe54f789f5487602331c0a8d03f49e9a7c547cf0499",
    "MIT": "b05785f9f18e6716bab63424b11454513b9943a222595b70411009202fc592b5",
    "OFL-1.1": "8eea8287e5876b539670cadb82e99f9a7afddec6f6730811be1daf25d2e9bcfd",
}

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,127}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_NC_SPDX_RE = re.compile(r"(?:^|-)NC(?:$|[-.])", re.IGNORECASE)
_VALID_SPLIT_KEYS = frozenset({"train", "validation", "test"})


class CatalogSeedError(Exception):
    """The catalog manifest or an entry inside it violates schema or licensing rules."""


@dataclass
class Seeded:
    """Result record matching ``ready_environments.Seeded``."""

    registered: list[str] = field(default_factory=list)
    present: list[str] = field(default_factory=list)
    locked: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


def license_label_for(spdx: str, commercial_use: bool) -> str:
    """Return the user-facing license classification badge label."""
    if bool(commercial_use) and str(spdx or "").strip() in HOSTABLE_CORPUS_LICENSES:
        return "Commercially Clean Hosted"
    return "BYO Required"


def canonical_spdx_sha256_map(
    fixture_path: Path | None = None,
) -> dict[str, str]:
    """Load canonical SPDX text hashes from ``license_text_sha256.json`` when present."""
    path = fixture_path or CANONICAL_SPDX_FIXTURE_PATH
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and loaded:
                return {str(k): str(v) for k, v in loaded.items()}
        except (OSError, ValueError) as exc:
            logger.warning(
                "rl_catalog_spdx_fixture_unreadable",
                path=str(path),
                error=str(exc) or type(exc).__name__,
            )
    return dict(CANONICAL_SPDX_SHA256)


def _parse_sealed_at(raw: Any) -> datetime | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, datetime):
        return raw
    if not isinstance(raw, str):
        raise CatalogSeedError(f"sealed_at must be an ISO-8601 string, got {raw!r}")
    parsed = parse_datetime(raw)
    if parsed is None:
        raise CatalogSeedError(f"sealed_at is not a valid ISO-8601 datetime: {raw!r}")
    return parsed


def _parse_non_negative_int(value: Any, field_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CatalogSeedError(
            f"{field_name} must be a non-negative integer, got {value!r}"
        )
    return int(value)


def validate_catalog_entry(
    entry: Mapping[str, Any],
    *,
    canonical_hashes: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Validate one manifest entry and enforce the commercial-use legal gate."""
    if not isinstance(entry, Mapping):
        raise CatalogSeedError("catalog entry must be a mapping")

    name = str(entry.get("name") or "").strip()
    if not _NAME_RE.fullmatch(name):
        raise CatalogSeedError(f"invalid catalog entry name: {name!r}")

    spdx = str(entry.get("spdx") or "").strip()
    if not spdx:
        raise CatalogSeedError(f"{name}: spdx is required")

    commercial_use = entry.get("commercial_use")
    if not isinstance(commercial_use, bool):
        raise CatalogSeedError(f"{name}: commercial_use must be a boolean")

    license_sha = str(entry.get("license_text_sha256") or "").strip()
    hashes = (
        canonical_hashes
        if canonical_hashes is not None
        else canonical_spdx_sha256_map()
    )

    # Legal gate: refuse to mark non-hostable / NC / UNVERIFIED licenses as commercial hosted.
    if commercial_use:
        if (
            spdx not in HOSTABLE_CORPUS_LICENSES
            or spdx.upper() == "UNVERIFIED"
            or _NC_SPDX_RE.search(spdx) is not None
        ):
            raise CatalogSeedError(
                f"{name}: license {spdx!r} is not in HOSTABLE_CORPUS_LICENSES "
                f"and cannot be seeded with commercial_use=True"
            )
        expected_sha = hashes.get(spdx)
        if not expected_sha:
            raise CatalogSeedError(
                f"{name}: missing canonical SPDX SHA-256 digest for {spdx!r}"
            )
        if not _SHA256_RE.fullmatch(license_sha) or license_sha != expected_sha:
            raise CatalogSeedError(
                f"{name}: license_text_sha256 {license_sha!r} does not match "
                f"canonical SPDX digest for {spdx!r}"
            )
    elif license_sha:
        if not _SHA256_RE.fullmatch(license_sha):
            raise CatalogSeedError(
                f"{name}: invalid license_text_sha256 {license_sha!r}"
            )
        expected_sha = hashes.get(spdx)
        if expected_sha and license_sha != expected_sha:
            raise CatalogSeedError(
                f"{name}: license_text_sha256 {license_sha!r} does not match "
                f"canonical SPDX digest for {spdx!r}"
            )

    evaluation_only = bool(entry.get("evaluation_only", False))
    backed_task_count = _parse_non_negative_int(
        entry.get("backed_task_count", 0), f"{name}.backed_task_count"
    )
    upstream_total_tasks = _parse_non_negative_int(
        entry.get("upstream_total_tasks", backed_task_count),
        f"{name}.upstream_total_tasks",
    )

    raw_splits = entry.get("split_counts")
    if raw_splits is None:
        split_counts: dict[str, int] = {}
    elif isinstance(raw_splits, Mapping):
        split_counts = {}
        for split_key, split_val in raw_splits.items():
            key_str = str(split_key).strip()
            if key_str not in _VALID_SPLIT_KEYS:
                raise CatalogSeedError(
                    f"{name}: unsupported split_counts key {key_str!r}"
                )
            split_counts[key_str] = _parse_non_negative_int(
                split_val, f"{name}.split_counts.{key_str}"
            )
    else:
        raise CatalogSeedError(f"{name}: split_counts must be a mapping")

    env_digest = str(entry.get("environment_digest") or "").strip()
    if env_digest and not _DIGEST_RE.fullmatch(env_digest):
        raise CatalogSeedError(f"{name}: invalid environment_digest {env_digest!r}")

    suite_digest = str(entry.get("suite_digest") or "").strip()
    if suite_digest and not _DIGEST_RE.fullmatch(suite_digest):
        raise CatalogSeedError(f"{name}: invalid suite_digest {suite_digest!r}")

    if not commercial_use and backed_task_count > 0:
        raise CatalogSeedError(
            f"{name}: BYO-only entry must have backed_task_count=0, got {backed_task_count}"
        )

    sealed_at = _parse_sealed_at(entry.get("sealed_at"))
    is_sealed = entry.get("sealed") is True
    if commercial_use and (backed_task_count > 0 or is_sealed):
        if not env_digest or not suite_digest:
            raise CatalogSeedError(
                f"{name}: hosted entry with backed_task_count={backed_task_count} "
                f"requires non-empty environment_digest and suite_digest"
            )
        if sealed_at is None:
            raise CatalogSeedError(
                f"{name}: hosted entry with backed_task_count={backed_task_count} "
                f"requires non-null sealed_at"
            )
        if entry.get("offline_fixture_used") is True:
            raise CatalogSeedError(
                f"{name}: hosted entry cannot be backed by offline synthetic fixtures"
            )

    return {
        "name": name,
        "spdx": spdx,
        "commercial_use": commercial_use,
        "license_text_sha256": license_sha,
        "attribution": str(entry.get("attribution") or "").strip(),
        "evaluation_only": evaluation_only,
        "domain": str(entry.get("domain") or "").strip(),
        "module": str(entry.get("module") or "").strip(),
        "backed_task_count": backed_task_count,
        "upstream_total_tasks": upstream_total_tasks,
        "split_counts": split_counts,
        "environment_digest": env_digest,
        "suite_digest": suite_digest,
        "alk_commit": str(entry.get("alk_commit") or "").strip(),
        "sealed_at": sealed_at,
    }


def load_catalog_manifest(
    manifest_path: Path | str | None = None,
) -> dict[str, Any]:
    """Read and check top-level structure of ``rl_catalog_manifest.json``."""
    path = Path(manifest_path) if manifest_path is not None else PINNED_MANIFEST_PATH
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CatalogSeedError(f"{path.name} is not readable JSON: {exc}") from exc

    if not isinstance(document, dict):
        raise CatalogSeedError(f"{path.name} must contain a JSON object")
    if document.get("schema_version") != SCHEMA_VERSION:
        raise CatalogSeedError(
            f"{path.name} schema_version must be {SCHEMA_VERSION!r}, "
            f"got {document.get('schema_version')!r}"
        )
    entries = document.get("bundles") if "bundles" in document else document.get("entries")
    if not isinstance(entries, list):
        raise CatalogSeedError(f"{path.name} must contain a list of entries")
    seen: set[str] = set()
    for item in entries:
        if isinstance(item, Mapping):
            raw_name = str(item.get("name") or "").strip()
            if raw_name:
                if raw_name in seen:
                    raise CatalogSeedError(
                        f"{path.name} lists duplicate entry {raw_name!r}"
                    )
                seen.add(raw_name)
    if "entries" not in document:
        document = {**document, "entries": entries}
    return document


def registered(entry: Mapping[str, Any]) -> bool:
    """Return True iff an identical ``RlCatalogEntry`` row is already stored in DB.

    Compares every persisted column (including ``suite_id``) so updated manifest fields
    always converge while unchanged re-runs perform zero DB writes.
    """
    suite_obj = _resolve_system_suite(str(entry.get("suite_digest") or ""))
    expected_suite_id = getattr(suite_obj, "pk", None)
    return RlCatalogEntry.objects.filter(
        name=entry["name"],
        spdx=entry["spdx"],
        commercial_use=entry["commercial_use"],
        license_text_sha256=entry["license_text_sha256"],
        attribution=entry["attribution"],
        evaluation_only=entry["evaluation_only"],
        domain=entry["domain"],
        module=entry["module"],
        backed_task_count=entry["backed_task_count"],
        upstream_total_tasks=entry["upstream_total_tasks"],
        split_counts=entry["split_counts"],
        environment_digest=entry["environment_digest"],
        suite_digest=entry["suite_digest"],
        alk_commit=entry["alk_commit"],
        sealed_at=entry["sealed_at"],
        suite_id=expected_suite_id,
    ).exists()


def _resolve_system_suite(suite_digest: str) -> HarnessSuiteRelease | None:
    if not suite_digest:
        return None
    return HarnessSuiteRelease._base_manager.filter(
        organization=None, digest=suite_digest
    ).first()


def _upsert_entry(validated: dict[str, Any]) -> bool:
    """Persist one validated catalog entry; returns True if linked to a system suite."""
    suite_obj = _resolve_system_suite(validated["suite_digest"])
    defaults = {
        "spdx": validated["spdx"],
        "commercial_use": validated["commercial_use"],
        "license_text_sha256": validated["license_text_sha256"],
        "attribution": validated["attribution"],
        "evaluation_only": validated["evaluation_only"],
        "domain": validated["domain"],
        "module": validated["module"],
        "backed_task_count": validated["backed_task_count"],
        "upstream_total_tasks": validated["upstream_total_tasks"],
        "split_counts": validated["split_counts"],
        "environment_digest": validated["environment_digest"],
        "suite_digest": validated["suite_digest"],
        "alk_commit": validated["alk_commit"],
        "sealed_at": validated["sealed_at"],
        "suite": suite_obj,
    }
    with transaction.atomic():
        RlCatalogEntry.objects.update_or_create(
            name=validated["name"],
            defaults=defaults,
        )
    return suite_obj is not None


def seed_rl_catalog(
    *,
    manifest_path: Path | str | None = None,
    dry_run: bool = False,
    only: Collection[str] | str | None = None,
    prune_stale: bool = False,
) -> Seeded:
    """Idempotently seed ``RlCatalogEntry`` rows from ALK's catalog manifest.

    - Unchanged entries are recorded in ``seeded.present`` with zero DB writes.
    - Invalid entries (e.g., non-hostable license marked ``commercial_use=True``,
      mismatched SPDX hash) are isolated in ``seeded.failed`` without aborting others.
    - ``dry_run=True`` validates and classifies every entry without writing any DB row.
    """
    document = load_catalog_manifest(manifest_path)
    canonical_hashes = canonical_spdx_sha256_map()
    seeded = Seeded()

    only_set: set[str] | None = None
    if only is not None:
        if isinstance(only, str):
            only_set = {only.strip()} if only.strip() else set()
        else:
            only_set = {str(item).strip() for item in only if str(item).strip()}

    manifest_names: set[str] = set()
    for index, raw_entry in enumerate(document["entries"]):
        raw_name = (
            str(raw_entry.get("name") or "").strip()
            if isinstance(raw_entry, Mapping)
            else ""
        )
        entry_label = raw_name or f"entry[{index}]"
        if raw_name:
            manifest_names.add(raw_name)
        if only_set is not None and raw_name not in only_set:
            continue
        try:
            validated = validate_catalog_entry(
                raw_entry, canonical_hashes=canonical_hashes
            )
            name = validated["name"]
            if registered(validated):
                seeded.present.append(name)
                continue
            if dry_run:
                seeded.registered.append(name)
                continue
            linked_suite = _upsert_entry(validated)
            seeded.registered.append(name)
            if linked_suite:
                seeded.locked.append(name)
        except Exception as exc:  # noqa: BLE001 - isolate per-entry failures
            reason = str(exc) or type(exc).__name__
            logger.warning("rl_catalog_entry_not_seeded", name=entry_label, error=reason)
            seeded.failed[entry_label] = reason

    if prune_stale and not dry_run and only_set is None:
        RlCatalogEntry.objects.exclude(name__in=manifest_names).delete()

    return seeded


def serialize_catalog_metadata(entry: Mapping[str, Any] | RlCatalogEntry) -> dict[str, Any]:
    """Build the standard read-only catalog metadata dict for API responses."""
    if isinstance(entry, RlCatalogEntry):
        spdx = entry.spdx
        commercial_use = bool(entry.commercial_use)
        return {
            "license_spdx": spdx,
            "license_label": license_label_for(spdx, commercial_use),
            "commercial_use": commercial_use,
            "backed_task_count": int(entry.backed_task_count),
            "upstream_total_tasks": int(entry.upstream_total_tasks),
            "evaluation_only": bool(entry.evaluation_only),
            "domain": entry.domain or None,
            "module": entry.module or None,
            "attribution": entry.attribution or None,
        }
    spdx = str(entry.get("spdx") or "")
    commercial_use = bool(entry.get("commercial_use", False))
    return {
        "license_spdx": spdx or None,
        "license_label": license_label_for(spdx, commercial_use) if spdx else None,
        "commercial_use": commercial_use,
        "backed_task_count": int(entry.get("backed_task_count") or 0),
        "upstream_total_tasks": int(entry.get("upstream_total_tasks") or 0),
        "evaluation_only": bool(entry.get("evaluation_only", False)),
        "domain": str(entry.get("domain") or "") or None,
        "module": str(entry.get("module") or "") or None,
        "attribution": str(entry.get("attribution") or "") or None,
    }


def _manifest_entries_by_name() -> dict[str, dict[str, Any]]:
    try:
        doc = load_catalog_manifest()
    except CatalogSeedError:
        return {}
    out: dict[str, dict[str, Any]] = {}
    for item in doc.get("entries") or ():
        if isinstance(item, Mapping) and item.get("name"):
            name = str(item["name"]).strip()
            out[name] = serialize_catalog_metadata(item)
    return out


def catalog_metadata_index() -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Return read-only ``(by_name, by_suite_digest)`` metadata maps (zero DB writes).

    Reads from ``RlCatalogEntry`` first; falls back to the pinned manifest for any
    entries not yet seeded so read endpoints remain zero-write and deterministic.
    """
    by_name = _manifest_entries_by_name()
    by_suite_digest: dict[str, dict[str, Any]] = {}
    try:
        for row in RlCatalogEntry.objects.all():
            payload = serialize_catalog_metadata(row)
            by_name[row.name] = payload
            if row.suite_digest:
                by_suite_digest[row.suite_digest] = payload
    except DatabaseError as exc:
        # Table may not exist yet in isolated unit-test environments without migrations.
        logger.warning(
            "rl_catalog_metadata_index_db_unavailable",
            error=str(exc) or type(exc).__name__,
        )
    return by_name, by_suite_digest


_NAME_ALIASES: dict[str, str] = {
    "portsim": "portsim_barcelona",
    "airops": "airops_bts",
    "openai_math": "openai_math_lean",
    "fleurs": "fleurs_asr",
    "sarvam_ocr": "sarvam_indic_ocr",
    "geoguesser": "street_geolocation",
    "retroenv": "retro_env",
}


def lookup_catalog_metadata(
    *,
    name: str | None = None,
    suite_digest: str | None = None,
    is_system: bool = False,
    by_name: Mapping[str, dict[str, Any]] | None = None,
    by_suite_digest: Mapping[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Resolve catalog license & backed-count metadata for system/builtin or digest-matched releases.

    Name/alias lookup is permitted ONLY when ``is_system=True`` so an arbitrary org-owned
    release named e.g. ``wordle`` cannot inherit ALK's license badge or task counts without
    matching a seeded ``suite_digest``.
    """
    if not is_system and not suite_digest:
        return None
    if by_name is None or by_suite_digest is None:
        by_name, by_suite_digest = catalog_metadata_index()
    if suite_digest and suite_digest in by_suite_digest:
        return dict(by_suite_digest[suite_digest])
    if is_system and name:
        raw = str(name).strip()
        normalized = raw.lower().replace("-", "_")
        candidates = (raw, raw.lower(), normalized, _NAME_ALIASES.get(normalized, ""))
        for candidate in candidates:
            if candidate and candidate in by_name:
                return dict(by_name[candidate])
    return None
