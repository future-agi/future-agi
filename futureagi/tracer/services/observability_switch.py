"""The one place observability is turned on or off for an agent.

Every caller that switches an agent's observability goes through
``set_agent_observability``. A turn-on is refused, with one reason per field,
when the agent lacks what tracing needs: a key, the provider's agent id, or, for
an agent whose own code runs in our sandbox, an instrumenter in that code.
Otherwise it creates an observe project and a provider row. A new row always
gets a project of its own: when an observe project of the agent's name already
exists in the workspace, a short tag from the agent's id is added to the name.
A kept row follows the agent's provider: after an edit moves the agent to
another provider, the row takes the new word and fetches from the start.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING

import structlog
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from accounts.models.workspace import Workspace
from simulate.models import AgentDefinition
from simulate.services import agent_setup
from simulate.services.voice_binding import MARKER
from tfc.utils.api_errors import build_error_envelope
from tracer.models.observability_provider import (
    ObservabilityProvider,
    ProviderChoices,
)
from tracer.models.project import Project
from tracer.services.simulation_project import agent_id_in_simulation_project_name
from tracer.utils.observability_provider import create_observability_provider

if TYPE_CHECKING:
    from accounts.models.organization import Organization

logger = structlog.get_logger(__name__)

REFUSAL_CODE = "observability_prerequisite_missing"


@dataclass(frozen=True)
class MissingPrerequisite:
    code: str
    field: str
    message: str


PREREQUISITES = {
    "credential": MissingPrerequisite(
        "credential_missing",
        "api_key",
        "API key is required when observability is enabled",
    ),
    "provider_agent_id": MissingPrerequisite(
        "provider_agent_id_missing",
        "assistant_id",
        "Assistant ID is required when observability is enabled",
    ),
    "instrumentation": MissingPrerequisite(
        "instrumentation_missing",
        "instrumentation",
        "The agent's code carries no OpenTelemetry or traceAI instrumentation "
        "the sandbox can configure (an HTTP exporter, not gRPC alone); add one "
        "and author the agent again",
    ),
}


# Not a summary word: a row cannot be made without the agent's provider.
PROVIDER_MISSING = MissingPrerequisite(
    "provider_missing",
    "provider",
    "Provider is required when observability is enabled",
)


class ObservabilityRefused(Exception):
    def __init__(self, missing):
        missing = tuple(missing)
        if not missing:
            raise ValueError("a refusal names at least one missing prerequisite")
        super().__init__("; ".join(entry.message for entry in missing))
        self.missing = missing


class ObservabilityProjectError(Exception):
    pass


PROJECT_NAME_LIMIT = 255
SHORT_TAG_LENGTH = 8


# Callers catch the reader's own error; the switch passes it through unchanged.
AgentNotFound = agent_setup.AgentNotFound


class ProviderListNotPublished(Exception):
    pass


def _agent_summary(agent_definition_id) -> agent_setup.AgentSummary:
    # The one place the switch reads an agent, so tests can stand a summary in.
    return agent_setup.agent_summary(agent_definition_id)


def _read_provider_list():
    # Until a provider list is published, no provider counts as listed.
    raise ProviderListNotPublished()


def _is_dead(row: ObservabilityProvider) -> bool:
    return row.deleted or row.project.deleted


def observability_is_on(agent_definition: AgentDefinition) -> bool:
    # The link may still point at a deleted row or project, which counts as off.
    row = agent_definition.observability_provider
    return row is not None and row.enabled and not _is_dead(row)


def snapshot_as_shown(snapshot, agent_definition: AgentDefinition):
    """A stored version snapshot as every read of it shows it.

    A snapshot written while the project was live still says on. A form that
    starts from it sends the on back, which would make a new project after the
    user deleted the old one. So a stored on reads off while the link is off or
    dead. A stored off is never turned on. The stored value is not rewritten.
    """
    if isinstance(snapshot, dict) and MARKER in snapshot:
        snapshot = {k: v for k, v in snapshot.items() if k != MARKER}
    if not isinstance(snapshot, dict) or not snapshot.get("observability_enabled"):
        return snapshot
    if observability_is_on(agent_definition):
        return snapshot
    return {**snapshot, "observability_enabled": False}


def agent_is_source(agent_definition: AgentDefinition) -> bool:
    return _agent_summary(agent_definition.id).kind == "source"


def _row_provider(
    agent_definition: AgentDefinition, summary: agent_setup.AgentSummary
) -> str:
    # An unlisted code agent's own provider word may fail the row's validation.
    column = agent_definition.provider
    if summary.kind != "source":
        return column
    try:
        listed = summary.provider in _read_provider_list().providers
    except ProviderListNotPublished:
        return ProviderChoices.OTHERS.value
    return column if listed else ProviderChoices.OTHERS.value


def _moved_provider(
    agent_definition: AgentDefinition,
    row: ObservabilityProvider,
    summary: agent_setup.AgentSummary | None,
) -> str | None:
    """The provider word a kept row moves to, or None when it keeps its own.

    The fetcher is picked by the row's word while the key and the provider's
    agent id are read from the agent, so a row left on its old word after an
    edit from Vapi to Retell asks Vapi with the Retell key and imports nothing.
    """
    if agent_definition.provider == row.provider:
        # Nothing moved, so the agent is not read.
        return None
    if summary is None:
        summary = _agent_summary(agent_definition.id)
    provider = _row_provider(agent_definition, summary)
    if provider == row.provider or provider not in ProviderChoices.values:
        # An empty or unknown word could not make a row, so the row keeps its own.
        return None
    return provider


def check_observability_prerequisites(agent_definition: AgentDefinition) -> None:
    _check_prerequisites(agent_definition, _agent_summary(agent_definition.id))


def _check_prerequisites(
    agent_definition: AgentDefinition, summary: agent_setup.AgentSummary
) -> None:
    agent_id = str(agent_definition.id)
    try:
        listed = summary.provider in _read_provider_list().providers
    except ProviderListNotPublished:
        logger.warning(
            "observability_switch_unchecked",
            agent_definition_id=agent_id,
            provider=_logged_provider(summary.provider),
            reason="provider_list_not_published",
        )
        listed = False
        if summary.kind != "source":
            return
    if listed:
        missing = tuple(
            PREREQUISITES[word] for word in summary.missing if word in PREREQUISITES
        )
        if missing:
            _refuse(agent_id, summary.provider, missing)
        if summary.credential_id is None and summary.key_present:
            logger.warning(
                "observability_switch_plain_column_key",
                agent_definition_id=agent_id,
                provider=_logged_provider(summary.provider),
            )
        return
    if summary.kind == "source":
        if summary.instrumentation not in ("traceai", "opentelemetry"):
            _refuse(agent_id, summary.provider, (PREREQUISITES["instrumentation"],))
        return


def _logged_provider(provider: str) -> str:
    # The provider column is free text; only our own words may reach a log line.
    return provider if provider in ProviderChoices.values else "unknown"


def _refuse(agent_id: str, provider: str, missing: tuple[MissingPrerequisite, ...]):
    logger.info(
        "observability_switch_refused",
        agent_definition_id=agent_id,
        provider=_logged_provider(provider),
        codes=[entry.code for entry in missing],
    )
    raise ObservabilityRefused(missing)


def _project_error(agent_id: str, reason: str) -> ObservabilityProjectError:
    # The reason is one of our own words; the agent id is the only other field.
    logger.error(
        "observability_switch_project_error",
        agent_definition_id=agent_id,
        reason=reason,
    )
    return ObservabilityProjectError("observability project could not be created")


def _resolved_workspace_id(organization: Organization, workspace, agent_id: str) -> str:
    # The project lands in the organization's default workspace when none is
    # given, so the name is checked there too.
    if workspace:
        try:
            return str(uuid.UUID(str(getattr(workspace, "id", workspace))))
        except ValueError as error:
            raise _project_error(agent_id, "bad_workspace_id") from error
    try:
        default = Workspace.objects.get(
            organization=organization, is_default=True, is_active=True
        )
    except Workspace.DoesNotExist as error:
        raise _project_error(agent_id, "no_default_workspace") from error
    return str(default.id)


def _org_project_links_lock_key(organization_id: uuid.UUID) -> int:
    # Postgres takes a signed 64-bit key.
    digest = hashlib.blake2b(
        f"production_project:org_links:{organization_id}".encode(),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


def lock_org_project_links(organization_id: uuid.UUID) -> None:
    """Serialize project-link, move, unlink, and hosted re-enable ops per org."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            [_org_project_links_lock_key(organization_id)],
        )


def _workspace_lock_key(organization: Organization, workspace_id: str) -> int:
    # Postgres takes a signed 64-bit key.
    digest = hashlib.blake2b(
        f"observability_project:{organization.id}:{workspace_id}".encode(),
        digest_size=8,
    ).digest()
    return int.from_bytes(digest, "big", signed=True)


def _lock_workspace_projects(organization: Organization, workspace_id: str):
    # Held until the surrounding transaction ends, so a second agent turned on
    # in the same workspace waits here and then sees the first one's project.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s)",
            [_workspace_lock_key(organization, workspace_id)],
        )


def _project_name_taken(
    organization: Organization, workspace_id: str, name: str
) -> bool:
    # The unique constraint's scope, read on the primary: a lagging replica
    # could call a just-created name free.
    return (
        Project.no_workspace_objects.using("default")
        .filter(
            name=name,
            trace_type="observe",
            organization=organization,
            workspace_id=workspace_id,
            deleted=False,
        )
        .exists()
    )


def _tagged_name(name: str, tag: str) -> str:
    suffix = f" {tag}"
    return name[: PROJECT_NAME_LIMIT - len(suffix)] + suffix


def _agent_tags(agent_definition: AgentDefinition) -> tuple[str, str]:
    agent_hex = str(agent_definition.id).replace("-", "")
    return agent_hex[:SHORT_TAG_LENGTH], agent_hex


def _project_name_for_new_row(
    agent_definition: AgentDefinition, organization: Organization, workspace
) -> str:
    """The agent's name if no project of that name exists, else the name tagged.

    Must run inside the transaction that creates the row, which keeps the lock.
    """
    agent_id = str(agent_definition.id)
    workspace_id = _resolved_workspace_id(organization, workspace, agent_id)
    _lock_workspace_projects(organization, workspace_id)
    name = agent_definition.agent_name
    candidates = (
        name,
        *(_tagged_name(name, tag) for tag in _agent_tags(agent_definition)),
    )
    for candidate in candidates:
        if agent_id_in_simulation_project_name(candidate) is not None:
            # A name reserved for a hidden project is refused at the create, and
            # the name check cannot see hidden projects, so it is never offered.
            continue
        if not _project_name_taken(organization, workspace_id, candidate):
            return candidate
    raise _project_error(agent_id, "names_exhausted")


def set_agent_observability(
    *,
    agent_definition: AgentDefinition,
    enabled: bool,
    user_id: str | None,
    organization: Organization,
    workspace: Workspace | str | None,
) -> ObservabilityProvider | None:
    row = agent_definition.observability_provider
    if row is not None and _is_dead(row):
        # A deleted row or project is never reused. Cleared only while the link
        # is still the dead one, so a new link another request made meanwhile
        # is kept and switched instead.
        cleared = AgentDefinition.no_workspace_objects.filter(
            pk=agent_definition.pk, observability_provider_id=row.pk
        ).update(observability_provider=None, updated_at=timezone.now())
        if not cleared:
            # The primary: a lagging replica would still show the dead link.
            agent_definition.refresh_from_db(
                using="default", fields=["observability_provider"]
            )
            if agent_definition.observability_provider_id != row.pk:
                return set_agent_observability(
                    agent_definition=agent_definition,
                    enabled=enabled,
                    user_id=user_id,
                    organization=organization,
                    workspace=workspace,
                )
        agent_definition.observability_provider = None
        # The user deleted the project, so the link is off. Turning it on again
        # makes a new project and row, as a deleted row alone does. A save with
        # false makes nothing. The turn-on path below locks the agent row and
        # re-reads the link, so two quick turn-ons still make one project.
        row = None
    if row is not None:
        summary = None
        if enabled and not row.enabled:
            # Read once: the check and a moved row's provider word both need it.
            summary = _agent_summary(agent_definition.id)
            _check_prerequisites(agent_definition, summary)
            if summary.kind != "source":
                reused_or_enabled = _reenable_hosted_observability(
                    agent_definition=agent_definition,
                    organization=organization,
                )
                if reused_or_enabled is not None:
                    return reused_or_enabled
                row = None
        if row is not None:
            with transaction.atomic():
                live_row = (
                    ObservabilityProvider.no_workspace_objects.using("default")
                    .select_for_update(no_key=True)
                    .filter(pk=row.pk, deleted=False)
                    .first()
                )
                if live_row is None:
                    agent_definition.observability_provider = None
                    if not enabled:
                        return None
                    row = None
                else:
                    provider = _moved_provider(agent_definition, live_row, summary)
                    if provider is not None:
                        logger.info(
                            "observability_switch_provider_moved",
                            agent_definition_id=str(agent_definition.id),
                            provider_from=_logged_provider(live_row.provider),
                            provider_to=provider,
                        )
                        # The old provider's watermark and paging state say
                        # nothing about the new provider's calls, so the row
                        # fetches as a new row would.
                        live_row.provider = provider
                        live_row.last_fetched_at = None
                        live_row.poll_state = {}
                        live_row.save(
                            update_fields=["provider", "last_fetched_at", "poll_state"]
                        )
                    live_row.save(update_fields=live_row.set_enabled(enabled))
                    agent_definition.observability_provider = live_row
                    return live_row
    if not enabled:
        return None
    # Read once: the check and the row's provider word both need it.
    summary = _agent_summary(agent_definition.id)
    _check_prerequisites(agent_definition, summary)
    provider = _row_provider(agent_definition, summary)
    if not (provider or "").strip():
        # The row needs a provider word; a code agent with nothing stored has none.
        _refuse(str(agent_definition.id), "", (PROVIDER_MISSING,))
    with transaction.atomic():
        # A second turn-on of this agent that reaches here finds the first one's row.
        locked = AgentDefinition.no_workspace_objects.select_for_update(
            no_key=True
        ).get(pk=agent_definition.pk)
        if locked.observability_provider_id is not None:
            agent_definition.observability_provider = locked.observability_provider
            return set_agent_observability(
                agent_definition=agent_definition,
                enabled=True,
                user_id=user_id,
                organization=organization,
                workspace=workspace,
            )
        reused_project = (
            Project.no_workspace_objects.using("default")
            .filter(
                pk=locked.production_project_id,
                organization_id=organization.id,
                trace_type="observe",
                deleted=False,
            )
            .first()
            if summary.kind != "source" and locked.production_project_id is not None
            else None
        )
        row = create_observability_provider(
            enabled=True,
            user_id=user_id,
            organization=organization,
            workspace=workspace,
            project_name=(
                reused_project.name
                if reused_project is not None
                else _project_name_for_new_row(
                    agent_definition, organization, workspace
                )
            ),
            provider=provider,
            project=reused_project,
        )
        if not isinstance(row, ObservabilityProvider):
            # The helper returns its errors instead of raising. Their text can
            # carry the free-text provider word or name, so only names and codes.
            logger.error(
                "observability_switch_project_error",
                agent_definition_id=str(agent_definition.id),
                **_error_summary(row),
            )
            raise ObservabilityProjectError(
                "observability project could not be created"
            )
        if (
            summary.kind != "source"
            and reused_project is None
            and AgentDefinition.no_workspace_objects.using("default")
            .filter(deleted=False, production_project_id=row.project_id)
            .exclude(pk=locked.pk)
            .exists()
        ):
            logger.error(
                "observability_switch_project_ownership_conflict",
                agent_definition_id=str(agent_definition.id),
                project_id=str(row.project_id),
            )
            raise ObservabilityProjectError(
                "observability project could not be created"
            )
        agent_definition.observability_provider = row
        # Only the link columns, so the caller's stale copy of other fields is not written.
        if summary.kind != "source" and reused_project is None:
            agent_definition.production_project = row.project
            agent_definition.save(
                update_fields=[
                    "observability_provider",
                    "production_project",
                    "updated_at",
                ]
            )
        else:
            if reused_project is not None:
                agent_definition.production_project = reused_project
            agent_definition.save(
                update_fields=["observability_provider", "updated_at"]
            )
    return row


def _reenable_hosted_observability(
    *,
    agent_definition: AgentDefinition,
    organization: Organization,
) -> ObservabilityProvider | None:
    """Re-enable a hosted agent's provider under the org project-link lock.

    Returns the enabled ``ObservabilityProvider``, or ``None`` if the prior
    provider was concurrently deleted or its project was claimed by another
    agent (so the caller falls through to create a fresh project and row).
    """
    with transaction.atomic():
        lock_org_project_links(organization.id)
        locked = AgentDefinition.no_workspace_objects.select_for_update(
            no_key=True
        ).get(pk=agent_definition.pk)
        locked_row = (
            ObservabilityProvider.no_workspace_objects.using("default")
            .select_for_update(of=("self",), no_key=True)
            .select_related("project")
            .filter(pk=locked.observability_provider_id)
            .first()
            if locked.observability_provider_id is not None
            else None
        )
        if locked_row is None or _is_dead(locked_row):
            if locked.observability_provider_id is not None:
                AgentDefinition.no_workspace_objects.using("default").filter(
                    pk=locked.pk,
                    observability_provider_id=locked.observability_provider_id,
                ).update(observability_provider=None, updated_at=timezone.now())
            agent_definition.observability_provider = None
            return None
        if locked_row.enabled:
            agent_definition.observability_provider = locked_row
            return locked_row

        live_project = (
            Project.no_workspace_objects.using("default")
            .filter(
                pk=locked.production_project_id,
                organization_id=organization.id,
                trace_type="observe",
                deleted=False,
            )
            .first()
            if locked.production_project_id is not None
            else None
        )
        now = timezone.now()
        if live_project is not None:
            fields = locked_row.set_enabled(True)
            if locked_row.project_id != live_project.id:
                locked_row.project = live_project
                fields.append("project")
            locked_row.save(update_fields=fields)
            agent_definition.observability_provider = locked_row
            agent_definition.production_project = live_project
            return locked_row

        claimed_by_other = (
            AgentDefinition.no_workspace_objects.using("default")
            .filter(deleted=False)
            .filter(
                Q(production_project_id=locked_row.project_id)
                | Q(
                    observability_provider__project_id=locked_row.project_id,
                    observability_provider__enabled=True,
                    observability_provider__deleted=False,
                )
            )
            .exclude(pk=locked.pk)
            .exists()
        )
        if claimed_by_other:
            ObservabilityProvider.no_workspace_objects.using("default").filter(
                pk=locked_row.pk, enabled=False, deleted=False
            ).update(deleted=True, deleted_at=now, updated_at=now)
            AgentDefinition.no_workspace_objects.using("default").filter(
                pk=locked.pk, observability_provider_id=locked_row.pk
            ).update(observability_provider=None, updated_at=now)
            agent_definition.observability_provider = None
            return None

        locked_row.save(update_fields=locked_row.set_enabled(True))
        AgentDefinition.no_workspace_objects.using("default").filter(
            pk=locked.pk
        ).update(production_project_id=locked_row.project_id, updated_at=now)
        agent_definition.observability_provider = locked_row
        agent_definition.production_project = locked_row.project
        return locked_row


def _error_summary(errors) -> dict:
    if not isinstance(errors, dict):
        return {"error_type": type(errors).__name__}
    details = errors.get("details") if "error" in errors else errors
    if not isinstance(details, dict):
        return {"error_type": type(details).__name__}
    return {
        "fields": sorted(str(field) for field in details),
        "codes": sorted(
            {
                str(getattr(item, "code", "unknown"))
                for items in details.values()
                for item in (items if isinstance(items, list) else [items])
            }
        ),
    }


def refusal_body(error: ObservabilityRefused) -> dict:
    reasons = "; ".join(entry.message for entry in error.missing)
    return build_error_envelope(
        f"Observability cannot be turned on: {reasons}",
        status_code=400,
        code=REFUSAL_CODE,
        details={entry.field: [entry.message] for entry in error.missing},
    )
