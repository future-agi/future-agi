"""Assemble a pinned run's authoring tree and cache the sealed bundle it replays.

A run pinned to agent A, environment E and suite S looks its bundle up by
``assembly_key(A, E, S)``. A ready row is a hit: the run replays the cached bundle. Any
other row is a miss: a run of the environment's defaults runs them as before; one pinned
to other versions certifies E and S itself, when that is enabled, and fills the row for
the next run.
"""

from __future__ import annotations

import copy
import functools
import json
import re
import tarfile
import uuid
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from typing import Any, TypeGuard

import structlog
from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    PROVIDER_IMPORT_CONNECTORS,
    blocked_hosts_from,
)
from simulate.models import (
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_versioning import archives, hashing
from simulate.services.hosted_harness import (
    HostedHarnessError,
    LaunchOutdated,
    attempt_superseded,
    check_launch_cycle,
    launch_cycle,
    launch_superseded,
    lock_environment_of,
)
from simulate.services.hosted_sandbox.base import SandboxCommandStep
from simulate.services.hosted_sandbox.guest_files import (
    read_archive_to_spool,
    read_file_head,
)

logger = structlog.get_logger(__name__)

CERTIFICATE = "runtime-validation.json"
TOOL_CERTIFICATION = "generic-harness/tool-certification.json"
ACTION_CERTIFICATION = "generic-harness/action-certification.json"
# Each tool call the qualification conversation made that reached the test world.
TOOL_ROUTING = "generic-harness/tool-routing-observations.json"
# The world door's sealed per-worker allow-lists.
PERMISSIONS_FILE_PATH = "environment-bundle/generated/tool-proxy/permissions.json"
# What ALK decided for this build: whether the door stands and on which surface, or why not; each worker's limits and
# the workers each scenario relies on; and each sealed world action's tool.
DOOR_OUTCOME_PATH = "environment-bundle/door.json"
WORKER_LIMITS_PATH = "environment-bundle/worker-limits.json"
ACTIONS_FILE_PATH = "environment-bundle/generated/tool-proxy/actions.json"
SEALED_MANIFEST = "environment-bundle/manifest.json"
# What a build stamps as its manifest's `sealed_from`; a chat's reseal stamps the digest of the tree it sealed.
BUILD_SEAL = "build"
BUNDLE_ROOT = "environment-bundle/"
CERTIFY_JOB_PATH = "/work/certify-job.json"
CERTIFY_REPORT_PATH = "/work/authoring/certify-report.json"
ACTION_CERTIFICATION_PATH = "/work/authoring/generic-harness/action-certification.json"
# The suite index as assembled; certifying prunes /work/authoring/scenarios.json in place.
SUITE_INDEX_PATH = "/work/suite-scenarios.json"
# Run-only fields the certify job must not carry: it certifies the whole suite once.
_CERTIFY_DROPPED = (
    "execution_manifest",
    "selected_scenario_keys",
    "trials",
    "simulation_only",
)
_MISSING_CODES = frozenset({"NoSuchKey", "NoSuchBucket"})
_SOURCE_DIGEST = re.compile(r"[0-9a-f]{64}")
_BUNDLE_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_FILL_ARCHIVE = "/tmp/harness-bundle-fill.tar.gz"
_FILL_LIST = "/tmp/harness-bundle-fill.list"
# A fill runs inside a poll, which has five minutes in all.
_FILL_EXEC_TIMEOUT_SECONDS = 60
_FILL_DOWNLOAD_TIMEOUT_SECONDS = 60
_CERTIFY_REPORT_TIMEOUT_SECONDS = 15
# Single-flight lease stored on a pending HarnessAssembledBundle row while one run
# certifies it so parallel repeats wait and reuse the sealed bundle instead of running
# duplicate --certify-only sandboxes.
CERTIFY_CLAIM_KEY = "certify_claim"
# On an assembled run, the number of its last launch; on a claim, that of the launch
# which made it.
LAUNCH_NUMBER = "launch_number"
DEFAULT_CERTIFY_CLAIM_TTL_SECONDS = 360
DEFAULT_CERTIFY_WAIT_SECONDS = 5.0
_RESET = {
    "state": HarnessAssembledBundle.State.PENDING,
    "object_key": None,
    "sha256": None,
    "size": None,
    "bundle_digest": None,
    "certificate": None,
    "certification_files": None,
    "built_by_attempt": None,
    "error": None,
}
_LAUNCH_MEMO_KEYS = (
    "outcome",
    "cached",
    "archive_key",
    "source_digest",
    "bundle_object_key",
    "notice",
)


def certify_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_BUNDLE_CERTIFY_ENABLED", False))


def certify_claim_ttl_seconds() -> int:
    raw = getattr(
        settings,
        "HARNESS_BUNDLE_CERTIFY_CLAIM_TTL_SECONDS",
        DEFAULT_CERTIFY_CLAIM_TTL_SECONDS,
    )
    return max(30, int(raw or DEFAULT_CERTIFY_CLAIM_TTL_SECONDS))


def certify_wait_seconds() -> float:
    raw = getattr(
        settings,
        "HARNESS_BUNDLE_CERTIFY_WAIT_SECONDS",
        DEFAULT_CERTIFY_WAIT_SECONDS,
    )
    return max(1.0, float(raw or DEFAULT_CERTIFY_WAIT_SECONDS))


class CertifyWaitRequired(Exception):
    """Another live launch is currently certifying this exact HarnessAssembledBundle row.

    Raised before attempt or sandbox creation so HostedHarnessGatewayWorkflow can sleep
    without holding a worker thread or starting a duplicate certify sandbox. A launch
    whose own claim lapsed meanwhile gets it as it registers, and deletes its sandbox.
    """

    def __init__(
        self,
        *,
        bundle_id: str,
        leader_job_id: str,
        wait_seconds: float,
    ) -> None:
        self.bundle_id = bundle_id
        self.leader_job_id = leader_job_id
        self.wait_seconds = wait_seconds
        super().__init__(
            f"waiting {wait_seconds:.1f}s for job {leader_job_id} to certify bundle {bundle_id}"
        )


@dataclass
class CertifyLaunch:
    """One launch of a job, as its certification claim names it.

    A launch claims first and registers its attempt later, when the job can have another
    launch: a rerun's, or the retry of one whose worker went quiet. So the claim names
    the attempt its launch will register, and only that launch, its attempt and their
    cleanup act on it.
    """

    # The job's run and attempt number when the launch began, and the launch's own
    # number, which orders it among the launches of its job (see _next_launch_number).
    cycle: int
    attempt_number: int
    number: int
    # None for a caller that only assembles the run: it joins the claim its job holds.
    attempt_id: uuid.UUID | None = None
    # The claim this launch wrote, until it releases it. Another launch may replace it
    # on the bundle meanwhile, so the two are compared under the bundle's lock.
    claim: dict[str, Any] | None = None

    @classmethod
    def begin(
        cls, job: HostedHarnessJob, attempt_id: uuid.UUID | None = None
    ) -> CertifyLaunch:
        return cls(
            cycle=launch_cycle(job),
            attempt_number=job.current_attempt_number,
            number=0 if attempt_id is None else _next_launch_number(job),
            attempt_id=attempt_id,
        )

    def hold_claim(self, locked_job: HostedHarnessJob, extra_seconds: int = 0) -> None:
        """Renew the claim this launch wrote, for its usual lease and ``extra_seconds``.
        The caller has the job locked, and the environment ahead of it, and the bundle
        is locked here, so what is read of its claim stands until the caller commits.

        LaunchOutdated is raised once a later launch of the job claimed the bundle or
        registered an attempt. A launch that has no claim of its own gives way as soon
        as a later one has begun: what it registers can end the job.
        CertifyWaitRequired is raised when the claim lapsed and another run certifies
        the bundle, or has settled it: that is no failed launch, and the job's next one
        waits for that run or reads its result.
        """
        bundle_id = locked_job.assembled_bundle_id
        moved_on = locked_job.current_attempt_number != self.attempt_number
        if bundle_id is not None and moved_on:
            raise launch_superseded()
        rows = HarnessAssembledBundle._base_manager.filter(
            state=HarnessAssembledBundle.State.PENDING
        )
        rows = rows.filter(id=bundle_id) if bundle_id is not None else rows.none()
        bundle = rows.select_for_update().first()
        certificate = bundle.certificate if bundle is not None else None
        if self.claim is None:
            if _begun_since(self, locked_job):
                raise launch_superseded()
            if _claimed_since(self, certificate, locked_job):
                raise launch_superseded()
            return
        held = _claim_of(certificate, locked_job)
        if held is not None and not _same_claim(held, self.claim):
            raise launch_superseded()
        leader_id = _claim_is_active(certificate, locked_job)
        if bundle is None or leader_id is not None:
            raise CertifyWaitRequired(
                bundle_id=str(bundle_id),
                leader_job_id=leader_id or "",
                wait_seconds=certify_wait_seconds(),
            )
        # Still its own, or lapsed and taken by a run that has given it up since.
        self.claim = _extend_claim(bundle, self.claim, extra_seconds)


def legacy_runtime(runtime: Any) -> bool:
    """A side row without a credential set of its own: backfilled or pinned at build.

    Only a legacy row has no blob, so the blob is read for a discarded row alone; a
    list that never loads it annotates ``blobless`` instead.
    """
    if runtime.preflight_status == "legacy":
        return True
    if runtime.preflight_status != "discarded":
        return False
    blobless = getattr(runtime, "blobless", None)
    return blobless if blobless is not None else not runtime.credential_blob


def runtime_identity(runtime: Any) -> hashing.AgentIdentity:
    """The identity a side row stands for, rebuilt from its stored facts."""
    agent_payload = runtime.agent_payload or {}
    if not legacy_runtime(runtime):
        return _credential_set_identity(runtime)
    refs = agent_payload.get("legacy_secret_refs") or {}
    return hashing.AgentIdentity(
        source=f"{runtime.source_kind}:"
        + json.dumps(runtime.source or {}, sort_keys=True, separators=(",", ":")),
        connector=str(agent_payload.get("connector") or ""),
        mode=str(agent_payload.get("mode") or ""),
        call_direction=str(agent_payload.get("call_direction") or ""),
        target_speaks_first=agent_payload.get("target_speaks_first"),
        config=agent_payload.get("config") or {},
        prompt_hash=runtime.prompt_hash,
        credential_fingerprints={
            name: canonical_digest(ref) for name, ref in sorted(refs.items())
        },
        provider_alias_names=tuple(
            sorted(set(refs) & hashing.PROVIDER_CREDENTIAL_ALIASES)
        ),
    )


def _credential_set_identity(runtime: Any) -> hashing.AgentIdentity:
    """A side row with its own credential set: keyed fingerprints, provider aliases
    included; the provider keys count through their own fingerprint.

    The version hash takes the fingerprints, so a value change is a new version; the
    bundle key takes their names only, so it reuses the bundle, and matches the legacy
    row the version was made from while names, source, prompt and settings match.
    """
    agent_payload = runtime.agent_payload or {}
    fingerprints = {
        str(name): str(value)
        for name, value in sorted((runtime.credential_fingerprints or {}).items())
    }
    provider = {
        name: value
        for name, value in fingerprints.items()
        if name in hashing.PROVIDER_CREDENTIAL_ALIASES
    }
    return hashing.AgentIdentity(
        source=f"{runtime.source_kind}:"
        + json.dumps(runtime.source or {}, sort_keys=True, separators=(",", ":")),
        connector=str(agent_payload.get("connector") or ""),
        mode=str(agent_payload.get("mode") or ""),
        call_direction=str(agent_payload.get("call_direction") or ""),
        target_speaks_first=agent_payload.get("target_speaks_first"),
        config=agent_payload.get("config") or {},
        prompt_hash=runtime.prompt_hash,
        credential_fingerprints=fingerprints,
        provider_credentials_fingerprint=(
            canonical_digest(provider) if provider else None
        ),
        provider_alias_names=tuple(sorted(provider)),
    )


def agent_bundle_hash(runtime: Any) -> str:
    """The agent's part of its bundles' cache keys."""
    return hashing.agent_cache_hash(runtime_identity(runtime))


def same_bundle_agent(agent_version_id: Any, other_id: Any, environment: Any) -> bool:
    """Whether two agent versions run the same bundles in ``environment``: a
    value-only change does. A shared legacy row stands for the environment's facts,
    and a row a build recorded is none unless ``environment`` is the build made from
    it."""
    from simulate.services.harness_agent_versions import lent_side_row
    from simulate.services.harness_versioning.backfill import effective_runtime

    if not agent_version_id or not other_id:
        return False
    if str(agent_version_id) == str(other_id):
        return True
    runtimes = [
        effective_runtime(
            environment,
            lent_side_row(
                environment,
                HarnessAgentVersionRuntime.no_workspace_objects.filter(
                    agent_version_id=version_id
                ).first(),
            ),
        )
        for version_id in (agent_version_id, other_id)
    ]
    if None in runtimes:
        return False
    return agent_bundle_hash(runtimes[0]) == agent_bundle_hash(runtimes[1])


def bundle_key(runtime: Any, environment_version: Any, suite_version: Any) -> str:
    """The cache key of the bundle agent ``runtime`` runs against this pair."""
    return hashing.assembly_key(
        agent_bundle_hash(runtime),
        environment_version.hash,
        suite_version.certify_hash,
    )


def _json_object(body: bytes | None) -> dict[str, Any] | None:
    try:
        value = json.loads(body) if body else None
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


# Bumped when the kept certification files gain a file: readiness reads an older row's archive once more.
CERTIFICATION_FILES_VERSION = 3


def certification_files(files: Mapping[str, bytes], object_key: str) -> dict[str, Any]:
    """The per-tool and per-action certification and the tool routing among a sealed
    bundle's files, with the key of the archive they are kept with."""

    def items(path: str, name: str) -> list[dict[str, Any]]:
        values = (_json_object(files.get(path)) or {}).get(name)
        return [one for one in values or [] if isinstance(one, dict)]

    door_paths = (
        PERMISSIONS_FILE_PATH,
        DOOR_OUTCOME_PATH,
        WORKER_LIMITS_PATH,
        ACTIONS_FILE_PATH,
    )
    return {
        "object_key": object_key,
        "files_version": CERTIFICATION_FILES_VERSION,
        "tools": items(TOOL_CERTIFICATION, "tools"),
        "actions": items(ACTION_CERTIFICATION, "actions"),
        "routed": items(TOOL_ROUTING, "tools"),
        "unobserved": items(TOOL_ROUTING, "unobserved"),
        # Mappings, not lists: read by key, None when absent.
        "worker_permissions": _json_object(files.get(PERMISSIONS_FILE_PATH)),
        "door_outcome": _json_object(files.get(DOOR_OUTCOME_PATH)),
        "worker_limits": _json_object(files.get(WORKER_LIMITS_PATH)),
        "actions_to_tools": _json_object(files.get(ACTIONS_FILE_PATH)),
        # A door file sealed but not a JSON object: worker limits read as not known, never as absent.
        "door_unreadable": any(
            files.get(path) and _json_object(files.get(path)) is None
            for path in door_paths
        ),
    }


def manifest_facts(sealed: Mapping[str, bytes]) -> tuple[str | None, str | None]:
    """The sealed bundle's digest and the source fingerprint it was built from."""
    manifest = _json_object(sealed.get(SEALED_MANIFEST)) or {}
    digest = manifest.get("digest")
    provenance = manifest.get("provenance")
    source = provenance.get("source_digest") if isinstance(provenance, dict) else None
    return (
        (
            digest
            if isinstance(digest, str) and _BUNDLE_DIGEST.fullmatch(digest)
            else None
        ),
        (
            source
            if isinstance(source, str) and _SOURCE_DIGEST.fullmatch(source)
            else None
        ),
    )


def certificate_digest(certificate: Mapping[str, Any] | None) -> str | None:
    """The bundle digest a certificate vouches for (``compiler.bundle_digest``)."""
    compiler = (certificate or {}).get("compiler")
    digest = compiler.get("bundle_digest") if isinstance(compiler, dict) else None
    return digest if isinstance(digest, str) else None


def certified_source(certificate: Mapping[str, Any] | None) -> str | None:
    """The source digest a certificate records (``source.digest``)."""
    source = (certificate or {}).get("source")
    digest = source.get("digest") if isinstance(source, dict) else None
    return (
        digest if isinstance(digest, str) and _SOURCE_DIGEST.fullmatch(digest) else None
    )


def certifies_bundle(sealed: Mapping[str, bytes]) -> bool:
    """Whether the certificate is for this very bundle, not an older or partial one."""
    certificate = _json_object(sealed.get(CERTIFICATE))
    digest = manifest_facts(sealed)[0]
    return (
        certificate is not None
        and digest is not None
        and certificate_digest(certificate) == digest
    )


def sealed_certificate(sealed: Mapping[str, bytes]) -> dict[str, Any] | None:
    """The secret-safe certificate a sealed bundle is cached with, else ``None``."""
    from simulate.services.hosted_harness_gateway import _secret_safe

    if SEALED_MANIFEST not in sealed or CERTIFICATE not in sealed:
        return None
    certificate = _json_object(sealed[CERTIFICATE])
    if certificate is None:
        return None
    safe = _secret_safe(certificate)
    source_digest = manifest_facts(sealed)[1] or certified_source(certificate)
    if source_digest:
        safe["source_digest"] = source_digest
    return safe


# A bundle's object never changes once ready, so what is read from it is kept by its key; a bundle that could not
# be read is tried again only after a short while.
_SEAL_CACHE = "harness_bundle_seal:v2:"
_SEAL_SECONDS = 7 * 24 * 60 * 60
_SEAL_RETRY_SECONDS = 5 * 60
_SEAL_MAX_BYTES = 8 * 1024 * 1024
_UNREADABLE = {"unreadable": True}


@dataclass(frozen=True)
class Seal:
    """What a ready bundle was sealed with: its contract, whether a chat's save resealed it from its tree
    (``resealed``) rather than a build sealing it, and whether it says which (``stamped``): a bundle sealed before
    builds stamped theirs says nothing. ``seeded``: its row holds the bundle a full build cached as it recorded the
    version, not one a run cached. ``sha256``: the digest its row records for the bundle."""

    contract: dict[str, Any]
    resealed: bool
    stamped: bool = True
    seeded: bool = False
    sha256: str = ""


def pins_bundle_key(pins: Any) -> str | None:
    """The assembly key of the bundle a run of ``pins`` replays, as launch picks it: the key a rerun keeps, else
    the one its agent, environment and suite versions make."""
    kept = getattr(pins, "assembly_key", None) or getattr(
        getattr(pins, "assembly", None), "key", None
    )
    if kept:
        return str(kept)
    runtime = getattr(pins, "runtime", None)
    environment_version = getattr(pins, "environment_version", None)
    suite_version = getattr(pins, "suite_version", None)
    if runtime is None or environment_version is None or suite_version is None:
        return None
    return bundle_key(runtime, environment_version, suite_version)


def run_seal(job_id: Any, key: str) -> Seal | None:
    """The seal of the ready bundle a run under ``key`` replays; None when there is none or it cannot be read."""
    return _seal_at(
        HarnessAssembledBundle._base_manager.filter(job_id=job_id, assembly_key=key)
    )


def latest_seal(environment_version: Any) -> Seal | None:
    """The seal of this version's latest ready bundle, for any agent and suite: how a build of it reached its
    tools, when no run names a pair."""
    return _seal_at(
        HarnessAssembledBundle._base_manager.filter(
            environment_version_id=environment_version.id
        )
    )


def _seal_at(rows: Any) -> Seal | None:
    row = (
        rows.filter(state=HarnessAssembledBundle.State.READY, deleted=False)
        .exclude(object_key__isnull=True)
        .exclude(object_key="")
        .order_by("-updated_at")
        .values_list("object_key", "sha256")
        .first()
    )
    if not row:
        return None
    key, sha256 = row[0], row[1] or ""
    seeded = key.startswith(archives.SEALED_PREFIX)
    cached = cache.get(_SEAL_CACHE + key)
    if cached is not None:
        return _seal(cached, seeded, sha256)
    try:
        found = archives.read_members(
            archives.get_archive(key),
            {archives.SEALED_CONTRACT, SEALED_MANIFEST},
            _SEAL_MAX_BYTES,
        )
        contract = json.loads(found.get(archives.SEALED_CONTRACT) or b"{}")
        manifest = json.loads(found.get(SEALED_MANIFEST) or b"{}")
    except (
        S3Error,
        HTTPError,
        HostedHarnessError,
        ValueError,
        OSError,
        EOFError,
        tarfile.TarError,
        zlib.error,
    ):
        # Unreadable: the version's own documents stand in until it is tried again.
        logger.warning("harness_bundle_seal_unreadable", object_key=key, exc_info=True)
        cache.set(_SEAL_CACHE + key, _UNREADABLE, _SEAL_RETRY_SECONDS)
        return None
    metadata = manifest.get("metadata") if isinstance(manifest, dict) else None
    read = {
        "contract": contract if isinstance(contract, dict) else {},
        # A chat's reseal stamps the tree it sealed from, a build stamps that it is one, an older bundle neither.
        "stamp": str(metadata.get("sealed_from") or "")
        if isinstance(metadata, dict)
        else "",
    }
    cache.set(_SEAL_CACHE + key, read, _SEAL_SECONDS)
    return _seal(read, seeded, sha256)


def _seal(read: Any, seeded: bool, sha256: str) -> Seal | None:
    if not isinstance(read, dict) or read == _UNREADABLE or not read.get("contract"):
        return None
    stamp = str(read.get("stamp") or "")
    return Seal(
        contract=read["contract"],
        resealed=bool(stamp) and stamp != BUILD_SEAL,
        stamped=bool(stamp),
        seeded=seeded,
        sha256=sha256,
    )


_MAX_RL_SERVE_BYTES = 1024 * 1024


def valid_published_tools(published_tools: Any) -> TypeGuard[dict[str, Any]]:
    """Whether ``published_tools`` has the expected dict shape and valid tool entries."""
    return (
        isinstance(published_tools, dict)
        and isinstance(published_tools.get("speech_tool"), str)
        and isinstance(published_tools.get("tools"), list)
        and all(
            isinstance(tool, dict)
            and isinstance(tool.get("name"), str)
            and bool(tool["name"])
            and isinstance(tool.get("description"), str)
            and isinstance(tool.get("input_schema"), dict)
            for tool in published_tools["tools"]
        )
    )


def _sealed_rl_data(
    sealed: Mapping[str, bytes],
    *,
    expected_bundle_digest: str | None = None,
) -> dict[str, Any] | None:
    """Parse and validate ``rl-serve.json`` from sealed bytes already in memory.

    Rejects (> 1 MiB, invalid JSON, unsupported version, digest mismatch, or unexpected
    shape) with a warning log and ``None`` so malformed or stale data falls back to the
    lazy Redis path rather than breaking builds/locks.
    """
    raw = sealed.get("rl-serve.json")
    if raw is None:
        return None
    if len(raw) > _MAX_RL_SERVE_BYTES:
        logger.warning("rl_serve_rejected", reason="too_large", size=len(raw))
        return None
    try:
        data = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        logger.warning("rl_serve_rejected", reason="invalid_json")
        return None
    if not isinstance(data, dict):
        logger.warning("rl_serve_rejected", reason="invalid_shape")
        return None
    version = data.get("version")
    if isinstance(version, bool) or version != 1:
        logger.warning("rl_serve_rejected", reason="invalid_version")
        return None
    if expected_bundle_digest is not None:
        stamped_digest = data.get("bundle_digest")
        if (
            not isinstance(stamped_digest, str)
            or stamped_digest != expected_bundle_digest
        ):
            logger.warning("rl_serve_rejected", reason="bundle_digest_mismatch")
            return None
    unserved = data.get("unserved")
    published_tools = data.get("published_tools")
    if not (
        isinstance(unserved, dict)
        and all(isinstance(k, str) and isinstance(v, str) for k, v in unserved.items())
        and valid_published_tools(published_tools)
    ):
        logger.warning("rl_serve_rejected", reason="invalid_shape")
        return None
    return {
        **({"bundle_digest": expected_bundle_digest} if expected_bundle_digest else {}),
        "unserved": dict(unserved),
        "published_tools": {
            "tools": [dict(tool) for tool in published_tools["tools"]],
            "speech_tool": published_tools["speech_tool"],
        },
    }


def seed_ready_bundle(
    model: Any,
    *,
    job: Any,
    runtime: Any,
    environment_version: Any,
    suite_version: Any,
    sealed: Mapping[str, bytes],
    object_key: str,
    sha256: str,
    size: int,
    bundle_digest: str | None = None,
    replace_ready: bool = False,
) -> Any:
    """A ready cache row for a bundle a build already sealed, or ``None`` without one.

    Only a bundle its certificate is for is cached. An existing row that is not ready takes
    the bundle; a ready one is kept, unless ``replace_ready`` and its digest differs.
    """
    from simulate.services.harness_versioning.backfill import effective_runtime

    certificate = sealed_certificate(sealed)
    if certificate is None:
        return None
    # A shared legacy row stands for this environment's facts, as its runs look it up.
    key = bundle_key(
        effective_runtime(job, runtime), environment_version, suite_version
    )
    if not certifies_bundle(sealed):
        logger.warning(
            "harness_bundle_cache",
            outcome="seed_skipped",
            reason="certificate_digest_mismatch",
            environment_id=str(job.id),
            assembly_key=key,
        )
        return None
    manifest_digest, _ = manifest_facts(sealed)
    digest = manifest_digest or bundle_digest
    values = {
        "state": HarnessAssembledBundle.State.READY,
        "bundle_digest": digest,
        "object_key": object_key,
        "sha256": sha256,
        "size": size,
        "certificate": certificate,
        "certification_files": certification_files(sealed, object_key),
        "rl_certify_data": _sealed_rl_data(sealed, expected_bundle_digest=digest),
        "warnings": [],
        "error": None,
    }
    bundle, created = model._base_manager.get_or_create(
        job_id=job.id,
        assembly_key=key,
        defaults={
            "organization_id": job.organization_id,
            "agent_version_id": runtime.agent_version_id,
            "environment_version_id": environment_version.id,
            "suite_version_id": suite_version.id,
            **values,
        },
    )
    if created:
        return bundle
    stale = model._base_manager.filter(id=bundle.id)
    if replace_ready:
        # A newer build of the same key replaces the bundle it sealed before.
        stale = stale.exclude(
            state=HarnessAssembledBundle.State.READY, bundle_digest=digest
        )
    else:
        stale = stale.exclude(state=HarnessAssembledBundle.State.READY)
    if stale.update(**values, updated_at=timezone.now()):
        bundle.refresh_from_db()
    elif values["rl_certify_data"] is not None:
        # A build writes rl-serve.json after its certificate, so the first snapshot of this
        # same bundle can lack it: the kept row takes it once a later snapshot holds it.
        without = model._base_manager.filter(
            id=bundle.id,
            state=HarnessAssembledBundle.State.READY,
            bundle_digest=digest,
            rl_certify_data__isnull=True,
        )
        if without.update(
            rl_certify_data=values["rl_certify_data"], updated_at=timezone.now()
        ):
            logger.info(
                "harness_bundle_cache",
                outcome="rl_serve_data_added",
                environment_id=str(job.id),
                assembly_key=key,
            )
            bundle.refresh_from_db()
    return bundle


def seed_from_build(
    job: HostedHarnessJob,
    *,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    sealed: Mapping[str, bytes],
    object_key: str,
    sha256: str,
    size: int,
) -> HarnessAssembledBundle | None:
    """Cache the bundle a build sealed for the environment's agent, when it has a side row."""
    if not job.agent_version_id:
        return None
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=job.agent_version_id
    ).first()
    if runtime is None:
        return None
    return seed_ready_bundle(
        HarnessAssembledBundle,
        job=job,
        runtime=runtime,
        environment_version=environment_version,
        suite_version=suite_version,
        sealed=sealed,
        object_key=object_key,
        sha256=sha256,
        size=size,
        replace_ready=True,
    )


# --- run create ------------------------------------------------------------------------


@dataclass(frozen=True)
class RunAssembly:
    """The cache row a new run is bound to."""

    bundle: HarnessAssembledBundle
    key: str
    cached: bool
    # Pinned to the environment's defaults when created, so a miss takes today's path.
    defaults: bool = True
    # The row was failed until this run reset it, so the run warns as run-plan did.
    failed_before: bool = False
    # The default pair holds no sealed bundle, so the run certifies one on a miss.
    unsealed: bool = False

    def as_metadata(self) -> dict[str, Any]:
        data = {
            "key": self.key,
            "bundle_id": str(self.bundle.id),
            "cached": self.cached,
            "defaults": self.defaults,
        }
        if self.failed_before:
            data["failed_before"] = True
        if self.unsealed:
            data["default_pair_sealed"] = False
        return data


def run_assembly(
    environment: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime | None,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    *,
    defaults: bool = True,
    unsealed: bool = False,
    key: str | None = None,
) -> RunAssembly | None:
    """The cache row for this combination, created pending when it is new; ``key``
    is one a rerun keeps from its source.

    Call under the environment's lock. A failed row is reset, so this run builds again.
    """
    if runtime is None:
        return None
    key = key or bundle_key(runtime, environment_version, suite_version)
    bundle, _ = HarnessAssembledBundle._base_manager.get_or_create(
        job_id=environment.id,
        assembly_key=key,
        defaults={
            "organization_id": environment.organization_id,
            "agent_version_id": runtime.agent_version_id,
            "environment_version_id": environment_version.id,
            "suite_version_id": suite_version.id,
            "state": HarnessAssembledBundle.State.PENDING,
        },
    )
    failed_before = bundle.state == HarnessAssembledBundle.State.FAILED
    if failed_before:
        reset_failed(bundle)
    cached = bundle.state == HarnessAssembledBundle.State.READY and bool(
        bundle.object_key
    )
    return RunAssembly(
        bundle=bundle,
        key=key,
        cached=cached,
        defaults=defaults,
        failed_before=failed_before,
        unsealed=unsealed,
    )


def reset_failed(bundle: HarnessAssembledBundle) -> None:
    """Put a failed row back to pending, so the next run or validation certifies it."""
    HarnessAssembledBundle._base_manager.filter(
        id=bundle.id, state=HarnessAssembledBundle.State.FAILED
    ).update(**_RESET, updated_at=timezone.now())
    bundle.refresh_from_db()


def reset_failed_bundle_id(bundle_id: Any) -> bool:
    """Put a failed row back to pending by id, so an explicit rerun certifies it again."""
    return (
        HarnessAssembledBundle._base_manager.filter(
            id=bundle_id, state=HarnessAssembledBundle.State.FAILED
        ).update(**_RESET, updated_at=timezone.now())
        > 0
    )


def reset_outdated(bundle: HarnessAssembledBundle) -> None:
    """Put a certified row back to pending, so its validation certifies it again."""
    HarnessAssembledBundle._base_manager.filter(
        id=bundle.id, state=HarnessAssembledBundle.State.READY
    ).update(**_RESET, updated_at=timezone.now())
    bundle.refresh_from_db()


def bundle_ready(
    environment: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
) -> bool:
    """Whether a run of this combination would replay a cached bundle."""
    return HarnessAssembledBundle._base_manager.filter(
        job_id=environment.id,
        assembly_key=bundle_key(runtime, environment_version, suite_version),
        state=HarnessAssembledBundle.State.READY,
        object_key__isnull=False,
    ).exists()


# --- launch ----------------------------------------------------------------------------


@dataclass(frozen=True)
class LaunchAssembly:
    """How a pinned run's sandbox gets its bundle: replayed (hit) or certified (miss)."""

    outcome: str
    key: str
    bundle_id: str
    source_digest: str | None = None

    @property
    def hit(self) -> bool:
        return self.outcome == "hit"


def _assembly(job: HostedHarnessJob) -> dict[str, Any] | None:
    value = ((job.payload or {}).get("metadata") or {}).get("assembly")
    return value if isinstance(value, dict) else None


def _reset_missing(bundle: HarnessAssembledBundle, reason: str) -> None:
    HarnessAssembledBundle._base_manager.filter(
        id=bundle.id, object_key=bundle.object_key
    ).update(**_RESET, updated_at=timezone.now())
    logger.warning(
        "harness_bundle_cache",
        outcome="cached_object_unusable",
        reason=reason,
        bundle_id=str(bundle.id),
        environment_id=str(bundle.job_id),
    )


def _cached_files(bundle: HarnessAssembledBundle) -> dict[str, bytes] | None:
    """The cached bundle's sealed files, or ``None`` when the row cannot be replayed.

    A ready row whose object is gone or not a valid archive goes back to pending; any other
    error (a storage outage) is raised and leaves the row alone.
    """
    if bundle.state != HarnessAssembledBundle.State.READY or not bundle.object_key:
        return None
    try:
        files = archives.read_archive(archives.get_archive(bundle.object_key))
    except S3Error as exc:
        if exc.code not in _MISSING_CODES:
            raise
        _reset_missing(bundle, "missing")
        return None
    except HostedHarnessError:
        _reset_missing(bundle, "unreadable")
        return None
    kept = {path: data for path, data in files.items() if archives._is_sealed(path)}
    if SEALED_MANIFEST not in kept or CERTIFICATE not in kept:
        _reset_missing(bundle, "incomplete")
        return None
    return kept


# The records whose loss leaves a call without its provider target.
_PROVIDER_TARGET_KEYS = ("provider_import", "provider_lifecycle")
# What a build records in a sealed manifest's metadata about a provider agent: each is carried over by a certify.
_PROVIDER_MANIFEST_METADATA_KEYS = (*_PROVIDER_TARGET_KEYS, "provider_connect_only")


def _same_provider_agent(job: HostedHarnessJob, environment: HostedHarnessJob) -> bool:
    """Whether the run's agent is the one the environment's kept bundle was sealed for: its pinned version, or
    another version of the same agent (the same source, connector and mode, as after a prompt or setting edit or
    a Sync, which changes only what the provider held). Another assistant or repository is a different agent."""
    from simulate.services.harness_versioning.backfill import effective_runtime

    if job.agent_version_id == environment.agent_version_id:
        return True
    reached = []
    for version_id in (job.agent_version_id, environment.agent_version_id):
        runtime = version_id and effective_runtime(
            environment,
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=version_id
            ).first(),
        )
        if not runtime:
            return False
        source = {
            name: value
            for name, value in (runtime.source or {}).items()
            if name != "profile_digest"
        }
        agent = runtime.agent_payload or {}
        reached.append(
            (runtime.source_kind, source, agent.get("connector"), agent.get("mode"))
        )
    return reached[0] == reached[1]


# How many earlier bundles of an environment are read for a provider record its own copies lost.
_PROVIDER_SOURCE_BUNDLES = 5


def _provider_agent_run(job: HostedHarnessJob) -> bool:
    connector = ((job.payload or {}).get("agent") or {}).get("connector")
    return str(connector or "").strip().lower() in PROVIDER_IMPORT_CONNECTORS


def _provider_manifest(job: HostedHarnessJob) -> bytes | None:
    """The sealed manifest the run's environment keeps, when it records how a provider agent is reached and the
    run is of that agent (`_same_provider_agent`): from the sealed bundle the environment's edits carry, else from
    its default pair's archive, else (for a provider agent) from the latest bundle cached for an earlier version
    of the environment, which still holds what a certify before the records were carried over left out of the
    environment's own copies.

    A certify seals a new bundle from the pair's own files, and those records are made by a build and kept only
    in a sealed manifest: every certify is given this one to carry them over. Read from storage each time, so a
    certify that failed or a launch that died loses nothing. A storage outage is raised.
    """
    environment = HostedHarnessJob.no_workspace_objects.filter(
        id=job.environment_id or job.id
    ).first()
    if environment is None or not _same_provider_agent(job, environment):
        return None
    metadata = (environment.payload or {}).get("metadata") or {}
    sources: list[str] = [
        key
        for key in (
            archives.own_sealed_key(job, metadata),
            archives.own_key(
                job, metadata.get("authoring_object_key"), archives.AUTHORING_KEY_ROOTS
            ),
        )
        if key
    ]
    if _provider_agent_run(job):
        earlier = HarnessAssembledBundle._base_manager.filter(
            job_id=environment.id,
            state=HarnessAssembledBundle.State.READY,
            deleted=False,
            object_key__isnull=False,
            agent_version_id__in=[
                job.agent_version_id,
                environment.agent_version_id,
            ],
        )
        if job.assembled_bundle_id is not None:
            earlier = earlier.exclude(id=job.assembled_bundle_id)
        sources.extend(
            key
            for key in earlier.order_by("-created_at").values_list(
                "object_key", flat=True
            )[:_PROVIDER_SOURCE_BUNDLES]
            if key
        )
    sources = list(dict.fromkeys(sources))
    for key in sources:
        try:
            raw = archives.read_archive(archives.get_archive(key)).get(SEALED_MANIFEST)
        except S3Error as exc:
            if exc.code not in _MISSING_CODES:
                raise
            continue
        except HostedHarnessError:
            continue
        recorded = (_json_object(raw) or {}).get("metadata")
        if isinstance(recorded, dict) and any(
            isinstance(recorded.get(name), dict)
            for name in _PROVIDER_MANIFEST_METADATA_KEYS
        ):
            return raw
    # A certify that follows seals without provider records: said, so a lost or unreadable kept bundle is seen.
    logger.info(
        "harness_provider_manifest",
        outcome="no_source",
        environment_id=str(environment.id),
        sources=sources,
    )
    return None


# How long the harness version an organization's runs use now is remembered.
_HARNESS_VERSION_TTL_SECONDS = 600


def current_harness_version(organization_id: Any) -> str | None:
    """The harness version the organization's runs use now: the one its newest
    certificate was made with, from any finished check or build. ``None`` until a
    certificate records one. Remembered for ten minutes."""
    key = f"harness-current-version:{organization_id}"
    cached = cache.get(key)
    if cached is not None:
        return cached or None
    found = (
        HarnessAssembledBundle._base_manager.filter(
            organization_id=organization_id,
            state=HarnessAssembledBundle.State.READY,
            certificate__runtime__harness_version__isnull=False,
        )
        .order_by("-updated_at", "-id")
        .values_list("certificate__runtime__harness_version", flat=True)
        .first()
    )
    current = str(found) if found else None
    # An empty string remembers that none was found.
    cache.set(key, current or "", timeout=_HARNESS_VERSION_TTL_SECONDS)
    return current


# On a row's certificate: when it was last certified again for the provider records it lost, and that a hit found
# none lost.
_PROVIDER_HEAL_TRIED = "provider_heal_tried"
_PROVIDER_CHECKED = "provider_checked"
PROVIDER_LAUNCH_NOTES = (_PROVIDER_HEAL_TRIED, _PROVIDER_CHECKED)
# A certify that could not restore them (an older harness) is tried again only after this long, up to a cap
# per harness version.
_PROVIDER_HEAL_RETRY = timedelta(hours=6)
_PROVIDER_HEAL_MAX_ATTEMPTS = 2


def _parse_heal_tried(raw: Any) -> tuple[datetime | None, int, str | None]:
    """Decode the stored provider_heal_tried stamp into (last_tried_at, attempts, harness_version)."""
    if not isinstance(raw, Mapping):
        return None, 0, None
    try:
        attempts = int(raw.get("attempts") or 0)
    except (TypeError, ValueError):
        attempts = 0
    at_raw = raw.get("at")
    try:
        tried_at = datetime.fromisoformat(str(at_raw)) if at_raw else None
    except ValueError:
        tried_at = None
    harness = raw.get("harness")
    return tried_at, attempts, str(harness) if harness else None


def _next_heal_tried(
    certificate: Mapping[str, Any], harness: str | None
) -> dict[str, Any]:
    _, attempts, tried_harness = _parse_heal_tried(
        certificate.get(_PROVIDER_HEAL_TRIED)
    )
    if harness and harness != tried_harness:
        attempts = 0
    return {
        "at": timezone.now().isoformat(),
        "attempts": attempts + 1,
        **({"harness": harness} if harness else {}),
    }


def _provider_records_missing(
    kept: Mapping[str, Any], files: Mapping[str, bytes] | None
) -> bool:
    sealed = (_json_object((files or {}).get(SEALED_MANIFEST)) or {}).get("metadata")
    return files is not None and any(
        isinstance(kept.get(name), dict)
        and not isinstance((sealed or {}).get(name), dict)
        for name in _PROVIDER_TARGET_KEYS
    )


def _provider_seal_restored(job: HostedHarnessJob, sealed: Mapping[str, bytes]) -> bool:
    if not _provider_agent_run(job):
        return False
    try:
        kept = (_json_object(_provider_manifest(job)) or {}).get("metadata") or {}
    except Exception:  # noqa: BLE001 - transient storage error leaves heal stamp for next hit
        logger.warning(
            "harness_provider_seal_unchecked",
            job_id=str(job.id),
            exc_info=True,
        )
        return False
    return bool(kept) and not _provider_records_missing(kept, sealed)


def _check_provider_records(
    bundle: HarnessAssembledBundle, job: HostedHarnessJob
) -> tuple[bool, dict[str, bytes] | None, bool]:
    """Check whether a provider run's cached bundle lost a provider target record its environment's kept manifest
    holds, and mark whole or untryable rows on the certificate.

    Returns ``(lost, cached_files, without_records)`` so a non-built hit reuses the archive already read and a
    row whose heal attempts are exhausted on the current harness surfaces a notice on the run. Non-provider
    runs return immediately with no storage reads and no certificate writes."""
    if not _provider_agent_run(job):
        return False, None, False
    certificate = bundle.certificate or {}
    if certificate.get(_PROVIDER_CHECKED):
        return False, None, False
    tried, attempts, tried_harness = _parse_heal_tried(
        certificate.get(_PROVIDER_HEAL_TRIED)
    )
    harness = current_harness_version(job.organization_id)
    if harness and harness != tried_harness:
        # A harness upgrade re-arms the heal even if the old harness hit its cap.
        tried, attempts = None, 0
    if attempts >= _PROVIDER_HEAL_MAX_ATTEMPTS:
        return False, None, True
    if tried is not None and timezone.now() - tried < _PROVIDER_HEAL_RETRY:
        return False, None, False
    kept = (_json_object(_provider_manifest(job)) or {}).get("metadata") or {}
    files = _cached_files(bundle) if kept else None
    lost = _provider_records_missing(kept, files)
    if not lost:
        # A provider agent's row with no record kept anywhere is not called whole: it is looked at again later,
        # without counting toward the recertify attempt cap.
        if not kept:
            stamp_harness = harness or tried_harness
            found: dict[str, Any] = {
                _PROVIDER_HEAL_TRIED: {
                    "at": timezone.now().isoformat(),
                    "attempts": attempts,
                    **({"harness": stamp_harness} if stamp_harness else {}),
                }
            }
        else:
            found = {_PROVIDER_CHECKED: True}
        bundle.certificate = {**certificate, **found}
        HarnessAssembledBundle._base_manager.filter(
            id=bundle.id, object_key=bundle.object_key
        ).update(certificate=bundle.certificate)
    return lost, files, False


def _predates_cast(
    bundle: HarnessAssembledBundle, environment_version: HarnessEnvironmentVersion
) -> str | None:
    """The environment version's cast, by digest, when a cached bundle was sealed without it: replayed, its world has
    no actor list, door or roster, so no actor ever comes in. None when it has the cast, has no cast to have, or was
    already certified again for this cast. Whether it has the cast is found once per row and kept on it."""
    cast = _cast(environment_version)
    if cast is None:
        return None
    certificate = bundle.certificate or {}
    if certificate.get("sealed_cast") or certificate.get("recast") == cast:
        return None
    if certificate.get("predates_cast") == cast:
        return cast
    files = _cached_files(bundle)
    if files is None:
        return None
    lacks = BUNDLE_ROOT + "actors.json" not in files
    # Kept either way, so the archive is read once per row and cast; a new cast is checked again.
    bundle.certificate = {
        **certificate,
        **({"predates_cast": cast} if lacks else {"sealed_cast": True}),
    }
    HarnessAssembledBundle._base_manager.filter(
        id=bundle.id, object_key=bundle.object_key
    ).update(certificate=bundle.certificate)
    return cast if lacks else None


def _cast(environment_version: HarnessEnvironmentVersion) -> str | None:
    """The environment version's cast, by digest; None when it has no actors."""
    actors = (environment_version.documents or {}).get("actor_digests") or {}
    if not any(not str(key).startswith("#") for key in actors):
        return None
    return canonical_digest(actors)


def _fallback_predates_cast(
    job: HostedHarnessJob,
    environment_version: HarnessEnvironmentVersion,
    bundle: HarnessAssembledBundle,
) -> str | None:
    """The environment version's cast, by digest, when the archive a default-pair miss replays (today's path) was
    sealed without it: replayed, no actor ever comes in and its tool proxy has no actor door. None when there is no
    cast, no such archive, or it has the actors. What the archive holds is kept on the row, so it is read once per
    row and cast."""
    cast = _cast(environment_version)
    key = archives.own_authoring_key(job)
    if cast is None or not key:
        return None
    certificate = bundle.certificate or {}
    if certificate.get("fallback_cast") == cast:
        return cast if certificate.get("fallback_lacks_cast") else None
    try:
        files = archives.read_archive(archives.get_archive(key))
    except S3Error as exc:
        if exc.code not in _MISSING_CODES:
            raise
        return None
    except HostedHarnessError:
        return None
    lacks = BUNDLE_ROOT + "actors.json" not in files
    seen = {**certificate, "fallback_cast": cast, "fallback_lacks_cast": lacks}
    rows = HarnessAssembledBundle._base_manager.filter(
        id=bundle.id, state=HarnessAssembledBundle.State.PENDING
    )
    rows = (
        rows.filter(certificate__isnull=True)
        if bundle.certificate is None
        else rows.filter(certificate=bundle.certificate)
    )
    if rows.update(certificate=seen):
        bundle.certificate = seen
    return cast if lacks else None


# Said on a run that replayed a build sealed before its environment's actors.
WITHOUT_ACTORS = (
    "This run used a build without the environment's actors, so none of them came in."
)
# Said on a run that replayed a build whose Vapi/Retell connection records could not be restored.
WITHOUT_PROVIDER_RECORDS = "This run used a build without its Vapi/Retell connection records; rebuild this environment to restore them."


def note_without_actors(job: HostedHarnessJob) -> None:
    """Say on the run that it replays a build without its environment's actors."""
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata["assembly"] = {
            **(metadata.get("assembly") or {}),
            "notice": WITHOUT_ACTORS,
        }
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    job.payload = locked.payload


# A run that can no longer certify the row it claimed: its claim lapses, so the next launch claims it again.
_ENDED = (
    HostedHarnessJob.State.COMPLETED,
    HostedHarnessJob.State.FAILED,
    HostedHarnessJob.State.CANCELED,
)
_INACTIVE_CLAIM_STATES = (*_ENDED, HostedHarnessJob.State.PARKED)


def _claim_is_active(
    certificate: Mapping[str, Any] | None,
    job: HostedHarnessJob,
    *,
    now: datetime | None = None,
) -> str | None:
    """The live sibling job id holding an unexpired certification claim, else ``None``.

    Self-reentry by the same job always returns ``None`` so leader retries never deadlock
    against their own claim.
    """
    if not isinstance(certificate, Mapping):
        return None
    claim = certificate.get(CERTIFY_CLAIM_KEY)
    if not isinstance(claim, Mapping):
        return None
    owner_id = str(claim.get("job_id") or "")
    if not owner_id or owner_id == str(job.id):
        return None
    try:
        uuid.UUID(owner_id)
    except ValueError:
        return None
    expires_raw = claim.get("expires_at")
    if not isinstance(expires_raw, str):
        return None
    try:
        expires_at = datetime.fromisoformat(expires_raw)
    except ValueError:
        return None
    current = now or timezone.now()
    if timezone.is_naive(expires_at):
        expires_at = timezone.make_aware(expires_at, UTC)
    if current >= expires_at:
        return None
    owner = (
        HostedHarnessJob.no_workspace_objects.filter(id=owner_id)
        .values_list("state", "cancel_requested_at", "current_attempt_number")
        .first()
    )
    if owner is None:
        return None
    owner_state, cancel_requested_at, attempt_number = owner
    if cancel_requested_at is not None:
        return None
    if owner_state == HostedHarnessJob.State.RETRY_WAIT:
        # Also the state of a retry that is launching, until it registers: its claim is
        # for the attempt after the one that failed.
        claimed_for = int(claim.get("attempt_number") or 0)
        return owner_id if claimed_for > attempt_number else None
    if owner_state in _INACTIVE_CLAIM_STATES:
        return None
    return owner_id


def _sibling_certification_failure(
    bundle: HarnessAssembledBundle, job: HostedHarnessJob
) -> HostedHarnessError | None:
    """When a concurrent sibling already failed certification for this exact bundle, fail fast
    instead of launching another sandbox to repeat the same broken certification."""
    if bundle.state != HarnessAssembledBundle.State.FAILED:
        return None
    error = bundle.error if isinstance(bundle.error, dict) else {}
    failed_run_id = str(error.get("run_id") or "")
    if not failed_run_id or failed_run_id == str(job.id):
        return None
    code = (
        EGRESS_BLOCKED
        if error.get("code") == EGRESS_BLOCKED
        else "authoring_runtime_validation_failed"
    )
    message = str(error.get("message") or "").strip() or (
        "certification failed on a concurrent run for this bundle"
    )
    hosts = blocked_hosts_from(error) if code == EGRESS_BLOCKED else []
    return HostedHarnessError(
        code,
        message,
        status_code=422,
        retryable=False,
        details={"blocked_hosts": hosts} if hosts else None,
    )


def _lock_job(job: HostedHarnessJob) -> HostedHarnessJob | None:
    """Lock the run after its environment, ahead of the bundle that both write."""
    lock_environment_of(job)
    runs = HostedHarnessJob._base_manager.select_for_update()
    locked: HostedHarnessJob | None = runs.filter(id=job.id).first()
    return locked


def _launch_count(job: HostedHarnessJob) -> int:
    """The number of the last launch of ``job`` that had begun when it was read."""
    return int((_assembly(job) or {}).get(LAUNCH_NUMBER) or 0)


def _numbered(job: HostedHarnessJob, number: int) -> dict[str, Any]:
    """The payload of ``job`` once its launch with ``number`` has begun."""
    payload = job.payload or {}
    assembly = {**(_assembly(job) or {}), LAUNCH_NUMBER: number}
    metadata = {**(payload.get("metadata") or {}), "assembly": assembly}
    return {**payload, "metadata": metadata}


def _next_launch_number(job: HostedHarnessJob) -> int:
    """The number of the launch that ``job`` was read for: above those of the launches
    that began ahead of it, and above the claim that stands, whatever became of the
    count. It is drawn under the job's lock, so no two launches draw at once, and
    LaunchOutdated is raised when another launch drew one, or the job was queued again,
    since ``job`` was read. A run that is not assembled claims no bundle, and its
    launches have none (0)."""
    if _assembly(job) is None:
        return 0
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        check_launch_cycle(locked, launch_cycle(job))
        last = _launch_count(locked)
        if last > _launch_count(job):
            raise launch_superseded()
        bundle_id = locked.assembled_bundle_id
        if bundle_id is not None:
            certificate = (
                HarnessAssembledBundle._base_manager.filter(id=bundle_id)
                .values_list("certificate", flat=True)
                .first()
            )
            claim = _claim_of(certificate, locked) or {}
            last = max(last, int(claim.get(LAUNCH_NUMBER) or 0))
        locked.payload = _numbered(locked, last + 1)
        locked.save(update_fields=["payload", "updated_at"])
    job.payload = _numbered(job, last + 1)
    return last + 1


def _claim_of(
    certificate: Mapping[str, Any] | None, job: HostedHarnessJob
) -> dict[str, Any] | None:
    """The certification claim ``job`` holds, whichever of its launches made it."""
    claim = (certificate or {}).get(CERTIFY_CLAIM_KEY)
    if isinstance(claim, dict) and str(claim.get("job_id") or "") == str(job.id):
        return claim
    return None


def _same_claim(one: Mapping[str, Any], other: Mapping[str, Any]) -> bool:
    """Whether both are one claim, however often it was renewed in between."""
    return {**one, "expires_at": None} == {**other, "expires_at": None}


def _extend_claim(
    bundle: HarnessAssembledBundle, claim: Mapping[str, Any], extra_seconds: int = 0
) -> dict[str, Any]:
    """Write ``claim`` on the locked ``bundle`` again, with a full lease ahead of it."""
    now = timezone.now()
    expires_at = now + timedelta(seconds=certify_claim_ttl_seconds() + extra_seconds)
    extended = {**claim, "expires_at": expires_at.isoformat()}
    HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
        certificate={**(bundle.certificate or {}), CERTIFY_CLAIM_KEY: extended},
        updated_at=now,
    )
    return extended


def _of_another_launch(claim: Mapping[str, Any], attempt: Any) -> bool:
    """Whether another launch than the one that registered ``attempt`` made ``claim``.
    What an earlier attempt's launch left behind counts as none, and a claim that names
    no attempt goes by the number it was made for."""
    number = int(getattr(attempt, "attempt_number", 0) or 0)
    claimed_for = int(claim.get("attempt_number") or 0)
    if number <= 0 or claimed_for < number:
        return False
    named = claim.get("attempt_id")
    return claimed_for > number if named is None else named != str(attempt.id)


def _claimed_by_another_launch(
    certificate: Mapping[str, Any] | None, job: HostedHarnessJob, attempt: Any
) -> bool:
    """Whether the bundle is claimed for another launch of the same job, so what
    ``attempt`` found is not to be published over that claim."""
    claim = _claim_of(certificate, job)
    return claim is not None and _of_another_launch(claim, attempt)


def _begun_since(launch: CertifyLaunch, locked_job: HostedHarnessJob) -> bool:
    """Whether a later launch of the job than ``launch`` has begun, claimed or not."""
    return launch.attempt_id is not None and _launch_count(locked_job) > launch.number


def _claimed_since(
    launch: CertifyLaunch, certificate: Mapping[str, Any] | None, job: HostedHarnessJob
) -> bool:
    """Whether a launch of ``job`` that began after ``launch`` claimed the bundle. The
    attempt a claim names tells the two apart and their numbers order them: workers'
    clocks can differ, and two launches can begin at one time."""
    held = _claim_of(certificate, job)
    if held is None or launch.attempt_id is None:
        return False
    if held.get("attempt_id") == str(launch.attempt_id):
        return False
    return int(held.get(LAUNCH_NUMBER) or 0) >= launch.number


def _refuse_outdated_launch(
    launch: CertifyLaunch,
    locked_job: HostedHarnessJob | None,
    certificate: Mapping[str, Any] | None,
) -> None:
    """Raise LaunchOutdated when the locked job was queued again or registered another
    attempt since ``launch`` began, or when one that began later holds the claim."""
    if locked_job is None or launch_cycle(locked_job) != launch.cycle:
        raise LaunchOutdated(
            "launch_cycle_superseded", "A newer run owns this launch", status_code=409
        )
    if locked_job.current_attempt_number != launch.attempt_number or _claimed_since(
        launch, certificate, locked_job
    ):
        raise launch_superseded()


def _claim_certify(
    bundle_id: Any, job: HostedHarnessJob, launch: CertifyLaunch | None = None
) -> tuple[HarnessAssembledBundle | None, str | None]:
    """Atomically inspect or claim certification of ``bundle_id`` under its row lock and
    its run's, so a launch that the run has moved past claims nothing (LaunchOutdated).

    Returns ``(bundle, leader_job_id)``. When ``leader_job_id`` is non-None, that live
    sibling owns the active claim and this caller should defer without launching a sandbox.
    When ``bundle.state == READY`` with an object key, returns ``(bundle, None)`` without
    writing a claim so the caller upgrades immediately to a cache hit. A claim made here
    is kept on ``launch``; one it only joined stays its own launch's to release.
    """
    launch = launch or CertifyLaunch.begin(job)
    with transaction.atomic():
        locked_job = _lock_job(job)
        bundle = (
            HarnessAssembledBundle._base_manager.select_for_update()
            .filter(id=bundle_id)
            .first()
        )
        if bundle is None:
            return None, None
        if bundle.state == HarnessAssembledBundle.State.READY and bundle.object_key:
            return bundle, None
        _refuse_outdated_launch(launch, locked_job, bundle.certificate)
        sibling_failure = _sibling_certification_failure(bundle, job)
        if sibling_failure is not None:
            raise sibling_failure
        now = timezone.now()
        was_failed = bundle.state == HarnessAssembledBundle.State.FAILED
        if was_failed:
            # Self-reentry or a failed row without run_id: clear FAILED fields under the
            # row lock before writing certify_claim so a claim never sits on a FAILED row.
            bundle.state = HarnessAssembledBundle.State.PENDING
            bundle.certificate = None
            bundle.error = None
        leader_id = _claim_is_active(bundle.certificate, job, now=now)
        if leader_id is not None:
            return bundle, leader_id
        expires_at = now + timedelta(seconds=certify_claim_ttl_seconds())
        claim = _claim_of(bundle.certificate, job)
        joined = claim is not None and launch.attempt_id is None
        if claim is None or not joined:
            claim = {
                "job_id": str(job.id),
                "attempt_number": launch.attempt_number + 1,
                LAUNCH_NUMBER: launch.number,
                "claimed_at": now.isoformat(),
            }
            if launch.attempt_id is not None:
                claim["attempt_id"] = str(launch.attempt_id)
        claim = {**claim, "expires_at": expires_at.isoformat()}
        certificate = {**(bundle.certificate or {}), CERTIFY_CLAIM_KEY: claim}
        updates: dict[str, Any] = {
            **(_RESET if was_failed else {}),
            "certificate": certificate,
            "updated_at": now,
        }
        HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(**updates)
        bundle.certificate = certificate
    if not joined:
        launch.claim = claim
    logger.info(
        "harness_bundle_certify_claim",
        action="claimed",
        run_id=str(job.id),
        environment_id=str(job.environment_id),
        bundle_id=str(bundle.id),
        expires_at=expires_at.isoformat(),
    )
    return bundle, None


def peek_certify_wait(job: HostedHarnessJob) -> CertifyWaitRequired | None:
    """Fast lock-free pre-check before acquiring source on waiting sibling polls.

    Returns ``CertifyWaitRequired`` when this run would certify a pending bundle that a
    live sibling is currently certifying, else ``None``.
    """
    assembly = _assembly(job)
    if assembly is None or job.assembled_bundle_id is None:
        return None
    if not certify_enabled():
        return None
    defaults = pins_are_defaults(job)
    unsealed = defaults and runs_unsealed(job)
    if defaults and not unsealed:
        return None
    if _memoised(job, assembly) and assembly.get("outcome") == "hit":
        return None
    bundle = HarnessAssembledBundle._base_manager.filter(
        id=job.assembled_bundle_id
    ).first()
    if bundle is None or bundle.state != HarnessAssembledBundle.State.PENDING:
        return None
    leader_id = _claim_is_active(bundle.certificate, job)
    if leader_id is None:
        return None
    logger.info(
        "harness_bundle_certify_claim",
        action="wait_peek",
        run_id=str(job.id),
        leader_run_id=leader_id,
        environment_id=str(job.environment_id),
        bundle_id=str(bundle.id),
    )
    return CertifyWaitRequired(
        bundle_id=str(bundle.id),
        leader_job_id=leader_id,
        wait_seconds=certify_wait_seconds(),
    )


def renew_certify_claim(job: HostedHarnessJob, *, attempt: Any = None) -> bool:
    """Heartbeat the leader certification lease while certifying is still in progress.
    ``attempt`` is the one certifying: the claim of another launch is not extended.

    Best-effort: logs on failure and never raises so polling continues unaffected.
    """
    if job.assembled_bundle_id is None:
        return False
    try:
        with transaction.atomic():
            bundle = (
                HarnessAssembledBundle._base_manager.select_for_update()
                .filter(
                    id=job.assembled_bundle_id,
                    state=HarnessAssembledBundle.State.PENDING,
                )
                .first()
            )
            if bundle is None or not isinstance(bundle.certificate, dict):
                return False
            claim = bundle.certificate.get(CERTIFY_CLAIM_KEY)
            if not isinstance(claim, dict):
                return False
            owner_id = str(claim.get("job_id") or "")
            if owner_id != str(job.id) or _of_another_launch(claim, attempt):
                if owner_id:
                    logger.info(
                        "harness_bundle_certify_claim",
                        action="renew_skipped",
                        reason="claim_taken",
                        run_id=str(job.id),
                        leader_run_id=owner_id,
                        bundle_id=str(bundle.id),
                    )
                return False
            _extend_claim(bundle, claim)
        return True
    except Exception:  # noqa: BLE001 - best-effort heartbeat; TTL remains bounded
        logger.warning(
            "harness_bundle_certify_claim",
            action="renew_failed",
            run_id=str(job.id),
            bundle_id=str(job.assembled_bundle_id),
            exc_info=True,
        )
        return False


def release_certify_claim(
    job: HostedHarnessJob,
    *,
    launch: CertifyLaunch | None = None,
    attempt: Any = None,
    stopped: bool = False,
) -> bool:
    """Release this job's certification claim on a pending bundle if it still owns it.

    A ``launch`` that has no attempt yet releases the claim it wrote and no other. A
    poll or cleanup of an ``attempt`` releases the claim that attempt was launched with,
    never one that another launch of the job made since. A job that has ended has no
    launch left, so its claim is released whoever made it: the only case for a Stop
    (``stopped``) that found no attempt. That is read under the job's lock, which
    queueing it again and claiming both take. A caller that names none of them is ending
    the job under that lock."""
    if job.assembled_bundle_id is None:
        return False
    written = launch.claim if launch is not None else None
    if launch is not None and written is None:
        return False
    with transaction.atomic():
        live_job = _lock_job(job) if attempt is not None or stopped else None
        if live_job is not None and live_job.state in _ENDED:
            live_job = None
        bundle = (
            HarnessAssembledBundle._base_manager.select_for_update()
            .filter(
                id=job.assembled_bundle_id,
                state=HarnessAssembledBundle.State.PENDING,
            )
            .first()
        )
        if bundle is None or not isinstance(bundle.certificate, dict):
            return False
        claim = _claim_of(bundle.certificate, job)
        if claim is None or (written is not None and not _same_claim(claim, written)):
            return False
        if live_job is not None and not _releases(claim, attempt, live_job):
            return False
        remaining = {
            k: v for k, v in bundle.certificate.items() if k != CERTIFY_CLAIM_KEY
        }
        HarnessAssembledBundle._base_manager.filter(id=bundle.id).update(
            certificate=remaining or None,
            updated_at=timezone.now(),
        )
    logger.info(
        "harness_bundle_certify_claim",
        action="released",
        run_id=str(job.id),
        environment_id=str(job.environment_id),
        bundle_id=str(job.assembled_bundle_id),
    )
    return True


def _releases(
    claim: Mapping[str, Any], attempt: Any, live_job: HostedHarnessJob
) -> bool:
    """Whether the end of ``attempt`` releases ``claim`` while its job goes on. One that
    does not name the attempt is released only for the job's current attempt."""
    if attempt is None:
        return False
    if claim.get("attempt_id") == str(attempt.id):
        return True
    number = int(attempt.attempt_number or 0)
    return not (
        _attempt_is_displaced(number, live_job) or _of_another_launch(claim, attempt)
    )


def release_certify_claim_best_effort(
    job: HostedHarnessJob,
    *,
    launch: CertifyLaunch | None = None,
    attempt: Any = None,
    stopped: bool = False,
) -> bool:
    """Best-effort claim release for failure/cleanup paths; logs on error, never raises.
    A ``launch`` has no claim from here on, whether it released it or had lost it."""
    try:
        released = release_certify_claim(
            job, launch=launch, attempt=attempt, stopped=stopped
        )
        if launch is not None:
            launch.claim = None
        return released
    except Exception:  # noqa: BLE001 - cleanup must not mask the primary outcome
        logger.warning(
            "harness_bundle_certify_claim",
            action="release_failed",
            run_id=str(job.id),
            bundle_id=str(job.assembled_bundle_id),
            exc_info=True,
        )
        return False


def _acquire_or_wait_certify(
    bundle_id: Any,
    job: HostedHarnessJob,
    log: Mapping[str, Any],
    launch: CertifyLaunch,
) -> HarnessAssembledBundle | None:
    """Claim certification for ``job``, return a newly-ready row, or raise ``CertifyWaitRequired``."""
    claimed_bundle, leader_id = _claim_certify(bundle_id, job, launch)
    if claimed_bundle is None:
        if runs_unsealed(job):
            raise assembly_unavailable()
        return None
    if leader_id is not None:
        logger.info(
            "harness_bundle_certify_claim",
            action="wait",
            leader_run_id=leader_id,
            **log,
        )
        raise CertifyWaitRequired(
            bundle_id=str(claimed_bundle.id),
            leader_job_id=leader_id,
            wait_seconds=certify_wait_seconds(),
        )
    return claimed_bundle


def _claim_live(certificate: Mapping[str, Any], job: HostedHarnessJob) -> bool:
    """Whether another run still holds this row's claim for its cast. A claim whose run ended, however it ended
    (a refused certify, the platform failing it, a cancel), lapses: the row is never left claimed by no one."""
    claimant = str(certificate.get("claimed_by") or "")
    if not claimant or claimant == str(job.id):
        return False
    return (
        HostedHarnessJob.no_workspace_objects.filter(id=claimant)
        .exclude(state__in=_ENDED)
        .exists()
    )


def _claim_cast(
    bundle: HarnessAssembledBundle, cast: str, job: HostedHarnessJob
) -> bool:
    """Take a pending row to be certified for ``cast``, once: of launches racing on it, only the one whose update
    lands certifies it; the cast stays on the row through its fill. A claim whose run has ended is taken again."""
    certificate = bundle.certificate
    if (
        isinstance(certificate, dict)
        and certificate.get("recast") == cast
        and _claim_live(certificate, job)
    ):
        return False
    rows = HarnessAssembledBundle._base_manager.filter(
        id=bundle.id, state=HarnessAssembledBundle.State.PENDING
    )
    rows = (
        rows.filter(certificate__isnull=True)
        if certificate is None
        else rows.filter(certificate=certificate)
    )
    stamp = {"recast": cast, "claimed_by": str(job.id)}
    claimed = rows.update(certificate=stamp, updated_at=timezone.now()) == 1
    if claimed:
        bundle.certificate = stamp
        logger.info(
            "harness_bundle_cache",
            outcome="certify_for_cast",
            bundle_id=str(bundle.id),
            environment_id=str(bundle.job_id),
        )
    return claimed


def _recertify(
    bundle: HarnessAssembledBundle,
    cast: str | None,
    job: HostedHarnessJob,
    *,
    heals: bool = False,
) -> bool:
    """Send a ready row back to be certified, for ``cast`` or (``heals``) for the provider records it lost, once:
    of launches racing on one row, only the one whose update lands certifies it. What it was certified again for
    stays on the row through its fill, so it is never certified again for it."""
    certificate = bundle.certificate or {}
    kept: dict[str, Any] = {}
    if cast:
        kept["recast"] = cast
    if heals:
        kept[_PROVIDER_HEAL_TRIED] = _next_heal_tried(
            certificate, current_harness_version(job.organization_id)
        )
    elif (existing_heal := certificate.get(_PROVIDER_HEAL_TRIED)) is not None:
        kept[_PROVIDER_HEAL_TRIED] = existing_heal
    sent = (
        HarnessAssembledBundle._base_manager.filter(
            id=bundle.id,
            object_key=bundle.object_key,
            state=HarnessAssembledBundle.State.READY,
        ).update(
            **{**_RESET, "certificate": {**kept, "claimed_by": str(job.id)}},
            updated_at=timezone.now(),
        )
        == 1
    )
    if sent:
        logger.info(
            "harness_bundle_cache",
            outcome="recertify_for_provider_records" if heals else "recertify_for_cast",
            bundle_id=str(bundle.id),
            environment_id=str(bundle.job_id),
        )
    return sent


def is_transient(exc: BaseException) -> bool:
    """A storage outage, which a later launch may not meet; anything else will recur."""
    if isinstance(exc, S3Error):
        return exc.code not in _MISSING_CODES
    return isinstance(exc, (OSError, HTTPError))


def pins_are_defaults(job: HostedHarnessJob) -> bool:
    """Whether the run was pinned to its environment's defaults when it was created.

    A run created before that was recorded is compared with the current default pair.
    """
    recorded = (_assembly(job) or {}).get("defaults")
    if isinstance(recorded, bool):
        return recorded
    defaults = (
        HostedHarnessJob.no_workspace_objects.filter(id=job.environment_id)
        .values_list("environment_version_id", "suite_version_id")
        .first()
    )
    return defaults == (job.environment_version_id, job.suite_version_id)


def runs_unsealed(job: HostedHarnessJob) -> bool:
    """Whether the run was created at a default pair without a sealed bundle, which
    has no path but certifying."""
    return (_assembly(job) or {}).get("default_pair_sealed") is False


def falls_back(job: HostedHarnessJob) -> bool:
    """Whether the run may take today's path: the default pair, sealed or legacy."""
    return pins_are_defaults(job) and not runs_unsealed(job)


def overlay_agent_prompt(
    tree: dict[str, bytes], payload: Mapping[str, Any], agent_version: Any
) -> bool:
    """Give a provider agent's contract the pinned version's prompt; code agents keep theirs."""
    prompt = _overlay_prompt(payload, agent_version)
    contract = _json_object(tree.get("contract.json"))
    if prompt is None or contract is None:
        return False
    if contract.get("system_prompt_excerpt") == prompt:
        return False
    contract["system_prompt_excerpt"] = prompt
    tree["contract.json"] = json.dumps(contract, indent=2, ensure_ascii=False).encode()
    return True


def _overlay_prompt(payload: Mapping[str, Any], agent_version: Any) -> str | None:
    from simulate.services.harness_versioning.versions import _provider_agent

    if agent_version is None or not _provider_agent(payload):
        return None
    prompt = agent_version.description or ""
    return prompt if prompt.strip() else None


def assembled_key(
    organization_id: object, environment_id: object, inputs: Mapping[str, str]
) -> str:
    """Addressed by what the archive is built from, so a built one is never rebuilt."""
    digest = archives.sha256_hex(
        json.dumps(dict(inputs), sort_keys=True, separators=(",", ":")).encode()
    )
    return f"harness-assembled/{organization_id}/{environment_id}/{digest}.tar.gz"


def _assembled_inputs(
    job: HostedHarnessJob,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    bundle: HarnessAssembledBundle | None,
    provider_manifest: bytes | None = None,
) -> dict[str, str]:
    # Only a miss is overlaid; a hit replays the sealed bundle's own contract.
    prompt = (
        None
        if bundle is not None
        else _overlay_prompt(job.payload or {}, job.agent_version)
    )
    inputs = {
        "environment": environment_version.archive_sha256,
        "suite": suite_version.archive_sha256,
        "bundle": (bundle.sha256 or bundle.object_key or "") if bundle else "miss",
        "prompt": archives.sha256_hex(prompt.encode()) if prompt else "",
    }
    if provider_manifest is not None:
        inputs["provider_manifest"] = archives.sha256_hex(provider_manifest)
    return inputs


def bundle_object_key(
    organization_id: object, environment_id: object, key: str, body: bytes
) -> str:
    # Content-addressed under the key, so two builders never overwrite each other.
    return (
        f"harness-bundles/{organization_id}/{environment_id}/"
        f"{key.removeprefix('sha256:')}/{archives.sha256_hex(body)}.tar.gz"
    )


def _memoised(job: HostedHarnessJob, assembly: Mapping[str, Any]) -> bool:
    return (
        assembly.get("outcome") in {"hit", "miss"}
        and bool(assembly.get("archive_key"))
        and assembly.get("archive_key") == archives.own_authoring_key(job)
    )


def _hit_source_digest(
    bundle: HarnessAssembledBundle, cached: Mapping[str, bytes] | None
) -> str | None:
    """The agent source a cached bundle was built from, kept on its row once found."""
    certificate = bundle.certificate or {}
    if certificate.get("source_digest"):
        return certificate["source_digest"]
    found = certified_source(certificate)
    if found is None and cached is not None:
        found = manifest_facts(cached)[1] or certified_source(
            _json_object(cached.get(CERTIFICATE))
        )
    if found is None:
        return None
    try:
        with transaction.atomic():
            HarnessAssembledBundle._base_manager.filter(
                id=bundle.id, object_key=bundle.object_key
            ).update(
                certificate={**certificate, "source_digest": found},
            )
    except Exception:  # noqa: BLE001 - the run checks against it either way
        logger.warning(
            "harness_bundle_cache",
            outcome="source_digest_unsaved",
            bundle_id=str(bundle.id),
            exc_info=True,
        )
    return found


def assembly_unavailable() -> HostedHarnessError:
    return HostedHarnessError(
        "assembly_unavailable",
        "the bundle for this run's pinned versions is no longer available "
        "and building it is turned off; start a new run",
        status_code=422,
    )


def _claim_or_reload(
    bundle_id: Any, job: HostedHarnessJob, log: dict[str, Any], launch: CertifyLaunch
) -> tuple[HarnessAssembledBundle, bool, bool] | None:
    reloaded = _acquire_or_wait_certify(bundle_id, job, log, launch)
    if reloaded is None:
        return None
    ready = reloaded.state == HarnessAssembledBundle.State.READY and bool(
        reloaded.object_key
    )
    return reloaded, ready, not ready


def _heal_provider_records(
    bundle: HarnessAssembledBundle,
    job: HostedHarnessJob,
    log: dict[str, Any],
    launch: CertifyLaunch,
) -> tuple[HarnessAssembledBundle, bool, bool, dict[str, bytes] | None, bool] | None:
    """Check and optionally recertify a READY bundle for lost provider records.

    Returns ``(bundle, hit, claimed, checked_files, without_provider_records)`` or ``None`` if
    another launch holds the certify claim and this launch must wait."""
    lost_records, checked_files, without_provider_records = _check_provider_records(
        bundle, job
    )
    if not lost_records:
        return bundle, True, False, checked_files, without_provider_records
    _recertify(bundle, (bundle.certificate or {}).get("recast"), job, heals=True)
    step = _claim_or_reload(bundle.id, job, log, launch)
    if step is None:
        return None
    reloaded, ready, just_claimed = step
    return reloaded, ready, just_claimed, None, False


def _assembly_notice(
    without_actors: bool, without_provider_records: bool
) -> dict[str, str]:
    if without_actors:
        return {"notice": WITHOUT_ACTORS}
    if without_provider_records:
        return {"notice": WITHOUT_PROVIDER_RECORDS}
    return {}


def _record_launch_assembly(
    bundle: HarnessAssembledBundle,
    job: HostedHarnessJob,
    plan: LaunchAssembly,
    object_key: str,
    notice: dict[str, str],
) -> None:
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata["authoring_object_key"] = object_key
        metadata["assembly"] = {
            **(metadata.get("assembly") or {}),
            "cached": plan.hit,
            "outcome": plan.outcome,
            "archive_key": object_key,
            "source_digest": plan.source_digest,
            "bundle_object_key": bundle.object_key if plan.hit else None,
            **notice,
        }
        payload["metadata"] = metadata
        locked.payload = payload
        update_fields = ["payload", "updated_at"]
        if plan.hit and bundle.bundle_digest:
            locked.bundle_digest = bundle.bundle_digest
            update_fields.append("bundle_digest")
        locked.save(update_fields=update_fields)
    job.payload = locked.payload
    job.bundle_digest = locked.bundle_digest


def prepare_launch(
    job: HostedHarnessJob, launch: CertifyLaunch | None = None
) -> LaunchAssembly | None:
    """Point a pinned run at its assembled authoring archive, building it once.

    ``None`` keeps today's path: the run is not assembled, or it missed the cache while
    certifying is off and is pinned to the default pair; a run pinned off it, or to a
    default pair without a sealed bundle, raises ``assembly_unavailable``. The archive's
    key is stored on the run, so a retry reuses it. A miss is claimed for ``launch``,
    and that claim is released again when the archive cannot be built.
    """
    assembly = _assembly(job)
    if assembly is None:
        return None
    if job.assembled_bundle_id is None:
        if runs_unsealed(job):
            raise assembly_unavailable()
        return None
    defaults = pins_are_defaults(job)
    unsealed = defaults and runs_unsealed(job)
    # Only a run pinned off the defaults certifies; a default-pair miss runs as today,
    # unless that pair was made without a sealed bundle.
    certifies = certify_enabled() and (not defaults or unsealed)
    memoised = _memoised(job, assembly)
    if memoised and (assembly["outcome"] == "hit" or not certifies):
        return LaunchAssembly(
            outcome=str(assembly["outcome"]),
            key=str(assembly.get("key") or ""),
            bundle_id=str(assembly.get("bundle_id") or ""),
            source_digest=assembly.get("source_digest"),
        )
    loaded_bundle = HarnessAssembledBundle._base_manager.filter(
        id=job.assembled_bundle_id
    ).first()
    if loaded_bundle is None or job.environment_version_id is None:
        if runs_unsealed(job):
            raise assembly_unavailable()
        return None
    bundle: HarnessAssembledBundle = loaded_bundle
    launch = launch or CertifyLaunch.begin(job)
    log = {
        "run_id": str(job.id),
        "environment_id": str(job.environment_id),
        "bundle_id": str(bundle.id),
    }

    def fallback() -> None:
        # Today's path runs the default pair, so only a run pinned to it may take it.
        if not defaults or unsealed:
            raise assembly_unavailable()
        logger.info("harness_bundle_cache", outcome="miss_fallback", **log)

    hit = bundle.state == HarnessAssembledBundle.State.READY and bool(bundle.object_key)
    claimed = False
    if not hit and certifies:
        step = _claim_or_reload(bundle.id, job, log, launch)
        if step is None:
            return None
        bundle, hit, claimed = step
        if not hit and memoised and assembly["outcome"] == "miss":
            return LaunchAssembly(
                outcome="miss",
                key=str(assembly.get("key") or ""),
                bundle_id=str(assembly.get("bundle_id") or ""),
                source_digest=assembly.get("source_digest"),
            )
    try:
        environment_version = HarnessEnvironmentVersion._base_manager.get(
            id=job.environment_version_id
        )

        def certifies_for_cast() -> bool:
            # Today's path replays the pair's own archive; one sealed before its environment's actors is certified
            # with them instead, once, so the actors come in through a door that records them. One that cannot be
            # (another launch certifies it, or certifying is off) is said on the run, never replayed silently.
            cast = (
                _fallback_predates_cast(job, environment_version, bundle)
                if defaults
                else None
            )
            if cast is None:
                return False
            if certify_enabled() and _claim_cast(bundle, cast, job):
                return True
            note_without_actors(job)
            return False

        if not hit and not certifies:
            if not certifies_for_cast():
                return fallback()
            certifies = True
        suite_version = HarnessSuiteVersion._base_manager.get(id=job.suite_version_id)
        # Sealed before its environment's actors: certified again once, so later runs replay a bundle that has them.
        without_actors = False
        if hit and (cast := _predates_cast(bundle, environment_version)):
            if certify_enabled() and _recertify(bundle, cast, job):
                hit, certifies = False, True
            else:
                # Replayed as sealed, without the environment's actors: said on the run.
                without_actors = True
        checked_files: dict[str, bytes] | None = None
        without_provider_records = False
        if hit and certify_enabled():
            healed = _heal_provider_records(bundle, job, log, launch)
            if healed is None:
                return None
            bundle, hit, just_claimed, checked_files, without_provider_records = healed
            if just_claimed:
                claimed, certifies = True, True

        @functools.cache
        def provider_manifest() -> bytes | None:
            # Read once, and only for a miss: a hit replays its own sealed manifest.
            return _provider_manifest(job)

        def key_for(cached_bundle: HarnessAssembledBundle | None) -> str:
            return assembled_key(
                job.organization_id,
                job.environment_id,
                _assembled_inputs(
                    job,
                    environment_version,
                    suite_version,
                    cached_bundle,
                    provider_manifest() if cached_bundle is None else None,
                ),
            )

        object_key = key_for(bundle if hit else None)
        built = archives.archive_exists(object_key)
        cached = checked_files if hit and not built else None
        if hit and not built:
            if cached is None:
                cached = _cached_files(bundle)
            if cached is None:
                hit = False
                if not certifies:
                    if not certifies_for_cast():
                        return fallback()
                    certifies = True
                else:
                    step = _claim_or_reload(bundle.id, job, log, launch)
                    if step is None:
                        return None
                    bundle, ready, just_claimed = step
                    if ready:
                        cached = _cached_files(bundle)
                        hit = cached is not None
                    elif just_claimed:
                        claimed = True
                object_key = key_for(bundle if hit else None)
                built = archives.archive_exists(object_key)
        if not built:
            if not hit and (manifest := provider_manifest()) is not None:
                cached = {SEALED_MANIFEST: manifest}
            tree = archives.compose(
                archives.read_archive(
                    archives.get_archive(environment_version.archive_object_key)
                ),
                archives.read_archive(
                    archives.get_archive(suite_version.archive_object_key)
                ),
                cached,
            )
            if not hit:
                overlay_agent_prompt(tree, job.payload or {}, job.agent_version)
            archives.put_archive(object_key, archives.pack_archive(tree))
        source_digest = _hit_source_digest(bundle, cached) if hit else None
        plan = LaunchAssembly(
            outcome="hit" if hit else "miss",
            key=bundle.assembly_key,
            bundle_id=str(bundle.id),
            source_digest=source_digest,
        )
        _record_launch_assembly(
            bundle,
            job,
            plan,
            object_key,
            _assembly_notice(without_actors, without_provider_records and hit),
        )
    except BaseException:
        if claimed:
            release_certify_claim_best_effort(job, launch=launch)
        raise
    logger.info("harness_bundle_cache", outcome=plan.outcome, composed=not built, **log)
    return plan


def certify_scenario_count(job: HostedHarnessJob) -> int:
    """The pinned suite's scenarios; a suite without members counts its documents.

    A job with no pinned suite (an uploaded bundle on a new environment) certifies
    with its own scenario count.
    """
    if job.suite_version_id is None:
        return job.scenario_count
    members = HarnessSuiteMember.no_workspace_objects.filter(
        suite_version_id=job.suite_version_id
    ).count()
    if members:
        return members
    return (
        HarnessSuiteVersion._base_manager.filter(id=job.suite_version_id)
        .values_list("scenario_count", flat=True)
        .first()
        or 0
    )


def certify_job_payload(
    dispatch_payload: Mapping[str, Any], scenario_count: int
) -> dict[str, Any]:
    """The job a miss certifies the pinned pair with: the whole suite, once."""
    certify = copy.deepcopy(dict(dispatch_payload))
    certify["scenario_count"] = scenario_count
    metadata = dict(certify.get("metadata") or {})
    for name in _CERTIFY_DROPPED:
        metadata.pop(name, None)
    metadata["generic_harness_v1"] = True
    certify["metadata"] = metadata
    return certify


def source_check_command(source_digest: str | None) -> str:
    """Refuse to replay a cached bundle against other agent source; exit 78 if it differs.

    A digest made by ALK's fingerprint from before it skipped secret-looking files
    (``local_build_fingerprint``) still matches.
    """
    if not source_digest or not _SOURCE_DIGEST.fullmatch(source_digest):
        return ""
    code = (
        "import sys; from fi.alk.harness.provision import source_fingerprint; "
        "import fi.alk.harness.provision as p; "
        "e = sys.argv[1]; a = source_fingerprint('/work/source'); "
        "o = getattr(p, 'local_build_fingerprint', None); "
        "a == e or (o is not None and o('/work/source') == e) or "
        "(sys.stderr.write('bundle_source_mismatch: the cached environment "
        "bundle was built from other agent source (expected %s, found %s)\\n' % (e, a)), "
        "sys.exit(78))"
    )
    return f'python -c "{code}" {source_digest} && '


FAILURE_RECORD_PATH = "/work/failure.json"
# The tested agent can write this file too, so a larger one is read as unreadable.
_FAILURE_RECORD_MAX_BYTES = 1024 * 1024
_FAILURE_DOMAINS = frozenset({"harness", "world", "agent"})
_FAILURE_FIELDS = ("phase", "stage", "code", "process", "message")


def failure_record(sandbox: Any) -> dict[str, Any] | None:
    """ALK's record of why the guest failed, ``{domain, phase, stage, code, process,
    message}`` with ``domain`` one of harness, world or agent; ``None`` when a template
    writes none or it cannot be read."""
    try:
        document = _json_object(
            read_file_head(
                sandbox,
                FAILURE_RECORD_PATH,
                _FAILURE_RECORD_MAX_BYTES,
                timeout=_CERTIFY_REPORT_TIMEOUT_SECONDS,
            )
        )
    except Exception as exc:  # noqa: BLE001 - older templates write no record
        logger.info("harness_failure_record_unread", error=type(exc).__name__)
        return None
    if not document or document.get("domain") not in _FAILURE_DOMAINS:
        return None
    return {
        "domain": document["domain"],
        **{
            name: str(document[name])[:300] if document.get(name) else None
            for name in _FAILURE_FIELDS
        },
    }


REPORTED_PREFIX = "Reported by the sandbox's failure record: "


def reported_excerpt(failure: dict[str, Any], *, audience: str = "staff") -> str | None:
    """The failure record's message as a reader may see it: labelled as the sandbox's report. The tested agent can
    write that file, so its text is never shown as the harness's own line and never decides whose failure it is.

    When ``HARNESS_FAILURE_ATTRIBUTION_ENABLED`` is on and ``audience != "staff"`` (L11),
    returns the platform-owned C4 sentence instead of the sandbox prefix and ALK text.
    """
    message = ((failure.get("details") or {}).get("harness_failure") or {}).get(
        "message"
    )
    if not message:
        return None
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_sentence_for_failure,
    )

    if attribution_enabled() and audience != "staff":
        return public_sentence_for_failure(failure)
    return f"{REPORTED_PREFIX}{message}"


TOOL_ROUTING_PATH = "/work/authoring/generic-harness/tool-routing-observations.json"


def _read_report(
    sandbox: Any, path: str, max_bytes: int = 8 * 1024 * 1024
) -> dict[str, Any] | None:
    return _json_object(
        read_file_head(
            sandbox, path, max_bytes, timeout=_CERTIFY_REPORT_TIMEOUT_SECONDS
        )
    )


def tool_routing_observations(sandbox: Any) -> dict[str, Any] | None:
    """The tools a check's qualification saw reaching the test world, as ALK wrote
    them; ``None`` when absent or unreadable."""
    try:
        document = _read_report(sandbox, TOOL_ROUTING_PATH)
    except Exception as exc:  # noqa: BLE001 - older templates write none
        logger.info("harness_tool_routing_unread", error=type(exc).__name__)
        return None
    if not document or not isinstance(document.get("tools"), list):
        return None
    return {
        "tools": [one for one in document["tools"] if isinstance(one, dict)][:500],
        "unobserved": [
            one for one in document.get("unobserved") or [] if isinstance(one, dict)
        ][:500],
    }


SCENARIO_PROOFS_PATH = "/work/authoring/scenario-proofs.json"
# How long before the check's window ends the prove command is stopped, so its proofs are read before the check is.
PROVE_MARGIN_SECONDS = 300
# How long before the check's window ends ALK itself stops proving and writes what it proved: inside the outer stop.
ALK_DEADLINE_MARGIN_SECONDS = 2 * PROVE_MARGIN_SECONDS
SCENARIO_PROOFS_MAX_KEYS = 5000


def scenario_proofs(sandbox: Any) -> dict[str, Any] | None:
    """The proofs a validation made of every scenario, ``{key: entry}``; ``None`` when the
    file is absent or unreadable, which reads as "no new proofs"."""
    try:
        document = _read_report(sandbox, SCENARIO_PROOFS_PATH, 64 * 1024 * 1024)
    except Exception as exc:  # noqa: BLE001 - a job that proved nothing writes none
        logger.info("harness_scenario_proofs_unread", error=type(exc).__name__)
        return None
    if not isinstance(document, dict):
        return None
    kept = [(key, value) for key, value in document.items() if isinstance(value, dict)]
    return dict(kept[:SCENARIO_PROOFS_MAX_KEYS])


def _deadline_flag(deadline_at: float | None) -> str:
    return f" --deadline-at {int(deadline_at)}" if deadline_at is not None else ""


_KEY_SHAPE = re.compile(r"[A-Za-z0-9_.:-]+")


def prove_suite_command(
    *, deadline_at: float | None = None, keys: list[str] | None = None
) -> str:
    """Prove the certified pair's scenarios (or only ``keys``) into ``SCENARIO_PROOFS_PATH`` on the pair's sealed
    runtime, the way a build proves them: ALK's ``--prove-only`` starts that runtime, its services included, so a
    step a running service serves is proved live, and proves the rest offline. Never fails the command; the outer
    timeout is the last resort, the deadline gives ALK its own margin first."""
    from simulate.services.harness_versioning.validation import check_window

    named = [
        one for one in keys or [] if isinstance(one, str) and _KEY_SHAPE.fullmatch(one)
    ]
    keys_flag = f" --keys {','.join(named)}" if named else ""
    # Inside the check's own window, so the outer stop never ends a check that still has time.
    seconds = max(
        int(check_window().total_seconds()) - PROVE_MARGIN_SECONDS, PROVE_MARGIN_SECONDS
    )
    return (
        f"timeout {seconds} python -m fi.alk.harness.hosted_authoring_entrypoint /work/job.json "
        f"--source /work/source --output {PurePosixPath(SCENARIO_PROOFS_PATH).parent} "
        f"--prove-only{keys_flag}{_deadline_flag(deadline_at)}{AGENT_DOCUMENT_FLAG} || true; "
    )


AGENT_READING_PATH = "/work/reading/agent.json"
# The module asked whether the harness takes --agent-document: it builds its parser before anything else, so --help
# exits with no side effects. The hosted entrypoint is never probed: it sets up isolation and writes credential files
# before it parses, and under required isolation it exits before --help is read.
AGENT_DOCUMENT_PROBE = "fi.alk.harness.authoring_entrypoint"
# The agent version's tools, for proving to refuse a case whose reference calls one it lacks: the document a reading
# wrote or the version's stored one, given only when it is there and the harness takes the flag. The platform records
# no harness version it could compare (the sandbox template is an opaque name), so the harness in the sandbox is asked
# whether it lists the flag; an older one is never given an argument it would refuse. Drop the probe once every
# template in use carries the flag.
AGENT_DOCUMENT_FLAG = (
    f"$(test -f {AGENT_READING_PATH} && python -m {AGENT_DOCUMENT_PROBE} --help 2>/dev/null "
    f"| grep -q -- --agent-document && echo ' --agent-document {AGENT_READING_PATH}')"
)


def agent_reading_command() -> str:
    """Read the agent version's tools from its source into ``AGENT_READING_PATH``, its
    model spend journalled where the gateway reads a build's. Never fails the command:
    an unread version stays unread and the certify after it runs as without it."""
    return (
        "ALK_SPEND_JOURNAL=/work/authoring/cost.json python -m "
        "fi.alk.harness.hosted_agent_reading --source /work/source "
        f"--output {PurePosixPath(AGENT_READING_PATH).parent} || true; "
    )


def stored_agent_document(agent_version_id: Any) -> bytes | None:
    """The agent version's stored document as a reading writes it, ``{sdk_version, agent}``; ``None`` when no
    current reading of it is stored (a stale one no longer matches the agent's provider, as readiness reads it)."""
    from simulate.models import AgentVersion
    from simulate.services.agent_setup import stored_agent_answer

    version = (
        AgentVersion.no_workspace_objects.filter(id=agent_version_id).first()
        if agent_version_id is not None
        else None
    )
    answer = stored_agent_answer(version) if version is not None else None
    if answer is None or answer.setup_stale:
        return None
    return json.dumps(
        {"sdk_version": answer.sdk_version, "agent": answer.agent},
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()


def agent_reading(sandbox: Any) -> dict[str, Any] | None:
    """The agent document a reading wrote, ``{sdk_version, agent}``; ``None`` when it
    is absent or unreadable."""
    try:
        document = _read_report(sandbox, AGENT_READING_PATH)
    except Exception as exc:  # noqa: BLE001 - a reading that failed writes nothing
        logger.info("harness_agent_reading_unread", error=type(exc).__name__)
        return None
    if not (
        isinstance(document, dict)
        and isinstance(document.get("agent"), dict)
        and isinstance(document.get("sdk_version"), str)
    ):
        return None
    return document


def certify_steps(
    *, prove: bool = False, deadline_at: float | None = None
) -> tuple[SandboxCommandStep, ...]:
    """Certify the pinned pair into ``/work/bundle`` and make it the run's bundle.

    Certifying writes ``/work/runtime-validation.json`` itself once the bundle is in place
    and never fetches a provider profile. With ``prove`` it also proves every scenario before
    sealing, into ``SCENARIO_PROOFS_PATH``. The certify entrypoint is the harness step: it runs
    the suite's customer processes, so it alone may run each as its own OS user.
    """
    proving = f" --prove-scenarios{_deadline_flag(deadline_at)}" if prove else ""
    return (
        SandboxCommandStep(
            "if [ -f /work/authoring/scenarios.json ]; then "
            f"cp /work/authoring/scenarios.json {SUITE_INDEX_PATH}; fi"
        ),
        SandboxCommandStep(
            "python -m fi.alk.harness.hosted_authoring_entrypoint "
            f"{CERTIFY_JOB_PATH} --source /work/source --output /work/authoring "
            f"--certify-only --bundle-output /work/bundle{proving}{AGENT_DOCUMENT_FLAG}",
            harness=True,
        ),
        SandboxCommandStep("rm -rf /work/authoring/environment-bundle"),
        SandboxCommandStep("cp -a /work/bundle /work/authoring/environment-bundle"),
    )


def certify_command(*, prove: bool = False, deadline_at: float | None = None) -> str:
    """The certify steps as one command, for a provider that runs them as one."""
    return " && ".join(
        step.command for step in certify_steps(prove=prove, deadline_at=deadline_at)
    )


# --- fill ------------------------------------------------------------------------------


def _attempt_is_displaced(attempt_number: int, locked_job: HostedHarnessJob) -> bool:
    """Return True when ``attempt_number`` is behind the job's current or revoked
    cutoff, or a launch has superseded that attempt."""
    if attempt_number <= 0:
        return False
    current = int(getattr(locked_job, "current_attempt_number", 0) or 0)
    revoked = int(getattr(locked_job, "credentials_revoked_through", 0) or 0)
    if attempt_number < current or attempt_number <= revoked:
        return True
    return attempt_superseded(locked_job.id, attempt_number)


def _set_fill_attempt(
    job: HostedHarnessJob, attempt_number: int, *, claim: bool
) -> bool:
    """Claim (or release) this attempt's one fill, so a poll never packs the bundle twice."""
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if claim and _attempt_is_displaced(attempt_number, locked):
            return False
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        assembly = dict(metadata.get("assembly") or {})
        held = assembly.get("fill_attempt") == attempt_number
        if held == claim:
            return False
        if claim:
            assembly["fill_attempt"] = attempt_number
        else:
            assembly.pop("fill_attempt", None)
        metadata["assembly"] = assembly
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    return True


def assembled_bundle_ready(job: HostedHarnessJob) -> bool:
    """Whether the bundle the job is bound to is cached."""
    if job.assembled_bundle_id is None:
        return False
    return HarnessAssembledBundle._base_manager.filter(
        id=job.assembled_bundle_id,
        state=HarnessAssembledBundle.State.READY,
        object_key__isnull=False,
    ).exists()


def certifies_here(job: HostedHarnessJob) -> bool:
    """Whether the run certifies its own bundle (a miss)."""
    assembly = _assembly(job)
    return (
        assembly is not None
        and assembly.get("outcome") == "miss"
        and job.assembled_bundle_id is not None
    )


def wants_fill(job: HostedHarnessJob, attempt_number: int) -> bool:
    """A miss whose bundle this attempt has not cached yet."""
    return (
        certifies_here(job)
        and (_assembly(job) or {}).get("fill_attempt") != attempt_number
    )


def bundle_paths(manifest: Mapping[str, Any]) -> list[str] | None:
    """The bundle's own files: its manifest and each file it lists, else ``None``."""
    paths = ["manifest.json"]
    for record in manifest.get("files") or []:
        path = record.get("path") if isinstance(record, dict) else None
        if not isinstance(path, str):
            return None
        parts = PurePosixPath(path).parts
        if not path or path.startswith("/") or ".." in parts or "\0" in path:
            return None
        if "__pycache__" not in parts and path not in paths:
            paths.append(path)
    return paths


def _fill_list(paths: list[str]) -> bytes:
    """The bundle files to pack, NUL-separated for ``tar --null -T``."""
    return b"".join(f"bundle/{path}".encode() + b"\0" for path in paths)


def _fill_command() -> str:
    """Pack the certified bundle with every sealed file certifying left in authoring.

    Only the files the bundle's manifest lists (uploaded to ``_FILL_LIST``) are packed,
    never others left in it.
    """
    # The certified-bundle copy is left out: a hit copies environment-bundle, never reuses it.
    candidates = " ".join(
        [
            *(
                f"authoring/{name}"
                for name in sorted(archives.SEALED_FILES)
                if name != CERTIFICATE
            ),
            *(f"authoring/{prefix}*" for prefix in archives.SEALED_PREFIXES),
        ]
    )
    return (
        f"rm -f {_FILL_ARCHIVE} && cd /work && set -- && "
        f'for f in {candidates}; do [ -e "$f" ] && set -- "$@" "$f"; done; '
        f'tar -czf {_FILL_ARCHIVE} --null -T {_FILL_LIST} {CERTIFICATE} "$@"'
    )


def _filled_files(files: Mapping[str, bytes], paths: list[str]) -> dict[str, bytes]:
    listed = {f"bundle/{path}" for path in paths}
    sealed: dict[str, bytes] = {}
    for path, data in files.items():
        if path in listed:
            sealed[BUNDLE_ROOT + path.removeprefix("bundle/")] = data
        elif path == CERTIFICATE:
            sealed[path] = data
        elif path.startswith("authoring/"):
            name = path.removeprefix("authoring/")
            if archives._is_sealed(name) and not name.startswith(archives.SEALED_ROOTS):
                sealed[name] = data
    return sealed


def certify_warnings(sandbox: Any) -> list[dict[str, Any]]:
    """What certifying dropped from or narrowed in the suite; best-effort."""
    try:
        report = _read_report(sandbox, CERTIFY_REPORT_PATH) or {}
    except Exception:  # noqa: BLE001 - an older image writes no report
        return []
    warnings: list[dict[str, Any]] = []
    dropped = report.get("dropped")
    if isinstance(dropped, list) and dropped:
        warnings.append(
            {"code": "scenario_dropped", "keys": [str(key) for key in dropped]}
        )
    narrowed = report.get("narrowed")
    if isinstance(narrowed, dict) and narrowed:
        warnings.append({"code": "sub_goals_narrowed", "scenarios": narrowed})
    return warnings


def certify_failed_actions(sandbox: Any) -> list[dict[str, str]] | None:
    """The action probes a rejected certify failed, each ``{action, reason}``; ``None``
    when the report is absent or unreadable."""
    try:
        report = _read_report(sandbox, ACTION_CERTIFICATION_PATH)
    except Exception as exc:  # noqa: BLE001 - a certify can stop before it probes actions
        logger.info("harness_certify_action_report_unread", error=type(exc).__name__)
        return None
    actions = (report or {}).get("actions")
    if not isinstance(actions, list):
        return None
    return [
        {
            "action": str(item.get("action") or ""),
            "reason": str(item.get("reason") or ""),
        }
        for item in actions
        if isinstance(item, dict) and item.get("status") == "failed"
    ]


def fill_bundle(
    job: HostedHarnessJob, attempt: Any, sandbox: Any, manifest: Mapping[str, Any]
) -> None:
    """Cache the bundle a miss just certified; the first writer wins. Never raises.

    ``manifest`` is the certified bundle's manifest, which lists the files to pack.
    """
    log = {
        "run_id": str(job.id),
        "environment_id": str(job.environment_id),
        "bundle_id": str(job.assembled_bundle_id),
    }
    attempt_number = int(getattr(attempt, "attempt_number", 0) or 0)
    try:
        if not _set_fill_attempt(job, attempt_number, claim=True):
            return
        bundle = HarnessAssembledBundle._base_manager.filter(
            id=job.assembled_bundle_id
        ).first()
        if bundle is None or bundle.state == HarnessAssembledBundle.State.READY:
            # The run still records the bundle it certified unless this attempt
            # has been displaced by a rerun, retry, or continuation.
            digest = manifest.get("digest")
            if isinstance(digest, str) and _BUNDLE_DIGEST.fullmatch(digest):
                with transaction.atomic():
                    jobs = HostedHarnessJob.no_workspace_objects.filter(id=job.id)
                    current_job = jobs.select_for_update().first()
                    if current_job is not None and not _attempt_is_displaced(
                        attempt_number, current_job
                    ):
                        jobs.update(bundle_digest=digest)
            logger.info("harness_bundle_cache", outcome="fill_skipped", **log)
            return
        paths = bundle_paths(manifest)
        if paths is None:
            release_certify_claim_best_effort(job, attempt=attempt)
            logger.warning(
                "harness_bundle_cache",
                outcome="fill_skipped",
                reason="manifest_invalid",
                **log,
            )
            return
        sandbox.fs.upload_file(_fill_list(paths), _FILL_LIST)
        packed = sandbox.process.exec(
            _fill_command(), timeout=_FILL_EXEC_TIMEOUT_SECONDS
        )
        if packed.exit_code:
            # Packing the same files fails again, so the fill claim is kept, but release
            # the single-flight bundle lease so waiting siblings do not stall until TTL.
            release_certify_claim_best_effort(job, attempt=attempt)
            logger.warning(
                "harness_bundle_cache",
                outcome="fill_skipped",
                reason="pack_failed",
                exit_code=packed.exit_code,
                **log,
            )
            return
        with read_archive_to_spool(
            sandbox, _FILL_ARCHIVE, timeout=_FILL_DOWNLOAD_TIMEOUT_SECONDS
        ) as archive_spool:
            sealed = _filled_files(archives.read_archive(archive_spool), paths)
        certificate = sealed_certificate(sealed)
        if certificate is None:
            # Not all written yet; a later poll packs it again.
            _set_fill_attempt(job, attempt_number, claim=False)
            logger.warning(
                "harness_bundle_cache",
                outcome="fill_skipped",
                reason="incomplete",
                **log,
            )
            return
        if not certifies_bundle(sealed):
            release_certify_claim_best_effort(job, attempt=attempt)
            logger.warning(
                "harness_bundle_cache",
                outcome="fill_skipped",
                reason="certificate_digest_mismatch",
                **log,
            )
            return
        digest, _ = manifest_facts(sealed)
        body = archives.pack_archive(sealed)
        object_key = bundle_object_key(
            job.organization_id, bundle.job_id, bundle.assembly_key, body
        )
        # Check displacement before uploading archive bytes so a displaced
        # attempt does not stage an unneeded object.
        if attempt_number > 0:
            current_job = HostedHarnessJob.no_workspace_objects.filter(
                id=job.id
            ).first()
            if current_job is not None and _attempt_is_displaced(
                attempt_number, current_job
            ):
                logger.info(
                    "harness_bundle_cache",
                    outcome="fill_skipped",
                    reason="attempt_displaced",
                    **log,
                )
                return
        archives.put_archive(object_key, body)
        # What a row was certified again for stays on it, stamped with the harness that built it.
        # If this heal restored all kept provider target records, mark the row whole and settle the stamp.
        again: dict[str, Any] = {
            name: value
            for name in ("recast", _PROVIDER_HEAL_TRIED)
            if (value := (bundle.certificate or {}).get(name))
        }
        if again.get(_PROVIDER_HEAL_TRIED):
            if _provider_seal_restored(job, sealed):
                again.pop(_PROVIDER_HEAL_TRIED, None)
                again[_PROVIDER_CHECKED] = True
            elif (
                produced_harness := (certificate.get("runtime") or {}).get(
                    "harness_version"
                )
            ) and isinstance(heal_tried := again.get(_PROVIDER_HEAL_TRIED), Mapping):
                again[_PROVIDER_HEAL_TRIED] = {
                    **heal_tried,
                    "harness": str(produced_harness),
                }
        warnings = certify_warnings(sandbox)
        # Guard post-I/O publication under the job lock so a displaced attempt
        # never writes bundle_digest or marks the shared bundle READY, nor does one
        # whose job already has another launch certifying the bundle.
        with transaction.atomic():
            lock_environment_of(job)
            locked_job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            locked_bundle = (
                HarnessAssembledBundle._base_manager.select_for_update()
                .filter(id=bundle.id)
                .first()
            )
            refused = None
            if _attempt_is_displaced(attempt_number, locked_job):
                refused = "attempt_displaced"
            elif locked_bundle is not None and _claimed_by_another_launch(
                locked_bundle.certificate, job, attempt
            ):
                refused = "claim_taken"
            if refused is not None:
                logger.info(
                    "harness_bundle_cache",
                    outcome="fill_skipped",
                    reason=refused,
                    **log,
                )
                return
            HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
                bundle_digest=digest
            )
            filled = (
                HarnessAssembledBundle._base_manager.filter(id=bundle.id)
                .exclude(state=HarnessAssembledBundle.State.READY)
                .update(
                    state=HarnessAssembledBundle.State.READY,
                    object_key=object_key,
                    sha256=archives.sha256_hex(body),
                    size=len(body),
                    bundle_digest=digest,
                    certificate={**certificate, **again},
                    certification_files=certification_files(sealed, object_key),
                    rl_certify_data=_sealed_rl_data(
                        sealed, expected_bundle_digest=digest
                    ),
                    warnings=warnings,
                    built_by_attempt_id=attempt.id,
                    error=None,
                    updated_at=timezone.now(),
                )
            )
        if filled:
            if (certificate.get("runtime") or {}).get("harness_version"):
                cache.delete(f"harness-current-version:{job.organization_id}")
            logger.info("harness_bundle_cache", outcome="filled", **log)
            return
        current = (
            HarnessAssembledBundle._base_manager.filter(id=bundle.id)
            .values_list("bundle_digest", flat=True)
            .first()
        )
        logger.info(
            "harness_bundle_cache",
            outcome="fill_skipped",
            reason="different_digest" if current != digest else "already_ready",
            **log,
        )
    except Exception:  # noqa: BLE001 - the cache is best-effort; the run goes on
        logger.exception(
            "harness_bundle_cache", outcome="fill_skipped", reason="error", **log
        )
        try:
            # A later poll packs it again.
            _set_fill_attempt(job, attempt_number, claim=False)
        except Exception:  # noqa: BLE001
            logger.exception("harness_bundle_cache", outcome="fill_unreleased", **log)


def mark_failed(
    job: HostedHarnessJob,
    failure: dict[str, Any],
    *,
    failed_actions: list[dict[str, str]] | None = None,
    attempt: Any = None,
) -> None:
    """A rejected certify leaves its row failed with the actions it failed, so the next
    run rebuilds; a validation job's failure is marked as the validation's. A hit whose
    source check failed puts its row back to pending and forgets the job's memoised
    launch, so the next attempt, a Resume included, certifies again or falls back. While
    another launch of the job than ``attempt``'s certifies the row, it stays that one's.
    """
    from simulate.services.harness_versioning.validation import (
        FAILURE_SOURCE,
        certify_only,
        platform_failure,
    )

    assembly = _assembly(job)
    if assembly is None or job.assembled_bundle_id is None:
        return
    attempt_number = (
        int(getattr(attempt, "attempt_number", 0) or 0) if attempt is not None else 0
    )
    if attempt_number > 0:
        current_job = HostedHarnessJob.no_workspace_objects.filter(id=job.id).first()
        if current_job is not None and _attempt_is_displaced(
            attempt_number, current_job
        ):
            return
    rows = HarnessAssembledBundle._base_manager.filter(id=job.assembled_bundle_id)
    if assembly.get("outcome") == "hit":
        # The poll holds the job's lock, which a launch takes ahead of claiming.
        certificate = rows.values_list("certificate", flat=True).first()
        if _claimed_by_another_launch(certificate, job, attempt):
            return
        # Only the object this run replayed; a newer fill stays.
        rows.filter(object_key=assembly.get("bundle_object_key")).update(
            **_RESET, updated_at=timezone.now()
        )
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            payload = dict(locked.payload or {})
            metadata = dict(payload.get("metadata") or {})
            memo = {
                k: v
                for k, v in (metadata.get("assembly") or {}).items()
                if k not in _LAUNCH_MEMO_KEYS
            }
            metadata["assembly"] = memo
            payload["metadata"] = metadata
            locked.payload = payload
            locked.save(update_fields=["payload", "updated_at"])
        job.payload = locked.payload
        outcome = "reset"
    elif certify_only(job) and platform_failure(failure, failed_actions):
        # A check that failed on our side settles as unavailable, never failed.
        return
    elif assembly.get("outcome") == "miss":
        code = (
            EGRESS_BLOCKED
            if failure.get("code") == EGRESS_BLOCKED
            else "authoring_runtime_validation_failed"
        )
        from simulate.services.harness_failure_attribution import (
            public_failure_for_dict,
        )

        pub = public_failure_for_dict(failure, can_retry=False)
        error: dict[str, Any] = {
            "code": code,
            "message": str(failure.get("message") or "")[:1000],
            "run_id": str(job.id),
        }
        if code == EGRESS_BLOCKED:
            hosts = blocked_hosts_from(failure)
            if hosts:
                error["blocked_hosts"] = hosts
        if pub:
            error["public_code"] = pub["code"]
            error["public_message"] = pub["message"]
        if failed_actions is not None:
            error["failed_actions"] = failed_actions
        excerpt = reported_excerpt(failure, audience="staff")
        if excerpt:
            error["excerpt"] = excerpt
        if certify_only(job):
            error["source"] = FAILURE_SOURCE
        with transaction.atomic():
            bundle = rows.select_for_update().first()
            if bundle is None or bundle.state == HarnessAssembledBundle.State.READY:
                return
            # A stale leader whose lease expired must not wipe another live leader's
            # claim, nor an attempt the claim of its own job's next launch.
            leader_id = _claim_is_active(bundle.certificate, job)
            if leader_id is None and _claimed_by_another_launch(
                bundle.certificate, job, attempt
            ):
                leader_id = str(job.id)
            if leader_id is not None:
                logger.info(
                    "harness_bundle_certify_claim",
                    action="mark_failed_skipped",
                    run_id=str(job.id),
                    leader_run_id=leader_id,
                    bundle_id=str(bundle.id),
                )
                return
            rows.filter(id=bundle.id).exclude(
                state=HarnessAssembledBundle.State.READY
            ).update(
                state=HarnessAssembledBundle.State.FAILED,
                # A certify for the cast that failed leaves no stamp, so the next launch claims it again.
                certificate=None,
                error=error,
                updated_at=timezone.now(),
            )
        outcome = "failed"
    else:
        return
    logger.info(
        "harness_bundle_cache",
        outcome=outcome,
        run_id=str(job.id),
        bundle_id=str(job.assembled_bundle_id),
    )
