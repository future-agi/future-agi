from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from itertools import chain
from typing import Any, Literal, TypedDict, cast
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

from django.db import transaction
from django.db.models import F, Q, QuerySet
from django.utils import timezone
from rest_framework import serializers

from model_hub.models.develop_dataset import KnowledgeBaseFile
from model_hub.services.knowledge_base_scope import knowledge_base_files_for_scope
from simulate.models import AgentDefinition, AgentVersion
from simulate.models.agent_definition import ProviderCredentials
from simulate.services.types.agent_definition import ProviderCredentialsInput

MASKED_VALUE = "********"
KNOWLEDGE_BASE_NOT_FOUND = "Knowledge base not found in this workspace."
SERVER_URL_CHANGE_NEEDS_SECRETS = (
    "Enter the API key and secret again to change the server URL."
)
ENDPOINT_KEY_NEEDS_REENTRY = (
    "Enter the API key again to change where the endpoint URL connects."
)
STORED_KEY_NEEDS_HTTPS = "This endpoint must use https or wss to receive a stored key."
ENDPOINT_URL_UNREADABLE = "The endpoint URL can't be read. Enter it again."
CREDENTIALS_UNREADABLE = (
    "This agent's stored credentials can't be read, so its endpoint can't be "
    "changed. Support can reset them."
)
# The connectors that reach an agent through an HTTP chat endpoint.
ENDPOINT_CONNECTORS = frozenset({"http", "chat_endpoint"})
# The names a harness credential set holds a chat endpoint's key under.
ENDPOINT_KEY_ENV_NAMES = ("ALK_RUNNER_TARGET_API_KEY", "API_KEY", "api_key")
ENDPOINT_URL_CHANGE_NEEDS_KEY = (
    "Enter the API key again to change where the endpoint URL connects."
)


def scoped_knowledge_base_queryset(
    *,
    organization: Any = None,
    workspace: Any = None,
    agent: AgentDefinition | None = None,
) -> QuerySet[KnowledgeBaseFile]:
    """Live knowledge bases in the agent's own organization and workspace.

    When an existing ``agent`` is given, its own organization and workspace
    always win over whatever the request carries. Never reads ambient
    workspace context.
    """
    if agent is not None:
        org_id: Any = getattr(agent, "organization_id", None)
        if org_id is None:
            org_id = getattr(agent, "organization", None)
        ws_id: Any = getattr(agent, "workspace_id", None)
        if ws_id is None:
            ws_id = getattr(agent, "workspace", None)
    else:
        org_id = getattr(organization, "pk", organization)
        ws_id = getattr(workspace, "pk", workspace)
    if not org_id:
        return KnowledgeBaseFile.no_workspace_objects.none()
    return cast(
        QuerySet[KnowledgeBaseFile],
        knowledge_base_files_for_scope(org_id, ws_id),
    )


def knowledge_base_in_scope(
    kb_id: Any,
    *,
    organization: Any = None,
    workspace: Any = None,
    agent: AgentDefinition | None = None,
) -> bool:
    """Return True when ``kb_id`` resolves inside the agent's scope."""
    if kb_id is None:
        return False
    raw_id = getattr(kb_id, "pk", kb_id)
    try:
        parsed = raw_id if isinstance(raw_id, UUID) else UUID(str(raw_id))
    except (TypeError, ValueError):
        return False
    queryset = scoped_knowledge_base_queryset(
        organization=organization,
        workspace=workspace,
        agent=agent,
    )
    return queryset.filter(pk=parsed).exists()


def validate_agent_knowledge_base(
    kb_id: Any,
    *,
    organization: Any = None,
    workspace: Any = None,
    agent: AgentDefinition | None = None,
) -> None:
    """Reject a knowledge_base id outside the agent's org and workspace."""
    if kb_id is None:
        return
    if not knowledge_base_in_scope(
        kb_id,
        organization=organization,
        workspace=workspace,
        agent=agent,
    ):
        raise serializers.ValidationError(
            {"knowledge_base": [KNOWLEDGE_BASE_NOT_FOUND]},
            code="does_not_exist",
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

    def __init__(
        self,
        message: str,
        code: str | None = None,
        details: dict[str, list[str]] | None = None,
    ):
        super().__init__(message)
        self.message = message
        self.code = code
        self.details = details


def mask_websocket_headers(headers: dict[str, str] | None) -> dict[str, str] | None:
    if not isinstance(headers, dict):
        return headers
    return dict.fromkeys(headers, MASKED_VALUE)


def mask_websocket_url(url: str | None) -> str | None:
    if not url:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        # Not a URL that can be taken apart: nothing of it is shown.
        return MASKED_VALUE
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
    if any(
        part and not part.partition("=")[2].strip("=")
        for part in parts.query.split("&")
    ):
        # A part without a value may be a value without a name (a padded one ends
        # with "="), so the whole query is shown as one masked value.
        query = MASKED_VALUE
    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def websocket_url_secrets(url: str | None) -> tuple[str, ...]:
    """What ``mask_websocket_url`` hides of ``url``, as a log line or an error text
    spells it: the user part with its ``@``, and each part of the query."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return (str(url),)
    user, at, _ = parts.netloc.rpartition("@")
    return (
        *((f"{user}@",) if at else ()),
        *(part for part in parts.query.split("&") if part),
    )


class WebsocketFields(TypedDict, total=False):
    websocket_url: str | None
    websocket_headers: dict[str, str] | None


_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _destination(url: str) -> tuple[str, str | None, int | str | None]:
    try:
        parts = urlsplit(url)
    except ValueError:
        raise CredentialsNeedReentry(ENDPOINT_URL_UNREADABLE) from None
    try:
        port: int | str | None = parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        port = parts.netloc.rsplit(":", 1)[-1]
    return parts.scheme, parts.hostname, port


_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}


def _endpoint(url: str) -> tuple[str, str | None, int | str | None]:
    """Scheme, host and port of a URL, with the scheme's default port filled in."""
    scheme, host, port = _destination(url)
    return scheme, host, _DEFAULT_PORTS.get(scheme) if port is None else port


def takes_stored_key(url: str | None) -> bool:
    """Whether a stored key may go to this URL: only over TLS, so https or wss."""
    return str(url or "").strip().lower().startswith(("https://", "wss://"))


def _ambiguous_url(url: str) -> bool:
    """Whether parsers may disagree on where a URL connects: it holds a backslash
    or userinfo (``user:pass@``), names no host, or does not parse."""
    if "\\" in url:
        return True
    try:
        parts = urlsplit(url)
        return "@" in parts.netloc or not parts.hostname
    except ValueError:
        return True


def same_endpoint(url: str | None, other: str | None) -> bool:
    """Whether two URLs reach the same endpoint: the same scheme, host and port.

    A path change does not count. A URL holding a backslash or userinfo, or
    naming no host, is the same endpoint only as exactly the same text, since
    parsers disagree on where it connects.
    """
    first, second = str(url or "").strip(), str(other or "").strip()
    if not first or not second:
        return False
    if first == second:
        return True
    if _ambiguous_url(first) or _ambiguous_url(second):
        return False
    return _endpoint(first) == _endpoint(second)


def _restore_url(url: str | None, stored: str | None, moved: bool) -> str | None:
    if not url or not stored or MASKED_VALUE not in url:
        return url
    if moved:
        raise CredentialsNeedReentry(
            "Enter the websocket URL's credentials again to change where it connects."
        )
    try:
        new, old = urlsplit(url), urlsplit(stored)
    except ValueError:
        raise CredentialsNeedReentry(ENDPOINT_URL_UNREADABLE) from None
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
    # A query shown as one masked value comes back exactly as it is stored.
    query = urlencode(restored, safe="*").replace(f"{MASKED_VALUE}=", old.query)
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


def _moved(url: str, stored_url: str) -> bool:
    """Whether ``url`` connects somewhere other than ``stored_url``. A URL that
    can't be read counts as moved, so the save that replaces it goes through the
    re-entry rules instead of failing. So does a backslash in either URL, which
    parsers read as different hosts, unless the text is the same."""
    if url == stored_url:
        return False
    if "\\" in url or "\\" in stored_url:
        return True
    try:
        return _destination(url) != _destination(stored_url)
    except CredentialsNeedReentry:
        return True


def merge_websocket_secrets(
    incoming: WebsocketFields,
    stored_url: str | None,
    stored_headers: dict[str, str] | None,
) -> WebsocketFields:
    """Masked websocket values sent back on save take their stored values, but only
    while the URL still points at the same host; otherwise they must be typed again.
    Saved headers are never kept for a new host: they must be sent again or cleared."""
    url = incoming.get("websocket_url", stored_url)
    moved = bool(stored_url and url and _moved(url, stored_url))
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


def _agent_credential_rows(agent: AgentDefinition) -> QuerySet[ProviderCredentials]:
    """Every credential row of the agent: its legacy row and the rows of all its
    versions, drafts, archived and deleted ones included, as readers find them."""
    return ProviderCredentials._base_manager.using("default").filter(
        Q(agent_definition_id=agent.pk) | Q(agent_version__agent_definition_id=agent.pk)
    )


def serves_endpoint_key(providers: Iterable[Any], runtime: Any) -> bool:
    """Whether a reader may send this version's credential set to an endpoint URL
    under the endpoint key names (``ENDPOINT_KEY_ENV_NAMES``), with the agent's
    provider being any of ``providers``.

    A save passes the provider before it and the one after it, so a set either
    state serves counts. True for every version of an OpenAI-compatible chat
    endpoint agent (provider "others"), whose sets an adaptation reads
    (``connected_agent_connection``), and for a version that reaches its agent
    through an HTTP chat endpoint (connector http or chat_endpoint), which a
    harness build's resolver serves. Any other version (a code agent's, say) may
    hold API_KEY for its own use.
    """
    if any(str(one or "").strip().lower() == "others" for one in providers):
        return True
    payload = getattr(runtime, "agent_payload", None)
    payload = payload if isinstance(payload, Mapping) else {}
    connector = str(payload.get("connector") or "").strip().lower()
    return connector in ENDPOINT_CONNECTORS


def _credential_sets_with_endpoint_keys(
    agent: AgentDefinition,
    *,
    providers: Iterable[Any],
    lock: bool = False,
    unreadable: bool = False,
) -> Iterator[tuple[Any, Any, list[str]]]:
    """Each harness credential set of the agent's versions that holds an endpoint
    key a reader may send under any of ``providers`` (``serves_endpoint_key``),
    with its decoded set and the names it holds the key under.

    A set that can't be decoded is passed over and stays as it is, unread. With
    ``unreadable`` it is yielded too, with no set and every endpoint key name,
    since it may hold a key once it can be read again; but not a set of a deleted
    or discarded version (or a deleted set), which no reader reads, so it never
    blocks a save. A readable set is yielded whatever its version's state.
    """
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import endpoint_credential_set
    from simulate.services.hosted_harness import HostedHarnessError

    discarded = HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
    runtimes = (
        HarnessAgentVersionRuntime._base_manager.using("default")
        .filter(
            Q(agent_definition_id=agent.pk)
            | Q(agent_version__agent_definition_id=agent.pk)
        )
        .exclude(credential_blob__isnull=True)
        .exclude(credential_blob="")
        .annotate(version_deleted=F("agent_version__deleted"))
        .order_by("pk")
    )
    providers = tuple(providers)
    if lock:
        runtimes = runtimes.select_for_update(of=("self",))
    for runtime in runtimes:
        if not serves_endpoint_key(providers, runtime):
            continue
        try:
            secret_set = endpoint_credential_set(runtime)
        except HostedHarnessError:
            gone = (
                runtime.deleted
                or bool(getattr(runtime, "version_deleted", False))
                or runtime.preflight_status == discarded
            )
            if unreadable and not gone:
                yield runtime, None, list(ENDPOINT_KEY_ENV_NAMES)
            continue
        held = [name for name in ENDPOINT_KEY_ENV_NAMES if name in secret_set.env]
        if held:
            yield runtime, secret_set, held


def _refuse_unreadable_credential_sets(
    agent: AgentDefinition, providers: Iterable[Any]
) -> None:
    """Refuse to move the agent's endpoint, or clear its keys, while a credential
    set a reader may send under any of ``providers`` can't be decoded: it can't be
    cleared, and its key would reach the new endpoint once it can be read again.
    Nothing is written."""
    found = _credential_sets_with_endpoint_keys(
        agent, providers=providers, unreadable=True
    )
    if any(secret_set is None for _, secret_set, _ in found):
        raise CredentialsNeedReentry(CREDENTIALS_UNREADABLE, "credentials_unreadable")


def _endpoint_key_stored(agent: AgentDefinition, providers: Iterable[Any]) -> bool:
    """Whether the agent holds a key: on itself, on any of its credential rows, or
    in any of its versions' harness credential sets a reader may send under any of
    ``providers``. A set that can't be read counts as holding one. A version pinned
    to another endpoint than the agent's keeps its key to itself: it does not count.
    """
    if str(agent.api_key or "").strip():
        return True
    rows = (
        _agent_credential_rows(agent)
        .exclude(api_key="")
        .select_related("agent_version")
    )
    sets = _credential_sets_with_endpoint_keys(
        agent, providers=providers, unreadable=True
    )
    holders = chain(
        (row.agent_version for row in rows),
        (runtime.agent_version for runtime, _, _ in sets),
    )
    return any(
        not url or same_endpoint(url, agent.websocket_url)
        for url in map(pinned_endpoint, holders)
    )


def config_endpoint(agent_payload: Any) -> str:
    """The endpoint URL a harness agent's settings name: ``config.url``."""
    payload = agent_payload if isinstance(agent_payload, Mapping) else {}
    config = payload.get("config")
    if not isinstance(config, Mapping):
        return ""
    return str(config.get("url") or config.get("endpoint_url") or "").strip()


def pinned_endpoint(version: AgentVersion | None) -> str:
    from simulate.models import HarnessAgentVersionRuntime

    if version is None:
        return ""
    url = str((version.configuration_snapshot or {}).get("websocket_url") or "").strip()
    payload = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version.pk,
            source_kind=HarnessAgentVersionRuntime.SourceKind.PROVIDER,
        )
        .values_list("agent_payload", flat=True)
        .first()
    )
    return url if same_endpoint(url, config_endpoint(payload)) else ""


def fresh_endpoint_key(incoming: Mapping[str, Any]) -> str:
    """The key typed in this save; empty for none, a mask or a stored value."""
    typed_key = str(incoming.get("api_key") or "").strip()
    if _typed(typed_key) and not typed_key.startswith("enc::"):
        return typed_key
    return ""


def _sends_no_key(incoming: Mapping[str, Any]) -> bool:
    """Whether this save sends the key field empty: on an endpoint move, "no key"."""
    return "api_key" in incoming and not str(incoming.get("api_key") or "").strip()


def refuse_moved_endpoint_key(
    agent: AgentDefinition, incoming: Mapping[str, Any], *, provider_after: Any
) -> bool:
    """A stored key goes only to the endpoint it was saved with.

    The endpoint is the URL's origin: its scheme, host and port. The path is not
    part of it, so a path change keeps the stored key. Setting the endpoint URL
    to another origin, to a URL parsers may read differently, or setting one
    where none was saved, is a move. A move needs the key typed again in the same
    save, or the key sent empty to go on with no key. This holds whether or not
    VOICE_CREDENTIAL_REENTRY_ENFORCED is on. Call it with the agent as stored,
    before the save changes it, and only for an agent that is not a voice
    provider after the save: a voice provider's key never goes to this URL.

    Returns whether the save moves the endpoint, so that once it is written the
    keys stored for the old endpoint are cleared (``clear_moved_endpoint_keys``).
    An empty key leaves none. While a credential set that could hold a key can't
    be read, no move is accepted, key typed or not. A set counts if it is served
    under the provider before the save or ``provider_after``.
    """
    if "websocket_url" not in incoming:
        return False
    new_url = str(incoming.get("websocket_url") or "").strip()
    if not new_url or same_endpoint(new_url, agent.websocket_url):
        return False
    providers = (agent.provider, provider_after)
    _refuse_unreadable_credential_sets(agent, providers)
    if (
        not fresh_endpoint_key(incoming)
        and not _sends_no_key(incoming)
        and _endpoint_key_stored(agent, providers)
    ):
        raise CredentialsNeedReentry(ENDPOINT_KEY_NEEDS_REENTRY)
    return True


def clear_moved_endpoint_keys(
    agent: AgentDefinition,
    *,
    providers: Iterable[Any],
    keep_row_id: Any = None,
    keep_definition_key: bool,
    live_version: AgentVersion | None = None,
) -> None:
    """After the endpoint URL moved or the provider changed, clear every key stored
    for the old destination.

    Clears the key on every credential row of the agent (see
    ``_agent_credential_rows``) except ``keep_row_id``, the row that took the key
    typed in this save; the definition's own key unless ``keep_definition_key``
    (this save set it to the typed key); and the endpoint key entries of every
    harness credential set a reader may send under any of ``providers``, the
    provider before the save and the one after (``serves_endpoint_key``). An active
    ``live_version`` pinned to its own endpoint (``pinned_endpoint``) keeps its set's
    key and its own row's, unless that row is also the agent's legacy row. Every
    other entry and file of a set is kept as it is. While such a set can't be
    decoded, nothing is cleared and ``CredentialsNeedReentry`` is raised, so the
    caller's transaction rolls the save back; the set itself is never touched.
    Runs in the save's transaction.
    """
    from simulate.services.harness_agent_versions import _encode

    sets = list(
        _credential_sets_with_endpoint_keys(
            agent, providers=providers, lock=True, unreadable=True
        )
    )
    if any(secret_set is None for _, secret_set, _ in sets):
        raise CredentialsNeedReentry(CREDENTIALS_UNREADABLE, "credentials_unreadable")
    rows = _agent_credential_rows(agent).exclude(api_key="")
    if keep_row_id is not None:
        rows = rows.exclude(pk=keep_row_id)
    kept_version_id = None
    if live_version and live_version.is_active and pinned_endpoint(live_version):
        kept_version_id = live_version.pk
        rows = rows.exclude(
            agent_version_id=kept_version_id, agent_definition__isnull=True
        )
    rows.update(api_key="", updated_at=timezone.now())
    if not keep_definition_key:
        definition = AgentDefinition._base_manager.using("default").filter(pk=agent.pk)
        definition.exclude(Q(api_key="") | Q(api_key__isnull=True)).update(api_key="")
        if agent.api_key:
            agent.api_key = ""
    for runtime, secret_set, held in sets:
        if kept_version_id and runtime.agent_version_id == kept_version_id:
            continue
        for name in held:
            del secret_set.env[name]
        runtime.credential_blob = _encode(secret_set)
        runtime.save(update_fields=["credential_blob", "updated_at"])


def moves_endpoint(stored_url: str, new_url: str) -> bool:
    """Whether a saved key would go to another scheme, host or port. A URL set where
    none is saved counts as a move: the old one may just have been cleared."""
    if not new_url or new_url == stored_url:
        return False
    # Clients disagree on which host a URL that holds a backslash reaches.
    if not stored_url or "\\" in stored_url + new_url:
        return True
    return _destination(new_url) != _destination(stored_url)


def sync_provider_credentials(version, data: ProviderCredentialsInput):
    """Return the written version; a changed destination belongs to a successor."""
    from simulate.services.voice_binding_writer import sync_locked

    return sync_locked(version, data)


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
        try:
            key = row.get_api_key()
        except ValueError:
            raise VapiConfigurationError("Vapi credential could not be read") from None
        assistant = row.assistant_id or assistant

    if not isinstance(key, str) or not key.strip():
        raise VapiConfigurationError("Vapi API key is not configured")
    if not isinstance(assistant, str) or not assistant.strip():
        raise VapiConfigurationError("Vapi assistant ID is not configured")
    return VapiConfiguration(key, assistant, source)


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

    Used to inspect or carry a version's Vapi public key.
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
