"""Prebuilt environment releases on the platform: registration, compositions and run manifests.

`api_contracts/harness/environment-releases.md` §3, §6, §7. ALK seals and verifies releases; the
platform stores their archives, produces bindings and run manifests with the same canonical digest,
and delivers all of them to the run sandbox, where `fi.alk.harness.releases compose` verifies them
before anything runs.

A composition is the "adapted environment": a completed `HostedHarnessJob` whose payload points at
immutable releases and a binding instead of an authoring archive. Its scenario records are created
from the suite's `provision.json`, so runs use the existing selected-run machinery unchanged.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import re
import shlex
import sqlite3
import tarfile
import tempfile
import uuid
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, TypeVar

import structlog
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from minio.error import S3Error

from simulate.constants.harness_environment import (
    ADAPTATION_APPROVAL_PREFIX,
    ADAPTATION_APPROVALS,
    SYNTHETIC_MODALITIES,
)
from simulate.constants.hosted_harness import PROVIDER_IMPORT_CONNECTORS
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentBinding,
    HarnessAgentVersionRuntime,
    HarnessEnvironmentRelease,
    HarnessReleaseLock,
    HarnessRunManifest,
    HarnessSuiteRelease,
    HostedAgentSpec,
    HostedHarnessArtifact,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_release import PUBLISHED_VISIBILITIES
from simulate.selectors.agent_environments import in_scope
from simulate.services.connected_agent_config import is_http_url
from simulate.services.harness_credentials import ANY_WORKSPACE
from simulate.services.harness_storage import TRIAL_MEDIA_PREFIX, put_private
from simulate.services.harness_versioning.world_sqlite import (
    UnquotableNameError,
    open_world,
    quoted,
    table_columns,
    table_names,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    canonical_digest,
    canonical_json_bytes,
    create_hosted_job,
    next_run_cycle,
)
from simulate.services.hosted_harness_validation import validate_jsonb_strings
from simulate.services.hosted_runner import TARGET_API_KEY_ENV
from tfc.utils.evaluation_denials import EvaluationDenied
from tfc.utils.private_storage import (
    get_private_object,
    remove_private_object,
)
from tfc.utils.storage_client import get_storage_client

if TYPE_CHECKING:
    from simulate.services.harness_capacity import WidthLimit
    from simulate.services.harness_designs import DesignLaunch

logger = structlog.get_logger(__name__)

ENVIRONMENT_RELEASE_SCHEMA = "futureagi.environment-release.v1"
SUITE_RELEASE_SCHEMA = "futureagi.suite-release.v1"
AGENT_BINDING_SCHEMA = "futureagi.agent-binding.v1"
BINDING_PROOF_SCHEMA = "futureagi.binding-proof.v1"
RUN_MANIFEST_SCHEMA = "futureagi.run-manifest.v1"
ADAPTATION_RESULT_SCHEMA = "futureagi.adaptation-result.v1"
RUNTIME_ENGINE = "postgres"
BENCHMARK_PROOF_ENGINES: frozenset[str] = frozenset(
    {
        "benchmark_grader",
        "benchmark_grader_parity",
        "bench_oracle_nop_contrast",
    }
)
_MATERIALIZED_CONFIG = "materialization_config.json"
_MATERIALIZED_PRIVATE_GT_DIR = "private/ground_truth"
_MATERIALIZED_PROOF_GATES: tuple[str, ...] = (
    "materialized",
    "ground_truth_digest",
    "inv2_isolated",
    "media_digest",
    "quality_passed",
)
_MATERIALIZED_RUNTIME_ENGINES: frozenset[str] = frozenset(
    {"materialization", "materialized"}
)
# A release's world snapshot, and the table its configurable policy lives in (contract §2.1).
WORLD = "world"
POLICY_TABLE = "environment_policy"
# What `compose` builds (contract §6); anything else would fail inside the sandbox.
HOSTED_AGENT = "hosted_agent"
# A connected code agent, adapted as ALK's declared agent and run from its own code
# (`harness_code_agents`); `metadata.code_agent` says how its run starts it.
MCP_CLIENT = "mcp_client"
CODE_AGENT = "code_agent"
HTTP_CHAT_CONNECTORS = frozenset({"http", "chat_endpoint"})
ADAPTATION_TARGET_KEY_ENV = "API_KEY"
COMPOSABLE = {
    *((connector, "provider_import") for connector in PROVIDER_IMPORT_CONNECTORS),
    ("http", "connect_only"),
    ("chat_endpoint", "connect_only"),
    ("http", None),
    ("chat_endpoint", None),
    (HOSTED_AGENT, None),
    (MCP_CLIENT, None),
}
MODALITY = {
    "retell_chat": "text",
    "retell": "voice",
    "vapi": "voice",
    "http": "text",
    "chat_endpoint": "text",
    HOSTED_AGENT: "text",
    MCP_CLIENT: "text",
}
# Contract §2.4: a normalized binding always carries every field.
BINDING_FIELDS = frozenset(
    {
        "schema_version",
        "digest",
        "agent",
        "environment",
        "mode",
        "agent_tools",
        "tools",
        "fixtures",
        "aliases",
        "rendering",
        "prompt_changes",
    }
)

RELEASES_ROOT = "/work/releases"
BINDING_PATH = "/work/binding.json"
RUN_MANIFEST_PATH = "/work/run-manifest.json"
# Where every run unpacks its job's source; a code agent's run starts the agent from here.
CODE_SOURCE_PATH = "/work/source"
BINDING_PROOF_PATH = "/work/binding-proof.json"


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _error(
    code: str, message: str, status_code: int = 400, *, retryable: bool = False
) -> HostedHarnessError:
    return HostedHarnessError(
        code, message, status_code=status_code, retryable=retryable
    )


def _hex(digest: str) -> str:
    if not _DIGEST.fullmatch(digest):
        raise _error("release_invalid", f"{digest!r} is not a release digest")
    return digest.removeprefix("sha256:")


def _read(directory: Path, name: str) -> Any:
    try:
        return json.loads((directory / name).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _error("release_invalid", f"{directory / name}: {exc}") from exc


def _read_object(directory: Path, name: str) -> dict[str, Any]:
    document = _read(directory, name)
    if not isinstance(document, dict):
        raise _error("release_invalid", f"{directory / name} is not an object")
    return document


def _digest_of(reference: Any) -> Any:
    return reference.get("digest") if isinstance(reference, dict) else None


def _release_digest(manifest: dict[str, Any]) -> str:
    """ALK's release digest (`object_digest`, contract §3): the manifest without `digest` and
    `files`, then each file record in its listed order, length-prefixed."""
    core = {
        key: value for key, value in manifest.items() if key not in {"digest", "files"}
    }
    digest = hashlib.sha256(canonical_json_bytes(core))
    for record in manifest.get("files") or []:
        encoded = canonical_json_bytes(record)
        digest.update(len(encoded).to_bytes(8, "big"))
        digest.update(encoded)
    return "sha256:" + digest.hexdigest()


def _verified(directory: Path, name: str) -> dict[str, Any]:
    """A sealed manifest whose digest is recomputed and whose files are exactly those listed,
    byte for byte. A release is registered on what it holds, not on what its manifest claims."""
    manifest = _read_object(directory, name)
    files = manifest.get("files") or []
    if not isinstance(files, list) or not all(
        isinstance(one, dict) and isinstance(one.get("path"), str) for one in files
    ):
        raise _error("release_invalid", f"{name}: files is not a list of records")
    if _release_digest(manifest) != manifest.get("digest"):
        raise _error(
            "release_invalid", f"{name}: the digest does not match its contents"
        )
    listed = {
        record.get("path"): (record.get("sha256"), record.get("size"))
        for record in files
    }
    present = {}
    for path in sorted(directory.rglob("*")):
        relative = path.relative_to(directory).as_posix()
        if path.is_symlink():
            raise _error("release_invalid", f"{name}: {relative} is a symlink")
        if path.is_dir() or relative == name:
            continue
        content = path.read_bytes()
        present[relative] = (hashlib.sha256(content).hexdigest(), len(content))
    if listed != present:
        changed = sorted(
            path
            for path in set(listed) | set(present)
            if listed.get(path) != present.get(path)
        )
        raise _error(
            "release_invalid", f"{name}: files do not match: {', '.join(changed)}"
        )
    return manifest


def _archive(directory: Path) -> bytes:
    """A reproducible tar.gz of a sealed release directory."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for path in sorted(directory.rglob("*")):
            if path.is_dir():
                continue
            info = tarfile.TarInfo(path.relative_to(directory).as_posix())
            content = path.read_bytes()
            info.size, info.mtime, info.mode = len(content), 0, 0o644
            tar.addfile(info, io.BytesIO(content))
    return gzip.compress(raw.getvalue(), mtime=0)


def _upload(object_key: str, body: bytes) -> None:
    put_private(object_key, body, "application/gzip")


def upload_release_archive(object_key: str, body: bytes) -> None:
    """Upload a sealed release `.tar.gz` archive to object storage."""
    _upload(object_key, body)


def download_release_archive(object_key: str) -> bytes:
    """Download a sealed release `.tar.gz` archive from object storage."""
    return _download(object_key)


def release_manifest_digest(manifest: dict[str, Any]) -> str:
    """Compute ALK's canonical release digest over a manifest and its listed files."""
    return _release_digest(manifest)


def _remove(object_key: str) -> None:
    """Remove a stored object nothing refers to; storage that can't be reached leaves it."""
    try:
        remove_private_object(object_key, client=get_storage_client())
    except Exception:  # noqa: BLE001
        logger.warning(
            "harness_object_orphan_left", object_key=object_key, exc_info=True
        )


def _download(object_key: str) -> bytes:
    response = None
    try:
        response = get_private_object(object_key, client=get_storage_client())
        return response.read()
    except S3Error as exc:
        if exc.code != "NoSuchKey":
            raise
        raise _error(
            "release_archive_missing", "The release archive is missing.", 422
        ) from exc
    finally:
        if response is not None:
            response.close()
            response.release_conn()


def _key(organization, kind: str, digest: str) -> str:
    owner = str(organization.id) if organization is not None else "system"
    return f"harness-releases/{owner}/{kind}/{_hex(digest)}.tar.gz"


# --- registration ------------------------------------------------------------------------------


@contextmanager
def owned_by_organization(organization):
    """Write rows owned by exactly `organization`, `None` meaning a system release.

    The tenant-context save hooks (`tfc/utils/signals.py`, `BaseModel.save`) fill a missing
    organization from the current request; for a system release that would silently make it one
    organization's. The caller's context is restored afterwards.
    """
    from tfc.middleware.workspace_context import (
        get_current_organization,
        get_current_workspace,
        set_workspace_context,
    )

    previous = (get_current_workspace(), get_current_organization())
    set_workspace_context(workspace=None, organization=organization)
    try:
        yield
    finally:
        set_workspace_context(workspace=previous[0], organization=previous[1])


# Backwards-compatible alias used by harness_composition_edits and tests.
_owned_by = owned_by_organization


def _in_workspace(workspace, prefix: str = "") -> Q:
    """Environment releases `workspace` may see: its own, those with no workspace, and those
    published to the organization, which are all organization-wide. A design's or
    customization's releases otherwise stay in the workspace it was built in."""
    if workspace is ANY_WORKSPACE:
        return Q()
    published = Q(**{f"{prefix}visibility__in": PUBLISHED_VISIBILITIES})
    if not prefix:
        return in_scope(workspace) | Q(workspace__isnull=True) | published
    if workspace is None:
        return Q(**{f"{prefix}workspace__isnull": True}) | published
    return (
        Q(**{f"{prefix}workspace": workspace})
        | Q(**{f"{prefix}workspace__isnull": True})
        | published
    )


def _suite_in_workspace(workspace) -> Q:
    """Suite releases `workspace` may see: its own and those with no workspace, plus the suites
    sealed with a published environment in that environment's workspace. A suite another
    workspace customized on top of a published environment stays in that workspace."""
    if workspace is ANY_WORKSPACE:
        return Q()
    return (
        in_scope(workspace)
        | Q(workspace__isnull=True)
        | Q(
            environment__visibility__in=PUBLISHED_VISIBILITIES,
            workspace=F("environment__workspace"),
        )
    )


def _visible(model, organization, digest: str):
    """The release `organization` may build on: its own first, otherwise a system release.
    Never another organization's, whatever digest it holds."""
    candidates = model.no_workspace_objects.filter(digest=digest)
    own = candidates.filter(organization=organization).first() if organization else None
    return own or candidates.filter(organization__isnull=True).first()


def _usable(model, organization, workspace):
    """System releases and `organization`'s releases that `workspace` may see. Pass
    `ANY_WORKSPACE` only where no workspace exists; it is never a default."""
    scope = (
        _suite_in_workspace(workspace)
        if model is HarnessSuiteRelease
        else _in_workspace(workspace)
    )
    return model.no_workspace_objects.filter(
        Q(organization__isnull=True) | (Q(organization=organization) & scope),
        deleted=False,
    )


def visible_suite(organization, suite_id, workspace) -> HarnessSuiteRelease:
    """A suite release the caller in `workspace` may build on, by id, or 404."""
    env_in_scope = (
        Q()
        if workspace is ANY_WORKSPACE
        else Q(environment__organization__isnull=True)
        | (
            Q(environment__organization=organization)
            & _in_workspace(workspace, prefix="environment__")
        )
    )
    suite: HarnessSuiteRelease | None = (
        _usable(HarnessSuiteRelease, organization, workspace)
        .filter(env_in_scope)
        .select_related("environment", "environment__parent")
        .filter(id=suite_id)
        .first()
    )
    if suite is None:
        raise _error("release_not_found", "suite release not found", 404)
    return suite


def _discarded_agent_version(version: AgentVersion) -> bool:
    runtime = getattr(version, "harness_runtime", None)
    return (
        runtime is not None
        and runtime.preflight_status
        == HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
    )


def organization_agent_version(
    organization, workspace, version_id, *, for_adaptation: bool = False
) -> AgentVersion:
    """Find the version in its workspace. Discarded versions remain readable in historical
    designs but cannot be selected for a new adaptation."""
    where = Q(agent_definition__workspace=workspace)
    if workspace is None or workspace.is_default:
        where |= Q(agent_definition__workspace__isnull=True)
    version = AgentVersion.no_workspace_objects.filter(
        where, id=version_id, organization=organization, deleted=False
    ).first()
    if version is None or (for_adaptation and _discarded_agent_version(version)):
        raise _error("agent_version_not_found", "agent version not found", 404)
    return version


def scenario_origin(entry: dict[str, Any]) -> str:
    """Benchmark tasks without a recorded origin belong to the base suite."""
    origin = entry.get("origin")
    return origin if isinstance(origin, str) else "base"


def _suite_summary(
    suite: HarnessSuiteRelease, lock: dict[str, Any] | None = None
) -> dict[str, Any]:
    from simulate.models.harness_versioning import TaskSplit
    from simulate.services import rl_corpora

    if rl_corpora.is_corpus_suite(suite):
        roster = rl_corpora.roster_for_suite(suite)
        counts = roster.counts()
        train_count = counts.get(TaskSplit.TRAIN, 0)
        test_count = counts.get(TaskSplit.TEST, 0)
        return {
            "id": str(suite.id),
            "digest": suite.digest,
            "name": suite.name,
            "scenario_count": train_count + test_count,
            "train_count": train_count,
            "test_count": test_count,
            "origins": {"base": 0, "specialized": 0, "custom": 0},
            "source": rl_corpora.CORPUS_SOURCE,
            "evaluation_only": roster.evaluation_only,
            "policy_profile": suite.manifest.get("policy_profile") or {},
            "lock": lock,
        }
    scenarios = suite.manifest.get("scenarios") or []
    origins = {"base": 0, "specialized": 0, "custom": 0}
    for entry in scenarios:
        origin = scenario_origin(entry)
        origins[origin] = origins.get(origin, 0) + 1
    return {
        "id": str(suite.id),
        "digest": suite.digest,
        "name": suite.name,
        "scenario_count": len(scenarios),
        "origins": origins,
        "policy_profile": suite.manifest.get("policy_profile") or {},
        "lock": lock,
    }


def base_suite_of(suites: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Select the release's primary base suite, matching `readyEnvironments.js`."""
    if not suites:
        return None
    for suite in suites:
        if str(suite.get("name") or "").endswith("_base"):
            return dict(suite)
    for suite in suites:
        scenario_count = int(suite.get("scenario_count") or 0)
        origins = suite.get("origins") or {}
        if origins.get("base") == scenario_count:
            return dict(suite)
    return dict(suites[0])


def serialize_releases(
    organization, environments: Sequence[HarnessEnvironmentRelease], workspace
) -> list[dict[str, Any]]:
    """Serialize environment releases with the suites `workspace` may use, their locks and
    metadata. `workspace` is required: pass `ANY_WORKSPACE` only where no workspace exists."""
    envs = list(environments)
    if not envs:
        return []
    suites: dict[Any, list[HarnessSuiteRelease]] = {}
    for suite in (
        _usable(HarnessSuiteRelease, organization, workspace)
        .filter(environment__in=envs)
        .order_by("name", "created_at")
    ):
        suites.setdefault(suite.environment_id, []).append(suite)
    from simulate.services.harness_release_locks import lock_summary

    locks = {
        lock.suite_id: lock_summary(lock)
        for lock in HarnessReleaseLock._base_manager.filter(suite__environment__in=envs)
    }
    from simulate.services.public_benchmarks import (
        benchmark_release_summary_for_release,
    )

    results = []
    for environment in envs:
        rules = (environment.policy or {}).get("rules") or []
        manifest = environment.manifest or {}
        results.append(
            {
                "id": str(environment.id),
                "digest": environment.digest,
                "name": environment.name,
                "system": environment.organization_id is None,
                "visibility": environment.visibility,
                "parent": (
                    {
                        "digest": environment.parent.digest,
                        "name": environment.parent.name,
                    }
                    if environment.parent is not None
                    else None
                ),
                "provenance": list(
                    (manifest.get("metadata") or {}).get("provenance") or []
                ),
                "tools": [
                    {
                        "name": tool["name"],
                        "description": tool.get("description") or "",
                        "mutates_state": bool(tool.get("mutates_state")),
                    }
                    for tool in environment.tools
                ],
                "policy": {
                    "parameters": [
                        {
                            "name": name,
                            "type": spec.get("type"),
                            "default": spec.get("default"),
                            "allowed": spec.get("allowed"),
                        }
                        for rule in rules
                        if rule.get("class") == "configurable_environment_policy"
                        for name, spec in (rule.get("parameters") or {}).items()
                    ],
                    "agent_rules": [
                        {"id": rule["id"], "text": rule.get("text") or ""}
                        for rule in rules
                        if rule.get("class") == "agent_policy"
                    ],
                },
                "suites": [
                    _suite_summary(suite, locks.get(suite.id))
                    for suite in suites.get(environment.id, [])
                ],
                "catalogue": (environment.manifest.get("metadata") or {}).get(
                    "catalogue"
                ),
                "derived_from": _derived_from(organization, environment),
                "container_image": container_image_provenance(manifest),
                "benchmark_release": benchmark_release_summary_for_release(environment),
            }
        )
    return results


def list_releases(organization, workspace) -> list[dict[str, Any]]:
    """The environment releases `organization` may compose (contract §7.6): system releases and
    its own, each with the suites it may use. A release sealed again under its name replaces the
    earlier one in the list; what was made from the earlier one still finds it by digest."""
    usable = list(
        _usable(HarnessEnvironmentRelease, organization, workspace)
        .select_related("parent")
        .order_by("name", "created_at", "id")
    )
    newest = {(release.organization_id, release.name): release for release in usable}
    # A design published as a prebuilt environment is the same content as the organization's
    # own release; the prebuilt one is listed in its place.
    published = {one.digest for one in newest.values() if one.organization_id is None}
    environments = [
        one
        for one in newest.values()
        if one.organization_id is None or one.digest not in published
    ]
    return serialize_releases(organization, environments, workspace)


def container_image_provenance(
    manifest: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    """Container-image provenance for a release sealed from a pinned container image, else None."""
    metadata = (manifest or {}).get("metadata")
    if (
        not isinstance(metadata, Mapping)
        or metadata.get("source_kind") != "container_image"
    ):
        return None
    provenance: dict[str, Any] = {
        "image_ref": metadata.get("image_ref") or None,
        "resolved_image_digest": metadata.get("resolved_image_digest") or None,
        "runtime": metadata.get("runtime") or None,
        "inspected_at": metadata.get("inspected_at") or None,
    }
    raw_sources = metadata.get("artifact_sources")
    if isinstance(raw_sources, Mapping):
        from simulate.services.harness_image_worlds import normalize_artifact_sources

        provenance["artifact_sources"] = normalize_artifact_sources(raw_sources)
    return provenance


def _lineage(environment: HarnessEnvironmentRelease) -> str:
    """The `release:<digest>` a sealed copy names as its source: ALK seals it under the
    manifest's provenance."""
    provenance = (environment.manifest or {}).get("provenance") or {}
    return str(provenance.get("derived_from") or "")


def _derived_from(organization, environment: HarnessEnvironmentRelease):
    """The ready environment a copy was made from, as its sealed manifest names it; None for
    one that is no copy, or whose source this organization can't see."""
    reference = _lineage(environment)
    if not reference.startswith("release:"):
        return None
    source = _visible(
        HarnessEnvironmentRelease, organization, reference.removeprefix("release:")
    )
    if source is None:
        return None
    return {
        "digest": source.digest,
        "name": source.name,
        "title": ((source.manifest.get("metadata") or {}).get("catalogue") or {}).get(
            "title"
        ),
    }


def scenario_document_path(entry: Mapping[str, Any]) -> str:
    """Path to a suite entry's `scenario.json` inside the release archive.

    Standard suites store the folder (`"scenarios/<slug>"`) in `entry["path"]`;
    public benchmark suites may store either the folder or the file path
    (`"scenarios/<slug>/scenario.json"`).
    """
    path = str(entry.get("path") or "").strip().rstrip("/")
    if path == "scenario.json" or path.endswith("/scenario.json"):
        return path
    return f"{path}/scenario.json" if path else "scenario.json"


def scenario_folder(entry: Mapping[str, Any]) -> str:
    """Folder path (`"scenarios/<slug>"`) of a suite entry inside the release archive."""
    folder = entry.get("folder")
    if isinstance(folder, str) and folder.strip():
        return folder.strip().rstrip("/")
    path = str(entry.get("path") or "").strip().rstrip("/")
    if path == "scenario.json":
        return ""
    if path.endswith("/scenario.json"):
        return path[: -len("/scenario.json")]
    return path


def is_public_benchmark_suite(suite: HarnessSuiteRelease | None) -> bool:
    """Whether `suite` (or its environment release) is a sealed public benchmark release."""
    if suite is None:
        return False
    suite_manifest = suite.manifest if isinstance(suite.manifest, Mapping) else {}
    if suite_manifest.get("source") == "public_benchmark":
        return True
    env = getattr(suite, "environment", None)
    env_manifest = (
        env.manifest if env is not None and isinstance(env.manifest, Mapping) else {}
    )
    return env_manifest.get("source") == "public_benchmark"


def _check_entries(suite: dict[str, Any]) -> None:
    """Every scenario of a verified suite is read at its entry's `path`, so each one names a
    folder or `scenario.json` file of the suite whose scenario its manifest lists: relative,
    normalized and never out of the suite."""
    listed = {record.get("path") for record in suite.get("files") or []}
    entries = suite.get("scenarios")
    if not isinstance(entries, list):
        raise _error("release_invalid", "suite.json lists no scenarios")
    for entry in entries:
        entry = entry if isinstance(entry, dict) else {}
        path = entry.get("path")
        doc_path = scenario_document_path(entry) if isinstance(path, str) else ""
        folder = entry.get("folder")
        expected_parent = PurePosixPath(doc_path).parent.as_posix() if doc_path else ""
        folder_valid = folder is None or (
            isinstance(folder, str)
            and folder not in {"", "."}
            and not PurePosixPath(folder).is_absolute()
            and ".." not in PurePosixPath(folder).parts
            and PurePosixPath(folder).as_posix() == folder
            and folder == expected_parent
        )
        if not (
            isinstance(entry.get("key"), str)
            and isinstance(entry.get("origin"), str)
            and isinstance(path, str)
            and path not in {"", "."}
            and not PurePosixPath(path).is_absolute()
            and ".." not in PurePosixPath(path).parts
            and PurePosixPath(path).as_posix() == path
            and doc_path in listed
            and folder_valid
        ):
            raise _error(
                "release_invalid", f"suite.json has an invalid scenario path: {path!r}"
            )


def _has_bench_world_runtime(
    suite: Mapping[str, Any], environment_manifest: Mapping[str, Any] | None = None
) -> bool:
    for manifest in (suite, environment_manifest):
        if isinstance(manifest, Mapping):
            runtime = manifest.get("world_runtime")
            if isinstance(runtime, str) and runtime.strip():
                return True
    return False


def _extract_bench_splits(
    suite_dir: Path, suite: Mapping[str, Any]
) -> dict[str, str] | None:
    """Read and validate sealed train/test splits for a bench suite release.

    Prefers ``splits.json`` in the sealed suite directory (supporting ALK's
    ``{"rule": ..., "splits": {...}}`` envelope, ready-splits documents, and flat
    ``{task_key: "train" | "test"}`` objects) and falls back to ``suite["splits"]``
    when present on the manifest.
    """
    from simulate.models.harness_versioning import TaskSplit

    raw_splits: Any = None
    splits_path = suite_dir / "splits.json"
    if splits_path.is_file():
        doc = _read_object(suite_dir, "splits.json")
        raw_splits = doc.get("splits") if "splits" in doc else doc
    elif "splits" in suite and suite.get("splits") is not None:
        raw_splits = suite.get("splits")
    else:
        return None

    if not isinstance(raw_splits, Mapping) or not raw_splits:
        raise _error(
            "release_invalid",
            "bench suite splits must be a non-empty mapping of task keys to train or test",
        )
    valid_splits = (TaskSplit.TRAIN, TaskSplit.TEST)
    normalized: dict[str, str] = {}
    for key, val in raw_splits.items():
        if not isinstance(key, str) or not key.strip() or val not in valid_splits:
            raise _error(
                "release_invalid",
                "bench suite splits must map non-empty task keys to train or test",
            )
        normalized[key] = str(val)
    return normalized


def _extract_materialized_splits(suite_dir: Path) -> dict[str, str] | None:
    """Read, unwrap, and validate ``splits.json`` for a materialized suite release.

    ALK's ``dump_splits`` writes ``{"rule": ..., "splits": {key: "train"|"test"}}``;
    unwrapping persists the clean ``{key: "train"|"test"}`` map required by
    ``harness_release_locks`` and ``ready_splits``.
    """
    from simulate.models.harness_versioning import TaskSplit

    splits_path = suite_dir / "splits.json"
    if not splits_path.is_file():
        return None
    doc = _read_object(suite_dir, "splits.json")
    raw_splits = doc.get("splits") if "splits" in doc else doc
    if not isinstance(raw_splits, Mapping) or not raw_splits:
        raise _error(
            "release_invalid",
            "materialized suite splits.json must be a non-empty mapping of scenario keys to train or test",
        )
    valid_splits = (TaskSplit.TRAIN, TaskSplit.TEST)
    normalized: dict[str, str] = {}
    for key, val in raw_splits.items():
        if not isinstance(key, str) or not key.strip() or val not in valid_splits:
            raise _error(
                "release_invalid",
                "materialized suite splits.json must map non-empty scenario keys to train or test",
            )
        normalized[key] = str(val)
    return normalized


def _require_materialized_proof(
    suite_dir: Path,
    suite: Mapping[str, Any],
    proofs_doc: Mapping[str, Any],
) -> dict[str, Any]:
    """Fail-closed proof check for sealed materialized synthetic-modality suites.

    Mirrors ALK ``fi.alk.harness.releases._require_materialized_proof``:
    1. ``materialization_config.json`` is a valid JSON object naming a supported
       synthetic modality in ``SYNTHETIC_MODALITIES``.
    2. ``suite["scenarios"]`` is a non-empty list of scenario entry dicts.
    3. ``proofs.json`` has ``runtime`` either omitted/null or an object with
       ``runtime.engine in {"materialization", "materialized"}``.
    4. ``proofs.json["scenarios"]`` is an object where every scenario has
       ``holds is True`` and all five fail-closed gates strictly ``True``.
    5. INV-2 filesystem check: ``private/ground_truth/<key>.json`` exists as a
       regular non-symlink file and no stray ``ground_truth.json`` sits under
       the scenario folder.
    """
    suite_name = str(suite.get("name") or "suite")
    config_path = suite_dir / _MATERIALIZED_CONFIG
    if config_path.is_symlink() or not config_path.is_file():
        raise _error(
            "release_invalid",
            f"{suite_name} is missing {_MATERIALIZED_CONFIG}",
        )
    config = _read_object(suite_dir, _MATERIALIZED_CONFIG)
    modality = str(config.get("modality") or "").strip().lower()
    if modality not in SYNTHETIC_MODALITIES:
        raise _error(
            "release_invalid",
            f"{suite_name}: unsupported materialization modality {modality!r}",
        )
    scenarios = suite.get("scenarios")
    if (
        not isinstance(scenarios, list)
        or not scenarios
        or not all(
            isinstance(entry, Mapping)
            and isinstance(entry.get("key"), str)
            and bool(entry["key"].strip())
            for entry in scenarios
        )
    ):
        raise _error(
            "release_invalid",
            f"{suite_name}: materialized suite must declare a non-empty list of scenario objects",
        )

    runtime = proofs_doc.get("runtime")
    if runtime is not None:
        if not isinstance(runtime, Mapping):
            raise _error(
                "release_invalid",
                f"{suite_name}: proofs.json runtime must be an object or null",
            )
        engine = str(runtime.get("engine") or "").strip().lower()
        if engine not in _MATERIALIZED_RUNTIME_ENGINES:
            raise _error(
                "suite_runtime_unproved",
                f"{suite_name}: materialized suite has unexpected runtime proof engine "
                f"{runtime.get('engine')!r}",
            )

    scenarios_proof = proofs_doc.get("scenarios")
    if not isinstance(scenarios_proof, Mapping):
        raise _error(
            "release_invalid",
            f"{suite_name}: proofs.json scenarios must be an object",
        )

    for entry in scenarios:
        key = str(entry["key"])
        rec = scenarios_proof.get(key)
        if not isinstance(rec, Mapping) or rec.get("holds") is not True:
            raise _error(
                "suite_runtime_unproved",
                f"{suite_name}: materialized scenario {key!r} proof does not hold",
            )
        gates = rec.get("gates")
        if not isinstance(gates, Mapping):
            raise _error(
                "suite_runtime_unproved",
                f"{suite_name}: materialized scenario {key!r} is missing proof gates",
            )
        missing_gates = [
            gate for gate in _MATERIALIZED_PROOF_GATES if gates.get(gate) is not True
        ]
        if missing_gates:
            raise _error(
                "suite_runtime_unproved",
                f"{suite_name}: materialized scenario {key!r} failed proof gates: "
                + ", ".join(missing_gates),
            )
        private_gt = suite_dir / _MATERIALIZED_PRIVATE_GT_DIR / f"{key}.json"
        if private_gt.is_symlink() or not private_gt.is_file():
            raise _error(
                "suite_runtime_unproved",
                f"{suite_name}: private sealed ground truth missing for {key!r}",
            )
        folder = scenario_folder(entry)
        stray_gt = (
            suite_dir / folder / "ground_truth.json"
            if folder
            else suite_dir / "ground_truth.json"
        )
        if stray_gt.exists() or stray_gt.is_symlink():
            raise _error(
                "suite_runtime_unproved",
                f"{suite_name}: INV-2 violation: unisolated ground_truth.json in {folder or '.'}",
            )
    return config


def _checked_suite(
    suite_dir: Path,
    environment_digest: str,
    *,
    environment_manifest: Mapping[str, Any] | None = None,
    organization: Any = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """A suite's manifest and personas after the §7.2 checks against its environment."""
    from simulate.services import rl_corpora

    suite = _verified(suite_dir, "suite.json")
    if suite.get("schema_version") != SUITE_RELEASE_SCHEMA:
        raise _error("release_invalid", "suite.json is not a suite release")
    if _digest_of(suite.get("environment")) != environment_digest:
        raise _error(
            "release_invalid", "the suite was proved against another environment"
        )

    if rl_corpora.is_corpus_manifest(suite):
        corpus_doc = _read_object(suite_dir, "corpus.json")
        blind_raw = _read(suite_dir, "blind.json")
        proofs_doc = _read_object(suite_dir, "proofs.json")
        rl_corpora.validate_corpus_documents(
            suite_manifest=suite,
            corpus_doc=corpus_doc,
            blind_raw=blind_raw,
            proofs_doc=proofs_doc,
            environment_digest=environment_digest,
            is_system_release=(organization is None),
        )
        provision_path = suite_dir / "provision.json"
        if provision_path.is_file():
            personas = _read_object(suite_dir, "provision.json").get("personas") or []
            if personas:
                raise _error(
                    "release_invalid",
                    "corpus provision.json must declare an empty personas list",
                )
        return suite, []

    _check_entries(suite)
    proofs_doc = _read_object(suite_dir, "proofs.json")
    is_bench = _has_bench_world_runtime(suite, environment_manifest)
    is_public_benchmark = suite.get("source") == "public_benchmark"
    if is_bench or is_public_benchmark:
        parity_proof = proofs_doc.get("parity_proof") or {}
        engine = parity_proof.get("engine")
        fixture_digest = str(parity_proof.get("fixture_digest") or "")
        allowed_engines = (
            BENCHMARK_PROOF_ENGINES if is_bench else frozenset({"benchmark_grader"})
        )
        digest_ok = (
            bool(_DIGEST.fullmatch(fixture_digest))
            if (fixture_digest or is_public_benchmark)
            else True
        )
        if not (
            engine in allowed_engines
            and parity_proof.get("parity_matched") is True
            and parity_proof.get("known_failure_matched") is True
            and digest_ok
        ):
            raise _error(
                "suite_runtime_unproved",
                f"{suite['name']} has no passing benchmark grader parity proof",
            )
    else:
        is_materialized = (suite_dir / _MATERIALIZED_CONFIG).is_file()
        if is_materialized:
            _require_materialized_proof(suite_dir, suite, proofs_doc)
            _extract_materialized_splits(suite_dir)
        else:
            runtime = proofs_doc.get("runtime")
            if not isinstance(runtime, Mapping):
                runtime = {}
            proved = runtime.get("scenarios")
            if not isinstance(proved, Mapping):
                proved = {}
            if runtime.get("engine") != RUNTIME_ENGINE or not all(
                isinstance(proved.get(entry["key"]), Mapping)
                and proved[entry["key"]].get("holds")
                for entry in suite["scenarios"]
            ):
                raise _error(
                    "suite_runtime_unproved", f"{suite['name']} has no PostgreSQL proof"
                )
    if is_bench:
        _extract_bench_splits(suite_dir, suite)
    provision_path = suite_dir / "provision.json"
    if is_bench and not suite["scenarios"] and not provision_path.is_file():
        return suite, []
    personas = _read_object(suite_dir, "provision.json").get("personas") or []
    if not isinstance(personas, list) or not all(
        isinstance(persona, Mapping) for persona in personas
    ):
        raise _error(
            "release_invalid", "provision.json personas must be a list of objects"
        )
    if [persona.get("scenario_key") for persona in personas] != [
        entry["key"] for entry in suite["scenarios"]
    ]:
        raise _error(
            "release_invalid", "provision.json does not match the suite's scenarios"
        )
    return suite, personas


def _store_suite(
    organization,
    suite_dir: Path,
    suite: dict[str, Any],
    personas: list[dict[str, Any]],
    environment: HarnessEnvironmentRelease,
    workspace=None,
) -> HarnessSuiteRelease:
    """Insert the suite row unless it exists; the caller holds `owned_by_organization(organization)`."""
    from simulate.services import rl_corpora

    existing = HarnessSuiteRelease.no_workspace_objects.filter(
        organization=organization, digest=suite["digest"]
    ).first()
    if existing is not None:
        return _shared_with(existing, workspace)
    parent = None
    if suite.get("parent"):
        parent = _visible(HarnessSuiteRelease, organization, suite["parent"]["digest"])
        if parent is None:
            raise _error("release_parent_missing", "register the parent suite first")
    splits_payload: dict[str, Any] | None = None
    if rl_corpora.is_corpus_manifest(suite):
        blind_handles = rl_corpora.parse_blind_document(_read(suite_dir, "blind.json"))
        splits_payload = {"blind": blind_handles}
    elif _has_bench_world_runtime(suite, environment.manifest):
        splits_payload = _extract_bench_splits(suite_dir, suite)
    elif (suite_dir / _MATERIALIZED_CONFIG).is_file() and (
        suite_dir / "splits.json"
    ).is_file():
        splits_payload = _extract_materialized_splits(suite_dir)
    object_key = _key(organization, "suite", suite["digest"])
    _upload(object_key, _archive(suite_dir))
    return HarnessSuiteRelease.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        digest=suite["digest"],
        name=suite["name"],
        environment=environment,
        parent=parent,
        object_key=object_key,
        manifest=suite,
        personas=personas,
        splits=splits_payload,
    )


def member_bytes(source: tarfile.TarFile, member: tarfile.TarInfo) -> bytes:
    body = source.extractfile(member)
    if body is None:
        raise _error("release_invalid", f"{member.name} is not a regular file")
    return body.read()


def archive_files(archive: bytes) -> dict[str, bytes]:
    """Every regular file in a release archive, by its path in the release."""
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as source:
        return {
            member.name: member_bytes(source, member)
            for member in source.getmembers()
            if member.isfile()
        }


def scenario_documents(
    suite: dict[str, Any], read: Callable[[str], bytes]
) -> list[dict[str, Any]]:
    """A suite's scenarios as the scenario index reads them, in suite order; `read` returns a
    file of the suite by its path in the release."""
    return [
        {
            **json.loads(read(scenario_document_path(entry))),
            "scenario_key": entry["key"],
            "folder": scenario_folder(entry),
        }
        for entry in suite["scenarios"]
    ]


def _checked_environment(environment_dir: Path) -> dict[str, Any]:
    release = _verified(environment_dir, "release.json")
    if release.get("schema_version") != ENVIRONMENT_RELEASE_SCHEMA:
        raise _error("release_invalid", "release.json is not an environment release")
    return release


def _store_environment(
    organization,
    environment_dir: Path,
    release: dict[str, Any],
    workspace=None,
) -> HarnessEnvironmentRelease:
    """Insert the environment row unless it exists; the caller holds `owned_by_organization(organization)`."""
    parent = None
    if release.get("extends"):
        parent = _visible(
            HarnessEnvironmentRelease, organization, release["extends"]["digest"]
        )
        if parent is None:
            raise _error("release_parent_missing", "register the parent release first")
    existing = HarnessEnvironmentRelease.no_workspace_objects.filter(
        organization=organization, digest=release["digest"]
    ).first()
    if existing is not None:
        return _shared_with(existing, workspace)
    object_key = _key(organization, "environment", release["digest"])
    _upload(object_key, _archive(environment_dir))
    return HarnessEnvironmentRelease.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        digest=release["digest"],
        name=release["name"],
        parent=parent,
        object_key=object_key,
        manifest=release,
        tools=_read(environment_dir, "tools.json"),
        policy=_read(environment_dir, "policy.json"),
    )


_Release = TypeVar("_Release", HarnessEnvironmentRelease, HarnessSuiteRelease)


def _shared_with(existing: _Release, workspace) -> _Release:
    """An identical release sealed again: still the one row. Sealed again outside the
    workspace that holds it, it becomes organization-wide, so both callers can use it."""
    if existing.workspace_id is not None and existing.workspace_id != getattr(
        workspace, "id", None
    ):
        existing.workspace = None
        existing.save(update_fields=["workspace", "updated_at"])
    return existing


def register_environment_release(
    environment_dir: Path, *, organization=None
) -> HarnessEnvironmentRelease:
    """Store one sealed environment release without a suite.

    Recomputes the release digest, verifies every file against `release.json`, resolves an
    extension's parent, uploads its archive, and creates or reuses the
    `HarnessEnvironmentRelease` row scoped to `organization` (`None` for a system release).
    """
    environment_dir = Path(environment_dir)
    release = _checked_environment(environment_dir)
    with owned_by_organization(organization), transaction.atomic():
        return _store_environment(organization, environment_dir, release)


def register_release(
    environment_dir: Path,
    suite_dir: Path,
    *,
    organization=None,
    workspace=None,
    expected_design=None,
) -> tuple[HarnessEnvironmentRelease, HarnessSuiteRelease]:
    """Store one sealed environment release and a suite proved against it.

    Both digests are recomputed and every file is checked against its manifest. The suite must
    carry a passing PostgreSQL proof, because hosted runs refuse one without it. An extension's
    parent must already be registered. Re-registering identical releases returns the existing
    rows. `workspace` keeps the releases in the workspace that built them; `None` makes them
    organization-wide.
    """
    environment_dir, suite_dir = Path(environment_dir), Path(suite_dir)
    release = _checked_environment(environment_dir)
    import inspect

    checked_suite_params = inspect.signature(_checked_suite).parameters
    if "environment_manifest" in checked_suite_params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in checked_suite_params.values()
    ):
        suite, personas = _checked_suite(
            suite_dir,
            release["digest"],
            environment_manifest=release,
            organization=organization,
        )
    else:
        suite, personas = _checked_suite(suite_dir, release["digest"])
    if expected_design is not None:
        if (release["digest"], suite["digest"]) != expected_design["digests"]:
            raise _error(
                "design_result_invalid",
                "The result identifies different sealed releases.",
            )
        if any(
            (item.get("metadata") or {}).get("reviewed_source")
            != expected_design["source"]
            for item in (release, suite)
        ):
            raise _error(
                "source_snapshot_changed",
                "The sealed releases do not match the approved source review.",
                409,
            )
        if (expected_ci := expected_design.get("container_image")) is not None:
            from simulate.services.harness_image_worlds import CHECK_NAMES

            meta = release.get("metadata") or {}
            proof_checks = (meta.get("proof") or {}).get("checks") or []
            check_by_name = {
                str(c.get("name") or ""): bool(c.get("passed"))
                for c in proof_checks
                if isinstance(c, dict)
            }
            required_checks = set(CHECK_NAMES)
            if (
                meta.get("source_kind") != "container_image"
                or meta.get("image_ref") != expected_ci.get("image_ref")
                or meta.get("resolved_image_digest")
                != expected_ci.get("resolved_image_digest")
                or meta.get("source_model_fingerprint")
                != expected_ci.get("source_model_fingerprint")
                or not required_checks.issubset(check_by_name)
                or not all(check_by_name.values())
            ):
                raise _error(
                    "container_image_changed",
                    "The sealed release does not match the inspected container image or failed container checks.",
                    409,
                )

    with owned_by_organization(organization), transaction.atomic():
        environment = _store_environment(
            organization, environment_dir, release, workspace
        )
        return environment, _store_suite(
            organization, suite_dir, suite, personas, environment, workspace
        )


# --- bindings and compositions -------------------------------------------------------------------


def _with_digest(document: dict[str, Any]) -> dict[str, Any]:
    return {**document, "digest": canonical_digest(document)}


def agent_reference(
    agent_version: AgentVersion, connector: str, config: dict[str, Any]
) -> dict[str, Any]:
    """The platform's half of a binding's agent identity (contract §2.4); adaptation adds the
    provider agent it inspected. `config` is the connection's non-secret config: the provider
    target and its dynamic variables, so another target is another identity."""
    return {
        "agent_definition_id": str(agent_version.agent_definition_id),
        "agent_version_id": str(agent_version.id),
        "configuration_digest": canonical_digest(
            agent_version.configuration_snapshot or {}
        ),
        "connector": connector,
        "agent_config_digest": canonical_digest(config or {}),
    }


def _checked_binding(
    document: Any,
    *,
    agent: dict[str, Any],
    target_id: str,
    environment_digest: str,
    suite_digest: str,
    proof: Any,
    scenario_keys: set[str],
) -> dict[str, Any]:
    """A given binding the composition may use: normalized, sealed over exactly its content,
    adapted for this agent version, connection and provider target, targeting this environment,
    and proved against this suite when routed: a passing proof that names this binding, suite
    and environment and gives every scenario of the suite, and no other, a verdict.
    """
    if (
        not isinstance(document, dict)
        or set(document) != BINDING_FIELDS
        or document.get("schema_version") != AGENT_BINDING_SCHEMA
    ):
        raise _error("binding_invalid", "the binding is not a normalized agent binding")
    if canonical_digest(
        {key: value for key, value in document.items() if key != "digest"}
    ) != document.get("digest"):
        raise _error(
            "binding_invalid", "the binding's digest does not match its content"
        )
    bound = document["agent"] if isinstance(document["agent"], dict) else {}
    if {key: bound.get(key) for key in agent} != agent:
        raise _error(
            "binding_invalid",
            "the binding was adapted for another agent version or connection config",
        )
    if bound.get("provider_target_id") != target_id or not bound.get("provider_digest"):
        raise _error(
            "binding_invalid", "the binding was adapted for another provider agent"
        )
    if document["environment"] != {"digest": environment_digest}:
        raise _error("binding_invalid", "the binding targets another environment")
    if document["prompt_changes"]:
        raise _error("binding_invalid", "prompt_changes must be empty")
    mode = document["mode"]
    if (
        mode == "conversation_only"
        and agent.get("connector") not in HTTP_CHAT_CONNECTORS
    ):
        raise _error(
            "compose_unsupported",
            "a conversation_only binding reaches no environment tool and is not composed",
        )
    if mode == "tool_routed":
        verdicts = proof.get("scenarios") if isinstance(proof, dict) else None
        statuses = (
            {
                key: entry.get("status") if isinstance(entry, dict) else None
                for key, entry in verdicts.items()
            }
            if isinstance(verdicts, dict)
            else {}
        )
        if not (
            isinstance(proof, dict)
            and proof.get("schema_version") == BINDING_PROOF_SCHEMA
            and proof.get("passed") is True
            and _digest_of(proof.get("binding")) == document["digest"]
            and _digest_of(proof.get("suite")) == suite_digest
            and _digest_of(proof.get("environment")) == environment_digest
            # Exactly the suite: a case the proof leaves out, or one the suite does not have,
            # is a proof of something else.
            and set(statuses) == scenario_keys
            and all(status in ("proved", "unscorable") for status in statuses.values())
            # A binding with nothing to run must not become a composition.
            and "proved" in statuses.values()
        ):
            raise _error(
                "binding_unproved",
                "a tool_routed binding needs a passing proof against this suite",
            )
    elif mode not in ("canonical", "conversation_only"):
        raise _error("binding_invalid", f"unknown binding mode {mode!r}")
    elif any(
        document[field] for field in ("agent_tools", "tools", "fixtures", "aliases")
    ):
        raise _error("binding_invalid", f"a {mode} binding maps no agent tools")
    return document


def _check_modality(agent_version: AgentVersion, connector: str) -> None:
    """Validate agent definition modality against the selected connector."""
    if connector == MCP_CLIENT:
        return
    if agent_version.agent_definition.agent_type != MODALITY[connector]:
        raise _error(
            "agent_modality_mismatch",
            f"a {connector} agent needs a {MODALITY[connector]} agent version",
        )


def _chain(suite: HarnessSuiteRelease) -> list[HarnessEnvironmentRelease]:
    return _environment_chain(suite.environment)


def _environment_chain(
    environment: HarnessEnvironmentRelease,
) -> list[HarnessEnvironmentRelease]:
    parent = environment.parent if environment.parent_id else None
    return [parent, environment] if parent is not None else [environment]


def _composition_width(payload: dict[str, Any]) -> tuple[int, WidthLimit | None]:
    """The most worlds this deployment admits for a composition's runs: the parallelism flag,
    certified templates and the sandbox's resources, as admission would clamp a request for 8. A
    release world is a fresh database clone with no fixed ports, so its scenarios can always run
    side by side; voice runs also stay within the sandbox's CPU units. Returns the width and,
    when a suite of several scenarios is held to one world, the reason. Runs copy this width
    and ask for no more, so this is the only place such a hold can be reported."""
    from simulate.services.harness_capacity import configured_capacity
    from simulate.services.hosted_harness import guard_admission
    from simulate.services.hosted_sandbox import sandbox_runtime_policy

    runtime = payload["runtime"]
    # Not bounded by today's suite size: an edit may add scenarios, and each run's launch is
    # bounded by its own scenario count.
    widest = {**payload, "scenario_count": 8, "runtime": {**runtime, "parallelism": 8}}
    try:
        capacity = configured_capacity(widest)
    except ValueError as exc:
        raise _error("composition_invalid", str(exc)) from exc
    admitted, reason = guard_admission(
        8, capacity.snapshot_digest or sandbox_runtime_policy().digest
    )
    if capacity.parallelism < admitted:
        admitted, reason = capacity.parallelism, capacity.limited_by
    held = (
        reason
        if admitted == 1 and int(payload.get("scenario_count") or 1) > 1
        else None
    )
    if MODALITY.get(payload["agent"]["connector"]) == "voice":
        admitted = min(admitted, capacity.cpu_units)
    return max(1, admitted), held


def _refuse_corpus_composition(suite: HarnessSuiteRelease) -> None:
    from simulate.services.rl_corpora import is_corpus_suite

    if is_corpus_suite(suite):
        raise _error(
            "corpus_not_composable",
            "Corpus releases cannot be composed or customized; train or evaluate directly via the RL front door.",
            422,
        )


# One transaction: a retried call must never find the idempotent job without its scenarios.
@transaction.atomic
def create_composition(
    organization,
    workspace,
    *,
    suite: HarnessSuiteRelease,
    agent: dict[str, Any],
    agent_version: AgentVersion,
    name: str,
    idempotency_key: str,
    binding: dict[str, Any],
    alignment: dict[str, Any] | None = None,
    binding_proof: dict[str, Any] | None = None,
    trajectories: dict[str, Any] | None = None,
    parallelism: int | None = None,
    request_digest: str | None = None,
    onto: str | None = None,
    source: dict[str, Any] | None = None,
    code_agent: dict[str, Any] | None = None,
    extra_metadata: Mapping[str, Any] | None = None,
) -> HostedHarnessJob:
    """A completed environment that runs `agent` against `suite` and its environment. With
    `onto`, that environment's id, the agent is composed onto it in place of a new one: a
    Build from scratch environment keeps its row and runs, and a later agent replaces this one.
    `idempotency_key` and `request_digest` don't apply then: the adaptation that connects it is
    settled once, under its own lock (`complete_adaptation`).

    `agent` is the same connection a hosted job carries (connector, mode, config, secret refs).
    `agent_version` is the platform identity results are attributed to. `binding` is the sealed
    document adaptation produced, the only way an agent is admitted (§7.5), with its `alignment`
    and, when tool-routed, `binding_proof` and the agent's proved `trajectories`, which a suite
    edit re-proves the binding with (§7.8). Every run copies the composition's `parallelism`;
    unset, it is as many worlds as this deployment admits (§7.3).
    """
    from simulate.serializers.harness_job import HarnessJobCreateSerializer
    from simulate.services.alk_simulate_ingestion import (
        ALKSimulateIngestionError,
        provision_alk_sim_run_test,
    )
    from simulate.services.harness_versioning.release_versions import (
        land_release_pair,
    )

    if suite.organization_id not in (None, organization.id):
        raise _error("release_not_found", "suite release not found", 404)
    _refuse_corpus_composition(suite)
    if (
        agent_version.organization_id != organization.id
        or agent_version.agent_definition.deleted
    ):
        raise _error("agent_version_not_found", "agent version not found", 404)
    personas = list(suite.personas)
    serializer = HarnessJobCreateSerializer(
        data={
            "agent": agent,
            "artifacts": {"level": "full"},
            "scenario_count": len(personas),
            "metadata": {"name": name},
            **({"runtime": {"parallelism": parallelism}} if parallelism else {}),
            # A code agent's runs start its own code.
            **({"source": source} if source else {}),
        },
        # Our hosted agent runs only on an environment it is composed with.
        context={"composition": True},
    )
    if not serializer.is_valid():
        raise _error("composition_invalid", json.dumps(serializer.errors, default=str))
    payload = serializer.validated_data
    held_by = None
    if not parallelism:
        payload["runtime"]["parallelism"], held_by = _composition_width(payload)
    connector = payload["agent"]["connector"]
    if (connector, payload["agent"].get("mode")) not in COMPOSABLE:
        raise _error(
            "compose_unsupported",
            f"{connector} agents are not composed; retell_chat, retell and vapi agents "
            "in provider_import mode, code agents and our hosted agent are",
        )
    _check_modality(agent_version, connector)
    if connector == MCP_CLIENT:
        if not code_agent or not source:
            raise _error(
                "compose_unsupported",
                "a code agent is composed with its source and how its code starts",
            )
        payload["metadata"][CODE_AGENT] = code_agent
    chain = _chain(suite)
    config = payload["agent"].get("config") or {}
    target_key = "assistant_id" if connector == "vapi" else "agent_id"
    if connector == HOSTED_AGENT:
        # Our hosted agent is its own target: the agent version that holds its spec.
        target_id = str(agent_version.id)
    elif connector == MCP_CLIENT:
        target_id = str(config.get("agent_id") or "") or _declared_slug(
            str(config.get("name") or "")
        )
    elif connector in HTTP_CHAT_CONNECTORS:
        target_id = str(http_chat_profile(config)["url"])
    else:
        target_id = str(config.get(target_key) or "")
    binding = _checked_binding(
        binding,
        agent=agent_reference(agent_version, connector, config),
        target_id=target_id,
        environment_digest=chain[-1].digest,
        suite_digest=suite.digest,
        proof=binding_proof,
        scenario_keys={
            str(entry["key"]) for entry in suite.manifest.get("scenarios") or []
        },
    )
    binding_row, created = HarnessAgentBinding._base_manager.get_or_create(
        organization=organization,
        digest=binding["digest"],
        defaults={
            "agent_version": agent_version,
            "environment": chain[-1],
            "mode": binding["mode"],
            "document": binding,
        },
    )
    if not created and binding_row.deleted:
        binding_row.deleted = False
        binding_row.deleted_at = None
        binding_row.save(update_fields=["deleted", "deleted_at", "updated_at"])
    payload["metadata"]["release_composition"] = {
        "environment": [
            {
                "digest": release.digest,
                "name": release.name,
                "object_key": release.object_key,
            }
            for release in chain
        ],
        "suite": {
            "digest": suite.digest,
            "name": suite.name,
            "object_key": suite.object_key,
        },
        "binding": binding,
        "alignment": alignment,
        "binding_proof": binding_proof,
        "trajectories": trajectories or {},
    }
    if extra_metadata:
        for key, value in extra_metadata.items():
            payload["metadata"][key] = value
    document = json.loads(json.dumps(payload, default=str))
    if onto:
        job = _compose_onto(onto, suite, document)
    else:
        job, created = create_hosted_job(
            organization,
            document,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            workspace=workspace,
        )
        if not created:
            return job
    try:
        run_test, scenarios, _definition = provision_alk_sim_run_test(
            organization,
            workspace=workspace,
            name=name,
            personas=[
                {key: value for key, value in persona.items() if key != "scenario_key"}
                for persona in personas
            ],
            # Found by `organization_agent_version`, whose rule also covers the organization's
            # agents that name no workspace.
            agent_definition=agent_version.agent_definition,
            modality=MODALITY[connector],
        )
    except ALKSimulateIngestionError as exc:
        raise _error("composition_invalid", str(exc)) from exc
    dataset = scenarios[0].dataset if len(scenarios) == 1 else None
    rows = (
        list(dataset.row_set.filter(deleted=False).order_by("order", "id"))
        if dataset is not None
        else []
    )
    if dataset is None or len(rows) != len(personas):
        raise _error(
            "scenario_provision_count_mismatch", "scenario rows were not created", 500
        )
    run_test.agent_version = agent_version
    run_test.save(update_fields=["agent_version", "updated_at"])
    with transaction.atomic():
        # A reconnected environment keeps its scenario rows, which past runs point at, and
        # moves them to the new agent's run test.
        # A soft-deleted row still holds its key; `index_scenarios` restores it.
        kept = {
            row.scenario_key: row
            for row in HostedHarnessScenario._base_manager.filter(job=job)
        }
        for persona, row in zip(personas, rows, strict=True):
            if scenario_row := kept.get(persona["scenario_key"]):
                scenario_row.scenario = scenarios[0]
                scenario_row.dataset_row = row
                scenario_row.save(update_fields=["scenario", "dataset_row"])
        HostedHarnessScenario.no_workspace_objects.bulk_create(
            [
                HostedHarnessScenario(
                    job=job,
                    scenario_key=persona["scenario_key"],
                    scenario=scenarios[0],
                    dataset_row=row,
                )
                for persona, row in zip(personas, rows, strict=True)
                if persona["scenario_key"] not in kept
            ]
        )
        # The scenarios the chat and the Scenarios tab address by number (contract §7.8).
        sealed = release_scenario_documents(suite)
        index_suite_release_scenarios(job, suite, prune=bool(onto), documents=sealed)
        # Its releases as versions, so it can be locked; never its default pointers.
        land_release_pair(job, documents=sealed)
        now = timezone.now()
        job.run_test = run_test
        job.state = HostedHarnessJob.State.COMPLETED
        job.current_stage = "completed"
        job.terminal_at = job.terminal_at or now
        job.content_updated_at = now
        job.save(
            update_fields=[
                "run_test",
                "state",
                "current_stage",
                "terminal_at",
                "content_updated_at",
                "updated_at",
            ]
        )
        from simulate.services.harness_release_locks import inherit_release_lock

        inherit_release_lock(job)
    if held_by:
        # Its runs inherit this width, so a composition held to one world is where the team
        # is told; logged only once it is committed, never for a refused or replayed request.
        transaction.on_commit(
            partial(
                logger.error,
                "harness_parallelism_clamped",
                composition_id=str(job.id),
                requested=min(8, len(personas)),
                admitted=1,
                reason=held_by,
            )
        )
    return job


# What a composition writes onto the environment it is connected to, at the top of its payload
# and in its metadata; an earlier agent's is replaced, never kept.
_COMPOSED_FIELDS = ("agent", "source", "runtime", "artifacts", "scenario_count")
_COMPOSED_METADATA = ("release_composition", CODE_AGENT, "hosted_agent_idempotency")


def _compose_onto(
    target_id: str, suite: HarnessSuiteRelease, composed: dict[str, Any]
) -> HostedHarnessJob:
    """Write a composition's agent and releases onto the environment it was connected to,
    inside `create_composition`'s transaction. The environment keeps its name and design; its
    runs copy the agent from here."""
    job = (
        HostedHarnessJob._base_manager.select_for_update()
        .filter(id=target_id, deleted=False)
        .first()
    )
    if job is None:
        raise _error("environment_not_found", "environment not found", 404)
    if connect_target(job).digest != suite.digest:
        raise _error(
            "environment_suite_mismatch",
            "the environment's suite changed while the agent was connected",
            409,
        )
    payload = dict(job.payload)
    for field in _COMPOSED_FIELDS:
        payload[field] = composed[field]
    metadata = {
        key: value
        for key, value in (payload.get("metadata") or {}).items()
        if key not in _COMPOSED_METADATA
    }
    payload["metadata"] = {
        **metadata,
        **{
            key: composed["metadata"][key]
            for key in _COMPOSED_METADATA
            if key in composed["metadata"]
        },
    }
    job.payload = payload
    job.scenario_count = composed["scenario_count"]
    # An earlier agent's pin would outrank the version this one's binding was sealed for.
    job.agent_version = None
    job.save(update_fields=["payload", "scenario_count", "agent_version", "updated_at"])
    return job


_DECLARED_DERIVED = ("provider", "source_target_id", "modality")
_EMPTY_TOOL_PARAMETERS: dict[str, Any] = {"type": "object", "properties": {}}


_MANIFEST_RELEASE_SLUG = re.compile(r"^[a-z][a-z0-9_]*$")


def _manifest_release_name(name: Any) -> str:
    """Normalize an environment release name to ALK `RunManifestV1`'s `^[a-z][a-z0-9_]*$` slug."""
    raw = str(name or "").strip()
    if _MANIFEST_RELEASE_SLUG.fullmatch(raw):
        return raw
    slug = re.sub(r"[^a-z0-9_]+", "_", raw.lower()).strip("_")
    if not slug or not slug[0].isalpha():
        slug = f"env_{slug}" if slug else "env"
    return slug


def _declared_slug(text: str) -> str:
    """Slug helper matching ALK `fi.alk.harness.adaptation.declared._slug`."""
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "agent"


def _tool_parameters(tool: Mapping[str, Any]) -> dict[str, Any]:
    params = tool.get("parameters")
    return dict(params) if isinstance(params, Mapping) else dict(_EMPTY_TOOL_PARAMETERS)


def declared_agent_profile(config: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize a declared (`mcp_client`) agent config identically to ALK
    `fi.alk.harness.adaptation.declared.declared_profile`."""
    body = dict(config or {})
    if body.get("provider") == "declared":
        body = {k: v for k, v in body.items() if k not in _DECLARED_DERIVED}
    name = str(body.get("name") or "")
    instructions = str(body.get("instructions") or "")
    agent_id = str(body.get("agent_id") or "")
    tools = [
        {
            "name": str(tool["name"]),
            "description": str(tool.get("description") or ""),
            "parameters": _tool_parameters(tool),
        }
        for tool in (body.get("tools") or [])
        if isinstance(tool, Mapping) and tool.get("name")
    ]
    profile: dict[str, Any] = {
        "provider": "declared",
        "source_target_id": agent_id or _declared_slug(name),
        "name": name,
        "modality": "chat",
        "instructions": instructions,
        "tools": tools,
    }
    if agent_id:
        profile["agent_id"] = agent_id
    return profile


def declared_agent_digest(config: Mapping[str, Any]) -> str:
    """Compute the exact `provider_digest` ALK `declared_digest` verifies in `releases compose`."""
    encoded = json.dumps(
        declared_agent_profile(config),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def http_chat_profile(config: Mapping[str, Any]) -> dict[str, Any]:
    """Normalized sanitized profile matching ALK `fi.alk.harness.adaptation.profile.http_chat_profile`."""
    url = str(config.get("url") or config.get("source_target_id") or "").strip()
    if not url.startswith(("http://", "https://")):
        raise _error(
            "adaptation_profile_invalid",
            "http chat agent requires an http:// or https:// url",
        )
    profile: dict[str, Any] = {
        "provider": "http",
        "source_target_id": url,
        "url": url,
        "tools": [],
    }
    model = str(config.get("model") or "").strip()
    if model:
        profile["model"] = model
    instructions = str(
        config.get("target_system_prompt") or config.get("instructions") or ""
    ).strip()
    if instructions:
        profile["instructions"] = instructions
    return profile


def http_chat_digest(config: Mapping[str, Any]) -> str:
    """Compute the exact `provider_digest` ALK `provider_profile_digest(http_chat_profile(...))` verifies."""
    encoded = json.dumps(
        http_chat_profile(config),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def canonical_agent_binding(
    agent_version: AgentVersion,
    connector: str,
    config: dict[str, Any],
    environment_digest: str,
    *,
    provider_digest: str | None = None,
) -> dict[str, Any]:
    """A canonical binding for `agent_version` against `environment_digest` (no tool
    translation). `provider_target_id` and `provider_digest` match the connector's
    identity rules expected by `_checked_binding` and ALK `releases compose`."""
    normalized_config = config or {}
    if connector == HOSTED_AGENT:
        target_id = str(agent_version.id)
        resolved_provider_digest = str(
            provider_digest or ""
        ).strip() or canonical_digest(normalized_config)
    elif connector == MCP_CLIENT:
        profile = declared_agent_profile(normalized_config)
        target_id = str(profile["source_target_id"])
        # ALK `_compose_benchmark_bundle` checks `declared_digest(job.agent.config) == binding.agent.provider_digest`.
        resolved_provider_digest = declared_agent_digest(normalized_config)
    elif connector in HTTP_CHAT_CONNECTORS:
        chat_profile = http_chat_profile(normalized_config)
        target_id = str(chat_profile["url"])
        resolved_provider_digest = str(
            provider_digest or ""
        ).strip() or http_chat_digest(normalized_config)
    else:
        target_key = "assistant_id" if connector == "vapi" else "agent_id"
        target_id = str(normalized_config.get(target_key) or "")
        resolved_provider_digest = str(
            provider_digest or ""
        ).strip() or canonical_digest(normalized_config)
    return _with_digest(
        {
            "schema_version": AGENT_BINDING_SCHEMA,
            "agent": {
                **agent_reference(agent_version, connector, normalized_config),
                "provider_target_id": target_id,
                "provider_digest": resolved_provider_digest,
            },
            "environment": {"digest": environment_digest},
            "mode": "canonical",
            "agent_tools": [],
            "tools": [],
            "fixtures": {},
            "aliases": {},
            "rendering": {},
            "prompt_changes": [],
        }
    )


def hosted_agent_binding(
    agent_version: AgentVersion, config: dict[str, Any], environment_digest: str
) -> dict[str, Any]:
    """The canonical binding the platform builds for our own agent (contract §6.4): no
    adaptation, because no model is needed to bind an agent to the tools it was written for. Its
    target is the agent version and its provider digest the spec's, exactly as ALK computes it."""
    return canonical_agent_binding(
        agent_version,
        HOSTED_AGENT,
        config,
        environment_digest,
        provider_digest=canonical_digest(config),
    )


@transaction.atomic
def create_hosted_agent_composition(
    organization,
    workspace,
    *,
    suite: HarnessSuiteRelease,
    name: str,
    instructions: str,
    model: str,
    idempotency_key: str,
    parallelism: int | None = None,
    onto: uuid.UUID | str | None = None,
) -> HostedHarnessJob:
    """Our own agent (a new text agent definition and version holding its spec) composed with
    `suite` through the binding the platform builds for it. When `onto` is supplied, attaches
    in place onto that finished Build from scratch environment instead of creating a new row."""
    config = {"name": name, "instructions": instructions, "model": model}
    # The expanded job payload holds generated IDs and can change after a suite edit.
    # Compare the submitted request instead, before creating an agent or version.
    from simulate.services.harness_agent_versions import advisory_xact_lock
    from simulate.services.hosted_harness import (
        find_replayed_job,
        idempotency_lock_name,
    )

    onto_id = str(onto) if onto is not None else None
    request = {
        "connector": HOSTED_AGENT,
        "suite_id": str(suite.id),
        "config": config,
        "parallelism": parallelism,
        **({"environment_id": onto_id} if onto_id is not None else {}),
    }
    request_digest = canonical_digest(request)
    advisory_xact_lock(idempotency_lock_name(organization, idempotency_key))
    existing = find_replayed_job(
        organization,
        request,
        idempotency_key=idempotency_key,
        workspace=workspace,
        lock=True,
        request_digest=request_digest,
    )
    if existing is not None:
        return existing
    if onto_id is not None:
        target_row = (
            HostedHarnessJob._base_manager.select_for_update()
            .filter(id=onto_id, organization=organization, deleted=False)
            .first()
        )
        if target_row is None:
            raise _error("environment_not_found", "environment not found", 404)
        recorded = ((target_row.payload or {}).get("metadata") or {}).get(
            "hosted_agent_idempotency"
        )
        if isinstance(recorded, Mapping) and recorded.get("key") == idempotency_key:
            if recorded.get("request_digest") != request_digest:
                raise _error(
                    "idempotency_conflict",
                    "the idempotency key was already used for a different request",
                    409,
                )
            return target_row
        _check_hosted_agent_target_type(target_row)
    if suite.organization_id not in (None, organization.id):
        raise _error("release_not_found", "suite release not found", 404)
    _refuse_corpus_composition(suite)
    definition = AgentDefinition.objects.create(
        agent_name=name,
        agent_type=MODALITY[HOSTED_AGENT],
        inbound=True,
        # The platform's home for an agent's instructions (eval mappings read `agent_prompt` here).
        description=instructions,
        model=model,
        organization=organization,
        workspace=workspace,
    )
    version = definition.create_version(
        description="Hosted agent spec",
        commit_message="Created to run on a prebuilt environment",
        status=AgentVersion.StatusChoices.ACTIVE,
    )
    HostedAgentSpec.objects.create(
        agent_version=version, digest=canonical_digest(config), document=config
    )
    chain = _chain(suite)
    job = create_composition(
        organization,
        workspace,
        suite=suite,
        agent={"connector": HOSTED_AGENT, "config": config},
        agent_version=version,
        name=name,
        idempotency_key=idempotency_key,
        parallelism=parallelism,
        request_digest=request_digest,
        onto=onto_id,
        binding=hosted_agent_binding(version, config, chain[-1].digest),
        # It calls the environment's tools by their own names (attached servers' tools too).
        alignment={
            "mode": "canonical",
            "admission": [],
            "mapped": [
                {"agent_tool": tool["name"], "steps": [tool["name"]]}
                for tool in chain[-1].tools
            ],
            "unsupported": [],
            "extension_candidates": [],
            "unscorable": [],
            "conflicts": [],
        },
    )
    if onto_id is not None:
        payload = dict(job.payload or {})
        metadata = dict(payload.get("metadata") or {})
        metadata["hosted_agent_idempotency"] = {
            "key": idempotency_key,
            "request_digest": request_digest,
        }
        payload["metadata"] = metadata
        job.payload = payload
        job.save(update_fields=["payload", "updated_at"])
    return job


# --- run manifests ---------------------------------------------------------------------------------


def composition_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    value = ((job.payload or {}).get("metadata") or {}).get("release_composition")
    return value if isinstance(value, dict) else None


def unscorable_scenarios(composition: dict[str, Any]) -> dict[str, str]:
    """The saved binding proof's exclusions, shared by preview and run admission."""
    return {
        one["scenario_key"]: one.get("reason") or "Cannot be scored with this agent"
        for one in (composition.get("alignment") or {}).get("unscorable") or []
    }


def held_composition(job: HostedHarnessJob) -> dict[str, Any]:
    """`composition_of` where the job has to be a composition."""
    composition = composition_of(job)
    if composition is None:
        raise _error(
            "composition_missing", "this environment is not a composition", 409
        )
    return composition


def _voice_choice(settings: dict[str, str], prefix: str) -> str | None:
    """`provider/model` of one simulator voice stage as the gateway passes it; either half may be
    empty, and None means ALK picks both."""
    provider = settings.get(f"{prefix}_PROVIDER", "")
    model = settings.get(f"{prefix}_MODEL", "")
    return f"{provider}/{model}" if provider or model else None


def _simulator(run_test, connector: str) -> dict[str, Any]:
    """What the gateway will give the simulator, from the gateway's own resolver at submission
    and then frozen; the gateway applies these values rather than re-reading them.
    """
    from simulate.services.hosted_harness_gateway import simulator_settings

    settings = simulator_settings()
    agent = getattr(run_test, "simulator_agent", None)
    prompt = str(getattr(agent, "prompt", "") or "")
    fallbacks = settings.get("SIMULATOR_LLM_FALLBACK_MODELS", "")
    return {
        "llm": {
            "provider": settings["SIMULATOR_LLM_PROVIDER"],
            "model": settings["SIMULATOR_LLM_MODEL"],
            # Every simulator model call goes through AgentCC, so no region is chosen here.
            "location": None,
            "thinking": settings.get("SIMULATOR_LLM_THINKING"),
            "fallback_models": fallbacks.split(",") if fallbacks else [],
        },
        "voice": (
            {
                "stt": _voice_choice(settings, "SIMULATOR_STT"),
                "tts": _voice_choice(settings, "SIMULATOR_TTS"),
                "voice": settings.get("SIMULATOR_TTS_VOICE"),
            }
            if MODALITY.get(connector) == "voice"
            else None
        ),
        "persona": {
            "prompt_digest": (
                "sha256:" + hashlib.sha256(prompt.encode()).hexdigest()
                if prompt
                else None
            ),
            "temperature": getattr(agent, "llm_temperature", None),
            "interrupt_sensitivity": getattr(agent, "interrupt_sensitivity", None),
            "conversation_speed": getattr(agent, "conversation_speed", None),
            "finished_speaking_sensitivity": getattr(
                agent, "finished_speaking_sensitivity", None
            ),
            "max_call_duration_in_minutes": getattr(
                agent, "max_call_duration_in_minutes", None
            ),
            "initial_message_delay": getattr(agent, "initial_message_delay", None),
        },
    }


def proof_digest(proof: dict[str, Any]) -> str:
    """A binding proof's content address, as agent-learning-kit computes it
    (`binding_proof.proof_digest`): every status, reason and reference in it."""
    return canonical_digest(proof)


def _frozen_proof(composition: dict[str, Any]) -> dict[str, Any]:
    """The manifest's `binding_proof`: the digest of the proof this platform holds for a
    tool-routed composition. Compose reads scenario statuses only from a proof with this digest,
    so the proof a run is given cannot differ from the one accepted with the composition."""
    proof = composition.get("binding_proof")
    if composition["binding"].get("mode") != "tool_routed" or not isinstance(
        proof, dict
    ):
        return {}
    return {"binding_proof": {"digest": proof_digest(proof)}}


def freeze_run_manifest(
    environment: HostedHarnessJob,
    child: HostedHarnessJob,
    *,
    scenario_keys: list[str],
    trials: int,
) -> dict[str, Any]:
    """The run's manifest (contract §2.5), stored against the run job and returned for dispatch."""
    from simulate.models import SimulateEvalConfig
    from simulate.services.hosted_sandbox.factory import (
        sandbox_provider_name,
        sandbox_runtime_reference,
    )

    composition = held_composition(environment)
    binding = composition["binding"]
    # A tool-routed binding is scored only on the scenarios its proof proved; compose refuses the
    # rest (`scenario_unscorable`), so the run is refused here, before a sandbox starts.
    unscorable = unscorable_scenarios(composition)
    if refused := [key for key in scenario_keys if key in unscorable]:
        raise _error(
            "scenario_unscorable",
            "not scored with this agent: "
            + "; ".join(f"{key} ({unscorable[key]})" for key in refused),
            409,
        )
    from simulate.services.harness_capacity import configured_capacity

    # The same selection the gateway makes at launch: a resource profile may pin its own image.
    image_name, image_digest = sandbox_runtime_reference()
    try:
        capacity = configured_capacity(child.payload)
    except ValueError as exc:
        raise _error("sandbox_capacity_unavailable", str(exc), 503) from exc
    image_name = capacity.snapshot_name or image_name
    image_digest = capacity.snapshot_digest or image_digest
    evals = sorted(
        (
            {
                "name": str(config.name or config.eval_template_id),
                "version": str(config.updated_at.isoformat()),
            }
            for config in SimulateEvalConfig.no_workspace_objects.filter(
                run_test=environment.run_test, deleted=False
            )
        ),
        key=lambda item: item["name"],
    )
    document = _with_digest(
        {
            "schema_version": RUN_MANIFEST_SCHEMA,
            "environment": [
                {
                    "digest": entry["digest"],
                    "name": _manifest_release_name(entry["name"]),
                }
                for entry in composition["environment"]
            ],
            "suite": {"digest": composition["suite"]["digest"]},
            "binding": {"digest": binding["digest"]},
            **_frozen_proof(composition),
            "agent": binding["agent"],
            "selection": {"scenario_keys": list(scenario_keys), "trials": trials},
            "simulator": _simulator(
                environment.run_test, binding["agent"]["connector"]
            ),
            "scorer": {"alk_version": image_name, "evals": evals},
            "runtime": {
                "provider": sandbox_provider_name(),
                "image_name": image_name,
                "image_digest": image_digest,
            },
        }
    )
    HarnessRunManifest.no_workspace_objects.create(
        organization=environment.organization,
        digest=document["digest"],
        document=document,
        job=child,
    )
    return document


# --- delivery ----------------------------------------------------------------------------------------


def _release_archives(
    organization, environment: list[dict[str, Any]], suite: dict[str, Any]
) -> tuple[list[tuple[str, bytes]], str]:
    """The release archives for the §6 layout under /work/releases, and the command that
    extracts them. Archives land directly in /work, which exists; the command creates the tree.

    Job metadata only names digests: the archives come from release records `organization`
    may use, and the environment chain must be the suite's own.
    """
    record = _visible(HarnessSuiteRelease, organization, str(suite.get("digest") or ""))
    if record is None:
        raise _error("release_not_found", "suite release not found", 404)
    chain = _chain(record)
    if [str(entry.get("digest") or "") for entry in environment] != [
        release.digest for release in chain
    ]:
        raise _error(
            "release_invalid", "the environment chain is not the suite's own", 422
        )
    archives = [
        (
            f"/work/release-{_hex(release.digest)}.tar.gz",
            f"{RELEASES_ROOT}/environment/{_hex(release.digest)}",
            release.object_key,
        )
        for release in chain
    ] + [("/work/release-suite.tar.gz", f"{RELEASES_ROOT}/suite", record.object_key)]
    uploads: list[tuple[str, bytes]] = []
    extract: list[str] = []
    for archive, target, object_key in archives:
        uploads.append((archive, _download(object_key)))
        archive, target = shlex.quote(archive), shlex.quote(target)
        extract.append(
            f"mkdir -p {target} && tar -xzf {archive} -C {target} && rm {archive}"
        )
    return uploads, " && ".join(extract)


@dataclass(frozen=True)
class ReleaseLaunch:
    """What the gateway puts in a release-based run's sandbox, and how it builds the bundle."""

    uploads: tuple[tuple[str, bytes], ...]
    prepare_command: str
    bundle_command: str
    simulator: dict[str, Any]
    runtime: dict[str, Any]


def release_launch_for(job: HostedHarnessJob) -> ReleaseLaunch | None:
    metadata = (job.payload or {}).get("metadata") or {}
    composition = metadata.get("release_composition")
    manifest = metadata.get("run_manifest")
    if not isinstance(composition, dict):
        return None
    if not isinstance(manifest, dict):
        raise _error(
            "run_manifest_missing",
            "a release run must be submitted from a composition",
            409,
        )
    uploads, prepare_command = _release_archives(
        job.organization, composition["environment"], composition["suite"]
    )
    uploads.append((BINDING_PATH, json.dumps(composition["binding"]).encode()))
    uploads.append((RUN_MANIFEST_PATH, json.dumps(manifest).encode()))
    # A code agent starts from its own code, which the run unpacks as any source run does.
    runs_code = isinstance(metadata.get(CODE_AGENT), dict)
    # Compose runs a tool-routed binding only on the subset its proof proved, and needs the proof.
    proof = composition.get("binding_proof")
    if proof:
        uploads.append((BINDING_PROOF_PATH, json.dumps(proof).encode()))
    return ReleaseLaunch(
        uploads=tuple(uploads),
        prepare_command=prepare_command,
        bundle_command=(
            "rm -rf /work/bundle && python -m fi.alk.harness.releases compose "
            f"--releases {RELEASES_ROOT} --binding {BINDING_PATH} "
            f"--manifest {RUN_MANIFEST_PATH} --job /work/job.json --output /work/bundle"
            + (f" --binding-proof {BINDING_PROOF_PATH}" if proof else "")
            + (f" --source {CODE_SOURCE_PATH}" if runs_code else "")
        ),
        simulator=manifest["simulator"],
        runtime=manifest["runtime"],
    )


def apply_frozen_simulator(values: dict[str, str], simulator: dict[str, Any]) -> None:
    """Replace the gateway's simulator env with what a release run's manifest froze. A setting
    frozen as unset is removed, so a later deployment value cannot leak into the run."""
    llm = simulator["llm"]
    voice = simulator.get("voice") or {}
    frozen: dict[str, str | None] = {
        "SIMULATOR_LLM_PROVIDER": llm["provider"],
        "SIMULATOR_LLM_MODEL": llm["model"],
        "SIMULATOR_LLM_THINKING": llm.get("thinking"),
        "SIMULATOR_LLM_FALLBACK_MODELS": ",".join(llm.get("fallback_models") or [])
        or None,
        "SIMULATOR_TTS_VOICE": voice.get("voice"),
    }
    if llm.get("location"):
        frozen["GOOGLE_CLOUD_LOCATION"] = llm["location"]
        frozen["ALK_VERTEX_LOCATION"] = llm["location"]
    for stage in ("stt", "tts"):
        provider, _, model = (voice.get(stage) or "/").partition("/")
        frozen[f"SIMULATOR_{stage.upper()}_PROVIDER"] = provider or None
        frozen[f"SIMULATOR_{stage.upper()}_MODEL"] = model or None
    for name, value in frozen.items():
        if value:
            values[name] = value
        else:
            values.pop(name, None)


# --- adaptation (contract §7.5) -------------------------------------------------------------------

ADAPTATION_OUTPUT = "/work/authoring/adaptation"
# What the adaptation's control process verified (agent-learning-kit `hosted.record_verified`):
# written beside the workspace, in the folder the builder session's tools refuse, and read from
# there on its own, never from the output directory the session can write.
ADAPTATION_VERIFIED = "/work/.authoring-credentials/adaptation-verified.json"
ADAPTATION_VERIFIED_SCHEMA = "futureagi.adaptation-verified.v1"


def adaptation_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    value = ((job.payload or {}).get("metadata") or {}).get("adaptation")
    return value if isinstance(value, dict) else None


def chat_endpoint_config(agent_version: AgentVersion) -> dict[str, Any] | None:
    """The config a run reaches a version's HTTP chat endpoint with: the URL and model its
    runtime pins, each falling back to the agent's, and the agent's prompt. A version that
    pins an HTTP chat connector is a chat endpoint whatever its agent now says; one that
    pins none is when its agent is an "others" text agent. None for any other version. The
    URL is returned as found, unchecked."""
    definition = agent_version.agent_definition
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=agent_version.id
        )
        .only("agent_payload")
        .first()
    )
    payload = (runtime.agent_payload or {}) if runtime is not None else {}
    if payload.get("connector") in HTTP_CHAT_CONNECTORS:
        pinned = payload.get("config") or {}
    elif (
        str(definition.provider or "").strip().lower() == "others"
        and str(definition.agent_type or "").strip().lower() == "text"
    ):
        pinned = {}
    else:
        return None
    config: dict[str, Any] = {
        "url": str(pinned.get("url") or definition.websocket_url or "").strip()
    }
    model_name = str(pinned.get("model") or definition.model or "").strip()
    if model_name:
        config["model"] = model_name
    prompt_text = str(definition.description or "").strip()
    if prompt_text:
        config["target_system_prompt"] = prompt_text
    return config


def connected_agent_connection(
    organization, agent_version: AgentVersion
) -> tuple[dict[str, Any], dict[str, str]]:
    """How a run reaches the hosted agent of a version connected on the Agents page: an
    adaptation's `agent`, and the key from the version's stored credentials, stored as a
    secret only once a job is made. A chat endpoint is reached with `chat_endpoint_config`;
    Retell and Vapi agents by the definition's provider agent id (contract §7.5)."""
    from simulate.services.harness_agent_versions import (
        _own_provider_row,
        _row_values,
        _version_values,
    )

    definition = agent_version.agent_definition
    provider = str(definition.provider or "").strip().lower()
    agent_type = str(definition.agent_type or "").strip().lower()
    config = chat_endpoint_config(agent_version)
    if config is not None:
        if not is_http_url(config["url"]):
            raise _error(
                "adaptation_agent_unsupported",
                "the chat endpoint agent needs an http:// or https:// endpoint URL; reconnect it on the Agents page",
                409,
            )
        secret_values: dict[str, str] = {}
        stored = _version_values(organization.id, agent_version.id) or {}
        api_key = str(
            stored.get(TARGET_API_KEY_ENV)
            or stored.get("API_KEY")
            or stored.get("api_key")
            or ""
        ).strip()
        if not api_key:
            from simulate.services.voice_binding import MARKER

            row = _own_provider_row(agent_version.id)
            snapshot = getattr(agent_version, "configuration_snapshot", None) or {}
            if (
                row is not None
                and not snapshot.get(MARKER)
                and str(getattr(row, "provider_type", "") or "").lower()
                in ("", "others", "vapi")
                and not str(getattr(row, "assistant_id", "") or "").strip()
                and not str(getattr(row, "agent_name", "") or "").strip()
                and not str(getattr(row, "server_url", "") or "").strip()
            ):
                row_values = _row_values(row)
                api_key = str(
                    row_values.get(TARGET_API_KEY_ENV)
                    or row_values.get("API_KEY")
                    or row_values.get("api_key")
                    or row_values.get("VAPI_API_KEY")
                    or ""
                ).strip()
        if not api_key:
            api_key = str(getattr(definition, "api_key", "") or "").strip()
        if api_key:
            secret_values[ADAPTATION_TARGET_KEY_ENV] = api_key
        return (
            {"connector": "http", "mode": "connect_only", "config": config},
            secret_values,
        )
    if provider not in ("retell", "vapi"):
        raise _error(
            "adaptation_agent_unsupported",
            "only Retell, Vapi, and HTTP chat endpoint agents can be adapted to a ready environment yet",
            409,
        )
    target = str(definition.assistant_id or "").strip()
    if not target:
        raise _error(
            "adaptation_agent_unsupported",
            "the agent has no provider agent id; reconnect it on the Agents page",
            409,
        )
    key_name = "VAPI_API_KEY" if provider == "vapi" else "RETELL_API_KEY"
    secret_values = _version_values(organization.id, agent_version.id) or {}
    if not secret_values.get(key_name):
        secret_values = _row_values(_own_provider_row(agent_version.id))
    if not secret_values.get(key_name):
        raise _error(
            "provider_credentials_missing",
            f"the agent's version holds no {key_name}; add it on the Agents page",
            409,
        )
    if provider == "vapi":
        connector, config = "vapi", {"assistant_id": target}
    else:
        chat = agent_type == "text"
        connector, config = ("retell_chat" if chat else "retell"), {"agent_id": target}
    return (
        {"connector": connector, "mode": "provider_import", "config": config},
        {key_name: secret_values[key_name]},
    )


_PROVIDER_CONNECTORS = {
    "vapi": {"vapi"},
    "retell": {"retell", "retell_chat"},
    "others": {"http", "chat_endpoint"},
}


def check_agent_connection(agent_version: AgentVersion, agent: Any) -> None:
    """Refuse a connection given with an adaptation request that reaches another provider agent
    than the selected version's own. The adaptation inspects and binds the agent the connection
    reaches, while the composition and its results are recorded under the version."""
    definition = agent_version.agent_definition
    provider = str(definition.provider or "").strip().lower()
    agent = agent if isinstance(agent, dict) else {}
    connector = str(agent.get("connector") or "").strip().lower()
    config = agent.get("config") if isinstance(agent.get("config"), dict) else {}
    if (
        provider == "others"
        and str(definition.agent_type or "").strip().lower() == "text"
    ):
        expected_url = str(getattr(definition, "websocket_url", "") or "").strip()
        given_url = str(config.get("url") or "").strip()
        if (
            connector not in _PROVIDER_CONNECTORS["others"]
            or not expected_url
            or given_url != expected_url
        ):
            raise _error(
                "agent_connection_mismatch",
                "the connection given does not reach the selected agent version's own chat "
                "endpoint; leave it out to use the version's connection",
                409,
            )
        return
    target = str(definition.assistant_id or "").strip()
    given = str(
        config.get("assistant_id" if connector == "vapi" else "agent_id") or ""
    ).strip()
    if (
        connector not in _PROVIDER_CONNECTORS.get(provider, set())
        or not target
        or given != target
    ):
        raise _error(
            "agent_connection_mismatch",
            "the connection given does not reach the selected agent version's own provider "
            "agent; leave it out to use the version's connection",
            409,
        )


@dataclass(frozen=True)
class ResolvedAdaptationAgent:
    """Validated agent connection, credentials, optional code source/metadata, and tool reading."""

    agent: dict[str, Any]
    secret_values: dict[str, str]
    source: dict[str, Any] | None
    code_agent: dict[str, Any] | None
    read: dict[str, Any]


def resolve_adaptation_agent(
    organization,
    agent_version: AgentVersion,
    *,
    agent: dict[str, Any] | None = None,
    credential_values: Mapping[str, str] | None = None,
    allow_empty_tools: bool = False,
) -> ResolvedAdaptationAgent:
    """Resolve and validate the agent connection, secrets, and tool reading for adaptation.

    Never merges caller-supplied `credential_values` on top of stored code-agent or
    connected-provider secrets, and always strips `RUN_OWNED_SETTINGS` (e.g. `PORT`).
    """
    from simulate.services.harness_code_agents import (
        RUN_OWNED_SETTINGS,
        code_agent_connection,
        is_code_agent,
    )
    from simulate.services.harness_fit import agent_of

    source: dict[str, Any] | None = None
    code_agent: dict[str, Any] | None = None
    if is_code_agent(agent_version):
        # A code agent is reached through its own code, never a given connection.
        if agent:
            raise _error(
                "agent_connection_mismatch",
                "a code agent runs from its own code; leave the connection out",
                409,
            )
        resolved_agent, raw_secrets, source, code_agent = code_agent_connection(
            organization, agent_version, allow_empty_tools=allow_empty_tools
        )
    elif agent:
        # A given connection must reach the selected version's own provider agent:
        # the adaptation inspects what it reaches, and results are the version's.
        check_agent_connection(agent_version, agent)
        resolved_agent = dict(agent)
        raw_secrets = dict(credential_values or {})
    else:
        # Without one, the connected agent's own connection is used.
        resolved_agent, raw_secrets = connected_agent_connection(
            organization, agent_version
        )
    secret_values = {
        str(k): str(v)
        for k, v in raw_secrets.items()
        if v and str(k) not in RUN_OWNED_SETTINGS
    }
    read = agent_of(agent_version, allow_empty_tools=allow_empty_tools)
    if (
        not read["tools"]
        and not allow_empty_tools
        and resolved_agent.get("connector") not in HTTP_CHAT_CONNECTORS
    ):
        # Nothing of the agent's can stand in for a world tool, so a binding would be empty.
        raise _error(
            "agent_has_no_tools",
            "this agent has no tools of its own to pair with the world's",
            409,
        )
    return ResolvedAdaptationAgent(
        agent=resolved_agent,
        secret_values=secret_values,
        source=source,
        code_agent=code_agent,
        read=read,
    )


def connect_target(
    job: HostedHarnessJob | None, suite_id: uuid.UUID | str | None = None
) -> HarnessSuiteRelease:
    """The suite an agent connected onto `job` is adapted to: the one it runs now. Only a
    finished Build from scratch environment takes an agent in place, again once one is
    connected; a copy is made of the rest."""
    if job is None or job.environment_id is not None:
        raise _error("environment_not_found", "environment not found", 404)
    metadata = (job.payload or {}).get("metadata") or {}
    # Not `is_design`: a connected one is an environment now, and still built from scratch.
    built = isinstance(metadata.get("design"), dict) and not metadata.get(
        "customization"
    )
    if not built or job.state != HostedHarnessJob.State.COMPLETED:
        raise _error(
            "environment_not_connectable",
            "only a finished Build from scratch environment takes an agent in place",
            409,
        )
    # A run in flight reports against the scenarios it was given; connecting moves them.
    if (
        HostedHarnessJob.no_workspace_objects.filter(environment=job)
        .exclude(state__in=_TERMINAL_STATES)
        .exists()
    ):
        raise _error(
            "environment_run_in_progress",
            "wait for this environment's run to finish before connecting an agent",
            409,
        )
    # A connected one may have edited its suite since; the agent is adapted to what runs now.
    current = (metadata.get("release_composition") or {}).get("suite") or {}
    suite = (
        _visible(HarnessSuiteRelease, job.organization, current["digest"])
        if current.get("digest")
        else visible_suite(
            job.organization, metadata["design_result"]["suite"]["id"], ANY_WORKSPACE
        )
    )
    if suite is None or (suite_id and str(suite.id) != str(suite_id)):
        raise _error(
            "environment_suite_mismatch",
            "suite_id is not the suite this environment runs",
            409,
        )
    return suite


def _target_modality(target: HostedHarnessJob) -> str | None:
    """Return the decided modality for a Build-from-scratch target, including synthetic modalities."""
    from simulate.services.harness_environment import agent_type

    design = ((target.payload or {}).get("metadata") or {}).get("design")
    if isinstance(design, Mapping):
        raw = str(design.get("modality") or "").strip().lower()
        if raw in SYNTHETIC_MODALITIES:
            return raw
    return agent_type(target)


def _check_hosted_agent_target_type(target: HostedHarnessJob) -> None:
    """Enforce modality compatibility for attaching a text hosted agent onto a target environment."""
    from simulate.constants.harness_environment import AGENT_TYPE_CHAT

    decided = _target_modality(target)
    if not decided:
        raise _error(
            "agent_type_undecided",
            "this environment's agent type is not decided yet, so no agent can be connected",
            409,
        )
    if decided not in (AGENT_TYPE_CHAT, *SYNTHETIC_MODALITIES):
        raise _error(
            "agent_type_mismatch", f"this environment tests {decided} agents", 409
        )


def _check_target_type(target: HostedHarnessJob, agent_version: AgentVersion) -> None:
    """A Build from scratch environment takes agents of its type, and none until it is decided."""
    from simulate.constants.harness_environment import AGENT_TYPE_CHAT
    from simulate.models.agent_definition import AgentTypeChoices

    decided = _target_modality(target)
    if not decided:
        raise _error(
            "agent_type_undecided",
            "this environment's agent type is not decided yet, so no agent can be connected",
            409,
        )
    wanted = (
        AgentTypeChoices.TEXT
        if decided in (AGENT_TYPE_CHAT, *SYNTHETIC_MODALITIES)
        else decided
    )
    if agent_version.agent_definition.agent_type != wanted:
        raise _error(
            "agent_type_mismatch", f"this environment tests {decided} agents", 409
        )


def adaptation_payload(
    organization,
    *,
    suite: HarnessSuiteRelease,
    agent: dict[str, Any],
    agent_version: AgentVersion,
    name: str,
    parallelism: int | None = None,
    pairing: dict[str, str | None] | None = None,
    mode: str = "review",
    secret_values: dict[str, str] | None = None,
    target: HostedHarnessJob | None = None,
    source: dict[str, Any] | None = None,
    code_agent: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The validated hosted job payload of an adaptation of `agent` to `suite`. `parallelism` is
    the composition's, kept until adaptation completes (unset: what the deployment admits).
    `pairing` is the tool pairing the person reviewed. `mode` "review" waits for the person to
    approve the design; "run" drafts and checks the binding without a session and runs the
    measurable cases once it is sealed. `secret_values` are the agent's own keys, taken out of
    the payload before a job is made (`HostedHarnessProvider._submit`). A code agent
    (`harness_code_agents`) also carries its `source` and `code_agent`, which its composition
    keeps for its runs. With `target`, the agent is composed onto that environment instead of
    a new one (`connect_target`)."""
    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    if suite.organization_id not in (None, organization.id):
        raise _error("release_not_found", "suite release not found", 404)
    _refuse_corpus_composition(suite)
    if agent_version.organization_id != organization.id:
        raise _error("agent_version_not_found", "agent version not found", 404)
    if target is not None:
        _check_target_type(target, agent_version)
    serializer = HarnessJobCreateSerializer(
        data={
            "agent": agent,
            "artifacts": {"level": "full"},
            "scenario_count": len(suite.personas),
            "metadata": {"name": name},
            **({"credential_values": secret_values} if secret_values else {}),
            **({"source": source} if source else {}),
        },
        context={"adaptation": True},
    )
    if not serializer.is_valid():
        raise _error("adaptation_invalid", json.dumps(serializer.errors, default=str))
    payload = serializer.validated_data
    connector = payload["agent"]["connector"]
    if (connector, payload["agent"].get("mode")) not in COMPOSABLE:
        raise _error(
            "compose_unsupported",
            f"{connector} agents are not adapted; retell_chat, retell and vapi agents "
            "in provider_import mode and code agents are",
        )
    _check_modality(agent_version, connector)
    if connector == MCP_CLIENT:
        if not code_agent or not source:
            raise _error(
                "adaptation_invalid",
                "a code agent is adapted with its source and how its code starts",
            )
        payload["metadata"][CODE_AGENT] = code_agent
    payload["metadata"]["adaptation"] = {
        "environment": [
            {
                "digest": release.digest,
                "name": release.name,
                "object_key": release.object_key,
            }
            for release in _chain(suite)
        ],
        "suite": {
            "digest": suite.digest,
            "name": suite.name,
            "object_key": suite.object_key,
        },
        "agent_version_id": str(agent_version.id),
        "parallelism": parallelism,
        # The build re-stamps this reference after applying the connected version's final config.
        "agent": agent_reference(
            agent_version, connector, payload["agent"].get("config") or {}
        ),
        # The complete pairing (`harness_fit.resolved_pairing`), every world tool in it.
        **({"pairing": pairing} if pairing else {}),
        "mode": mode,
        **({"target_id": str(target.id)} if target is not None else {}),
    }
    document: dict[str, Any] = json.loads(json.dumps(payload, default=str))
    return document


@dataclass(frozen=True)
class AdaptationLaunch:
    """What the gateway puts in an adaptation job's sandbox, and the process it runs there."""

    uploads: tuple[tuple[str, bytes], ...]
    prepare_command: str
    command: str


def adaptation_launch_for(job: HostedHarnessJob) -> AdaptationLaunch | None:
    adaptation = adaptation_of(job)
    if adaptation is None:
        return None
    uploads, prepare_command = _release_archives(
        job.organization, adaptation["environment"], adaptation["suite"]
    )
    return AdaptationLaunch(
        uploads=tuple(uploads),
        prepare_command=prepare_command,
        command=(
            "python -m fi.alk.harness.adaptation hosted --job /work/job.json "
            f"--releases {RELEASES_ROOT} --output {ADAPTATION_OUTPUT}"
            # Run mode drafts the binding in the control process; no builder session.
            + (" --auto" if adaptation.get("mode") == "run" else "")
        ),
    )


# What a hosted job never leaves; an adaptation in one is settled.
_TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)


def connects(environment: HostedHarnessJob):
    """The adaptations that connect an agent onto `environment`, ended or not."""
    return HostedHarnessJob._base_manager.filter(
        organization_id=environment.organization_id,
        environment__isnull=True,
        created_at__gte=environment.created_at,
        deleted=False,
        payload__metadata__adaptation__target_id=str(environment.id),
    )


def refuse_pending_connect(environment: HostedHarnessJob) -> None:
    """Refuse a second agent while another is still being connected onto `environment`.

    shortcut: checked, not locked, so two requests at the same instant can both pass; the
    one that lands last replaces the other (`_compose_onto` locks the row). Lock the
    environment around the check and the create if that ever matters."""
    if connects(environment).exclude(state__in=_TERMINAL_STATES).exists():
        raise _error(
            "environment_connect_in_progress",
            "another agent is being connected to this environment; finish or cancel it first",
            409,
        )


def adaptation_settled(job: HostedHarnessJob) -> bool:
    """An adaptation whose outcome is recorded: how its sandbox ends no longer changes it."""
    return adaptation_of(job) is not None and job.state in _TERMINAL_STATES


def _adaptation_failure(code: str, message: str) -> dict[str, Any]:
    return {
        "domain": "environment",
        "stage": "adapting",
        "code": code,
        "message": message[:1000],
    }


def _output(directory: Path, name: str) -> dict[str, Any]:
    """A document the adaptation left in its output, which its builder's session can write:
    anything but an object the platform can store is refused."""
    try:
        document = _read(directory, name)
        validate_jsonb_strings(document, field=name)
    except (HostedHarnessError, RecursionError) as exc:
        raise _error(
            "adaptation_result_invalid", f"{name} cannot be read: {exc}"
        ) from exc
    if not isinstance(document, dict):
        raise _error("adaptation_result_invalid", f"{name} is not an object")
    return document


def _object(document: dict[str, Any], field: str, name: str) -> dict[str, Any]:
    value = document.get(field) or {}
    if not isinstance(value, dict):
        raise _error("adaptation_result_invalid", f"{field} in {name} is not an object")
    return value


def _check_unscorable(entries: Any) -> None:
    if not isinstance(entries, list) or not all(
        isinstance(one, dict) and isinstance(one.get("scenario_key"), str)
        for one in entries
    ):
        raise _error(
            "adaptation_result_invalid",
            "alignment.unscorable in result.json is not a list of scenarios",
        )


def _verified_digests(verified: Any) -> tuple[str | None, str | None, str | None]:
    """(binding digest, binding mode, proof digest) the control process recorded, or Nones when
    it recorded nothing this platform reads."""
    if (
        not isinstance(verified, dict)
        or verified.get("schema_version") != ADAPTATION_VERIFIED_SCHEMA
    ):
        return None, None, None
    binding = verified.get("binding")
    proof = verified.get("binding_proof")
    return (
        binding.get("digest") if isinstance(binding, dict) else None,
        binding.get("mode") if isinstance(binding, dict) else None,
        proof.get("digest") if isinstance(proof, dict) else None,
    )


def unscorable_in(proof: dict[str, Any]) -> list[dict[str, str]]:
    """The scenarios a binding proof leaves unscored, as a composition's alignment lists them."""
    return [
        {"scenario_key": key, "reason": entry.get("reason") or ""}
        for key, entry in sorted((proof.get("scenarios") or {}).items())
        if entry.get("status") == "unscorable"
    ]


def _adapt(
    job: HostedHarnessJob, output: Path, verified: Any = None
) -> tuple[dict[str, Any], dict | None]:
    """Register what a completed adaptation produced; returns (adaptation_result, failure).
    `verified` is the control process's own record of what it sealed (`ADAPTATION_VERIFIED`),
    read apart from `output`: the binding and the proof in `output` are taken only when they
    are the ones it names."""
    result = _output(output, "result.json")
    if result.get("schema_version") != ADAPTATION_RESULT_SCHEMA:
        raise _error(
            "adaptation_result_invalid", "result.json is not an adaptation result"
        )
    if result.get("status") == "failed":
        failure = _object(result, "failure", "result.json")
        return {}, _adaptation_failure(
            str(failure.get("code") or "adaptation_failed"),
            str(failure.get("message") or "the adaptation failed"),
        )
    if result.get("status") != "completed":
        raise _error("adaptation_result_invalid", "result.json has no final status")
    adaptation = adaptation_of(job)
    if adaptation is None:
        raise _error(
            "adaptation_inputs_missing", "this environment is not an adaptation", 409
        )
    organization = job.organization
    base = _visible(HarnessSuiteRelease, organization, adaptation["suite"]["digest"])
    agent_version = AgentVersion.no_workspace_objects.filter(
        id=adaptation["agent_version_id"], organization=organization, deleted=False
    ).first()
    if base is None or agent_version is None or _discarded_agent_version(agent_version):
        raise _error(
            "adaptation_inputs_missing",
            "the base suite or agent version of this adaptation no longer exists",
        )
    # Adaptation never changes the suite (§7.5): the composition runs the base suite as sealed.
    suite = base
    reported = _object(result, "suite", "result.json")
    if reported.get("derived") or reported.get("digest") != suite.digest:
        raise _error(
            "adaptation_result_invalid",
            "result.json names another suite than the one adapted to",
        )
    binding = _output(output, "binding.json")
    mode = binding.get("mode")
    adaptation_result = {
        "composition_id": None,
        "suite_digest": suite.digest,
        "binding_digest": binding.get("digest"),
        "mode": mode,
    }
    if (
        mode == "conversation_only"
        and job.payload["agent"].get("connector") not in HTTP_CHAT_CONNECTORS
    ):
        # Recorded, not composed: no world-state claim can be made for such an agent.
        adaptation_result["compose"] = {
            "code": "compose_unsupported",
            "message": "the agent reaches no environment tool",
        }
        return adaptation_result, None
    if adaptation.get("mode") == "review" and (
        not adaptation.get("approved_at") or open_approval(job) is not None
    ):
        raise _error(
            "adaptation_not_approved",
            "the binding was sealed without the person's approval",
        )
    # The control process proves the sealed binding itself and records both digests outside the
    # workspace. result.json and binding-proof.json come from a directory the builder session
    # can write, so agreeing with each other proves nothing: the binding, its mode and the
    # proof are held to the record.
    verified_binding, verified_mode, verified_proof = _verified_digests(verified)
    if not verified_binding or (mode == "tool_routed" and not verified_proof):
        raise _error(
            "binding_unproved",
            "the adaptation's control process recorded no verified proof",
        )
    if binding.get("digest") != verified_binding or mode != verified_mode:
        raise _error(
            "binding_unproved",
            "binding.json is not the binding the control process verified",
        )
    alignment = _object(result, "alignment", "result.json") or None
    if alignment is not None:
        _check_unscorable(alignment.get("unscorable") or [])
    # A missing proof is refused by the composition as binding_unproved.
    binding_proof = (
        _output(output, "binding-proof.json")
        if mode == "tool_routed" and (output / "binding-proof.json").is_file()
        else None
    )
    if mode == "tool_routed":
        if binding_proof is None or proof_digest(binding_proof) != verified_proof:
            raise _error(
                "binding_unproved",
                "binding-proof.json is not the proof the control process verified",
            )
        # What cannot be scored is what the verified proof says, not what result.json does.
        alignment = {**(alignment or {}), "unscorable": unscorable_in(binding_proof)}
    composition = create_composition(
        organization,
        job.workspace,
        suite=suite,
        agent=job.payload["agent"],
        agent_version=agent_version,
        name=str((job.payload.get("metadata") or {}).get("name") or suite.name),
        idempotency_key=f"adaptation:{job.id}",
        onto=adaptation.get("target_id"),
        parallelism=adaptation.get("parallelism"),
        source=job.payload.get("source")
        if job.payload["agent"].get("connector") == MCP_CLIENT
        else None,
        code_agent=(job.payload.get("metadata") or {}).get(CODE_AGENT),
        binding=binding,
        alignment=alignment,
        binding_proof=binding_proof,
        trajectories=(
            _output(output, "trajectories.json")
            if mode == "tool_routed" and (output / "trajectories.json").is_file()
            else None
        ),
    )
    adaptation_result["composition_id"] = str(composition.id)
    return adaptation_result, None


def complete_adaptation(
    job: HostedHarnessJob, output: Path | None, verified: Any = None
) -> HostedHarnessJob:
    """Finish an adaptation job from its `/work/authoring/adaptation` output (contract §7.5).

    `output` is None when the process left no readable output. `verified` is the control
    process's record of what it sealed, read from `ADAPTATION_VERIFIED`. A completed result
    registers the binding and the composition on the base suite and records
    `metadata.adaptation_result`; anything the platform refuses, or a failed result, fails the
    job with the reason. One that was canceled or deleted composes nothing, and one already
    settled keeps its outcome: only the run it still owes is started.
    """
    with transaction.atomic():
        locked = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if not adaptation_settled(locked):
            _settle_adaptation(locked, output, verified)
    result = (locked.payload.get("metadata") or {}).get("adaptation_result") or {}
    if (
        (adaptation_of(locked) or {}).get("mode") == "run"
        and locked.state == HostedHarnessJob.State.COMPLETED
        and not locked.deleted
        and result.get("composition_id")
        and not {"run", "run_failure"} & set(result)
    ):
        locked = _run_measurable(locked, result["composition_id"])
    return locked


def _settle_adaptation(
    job: HostedHarnessJob, output: Path | None, verified: Any
) -> None:
    """Record the outcome of an adaptation; the caller holds its row lock."""
    from simulate.models import HostedHarnessConversation

    adaptation_result: dict[str, Any] = {}
    failure: dict[str, Any] | None = None
    canceled = bool(job.cancel_requested_at or job.deleted)
    if not canceled:
        if output is None or not (Path(output) / "result.json").is_file():
            failure = _adaptation_failure(
                "adaptation_result_missing",
                "the adaptation process left no readable result.json",
            )
        else:
            try:
                adaptation_result, failure = _adapt(job, Path(output), verified)
            except HostedHarnessError as exc:
                failure = _adaptation_failure(exc.code, exc.message)
    now = timezone.now()
    payload = dict(job.payload)
    payload["metadata"] = {
        **(payload.get("metadata") or {}),
        "adaptation_result": adaptation_result or None,
    }
    job.payload = payload
    job.state = (
        HostedHarnessJob.State.CANCELED
        if canceled
        else HostedHarnessJob.State.FAILED
        if failure
        else HostedHarnessJob.State.COMPLETED
    )
    job.current_stage = job.state
    job.failure = failure
    job.terminal_at = now
    job.content_updated_at = now
    job.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "failure",
            "terminal_at",
            "content_updated_at",
            "updated_at",
        ]
    )
    from simulate.services.hosted_harness_key_retirement import (
        schedule_job_sandbox_key_retirement,
    )

    schedule_job_sandbox_key_retirement(job.id)
    # The builder has finished; nothing it asked is left to answer.
    HostedHarnessConversation.no_workspace_objects.filter(job=job).update(
        blocking_input=None, updated_at=now
    )


def is_approval(question: Any) -> bool:
    """Whether a conversation's open question is the adaptation's approval."""
    return isinstance(question, dict) and str(question.get("prompt") or "").startswith(
        ADAPTATION_APPROVAL_PREFIX
    )


def open_approval(job: HostedHarnessJob) -> dict[str, Any] | None:
    """The adaptation's approval question while it is open: asked and not answered. An open one
    is what "awaiting approval" means, whatever was approved before it was asked again."""
    from simulate.models import HostedHarnessConversation

    question = (
        HostedHarnessConversation.no_workspace_objects.filter(job=job)
        .values_list("blocking_input", flat=True)
        .first()
    )
    return question if is_approval(question) else None


def open_adaptation_recovery(job: HostedHarnessJob) -> dict[str, Any] | None:
    """A blocker is a request for a decision, never approval of an unproved binding."""
    from simulate.models import HostedHarnessConversation

    question = (
        HostedHarnessConversation.no_workspace_objects.filter(job=job)
        .values_list("blocking_input", flat=True)
        .first()
    )
    data = (question or {}).get("data")
    return (
        data
        if isinstance(data, dict) and data.get("kind") == "adaptation_recovery"
        else None
    )


def record_approval(job: HostedHarnessJob, question: Any, answer: str) -> None:
    """Keep on an adaptation how its approval `question` was answered, whether with Approve and
    build or typed in the chat: yes approves what was asked, any other answer approves nothing.
    The caller holds the job's row lock."""
    if not is_approval(question):
        return
    adaptation = job.payload["metadata"]["adaptation"]
    if answer.strip().lower() in ADAPTATION_APPROVALS:
        adaptation["approved_at"] = timezone.now().isoformat()
    else:
        adaptation.pop("approved_at", None)
    job.save(update_fields=["payload", "updated_at"])


def reset_approval(job: HostedHarnessJob) -> None:
    """A new attempt's builder checks the mapping and asks again: what an earlier one asked or
    was told approves nothing the new one seals. The caller holds the job's row lock and saves
    its payload."""
    from simulate.models import HostedHarnessConversation

    adaptation = adaptation_of(job)
    if adaptation is None:
        return
    adaptation.pop("approved_at", None)
    HostedHarnessConversation.no_workspace_objects.filter(
        job=job, blocking_input__prompt__startswith=ADAPTATION_APPROVAL_PREFIX
    ).update(blocking_input=None, updated_at=timezone.now())


def approve_adaptation(job: HostedHarnessJob) -> HostedHarnessJob:
    """Approve and build: answer the open approval question of an adaptation in review yes. It
    is open once the mapping has been checked on every case; until then there's nothing to
    approve."""
    from simulate.services.hosted_harness_conversation import enqueue_message

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if locked.cancel_requested_at or locked.state in _TERMINAL_STATES:
            raise _error(
                "conversation_closed",
                "This adaptation has finished; start a new one to change it.",
                409,
            )
        question = open_approval(locked)
        if question is None:
            raise _error(
                "adaptation_not_awaiting_approval",
                "the mapping is still being checked on every case; approve it once it has been",
                409,
            )
        # The answer and the approval are kept together (`record_approval`).
        enqueue_message(
            locked,
            content="yes",
            client_request_id=f"approve-{question['message_id']}",
            kind="user_response",
            reply_to=uuid.UUID(question["message_id"]),
        )
    return locked


# A world table shown on an environment's page: its first rows, enough to see what it holds.
_WORLD_SAMPLE_ROWS = 5
_WORLD_SAMPLE_MAX_BYTES = 1024 * 1024
_INTERNAL_TABLES = frozenset({POLICY_TABLE, "_alk_tool_trace", "clock"})


@contextmanager
def _world_names_readable() -> Iterator[None]:
    """Refuse, as an invalid release, a world file naming a table no SQL statement can
    carry (`world_sqlite.UnquotableNameError`); other SQLite errors pass through."""
    try:
        yield
    except UnquotableNameError as exc:
        raise _error(
            "release_invalid", "The world database names a table no query can read."
        ) from exc


def template_source_columns(
    release: HarnessEnvironmentRelease,
) -> dict[str, list[tuple[str, str, int]]]:
    """Read only column declarations from the SQLite file pinned by this registered release."""
    manifest = release.manifest
    if _release_digest(manifest) != release.digest:
        raise _error("release_invalid", "The template manifest changed.")
    name = f"{WORLD}/world.sqlite"
    record = next((f for f in manifest["files"] if f["path"] == name), None)
    if record is None:
        return {}
    from simulate.services.harness_versioning import archives

    body = archives.read_members(
        _download(release.object_key), {name}, max_size=record["size"]
    ).get(name)
    if (
        body is None
        or len(body) != record["size"]
        or hashlib.sha256(body).hexdigest() != record["sha256"]
    ):
        raise _error(
            "release_invalid",
            "The template database does not match its sealed release.",
        )
    with tempfile.NamedTemporaryFile(suffix=".sqlite") as file:
        file.write(body)
        file.flush()
        with _world_names_readable(), open_world(file.name) as connection:
            return {
                table: [
                    (name, column_type, int(bool(notnull or pk)))
                    for _, name, column_type, notnull, _, pk in table_columns(
                        connection, table
                    )
                ]
                for table in table_names(connection, virtual=False)
                if table not in _INTERNAL_TABLES
            }


class _WorldSampleTooLarge(HostedHarnessError):
    """The table preview exceeds the SQLite size limit."""


def _world_tables(world: bytes) -> list[dict[str, Any]]:
    with tempfile.NamedTemporaryFile(suffix=".sqlite") as file:
        file.write(world)
        file.flush()
        try:
            with _world_names_readable(), open_world(file.name) as connection:
                connection.setlimit(
                    sqlite3.SQLITE_LIMIT_LENGTH, _WORLD_SAMPLE_MAX_BYTES
                )
                tables = []
                for name in table_names(connection):
                    if name in _INTERNAL_TABLES:
                        continue
                    table = quoted(name)
                    cursor = connection.execute(
                        f"SELECT * FROM {table} LIMIT {_WORLD_SAMPLE_ROWS}"  # noqa: S608
                    )
                    types = {
                        row[1]: row[2] or "TEXT"
                        for row in table_columns(connection, name)
                    }
                    tables.append(
                        {
                            "name": name,
                            "columns": [column[0] for column in cursor.description],
                            "types": types,
                            "rows": connection.execute(
                                f"SELECT count(*) FROM {table}"  # noqa: S608
                            ).fetchone()[0],
                            "sample": [list(row) for row in cursor.fetchall()],
                        }
                    )
                return tables
        except sqlite3.DataError as exc:
            raise _WorldSampleTooLarge(
                "release_invalid",
                "The world sample exceeds the SQLite size limit.",
            ) from exc


def _world_outputs(
    chain: list[HarnessEnvironmentRelease],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """A released environment's world as stage outputs (its tables with row counts and first
    rows, and the workspace's `stores` view of them), and the tables themselves."""
    environment = chain[-1]
    rules = (environment.policy or {}).get("rules") or []
    world: dict[str, Any] = {}
    for release in reversed(chain):
        files = archive_files(_download(release.object_key))
        if f"{WORLD}/world.sqlite" in files:
            world = files
            break
    tables = _world_tables(world[f"{WORLD}/world.sqlite"]) if world else []
    counts = [{"name": table["name"], "rows": table["rows"]} for table in tables]
    return [
        {
            "id": "release-environment",
            "kind": "environment",
            "title": "Environment",
            "summary": environment.name,
            "data": {
                "kind": "world",
                "project": environment.name,
                "managed": True,
                "release": {"digest": environment.digest, "name": environment.name},
                "tables": tables,
                # The workspace's World section reads the seeded tables from here.
                "seed": {"tables": counts},
                "rules": [
                    {
                        "id": rule["id"],
                        "class": rule.get("class"),
                        "text": rule.get("text"),
                    }
                    for rule in rules
                ],
            },
        },
        {
            "id": "release-stores",
            "kind": "stores",
            "title": "Stores",
            "summary": environment.name,
            "data": [{"capability": "world", "engine": "postgres", "tables": counts}],
        },
    ], tables


def _contract_tools(environment: HarnessEnvironmentRelease) -> list[dict[str, str]]:
    """Extract `{name, description}` tool entries from a sealed environment release."""
    return [
        {
            "name": (
                tool.get("name")
                or (
                    tool.get("function", {}).get("name")
                    if isinstance(tool.get("function"), dict)
                    else ""
                )
                or ""
            ),
            "description": (
                tool.get("description")
                or (
                    tool.get("function", {}).get("description")
                    if isinstance(tool.get("function"), dict)
                    else ""
                )
                or ""
            ),
        }
        for tool in (environment.tools or [])
        if isinstance(tool, dict)
    ]


_ALLOWED_SCENARIO_MEDIA_MIMES: dict[str, tuple[str, str]] = {
    "image/png": ("image", ".png"),
    "image/jpeg": ("image", ".jpg"),
    "image/webp": ("image", ".webp"),
    "image/gif": ("image", ".gif"),
    "audio/wav": ("audio", ".wav"),
    "audio/x-wav": ("audio", ".wav"),
    "audio/mpeg": ("audio", ".mp3"),
    "audio/mp4": ("audio", ".m4a"),
    "audio/ogg": ("audio", ".ogg"),
    "audio/flac": ("audio", ".flac"),
    "audio/webm": ("audio", ".webm"),
}
_EXT_TO_SCENARIO_MEDIA_MIME: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".m4a": "audio/mp4",
    ".ogg": "audio/ogg",
    ".flac": "audio/flac",
    ".webm": "audio/webm",
}
_SCENARIO_MEDIA_ARTIFACT_ID_RE = re.compile(r"^sha256:([0-9a-f]{64})$", re.IGNORECASE)


def _normalize_archive_relative_path(raw_path: Any) -> str | None:
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.strip()
    if not cleaned or "\\" in cleaned or "\x00" in cleaned or cleaned.startswith("/"):
        return None
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned or cleaned.startswith("/"):
        return None
    posix = PurePosixPath(cleaned)
    if posix.is_absolute() or ".." in posix.parts:
        return None
    normalized = posix.as_posix()
    return normalized if normalized not in {"", "."} else None


def _normalize_scenario_key_segment(raw_key: Any) -> str | None:
    if not isinstance(raw_key, str):
        return None
    cleaned = raw_key.strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or cleaned in {".", ".."}
        or cleaned.lower() == "private"
    ):
        return None
    return cleaned


_MAX_SCENARIO_MEDIA_PAGES = 20
_SCENARIO_DOC_JSON_MAX_BYTES = 2 * 1024 * 1024
_ALLOWED_PAGE_MEDIA_MIMES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/webp"}
)
_ALLOWED_PAGE_MEDIA_EXTS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp"}
)
_ALLOWED_PDF_MEDIA_EXTS: frozenset[str] = frozenset({".pdf"})


def _doc_pdf_path(doc: Any) -> str | None:
    if not isinstance(doc, Mapping):
        return None
    raw = doc.get("pdf_path")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    meta = doc.get("metadata")
    if isinstance(meta, Mapping):
        meta_raw = meta.get("pdf_path")
        if isinstance(meta_raw, str) and meta_raw.strip():
            return meta_raw.strip()
    return None


def _doc_declared_pdf_sha256(doc: Mapping[str, Any]) -> tuple[str | None, bool]:
    """Return ``(expected_hex, was_declared)`` from ``pdf_artifact_id`` or ``metadata.pdf_sha256``."""
    raw_id = str(doc.get("pdf_artifact_id") or "").strip()
    if raw_id:
        match = _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(raw_id)
        return (match.group(1).lower() if match else None), True
    meta = doc.get("metadata")
    if isinstance(meta, Mapping):
        raw_sha = str(meta.get("pdf_sha256") or "").strip()
        if raw_sha:
            normalized = (
                raw_sha if raw_sha.lower().startswith("sha256:") else f"sha256:{raw_sha}"
            )
            match = _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(normalized)
            return (match.group(1).lower() if match else None), True
    return None, False


def _scenario_json_archive_path(doc: Any) -> str | None:
    """Strictly confined archive-relative path ``scenarios/<scenario_key>/scenario.json``."""
    if not isinstance(doc, Mapping):
        return None
    clean_key = _normalize_scenario_key_segment(
        doc.get("scenario_key") or doc.get("key")
    )
    if not clean_key:
        return None
    return f"scenarios/{clean_key}/scenario.json"


def _doc_needs_scenario_json_media_backfill(doc: Any) -> bool:
    """Whether ``doc`` (e.g. from ``scenarios.json``) may be missing per-scenario ``media_pages``/``pdf_path``."""
    if not isinstance(doc, Mapping):
        return False
    if _scenario_json_archive_path(doc) is None:
        return False
    has_media_path = isinstance(doc.get("media_path"), str) and bool(
        doc["media_path"].strip()
    )
    media_kind = str(doc.get("media_kind") or "").strip().lower()
    if media_kind == "audio" and has_media_path:
        return False
    has_pages = isinstance(doc.get("media_pages"), list) and bool(doc["media_pages"])
    has_pdf = bool(_doc_pdf_path(doc)) or bool(str(doc.get("pdf_artifact_id") or "").strip())
    return not (has_media_path and has_pages and has_pdf)


def _merge_scenario_media_metadata(
    doc: Mapping[str, Any], scenario_doc: Mapping[str, Any]
) -> dict[str, Any]:
    """Non-destructively backfill media fields omitted by ``scenarios.json`` from ``scenario.json``."""
    merged = dict(doc)
    if not (isinstance(merged.get("media_path"), str) and merged["media_path"].strip()):
        per_media_path = scenario_doc.get("media_path")
        if isinstance(per_media_path, str) and per_media_path.strip():
            merged["media_path"] = per_media_path.strip()
            for field in ("media_kind", "media_mime", "media_artifact_id"):
                if not str(merged.get(field) or "").strip() and str(
                    scenario_doc.get(field) or ""
                ).strip():
                    merged[field] = scenario_doc[field]
    if not (isinstance(merged.get("media_pages"), list) and merged["media_pages"]):
        per_pages = scenario_doc.get("media_pages")
        if isinstance(per_pages, list) and per_pages:
            merged["media_pages"] = list(per_pages)
    if not _doc_pdf_path(merged):
        per_pdf_path = _doc_pdf_path(scenario_doc)
        if per_pdf_path:
            merged["pdf_path"] = per_pdf_path
    _, already_declared_pdf = _doc_declared_pdf_sha256(merged)
    if not already_declared_pdf:
        raw_per_pdf_id = str(scenario_doc.get("pdf_artifact_id") or "").strip()
        if raw_per_pdf_id:
            merged["pdf_artifact_id"] = raw_per_pdf_id
        else:
            per_meta = scenario_doc.get("metadata")
            if isinstance(per_meta, Mapping):
                raw_per_pdf_sha = str(per_meta.get("pdf_sha256") or "").strip()
                if raw_per_pdf_sha:
                    merged_meta = (
                        dict(merged.get("metadata"))
                        if isinstance(merged.get("metadata"), Mapping)
                        else {}
                    )
                    merged_meta["pdf_sha256"] = raw_per_pdf_sha
                    merged["metadata"] = merged_meta
    return merged


def _merge_scenario_json_media_from_files(
    docs: list[dict[str, Any]], normalized_files: Mapping[str, bytes]
) -> list[dict[str, Any]]:
    """Backfill missing ``media_pages``/``pdf_path``/``media_path`` from ``scenarios/<key>/scenario.json``."""
    if not normalized_files:
        return docs
    merged_docs: list[dict[str, Any]] = []
    changed = False
    for doc in docs:
        if not _doc_needs_scenario_json_media_backfill(doc):
            merged_docs.append(doc)
            continue
        scenario_json_path = _scenario_json_archive_path(doc)
        raw_json = (
            normalized_files.get(scenario_json_path) if scenario_json_path else None
        )
        if not raw_json or len(raw_json) > _SCENARIO_DOC_JSON_MAX_BYTES:
            merged_docs.append(doc)
            continue
        try:
            parsed = json.loads(raw_json.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            merged_docs.append(doc)
            continue
        if not isinstance(parsed, Mapping):
            merged_docs.append(doc)
            continue
        merged = _merge_scenario_media_metadata(doc, parsed)
        if merged != doc:
            changed = True
            merged_docs.append(merged)
        else:
            merged_docs.append(doc)
    return merged_docs if changed else docs


def _canonical_scenario_media_path_for(
    doc: Mapping[str, Any],
    raw_media_path: Any,
    *,
    image_only: bool = False,
    pdf_only: bool = False,
) -> str:
    """Resolve and validate ``raw_media_path`` strictly inside ``scenarios/<scenario_key>/...``.

    Fail-closed security invariant (INV-2):
    - Rejects ``..``, leading ``/``, backslashes, NUL bytes, and any path under or
      containing ``private/``.
    - Rejects cross-scenario paths (``scenarios/<other_key>/...``) and arbitrary
      archive-root paths (e.g., ``contract.json``, ``world.sqlite``).
    - Relative paths without a ``scenarios/<key>/`` prefix are only accepted as
      ``<filename>``, ``media/<filename>``, or ``pages/<filename>`` and are resolved
      strictly under ``scenarios/<scenario_key>/``.
    - Requires a supported image/audio file extension (or image-only when ``image_only=True``).
    """
    clean_media_path = _normalize_archive_relative_path(raw_media_path)
    if not clean_media_path:
        raise _error("release_invalid", f"invalid scenario media_path: {raw_media_path!r}")

    clean_key = _normalize_scenario_key_segment(
        doc.get("scenario_key") or doc.get("key")
    )
    if not clean_key:
        raise _error(
            "release_invalid",
            f"missing or invalid scenario_key for media_path: {raw_media_path!r}",
        )

    parts = PurePosixPath(clean_media_path).parts
    if not parts or any(part.lower() == "private" for part in parts):
        raise _error(
            "release_invalid",
            f"scenario media_path may not reference private/: {raw_media_path!r}",
        )

    if parts[0] == "scenarios":
        if len(parts) < 3 or parts[1] != clean_key:
            raise _error(
                "release_invalid",
                f"scenario media_path outside scenarios/{clean_key}/: {raw_media_path!r}",
            )
        subparts = parts[2:]
    else:
        # Only allow scenario-local relative paths (<file>, media/<file>, pages/<file>),
        # strictly anchored under scenarios/<clean_key>/.
        if len(parts) == 1:
            subparts = parts
        elif len(parts) == 2 and parts[0] in {"media", "pages"}:
            subparts = parts
        else:
            raise _error(
                "release_invalid",
                f"scenario media_path outside scenarios/{clean_key}/: {raw_media_path!r}",
            )

    ext = PurePosixPath(subparts[-1]).suffix.lower()
    allowed_exts = (
        _ALLOWED_PDF_MEDIA_EXTS
        if pdf_only
        else _ALLOWED_PAGE_MEDIA_EXTS
        if image_only
        else _EXT_TO_SCENARIO_MEDIA_MIME
    )
    if ext not in allowed_exts:
        raise _error(
            "release_invalid",
            f"unsupported scenario media file extension for {raw_media_path!r}",
        )

    return f"scenarios/{clean_key}/{'/'.join(subparts)}"


def _canonical_scenario_media_path(doc: Mapping[str, Any]) -> str:
    """Resolve and validate ``doc['media_path']`` strictly inside ``scenarios/<scenario_key>/...``."""
    return _canonical_scenario_media_path_for(doc, doc.get("media_path"))


def _doc_has_media_paths(doc: Any) -> bool:
    if not isinstance(doc, Mapping):
        return False
    if isinstance(doc.get("media_path"), str) and doc["media_path"].strip():
        return True
    raw_pages = doc.get("media_pages")
    if isinstance(raw_pages, list):
        for page in raw_pages[:_MAX_SCENARIO_MEDIA_PAGES]:
            if (
                isinstance(page, Mapping)
                and isinstance(page.get("media_path"), str)
                and page["media_path"].strip()
            ):
                return True
    if _doc_pdf_path(doc):
        return True
    return False


def _matches_media_magic_bytes(media_bytes: bytes, media_mime: str) -> bool:
    """Verify actual binary header magic bytes match the resolved image/audio MIME type."""
    if not media_bytes:
        return False
    if media_mime == "image/png":
        return media_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    if media_mime == "image/jpeg":
        return media_bytes.startswith(b"\xff\xd8\xff")
    if media_mime == "image/webp":
        return (
            len(media_bytes) >= 12
            and media_bytes[:4] == b"RIFF"
            and media_bytes[8:12] == b"WEBP"
        )
    if media_mime == "image/gif":
        return media_bytes.startswith((b"GIF87a", b"GIF89a"))
    if media_mime in {"audio/wav", "audio/x-wav"}:
        return (
            len(media_bytes) >= 12
            and media_bytes[:4] == b"RIFF"
            and media_bytes[8:12] == b"WAVE"
        )
    if media_mime == "audio/mpeg":
        return media_bytes.startswith(b"ID3") or (
            len(media_bytes) >= 2
            and media_bytes[0] == 0xFF
            and (media_bytes[1] & 0xE0) == 0xE0
        )
    if media_mime == "audio/ogg":
        return media_bytes.startswith(b"OggS")
    if media_mime == "audio/flac":
        return media_bytes.startswith(b"fLaC")
    if media_mime == "audio/mp4":
        return len(media_bytes) >= 12 and media_bytes[4:8] == b"ftyp"
    if media_mime == "audio/webm":
        return media_bytes.startswith(b"\x1a\x45\xdf\xa3")
    return False


def _resolve_scenario_media_mime(
    raw_mime: Any, media_path: str
) -> tuple[str, str, str] | None:
    if isinstance(raw_mime, str) and raw_mime.strip():
        cleaned = raw_mime.strip().lower().split(";", 1)[0].strip()
        if cleaned in _ALLOWED_SCENARIO_MEDIA_MIMES:
            kind, ext = _ALLOWED_SCENARIO_MEDIA_MIMES[cleaned]
            return cleaned, kind, ext
        return None
    ext = PurePosixPath(media_path).suffix.lower()
    inferred = _EXT_TO_SCENARIO_MEDIA_MIME.get(ext)
    if inferred and inferred in _ALLOWED_SCENARIO_MEDIA_MIMES:
        kind, canonical_ext = _ALLOWED_SCENARIO_MEDIA_MIMES[inferred]
        return inferred, kind, canonical_ext
    return None


def _index_scenario_media_artifacts_from_files(
    job: HostedHarnessJob,
    docs: list[dict[str, Any]],
    files: Mapping[str, bytes],
) -> list[dict[str, Any]]:
    """Upload materialized scenario media files from ``files`` to private storage and
    register/link ``HostedHarnessArtifact`` rows for immediate presigned previews.

    Single source of truth shared by Mode 1 (sealed suite releases) and Mode 2/3
    (authoring archives, bundle directories, and live sandbox polls).
    """
    normalized_archive: dict[str, bytes] = {}
    for member_name, body in files.items():
        clean_name = _normalize_archive_relative_path(member_name)
        if clean_name:
            normalized_archive[clean_name] = body

    working_docs = _merge_scenario_json_media_from_files(docs, normalized_archive)
    needs_files = any(_doc_has_media_paths(doc) for doc in working_docs)
    if not needs_files:
        return docs

    candidate_shas: set[str] = set()
    for doc in working_docs:
        if not isinstance(doc, Mapping):
            continue
        raw_mp = doc.get("media_path")
        if isinstance(raw_mp, str) and raw_mp.strip():
            try:
                c_path = _canonical_scenario_media_path(doc)
            except HostedHarnessError:
                c_path = ""
            if c_path and c_path in normalized_archive:
                candidate_shas.add(
                    hashlib.sha256(normalized_archive[c_path]).hexdigest()
                )
        raw_pgs = doc.get("media_pages")
        if isinstance(raw_pgs, list):
            for pg in raw_pgs[:_MAX_SCENARIO_MEDIA_PAGES]:
                if (
                    isinstance(pg, Mapping)
                    and isinstance(pg.get("media_path"), str)
                    and pg["media_path"].strip()
                ):
                    try:
                        c_path = _canonical_scenario_media_path_for(
                            doc, pg["media_path"], image_only=True
                        )
                    except HostedHarnessError:
                        c_path = ""
                    if c_path and c_path in normalized_archive:
                        candidate_shas.add(
                            hashlib.sha256(normalized_archive[c_path]).hexdigest()
                        )
        raw_pp = _doc_pdf_path(doc)
        if raw_pp:
            try:
                c_path = _canonical_scenario_media_path_for(doc, raw_pp, pdf_only=True)
            except HostedHarnessError:
                c_path = ""
            if c_path and c_path in normalized_archive:
                candidate_shas.add(
                    hashlib.sha256(normalized_archive[c_path]).hexdigest()
                )

    existing_by_sha_kind: set[tuple[str, str]] = (
        {
            (str(sha).lower(), str(kind).strip().lower())
            for sha, kind in HostedHarnessArtifact.no_workspace_objects.filter(
                job=job,
                sha256__in=candidate_shas,
            ).values_list("sha256", "kind")
        }
        if candidate_shas
        else set()
    )
    uploaded_shas: set[str] = set()

    def _upload_and_register(
        *,
        media_bytes: bytes,
        media_mime: str,
        media_kind: str,
        ext: str,
        scenario_key_val: str | None,
    ) -> str:
        sha256_hex = hashlib.sha256(media_bytes).hexdigest()
        artifact_kind = (
            "scenario_pdf"
            if media_kind == "pdf"
            else "scenario_audio"
            if media_kind == "audio"
            else "scenario_image"
        )
        if (
            sha256_hex not in uploaded_shas
            and (sha256_hex, artifact_kind) not in existing_by_sha_kind
        ):
            object_key = f"{TRIAL_MEDIA_PREFIX}{job.organization_id}/scenarios/{job.id}/{sha256_hex}{ext}"
            put_private(object_key, media_bytes, media_mime)
            HostedHarnessArtifact.no_workspace_objects.update_or_create(
                job=job,
                sha256=sha256_hex,
                defaults={
                    "kind": artifact_kind,
                    "size": len(media_bytes),
                    "content_type": media_mime,
                    "object_key": object_key,
                    "scenario_key": scenario_key_val,
                },
            )
            uploaded_shas.add(sha256_hex)
            existing_by_sha_kind.add((sha256_hex, artifact_kind))
        return sha256_hex

    enriched_docs: list[dict[str, Any]] = []
    for doc in working_docs:
        if not isinstance(doc, Mapping):
            enriched_docs.append(doc)
            continue

        updated_doc = dict(doc)
        scenario_key_val = (
            str(doc.get("scenario_key") or doc.get("key") or "")[:255] or None
        )

        raw_media_path = doc.get("media_path")
        if isinstance(raw_media_path, str) and raw_media_path.strip():
            # Fail closed on any out-of-scope, private/, cross-scenario, or non-media path.
            canonical_media_path = _canonical_scenario_media_path(doc)
            media_bytes = normalized_archive.get(canonical_media_path)
            if media_bytes is not None:
                resolved_mime = _resolve_scenario_media_mime(
                    doc.get("media_mime"), canonical_media_path
                )
                if resolved_mime is None:
                    raise _error(
                        "release_invalid",
                        f"unsupported scenario media_mime {doc.get('media_mime')!r} for {canonical_media_path!r}",
                    )
                media_mime, inferred_kind, ext = resolved_mime

                if not _matches_media_magic_bytes(media_bytes, media_mime):
                    raise _error(
                        "release_invalid",
                        f"scenario media bytes do not match declared MIME {media_mime!r} for {canonical_media_path!r}",
                    )

                sha256_hex = hashlib.sha256(media_bytes).hexdigest()
                canonical_artifact_id = f"sha256:{sha256_hex}"
                declared_id = str(doc.get("media_artifact_id") or "").strip()
                if declared_id:
                    match = _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(declared_id)
                    if not match or match.group(1).lower() != sha256_hex:
                        raise _error(
                            "release_invalid",
                            f"scenario media_artifact_id mismatch for {canonical_media_path!r}",
                        )

                raw_kind = str(doc.get("media_kind") or "").strip().lower()
                if raw_kind in {"image", "audio"} and raw_kind != inferred_kind:
                    raise _error(
                        "release_invalid",
                        f"scenario media_kind {raw_kind!r} conflicts with MIME {media_mime!r} for {canonical_media_path!r}",
                    )
                media_kind = inferred_kind
                _upload_and_register(
                    media_bytes=media_bytes,
                    media_mime=media_mime,
                    media_kind=media_kind,
                    ext=ext,
                    scenario_key_val=scenario_key_val,
                )
                updated_doc["media_artifact_id"] = canonical_artifact_id
                updated_doc["media_kind"] = media_kind
                updated_doc["media_mime"] = media_mime

        raw_pages = doc.get("media_pages")
        if isinstance(raw_pages, list) and raw_pages:
            sanitized_pages_by_num: dict[int, dict[str, Any]] = {}
            for page_idx, raw_page in enumerate(
                raw_pages[:_MAX_SCENARIO_MEDIA_PAGES], start=1
            ):
                if not isinstance(raw_page, Mapping):
                    continue
                raw_pnum = raw_page.get("page_number")
                if isinstance(raw_pnum, int) and not isinstance(raw_pnum, bool):
                    page_number = raw_pnum
                else:
                    page_number = page_idx
                if page_number < 1 or page_number > _MAX_SCENARIO_MEDIA_PAGES:
                    raise _error(
                        "release_invalid",
                        f"invalid scenario media page_number {raw_pnum!r}",
                    )

                raw_page_path = raw_page.get("media_path")
                if isinstance(raw_page_path, str) and raw_page_path.strip():
                    canonical_page_path = _canonical_scenario_media_path_for(
                        doc, raw_page_path, image_only=True
                    )
                    page_bytes = normalized_archive.get(canonical_page_path)
                    if page_bytes is not None:
                        resolved_page_mime = _resolve_scenario_media_mime(
                            raw_page.get("media_mime"), canonical_page_path
                        )
                        if (
                            resolved_page_mime is None
                            or resolved_page_mime[0] not in _ALLOWED_PAGE_MEDIA_MIMES
                            or resolved_page_mime[1] != "image"
                        ):
                            raise _error(
                                "release_invalid",
                                f"unsupported scenario page media_mime {raw_page.get('media_mime')!r} for {canonical_page_path!r}",
                            )
                        page_mime, _page_kind, page_ext = resolved_page_mime
                        if not _matches_media_magic_bytes(page_bytes, page_mime):
                            raise _error(
                                "release_invalid",
                                f"scenario page media bytes do not match declared MIME {page_mime!r} for {canonical_page_path!r}",
                            )
                        page_sha = hashlib.sha256(page_bytes).hexdigest()
                        declared_page_id = str(
                            raw_page.get("media_artifact_id") or ""
                        ).strip()
                        if declared_page_id:
                            match = _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(
                                declared_page_id
                            )
                            if not match or match.group(1).lower() != page_sha:
                                raise _error(
                                    "release_invalid",
                                    f"scenario page media_artifact_id mismatch for {canonical_page_path!r}",
                                )
                        # P1-1: Use a page-qualified scenario_key on page rows so they
                        # never collide with the primary scenario cover lookup in
                        # hosted_harness_gateway.existing_by_key. (If page 1 shares
                        # identical bytes with primary media_path, uploaded_shas skips
                        # overwriting the primary row.)
                        page_scenario_key = (
                            f"{scenario_key_val}#page:{page_number}"[:255]
                            if scenario_key_val
                            else None
                        )
                        _upload_and_register(
                            media_bytes=page_bytes,
                            media_mime=page_mime,
                            media_kind="image",
                            ext=page_ext,
                            scenario_key_val=page_scenario_key,
                        )
                        sanitized_pages_by_num.setdefault(
                            page_number,
                            {
                                "page_number": page_number,
                                "media_artifact_id": f"sha256:{page_sha}",
                                "media_mime": page_mime,
                                "media_kind": "image",
                            },
                        )
                        continue

                # Fallback when bytes were already uploaded in an earlier pass and page carries valid metadata.
                declared_page_id = str(raw_page.get("media_artifact_id") or "").strip()
                match = _SCENARIO_MEDIA_ARTIFACT_ID_RE.match(declared_page_id)
                raw_pmime = str(raw_page.get("media_mime") or "").strip().lower()
                if match and raw_pmime in _ALLOWED_PAGE_MEDIA_MIMES:
                    sanitized_pages_by_num.setdefault(
                        page_number,
                        {
                            "page_number": page_number,
                            "media_artifact_id": f"sha256:{match.group(1).lower()}",
                            "media_mime": raw_pmime,
                            "media_kind": "image",
                        },
                    )

            sanitized_pages = [
                sanitized_pages_by_num[n] for n in sorted(sanitized_pages_by_num)
            ]
            if sanitized_pages:
                updated_doc["media_pages"] = sanitized_pages
                if not str(updated_doc.get("media_artifact_id") or "").strip():
                    updated_doc["media_artifact_id"] = sanitized_pages[0][
                        "media_artifact_id"
                    ]
                    updated_doc["media_kind"] = "image"
                    updated_doc["media_mime"] = sanitized_pages[0]["media_mime"]
            else:
                updated_doc.pop("media_pages", None)

        raw_pdf_path = _doc_pdf_path(doc)
        if raw_pdf_path:
            canonical_pdf_path = _canonical_scenario_media_path_for(
                doc, raw_pdf_path, pdf_only=True
            )
            pdf_bytes = normalized_archive.get(canonical_pdf_path)
            if pdf_bytes is not None:
                if not pdf_bytes.startswith(b"%PDF-"):
                    raise _error(
                        "release_invalid",
                        f"scenario PDF bytes do not start with %PDF- for {canonical_pdf_path!r}",
                    )
                pdf_sha = hashlib.sha256(pdf_bytes).hexdigest()
                declared_pdf_hex, pdf_declared = _doc_declared_pdf_sha256(doc)
                if pdf_declared and declared_pdf_hex != pdf_sha:
                    raise _error(
                        "release_invalid",
                        f"scenario pdf_artifact_id/pdf_sha256 mismatch for {canonical_pdf_path!r}",
                    )
                pdf_scenario_key = (
                    f"{scenario_key_val}#pdf"[:255] if scenario_key_val else None
                )
                _upload_and_register(
                    media_bytes=pdf_bytes,
                    media_mime="application/pdf",
                    media_kind="pdf",
                    ext=".pdf",
                    scenario_key_val=pdf_scenario_key,
                )
                updated_doc["pdf_artifact_id"] = f"sha256:{pdf_sha}"
            else:
                declared_pdf_hex, _ = _doc_declared_pdf_sha256(doc)
                if declared_pdf_hex and str(doc.get("pdf_artifact_id") or "").strip():
                    updated_doc["pdf_artifact_id"] = f"sha256:{declared_pdf_hex}"

        enriched_docs.append(updated_doc)
    return enriched_docs


def _index_scenario_media_artifacts(
    job: HostedHarnessJob,
    suite: HarnessSuiteRelease,
    docs: list[dict[str, Any]],
    files: dict[str, bytes] | None,
) -> list[dict[str, Any]]:
    """Upload materialized scenario media files from ``suite`` to private storage and
    register/link ``HostedHarnessArtifact`` rows for immediate presigned previews."""
    needs_files = any(_doc_has_media_paths(doc) for doc in docs)
    if not needs_files:
        return docs

    archive_map = files
    if archive_map is None:
        archive_map = archive_files(_download(suite.object_key))
    return _index_scenario_media_artifacts_from_files(job, docs, archive_map)


def _sync_indexed_scenario_extras(
    job: HostedHarnessJob,
    pairs: list[tuple[HostedHarnessScenario, dict[str, Any]]],
) -> None:
    """Seed scenario tags and sync linked ``Scenarios`` rows after suite indexing."""
    if not pairs:
        return
    from simulate.models.harness_scenario_tags import HarnessScenarioTags
    from simulate.services.harness_scenario_tags import clean_tags

    existing_tag_keys = set(
        HarnessScenarioTags.no_workspace_objects.filter(
            environment=job,
            scenario_key__in=[row.scenario_key for row, _ in pairs],
        ).values_list("scenario_key", flat=True)
    )
    scenario_id_counts: dict[Any, int] = {}
    for row, _ in pairs:
        if row.scenario_id is not None:
            scenario_id_counts[row.scenario_id] = (
                scenario_id_counts.get(row.scenario_id, 0) + 1
            )

    for row, doc in pairs:
        raw_tags = doc.get("tags")
        if (
            isinstance(raw_tags, list)
            and raw_tags
            and row.scenario_key not in existing_tag_keys
        ):
            try:
                cleaned = clean_tags(raw_tags)
            except HostedHarnessError:
                cleaned = []
            if cleaned:
                HarnessScenarioTags.no_workspace_objects.get_or_create(
                    environment=job,
                    scenario_key=row.scenario_key,
                    defaults={"tags": cleaned},
                )
                existing_tag_keys.add(row.scenario_key)

        if row.scenario_id is not None and row.scenario is not None:
            linked = row.scenario
            is_dedicated = scenario_id_counts.get(row.scenario_id, 0) == 1
            meta = dict(linked.metadata or {})
            entry_meta: dict[str, Any] = {}
            if row.use_case:
                entry_meta["use_case"] = row.use_case
            if row.split:
                entry_meta["split"] = row.split
            if row.media_artifact_id:
                entry_meta["media_artifact_id"] = row.media_artifact_id
            if row.media_kind:
                entry_meta["media_kind"] = row.media_kind
            if row.ground_truth_digest:
                entry_meta["ground_truth_digest"] = row.ground_truth_digest
            if isinstance(doc.get("must_pass"), bool):
                entry_meta["must_pass"] = doc["must_pass"]
            if isinstance(raw_tags, list) and raw_tags:
                entry_meta["tags"] = [
                    str(t).strip() for t in raw_tags if str(t or "").strip()
                ]
            update_fields: list[str] = []
            if is_dedicated:
                if row.name and linked.name != row.name:
                    linked.name = row.name[:255]
                    update_fields.append("name")
                if row.instruction and linked.description != row.instruction:
                    linked.description = row.instruction
                    update_fields.append("description")
                if entry_meta:
                    meta.update(entry_meta)
                    linked.metadata = meta
                    update_fields.append("metadata")
            elif entry_meta:
                by_key = dict(meta.get("scenarios") or {})
                by_key[row.scenario_key] = entry_meta
                meta["scenarios"] = by_key
                linked.metadata = meta
                update_fields.append("metadata")
            if update_fields:
                linked.save(update_fields=[*update_fields, "updated_at"])


def release_scenario_documents(suite: HarnessSuiteRelease) -> list[dict[str, Any]]:
    """A sealed suite release's scenarios as the scenario index reads them, from its
    stored archive."""
    files = archive_files(_download(suite.object_key))
    return scenario_documents(suite.manifest, files.__getitem__)


def index_suite_release_scenarios(
    job: HostedHarnessJob,
    suite: HarnessSuiteRelease,
    *,
    prune: bool = False,
    documents: list[dict[str, Any]] | None = None,
) -> int:
    """Index a sealed suite release's scenarios onto `job` so the Scenarios tab lists them;
    `documents` are those scenarios when the caller has read them already."""
    from simulate.services.harness_scenarios import pair_scenarios

    files: dict[str, bytes] | None = None
    if documents is None:
        files = archive_files(_download(suite.object_key))
        docs = scenario_documents(suite.manifest, files.__getitem__)
    else:
        docs = [dict(doc) if isinstance(doc, Mapping) else doc for doc in documents]

    enriched_docs = _index_scenario_media_artifacts(job, suite, docs, files)
    pairs = pair_scenarios(
        job,
        enriched_docs,
        strict_keys=True,
        prune=prune,
    )
    _sync_indexed_scenario_extras(job, pairs)
    return len(pairs)


def _agent_policy_constraints(
    environment: HarnessEnvironmentRelease,
) -> list[str]:
    """Extract agent-policy hard constraint strings from a sealed environment release."""
    rules = (environment.policy or {}).get("rules") or []
    return [
        rule.get("text") or rule["id"]
        for rule in rules
        if rule.get("class") == "agent_policy"
    ]


def design_world_outputs(
    environment: HarnessEnvironmentRelease,
    *,
    include_contract: bool = False,
    modality: str | None = None,
) -> list[dict[str, Any]]:
    """What a sealed design adds to its own stage outputs: the world it sealed, plus a
    release-derived `contract` stage output when no checkpointed contract exists yet."""
    outputs, tables = _world_outputs(_environment_chain(environment))
    if not include_contract:
        return outputs
    manifest = environment.manifest if isinstance(environment.manifest, dict) else {}
    raw_catalogue = manifest.get("catalogue")
    catalogue: dict[str, Any] = raw_catalogue if isinstance(raw_catalogue, dict) else {}
    summary = str(catalogue.get("summary") or "").strip()
    contract_output: dict[str, Any] = {
        "id": "release-contract",
        "kind": "contract",
        "title": "Contract",
        "summary": environment.name,
        "data": {
            "one_liner": summary or f"{environment.name} environment",
            "modality": modality or str(catalogue.get("channel") or "chat"),
            "tools": _contract_tools(environment),
            "hard_constraints": _agent_policy_constraints(environment),
            "data_schema": {table["name"]: table["types"] for table in tables},
        },
    }
    return [contract_output, *outputs]


def composition_stage_outputs(job: HostedHarnessJob) -> list[dict[str, Any]]:
    """What a composition's Contract and Environment tabs show (contract §7.3). A composition
    authored nothing, so it has no stage outputs of its own; these describe the agent it runs
    and the released world it runs in, read from the releases themselves."""
    composition = ((job.payload or {}).get("metadata") or {}).get("release_composition")
    if not composition:
        return []
    chain = []
    for entry in composition["environment"]:
        release = HarnessEnvironmentRelease.no_workspace_objects.filter(
            digest=entry["digest"], object_key=entry["object_key"]
        ).first()
        if release is None:
            return []
        chain.append(release)
    if not chain:
        return []
    environment = chain[-1]
    agent = (job.payload or {}).get("agent") or {}
    connector = str(agent.get("connector") or "")
    config = agent.get("config") or {}
    reference = (composition.get("binding") or {}).get("agent") or {}
    definition_id = reference.get("agent_definition_id")
    definition = (
        AgentDefinition.objects.filter(id=definition_id).first()
        if definition_id
        else None
    )
    if connector == HOSTED_AGENT:
        label = f"Our agent ({config.get('model')})"
    else:
        label = f"{definition.agent_name if definition else 'Your agent'} ({connector})"
    env_manifest = (
        environment.manifest if isinstance(environment.manifest, dict) else {}
    )
    benchmark_name = str(env_manifest.get("benchmark_name") or "").strip()
    is_benchmark_env = env_manifest.get("source") == "public_benchmark" or bool(
        benchmark_name
    )
    if is_benchmark_env:
        agent_display = (
            f"Our agent ({config.get('model')})"
            if connector == HOSTED_AGENT
            else (definition.agent_name if definition else "Your agent")
        )
        one_liner = f"{agent_display} on {benchmark_name or environment.name}"
    else:
        one_liner = f"{label} on the {environment.name} environment"
    try:
        world, tables = _world_outputs(chain)
    except _WorldSampleTooLarge:
        # The contract is available independently of the optional world preview.
        world, tables = [], []
    return [
        {
            "id": "release-contract",
            "kind": "contract",
            "title": "Contract",
            "summary": label,
            "data": {
                "agent": label,
                "agent_definition_id": str(definition.id) if definition else None,
                "instructions": config.get("instructions")
                if connector == HOSTED_AGENT
                else None,
                "one_liner": one_liner,
                "modality": MODALITY.get(connector, ""),
                "runtime": "our hosted agent"
                if connector == HOSTED_AGENT
                else f"your {connector} agent",
                "tools": _contract_tools(environment),
                "hard_constraints": _agent_policy_constraints(environment),
                "data_schema": {table["name"]: table["types"] for table in tables},
            },
        },
        *world,
    ]


def _run_measurable(job: HostedHarnessJob, composition_id: str) -> HostedHarnessJob:
    """Start the run an adaptation was asked to make: the composition's measurable cases, once.
    The run is recorded on the adaptation as `adaptation_result.run`, and why one can't start as
    `adaptation_result.run_failure`, which leaves the composition Ready to run by hand."""
    from simulate.services.harness_usage import require_harness_call_usage
    from simulate.services.hosted_harness import (
        create_selected_harness_run,
        fail_unscheduled_run,
        run_idempotency_key,
    )
    from simulate.services.hosted_harness_ingress import public_base_url
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    environment = HostedHarnessJob.no_workspace_objects.get(id=composition_id)
    run = None
    outcome: dict[str, Any] = {}
    try:
        composition = held_composition(environment)
        suite = _visible(
            HarnessSuiteRelease,
            environment.organization,
            composition["suite"]["digest"],
        )
        unscorable = {
            one["scenario_key"]
            for one in (composition.get("alignment") or {}).get("unscorable") or []
        }
        key = f"adaptation-run:{job.id}"
        # A worker can die between creating the run and starting it, or recording it.
        run = HostedHarnessJob.no_workspace_objects.filter(
            organization=environment.organization,
            idempotency_key=run_idempotency_key(environment, key),
        ).first()
        if run is None:
            # An agent connected onto the environment since isn't the one this run is owed for.
            connected = (adaptation_of(job) or {}).get("target_id")
            existing_result = (job.payload.get("metadata") or {}).get(
                "adaptation_result"
            ) or {}
            owed = existing_result.get("binding_digest")
            if connected and (composition.get("binding") or {}).get("digest") != owed:
                raise _error(
                    "composition_replaced",
                    "another agent was connected to this environment; run it to test that one",
                    409,
                )
            from simulate.services.public_benchmarks import benchmark_release_metadata

            benchmark_meta = benchmark_release_metadata(environment)
            trials = int((benchmark_meta or {}).get("repeats") or 1)
            require_harness_call_usage(environment)
            public_base_url()
            run, _created = create_selected_harness_run(
                environment,
                scenario_keys=[
                    entry["key"]
                    for entry in suite.manifest["scenarios"]
                    if entry["key"] not in unscorable
                ],
                trials=trials,
                idempotency_key=key,
                apply_policy=False,
            )
        if run.state == HostedHarnessJob.State.QUEUED:
            retry = run.payload["retry"]
            start_hosted_harness_gateway_workflow(
                str(run.id),
                public_base_url(),
                retry["max_infrastructure_attempts"],
                retry["initial_backoff_seconds"],
                retry["max_backoff_seconds"],
            )
        outcome["run"] = {
            "job_id": str(run.id),
            "run_test_id": str(run.run_test_id),
            "test_execution_id": str(run.test_execution_id),
        }
    except HostedHarnessError as exc:
        outcome["run_failure"] = {"code": exc.code, "message": exc.message}
        if run is not None:
            # The run records why it never started, as the adaptation does.
            fail_unscheduled_run(run, exc.message, code=exc.code)
    except EvaluationDenied as exc:
        outcome["run_failure"] = {"code": exc.code, "message": str(exc)}
    except Exception:
        logger.exception("adaptation_run_not_started", adaptation_id=str(job.id))
        outcome["run_failure"] = {
            "code": "run_not_started",
            "message": "the run could not be started; run the environment to try again",
        }
    if run is not None and "run_failure" in outcome:
        fail_unscheduled_run(run)
    caller_result = dict(
        ((job.payload or {}).get("metadata") or {}).get("adaptation_result") or {}
    )
    if composition_id and "composition_id" not in caller_result:
        caller_result["composition_id"] = str(composition_id)
    with transaction.atomic():
        locked = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        existing = {
            **caller_result,
            **dict(metadata.get("adaptation_result") or {}),
        }
        if "run" in existing and "run_failure" in outcome:
            # Never overwrite an already-recorded run with a late failure from a racing caller.
            merged = existing
        else:
            merged = {**existing, **outcome}
            if "run" in outcome:
                merged.pop("run_failure", None)
        metadata["adaptation_result"] = merged
        payload["metadata"] = metadata
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
    job.payload = locked.payload
    return locked


# --- customizing a ready environment ----------------------------------------------------------------

# The builder designs in the conversation's workspace (agent-learning-kit `design hosted`), which
# seals the copy into `design-output/environment` and `design-output/suite` there.
AUTHORING_WORKSPACE = "/work/authoring"
DESIGN_OUTPUT = f"{AUTHORING_WORKSPACE}/design-output"
_DESIGN_NAME = re.compile(r"[^a-z0-9_]+")


def customization_of(job: HostedHarnessJob) -> dict[str, Any] | None:
    value = ((job.payload or {}).get("metadata") or {}).get("customization")
    return value if isinstance(value, dict) else None


def design_name(name: str, source: str, key: str) -> str:
    """The copy's release name: the person's name as a slug, else the source's with `_copy`, and
    a short tag from the request so two copies of one world are listed apart."""
    slug = _DESIGN_NAME.sub("_", name.strip().lower()).strip("_")
    if not slug or not slug[0].isalpha():
        slug = f"{source}_copy"
    tag = hashlib.sha256(key.encode()).hexdigest()[:6]
    return f"{slug[:60]}_{tag}"


def designer_agent() -> dict[str, Any]:
    """A design runs no agent, but every hosted job names one: this one is never called, and it
    brings no provider, credentials, egress or agent version with it. Its model is only there to
    pass admission, so it is the first one the hosted agent admits rather than a name of its own
    that could fall out of that list."""
    from simulate.serializers.harness_job import HOSTED_AGENT_MODELS

    return {
        "connector": HOSTED_AGENT,
        "config": {
            "name": "Environment designer",
            "instructions": "Designs a copy of a ready environment; never run as an agent.",
            "model": HOSTED_AGENT_MODELS[0],
        },
    }


def copy_modality(environment: HarnessEnvironmentRelease) -> str:
    """The copy's channel is its ready world's: synthetic modalities and voice pass through, else chat."""
    metadata = (environment.manifest or {}).get("metadata") or {}
    catalogue = metadata.get("catalogue") or {}
    channel = str(
        catalogue.get("channel") or metadata.get("modality") or ""
    ).strip().lower()
    if channel in SYNTHETIC_MODALITIES or channel == "voice":
        return channel
    return "chat"


def customization_payload(
    organization,
    *,
    suite: HarnessSuiteRelease,
    name: str,
    change: str,
    idempotency_key: str,
    source_selection: dict | None = None,
    workspace_id=None,
) -> dict[str, Any]:
    """The validated hosted job payload that builds a private copy of `suite`'s world with the
    person's `change`. The builder starts from the ready world (`metadata.design.template`) and
    the copy is sealed as this organization's own release; the original stays as it was. No
    customer agent takes part: the copy is used with one once it is sealed."""
    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    if suite.organization_id not in (None, organization.id):
        raise _error("release_not_found", "suite release not found", 404)
    _refuse_corpus_composition(suite)
    change = change.strip()
    if not change and not source_selection:
        raise _error("customization_invalid", "say what should change in the copy")
    chain = _chain(suite)
    if len(chain) != 1:
        raise _error(
            "customization_unsupported",
            "only a ready environment that extends no other can be customized",
            422,
        )
    serializer = HarnessJobCreateSerializer(
        data={
            "agent": designer_agent(),
            "artifacts": {"level": "full"},
            # A copy is designed, not run: the field only needs a count the job admits.
            "scenario_count": max(len(suite.personas), 1),
            "metadata": {"name": name},
        },
        context={"composition": True},
    )
    if not serializer.is_valid():
        raise _error(
            "customization_invalid", json.dumps(serializer.errors, default=str)
        )
    payload = serializer.validated_data
    [environment] = chain
    template = {
        "environment": [
            {
                "digest": environment.digest,
                "name": environment.name,
                "object_key": environment.object_key,
            }
        ],
        "suite": {
            "digest": suite.digest,
            "name": suite.name,
            "object_key": suite.object_key,
        },
    }
    payload["metadata"]["design"] = {
        "name": design_name(name, environment.name, idempotency_key),
        "requirements": change
        or "Customize the copy using the approved sources. Preserve unrelated rules and the source environment.",
        "modality": copy_modality(environment),
        "template": template,
    }
    payload["metadata"]["customization"] = {
        "source": {
            "suite_id": str(suite.id),
            "suite_digest": suite.digest,
            "suite_name": suite.name,
            "environment_id": str(environment.id),
            "environment_digest": environment.digest,
            "environment_name": environment.name,
        },
        "change": change,
    }
    if source_selection:
        from simulate.services.harness_designs import _documents, serialize_document

        documents = _documents(
            organization,
            source_selection["document_ids"],
            workspace_id=workspace_id,
            allow_duplicate_names=True,
        )
        payload["metadata"]["design"]["documents"] = [
            serialize_document(one) for one in documents
        ]
        payload["metadata"]["design_source_selection"] = source_selection
    document: dict[str, Any] = json.loads(json.dumps(payload, default=str))
    return document


def customization_launch_for(job: HostedHarnessJob) -> DesignLaunch | None:
    """The releases a copy is designed from, and the design's control process."""
    if customization_of(job) is None:
        return None
    template = ((job.payload or {}).get("metadata") or {})["design"]["template"]
    uploads, prepare_command = _release_archives(
        job.organization, template["environment"], template["suite"]
    )
    parked = parked_checkpoint(job)
    resume_key = ((job.payload or {}).get("metadata") or {}).get(
        "customization_resume_object_key"
    )
    if resume_key and parked is None:
        from simulate.services.harness_designs import restorable_design_checkpoint

        uploads = [
            (
                DESIGN_CHECKPOINT_PATH,
                restorable_design_checkpoint(_download(resume_key)),
            ),
            *uploads,
        ]
        prepare_command = (
            f"mkdir -p {AUTHORING_WORKSPACE} && "
            f"tar -xzf {DESIGN_CHECKPOINT_PATH} -C {AUTHORING_WORKSPACE} && "
            f"rm -f {DESIGN_CHECKPOINT_PATH} && {prepare_command}"
        )
    elif parked is not None:
        # A continued copy starts from the workspace it paused in: the design, its records and
        # the open question, put back before the control process opens the design.
        uploads = [(DESIGN_CHECKPOINT_PATH, _download(parked["object_key"])), *uploads]
        prepare_command = (
            f"mkdir -p {AUTHORING_WORKSPACE} && "
            f"tar -xzf {DESIGN_CHECKPOINT_PATH} -C {AUTHORING_WORKSPACE} && "
            f"rm -f {DESIGN_CHECKPOINT_PATH} && {prepare_command}"
        )
    from simulate.services.harness_designs import (
        PRIVATE_CONTROLLER_JOB,
        PRIVATE_SNAPSHOT,
        DesignLaunch,
        reviewed_design_sources,
    )

    source_uploads, source_prepare, receipt = reviewed_design_sources(job)
    return DesignLaunch(
        uploads=(*source_uploads, *uploads),
        prepare_command=" && ".join([*source_prepare, prepare_command]),
        command=(
            f"python -m fi.alk.harness.design hosted --job {PRIVATE_CONTROLLER_JOB if receipt else '/work/job.json'} "
            f"--releases {RELEASES_ROOT} --workspace {AUTHORING_WORKSPACE}"
            + (f" --reviewed-snapshot {PRIVATE_SNAPSHOT}" if receipt else "")
        ),
        receipt=receipt,
        documents=tuple(job.payload["metadata"]["design"].get("documents") or ())
        if receipt
        else (),
    )


def customization_settled(job: HostedHarnessJob) -> bool:
    """A copy whose attempt's outcome is recorded, ended or parked: how its sandbox ends no
    longer changes it."""
    return customization_of(job) is not None and (
        job.state in _TERMINAL_STATES or job.state == HostedHarnessJob.State.PARKED
    )


# A design that paused on an unanswered question (agent-learning-kit `_park_design`).
DESIGN_WAITING = "design_waiting"
DESIGN_CHECKPOINT_PATH = "/work/design-checkpoint.tar.gz"


def parked_checkpoint(job: HostedHarnessJob) -> dict[str, Any] | None:
    value = ((job.payload or {}).get("metadata") or {}).get("customization_parked")
    return value if isinstance(value, dict) and value.get("object_key") else None


def design_waiting(output: Path | None) -> bool:
    """Whether a copy's design output says it paused for an answer rather than ended."""
    if output is None or not (Path(output) / "result.json").is_file():
        return False
    result = _read_object(Path(output), "result.json")
    failure = result.get("failure")
    return (
        result.get("status") != "completed"
        and isinstance(failure, dict)
        and failure.get("code") == DESIGN_WAITING
    )


def _parked_checkpoint_key(job: Any, digest: str) -> str:
    owner = job.organization_id
    return f"harness-customizations/{owner}/{job.id}/{digest}.tar.gz"


def park_customization(job: HostedHarnessJob, checkpoint: bytes) -> HostedHarnessJob:
    """Keep a copy whose design paused on an unanswered question: its workspace is stored and the
    job waits, not ended, until Continue starts it again from there. A copy cancelled meanwhile
    ends as cancelled instead."""
    from simulate.models import HostedHarnessConversation
    from simulate.services.hosted_harness_conversation import (
        WORKSPACE_MAX_BYTES,
        validate_workspace_archive,
    )

    if len(checkpoint) > WORKSPACE_MAX_BYTES:
        raise _error("design_checkpoint_too_large", "the paused design is over 256 MiB")
    validate_workspace_archive(checkpoint)
    # A copy already settled or cancelled stores nothing.
    with transaction.atomic():
        locked = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if _settled_before_parking(locked):
            return locked
    digest = hashlib.sha256(checkpoint).hexdigest()
    object_key = _parked_checkpoint_key(job, digest)
    _upload(object_key, checkpoint)
    replaced_key: str | None = None
    with transaction.atomic():
        locked = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if _settled_before_parking(locked):
            # Settled or cancelled while the workspace was uploading: remove it, unless it is
            # the very checkpoint the copy already keeps.
            if (parked_checkpoint(locked) or {}).get("object_key") != object_key:
                _remove(object_key)
            return locked
        previous_key = (parked_checkpoint(locked) or {}).get("object_key")
        if previous_key and previous_key != object_key:
            replaced_key = str(previous_key)
        now = timezone.now()
        payload = dict(locked.payload)
        payload["metadata"] = {
            **(payload.get("metadata") or {}),
            "customization_parked": {
                "object_key": object_key,
                "digest": f"sha256:{digest}",
                "size": len(checkpoint),
                "parked_at": now.isoformat(),
                "attempt_number": locked.current_attempt_number,
            },
        }
        locked.payload = payload
        locked.state = HostedHarnessJob.State.PARKED
        locked.current_stage = HostedHarnessJob.State.PARKED
        locked.failure = None
        locked.content_updated_at = now
        locked.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "content_updated_at",
                "updated_at",
            ]
        )
        # The open question's id belongs to the stopped sandbox; the resumed design asks again.
        HostedHarnessConversation.no_workspace_objects.filter(job=locked).update(
            blocking_input=None, updated_at=now
        )
    if replaced_key:
        _remove(replaced_key)
    return locked


def _settled_before_parking(job: HostedHarnessJob) -> bool:
    """Whether a copy about to park has an outcome already, ending a cancelled one as cancelled;
    the caller holds its row lock."""
    if customization_settled(job):
        return True
    if job.cancel_requested_at or job.deleted:
        _settle_customization(job, None)
        return True
    return False


def _parked_attempt_stopping(job: HostedHarnessJob) -> bool:
    """Whether the sandbox a copy paused in is not yet verified gone. Continuing before then
    would let that cleanup settle the queued copy instead of starting it again."""
    from simulate.models import HostedHarnessAttempt

    parked = parked_checkpoint(job) or {}
    return HostedHarnessAttempt._base_manager.filter(
        job_id=job.id,
        attempt_number=parked.get("attempt_number", job.current_attempt_number),
        cleanup_verified_at__isnull=True,
    ).exists()


def resuming_customization(job: HostedHarnessJob) -> bool:
    """Whether a copy was continued and is queued or running again from its stored workspace."""
    if job.state == HostedHarnessJob.State.PARKED or job.state in _TERMINAL_STATES:
        return False
    design = ((job.payload or {}).get("metadata") or {}).get("design") or {}
    return bool(design.get("resume_from"))


def recoverable_customization(job: HostedHarnessJob, conversation: Any = None) -> bool:
    """A timed-out copy can resume only when its approved workspace was stored."""
    if (
        customization_of(job) is None
        or job.deleted
        or job.cancel_requested_at
        or job.state != HostedHarnessJob.State.FAILED
        or (job.failure or {}).get("code") != "design_unfinished"
    ):
        return False
    if conversation is None:
        from simulate.models import HostedHarnessConversation

        conversation = HostedHarnessConversation.no_workspace_objects.filter(
            job=job
        ).first()
    return bool(conversation and conversation.latest_workspace_object_key)


def continuable_customization(job: HostedHarnessJob, conversation: Any = None) -> bool:
    """Whether a customization copy can be continued: paused on an unanswered question
    (PARKED with a stored checkpoint) or timed out after saving its approved workspace."""
    if customization_of(job) is None or job.deleted or job.cancel_requested_at:
        return False
    if job.state == HostedHarnessJob.State.PARKED:
        return parked_checkpoint(job) is not None
    return recoverable_customization(job, conversation)


def continue_customization(job: HostedHarnessJob) -> tuple[HostedHarnessJob, bool]:
    """Resume a paused or checkpointed timed-out copy; an already queued copy is idempotent."""
    stale_parked_key: str | None = None
    with transaction.atomic():
        locked = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if customization_of(locked) is None:
            raise _error("customization_not_found", "copy not found", 404)
        recovering = recoverable_customization(locked)
        if locked.state != HostedHarnessJob.State.PARKED and not recovering:
            if locked.state in _TERMINAL_STATES or locked.cancel_requested_at:
                raise _error(
                    "customization_not_parked",
                    "this copy has ended and can't be continued",
                    409,
                )
            return locked, False
        if _parked_attempt_stopping(locked):
            raise _error(
                "customization_still_stopping",
                "This copy is still stopping. Try again in a moment.",
                409,
                retryable=True,
            )
        payload = dict(locked.payload)
        metadata = dict(payload.get("metadata") or {})
        if recovering:
            from simulate.models import HostedHarnessConversation

            conversation = HostedHarnessConversation.no_workspace_objects.get(
                job=locked
            )
            previous_key = (parked_checkpoint(locked) or {}).get("object_key")
            resume_key = conversation.latest_workspace_object_key
            metadata["customization_resume_object_key"] = resume_key
            # A previous pause must not replace the newer validated-world checkpoint.
            metadata.pop("customization_parked", None)
            if previous_key and previous_key != resume_key:
                stale_parked_key = str(previous_key)
        metadata["design"] = {**metadata["design"], "resume_from": str(locked.id)}
        # The resumed design gets the infrastructure retry budget of a new copy.
        metadata.update(next_run_cycle(locked))
        payload["metadata"] = metadata
        locked.payload = payload
        # A retry starts a new attempt: a lapse left by the old one must not hand it a place.
        from simulate.services.sandbox_admission import (
            fence_lapsed_hosted_job_slots,
        )

        fence_lapsed_hosted_job_slots(locked.id)
        locked.state = HostedHarnessJob.State.QUEUED
        locked.current_stage = HostedHarnessJob.State.QUEUED
        locked.failure = None
        locked.terminal_at = None
        locked.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "updated_at",
            ]
        )
    if stale_parked_key:
        _remove(stale_parked_key)
    return locked, True


def _customization_failure(code: str, message: str) -> dict[str, Any]:
    return {
        "domain": "environment",
        "stage": "designing",
        "code": code,
        "message": message[:1000],
    }


def fail_customization(
    job: HostedHarnessJob, code: str, message: str
) -> HostedHarnessJob:
    """End a copy as failed for a reason found outside its design output, such as a paused
    design too large to keep; a copy already settled keeps its outcome."""
    with transaction.atomic():
        locked = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if not customization_settled(locked):
            _settle_customization(
                locked, None, failure=_customization_failure(code, message)
            )
    return locked


def complete_customization(
    job: HostedHarnessJob, output: Path | None, attempt_id: Any = None
) -> HostedHarnessJob:
    """Finish a copy from the `design-output` of attempt `attempt_id`: a completed design
    registers the sealed environment and suite as the organization's own releases and records
    them in `metadata.customization_result`; anything else fails the job with the reason."""
    with transaction.atomic():
        locked = HostedHarnessJob._base_manager.select_for_update().get(id=job.id)
        if not customization_settled(locked):
            _settle_customization(locked, output, attempt_id=attempt_id)
    return locked


def _check_copy_lineage(output: Path, source: dict[str, Any]) -> None:
    """Refuse a sealed copy that doesn't name the ready environment and suite it was made from,
    before anything of it is uploaded or registered."""
    release = _verified(output / "environment", "release.json")
    suite = _verified(output / "suite", "suite.json")
    derived_from = str((release.get("provenance") or {}).get("derived_from") or "")
    if derived_from != f"release:{source.get('environment_digest')}":
        raise _error(
            "customization_lineage_invalid",
            "the sealed copy does not name the ready environment it was made from",
        )
    template_suite = (suite.get("metadata") or {}).get("template_suite")
    if template_suite != source.get("suite_digest"):
        raise _error(
            "customization_lineage_invalid",
            "the sealed copy's scenarios do not name the ready suite they were made from",
        )


def _customized(
    job: HostedHarnessJob, output: Path, attempt_id: Any
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The copy's registered releases, or why there are none."""
    result = _read_object(output, "result.json")
    if result.get("status") != "completed":
        reported = result.get("failure")
        failure: dict[str, Any] = reported if isinstance(reported, dict) else {}
        return {}, _customization_failure(
            str(failure.get("code") or "design_failed"),
            str(failure.get("message") or "the design did not finish"),
        )
    if result.get("attempt_id") != str(attempt_id):
        # Only the design this attempt ran is registered as the copy.
        return {}, _customization_failure(
            "design_attempt_mismatch", "The design output belongs to another attempt."
        )
    _check_copy_lineage(output, (customization_of(job) or {}).get("source") or {})
    from simulate.services.harness_designs import _expected_design

    environment, suite = register_release(
        output / "environment",
        output / "suite",
        organization=job.organization,
        workspace=job.workspace,
        expected_design=_expected_design(job, result)
        if job.payload["metadata"].get("design_source_selection")
        else None,
    )
    return {
        "environment_release_id": str(environment.id),
        "environment_name": environment.name,
        "suite_release_id": str(suite.id),
        "suite_name": suite.name,
        "scenario_count": len(suite.manifest.get("scenarios") or []),
    }, None


def _settle_customization(
    job: HostedHarnessJob,
    output: Path | None,
    *,
    failure: dict[str, Any] | None = None,
    attempt_id: Any = None,
) -> None:
    """Record the outcome of a copy from attempt `attempt_id`'s `output`, or the `failure` it
    already has; the caller holds its row lock."""
    from simulate.models import HostedHarnessConversation

    result: dict[str, Any] = {}
    canceled = bool(job.cancel_requested_at or job.deleted)
    if canceled:
        failure = None
    elif failure is None:
        if output is None or not (Path(output) / "result.json").is_file():
            failure = _customization_failure(
                "design_result_missing", "the design left no readable result.json"
            )
        else:
            try:
                result, failure = _customized(job, Path(output), attempt_id)
            except HostedHarnessError as exc:
                failure = _customization_failure(exc.code, exc.message)
    stale_parked_key = (parked_checkpoint(job) or {}).get("object_key")
    now = timezone.now()
    payload = dict(job.payload)
    metadata = {
        **(payload.get("metadata") or {}),
        "customization_result": result or None,
    }
    metadata.pop("customization_parked", None)
    payload["metadata"] = metadata
    job.payload = payload
    job.state = (
        HostedHarnessJob.State.CANCELED
        if canceled
        else HostedHarnessJob.State.FAILED
        if failure
        else HostedHarnessJob.State.COMPLETED
    )
    job.current_stage = job.state
    job.failure = failure
    job.terminal_at = now
    job.content_updated_at = now
    job.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "failure",
            "terminal_at",
            "content_updated_at",
            "updated_at",
        ]
    )
    from simulate.services.hosted_harness_key_retirement import (
        schedule_job_sandbox_key_retirement,
    )

    schedule_job_sandbox_key_retirement(job.id)
    HostedHarnessConversation.no_workspace_objects.filter(job=job).update(
        blocking_input=None, updated_at=now
    )
    if stale_parked_key:
        _remove(str(stale_parked_key))
