"""RL path A over an environment built from a user's agent.

A build seals a bundle of the agent's world (managed Postgres, the agent's own tools service) and
a lock pins the pair of versions it was sealed for. The build keeps that pair's authoring archive,
sealed bundle included, under the environment's ``default_pairs``. A trainer's sandbox serves it
from there (ALK ``/rl/serve`` with a ``bundle_root``), with the source of the agent version that
sealed it beside the archive, because the sealed handlers import that source.

A pair with no sealed bundle has nothing to serve, and a compose app has no world a trainer can
play on: each is refused with a code of its own.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from django.core.cache import cache
from minio.error import S3Error

from simulate.models import HarnessAgentVersionRuntime
from simulate.models.harness_versioning import HarnessLockedVersion, HashKind
from simulate.services.harness_versioning import archives
from simulate.services.harness_versioning.versions import SEALED_MANIFEST, _pair_name
from simulate.services.hosted_harness import HostedHarnessError

logger = logging.getLogger(__name__)

_RUNTIME_KIND_CACHE = "rl_built_runtime_kind:v1:"
_RUNTIME_KIND_SECONDS = 7 * 24 * 60 * 60
_MANIFEST_MAX_BYTES = 8 * 1024 * 1024
_COMPOSE = "compose"


def built_pair(lock: HarnessLockedVersion) -> Mapping[str, Any] | None:
    """The authoring archive kept for the lock's pair, when its versions hash trees and the
    archive holds a sealed bundle. Reads only the environment's own metadata."""
    if (lock.environment_version.hash_kind, lock.suite_version.hash_kind) != (
        HashKind.TREE_V1,
        HashKind.TREE_V1,
    ):
        return None
    kept = (
        ((lock.environment.payload or {}).get("metadata") or {}).get("default_pairs")
        or {}
    ).get(_pair_name(lock.environment_version, lock.suite_version))
    if isinstance(kept, dict) and kept.get("key") and kept.get("sealed") is not False:
        return kept
    return None


def _runtime_kind(key: str) -> str | None:
    """The runtime kind of the sealed bundle in a stored authoring archive, or None when it
    cannot be read. An archive never changes under its key, so a kind once read is kept."""
    cached = cache.get(_RUNTIME_KIND_CACHE + key)
    if cached is not None:
        return cached
    try:
        manifest = json.loads(
            archives.stream_members(key, {SEALED_MANIFEST}, _MANIFEST_MAX_BYTES)[
                SEALED_MANIFEST
            ]
        )
        kind = str(manifest["runtime"]["kind"])
    except Exception:  # noqa: BLE001 - one unreadable archive must not fail a listing
        logger.warning("rl built bundle unreadable key=%s", key, exc_info=True)
        return None
    cache.set(_RUNTIME_KIND_CACHE + key, kind, _RUNTIME_KIND_SECONDS)
    return kind


def _not_built() -> HostedHarnessError:
    return HostedHarnessError(
        "environment_not_built",
        "This environment has no sealed bundle for its locked versions; build it,"
        " then lock it.",
        status_code=409,
    )


def refusal(lock: HarnessLockedVersion) -> HostedHarnessError | None:
    """Why a lock of an authored environment cannot be played, or None when it can."""
    pair = built_pair(lock)
    kind = _runtime_kind(pair["key"]) if pair is not None else None
    if kind is None:
        return _not_built()
    if kind == _COMPOSE:
        return HostedHarnessError(
            "environment_compose_unsupported",
            "This environment runs as a compose app, which has no world a trainer can play on.",
            status_code=422,
        )
    return None


def staged_archives(lock: HarnessLockedVersion) -> list[tuple[str, bytes]]:
    """What a trainer's sandbox unpacks to serve a built lock, each under its part's name:
    the pair's authoring archive, and the ``source/``-rooted source of the agent version that
    sealed it (the environment's own agent for an entry kept before agents were named)."""
    from simulate.services.agent_reading_sandbox import version_source
    from simulate.services.harness_versioning.backfill import effective_runtime
    from simulate.services.hosted_harness_gateway import acquire_source_archive

    pair = built_pair(lock)
    if pair is None:
        raise _not_built()
    job = lock.environment
    try:
        authoring = archives.get_archive(pair["key"])
    except S3Error as exc:
        if exc.code != "NoSuchKey":
            raise
        raise _not_built() from exc
    runtime = effective_runtime(
        job,
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=pair.get("agent_version_id") or job.agent_version_id
        ).first(),
    )
    source, _commit = acquire_source_archive(
        job.organization_id,
        job.workspace_id,
        version_source(runtime)
        if runtime is not None
        else (job.payload or {}).get("source") or {},
        label=str(lock.id),
    )
    return [("authoring", authoring), ("source", source)]
