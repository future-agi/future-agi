from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Literal, TypedDict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.agent_api_key_storage import encrypt_api_key
from simulate.services.types.agent_definition import ProviderCredentialsInput

MASKED_VALUE = "********"
SERVER_URL_CHANGE_NEEDS_SECRETS = (
    "Enter the API key and secret again to change the server URL."
)


class CredentialsNeedReentry(Exception):
    """Saved secrets would be sent to a new address, so they must be typed again."""

    def __init__(self, message: str, code: str | None = None):
        super().__init__(message)
        self.message = message
        self.code = code


class WebsocketFields(TypedDict, total=False):
    websocket_url: str | None
    websocket_headers: dict[str, str] | None


def is_masked(value: str) -> bool:
    if not value:
        return False
    if value == MASKED_VALUE:
        return True
    if value == "****":
        return True
    if len(value) == 11 and value[4:7] == "...":
        return True
    return False


def mask_websocket_headers(headers):
    """Mask sensitive websocket header values for API responses."""
    if not isinstance(headers, dict):
        return headers
    return {
        k: MASKED_VALUE if isinstance(v, str) and v else v
        for k, v in headers.items()
    }


def mask_websocket_url(url):
    """Mask query parameter values in websocket URLs for API responses."""
    if not isinstance(url, str) or not url:
        return url
    parts = urlsplit(url)
    if not parts.query:
        return url
    masked_pairs = [
        (k, MASKED_VALUE if v else v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit(parts._replace(query=urlencode(masked_pairs)))


def _has_credential_fields(data: ProviderCredentialsInput) -> bool:
    return (
        data.provider_was_provided
        or bool(getattr(data, "remove_vapi_public_key", False))
        or any(
            value is not None
            for value in [
                data.api_key,
                data.assistant_id,
                data.livekit_url,
                data.livekit_api_key,
                data.livekit_api_secret,
                data.livekit_agent_name,
                data.livekit_config_json,
                data.livekit_max_concurrency,
                getattr(data, "vapi_public_key", None),
            ]
        )
    )
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def _apply_secrets(
    creds,
    *,
    api_key: str,
    api_secret: str,
    provider_changed: bool,
    encrypt_secret: bool = False,
):
    if api_key and not is_masked(api_key):
        # Client input is always clear, even if it starts with enc::.
        # ProviderCredentials.save must only see authenticated storage here.
        creds.api_key = encrypt_api_key(api_key)
    elif provider_changed:
        creds.api_key = ""
    if api_secret and not is_masked(api_secret):
        # A Vapi public key is client input too: encrypt it here so a value
        # that starts with enc:: is never stored as if it were ciphertext.
        if encrypt_secret:
            api_secret = encrypt_api_key(api_secret)
        creds.api_secret = api_secret
    elif provider_changed:
        creds.api_secret = ""


def _apply_vapi_public_key(creds, *, public_key: str, remove: bool):
    """Save or remove a Vapi assistant's public key and its policy flag.

    The key lives in the encrypted ``api_secret`` column, which Vapi rows use
    for nothing else. Saving a key says the assistant has control
    authentication on; removing it says it has not, and removes an older key
    kept in ``config_json`` too, which the runner would read otherwise. A blank
    key changes nothing.
    """
    if remove:
        creds.api_secret = ""
        flag = False
    elif public_key and not is_masked(public_key):
        flag = True
    else:
        return
    config = dict(creds.config_json) if isinstance(creds.config_json, dict) else {}
    if remove:
        config.pop("public_api_key", None)
    plan = config.get("monitorPlan")
    plan = dict(plan) if isinstance(plan, dict) else {}
    plan["controlAuthenticationEnabled"] = flag
    config["monitorPlan"] = plan
    creds.config_json = config


def _apply_non_secrets(
    creds,
    *,
    assistant_id: str,
    server_url: str,
    agent_name: str,
    config_json: dict | None,
    max_concurrency: int | None,
    provider_changed: bool,
):
    if provider_changed:
        creds.assistant_id = assistant_id
        creds.server_url = server_url
        creds.agent_name = agent_name
        creds.config_json = config_json if config_json is not None else {}
        creds.max_concurrency = (
            int(max_concurrency)
            if max_concurrency is not None
            else settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY
        )
    else:
        if assistant_id:
            creds.assistant_id = assistant_id
        if server_url:
            creds.server_url = server_url
        if agent_name:
            creds.agent_name = agent_name
        if config_json is not None:
            creds.config_json = config_json
        if max_concurrency is not None:
            creds.max_concurrency = int(max_concurrency)


def _adopt_legacy_credentials(version):
    """Migrate credentials from the old agent_definition FK to this version."""
    try:
        port: int | str | None = parts.port
    except ValueError:
        port = parts.netloc.rsplit(":", 1)[-1]
    return parts.scheme, parts.hostname, port


def _restore_url(url: str | None, stored: str | None, moved: bool) -> str | None:
    if not url or not stored or MASKED_VALUE not in url:
        return url
    if moved:
        raise CredentialsNeedReentry(
            "Enter the websocket URL's credentials again to change where it connects."
        )
    new, old = urlsplit(url), urlsplit(stored)
    old_values: defaultdict[str, list[str]] = defaultdict(list)
    for name, value in parse_qsl(old.query, keep_blank_values=True):
        old_values[name].append(value)
    seen: defaultdict[str, int] = defaultdict(int)
    restored = []
    for name, value in parse_qsl(new.query, keep_blank_values=True):
        index = seen[name]
        seen[name] += 1
        if value == MASKED_VALUE and index < len(old_values[name]):
            value = old_values[name][index]
        restored.append((name, value))
    query = urlencode(restored, safe="*")
    netloc = old.netloc if new.netloc.startswith(f"{MASKED_VALUE}@") else new.netloc
    return urlunsplit((new.scheme, netloc, new.path, query, new.fragment))


def _restore_headers(
    headers: dict[str, str] | None, stored: dict[str, str] | None, moved: bool
) -> dict[str, str] | None:
    if not isinstance(headers, dict) or MASKED_VALUE not in headers.values():
        return headers
    if moved:
        raise CredentialsNeedReentry(
            "Enter the websocket header values again to send them to a new URL."
        )
    stored = stored if isinstance(stored, dict) else {}
    return {
        name: stored.get(name, value) if value == MASKED_VALUE else value
        for name, value in headers.items()
    }


def merge_websocket_secrets(
    incoming: WebsocketFields,
    stored_url: str | None,
    stored_headers: dict[str, str] | None,
) -> WebsocketFields:
    """Masked websocket values sent back on save take their stored values, but only
    while the URL still points at the same host; otherwise they must be typed again.
    Saved headers are never kept for a new host: they must be sent again or cleared."""
    url = incoming.get("websocket_url", stored_url)
    moved = bool(stored_url and url and _destination(url) != _destination(stored_url))
    if moved and stored_headers and "websocket_headers" not in incoming:
        raise CredentialsNeedReentry(
            "Enter the websocket header values again, or clear them, to change "
            "where it connects."
        )
    merged: WebsocketFields = {}
    if "websocket_url" in incoming:
        merged["websocket_url"] = _restore_url(
            incoming["websocket_url"], stored_url, moved
        )
    if "websocket_headers" in incoming:
        merged["websocket_headers"] = _restore_headers(
            incoming["websocket_headers"], stored_headers, moved
        )
    return merged


def _typed(value: str) -> bool:
    return bool(value) and not is_masked(value)


def refuse_moved_secrets(
    *, stored_url: str, new_url: str, api_key: str, api_secret: str
) -> None:
    if not (stored_url and new_url) or new_url == stored_url:
        return
    if _typed(api_key) and _typed(api_secret):
        return
    raise CredentialsNeedReentry(SERVER_URL_CHANGE_NEEDS_SECRETS)


def sync_provider_credentials(version, data: ProviderCredentialsInput):
    """Return the written version; a changed destination belongs to a successor."""
    from simulate.services.voice_binding_writer import sync_locked

    provider = (data.provider or "").strip()
    vapi_public_key = ""
    remove_vapi_public_key = False


class VapiConfigurationError(ValueError):
    """The selected source cannot supply a Vapi import credential pair."""


@dataclass(frozen=True)
class VapiConfiguration:
    api_key: str = field(repr=False)
    assistant_id: str
    source: Literal["version", "legacy", "definition"]


def _vapi_snapshot(agent: AgentDefinition, version: AgentVersion | None) -> dict:
    snapshot: dict = {}
    if version is not None:
        if version.agent_definition_id != agent.pk:
            raise VapiConfigurationError("Credential version belongs to another agent")
        snapshot = version.configuration_snapshot or {}
    provider = snapshot.get("provider") or agent.provider
    if provider != ProviderCredentials.ProviderType.VAPI:
        raise VapiConfigurationError("Selected agent is not configured for Vapi")
    return snapshot


def resolve_vapi_configuration_for_version(
    agent: AgentDefinition, version: AgentVersion | None
) -> VapiConfiguration:
    """Read a complete pair without changing the selected or legacy credential row."""
    vapi = ProviderCredentials.ProviderType.VAPI
    assistant = _vapi_snapshot(agent, version).get("assistant_id")
    row: ProviderCredentials | None = getattr(version, "credentials", None)
    source: Literal["version", "legacy", "definition"] = "version"
    if row is None:
        row = getattr(agent, "credentials_legacy", None)
        source = "legacy"
        if row is not None and row.agent_version_id is not None:
            # A backfilled legacy row belongs to its own version, not the selected one.
            assistant = _vapi_snapshot(agent, row.agent_version).get("assistant_id")
        elif agent.provider == vapi:
            assistant = agent.assistant_id
        elif row is not None and not (assistant and row.assistant_id == assistant):
            raise VapiConfigurationError("Legacy credential has no matching assistant")

    if row is not None and (
        row.provider_type != vapi or row.agent_definition_id not in (None, agent.pk)
    ):
        raise VapiConfigurationError("Credential does not belong to this Vapi agent")

    if row is None or not row.api_key:
        # Only a missing or deliberately empty eligible row can select this pair.
        if agent.provider != vapi:
            raise VapiConfigurationError("Agent definition is not configured for Vapi")
        key, assistant = agent.api_key, agent.assistant_id
        source = "definition"
    else:
        provider_type = ProviderCredentials.ProviderType.VAPI
        api_key = (data.api_key or "").strip()
        # Only a Vapi assistant has a public key; it is saved in api_secret,
        # which no other Vapi setting uses.
        is_vapi = provider in ("", "vapi")
        vapi_public_key = (getattr(data, "vapi_public_key", None) or "").strip()
        remove_vapi_public_key = bool(getattr(data, "remove_vapi_public_key", False))
        if not is_vapi:
            vapi_public_key = ""
            remove_vapi_public_key = False
        api_secret = vapi_public_key
        assistant_id = (data.assistant_id or "").strip()
        server_url = ""
        agent_name = ""
        config_json = None
        max_concurrency = data.livekit_max_concurrency

    try:
        creds = ProviderCredentials.objects.get(agent_version=version)
    except ProviderCredentials.DoesNotExist:
        if _adopt_legacy_credentials(version):
            creds = ProviderCredentials.objects.get(agent_version=version)
        else:
            creds = ProviderCredentials(
                agent_version=version,
                provider_type=provider_type,
            )
    provider_changed = creds.provider_type != provider_type
    creds.provider_type = provider_type

    _apply_secrets(
        creds,
        api_key=api_key,
        api_secret=api_secret,
        provider_changed=provider_changed,
        encrypt_secret=provider_type == ProviderCredentials.ProviderType.VAPI,
    )
    _apply_non_secrets(
        creds,
        assistant_id=assistant_id,
        server_url=server_url,
        agent_name=agent_name,
        config_json=config_json,
        max_concurrency=max_concurrency,
        provider_changed=provider_changed,
    )
    if provider_type == ProviderCredentials.ProviderType.VAPI:
        # After the non-secrets: a provider change resets config_json there.
        _apply_vapi_public_key(
            creds, public_key=vapi_public_key, remove=remove_vapi_public_key
        )
    creds.save()


def resolve_api_key_for_version(version):
    """Read API key from version's credentials.

    Falls back to legacy credentials on the agent definition's old FK
    for versions that predate the ProviderCredentials migration (0076).

    Returns decrypted API key string, or None if not configured.
    """
    if version is None:
        return None
    try:
        creds = version.credentials
        if creds and creds.get_api_key():
            return creds.get_api_key()
    except AgentVersion.credentials.RelatedObjectDoesNotExist:
        pass
    # Fallback: check legacy credentials linked to the agent definition.
    # Before migration 0076, ProviderCredentials was OneToOne to
    # AgentDefinition (related_name="credentials_legacy"). Older versions
    # that are not the latest may not have been backfilled with their own
    # agent_version FK.
    try:
        agent = version.agent_definition
        legacy = agent.credentials_legacy
        if legacy and legacy.get_api_key():
            return legacy.get_api_key()
    except ProviderCredentials.DoesNotExist:
        pass
    return None


def resolve_api_secret_for_version(version):
    """Read the API secret from a version's credentials (LiveKit).

    Mirrors :func:`resolve_api_key_for_version` for the secret field, used to
    preserve a masked ``livekit_api_secret`` across a new version instead of
    blanking it. Returns the decrypted secret, or None if not configured.
    """
    if version is None:
        return None
    try:
        creds = version.credentials
        if creds and creds.get_api_secret():
            return creds.get_api_secret()
    except AgentVersion.credentials.RelatedObjectDoesNotExist:
        pass
    try:
        agent = version.agent_definition
        legacy = agent.credentials_legacy
        if legacy and legacy.get_api_secret():
            return legacy.get_api_secret()
    except ProviderCredentials.DoesNotExist:
        pass
    return None


def resolve_server_url_for_version(version) -> str:
    if version is None:
        return ""
    try:
        if version.credentials.server_url:
            return str(version.credentials.server_url)
    except AgentVersion.credentials.RelatedObjectDoesNotExist:
        pass
    try:
        legacy = version.agent_definition.credentials_legacy
        if legacy and legacy.server_url:
            return str(legacy.server_url)
    except ProviderCredentials.DoesNotExist:
        pass
    return ""


def _verification_provider_matches(version, provider, current_provider):
    authored = (version.configuration_snapshot or {}).get("provider")
    if authored:
        return authored == provider
    # Only Retell also has an unambiguous credential storage type.
    return provider == "retell" and current_provider == provider


def _key_for_verification(agent, provider):
    if provider not in ("vapi", "retell", "bland"):
        return None
    # Read the key and its ownership evidence together, even during an edit.
    versions = agent.versions.select_related(
        "credentials", "agent_definition__credentials_legacy__agent_version"
    ).order_by("-version_number")
    version = versions.filter(status="active").first() or versions.first()
    if version is None:
        return None
    definition = version.agent_definition
    if not _verification_provider_matches(version, provider, definition.provider):
        return None

    row = getattr(version, "credentials", None)
    if row is None or not row.api_key:
        row = getattr(definition, "credentials_legacy", None)
    storage_type = "vapi" if provider == "bland" else provider
    if (
        row is None
        or row.provider_type != storage_type
        or row.agent_definition_id not in (None, agent.pk)
    ):
        return None

    owner = row.agent_version
    if owner is not None:
        if owner.agent_definition_id != agent.pk:
            return None
        if not _verification_provider_matches(owner, provider, definition.provider):
            return None
    elif storage_type == "vapi":
        # Migration 0071 used this encoding for multiple providers. Without a
        # version link, match the assistant saved alongside the key to the pin.
        assistant = (version.configuration_snapshot or {}).get("assistant_id")
        if not row.assistant_id.strip() or row.assistant_id != assistant:
            return None
    return row.get_api_key() or None


def resolve_stored_api_key(
    *, organization, provider, workspace=None, agent_id=None, masked_value=None
):
    """Resolve the decrypted API key for a masked request, scoped to the caller's tenant.

    When ``masked_value`` is provided, the stored key's masked form is compared
    against it as a security check — a wrong masked prefix/suffix is rejected
    even when the agent_id is valid.

    Returns the key, or None. Never crosses organization/workspace.
    """
    if organization is None:
        return None

    if workspace is None:
        agents = AgentDefinition.objects.filter(
            organization=organization, deleted=False
        )
    else:
        from simulate.services.voice_binding import workspace_scope_q

        agents = AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(workspace, organization.id),
            organization=organization,
            deleted=False,
        )

    if agent_id:
        try:
            agent = agents.get(id=agent_id)
        except AgentDefinition.DoesNotExist:
            return None
    else:
        return None

    key = _key_for_verification(agent, provider)

    if key and masked_value:
        from agentcc.services.credential_manager import mask_key

        if mask_key(key) != masked_value:
            return None

    return key


def has_vapi_public_key(creds) -> bool:
    """True when a Vapi credentials row holds a saved public key.

    Answers only whether a key is saved; the key itself is never returned.
    """
    return bool(
        creds is not None
        and getattr(creds, "provider_type", "") == "vapi"
        and getattr(creds, "api_secret", "")
    )


def resolve_vapi_public_key_for_version(version):
    """Read a version's saved Vapi public key, decrypted, or None.

    Used to carry the key onto a new version when the edit form sends it blank.
    """
    if version is None:
        return None
    try:
        creds = version.credentials
    except AgentVersion.credentials.RelatedObjectDoesNotExist:
        return None
    if creds is None or creds.provider_type != "vapi":
        return None
    return creds.get_api_secret() or None


def _soft_delete(ids: list[UUID]) -> tuple[int, int]:
    now = timezone.now()
    agents_deleted = AgentDefinition.objects.filter(id__in=ids).update(
        deleted=True, deleted_at=now, updated_at=now
    )
    versions_deleted = AgentVersion.objects.filter(agent_definition_id__in=ids).update(
        deleted=True, deleted_at=now, updated_at=now
    )
    return agents_deleted, versions_deleted


def delete_agent(organization, agent_id) -> tuple[int, int]:
    """Soft-delete one of the organization's agents and its versions. Refuses,
    deleting nothing, while an environment still tests it; the agent is locked so
    an environment can't bind to it in between."""
    from simulate.services.agent_overview import testing_environment_counts
    from simulate.services.hosted_harness import HostedHarnessError

    with transaction.atomic():
        agent = (
            AgentDefinition.objects.select_for_update(of=("self",))
            .filter(id=agent_id, organization=organization, deleted=False)
            .only("id", "agent_name")
            .first()
        )
        if agent is None:
            return 0, 0
        if testing_environment_counts([agent.id]).get(agent.id):
            raise HostedHarnessError(
                "agent_in_use",
                f"{agent.agent_name} is still tested by an environment, so it can't"
                " be deleted.",
                status_code=409,
            )
        return _soft_delete([agent.id])


def delete_agents(organization, agent_ids) -> tuple[int, int, list[UUID]]:
    """Soft-delete the organization's agents that no environment tests, with their
    versions, and skip the rest; returns the skipped ids in the order asked. The
    agents are locked so an environment can't bind to one in between."""
    from simulate.services.agent_overview import testing_environment_counts

    with transaction.atomic():
        agents = list(
            AgentDefinition.objects.select_for_update(of=("self",))
            .filter(id__in=agent_ids, organization=organization, deleted=False)
            .only("id")
            .order_by("id")
        )
        counts = testing_environment_counts([agent.id for agent in agents])
        found = {agent.id for agent in agents}
        skipped = [
            agent_id
            for agent_id in dict.fromkeys(agent_ids)
            if agent_id in found and counts.get(agent_id)
        ]
        ids = [agent.id for agent in agents if not counts.get(agent.id)]
        if not ids:
            return 0, 0, skipped
        agents_deleted, versions_deleted = _soft_delete(ids)
    return agents_deleted, versions_deleted, skipped
