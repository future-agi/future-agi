"""Versions of a connected agent, made from the Agents page: Sync, a new upload, a
prompt edit or a credentials change, each through the one version engine; which
version is production; and whether an environment follows it or is pinned."""

from __future__ import annotations

import re
import tarfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import UUID

import structlog
from django.db import transaction
from django.db.models import Case, CharField, F, Q, QuerySet, Value, When
from django.utils import timezone
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
    ProviderCredentials,
)
from simulate.serializers.harness_job import CONNECTOR_ALIASES, source_entry
from simulate.services.agent_definition import (
    config_endpoint,
    pinned_endpoint,
    same_endpoint,
)
from simulate.services.agent_fix_runs import refuse_outside_the_epoch
from simulate.services.connected_agent_config import (
    chat_transport_of,
    is_chat_endpoint,
    runtime_connection,
)
from simulate.services.harness_agent_versions import (
    POLICY_FOLLOW,
    POLICY_KEY,
    POLICY_PINNED,
    _last_in_production,
    becomes_production,
    bound_environments,
    create_agent_version,
    discard_agent_version,
    environment_owned,
    environment_policy,
    generated_value_names,
    lock_agent_production,
    make_production,
    missing_required_choices,
    missing_required_names,
    next_version_number,
    promote_to_production,
    record_hand_move,
    recorded_at_build,
    rejected_value_names,
    retry_preflight,
    stamp_requested_at,
    store_endpoint_key,
    stored_choices,
    stored_version_values,
    trigger_label,
    uploaded_fingerprint,
    values_made_by_environment,
    version_credential_names,
    version_of,
    version_provider_keys,
)
from simulate.services.harness_releases import HTTP_CHAT_CONNECTORS
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_runner import TARGET_API_KEY_ENV
from simulate.services.voice_binding import CURRENT, MARKER, logical
from simulate.services.voice_binding_writer import edit_binding
from tracer.models.observability_provider import ObservabilityProvider

if TYPE_CHECKING:
    from simulate.services.harness_agent_changes import AgentEdit

logger = structlog.get_logger(__name__)

Trigger = HarnessAgentVersionRuntime.Trigger
SourceKind = HarnessAgentVersionRuntime.SourceKind
Status = HarnessAgentVersionRuntime.PreflightStatus

# The provider a connector reads its agent from, when the two names differ.
_SYNC_PROVIDERS = {"retell_chat": "retell"}
_CONFIGURED_KINDS = {"livekit": SourceKind.LIVEKIT, "phone": SourceKind.PHONE}
_CONNECTOR_ALIASES = {"livekit_bridge": "livekit", "http": "chat_endpoint"}
_FIRST_VERSION_KINDS = {**_CONFIGURED_KINDS, "http": SourceKind.PROVIDER}
_TARGET_KEYS = {"vapi": "assistant_id", "retell": "agent_id", "retell_chat": "agent_id"}
KIND_SYNC = "sync"
KIND_UPLOAD = "upload"
KIND_CREDENTIALS = "credentials"
KIND_MANUAL = "manual"
KIND_SKILLS = "skills"
KIND_MOVE = "move"
KINDS = (KIND_SYNC, KIND_UPLOAD, KIND_CREDENTIALS, KIND_MANUAL, KIND_SKILLS, KIND_MOVE)

_VOICE_HOSTED_PROVIDERS = frozenset(
    {"vapi", "retell", "bland", "livekit", "livekit_bridge"}
)
_CHAT_HOSTED_PROVIDERS = frozenset({"retell_chat"})
_HOSTED_MOVE_SOURCES = _VOICE_HOSTED_PROVIDERS | _CHAT_HOSTED_PROVIDERS
_VOICE_MOVE_TARGETS = frozenset({"vapi", "retell", "livekit", "livekit_bridge"})
_CHAT_MOVE_TARGETS = frozenset({"retell_chat"})


@dataclass(frozen=True)
class VersionChange:
    version: AgentVersion
    created: bool


def connected_payload(
    connector: str,
    *,
    target: str,
    inbound: bool,
    speaks_first: bool | None,
    prompt: str = "",
    livekit_url: str = "",
    model: str = "",
    chat_transport: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The runtime payload of a connected agent. A chat endpoint's ``chat_transport`` (the
    checked output of ``chat_transport_config``) is stored in its config beside the url."""
    chat = connector in ("retell_chat", "http", "chat_endpoint")
    config: dict[str, Any] = {}
    if connector in _TARGET_KEYS:
        config[_TARGET_KEYS[connector]] = target
    elif connector == "livekit":
        config.update(agent_name=target, livekit_url=livekit_url)
    elif connector == "phone":
        config["phone_number"] = target
    elif connector in ("http", "chat_endpoint"):
        config["url"] = target
        config["model"] = model
        config.update(chat_transport or {})
    if not chat:
        config["inbound"] = inbound
        config["target_speaks_first"] = speaks_first
    if connector in _CONFIGURED_KINDS or connector in ("http", "chat_endpoint"):
        config["target_system_prompt"] = prompt
    payload: dict[str, Any] = {
        "connector": connector,
        "mode": "connect_only",
        "config": {
            name: value for name, value in config.items() if value not in (None, "")
        },
    }
    if not chat:
        payload["call_direction"] = "inbound" if inbound else "outbound"
    return payload


def _text(value: Any) -> str:
    return str(value or "").strip()


def connect_kind(fields: Mapping[str, Any]) -> str | None:
    """The connector an agent with these settings connects through: Vapi or Retell
    with both an assistant and a key (a Retell agent that is not a voice agent
    connects as Retell chat), a LiveKit voice agent, or a voice agent reached on its
    own number; None for any other. The create form and a build recording an older
    version both ask this."""
    from simulate.serializers.requests.agent_definition import configured_connector
    from simulate.services.provider_profile import reads_at_connect

    provider = _text(fields.get("provider"))
    if reads_at_connect(
        provider, _text(fields.get("assistant_id")), _text(fields.get("api_key"))
    ):
        voice = fields.get("agent_type") == AgentDefinition.AgentTypeChoices.VOICE
        return "retell_chat" if provider == "retell" and not voice else provider
    return configured_connector(fields)


def environment_of(
    definition: AgentDefinition, environment_id: UUID
) -> HostedHarnessJob:
    """A live environment of the agent's organization, or ``environment_not_found``."""
    environment = HostedHarnessJob.objects.filter(
        id=environment_id,
        organization_id=definition.organization_id,
        environment__isnull=True,
        deleted=False,
    ).first()
    if environment is None:
        raise HostedHarnessError(
            "environment_not_found", "environment not found", status_code=404
        )
    return environment


def _versions_of(definition: AgentDefinition) -> QuerySet[AgentVersion]:
    return AgentVersion.no_workspace_objects.filter(
        agent_definition_id=definition.id
    ).order_by("-version_number")


def production_version(definition: AgentDefinition) -> AgentVersion | None:
    return _versions_of(definition).filter(status="active").first()


def latest_version(definition: AgentDefinition) -> AgentVersion | None:
    return _versions_of(definition).first()


def _runtime(version: AgentVersion | None) -> HarnessAgentVersionRuntime | None:
    if version is None:
        return None
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=version)
        .defer("credential_blob", "diff")
        .first()
    )


_CHAT_ENDPOINT_URL_REGEX = r"^\s*(?:https?|wss?)://\S"
_CHAT_ENDPOINT_URL_RE = re.compile(_CHAT_ENDPOINT_URL_REGEX, re.IGNORECASE)


def _configured_connector(definition: AgentDefinition) -> str:
    connector = str(definition.provider or "")
    connector = _CONNECTOR_ALIASES.get(connector, connector)
    if (
        connector == "others"
        and definition.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        and str(definition.contact_number or "").strip()
        and not str(definition.assistant_id or "").strip()
        and not str(definition.websocket_url or "").strip()
    ):
        return "phone"
    if (
        connector == "others"
        and definition.agent_type == AgentDefinition.AgentTypeChoices.TEXT
        and bool(_CHAT_ENDPOINT_URL_RE.match(str(definition.websocket_url or "")))
    ):
        return "chat_endpoint"
    return connector


def _first_version_connector(definition: AgentDefinition) -> str:
    if definition.provider == "http" or is_chat_endpoint(
        definition.provider, definition.agent_type, definition.websocket_url
    ):
        return "http"
    return _configured_connector(definition)


def configured_connector_expression() -> Case:
    """``_configured_connector`` in SQL, for an agent row: what its stored provider is
    connected as."""
    return Case(
        *(
            When(provider=alias, then=Value(connector))
            for alias, connector in _CONNECTOR_ALIASES.items()
        ),
        When(
            Q(
                provider="others",
                agent_type=AgentDefinition.AgentTypeChoices.VOICE,
                contact_number__regex=r"\S",
            )
            & ~Q(assistant_id__regex=r"\S")
            & ~Q(websocket_url__regex=r"\S"),
            then=Value("phone"),
        ),
        When(
            provider="others",
            agent_type=AgentDefinition.AgentTypeChoices.TEXT,
            websocket_url__iregex=_CHAT_ENDPOINT_URL_REGEX,
            then=Value("chat_endpoint"),
        ),
        default=F("provider"),
        output_field=CharField(),
    )


def _syncs_from_provider(definition: AgentDefinition) -> bool:
    from simulate.services.provider_profile import PROVIDERS

    connector = str(definition.provider or "")
    return _SYNC_PROVIDERS.get(connector, connector) in PROVIDERS


def _change_parent_runtime(
    parent: AgentVersion | None,
) -> HarnessAgentVersionRuntime | None:
    """The parent's side row as a change of the agent reads it: a row a build recorded
    stands for none, so the change is made as before that build."""
    runtime = _runtime(parent)
    return None if recorded_at_build(runtime) else runtime


def _parent(definition: AgentDefinition) -> AgentVersion:
    parent = production_version(definition) or latest_version(definition)
    if parent is None:
        raise HostedHarnessError(
            "agent_has_no_version",
            "This agent has no version to change yet",
            status_code=409,
        )
    return parent


def _github_source(runtime: HarnessAgentVersionRuntime | None) -> dict[str, Any]:
    if runtime is None or runtime.source_kind != SourceKind.GITHUB:
        raise HostedHarnessError(
            "sync_unsupported",
            "Only an agent connected from a GitHub repository can be synced",
            status_code=422,
        )
    source = dict(runtime.source or {})
    access = (runtime.agent_payload or {}).get("source_access") or {}
    return {
        "kind": "github",
        "repository": source.get("repository"),
        "ref": source.get("ref"),
        "commit_sha": source.get("commit_sha"),
        "subfolder": source.get("subfolder"),
        "visibility": access.get("visibility") or "public",
        "installation_id": access.get("installation_id"),
        "repository_id": access.get("repository_id"),
    }


def _source_unreachable(status: str, *, retryable: bool = True) -> HostedHarnessError:
    return HostedHarnessError(
        "source_unreachable",
        "The repository's branch could not be read; try again",
        status_code=503,
        retryable=retryable,
        details={"status": status},
    )


def _source_gone() -> HostedHarnessError:
    return HostedHarnessError(
        "source_not_found",
        "The repository or branch no longer exists on GitHub",
        status_code=422,
    )


def _branch_head(definition: AgentDefinition, source: dict[str, Any]) -> str:
    from simulate.services.harness_agent_changes import mark_source_checked

    head: str = branch_head_of(
        definition.organization_id, definition.workspace_id, source
    )
    mark_source_checked([definition.id])
    return head


def branch_head_of(organization_id: Any, workspace_id: Any, source: dict[str, Any]):
    """The commit a source's branch points at now; a private repository is read
    through its installation, and a public one can be read anonymously."""
    from simulate.services.harness_agent_changes import github_head
    from simulate.services.harness_github import read_credential, read_refused

    installation_id = source.get("installation_id")
    if source.get("visibility") == "private":
        from integrations.services.github_app import (
            GitHubAppError,
            GitHubRateLimited,
            branch_head,
            installation_connected,
        )

        if not installation_id or not installation_connected(
            organization_id=organization_id,
            workspace_id=workspace_id,
            installation_id=str(installation_id),
        ):
            raise HostedHarnessError(
                "github_installation_not_connected",
                "Connect GitHub in Settings > Integrations before syncing a"
                " private repository",
                status_code=422,
            )
        try:
            sha = branch_head(
                str(installation_id),
                repository=str(source["repository"]),
                repository_id=source.get("repository_id"),
                ref=source.get("ref"),
            )
        except GitHubRateLimited as exc:
            raise read_refused("rate_limited", exc.reset_at) or _source_unreachable(
                exc.code
            ) from exc
        except GitHubAppError as exc:
            if (
                exc.code == "github_installation_token_failed"
                and not exc.retryable
                and exc.installation_gone
            ):
                raise read_refused("revoked") or _source_unreachable(
                    exc.code, retryable=False
                ) from exc
            raise _source_unreachable(exc.code, retryable=exc.retryable) from exc
        if sha is None:
            raise _source_gone()
        return sha
    with read_credential(
        organization_id, workspace_id, allow_public=True
    ) as credential:
        head = github_head(
            str(source["repository"]),
            source.get("ref"),
            credential=credential,
            purpose="create",
            repository_id=source.get("repository_id"),
        )
    if head.status == "not_found":
        raise _source_gone()
    if head.status not in ("ok", "not_modified") or not head.sha:
        raise read_refused(head.status, head.reset_at) or _source_unreachable(
            head.status
        )
    return head.sha


def sync_version(definition: AgentDefinition, *, user: Any = None) -> AgentVersion:
    """A version at the branch's current head, or the parent when it is at the head.
    A Vapi or Retell agent syncs from its provider instead."""
    parent = _parent(definition)
    runtime = _change_parent_runtime(parent)
    if runtime is not None and runtime.source_kind == SourceKind.PROVIDER:
        return provider_sync(definition, parent, dict(runtime.source or {}), user=user)
    if runtime is None and _syncs_from_provider(definition):
        return provider_sync(definition, parent, None, user=user)
    head_sha = _branch_head(definition, _github_source(runtime))
    version, _created = version_at_head(
        definition, head_sha, trigger=Trigger.SYNC, user=user
    )
    return version


def live_version_at(
    definition_id: Any,
    commit_sha: str,
    *,
    credential_fingerprints: Mapping[str, str],
    access: Mapping[str, Any],
    failed_stands: bool = False,
) -> AgentVersion | None:
    """The newest version of the agent made at ``commit_sha``, with these credentials
    and reached this way, that still stands for it: a discarded version does not,
    and a failed check only when ``failed_stands``."""
    not_standing = (
        (Status.DISCARDED,)
        if failed_stands
        else (
            Status.FAILED,
            Status.DISCARDED,
        )
    )
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=definition_id,
            source__commit_sha__iexact=commit_sha,
            credential_fingerprints=dict(credential_fingerprints),
            agent_payload__source_access=dict(access),
        )
        .exclude(preflight_status__in=not_standing)
        .select_related("agent_version")
        .defer("credential_blob", "diff")
        .order_by("-created_at")
        .first()
    )
    return runtime.agent_version if runtime is not None else None


def _restart_stalled_check(version: AgentVersion) -> None:
    """Start the check of a pending version whose check never began or has run past
    the wait limit, so a version whose workflow failed to start is not reported as
    up to date forever. Starting it again is safe: a check already running is
    joined, not repeated."""
    from simulate.services.harness_agent_versions import _WAIT_LIMIT, queue_check

    runtime = _runtime(version)
    if runtime is None or runtime.preflight_status != Status.PENDING:
        return
    started = runtime.check_started_at
    if started is not None and started > timezone.now() - _WAIT_LIMIT:
        return
    logger.info("agent_version_check_restarted", version_id=str(version.id))
    queue_check(version)


def version_at_head(
    definition: AgentDefinition,
    head_sha: str,
    *,
    trigger: str,
    user: Any = None,
) -> tuple[AgentVersion, bool]:
    """The agent's version at ``head_sha`` of its branch, and whether this call made
    it: the parent when it is already there, a version Sync or the poller already
    made at it, else a new one. Sync and the poller both come here, so a commit gets
    one version whichever looks first."""
    from simulate.services.harness_versioning.backfill import source_access

    parent = _parent(definition)
    runtime = _change_parent_runtime(parent)
    source = _github_source(runtime)
    assert runtime is not None
    parent_stands = trigger == Trigger.PUSH or runtime.preflight_status not in (
        Status.FAILED,
        Status.DISCARDED,
    )
    if (
        head_sha.lower() == str(source.get("commit_sha") or "").lower()
        and parent_stands
    ):
        _restart_stalled_check(parent)
        return parent, False
    at_head = {
        key: value for key, value in {**source, "commit_sha": head_sha}.items() if value
    }
    existing = live_version_at(
        definition.id,
        head_sha,
        credential_fingerprints=runtime.credential_fingerprints or {},
        access=source_access({"source": at_head}),
        failed_stands=trigger == Trigger.PUSH,
    )
    if existing is not None:
        _restart_stalled_check(existing)
        return existing, False
    first_new = next_version_number(definition.id)
    new_digest = _code_digest(definition, at_head, head_sha)
    unchanged = new_digest is not None and new_digest == _parent_code_digest(
        definition, parent, runtime
    )
    version = create_agent_version(
        definition,
        parent=parent,
        env=None,
        source=at_head,
        trigger=trigger,
        user=user,
        commit_message_override=(
            f"{trigger_label(trigger)}: No code changes from v{parent.version_number}"
            if unchanged
            else None
        ),
    )
    created = version.version_number >= first_new
    if created:
        _record_code_digest(
            version, new_digest, parent.version_number if unchanged else None
        )
    return version, created


def _code_digest(
    definition: AgentDefinition, source: Mapping[str, Any], commit_sha: str
) -> str | None:
    from simulate.services.github_code_digest import code_digest

    return code_digest(
        organization_id=definition.organization_id,
        workspace_id=definition.workspace_id,
        source=source,
        commit_sha=commit_sha,
    )


def _parent_code_digest(
    definition: AgentDefinition,
    parent: AgentVersion,
    runtime: HarnessAgentVersionRuntime,
) -> str | None:
    stored = (runtime.agent_payload or {}).get("code_digest")
    if stored:
        return str(stored)
    source = _github_source(runtime)
    found = _code_digest(definition, source, str(source.get("commit_sha") or ""))
    if found:
        _record_code_digest(parent, found, None, keep_mark=True)
    return found


def _record_code_digest(
    version: AgentVersion,
    digest: str | None,
    unchanged_from: int | None,
    *,
    keep_mark: bool = False,
) -> None:
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=version.id
    ).first()
    if runtime is None:
        return
    payload = dict(runtime.agent_payload or {})
    if digest:
        payload["code_digest"] = digest
    if not keep_mark:
        payload.pop("no_code_changes_from", None)
        if unchanged_from is not None:
            payload["no_code_changes_from"] = unchanged_from
    runtime.agent_payload = payload
    runtime.save(update_fields=["agent_payload", "updated_at"])


def provider_sync(
    definition: AgentDefinition,
    parent: AgentVersion,
    parent_source: Mapping[str, Any] | None,
    *,
    user: Any = None,
    read: bool = True,
) -> AgentVersion:
    """Read the agent as its provider holds it now. The first Sync records what it
    found on the parent; a later one that finds a change makes a version carrying
    the new document, and the parent stands when nothing changed. A parent made
    before versions were checked always gets a checked version, so it can be built."""
    from simulate.services.agent_definition import resolve_api_key_for_version
    from simulate.services.agent_setup import stored_agent
    from simulate.services.provider_profile import (
        PROVIDERS,
        profile_digest,
        profile_document,
        read_profile,
    )
    from simulate.services.voice_binding import (
        Bound,
        Reason,
        Refused,
        resolve_voice_binding,
        revision,
        scope_matches,
        scope_workspace,
    )
    from simulate.services.voice_binding_writer import reentry_enforced, writer_source

    source = dict(parent_source or {})
    connector = str(
        source.get("provider")
        or (parent.configuration_snapshot or {}).get("provider")
        or ""
    )
    provider = _SYNC_PROVIDERS.get(connector, connector)
    if provider not in PROVIDERS:
        raise HostedHarnessError(
            "sync_unsupported",
            "Only an agent connected from GitHub, Vapi or Retell can be synced",
            status_code=422,
        )
    org_id = definition.organization_id
    # An agent saved before workspaces is read in its organization's default
    # workspace, as the request-scoped managers read it.
    workspace = scope_workspace(definition.workspace, org_id)
    before = resolve_voice_binding(
        organization_id=org_id,
        workspace=workspace,
        definition_id=definition.id,
        expected_provider=provider,
        expected_target=source.get("assistant_id"),
        purpose="sync",
        selection=parent.id,
    )
    # Until re-entry is enforced, a key saved before bindings (or none) is read
    # as it was before; a key bound to another provider or version never is.
    legacy = not isinstance(before, Bound) and not reentry_enforced()
    if isinstance(before, Refused) and before.reason not in {
        Reason.AMBIGUOUS,
        Reason.KEY,
    }:
        # With no default workspace an agent saved before workspaces is still
        # read in its own (null) scope, so an owner refusal is a real mismatch.
        legacy = False
    if not isinstance(before, Bound) and not legacy:
        raise HostedHarnessError(
            "credentials_need_reentry",
            "Re-enter the provider credentials",
            status_code=422,
        )
    if isinstance(before, Bound):
        api_key, assistant_id = before.api_key, before.target
    else:
        api_key = resolve_api_key_for_version(parent) or ""
        assistant_id = str(source.get("assistant_id") or definition.assistant_id or "")
    modality = (
        "chat"
        if connector == "retell_chat"
        or (parent.configuration_snapshot or {}).get("agent_type") == "text"
        or definition.agent_type == "text"
        else "voice"
    )
    payload_connector = (
        "retell_chat" if provider == "retell" and modality == "chat" else connector
    )
    profile = read_profile(
        provider,
        assistant_id=assistant_id,
        api_key=api_key,
        modality=modality,
    )
    digest = profile_digest(profile)
    document = profile_document(provider, assistant_id, profile, modality=modality)
    with transaction.atomic():
        # Not the request's workspace filter; the scope is checked just below.
        locked = (
            AgentDefinition.no_workspace_objects.using("default")
            .select_for_update(of=("self",))
            .filter(pk=definition.pk)
            .first()
        )
        if locked is None or not scope_matches(locked, org_id, workspace):
            raise HostedHarnessError(
                "agent_not_found", "Agent not found", status_code=404
            )
        definition = locked
        after = writer_source(definition, parent.id, workspace=workspace)
        row = after.row
        if isinstance(before, Bound) and (
            row is None
            or row.pk != before.row_id
            or revision(row) != before.revision
            or after.provenance() != (before.provider, before.target, before.server)
        ):
            raise HostedHarnessError(
                "credentials_need_reentry",
                "Provider configuration changed",
                status_code=409,
            )
        if parent_source is not None:
            known = source.get("profile_digest")
            current = stored_agent(parent.id, include_stale=True)
            if known is None and current is None:
                # The first look at this agent: what it holds now is what the parent is.
                store_provider_document(parent, document)
                if read:
                    _read_synced(parent)
                return parent
            changed = (
                known != digest
                if known is not None
                else (current or {}).get("setup_hash") != document["setup_hash"]
            )
            if not changed:
                return parent
        version = create_agent_version(
            definition,
            parent=parent,
            env=None,
            source={"kind": "provider", "profile_digest": digest},
            prompt=document_prompt(document) or None,
            agent_payload=(
                connected_payload(
                    payload_connector,
                    target=assistant_id,
                    inbound=definition.inbound,
                    speaks_first=definition.target_speaks_first,
                )
                if parent_source is None or payload_connector != connector
                else None
            ),
            trigger=Trigger.PROVIDER_SYNC,
            user=user,
        )
        store_provider_document(version, document)
        if read:
            _read_synced(version)
        logger.info(
            "provider_sync_version",
            agent_definition_id=str(definition.id),
            version_id=str(version.id),
            provider=provider,
            tools=len(document["tools"]),
        )
        return version


def document_prompt(document: Mapping[str, Any]) -> str:
    return "\n\n".join(
        str(unit.get("instructions") or "")
        for unit in document.get("behaviour") or []
        if unit.get("instructions")
    )


def store_provider_document(
    version: AgentVersion, document: dict[str, Any], *, at_connect: bool = False
) -> None:
    """Keep the agent document read from a Vapi or Retell agent's provider on one of
    its versions, as a reading, so its profile is there for whatever reads it next.
    A document the store refuses is logged and the version stands without it; a
    later Sync stores it."""
    from simulate.models.agent_setup import AgentVersionSetup
    from simulate.services.agent_setup import AgentStoreError, store_agent
    from simulate.services.provider_profile import (
        CONNECT_SDK_VERSION,
        PLATFORM_SDK_VERSION,
    )

    try:
        store_agent(
            agent_version_id=version.id,
            agent=document,
            sdk_version=CONNECT_SDK_VERSION if at_connect else PLATFORM_SDK_VERSION,
            origin=AgentVersionSetup.Origin.READING,
        )
    except AgentStoreError as exc:
        if exc.code != "setup_outcome_already_stored":
            logger.warning(
                "provider_sync_not_stored",
                agent_version_id=str(version.id),
                code=exc.code,
            )


def _read_synced(version: AgentVersion) -> None:
    from simulate.services.harness_design_review import review_applies

    if not review_applies(_runtime(version)):
        return
    version_id = str(version.id)
    transaction.on_commit(lambda: _start_contract_reading(version_id), robust=True)


def _start_contract_reading(version_id: str) -> None:
    from temporalio.service import RPCError

    from simulate.tasks.harness_agent_versions import schedule_agent_contract_reading

    try:
        schedule_agent_contract_reading(version_id)
    except (RPCError, RuntimeError, OSError):
        logger.warning(
            "provider_sync_reading_not_started",
            agent_version_id=version_id,
            exc_info=True,
        )


def upload_version(
    definition: AgentDefinition, *, archive_artifact_id: UUID | None, user: Any = None
) -> AgentVersion:
    from simulate.services.harness_versioning.archives import archive_exists
    from simulate.services.hosted_harness_gateway import _source_object_key

    parent = _parent(definition)
    runtime = _change_parent_runtime(parent)
    if runtime is not None and runtime.source_kind not in (
        SourceKind.ARCHIVE,
        SourceKind.GITHUB,
    ):
        raise HostedHarnessError(
            "upload_unsupported",
            "Only a code agent takes a new upload",
            status_code=422,
        )
    if runtime is not None and str(archive_artifact_id) == str(
        (runtime.source or {}).get("archive_artifact_id") or ""
    ):
        return parent
    if not archive_exists(
        _source_object_key(definition.organization_id, str(archive_artifact_id))
    ):
        raise HostedHarnessError(
            "archive_source_not_found",
            "The upload expired; upload the folder again",
            status_code=422,
        )
    existing = _same_upload_version(definition, archive_artifact_id, runtime)
    if existing is not None:
        return existing
    source = {"kind": "archive", "archive_artifact_id": str(archive_artifact_id)}
    version = create_agent_version(
        definition,
        parent=parent,
        env=None,
        source=source,
        agent_payload=_upload_payload(
            definition.organization_id, archive_artifact_id, runtime
        ),
        trigger=Trigger.UPLOAD,
        user=user,
        source_fingerprint=uploaded_fingerprint(definition.organization_id, source),
    )
    return version


def _upload_payload(
    organization_id: Any,
    archive_artifact_id: UUID | None,
    parent_runtime: HarnessAgentVersionRuntime | None,
) -> dict[str, Any] | None:
    """The parent's settings for a version of this upload when the upload does not
    hold the entry file they name: the entry without its first folder when the upload
    holds that, else no entry, so the version's check detects it again. None keeps
    the parent's settings as they are."""
    from simulate.services.harness_source_inspection import _archive_paths
    from simulate.services.harness_versioning.archives import get_archive
    from simulate.services.hosted_harness_gateway import _source_object_key

    payload = dict(parent_runtime.agent_payload or {}) if parent_runtime else {}
    entry = source_entry(payload.get("entry"))
    if not entry:
        return None
    try:
        paths = _archive_paths(
            get_archive(_source_object_key(organization_id, str(archive_artifact_id)))
        )
    except (S3Error, HTTPError, OSError) as exc:
        logger.warning(
            "agent_upload_entry_unread",
            archive=str(archive_artifact_id),
            error=type(exc).__name__,
        )
        return None
    if paths is None or entry in paths[0]:
        return None
    payload.pop("no_code_changes_from", None)
    unwrapped = entry.partition("/")[2]
    if unwrapped in paths[0]:
        payload["entry"] = unwrapped
    else:
        payload.pop("entry")
    return payload


_UPLOAD_COMPARE_LIMIT = 5


def _same_upload_version(
    definition: AgentDefinition,
    archive_artifact_id: Any,
    parent_runtime: HarnessAgentVersionRuntime | None,
) -> AgentVersion | None:
    """The newest live upload version of the agent with the same files as this
    upload and the parent's credentials, so the same folder again makes no version."""
    if parent_runtime is None:
        return None
    candidates = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=definition.id,
            source_kind=SourceKind.ARCHIVE,
            credential_fingerprints=parent_runtime.credential_fingerprints or {},
        )
        .exclude(preflight_status__in=(Status.FAILED, Status.DISCARDED))
        .select_related("agent_version")
        .defer("credential_blob", "diff")
        .order_by("-created_at")[:_UPLOAD_COMPARE_LIMIT]
    )
    rows = list(candidates)
    if not rows:
        return None
    uploaded = _upload_digests(definition.organization_id, archive_artifact_id)
    if uploaded is None:
        return None
    for runtime in rows:
        current = _upload_digests(
            definition.organization_id,
            (runtime.source or {}).get("archive_artifact_id"),
        )
        if current is not None and current == uploaded:
            return runtime.agent_version
    return None


def _upload_digests(
    organization_id: Any, artifact_id: Any
) -> dict[str, tuple[str, int]] | None:
    """The per-file digests of an upload, so two uploads compare by content even
    though each is packed on its own; an upload that can't be read compares as
    different."""
    from simulate.services.harness_versioning.archives import (
        get_archive,
        member_digests,
    )
    from simulate.services.hosted_harness_gateway import _source_object_key

    if not artifact_id:
        return None
    try:
        return member_digests(
            get_archive(_source_object_key(organization_id, str(artifact_id)))
        )
    except (S3Error, HTTPError, tarfile.TarError, OSError, EOFError) as exc:
        logger.warning(
            "agent_upload_compare_failed",
            archive=str(artifact_id),
            error=type(exc).__name__,
        )
        return None


def _refuse_rejected_values(
    parent: AgentVersion,
    secret_values: Mapping[str, str],
    remove_names: Iterable[str],
) -> None:
    if not secret_values:
        return
    removed = {str(name).upper() for name in remove_names}
    values = {
        name: value
        for name, value in stored_version_values(parent.id).items()
        if name.upper() not in removed
    }
    values.update(secret_values)
    rejected = rejected_value_names(values, among=secret_values.keys())
    if rejected:
        raise HostedHarnessError(
            "credentials_rejected",
            "The provider rejected " + ", ".join(rejected),
            status_code=422,
            details={"invalid": rejected},
        )


def credentials_version(
    definition: AgentDefinition,
    *,
    secret_values: Mapping[str, str],
    remove_names: Iterable[str] = (),
    secret_files: Iterable[Any] = (),
    source_version_id: UUID | None = None,
    user: Any = None,
) -> AgentVersion:
    """The agent's values with these set and these removed, as its next version. A
    value under a name the test environment makes itself is refused; removing one
    is always allowed. An agent an environment made takes its values there."""
    if environment_owned(definition.id):
        raise HostedHarnessError(
            "managed_by_environment",
            "An environment manages this agent; change its values from there",
            status_code=409,
        )
    parent = (
        _parent(definition)
        if source_version_id is None
        else version_of(definition.id, source_version_id)
    )
    values_made_by_environment(secret_values, generated_value_names(parent.id))
    _refuse_rejected_values(parent, secret_values, remove_names)
    runtime = _change_parent_runtime(parent)
    payload = dict(runtime.agent_payload or {}) if runtime else {}
    livekit_url = secret_values.get("LIVEKIT_URL")
    agent_payload = (
        {
            **payload,
            "config": {**(payload.get("config") or {}), "livekit_url": livekit_url},
        }
        if livekit_url and payload.get("connector") == "livekit"
        else None
    )
    version = create_agent_version(
        definition,
        parent=parent,
        env=None,
        agent_payload=agent_payload,
        secret_values=dict(secret_values),
        secret_files=list(secret_files),
        remove_names=list(remove_names),
        trigger=Trigger.CREDENTIALS,
        user=user,
    )
    return version


def _endpoint_parent(
    definition: AgentDefinition,
) -> tuple[AgentVersion, HarnessAgentVersionRuntime] | None:
    if not any(
        is_chat_endpoint(
            definition.provider, definition.agent_type, definition.websocket_url, kind
        )
        for kind in ("http", "websocket")
    ):
        return None
    parent = production_version(definition) or latest_version(definition)
    if parent is None:
        return None
    runtime = _change_parent_runtime(parent)
    payload = (runtime.agent_payload or {}) if runtime else {}
    if runtime is None or payload.get("connector") not in HTTP_CHAT_CONNECTORS:
        return None
    # The URL is checked against the transport the agent was connected with.
    if not is_chat_endpoint(
        definition.provider,
        definition.agent_type,
        definition.websocket_url,
        chat_transport_of(payload.get("config") or {}),
    ):
        return None
    return parent, runtime


def _endpoint_of(definition: AgentDefinition) -> tuple[str, str, str]:
    return (
        str(definition.websocket_url or "").strip(),
        str(definition.model or "").strip(),
        str(definition.api_key or "").strip(),
    )


@contextmanager
def edit_endpoint(
    definition: AgentDefinition,
    values: dict[str, Any],
    submitted: Mapping[str, Any],
    *,
    workspace: Any,
    selection: Any = CURRENT,
    user: Any = None,
) -> Iterator[None]:
    before = _endpoint_of(definition)

    def deferred() -> bool:
        resolved = _endpoint_parent(definition)
        if resolved is None:
            return False
        after = _endpoint_of(definition)
        return after != before or pinned_endpoint(resolved[0]) not in ("", after[0])

    with edit_binding(
        definition,
        values,
        submitted,
        workspace=workspace,
        selection=selection,
        defer_version_write=deferred,
    ):
        yield
    if _endpoint_of(definition) != before:
        endpoint_version(definition, user=user, key_sent="api_key" in values)


def _endpoint_awaits_a_version(
    definition: AgentDefinition, runtime: HarnessAgentVersionRuntime
) -> bool:
    """Whether the agent's endpoint URL was changed and production (``runtime``) still
    has the one before: a passed version waits as a draft until a person makes it
    production. False when production was moved back by hand: the newest version with
    the URL started from a production version with it, later than today's."""
    url = str(definition.websocket_url or "").strip()
    if _endpoint_parent(definition) is None or url == config_endpoint(
        runtime.agent_payload
    ):
        return False
    with_url = _versions_of(definition).filter(
        harness_runtime__agent_payload__config__url=url
    )
    newest = with_url.first()
    return (
        newest is None
        or not with_url.filter(
            id=_last_in_production(newest),
            version_number__gt=runtime.agent_version.version_number,
        ).exists()
    )


def endpoint_version(
    definition: AgentDefinition,
    *,
    user: Any = None,
    key_sent: bool = False,
    edit: AgentEdit | None = None,
) -> AgentVersion | None:
    resolved = _endpoint_parent(definition)
    if resolved is None:
        return None
    parent, runtime = resolved
    payload = dict(runtime.agent_payload or {})
    config = {
        **((edit.config if edit else None) or payload.get("config") or {}),
        "url": str(definition.websocket_url or "").strip(),
        "model": str(definition.model or "").strip(),
    }
    key = str(definition.api_key or "").strip()
    key_dropped = not key and (
        key_sent
        or TARGET_API_KEY_ENV in (runtime.credential_names or [])
        or not same_endpoint(config["url"], config_endpoint(payload))
    )
    version = create_agent_version(
        definition,
        parent=parent,
        env=None,
        agent_payload={
            **payload,
            "config": {
                name: value for name, value in config.items() if value not in (None, "")
            },
        },
        secret_values={TARGET_API_KEY_ENV: key} if key else None,
        remove_names=(TARGET_API_KEY_ENV,) if key_dropped else (),
        prompt=edit.prompt if edit else None,
        trigger=edit.trigger if edit else Trigger.AGENT_PAYLOAD,
        user=user,
    )
    if key or key_dropped:
        store_endpoint_key(version, TARGET_API_KEY_ENV, key)
    snapshot = version.configuration_snapshot or {}
    if snapshot.get("websocket_url") != config["url"]:
        version.configuration_snapshot = {**snapshot, "websocket_url": config["url"]}
        version.save(update_fields=["configuration_snapshot", "updated_at"])
    return version


def _configured_payload(
    definition: AgentDefinition, parent: AgentVersion, connector: str
) -> dict[str, Any]:
    from simulate.services.agent_definition import resolve_server_url_for_version

    snapshot = parent.configuration_snapshot or {}
    target = str(definition.contact_number or "")
    livekit_url = ""
    if connector in HTTP_CHAT_CONNECTORS:
        target = str(definition.websocket_url or "").strip()
    if connector == "livekit":
        rows = (
            getattr(parent, "credentials", None),
            getattr(definition, "credentials_legacy", None),
        )
        target = next(
            (str(row.agent_name) for row in rows if row is not None and row.agent_name),
            str(snapshot.get("livekit_agent_name") or ""),
        )
        livekit_url = resolve_server_url_for_version(parent) or str(
            snapshot.get("livekit_url") or ""
        )
    return connected_payload(
        connector,
        target=target,
        inbound=definition.inbound,
        speaks_first=definition.target_speaks_first,
        prompt=parent.description or "",
        livekit_url=livekit_url,
        model=str(definition.model or "").strip()
        if connector in HTTP_CHAT_CONNECTORS
        else "",
    )


def _has_runtime_version(definition: AgentDefinition) -> bool:
    """Return True when any non-deleted version of ``definition`` already carries
    an active (non-failed, non-discarded) runtime side row."""
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version__agent_definition=definition,
            agent_version__deleted=False,
        )
        .exclude(preflight_status__in=(Status.FAILED, Status.DISCARDED))
        .exists()
    )


def manual_version(
    definition: AgentDefinition,
    *,
    prompt: str | None = None,
    settings: Mapping[str, Any] | None = None,
    user: Any = None,
) -> AgentVersion:
    """A version from an edited prompt or settings, or the parent when they are the
    ones it already has (except when a legacy configured agent has no active runtime
    version yet, in which case an unchanged save backfills one draft)."""
    if environment_owned(definition.id):
        raise HostedHarnessError(
            "managed_by_environment",
            "An environment manages this agent; change its version from there",
            status_code=409,
        )
    from simulate.services.harness_agent_changes import edit_agent_config

    parent = _parent(definition)
    runtime = _change_parent_runtime(parent)
    if runtime is not None and runtime.source_kind in (
        SourceKind.GITHUB,
        SourceKind.ARCHIVE,
    ):
        raise HostedHarnessError(
            "prompt_in_source",
            "A code agent's prompt lives in its source; sync or upload it instead",
            status_code=422,
        )
    connector = _first_version_connector(definition)
    if runtime is None and connector not in _FIRST_VERSION_KINDS:
        if settings:
            raise HostedHarnessError(
                "agent_change_unsupported",
                "This agent's source doesn't take that change",
                status_code=422,
                details={"field": "settings"},
            )
        if prompt is None or prompt == (parent.description or ""):
            return parent
        return create_agent_version(
            definition,
            parent=parent,
            env=None,
            prompt=prompt,
            trigger=Trigger.PROMPT,
            user=user,
        )
    secret_values: dict[str, str] | None = None
    if runtime is None:
        kind: str = _FIRST_VERSION_KINDS[connector]
        current = _configured_payload(definition, parent, connector)
        if connector in HTTP_CHAT_CONNECTORS and str(definition.api_key or "").strip():
            secret_values = {TARGET_API_KEY_ENV: str(definition.api_key).strip()}
    else:
        kind = runtime.source_kind
        current = dict(runtime.agent_payload or {})
    edit = edit_agent_config(
        kind,
        current,
        description=parent.description or "",
        prompt=prompt,
        settings=settings,
        settings_field="settings",
    )
    if not edit.changed and (runtime is not None or _has_runtime_version(definition)):
        return parent
    if runtime is not None and _endpoint_awaits_a_version(definition, runtime):
        return endpoint_version(definition, user=user, edit=edit) or parent
    changes: dict[str, Any] = {}
    if runtime is None:
        changes["source"] = {}
        changes["agent_payload"] = {
            **current,
            "config": edit.config if edit.config is not None else current["config"],
        }
    elif edit.config is not None:
        changes["agent_payload"] = {**current, "config": edit.config}
        changes["source"] = dict(runtime.source or {})
    return create_agent_version(
        definition,
        parent=parent,
        env=None,
        prompt=edit.prompt,
        trigger=edit.trigger,
        user=user,
        secret_values=secret_values,
        **changes,
    )


def skills_version(
    definition: AgentDefinition,
    *,
    attach: Iterable[Mapping[str, Any]] = (),
    detach: Iterable[UUID] = (),
    user: Any = None,
    workspace: Any = None,
) -> AgentVersion:
    """Attach or detach workspace library skills as a new commit-less agent version."""
    from simulate.services.agent_skills import (
        plan_skills_change,
        supports_library_skills,
    )

    workspace_id = getattr(workspace, "pk", None) or getattr(workspace, "id", None)
    with transaction.atomic():
        locked_definition = (
            AgentDefinition.no_workspace_objects.select_for_update().get(
                id=definition.id
            )
        )
        if environment_owned(locked_definition.id):
            raise HostedHarnessError(
                "managed_by_environment",
                "An environment manages this agent; change its skills from there",
                status_code=409,
            )
        parent = _parent(locked_definition)
        parent_runtime = _runtime(parent)
        if not supports_library_skills(locked_definition, parent_runtime):
            raise HostedHarnessError(
                "skills_unsupported",
                "Skills can only be attached to code or upload agents",
                status_code=400,
            )
        next_bindings, changed, summary = plan_skills_change(
            locked_definition,
            parent,
            attach=attach,
            detach=detach,
            workspace_id=workspace_id,
            lock_skills=True,
        )
        if not changed:
            return parent
        return create_agent_version(
            locked_definition,
            parent=parent,
            env=None,
            trigger=Trigger.SKILLS,
            user=user,
            library_skills=next_bindings,
            commit_message_override=f"Skills: {summary}",
            force_new=True,
            copy_parent_preflight=True,
        )


def move_version(
    definition: AgentDefinition,
    *,
    provider: str,
    assistant_id: str,
    secret_values: Mapping[str, str] | None = None,
    user: Any = None,
) -> AgentVersion:
    """Move a hosted platform agent to a new assistant ID or another live platform
    of its own channel, saving a new active version while keeping the agent, its
    prior versions, credentials and runs intact."""
    if environment_owned(definition.id):
        raise HostedHarnessError(
            "managed_by_environment",
            "An environment manages this agent; change its connection from there",
            status_code=409,
        )
    target_provider = str(provider or "").strip()
    target_id = str(assistant_id or "").strip()
    if not target_provider or not target_id:
        raise HostedHarnessError(
            "move_target_missing",
            "Provider and target ID are required to move an agent",
            status_code=400,
        )
    with transaction.atomic():
        locked_def = AgentDefinition.no_workspace_objects.select_for_update().get(
            pk=definition.pk
        )
        parent = _parent(locked_def)
        parent_runtime = _runtime(parent)
        if parent_runtime is not None and parent_runtime.source_kind in (
            SourceKind.GITHUB,
            SourceKind.ARCHIVE,
            SourceKind.PHONE,
        ):
            raise HostedHarnessError(
                "move_unsupported",
                "Only a hosted platform agent can be moved to another platform or ID",
                status_code=422,
            )
        parent_snapshot = (
            parent.configuration_snapshot
            if isinstance(parent.configuration_snapshot, dict)
            else {}
        )
        parent_source = (
            dict(parent_runtime.source or {}) if parent_runtime is not None else {}
        )
        current_provider = str(
            parent_source.get("provider")
            or (
                "livekit"
                if parent_runtime is not None
                and parent_runtime.source_kind == SourceKind.LIVEKIT
                else ""
            )
            or parent_snapshot.get("provider")
            or locked_def.provider
            or ""
        ).strip()
        if current_provider not in _HOSTED_MOVE_SOURCES:
            raise HostedHarnessError(
                "move_unsupported",
                "Only a hosted platform agent can be moved to another platform or ID",
                status_code=422,
            )
        is_chat = (
            current_provider in _CHAT_HOSTED_PROVIDERS
            or locked_def.agent_type == AgentDefinition.AgentTypeChoices.TEXT
        )
        allowed_targets = _CHAT_MOVE_TARGETS if is_chat else _VOICE_MOVE_TARGETS
        if target_provider not in allowed_targets:
            raise HostedHarnessError(
                "move_channel_mismatch",
                "An agent can only move to a platform of its own channel",
                status_code=422,
            )

        target_connector = _CONNECTOR_ALIASES.get(target_provider, target_provider)
        current_logical = logical(
            _SYNC_PROVIDERS.get(current_provider, current_provider)
        )
        target_logical = logical(_SYNC_PROVIDERS.get(target_provider, target_provider))
        same_platform = current_logical == target_logical

        parent_row = ProviderCredentials.objects.filter(
            agent_version_id=parent.id
        ).first()
        if current_logical == "livekit":
            current_target = str(
                parent_source.get("agent_name")
                or getattr(parent_row, "agent_name", "")
                or parent_snapshot.get("livekit_agent_name")
                or locked_def.assistant_id
                or ""
            ).strip()
            current_server = str(
                getattr(parent_row, "server_url", "")
                or parent_snapshot.get("livekit_url")
                or ""
            ).strip()
        else:
            current_target = str(
                parent_source.get("assistant_id")
                or getattr(parent_row, "assistant_id", "")
                or parent_snapshot.get("assistant_id")
                or locked_def.assistant_id
                or ""
            ).strip()
            current_server = ""

        cleaned_secrets = {
            str(k): str(v) for k, v in (secret_values or {}).items() if str(v).strip()
        }
        values_made_by_environment(cleaned_secrets, generated_value_names(parent.id))

        livekit_url = ""
        if target_connector == "livekit":
            livekit_url = cleaned_secrets.get("LIVEKIT_URL", "").strip()
            if not livekit_url and same_platform:
                livekit_url = current_server

        if (
            same_platform
            and target_id == current_target
            and not cleaned_secrets
            and (target_connector != "livekit" or livekit_url == current_server)
        ):
            return parent

        required_aliases = CONNECTOR_ALIASES.get(target_connector, ())
        if not same_platform:
            missing = [
                alias for alias in required_aliases if not cleaned_secrets.get(alias)
            ]
            if missing:
                raise HostedHarnessError(
                    "credentials_need_reentry",
                    (
                        "Enter the LiveKit URL, API key and API secret to move to"
                        " LiveKit."
                        if target_connector == "livekit"
                        else "Enter the API key for the new platform."
                    ),
                    status_code=422,
                    details={"missing": missing},
                )

        source: dict[str, Any] = (
            {"kind": "provider"} if target_connector != "livekit" else {}
        )
        agent_payload = connected_payload(
            target_connector,
            target=target_id,
            inbound=locked_def.inbound,
            speaks_first=locked_def.target_speaks_first,
            prompt=parent.description or "",
            livekit_url=livekit_url,
        )

        version = create_agent_version(
            locked_def,
            parent=parent,
            env=None,
            source=source,
            agent_payload=agent_payload,
            secret_values=cleaned_secrets or None,
            trigger=Trigger.AGENT_PAYLOAD,
            user=user,
        )
        new_assistant_col = "" if target_connector == "livekit" else target_id
        def_update_fields = ["provider", "assistant_id", "api_key", "updated_at"]
        if locked_def.observability_provider_id is not None:
            obs_row = (
                ObservabilityProvider.no_workspace_objects.select_for_update()
                .filter(pk=locked_def.observability_provider_id, deleted=False)
                .first()
            )
            if obs_row is not None:
                if not same_platform:
                    obs_row.enabled = False
                    obs_row.poll_state = {}
                    obs_row.last_fetched_at = None
                    if target_logical in ("vapi", "retell"):
                        obs_row.provider = target_logical
                        obs_row.save(
                            update_fields=[
                                "enabled",
                                "provider",
                                "poll_state",
                                "last_fetched_at",
                                "updated_at",
                            ]
                        )
                    else:
                        obs_row.save(
                            update_fields=[
                                "enabled",
                                "poll_state",
                                "last_fetched_at",
                                "updated_at",
                            ]
                        )
                        locked_def.observability_provider = None
                        def_update_fields.append("observability_provider")
                elif target_id != current_target:
                    obs_row.poll_state = {}
                    obs_row.mark_poll_start()
                    obs_row.last_fetched_at = None
                    obs_row.save(
                        update_fields=["poll_state", "last_fetched_at", "updated_at"]
                    )
        locked_def.provider = target_provider
        locked_def.assistant_id = new_assistant_col
        # Clear legacy definition-level fallback key so it never follows a move.
        locked_def.api_key = ""
        locked_def.save(update_fields=def_update_fields)
        version = AgentVersion.no_workspace_objects.get(pk=version.pk)
        snapshot = dict(version.configuration_snapshot or {})
        if MARKER not in snapshot:
            snapshot["provider"] = target_provider
            snapshot["assistant_id"] = new_assistant_col
            if target_connector == "livekit":
                snapshot["livekit_agent_name"] = target_id
                if livekit_url:
                    snapshot["livekit_url"] = livekit_url
            else:
                snapshot["livekit_agent_name"] = ""
                snapshot["livekit_url"] = ""
            version.configuration_snapshot = snapshot
            version.save(update_fields=["configuration_snapshot", "updated_at"])
        make_production(version)
        version.refresh_from_db()
        logger.info(
            "agent_moved_destination",
            agent_definition_id=str(locked_def.id),
            version_id=str(version.id),
            from_provider=current_provider,
            to_provider=target_provider,
            same_platform=same_platform,
        )
        return version


def change_version(
    definition: AgentDefinition,
    *,
    kind: str,
    user: Any = None,
    source_version_id: UUID | None = None,
    archive_artifact_id: UUID | None = None,
    secret_values: Mapping[str, str] | None = None,
    remove_names: Iterable[str] = (),
    secret_files: Iterable[Any] = (),
    prompt: str | None = None,
    settings: Mapping[str, Any] | None = None,
    attach: Iterable[Mapping[str, Any]] = (),
    detach: Iterable[UUID] = (),
    workspace: Any = None,
    provider: str | None = None,
    assistant_id: str | None = None,
) -> VersionChange:
    """One change of ``kind`` to the agent, through the version engine. ``created``
    is whether the call made a version: the same content again, a draft included,
    returns the version that already stands for it."""
    before = set(
        AgentVersion.no_workspace_objects.filter(
            agent_definition=definition
        ).values_list("id", flat=True)
    )
    if kind == KIND_SYNC:
        version = sync_version(definition, user=user)
    elif kind == KIND_UPLOAD:
        version = upload_version(
            definition, archive_artifact_id=archive_artifact_id, user=user
        )
    elif kind == KIND_CREDENTIALS:
        version = credentials_version(
            definition,
            secret_values=secret_values or {},
            remove_names=remove_names,
            secret_files=secret_files,
            source_version_id=source_version_id,
            user=user,
        )
    elif kind == KIND_MANUAL:
        version = manual_version(
            definition, prompt=prompt, settings=settings, user=user
        )
    elif kind == KIND_SKILLS:
        version = skills_version(
            definition,
            attach=attach,
            detach=detach,
            user=user,
            workspace=workspace,
        )
    elif kind == KIND_MOVE:
        version = move_version(
            definition,
            provider=provider or "",
            assistant_id=assistant_id or "",
            secret_values=secret_values,
            user=user,
        )
    else:
        raise HostedHarnessError(
            "kind_unknown", f"unknown kind {kind!r}", status_code=400
        )
    return VersionChange(version, version.id not in before)


def version_values(version: AgentVersion) -> dict[str, Any]:
    """The names of a version's values, never a value: each with whether the reading
    lists it as required, whether the test environment makes it itself and whether
    it is a voice provider's key, and the required names it has no value for."""
    runtime = _runtime(version)
    if runtime is None:
        return {
            "names": [],
            "missing_required_names": [],
            "required_choices": [],
            "missing_required_choices": [],
            "made_by_environment": [],
        }
    provider_keys = version_provider_keys(runtime)
    required = {str(name) for name in runtime.required_variable_names or []}
    generated = generated_value_names(version.id)
    names = version_credential_names(runtime)
    return {
        "names": [
            {
                "name": name,
                "required": name in required,
                "made_by_environment": name in generated,
                "provider_key": name in provider_keys,
            }
            for name in names
        ],
        "missing_required_names": missing_required_names(runtime),
        "required_choices": stored_choices(runtime),
        "missing_required_choices": missing_required_choices(runtime),
        "made_by_environment": sorted(generated),
    }


def followers_to_rebuild(version: AgentVersion) -> int:
    """How many built environments following production keep their values although
    ``version`` becomes production: nothing is prepared for it there and preparing
    is turned off, so each moves only when it is rebuilt. 0 where activating
    ``version`` leaves production where it is. A number: the agent's environments
    may be in workspaces the caller does not see."""
    from simulate.services.harness_versioning.assembly import (
        bundle_ready,
        certify_enabled,
    )
    from simulate.services.hosted_harness import replays_default_pair

    runtime = _runtime(version)
    if runtime is None or certify_enabled() or not becomes_production(version, runtime):
        return 0
    left = 0
    for environment in bound_environments(version.agent_definition_id):
        built, suite = environment.environment_version, environment.suite_version
        if (
            environment.agent_version_id == version.id
            or environment_policy(environment) != POLICY_FOLLOW
            or built is None
            or suite is None
        ):
            continue
        left += not (
            replays_default_pair(environment, version.id, built.id, suite.id)
            or bundle_ready(environment, runtime, built, suite)
        )
    return left


def missing_required(version: AgentVersion) -> list[str]:
    """Names the reading lists as required that ``version`` has no value for."""
    return missing_required_names(_runtime(version))


def missing_choices(version: AgentVersion) -> list[list[str]]:
    return missing_required_choices(_runtime(version))


def set_production(version: AgentVersion) -> list[Any]:
    """Make ``version`` the agent's production version; a checked version must have
    passed. Returns the environments moved to it. An agent an environment made has
    no production here: its environment decides which version is in use."""
    if environment_owned(version.agent_definition_id):
        raise HostedHarnessError(
            "managed_by_environment",
            "An environment manages this agent; change its version from there",
            status_code=409,
        )
    refuse_outside_the_epoch(
        organization_id=version.organization_id, agent_version_id=version.id
    )
    runtime = _runtime(version)
    if runtime is not None and runtime.preflight_status not in (
        Status.PASSED,
        Status.LEGACY,
    ):
        from simulate.services.harness_agent_versions import version_not_ready_message

        raise HostedHarnessError(
            "version_not_ready",
            version_not_ready_message(runtime),
            status_code=409,
            details={"preflight_status": runtime.preflight_status},
        )
    return promote_to_production(version)


def retry_version(version: AgentVersion) -> bool:
    if _runtime(version) is None:
        raise HostedHarnessError(
            "version_not_checked",
            "This version has no check to retry",
            status_code=409,
        )
    return retry_preflight(version)


def discard_version(version: AgentVersion) -> None:
    from simulate.temporal.client import cancel_agent_version_workflow

    with transaction.atomic():
        lock_agent_production(version.agent_definition_id)
        if AgentVersion._base_manager.filter(
            id=version.id, status=AgentVersion.StatusChoices.ACTIVE
        ).exists():
            raise HostedHarnessError(
                "version_in_production",
                "The production version can't be discarded; make another production"
                " first",
                status_code=409,
            )
        discard_agent_version(version, by_environment=None)
        transaction.on_commit(lambda: cancel_agent_version_workflow(str(version.id)))


def set_environment_policy(
    environment: HostedHarnessJob,
    *,
    policy: str,
    version_id: Any = None,
    user: Any = None,
) -> HostedHarnessJob:
    """Make the environment follow the agent's production version, or pin it to one;
    a pin names the version, a follow moves to production now."""
    from simulate.services.harness_versioning.read import (
        environment_agent_definition_id,
    )
    from simulate.services.harness_versioning.validation import drop_waiting_moves
    from simulate.services.harness_versioning.versions import move_default
    from simulate.services.hosted_harness import agent_version_pickable

    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(id=environment.id, environment__isnull=True)
            .first()
        )
        if locked is None:
            raise HostedHarnessError(
                "environment_not_found", "environment not found", status_code=404
            )
        definition_id = environment_agent_definition_id(locked)
        target = None
        if policy == POLICY_PINNED and version_id is not None:
            target = AgentVersion.no_workspace_objects.filter(
                id=version_id, agent_definition_id=definition_id
            ).first()
            if target is None:
                raise HostedHarnessError(
                    "version_not_found",
                    "that version is not one of this agent's",
                    status_code=404,
                )
        elif policy == POLICY_FOLLOW and definition_id is not None:
            target = (
                AgentVersion.no_workspace_objects.filter(
                    agent_definition_id=definition_id, status="active"
                )
                .order_by("-version_number")
                .first()
            )
        payload = dict(locked.payload or {})
        payload["metadata"] = {**(payload.get("metadata") or {}), POLICY_KEY: policy}
        locked.payload = payload
        locked.save(update_fields=["payload", "updated_at"])
        if policy == POLICY_FOLLOW and target is not None:
            stamp_requested_at(target.id, locked.id)
        if target is not None and locked.agent_version_id != target.id:
            if not agent_version_pickable(locked, target.id):
                raise HostedHarnessError(
                    "version_not_pickable",
                    "that version can't be this environment's default yet",
                    status_code=409,
                )
            locked = move_default(
                locked,
                "agent",
                target.id,
                expected_default_id=locked.agent_version_id,
                user=user,
                may_pin=policy != POLICY_FOLLOW,
            )
        elif policy == POLICY_PINNED:
            record_hand_move(locked, user, locked.agent_version_id)
            if locked.agent_version_id is not None:
                drop_waiting_moves(locked, locked.agent_version_id)
        elif policy == POLICY_FOLLOW and locked.agent_version_id is not None:
            drop_waiting_moves(locked, locked.agent_version_id)
        logger.info(
            "harness_environment_policy_set",
            environment_id=str(locked.id),
            policy=environment_policy(locked),
            agent_version_id=str(locked.agent_version_id),
        )
        return locked


def unchecked_version_message(definition: AgentDefinition | None, label: str) -> str:
    """Why the agent's version ``label``, which has no checked settings, can't be
    built, and what makes one that can for this agent. The build preflight and the
    creation's ``version_not_buildable`` refusal both say this. With no agent, only
    why."""
    unchecked = (
        f"{label} can't be built from here: it has no checked settings to build from"
    )
    if definition is None:
        return unchecked
    if _first_version_connector(definition) in _FIRST_VERSION_KINDS:
        return f"{unchecked}. Add a version of the agent to make a version that can be built"
    if _syncs_from_provider(definition):
        return f"{unchecked}. Sync the agent to make a version that can be built"
    return f"{unchecked}, and this agent's source can't be synced"


def build_preflight(
    definition: AgentDefinition, version: AgentVersion | None
) -> dict[str, Any]:
    """What a build from this agent would find: the version to build from, its
    check, its stored code and the credential names it answers for."""
    from simulate.models import CodeArchive
    from simulate.services.code_archives import archive_scope_q
    from simulate.services.harness_agent_versions import (
        LEGACY_VERSION_REFUSAL,
        SIMULATION_RUNNER_UNAVAILABLE_CODE,
        VERSION_UNOWNED,
        connected_agent,
        credential_file_names,
        names_without_values,
        recordable_at_build,
        stored_rejections,
        values_to_warn_of,
        version_build_refusal,
        version_credential_names,
    )
    from simulate.services.harness_versioning.archives import archive_exists
    from simulate.services.hosted_harness_gateway import _source_object_key

    version = version or production_version(definition) or latest_version(definition)
    checks: list[dict[str, Any]] = []

    def check(name: str, status: bool | str, message: str) -> None:
        resolved = (
            ("ok" if status else "blocked") if isinstance(status, bool) else status
        )
        checks.append({"name": name, "status": resolved, "message": message})

    if version is None:
        check("version", False, "This agent has no version to build from yet")
        return {"ok": False, "version_id": None, "checks": checks}
    runtime = _runtime(version)
    label = f"v{version.version_number}"
    refusal = version_build_refusal(definition.id, runtime)
    if runtime is None and recordable_at_build(definition, version):
        # Not blocked: the build's own check decides, and records the version if it
        # passes. A warning lets the Build dialog send that build.
        checks.append(
            {
                "name": "version",
                "status": "warning",
                "message": f"{label} is checked when you build it",
            }
        )
    elif runtime is None:
        check("version", False, unchecked_version_message(definition, label))
    elif (
        refusal == VERSION_UNOWNED
        and recorded_at_build(runtime)
        and (connected_agent(definition.id) or environment_owned(definition.id))
    ):
        # Refused as the build refuses it (``stamp_recorded_build``), whatever the
        # switch: the agent was connected or made by environments after a build
        # recorded this version.
        check(
            "version",
            False,
            f"{label} can't be built from here: a build checked it before the agent"
            " got a version of its own. Build the agent's current version instead",
        )
    elif refusal == VERSION_UNOWNED:
        check(
            "version",
            False,
            f"{label} can't be built from here: its agent is not connected on the"
            " Agents page. Connect the agent to make a version that can be built",
        )
    else:
        from simulate.services.harness_design_review import reading_environment

        ready = runtime.preflight_status in (Status.PASSED, Status.LEGACY)
        reader = (
            reading_environment(
                version.id,
                organization_id=version.organization_id,
                workspace_id=version.workspace_id,
            )
            if ready
            else None
        )
        if reader is not None:
            version_status = "in_progress"
            where = (
                f'the environment "{reader["name"]}"'
                if reader["name"]
                else "another environment in your organization"
            )
            version_message = (
                f"{label} is still being read for {where}."
                " Wait for the read to finish before building."
            )
        elif ready:
            version_status = "ok"
            preflight_report = (
                runtime.preflight_report
                if isinstance(runtime.preflight_report, Mapping)
                else {}
            )
            if (
                preflight_report.get("skipped")
                and preflight_report.get("reason") == SIMULATION_RUNNER_UNAVAILABLE_CODE
            ):
                version_message = (
                    f"{label} is ready (preflight check skipped because the "
                    "simulation_runner worker queue is not enabled on this install)"
                )
            else:
                version_message = f"{label} is ready"
        elif runtime.preflight_status == Status.PENDING:
            version_status = "in_progress"
            version_message = f"{label} is still checking. Wait for the check to pass before building."
        elif runtime.preflight_status == Status.FAILED:
            from simulate.services.agent_version_steps import check_failure

            failure = check_failure(runtime)
            detail = str((failure or {}).get("message") or "").strip()
            version_status = "blocked"
            version_message = (
                f"{label} check failed: {detail}"
                if detail
                else f"{label} check failed. Fix the issue and retry the check."
            )
        else:
            version_status = "blocked"
            version_message = f"{label} was {runtime.preflight_status}"
        check("version", version_status, version_message)
    if runtime is not None:
        try:
            runtime_connection(runtime, runtime.agent_payload or {})
        except HostedHarnessError as exc:
            check(exc.code, False, exc.message)
    if runtime is not None and runtime.source_kind == SourceKind.GITHUB:
        source = runtime.source or {}
        stored = (
            CodeArchive.no_workspace_objects.filter(
                organization_id=definition.organization_id,
                repository=str(source.get("repository") or "").lower(),
                commit_sha=str(source.get("commit_sha") or "").lower(),
            )
            .filter(
                archive_scope_q(definition.organization_id, definition.workspace_id)
            )
            .exists()
        )
        pinned = bool(source.get("commit_sha"))
        check(
            "code",
            stored or pinned,
            (
                "the commit's code is stored"
                if stored
                else "the commit is pinned; its code is fetched on the first build"
                if pinned
                else "no commit is pinned; sync the agent to pin one"
            ),
        )
    elif runtime is not None and runtime.source_kind == SourceKind.ARCHIVE:
        artifact = str((runtime.source or {}).get("archive_artifact_id") or "")
        present = bool(artifact) and archive_exists(
            _source_object_key(definition.organization_id, artifact)
        )
        check(
            "code",
            present,
            "the upload is stored" if present else "the upload expired; upload again",
        )
    names = version_credential_names(runtime) if runtime is not None else []
    # The build refuses a version whose names nothing can answer: say so here too.
    unanswered = names_without_values(runtime)
    check(
        "credentials",
        not unanswered,
        (
            LEGACY_VERSION_REFUSAL
            if unanswered
            else "1 credential name comes from the version"
            if len(names) == 1
            else f"{len(names)} credential names come from the version"
        ),
    )
    rejected = stored_rejections(runtime)
    if rejected:
        check(
            "keys",
            False,
            "The provider rejected "
            + ", ".join(rejected)
            + (
                ". Change it in the environment that manages this agent"
                if environment_owned(definition.id)
                else ". Paste new values to save a new version, then build from it"
            ),
        )
    missing = values_to_warn_of(runtime)
    if missing:
        checks.append(
            {
                "name": "values",
                "status": "warning",
                "message": "This version has no value for "
                + ", ".join(missing)
                + ". You can ignore this if the agent's Compose file or the test "
                + "environment supplies "
                + ("it." if len(missing) == 1 else "them."),
            }
        )
    from simulate.services.agent_connect import found_check_required

    if found_check_required(definition):
        check(
            "found_check",
            "pending",
            "check what we found about this agent first",
        )
    files = credential_file_names(runtime.preflight_report if runtime else None)
    return {
        "ok": all(one["status"] in ("ok", "warning") for one in checks),
        "version_id": str(version.id),
        "checks": checks,
        "invalid": rejected,
        "missing": missing,
        "credential_files": [name for name in missing if name in files],
    }
