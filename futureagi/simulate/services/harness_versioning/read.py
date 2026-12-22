"""Read-only views of an environment's versions: the lists, a diff and members."""

from __future__ import annotations

import logging
from collections.abc import Collection, Iterable, Mapping
from typing import TYPE_CHECKING, Any, NotRequired, TypedDict

from django.conf import settings
from django.db.models import (
    BooleanField,
    CharField,
    ExpressionWrapper,
    F,
    Func,
    Q,
    QuerySet,
)
from django.db.models.fields.json import KeyTextTransform

from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    RunTest,
)
from simulate.models.harness_versioning import DiscardReason, HashKind, VersionStatus
from simulate.services.harness_github import short_ref
from simulate.services.harness_releases import composition_of
from simulate.services.harness_versioning import diffs
from simulate.services.harness_versioning.versions import (
    actors_enabled,
    default_agent_version_id,
    default_pair,
    pins_runs,
    versioning_enabled,
    with_actor_digests,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    resolve_run_pins,
)

if TYPE_CHECKING:
    from simulate.services.harness_versioning.locked_versions import (
        LockedVersionItem,
    )

logger = logging.getLogger(__name__)

PIECES = ("agent", "environment", "suite")

# A pre-versioning agent version has no side row; it ran, so it reads as active. A
# soft-deleted side row reads the same as no side row.
_AGENT_STATUS = {
    HarnessAgentVersionRuntime.PreflightStatus.PENDING: "draft",
    HarnessAgentVersionRuntime.PreflightStatus.FAILED: "draft",
    HarnessAgentVersionRuntime.PreflightStatus.PASSED: "active",
    HarnessAgentVersionRuntime.PreflightStatus.LEGACY: "active",
    HarnessAgentVersionRuntime.PreflightStatus.DISCARDED: "discarded",
}

# Large columns: the lists never read them; each read loads only what it uses.
_PIECE_DEFERRED = ("documents", "diff", "snapshot_diff")
_AGENT_DEFERRED = ("configuration_snapshot", "description", "release_notes")
# Never read by the lists; the preflight report holds names and statuses only.
_RUNTIME_SECRET = ("agent_payload", "credential_blob")
# The source facts an agent version item shows, by source kind: never a URL, an
# installation or a credential.
_SOURCE_FACTS = {
    "github": ("repository", "ref", "commit_sha"),
    "phone": ("phone_number", "call_direction"),
    "provider": ("provider", "assistant_id"),
    "livekit": ("agent_name",),
}
_PROMPT_KINDS = ("provider", "phone", "livekit")
# Default page size for a searched or paged suite member read.
SUITE_MEMBERS_PAGE = 50


def versioning_flags(
    job: HostedHarnessJob | None = None,
) -> dict[str, bool | str]:
    """The deployment's flags, or for `job` whether it shows versions and its
    persisted readiness state. A design or a customize copy has none; a Build
    from scratch environment gains release-backed versions once an agent is
    connected onto it (`connect_target`)."""
    metadata = ((job.payload or {}).get("metadata") or {}) if job is not None else {}
    unversioned = (
        job is not None
        and isinstance(metadata.get("design"), dict)
        and composition_of(job) is None
    )
    enabled = versioning_enabled() and not unversioned
    nudges = bool(getattr(settings, "HARNESS_VERSIONING_NUDGES_ENABLED", False))
    flags: dict[str, bool | str] = {
        "enabled": enabled,
        "nudges_enabled": enabled and nudges,
    }
    if job is not None:
        if not enabled:
            flags["state"] = "off"
        else:
            flags["state"] = "ready" if pins_runs(job) else "enabling"
    return flags


def require_versioning() -> None:
    if not versioning_enabled():
        raise HostedHarnessError(
            "versioning_disabled",
            "environment versioning is not enabled",
            status_code=404,
        )


def require_actors() -> None:
    if not actors_enabled():
        raise HostedHarnessError(
            "actors_disabled",
            "actors are not enabled",
            status_code=404,
        )


def version_not_found() -> HostedHarnessError:
    return HostedHarnessError(
        "version_not_found", "no such version in this environment", status_code=404
    )


def _malformed(version_id: Any, field: str) -> None:
    """A stored value of the wrong shape is a writer bug: read on, but leave a trace."""
    logger.warning(
        "harness version document malformed version=%s field=%s", version_id, field
    )


def _mapping(value: Any, version_id: Any = None, field: str = "") -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if value is not None and version_id is not None:
        _malformed(version_id, field)
    return {}


def _person(user: Any) -> dict[str, str] | None:
    if user is None:
        return None
    return {"id": str(user.id), "name": str(getattr(user, "name", "") or "")}


def _label(version_number: int | None) -> str | None:
    return f"v{version_number}" if version_number is not None else None


def _agent_label(name: str | None, version_number: int | None) -> str | None:
    return name or _label(version_number)


def _message_label(label: str | None) -> str:
    """A version's label as a message names it; never ``None``."""
    return label or "an unnumbered version"


def version_refs(
    agent_version: Any, environment_version: Any, suite_version: Any
) -> dict[str, dict[str, Any] | None]:
    """Each pinned version as ``{id, label}``, or ``None`` when that piece has none."""
    return {
        "agent": (
            {
                "id": str(agent_version.id),
                "label": _agent_label(
                    agent_version.version_name, agent_version.version_number
                ),
            }
            if agent_version is not None
            else None
        ),
        "environment": (
            {
                "id": str(environment_version.id),
                "label": _label(environment_version.version_number),
            }
            if environment_version is not None
            else None
        ),
        "suite": (
            {"id": str(suite_version.id), "label": _label(suite_version.version_number)}
            if suite_version is not None
            else None
        ),
    }


def locked_version_ref(
    locked_version_id: Any, label: str | None, unlocked_at: Any
) -> dict[str, Any] | None:
    """A run's locked version as ``{id, label, locked}``, or ``None`` without one."""
    if locked_version_id is None:
        return None
    return {
        "id": str(locked_version_id),
        "label": label,
        "locked": unlocked_at is None,
    }


def _summary_line(text: str | None) -> str:
    lines = (text or "").strip().splitlines()
    return (lines[0] if lines else "")[:1024]


def _newest_first(queryset: QuerySet) -> QuerySet:
    return queryset.order_by(
        F("version_number").desc(nulls_first=True), "-created_at", "-id"
    )


def _piece_item(
    version: Any,
    default_id: Any,
    *,
    suite: bool,
    candidate_states: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    return {
        "id": str(version.id),
        "label": _label(version.version_number),
        "name": version.name or None,
        "status": version.status,
        "is_default": version.id == default_id,
        "created_at": version.created_at.isoformat(),
        "created_by": _person(version.created_by),
        "origin": version.origin or None,
        "summary": version.summary or "",
        "hash": version.hash or None,
        "parent_id": str(version.parent_id) if version.parent_id else None,
        "derived_from_agent_version_id": (
            None
            if suite or not version.agent_version_id
            else str(version.agent_version_id)
        ),
        "scenario_count": version.scenario_count if suite else None,
        "source": None,
        "prompt": None,
        "preflight_status": None,
        "preflight_report": None,
        "preflighted_at": None,
        "check_started_at": None,
        "credential_names": None,
        "required_variable_names": None,
        "activation_outcome": None,
        "requested_here": None,
        # A release-backed version follows its environment's releases: only the
        # current release default is accepted by run / run-plan, while older
        # release versions are not pickable.
        "pickable": (
            version.id == default_id if version.hash_kind == HashKind.RELEASE else None
        ),
        "discardable": None,
        "release_checks": None,
        "candidate_state": _candidate_state(version, candidate_states or {}),
        "saved_without_check": _saved_without_check(version),
    }


def _saved_without_check(version: Any) -> bool:
    """Whether ``version`` was saved while the check was unavailable on our side. A
    list reads the flag as an annotation and never loads the documents for it."""
    flag = getattr(version, "uncertified_flag", None)
    if flag is None and "documents" not in version.get_deferred_fields():
        flag = (version.documents or {}).get("uncertified")
    return flag in (True, "true")


def _candidate_state(version: Any, states: Mapping[str, str]) -> str | None:
    """How History labels a candidate: validating, ready or failed while it is the live one, superseded or expired
    once set aside."""
    if version.status == VersionStatus.CANDIDATE:
        return states.get(str(version.id), "superseded")
    if version.discard_reason in (DiscardReason.SUPERSEDED, DiscardReason.EXPIRED):
        return str(version.discard_reason)
    return None


def _default_agent_id(job: HostedHarnessJob) -> Any:
    """The agent a run uses, without setting authored-version pointers on a release."""
    if composition_of(job) is not None and job.run_test_id:
        run_test = job.run_test
        if run_test is not None:
            return run_test.agent_version_id
    return job.agent_version_id


def environment_agent_definition_id(job: HostedHarnessJob) -> Any:
    if job.agent_version_id:
        definition_id = (
            AgentVersion._base_manager.filter(id=job.agent_version_id)
            .values_list("agent_definition_id", flat=True)
            .first()
        )
        if definition_id:
            return definition_id
    if job.run_test_id:
        return (
            RunTest._base_manager.filter(id=job.run_test_id)
            .values_list("agent_definition_id", flat=True)
            .first()
        )
    return None


def in_workspace(job: HostedHarnessJob) -> Q:
    """Agent versions of the environment's workspace, or of none."""
    return Q(workspace_id=job.workspace_id) | Q(workspace__isnull=True)


def version_in_scope(job: HostedHarnessJob, agent_version_id: Any) -> bool:
    """Whether ``agent_version_id`` is an agent version of the environment's
    organization and workspace."""
    if not agent_version_id:
        return False
    return AgentVersion.no_workspace_objects.filter(
        in_workspace(job), id=agent_version_id, organization_id=job.organization_id
    ).exists()


def agent_in_lineage(job: HostedHarnessJob, agent_id: Any) -> bool:
    """Whether ``agent_id`` is a version of the environment's agent, in its workspace and organization, and, for an
    agent environments share, one this environment made or asked for. Every path that takes an agent version id
    from a request scopes it here."""
    from simulate.services.harness_agent_versions import lineage_version_ids

    definition_id = environment_agent_definition_id(job)
    if (
        definition_id is None
        or not AgentVersion.no_workspace_objects.filter(
            in_workspace(job),
            id=agent_id,
            organization_id=job.organization_id,
            agent_definition_id=definition_id,
        ).exists()
    ):
        return False
    allowed = lineage_version_ids(job, definition_id)
    return allowed is None or str(agent_id) in allowed


def _agent_versions(
    job: HostedHarnessJob, ids: list[Any] | None = None
) -> list[AgentVersion]:
    """The agent versions of the environment's agent definition, newest first.

    Scoped by the environment's organisation and workspace as well as its definition,
    so a stray pin never lists another workspace's versions. The environment's pinned
    version is always listed, even soft-deleted, so a pin always has its default row.
    """
    definition_id = environment_agent_definition_id(job)
    if definition_id is None:
        return []
    scope = {
        "agent_definition_id": definition_id,
        "organization_id": job.organization_id,
    }
    versions = AgentVersion.no_workspace_objects.filter(
        in_workspace(job), **scope
    ).defer(*_AGENT_DEFERRED)
    if ids is not None:
        versions = versions.filter(id__in=ids)
    found = list(versions)
    from simulate.services.harness_agent_versions import lineage_version_ids

    # An agent environments share: only this environment's own versions.
    allowed = lineage_version_ids(job, definition_id)
    if allowed is not None:
        found = [version for version in found if str(version.id) in allowed]
    pinned = _default_agent_id(job)
    if pinned and pinned not in {version.id for version in found}:
        if ids is None or str(pinned) in {str(one) for one in ids}:
            found.extend(
                AgentVersion._base_manager.filter(id=pinned, **scope).defer(
                    *_AGENT_DEFERRED
                )
            )
    found.sort(key=lambda version: version.created_at, reverse=True)
    found.sort(key=lambda version: version.version_number or 0, reverse=True)
    return found


def _runtimes(
    job: HostedHarnessJob, versions: Iterable[AgentVersion], *, with_diff: bool = False
) -> dict[Any, HarnessAgentVersionRuntime]:
    deferred = _RUNTIME_SECRET if with_diff else (*_RUNTIME_SECRET, "diff")
    runtimes = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            organization_id=job.organization_id,
            agent_version_id__in=[version.id for version in versions],
        )
        .select_related("created_by")
        .defer(*deferred)
        .annotate(
            asked_by=F("agent_payload__requested_by_environments"),
            asked_for=F("agent_payload__created_for_environment"),
            access=F("agent_payload__source_access"),
            # Whether a discarded row was a legacy one, without reading its blob.
            blobless=ExpressionWrapper(
                Q(credential_blob__isnull=True) | Q(credential_blob=""),
                output_field=BooleanField(),
            ),
        )
    )
    return {runtime.agent_version_id: runtime for runtime in runtimes}


def _parent_agent_versions(
    job: HostedHarnessJob, runtimes: Mapping[Any, HarnessAgentVersionRuntime]
) -> dict[Any, Any]:
    """Each side row's live parent side row, as the agent version it belongs to."""
    parent_ids = {
        runtime.parent_id for runtime in runtimes.values() if runtime.parent_id
    }
    if not parent_ids:
        return {}
    return dict(
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            organization_id=job.organization_id, id__in=parent_ids
        ).values_list("id", "agent_version_id")
    )


def _activation_entry(
    report: Mapping[str, Any] | None, environment_id: Any
) -> Mapping[str, Any] | None:
    """This environment's last recorded activation entry."""
    for entry in (report or {}).get("activation") or []:
        if isinstance(entry, Mapping) and entry.get("environment_id") == str(
            environment_id
        ):
            return entry
    return None


def _activation_outcome(
    report: Mapping[str, Any] | None, environment_id: Any
) -> str | None:
    """Why a passed version is or isn't this environment's default, as last recorded."""
    entry = _activation_entry(report, environment_id)
    return (str(entry.get("outcome") or "") or None) if entry is not None else None


def _source_item(runtime: Any, job: HostedHarnessJob, legacy: bool) -> Any:
    """An agent version's non-secret source facts."""
    from simulate.services.harness_versioning.backfill import source_access

    kind = str(getattr(runtime, "source_kind", "") or "")
    if not kind:
        return None
    stored = runtime.source if isinstance(runtime.source, Mapping) else {}
    if kind == "provider" and stored.get("provider") == "remote":
        return {"kind": kind, "provider": "remote"}
    item = {"kind": kind}
    item.update(
        (name, stored[name])
        for name in _SOURCE_FACTS.get(kind, ())
        if stored.get(name) is not None
    )
    if kind == "github":
        # A legacy row is shared: this environment's own access.
        access = (
            source_access(job.payload or {})
            if legacy
            else getattr(runtime, "access", None)
        )
        item["visibility"] = (
            access.get("visibility") if isinstance(access, Mapping) else None
        )
    return item


def _default_prompt(
    version: AgentVersion, runtime: Any, facts: Any, source: Any
) -> str | None:
    """The default agent version's prompt, as its runs read it; a code agent's
    belongs to its source."""
    if not source or source["kind"] not in _PROMPT_KINDS:
        return None
    if source.get("provider") == "remote":
        return None
    if facts is runtime:
        prompt = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id)
            .values_list("agent_payload__config__target_system_prompt", flat=True)
            .first()
        )
    else:
        config = (getattr(facts, "agent_payload", None) or {}).get("config") or {}
        prompt = config.get("target_system_prompt")
    return _prompt_or_description(version, prompt) or None


def _prompt_or_description(version: AgentVersion, prompt: Any) -> str | None:
    """A configured prompt; else the agent version's description."""
    if isinstance(prompt, str):
        return prompt
    return (
        AgentVersion._base_manager.filter(id=version.id)
        .values_list("description", flat=True)
        .first()
    )


def _agent_item(
    version: AgentVersion,
    runtime: HarnessAgentVersionRuntime | None,
    default_id: Any,
    parents: Mapping[Any, Any],
    job: HostedHarnessJob,
    lineage: set[Any],
    *,
    held_elsewhere_ids: Collection[Any] | None = None,
) -> dict[str, Any]:
    from simulate.services.harness_agent_versions import (
        _held_elsewhere,
        agent_pick_allowed,
        public_preflight_report,
        requested_here,
        version_credential_names,
    )
    from simulate.services.harness_versioning.assembly import legacy_runtime
    from simulate.services.harness_versioning.backfill import effective_runtime

    environment_id = job.id
    Status = HarnessAgentVersionRuntime.PreflightStatus
    legacy = runtime is not None and legacy_runtime(runtime)
    # A legacy row is shared: this environment's own variables are its names.
    named = effective_runtime(job, runtime) if legacy else runtime
    is_default = version.id == default_id
    # A default without a side row stands for the environment's own facts.
    facts = (
        effective_runtime(job, None, version=version)
        if is_default and runtime is None
        else named
    )
    source = _source_item(facts, job, legacy or runtime is None)

    if runtime is not None and (runtime.summary or "").strip():
        summary = _summary_line(runtime.summary)
    else:
        summary = _summary_line(version.commit_message)
    parent = (
        parents.get(runtime.parent_id)
        if runtime is not None and runtime.parent_id
        else None
    )
    report = (
        runtime.preflight_report
        if runtime is not None and isinstance(runtime.preflight_report, Mapping)
        else None
    )
    # Annotated by ``_runtimes``.
    asked_here = runtime is not None and requested_here(
        getattr(runtime, "asked_by", None),
        getattr(runtime, "asked_for", None),
        environment_id,
    )
    return {
        "id": str(version.id),
        "label": _agent_label(version.version_name, version.version_number),
        "name": None,
        "status": (
            _AGENT_STATUS.get(runtime.preflight_status, "active")
            if runtime is not None
            else "active"
        ),
        "is_default": version.id == default_id,
        # A release runs only its bound agent. Authored environments may also pick
        # a checked version or a legacy version of the default's lineage.
        "pickable": is_default
        or (
            composition_of(job) is None
            and agent_pick_allowed(job, version.id, runtime, lineage)
        ),
        "created_at": version.created_at.isoformat(),
        "created_by": _person(runtime.created_by) if runtime is not None else None,
        "origin": (runtime.trigger or None) if runtime is not None else None,
        "summary": summary,
        "hash": (runtime.hash or None) if runtime is not None else None,
        "parent_id": str(parent) if parent is not None else None,
        "derived_from_agent_version_id": None,
        "scenario_count": None,
        "source": source,
        # The default's only, so a polled list never repeats it.
        "prompt": (
            _default_prompt(version, runtime, facts, source) if is_default else None
        ),
        "preflight_status": (
            (runtime.preflight_status or None) if runtime is not None else None
        ),
        "preflight_report": public_preflight_report(report),
        "preflighted_at": (
            runtime.preflighted_at.isoformat()
            if runtime is not None and runtime.preflighted_at
            else None
        ),
        "check_started_at": (
            runtime.check_started_at.isoformat()
            if runtime is not None and runtime.check_started_at
            else None
        ),
        "credential_names": (
            version_credential_names(named) if named is not None else None
        ),
        "required_variable_names": (
            [str(name) for name in runtime.required_variable_names]
            if runtime is not None and isinstance(runtime.required_variable_names, list)
            else None
        ),
        "activation_outcome": _activation_outcome(report, environment_id),
        "requested_here": asked_here,
        # As a discard from here takes it: never one another environment holds.
        "discardable": runtime is not None
        and not legacy
        and runtime.preflight_status != Status.DISCARDED
        and version.id != default_id
        and (asked_here or version.id in lineage)
        and (
            version.id not in held_elsewhere_ids
            if held_elsewhere_ids is not None
            else not _held_elsewhere(
                version, getattr(runtime, "asked_for", None), environment_id
            )
        ),
        "candidate_state": None,
        "saved_without_check": False,
    }


def agent_version_item(job: HostedHarnessJob, version: AgentVersion) -> dict[str, Any]:
    """One agent version of ``job``'s agent, as the version lists show it."""
    from simulate.services.harness_agent_versions import _default_lineage

    runtimes = _runtimes(job, [version])
    return _agent_item(
        version,
        runtimes.get(version.id),
        _default_agent_id(job),
        _parent_agent_versions(job, runtimes),
        job,
        _default_lineage(job),
    )


# A draft Save promoted through its validated candidates is set aside with the version it became: it is listed once,
# as that version.
_SAVED_DRAFT = Q(status=VersionStatus.DISCARDED, documents__has_key="saved_version_id")


class VersionsRead(TypedDict):
    """Every version of an environment's three pieces, newest first, and its locks."""

    agent: list[dict[str, Any]]
    environment: list[dict[str, Any]]
    suite: list[dict[str, Any]]
    locked_versions: list[LockedVersionItem]
    benchmark_release: NotRequired[dict[str, Any] | None]
    upstream_update: NotRequired[dict[str, Any] | None]


def list_versions(job: HostedHarnessJob) -> VersionsRead:
    environments = _newest_first(
        HarnessEnvironmentVersion.no_workspace_objects.filter(
            job=job, evidence_import__isnull=True
        )
        .exclude(_SAVED_DRAFT)
        .select_related("created_by")
        .defer(*_PIECE_DEFERRED)
        .annotate(
            uncertified_flag=KeyTextTransform("uncertified", "documents"),
            bundle_provenance=F("documents__bundle_provenance"),
        )
    )
    suites = _newest_first(
        # Suite versions private to a fix or evidence reproduce run are never listed.
        HarnessSuiteVersion.no_workspace_objects.filter(
            job=job, fix_run__isnull=True, evidence_import__isnull=True
        )
        .exclude(_SAVED_DRAFT)
        .select_related("created_by")
        .defer(*_PIECE_DEFERRED)
        .annotate(uncertified_flag=KeyTextTransform("uncertified", "documents"))
    )
    from simulate.services.harness_agent_versions import (
        _default_lineage,
        _held_elsewhere_ids,
        requested_here,
    )
    from simulate.services.harness_readiness.release import release_checks_for
    from simulate.services.harness_versioning import locked_versions
    from simulate.services.harness_versioning.assembly import legacy_runtime

    # Two documents of each environment version, read in one query; never the rest.
    release = {
        one: release_checks_for(
            {"stage_outputs": outputs or [], "release_checks": recorded}
        )
        for one, outputs, recorded in HarnessEnvironmentVersion.no_workspace_objects.filter(
            job=job, evidence_import__isnull=True
        ).values_list("id", "documents__stage_outputs", "documents__release_checks")
    }

    from simulate.services.harness_versioning.candidate_sets import candidate_states

    states = candidate_states(job)
    environment_default, suite_default = (
        job.environment_version_id,
        job.suite_version_id,
    )
    if composition_of(job) is not None:
        # Its default pair is its current releases' versions; it has no pointers.
        pair = default_pair(job)
        if pair is not None:
            environment_default, suite_default = pair.environment.id, pair.suite.id
    agents = _agent_versions(job)
    runtimes = _runtimes(job, agents)
    parents = _parent_agent_versions(job, runtimes)
    lineage = _default_lineage(job)
    agent_default = default_agent_version_id(job)
    Status = HarnessAgentVersionRuntime.PreflightStatus
    held_candidates = [
        version
        for version in agents
        if version.id != agent_default
        and (runtime := runtimes.get(version.id)) is not None
        and not legacy_runtime(runtime)
        and runtime.preflight_status != Status.DISCARDED
        and (
            requested_here(
                getattr(runtime, "asked_by", None),
                getattr(runtime, "asked_for", None),
                job.id,
            )
            or version.id in lineage
        )
    ]
    held_elsewhere = (
        _held_elsewhere_ids(job.id, held_candidates, runtimes)
        if held_candidates
        else set()
    )
    from simulate.services.public_benchmarks import (
        benchmark_release_metadata,
        benchmark_upstream_update,
    )

    payload: VersionsRead = {
        "agent": [
            _agent_item(
                version,
                runtimes.get(version.id),
                agent_default,
                parents,
                job,
                lineage,
                held_elsewhere_ids=held_elsewhere,
            )
            for version in agents
        ],
        "environment": [
            {
                **_piece_item(
                    version,
                    environment_default,
                    suite=False,
                    candidate_states=states,
                ),
                "source_kind": (version.bundle_provenance or {}).get(
                    "source_kind", "platform"
                ),
                "bundle_digest": (version.bundle_provenance or {}).get("bundle_digest"),
                "built_at": (version.bundle_provenance or {}).get("built_at"),
                "release_checks": release.get(version.id),
            }
            for version in environments
        ],
        "suite": [
            _piece_item(version, suite_default, suite=True, candidate_states=states)
            for version in suites
        ],
        "locked_versions": locked_versions.locked_version_items(job),
    }
    bench_meta = benchmark_release_metadata(job)
    if bench_meta is not None:
        payload["benchmark_release"] = bench_meta
    upstream_upd = benchmark_upstream_update(job)
    if upstream_upd is not None:
        payload["upstream_update"] = upstream_upd
    return payload


def _piece_version(
    job: HostedHarnessJob, piece: str, version_id: Any, *, load: tuple[str, ...] = ()
) -> Any:
    """One environment or suite version of this environment, with only ``load`` read."""
    model = HarnessEnvironmentVersion if piece == "environment" else HarnessSuiteVersion
    deferred = [field for field in _PIECE_DEFERRED if field not in load]
    version = (
        model.no_workspace_objects.filter(job=job, id=version_id)
        .defer(*deferred)
        .first()
    )
    if version is None:
        raise version_not_found()
    return version


def _contract(documents: Mapping[str, Any], version_id: Any) -> dict[str, Any]:
    contract = dict(_mapping(documents.get("contract"), version_id, "contract"))
    if "tools" in contract and not isinstance(contract["tools"], list):
        _malformed(version_id, "contract.tools")
    if not isinstance(contract.get("tools"), list):
        contract.pop("tools", None)
    return contract


def _digests(
    value: Any, version_id: Any = None, field: str = ""
) -> dict[str, str] | None:
    if not isinstance(value, Mapping):
        if value is not None and version_id is not None:
            _malformed(version_id, field)
        return None
    return {str(key): str(digest) for key, digest in value.items()}


def _environment_diff(
    previous: Mapping[str, Any],
    current: Mapping[str, Any],
    previous_id: Any,
    current_id: Any,
) -> dict[str, Any]:
    previous_files = _digests(previous.get("file_digests"), previous_id, "file_digests")
    files = _digests(current.get("file_digests"), current_id, "file_digests")
    known = previous_files is not None and files is not None
    previous_goals = previous.get("sub_goal_digests")
    goals = current.get("sub_goal_digests")
    return diffs.environment_diff(
        previous_contract=_contract(previous, previous_id),
        contract=_contract(current, current_id),
        previous_sub_goals=_digests(previous_goals, previous_id, "sub_goal_digests")
        or {},
        sub_goals=_digests(goals, current_id, "sub_goal_digests") or {},
        previous_files=previous_files if known else None,
        files=files or {},
        previous_actors=previous.get("actor_digests"),
        actors=current.get("actor_digests"),
        previous_actor_names=previous.get("actor_names"),
        actor_names=current.get("actor_names"),
    )


def _scenarios(
    documents: Mapping[str, Any], version_id: Any
) -> list[Mapping[str, Any]]:
    scenarios = documents.get("scenarios")
    if not isinstance(scenarios, list):
        if scenarios is not None:
            _malformed(version_id, "scenarios")
        return []
    kept = [one for one in scenarios if isinstance(one, Mapping)]
    if len(kept) != len(scenarios):
        _malformed(version_id, "scenarios[]")
    return kept


def _agent_facts(
    runtime: HarnessAgentVersionRuntime, *, names_only: bool
) -> dict[str, Any]:
    version_id = runtime.agent_version_id
    fingerprints = (
        _digests(runtime.credential_fingerprints, version_id, "credential_fingerprints")
        or {}
    )
    names = runtime.credential_names
    names = [str(name) for name in names] if isinstance(names, list) else []
    # Provider keys are fingerprinted only, while a legacy row names them.
    names = sorted({*names, *fingerprints})
    source = _mapping(runtime.source, version_id, "source")
    return {
        "source": {"kind": runtime.source_kind, **source},
        "prompt_hash": runtime.prompt_hash,
        # A legacy row has names but no fingerprints, so a pair with one compares names
        # only: added and removed variables, never a value or a "changed".
        "credential_fingerprints": (
            dict.fromkeys(names, "") if names_only else fingerprints
        ),
    }


def _stored_diff(value: Any, version_id: Any) -> Mapping[str, Any] | None:
    if value is not None and not isinstance(value, Mapping):
        _malformed(version_id, "diff")
        return None
    return value


def _agent_diff(
    job: HostedHarnessJob, version_id: Any, against_id: Any | None
) -> dict[str, Any]:
    from simulate.services.harness_versioning.backfill import effective_runtime

    wanted = [version_id] if against_id is None else [version_id, against_id]
    versions = {str(version.id): version for version in _agent_versions(job, wanted)}
    version = versions.get(str(version_id))
    if version is None or (against_id is not None and str(against_id) not in versions):
        raise version_not_found()
    runtimes = _runtimes(job, versions.values(), with_diff=against_id is None)
    runtime = runtimes.get(version.id)
    if against_id is None:
        if runtime is None:
            return {"summary": "", "diff": None}
        diff = _stored_diff(runtime.diff, version.id)
        return {"summary": runtime.summary or "", "diff": diff}
    other = runtimes.get(versions[str(against_id)].id)
    if runtime is None or other is None:
        return {"summary": "", "diff": None}
    # A legacy row is shared: it stands for this environment's own facts.
    runtime = effective_runtime(job, runtime)
    other = effective_runtime(job, other)
    names_only = not (
        _digests(runtime.credential_fingerprints)
        and _digests(other.credential_fingerprints)
    )
    return {
        "summary": "",
        "diff": diffs.agent_diff(
            _agent_facts(other, names_only=names_only),
            _agent_facts(runtime, names_only=names_only),
        ),
    }


def version_diff(
    job: HostedHarnessJob, piece: str, version_id: Any, against_id: Any | None = None
) -> dict[str, Any]:
    """A version against its parent, or against another version of the same piece."""
    if piece not in PIECES:
        raise version_not_found()
    if piece == "agent":
        return _agent_diff(job, version_id, against_id)
    if against_id is None:
        version = _piece_version(job, piece, version_id, load=("diff", "snapshot_diff"))
        diff = _stored_diff(version.diff, version.id)
        return {"summary": version.summary or "", "diff": diff, **_draft_edits(version)}
    version = _piece_version(
        job, piece, version_id, load=("documents", "snapshot_diff")
    )
    other = _piece_version(job, piece, against_id, load=("documents",))
    previous = _mapping(other.documents, other.id, "documents")
    current = _mapping(version.documents, version.id, "documents")
    if piece == "environment":
        diff = _environment_diff(
            with_actor_digests(other, previous),
            with_actor_digests(version, current),
            other.id,
            version.id,
        )
        return {
            "summary": diffs.summarize_environment(diff),
            "diff": diff,
            **_draft_edits(version),
        }
    diff = diffs.suite_diff(
        _scenarios(previous, other.id),
        _scenarios(current, version.id),
        removed_reason="not in this version",
        dropped=current.get("dropped"),
        was_dropped=previous.get("dropped"),
    )
    return {
        "summary": diffs.summarize_suite(diff),
        "diff": diff,
        **_draft_edits(version),
    }


def _draft_edits(version: Any) -> dict[str, Any]:
    """Whether a rebuild made someone's unsaved edits live with this version, and
    what they were (the default before it, against that draft)."""
    included = bool(version.includes_draft_edits)
    return {
        "includes_draft_edits": included,
        "snapshot_diff": version.snapshot_diff if included else None,
    }


class SuiteMemberPage(TypedDict):
    items: list[dict[str, Any]]
    next: str | None
    total: int


def _members_of(suite: Any) -> QuerySet:
    return HarnessSuiteMember.no_workspace_objects.filter(suite_version=suite).order_by(
        "number", "scenario_key"
    )


def _member_rows(suite: Any, members: QuerySet) -> list[dict[str, Any]]:
    rows = list(
        members.values(
            "scenario_key",
            "number",
            name=KeyTextTransform("name", "content"),
            use_case=KeyTextTransform("use_case", "content"),
            shape=Func(F("content"), function="jsonb_typeof", output_field=CharField()),
        )
    )
    if any(member["shape"] not in (None, "object", "null") for member in rows):
        _malformed(suite.id, "members.content")
    return [
        {
            "scenario_key": member["scenario_key"],
            "number": member["number"],
            "name": member["name"] or "",
            "use_case": member["use_case"] or "",
        }
        for member in rows
    ]


def suite_members(job: HostedHarnessJob, version_id: Any) -> list[dict[str, Any]]:
    suite = _piece_version(job, "suite", version_id)
    return _member_rows(suite, _members_of(suite))


def suite_member_page(
    job: HostedHarnessJob,
    version_id: Any,
    *,
    hidden: Collection[str],
    search: str = "",
    limit: int = SUITE_MEMBERS_PAGE,
    cursor: int = 0,
    split: str | None = None,
    agent_version_id: Any = None,
    environment_version_id: Any = None,
) -> SuiteMemberPage:
    """One page of a suite version's members matching ``search`` (key, name or use
    case), without the ``hidden`` ones; ``cursor`` is the count already read and
    ``total`` counts every match. A ``split`` keeps only the scenarios the run plan
    names for it on this suite version with the same agent and environment version
    picks, and is refused as the run plan refuses it."""
    suite = _piece_version(job, "suite", version_id)
    members = _members_of(suite).exclude(scenario_key__in=hidden)
    if split is not None:
        picks = VersionPicks(
            agent_version_id=agent_version_id,
            environment_version_id=environment_version_id,
            suite_version_id=suite.id,
        )
        members = members.filter(scenario_key__in=_split_keys(job, picks, split))
    if search:
        members = members.filter(
            Q(scenario_key__icontains=search)
            | Q(content__name__icontains=search)
            | Q(content__use_case__icontains=search)
        )
    rows = _member_rows(suite, members[cursor : cursor + limit + 1])
    return {
        "items": rows[:limit],
        "next": str(cursor + limit) if len(rows) > limit else None,
        "total": members.count(),
    }


def _split_keys(job: HostedHarnessJob, picks: VersionPicks, split: str) -> list[str]:
    """The scenarios a run of ``split`` on these picks would run, as the run plan
    resolves them: the same pins, refused as the run plan refuses them; an absent
    pick is the default. Pins resolve with ``documents=actors_enabled()``, as a run
    does; a list read never runs the agent, so its credential blob is not read."""
    from simulate.services.harness_versioning.locked_versions import select_split

    pins = resolve_run_pins(
        job,
        picks=picks,
        credential_blob=False,
        documents=actors_enabled(),
    )
    return select_split(job, pins, split, None).scenario_keys


def _agent_git_fields(
    source_kind: Any,
    runtime_source: Any,
    run_source: Any,
) -> dict[str, str]:
    """Git branch/tag and commit SHA for a GitHub-backed agent version; empty for
    other source kinds so non-GitHub labels stay compact."""
    is_github = source_kind == HarnessAgentVersionRuntime.SourceKind.GITHUB or (
        isinstance(run_source, Mapping) and run_source.get("kind") == "github"
    )
    if not is_github:
        return {}
    rt = runtime_source if isinstance(runtime_source, Mapping) else {}
    rs = run_source if isinstance(run_source, Mapping) else {}
    git_ref = short_ref(rs.get("ref") or rt.get("ref"))
    commit_sha = str(rs.get("commit_sha") or rt.get("commit_sha") or "").strip() or None
    fields: dict[str, str] = {}
    if git_ref:
        fields["git_ref"] = git_ref
    if commit_sha:
        fields["commit_sha"] = commit_sha
    return fields


def run_version_labels(
    execution_ids: Iterable[Any], *, readiness: bool = False
) -> dict[str, dict[str, Any]]:
    """Each hosted run's pinned agent, environment and suite version, by test execution.

    Read from the run job's own pins only, never the environment's defaults; an
    unpinned run is absent, so callers show it as before versioning. The newest live
    pinned job wins, as in the run's results. ``agent_differs`` says the run's agent is
    not the one its environment version was built with. ``split`` is the split the run
    ran, and ``locked_version`` the locked version it recorded at start; ``locked``
    says whether that one is locked still. With ``readiness``, each also carries
    ``capability_snapshot``: the readiness the run was created with, and
    ``readiness_selection``: the cases it held back.
    """
    ids = [one for one in execution_ids if one]
    if not ids:
        return {}
    jobs = (
        HostedHarnessJob.no_workspace_objects.filter(test_execution_id__in=ids)
        # A split run of an environment started from a prebuilt one records its lock
        # and no pins.
        .exclude(
            environment_version__isnull=True,
            suite_version__isnull=True,
            locked_version__isnull=True,
            payload__metadata__release_versions__isnull=True,
        )
        .order_by("created_at")
    )
    rows = jobs.values_list(
        "test_execution_id",
        "environment_version_id",
        "environment_version__version_number",
        "suite_version_id",
        "suite_version__version_number",
        "agent_version_id",
        "agent_version__version_name",
        "agent_version__version_number",
        "agent_version__harness_runtime__source_kind",
        "agent_version__harness_runtime__source",
        "payload__source",
        "environment_version__agent_version_id",
        "split",
        "locked_version_id",
        "locked_version__label",
        "locked_version__unlocked_at",
        "payload__metadata__release_versions",
    )
    from simulate.services.harness_readiness.report import snapshot_as_read

    snapshots = (
        {
            str(one): (snapshot, selection)
            for one, snapshot, selection in jobs.values_list(
                "test_execution_id",
                "capability_snapshot",
                "payload__metadata__readiness_selection",
            )
        }
        if readiness
        else {}
    )
    out: dict[str, dict[str, Any]] = {}
    for (
        execution_id,
        env_id,
        env_number,
        suite_id,
        suite_number,
        agent_id,
        agent_name,
        agent_number,
        agent_source_kind,
        agent_runtime_source,
        run_source,
        built_with,
        split,
        locked_version_id,
        locked_label,
        unlocked_at,
        release_versions,
    ) in rows:
        rel = release_versions if isinstance(release_versions, Mapping) else {}
        env_ref = (
            {"id": str(env_id), "label": _label(env_number)}
            if env_id
            else (rel.get("environment") if locked_version_id is None else None)
        )
        suite_ref = (
            {"id": str(suite_id), "label": _label(suite_number)}
            if suite_id
            else (rel.get("suite") if locked_version_id is None else None)
        )
        agent_ref = (
            {
                "id": str(agent_id),
                "label": _agent_label(agent_name, agent_number),
                **_agent_git_fields(
                    agent_source_kind, agent_runtime_source, run_source
                ),
            }
            if agent_id
            else (rel.get("agent") if locked_version_id is None else None)
        )
        out[str(execution_id)] = {
            "environment_version": env_ref,
            "suite_version": suite_ref,
            "agent_version": agent_ref,
            "agent_differs": bool(agent_id and built_with and agent_id != built_with),
            "split": split,
            "locked_version": locked_version_ref(
                locked_version_id, locked_label, unlocked_at
            ),
            **(
                {
                    "capability_snapshot": snapshot_as_read(
                        snapshots.get(str(execution_id), (None,))[0]
                    ),
                    "readiness_selection": snapshots.get(
                        str(execution_id), (None, None)
                    )[1],
                }
                if readiness
                else {}
            ),
        }
    return out
