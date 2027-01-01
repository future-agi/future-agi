"""Record environment and suite versions from an authoring archive and move the defaults."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, TypedDict

from django.conf import settings
from django.db import transaction
from django.db.models import Max
from django.utils import timezone
from minio.error import S3Error

from simulate.models import (
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessStageOutput,
)
from simulate.models.harness_versioning import (
    ArchiveLayout,
    HashKind,
    VersionOrigin,
    VersionStatus,
)
from simulate.models.hosted_harness import MAX_SCENARIOS_PER_JOB
from simulate.services.harness_versioning import archives, diffs, hashing
from simulate.services.hosted_harness import HostedHarnessError

if TYPE_CHECKING:
    from simulate.services.harness_versioning.validation import Validation

logger = logging.getLogger(__name__)

CODE_SOURCE_KINDS = frozenset({"github", "archive", "remote"})
# Only a build proves its suite against its environment; edits carry older proofs.
PROVED_ORIGINS = frozenset({"authoring", "extend"})
# Saves where a person introduces scenarios; a dropped scenario's key is never reused.
USER_ORIGINS = frozenset({"chat", "manual"})
# The sandbox writes proof times on its own clock.
PROOF_CLOCK_SKEW = timedelta(minutes=2)
SCENARIO_COUNT_MAX = 32767
REMOVED_REASONS = {
    "manual": "removed by manual edit",
    "chat": "removed in chat",
    "extend": "removed when scenarios were added",
    "authoring": "removed when the environment was rebuilt",
    "nudge": "removed when the environment was updated",
}
SUITE_OUTPUT_KINDS = frozenset({"scenarios", "coverage"})
SEALED_MANIFEST = "environment-bundle/manifest.json"
# The pairs an environment was last defaulted to, so a roll back reuses their archive.
DEFAULT_PAIRS_KEPT = 20
# Not busy, but with nothing ready to move a default on.
UNREADY_STATES = frozenset(
    {HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED}
)
MOVABLE_PIECES = ("agent", "environment", "suite")
MEMBER_FIELDS = (
    "name",
    "instruction",
    "use_case",
    "branch",
    "tests",
    "folder",
    "persona",
    "coverage",
    "sub_goals",
    "keywords",
    "background_noise",
    "max_turns",
    "actors",
    # Who talked before the run, what starts it, the world's faults and the scenario's own actor limits: each
    # changes what a scenario tests, so an edit to one alone is a change.
    "pre_run",
    "history",
    "starts_with",
    "faults",
    "limits",
    # Where each requirement comes from, and the wrong behaviours its checks must fail: read by the lifecycle.
    "sources",
    "negative_controls",
    # A must-pass case gates its run's verdict.
    "must_pass",
    # Browser/desktop surface task specification (display + replay).
    "surface_task",
)


@dataclass(frozen=True)
class RecordedVersions:
    environment: HarnessEnvironmentVersion
    suite: HarnessSuiteVersion
    pair_key: str


@dataclass(frozen=True)
class Pieces:
    """An authoring tree split into its environment and suite archives, hashed."""

    environment_body: bytes
    suite_body: bytes
    environment_key: str
    suite_key: str
    environment_hash: str
    suite_hash: str
    contract: dict[str, Any]
    scenarios: list[dict[str, Any]]
    environment_documents: dict[str, Any]
    suite_documents: dict[str, Any]
    environment_fields: dict[str, Any]
    suite_fields: dict[str, Any]


def versioning_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_VERSIONING_ENABLED", False))


def actors_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_ACTORS_ENABLED", False))


def environment_head(job: HostedHarnessJob) -> HostedHarnessJob | None:
    """The environment a job belongs to, read fresh; ``None`` once it is deleted."""
    return (
        HostedHarnessJob.no_workspace_objects.filter(id=job.environment_id or job.id)
        .only("id", "environment_version_id", "suite_version_id")
        .first()
    )


def is_versioned(job: HostedHarnessJob) -> bool:
    """Whether this environment's archive writes go through versions, read fresh.

    An environment that has versions keeps them current whether or not the flag is on;
    the flag only decides whether an environment without versions starts getting them.
    """
    head = environment_head(job)
    return head is not None and head.environment_version_id is not None


def pins_runs(environment: HostedHarnessJob) -> bool:
    """Whether a new run of this environment is pinned to its default versions.

    Recording, exact key pairing and refusing a dropped or taken key apply whenever an
    environment has versions, flag or not; only pinning a run waits for the flag.
    """
    return (
        versioning_enabled()
        and environment.environment_version_id is not None
        and environment.suite_version_id is not None
    )


def release_digests(composition: Mapping[str, Any]) -> tuple[str, str]:
    """The digests of a composition's current environment release (its chain's tip)
    and suite release: the hashes of its release-backed versions."""
    return (
        str(composition["environment"][-1]["digest"]),
        str(composition["suite"]["digest"]),
    )


class DefaultPair(NamedTuple):
    """The environment and suite versions a lock of an environment freezes, as rows
    holding only their id, number and hash kind."""

    environment: HarnessEnvironmentVersion
    suite: HarnessSuiteVersion


def default_agent_version_id(job: HostedHarnessJob) -> uuid.UUID | None:
    """The agent version ``job`` runs: its pin, else, for one with a composition
    (released parts, or a Build from scratch environment an agent was connected onto),
    the version its binding was sealed for. Like its other defaults, that is read from
    its composition, never written as a pointer."""
    if job.agent_version_id is not None:
        return job.agent_version_id
    from simulate.services.harness_releases import composition_of

    binding = (composition_of(job) or {}).get("binding") or {}
    bound = (binding.get("agent") or {}).get("agent_version_id")
    return uuid.UUID(bound) if bound else None


def default_pair(job: HostedHarnessJob) -> DefaultPair | None:
    """The pair a lock of ``job`` freezes, or None when it has none yet.

    An authored environment's is its default pointers. An environment started from a
    prebuilt one never has those: it would turn on every authored flow that tests
    them. Its pair is the release-backed versions of its current releases, found by
    their digests, so there is no second pointer to drift.
    """
    from simulate.services.harness_releases import composition_of

    composition = composition_of(job)
    if composition is None:
        if job.environment_version_id is None or job.suite_version_id is None:
            return None
        environment = _light(HarnessEnvironmentVersion, id=job.environment_version_id)
        suite = _light(HarnessSuiteVersion, id=job.suite_version_id)
    else:
        environment_digest, suite_digest = release_digests(composition)
        environment = _light(
            HarnessEnvironmentVersion,
            job=job,
            hash=environment_digest,
            hash_kind=HashKind.RELEASE,
            status=VersionStatus.ACTIVE,
        )
        suite = _light(
            HarnessSuiteVersion,
            job=job,
            hash=suite_digest,
            hash_kind=HashKind.RELEASE,
            status=VersionStatus.ACTIVE,
        )
    if environment is None or suite is None:
        return None
    return DefaultPair(environment, suite)


def _light(model: Any, **lookup: Any) -> Any:
    return (
        model.no_workspace_objects.filter(deleted=False, **lookup)
        .only("id", "version_number", "hash_kind")
        .first()
    )


def _json(files: Mapping[str, bytes], path: str) -> Any:
    body = files.get(path)
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return None


def _provider_agent(payload: Mapping[str, Any]) -> bool:
    """A hosted or phone agent's prompt belongs to the agent, not the environment."""
    source = payload.get("source") or {}
    return str(source.get("kind") or "") not in CODE_SOURCE_KINDS


def _sub_goals(files: Mapping[str, bytes]) -> list[dict[str, Any]]:
    value = _json(files, "sub_goals.json")
    if isinstance(value, dict):
        value = value.get("sub_goals")
    return [goal for goal in value or [] if isinstance(goal, dict) and goal.get("name")]


class DroppedRecord(TypedDict):
    """A scenario a rebuild dropped, as the suite version keeps it."""

    name: str
    # As the harness wrote them: names by kind (tools, sub-goals).
    capabilities: dict[str, list[str]]
    missing: dict[str, list[str]]
    agent_version: str
    reason: str
    last_suite_version: str
    restore_failed: str
    content_digest: str


def dropped_documents(suite: Mapping[str, bytes]) -> dict[str, DroppedRecord]:
    """Each scenario a rebuild dropped for a removed capability, by key: what it needed, what was
    gone, the agent version, the reason and the last suite version that held it. Its last content
    stays in the archive; a digest of it tells two records apart."""
    from simulate.services.canonical_json import canonical_digest

    body = _json(suite, "dropped.json")
    held = body.get("scenarios") if isinstance(body, dict) else None
    if not isinstance(held, dict):
        return {}
    found: dict[str, DroppedRecord] = {}
    for key, record in held.items():
        if not isinstance(record, dict):
            continue
        found[str(key)] = DroppedRecord(
            name=str(record.get("name") or key),
            capabilities=record.get("capabilities") or {},
            missing=record.get("missing") or {},
            agent_version=str(record.get("agent_version") or ""),
            reason=str(record.get("reason") or ""),
            last_suite_version=str(record.get("last_suite_version") or ""),
            restore_failed=str(record.get("restore_failed") or ""),
            content_digest=canonical_digest(record.get("content") or {}),
        )
    return found


def suite_documents(suite: Mapping[str, bytes]) -> list[dict[str, Any]]:
    """The suite's scenarios, from its index or else from each folder's document."""
    listed = _json(suite, "scenarios.json")
    if isinstance(listed, list):
        return [one for one in listed if isinstance(one, dict)]
    found: list[dict[str, Any]] = []
    for path in sorted(suite):
        parts = path.split("/")
        if len(parts) == 3 and parts[2] == "scenario.json":
            document = _json(suite, path)
            if isinstance(document, dict):
                found.append({"scenario_key": parts[1], **document})
    return found


def _file_digests(environment: Mapping[str, bytes]) -> dict[str, str]:
    return {
        path: archives.sha256_hex(data)
        for path, data in environment.items()
        if not hashing.is_environment_unhashed(path)
    }


def _source_documents(environment: Mapping[str, bytes]) -> dict[str, Any] | None:
    manifest = _json(environment, "sources/manifest.json")
    if not isinstance(manifest, dict):
        return None
    sources = [
        {
            "source_id": source["source_id"],
            "purpose": source["purpose"],
        }
        for source in manifest.get("sources") or []
        if isinstance(source, dict)
        and isinstance(source.get("source_id"), str)
        and isinstance(source.get("purpose"), str)
    ]
    return {
        "schema_version": manifest.get("schema_version"),
        "snapshot_digest": manifest.get("snapshot_digest"),
        "source_count": len(sources),
        "sources": sources,
        "tested_agent_projection_sha256": manifest.get(
            "tested_agent_projection_sha256"
        ),
        "validation_status": manifest.get("validation_status"),
    }


def _stage_outputs(pair_body: bytes) -> list[dict[str, Any]]:
    from simulate.services.hosted_harness_gateway import (
        authoring_stage_outputs_from_archive,
    )

    return authoring_stage_outputs_from_archive(pair_body)


def run_contract(
    job: HostedHarnessJob,
    split: archives.SplitArchive,
    *,
    built: bool,
    full_build: bool = True,
) -> dict[str, Any]:
    """The contract a version runs with, as its readers show it; recorded beside the authored one, which diffs
    compare.

    A build can amend the authored contract while it builds (a tool served from the agent's tools service instead
    of imported, say) and seals the amended one, so a version a full build sealed from this tree has the sealed
    contract. A save (``full_build`` False) reseals, and any other version records, the author's entries again, so
    each tool it did not change is reached as the default version runs it, recorded here so a later read stops at
    this version instead of walking back through its ancestry.
    """
    from simulate.selectors.environment_documents import (
        reach_as_built,
        version_contract,
    )

    default = job.environment_version
    authored = _json(split.environment, "contract.json")
    authored = authored if isinstance(authored, dict) else {}
    sealed = _json(split.sealed, archives.SEALED_CONTRACT) if built else None
    if isinstance(sealed, dict) and sealed:
        return sealed if full_build else reach_as_built(job, sealed, authored, default)
    if default is not None and default.contract_hash_raw == hashing.contract_hash_raw(
        split.environment
    ):
        inherited = version_contract(job)
        if inherited:
            return inherited
    return reach_as_built(job, authored, authored, default)


def prepare_pieces(
    job: HostedHarnessJob,
    split: archives.SplitArchive,
    *,
    outputs: list[dict[str, Any]],
    authoring_revision: str,
    built: bool = False,
    full_build: bool = True,
) -> Pieces:
    """Pack, key and hash both pieces and their readable documents; stores nothing. ``built``: the archive's sealed
    bundle was sealed from this tree, by a full build unless ``full_build`` is False (a save's reseal)."""
    payload = job.payload or {}
    connector = str((payload.get("agent") or {}).get("connector") or "")
    environment_body = archives.pack_archive(split.environment)
    suite_body = archives.pack_archive(split.suite)
    environment_key = archives.environment_key(
        job.organization_id, job.id, environment_body
    )
    suite_key = archives.suite_key(job.organization_id, job.id, suite_body)
    contract = _json(split.environment, "contract.json") or {}
    from simulate.selectors.environment_documents import RUN_CONTRACT_VERSION

    runs_with = run_contract(job, split, built=built, full_build=full_build)
    sub_goals = _sub_goals(split.environment)
    scenarios = suite_documents(split.suite)
    environment_documents = {
        "contract": contract,
        # Only where it differs from the authored contract, so a version's diff still compares authored ones.
        **(
            {"run_contract": runs_with, "run_contract_version": RUN_CONTRACT_VERSION}
            if runs_with != contract
            else {}
        ),
        "sub_goals": sub_goals,
        "sub_goal_digests": hashing.sub_goal_digests(sub_goals),
        "actor_digests": hashing.actor_digests(split.environment),
        "actor_names": hashing.actor_names(split.environment),
        "file_digests": _file_digests(split.environment),
        "stage_outputs": [
            one for one in outputs if one.get("kind") not in SUITE_OUTPUT_KINDS
        ],
        "authoring_revisions": [authoring_revision],
    }
    manifest = _json(split.sealed, SEALED_MANIFEST) or {}
    uploaded = bool(
        built
        and (payload.get("metadata") or {}).get("provided_bundle")
        and manifest.get("digest") == job.bundle_digest
    )
    from django.utils.dateparse import parse_datetime

    manifest_metadata = manifest.get("metadata")
    stamp = (
        manifest_metadata.get("built_at")
        if uploaded and isinstance(manifest_metadata, dict)
        else None
    )
    try:
        built_at = parse_datetime(stamp) if isinstance(stamp, str) else None
    except ValueError:
        built_at = None
    environment_documents["bundle_provenance"] = {
        "source_kind": "bundle" if uploaded else "platform",
        "bundle_digest": manifest.get("digest") if built else None,
        "built_at": stamp if built_at else None,
    }
    source_documents = _source_documents(split.environment)
    if source_documents is not None:
        environment_documents["sources"] = source_documents
    dropped = dropped_documents(split.suite)
    suite_documents_ = {
        "scenarios": scenarios,
        **({"dropped": dropped} if dropped else {}),
        "coverage": _json(split.suite, "coverage.json"),
        "stage_outputs": [
            one for one in outputs if one.get("kind") in SUITE_OUTPUT_KINDS
        ],
        "authoring_revisions": [authoring_revision],
    }
    return Pieces(
        environment_body=environment_body,
        suite_body=suite_body,
        environment_key=environment_key,
        suite_key=suite_key,
        environment_hash=hashing.environment_hash(
            split.environment, provider_agent=_provider_agent(payload)
        ),
        suite_hash=hashing.suite_hash(split.suite),
        contract=contract,
        scenarios=scenarios,
        environment_documents=environment_documents,
        suite_documents=suite_documents_,
        environment_fields={
            "archive_object_key": environment_key,
            "archive_layout": ArchiveLayout.SPLIT,
            "archive_sha256": archives.sha256_hex(environment_body),
            "archive_size": len(environment_body),
            "documents": environment_documents,
            "contract_hash_raw": hashing.contract_hash_raw(split.environment),
            "world_ir_hash": hashing.world_ir_hash(split.environment),
        },
        suite_fields={
            "archive_object_key": suite_key,
            "archive_layout": ArchiveLayout.SPLIT,
            "archive_sha256": archives.sha256_hex(suite_body),
            "archive_size": len(suite_body),
            "documents": suite_documents_,
            "certify_hash": hashing.suite_certify_hash(
                split.suite, keep_overlay=connector == "retell_chat"
            ),
        },
    )


def _sealed(
    job: HostedHarnessJob, split: archives.SplitArchive, metadata: Mapping[str, Any]
) -> dict[str, bytes]:
    """The archive's own sealed bundle, or the copy kept from an earlier one.

    Runs replay ``environment-bundle/`` from the pair, so a pair without it cannot run.
    Only a copy kept for this job is read.
    """
    if SEALED_MANIFEST in split.sealed:
        return dict(split.sealed)
    key = archives.own_sealed_key(job, metadata)
    previous = archives.read_archive(archives.get_archive(key)) if key else {}
    return {**previous, **split.sealed}


def next_number(model: Any, job: HostedHarnessJob) -> int:
    # The base manager: no workspace or soft-delete filter may hide a used number.
    highest = model._base_manager.filter(job=job).aggregate(top=Max("version_number"))
    return int(highest["top"] or 0) + 1


def _land(
    model: Any,
    job: HostedHarnessJob,
    *,
    hash: str,
    values: dict[str, Any],
    hash_kind: str = HashKind.TREE_V1,
) -> tuple[Any, bool]:
    """An active version with this hash: the existing one, or a new one numbered next."""
    # The base manager, so historical models in a migration work too.
    found = model._base_manager.filter(
        deleted=False,
        job=job,
        hash=hash,
        hash_kind=hash_kind,
        status=VersionStatus.ACTIVE,
    )
    existing = found.order_by("-version_number").first()
    if existing is not None:
        return existing, False
    created = model._base_manager.create(
        job=job,
        organization_id=job.organization_id,
        workspace_id=job.workspace_id,
        status=VersionStatus.ACTIVE,
        version_number=next_number(model, job),
        hash=hash,
        hash_kind=hash_kind,
        **values,
    )
    return created, True


def recorded_revisions(version: Any) -> list[str]:
    """The authoring revisions a version was recorded from."""
    return [
        str(one)
        for one in (version.documents or {}).get("authoring_revisions") or []
        if one
    ]


def _note_pair(pair: Any, *versions: Any) -> None:
    """A pair composed from these versions stands for them too. A version recording
    none is left alone: its first revision names the build that certified it. A
    label the backfill found unverified is not recorded either."""
    from simulate.services.harness_versioning.backfill import unverified_revisions

    for version in versions:
        if recorded_revisions(version) and pair.revision not in {
            label for label, _key in unverified_revisions(version)
        }:
            note_revision(version, pair.revision)


def note_revision(version: Any, revision: str) -> None:
    """Remember that a reused version also stands for this authoring revision."""
    if not revision or revision in recorded_revisions(version):
        return
    documents = dict(version.documents or {})
    documents["authoring_revisions"] = [*recorded_revisions(version), revision]
    version.documents = documents
    version.save(update_fields=["documents", "updated_at"])


def _refuse_retired_keys(
    job: HostedHarnessJob, documents: list[dict[str, Any]]
) -> None:
    """A scenario a person adds may not take the key of one that was dropped.

    Only keys new to the environment's default suite are checked, compared as
    normalised tokens, so a scenario the default already holds is never refused.
    """
    from simulate.services.harness_starting_records import scenario_token

    # Archiving changes no draft, so the default suite can still hold an archived case: an edit
    # that carries it is not adding it.
    held = {
        scenario_token(key)
        for key in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=job.suite_version_id
        ).values_list("scenario_key", flat=True)
    }
    archived = archived_keys(
        job,
        [
            doc
            for doc in documents
            if scenario_token(doc.get("scenario_key")) not in held
        ],
    )
    if archived:
        raise HostedHarnessError(
            "scenario_key_archived",
            ", ".join(archived)
            + (" is" if len(archived) == 1 else " are")
            + " archived; restore it instead of adding a new scenario with its key",
            status_code=422,
        )
    retired = retired_keys(job, documents)
    if retired:
        raise HostedHarnessError(
            "scenario_key_retired",
            ", ".join(retired)
            + (" was" if len(retired) == 1 else " were")
            + " removed earlier and can't be reused; give the scenario a new name",
            status_code=422,
        )


def retired_keys(job: HostedHarnessJob, documents: list[dict[str, Any]]) -> list[str]:
    """The dropped scenarios' keys that documents new to the default suite reuse; a removed scenario restored under
    its own key (`restored_from`) reuses its key by right."""
    from simulate.services.harness_scenarios import restores_own_key
    from simulate.services.harness_starting_records import scenario_token

    keys = {
        scenario_token(doc.get("scenario_key"))
        for doc in documents
        if str(doc.get("scenario_key") or "").strip() and not restores_own_key(doc)
    } - {""}
    if job.suite_version_id is not None:
        keys -= {
            scenario_token(key)
            for key in HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=job.suite_version_id
            ).values_list("scenario_key", flat=True)
        }
        # A member paired by name carries its row's key; its document keeps its own.
        documents_ = (
            HarnessSuiteVersion._base_manager.filter(id=job.suite_version_id)
            .values_list("documents", flat=True)
            .first()
        )
        scenarios = (
            documents_.get("scenarios") if isinstance(documents_, dict) else None
        )
        keys -= {
            scenario_token(doc.get("scenario_key"))
            for doc in scenarios or []
            if isinstance(doc, dict)
        }
    if not keys:
        return []
    deleted_rows = list(
        HostedHarnessScenario._base_manager.filter(job=job, deleted=True).values_list(
            "id", "scenario_key"
        )
    )
    matching = [
        (row_id, key) for row_id, key in deleted_rows if scenario_token(key) in keys
    ]
    if not matching:
        return []
    matching_ids = [row_id for row_id, _key in matching]
    evidence_check_ids = set(
        HarnessSuiteMember.no_workspace_objects.filter(
            scenario_id__in=matching_ids,
            suite_version__origin=VersionOrigin.EVIDENCE_CHECK,
        ).values_list("scenario_id", flat=True)
    )
    if evidence_check_ids:
        published_ids = set(
            HarnessSuiteMember.no_workspace_objects.filter(
                scenario_id__in=evidence_check_ids,
            )
            .exclude(suite_version__origin=VersionOrigin.EVIDENCE_CHECK)
            .values_list("scenario_id", flat=True)
        )
        private_only_ids = evidence_check_ids - published_ids
    else:
        private_only_ids = set()
    return sorted(key for row_id, key in matching if row_id not in private_only_ids)


def archived_keys(job: HostedHarnessJob, documents: list[dict[str, Any]]) -> list[str]:
    """Archived scenarios' keys that documents new to the default suite reuse."""
    from simulate.services.harness_starting_records import scenario_token

    keys = {
        scenario_token(doc.get("scenario_key"))
        for doc in documents
        if str(doc.get("scenario_key") or "").strip()
    }
    keys -= {""}
    if not keys:
        return []
    return sorted(
        key
        for key in HostedHarnessScenario._base_manager.filter(
            job=job, deleted=False, archived_at__isnull=False
        ).values_list("scenario_key", flat=True)
        if scenario_token(key) in keys
    )


def _refuse_taken_keys(job: HostedHarnessJob, documents: list[dict[str, Any]]) -> None:
    """A scenario a person adds may not take the key of a row another scenario holds.

    A backfill may have paired a scenario with a row keyed differently; that row stays
    with its scenario, so its key is not free for a new one.
    """
    taken = taken_keys(job, documents)
    if taken:
        raise HostedHarnessError(
            "scenario_key_taken",
            ", ".join(taken)
            + (" is" if len(taken) == 1 else " are")
            + " already used by another scenario; give the scenario a new name",
            status_code=422,
        )


def taken_keys(job: HostedHarnessJob, documents: list[dict[str, Any]]) -> list[str]:
    """The keys of rows other scenarios hold that the documents ask for."""
    from simulate.services.harness_scenarios import _default_member_rows
    from simulate.services.harness_starting_records import scenario_token

    if job.suite_version_id is None:
        return []
    paired = _default_member_rows(
        job, list(HostedHarnessScenario.all_objects.filter(job=job))
    )
    held = {
        token: row.scenario_key
        for key_token, row in paired.items()
        if (token := scenario_token(row.scenario_key)) != key_token
    }
    return sorted(
        {
            held[token]
            for doc in documents
            if (token := scenario_token(doc.get("scenario_key"))) in held
            and token not in paired
        }
    )


def member_rows(
    job: HostedHarnessJob, documents: list[dict[str, Any]]
) -> list[tuple[HostedHarnessScenario, dict[str, Any]]]:
    from simulate.services.harness_scenarios import pair_scenarios

    # The rows indexing wrote each document to, so members never pair differently.
    return pair_scenarios(job, documents, prune=True, exact=True)


def _proved_at(proof: Mapping[str, Any]) -> datetime | None:
    """When a proof was made; a time without a zone is the sandbox's UTC."""
    try:
        value = datetime.fromisoformat(str(proof.get("proved_at") or ""))
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


# Fields a scenario only has when it uses them; empty is the same as absent, so a member stored before they were kept
# compares equal to the same scenario now.
OPTIONAL_MEMBER_FIELDS = (
    "pre_run",
    "history",
    "starts_with",
    "faults",
    "limits",
    "sources",
    "negative_controls",
    "must_pass",
    "surface_task",
)


def _member_content(document: Mapping[str, Any]) -> dict[str, Any]:
    return {
        field: document[field]
        for field in MEMBER_FIELDS
        if field in document
        and not (field in OPTIONAL_MEMBER_FIELDS and not document[field])
    }


def add_members(
    suite_version: HarnessSuiteVersion,
    paired: list[tuple[HostedHarnessScenario, dict[str, Any]]],
) -> None:
    from simulate.services.harness_scenario_batches import record_suite_version_batches

    HarnessSuiteMember.no_workspace_objects.bulk_create(
        [
            HarnessSuiteMember(
                suite_version=suite_version,
                scenario=row,
                scenario_key=row.scenario_key,
                number=row.number,
                content=_member_content(document),
            )
            for row, document in paired
        ]
    )
    record_suite_version_batches(
        suite_version=suite_version,
        paired_rows=[row for row, _ in paired],
    )


def suite_cases(
    suite_version: HarnessSuiteVersion, keys: Iterable[str] | None = None
) -> list[tuple[str, Any, Any]]:
    """Each case of a suite version as ``(key, scenario row id, content)``; given ``keys``, only those cases
    are read, so one case of a large suite never loads the rest.

    A candidate is paired with identity rows only when Save promotes it, so until then its cases are its own
    documents, under the keys that pairing will give them and with no row. Writes nothing.
    """
    wanted = None if keys is None else set(keys)
    rows = HarnessSuiteMember.no_workspace_objects.filter(suite_version=suite_version)
    members = list(
        (rows if wanted is None else rows.filter(scenario_key__in=wanted)).values_list(
            "scenario_key", "scenario_id", "content"
        )
    )
    if members or suite_version.status != VersionStatus.CANDIDATE:
        return members
    if wanted is not None and rows.exists():
        # A candidate that has members keeps them, even when none is one of these keys.
        return members
    from simulate.services.harness_scenarios import plan_pairs

    documents = [
        dict(one)
        for one in (suite_version.documents or {}).get("scenarios") or []
        if isinstance(one, Mapping)
    ]
    return [
        (planned.key, None, _member_content(planned.doc))
        for planned in plan_pairs(suite_version.job, documents, exact=True)
        if wanted is None or planned.key in wanted
    ]


def with_actor_digests(
    version: HarnessEnvironmentVersion, documents: Mapping[str, Any]
) -> dict[str, Any]:
    """A version's documents with its actor digests. A version saved before they were recorded has its cast read
    from its own files, so an actor it already had never reads as added."""
    documents = dict(documents or {})
    if (
        "actor_digests" not in documents or "actor_names" not in documents
    ) and version.archive_object_key:
        try:
            files = archives.read_archive(
                archives.get_archive(version.archive_object_key)
            )
        except (S3Error, HostedHarnessError):
            # Its files are gone or unreadable: its cast is unknown, as before.
            return documents
        documents.setdefault("actor_digests", hashing.actor_digests(files))
        documents["actor_names"] = hashing.actor_names(files)
    return documents


def environment_change(
    base: HarnessEnvironmentVersion | None,
    contract: Any,
    documents: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """The environment documents' diff against ``base``, and its summary."""
    diff = None
    if base is not None:
        previous = with_actor_digests(base, base.documents)
        diff = diffs.environment_diff(
            previous_contract=previous.get("contract"),
            contract=contract,
            previous_sub_goals=previous.get("sub_goal_digests") or {},
            sub_goals=documents.get("sub_goal_digests") or {},
            previous_files=previous.get("file_digests"),
            files=documents.get("file_digests") or {},
            previous_actors=previous.get("actor_digests"),
            actors=documents.get("actor_digests"),
            previous_actor_names=previous.get("actor_names"),
            actor_names=documents.get("actor_names"),
        )
    return diff, diffs.summarize_environment(diff)


def suite_change(
    base: HarnessSuiteVersion | None,
    scenarios: list[dict[str, Any]],
    origin: str,
    dropped: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """The scenarios' diff against ``base``, and its summary. ``dropped`` is the new suite's
    ``documents.dropped``: a scenario it records was removed for that reason, and one ``base``
    recorded that is back was restored."""
    diff = None
    if base is not None:
        diff = diffs.suite_diff(
            (base.documents or {}).get("scenarios") or [],
            scenarios,
            removed_reason=REMOVED_REASONS.get(origin, "removed"),
            dropped=dropped,
            was_dropped=(base.documents or {}).get("dropped"),
        )
    return diff, diffs.summarize_suite(diff)


def proof_passes(entry: object) -> bool:
    """Whether a saved proof counts as proved: only a format-2 proof that ran says so. An older entry's `holds` was
    never a proof of the checks (its case reads Kept as written)."""
    return (
        isinstance(entry, Mapping)
        and entry.get("format") == 2
        and entry.get("proved") is True
    )


def _validation_status(proofs: Mapping[str, Any], keys: list[str]) -> str:
    holding = [key for key in keys if proof_passes(proofs.get(key))]
    if keys and len(holding) == len(keys):
        return HarnessSuiteValidation.Status.PASSED
    if holding:
        return HarnessSuiteValidation.Status.PARTIAL
    return HarnessSuiteValidation.Status.FAILED


LegacyVerdict = Literal["entry", "certified", "decided", "none"]


def legacy_verdict(entry: object, certified: bool) -> LegacyVerdict:
    """What a legacy pair's record says about one key, the one rule for it: validated by its entry (`entry`: an
    older proof that held, or a mark an unreached re-proof kept), validated by the pair's certification with no proof
    of its own (`certified`: none, or one the validation never reached), ended by a format-2 proof that ran
    (`decided`, whatever it found), or not validated (`none`)."""
    if not isinstance(entry, Mapping):
        return "certified" if certified else "none"
    if entry.get("legacy_validated") is True:
        return "entry"
    incomplete = entry.get("blocked_reason") == "validation_incomplete"
    if entry.get("format") == 2 and not incomplete:
        return "decided"
    if entry.get("format") != 2 and entry.get("holds") is True:
        return "entry"
    return "certified" if certified and incomplete else "none"


def _legacy_validated(entry: object, certified: bool) -> bool:
    """Whether a legacy pair validated this key before a format-2 proof."""
    return legacy_verdict(entry, certified) in ("entry", "certified")


# On a proof entry: each other agent version's latest entry of the case, by agent version id, oldest first.
OTHER_AGENTS = "other_agents"
# How many other agent versions' entries a case keeps beside the default's; the oldest go first.
OTHER_AGENTS_KEPT = 3


def other_agents(
    previous: object, made_with: Mapping[str, str], *, default: object = None
) -> dict[str, dict[str, Any]]:
    """The case's entries made with other agent versions, the one being replaced included, so moving the default
    back to a version that proved the case reads that version's own proof. The ``default`` agent version's entry is
    always kept, and at most the newest `OTHER_AGENTS_KEPT` others."""
    if not isinstance(previous, dict) or not made_with:
        return {}
    agent = made_with["agent_version_id"]
    kept = {
        key: one
        for key, one in (previous.get(OTHER_AGENTS) or {}).items()
        if key != agent and isinstance(one, dict)
    }
    earlier = previous.get("agent_version_id")
    if earlier and str(earlier) != agent:
        kept.pop(str(earlier), None)
        kept[str(earlier)] = {
            key: one for key, one in previous.items() if key != OTHER_AGENTS
        }
    others = [key for key in kept if key != str(default)]
    for key in others[: max(len(others) - OTHER_AGENTS_KEPT, 0)]:
        del kept[key]
    return {OTHER_AGENTS: kept} if kept else {}


class ResolvedSources(NamedTuple):
    """One case's file sources, resolved: those it cited, and each file's result."""

    cited: list[Any]
    results: list[Any]


def _incoming_proofs(
    members: list[tuple[str, Any, Any]], proofs: Mapping[str, Any]
) -> dict[str, dict[str, Any]]:
    """The proofs of these cases, under the cases' own keys."""
    from simulate.services.harness_starting_records import scenario_token

    by_token = {scenario_token(key): key for key, _, _ in members}
    return {
        by_token[scenario_token(key)]: value
        for key, value in proofs.items()
        if isinstance(value, dict) and scenario_token(key) in by_token
    }


def _sources_citing_files(content: object) -> list[Any] | None:
    """A case's sources when at least one is a file, else ``None``."""
    sources = content.get("sources") if isinstance(content, Mapping) else None
    if isinstance(sources, list) and any(
        isinstance(one, Mapping) and one.get("kind") == "file" for one in sources
    ):
        return sources
    return None


def resolve_file_sources(
    suite_version: HarnessSuiteVersion,
    environment_version: HarnessEnvironmentVersion,
    proofs: Mapping[str, Any],
) -> dict[str, ResolvedSources]:
    """Resolve each member's file sources ahead of `record_proofs`, for a caller that
    records under a lock: a file its proof has no digest for is read from the
    environment's stored archive, and no lock may wait for that. Writes nothing."""
    from simulate.services.harness_scenario_sources import stored_file_results

    members = suite_cases(suite_version)
    incoming = _incoming_proofs(members, proofs)
    resolved: dict[str, ResolvedSources] = {}
    for key, scenario_id, content in members:
        sources = _sources_citing_files(content)
        if scenario_id is None or sources is None:
            continue
        results = stored_file_results(
            sources,
            archive_key=environment_version.archive_object_key,
            proof_sources=incoming.get(key, {}).get("sources") or [],
        )
        resolved[key] = ResolvedSources(cited=sources, results=results)
    return resolved


def record_proofs(
    suite_version: HarnessSuiteVersion,
    environment_version: HarnessEnvironmentVersion,
    proofs: object,
    job: HostedHarnessJob | None,
    *,
    resolved_sources: Mapping[str, ResolvedSources] | None = None,
) -> HarnessSuiteValidation | None:
    """Record a validation's proofs of this pair, replacing earlier entries key by key.

    A certification proves every member, so there is no origin or session-time filter. Locked,
    because a prove-only and a with-certify job can finish on one pair. An incoming
    ``validation_incomplete`` entry never replaces an existing one: the case was not reached.
    Given ``resolved_sources`` (`resolve_file_sources`), no stored file is read here.
    """
    if not isinstance(proofs, dict):
        return None
    members = suite_cases(suite_version)
    incoming = _incoming_proofs(members, proofs)
    with transaction.atomic():
        validation, _ = HarnessSuiteValidation.no_workspace_objects.get_or_create(
            suite_version=suite_version,
            environment_version=environment_version,
            defaults={
                "status": HarnessSuiteValidation.Status.FAILED,
                "proofs": {},
                "job": job,
                "proved_at": timezone.now(),
            },
        )
        validation = (
            HarnessSuiteValidation.no_workspace_objects.select_for_update().get(
                id=validation.id
            )
        )
        merged = (
            dict(validation.proofs or {}) if isinstance(validation.proofs, dict) else {}
        )
        certified = suite_version.lifecycle_legacy and (
            HarnessAssembledBundle._base_manager.filter(
                suite_version_id=suite_version.id,
                environment_version_id=environment_version.id,
                state=HarnessAssembledBundle.State.READY,
            ).exists()
        )
        made_with = (
            {
                "agent_version_id": str(job.agent_version_id),
                "job_id": str(job.id),
            }
            if job is not None and job.agent_version_id
            else {}
        )
        # A validation job's environment holds the default; a save records on the environment itself.
        default_agent = (
            HostedHarnessJob.no_workspace_objects.filter(id=job.environment_id)
            .values_list("agent_version_id", flat=True)
            .first()
            if job is not None and job.environment_id
            else getattr(job, "agent_version_id", None)
        )
        for key, entry in incoming.items():
            if entry.get("blocked_reason") == "validation_incomplete" and key in merged:
                continue
            # Each entry keeps the agent version it was proved with: a partial validation by
            # another agent version replaces only its own keys, and keeps the entry it replaces.
            entry = {
                **entry,
                **made_with,
                **other_agents(merged.get(key), made_with, default=default_agent),
            }
            if (
                suite_version.lifecycle_legacy
                and entry.get("blocked_reason") == "validation_incomplete"
                and _legacy_validated(merged.get(key), certified)
            ):
                # The case was not reached: it keeps the fact that legacy validated it on this pair
                # (the lifecycle reads it as legacy validated). A re-proof that ran and failed ends it.
                entry = {**entry, "legacy_validated": True}
            merged[key] = entry
        validation.proofs = merged
        validation.status = _validation_status(merged, [key for key, _, _ in members])
        validation.job = job
        validation.proved_at = timezone.now()
        validation.save(
            update_fields=["proofs", "status", "job", "proved_at", "updated_at"]
        )
    _store_file_sources(
        suite_version,
        environment_version,
        members,
        incoming,
        resolved=resolved_sources,
    )
    from simulate.services.harness_readiness.release import record_proof_release_checks

    record_proof_release_checks(environment_version)
    return validation


def _store_file_sources(
    suite_version: HarnessSuiteVersion,
    environment_version: HarnessEnvironmentVersion,
    members: list[tuple[str, Any, Any]],
    incoming: Mapping[str, Any],
    *,
    resolved: Mapping[str, ResolvedSources] | None = None,
) -> None:
    """Resolve each member's file sources once and keep the result on its scenario row.
    ``resolved`` holds the ones the caller resolved already."""
    from simulate.services.harness_scenario_sources import stored_file_results

    # Where the caller resolved them, a case that cites other sources since then reads
    # as not checked yet: its files are not read under the caller's locks.
    archive_key = environment_version.archive_object_key if resolved is None else None
    for key, scenario_id, content in members:
        sources = _sources_citing_files(content)
        if scenario_id is None or sources is None:
            continue
        known = resolved.get(key) if resolved is not None else None
        if known is not None and known.cited == sources:
            results = known.results
        else:
            results = stored_file_results(
                sources,
                archive_key=archive_key,
                proof_sources=incoming.get(key, {}).get("sources") or [],
            )
        HostedHarnessScenario.no_workspace_objects.filter(id=scenario_id).update(
            sources=[
                dict(one)
                for one in sources
                if isinstance(one, Mapping) and one.get("kind") != "file"
            ]
            + results
        )


def _carried_proofs(
    environment_version: HarnessEnvironmentVersion,
    paired: list[tuple[HostedHarnessScenario, dict[str, Any]]],
) -> dict[str, Any]:
    """Earlier proofs against this environment version for scenarios that did not change: each case's newest proof
    made on the same content, whichever suite version made it.

    An extend proves only its new scenarios, and a validated candidate only its changed ones; the others keep the
    proofs they already have.
    """

    from simulate.constants.harness_environment import NON_BEHAVIOURAL_SCENARIO_FIELDS

    def proved(content: Mapping[str, Any]) -> dict[str, Any]:
        # Rename, grounding citations, and must_pass gating do not alter what the proof checked.
        return {
            field: value
            for field, value in content.items()
            if field not in NON_BEHAVIOURAL_SCENARIO_FIELDS
        }

    wanted = {
        row.scenario_key: proved(_member_content(document)) for row, document in paired
    }
    carried: dict[str, Any] = {}
    for previous in HarnessSuiteValidation.no_workspace_objects.filter(
        environment_version=environment_version
    ).order_by("-proved_at"):
        if not isinstance(previous.proofs, dict):
            continue
        open_keys = [
            key for key in wanted if key not in carried and key in previous.proofs
        ]
        if not open_keys:
            continue
        contents = {
            member.scenario_key: proved(member.content or {})
            for member in HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=previous.suite_version_id, scenario_key__in=open_keys
            )
        }
        for key in open_keys:
            proof = previous.proofs[key]
            # A case a validation never reached keeps looking for an older proof that did.
            reached = isinstance(proof, dict) and (
                proof.get("blocked_reason") != "validation_incomplete"
                or proof.get("legacy_validated") is True
            )
            if reached and contents.get(key) == wanted[key]:
                carried[key] = proof
        if len(carried) == len(wanted):
            break
    return carried


def control_ran(control: Mapping[str, Any]) -> bool:
    """Whether a negative control ran. ALK writes `ran`; a proof saved before it did ran the control exactly when it
    recorded a verdict (`failed` true or false), never when it left `failed` empty."""
    if "ran" in control:
        return control["ran"] is True
    return control.get("failed") is not None


def build_proofs(suite: Mapping[str, bytes]) -> dict[str, Any]:
    """A build's proofs of its cases, case by case the newer of two: the one its certify made on the sealed runtime
    (`scenario-proofs.json`, live where a running service served a step) and the one its authoring made offline
    (`proofs.json`). The live one wins when their times are equal or either has none."""
    offline = _json(suite, "proofs.json")
    live = _json(suite, "scenario-proofs.json")
    offline = offline if isinstance(offline, dict) else {}
    live = live if isinstance(live, dict) else {}
    merged = dict(offline)
    for key, entry in live.items():
        earlier = offline.get(key)
        made, other = (
            _proved_at(entry) if isinstance(entry, Mapping) else None,
            _proved_at(earlier) if isinstance(earlier, Mapping) else None,
        )
        if made is None or other is None or made >= other:
            merged[key] = entry
    return merged


def _validation(
    suite_version: HarnessSuiteVersion,
    environment_version: HarnessEnvironmentVersion,
    proofs: object,
    paired: list[tuple[HostedHarnessScenario, dict[str, Any]]],
    job: HostedHarnessJob,
    proved_since: datetime,
) -> None:
    """Record the build's proofs of this suite against this environment.

    Only proofs made in this session count: the proofs file travels with the suite, so
    older entries were made against other content. A proof without a time is ignored.
    Unchanged scenarios keep their earlier proofs against the same environment version.
    """
    # TODO: require each proof's environment_hash once ALK writes it.
    if not isinstance(proofs, dict) or not paired:
        return
    from simulate.services.harness_starting_records import scenario_token

    cutoff = proved_since - PROOF_CLOCK_SKEW
    by_token = {
        scenario_token(key): value
        for key, value in proofs.items()
        if isinstance(value, dict)
        and (proved := _proved_at(value)) is not None
        and proved >= cutoff
    }
    if proofs and not by_token:
        logger.warning(
            "every proof predates this session job=%s proofs=%s since=%s",
            job.id,
            len(proofs),
            proved_since.isoformat(),
        )
    kept: dict[str, Any] = _carried_proofs(environment_version, paired)
    for row, document in paired:
        proof = by_token.get(scenario_token(row.scenario_key)) or by_token.get(
            scenario_token(document.get("scenario_key"))
        )
        if proof is not None:
            kept[row.scenario_key] = proof
    if not kept:
        return
    keys = [row.scenario_key for row, _ in paired]
    status = _validation_status(kept, keys)
    HarnessSuiteValidation.no_workspace_objects.update_or_create(
        suite_version=suite_version,
        environment_version=environment_version,
        defaults={
            "status": status,
            "proofs": kept,
            "job": job,
            "proved_at": timezone.now(),
        },
    )


def record_authoring(
    job: HostedHarnessJob,
    body: bytes,
    *,
    origin: str,
    user: Any = None,
    expected_pair_key: str | None = None,
    proved_since: datetime | None = None,
    prepare_payload: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    consumes_extend_marker: bool = False,
) -> RecordedVersions | None:
    """Version an environment head's authoring archive and make it the default pair.

    Unchanged pieces reuse their active version. Run jobs, and environments without
    versions while versioning is off, are left to the legacy single archive. An environment
    that already has versions is always recorded; whether it has them is read fresh, since
    a backfill can land while a caller holds an old copy of the job.
    ``expected_pair_key`` is the pair an edit was made against; a newer default refuses
    the edit instead of losing it. ``proved_since`` is when this build's session started;
    without it no proof is recorded. ``prepare_payload`` applies the caller's own payload
    changes in the same save that moves the archive pointer. With
    ``consumes_extend_marker`` nothing is recorded once the job's extend marker is gone:
    an overlapping poll already recorded this extend.
    """
    if job.environment_id is not None:
        return None
    if not versioning_enabled() and not is_versioned(job):
        return None
    from simulate.services.hosted_harness_gateway import authoring_content_digest

    split = archives.split_authoring(archives.read_archive(body))
    if "contract.json" not in split.environment or not any(
        path.startswith(archives.SUITE_ROOTS) for path in split.suite
    ):
        raise HostedHarnessError(
            "authoring_incomplete",
            "the authoring archive has no contract or no scenarios to version",
            status_code=422,
        )
    payload = dict(job.payload or {})
    metadata = dict(payload.get("metadata") or {})
    sealed = _sealed(job, split, metadata)

    pair_body = archives.pack_archive(
        archives.compose(split.environment, split.suite, sealed)
    )
    pair_key = archives.pair_key(job.organization_id, job.id, pair_body)
    revision = authoring_content_digest(pair_body)
    pieces = prepare_pieces(
        job,
        split,
        outputs=_stage_outputs(pair_body),
        authoring_revision=revision,
        # Only a build seals this archive's own bundle; an edit carries an older one.
        built=origin in PROVED_ORIGINS and SEALED_MANIFEST in split.sealed,
    )
    if origin in USER_ORIGINS:
        # Refused before anything is uploaded; checked again under the lock below.
        _refuse_retired_keys(job, pieces.scenarios)
        _refuse_taken_keys(job, pieces.scenarios)
    archives.put_archive(pieces.environment_key, pieces.environment_body)
    archives.put_archive(pieces.suite_key, pieces.suite_body)
    archives.put_archive(pair_key, pair_body)
    sealed_key = ""
    sealed_body = b""
    if sealed:
        sealed_body = archives.pack_archive(sealed)
        sealed_key = archives.sealed_key(job.organization_id, job.id, sealed_body)
        archives.put_archive(sealed_key, sealed_body)
    contract = pieces.contract
    documents = pieces.scenarios

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if not versioning_enabled() and locked.environment_version_id is None:
            return None
        if consumes_extend_marker and not (
            ((locked.payload or {}).get("metadata") or {}).get("scenario_extend")
        ):
            return None
        current_pair = ((locked.payload or {}).get("metadata") or {}).get(
            "authoring_object_key"
        )
        if expected_pair_key is not None and current_pair != expected_pair_key:
            raise HostedHarnessError(
                "version_conflict",
                "the environment changed while this edit was being saved",
                status_code=409,
            )
        if origin in USER_ORIGINS:
            _refuse_retired_keys(locked, documents)
            _refuse_taken_keys(locked, documents)
        from simulate.services.harness_agent_versions import fill_agent_pin

        # A build made before its environment was pinned is the pin's version.
        agent_pinned = fill_agent_pin(locked)
        base_environment = locked.environment_version
        base_suite = locked.suite_version
        environment_diff, environment_summary = environment_change(
            base_environment, contract, pieces.environment_documents
        )
        environment_version, environment_created = _land(
            HarnessEnvironmentVersion,
            locked,
            hash=pieces.environment_hash,
            values={
                **pieces.environment_fields,
                "origin": origin,
                "parent": base_environment,
                "summary": environment_summary,
                "diff": environment_diff,
                "agent_version_id": locked.agent_version_id,
                "created_by": user,
            },
        )
        suite_diff, suite_summary = suite_change(
            base_suite, documents, origin, pieces.suite_documents.get("dropped")
        )
        suite_version, suite_created = _land(
            HarnessSuiteVersion,
            locked,
            hash=pieces.suite_hash,
            values={
                **pieces.suite_fields,
                "origin": origin,
                "parent": base_suite,
                "summary": suite_summary,
                "diff": suite_diff,
                "scenario_count": min(len(documents), SCENARIO_COUNT_MAX),
                "authored_against": environment_version,
                "created_by": user,
            },
        )
        if not environment_created:
            note_revision(environment_version, revision)
        if not suite_created:
            note_revision(suite_version, revision)
        paired = member_rows(locked, documents)
        if suite_created:
            add_members(suite_version, paired)
        if origin in PROVED_ORIGINS and proved_since is not None:
            _validation(
                suite_version,
                environment_version,
                build_proofs(split.suite),
                paired,
                locked,
                proved_since,
            )
        elif paired:
            # An edit proves nothing new; its unchanged cases keep their proofs on this version.
            carried = _carried_proofs(environment_version, paired)
            if carried:
                record_proofs(suite_version, environment_version, carried, locked)

        if origin in PROVED_ORIGINS and SEALED_MANIFEST in split.sealed:
            # Only a build seals a bundle for this pair; edits carry an older one.
            from simulate.services.harness_versioning.assembly import seed_from_build

            try:
                with transaction.atomic():
                    seed_from_build(
                        locked,
                        environment_version=environment_version,
                        suite_version=suite_version,
                        sealed=split.sealed,
                        object_key=sealed_key,
                        sha256=archives.sha256_hex(sealed_body),
                        size=len(sealed_body),
                    )
            except Exception:  # noqa: BLE001 - the cache never fails the save
                logger.exception(
                    "could not cache the sealed bundle job=%s origin=%s", job.id, origin
                )

        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        if (
            base_environment is not None
            and base_suite is not None
            and metadata.get("authoring_object_key")
            and _recorded_against(metadata, base_environment, base_suite)
        ):
            _remember_pair(
                metadata,
                base_environment,
                base_suite,
                _outgoing_pair(metadata),
                agent_version_id=locked.agent_version_id,
                replace=False,
            )
        metadata["authoring_object_key"] = pair_key
        metadata["authoring_revision"] = revision
        if sealed_key:
            metadata["sealed_bundle_object_key"] = sealed_key
        # ``sealed`` already falls back to the kept copy, so this is what runs replay.
        metadata["default_pair_sealed"] = SEALED_MANIFEST in sealed
        _remember_pair(
            metadata,
            environment_version,
            suite_version,
            _Pair(
                key=pair_key,
                revision=revision,
                sealed=metadata["default_pair_sealed"],
                sealed_key=sealed_key,
            ),
            agent_version_id=locked.agent_version_id,
        )
        payload["metadata"] = metadata
        if prepare_payload is not None:
            payload = prepare_payload(payload)
        update_fields = [
            "payload",
            "environment_version",
            "suite_version",
            "content_updated_at",
            "updated_at",
        ]
        if agent_pinned:
            update_fields.append("agent_version")
        if 1 <= suite_version.scenario_count <= MAX_SCENARIOS_PER_JOB:
            payload["scenario_count"] = suite_version.scenario_count
            locked.scenario_count = suite_version.scenario_count
            update_fields.append("scenario_count")
        locked.payload = payload
        locked.environment_version = environment_version
        locked.suite_version = suite_version
        locked.content_updated_at = timezone.now()
        locked.save(update_fields=update_fields)
        from simulate.services.harness_readiness.release import (
            record_proof_release_checks,
        )

        record_proof_release_checks(
            environment_version, default_suite_id=locked.suite_version_id
        )
        if locked.agent_version is not None and (
            agent_pinned or base_environment is None or origin == "authoring"
        ):
            from simulate.services.harness_agent_versions import mirror_sealed_default

            mirror_sealed_default(locked.agent_version)
        if (
            base_environment is not None
            and environment_version.id != base_environment.id
        ):
            from simulate.services.harness_versioning.nudges import (
                schedule_environment_moved,
            )

            schedule_environment_moved(
                locked.id,
                from_environment_version_id=base_environment.id,
                environment_version_id=environment_version.id,
            )

    job.refresh_from_db()
    return RecordedVersions(
        environment=environment_version, suite=suite_version, pair_key=pair_key
    )


def record_authoring_quietly(
    job: HostedHarnessJob,
    body: bytes,
    *,
    origin: str,
    user: Any = None,
    proved_since: datetime | None = None,
) -> RecordedVersions | None:
    """``record_authoring`` for an environment's first versions; never fails the legacy
    save. Saves to an environment that already has versions call ``record_authoring``.
    """
    try:
        return record_authoring(
            job, body, origin=origin, user=user, proved_since=proved_since
        )
    except Exception:  # noqa: BLE001 - the legacy archive stays authoritative
        logger.exception("could not record versions job=%s origin=%s", job.id, origin)
        return None


@dataclass(frozen=True)
class _Pair:
    """A runnable authoring archive for one environment and suite version."""

    key: str
    revision: str
    # Whether it holds a sealed bundle a run replays; without one a run certifies.
    sealed: bool
    # The sealed files kept apart, so an edit on top of the pair carries them.
    sealed_key: str = ""


def _pair_name(environment_version: Any, suite_version: Any) -> str:
    return f"{environment_version.id}:{suite_version.id}"


def _outgoing_pair(metadata: Mapping[str, Any]) -> _Pair:
    """The default pair's archive as the metadata knows it; a legacy one is sealed."""
    return _Pair(
        key=str(metadata["authoring_object_key"]),
        revision=str(metadata.get("authoring_revision") or ""),
        sealed=metadata.get("default_pair_sealed") is not False,
        sealed_key=str(metadata.get("sealed_bundle_object_key") or ""),
    )


def _recorded_against(
    metadata: Mapping[str, Any], environment_version: Any, suite_version: Any
) -> bool:
    """Whether the default archive is one the default versions were recorded from; a
    legacy freeze racing a backfill can store another one under them.
    """
    revision = str(metadata.get("authoring_revision") or "")
    return bool(revision) and all(
        revision in recorded_revisions(version)
        for version in (environment_version, suite_version)
    )


def _kept_agent_matches(
    kept: Mapping[str, Any], job: HostedHarnessJob, *, agent_version_id: Any = None
) -> bool:
    from simulate.services.harness_versioning.assembly import same_bundle_agent

    kept_agent_id = kept.get("agent_version_id")
    # An entry kept before agents were named is the current agent's: an agent move
    # names every such entry first (``_name_kept_pairs``).
    if not kept_agent_id:
        return True
    target_id = agent_version_id or job.agent_version_id
    # An agent with the same bundle key replays the same sealed bundle.
    return same_bundle_agent(kept_agent_id, target_id, job)


def _name_kept_pairs(metadata: dict[str, Any], agent_version_id: Any) -> None:
    """Name the outgoing agent on entries kept before agents were named; with no
    agent to name, their bundles are not replayed."""
    pairs = metadata.get("default_pairs")
    if not isinstance(pairs, dict):
        return
    named = {}
    for name, entry in pairs.items():
        if isinstance(entry, dict) and not entry.get("agent_version_id"):
            entry = dict(entry)
            if agent_version_id:
                entry["agent_version_id"] = str(agent_version_id)
            else:
                entry["sealed"] = False
                entry.pop("sealed_key", None)
        named[name] = entry
    metadata["default_pairs"] = named


def _remember_pair(
    metadata: dict[str, Any],
    environment_version: Any,
    suite_version: Any,
    pair: _Pair,
    *,
    agent_version_id: Any = None,
    replace: bool = True,
) -> None:
    """Keep the pair's archive for a later roll back; only the newest pairs are kept.

    Entries carry their own time: a JSON column does not keep key order. A sealed
    bundle is the default agent's, so the entry names that agent.
    """
    pairs = {
        name: entry
        for name, entry in (metadata.get("default_pairs") or {}).items()
        if isinstance(entry, dict)
    }
    name = _pair_name(environment_version, suite_version)
    if name in pairs and not replace:
        return
    entry = {
        "key": pair.key,
        "revision": pair.revision,
        "sealed": pair.sealed,
        "at": timezone.now().isoformat(),
    }
    if pair.sealed_key:
        entry["sealed_key"] = pair.sealed_key
    if agent_version_id:
        entry["agent_version_id"] = str(agent_version_id)
    pairs[name] = entry
    newest = sorted(pairs.items(), key=lambda item: str(item[1].get("at") or ""))
    metadata["default_pairs"] = dict(newest[-DEFAULT_PAIRS_KEPT:])


def pair_default_since(job: HostedHarnessJob, pair: DefaultPair) -> datetime | None:
    """When the job's pair log (``_remember_pair``) last stamped ``pair``; None when the log
    has no entry for it or its time is unreadable."""
    metadata = (job.payload or {}).get("metadata") or {}
    pairs = metadata.get("default_pairs") if isinstance(metadata, dict) else None
    entry = (
        pairs.get(_pair_name(pair.environment, pair.suite))
        if isinstance(pairs, dict)
        else None
    )
    if not isinstance(entry, dict) or not entry.get("at"):
        return None
    try:
        at = datetime.fromisoformat(str(entry["at"]))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def _rollback_unavailable(piece: str) -> HostedHarnessError:
    return HostedHarnessError(
        "rollback_unavailable",
        "This combination hasn't been prepared yet",
        status_code=422,
        details={"piece": piece},
    )


def _default_runtime(
    job: HostedHarnessJob, *, agent_version_id: Any = None
) -> HarnessAgentVersionRuntime | None:
    """The target agent's side row (defaulting to the environment's), with the facts
    it runs with in ``job``; a row a build recorded is none unless ``job`` is the build
    made from it."""
    from simulate.services.harness_agent_versions import lent_side_row
    from simulate.services.harness_versioning.backfill import effective_runtime

    target_id = agent_version_id or job.agent_version_id
    if not target_id:
        return None
    return effective_runtime(
        job,
        lent_side_row(
            job,
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=target_id
            ).first(),
        ),
    )


def _cached_sealed(
    job: HostedHarnessJob,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    *,
    agent_version_id: Any = None,
) -> tuple[dict[str, bytes] | None, str]:
    """The sealed files of a ready bundle the target agent has for this pair."""
    from simulate.services.harness_versioning import assembly

    runtime = _default_runtime(job, agent_version_id=agent_version_id)
    if runtime is None:
        return None, ""
    bundle = HarnessAssembledBundle._base_manager.filter(
        job_id=job.id,
        assembly_key=assembly.bundle_key(runtime, environment_version, suite_version),
        state=HarnessAssembledBundle.State.READY,
        object_key__isnull=False,
    ).first()
    files = assembly._cached_files(bundle) if bundle is not None else None
    return (files, bundle.object_key) if files is not None else (None, "")


def _kept_pair(
    job: HostedHarnessJob,
    metadata: Mapping[str, Any],
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    *,
    agent_version_id: Any = None,
) -> _Pair | None:
    """The archive kept from when this pair was the default, when it is this agent's to
    replay and is still stored."""
    found = (metadata.get("default_pairs") or {}).get(
        _pair_name(environment_version, suite_version)
    )
    kept: dict[str, Any] = found if isinstance(found, dict) else {}
    # Only an archive under this job's own prefix is kept for it.
    kept_key = archives.own_key(job, kept.get("key"), archives.AUTHORING_KEY_ROOTS)
    if not (
        kept_key
        # A bundle sealed for another agent is not this agent's to replay.
        and (
            kept.get("sealed") is False
            or _kept_agent_matches(kept, job, agent_version_id=agent_version_id)
        )
        and archives.archive_exists(kept_key)
    ):
        return None
    sealed_key = archives.own_key(
        job, kept.get("sealed_key"), archives.SEALED_KEY_ROOTS
    )
    if sealed_key and not archives.archive_exists(sealed_key):
        # The pair still holds its bundle; only the copy an edit carries is gone.
        sealed_key = ""
    return _Pair(
        key=kept_key,
        revision=str(kept.get("revision") or ""),
        sealed=kept.get("sealed") is not False,
        sealed_key=sealed_key,
    )


def _composed_pair(
    job: HostedHarnessJob,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    sealed: dict[str, bytes] | None,
    sealed_key: str,
) -> _Pair | None:
    """The pair's two archives composed with ``sealed`` (none: bare, for runs to certify)
    and stored. ``None`` when an archive of the pair is gone; a storage outage raises."""
    from simulate.services.harness_versioning import assembly
    from simulate.services.hosted_harness_gateway import authoring_content_digest

    try:
        # A backfilled combined archive may be gone.
        tree = archives.compose(
            archives.read_archive(
                archives.get_archive(environment_version.archive_object_key)
            ),
            archives.read_archive(
                archives.get_archive(suite_version.archive_object_key)
            ),
            sealed,
        )
    except S3Error as exc:
        if assembly.is_transient(exc):
            raise
        return None
    except HostedHarnessError:
        return None
    body = archives.pack_archive(tree)
    key = archives.pair_key(job.organization_id, job.id, body)
    archives.put_archive(key, body)
    return _Pair(
        key=key,
        revision=authoring_content_digest(body),
        sealed=sealed is not None,
        sealed_key=sealed_key,
    )


def sealed_pair(
    job: HostedHarnessJob,
    metadata: Mapping[str, Any],
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    *,
    agent_version_id: Any = None,
) -> _Pair | None:
    """The archive of this pair that holds a sealed bundle the target agent replays, as a
    rollback finds it: the one kept from when it was the default, else composed with a
    cached bundle. ``None`` when the pair has none for this agent."""
    pair = _kept_pair(
        job,
        metadata,
        environment_version,
        suite_version,
        agent_version_id=agent_version_id,
    )
    if pair is not None and pair.sealed:
        return pair
    sealed, sealed_key = _cached_sealed(
        job, environment_version, suite_version, agent_version_id=agent_version_id
    )
    if sealed is None:
        return None
    return _composed_pair(job, environment_version, suite_version, sealed, sealed_key)


def pair_archive(
    job: HostedHarnessJob,
    metadata: Mapping[str, Any],
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    piece: str,
) -> _Pair:
    """The archive a run of this pair replays: one kept from when it was the default,
    else composed with a cached bundle, else composed bare for runs to certify.
    """
    from simulate.services.harness_versioning import assembly

    pair = _kept_pair(job, metadata, environment_version, suite_version)
    if pair is not None and pair.sealed:
        return pair
    sealed, sealed_key = _cached_sealed(job, environment_version, suite_version)
    if sealed is None:
        # A bare pair is certified by a run, which needs the default agent's side row.
        if not assembly.certify_enabled() or _default_runtime(job) is None:
            raise _rollback_unavailable(piece)
        if pair is not None:
            return pair
    composed = _composed_pair(
        job, environment_version, suite_version, sealed, sealed_key
    )
    if composed is None:
        raise _rollback_unavailable(piece)
    return composed


def _default_outputs(
    job: HostedHarnessJob,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
) -> None:
    """Show the new defaults' authored snapshots; the environment output is kept."""
    from simulate.services.hosted_harness import (
        overlay_stage_outputs,
        pinned_stage_outputs,
    )
    from simulate.services.hosted_harness_conversation import _CHECKPOINT_STAGE_KINDS

    pinned = pinned_stage_outputs(environment_version, suite_version)
    job.stage_outputs = overlay_stage_outputs(
        list(job.stage_outputs or []), pinned, drop=_CHECKPOINT_STAGE_KINDS
    )
    rows = list(
        HostedHarnessStageOutput._base_manager.filter(
            job=job, kind__in=_CHECKPOINT_STAGE_KINDS
        ).order_by("deleted", "-created_at")
    )
    now = timezone.now()
    shown: set[str] = set()
    for row in rows:
        output = pinned.get(row.kind)
        if output is None:
            if not row.deleted:
                row.deleted, row.deleted_at = True, now
                row.save(update_fields=["deleted", "deleted_at", "updated_at"])
            continue
        if row.deleted and row.kind in shown:
            continue
        shown.add(row.kind)
        row.data = output.get("data")
        row.summary = str(output.get("summary") or "")[:1024]
        row.deleted, row.deleted_at = False, None
        row.save(
            update_fields=["data", "summary", "deleted", "deleted_at", "updated_at"]
        )
    # A job without rows reads its outputs from the job itself.
    if rows or HostedHarnessStageOutput.no_workspace_objects.filter(job=job).exists():
        HostedHarnessStageOutput.no_workspace_objects.bulk_create(
            [
                HostedHarnessStageOutput(
                    job=job,
                    kind=kind,
                    title=str(output.get("title") or kind)[:255],
                    summary=str(output.get("summary") or "")[:1024],
                    data=output.get("data"),
                )
                for kind, output in pinned.items()
                if kind not in shown
            ]
        )


def _conflict(piece: str, current: Any) -> HostedHarnessError:
    from simulate.services.harness_versioning.read import _label, _message_label

    return HostedHarnessError(
        "version_conflict",
        "The default changed to "
        + _message_label(_label(getattr(current, "version_number", None)))
        + " since you opened this; pick again",
        status_code=409,
        details={"piece": piece},
    )


def move_agent(
    locked: HostedHarnessJob,
    version: Any,
    *,
    moved: Mapping[str, Any] | None = None,
    may_pin: bool = True,
) -> None:
    """Make ``version`` the locked environment's default agent.

    The default pair's archive may hold a bundle sealed for the outgoing agent, so the
    pair is resolved again for the new one: kept when its bundle key is the outgoing
    one's, else composed with its cached bundle, else bare for runs to certify, else
    refused with ``rollback_unavailable``. A move by hand is recorded as ``moved``.
    """
    outgoing = locked.agent_version_id
    environment_version = locked.environment_version
    suite_version = locked.suite_version
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    update_fields = ["agent_version", "content_updated_at", "updated_at"]
    locked.agent_version = version
    if (
        environment_version is not None
        and suite_version is not None
        and metadata.get("authoring_object_key")
    ):
        _name_kept_pairs(metadata, outgoing)
        if _recorded_against(metadata, environment_version, suite_version):
            _remember_pair(
                metadata,
                environment_version,
                suite_version,
                _outgoing_pair(metadata),
                agent_version_id=outgoing,
                replace=False,
            )
        pair = pair_archive(
            locked, metadata, environment_version, suite_version, "agent"
        )
        metadata["authoring_object_key"] = pair.key
        metadata["authoring_revision"] = pair.revision
        metadata["default_pair_sealed"] = pair.sealed
        if pair.sealed_key:
            metadata["sealed_bundle_object_key"] = pair.sealed_key
        else:
            metadata.pop("sealed_bundle_object_key", None)
        _remember_pair(
            metadata,
            environment_version,
            suite_version,
            pair,
            agent_version_id=version.id,
        )
        _note_pair(pair, environment_version, suite_version)
        payload["metadata"] = metadata
        locked.payload = payload
        update_fields.append("payload")
    if moved is not None:
        from simulate.services.harness_agent_versions import _note_hand_move

        _note_hand_move(locked, metadata, moved, may_pin=may_pin)
        payload["metadata"] = metadata
        locked.payload = payload
        if "payload" not in update_fields:
            update_fields.append("payload")
    locked.content_updated_at = timezone.now()
    locked.save(update_fields=update_fields)
    from simulate.services.harness_agent_versions import mirror_default_status

    mirror_default_status(version)


def _move_agent_default(
    locked: HostedHarnessJob,
    version_id: Any,
    expected_default_id: Any,
    user: Any,
    *,
    may_pin: bool,
) -> tuple[HostedHarnessJob, Validation | None]:
    from simulate.models import AgentVersion
    from simulate.services.harness_agent_versions import (
        _record_activation,
        _side_row,
        hand_move,
        require_agent_pick,
    )
    from simulate.services.harness_versioning.nudges import schedule_environment_nudge
    from simulate.services.harness_versioning.read import _activation_outcome
    from simulate.services.harness_versioning.validation import (
        drop_waiting_moves,
        gate_agent_move,
    )

    # Locked, so a concurrent discard sees this move before its in-use check.
    require_agent_pick(
        locked,
        version_id,
        refusal="This older agent version can't be made the default",
        lock=True,
    )
    current = locked.agent_version
    if current is not None and current.id == version_id:
        # Kept by hand: a move still waiting on a validation never lands.
        drop_waiting_moves(locked, version_id)
        return locked, None
    if (current.id if current is not None else None) != expected_default_id:
        raise _conflict("agent", current)
    # Imported here: the Epoch's services import this module.
    from simulate.services.agent_fix_runs import refuse_outside_the_epoch

    refuse_outside_the_epoch(
        organization_id=locked.organization_id, agent_version_id=version_id
    )
    version = AgentVersion.no_workspace_objects.get(id=version_id)
    validation = gate_agent_move("hand", locked, version, user=user, may_pin=may_pin)
    if validation is not None:
        # Moved by the validation once the pairing passes; shown on the version.
        _record_activation(version.id, {str(locked.id): "validating"})
        return locked, validation
    move_agent(locked, version, moved=hand_move(user, version.id), may_pin=may_pin)
    report = getattr(_side_row(version.id), "preflight_report", None)
    if _activation_outcome(report, locked.id) == "validating":
        # An earlier pick of this version that waited here was replaced by this one:
        # recorded as moved, as the validation would have recorded it.
        _record_activation(version.id, {str(locked.id): "activated"})
    schedule_environment_nudge(
        locked.id,
        version.id,
        default_moved=True,
        outgoing_agent_version_id=current.id if current is not None else None,
    )
    logger.info(
        "harness_default_moved piece=agent from=%s to=%s actor=%s",
        current.id if current is not None else None,
        version.id,
        getattr(user, "id", None),
    )
    return locked, validation


def require_not_busy(locked: HostedHarnessJob, piece: str) -> None:
    """Refuse to move a default while the environment builds, extends or is unready."""
    from simulate.services.harness_agent_versions import _busy

    if _busy(locked):
        raise HostedHarnessError(
            "environment_busy",
            (
                "The environment isn't ready; the default can't be changed now"
                if locked.state in UNREADY_STATES
                else "The environment is being built or extended; try again "
                "when it finishes"
            ),
            status_code=409,
            details={"piece": piece},
        )


def set_defaults(
    locked: HostedHarnessJob,
    payload: dict[str, Any],
    metadata: dict[str, Any],
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    pair: _Pair,
    *,
    pieces: set[str],
    outgoing_agent_version_id: Any,
) -> None:
    """Make the pair the locked environment's defaults, with every side effect.

    The outgoing pair is kept for a roll back under the agent it ran with, which
    differs from ``locked``'s when the agent moves in the same step. An environment
    or suite move tells the nudges once the caller commits.
    """
    from simulate.services import harness_scenarios
    from simulate.services.harness_versioning.nudges import (
        schedule_environment_moved,
        schedule_reconcile,
    )
    from simulate.services.hosted_harness_conversation import _bind_added_scenarios

    base_environment = locked.environment_version
    base_suite = locked.suite_version
    agent_moved = locked.agent_version_id != outgoing_agent_version_id
    if agent_moved:
        _name_kept_pairs(metadata, outgoing_agent_version_id)
    if (
        base_environment is not None
        and base_suite is not None
        and metadata.get("authoring_object_key")
        and _recorded_against(metadata, base_environment, base_suite)
    ):
        _remember_pair(
            metadata,
            base_environment,
            base_suite,
            _outgoing_pair(metadata),
            agent_version_id=outgoing_agent_version_id,
            replace=False,
        )
    locked.environment_version = environment_version
    locked.suite_version = suite_version
    if "suite" in pieces:
        documents = (suite_version.documents or {}).get("scenarios") or []
        # Reads the new default's members off the job: its rows come back. A version
        # that counts scenarios but keeps no documents for them (a backfill that lost
        # its archive) leaves the rows as they are.
        if documents or not suite_version.scenario_count:
            harness_scenarios.index_scenarios(locked, documents, prune=True)
        _bind_added_scenarios(locked)
    _default_outputs(locked, environment_version, suite_version)
    update_fields = [
        "payload",
        "agent_version",
        "environment_version",
        "suite_version",
        "stage_outputs",
        "content_updated_at",
        "updated_at",
    ]
    if 1 <= suite_version.scenario_count <= MAX_SCENARIOS_PER_JOB:
        payload["scenario_count"] = suite_version.scenario_count
        locked.scenario_count = suite_version.scenario_count
        update_fields.append("scenario_count")
    metadata["authoring_object_key"] = pair.key
    metadata["authoring_revision"] = pair.revision
    metadata["default_pair_sealed"] = pair.sealed
    if pair.sealed_key:
        metadata["sealed_bundle_object_key"] = pair.sealed_key
    else:
        # An edit on top must not carry another pair's bundle.
        metadata.pop("sealed_bundle_object_key", None)
    _remember_pair(
        metadata,
        environment_version,
        suite_version,
        pair,
        agent_version_id=locked.agent_version_id,
    )
    payload["metadata"] = metadata
    locked.payload = payload
    locked.content_updated_at = timezone.now()
    locked.save(update_fields=update_fields)
    if "environment" in pieces or "suite" in pieces:
        from simulate.services.harness_readiness.release import (
            record_proof_release_checks,
        )

        record_proof_release_checks(
            environment_version, default_suite_id=locked.suite_version_id
        )
    if locked.agent_version is not None and (agent_moved or base_environment is None):
        from simulate.services.harness_agent_versions import (
            mirror_default_status,
            mirror_sealed_default,
        )

        if agent_moved:
            mirror_default_status(locked.agent_version)
        else:
            mirror_sealed_default(locked.agent_version)
    if "environment" in pieces:
        schedule_environment_moved(
            locked.id,
            from_environment_version_id=getattr(base_environment, "id", None),
            environment_version_id=environment_version.id,
        )
    if "suite" in pieces:
        # A pending suite card the new suite is proved against closes.
        schedule_reconcile(locked.id)


def lock_environment(environment: HostedHarnessJob) -> HostedHarnessJob:
    locked = (
        HostedHarnessJob.no_workspace_objects.select_for_update()
        .filter(id=environment.id)
        .first()
    )
    if locked is None:
        raise HostedHarnessError(
            "environment_not_found", "Environment not found", status_code=404
        )
    return locked


def _offer_reapply(locked: HostedHarnessJob, piece: str, version: Any) -> None:
    """A rolled-back version that made someone's unsaved edits live offers them again."""
    from simulate.services.harness_versioning.read import _label, _message_label
    from simulate.services.hosted_harness_conversation import post_system_message

    label = _label(version.version_number)
    transaction.on_commit(
        lambda: post_system_message(
            locked,
            content=(
                f"The edits that went live with {_message_label(label)} were rolled"
                " back. Re-apply them in chat?"
            ),
            payload={
                "reapply": {
                    "piece": piece,
                    "version_id": str(version.id),
                    "label": label,
                }
            },
        )
    )


def move_agent_default(
    environment: HostedHarnessJob,
    version_id: Any,
    *,
    expected_default_id: Any,
    user: Any = None,
    may_pin: bool = True,
) -> tuple[HostedHarnessJob, Validation | None]:
    """Make an agent version the environment's default by hand.

    Where the pairing with the default environment and suite can be validated and is
    not yet, nothing moves now: the validation is returned and moves the default once
    it passes. Refusals are ``move_default``'s.
    """
    from simulate.services.harness_releases import composition_of

    with transaction.atomic():
        locked = lock_environment(environment)
        if composition_of(locked) is not None:
            # Its agent is the version its binding was sealed for, which its runs use.
            raise HostedHarnessError(
                "version_not_pickable",
                "This environment runs the agent version that was connected to it;"
                " to change it, connect that version.",
                status_code=422,
                details={"piece": "agent"},
            )
        from simulate.services.harness_versioning.first_build import (
            follow_default,
            never_built_failed,
        )

        stopped_first_build = never_built_failed(locked)
        if not stopped_first_build:
            require_not_busy(locked, "agent")
        moved, validation = _move_agent_default(
            locked, version_id, expected_default_id, user, may_pin=may_pin
        )
        if stopped_first_build and validation is None:
            follow_default(moved, user=user)
        return moved, validation


def move_default(
    environment: HostedHarnessJob,
    piece: str,
    version_id: Any,
    *,
    expected_default_id: Any,
    user: Any = None,
    may_pin: bool = True,
) -> HostedHarnessJob:
    """Make an agent, environment or suite version the environment's default.

    ``expected_default_id`` is the default the caller saw; a newer one refuses the move.
    The pair's runnable archive is found before anything moves, and the whole move is
    one transaction.
    """
    from simulate.services.harness_readiness import fix_runs
    from simulate.services.harness_releases import composition_of
    from simulate.services.harness_versioning.drafts import require_no_rebuild
    from simulate.services.hosted_harness import PICK_OUT_OF_LINEAGE, not_pickable

    if piece == "agent":
        return move_agent_default(
            environment,
            version_id,
            expected_default_id=expected_default_id,
            user=user,
            may_pin=may_pin,
        )[0]
    model = HarnessEnvironmentVersion if piece == "environment" else HarnessSuiteVersion
    with transaction.atomic():
        locked = lock_environment(environment)
        if composition_of(locked) is not None:
            # Its versions follow its releases, and it never has default pointers:
            # setting one would turn on every authored flow that tests them.
            raise HostedHarnessError(
                "version_not_pickable",
                "An environment started from a prebuilt one picks its default itself;"
                " to change it, change its scenarios in its chat.",
                status_code=422,
                details={"piece": piece},
            )
        require_not_busy(locked, piece)
        require_no_rebuild(locked, piece=piece)
        # Autosave moves defaults through set_defaults, not here.
        fix_runs.require_no_active_fix(locked)
        versions = model.no_workspace_objects.filter(
            job=locked,
            id=version_id,
            status=VersionStatus.ACTIVE,
            evidence_import__isnull=True,
        )
        if piece == "suite":
            # A suite version private to a fix never becomes the default. The model is
            # HarnessSuiteVersion here; mypy checks the lookup on both models.
            versions = versions.filter(fix_run__isnull=True)  # type: ignore[misc]
        version = versions.first()
        if version is None:
            raise not_pickable(piece, job_id=locked.id, reason=PICK_OUT_OF_LINEAGE)
        current = getattr(locked, f"{piece}_version")
        # A repeated click after the move succeeded is the same no-op.
        if current is not None and current.id == version.id:
            return locked
        if (current.id if current is not None else None) != expected_default_id:
            raise _conflict(piece, current)
        environment_version = (
            version
            if isinstance(version, HarnessEnvironmentVersion)
            else locked.environment_version
        )
        suite_version = (
            version
            if isinstance(version, HarnessSuiteVersion)
            else locked.suite_version
        )
        if suite_version is None:
            raise HostedHarnessError(
                "version_not_pickable",
                "This environment has no scenario version yet",
                status_code=422,
                details={"piece": piece},
            )
        if environment_version is None:
            # No environment version to pair the suite version with.
            raise not_pickable(piece, job_id=locked.id, reason=PICK_OUT_OF_LINEAGE)
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        pair = pair_archive(locked, metadata, environment_version, suite_version, piece)
        set_defaults(
            locked,
            payload,
            metadata,
            environment_version,
            suite_version,
            pair,
            pieces={piece},
            outgoing_agent_version_id=locked.agent_version_id,
        )
        _note_pair(pair, environment_version, suite_version)
        if current is not None and current.includes_draft_edits:
            _offer_reapply(locked, piece, current)
    logger.info(
        "harness_default_moved piece=%s from=%s to=%s actor=%s",
        piece,
        current.id if current is not None else None,
        version.id,
        getattr(user, "id", None),
    )
    return locked
