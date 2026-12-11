"""How "Fix my agent" handles each kind of agent: where its editable source comes from, how a
candidate becomes an agent version, how a check run runs it, and how it becomes the default.

The services pick the kind once per call through ``agent_kind`` and never branch on it. A new
kind is one more class in ``AGENT_KINDS``.
"""

import io
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol, TypedDict

from django.db.models import Exists, OuterRef, Q, QuerySet

from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.pydantic_schemas.agent_fix import Surface
from simulate.services.harness_agent_versions import (
    create_agent_version,
    make_default,
    preflight_agent_version,
)
from simulate.services.harness_versioning.assembly import certify_enabled
from simulate.services.harness_versioning.versions import versioning_enabled
from simulate.services.hosted_harness import HostedHarnessError, VersionPicks
from simulate.services.hosted_harness_gateway import (
    HostedSourceAcquirer,
    SourceSymlink,
    store_source_archive,
)

if TYPE_CHECKING:
    from django_stubs_ext import WithAnnotations


class AgentKind(Protocol):
    # The parts of the agent a fix may change; launch refuses any other.
    surfaces: frozenset[Surface]

    def handles(self, environment: HostedHarnessJob) -> bool: ...

    def pickable(
        self, environments: QuerySet[HostedHarnessJob]
    ) -> QuerySet[HostedHarnessJob]:
        """The environments among ``environments`` an epoch can be run on once they are
        ready: those this kind handles, and those whose own source it would handle that
        have no agent version yet. In one query."""
        ...

    def require_available(self) -> None:
        """Refuse, with the reason, when this deployment cannot fix this kind of agent."""
        ...

    def base_version_id(self, source_run: HostedHarnessJob) -> Any: ...

    def source_archive(self, source_run: HostedHarnessJob) -> bytes:
        """The agent's editable files as the run ran them, as a `source/`-rooted tar.gz."""
        ...

    def prepare_candidate(
        self,
        fix_run: AgentFixRun,
        files: dict[str, bytes | SourceSymlink],
        attempt: int,
    ) -> dict[str, Any]:
        """Validate and store what the candidate's version needs, before any lock is taken."""
        ...

    def candidate_version(
        self, fix_run: AgentFixRun, prepared: dict[str, Any], attempt: int
    ) -> AgentVersion:
        """A new version of the agent from what was prepared, never the default. Runs inside
        the caller's transaction: database work only."""
        ...

    def check(self, version: AgentVersion) -> str:
        """Make the version runnable and return its check status ("passed" when it is)."""
        ...

    def run_options(
        self, fix_run: AgentFixRun, agent_version_id: str
    ) -> dict[str, Any]:
        """The arguments that make a check run run this version."""
        ...

    def make_default(self, candidate: AgentFixCandidate, *, user: Any) -> str: ...


class VersionedSourceAgent:
    """An uploaded or GitHub agent on an environment with agent versions: candidates are
    archive versions, picked per run with the failed run's environment and scenario versions."""

    EDITABLE = {
        HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        HarnessAgentVersionRuntime.SourceKind.GITHUB,
    }
    # The worker edits the agent's own files, so every part is open to it.
    surfaces = frozenset(Surface)

    def handles(self, environment: HostedHarnessJob) -> bool:
        return HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=environment.agent_version_id, source_kind__in=self.EDITABLE
        ).exists()

    def pickable(
        self, environments: QuerySet[HostedHarnessJob]
    ) -> QuerySet[HostedHarnessJob]:
        editable = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            source_kind__in=self.EDITABLE
        ).values("agent_version_id")
        # With no agent version (still building, or made before they were kept), the
        # environment's own source says what its agent is.
        return environments.filter(
            Q(agent_version_id__in=editable)
            | Q(
                agent_version__isnull=True,
                payload__source__kind__in=[kind.value for kind in self.EDITABLE],
            )
        )

    def require_available(self) -> None:
        if not versioning_enabled() or not certify_enabled():
            raise HostedHarnessError(
                "fix_unavailable",
                "Epoch needs agent versions and new version builds turned on",
                status_code=422,
            )

    def base_version_id(self, source_run: HostedHarnessJob) -> Any:
        return source_run.agent_version_id or source_run.environment.agent_version_id

    def source_archive(self, source_run: HostedHarnessJob) -> bytes:
        return HostedSourceAcquirer().acquire(source_run)[0]

    def prepare_candidate(
        self,
        fix_run: AgentFixRun,
        files: dict[str, bytes | SourceSymlink],
        attempt: int,
    ) -> dict[str, Any]:
        stored = store_source_archive(
            fix_run.organization,
            [
                data if isinstance(data, SourceSymlink) else io.BytesIO(data)
                for data in files.values()
            ],
            list(files),
            f"fix-{fix_run.id}-{attempt}",
        )
        return {
            "source": {"kind": "archive", "archive_artifact_id": stored["source_id"]},
            "source_fingerprint": stored["source_fingerprint"],
        }

    def candidate_version(
        self, fix_run: AgentFixRun, prepared: dict[str, Any], attempt: int
    ) -> AgentVersion:
        base = fix_run.base_agent_version
        return create_agent_version(
            base.agent_definition,
            parent=base,
            env=fix_run.environment,
            source=prepared["source"],
            trigger=HarnessAgentVersionRuntime.Trigger.FIX,
            activate=False,
            source_fingerprint=prepared["source_fingerprint"],
        )

    def check(self, version: AgentVersion) -> str:
        # A run can pick only a version that passed its check (credentials and source); a
        # pending check is run again, so a retried upload finishes what a failed one began.
        return preflight_agent_version(version, activate=False).status

    def run_options(
        self, fix_run: AgentFixRun, agent_version_id: str
    ) -> dict[str, Any]:
        source_run = fix_run.source_run
        return {
            "picks": VersionPicks(
                agent_version_id=agent_version_id,
                environment_version_id=source_run.environment_version_id,
                # The fix's own suite once it wrote variations, else the failed run's.
                suite_version_id=fix_run.suite_version_id
                or source_run.suite_version_id,
            )
        }

    def make_default(self, candidate: AgentFixCandidate, *, user: Any) -> str:
        # A GitHub agent's source is its repository: an archive version made the default
        # there drifts from the branch, and the next sync from the repository replaces it.
        if HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=candidate.fix_run.base_agent_version_id,
            source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
        ).exists():
            raise HostedHarnessError(
                "fix_github_use_pull_request",
                "A GitHub agent changes through its repository: apply the candidate's patch"
                " there",
                status_code=422,
            )
        # Only over the version the fix was made on: a default that moved since would
        # lose that change.
        return make_default(
            candidate.agent_version,
            candidate.fix_run.environment,
            user=user,
            expected_default_id=candidate.fix_run.base_agent_version_id,
        )


AGENT_KINDS: list[AgentKind] = [VersionedSourceAgent()]


def pickable_environments(
    environments: QuerySet[HostedHarnessJob],
) -> QuerySet[HostedHarnessJob]:
    """The environments among ``environments`` an epoch can be picked for: an agent some
    kind handles, with or without its agent version yet."""
    found = environments.none()
    for kind in AGENT_KINDS:
        found = found | kind.pickable(environments)
    return found


class EpochPickable(TypedDict):
    epoch_pickable: bool


def epoch_pickable_ids(
    environments: Sequence[HostedHarnessJob],
) -> set[Any]:
    """Ids among ``environments`` an epoch can be picked for, in one indexed batch query.

    Restates ``VersionedSourceAgent.pickable`` for one batch; keep it in step with
    ``pickable_environments`` when an agent kind is added.
    """
    if not environments:
        return set()
    editable_values = {kind.value for kind in VersionedSourceAgent.EDITABLE}
    version_ids = {
        env.agent_version_id for env in environments if env.agent_version_id is not None
    }
    editable_versions = (
        set(
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id__in=version_ids,
                source_kind__in=VersionedSourceAgent.EDITABLE,
            ).values_list("agent_version_id", flat=True)
        )
        if version_ids
        else set()
    )
    pickable: set[Any] = set()
    for env in environments:
        if env.agent_version_id is not None:
            if env.agent_version_id in editable_versions:
                pickable.add(env.id)
        else:
            source = (env.payload or {}).get("source")
            if isinstance(source, dict) and source.get("kind") in editable_values:
                pickable.add(env.id)
    return pickable


def with_epoch_pickable(
    environments: QuerySet[HostedHarnessJob],
) -> "QuerySet[WithAnnotations[HostedHarnessJob, EpochPickable]]":
    """``environments`` annotated ``epoch_pickable``, in the same query."""
    return environments.annotate(
        epoch_pickable=Exists(
            pickable_environments(
                HostedHarnessJob.no_workspace_objects.filter(id=OuterRef("id"))
            )
        )
    )


def pickable_kind(environment: HostedHarnessJob) -> AgentKind | None:
    """The kind an epoch on ``environment`` would run as, read without its agent version;
    None for an agent no kind can change."""
    one = HostedHarnessJob.no_workspace_objects.filter(id=environment.id)
    for kind in AGENT_KINDS:
        if kind.pickable(one).exists():
            return kind
    return None


def not_editable() -> HostedHarnessError:
    return HostedHarnessError(
        "fix_agent_not_editable",
        "Epoch can change an uploaded or GitHub agent; this agent's prompt and tools"
        " run outside Future AGI",
        status_code=422,
    )


def agent_kind(environment: HostedHarnessJob) -> AgentKind:
    for kind in AGENT_KINDS:
        if kind.handles(environment):
            return kind
    raise not_editable()
