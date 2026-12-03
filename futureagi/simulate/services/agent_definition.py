from collections import defaultdict
from typing import TypedDict
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.types.agent_definition import ProviderCredentialsInput
from tfc.routers import force_primary

MASKED_VALUE = "********"
SERVER_URL_CHANGE_NEEDS_SECRETS = (
    "Enter the API key and secret again to change the server URL."
)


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


class CredentialsNeedReentry(Exception):
    """Saved secrets would be sent to a new address, so they must be typed again."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


def mask_websocket_headers(headers: dict[str, str] | None) -> dict[str, str] | None:
    if not isinstance(headers, dict):
        return headers
    return dict.fromkeys(headers, MASKED_VALUE)


def mask_websocket_url(url: str | None) -> str | None:
    if not url:
        return url
    parts = urlsplit(url)
    netloc = parts.netloc
    if "@" in netloc:
        netloc = f"{MASKED_VALUE}@{netloc.rsplit('@', 1)[1]}"
    query = urlencode(
        [
            (name, MASKED_VALUE)
            for name, _ in parse_qsl(parts.query, keep_blank_values=True)
        ],
        safe="*",
    )
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


class WebsocketFields(TypedDict, total=False):
    websocket_url: str | None
    websocket_headers: dict[str, str] | None


def _destination(url: str) -> tuple[str, str | None, int | str | None]:
    parts = urlsplit(url)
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


def _has_credential_fields(data: ProviderCredentialsInput) -> bool:
    return data.provider_was_provided or any(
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
        ]
    )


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


def _apply_secrets(creds, *, api_key: str, api_secret: str, provider_changed: bool):
    if api_key and not is_masked(api_key):
        creds.api_key = api_key
    elif provider_changed:
        creds.api_key = ""
    if api_secret and not is_masked(api_secret):
        creds.api_secret = api_secret
    elif provider_changed:
        creds.api_secret = ""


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


_KEY_STORAGE = {"vapi": "vapi", "bland": "vapi", "retell": "retell"}
_REENTER_KEY = "Enter a new API key for this provider."


def provider_family(provider):
    name = str(provider or "").strip().lower()
    return "livekit" if name == "livekit_bridge" else name


def _recorded_provider(version):
    snapshot = getattr(version, "configuration_snapshot", None)
    return snapshot.get("provider") if isinstance(snapshot, dict) else None


def credential_row_matches(row, version, provider):
    """Check the pin and both possible owners before reading or adopting a key."""
    if row.agent_definition_id not in (None, version.agent_definition_id):
        return False
    provider = provider_family(provider)
    if provider not in _KEY_STORAGE:
        return True
    if row.provider_type != _KEY_STORAGE[provider]:
        return False
    recorded = _recorded_provider(version)
    if recorded and provider_family(recorded) != provider:
        return False
    # Migration 0071 encoded Bland as Vapi. The current definition is mutable;
    # it cannot fill in missing provenance on either version.
    if provider == "bland" and not recorded:
        return False
    if row.agent_version_id is None:
        current = provider_family(version.agent_definition.provider)
        if provider == "bland" or (provider == "vapi" and current != provider):
            assistant = row.assistant_id.strip()
            snapshot = version.configuration_snapshot or {}
            if not isinstance(snapshot, dict):
                return False
            pinned = snapshot.get("assistant_id")
            if not isinstance(pinned, str):
                return False
            return bool(assistant) and pinned.strip() == assistant
        return True
    owner = version if row.agent_version_id == version.pk else row.agent_version
    if owner.agent_definition_id != version.agent_definition_id:
        return False
    owner_provider = _recorded_provider(owner)
    if not owner_provider and provider != "bland":
        owner_provider = version.agent_definition.provider
    return provider_family(owner_provider) == provider


def _key_row(agent, version, *, allow_legacy=True):
    own = getattr(version, "credentials", None)
    if own is not None and own.api_key:
        return own
    if allow_legacy:
        return getattr(agent, "credentials_legacy", None)
    return None


def _save_key_row(agent, version, provider, *, allow_legacy=True):
    own = getattr(version, "credentials", None)
    # An empty Vapi row can use the definition fallback. Do not fill it from
    # an older legacy row just because no new key was typed.
    if provider == "vapi" and own is not None and agent.api_key:
        return own
    return _key_row(agent, version, allow_legacy=allow_legacy)


def validate_provider_key(agent, version, provider, api_key, *, allow_legacy=True):
    """Inspect the pre-edit definition and source before a mask can be resolved."""
    key = (api_key or "").strip()
    provider = provider_family(provider)
    if provider not in _KEY_STORAGE or _typed(key):
        return
    source = provider_family(_recorded_provider(version) or agent.provider)
    if provider != source or provider != provider_family(agent.provider):
        if is_masked(key) or agent.api_key:
            raise CredentialsNeedReentry(_REENTER_KEY)
        saved = ProviderCredentials.all_objects.filter(
            Q(agent_definition=agent) | Q(agent_version__agent_definition=agent)
        )
        if saved.exclude(api_key="", api_secret="").exists():
            raise CredentialsNeedReentry(_REENTER_KEY)
    row = _save_key_row(agent, version, provider, allow_legacy=allow_legacy)
    if row is None or not row.api_key:
        return
    if version is None:
        if (
            provider == "bland"
            or row.agent_version_id is not None
            or row.provider_type != _KEY_STORAGE[provider]
        ):
            raise CredentialsNeedReentry(_REENTER_KEY)
    elif not credential_row_matches(row, version, provider):
        raise CredentialsNeedReentry(_REENTER_KEY)


def key_for_version_save(agent, version, provider, api_key):
    """Resolve retained generic keys against the source, never the new version."""
    provider = provider_family(provider)
    validate_provider_key(agent, version, provider, api_key)
    if _typed(api_key or "") or version is None:
        return api_key
    if provider not in _KEY_STORAGE:
        source = _recorded_provider(version) or agent.provider
        same_family = provider_family(provider) == provider_family(source)
        if not same_family or not is_masked(api_key or ""):
            return None
    row = _save_key_row(agent, version, provider)
    if row is None or not credential_row_matches(row, version, provider):
        return None
    try:
        value = row.get_api_key()
        if row.api_key and not value:
            raise CredentialsNeedReentry(_REENTER_KEY)
        return value or None
    except ValueError as exc:
        raise CredentialsNeedReentry(_REENTER_KEY) from exc


def _adopt_legacy_credentials(version, provider):
    """Migrate credentials from the old agent_definition FK to this version."""
    legacy = getattr(version.agent_definition, "credentials_legacy", None)
    if legacy is None or legacy.agent_version_id is not None:
        return False
    if not credential_row_matches(legacy, version, provider):
        return False
    legacy.agent_version = version
    legacy.agent_definition = None
    legacy.save(update_fields=["agent_version", "agent_definition"])
    return True


@transaction.atomic
@force_primary()
def sync_provider_credentials(
    version, data: ProviderCredentialsInput, *, allow_legacy=True
):
    """Create or update version-scoped ProviderCredentials."""
    agent = AgentDefinition.no_workspace_objects.select_for_update(of=("self",)).get(
        pk=version.agent_definition_id
    )
    target = AgentVersion.no_workspace_objects.select_for_update(of=("self",)).get(
        pk=version.pk, agent_definition=agent
    )
    target.agent_definition = agent
    recorded = _recorded_provider(target)
    provider = data.provider.strip()
    family = provider_family(provider)
    allow_legacy = allow_legacy or family not in _KEY_STORAGE
    if not _has_credential_fields(data):
        if (
            allow_legacy
            and not getattr(target, "credentials", None)
            and _adopt_legacy_credentials(target, recorded or agent.provider)
        ):
            version.credentials = target.credentials
        return

    validate_provider_key(
        agent, target, provider, data.api_key, allow_legacy=allow_legacy
    )
    family_changed = provider_family(recorded or agent.provider) != family

    if family == "livekit":
        provider_type = ProviderCredentials.ProviderType.LIVEKIT
        api_key = (data.livekit_api_key or "").strip()
        api_secret = (data.livekit_api_secret or "").strip()
        assistant_id = ""
        server_url = (data.livekit_url or "").strip()
        agent_name = (data.livekit_agent_name or "").strip()
        config_json = data.livekit_config_json
        max_concurrency = data.livekit_max_concurrency
    elif family == "retell":
        provider_type = ProviderCredentials.ProviderType.RETELL
        api_key = (data.api_key or "").strip()
        api_secret = ""
        assistant_id = (data.assistant_id or "").strip()
        server_url = ""
        agent_name = ""
        config_json = None
        max_concurrency = data.livekit_max_concurrency
    else:
        provider_type = ProviderCredentials.ProviderType.VAPI
        api_key = (data.api_key or "").strip()
        api_secret = ""
        assistant_id = (data.assistant_id or "").strip()
        server_url = ""
        agent_name = ""
        config_json = None
        max_concurrency = data.livekit_max_concurrency

    authored_key = family in _KEY_STORAGE and _typed(api_key)
    creds = getattr(target, "credentials", None)
    if creds is None:
        if (
            allow_legacy
            and not family_changed
            and (recorded == provider or not authored_key)
            and _adopt_legacy_credentials(target, provider)
        ):
            creds = target.credentials
        else:
            creds = ProviderCredentials(
                agent_version=target,
                provider_type=provider_type,
            )
    if creds.agent_definition_id not in (None, agent.pk):
        raise CredentialsNeedReentry("This credential belongs to a different agent.")
    provider_changed = family_changed or creds.provider_type != provider_type
    if not provider_changed and (creds.api_key or creds.api_secret):
        refuse_moved_secrets(
            stored_url=creds.server_url,
            new_url=server_url,
            api_key=api_key,
            api_secret=api_secret,
        )
    creds.provider_type = provider_type

    _apply_secrets(
        creds, api_key=api_key, api_secret=api_secret, provider_changed=provider_changed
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
    creds.save()
    version.credentials = creds
    if recorded != provider and (data.provider_was_provided or authored_key):
        # In particular, two different authored providers can share one row type.
        target.configuration_snapshot = {
            **(target.configuration_snapshot or {}),
            "provider": provider,
        }
        target.save(update_fields=["configuration_snapshot"])
        version.configuration_snapshot = target.configuration_snapshot


def resolve_api_key_for_version(version):
    """Read API key from version's credentials.

    Falls back to legacy credentials on the agent definition's old FK
    for versions that predate the ProviderCredentials migration (0076).

    Returns decrypted API key string, or None if not configured.
    """
    if version is None:
        return None
    agent = version.agent_definition
    provider = _recorded_provider(version) or agent.provider
    row = _key_row(agent, version)
    if row is None or not credential_row_matches(row, version, provider):
        return None
    return row.get_api_key() or None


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

    agents = AgentDefinition.objects.filter(organization=organization, deleted=False)
    if workspace is not None:
        agents = agents.filter(workspace=workspace)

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
            # The agent's tab may list none of what tests it, so the refusal names no
            # count and asks for nothing the page doesn't show.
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
