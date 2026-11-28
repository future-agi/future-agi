"""Select the credential source for a verification or version-create request."""

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from accounts.utils import get_request_organization
from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_definition import CredentialsNeedReentry, is_masked
from tfc.middleware.workspace_context import get_current_workspace
from tfc.routers import force_primary


class SourceVersionUnavailable(ValueError):
    def __init__(self):
        super().__init__("Source version not found for this agent.")


def requested_source_id(request):
    source_id = request.validated_data.get("source_version_id")
    if source_id is None and "source_version_id" in request.data:
        # DRF treats an empty optional form field as omitted; only absence
        # should authorize selection of the current version.
        raise SourceVersionUnavailable
    return source_id


def _scope(organization, workspace):
    workspace = workspace or get_current_workspace()
    visible = Q(workspace=workspace)
    if (
        workspace
        and workspace.is_default
        and workspace.organization_id == organization.pk
    ):
        visible |= Q(workspace__isnull=True)
    return visible & Q(organization=organization)


def source_agents(organization, workspace):
    return AgentDefinition.objects.filter(_scope(organization, workspace))


def source_version(agent, workspace, source_id):
    """Caller holds the definition lock; hold the selected version through use."""
    visible = agent.versions.filter(_scope(agent.organization, workspace))
    versions = visible.select_for_update(of=("self",))
    if source_id is not None:
        try:
            return versions.get(pk=source_id)
        except AgentVersion.DoesNotExist as exc:
            raise SourceVersionUnavailable from exc
    versions = versions.order_by("-version_number")
    active = versions.filter(status=AgentVersion.StatusChoices.ACTIVE).first()
    return active or versions.first()


def retained_credentials(
    version, provider, mask, *, workspace, explicit_source, allow_keep_marker=False
):
    """Read and compare the same row. A mask alone cannot identify its owner."""
    mismatch = CredentialsNeedReentry(
        "Enter the API key for the selected version and provider."
    )
    if version is None or provider not in ("vapi", "bland", "retell"):
        raise mismatch
    snapshot = version.configuration_snapshot or {}
    authored = snapshot.get("provider")
    if authored != provider and not (
        not authored
        and provider == "retell"
        and version.agent_definition.provider == provider
    ):
        raise mismatch
    assistant = snapshot.get("assistant_id") or ""
    rows = ProviderCredentials.objects.select_for_update()
    row = rows.filter(agent_version=version).first()
    if row is None:
        # The migration left a definition link on some version-owned rows.
        # An explicit pin must never borrow a sibling's identical-looking key.
        row = rows.filter(agent_definition_id=version.agent_definition_id).first()
        if row and row.agent_version_id is not None:
            if explicit_source:
                raise mismatch
            owners = version.agent_definition.versions.filter(
                _scope(version.organization, workspace),
                pk=row.agent_version_id,
                configuration_snapshot__provider=provider,
            )
            owner = owners.first()
            if owner is None:
                raise mismatch
            assistant = (owner.configuration_snapshot or {}).get("assistant_id") or ""
    if row is None:
        if mask is not None:
            raise mismatch
        return None, assistant
    storage = "vapi" if provider == "bland" else provider
    if row.provider_type != storage or row.agent_definition_id not in (
        None,
        version.agent_definition_id,
    ):
        raise mismatch
    try:
        key = row.get_api_key()
    except ValueError as exc:
        raise mismatch from exc
    if row.agent_version_id is None and storage == "vapi" and key:
        # Older migrations encoded multiple providers as vapi. Without an owner
        # version, corroborate the pair with the snapshot or the definition.
        agent = version.agent_definition
        if not row.assistant_id or not (
            row.assistant_id == assistant
            or (
                not explicit_source
                and provider == agent.provider == "vapi"
                and row.assistant_id == agent.assistant_id
                and key == agent.api_key
            )
        ):
            raise mismatch
    if mask is not None:
        keep = allow_keep_marker and mask in ("****", "********")
        if not key or (not keep and mask_key(key) != mask):
            raise mismatch
    return key or None, row.assistant_id or assistant


def verification_key(request):
    data = request.validated_data
    key = data.get("api_key")
    masked = is_masked(key)
    source_id = requested_source_id(request)
    if not masked and source_id is None:
        return key
    organization = get_request_organization(request)
    workspace = getattr(request, "workspace", None)
    if not data.get("agent_id") or organization is None:
        raise SourceVersionUnavailable
    with transaction.atomic(), force_primary():
        agents = source_agents(organization, workspace).select_for_update(of=("self",))
        try:
            agent = agents.get(pk=data["agent_id"])
        except (AgentDefinition.DoesNotExist, ValidationError) as exc:
            raise SourceVersionUnavailable from exc
        version = source_version(agent, workspace, source_id)
        if masked:
            key, _ = retained_credentials(
                version,
                data["provider"],
                key,
                workspace=workspace,
                explicit_source=source_id is not None,
            )
    return key
