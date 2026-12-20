"""RL path A over an environment built from a user's agent.

A build seals a bundle of the agent's world (managed Postgres, the agent's own tools service) and
a lock pins the pair of versions it was sealed for. The pair's authoring archive, sealed bundle
included, is found as a rollback finds it (``versions.sealed_pair``), so path A and the
environment's own history agree on which lock can be played and on which agent's bundle serves
it. A trainer's sandbox serves that archive (ALK ``/rl/serve`` with a ``bundle_root``), with the
source of the agent that sealed it beside it, because the sealed handlers import that source.

A pair with no sealed bundle has nothing to serve, and a compose app has no world a trainer can
play on: each is refused with a code of its own. A storage outage is a refusal that says so and is
retryable, never a verdict on the bundle.
"""

from __future__ import annotations

import copy
import gzip
import json
import tarfile
import zlib
from collections.abc import Mapping
from typing import Any

import structlog
from django.core.cache import cache
from django.db.models import BooleanField, ExpressionWrapper, Q
from minio.error import S3Error

from simulate.models import HarnessAgentVersionRuntime
from simulate.models.harness_versioning import HarnessLockedVersion, HashKind
from simulate.services.harness_versioning import archives, assembly, versions
from simulate.services.harness_versioning.versions import SEALED_MANIFEST
from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

_RUNTIME_KIND_CACHE = "rl_built_runtime_kind:v1:"
_RUNTIME_KIND_SECONDS = 7 * 24 * 60 * 60
_UNSERVED_CACHE = "rl_built_unserved:v1:"
_UNSERVED_SECONDS = 7 * 24 * 60 * 60
_TOOLS_CACHE = "rl_built_tools:v1:"
_TOOLS_SECONDS = 7 * 24 * 60 * 60
_MANIFEST_MAX_BYTES = 8 * 1024 * 1024
_MAX_UNSERVED_BYTES = 1024 * 1024
_COMPOSE = "compose"
# What reading a stored bundle raises when it is not a bundle: a manifest without its fields,
# or an archive that is not a readable tarball. A missing object and a storage outage are
# S3Errors and told apart by ``assembly.is_transient``.
_NOT_A_BUNDLE = (
    KeyError,
    TypeError,
    ValueError,
    EOFError,
    zlib.error,
    tarfile.TarError,
    gzip.BadGzipFile,
    HostedHarnessError,
)


def is_built(lock: HarnessLockedVersion) -> bool:
    """Whether the lock's versions hash their trees: it locks an environment built from an
    agent, not one started from sealed releases."""
    return (lock.environment_version.hash_kind, lock.suite_version.hash_kind) == (
        HashKind.TREE_V1,
        HashKind.TREE_V1,
    )


def sealed_pair(lock: HarnessLockedVersion) -> Any | None:
    """The lock pair's archive with a sealed bundle the environment's agent replays, or None."""
    if not is_built(lock):
        return None
    job = lock.environment
    return versions.sealed_pair(
        job,
        (job.payload or {}).get("metadata") or {},
        lock.environment_version,
        lock.suite_version,
        agent_version_id=lock.agent_version_id,
    )


def _not_a_bundle(exc: Exception) -> bool:
    if isinstance(exc, S3Error):
        return not assembly.is_transient(exc)
    return isinstance(exc, _NOT_A_BUNDLE)


def _runtime_kind(key: str) -> str | None:
    """The runtime kind of the sealed bundle in a stored authoring archive, or None when the
    archive is gone or is not a bundle. A storage outage raises. An archive never changes
    under its key, so a kind once read is kept."""
    cached = cache.get(_RUNTIME_KIND_CACHE + key)
    if cached is not None:
        return str(cached)
    try:
        manifest = json.loads(
            archives.stream_members(key, {SEALED_MANIFEST}, _MANIFEST_MAX_BYTES)[
                SEALED_MANIFEST
            ]
        )
        kind = str(manifest["runtime"]["kind"])
    except Exception as exc:
        if not _not_a_bundle(exc):
            raise
        logger.warning("rl_built_bundle_unreadable", key=key, exc_info=True)
        return None
    cache.set(_RUNTIME_KIND_CACHE + key, kind, _RUNTIME_KIND_SECONDS)
    return kind


def not_built() -> HostedHarnessError:
    return HostedHarnessError(
        "environment_not_built",
        "This environment has no sealed bundle for its locked versions; build it,"
        " then lock it.",
        status_code=409,
    )


def cua_rl_refusal(job: Any) -> HostedHarnessError | None:
    """Refuse RL serving when ``job`` targets live websites or lacks passing CUA certification.

    Applies to every RL lock (both release-backed and built-from-agent); eval runs never call this.
    """
    from simulate.services.browser_surface import (
        detect_surface_kind,
        has_live_sites,
        is_cua_certification_passed,
    )
    from simulate.services.hosted_harness import (
        authored_contract_data,
        stage_output_data,
    )

    payload = getattr(job, "payload", None)
    contract = authored_contract_data(job)
    if has_live_sites(payload, contract, is_payload=True):
        return HostedHarnessError(
            "environment_live_site",
            "This environment targets live websites; it can run evals but cannot be served for RL.",
            status_code=409,
        )
    cert = stage_output_data(job, "cua_certification")
    if isinstance(cert, Mapping):
        if not is_cua_certification_passed(cert):
            return HostedHarnessError(
                "environment_cua_uncertified",
                "This environment failed CUA certification; it can run evals but cannot be served for RL.",
                status_code=409,
            )
    elif detect_surface_kind(payload, contract, is_payload=True) is not None:
        return HostedHarnessError(
            "environment_cua_uncertified",
            "This environment has no CUA certification; it can run evals but cannot be served for RL.",
            status_code=409,
        )
    return None


def refusal(lock: HarnessLockedVersion) -> HostedHarnessError | None:
    """Why a lock of an authored environment cannot be played, or None when it can. The
    refusal of a storage outage is ``retryable``: the lock may be fine."""
    try:
        pair = sealed_pair(lock)
        kind = None if pair is None else _runtime_kind(pair.key)
    except Exception as exc:
        if not assembly.is_transient(exc):
            raise
        logger.warning(
            "rl_built_bundle_store_unavailable", lock_id=str(lock.id), exc_info=True
        )
        return HostedHarnessError(
            "environment_unavailable",
            "The environment's bundle could not be read right now; retry.",
            status_code=503,
            retryable=True,
        )
    if kind is None:
        return not_built()
    if kind == _COMPOSE:
        return HostedHarnessError(
            "environment_compose_unsupported",
            "This environment runs as a compose app, which has no world a trainer can play on.",
            status_code=422,
        )
    return cua_rl_refusal(lock.environment)


def _agent_runtime(
    job, *, agent_version_id: Any = None, credential_blob: bool = True
) -> Any | None:
    """The facts the target agent (defaulting to the environment's) runs with. Without
    ``credential_blob`` the row comes without its blob, for a caller that only needs the
    bundle key."""
    from simulate.services.harness_versioning.backfill import effective_runtime

    target_id = agent_version_id or job.agent_version_id
    if not target_id:
        return None
    rows = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=target_id
    )
    if not credential_blob:
        # Whether a discarded row was a legacy one, without reading its blob.
        rows = rows.defer("credential_blob").annotate(
            blobless=ExpressionWrapper(
                Q(credential_blob__isnull=True) | Q(credential_blob=""),
                output_field=BooleanField(),
            )
        )
    return effective_runtime(job, rows.first())


def staged_archives(lock: HarnessLockedVersion) -> list[tuple[str, bytes]]:
    """What a trainer's sandbox unpacks to serve a built lock, each under its part's name:
    the pair's authoring archive, and the ``source/``-rooted source of the environment's
    agent, the one whose sealed bundle the archive holds."""
    from simulate.services.agent_reading_sandbox import version_source
    from simulate.services.hosted_harness_gateway import acquire_source_archive

    pair = sealed_pair(lock)
    if pair is None:
        raise not_built()
    job = lock.environment
    try:
        authoring = archives.get_archive(pair.key)
    except S3Error as exc:
        if assembly.is_transient(exc):
            raise
        raise not_built() from exc
    runtime = _agent_runtime(job, agent_version_id=lock.agent_version_id)
    source, _commit = acquire_source_archive(
        job.organization_id,
        job.workspace_id,
        version_source(runtime)
        if runtime is not None
        else (job.payload or {}).get("source") or {},
        label=str(lock.id),
    )
    return [("authoring", authoring), ("source", source)]


def serve_secrets(lock: HarnessLockedVersion) -> dict[str, dict[str, str]]:
    """The agent's configured secrets and environment as ``/rl/serve`` takes them, alias to
    its purpose and value: what a hosted run of the lock's environment resolves for its
    pinned agent (falling back to the environment's default for older locks), by the same
    resolver. Empty when the agent has none."""
    from simulate.services.harness_agent_versions import (
        own_credential_set,
        version_credential_names,
    )
    from simulate.services.harness_credentials import agent_version_secret_ref
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver

    job = lock.environment
    refs = ((job.payload or {}).get("agent") or {}).get("secret_refs") or {}
    resolve_job = job
    if lock.agent_version_id is not None:
        runtime = _agent_runtime(job, agent_version_id=lock.agent_version_id)
        if runtime is not None and own_credential_set(runtime):
            refs = {
                name: agent_version_secret_ref(name)
                for name in version_credential_names(runtime)
            }
            resolve_job = copy.copy(job)
            payload = dict(job.payload or {})
            payload["agent"] = {
                **(payload.get("agent") or {}),
                "secret_refs": refs,
            }
            resolve_job.payload = payload
    resolver = PlatformSecretResolver()
    resolved = (
        resolver.resolve(resolve_job, agent_version_id=lock.agent_version_id)
        if lock.agent_version_id is not None
        else resolver.resolve(resolve_job)
    )
    return {
        alias: {"purpose": refs[alias]["purpose"], "value": value}
        # ALK refuses an empty value, and an agent reads an empty one as unset.
        for alias, value in resolved.items()
        if value
    }


def _bundle_key(lock: HarnessLockedVersion) -> str:
    """The assembly key of the agent bundle currently serving ``lock``, or ``""``."""
    runtime = _agent_runtime(lock.environment, agent_version_id=lock.agent_version_id)
    return (
        ""
        if runtime is None
        else assembly.bundle_key(runtime, lock.environment_version, lock.suite_version)
    )


def _unserved_key(lock: HarnessLockedVersion, digest: str | None = None) -> str:
    """One sandbox's answer holds for the lock and the sealed bundle digest the agent runs
    for it: another agent's bundle or a rebuilt digest gets its own cache entry."""
    if digest is None:
        digest, _ = active_bundle_identity(lock)
    return f"{_UNSERVED_CACHE}{lock.id}:{digest}"


def _tools_key(lock: HarnessLockedVersion, digest: str | None = None) -> str:
    if digest is None:
        digest, _ = active_bundle_identity(lock)
    return f"{_TOOLS_CACHE}{lock.id}:{digest}"


def active_bundle_identity(
    lock: HarnessLockedVersion,
) -> tuple[str, dict[str, Any] | None]:
    """The active ``bundle_digest`` and ``rl_certify_data`` for ``lock`` (zero archive reads).

    Uses ``HarnessAssembledBundle.bundle_digest`` when a READY bundle row exists so in-place
    rebuilds under the same ``assembly_key`` invalidate cached certify data immediately.
    Falls back to ``assembly_key`` when no READY bundle row exists (legacy locks).
    """
    bundle = _bundle_key(lock)
    if not bundle:
        return "", None
    from simulate.models.harness_versioning import HarnessAssembledBundle

    row = (
        HarnessAssembledBundle._base_manager.filter(
            job_id=lock.environment_id,
            assembly_key=bundle,
            state=HarnessAssembledBundle.State.READY,
            deleted=False,
        )
        .order_by("-updated_at")
        .values("bundle_digest", "rl_certify_data")
        .first()
    )
    if row is None:
        return bundle, None
    digest = row.get("bundle_digest") or bundle
    data = row.get("rl_certify_data")
    return str(digest), (data if isinstance(data, dict) else None)


def pair_unserved(
    job: Any, environment_version: Any, suite_version: Any
) -> frozenset[str]:
    """The scenario keys the pair's sealed bundle says a trainer's sandbox cannot serve, as
    its build listed them (``rl_certify_data``), for the environment's own agent.

    Read before a lock exists, so a lock can split only what will be played. A bundle whose
    build listed nothing takes what a sandbox of an earlier lock of the same pair and
    bundle reported instead. Empty for a pair that is not built from an agent, has no READY
    bundle, or about which neither says anything: such a pair locks as before. No archive
    is read."""
    kinds = (
        getattr(environment_version, "hash_kind", None),
        getattr(suite_version, "hash_kind", None),
    )
    if kinds != (HashKind.TREE_V1, HashKind.TREE_V1):
        return frozenset()
    # A lock preview calls this, and it never reads the agent's credential blob.
    runtime = _agent_runtime(job, credential_blob=False)
    if runtime is None:
        return frozenset()
    from simulate.models.harness_versioning import HarnessAssembledBundle

    key = assembly.bundle_key(runtime, environment_version, suite_version)
    row = (
        HarnessAssembledBundle._base_manager.filter(
            job_id=job.id,
            assembly_key=key,
            state=HarnessAssembledBundle.State.READY,
            deleted=False,
        )
        .order_by("-updated_at")
        .values("bundle_digest", "rl_certify_data")
        .first()
    )
    if row is None:
        return frozenset()
    data = row["rl_certify_data"]
    unserved = data.get("unserved") if isinstance(data, dict) else None
    if not isinstance(unserved, dict):
        # A report is about one bundle: a row without a digest has none to match it with.
        digest = row["bundle_digest"]
        reported = (
            _reported_unserved(job, environment_version, suite_version, digest)
            if digest
            else {}
        )
        from_validation = _validation_unserved(job, environment_version, suite_version)
        unserved = {**from_validation, **reported}
    return frozenset(map(str, unserved))


def _validation_unserved(
    job: Any, environment_version: Any, suite_version: Any
) -> dict[str, str]:
    """Scenarios not ``runnable`` according to ``scenario_lifecycle`` when a
    ``HarnessSuiteValidation`` row exists for the pair.

    Proved scenarios (``active``), judged-only scenarios (``kept_as_written``), and
    ``validation_unavailable`` stay servable. Temporary ``storage_unreadable``
    failures raise a retryable 503 instead of dropping scenarios into unserved.
    ``proofs_unread`` falls through to ``not runnable(view)`` with its own reason.
    """
    from simulate.models.harness_versioning import HarnessSuiteValidation

    if not HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version_id=suite_version.id,
        environment_version_id=environment_version.id,
        deleted=False,
    ).exists():
        return {}

    from simulate.services.harness_scenario_lifecycle import (
        runnable,
        scenario_lifecycle,
    )

    views = scenario_lifecycle(
        job,
        suite_version=suite_version,
        environment_version=environment_version,
    )
    unserved: dict[str, str] = {}
    for key, view in views.items():
        if view.get("reason") == "storage_unreadable":
            raise HostedHarnessError(
                "environment_unavailable",
                "Could not read validation state right now; retry.",
                status_code=503,
                retryable=True,
            )
        if not runnable(view):
            unserved[str(key)] = str(view.get("reason") or "not_proved")
    return unserved


def _reported_unserved(
    job: Any, environment_version: Any, suite_version: Any, digest: str
) -> dict[str, Any]:
    """What a sandbox of the newest earlier lock of the pair reported it cannot serve
    (``remember_unserved``), when that lock ran the bundle ``digest``. ``{}`` without one."""
    reports = (
        HarnessLockedVersion.no_workspace_objects.filter(
            environment_id=job.id,
            environment_version_id=environment_version.id,
            suite_version_id=suite_version.id,
            rl_unserved__isnull=False,
        )
        .order_by("-locked_at")
        .values_list("rl_unserved", flat=True)
    )
    for stored in reports[:5]:
        if (
            isinstance(stored, dict)
            and stored.get("bundle_digest") == digest
            and isinstance(stored.get("unserved"), dict)
        ):
            return dict(stored["unserved"])
    return {}


def _filter_unserved_to_lock(
    lock: HarnessLockedVersion, raw: Mapping[str, Any]
) -> dict[str, str]:
    from simulate.services.harness_versioning.locked_versions import (
        locked_version_splits,
    )

    splits = locked_version_splits(lock.id).splits
    return {str(k): str(v) for k, v in raw.items() if k in splits}


def remember_unserved(
    lock: HarnessLockedVersion,
    unserved: Mapping[str, Any],
    *,
    bundle_digest: str | None = None,
) -> None:
    """Keep which of the lock's scenarios a sandbox said it cannot serve, each with why.

    Validates ``dict[str, str]`` shape, enforces a 1 MiB cap, filters to the lock's
    scenarios, and never raises so a malformed report never crashes boot.
    """
    try:
        if not isinstance(unserved, Mapping) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in unserved.items()
        ):
            logger.warning(
                "rl_built_remember_unserved_rejected",
                lock_id=str(lock.id),
                reason="invalid_shape",
            )
            return
        if len(json.dumps(dict(unserved)).encode("utf-8")) > _MAX_UNSERVED_BYTES:
            logger.warning(
                "rl_built_remember_unserved_rejected",
                lock_id=str(lock.id),
                reason="too_large",
            )
            return
        filtered = _filter_unserved_to_lock(lock, unserved)
        digest = bundle_digest or active_bundle_identity(lock)[0]
        cache.set(_unserved_key(lock, digest), filtered, _UNSERVED_SECONDS)
        HarnessLockedVersion.no_workspace_objects.filter(id=lock.id).update(
            rl_unserved={"bundle_digest": digest, "unserved": filtered}
        )
    except Exception:
        logger.warning(
            "rl_built_remember_unserved_failed",
            lock_id=str(lock.id),
            exc_info=True,
        )


def _resolve_unserved(lock: HarnessLockedVersion) -> dict[str, str] | None:
    """Return unserved scenarios for the active bundle if recorded, else ``None``."""
    digest, data = active_bundle_identity(lock)
    cached = cache.get(_unserved_key(lock, digest))
    if isinstance(cached, dict):
        return {str(k): str(v) for k, v in cached.items()}
    stored = lock.rl_unserved
    if (
        isinstance(stored, dict)
        and stored.get("bundle_digest") == digest
        and isinstance(stored.get("unserved"), dict)
    ):
        return {str(k): str(v) for k, v in stored["unserved"].items()}
    if isinstance(data, dict) and isinstance(data.get("unserved"), dict):
        filtered = _filter_unserved_to_lock(lock, data["unserved"])
        cache.set(_unserved_key(lock, digest), filtered, _UNSERVED_SECONDS)
        return filtered
    return None


def unserved_known(lock: HarnessLockedVersion) -> bool:
    """True when an unserved-scenarios report is recorded for ``lock``'s active bundle."""
    return _resolve_unserved(lock) is not None


def unserved(lock: HarnessLockedVersion) -> Mapping[str, str]:
    """The scenarios of this lock and bundle that cannot be served, with why.

    Reads Redis first (so live sandbox ``remember_unserved`` reports win), then the lock's
    persisted ``rl_unserved`` (when matching the active ``bundle_digest``), and finally the
    READY ``HarnessAssembledBundle.rl_certify_data`` (warming only Redis; never writes DB on
    GET and never reads archives).
    """
    resolved = _resolve_unserved(lock)
    return resolved if resolved is not None else {}


def published_tools(lock: HarnessLockedVersion) -> dict[str, Any]:
    """The published tools and speech_tool name for a built lock, with zero archive or DB writes."""
    digest, data = active_bundle_identity(lock)
    cached = cache.get(_tools_key(lock, digest))
    if assembly.valid_published_tools(cached):
        return cached
    pt = data.get("published_tools") if isinstance(data, dict) else None
    if assembly.valid_published_tools(pt):
        payload = {
            "tools": [dict(tool) for tool in pt["tools"]],
            "speech_tool": pt["speech_tool"],
        }
        cache.set(_tools_key(lock, digest), payload, _TOOLS_SECONDS)
        return payload
    raise HostedHarnessError(
        "tools_not_cached",
        "Tools listing is not available for this legacy lock; rebuild the environment, or open a session and call /tools once READY.",
        status_code=409,
    )
