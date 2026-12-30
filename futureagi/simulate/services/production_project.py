"""The Observe tracing project an agent's production traces or calls land in.

``AgentDefinition.production_project`` is the single source of truth for every
agent kind (code, hosted voice, endpoint, and phone). All project-link writes
follow one strict global lock hierarchy to eliminate AB-BA deadlocks:
``org_project_links -> Project row -> AgentDefinition rows (by pk) -> workspace``.

For hosted agents with a live ``ObservabilityProvider``, ``provider.project`` is
kept synchronized with ``agent.production_project`` in the same atomic
transaction. For code agents, ``observability_provider`` only gates simulation
span export to the hidden simulation project, so linking and unlinking never
touch it.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import (
    BooleanField,
    Case,
    IntegerField,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.utils import timezone

from accounts.models.workspace import Workspace
from model_hub.models.ai_model import AIModel
from simulate.models import AgentDefinition
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services.agent_setup import agent_summary
from tfc.routers import force_primary
from tfc.utils.api_errors import build_error_envelope
from tracer.models.observability_provider import ObservabilityProvider, ProviderChoices
from tracer.models.project import Project, ProjectSourceChoices
from tracer.services.clickhouse.read_budget import ReadDeadline, WallCappedAnalytics
from tracer.services.clickhouse.v2.project_live_spans import project_has_live_span
from tracer.services.clickhouse.v2.query_service import V2AnalyticsQueryService
from tracer.services.observability_switch import (
    _workspace_lock_key,
    lock_org_project_links,
)
from tracer.services.simulation_project import (
    RESERVED_PROJECT_NAME_MESSAGE,
    agent_id_in_simulation_project_name,
)
from tracer.utils.helper import get_default_project_version_config

logger = structlog.get_logger(__name__)

PROJECT_NAME_LIMIT = 255
DEFAULT_SLUG_LIMIT = 245
MAX_RESERVE_ATTEMPTS = 1_000
MAX_RESERVE_RACE_RETRIES = 25
RESERVED_DOT_PREFIX = "fi.simulation."

# Providers whose managed call pollers emit VoiceCallLogs rendered by the
# simulator voice UI (Project.source == "simulator"). Code, text, endpoint, and
# phone agents emit standard OTLP traces (Project.source == "prototype").
HOSTED_VOICE_PROVIDERS = frozenset(
    {
        ProviderChoices.VAPI.value,
        ProviderChoices.RETELL.value,
        ProviderChoices.BLAND.value,
        ProviderChoices.ELEVEN_LABS.value,
        ProviderChoices.TWILIO.value,
    }
)

_HAS_TRACES_TIMEOUT_MS = 2_000
_HAS_TRACES_READ_SETTINGS = {
    "max_threads": 2,
    "max_block_size": 8_192,
    "read_overflow_mode": "throw",
    "max_bytes_to_read": 256 * 1024 * 1024,
    "max_memory_usage": 256 * 1024 * 1024,
    "max_result_rows": 1,
    "max_result_bytes": 1024 * 1024,
    "result_overflow_mode": "throw",
    "timeout_overflow_mode": "throw",
}

_OTHER_DEFAULT_IGNORABLE_CODE_POINTS = frozenset(
    {
        0x034F,  # COMBINING GRAPHEME JOINER
        0x115F,  # HANGUL CHOSEONG FILLER
        0x1160,  # HANGUL JUNGSEONG FILLER
        0x17B4,  # KHMER VOWEL INHERENT AQ
        0x17B5,  # KHMER VOWEL INHERENT AA
        0x180B,  # MONGOLIAN FREE VARIATION SELECTOR ONE
        0x180C,  # MONGOLIAN FREE VARIATION SELECTOR TWO
        0x180D,  # MONGOLIAN FREE VARIATION SELECTOR THREE
        0x180F,  # MONGOLIAN FREE VARIATION SELECTOR FOUR
        0x3164,  # HANGUL FILLER
        0xFFA0,  # HALFWIDTH HANGUL FILLER
    }
)


class ProductionProjectError(Exception):
    """A tracing project link, reserve, or unlink request was refused."""


class ProductionProjectConflict(ProductionProjectError):
    """The chosen Observe project is already linked to another agent."""

    def __init__(
        self,
        message: str,
        *,
        linked_agent_id: uuid.UUID,
        linked_agent_name: str,
        active_poller: bool,
        code: str = "project_already_linked",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.linked_agent_id = linked_agent_id
        self.linked_agent_name = linked_agent_name
        self.active_poller = active_poller


@dataclass(frozen=True)
class ProductionProjectSelection:
    """Explicit tracing project fields parsed from a connect, create, or edit request."""

    project_id: uuid.UUID | None = None
    project_name: str | None = None
    reserve_project: bool = False
    confirm_move: bool = False
    project_id_provided: bool = False

    @property
    def has_any(self) -> bool:
        return (
            self.project_id is not None
            or self.project_name is not None
            or self.reserve_project
            or self.project_id_provided
        )


def extract_project_selection(
    validated: Mapping[str, Any],
    raw_data: Mapping[str, Any] | None = None,
) -> ProductionProjectSelection:
    """Extract normalized project-selection fields from serializer validated data."""
    provided = (
        "production_project_id" in raw_data
        if isinstance(raw_data, Mapping)
        else "production_project_id" in validated
    )
    return ProductionProjectSelection(
        project_id=validated.get("production_project_id"),
        project_name=validated.get("production_project_name"),
        reserve_project=bool(validated.get("reserve_project", False)),
        confirm_move=bool(validated.get("confirm_move", False)),
        project_id_provided=provided,
    )


def conflict_body(error: ProductionProjectConflict) -> dict[str, Any]:
    """Build the standard 409 error envelope for a project-already-linked conflict."""
    return build_error_envelope(
        str(error),
        status_code=409,
        code=error.code,
        extra={
            "linked_agent": {
                "id": str(error.linked_agent_id),
                "name": error.linked_agent_name,
            },
            "active_poller": error.active_poller,
        },
    )


def _is_variation_selector(codepoint: int) -> bool:
    return (0xFE00 <= codepoint <= 0xFE0F) or (0xE0100 <= codepoint <= 0xE01EF)


def _has_visible_rune(value: str) -> bool:
    """Mirror ``fi-collector/pkg/auth/projectheader.go:hasVisibleRune``."""
    for ch in value:
        cp = ord(ch)
        cat = unicodedata.category(ch)
        blank = (
            ch.isspace()
            or cat.startswith("M")
            or cat == "Cf"
            or cp in _OTHER_DEFAULT_IGNORABLE_CODE_POINTS
            or _is_variation_selector(cp)
            or cp in (0x2800, 0x1D159)
        )
        if not blank:
            return True
    return False


def is_reserved_project_name(name: str) -> bool:
    """Whether ``name`` is reserved for hidden simulation projects."""
    if agent_id_in_simulation_project_name(name) is not None:
        return True
    return name.lower().startswith(RESERVED_DOT_PREFIX)


def validate_project_name(name: str) -> str:
    """Validate a project name against ``fi-collector/pkg/auth/projectheader.go``."""
    if not isinstance(name, str):
        raise ProductionProjectError("Project name must be a string.")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ProductionProjectError("Project name is not valid UTF-8.") from exc
    if len(name) > PROJECT_NAME_LIMIT:
        raise ProductionProjectError(
            f"Project name cannot be longer than {PROJECT_NAME_LIMIT} characters."
        )
    for ch in name:
        if unicodedata.category(ch) == "Cc":
            raise ProductionProjectError(
                "Project name cannot contain control characters."
            )
    if not _has_visible_rune(name):
        raise ProductionProjectError(
            "Project name must contain at least one visible character."
        )
    if is_reserved_project_name(name):
        raise ProductionProjectError(RESERVED_PROJECT_NAME_MESSAGE)
    return name


def slugify_project_name(agent_name: str) -> str:
    """Derive the default URL-safe tracing project slug from an agent name."""
    slug = re.sub(r"[^a-z0-9]+", "-", (agent_name or "").lower()).strip("-")[
        :DEFAULT_SLUG_LIMIT
    ]
    return slug or "agent"


def _acquire_xact_lock(key: int) -> None:
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [key])


def _lock_workspace(organization: Any, workspace_id: uuid.UUID) -> None:
    # Share the exact advisory lock key used by observability_switch so
    # concurrent reservations and legacy switch turn-ons serialize cleanly.
    _acquire_xact_lock(_workspace_lock_key(organization, str(workspace_id)))


def lock_project_row(
    organization_id: uuid.UUID, project_id: uuid.UUID
) -> Project | None:
    """Lock a candidate ``Project`` row before acquiring ``AgentDefinition`` locks."""
    return (
        Project.no_workspace_objects.using("default")
        .select_for_update(no_key=True, of=("self",))
        .select_related("workspace")
        .filter(id=project_id, organization_id=organization_id)
        .first()
    )


def _resolve_workspace(
    organization_id: uuid.UUID,
    agent_workspace_id: uuid.UUID | None,
    request_workspace: Workspace | None = None,
) -> tuple[uuid.UUID, bool]:
    """Return ``(workspace_id, is_default)`` matching collector resolution."""
    if agent_workspace_id is not None:
        is_default = (
            Workspace.no_workspace_objects.using("default")
            .filter(id=agent_workspace_id, is_default=True)
            .exists()
        )
        return agent_workspace_id, is_default
    if request_workspace is not None and not request_workspace.is_default:
        return request_workspace.id, False
    default_id = (
        Workspace.no_workspace_objects.using("default")
        .filter(organization_id=organization_id, is_default=True, is_active=True)
        .values_list("id", flat=True)
        .first()
    )
    if default_id is None:
        raise ProductionProjectError(
            "This organization has no active default workspace."
        )
    return default_id, True


def resolve_workspace_id(
    organization_id: uuid.UUID,
    agent_workspace_id: uuid.UUID | None,
    request_workspace: Workspace | None = None,
) -> uuid.UUID:
    """Resolve the concrete workspace UUID for project creation (collector parity)."""
    workspace_id, _ = _resolve_workspace(
        organization_id, agent_workspace_id, request_workspace
    )
    return workspace_id


def _reserved_project_source(agent_definition: AgentDefinition) -> str:
    """Hosted voice agents keep ``source="simulator"`` (voice UI switch)."""
    provider = (agent_definition.provider or "").strip().lower()
    if (
        agent_definition.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        and provider in HOSTED_VOICE_PROVIDERS
    ):
        return ProjectSourceChoices.SIMULATOR.value
    return ProjectSourceChoices.PROTOTYPE.value


def _is_source_agent(agent_definition: AgentDefinition) -> bool:
    return agent_summary(agent_definition.id).kind == "source"


def linked_agents(project_id: Any, organization_id: Any) -> QuerySet[AgentDefinition]:
    """Agents linked to a project, best first.

    A ``production_project`` link ranks ahead of an active hosted
    ``observability_provider`` link; code agents (``agent_kind == "source"``)
    are left out of the provider branch since their provider is the simulation
    export project. ``live_provider_link`` says whether the provider branch
    matched. Ties break by ``-updated_at`` then ``-id``. Both arguments may be
    ``OuterRef`` expressions.
    """
    stored_setups = AgentVersionSetup.no_workspace_objects.filter(
        agent_version__agent_definition=OuterRef("pk"),
        agent_version__deleted=False,
        status=AgentVersionSetup.Status.STORED,
    ).order_by("-agent_version__version_number")
    live_provider = Q(
        observability_provider__project_id=project_id,
        observability_provider__enabled=True,
        observability_provider__deleted=False,
    ) & (Q(_agent_kind__isnull=True) | ~Q(_agent_kind="source"))
    return (
        AgentDefinition.no_workspace_objects.annotate(
            _agent_kind=Subquery(stored_setups.values("agent_kind")[:1]),
        )
        .filter(
            Q(production_project_id=project_id) | live_provider,
            organization_id=organization_id,
        )
        .annotate(
            _link_priority=Case(
                When(production_project_id=project_id, then=Value(0)),
                default=Value(1),
                output_field=IntegerField(),
            ),
            live_provider_link=Case(
                When(live_provider, then=Value(True)),
                default=Value(False),
                output_field=BooleanField(),
            ),
        )
        .order_by("_link_priority", "-updated_at", "-id")
    )


def _has_active_hosted_poller(
    agent_definition: AgentDefinition,
    project_id: uuid.UUID | None = None,
    *,
    is_source: bool | None = None,
) -> bool:
    """Whether ``agent_definition`` has an active hosted call poller.

    Code agents' ``observability_provider`` only gates simulation span export
    to their hidden simulation project, never production call polling.
    """
    row = agent_definition.observability_provider
    if row is None or not row.enabled or row.deleted:
        return False
    if row.project.deleted:
        return False
    if project_id is not None and row.project_id != project_id:
        return False
    source_flag = _is_source_agent(agent_definition) if is_source is None else is_source
    return not source_flag


def _sync_hosted_provider_project(
    locked: AgentDefinition,
    project: Project,
    *,
    now: Any,
    caller_agent: AgentDefinition | None = None,
    is_source: bool | None = None,
) -> None:
    """Keep a hosted agent's live ``ObservabilityProvider.project`` in sync."""
    row = locked.observability_provider
    source_flag = _is_source_agent(locked) if is_source is None else is_source
    if row is None or row.deleted or source_flag:
        return
    if row.project_id == project.id:
        return
    ObservabilityProvider.no_workspace_objects.using("default").filter(
        pk=row.pk, deleted=False
    ).update(project=project, updated_at=now)
    row.project = project
    if (
        caller_agent is not None
        and AgentDefinition.observability_provider.is_cached(caller_agent)
        and caller_agent.observability_provider is not None
        and caller_agent.observability_provider.pk == row.pk
    ):
        caller_agent.observability_provider.project = project


def _workspace_name_filter(workspace_id: uuid.UUID, *, is_default_workspace: bool) -> Q:
    if is_default_workspace:
        return Q(workspace_id=workspace_id) | Q(workspace__isnull=True)
    return Q(workspace_id=workspace_id)


def _project_name_taken(
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID,
    name: str,
    *,
    is_default_workspace: bool = False,
) -> bool:
    return (
        Project.no_workspace_objects.using("default")
        .filter(
            _workspace_name_filter(
                workspace_id, is_default_workspace=is_default_workspace
            ),
            name=name,
            trace_type="observe",
            organization_id=organization_id,
            deleted=False,
        )
        .exists()
    )


def _taken_project_names(
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID,
    *,
    prefix: str,
    is_default_workspace: bool,
) -> set[str]:
    return set(
        Project.no_workspace_objects.using("default")
        .filter(
            _workspace_name_filter(
                workspace_id, is_default_workspace=is_default_workspace
            ),
            name__startswith=prefix,
            trace_type="observe",
            organization_id=organization_id,
            deleted=False,
        )
        .values_list("name", flat=True)
    )


def _candidate_name(base: str, index: int) -> str:
    if index == 1:
        return base
    suffix = f"-{index}"
    return f"{base[: PROJECT_NAME_LIMIT - len(suffix)]}{suffix}"


def _project_matches_scope(
    project: Project,
    *,
    agent_definition: AgentDefinition,
    workspace: Workspace | None,
) -> bool:
    if (
        project.deleted
        or project.trace_type != "observe"
        or project.simulation_agent_id is not None
        or project.organization_id != agent_definition.organization_id
    ):
        return False
    if agent_definition.workspace_id is not None:
        return project.workspace_id == agent_definition.workspace_id
    if workspace is not None and not workspace.is_default:
        return project.workspace_id == workspace.id
    if project.workspace_id is None:
        return True
    return bool(project.workspace is not None and project.workspace.is_default)


def _refuse_environment_owned(locked: AgentDefinition) -> None:
    """Refuse a production-project write for an agent an environment made."""
    from simulate.services.harness_agent_versions import environment_owned
    from simulate.services.hosted_harness import HostedHarnessError

    # Read on the primary under the agent's row lock, which making a version of it
    # also takes, so an environment taking it after the caller's check is refused.
    with force_primary():
        owned = environment_owned(locked.pk)
    if owned:
        raise HostedHarnessError(
            "managed_by_environment",
            "An environment manages this agent; change it from there",
            status_code=409,
        )


def reserve_production_project(
    *,
    agent_definition: AgentDefinition,
    name: str | None = None,
    workspace: Workspace | None = None,
    user_id: str | None = None,
    allow_environment_owned: bool = False,
) -> Project:
    """Create a new empty Observe project and link it as the agent's production project."""
    base_name = (
        validate_project_name(name)
        if name is not None
        else slugify_project_name(agent_definition.agent_name)
    )
    with transaction.atomic():
        lock_org_project_links(agent_definition.organization_id)
        locked = (
            AgentDefinition.no_workspace_objects.using("default")
            .select_for_update(no_key=True, of=("self",))
            .select_related("observability_provider__project", "organization")
            .get(pk=agent_definition.pk)
        )
        if not allow_environment_owned:
            _refuse_environment_owned(locked)
        locked_is_source = _is_source_agent(locked)
        if _has_active_hosted_poller(locked, is_source=locked_is_source):
            raise ProductionProjectError(
                "Turn off observability before creating a new tracing project for this agent."
            )
        workspace_id, is_default_workspace = _resolve_workspace(
            locked.organization_id, locked.workspace_id, workspace
        )
        _lock_workspace(locked.organization, workspace_id)
        source = _reserved_project_source(locked)
        prefix = base_name[: PROJECT_NAME_LIMIT - len(f"-{MAX_RESERVE_ATTEMPTS}")]
        taken = _taken_project_names(
            locked.organization_id,
            workspace_id,
            prefix=prefix,
            is_default_workspace=is_default_workspace,
        )
        project: Project | None = None
        race_retries = 0
        for index in range(1, MAX_RESERVE_ATTEMPTS + 1):
            candidate = _candidate_name(base_name, index)
            if is_reserved_project_name(candidate) or candidate in taken:
                continue
            if agent_id_in_simulation_project_name(candidate) is not None:
                raise ProductionProjectError(RESERVED_PROJECT_NAME_MESSAGE)
            try:
                with transaction.atomic():
                    project = Project.no_workspace_objects.create(
                        name=candidate,
                        trace_type="observe",
                        organization_id=locked.organization_id,
                        workspace_id=workspace_id,
                        model_type=AIModel.ModelTypes.GENERATIVE_LLM,
                        config=get_default_project_version_config(),
                        user_id=user_id or None,
                        source=source,
                    )
                break
            except (IntegrityError, ValidationError):
                # Project.save() runs full_clean() (raising ValidationError on
                # unique conflict) before DB INSERT (raising IntegrityError).
                # Only advance on a genuine name collision; re-raise unrelated errors.
                if not _project_name_taken(
                    locked.organization_id,
                    workspace_id,
                    candidate,
                    is_default_workspace=is_default_workspace,
                ):
                    raise
                taken.add(candidate)
                race_retries += 1
                if race_retries >= MAX_RESERVE_RACE_RETRIES:
                    break
        if project is None:
            raise ProductionProjectError(
                "Could not reserve a unique tracing project name in this workspace."
            )
        now = timezone.now()
        AgentDefinition.no_workspace_objects.using("default").filter(
            pk=locked.pk
        ).update(production_project=project, updated_at=now)
        _sync_hosted_provider_project(
            locked,
            project,
            now=now,
            caller_agent=agent_definition,
            is_source=locked_is_source,
        )
        agent_definition.production_project = project
    logger.info(
        "production_project_reserved",
        agent_definition_id=str(agent_definition.id),
        project_id=str(project.id),
        source=source,
    )
    return project


def link_production_project(
    *,
    agent_definition: AgentDefinition,
    project_id: uuid.UUID | None,
    workspace: Workspace | None,
    confirm_move: bool = False,
    allow_environment_owned: bool = False,
) -> Project | None:
    """Point any agent at an Observe project of its workspace, or clear the link."""
    from simulate.services.harness_agent_versions import environment_owned
    from simulate.services.hosted_harness import HostedHarnessError

    with transaction.atomic():
        lock_org_project_links(agent_definition.organization_id)
        if project_id is None:
            locked = (
                AgentDefinition.no_workspace_objects.using("default")
                .select_for_update(no_key=True, of=("self",))
                .select_related("observability_provider__project")
                .get(pk=agent_definition.pk)
            )
            if not allow_environment_owned:
                _refuse_environment_owned(locked)
            locked_is_source = _is_source_agent(locked)
            if _has_active_hosted_poller(locked, is_source=locked_is_source):
                raise ProductionProjectError(
                    "Turn off observability before unlinking this agent's tracing project."
                )
            now = timezone.now()
            update_kwargs: dict[str, Any] = {
                "production_project": None,
                "updated_at": now,
            }
            if (
                locked.observability_provider is not None
                and not locked.observability_provider.deleted
                and not locked_is_source
            ):
                ObservabilityProvider.no_workspace_objects.using("default").filter(
                    pk=locked.observability_provider.pk,
                    enabled=False,
                    deleted=False,
                ).update(deleted=True, deleted_at=now, updated_at=now)
                update_kwargs["observability_provider"] = None
                agent_definition.observability_provider = None
            AgentDefinition.no_workspace_objects.using("default").filter(
                pk=locked.pk
            ).update(**update_kwargs)
            agent_definition.production_project = None
            logger.info(
                "production_project_unlinked",
                agent_definition_id=str(agent_definition.id),
                project_id=None,
            )
            return None

        # Lock Project row BEFORE any AgentDefinition row to match
        # soft_delete_projects (Project -> AgentDefinition) and prevent linking
        # a project concurrently soft-deleted.
        project = lock_project_row(agent_definition.organization_id, project_id)
        if project is None:
            raise ProductionProjectError(
                "That Observe project was not found in this workspace."
            )

        candidate_ids = set(
            AgentDefinition.no_workspace_objects.using("default")
            .filter(deleted=False)
            .filter(
                Q(production_project_id=project.id)
                | Q(
                    observability_provider__project_id=project.id,
                    observability_provider__enabled=True,
                    observability_provider__deleted=False,
                )
            )
            .values_list("pk", flat=True)
        )
        candidate_ids.add(agent_definition.pk)
        locked_rows = list(
            AgentDefinition.no_workspace_objects.using("default")
            .select_for_update(no_key=True, of=("self",))
            .select_related("observability_provider__project")
            .filter(pk__in=candidate_ids)
            .order_by("pk")
        )
        locked_by_id = {row.pk: row for row in locked_rows}
        locked = locked_by_id[agent_definition.pk]
        if not allow_environment_owned:
            _refuse_environment_owned(locked)
        if not _project_matches_scope(
            project, agent_definition=locked, workspace=workspace
        ):
            raise ProductionProjectError(
                "That Observe project was not found in this workspace."
            )

        other_candidates = [
            row for row in locked_rows if row.pk != locked.pk and not row.deleted
        ]
        is_source_by_id = {
            other.pk: _is_source_agent(other) for other in other_candidates
        }
        other_agents = [
            other
            for other in other_candidates
            if other.production_project_id == project.id
            or _has_active_hosted_poller(
                other, project_id=project.id, is_source=is_source_by_id[other.pk]
            )
        ]
        # An environment decides its agent's production project, so no other agent
        # takes that project from it, even with confirm_move.
        with force_primary():
            managed = next(
                (other for other in other_agents if environment_owned(other.pk)), None
            )
        if managed is not None:
            raise HostedHarnessError(
                "managed_by_environment",
                f"That tracing project is linked to {managed.agent_name}, which an "
                "environment manages; change it from there",
                status_code=409,
            )
        if other_agents:
            poller_owner = next(
                (
                    other
                    for other in other_agents
                    if _has_active_hosted_poller(
                        other,
                        project_id=project.id,
                        is_source=is_source_by_id[other.pk],
                    )
                ),
                None,
            )
            if poller_owner is not None:
                raise ProductionProjectConflict(
                    f"That tracing project is actively pulling calls for "
                    f"{poller_owner.agent_name}. Turn off observability on "
                    f"{poller_owner.agent_name} first.",
                    linked_agent_id=poller_owner.id,
                    linked_agent_name=poller_owner.agent_name,
                    active_poller=True,
                )
            if not confirm_move:
                primary_owner = max(other_agents, key=lambda row: row.updated_at)
                raise ProductionProjectConflict(
                    f"That tracing project is already linked to "
                    f"{primary_owner.agent_name}. Confirm to move it here.",
                    linked_agent_id=primary_owner.id,
                    linked_agent_name=primary_owner.agent_name,
                    active_poller=False,
                )
            now = timezone.now()
            moved_ids = [other.pk for other in other_agents]
            stale_provider_ids = [
                other.observability_provider_id
                for other in other_agents
                if other.observability_provider is not None
                and not other.observability_provider.deleted
                and other.observability_provider.project_id == project.id
                and not is_source_by_id[other.pk]
            ]
            if stale_provider_ids:
                ObservabilityProvider.no_workspace_objects.using("default").filter(
                    pk__in=stale_provider_ids,
                    enabled=False,
                    deleted=False,
                ).update(deleted=True, deleted_at=now, updated_at=now)
                AgentDefinition.no_workspace_objects.using("default").filter(
                    pk__in=moved_ids,
                    observability_provider_id__in=stale_provider_ids,
                ).update(observability_provider=None, updated_at=now)
            AgentDefinition.no_workspace_objects.using("default").filter(
                pk__in=moved_ids, production_project_id=project.id
            ).update(production_project=None, updated_at=now)
            logger.info(
                "production_project_moved",
                from_agent_ids=[str(pk) for pk in moved_ids],
                to_agent_id=str(locked.id),
                project_id=str(project.id),
            )
        else:
            now = timezone.now()

        AgentDefinition.no_workspace_objects.using("default").filter(
            pk=locked.pk
        ).update(production_project=project, updated_at=now)
        _sync_hosted_provider_project(
            locked, project, now=now, caller_agent=agent_definition
        )
        agent_definition.production_project = project
    logger.info(
        "production_project_linked",
        agent_definition_id=str(agent_definition.id),
        project_id=str(project.id),
    )
    return project


def _has_live_production_project(agent_definition: AgentDefinition) -> bool:
    if agent_definition.production_project_id is None:
        return False
    return (
        Project.no_workspace_objects.using("default")
        .filter(
            pk=agent_definition.production_project_id,
            deleted=False,
        )
        .exists()
    )


def apply_production_project_selection(
    *,
    agent_definition: AgentDefinition,
    selection: ProductionProjectSelection,
    workspace: Workspace | None,
    user_id: str | None = None,
    existing_agent: bool = False,
    allow_environment_owned: bool = False,
) -> Project | None:
    """Apply optional connect/create/edit project fields without silent auto-create.

    On re-connect of an existing agent (``existing_agent=True``), an existing
    live tracing project is preserved unless the caller explicitly picks a
    different ``production_project_id`` or a new ``production_project_name``.
    """
    if not selection.has_any:
        return None
    if existing_agent and _has_live_production_project(agent_definition):
        if selection.project_id is not None:
            if selection.project_id == agent_definition.production_project_id:
                return agent_definition.production_project
            return link_production_project(
                agent_definition=agent_definition,
                project_id=selection.project_id,
                workspace=workspace,
                confirm_move=selection.confirm_move,
                allow_environment_owned=allow_environment_owned,
            )
        if selection.project_name is not None:
            return reserve_production_project(
                agent_definition=agent_definition,
                name=selection.project_name,
                workspace=workspace,
                user_id=user_id,
                allow_environment_owned=allow_environment_owned,
            )
        return agent_definition.production_project

    if selection.project_id is not None:
        return link_production_project(
            agent_definition=agent_definition,
            project_id=selection.project_id,
            workspace=workspace,
            confirm_move=selection.confirm_move,
            allow_environment_owned=allow_environment_owned,
        )
    if selection.project_name is not None or selection.reserve_project:
        return reserve_production_project(
            agent_definition=agent_definition,
            name=selection.project_name,
            workspace=workspace,
            user_id=user_id,
            allow_environment_owned=allow_environment_owned,
        )
    if selection.project_id_provided and not existing_agent:
        return link_production_project(
            agent_definition=agent_definition,
            project_id=None,
            workspace=workspace,
            confirm_move=selection.confirm_move,
            allow_environment_owned=allow_environment_owned,
        )
    return None


def selection_writes_existing_agent(
    agent_definition: AgentDefinition,
    selection: ProductionProjectSelection,
) -> bool:
    """Whether ``apply_production_project_selection(existing_agent=True)`` would link
    or reserve a project for this agent instead of keeping the one it has.

    Follows that function's re-connect branches: on a live project, the same
    ``production_project_id``, an explicit null or a bare ``reserve_project`` write
    nothing.
    """
    if not selection.has_any:
        return False
    if _has_live_production_project(agent_definition):
        if selection.project_id is not None:
            return selection.project_id != agent_definition.production_project_id
        return selection.project_name is not None
    return (
        selection.project_id is not None
        or selection.project_name is not None
        or selection.reserve_project
    )


def project_has_traces(project_id: uuid.UUID | str) -> bool | None:
    """Whether an Observe project has at least one trace in ClickHouse.

    Bounded detail-only read (never called from list endpoints).
    ``trace_count_rollup`` says whether the project ever had a trace, but never
    takes a deleted one back, so ``project_has_live_span`` decides. When that
    read fails or cannot tell, a project that had traces reads as active.
    Fails open to ``None`` on ClickHouse error or timeout so callers render a
    neutral state instead of falsely claiming zero traces.
    """
    pid = str(project_id)
    try:
        service = V2AnalyticsQueryService()
        if not service.supports_per_query_read_settings:
            raise RuntimeError("has_traces requires enforced per-query limits")
        deadline = ReadDeadline.start(_HAS_TRACES_TIMEOUT_MS)
        capped = WallCappedAnalytics(service, deadline, floor_ms=25)

        def read(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return list(
                capped.execute_ch_query(
                    sql,
                    params,
                    timeout_ms=deadline.remaining_ms(),
                    settings=_HAS_TRACES_READ_SETTINGS,
                ).data
            )

        had_traces = bool(
            read(
                "SELECT 1 AS hit FROM trace_count_rollup PREWHERE project_id = %(pid)s LIMIT 1",
                {"pid": pid},
            )
        )
        live: bool | None = None
        try:
            live = project_has_live_span(read, pid)
        except Exception:  # noqa: BLE001 - the rollup answers when this read can't
            if not had_traces:
                raise
        return True if live is None else live
    except Exception as exc:  # noqa: BLE001 - intentional fail-open boundary with logging
        logger.warning(
            "project_has_traces_unavailable",
            project_id=pid,
            error=str(exc),
        )
        return None
