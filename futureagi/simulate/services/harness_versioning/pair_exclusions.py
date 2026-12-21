"""Per-pair sealed scenario exclusions read from ``excluded-scenarios.json``.

A sealed bundle for an environment/suite pair may carry an ``excluded-scenarios.json``
record listing scenarios that cannot be graded or run on that pair. Reading it per
pinned pair keeps exclusions scoped to the exact environment and suite combination
without touching pairs that have no exclusions record.
"""

from __future__ import annotations

import json
import tarfile
import zlib
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import structlog
from django.core.cache import cache
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.models.harness_versioning import HarnessAssembledBundle
from simulate.selectors.environment_documents import registration_key
from simulate.services.harness_versioning import archives, assembly
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

# Checked in priority order: sealed bundle root first, then generic-harness copy.
EXCLUDED_SCENARIO_PATHS = (
    "environment-bundle/excluded-scenarios.json",
    "generic-harness/certified-bundle/excluded-scenarios.json",
    "generic-harness/excluded-scenarios.json",
    "excluded-scenarios.json",
)
_EXCLUDED_SCENARIO_PATH_SET = frozenset(EXCLUDED_SCENARIO_PATHS)

_CACHE_PREFIX = "harness_pair_exclusions:v1:"
_CACHE_SECONDS = 7 * 24 * 60 * 60
_RETRY_SECONDS = 5 * 60
_MAX_EXCLUSIONS_BYTES = 2 * 1024 * 1024
_UNREADABLE = {"__unreadable__": True}


@dataclass(frozen=True)
class PairExclusion:
    """One scenario excluded by a sealed pair's ``excluded-scenarios.json`` record."""

    scenario_key: str
    name: str = ""
    code: str = "scenario_excluded"
    message: str = ""
    checks: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()

    def to_cache(self) -> dict[str, Any]:
        return {
            "scenario_key": self.scenario_key,
            "name": self.name,
            "code": self.code,
            "message": self.message,
            "checks": list(self.checks),
            "writes": list(self.writes),
        }

    @classmethod
    def from_cache(cls, data: Mapping[str, Any]) -> PairExclusion:
        return cls(
            scenario_key=str(data["scenario_key"]),
            name=str(data.get("name") or ""),
            code=str(data.get("code") or "scenario_excluded"),
            message=str(data.get("message") or ""),
            checks=tuple(str(item) for item in data.get("checks") or ()),
            writes=tuple(str(item) for item in data.get("writes") or ()),
        )


def parse_excluded_scenarios(raw: bytes) -> dict[str, PairExclusion]:
    """Parse ``excluded-scenarios.json`` bytes into a map keyed by ``scenario_key``.

    Raises ``HostedHarnessError`` (422) when the file is present but malformed.
    """
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HostedHarnessError(
            "excluded_scenarios_invalid",
            "the sealed excluded-scenarios.json record could not be parsed",
            status_code=422,
        ) from exc
    if not isinstance(body, dict) or not isinstance(body.get("scenarios"), list):
        raise HostedHarnessError(
            "excluded_scenarios_invalid",
            "the sealed excluded-scenarios.json record has an invalid shape",
            status_code=422,
        )
    exclusions: dict[str, PairExclusion] = {}
    for item in body["scenarios"]:
        if not isinstance(item, dict):
            raise HostedHarnessError(
                "excluded_scenarios_invalid",
                "the sealed excluded-scenarios.json record has an invalid entry",
                status_code=422,
            )
        raw_key = item.get("scenario_key")
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise HostedHarnessError(
                "excluded_scenarios_invalid",
                "an excluded-scenarios.json entry is missing scenario_key",
                status_code=422,
            )
        key = raw_key.strip()
        checks = item.get("checks")
        writes = item.get("writes")
        if checks is not None and not isinstance(checks, list):
            raise HostedHarnessError(
                "excluded_scenarios_invalid",
                "an excluded-scenarios.json entry has invalid checks",
                status_code=422,
            )
        if writes is not None and not isinstance(writes, list):
            raise HostedHarnessError(
                "excluded_scenarios_invalid",
                "an excluded-scenarios.json entry has invalid writes",
                status_code=422,
            )
        code = str(item.get("code") or item.get("excluded_reason") or "").strip()
        message = str(item.get("message") or item.get("notice") or "").strip()
        exclusions[key] = PairExclusion(
            scenario_key=key,
            name=str(item.get("name") or "").strip(),
            code=code or "scenario_excluded",
            message=message or f"{key} is excluded for this environment and suite pair",
            checks=tuple(str(one) for one in checks or ()),
            writes=tuple(str(one) for one in writes or ()),
        )
    return exclusions


def _read_archive_exclusions(
    object_key: str,
) -> tuple[dict[str, PairExclusion], bool]:
    """Read ``excluded-scenarios.json`` from ``object_key``, cached by immutable key.

    Returns ``(exclusions, readable)`` where ``readable`` is ``False`` only when the
    archive itself could not be read from storage.
    """
    cache_key = _CACHE_PREFIX + object_key
    cached = cache.get(cache_key)
    if cached is not None:
        if cached == _UNREADABLE:
            return {}, False
        if isinstance(cached, list):
            return {
                entry.scenario_key: entry
                for item in cached
                if isinstance(item, Mapping)
                and (entry := PairExclusion.from_cache(item))
            }, True
    try:
        found = archives.stream_members(
            object_key,
            set(_EXCLUDED_SCENARIO_PATH_SET),
            _MAX_EXCLUSIONS_BYTES,
        )
    except (
        KeyError,
        S3Error,
        HTTPError,
        HostedHarnessError,
        ValueError,
        OSError,
        EOFError,
        tarfile.TarError,
        zlib.error,
    ):
        logger.warning(
            "harness_pair_exclusions_unreadable",
            object_key=object_key,
            exc_info=True,
        )
        cache.set(cache_key, _UNREADABLE, _RETRY_SECONDS)
        return {}, False
    raw: bytes | None = None
    for path in EXCLUDED_SCENARIO_PATHS:
        if path in found:
            raw = found[path]
            break
    if raw is None:
        cache.set(cache_key, [], _CACHE_SECONDS)
        return {}, True
    parsed = parse_excluded_scenarios(raw)
    cache.set(
        cache_key,
        [entry.to_cache() for entry in parsed.values()],
        _CACHE_SECONDS,
    )
    return parsed, True


def _ready_bundle_key(
    job_id: Any,
    *,
    assembly_key: str | None = None,
    environment_version_id: UUID | None = None,
    suite_version_id: UUID | None = None,
) -> str | None:
    if job_id is None:
        return None
    rows = HarnessAssembledBundle._base_manager.filter(
        job_id=job_id,
        state=HarnessAssembledBundle.State.READY,
        deleted=False,
    )
    if assembly_key is not None:
        rows = rows.filter(assembly_key=assembly_key)
    else:
        rows = rows.filter(
            environment_version_id=environment_version_id,
            suite_version_id=suite_version_id,
        )
    return (
        rows.exclude(object_key__isnull=True)
        .exclude(object_key="")
        .order_by("-updated_at")
        .values_list("object_key", flat=True)
        .first()
    )


def _pair_archive_keys(
    environment: Any,
    *,
    environment_version_id: UUID | None = None,
    suite_version_id: UUID | None = None,
    pins: Any = None,
) -> list[str]:
    candidates: list[str] = []
    if pins is not None:
        pinned_bundle_key = assembly.pins_bundle_key(pins)
        if pinned_bundle_key:
            key = _ready_bundle_key(environment.id, assembly_key=pinned_bundle_key)
            if key:
                candidates.append(key)
    if environment_version_id is not None and suite_version_id is not None:
        key = _ready_bundle_key(
            environment.id,
            environment_version_id=environment_version_id,
            suite_version_id=suite_version_id,
        )
        if key:
            candidates.append(key)
    default_env_id = getattr(environment, "environment_version_id", None)
    default_suite_id = getattr(environment, "suite_version_id", None)
    is_default_pair = (environment_version_id is None and suite_version_id is None) or (
        environment_version_id == default_env_id
        and suite_version_id == default_suite_id
    )
    if is_default_pair:
        metadata = (getattr(environment, "payload", None) or {}).get("metadata") or {}
        sealed_key = archives.own_sealed_key(environment, metadata)
        if sealed_key:
            candidates.append(sealed_key)
        authoring_key = archives.own_authoring_key(environment)
        if authoring_key:
            candidates.append(authoring_key)
    return list(dict.fromkeys(candidates))


def pair_exclusions(
    environment: Any,
    *,
    environment_version: Any = None,
    suite_version: Any = None,
    environment_version_id: UUID | None = None,
    suite_version_id: UUID | None = None,
    pins: Any = None,
) -> dict[str, PairExclusion]:
    """Sealed exclusions for the pinned environment/suite pair, keyed by scenario key.

    Returns an empty dict when the pair has no sealed ``excluded-scenarios.json``.
    """
    env_ver = (
        environment_version
        if environment_version is not None
        else getattr(pins, "environment_version", None)
    )
    suite_ver = (
        suite_version
        if suite_version is not None
        else getattr(pins, "suite_version", None)
    )
    env_id = (
        environment_version_id
        if environment_version_id is not None
        else getattr(env_ver, "id", None)
    )
    suite_id = (
        suite_version_id
        if suite_version_id is not None
        else getattr(suite_ver, "id", None)
    )
    if (
        pins is None
        and env_id is None
        and suite_id is None
        and getattr(environment, "payload", None) is None
    ):
        return {}
    if getattr(environment, "organization_id", None) is None and pins is None:
        return {}
    for object_key in _pair_archive_keys(
        environment,
        environment_version_id=env_id,
        suite_version_id=suite_id,
        pins=pins,
    ):
        exclusions, readable = _read_archive_exclusions(object_key)
        if readable:
            return exclusions
    return {}


def pair_excluded_keys(
    environment: Any,
    *,
    environment_version: Any = None,
    suite_version: Any = None,
    environment_version_id: UUID | None = None,
    suite_version_id: UUID | None = None,
    pins: Any = None,
) -> frozenset[str]:
    """Normalized registration keys of scenarios excluded for the pinned pair."""
    exclusions = pair_exclusions(
        environment,
        environment_version=environment_version,
        suite_version=suite_version,
        environment_version_id=environment_version_id,
        suite_version_id=suite_version_id,
        pins=pins,
    )
    return frozenset(
        token for key in exclusions for token in (key, registration_key(key)) if token
    )


def refuse_excluded_scenarios(
    scenario_keys: Iterable[str],
    exclusions: Mapping[str, PairExclusion],
    *,
    ignore: Collection[str] = (),
) -> None:
    """Raise 422 ``scenario_excluded`` when any explicitly picked key is excluded.

    Keys in ``ignore`` (such as held-back keys hidden from a coding agent) are skipped
    so callers never disclose whether a hidden key is excluded.
    """
    if not exclusions:
        return
    ignored = frozenset(ignore)
    refused = [key for key in scenario_keys if key in exclusions and key not in ignored]
    if not refused:
        return
    reasons = "; ".join(
        exclusions[key].message or f"{key} ({exclusions[key].code})" for key in refused
    )
    raise HostedHarnessError(
        "scenario_excluded",
        f"excluded scenarios cannot be run for this environment and suite pair:"
        f" {reasons}",
        status_code=422,
        details={
            "scenario_keys": refused,
            "exclusions": {
                key: {
                    "code": exclusions[key].code,
                    "message": exclusions[key].message,
                    **(
                        {"checks": list(exclusions[key].checks)}
                        if exclusions[key].checks
                        else {}
                    ),
                    **(
                        {"writes": list(exclusions[key].writes)}
                        if exclusions[key].writes
                        else {}
                    ),
                }
                for key in refused
            },
        },
    )


def exclusion_warning(
    exclusions: Mapping[str, PairExclusion],
    *,
    hidden: Collection[str] = (),
) -> dict[str, Any] | None:
    """Build the ``scenarios_excluded`` run warning for visible excluded scenarios."""
    if not exclusions:
        return None
    hidden_keys = frozenset(hidden)
    affected = sorted(key for key in exclusions if key not in hidden_keys)
    if not affected:
        return None
    count = len(affected)
    verb = "scenarios are" if count != 1 else "scenario is"
    return {
        "code": "scenarios_excluded",
        "message": (
            f"{count} {verb} excluded for this environment and suite pair"
            " and will be left out"
        ),
        "piece": "suite",
        "scenario_keys": affected,
    }
