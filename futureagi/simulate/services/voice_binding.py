"""Version-owned voice credentials. Vapi and Retell call import and worker call-log
fetches read through this resolver; recording, verification and other execution
reads are not switched."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC
from enum import StrEnum
from uuid import UUID

from django.db import transaction
from django.db.models import Exists, Q

from accounts.models.workspace import Workspace
from agentcc.services.credential_manager import mask_key
from simulate.models import AgentDefinition, AgentVersion, AgentVersionSetup
from simulate.models.agent_definition import ProviderCredentials

MARKER = "_voice_binding"
RETELL_COPY_BASE = "_retell_import_copy_base"
CURRENT = object()
STORAGE = {"vapi": "vapi", "bland": "vapi", "retell": "retell", "livekit": "livekit"}


class Reason(StrEnum):
    SOURCE = "source_not_found"
    OWNER = "credential_owner_mismatch"
    AMBIGUOUS = "credentials_need_reentry"
    KEY = "credential_missing"
    TARGET = "provider_agent_id_missing"
    UNREADABLE = "credential_unreadable"
    MASK = "credential_mask_mismatch"
    MOVED = "credential_destination_changed"


@dataclass(frozen=True)
class Refused:
    reason: Reason


@dataclass(frozen=True)
class Keyless:
    pass


@dataclass(frozen=True)
class Bound:
    organization_id: UUID
    # None for an agent saved before workspaces, read without a default one.
    workspace_id: UUID | None
    definition_id: UUID
    version_id: UUID | None
    row_id: UUID
    source: str
    provider: str
    target: str
    server: str
    revision: str
    api_key: str = field(repr=False)
    api_secret: str = field(repr=False)


def logical(value) -> str:
    name = str(value or "").strip()
    return "livekit" if name == "livekit_bridge" else name


def revision(row) -> str:
    return str(row.updated_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))


def marker(version, row, provider, target, server):
    return {
        "format": 1,
        "row": str(row.pk),
        "version": str(version.pk),
        "definition": str(version.agent_definition_id),
        "organization": str(version.organization_id),
        "workspace": str(version.workspace_id) if version.workspace_id else None,
        "provider": provider,
        "target": target,
        "server": server,
        "revision": revision(row),
    }


@dataclass(frozen=True, repr=False)
class Source:
    agent: AgentDefinition
    version: AgentVersion | None
    row: ProviderCredentials | None

    @property
    def snapshot(self):
        value = self.version.configuration_snapshot if self.version else None
        return value if isinstance(value, dict) else {}

    @property
    def provider(self):
        return logical(self.snapshot.get("provider"))

    @property
    def assistant(self):
        if self.version is None:
            return self.agent.assistant_id or ""
        return str(self.snapshot.get("assistant_id") or "")

    def owner_error(self):
        if self.version and (
            self.version.organization_id != self.agent.organization_id
            or self.version.agent_definition_id != self.agent.pk
        ):
            return Reason.OWNER
        row = self.row
        if row is None:
            return None
        if row.deleted:
            return Reason.SOURCE
        if row.agent_definition_id not in (None, self.agent.id):
            return Reason.OWNER
        if row.agent_version_id and (
            self.version is None or row.agent_version_id != self.version.id
        ):
            # 0076 left the definition link on a row owned by a different version.
            return Reason.AMBIGUOUS
        return None

    def provenance(self, *, repair=False):
        """Authenticate row identity without reading either secret. No weaker fallback."""
        row = self.row
        provider = self.provider
        if not row:
            if MARKER in self.snapshot or self.agent.api_key:
                return Reason.AMBIGUOUS
            return Reason.KEY
        if error := self.owner_error():
            return error
        if not (row.api_key or row.api_secret) and self.agent.api_key:
            return Reason.AMBIGUOUS
        # An active editor can repair a stale provider label on a uniquely encoded
        # direct row. An execution pin never derives its provider from the definition.
        repairing = (
            repair
            and MARKER not in self.snapshot
            and row.agent_version_id
            and self.version is not None
            and self.version.status == "active"
            and row.provider_type == logical(self.agent.provider) == "livekit"
            and provider != "livekit"
            and (row.agent_name or self.assistant == (self.agent.assistant_id or ""))
        )
        if self.version is None and row.provider_type in {"retell", "livekit"}:
            if (
                self.agent.provider
                and logical(self.agent.provider) != row.provider_type
            ):
                return Reason.AMBIGUOUS
            provider = row.provider_type
        if repairing:
            provider = "livekit"
        if provider not in STORAGE or STORAGE[provider] != row.provider_type:
            return Reason.AMBIGUOUS
        server = row.server_url if provider == "livekit" else ""
        if provider == "livekit":
            if (
                self.version
                and not repairing
                and (
                    self.snapshot.get("livekit_url", "") != server
                    or (self.snapshot.get("livekit_agent_name") or row.agent_name)
                    != row.agent_name
                )
            ):
                return Reason.AMBIGUOUS
            target = row.agent_name or self.assistant
        else:
            if (
                self.assistant
                and row.assistant_id
                and self.assistant != row.assistant_id
            ):
                return Reason.AMBIGUOUS
            target = row.assistant_id or self.assistant
        if MARKER in self.snapshot:
            if not row.agent_version_id or self.snapshot[MARKER] != marker(
                self.version, row, provider, target, server
            ):
                return Reason.AMBIGUOUS
        elif row.provider_type == "vapi" and (row.api_key or row.api_secret):
            return Reason.AMBIGUOUS
        elif not row.agent_version_id:
            # A legacy association is not itself evidence of the version's target.
            expected = self.snapshot.get("livekit_agent_name") or self.assistant
            if self.version is None:
                expected = self.agent.assistant_id or target
            own_target = row.agent_name if provider == "livekit" else row.assistant_id
            if not own_target or not expected or own_target != expected:
                return Reason.AMBIGUOUS
        return provider, target, server


def locked_version(agent, selection=CURRENT):
    versions = AgentVersion.no_workspace_objects.using("default").select_for_update()
    versions = versions.filter(agent_definition_id=agent.pk)
    if selection is CURRENT:
        return (
            versions.filter(status="active").order_by("-version_number").first()
            or versions.order_by("-version_number").first()
        )
    try:
        version_id = UUID(str(selection))
    except ValueError:
        return None
    return versions.filter(pk=version_id).first()


def lock_source(agent, version):
    """Caller holds the definition and version locks. Never follow a second owner."""
    lookup = Q(agent_definition_id=agent.pk)
    if version is not None:
        lookup |= Q(agent_version_id=version.pk)
    rows = list(
        ProviderCredentials._base_manager.using("default")
        .select_for_update()
        .filter(lookup)
        .order_by("pk")
    )
    own = next((r for r in rows if version and r.agent_version_id == version.pk), None)
    return Source(agent, version, own or next(iter(rows), None))


def workspace_scope_q(workspace, organization_id):
    """Workspace predicate for explicit, no-workspace-manager re-fetches."""
    if workspace is None:
        return Q(workspace__isnull=True, organization_id=organization_id)
    if workspace.organization_id != organization_id:
        return Q(pk__in=[])
    scope = Q(workspace_id=workspace.pk)
    if workspace.is_default:
        scope |= Q(workspace__isnull=True, organization_id=organization_id)
        scope |= Q(
            workspace__is_default=True,
            workspace__organization_id=organization_id,
        )
    return scope


def workspace_id_scope_q(
    workspace_id: UUID | str | None, organization_id: UUID | str
) -> Q:
    if workspace_id is None:
        return Q(workspace__isnull=True, organization_id=organization_id)
    owned = Workspace.no_workspace_objects.filter(
        pk=workspace_id, organization_id=organization_id
    )
    default = Q(workspace__isnull=True, organization_id=organization_id) | Q(
        workspace__is_default=True, workspace__organization_id=organization_id
    )
    return (Q(workspace_id=workspace_id) & Exists(owned)) | (
        default & Exists(owned.filter(is_default=True))
    )


def scope_matches(instance, organization_id, workspace):
    if instance.organization_id != organization_id:
        return False
    if workspace is None:
        return instance.workspace_id is None
    return workspace.organization_id == organization_id and (
        instance.workspace_id == workspace.pk
        or (workspace.is_default and instance.workspace_id is None)
    )


def scope_workspace(workspace, organization_id):
    """The workspace an agent saved before workspaces is read in: its
    organization's default one, which ``scope_matches`` accepts for it."""
    if workspace is not None:
        return workspace
    from accounts.models import Workspace

    return (
        Workspace.no_workspace_objects.using("default")
        .filter(organization_id=organization_id, is_default=True)
        .first()
    )


def check_mask(value, plaintext, *, generic=False):
    return bool(plaintext) and (
        value == mask_key(plaintext) or (generic and value == "********")
    )


def read_secret(row, *, secret=False):
    # Scope/owner, destination and raw presence have already been checked. Keep
    # database failures and missing encryption configuration out of setup refusals.
    try:
        value = row.get_api_secret() if secret else row.get_api_key()
    except ValueError as exc:
        if not str(exc).startswith("Failed to decrypt credentials"):
            raise
        return Refused(Reason.UNREADABLE)
    return value if isinstance(value, str) and value else Refused(Reason.UNREADABLE)


@transaction.atomic
def resolve_voice_binding(
    *,
    organization_id,
    workspace,
    definition_id,
    expected_provider,
    purpose,
    selection=CURRENT,
    expected_target=None,
    expected_server=None,
    expected_row_id=None,
    defer_definition_key=False,
    masked_key=None,
    masked_secret=None,
) -> Bound | Keyless | Refused:
    """Only omission defaults; jobs must supply the run scope and exact execution pin."""
    purposes = {
        "import",
        "verify",
        "display",
        "call_logs",
        "recording",
        "native",
        "hosted",
        "sync",
        "sip",
        "platform_egress",
    }
    if purpose not in purposes:
        raise ValueError("Unknown voice binding purpose")
    if selection is CURRENT and purpose not in {"import", "verify", "display"}:
        return Refused(Reason.SOURCE)
    try:
        agent_id = UUID(str(definition_id))
    except ValueError:
        return Refused(Reason.SOURCE)
    agent = (
        AgentDefinition.no_workspace_objects.select_for_update()
        .filter(pk=agent_id)
        .first()
    )
    if agent is None:
        return Refused(Reason.SOURCE)
    # No workspace scopes only rows saved without one (scope_matches checks it).
    if not scope_matches(agent, organization_id, workspace):
        return Refused(Reason.OWNER)
    version = locked_version(agent, selection)
    if version is None and selection is not CURRENT:
        return Refused(Reason.SOURCE)
    if version and not scope_matches(version, organization_id, workspace):
        return Refused(Reason.OWNER)
    if purpose in {"sip", "platform_egress"}:
        return Keyless()
    source = lock_source(agent, version)
    if error := source.owner_error():
        return Refused(error)
    identity = source.provenance()
    row = source.row
    if not row or not (row.api_key or row.api_secret):
        if agent.api_key or (MARKER in source.snapshot and not row):
            return Refused(Reason.AMBIGUOUS)
        if version and (identity == Reason.KEY or isinstance(identity, tuple)):
            setups = AgentVersionSetup.no_workspace_objects.using("default")
            if setups.filter(
                agent_version=version,
                status="stored",
                agent_kind="source",
            ).exists():
                return Keyless()
    if isinstance(identity, Reason):
        return Refused(identity)
    provider, target, server = identity
    if expected_row_id is not None and (not row or str(row.pk) != str(expected_row_id)):
        return Refused(Reason.OWNER)
    if (
        logical(expected_provider) != provider
        or (expected_target is not None and target != expected_target)
        or (expected_server is not None and server != expected_server)
    ):
        return Refused(Reason.MOVED)
    if not row or not row.api_key or (provider == "livekit" and not row.api_secret):
        return Refused(Reason.KEY)
    if not target:
        return Refused(Reason.TARGET)
    if defer_definition_key and version and not row.agent_version_id:
        # The legacy Retell importer ranks a copy parent's version row first.
        # Leave both secrets unread until it has selected the authorized row.
        return Refused(Reason.AMBIGUOUS)
    key = read_secret(row)
    if isinstance(key, Refused):
        return key
    secret = read_secret(row, secret=True) if provider == "livekit" else ""
    if isinstance(secret, Refused):
        return secret
    if masked_key is not None and not check_mask(masked_key, key):
        return Refused(Reason.MASK)
    if masked_secret is not None and not check_mask(
        masked_secret, secret, generic=True
    ):
        return Refused(Reason.MASK)
    return Bound(
        agent.organization_id,
        workspace.pk if workspace is not None else None,
        agent.pk,
        version.pk if version else None,
        row.pk,
        "version" if row.agent_version_id else "legacy",
        provider,
        target,
        server,
        revision(row),
        mask_key(key) if purpose == "display" else key,
        ("********" if secret else "") if purpose == "display" else secret,
    )
