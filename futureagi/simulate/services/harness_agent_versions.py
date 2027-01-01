"""Agent versions of hosted harness environments: credential sets, preflight, activation.

A version's credential values live only in its side row's encrypted blob, and its
provider keys in its own ``ProviderCredentials`` row. Everything else (diffs, reports,
logs, task inputs) carries names and keyed fingerprints, never a value.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, cast

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import (
    DateTimeField,
    Exists,
    F,
    JSONField,
    Max,
    OuterRef,
    Q,
    Value,
)
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.credential_validation import (
    choice_label,
    is_reserved_environment_name,
    user_env_choices,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
)
from simulate.models.agent_definition import ProviderCredentials
from simulate.models.agent_setup import AgentVersionSetup
from simulate.selectors.agent_environments import environment_jobs, owned_by
from simulate.serializers.harness_job import (
    CONNECTOR_ALIASES,
    SETTLED_PROVIDER_CONNECTORS,
    present_provider_aliases,
    settled_provider_connector,
    source_entry,
)
from simulate.services.agent_definition import ENDPOINT_CONNECTORS
from simulate.services.connected_agent_config import (
    CONFIGURED_CONNECTORS,
    complete_connection,
    runtime_connection,
)
from simulate.services.harness_credentials import (  # noqa: F401 - re-exported
    ANY_WORKSPACE,
    agent_version_secret_ref,
    is_credential_file_ref,
    is_names_only_ref,
)
from simulate.services.harness_versioning import diffs, hashing
from simulate.services.hosted_harness import HostedHarnessError, current_agent_versions
from simulate.services.types.agent_definition import ProviderCredentialsInput
from simulate.services.voice_binding import (
    MARKER,
    STORAGE,
    Source,
    logical,
    scope_matches,
    scope_workspace,
    workspace_scope_q,
)
from simulate.services.voice_binding_writer import _fresh, plan_write, writer_source
from simulate.utils.websocket_notifications import schedule_agent_runtime_update
from tfc.routers import primary_required

if TYPE_CHECKING:
    from accounts.models import Workspace

logger = logging.getLogger(__name__)

Status = HarnessAgentVersionRuntime.PreflightStatus
Trigger = HarnessAgentVersionRuntime.Trigger
ProviderType = ProviderCredentials.ProviderType

MAX_CREDENTIAL_FILE_BYTES = 8 * 1024 * 1024
MAX_CREDENTIAL_BLOB_BYTES = 16 * 1024 * 1024
# A new version with the identity of a live row of these statuses is that row.
_NOT_DEDUPED = (Status.FAILED, Status.DISCARDED)
_RETRYABLE = (Status.FAILED, Status.PENDING)
# What a version's reading wrote on its report, kept when the check writes its own.
_KEPT_REPORT_KEYS = frozenset({"reading", "step", "_diagnostics", "prebuild_gate"})
_ATTEMPT_REPORT_KEYS = frozenset({"reading", "step", "error", "_diagnostics"})
# The environment payload's record of its default's last move by hand.
HAND_MOVE_KEY = "agent_default_hand_move"
# Activations turned down for a reason the environment may want to override: offered.
_OFFERED = frozenset(
    {"default_moved_by_hand", "not_parent_default", "rollback_unavailable"}
)
# What leaves an environment behind with nothing waiting to move it: offered where the
# version is production.
_LEFT_BEHIND = frozenset(
    {"major_change", "unmeasured", "pair_failed", "validation_retry"}
)
# How long another environment's request holds a version against a discard when
# nothing recorded is still going to move it.
_WAIT_LIMIT = timedelta(hours=1)
# Kept per version, never inherited by a child.
# The environments a version was offered to.
OFFERED_KEY = "offered_to_environments"
PRODUCTION_REQUESTS_KEY = "requested_by_production"
# The environments whose latest request for the version is a production move that
# changes only their values, by when they asked: no rebuild card comes of it.
QUIET_REQUESTS_KEY = "requested_quietly"
# A version made before versions were recorded, recorded by the first build that named
# it once its check passed; it marks no owner, so the agent stays as it was.
RECORDED_AT_BUILD = "recorded_at_build"
_OWN_PAYLOAD_KEYS = (
    "legacy_secret_refs",
    "secret_refs",
    "source_access",
    "requested_by_environments",
    "requested_defaults",
    "requested_at",
    "created_for_environment",
    "discarded_by",
    "prompt_from_parent",
    "required_names_from_parent",
    OFFERED_KEY,
    PRODUCTION_REQUESTS_KEY,
    QUIET_REQUESTS_KEY,
    RECORDED_AT_BUILD,
)
_PROVIDER_ALIASES: dict[str, tuple[str, ...]] = {
    ProviderType.VAPI: CONNECTOR_ALIASES["vapi"],
    ProviderType.RETELL: CONNECTOR_ALIASES["retell"],
    ProviderType.LIVEKIT: CONNECTOR_ALIASES["livekit"],
}
_CONNECTOR_PROVIDERS = {
    connector: provider_type
    for connector, aliases in CONNECTOR_ALIASES.items()
    for provider_type, names in _PROVIDER_ALIASES.items()
    if aliases == names
}
_TRIGGER_LABELS = {
    Trigger.CREATION: "Created",
    Trigger.PUSH: "Source pushed",
    Trigger.UPLOAD: "Source uploaded",
    Trigger.PROMPT: "Prompt edited",
    Trigger.AGENT_PAYLOAD: "Agent settings changed",
    Trigger.CREDENTIALS: "Credentials changed",
    Trigger.PROVIDER_SYNC: "Provider synced",
    Trigger.BACKFILL: "Backfilled",
    Trigger.CONNECT: "Connected",
    Trigger.SYNC: "Synced",
    Trigger.SKILLS: "Skills changed",
}
_TRIGGER_LABELS_BY_NAME: dict[str, str] = {
    str(trigger): label for trigger, label in _TRIGGER_LABELS.items()
}


def trigger_label(trigger: str) -> str:
    return _TRIGGER_LABELS_BY_NAME.get(trigger, trigger)


@dataclass(frozen=True)
class CredentialFile:
    """An uploaded credential file; its content never reaches a repr or a log."""

    alias: str
    content: bytes = field(repr=False)
    filename: str = "credentials.json"
    content_type: str = "application/json"


@dataclass
class CredentialSet:
    """Runtime variables and files by name; provider keys are kept apart."""

    env: dict[str, str] = field(default_factory=dict, repr=False)
    files: dict[str, CredentialFile] = field(default_factory=dict, repr=False)

    def names(self) -> list[str]:
        return sorted({*self.env, *self.files})


CredentialComparisonStatus = Literal["new", "unchanged", "different"]


@dataclass(frozen=True)
class CredentialComparison:
    """Names and statuses only; no credential values or fingerprints cross out."""

    statuses: dict[str, CredentialComparisonStatus]


@dataclass(frozen=True)
class PreflightResult:
    status: str
    report: dict[str, Any] | None


def public_preflight_report(report: Any) -> dict[str, Any] | None:
    """Strip internal underscore-prefixed keys (such as ``_diagnostics``) from a
    ``preflight_report`` before serializing it on external API payloads."""
    if not isinstance(report, Mapping):
        return None
    return {key: value for key, value in report.items() if not str(key).startswith("_")}


def preflight_failure_attribution(report: Any) -> str:
    """Derive ``Attribution`` for a failed preflight report: ``platform_internal``
    when preflight itself errored (``preflight_error``), else ``user_actionable``."""
    from simulate.services.harness_failure_attribution import Attribution

    error = report.get("error") if isinstance(report, Mapping) else None
    if error == "preflight_error":
        return str(Attribution.PLATFORM_INTERNAL)
    return str(Attribution.USER_ACTIONABLE)


def configured_prompt(payload: Mapping[str, Any] | None) -> str:
    """The target prompt a phone or LiveKit payload configures, as the build reads it."""
    agent = (payload or {}).get("agent") or {}
    if str(agent.get("connector") or "") not in {"phone", "livekit"}:
        return ""
    return str((agent.get("config") or {}).get("target_system_prompt") or "").strip()


def own_credential_set(runtime: HarnessAgentVersionRuntime) -> bool:
    """Whether a side row holds a credential set of its own, rather than reading an
    environment's stored secrets as a legacy row does."""
    from simulate.services.harness_versioning.assembly import legacy_runtime

    return not legacy_runtime(runtime)


LEGACY_VERSION_REFUSAL = (
    "This agent version was saved before credentials were kept with versions, so a"
    " new build can't use it. Build from a newer version of this agent, or change"
    " the credentials in an environment that uses this version to save one"
)


def names_without_values(runtime: HarnessAgentVersionRuntime | None) -> list[str]:
    """The credential names a legacy row lists but holds no values for: its values
    are another environment's stored secrets, never copied to a new build, so a
    build bound to these names would have none of them at launch."""
    if runtime is None or own_credential_set(runtime):
        return []
    return version_credential_names(runtime)


def version_credential_names(runtime: HarnessAgentVersionRuntime) -> list[str]:
    """Every name a version answers for, its provider keys included; never a value."""
    held = {str(name) for name in runtime.credential_names or []}
    names = held | {str(name) for name in runtime.credential_fingerprints or {}}
    if (
        "VAPI_API_KEY" in names - held
        and (runtime.agent_payload or {}).get("connector") in _UNREAD_KEY_CONNECTORS
    ):
        row = _own_provider_row(runtime.agent_version_id)
        if row is not None and _row_voice_provider(row) is None:
            names.discard("VAPI_API_KEY")
    return sorted(names)


def missing_required_names(runtime: HarnessAgentVersionRuntime | None) -> list[str]:
    """Names the reading lists as required that the version has no value for. None
    known (no reading's list) is none missing: not knowing is not a warning."""
    if runtime is None or getattr(runtime, "required_variable_names", None) is None:
        return []
    held = set(version_credential_names(runtime))
    return sorted(
        {
            name
            for name in getattr(runtime, "required_variable_names", None) or []
            if isinstance(name, str) and name and not is_reserved_environment_name(name)
        }
        - held
    )


def missing_required_choices(
    runtime: HarnessAgentVersionRuntime | None,
) -> list[list[str]]:
    if runtime is None or not runtime.required_variable_choices:
        return []
    held = set(version_credential_names(runtime))
    return [names for names in stored_choices(runtime) if not held & set(names)]


def stored_choices(runtime: HarnessAgentVersionRuntime) -> list[list[str]]:
    return user_env_choices(
        runtime.required_variable_choices or (),
        getattr(runtime, "required_variable_names", None) or (),
    )


def values_gate(
    runtime: HarnessAgentVersionRuntime | None,
    *,
    generated: set[str] | None = None,
) -> None:
    """Before a build, rebuild or run spends anything: refuse a version with a value
    under a name the test environment makes itself. A missing required value is never
    refused here: the person is warned of it and may go on (``values_to_warn_of``).
    ``generated`` is the names the environment makes, when the caller read them before
    taking a lock (else they are read here)."""
    if runtime is None:
        return
    values_made_by_environment(
        version_credential_names(runtime),
        generated
        if generated is not None
        else generated_value_names(runtime.agent_version_id),
    )


def values_to_warn_of(
    runtime: HarnessAgentVersionRuntime | None,
    production: HarnessAgentVersionRuntime | None = None,
) -> list[str]:
    """The missing required names, and any ``production`` has that it lacks, that
    a person is told of before a build or rebuild, which
    goes on whatever they are. Only the version's own values count: a job of a
    connected agent carries no other to it. A legacy row's values are an environment's
    refs, not its names, so it warns of none."""
    if runtime is None:
        return []
    names = set(missing_required_names(runtime))
    if production is not None and own_credential_set(production):
        # Names a person saved a value under, so any of them may be needed.
        names |= {
            name
            for name in version_credential_names(production)
            if not is_reserved_environment_name(name)
        }
    missing = sorted(names - set(version_credential_names(runtime))) + [
        choice_label(choice) for choice in missing_required_choices(runtime)
    ]
    return missing if missing and own_credential_set(runtime) else []


# Whose required names a version holds: True, its parent's copy (the next writer replaces
# them); False, its own (a later writer adds). Absent on a version no writer has touched
# since the mark began; see merge_required_names.
REQUIRED_NAMES_FROM_PARENT = "required_names_from_parent"


class NoAnswer(Enum):
    """Why a writer has no answer to which names an agent needs, so writes nothing:
    not knowing is not "none"."""

    # No process named: what a reading gets by saying nothing, since the kit takes the
    # field only from the model and defaults it to {}.
    NOT_GIVEN = "not_given"
    # A section of a shape this cannot read.
    UNREADABLE = "unreadable"


def names_met_by_config(agent: Mapping[str, Any]) -> set[str]:
    """Names an agent's public settings already meet (a LiveKit URL), so its credentials
    are never asked for them."""
    return present_provider_aliases(agent) - set(agent.get("secret_refs") or {})


def _section(parent: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    """``parent[key]`` as a map; absent or null is an empty one. Raises ``ValueError`` for
    a value of another type."""
    value = parent.get(key)
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(key)
    return value


def _names_the_run_supplies(runtime: Mapping[str, Any]) -> set[str]:
    """Names the run itself gives the agent's process: the local server credential the kit
    generates per world, and the non-empty public values of the agent's own config files."""
    supplied: set[str] = set()
    local_auth = _section(_section(runtime, "interface"), "local_auth")
    server_environment = local_auth.get("server_environment")
    if server_environment is not None:
        if not isinstance(server_environment, str):
            raise ValueError("local_auth")
        supplied.add(server_environment)
    for resource in _section(runtime, "config_files").values():
        if resource is None:
            continue
        if not isinstance(resource, Mapping):
            raise ValueError("config_files")
        values = _section(resource, "values")
        supplied.update(str(name) for name, value in values.items() if value)
    return supplied


def generated_value_names(version_id: Any) -> set[str]:
    """Names the test environment makes itself for this version's agent: both
    local-auth names of its stored contract, which the kit refuses a value under
    (``LocalHttpAuth.reject_collisions``). Empty when no contract is stored or it
    names none."""
    from simulate.services.agent_contracts import stored_version_contract

    contract = stored_version_contract(version_id) if version_id else None
    try:
        runtime = _section(contract or {}, "runtime")
        local_auth = _section(_section(runtime, "interface"), "local_auth")
    except ValueError:
        return set()
    return {
        name
        for name in (
            local_auth.get("server_environment"),
            local_auth.get("template_variable"),
        )
        if isinstance(name, str) and name
    }


def values_made_by_environment(names: Iterable[str], generated: set[str]) -> None:
    """Refuse values under names the test environment makes itself."""
    clash = sorted({str(name) for name in names} & generated)
    if clash:
        raise HostedHarnessError(
            "value_made_by_environment",
            "The test environment makes "
            + ", ".join(clash)
            + " itself, so a value of yours isn't needed. Remove "
            + ("it" if len(clash) == 1 else "them")
            + " from the agent's values.",
            status_code=422,
            details={"names": clash},
        )


# What a reading records for an agent that drives a web browser: a chat agent whose
# contract needs a browser runtime from its environment.
BROWSER_NEED = "browser"


def browser_gate(
    runtime: HarnessAgentVersionRuntime | None,
    *,
    payload: Mapping[str, Any] | None,
) -> None:
    """Before a build or rebuild spends anything: refuse a version whose stored
    reading says its agent needs a browser when ``payload`` does not provide a
    browser or desktop runtime environment. The kit refuses such a build only after
    its sandbox started and read the agent again. A version with no stored reading,
    or a build with a configured browser/desktop runtime, is let through."""
    from simulate.services.agent_setup import stored_agent
    from simulate.services.browser_sites import needs_browser
    from simulate.services.browser_surface import has_browser_runtime_environment

    if runtime is None or has_browser_runtime_environment(payload):
        return
    document = stored_agent(
        runtime.agent_version_id, with_raw_setup=True, include_stale=True
    )
    extension = (document or {}).get("extension")
    contract = extension.get("contract") if isinstance(extension, Mapping) else None
    if not isinstance(contract, Mapping):
        return
    if needs_browser(contract):
        raise HostedHarnessError(
            "agent_type_unsupported",
            "This agent drives a web browser, so it needs a browser sandbox to build. "
            "Enable Browser sandbox with Local world, allowed sites, a remote browser, "
            "or Screen mode.",
            status_code=409,
            details={"environment_needs": [BROWSER_NEED]},
        )


# The bounds the scan path puts on names it takes from the sandbox
# (FoundAgentSerializer.env_names): only a name the credentials form can save, and a list a
# warning can carry.
_VARIABLE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
MAX_VARIABLE_NAME_LENGTH = 128
MAX_REQUIRED_NAMES = 200


def _is_variable_name(name: Any) -> bool:
    return (
        isinstance(name, str)
        and len(name) <= MAX_VARIABLE_NAME_LENGTH
        and _VARIABLE_NAME.fullmatch(name) is not None
    )


def _selected_process(runtime: Mapping[str, Any]) -> str:
    """The process the agent runs as, whose entry alone answers which settings it needs:
    ``runtime.service``; else ``agent`` when there is no compose file; else "" (any key
    answers). Mirrors the kit's ``_settings_unanswered`` (``fi.alk.harness.tools``), so a
    reading the kit saves as unanswered is unanswered here too."""
    service = runtime.get("service")
    compose_file = runtime.get("compose_file")
    return (service if isinstance(service, str) else "") or (
        "" if compose_file else "agent"
    )


def reading_required_names(
    contract: Mapping[str, Any], agent: Mapping[str, Any]
) -> list[str] | NoAnswer:
    """The names a user must give a value for, from a reading's contract: every name under
    ``runtime.required_environment``, whichever process reads it, less those the run supplies
    and those ``agent``'s public settings meet. Sorted.

    Only an entry for the selected process (``_selected_process``) is an answer; then every
    listed process's names are taken together, and ``[]`` means the reading said "none" in so
    many words. A missing or empty section, or none for the selected process, is no answer
    (``NOT_GIVEN``): another process's entry says nothing about the agent's. A section of the
    wrong shape, a name that is not a variable name of at most 128 characters, or more than
    200 names, is ``UNREADABLE``. The caller writes nothing for either."""
    try:
        runtime = _section(contract, "runtime")
        required = _section(runtime, "required_environment")
        listed: set[str] = set()
        names: set[str] = set()
        for process, process_names in required.items():
            if process_names is None:
                continue
            if (
                not isinstance(process_names, list)
                or len(process_names) > MAX_REQUIRED_NAMES
                or not all(_is_variable_name(name) for name in process_names)
            ):
                raise ValueError("required_environment")
            listed.add(str(process))
            names.update(process_names)
            if len(names) > MAX_REQUIRED_NAMES:
                raise ValueError("required_environment")
        selected = _selected_process(runtime)
        if not (selected in listed if selected else listed):
            return NoAnswer.NOT_GIVEN
        names -= _names_the_run_supplies(runtime)
    except ValueError:
        return NoAnswer.UNREADABLE
    return sorted(
        name
        for name in (names - names_met_by_config(agent))
        if not is_reserved_environment_name(name)
    )


def merge_required_names(
    current: list[str] | None,
    payload: Mapping[str, Any] | None,
    names: Iterable[str],
    *,
    pending: bool,
) -> tuple[list[str], dict[str, Any] | None]:
    """A writer's ``names`` against a version's ``current`` list. The first writer of the
    version's own replaces a parent's copy (or the unknown, null); a later one adds.

    Without the mark (a version made before it), the list's origin decides: while the
    version's check is ``pending``, nothing but its creation wrote a list, so it is the
    parent's copy and is replaced; after, it is the check's own and is added to.

    Returns the list to store, and the payload to store when the mark changes to "own"
    (None when the payload is unchanged)."""
    payload = payload or {}
    mark = payload.get(REQUIRED_NAMES_FROM_PARENT)
    replace = current is None or mark is True or (mark is None and pending)
    written = {str(name) for name in names}
    if not replace:
        written |= {str(name) for name in current or []}
    if mark is False:
        return sorted(written), None
    return sorted(written), {**payload, REQUIRED_NAMES_FROM_PARENT: False}


def merged_choices(
    runtime: HarnessAgentVersionRuntime,
    choices: Iterable[Iterable[str]],
    required: Iterable[str] | None,
    *,
    replace: bool = False,
) -> list[list[str]]:
    existing = () if replace else (runtime.required_variable_choices or ())
    return user_env_choices([*existing, *choices], required or ())


_RUN_AGENT_FIELDS = ("connector", "mode", "call_direction", "target_speaks_first")
_RUN_SOURCE_KINDS = (
    HarnessAgentVersionRuntime.SourceKind.GITHUB,
    HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
    HarnessAgentVersionRuntime.SourceKind.BUNDLE,
)


# The clone's own webhook wiring; a connected version never stores these.
_PROVIDER_IMPORT_CONFIG = (
    "tool_path",
    "event_path",
    "public_capability",
    "lifecycle_manifest",
)

_REDACTED = "[redacted]"
_ABSENT = object()


def _redacted_paths(value: Any, path: tuple = ()) -> Iterable[tuple]:
    if value == _REDACTED:
        yield path
    elif isinstance(value, dict):
        for name, item in value.items():
            yield from _redacted_paths(item, (*path, name))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from _redacted_paths(item, (*path, index))


def _at(value: Any, path: tuple) -> Any:
    for step in path:
        if isinstance(value, dict) and step in value:
            value = value[step]
        elif isinstance(value, list) and isinstance(step, int) and step < len(value):
            value = value[step]
        else:
            return _ABSENT
    return value


def _restore_redacted(
    config: dict[str, Any],
    own_config: Any,
    runtime: HarnessAgentVersionRuntime,
    environment_id: Any,
) -> None:
    """Config the version stored redacted takes the run environment's own value."""
    left = []
    for path in list(_redacted_paths(config)):
        own = _at(own_config, path)
        if own not in (_ABSENT, _REDACTED):
            _at(config, path[:-1])[path[-1]] = copy.deepcopy(own)
        else:
            left.append(".".join(str(step) for step in path))
    if left:
        logger.warning(
            "harness_agent_version_config_redacted version=%s environment=%s paths=%s",
            runtime.agent_version_id,
            environment_id,
            left,
        )


_SAFE_REASON_CODES = frozenset(
    {
        "not_found",
        "auth_rejected",
        "worker_not_joined",
        "unreachable",
        "provider_error",
    }
)


def _normalized_runtime_connector(
    runtime: HarnessAgentVersionRuntime,
    stored_connector: str | None,
    *,
    requested_connector: str | None = None,
) -> str | None:
    """Heal pre-PR-#5277 Retell text runtimes that persisted connector='retell'."""
    if stored_connector != "retell":
        return stored_connector
    if requested_connector == "retell_chat":
        return "retell_chat"
    if (runtime.source or {}).get("provider") == "retell_chat":
        return "retell_chat"
    agent_type = (
        AgentDefinition.no_workspace_objects.filter(id=runtime.agent_definition_id)
        .values_list("agent_type", flat=True)
        .first()
        if runtime.agent_definition_id is not None
        else None
    )
    if agent_type == "text":
        return "retell_chat"
    return stored_connector


def apply_agent_version(
    payload: dict[str, Any],
    runtime: HarnessAgentVersionRuntime,
    *,
    environment_id: Any = None,
) -> None:
    """Put a version's own agent settings and source into a run's ``payload``.

    The agent's secret refs name the version's credentials only; the resolver answers
    them from its set at launch. A provider, phone or remote target keeps the
    environment's source: the version's descriptor of it is not a fetchable source.
    Config stored redacted is restored from ``payload``, the environment's own.
    """
    stored = runtime.agent_payload or {}
    agent = dict(payload.get("agent") or {})
    from simulate.services.harness_releases import COMPOSABLE

    requested_connector = agent.get("connector")
    connector = _normalized_runtime_connector(
        runtime,
        stored.get("connector"),
        requested_connector=requested_connector,
    )
    metadata = payload.get("metadata") or {}
    # A ready-world binding, or a repo-backed clone of a connected agent, imports a
    # provider copy so its tools reach the world. Keep that execution mode (and the
    # clone's webhook settings) while taking the connected version's own settings.
    source_kind = (payload.get("source") or {}).get("kind")
    # A repo build on a connected provider agent, not on a code version.
    repo_backed = (
        source_kind in {"github", "archive"}
        and runtime.source_kind not in _RUN_SOURCE_KINDS
    )
    keep_provider_import = (
        agent.get("mode") == "provider_import"
        and stored.get("mode") == "connect_only"
        and connector == requested_connector
        and (
            repo_backed
            or (
                bool(metadata.get("adaptation") or metadata.get("release_composition"))
                and (connector, "provider_import") in COMPOSABLE
            )
        )
    )
    own_config = agent.get("config") or {}
    own_refs = agent.get("secret_refs") or {}
    for name in _RUN_AGENT_FIELDS:
        if name in stored or name in agent:
            agent[name] = copy.deepcopy(stored.get(name))
    agent["connector"] = connector
    if keep_provider_import:
        agent["mode"] = "provider_import"
    agent["config"] = copy.deepcopy(stored.get("config") or {})
    _restore_redacted(agent["config"], own_config, runtime, environment_id)
    if keep_provider_import:
        agent["config"].update(
            {
                name: copy.deepcopy(own_config[name])
                for name in _PROVIDER_IMPORT_CONFIG
                if name in own_config
            }
        )
    from simulate.services.harness_credentials import infer_credential_purpose

    agent["secret_refs"] = {
        name: agent_version_secret_ref(
            name, purpose=infer_credential_purpose(name, payload)
        )
        for name in version_credential_names(runtime)
    }
    if keep_provider_import and repo_backed:
        # The repo's own keys (its tool server's), as the build restores them.
        for name, ref in own_refs.items():
            agent["secret_refs"].setdefault(name, copy.deepcopy(ref))
    payload["agent"] = runtime_connection(runtime, agent)
    if runtime.source_kind not in _RUN_SOURCE_KINDS:
        return
    current = payload.get("source") or {}
    access = stored.get("source_access") or {}
    source = {
        "kind": str(runtime.source_kind),
        **copy.deepcopy(runtime.source or {}),
        "visibility": access.get("visibility") or "public",
    }
    if access.get("installation_id"):
        source["installation_id"] = access["installation_id"]
    entry = source_entry(stored.get("entry"))
    if entry:
        source["entry"] = entry
    if current.get("environment_values"):
        # Plain settings the environment was built with; not part of the agent.
        source["environment_values"] = copy.deepcopy(current["environment_values"])
    payload["source"] = source


def keeps_credential_names(
    environment: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime,
    names: Iterable[str],
) -> bool:
    """Whether changing these names over ``runtime``'s set (for a legacy row, over
    ``environment``'s refs) keeps the names its bundles are keyed by."""
    from simulate.services.harness_versioning.backfill import effective_runtime

    held = set(version_credential_names(effective_runtime(environment, runtime)))
    return {str(name) for name in names} <= held


def changed_set_runnable(
    environment: HostedHarnessJob,
    source: HostedHarnessJob,
    parent: Any,
    names: Iterable[str],
) -> bool:
    """Whether ``parent`` with these names changed could run in ``source``'s run (the
    environment's own, or a rerun's): certifying is on, or the names stay and its
    bundle for the run's pair is cached or sealed in the default pair."""
    from simulate.services.harness_versioning.assembly import (
        bundle_ready,
        certify_enabled,
    )
    from simulate.services.harness_versioning.backfill import effective_runtime
    from simulate.services.hosted_harness import replays_default_pair, resolve_run_pins

    if certify_enabled():
        return True
    # The environment's facts: the version is made from them (``create_agent_version``).
    # A row a build recorded is none unless this is the build made from it.
    runtime = effective_runtime(
        environment,
        lent_side_row(
            environment,
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=parent.id
            )
            .defer("credential_blob")
            .first(),
        ),
        # A default pinned without a side row runs the environment's own agent.
        version=parent if environment.agent_version_id == parent.id else None,
    )
    if runtime is None or not keeps_credential_names(environment, runtime, names):
        return False
    try:
        pins = resolve_run_pins(
            environment,
            rerun_of=source if source.environment_id is not None else None,
        )
    except HostedHarnessError as exc:
        if exc.code != "version_not_runnable":
            raise
        # Only the defaults' pair refuses; a picked agent is not held to it.
        pins = None
    pair = (
        (pins.environment_version, pins.suite_version)
        if pins is not None
        else (environment.environment_version, environment.suite_version)
    )
    return None not in pair and (
        replays_default_pair(environment, parent.id, *(one.id for one in pair))
        or bundle_ready(environment, runtime, *pair)
    )


def credential_set_readable(runtime: HarnessAgentVersionRuntime) -> bool:
    """Whether a side row's credential set can be decrypted; nothing of it is kept."""
    if not runtime.credential_blob:
        return True
    try:
        credential_set(runtime)
    except HostedHarnessError:
        return False
    return True


def _credential_unavailable() -> HostedHarnessError:
    return HostedHarnessError(
        "credential_unavailable",
        "this agent version's credentials can't be read; save them again",
        status_code=422,
    )


def _too_large(what: str) -> HostedHarnessError:
    return HostedHarnessError(
        "credential_blob_too_large",
        f"{what} is too large to store",
        status_code=413,
    )


def _side_row(
    version_id: Any, *, lock: bool = False, blob: bool = False, job: Any = None
):
    """The harness row of an agent version; with ``job``, only a version of the
    job's organization and workspace has one."""
    if job is not None:
        from simulate.services.harness_versioning.read import version_in_scope

        if not version_in_scope(job, version_id):
            return None
    rows = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=version_id
    )
    if lock:
        rows = rows.select_for_update()
    if not blob:
        rows = rows.defer("credential_blob")
    return rows.first()


def version_runtime(
    version_id: Any, *, lock: bool = False, blob: bool = False, job: Any = None
) -> HarnessAgentVersionRuntime | None:
    """Public lookup for an agent version's harness runtime row."""
    return cast(
        HarnessAgentVersionRuntime | None,
        _side_row(version_id, lock=lock, blob=blob, job=job),
    )


def _touch_agent(definition_id: Any) -> None:
    """Mark the agent as just used: the Agents list orders by ``updated_at``.

    A queryset update, so no stale copy of the row is written back while the
    caller holds its lock.
    """
    AgentDefinition.no_workspace_objects.filter(id=definition_id).update(
        updated_at=timezone.now()
    )


# --- credential sets ----------------------------------------------------------------


def _encode(credentials: CredentialSet) -> str:
    for one in credentials.files.values():
        if len(one.content) > MAX_CREDENTIAL_FILE_BYTES:
            raise _too_large(f"credential file {one.alias}")
    secret_text = json.dumps(
        {
            "env": dict(sorted(credentials.env.items())),
            "files": [
                {
                    "alias": one.alias,
                    "filename": one.filename,
                    "content_type": one.content_type,
                    "content_b64": base64.b64encode(one.content).decode("ascii"),
                }
                for _, one in sorted(credentials.files.items())
            ],
        },
        separators=(",", ":"),
    )
    if len(secret_text.encode("utf-8")) > MAX_CREDENTIAL_BLOB_BYTES:
        raise _too_large("the credential set")
    return secret_text


# Locals holding values are named for the error tracker's scrubber (``secret``).


def _decoded_set(runtime: HarnessAgentVersionRuntime) -> CredentialSet:
    secret_text = runtime.get_credentials()
    secret_document = json.loads(secret_text) if secret_text else {}
    secret_set = CredentialSet(
        env={
            str(name): str(value)
            for name, value in (secret_document.get("env") or {}).items()
        }
    )
    for secret_item in secret_document.get("files") or []:
        alias = str(secret_item["alias"])
        secret_set.files[alias] = CredentialFile(
            alias=alias,
            content=base64.b64decode(secret_item["content_b64"]),
            filename=str(secret_item.get("filename") or "credentials.json"),
            content_type=str(secret_item.get("content_type") or "application/json"),
        )
    return secret_set


def credential_set(runtime: HarnessAgentVersionRuntime) -> CredentialSet:
    """The decrypted set of a side row; empty for a legacy row."""
    try:
        return _decoded_set(runtime)
    except Exception:  # noqa: BLE001 - nothing of the blob may reach the error
        raise _credential_unavailable() from None


def endpoint_credential_set(runtime: HarnessAgentVersionRuntime) -> CredentialSet:
    """Read a version's credential set for endpoint-move key clearing in
    ``agent_definition.py``; never returns values to a build."""
    return credential_set(runtime)


_UNNAMED_KEY_LABELS = frozenset({"bland", "eleven_labs", "others", "twilio"})
_UNREAD_KEY_CONNECTORS = frozenset({"phone", *ENDPOINT_CONNECTORS})


def _related_or_none(obj: Any, attr: str) -> Any:
    try:
        return getattr(obj, attr, None)
    except (AgentVersion.DoesNotExist, AgentDefinition.DoesNotExist):
        return None


def _row_snapshot(row: ProviderCredentials) -> Mapping[str, Any]:
    version = _related_or_none(row, "agent_version")
    snapshot = getattr(version, "configuration_snapshot", None)
    return snapshot if isinstance(snapshot, Mapping) else {}


def _row_definition(row: ProviderCredentials) -> Any:
    version = _related_or_none(row, "agent_version")
    return _related_or_none(version, "agent_definition") or _related_or_none(
        row, "agent_definition"
    )


def _row_provider_label(row: ProviderCredentials) -> str:
    """The authored provider label for ``row``'s owning version or definition, if any."""
    return logical(_row_snapshot(row).get("provider")) or logical(
        getattr(_row_definition(row), "provider", None)
    )


def _is_phone_agent_without_a_key(row: ProviderCredentials) -> bool:
    """Whether ``row`` belongs to an agent reached on its own number that has no key
    of its own: its form takes none, so a listed ``VAPI_API_KEY`` was given by name."""
    from simulate.serializers.requests.agent_definition import configured_connector

    definition = _row_definition(row)
    if definition is None or str(getattr(definition, "api_key", "") or "").strip():
        return False
    fields = ("contact_number", "assistant_id", "websocket_url")
    return (
        configured_connector(
            {
                **{name: getattr(definition, name, None) for name in fields},
                "provider": _row_provider_label(row),
                "agent_type": _row_snapshot(row).get("agent_type")
                or getattr(definition, "agent_type", None),
            }
        )
        == "phone"
    )


def _row_voice_provider(row: ProviderCredentials) -> str | None:
    """The voice provider family in ``_PROVIDER_ALIASES`` that ``row`` actually
    belongs to, or ``None`` for non-voice/unbound rows (such as chat-endpoint keys
    stored under ``voice_binding_writer._unbound_plan``'s default
    ``provider_type="vapi"``, or a key under another provider label that its version
    does not list as ``VAPI_API_KEY``)."""
    provider_type = getattr(row, "provider_type", None)
    if not isinstance(provider_type, str) or provider_type not in _PROVIDER_ALIASES:
        return None
    if provider_type != ProviderType.VAPI:
        return provider_type
    marker_data = _row_snapshot(row).get(MARKER)
    if isinstance(marker_data, Mapping):
        stamped = logical(marker_data.get("provider"))
        if stamped and stamped != ProviderType.VAPI:
            return None
        if stamped == ProviderType.VAPI:
            return ProviderType.VAPI
    label = _row_provider_label(row)
    if label in ("", ProviderType.VAPI):
        return ProviderType.VAPI
    if label in _UNNAMED_KEY_LABELS and not _is_phone_agent_without_a_key(row):
        return None
    if (
        label not in ENDPOINT_CONNECTORS
        and logical(getattr(_row_definition(row), "provider", None))
        == ProviderType.VAPI
    ):
        return ProviderType.VAPI
    runtime = getattr(_related_or_none(row, "agent_version"), "harness_runtime", None)
    listed = getattr(runtime, "credential_fingerprints", None) or {}
    return ProviderType.VAPI if "VAPI_API_KEY" in listed else None


def _is_unstamped_key_row(row: ProviderCredentials) -> bool:
    if _row_snapshot(row).get(MARKER):
        return False
    if str(getattr(row, "provider_type", "") or "").lower() not in (
        "",
        "others",
        ProviderType.VAPI,
    ):
        return False
    return not any(
        str(getattr(row, name, "") or "").strip()
        for name in ("assistant_id", "agent_name", "server_url")
    )


def _is_unbound_chat_endpoint_row(row: ProviderCredentials) -> bool:
    """Whether ``row`` is an unstamped key row belonging to a text chat-endpoint
    agent (stored under ``_unbound_plan``'s fallback ``provider_type="vapi"`` or a
    non-voice provider type)."""
    agent_type = _row_snapshot(row).get("agent_type") or getattr(
        _row_definition(row), "agent_type", ""
    )
    return (
        _is_unstamped_key_row(row)
        and _row_provider_label(row) in {"others", *ENDPOINT_CONNECTORS}
        and str(agent_type or "").strip().lower() == "text"
    )


def _own_provider_row(version_id: Any) -> ProviderCredentials | None:
    if version_id is None:
        return None
    return (
        ProviderCredentials.objects.select_related(
            "agent_version", "agent_version__agent_definition"
        )
        .filter(agent_version_id=version_id)
        .first()
    )


def _row_values(
    row: ProviderCredentials | None,
    *,
    allow_chat_endpoint: bool = False,
    unread_alias: str | None = None,
) -> dict[str, str]:
    """A provider row's keys by the aliases a run reads them under. A redactor names
    ``unread_alias`` to take a key no run reads from the row too."""
    if row is None:
        return {}
    voice_provider = _row_voice_provider(row)
    if voice_provider == ProviderType.LIVEKIT:
        secret_values = {
            "LIVEKIT_URL": row.server_url,
            "LIVEKIT_API_KEY": row.get_api_key(),
            "LIVEKIT_API_SECRET": row.get_api_secret(),
        }
    else:
        if voice_provider is not None:
            alias = _PROVIDER_ALIASES[voice_provider][0]
        elif allow_chat_endpoint and _is_unbound_chat_endpoint_row(row):
            from simulate.services.hosted_runner import TARGET_API_KEY_ENV

            alias = TARGET_API_KEY_ENV
        elif unread_alias is not None:
            alias = unread_alias
        else:
            return {}
        secret_values = {alias: row.get_api_key()}
    return {alias: value for alias, value in secret_values.items() if value}


def pinned_credential_values(
    job: HostedHarnessJob, *, agent_version_id: Any = None
) -> dict[str, str] | None:
    """Every value the job's pinned agent version holds, by alias; ``None`` when the job
    is unpinned or pinned to a legacy version, which resolve their refs as before."""
    from simulate.services.harness_versioning.versions import versioning_enabled

    target_id = agent_version_id or job.agent_version_id
    if not target_id:
        return None
    if (
        job.environment_id is None
        and agent_version_id is None
        and not versioning_enabled()
    ):
        # With versioning off an environment's own jobs read its stored refs, as its
        # unpinned runs do; a run pinned before reads the names-only refs it holds.
        return None
    return _version_values(job.organization_id, target_id, job=job)


def values_row(
    organization_id: Any, version_id: Any
) -> HarnessAgentVersionRuntime | None:
    """The side row of a version of the organization, as the value readers load it."""
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version_id,
            organization_id=organization_id,
        )
        .only("id", "agent_version_id", "agent_payload", "credential_blob")
        .first()
    )


def chat_endpoint_adaptation_key(
    organization_id: Any,
    agent_version: AgentVersion,
    target_api_key_env: str,
    *,
    allow_provider_row_fallback: bool = True,
) -> str:
    """Stored API key for adapting a chat-endpoint version, reading through
    ``version_values_for`` so a build-recorded row yields nothing."""
    stored = _version_values(organization_id, agent_version.id)
    if stored is None:
        stored = (
            version_values_for(None, agent_version.id, job=None)
            if allow_provider_row_fallback
            else {}
        )
    api_key = str(
        stored.get(target_api_key_env)
        or stored.get("API_KEY")
        or stored.get("api_key")
        or ""
    ).strip()
    if not api_key and allow_provider_row_fallback and stored.get("VAPI_API_KEY"):
        row = _own_provider_row(agent_version.id)
        if row is not None and _is_unstamped_key_row(row):
            api_key = _row_values(row).get("VAPI_API_KEY", "").strip()
    return api_key


def _version_values(
    organization_id: Any, version_id: Any, *, job: HostedHarnessJob | None = None
) -> dict[str, str] | None:
    """``version_values_for`` of a version of the organization; ``None`` when it has no
    credential set of its own. Without ``job`` a recorded row's values are withheld;
    a redactor reads ``redaction_values_for``."""
    runtime = values_row(organization_id, version_id)
    if runtime is None or not runtime.credential_blob:
        return None
    pinned_secrets = version_values_for(runtime, version_id, job=job)
    return pinned_secrets


# --- the one read of a version's values ---------------------------------------------

# The agent settings a build recorded at build time is sealed with: what reaches the
# agent, never the names its values are read under.
RECORDED_DIGEST_FIELDS = ("connector", "config", "mode", "call_direction")


def recorded_build_digest(payload: Mapping[str, Any] | None) -> str:
    """The canonical digest of a job's agent settings: sha256 of the sorted-key JSON of
    ``RECORDED_DIGEST_FIELDS`` of ``payload.agent``, ``secret_refs`` left out."""
    agent = (payload or {}).get("agent") or {}
    fields = {name: agent.get(name) for name in RECORDED_DIGEST_FIELDS}
    text = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def built_from(job: HostedHarnessJob | None, runtime: Any) -> bool:
    """Whether the creation marked ``job`` as the build made from side row
    ``runtime``: the job's own column, never its payload."""
    if job is None or runtime is None:
        return False
    stamped = getattr(job, "recorded_build_runtime_id", None)
    return stamped is not None and str(stamped) == str(runtime.id)


def lent_side_row(
    environment: HostedHarnessJob | None,
    runtime: HarnessAgentVersionRuntime | None,
) -> HarnessAgentVersionRuntime | None:
    """``runtime`` as ``environment``'s runs, checks and chat read it. A row recorded
    at build time stands only for the build the server made from it; in any other
    environment it counts as no side row, so an environment pinned to its version
    before the record keeps running its own source, agent settings and refs, as it
    did then. The switch does not change this."""
    if recorded_at_build(runtime) and not built_from(environment, runtime):
        return None
    return runtime


def _recorded_reader(
    runtime: HarnessAgentVersionRuntime, job: HostedHarnessJob | None
) -> bool:
    """Whether ``job`` is the build the server made from ``runtime``, a row recorded
    at build time, with the settings it was built with, while recording is on."""
    if job is None:
        # As built_from(None, ...) is False: no job is the build made from a row.
        return False
    if not built_from(job, runtime) or not recorded_at_build(runtime):
        return False
    payload = job.payload or {}
    if (payload.get("source") or {}).get("kind") != "provider":
        return False
    digest = getattr(job, "recorded_build_digest", None)
    if not digest or recorded_build_digest(payload) != digest:
        return False
    return recording_at_build_enabled()


def _values_withheld(
    runtime: HarnessAgentVersionRuntime | None, job: HostedHarnessJob | None
) -> bool:
    """Whether a side row yields no values to this reader: a row recorded at build
    time, or the row a job was built from as one, read by anything but that build."""
    if runtime is None:
        return False
    recorded = recorded_at_build(runtime) or built_from(job, runtime)
    return recorded and not _recorded_reader(runtime, job)


def _withheld_logged(
    runtime: HarnessAgentVersionRuntime, version_id: Any, job: HostedHarnessJob | None
) -> None:
    logger.info(
        "harness_recorded_values_withheld runtime=%s version=%s job=%s",
        runtime.id,
        version_id,
        getattr(job, "id", None),
    )


def _hidden_recorded_row(version_id: Any) -> HarnessAgentVersionRuntime | None:
    """A side row of the version recorded at build time, deleted or not, without its
    set: its names only (``credential_fingerprints``)."""
    if version_id is None:
        return None
    return next(
        (
            one
            for one in HarnessAgentVersionRuntime._base_manager.filter(
                agent_version_id=version_id
            ).only("id", "agent_payload", "credential_fingerprints")
            if recorded_at_build(one)
        ),
        None,
    )


def _recorded_row_hidden(version_id: Any) -> bool:
    """Whether a version with no live side row had one recorded at build time: a
    deleted row still withholds, so the rule does not rest on the row staying live."""
    return _hidden_recorded_row(version_id) is not None


def _version_secret_parts(
    runtime: HarnessAgentVersionRuntime | None,
    version_id: Any,
    *,
    job: HostedHarnessJob | None,
    masking: bool = False,
) -> tuple[CredentialSet, dict[str, str]]:
    """The set and the provider keys of ``version_values_for``, apart. With
    ``masking`` the job the server built from a recorded row reads its values for
    redaction alone (``redaction_values_for``)."""
    lent = masking and built_from(job, runtime)
    if not lent and runtime is not None and _values_withheld(runtime, job):
        _withheld_logged(runtime, version_id, job)
        return CredentialSet(), {}
    if runtime is None and _recorded_row_hidden(version_id):
        logger.info(
            "harness_recorded_values_withheld runtime=deleted version=%s job=%s",
            version_id,
            getattr(job, "id", None),
        )
        return CredentialSet(), {}
    secret_set = (
        credential_set(runtime)
        if runtime is not None and runtime.credential_blob
        else CredentialSet()
    )
    try:
        # The version's own provider row only: a definition's legacy row is not its.
        unread_alias = (
            "VAPI_API_KEY" if "VAPI_API_KEY" not in secret_set.env else "ROW_API_KEY"
        )
        provider_secrets = _row_values(
            _own_provider_row(version_id),
            allow_chat_endpoint=runtime is None,
            unread_alias=unread_alias if masking else None,
        )
    except Exception:  # noqa: BLE001 - nothing of a value may reach the error
        raise _credential_unavailable() from None
    return secret_set, provider_secrets


def version_values_for(
    runtime: HarnessAgentVersionRuntime | None,
    version_id: Any,
    *,
    job: HostedHarnessJob | None,
) -> dict[str, str]:
    """Every value a version holds, by name: its side row's set and its own provider
    row's keys. The only read of both; every reader of a version's values comes here.

    A side row recorded at build time (it carries ``recorded_at_build``) yields its
    values only to the build the server made from it: ``job`` is that job's database
    row, never request data, and all of these hold:

    - ``job.recorded_build_runtime_id`` is ``runtime.id``, set by the creation alone;
    - the row still carries the marker;
    - the job's source kind is ``provider``;
    - ``recorded_build_digest(job.payload)`` equals ``job.recorded_build_digest``;
    - recording at build is on (``recording_at_build_enabled``).

    Otherwise it yields ``{}`` and logs ``harness_recorded_values_withheld`` with ids
    only. A reader with no job (``job=None``: releases, adaptations, a version's own
    check, a version made from it) always gets ``{}`` from such a row, and a job built
    from a row that no longer carries the marker reads nothing of it either.
    ``runtime`` None (a version with no live side row) yields the version's own
    provider row's keys alone, unless a deleted side row of it carried the marker.
    A redactor reads through ``redaction_values_for`` instead.
    """
    secret_set, provider_secrets = _version_secret_parts(runtime, version_id, job=job)
    try:
        pinned_secrets = _flat_values(secret_set, provider_secrets)
    except Exception:  # noqa: BLE001 - nothing of a value may reach the error
        raise _credential_unavailable() from None
    return pinned_secrets


def redaction_values_for(
    organization_id: Any, version_id: Any, *, environment: HostedHarnessJob | None
) -> dict[str, str] | None:
    """The values a redactor masks in ``environment``'s texts, kept in memory and
    never handed to a job: ``_version_values``, except that a row recorded at build
    time lends them to the environment the server built from it whatever its settings
    or the switch are now, as its sandbox may hold them. Any other environment gets
    ``{}`` from such a row, as it never held them, and so does no environment (a
    version's own check). A key only its provider row holds is masked too, whether or
    not a run reads it. ``None`` when the version has no credential set of its own."""
    runtime = values_row(organization_id, version_id)
    if runtime is None or not runtime.credential_blob:
        return None
    secret_set, provider_secrets = _version_secret_parts(
        runtime, version_id, job=environment, masking=True
    )
    try:
        masked_secrets = _flat_values(secret_set, provider_secrets)
    except Exception:  # noqa: BLE001 - nothing of a value may reach the error
        raise _credential_unavailable() from None
    return masked_secrets


def recorded_values_withheld(job: HostedHarnessJob, version_id: Any) -> bool:
    """Whether ``job`` may not read the provider of ``version_id`` with its key: the
    version's side row was recorded at build time and ``job`` is not the build the
    server made from it (``version_values_for``'s rule), or that row was deleted."""
    if version_id is None:
        return False
    runtime = values_row(job.organization_id, version_id)
    if runtime is None:
        return _recorded_row_hidden(version_id)
    return _values_withheld(runtime, job)


def _flat_values(
    secret_set: Any, provider_secrets: Mapping[str, str], errors: str = "strict"
) -> dict[str, str]:
    """A credential set's variables, files (decoded) and provider values, by name."""
    from simulate.services.harness_credentials import encode_credential_file

    return {
        **secret_set.env,
        **{
            alias: (
                one.content.decode("utf-8", errors)
                if alias == "GOOGLE_APPLICATION_CREDENTIALS_JSON"
                else encode_credential_file(alias, one.content)
            )
            for alias, one in secret_set.files.items()
        },
        **provider_secrets,
    }


def _legacy_values(
    environment: HostedHarnessJob, organization: Any, replaced: Iterable[str] = ()
) -> tuple[CredentialSet, dict[str, str]]:
    """The requesting environment's set, resolved from the stored secrets its refs
    name; a legacy side row is shared by environments whose refs may differ. Names in
    ``replaced`` are given new values, so their stored secrets are not read."""
    refs = ((environment.payload or {}).get("agent") or {}).get("secret_refs") or {}
    return _resolve_refs(organization, refs, replaced, environment.workspace)


def _resolve_refs(
    organization: Any,
    refs: Mapping[str, Mapping[str, Any]],
    skipped: Iterable[str],
    workspace: Any = ANY_WORKSPACE,
) -> tuple[CredentialSet, dict[str, str]]:
    """The values the stored secrets these refs name hold, as a set and provider keys;
    names in ``skipped`` are not read."""
    from simulate.services.harness_credentials import staged_file_in_workspace
    from simulate.services.hosted_harness_gateway import resolve_secret_reference

    secret_set = CredentialSet()
    provider_secrets: dict[str, str] = {}
    skipped = set(skipped)
    for alias, ref in sorted(refs.items()):
        if alias in skipped:
            continue
        if not staged_file_in_workspace(ref, workspace):
            # Decided from the ref alone: a file staged in another workspace.
            raise HostedHarnessError(
                "secret_not_found",
                f"platform secret not found for alias {alias}",
                status_code=422,
            )
        try:
            secret_value = resolve_secret_reference(
                organization, alias, ref, workspace=workspace
            )
        except HostedHarnessError as exc:
            if exc.code != "secret_not_found":
                raise
            raise HostedHarnessError(
                "credential_missing",
                f"A stored value for {alias} is missing; enter it again",
                status_code=422,
                details=_missing_details(alias, ref),
            ) from None
        if is_credential_file_ref(ref):
            from simulate.services.harness_credentials import decode_credential_file

            secret_file = decode_credential_file(secret_value)
            if secret_file is not None and secret_file[0] != alias:
                raise HostedHarnessError(
                    "credential_file_invalid",
                    "Credential file alias does not match",
                    status_code=422,
                )
            secret_set.files[alias] = CredentialFile(
                alias=alias,
                content=secret_file[1] if secret_file else secret_value.encode("utf-8"),
            )
        elif alias in hashing.PROVIDER_CREDENTIAL_ALIASES:
            provider_secrets[alias] = secret_value
        else:
            secret_set.env[alias] = secret_value
    return secret_set, provider_secrets


def kept_provider_keys(
    connector: str, source_kind: Any, row: ProviderCredentials | None
) -> set[str]:
    """The provider keys that can be changed but not removed: the ones the version's
    connector reaches its agent with; every one when the version has no code of its
    own, or when its provider row names an agent there."""
    if source_kind not in _RUN_SOURCE_KINDS or (
        row is not None and (row.assistant_id or row.agent_name)
    ):
        return set(hashing.PROVIDER_CREDENTIAL_ALIASES)
    provider = _CONNECTOR_PROVIDERS.get(connector)
    return set(_PROVIDER_ALIASES[provider]) if provider else set()


def version_provider_keys(runtime: HarnessAgentVersionRuntime) -> set[str]:
    """``kept_provider_keys`` of a version, by its side row."""
    connector = str((runtime.agent_payload or {}).get("connector") or "")
    return kept_provider_keys(
        connector, runtime.source_kind, _own_provider_row(runtime.agent_version_id)
    )


def _remove(
    secret_set: CredentialSet,
    provider_secrets: dict[str, str],
    names: Iterable[str],
    kept: set[str],
) -> bool:
    """Take names out of a set, unless they are provider keys the version keeps.
    Returns whether a provider row's key went: the row is copied whole, so its other
    keys are then held by name instead."""
    names = {str(name) for name in names}
    provider = sorted(names & kept)
    if provider:
        raise HostedHarnessError(
            "provider_key_not_removable",
            "A provider key can be changed but not removed: " + ", ".join(provider),
            status_code=422,
            details={"names": provider},
        )
    for name in names:
        secret_set.env.pop(name, None)
        secret_set.files.pop(name, None)
    if not names & set(provider_secrets):
        return False
    for name, secret_value in provider_secrets.items():
        if name not in names:
            secret_set.env[name] = secret_value
    provider_secrets.clear()
    return True


def _drop_moved_endpoint_keys(
    secret_set: CredentialSet,
    parent_payload: Mapping[str, Any],
    payload: Mapping[str, Any],
) -> bool:
    """A chat endpoint's key is kept only for the endpoint it was saved for. A
    version whose ``config.url`` reaches another endpoint (scheme, host and port)
    than its parent's, or names none where the parent named one, starts without
    the parent's; a key given for the version itself is added afterwards."""
    from simulate.services.agent_definition import (
        ENDPOINT_KEY_ENV_NAMES,
        config_endpoint,
        same_endpoint,
    )

    endpoint = config_endpoint(payload)
    parent_endpoint = config_endpoint(parent_payload)
    if not (endpoint or parent_endpoint) or same_endpoint(endpoint, parent_endpoint):
        return False
    for name in ENDPOINT_KEY_ENV_NAMES:
        secret_set.env.pop(name, None)
    return True


def _overlay(
    secret_set: CredentialSet,
    provider_secrets: dict[str, str],
    secret_values: Mapping[str, str] | None,
    secret_files: Iterable[CredentialFile] | None,
) -> None:
    for name, secret_value in (secret_values or {}).items():
        name = str(name)
        if name in hashing.PROVIDER_CREDENTIAL_ALIASES:
            secret_set.env.pop(name, None)
            secret_set.files.pop(name, None)
            provider_secrets[name] = str(secret_value)
            continue
        secret_set.files.pop(name, None)
        secret_set.env[name] = str(secret_value)
    for one in secret_files or ():
        secret_set.env.pop(one.alias, None)
        secret_set.files[one.alias] = one


def _fingerprints(
    organization_id: Any,
    secret_set: CredentialSet,
    provider_secrets: Mapping[str, str],
) -> dict[str, str]:
    found = {
        name: hashing.credential_fingerprint(organization_id, secret_value)
        for name, secret_value in secret_set.env.items()
    }
    found.update(
        {
            alias: hashing.credential_fingerprint(organization_id, one.content)
            for alias, one in secret_set.files.items()
        }
    )
    found.update(
        {
            alias: hashing.credential_fingerprint(organization_id, secret_value)
            for alias, secret_value in provider_secrets.items()
        }
    )
    return dict(sorted(found.items()))


def _family(aliases: Iterable[str], connector: str, current: str | None) -> str | None:
    """The one provider whose keys go to the version's provider row: the connector's,
    else the parent row's, else the first named."""
    named = {
        provider_type
        for provider_type, names in _PROVIDER_ALIASES.items()
        if set(names) & set(aliases)
    }
    for preferred in (_CONNECTOR_PROVIDERS.get(connector), current):
        if preferred in named:
            return preferred
    if named:
        return sorted(named)[0]
    return current or _CONNECTOR_PROVIDERS.get(connector)


def _keep_one_family(
    secret_set: CredentialSet, provider_secrets: dict[str, str], family: str | None
) -> None:
    """Keys of any other provider stay in the blob, by name, instead of being refused."""
    kept = set(_PROVIDER_ALIASES.get(family or "", ()))
    for alias in sorted(set(provider_secrets) - kept):
        secret_set.files.pop(alias, None)
        secret_set.env[alias] = provider_secrets.pop(alias)


def _voice_parent(definition, parent, connector) -> tuple[Source, str] | None:
    """A row type can select the writer, but cannot prove a binding."""
    from simulate.services.agent_definition import CredentialsNeedReentry

    label = connector_provider(connector)
    if connector and logical(label) not in STORAGE:
        return None
    try:
        source = (
            writer_source(
                definition,
                parent.pk,
                workspace=scope_workspace(
                    definition.workspace, definition.organization_id
                ),
            )
            if parent is not None
            else Source(definition, None, None)
        )
    except CredentialsNeedReentry as error:
        raise HostedHarnessError(
            "credentials_need_reentry", error.message, status_code=422
        ) from error
    if not connector:
        # Agents-page manual and credential changes may have no runtime payload.
        # A provider outside voice storage (say "others") keeps today's path even
        # with a provider row; the row type names the writer only when neither
        # the version nor the agent names a provider.
        label = source.snapshot.get("provider") or definition.provider or ""
        if not label and source.row is not None:
            label = source.row.provider_type
    else:
        # The connector names the logical provider; the parent's own label for it
        # (livekit_bridge) is kept, as call preparation reads it from the snapshot.
        held = str(source.snapshot.get("provider") or "")
        if held and logical(held) == logical(label):
            label = held
    return (source, label) if logical(label) in STORAGE else None


def _voice_version_plan(source, label, config, supplied, *, explicit_provider):
    """Only freshly authored aliases are overrides. Parent keys are never inputs."""
    from simulate.services.agent_definition import CredentialsNeedReentry

    provider = logical(label)
    values = {"provider": label} if explicit_provider else {}
    if provider == "livekit":
        for name, alias in (
            ("livekit_api_key", "LIVEKIT_API_KEY"),
            ("livekit_api_secret", "LIVEKIT_API_SECRET"),
            ("livekit_url", "LIVEKIT_URL"),
        ):
            if alias in supplied:
                values[name] = supplied[alias]
        # The server comes only from a supplied LIVEKIT_URL value, as before; a URL
        # in the agent's config is not a credential and is never stored as one.
        if "agent_name" in config:
            values["livekit_agent_name"] = config["agent_name"]
    else:
        alias = _PROVIDER_ALIASES[STORAGE[provider]][0]
        if alias in supplied:
            values["api_key"] = supplied[alias]
        if "assistant_id" in config or "agent_id" in config:
            values["assistant_id"] = target_identity({"config": config})[0]
    data = ProviderCredentialsInput.from_request(values, values, label)
    try:
        plan = plan_write(source, data, copying=True, keep_unstamped=True)
    except CredentialsNeedReentry as error:
        raise HostedHarnessError(
            "credentials_need_reentry", error.message, status_code=422
        ) from error
    if plan.provider != provider:
        raise HostedHarnessError(
            "credentials_need_reentry",
            "Re-enter the provider credentials",
            status_code=422,
        )
    return plan


def _key_fields(provider_type: Any) -> tuple[tuple[str, str | None], ...]:
    """The key fields of a provider row of ``provider_type``, each with the name it
    is typed under (None where no form types it)."""
    if provider_type == ProviderType.LIVEKIT:
        return (
            ("api_key", "LIVEKIT_API_KEY"),
            ("api_secret", "LIVEKIT_API_SECRET"),
            ("server_url", "LIVEKIT_URL"),
        )
    aliases = _PROVIDER_ALIASES.get(provider_type)
    alias = aliases[0] if aliases else None
    return (("api_key", alias), ("api_secret", None))


def _without_parent_keys(plan: Any, supplied: Mapping[str, str]) -> None:
    """Leave out of a voice copy every key its parent's row lent it: a field whose
    alias was not typed afresh is left blank, and the row is then no binding. A value
    sent masked or as a stored (``enc::``) value stands for the parent's key, so it
    counts as not typed (``_fresh``)."""
    if not plan.row_values:
        return
    left_out = False
    for name, alias in _key_fields(plan.row_values.get("provider_type")):
        # Stripped first, as the voice writer reads it: a padded mask is a mask.
        sent = str(supplied.get(alias) or "").strip() if alias is not None else ""
        if plan.row_values.get(name) and not _fresh(sent):
            plan.row_values[name] = ""
            left_out = True
    if left_out:
        plan.stamp = False


_PROVIDER_NAMES = frozenset(
    name for names in _PROVIDER_ALIASES.values() for name in names
)


def _refuse_values_of_a_recorded_parent(
    runtime: HarnessAgentVersionRuntime,
    secret_values: Mapping[str, str] | None,
    *,
    every_key: bool,
    removed: Iterable[str] = (),
) -> None:
    """Refuse a version made from ``runtime``, a row recorded at build time, with a
    provider value that is not typed afresh: a mask (generic or per key) or a stored
    ``enc::`` value stands for the key it hides, which here is the recorded row's,
    and no version made from that row may hold it (``_fresh`` decides, as the voice
    writer does). A change of the agent itself into a provider or voice version
    (``every_key``) must also type every provider key the recorded row holds but
    the names it removes (``removed``), so it never makes a version without them.

    422 ``credentials_need_reentry`` with names only, as any other refused copy of a
    stored key; the parent's row is never read for it. A value is stripped first, as
    the voice writer strips it before deciding, so a padded mask is still a mask."""
    supplied = {
        str(name): str(value or "").strip()
        for name, value in (secret_values or {}).items()
    }
    stale = {
        name
        for name, value in supplied.items()
        if name in _PROVIDER_NAMES and value and not _fresh(value)
    }
    held = set(runtime.credential_fingerprints or {}) & _PROVIDER_NAMES
    untyped = (
        {
            name
            for name in held - {str(one) for one in removed}
            if not _fresh(supplied.get(name, ""))
        }
        if every_key
        else set()
    )
    if not stale and not untyped:
        return
    logger.info(
        "harness_recorded_parent_values_refused runtime=%s stale=%s untyped=%s",
        runtime.id,
        ",".join(sorted(stale)),
        ",".join(sorted(untyped)),
    )
    raise HostedHarnessError(
        "credentials_need_reentry",
        "Re-enter the provider credentials",
        status_code=422,
        details={"names": sorted(stale | untyped)},
    )


def _recorded_version(version_id: Any) -> bool:
    """Whether a version's side row was recorded at build time, live or deleted."""
    if version_id is None:
        return False
    return recorded_at_build(_side_row(version_id)) or _recorded_row_hidden(version_id)


def _recorded_row_owner(row: ProviderCredentials | None) -> Any:
    """The side row recorded at build time (live or deleted) of the version that owns
    provider row ``row``; None when it has none. Names only: its set is not loaded."""
    if row is None or not row.agent_version_id:
        return None
    return _hidden_recorded_row(row.agent_version_id)


def withhold_recorded_source_keys(
    plan: Any, source: Any, data: ProviderCredentialsInput
) -> None:
    """Hold a copy made on the older new-version form to ``create_agent_version``'s
    rule (``_refuse_values_of_a_recorded_parent``): a version whose side row was
    recorded at build time (live or deleted) lends the copy no key, and the copy is
    never saved without one. ``plan`` is ``plan_write``'s copy of ``source``. The
    owner of the row it copies counts, not only the selected version: a row 0076 left
    linked to the agent may belong to another, recorded version.

    Refused (``CredentialsNeedReentry``, naming the keys to type) when a key field
    the plan would keep from that row, or that the row the copy reads holds, is not
    typed afresh in ``data``: an omitted value, a mask or a stored (``enc::``) value
    all count as not typed (``_fresh``). That includes a copy ``plan_write`` leaves
    empty because the row is not proven, which would otherwise be made without the
    row's key. A request that types every such key, or a row that holds none, makes
    the copy as before. Nothing is decrypted here: the refusal names fields only,
    and the transaction saves nothing."""
    from simulate.services.agent_definition import CredentialsNeedReentry

    version_id = getattr(source.version, "pk", None)
    if not (
        _recorded_version(version_id)
        or _recorded_row_owner(source.row) is not None
        or _recorded_row_owner(plan.legacy_base) is not None
    ):
        return
    key = str(data.api_key or "").strip()
    supplied = {
        "LIVEKIT_URL": str(data.livekit_url or "").strip(),
        "LIVEKIT_API_KEY": str(data.livekit_api_key or "").strip(),
        "LIVEKIT_API_SECRET": str(data.livekit_api_secret or "").strip(),
        **{
            aliases[0]: key
            for family, aliases in _PROVIDER_ALIASES.items()
            if family != ProviderType.LIVEKIT
        },
    }
    planned = plan.row_values or {}
    row = source.row
    provider_type = planned.get("provider_type") or getattr(row, "provider_type", None)
    if provider_type not in _PROVIDER_ALIASES:
        return
    read = row if row is not None and row.provider_type == provider_type else None
    untyped = set()
    for name, alias in _key_fields(provider_type):
        sent = supplied.get(alias, "") if alias is not None else ""
        if alias is None or _fresh(sent):
            continue
        # Kept from the recorded row, or held by the row the copy reads: a copy the
        # plan leaves empty (an unproven row) would otherwise be made without it.
        if planned.get(name) or getattr(read, name, ""):
            untyped.add(alias)
    if untyped:
        logger.info(
            "harness_recorded_source_keys_refused version=%s names=%s",
            version_id,
            ",".join(sorted(untyped)),
        )
        raise CredentialsNeedReentry(
            "Re-enter the provider credentials",
            "credentials_need_reentry",
            details={"names": sorted(untyped)},
        )
    # Only a field no form types (a Vapi row's secret) is left to blank here.
    _without_parent_keys(plan, supplied)


def _store_provider_credentials(
    version: AgentVersion,
    template: ProviderCredentials | None,
    provider_secrets: Mapping[str, str],
    family: str | None,
    *,
    keep_keys: bool,
) -> None:
    """Non-voice connectors store named environment variables, not voice bindings."""
    from simulate.services.agent_definition import (
        CredentialsNeedReentry,
        refuse_moved_secrets,
    )

    if template is not None:
        row = ProviderCredentials(
            agent_version=version,
            provider_type=template.provider_type,
            api_key=template.api_key if keep_keys else "",
            api_secret=template.api_secret if keep_keys else "",
            assistant_id=template.assistant_id,
            server_url=template.server_url if keep_keys else "",
            agent_name=template.agent_name,
            config_json=copy.deepcopy(template.config_json),
            max_concurrency=template.max_concurrency,
        )
    elif provider_secrets:
        row = ProviderCredentials(
            agent_version=version, provider_type=family or ProviderType.VAPI
        )
    else:
        return
    if provider_secrets:
        family = family or row.provider_type
        if family == ProviderType.LIVEKIT:
            key = provider_secrets.get("LIVEKIT_API_KEY", "")
            secret = provider_secrets.get("LIVEKIT_API_SECRET", "")
            server = provider_secrets.get("LIVEKIT_URL", "")
            try:
                refuse_moved_secrets(
                    stored_url=row.server_url,
                    new_url=server,
                    api_key=key,
                    api_secret=secret,
                )
            except CredentialsNeedReentry as error:
                raise HostedHarnessError(
                    "credentials_need_reentry", error.message, status_code=422
                ) from error
            row.api_key, row.api_secret, row.server_url = key, secret, server
        else:
            row.api_key = provider_secrets.get(_PROVIDER_ALIASES[family][0], "")
            row.api_secret, row.server_url = "", ""
        row.provider_type = family
    row.save()


def _url_edited_in_place(
    parent: AgentVersion | None, base: Mapping[str, Any], payload: Mapping[str, Any]
) -> str:
    """The endpoint URL ``parent`` is reached at when an older edit wrote it on its
    snapshot alone, beside the key on its row: a version that leaves the endpoint as
    it is keeps both, so the key never reaches the URL in ``config``."""
    from simulate.services.agent_definition import config_endpoint
    from simulate.services.harness_releases import HTTP_CHAT_CONNECTORS

    url = str(
        (getattr(parent, "configuration_snapshot", None) or {}).get("websocket_url")
        or ""
    ).strip()
    stored = config_endpoint(base)
    if payload.get("connector") not in HTTP_CHAT_CONNECTORS or url == stored:
        return ""
    return url if stored and config_endpoint(payload) == stored else ""


def store_endpoint_key(version: AgentVersion, name: str, key: str) -> None:
    row = _own_provider_row(version.id) or ProviderCredentials(
        agent_version=version,
        provider_type=ProviderType.VAPI,
        max_concurrency=settings.DEFAULT_LIVEKIT_MAX_CONCURRENCY,
    )
    row.api_key = key
    row.save()
    runtime = _side_row(version.id, blob=True)
    secret_set = credential_set(runtime)
    if key:
        secret_set.env[name] = key
    else:
        secret_set.env.pop(name, None)
    fingerprints = _fingerprints(version.organization_id, secret_set, {})
    runtime.credential_blob = _encode(secret_set)
    runtime.credential_fingerprints = fingerprints
    runtime.credential_set_hash = hashing.credential_set_hash(fingerprints)
    runtime.save(
        update_fields=[
            "credential_blob",
            "credential_fingerprints",
            "credential_set_hash",
            "updated_at",
        ]
    )


# --- create -------------------------------------------------------------------------


def _default_id(environment: HostedHarnessJob) -> str | None:
    return str(environment.agent_version_id) if environment.agent_version_id else None


def legacy_side_row(
    environment: HostedHarnessJob,
    version: AgentVersion,
    trigger: str = Trigger.BACKFILL,
) -> HarnessAgentVersionRuntime:
    """The version's side row; one without is given a legacy row like the backfill's,
    built from ``environment``'s payload."""
    from simulate.services.harness_versioning.backfill import (
        default_models,
        side_row_plan,
    )

    existing, runtime = side_row_plan(default_models(), environment, version)
    if existing is not None:
        return existing
    runtime.trigger = trigger
    try:
        with transaction.atomic():
            runtime.save()
    except IntegrityError:
        # Another build of this agent saved the version's side row first.
        existing = HarnessAgentVersionRuntime._base_manager.filter(
            agent_version_id=version.id
        ).first()
        if existing is None:
            raise
        return existing
    return runtime


def _facts(
    source_kind: str,
    source: Mapping[str, Any],
    prompt_hash: str | None,
    fingerprints: Mapping[str, str],
) -> dict[str, Any]:
    return {
        "source": {"kind": source_kind, **source},
        "prompt_hash": prompt_hash,
        "credential_fingerprints": dict(fingerprints),
    }


def _changed_settings(
    previous_payload: Mapping[str, Any] | None,
    current_payload: Mapping[str, Any] | None,
    *,
    diff: Mapping[str, Any] | None = None,
) -> tuple[str, ...]:
    """Non-secret HTTP chat endpoint settings that changed between parent and child payloads."""
    from simulate.services.harness_releases import HTTP_CHAT_CONNECTORS

    previous = previous_payload or {}
    current = current_payload or {}
    connector = str(current.get("connector") or previous.get("connector") or "")
    if connector not in HTTP_CHAT_CONNECTORS:
        return ()
    prev_cfg = previous.get("config")
    curr_cfg = current.get("config")
    prev_cfg = prev_cfg if isinstance(prev_cfg, Mapping) else {}
    curr_cfg = curr_cfg if isinstance(curr_cfg, Mapping) else {}
    source_changed = bool((diff or {}).get("source"))
    labels: list[str] = []
    if prev_cfg.get("url") != curr_cfg.get("url"):
        labels.append("endpoint URL")
    if prev_cfg.get("model") != curr_cfg.get("model"):
        labels.append("model")
    if not source_changed:
        ignored = {"url", "model", "target_system_prompt"}
        other_keys = (set(prev_cfg) | set(curr_cfg)) - ignored
        other_changed = any(
            prev_cfg.get(key) != curr_cfg.get(key) for key in other_keys
        ) or any(
            previous.get(key) != current.get(key)
            for key in ("call_direction", "target_speaks_first", "mode", "connector")
        )
        if other_changed:
            labels.append("settings")
    return tuple(labels)


def _summary(
    diff: Mapping[str, Any] | None,
    *,
    settings_changed: Sequence[str] = (),
) -> str:
    if not diff:
        return "First version"
    variables = diff.get("variables") or {}
    parts = [
        "source changed" if diff.get("source") else None,
        "prompt changed" if diff.get("prompt") else None,
        *(f"{label} changed" for label in settings_changed),
        *(
            diffs._count("variable", "variables", verb, variables.get(verb))
            for verb in ("added", "removed", "changed")
        ),
    ]
    text = ", ".join(part for part in parts if part)
    return (text[:1].upper() + text[1:]) if text else "No change"


def _prompt_hash(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def next_version_number(definition_id: Any) -> int:
    """Numbered over every row, soft-deleted or in any workspace; call under the
    definition's lock."""
    top = AgentVersion._base_manager.filter(
        agent_definition_id=definition_id
    ).aggregate(top=Max("version_number"))["top"]
    return (top or 0) + 1


def _runtime_hash(runtime: HarnessAgentVersionRuntime, *, after: Any = None) -> str:
    """A side row's version identity; with ``after`` that of a version which repeats
    that one's content.

    How the source is reached counts too, never the bundle key: a version is never
    shared by environments reaching it through other installations.
    """
    from simulate.services.canonical_json import canonical_digest
    from simulate.services.harness_versioning.assembly import runtime_identity

    skills_digest = (runtime.agent_payload or {}).get("library_skills_digest")
    return canonical_digest(
        {
            "agent": hashing.agent_hash(runtime_identity(runtime)),
            "source_access": (runtime.agent_payload or {}).get("source_access"),
            **({"library_skills_digest": skills_digest} if skills_digest else {}),
            **({"after": str(after)} if after else {}),
        }
    )


def _match(
    runtime: HarnessAgentVersionRuntime,
    parent: AgentVersion | None,
    *,
    values: bool,
    force_new: bool = False,
) -> HarnessAgentVersionRuntime | None:
    """The live version that stands for ``runtime``'s content: production where it has
    it, else the newest one. A ``values`` change takes only what an earlier click made:
    from the version it was made from, never production itself and asked for by no
    environment.
    Where none is taken ``runtime`` is left with an identity of its own."""
    # Locked, so a check finishing meanwhile waits and then sees this request.
    live = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=runtime.agent_definition_id
        )
        .exclude(preflight_status__in=_NOT_DEDUPED)
        .select_related("agent_version")
        .select_for_update(of=("self",))
        .defer("credential_blob")
    )
    production = production_of(runtime.agent_definition_id)
    own = live.exclude(preflight_status=Status.LEGACY)
    today = own.filter(agent_version=production or parent).first()
    if today is not None and recorded_at_build(today):
        # Recorded by a build only: the agent's changes see no record there.
        today = None
    if not force_new and today is not None and _runtime_hash(today) == runtime.hash:
        return today
    if parent is None or getattr(today, "agent_version_id", None) == parent.id:
        made_from = getattr(today, "id", None)
    else:
        parent_row = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=parent)
            .defer("credential_blob")
            .first()
        )
        made_from = (
            None
            if parent_row is None or recorded_at_build(parent_row)
            else parent_row.id
        )
    every = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=runtime.agent_definition_id
        )
        .defer("credential_blob")
        .order_by("-agent_version__version_number")
    )
    found = None
    after = runtime.hash
    met: set[Any] = set()
    while match := (
        live.filter(hash=after).first() or every.filter(hash=after).first()
    ):
        if match.agent_version_id in met:
            raise RuntimeError("an agent version's identity repeats")
        met.add(match.agent_version_id)
        after = _runtime_hash(runtime, after=match.agent_version_id)
        if match.preflight_status in _NOT_DEDUPED:
            # Set aside: never taken, and it does not hide a newer one.
            continue
        stored = match.agent_payload or {}
        if not force_new and (
            not values
            or (
                match.parent_id == made_from
                and match.agent_version.status == AgentVersion.StatusChoices.DRAFT
                and not stored.get("requested_by_environments")
                and not stored.get("created_for_environment")
            )
        ):
            found = match
        runtime.hash = after
    return found


def uploaded_fingerprint(organization_id: Any, source: Mapping[str, Any]) -> str | None:
    """The fingerprint of the upload ``source`` names; None for any other source. Asked
    of storage, so never inside a transaction or under a lock."""
    from simulate.services.hosted_harness_gateway import stored_upload_fingerprint

    if source.get("kind") != "archive" or not source.get("archive_artifact_id"):
        return None
    return stored_upload_fingerprint(organization_id, source["archive_artifact_id"])


def create_agent_version(
    definition: AgentDefinition,
    *,
    parent: AgentVersion | None,
    env: HostedHarnessJob | None,
    source: Mapping[str, Any] | None = None,
    prompt: str | None = None,
    agent_payload: Mapping[str, Any] | None = None,
    secret_values: Mapping[str, str] | None = None,
    secret_files: Iterable[CredentialFile] | None = None,
    remove_names: Iterable[str] = (),
    trigger: str,
    user: Any = None,
    activate: bool = True,
    explicit_reuse: bool = True,
    source_fingerprint: str | None = None,
    library_skills: Mapping[uuid.UUID, Mapping[str, str]] | None = None,
    commit_message_override: str | None = None,
    force_new: bool = False,
    copy_parent_preflight: bool = False,
    raise_on_promotion_error: bool = False,
    required_names: Iterable[str] | None = None,
    required_choices: Iterable[Iterable[str]] | None = None,
) -> AgentVersion:
    """The next agent version of ``definition``, asked for by environment ``env``, as a
    draft whose preflight is queued.

    The credential set starts from the parent's (for a legacy parent, from ``env``'s own
    refs), loses ``remove_names`` and takes the given values and files on top;
    provider keys go to the version's own provider row. A live version with the same identity is returned
    instead of a new one: made ``env``'s default when its check already passed, else
    its check is queued.
    Without ``env`` the version is the connected agent's own: no environment asked
    for it, a parent without a side row contributes only its prompt, and a pass makes
    it the agent's production version, which the environments following production
    then move to (``activate_agent_version``).
    Without ``activate`` nothing is queued or made a default: the caller checks it.
    Without ``explicit_reuse`` (a change found in the background) a reused version
    moves the default as a background activation does, never by hand.
    ``source_fingerprint`` is ``uploaded_fingerprint`` of ``source``, read by the caller
    before its transaction; a version that keeps its parent's source keeps its value.
    """
    from simulate.services.agent_skills import (
        canonical_bindings_digest,
        version_bindings_map,
        write_version_skills,
    )
    from simulate.services.harness_versioning.assembly import legacy_runtime
    from simulate.services.harness_versioning.backfill import (
        effective_runtime,
        legacy_source,
        source_access,
    )
    from simulate.services.hosted_runner import TARGET_API_KEY_ENV

    secret_files = list(secret_files or ())
    remove_names = list(remove_names)
    replaced = {str(name) for name in secret_values or {}} | {
        one.alias for one in secret_files
    }
    reused = None
    unchanged = False
    should_promote_skills = False
    with transaction.atomic():
        definition = AgentDefinition.no_workspace_objects.select_for_update().get(
            id=definition.id
        )
        # Every route that makes or reuses a version of an agent comes through
        # here, and the Agents list orders by this. Rolled back with the rest if
        # the version is refused.
        _touch_agent(definition.id)
        organization = definition.organization
        if parent is not None and parent.agent_definition_id != definition.id:
            raise HostedHarnessError(
                "agent_parent_invalid",
                "the parent version belongs to another agent",
                status_code=422,
            )
        parent_runtime = _side_row(parent.id, blob=True) if parent else None
        # The parent's row recorded at build time; a deleted one still counts, as it
        # does for ``version_values_for``, so the rule does not rest on the row.
        recorded = parent_runtime if recorded_at_build(parent_runtime) else None
        if recorded is None and parent is not None and parent_runtime is None:
            recorded = _hidden_recorded_row(parent.id)
        # A row recorded at build time lends no value to a version made from it,
        # whoever asks for it: the child holds only what is typed for it.
        values_withheld = _values_withheld(recorded, None)
        # It stands for the build made from it alone (``lent_side_row``): another
        # environment pinned to the version before the record makes its version from
        # its own agent and refs, as it did then.
        lent_away = (
            env is not None and values_withheld and not built_from(env, recorded)
        )
        if values_withheld and recorded is not None:
            # Before any plan reads the parent's row: a mask must not stand for its
            # key, and a change of the agent into a provider or voice version never
            # makes one without its keys. Without ``env`` the recorded row is no
            # parent, so a code version is told by its own source alone.
            code_source = (source or {}).get("kind") in {"github", "archive", "remote"}
            _refuse_values_of_a_recorded_parent(
                recorded,
                secret_values,
                every_key=env is None and not code_source,
                removed=remove_names,
            )
        if recorded is not None and (env is None or lent_away):
            # Recorded by a build only: a change of the agent starts from it as from a
            # version with no record, as it did before the build.
            parent_runtime = None
        # The environment's own facts stand for a recorded parent: never saved, as
        # the version keeps its one row (``effective_runtime`` of no row).
        own_facts = env is not None and recorded is not None and parent_runtime is None
        if parent is not None and parent_runtime is None and env is not None:
            # Not an empty agent: the environment it is pinned to runs its own.
            if env.agent_version_id != parent.id:
                raise _agent_versions_unavailable()
            parent_runtime = (
                effective_runtime(env, None, version=parent)
                if own_facts
                else legacy_side_row(env, parent)
            )
        parent_facts = effective_runtime(env, parent_runtime)
        base = dict(parent_facts.agent_payload or {}) if parent_facts else {}
        base.pop("no_code_changes_from", None)
        parent_payload = base
        payload = copy.deepcopy(dict(agent_payload) if agent_payload else base)
        connector = str(payload.get("connector") or "")
        if env is not None and not scope_matches(
            definition, env.organization_id, env.workspace
        ):
            raise HostedHarnessError(
                "agent_parent_invalid", "Invalid agent scope", status_code=422
            )
        if parent is not None and not scope_matches(
            parent,
            organization.pk,
            scope_workspace(definition.workspace, organization.pk),
        ):
            raise HostedHarnessError(
                "agent_parent_invalid", "Invalid version scope", status_code=422
            )
        legacy_parent = parent_runtime is not None and legacy_runtime(parent_runtime)
        if legacy_parent and env is None:
            raise _agent_versions_unavailable()
        voice_plan = None
        # A new agent's first version reached through a voice connector (LiveKit,
        # Vapi, Retell) keeps that provider's keys and names through the voice plan,
        # even when its code comes from a repository or an upload. Later versions
        # and remote targets keep the code path.
        built_kind = (source or {}).get("kind")
        voice_first_version = (
            parent is None
            and built_kind in {"github", "archive"}
            and bool(connector)
            and logical(connector_provider(connector)) in STORAGE
        )
        is_code = (
            built_kind in {"github", "archive", "remote"} and not voice_first_version
        ) or (
            not source
            and getattr(parent_facts, "source_kind", None) in {"github", "archive"}
        )
        # A legacy parent's description may be another environment's prompt.
        own_prompt = prompt or (
            configured_prompt(env.payload) if legacy_parent and env is not None else ""
        )
        description = own_prompt or (parent.description if parent else "") or ""
        # A new LiveKit or phone agent's first version is checked before credentials
        # or deduplication. Missing mode on a connected configured agent predates
        # explicit modes; a LiveKit transport on a code agent is not itself a
        # connected agent. A later version of an existing agent is saved as it is,
        # and refused when a build or reading of it is asked for.
        if (
            parent is None
            and connector in CONFIGURED_CONNECTORS
            and env is None
            and not is_code
            and built_kind not in {"github", "archive", "remote"}
            and not payload.get("mode")
        ):
            payload["mode"] = "connect_only"
        if (
            parent is None
            and connector in CONFIGURED_CONNECTORS
            and payload.get("mode") == "connect_only"
        ):
            if prompt is None:
                description = description or definition.description or ""
            config = payload.get("config") or {}
            if trigger == Trigger.PROMPT and prompt is not None:
                payload["config"] = {**config, "target_system_prompt": prompt}
            payload = complete_connection(
                payload,
                version=None,
                source=getattr(parent_facts, "source", None) or {},
                description=description if prompt is None else prompt,
                inherit_name=False,
            )
        voice = None if is_code else _voice_parent(definition, parent, connector)
        voice_family = None
        unbound_row: ProviderCredentials | None = None
        chat_row: ProviderCredentials | None = None
        if voice is not None:
            source_tuple, provider_label = voice
            voice_family = STORAGE[logical(provider_label)]
            supplied = dict(secret_values or {})
            if lent_away and recorded is not None:
                # An environment the recorded row is not lent to has none of its
                # keys, so a voice version made for it would hold none: refused,
                # naming the keys to type, rather than made without them.
                _refuse_values_of_a_recorded_parent(
                    recorded, secret_values, every_key=True, removed=remove_names
                )
            # The row the plan reads may be owned by a version other than the parent
            # (0076 left it linked to the agent too). Recorded at build time, live or
            # deleted, it lends this version nothing either: a mask is refused before
            # the plan reads that row, and no key of it is kept or read.
            copied_recorded = _recorded_row_owner(source_tuple.row)
            if copied_recorded is not None and not values_withheld:
                _refuse_values_of_a_recorded_parent(
                    copied_recorded, secret_values, every_key=False
                )
            if legacy_parent and env is not None:
                if parent is None or env.agent_version_id != parent.id:
                    raise _agent_versions_unavailable()
                # Environment-only legacy secrets have no version owner. A new
                # version can use its actual parent row or a freshly supplied set.
                aliases = set(_PROVIDER_ALIASES[voice_family])
                refs = ((env.payload or {}).get("agent") or {}).get("secret_refs") or {}
                missing = (set(refs) & aliases) - supplied.keys()
                if missing and not isinstance(source_tuple.provenance(), tuple):
                    raise HostedHarnessError(
                        "credentials_need_reentry",
                        "Re-enter the provider credentials",
                        status_code=422,
                    )
            voice_plan = _voice_version_plan(
                source_tuple,
                provider_label,
                payload.get("config") or {},
                supplied,
                explicit_provider=bool(connector),
            )
            if copied_recorded is None:
                copied_recorded = _recorded_row_owner(voice_plan.legacy_base)
            if values_withheld or copied_recorded is not None:
                _without_parent_keys(voice_plan, supplied)
            proven_parent = isinstance(source_tuple.provenance(), tuple)
            # With re-entry off, the parent's own unstamped key is carried as
            # before, so its fingerprint is the parent's too.
            parent_row = source_tuple.row if proven_parent else voice_plan.legacy_base
            if copied_recorded is not None and not values_withheld:
                # Neither its keys nor their fingerprints: the row is never read. (A
                # recorded parent's own row is already read for nothing below.)
                parent_row = None
            if parent_row:
                parent_aliases = _PROVIDER_ALIASES.get(parent_row.provider_type, ())
                if set(parent_aliases).issubset(replaced) or (
                    voice_family is not None
                    and parent_row.provider_type != voice_family
                ):
                    # Fully retyped values or a cross-platform move need no
                    # decryption of the old tuple and must not copy it forward.
                    parent_row = None
        else:
            parent_row = _own_provider_row(getattr(parent, "id", None))
            if parent_row is not None and _row_voice_provider(parent_row) is None:
                unbound_row = parent_row
                if _is_unbound_chat_endpoint_row(parent_row):
                    chat_row = parent_row
        replaced_names: set[str] = set()
        if values_withheld and not lent_away:
            # Nothing of the recorded row is read: neither its set nor its keys.
            secret_set, provider_secrets = CredentialSet(), {}
        elif parent_runtime is None:
            secret_set, provider_secrets = CredentialSet(), _row_values(parent_row)
            if chat_row is not None:
                secret_set.env.update(_row_values(chat_row, allow_chat_endpoint=True))
                if agent_payload:
                    parent_url = _row_snapshot(chat_row).get("websocket_url")
                    parent_payload = {
                        "config": {"url": parent_url or definition.websocket_url}
                    }
        elif legacy_parent and env is not None:
            skipped = replaced
            if voice_family is not None:
                skipped = replaced | set(_PROVIDER_ALIASES[voice_family])
            # Lent away, the environment's own refs alone: the recorded version's
            # keys are never read for it.
            secret_set, provider_secrets = _legacy_values(env, organization, skipped)
            if voice_plan is not None and not values_withheld:
                provider_secrets.update(_row_values(parent_row))
            replaced_names = replaced & set(
                ((env.payload or {}).get("agent") or {}).get("secret_refs") or {}
            )
        else:
            secret_set = credential_set(parent_runtime)
            provider_secrets = _row_values(parent_row)
        parent_fingerprints = _fingerprints(
            organization.id, secret_set, provider_secrets
        )
        # Not read, but replaced: a change, not an addition.
        parent_fingerprints.update(dict.fromkeys(replaced_names, "unread"))

        if agent_payload and base.get("definition_owner"):
            # Who owns the agent is the agent's, whatever the version's settings.
            payload["definition_owner"] = base["definition_owner"]
        for name in _OWN_PAYLOAD_KEYS:
            payload.pop(name, None)
        kept_keys = kept_provider_keys(
            connector, getattr(parent_facts, "source_kind", None), parent_row
        )
        if _remove(secret_set, provider_secrets, remove_names, kept_keys):
            parent_row = None
        moved = _drop_moved_endpoint_keys(secret_set, parent_payload, payload)
        named = set(secret_set.env)
        _overlay(secret_set, provider_secrets, secret_values, secret_files)
        if chat_row is not None and (
            moved or TARGET_API_KEY_ENV in {*replaced, *remove_names}
        ):
            chat_row.api_key = secret_set.env.get(TARGET_API_KEY_ENV, "")
        family = voice_family or _family(
            provider_secrets, connector, getattr(parent_row, "provider_type", None)
        )
        if unbound_row is not None or (
            voice_family is None
            and family == ProviderType.VAPI
            and logical(definition.provider) in _UNNAMED_KEY_LABELS
            and (parent_row is None or not _is_phone_agent_without_a_key(parent_row))
        ):
            family = None
        if (
            parent_row is None
            and not kept_keys
            and family
            and named & set(_PROVIDER_ALIASES[ProviderType(family)])
        ):
            # With no provider row, this provider's keys are already held by name.
            family = None
        _keep_one_family(secret_set, provider_secrets, family)
        secret_blob = _encode(secret_set)
        fingerprints = _fingerprints(organization.id, secret_set, provider_secrets)

        parent_kind = getattr(parent_facts, "source_kind", None)
        parent_source = getattr(parent_facts, "source", None) or {}
        if source is not None or parent_runtime is None:
            source_kind, source_facts = legacy_source(
                {"source": dict(source or {}), "agent": payload}
            )
            fingerprint = source_fingerprint
        else:
            source_kind, source_facts = parent_kind, copy.deepcopy(parent_source)
            fingerprint = parent_facts.source_fingerprint
        if voice_plan is not None and not connector:
            # Include the planned destination in deduplication even when no
            # connector payload supplied it. Old unbound drafts must not match.
            # A plan that keeps an unstamped copy as is names no new identity.
            planned = voice_plan.identity_fields
            source_facts.update(
                provider=planned.get("provider"),
                assistant_id=voice_plan.assistant,
            )
            if voice_plan.provider == "livekit":
                source_facts["agent_name"] = planned.get("livekit_agent_name", "")
        # Visibility and installation, outside the identity: a private clone needs
        # them. A row backfilled without them takes the environment's.
        access = (
            source_access({"source": source})
            if source is not None
            else base.get("source_access")
            or source_access((env.payload if env is not None else None) or {})
        )
        payload["source_access"] = copy.deepcopy(access)
        asking = env is not None and activate
        # A version checked by its caller (a rerun's) is never made a default by it.
        payload["requested_by_environments"] = (
            [str(env.id)] if asking and env is not None else []
        )
        # Each asking environment's default then: a later move of it is not undone.
        payload["requested_defaults"] = (
            {str(env.id): _default_id(env)} if asking and env is not None else {}
        )
        requested_at = timezone.now()
        payload["requested_at"] = (
            {str(env.id): requested_at.isoformat()}
            if asking and env is not None
            else {}
        )
        if env is not None:
            payload["created_for_environment"] = str(env.id)
        else:
            payload.setdefault("definition_owner", CONNECTED_OWNER)
        if parent is not None and description and not own_prompt:
            payload["prompt_from_parent"] = True
        prompt_hash = (
            parent_runtime.prompt_hash
            if not prompt and parent_runtime is not None
            else _prompt_hash(description)
        )
        names = secret_set.names()
        if parent_runtime is not None and (
            getattr(parent_runtime, "required_variable_names", None) is not None
            or getattr(parent_runtime, "required_variable_choices", None)
        ):
            payload[REQUIRED_NAMES_FROM_PARENT] = True
        seeded = (
            sorted({str(name) for name in required_names})
            if parent_runtime is None and required_names
            else None
        )
        seeded_choices = (
            user_env_choices(required_choices or (), seeded or ()) or None
            if parent_runtime is None
            else None
        )
        if seeded or seeded_choices:
            payload[REQUIRED_NAMES_FROM_PARENT] = False
        resolved_skills = (
            {k: dict(v) for k, v in library_skills.items()}
            if library_skills is not None
            else version_bindings_map(parent, exclude_deleted=True)
        )
        skills_digest = canonical_bindings_digest(resolved_skills)
        if skills_digest:
            payload["library_skills_digest"] = skills_digest
        else:
            payload.pop("library_skills_digest", None)
        inherit_preflight = (
            (trigger == Trigger.SKILLS or copy_parent_preflight)
            and parent_runtime is not None
            and parent_runtime.preflight_status in (Status.PASSED, Status.LEGACY)
        )
        inherited_report = (
            copy.deepcopy(parent_runtime.preflight_report)
            if inherit_preflight and parent_runtime is not None
            else None
        )
        if inherited_report:
            from simulate.services.ready_agent_reading import NOTE

            # Preparation belongs to one version; its completion never updates a child.
            inherited_report.pop(NOTE, None)
        runtime = HarnessAgentVersionRuntime(
            agent_definition=definition,
            organization=organization,
            workspace_id=definition.workspace_id,
            prompt_hash=prompt_hash,
            source_kind=source_kind,
            source=source_facts,
            source_fingerprint=fingerprint,
            agent_payload=payload,
            credential_set_hash=hashing.credential_set_hash(fingerprints),
            credential_fingerprints=fingerprints,
            credential_names_hash=hashing.credential_names_hash(names),
            credential_names=names,
            required_variable_names=(
                copy.deepcopy(getattr(parent_runtime, "required_variable_names", None))
                if parent_runtime is not None
                else seeded
            ),
            required_variable_choices=(
                copy.deepcopy(parent_runtime.required_variable_choices)
                if parent_runtime is not None
                else seeded_choices
            ),
            preflight_status=(
                parent_runtime.preflight_status
                if inherit_preflight and parent_runtime is not None
                else Status.PENDING
            ),
            preflight_report=inherited_report,
            preflighted_at=(
                parent_runtime.preflighted_at
                if inherit_preflight and parent_runtime is not None
                else None
            ),
            check_started_at=(
                None if inherit_preflight else (requested_at if activate else None)
            ),
            # Facts that stand for a recorded parent are no row to link to.
            parent=None if own_facts else parent_runtime,
            trigger=trigger,
            created_by=user,
        )
        runtime.hash = _runtime_hash(runtime)
        existing = _match(
            runtime,
            parent,
            values=env is None and activate and trigger == Trigger.CREDENTIALS,
            force_new=force_new or trigger == Trigger.SKILLS,
        )
        if existing is not None:
            # Today's production already has this content: nothing to decide.
            unchanged = env is None and (
                existing.agent_version.status == AgentVersion.StatusChoices.ACTIVE
            )
            stored = existing.agent_payload or {}
            requested = list(stored.get("requested_by_environments") or [])
            if activate and env is not None:
                restarted = (
                    {"check_started_at": requested_at}
                    if existing.preflight_status == Status.PENDING
                    else {}
                )
                # A version still checked activates for every environment that asked.
                HarnessAgentVersionRuntime.no_workspace_objects.filter(
                    id=existing.id
                ).update(
                    agent_payload={
                        **stored,
                        "requested_by_environments": (
                            requested
                            if str(env.id) in requested
                            else [*requested, str(env.id)]
                        ),
                        "requested_defaults": {
                            **(stored.get("requested_defaults") or {}),
                            str(env.id): _default_id(env),
                        },
                        "requested_at": {
                            **(stored.get("requested_at") or {}),
                            str(env.id): requested_at.isoformat(),
                        },
                    },
                    updated_at=timezone.now(),
                    **restarted,
                )
            if activate and existing.preflight_status == Status.PENDING:
                # Coalesces with a check already running; restarts a lost one.
                transaction.on_commit(
                    lambda: _schedule_preflight(existing.agent_version_id)
                )
            reused = existing
        else:
            diff = (
                diffs.agent_diff(
                    _facts(
                        parent_kind,
                        parent_source,
                        parent_runtime.prompt_hash,
                        parent_fingerprints,
                    ),
                    _facts(source_kind, source_facts, prompt_hash, fingerprints),
                )
                if parent_runtime is not None
                else None
            )
            settings_changed = (
                _changed_settings(base, payload, diff=diff)
                if parent_runtime is not None
                else ()
            )
            summary = _summary(diff, settings_changed=settings_changed)
            commit_message = (
                commit_message_override[:1024]
                if commit_message_override
                else f"{_TRIGGER_LABELS.get(trigger, trigger)}: {summary}"[:1024]
            )
            version = AgentVersion.no_workspace_objects.create(
                agent_definition=definition,
                organization=organization,
                workspace=definition.workspace,
                version_number=next_version_number(definition.id),
                description=description,
                commit_message=commit_message,
                status="draft",
            )
            # A legacy parent's keys come from the environment's refs, not its row.
            template = parent_row
            if legacy_parent and getattr(parent_row, "provider_type", None) != family:
                template = None
            if voice_plan is not None:
                voice_plan.apply(version)
            else:
                _store_provider_credentials(
                    version,
                    template,
                    provider_secrets,
                    family,
                    keep_keys=not legacy_parent and not values_withheld,
                )
            # Read again: the first snapshot cached the version as having no provider
            # row.
            version = AgentVersion.no_workspace_objects.get(id=version.id)
            version.configuration_snapshot = version.create_snapshot(
                commit_message=commit_message
            )
            _own_snapshot_facts(
                version.configuration_snapshot,
                version.description,
                source_kind,
                source_facts,
                payload.get("config"),
            )
            if url := _url_edited_in_place(parent, base, payload):
                version.configuration_snapshot["websocket_url"] = url
            version.save(update_fields=["configuration_snapshot", "updated_at"])
            runtime.agent_version = version
            runtime.summary = summary
            runtime.diff = diff
            runtime.credential_blob = secret_blob
            try:
                with transaction.atomic():
                    runtime.save()
            except IntegrityError:
                # A retry made a version with this identity live meanwhile.
                raise _duplicate(_live_duplicate(runtime)) from None
            write_version_skills(version, resolved_skills)
            if inherit_preflight and parent_runtime is not None:
                from simulate.services.agent_version_steps import _reuse_parent_reading

                _reuse_parent_reading(runtime, parent_runtime)
                has_active = AgentVersion.no_workspace_objects.filter(
                    agent_definition=definition,
                    status=AgentVersion.StatusChoices.ACTIVE,
                    deleted=False,
                ).exists()
                should_promote_skills = (
                    trigger == Trigger.SKILLS
                    and activate
                    and env is None
                    and has_active
                    and runtime.preflight_status in (Status.PASSED, Status.LEGACY)
                )
            elif activate:
                # TODO: one draft per definition: discard the previous pending or failed
                # draft.
                transaction.on_commit(lambda: _schedule_preflight(version.id))
    if reused is not None:
        logger.info(
            "harness_agent_version_reused version=%s definition=%s trigger=%s",
            reused.agent_version_id,
            definition.id,
            trigger,
        )
        if reused.preflight_status == Status.PASSED and activate and not unchanged:
            # Asked for by a person, a newer default does not stand in its way; found
            # in the background, it moves only what a background activation would.
            try:
                if env is None:
                    activate_agent_version(reused.agent_version)
                else:
                    _activate(
                        reused.agent_version,
                        [env.id],
                        explicit=explicit_reuse,
                        user=user,
                    )
            except Exception as exc:  # noqa: BLE001 - recorded; a default move retries
                logger.warning(
                    "harness_agent_version_activation_failed version=%s"
                    " environment=%s error=%s",
                    reused.agent_version_id,
                    getattr(env, "id", None),
                    type(exc).__name__,
                )
        return reused.agent_version
    if should_promote_skills:
        try:
            promote_to_production(version)
            version.refresh_from_db()
        except HostedHarnessError as exc:
            if raise_on_promotion_error:
                raise
            logger.warning(
                "harness_agent_skills_version_promotion_skipped version=%s code=%s",
                version.id,
                exc.code,
            )
    if not inherit_preflight and activate and simulation_runner_queue_excluded():
        version.refresh_from_db()
    logger.info(
        "harness_agent_version_created version=%s definition=%s trigger=%s parent=%s"
        " names=%d",
        version.id,
        definition.id,
        trigger,
        getattr(parent, "id", None),
        len(names),
    )
    return version


def _agent_versions_unavailable() -> HostedHarnessError:
    return HostedHarnessError(
        "agent_versions_unavailable",
        "This environment's agent has no versions to change the credentials of",
        status_code=422,
    )


def staged_credential_files(
    organization: Any, refs: Iterable[Mapping[str, Any]], *, workspace: Any
) -> list[CredentialFile]:
    """The files staged through ``secret-files/`` in ``workspace``, read from their stored
    secrets; the staged rows are kept."""
    from simulate.services.harness_credentials import HOSTED_FILE_KEY_PREFIX
    from simulate.services.hosted_harness_gateway import (
        TARGET_GOOGLE_ADC_ALIAS,
        resolve_secret_reference,
    )

    secret_files = []
    for ref in refs:
        if not str(ref.get("key") or "").startswith(HOSTED_FILE_KEY_PREFIX):
            raise HostedHarnessError(
                "credential_file_invalid",
                "only a file staged through secret-files can be added",
                status_code=422,
            )
        secret_value = resolve_secret_reference(
            organization, TARGET_GOOGLE_ADC_ALIAS, ref, workspace=workspace
        )
        from simulate.services.harness_credentials import decode_credential_file

        secret_file = decode_credential_file(secret_value)
        alias = secret_file[0] if secret_file else TARGET_GOOGLE_ADC_ALIAS
        if is_reserved_environment_name(alias):
            raise HostedHarnessError(
                "credential_file_invalid",
                f"runner-reserved environment-variable alias: {alias!r}",
                status_code=422,
            )
        secret_files.append(
            CredentialFile(
                alias=alias,
                content=secret_file[1] if secret_file else secret_value.encode("utf-8"),
            )
        )
    return secret_files


def _outstanding_request(
    environment: HostedHarnessJob, default: AgentVersion
) -> AgentVersion | None:
    """The environment's latest request when still on its way to being the default:
    pending, or passed and not yet activated here. A change builds on it, so neither
    undoes the other."""
    from simulate.services.harness_versioning.read import _activation_outcome

    environment_id = str(environment.id)
    latest = max(
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=default.agent_definition_id,
            agent_payload__requested_by_environments__contains=[environment_id],
        )
        .select_related("agent_version__agent_definition")
        .defer("credential_blob"),
        key=lambda row: str(
            ((row.agent_payload or {}).get("requested_at") or {}).get(environment_id)
            or ""
        ),
        default=None,
    )
    if latest is None or latest.agent_version_id == default.id:
        return None
    if _turned_down(environment, latest.agent_version, latest):
        # Moved by hand or passed over since: build on the default instead.
        return None
    if latest.preflight_status == Status.PENDING or (
        latest.preflight_status == Status.PASSED
        and _activation_outcome(latest.preflight_report, environment_id)
        in (None, "environment_busy", "failed")
    ):
        return latest.agent_version
    return None


def compare_credentials(
    *, environment: HostedHarnessJob, secret_values: Mapping[str, str]
) -> CredentialComparison:
    """Compare against the outstanding request, falling back to the default version.

    Only names and comparison statuses leave this boundary.
    """
    import hmac

    version = (
        AgentVersion.no_workspace_objects.filter(
            id=environment.agent_version_id,
            organization_id=environment.organization_id,
        ).first()
        if environment.agent_version_id
        else None
    )
    if version is not None:
        version = _outstanding_request(environment, version) or version
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version.id if version else None,
            organization_id=environment.organization_id,
        )
        .only("credential_fingerprints")
        .first()
    )
    fingerprints = runtime.credential_fingerprints if runtime else {}
    statuses: dict[str, CredentialComparisonStatus] = {
        name: (
            "new"
            if name not in fingerprints
            else "unchanged"
            if hmac.compare_digest(
                fingerprints[name],
                hashing.credential_fingerprint(environment.organization_id, value),
            )
            else "different"
        )
        for name, value in secret_values.items()
    }
    return CredentialComparison(statuses=statuses)


def change_credentials(
    environment: HostedHarnessJob | None,
    *,
    secret_values: Mapping[str, str],
    secret_files: Iterable[CredentialFile] = (),
    user: Any = None,
    parent: AgentVersion | None = None,
    activate: bool = True,
) -> AgentVersion:
    """The next agent version of ``parent`` (when not given, the environment's request
    still on its way to being the default, else the default) with these values and
    files over its credential set."""
    from simulate.services.harness_versioning.versions import versioning_enabled

    if not versioning_enabled() or (
        environment is not None and environment.environment_id is not None
    ):
        raise _agent_versions_unavailable()
    if parent is None:
        if environment is None:
            raise _agent_versions_unavailable()
        parent = (
            AgentVersion.no_workspace_objects.select_related("agent_definition")
            .filter(
                id=environment.agent_version_id,
                organization_id=environment.organization_id,
            )
            .first()
            if environment.agent_version_id
            else None
        )
        if parent is not None:
            parent = _outstanding_request(environment, parent) or parent
    if parent is None:
        raise _agent_versions_unavailable()
    secret_files = list(secret_files)
    names = [*secret_values, *(one.alias for one in secret_files)]
    values_made_by_environment(names, generated_value_names(parent.id))
    # A rerun's caller checks against the rerun's own pair.
    if (
        activate
        and environment is not None
        and not changed_set_runnable(environment, environment, parent, names)
    ):
        from simulate.services.harness_versioning.backfill import effective_runtime

        runtime = effective_runtime(environment, _side_row(parent.id), version=parent)
        held = set(version_credential_names(runtime)) if runtime is not None else set()
        raise HostedHarnessError(
            "version_not_runnable",
            "These variables can't be used yet: this environment would have to be"
            " prepared again with them, and that's turned off",
            status_code=422,
            details={
                "detail": {
                    "names_added": sorted(set(names) - held),
                }
            },
        )
    return create_agent_version(
        parent.agent_definition,
        parent=parent,
        env=environment,
        secret_values=secret_values,
        secret_files=secret_files,
        trigger=Trigger.CREDENTIALS,
        user=user,
        activate=activate,
    )


SIMULATION_RUNNER_UNAVAILABLE_CODE = "simulation_runner_unavailable"
SIMULATION_RUNNER_UNAVAILABLE_MESSAGE = (
    "Preflight check could not run on this install because the "
    "simulation_runner worker queue is not enabled."
)


def simulation_runner_queue_excluded() -> bool:
    """Return True only on a Standalone install whose Temporal worker excludes
    the ``simulation_runner`` queue.

    On Distributed and Helm deployments, the general Temporal worker sets
    ``TEMPORAL_EXCLUDED_QUEUES=simulation_runner`` because a dedicated
    ``simulation-runner`` worker deployment serves that queue; seeing that
    exclusion outside Standalone does not mean no simulation runner exists.
    """
    from simulate.temporal.constants import QUEUE_RUNNER
    from tfc.temporal import embedded
    from tfc.utils.install_setup import STANDALONE, current_setup

    if current_setup() != STANDALONE:
        return False
    return QUEUE_RUNNER in embedded.excluded_queues()


def _complete_preflight_without_runner(version_id: Any) -> None:
    """Settle a non-workflow version cleanly when ``simulation_runner`` is not
    served on this install, recording why the check was skipped instead of
    enqueuing work onto an unpolled queue."""
    version = AgentVersion._base_manager.filter(id=version_id).first()
    if version is None:
        return
    runtime = _side_row(version_id)
    if runtime is None:
        return
    if runtime.preflight_status == Status.PASSED:
        activate_agent_version(version)
        return
    if runtime.preflight_status != Status.PENDING:
        return
    now = timezone.now()
    kept = {
        name: value
        for name, value in (runtime.preflight_report or {}).items()
        if name in _KEPT_REPORT_KEYS
    }
    report = {
        **kept,
        "checks": [
            {
                "id": "simulation_runner",
                "label": "Simulation runner preflight",
                "status": "skipped",
                "missing": [],
                "reason_code": SIMULATION_RUNNER_UNAVAILABLE_CODE,
            }
        ],
        "missing": [],
        "invalid": [],
        "unverified": [],
        "rejected": [],
        "error": None,
        "skipped": True,
        "reason": SIMULATION_RUNNER_UNAVAILABLE_CODE,
        "message": SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
    }
    # A version discarded while waiting stays discarded.
    updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        id=runtime.id, preflight_status=Status.PENDING
    ).update(
        preflight_status=Status.PASSED,
        preflight_report=report,
        preflighted_at=now,
        updated_at=now,
    )
    if not updated:
        return
    logger.info(
        "harness_agent_version_preflight_skipped_no_runner version=%s",
        version.id,
    )
    schedule_agent_runtime_update(runtime, state=Status.PASSED)
    from simulate.services.harness_held_builds import release_on_commit

    release_on_commit(version.id)
    activate_agent_version(version)


def _schedule_preflight(version_id: Any) -> None:
    """Start the version's check: a code version of an Agents-page agent goes through
    its workflow (read, then checked); any other is checked at once."""
    from simulate.services.agent_version_steps import (
        document_reading_applies_to,
        fail,
        workflow_applies_to,
    )
    from simulate.tasks.harness_agent_versions import (
        schedule_agent_document_reading,
        schedule_agent_preflight,
    )

    started = False
    try:
        if simulation_runner_queue_excluded():
            if workflow_applies_to(version_id):
                fail(
                    version_id,
                    code=SIMULATION_RUNNER_UNAVAILABLE_CODE,
                    message=SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
                    retryable=False,
                )
            else:
                _complete_preflight_without_runner(version_id)
            return
        if workflow_applies_to(version_id):
            from simulate.temporal.client import start_agent_version_workflow

            start_agent_version_workflow(str(version_id))
        else:
            schedule_agent_preflight(version_id)
            started = True
            if document_reading_applies_to(version_id):
                schedule_agent_document_reading(version_id)
    except Exception:  # noqa: BLE001 - a retry starts it again
        logger.exception("could not start the agent preflight version=%s", version_id)
        if not started:
            fail(
                version_id,
                code="check_not_started",
                message="The check could not be started; retry it",
                retryable=True,
            )


# --- preflight ----------------------------------------------------------------------


def _payload_source(runtime: HarnessAgentVersionRuntime) -> dict[str, Any]:
    source = dict(runtime.source or {})
    access = (runtime.agent_payload or {}).get("source_access") or {}
    kind = runtime.source_kind
    if access.get("kind") == "remote" or source.get("provider") == "remote":
        # A remote target owns its credentials: nothing to scan or probe.
        return {"kind": "remote"}
    if kind in (
        HarnessAgentVersionRuntime.SourceKind.GITHUB,
        HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        HarnessAgentVersionRuntime.SourceKind.BUNDLE,
    ):
        reach = {
            name: access[name]
            for name in ("visibility", "installation_id")
            if access.get(name)
        }
        return {"kind": str(kind), **source, **reach}
    # Provider, phone and LiveKit agents have no source tree to read.
    return {"kind": "provider"}


def _preflight_payload(
    runtime: HarnessAgentVersionRuntime,
    secret_set: CredentialSet,
    provider_secrets: Mapping[str, str],
) -> dict[str, Any]:
    agent = runtime_connection(runtime, runtime.agent_payload or {})
    names = sorted({*secret_set.names(), *provider_secrets})
    connector = _normalized_runtime_connector(
        runtime, str(agent.get("connector") or "auto")
    )
    entry = str((runtime.agent_payload or {}).get("entry") or "").strip()
    return {
        "source": _payload_source(runtime),
        **({"metadata": {"agent_entry": entry}} if entry else {}),
        "agent": {
            "connector": str(connector or "auto"),
            "mode": agent.get("mode"),
            "call_direction": agent.get("call_direction"),
            "config": copy.deepcopy(agent.get("config") or {}),
            "secret_refs": {name: agent_version_secret_ref(name) for name in names},
        },
        "credential_values": {**secret_set.env, **provider_secrets},
    }


_VALID_VERDICTS = frozenset({"pass", "warn", "block"})
_MAX_GATE_ISSUES = 30
_MAX_GATE_EVIDENCE = 10
_MAX_GATE_ENTRYPOINTS = 10
_PROBE_ISSUE_SAFE_MESSAGES: dict[str, str] = {
    "credentials_unverified": "Could not verify credentials with the provider.",
    "credentials_valid": "Provider did not accept submitted credentials.",
    "connected_agent_keys": "Provider did not accept submitted credentials.",
    "credentials_rejected": "Provider rejected submitted credentials.",
    "provider_target": "Could not verify target agent on the provider.",
    "phone_routing": "Could not verify phone routing on the provider.",
    "unreachable": "Could not reach the provider to verify credentials.",
    "provider_error": "Provider returned an error while checking credentials.",
    "auth_rejected": "Provider rejected submitted credentials.",
    "not_found": "Could not find this agent on the provider.",
    "worker_not_joined": "Target worker did not join the verification room.",
    "preflight_failed": "Preflight check failed.",
}
_PROBE_ISSUE_SAFE_FIXES: dict[str, str] = {
    "credentials_unverified": "Retry verification or confirm the credentials with the provider.",
    "credentials_valid": "Replace the credentials with valid values and run preflight again.",
    "connected_agent_keys": "Replace the credentials with valid values and run preflight again.",
    "credentials_rejected": "Replace the rejected API key(s) with valid values and run preflight again.",
    "provider_target": "Check the target agent configuration and credentials on the provider.",
    "phone_routing": "Verify the phone number, trunk, and dispatch rule on the provider.",
    "unreachable": "Retry preflight once the provider is reachable.",
    "provider_error": "Check provider status and credentials, then retry preflight.",
    "auth_rejected": "Replace the rejected API key(s) with valid values and run preflight again.",
    "not_found": "Verify the target agent ID and provider account.",
    "worker_not_joined": "Confirm the target worker is running and matches the agent name.",
    "preflight_failed": "Resolve the failing preflight check and retry.",
}


def _scrub_secret_text(text: str, tokens: tuple[str, ...]) -> str:
    if not text or not tokens:
        return text
    cleaned = text
    for token in tokens:
        if token in cleaned:
            cleaned = cleaned.replace(token, "[REDACTED]")
    return cleaned


def _secret_tokens(secret_values: Iterable[Any] | None) -> tuple[str, ...]:
    if not secret_values:
        return ()
    tokens = {
        value.strip()
        for value in secret_values
        if isinstance(value, str) and len(value.strip()) >= 4
    }
    return tuple(sorted(tokens, key=len, reverse=True))


def _sanitize_gate_issues(
    items: Any,
    *,
    secret_tokens: tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    if not items or isinstance(items, (str, bytes, Mapping)):
        return result
    for item in items:
        if not isinstance(item, Mapping):
            continue
        code = str(item.get("code") or "issue")[:128]
        raw_evidence = item.get("evidence")
        if isinstance(raw_evidence, (list, tuple)):
            evidence = [
                _scrub_secret_text(str(ev), secret_tokens)[:200]
                for ev in raw_evidence
                if str(ev or "").strip()
            ][:_MAX_GATE_EVIDENCE]
        elif raw_evidence:
            evidence = [_scrub_secret_text(str(raw_evidence), secret_tokens)[:200]]
        else:
            evidence = []
        if code in _PROBE_ISSUE_SAFE_MESSAGES:
            safe_names = [ev for ev in evidence if _is_variable_name(ev)]
            evidence = safe_names
            if code == "credentials_unverified" and safe_names:
                message = f"Could not verify {', '.join(safe_names)} with the provider."
            elif code == "credentials_rejected" and safe_names:
                message = f"Provider rejected credentials: {', '.join(safe_names)}."
            else:
                message = _PROBE_ISSUE_SAFE_MESSAGES[code]
            fix = _PROBE_ISSUE_SAFE_FIXES[code]
        else:
            message = _scrub_secret_text(
                str(item.get("message") or code), secret_tokens
            )[:500]
            fix = _scrub_secret_text(
                str(item.get("fix_suggestion") or item.get("fix") or ""), secret_tokens
            )[:500]
        result.append(
            {
                "code": code,
                "message": message,
                "fix_suggestion": fix,
                "evidence": evidence,
            }
        )
        if len(result) >= _MAX_GATE_ISSUES:
            break
    return result


def _sanitize_env_name_list(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple, set)):
        return []
    return [
        name.strip()
        for name in raw
        if isinstance(name, str) and _is_variable_name(name.strip())
    ][:MAX_REQUIRED_NAMES]


def _sanitize_env_groups(raw: Any) -> list[list[str]]:
    if not isinstance(raw, (list, tuple)):
        return []
    groups: list[list[str]] = []
    for grp in raw:
        cleaned = _sanitize_env_name_list(grp)
        if len(cleaned) >= 2:
            groups.append(cleaned)
        if len(groups) >= 20:
            break
    return groups


def _sanitize_missing_env_prompt(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        return {
            "required": [],
            "either_or_groups": [],
            "optional": [],
            "missing_required": [],
            "unsatisfied_groups": [],
        }
    out: dict[str, Any] = {
        "required": _sanitize_env_name_list(raw.get("required")),
        "either_or_groups": _sanitize_env_groups(raw.get("either_or_groups")),
        "optional": _sanitize_env_name_list(raw.get("optional")),
    }
    if "missing_required" in raw:
        out["missing_required"] = _sanitize_env_name_list(raw.get("missing_required"))
    if "unsatisfied_groups" in raw:
        out["unsatisfied_groups"] = _sanitize_env_groups(raw.get("unsatisfied_groups"))
    if "all_required" in raw:
        out["all_required"] = _sanitize_env_name_list(raw.get("all_required"))
    if "all_optional" in raw:
        out["all_optional"] = _sanitize_env_name_list(raw.get("all_optional"))
    return out


def summarize_prebuild_gate(
    gate: Mapping[str, Any] | None,
    *,
    picked_entry: str = "",
    bypassed_no_agent: bool = False,
    secret_values: Iterable[Any] | None = None,
) -> dict[str, Any] | None:
    if not isinstance(gate, Mapping):
        return None
    tokens = _secret_tokens(secret_values)
    blocks = _sanitize_gate_issues(gate.get("blocks"), secret_tokens=tokens)
    warnings = _sanitize_gate_issues(gate.get("warnings"), secret_tokens=tokens)
    info_notes = _sanitize_gate_issues(gate.get("info_notes"), secret_tokens=tokens)
    if bypassed_no_agent:
        blocks = [item for item in blocks if item["code"] != "no_agent"]
    raw_verdict = str(gate.get("verdict") or "").strip().lower()
    if bypassed_no_agent:
        verdict = "block" if blocks else ("warn" if warnings else "pass")
    elif raw_verdict in _VALID_VERDICTS:
        verdict = raw_verdict
    else:
        verdict = "block" if blocks else ("warn" if warnings else "pass")
    missing_env_prompt = _sanitize_missing_env_prompt(gate.get("missing_env_prompt"))
    raw_entrypoints = gate.get("entrypoints")
    entrypoints = (
        [
            _scrub_secret_text(str(ep), tokens)[:300]
            for ep in raw_entrypoints
            if str(ep or "").strip()
        ][:_MAX_GATE_ENTRYPOINTS]
        if isinstance(raw_entrypoints, (list, tuple))
        else []
    )
    summary: dict[str, Any] = {
        "verdict": verdict,
        "should_start_sandbox": (
            True
            if bypassed_no_agent and not blocks
            else bool(gate.get("should_start_sandbox", verdict != "block"))
        ),
        "archive_inspected": bool(gate.get("archive_inspected")),
        "agent_found": bool(gate.get("agent_found")) or bool(bypassed_no_agent),
        "framework": str(gate.get("framework") or "none")[:64],
        "framework_version": (
            str(gate["framework_version"])[:64]
            if gate.get("framework_version")
            else None
        ),
        "entrypoints": entrypoints,
        "run_mode": str(gate.get("run_mode") or "")[:64],
        "install_command": _scrub_secret_text(
            str(gate.get("install_command") or ""), tokens
        )[:500],
        "install_family": str(gate.get("install_family") or "none")[:64],
        "start_command": _scrub_secret_text(
            str(gate.get("start_command") or ""), tokens
        )[:500],
        "blocks": blocks,
        "warnings": warnings,
        "info_notes": info_notes,
        "missing_env_prompt": missing_env_prompt,
    }
    saved = gate.get("estimated_compute_saved")
    if isinstance(saved, Mapping):
        summary["estimated_compute_saved"] = {
            "sandbox_skipped": bool(saved.get("sandbox_skipped")),
            "sandbox_seconds": float(saved.get("sandbox_seconds") or 0.0),
            "estimated_credits": float(saved.get("estimated_credits") or 0.0),
        }
    if picked_entry:
        summary["picked_entry"] = _scrub_secret_text(picked_entry, tokens)[:512]
    if "picked_entry_exists" in gate:
        summary["picked_entry_exists"] = bool(gate.get("picked_entry_exists"))
    if bypassed_no_agent:
        summary["bypassed_no_agent"] = True
    return summary


def prebuild_gate_tiers_payload(
    *,
    verdict: str | None = None,
    blocks: Iterable[Any] | None = None,
    warnings: Iterable[Any] | None = None,
    info_notes: Iterable[Any] | None = None,
    missing_env_prompt: Mapping[str, Any] | None = None,
    prebuild_gate: Mapping[str, Any] | None = None,
    picked_entry: str = "",
    bypassed_no_agent: bool = False,
    secret_values: Iterable[Any] | None = None,
) -> dict[str, Any] | None:
    tokens = _secret_tokens(secret_values)
    summary = summarize_prebuild_gate(
        prebuild_gate,
        picked_entry=picked_entry,
        bypassed_no_agent=bypassed_no_agent,
        secret_values=tokens,
    )
    has_tier_inputs = any(
        value is not None
        for value in (
            verdict,
            blocks,
            warnings,
            info_notes,
            missing_env_prompt,
            summary,
        )
    )
    if not has_tier_inputs:
        return None
    tier_blocks = (
        _sanitize_gate_issues(blocks, secret_tokens=tokens)
        if blocks is not None
        else (list(summary["blocks"]) if summary is not None else [])
    )
    tier_warnings = (
        _sanitize_gate_issues(warnings, secret_tokens=tokens)
        if warnings is not None
        else (list(summary["warnings"]) if summary is not None else [])
    )
    tier_info_notes = (
        _sanitize_gate_issues(info_notes, secret_tokens=tokens)
        if info_notes is not None
        else (list(summary["info_notes"]) if summary is not None else [])
    )
    raw_verdict = str(verdict or "").strip().lower()
    if raw_verdict in _VALID_VERDICTS:
        tier_verdict = raw_verdict
    elif summary is not None:
        tier_verdict = str(summary["verdict"])
    else:
        tier_verdict = "block" if tier_blocks else ("warn" if tier_warnings else "pass")
    tier_prompt = (
        _sanitize_missing_env_prompt(missing_env_prompt)
        if missing_env_prompt is not None
        else (
            dict(summary["missing_env_prompt"])
            if summary is not None
            else _sanitize_missing_env_prompt(None)
        )
    )
    payload: dict[str, Any] = {
        "verdict": tier_verdict,
        "blocks": tier_blocks,
        "warnings": tier_warnings,
        "info_notes": tier_info_notes,
        "missing_env_prompt": tier_prompt,
    }
    if summary is not None:
        payload["prebuild_gate"] = summary
    return payload


def _report(
    checks: list[dict[str, Any]],
    missing: Iterable[str],
    probe: Iterable[Mapping[str, Any]],
    error: str | None,
    scan: Mapping[str, Any] | None = None,
    credential_choices: Iterable[Mapping[str, Any]] = (),
    gate_tiers: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Secret-safe preflight report: check statuses, closed-set reason codes, and sanitized gate tiers without raw probe text or credential values."""
    probe_items = list(probe)
    failed_probes = [item for item in probe_items if not item.get("ok")]
    all_probes_retryable = bool(failed_probes) and all(
        item.get("retryable") for item in failed_probes
    )

    def _safe_reason(check: Mapping[str, Any]) -> dict[str, str]:
        code = check.get("reason_code")
        if (
            not code
            and check.get("id") == "credentials_valid"
            and check.get("status") == "failed"
            and all_probes_retryable
        ):
            code = "unreachable"
        return {"reason_code": str(code)} if code in _SAFE_REASON_CODES else {}

    choices = [
        {
            "id": str(choice.get("id") or ""),
            "purpose": str(choice.get("purpose") or ""),
            "satisfied": bool(choice.get("satisfied")),
            "options": [
                [str(alias) for alias in option]
                for option in choice.get("options") or []
            ],
        }
        for choice in credential_choices
        if isinstance(choice, Mapping)
    ]

    return {
        # What the source scan found, by name, so a credentials-only child reuses it.
        **({"source_scan": dict(scan)} if scan is not None else {}),
        **({"credential_choices": choices} if choices else {}),
        **(dict(gate_tiers) if gate_tiers else {}),
        "checks": [
            {
                "id": check["id"],
                "label": check["label"],
                "status": check["status"],
                "missing": [str(name) for name in check.get("missing") or []],
                **_safe_reason(check),
            }
            for check in checks
        ],
        "missing": sorted({str(name) for name in missing}),
        "invalid": sorted(
            {
                str(alias)
                for item in probe_items
                if not item.get("ok") and not item.get("unverified")
                for alias in item.get("aliases") or []
            }
        ),
        # Keys the provider could not tell from a bad one: not passed, but not refused either.
        "unverified": sorted(
            {
                str(alias)
                for item in probe_items
                if not item.get("ok") and item.get("unverified")
                for alias in item.get("aliases") or []
            }
        ),
        "rejected": sorted(
            {
                str(alias)
                for item in probe_items
                if item.get("rejected")
                for alias in item.get("aliases") or []
            }
        ),
        "error": error,
    }


def _failed_only_on_unchecked_keys(
    checks: Iterable[Mapping[str, Any]], probe: Iterable[Mapping[str, Any]]
) -> bool:
    """Whether the one failed check is the key check, and every key it failed could
    not be checked (unreachable, or not told apart from a bad one) rather than refused."""
    from simulate.services.harness_provider import is_key_probe

    failed = [check for check in checks if check.get("status") == "failed"]
    if not failed or any(check.get("id") != "credentials_valid" for check in failed):
        return False
    key_failures = [item for item in probe if not item.get("ok") and is_key_probe(item)]
    return bool(key_failures) and all(
        not item.get("rejected") and (item.get("retryable") or item.get("unverified"))
        for item in key_failures
    )


def _run_preflight(
    organization: Any,
    secret_payload: dict[str, Any],
    scan: Mapping[str, Any] | None = None,
    workspace_id: Any = None,
    *,
    scan_required_envs: list[str] | None = None,
    scan_required_choices: list[list[str]] | None = None,
    allow_unchecked_keys: bool = False,
) -> tuple[bool, dict]:
    """Check the source and the credentials; a ``scan`` already made of this source
    stands for acquiring it again. ``allow_unchecked_keys`` passes a check whose only
    failure is keys the provider could not be asked about."""
    from simulate.services.harness_provider import (
        _SourceAnalysis,
        run_preflight_checks,
    )

    analysis: Any = None
    scan_gate_req: list[str] = []
    scan_gate_opt: list[str] = []
    scan_gate_groups: list[list[str]] = []
    if scan is not None:
        parts = (
            list(scan.get("detected_connectors") or []),
            list(scan.get("required_files") or []),
            int(scan.get("scanned_files") or 0),
            list(scan.get("api_keys") or []),
            list(scan.get("optional_api_keys") or []),
            list(scan.get("nullable_api_keys") or []),
        )
        scan_gate = scan.get("prebuild_gate")
        scan_gate_req = list(scan.get("gate_required_envs") or ())
        scan_gate_opt = list(scan.get("gate_optional_envs") or ())
        scan_gate_groups = [
            list(grp)
            for grp in (scan.get("gate_either_or_groups") or ())
            if isinstance(grp, (list, tuple)) and len(grp) >= 2
        ]
        if (
            isinstance(scan_gate, Mapping)
            or scan_gate_req
            or scan_gate_opt
            or scan_gate_groups
        ):
            analysis = _SourceAnalysis(
                parts,
                prebuild_gate=(
                    dict(scan_gate) if isinstance(scan_gate, Mapping) else None
                ),
                gate_required_envs=scan_gate_req,
                gate_optional_envs=scan_gate_opt,
                gate_either_or_groups=scan_gate_groups,
            )
        else:
            analysis = parts
    secret_checks, secret_readiness, secret_probe, source_error, analysis = (
        run_preflight_checks(
            organization,
            secret_payload,
            analysis,
            workspace_id=workspace_id,
            scan_required_envs=scan_required_envs,
            scan_required_choices=scan_required_choices,
            block_missing_credentials=True,
        )
    )
    (
        detected,
        required_files,
        scanned,
        api_keys,
        optional_api_keys,
        nullable_api_keys,
    ) = analysis
    blocked = any(check["status"] == "block" for check in secret_checks)
    passed = not blocked and (
        not any(check["status"] == "failed" for check in secret_checks)
        or (
            allow_unchecked_keys
            and _failed_only_on_unchecked_keys(secret_checks, secret_probe)
        )
    )
    error = source_error.code if source_error is not None else None
    returned_gate = secret_readiness.get("prebuild_gate")
    raw_gate_env = (
        returned_gate.get("env_vars") if isinstance(returned_gate, Mapping) else None
    )
    returned_gate_env: Mapping[str, Any] = (
        raw_gate_env if isinstance(raw_gate_env, Mapping) else {}
    )
    found_gate_req = sorted(
        {
            str(name)
            for name in (scan_gate_req or list(returned_gate_env.get("required") or ()))
            if str(name)
        }
    )
    found_gate_opt = sorted(
        {
            str(name)
            for name in (scan_gate_opt or list(returned_gate_env.get("optional") or ()))
            if str(name)
        }
    )
    raw_found_groups = scan_gate_groups or [
        list(grp)
        for grp in (returned_gate_env.get("either_or_groups") or ())
        if isinstance(grp, (list, tuple)) and len(grp) >= 2
    ]
    found_gate_groups = [
        sorted({str(name) for name in grp if str(name)})
        for grp in raw_found_groups
        if len(grp) >= 2
    ]
    found = (
        {
            "detected_connectors": sorted(str(name) for name in detected),
            "required_files": sorted(str(name) for name in required_files),
            "scanned_files": int(scanned or 0),
            "api_keys": sorted(str(name) for name in api_keys),
            "optional_api_keys": sorted(str(name) for name in optional_api_keys),
            **(
                {"nullable_api_keys": sorted(str(name) for name in nullable_api_keys)}
                if nullable_api_keys
                else {}
            ),
            **({"gate_required_envs": found_gate_req} if found_gate_req else {}),
            **({"gate_optional_envs": found_gate_opt} if found_gate_opt else {}),
            **(
                {"gate_either_or_groups": found_gate_groups}
                if found_gate_groups
                else {}
            ),
        }
        if source_error is None and not blocked
        else None
    )
    raw_cred_values = secret_payload.get("credential_values")
    secret_values = (
        raw_cred_values.values() if isinstance(raw_cred_values, Mapping) else ()
    )
    gate_tiers = prebuild_gate_tiers_payload(
        verdict=secret_readiness.get("verdict"),
        blocks=secret_readiness.get("blocks"),
        warnings=secret_readiness.get("warnings"),
        info_notes=secret_readiness.get("info_notes"),
        missing_env_prompt=secret_readiness.get("missing_env_prompt"),
        prebuild_gate=secret_readiness.get("prebuild_gate"),
        secret_values=secret_values,
    )
    return passed, _report(
        secret_checks,
        secret_readiness["missing"],
        secret_probe,
        error,
        found,
        credential_choices=secret_readiness["report"].get("credential_choices") or (),
        gate_tiers=gate_tiers,
    )


def _parent_scan(runtime: HarnessAgentVersionRuntime) -> Mapping[str, Any] | None:
    """The parent's source scan, when a credentials-only version has its source."""
    if runtime.trigger != Trigger.CREDENTIALS or runtime.parent_id is None:
        return None
    parent = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.parent_id)
        .defer("credential_blob")
        .first()
    )
    if parent is None or _payload_source(parent) != _payload_source(runtime):
        return None
    scan = (parent.preflight_report or {}).get("source_scan")
    return scan if isinstance(scan, Mapping) else None


def stored_version_values(version_id: Any) -> dict[str, str]:
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=version_id
    ).first()
    if runtime is None:
        return {}
    try:
        secret_set, provider_secrets = _version_secret_parts(
            runtime, version_id, job=None
        )
        return {**secret_set.env, **provider_secrets}
    except Exception:  # noqa: BLE001 - nothing of a value may reach a log
        logger.warning("harness_stored_values_unreadable version=%s", version_id)
        return {}


def _probe_values(values: Mapping[str, str]) -> list[Any]:
    from simulate.services.harness_credential_probes import probe_all

    return probe_all(values)


def _probed_with(wanted: set[str]) -> set[str]:
    from simulate.services.harness_credential_probes import (
        PROVIDER_PROBES,
        probe_context_names,
        probed_names,
    )

    return {
        alias
        for provider in PROVIDER_PROBES
        if wanted.intersection(probed_names(provider))
        for alias in probe_context_names(provider)
    }


def rejected_value_names(
    values: Mapping[str, str], *, among: Iterable[str] | None = None
) -> list[str]:
    tried = {str(name).upper(): str(value) for name, value in values.items() if value}
    wanted = None if among is None else {str(name).upper() for name in among}
    if wanted is not None:
        probed = _probed_with(wanted)
        tried = {name: value for name, value in tried.items() if name in probed}
    rejected: set[str] = set()
    for result in _probe_values(tried):
        if not result.rejected:
            continue
        if wanted is not None and not wanted.intersection(result.aliases):
            continue
        rejected.update(result.aliases)
    return sorted(rejected)


def stored_rejections(runtime: HarnessAgentVersionRuntime | None) -> list[str]:
    if runtime is None:
        return []
    return sorted(
        {str(name) for name in (runtime.preflight_report or {}).get("rejected") or []}
    )


def credential_file_names(report: Mapping[str, Any] | None) -> set[str]:
    from simulate.services.hosted_harness_gateway import TARGET_GOOGLE_ADC_ALIAS

    report = report or {}
    scan = report.get("source_scan") or {}
    files = {TARGET_GOOGLE_ADC_ALIAS}
    files.update(str(name) for name in scan.get("required_files") or [])
    for check in report.get("checks") or []:
        if isinstance(check, dict) and check.get("id") == "credential_files":
            files.update(str(name) for name in check.get("missing") or [])
    return files


def version_definition_id(runtime: HarnessAgentVersionRuntime) -> str | None:
    definition_id = (
        AgentVersion.no_workspace_objects.filter(id=runtime.agent_version_id)
        .values_list("agent_definition_id", flat=True)
        .first()
    )
    return str(definition_id) if definition_id else None


def _record_stored_rejections(
    runtime: HarnessAgentVersionRuntime, rejected: list[str]
) -> None:
    """Persist rejected key names onto ``runtime.preflight_report`` idempotently."""
    raw_report = getattr(runtime, "preflight_report", None)
    existing_report = dict(raw_report) if isinstance(raw_report, Mapping) else {}
    previous = {str(name) for name in existing_report.get("rejected") or []}
    merged = sorted(previous | set(rejected))
    if merged == sorted(previous) and existing_report.get("rejected") == merged:
        return
    updated_report = {**existing_report, "rejected": merged}
    runtime_pk = getattr(runtime, "pk", None)
    if runtime_pk is not None:
        HarnessAgentVersionRuntime.no_workspace_objects.filter(pk=runtime_pk).update(
            preflight_report=updated_report,
            updated_at=timezone.now(),
        )
    runtime.preflight_report = updated_report


def refuse_rejected_values(runtime: HarnessAgentVersionRuntime | None) -> None:
    if runtime is None:
        return
    rejected = rejected_value_names(stored_version_values(runtime.agent_version_id))
    if not rejected:
        return
    _record_stored_rejections(runtime, rejected)
    report = {
        "missing": [],
        "invalid": rejected,
        "rejected": rejected,
        "checks": [],
    }
    raise HostedHarnessError(
        "agent_preflight_failed",
        "The provider rejected the agent's keys: " + ", ".join(rejected),
        status_code=422,
        details={
            "attribution": preflight_failure_attribution(report),
            "preflight_report": report,
            "agent_definition_id": version_definition_id(runtime),
        },
    )


def _can_settle_definition(definition: AgentDefinition | None, settled: str) -> bool:
    Types = AgentDefinition.AgentTypeChoices
    provider = connector_provider(settled)
    return (
        definition is not None
        and not definition.deleted
        and (not definition.provider or definition.provider == provider)
        and (
            definition.agent_type == Types.VOICE
            or (
                definition.agent_type == Types.TEXT
                and not agent_type_fixed(definition.id, Types.VOICE)
            )
        )
    )


def settleable_provider_connector(
    runtime: HarnessAgentVersionRuntime | None,
    *,
    definition: AgentDefinition | None = None,
    has_provider_row: bool | None = None,
) -> str | None:
    """The provider connector a passed ``auto`` runtime can settle to now, or ``None``.

    Uses stored ``source_scan.detected_connectors`` and ``version_credential_names``
    (blob ``credential_names`` plus ``credential_fingerprints`` keys, so provider-row
    aliases are included without decryption). Refuses to guess on legacy rows that
    have a ``ProviderCredentials`` row predating ``credential_fingerprints``. When
    ``definition`` is supplied, also verifies the definition can accept the settled
    voice provider.
    """
    if runtime is None or runtime.preflight_status != Status.PASSED:
        return None
    payload = runtime.agent_payload or {}
    agent = runtime_connection(runtime, payload)
    connector = _normalized_runtime_connector(
        runtime, str(agent.get("connector") or "auto")
    )
    if str(connector or "auto").strip().lower() != "auto":
        return None
    scan = (runtime.preflight_report or {}).get("source_scan")
    detected = (
        scan.get("detected_connectors") or () if isinstance(scan, Mapping) else ()
    )
    if not detected:
        return None
    if not (runtime.credential_fingerprints or {}):
        if has_provider_row is None:
            has_provider_row = (
                runtime.agent_version_id is not None
                and ProviderCredentials.objects.filter(
                    agent_version_id=runtime.agent_version_id
                ).exists()
            )
        if has_provider_row:
            return None
    agent_shape = {
        "connector": "auto",
        "config": agent.get("config") or {},
        "secret_refs": {
            str(name): "" for name in version_credential_names(runtime) if name
        },
    }
    settled = settled_provider_connector(agent_shape, detected)
    if settled is None:
        return None
    if definition is not None and not _can_settle_definition(definition, settled):
        return None
    return settled


def _finish_settled_preflight(
    runtime: HarnessAgentVersionRuntime,
    settled: str,
    report: dict[str, Any],
    now: Any,
) -> tuple[int, dict[str, Any], dict[str, Any]]:
    """Persist a passing check while settling an ``auto`` connector under lock.

    Locks the agent row before the runtime row (rising lock order), flips an
    unfixed ``TEXT`` agent to ``VOICE`` with the settled provider, and recomputes
    the runtime hash while keeping the stored hash if another live row already
    holds the recomputed one.
    """
    Types = AgentDefinition.AgentTypeChoices
    provider = connector_provider(settled)
    with transaction.atomic():
        definition = (
            AgentDefinition._base_manager.select_for_update()
            .filter(id=runtime.agent_definition_id)
            .only("id", "agent_type", "provider", "deleted")
            .first()
        )
        locked = (
            HarnessAgentVersionRuntime.no_workspace_objects.select_for_update()
            .defer("credential_blob")
            .filter(id=runtime.id)
            .first()
        )
        if locked is None or locked.preflight_status != Status.PENDING:
            return 0, report, dict(runtime.agent_payload or {})
        kept = {
            name: value
            for name, value in (locked.preflight_report or {}).items()
            if name in _KEPT_REPORT_KEYS
        }
        merged_report = {**kept, **report}
        locked_payload = dict(locked.agent_payload or {})
        current_connector = (
            str(locked_payload.get("connector") or "auto").strip().lower()
        )
        fields: dict[str, Any] = {
            "preflight_status": Status.PASSED,
            "preflight_report": merged_report,
            "preflighted_at": now,
            "updated_at": now,
        }
        rehashed: str | None = None
        if current_connector == "auto" and _can_settle_definition(definition, settled):
            assert definition is not None
            locked_payload["connector"] = settled
            locked.agent_payload = locked_payload
            rehashed = _runtime_hash(locked)
            fields["agent_payload"] = locked_payload
            set_agent_type(definition.id, Types.VOICE)
            if not definition.provider:
                _set_agent_provider(definition.id, provider)
        if rehashed is not None and rehashed != locked.hash:
            try:
                with transaction.atomic():
                    updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
                        id=locked.id, preflight_status=Status.PENDING
                    ).update(**fields, hash=rehashed)
            except IntegrityError:
                logger.warning(
                    "harness_agent_version_hash_conflict version=%s connector=%s",
                    locked.agent_version_id,
                    settled,
                )
                updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
                    id=locked.id, preflight_status=Status.PENDING
                ).update(**fields)
        else:
            updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
                id=locked.id, preflight_status=Status.PENDING
            ).update(**fields)
        return updated, merged_report, locked_payload


def preflight_agent_version(
    version: AgentVersion, *, activate: bool = True
) -> PreflightResult:
    """Check a pending version's source and credentials; a pass activates it unless
    ``activate`` is off. A version that already passed is activated again, so a retry
    after a partial activation moves the environments still left.

    The payload is rebuilt from the side row with the values in memory only.
    """
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.select_related("organization")
        .filter(agent_version_id=version.id)
        .first()
    )
    if runtime is None:
        return PreflightResult("missing", None)
    if runtime.preflight_status == Status.PASSED and activate:
        activate_agent_version(version)
        current = _side_row(version.id)
        return PreflightResult(
            getattr(current, "preflight_status", "missing"),
            public_preflight_report(getattr(current, "preflight_report", None)),
        )
    if runtime.preflight_status != Status.PENDING:
        return PreflightResult(
            runtime.preflight_status,
            public_preflight_report(runtime.preflight_report),
        )
    secret_payload: dict[str, Any] | None = None
    try:
        secret_set, provider_secrets = _version_secret_parts(
            runtime, version.id, job=None
        )
    except HostedHarnessError as exc:
        passed, report = False, _report([], [], [], exc.code)
    except Exception:  # noqa: BLE001 - nothing of a value may reach the report
        passed, report = False, _report([], [], [], "credential_unavailable")
    else:
        try:
            secret_payload = _preflight_payload(runtime, secret_set, provider_secrets)
            passed, report = _run_preflight(
                runtime.organization,
                secret_payload,
                _parent_scan(runtime),
                workspace_id=runtime.workspace_id,
            )
        except HostedHarnessError as exc:
            passed, report = False, _report([], [], [], exc.code)
        except Exception as exc:  # noqa: BLE001 - its text may carry a value
            logger.warning(
                "harness_agent_version_preflight_error version=%s error=%s",
                version.id,
                type(exc).__name__,
            )
            passed, report = False, _report([], [], [], "preflight_error")
    status = Status.PASSED if passed else Status.FAILED
    now = timezone.now()
    settled: str | None = None
    if passed and secret_payload is not None:
        scan = report.get("source_scan")
        detected = (
            scan.get("detected_connectors") or () if isinstance(scan, Mapping) else ()
        )
        settled = settled_provider_connector(secret_payload["agent"], detected)
    if settled is not None:
        updated, report, payload = _finish_settled_preflight(
            runtime, settled, report, now
        )
    else:
        # What the version's reading left on the report stays beside the check's own.
        kept = {
            name: value
            for name, value in (runtime.preflight_report or {}).items()
            if name in _KEPT_REPORT_KEYS
        }
        report = {**kept, **report}
        # A version discarded while it was checked stays discarded.
        updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            id=runtime.id, preflight_status=Status.PENDING
        ).update(
            preflight_status=status,
            preflight_report=report,
            preflighted_at=now,
            updated_at=now,
        )
        payload = runtime.agent_payload or {}
    if not updated:
        current = _side_row(version.id)
        if activate and getattr(current, "preflight_status", None) == Status.PASSED:
            # Another check passed it first; this one still moves who asked.
            activate_agent_version(version)
            current = _side_row(version.id)
        return PreflightResult(
            getattr(current, "preflight_status", "missing"),
            public_preflight_report(getattr(current, "preflight_report", None)),
        )
    logger.info(
        "harness_agent_version_preflighted version=%s status=%s", version.id, status
    )
    schedule_agent_runtime_update(runtime, state=status)
    from simulate.services.harness_held_builds import release_on_commit

    release_on_commit(version.id)
    if passed and activate:
        activate_agent_version(version)
        report = _side_row(version.id).preflight_report
    elif passed and payload.get("requested_by_environments"):
        # A rerun's check passed a version others asked for: their activation runs.
        transaction.on_commit(lambda: _schedule_preflight(version.id))
    elif passed and payload.get("created_for_environment"):
        # A rerun's version: recorded as moving no default, so nothing waits on it.
        _record_activation(
            version.id, {str(payload["created_for_environment"]): "rerun_only"}
        )
        report = _side_row(version.id).preflight_report
    return PreflightResult(status, public_preflight_report(report))


def requested_here(
    requested_by: Iterable[Any] | None, created_for: Any, environment_id: Any
) -> bool:
    """Whether the environment asked for a version: its change, or its rerun's."""
    environment_id = str(environment_id)
    if created_for and str(created_for) == environment_id:
        return True
    return environment_id in {str(one) for one in requested_by or []}


def _default_lineage(environment: HostedHarnessJob) -> set[Any]:
    """The environment's default agent version and the versions it descends from,
    up to one another environment made and this one never asked for: its ancestors
    are that environment's.

    Loads the agent definition's runtime ancestry links in one query when the
    organization and definition are known, falling back to an iterative parent
    walk only when the starting row is outside that scope.
    """
    start_version_id = environment.agent_version_id
    if not start_version_id:
        return set()

    lineage: set[Any] = set()
    org_id = getattr(environment, "organization_id", None)
    start_row = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=start_version_id
        )
        .values_list(
            "id",
            "parent_id",
            "agent_version_id",
            "agent_definition_id",
            "agent_payload__created_for_environment",
            "agent_payload__requested_by_environments",
        )
        .first()
    )
    if start_row is None:
        return {start_version_id}

    _, parent_id, version_id, definition_id, created_for, requested_by = start_row
    lineage.add(version_id)
    if not parent_id or (
        created_for and not requested_here(requested_by, created_for, environment.id)
    ):
        lineage.add(start_version_id)
        return lineage

    # Read all ancestry links for this agent definition in one query instead of
    # walking parent_id one row at a time across environments.
    qs = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition_id
    )
    if org_id is not None:
        qs = qs.filter(organization_id=org_id)
    by_runtime_id = {
        row_id: (row_parent_id, row_version_id, row_created_for, row_requested_by)
        for (
            row_id,
            row_parent_id,
            row_version_id,
            row_created_for,
            row_requested_by,
        ) in qs.values_list(
            "id",
            "parent_id",
            "agent_version_id",
            "agent_payload__created_for_environment",
            "agent_payload__requested_by_environments",
        )
    }

    cursor: Any = parent_id
    while cursor:
        node = by_runtime_id.get(cursor)
        if node is None:
            # Cross-definition/org fallback: read the remaining link directly.
            node = (
                HarnessAgentVersionRuntime.no_workspace_objects.filter(id=cursor)
                .values_list(
                    "parent_id",
                    "agent_version_id",
                    "agent_payload__created_for_environment",
                    "agent_payload__requested_by_environments",
                )
                .first()
            )
        if node is None or node[1] in lineage:
            break
        lineage.add(node[1])
        if not node[0] or (
            node[2] and not requested_here(node[3], node[2], environment.id)
        ):
            break
        cursor = node[0]

    lineage.add(start_version_id)
    return lineage


def agent_pick_allowed(
    environment: HostedHarnessJob,
    version_id: Any,
    runtime: HarnessAgentVersionRuntime | None,
    lineage: set[Any] | None = None,
) -> bool:
    """Whether a run may pick a version of the environment's agent, or a move make it
    the default: one whose check passed, or a legacy or pre-versioning one of the
    default's ``lineage``, whose facts are the environment's own payload."""
    status = runtime.preflight_status if runtime is not None else None
    if status == Status.PASSED:
        return True
    if status not in (None, Status.LEGACY):
        return False
    if lineage is None:
        lineage = _default_lineage(environment)
    return str(version_id) in {str(one) for one in lineage}


def _outside_own_lineage(
    environment: HostedHarnessJob, version_id: Any, definition_id: Any
) -> bool:
    """Whether a version of the environment's environment-owned agent is in its
    workspace and organization, and only its lineage leaves the version out: one
    another environment holds. A version refused for its scope (deleted, or of
    another workspace) is not."""
    from simulate.services.harness_versioning.read import version_in_scope

    if not version_in_scope(environment, version_id):
        return False
    allowed = lineage_version_ids(environment, definition_id)
    return allowed is not None and str(version_id) not in allowed


def _agent_refusal_reason(
    environment: HostedHarnessJob,
    version_id: Any,
    runtime: HarnessAgentVersionRuntime | None,
) -> str:
    """The server-side reason code for a refused agent pick, read only once the
    pick is refused: outside the agent's lineage (another environment's version,
    for an agent environments share), else a check that has not passed, else a
    legacy or pre-versioning version outside the default's lineage."""
    from simulate.services.harness_versioning.read import (
        agent_in_lineage,
        environment_agent_definition_id,
    )
    from simulate.services.hosted_harness import (
        PICK_HELD_BY_OTHER_ENV,
        PICK_NOT_PASSED,
        PICK_OUT_OF_LINEAGE,
    )

    if not agent_in_lineage(environment, version_id):
        definition_id = runtime.agent_definition_id if runtime is not None else None
        if (
            definition_id is not None
            and str(definition_id) == str(environment_agent_definition_id(environment))
            and _outside_own_lineage(environment, version_id, definition_id)
        ):
            return PICK_HELD_BY_OTHER_ENV
        return PICK_OUT_OF_LINEAGE
    status = runtime.preflight_status if runtime is not None else None
    if status not in (None, Status.PASSED, Status.LEGACY):
        return PICK_NOT_PASSED
    return PICK_OUT_OF_LINEAGE


def require_agent_pick(
    environment: HostedHarnessJob, version_id: Any, *, refusal: str, lock: bool = False
) -> None:
    """Refuse a version a run may not pick or a move may not make the default."""
    from simulate.services.hosted_harness import (
        agent_version_pickable,
        log_pick_refusal,
        not_pickable,
    )

    runtime = _side_row(version_id, lock=lock)
    if not agent_version_pickable(environment, version_id):
        raise not_pickable(
            "agent",
            job_id=environment.id,
            reason=_agent_refusal_reason(environment, version_id, runtime),
        )
    if not agent_pick_allowed(environment, version_id, runtime):
        log_pick_refusal(
            environment.id,
            "agent",
            _agent_refusal_reason(environment, version_id, runtime),
        )
        # TODO: run a legacy agent version from the payload it was recorded with;
        # until then it would run the current payload under its older label.
        raise HostedHarnessError(
            "version_not_pickable",
            refusal,
            status_code=422,
            details={"piece": "agent"},
        )


def require_environments_version(
    environment: HostedHarnessJob, version: AgentVersion
) -> None:
    """Refuse acting on a version another environment's change made; one with no
    check record is left to the action's own refusal."""
    found = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version.id
        )
        .values_list(
            "agent_payload__requested_by_environments",
            "agent_payload__created_for_environment",
        )
        .first()
    )
    if found is None or requested_here(*found, environment.id):
        return
    if version.id in _default_lineage(environment):
        return
    raise HostedHarnessError(
        "version_not_yours",
        "This version belongs to another environment's change",
        status_code=422,
        details={"piece": "agent"},
    )


def retry_preflight(version: AgentVersion) -> bool:
    """Check a failed (or stuck pending) version again, or settle a passed ``auto``
    version's connector immediately.

    Returns ``True`` when a passed ``auto`` version's connector was settled
    immediately without queuing a new check, and ``False`` when a check was queued.
    """
    with transaction.atomic():
        # The definition first, as a new version takes it: a change made meanwhile
        # then sees this row live and is it, instead of repeating its identity.
        definition = (
            AgentDefinition._base_manager.select_for_update()
            .filter(id=version.agent_definition_id)
            .only("id", "agent_type", "provider", "deleted")
            .first()
        )
        runtime = _side_row(version.id, lock=True)
        if runtime is not None and runtime.preflight_status == Status.PASSED:
            settled = settleable_provider_connector(runtime, definition=definition)
            if settled is not None:
                assert definition is not None
                now = timezone.now()
                locked_payload = dict(runtime.agent_payload or {})
                locked_payload["connector"] = settled
                runtime.agent_payload = locked_payload
                rehashed = _runtime_hash(runtime)
                provider = connector_provider(settled)
                set_agent_type(definition.id, AgentDefinition.AgentTypeChoices.VOICE)
                if not definition.provider:
                    _set_agent_provider(definition.id, provider)
                fields: dict[str, Any] = {
                    "agent_payload": locked_payload,
                    "updated_at": now,
                }
                if rehashed != runtime.hash:
                    try:
                        with transaction.atomic():
                            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                                id=runtime.id, preflight_status=Status.PASSED
                            ).update(**fields, hash=rehashed)
                    except IntegrityError:
                        logger.warning(
                            "harness_agent_version_hash_conflict version=%s connector=%s",
                            runtime.agent_version_id,
                            settled,
                        )
                        HarnessAgentVersionRuntime.no_workspace_objects.filter(
                            id=runtime.id, preflight_status=Status.PASSED
                        ).update(**fields)
                else:
                    HarnessAgentVersionRuntime.no_workspace_objects.filter(
                        id=runtime.id, preflight_status=Status.PASSED
                    ).update(**fields)
                logger.info(
                    "harness_agent_version_connector_settled version=%s connector=%s",
                    version.id,
                    settled,
                )
                return True
        if runtime is None or runtime.preflight_status not in _RETRYABLE:
            raise HostedHarnessError(
                "version_not_retryable",
                "Only a version whose check failed can be checked again",
                status_code=422,
                details={"piece": "agent"},
            )
        # A stuck check is dated from its restart, not from when it was first asked.
        runtime.check_started_at = timezone.now()
        update_fields = ["preflight_status", "check_started_at", "updated_at"]
        if runtime.preflight_status == Status.FAILED:
            runtime.preflight_status = Status.PENDING
            duplicate = _live_duplicate(runtime)
            if duplicate is not None:
                raise _duplicate(duplicate)
        if isinstance(runtime.preflight_report, Mapping):
            runtime.preflight_report = {
                name: value
                for name, value in runtime.preflight_report.items()
                if name not in _ATTEMPT_REPORT_KEYS
            }
            update_fields.append("preflight_report")
        try:
            with transaction.atomic():
                runtime.save(update_fields=update_fields)
        except IntegrityError:
            # Another version with this identity went live meanwhile.
            raise _duplicate(_live_duplicate(runtime)) from None
        transaction.on_commit(lambda: _schedule_preflight(version.id))
    logger.info("harness_agent_version_retried version=%s", version.id)
    return False


def queue_check(version: AgentVersion) -> None:
    """Check a pending version no environment asked to make its default: a new one,
    or the pending twin a repeated change returned. Its pass moves no default; a run
    can pick it, and a move makes it the default."""
    now = timezone.now()
    pending = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=version.id, preflight_status=Status.PENDING
    ).update(check_started_at=now, updated_at=now)
    if pending:
        transaction.on_commit(lambda: _schedule_preflight(version.id))


def _live_duplicate(
    runtime: HarnessAgentVersionRuntime,
) -> HarnessAgentVersionRuntime | None:
    """A live version with ``runtime``'s identity, which a pending row would repeat."""
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=runtime.agent_definition_id, hash=runtime.hash
        )
        .exclude(id=runtime.id)
        .exclude(preflight_status__in=(*_NOT_DEDUPED, Status.LEGACY))
        .select_related("agent_version")
        .defer("credential_blob")
        .first()
    )


def _duplicate(existing: HarnessAgentVersionRuntime | None) -> HostedHarnessError:
    from simulate.services.harness_versioning.read import _agent_label, _message_label

    version = getattr(existing, "agent_version", None)
    label = _message_label(
        _agent_label(
            getattr(version, "version_name", None),
            getattr(version, "version_number", None),
        )
    )
    return HostedHarnessError(
        "agent_version_duplicate",
        f"This version is the same as {label}; use {label} instead",
        status_code=409,
        details={
            "piece": "agent",
            "agent_version_id": str(version.id) if version is not None else None,
        },
    )


# --- activation ---------------------------------------------------------------------


def _busy(environment: HostedHarnessJob) -> bool:
    return environment.state != HostedHarnessJob.State.COMPLETED or bool(
        ((environment.payload or {}).get("metadata") or {}).get("scenario_extend")
    )


def _requested_defaults(version_id: Any) -> Mapping[str, Any]:
    """Each asking environment's default when it asked for this version."""
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version_id
        )
        .values_list("agent_payload__requested_defaults", flat=True)
        .first()
        or {}
    )


def _requested_at(version_id: Any) -> Mapping[str, Any]:
    """When each asking environment last asked for this version."""
    return (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version_id
        )
        .values_list("agent_payload__requested_at", flat=True)
        .first()
        or {}
    )


def _moved_by_hand_since(environment: HostedHarnessJob, asked_at: Any) -> bool:
    """Whether the environment's default was moved by hand after ``asked_at``."""
    moved = ((environment.payload or {}).get("metadata") or {}).get(HAND_MOVE_KEY) or {}
    moved_at = parse_datetime(str(moved.get("at") or ""))
    asked = parse_datetime(str(asked_at or ""))
    return moved_at is not None and asked is not None and moved_at > asked


def hand_move(user: Any, version_id: Any) -> dict[str, Any]:
    """A move of the default an earlier request's activation never undoes."""
    return {
        "at": timezone.now().isoformat(),
        "by": str(user.id) if getattr(user, "id", None) else None,
        "to": str(version_id),
    }


def _outside_production(version_id: Any) -> bool:
    version = AgentVersion._base_manager.filter(id=version_id).first()
    return (
        version is not None
        and (version.deleted or version.status != AgentVersion.StatusChoices.ACTIVE)
        and not environment_owned(version.agent_definition_id)
    )


def _note_hand_move(
    environment: HostedHarnessJob,
    metadata: dict[str, Any],
    moved: Mapping[str, Any],
    *,
    may_pin: bool,
) -> None:
    metadata[HAND_MOVE_KEY] = dict(moved)
    if (
        may_pin
        and environment_policy(environment) == POLICY_FOLLOW
        and _outside_production(moved["to"])
    ):
        metadata[POLICY_KEY] = POLICY_PINNED


def record_hand_move(
    locked: HostedHarnessJob, user: Any, version_id: Any, *, may_pin: bool = False
) -> None:
    """Record on the locked environment that ``version_id`` is its default by hand."""
    payload = dict(locked.payload or {})
    metadata = dict(payload.get("metadata") or {})
    _note_hand_move(locked, metadata, hand_move(user, version_id), may_pin=may_pin)
    payload["metadata"] = metadata
    locked.payload = payload
    locked.save(update_fields=["payload", "updated_at"])


def _turned_down(
    locked: HostedHarnessJob,
    version: AgentVersion,
    runtime: HarnessAgentVersionRuntime,
) -> str | None:
    """Why a background activation leaves the environment's default where it is."""
    environment_id = str(locked.id)
    payload = runtime.agent_payload or {}
    asked_at = (payload.get("requested_at") or {}).get(environment_id)
    if _moved_by_hand_since(locked, asked_at):
        # Moved by hand after this was asked for, even back to a version it asked
        # for earlier: that move stands.
        return "default_moved_by_hand"
    current = (
        AgentVersion._base_manager.filter(id=locked.agent_version_id).first()
        if locked.agent_version_id
        else None
    )
    if current is not None and current.agent_definition_id == (
        version.agent_definition_id
    ):
        # The environment's later request stands; by number when this one has no
        # time, and a timed request beats a default that was never asked for.
        asked = parse_datetime(str(asked_at or ""))
        current_asked = parse_datetime(
            str(_requested_at(locked.agent_version_id).get(environment_id) or "")
        )
        if asked is None:
            superseded = (current.version_number or 0) > (version.version_number or 0)
        else:
            superseded = current_asked is not None and current_asked > asked
        if superseded:
            return "superseded"
    recorded = payload.get("requested_defaults") or {}
    if (
        environment_id in recorded
        and recorded[environment_id] != _default_id(locked)
        and _requested_defaults(locked.agent_version_id).get(environment_id)
        != recorded[environment_id]
    ):
        # Moved meanwhile, and not by a request of its own from the same default.
        return "not_parent_default"
    return None


def make_default(
    version: AgentVersion,
    environment: HostedHarnessJob,
    *,
    user: Any,
    expected_default_id: Any = None,
) -> str:
    """Make a passed version the environment's default because a user asked for it.

    With ``expected_default_id``, only from that default: another one is ``base_moved``,
    and a busy environment is left for the caller to ask again, since a deferred move
    could not hold to that default. Returns the outcome: ``activated``,
    ``already_default``, or why it did not move.
    """
    outcome = _activate_on(
        environment.id,
        version,
        explicit=True,
        user=user,
        expected_default_id=expected_default_id,
    )
    if expected_default_id is None or outcome != "environment_busy":
        _record_activation(version.id, {str(environment.id): outcome})
    return outcome


def _activate_on(
    environment_id: Any,
    version: AgentVersion,
    *,
    explicit: bool = False,
    user: Any = None,
    expected_default_id: Any = None,
    production: bool = False,
    quiet: bool = False,
) -> str:
    """Move one environment that asked for ``version`` to it, unless a newer version
    of the agent is already its default or the default was moved since; an
    ``explicit`` request moves it from any default, or only from
    ``expected_default_id`` when it names one. A ``production`` move needs the
    environment still following and the version still production. A ``quiet`` move
    changes only the environment's values (asked again here, under its lock): an open
    card for the older values is replaced with the move. Where the pairing can be
    validated and is not yet, the move waits for it: ``validating``."""
    from simulate.services.harness_versioning.nudges import nudge_after_move
    from simulate.services.harness_versioning.validation import (
        drop_waiting_moves,
        gate_agent_move,
    )
    from simulate.services.harness_versioning.versions import move_agent
    from simulate.services.hosted_harness import agent_version_pickable

    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(id=environment_id, environment__isnull=True)
            .first()
        )
        if locked is None:
            return "environment_gone"
        if locked.agent_version_id == version.id:
            if explicit:
                # Asked for again by hand: an earlier request never replaces it.
                record_hand_move(locked, user, version.id)
                drop_waiting_moves(locked, version.id)
            return "already_default"
        if production:
            if environment_policy(locked) != POLICY_FOLLOW:
                return "pinned"
            lock_agent_production(version.agent_definition_id)
            if not AgentVersion._base_manager.filter(
                id=version.id,
                status=AgentVersion.StatusChoices.ACTIVE,
                deleted=False,
            ).exists():
                return "superseded"
        if (
            expected_default_id is not None
            and locked.agent_version_id != expected_default_id
        ):
            return "base_moved"
        # Locked, so a discard waits until this move is visible to its in-use check.
        runtime = _side_row(version.id, lock=True)
        if runtime is None or runtime.preflight_status != Status.PASSED:
            return "discarded"
        if not agent_version_pickable(locked, version.id):
            return "not_bound"
        if not explicit:
            reason = _turned_down(locked, version, runtime)
            if reason is not None:
                return reason
        if _busy(locked):
            from simulate.services.harness_versioning.first_build import (
                never_built_failed,
            )
            from simulate.services.harness_versioning.nudges import schedule_reconcile

            if never_built_failed(locked):
                schedule_reconcile(locked.id)
            # Moved by rebuild.retry_deferred_activations once it finishes.
            return "environment_busy"
        quiet = quiet and values_only(runtime, _side_row(locked.agent_version_id))
        pending = gate_agent_move(
            "activation",
            locked,
            version,
            user=user,
            explicit=explicit,
            production=production,
            quiet=quiet,
        )
        if pending is not None:
            # Moved by the validation once the pairing passes.
            return "validating"
        outgoing = locked.agent_version_id
        try:
            with transaction.atomic():
                # Asked for again by hand: an earlier request never undoes it.
                move_agent(
                    locked,
                    version,
                    moved=hand_move(user, version.id) if explicit else None,
                )
        except HostedHarnessError as exc:
            return exc.code
        nudge_after_move(locked, version, outgoing=outgoing, quiet=quiet)
    return "activated"


def _record_activation(version_id: Any, outcomes: Mapping[str, str]) -> None:
    """Each environment's latest outcome, by id and code, in the preflight report."""
    if not outcomes:
        return
    with transaction.atomic():
        runtime = _side_row(version_id, lock=True)
        if runtime is None:
            return
        report = dict(runtime.preflight_report or {})
        kept = [
            entry
            for entry in report.get("activation") or []
            if entry.get("environment_id") not in outcomes
        ]
        # The same outcome again is counted: a refusal that never clears stops.
        repeated = {
            entry.get("environment_id"): int(entry.get("attempts") or 1) + 1
            for entry in report.get("activation") or []
            if outcomes.get(entry.get("environment_id")) == entry.get("outcome")
        }
        report["activation"] = kept + [
            {"environment_id": environment_id, "outcome": outcome}
            | (
                {"attempts": repeated[environment_id]}
                if environment_id in repeated
                else {}
            )
            for environment_id, outcome in outcomes.items()
        ]
        updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            id=runtime.id
        ).update(preflight_report=report, updated_at=timezone.now())
        if updated:
            schedule_agent_runtime_update(runtime)


def _activate(
    version: AgentVersion,
    environment_ids: Iterable[Any],
    *,
    explicit: bool = False,
    user: Any = None,
    by_production: Iterable[Any] = (),
    quiet: Iterable[Any] = (),
) -> list[Any]:
    from simulate.services.harness_versioning.nudges import (
        offer_quietly,
        replace_offer,
        schedule_environment_nudge,
    )

    production = {str(one) for one in by_production}
    quietly = {str(one) for one in quiet} & production
    moved = []
    outcomes: dict[str, str] = {}
    errors: list[Exception] = []
    for environment_id in environment_ids:
        try:
            outcome = _activate_on(
                environment_id,
                version,
                explicit=explicit,
                user=user,
                production=str(environment_id) in production,
                quiet=str(environment_id) in quietly,
            )
        except Exception as exc:  # noqa: BLE001 - never blocks the others
            logger.warning(
                "harness_agent_version_activation_failed version=%s environment=%s"
                " error=%s",
                version.id,
                environment_id,
                type(exc).__name__,
            )
            errors.append(exc)
            outcome = "failed"
        outcomes[str(environment_id)] = outcome
        if outcome == "activated":
            moved.append(environment_id)
            logger.info(
                "harness_agent_version_activated version=%s environment=%s",
                version.id,
                environment_id,
            )
        elif outcome != "already_default":
            logger.info(
                "harness_agent_version_not_activated version=%s environment=%s"
                " reason=%s",
                version.id,
                environment_id,
                outcome,
            )
        stayed = outcome in _OFFERED or outcome == "pinned"
        if stayed and str(environment_id) in quietly:
            replace_offer(environment_id, version)
            offer_quietly(environment_id, version.id, outcome=outcome)
        # Pinned meanwhile, it chose to stay: a values-only change offers it nothing
        # new.
        if stayed and not (outcome == "pinned" and str(environment_id) in quietly):
            schedule_environment_nudge(environment_id, version.id, default_moved=False)
    _record_activation(version.id, outcomes)
    if errors:
        # A transient failure: the activity runs again and moves what is left.
        raise errors[0]
    return moved


def values_only(
    runtime: HarnessAgentVersionRuntime | None,
    other: HarnessAgentVersionRuntime | None,
) -> bool:
    """Whether two versions differ in their values alone: the same code, prompt,
    settings and source access."""
    from simulate.services.harness_versioning.assembly import runtime_identity

    if runtime is None or other is None or runtime.id == other.id:
        return False
    return runtime_identity(runtime)._common() == runtime_identity(
        other
    )._common() and (runtime.agent_payload or {}).get("source_access") == (
        other.agent_payload or {}
    ).get("source_access")


def _own_fingerprints(version_id: Any) -> dict[str, str] | None:
    """The fingerprints of a version's own values; ``None`` when it has none of its own
    to compare (a legacy version, or one made without a side row)."""
    runtime = _side_row(version_id) if version_id else None
    if runtime is None or not own_credential_set(runtime):
        return None
    return dict(runtime.credential_fingerprints or {})


def production_of(agent_id: Any) -> AgentVersion | None:
    return AgentVersion._base_manager.filter(
        agent_definition_id=agent_id,
        status=AgentVersion.StatusChoices.ACTIVE,
        deleted=False,
    ).first()


def _last_in_production(version: AgentVersion) -> Any:
    """The version ``version`` started from that was production: itself, or the nearest
    one it was made from."""
    runtime = _side_row(version.id)
    while runtime is not None:
        if runtime.agent_version.status in ("active", "archived"):
            return runtime.agent_version_id
        parent = runtime.parent
        runtime = _side_row(parent.agent_version_id) if parent is not None else None
    return None


def takes_values_back(environment: HostedHarnessJob, version: AgentVersion) -> bool:
    """Whether making ``version`` this environment's default would bring back a value
    that production changed or removed since the version was made.

    Asked of a connected agent's version that is neither the environment's default nor
    production; a pinned environment may also keep to its own default's values. Compares
    fingerprints, never a value. A version whose own values can't be read takes them
    back, and one whose start can't be read may hold production's values alone.
    """
    if environment.agent_version_id == version.id or not connected_agent(
        version.agent_definition_id
    ):
        return False
    production = production_of(version.agent_definition_id)
    if production is None:
        return False
    held = _own_fingerprints(production.id)
    if held is None:
        return False
    values = _own_fingerprints(version.id)
    if values is None:
        return True
    started = _own_fingerprints(_last_in_production(version))

    def keeps(today: Mapping[str, str] | None) -> bool:
        return today is not None and all(
            values.get(name) == today.get(name)
            or (started is not None and started.get(name) == today.get(name))
            for name in {*values, *today}
        )

    return not (
        keeps(held)
        or (
            environment_policy(environment) == POLICY_PINNED
            and keeps(_own_fingerprints(environment.agent_version_id))
        )
    )


def activate_agent_version(version: AgentVersion) -> list[Any]:
    """Make a passed version the default of the environments that asked for it.

    Any other environment whose default is its parent (one with a credential set of
    its own) is recorded as not having asked and stays where it is. An environment is
    skipped when the version was discarded meanwhile, a newer version is already its
    default, or the version is not one it can pick. A rerun's version, asked for by
    none, moves no environment. A connected agent's version becomes production when
    the agent has none yet, or when it changes only the values of the production
    version it was made from; then the environments following production move to it
    with no rebuild card. Any other later one is offered to each environment that
    tests the agent, which moves only when its rebuild lands, and waits to be made
    production by hand. Run again, a version that was production before is never
    made so again. Returns the environments moved.
    """
    from simulate.services.harness_versioning.assembly import legacy_runtime
    from simulate.services.harness_versioning.nudges import schedule_environment_nudge

    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.select_related("parent")
        .defer("credential_blob")
        .filter(agent_version_id=version.id)
        .first()
    )
    if runtime is None:
        return []
    parent = runtime.parent
    parent_version_id = parent.agent_version_id if parent is not None else None
    payload = runtime.agent_payload or {}
    requested = [
        str(environment_id)
        for environment_id in payload.get("requested_by_environments") or []
    ]
    if (
        not requested
        and not payload.get("created_for_environment")
        and payload.get("definition_owner") == CONNECTED_OWNER
    ):
        moved: list[Any] | ProductionOutcome = "has_production"
        if becomes_production(version, runtime):
            values = parent is not None and values_only(runtime, parent)
            is_production = AgentVersion._base_manager.filter(
                id=version.id, status=AgentVersion.StatusChoices.ACTIVE
            ).exists()
            if not (values and is_production):
                moved = _activate_production(version, only_if_none=True)
            if moved == "has_production" and values:
                # Only the values differ from the production version the change
                # was made from: production moves on, and its followers with it,
                # with nothing to rebuild. Production moved since: offered as any
                # other.
                moved = _activate_production(
                    version, only_from=parent_version_id, values=True, once=True
                )
        if moved == "has_production":
            offered = [
                str(environment.id)
                for environment in bound_environments(version.agent_definition_id)
                if environment.agent_version_id != version.id
            ]
            _record_activation(version.id, dict.fromkeys(offered, "not_requested"))
            for environment_id in offered:
                schedule_environment_nudge(
                    environment_id, version.id, default_moved=False
                )
            return []
        return moved if isinstance(moved, list) else []
    others = []
    # TODO: offer legacy sharers a version of their own (Q6).
    if parent is not None and not legacy_runtime(parent):
        others = [
            str(environment_id)
            for environment_id in HostedHarnessJob.no_workspace_objects.filter(
                organization_id=version.organization_id,
                environment__isnull=True,
                agent_version_id=parent_version_id,
            )
            .order_by("created_at")
            .values_list("id", flat=True)
            if str(environment_id) not in requested
        ]
    if not requested and payload.get("created_for_environment"):
        # A rerun's version: picked explicitly, never made a default.
        _record_activation(
            version.id,
            dict.fromkeys(
                [str(payload["created_for_environment"]), *others], "rerun_only"
            ),
        )
        return []
    # A version made on the Agents page is offered; one another environment's
    # change made is that environment's.
    outcome = (
        "offered" if not payload.get("created_for_environment") else "not_requested"
    )
    _record_activation(version.id, dict.fromkeys(others, outcome))
    if outcome == "offered":
        record_offers(version.id, others)
    for environment_id in others:
        schedule_environment_nudge(environment_id, version.id, default_moved=False)
    return _activate(
        version,
        requested,
        by_production=production_requests(version.id),
        quiet=quiet_requests(version.id),
    )


def record_offers(version_id: Any, environment_ids: Iterable[Any]) -> None:
    """Remember the environments a version was offered to: each may list and pick it,
    as it may a version it asked for."""
    offered = [str(one) for one in environment_ids]
    if not offered:
        return
    with transaction.atomic():
        runtime = _side_row(version_id, lock=True)
        if runtime is None:
            return
        stored = runtime.agent_payload or {}
        known = list(stored.get(OFFERED_KEY) or [])
        merged = list(dict.fromkeys([*known, *offered]))
        if merged == known:
            return
        HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id).update(
            agent_payload={**stored, OFFERED_KEY: merged}, updated_at=timezone.now()
        )


def _recent(at: Any) -> bool:
    return at is not None and timezone.now() - at < _WAIT_LIMIT


def _still_waiting(runtime: HarnessAgentVersionRuntime, by_environment: Any) -> bool:
    """Whether another environment asked for this version and can still be moved to
    it: its check, activation or pairing's validation is still running, or it was
    busy and still is."""
    from simulate.services.harness_versioning.validation import validating
    from simulate.services.harness_versioning.versions import UNREADY_STATES

    if runtime.preflight_status not in (Status.PENDING, Status.PASSED):
        return False
    outcomes = {
        entry.get("environment_id"): entry.get("outcome")
        for entry in (runtime.preflight_report or {}).get("activation") or []
        if isinstance(entry, Mapping)
    }
    version = runtime.agent_version
    for environment_id in (runtime.agent_payload or {}).get(
        "requested_by_environments"
    ) or []:
        outcome = outcomes.get(str(environment_id))
        if str(environment_id) == str(by_environment) or outcome not in (
            None,
            "environment_busy",
            "failed",
            "validating",
        ):
            continue
        environment = HostedHarnessJob.no_workspace_objects.filter(
            id=environment_id, environment__isnull=True
        ).first()
        if (
            environment is None
            or environment.agent_version_id == version.id
            or _turned_down(environment, version, runtime) is not None
        ):
            continue
        if outcome == "validating":
            waiting = environment.state not in UNREADY_STATES and validating(
                environment.id, version.id
            )
        elif outcome == "environment_busy":
            # Moved by rebuild.retry_deferred_activations once it finishes.
            # A failed or canceled build is not finishing: nothing will move it.
            waiting = environment.state not in UNREADY_STATES and _busy(environment)
        elif runtime.preflight_status == Status.PENDING:
            waiting = _recent(runtime.check_started_at or runtime.created_at)
        else:
            # The activity retries a failed or unfinished activation for a while.
            waiting = _recent(runtime.preflighted_at)
        if waiting:
            return True
    return False


def _version_shared(message: str) -> HostedHarnessError:
    return HostedHarnessError(
        "version_shared",
        message,
        status_code=422,
        details={"piece": "agent"},
    )


def _held_elsewhere(
    version: AgentVersion, created_for: Any, by_environment: Any
) -> bool:
    """Whether another environment made this version or its default descends from
    it."""
    if (
        created_for
        and str(created_for) != str(by_environment)
        and HostedHarnessJob.no_workspace_objects.filter(
            id=created_for, environment__isnull=True
        ).exists()
    ):
        return True
    others = (
        HostedHarnessJob.no_workspace_objects.filter(
            organization_id=version.organization_id,
            environment__isnull=True,
            agent_version__agent_definition_id=version.agent_definition_id,
        )
        .exclude(id=by_environment)
        .only("id", "agent_version_id", "organization_id")
    )
    return any(version.id in _default_lineage(other) for other in others)


def _held_elsewhere_ids(
    by_environment: Any,
    versions: Iterable[AgentVersion],
    runtimes: Mapping[Any, Any],
) -> set[Any]:
    """Subset of ``versions`` IDs that another environment made or whose default
    descends from them, fetched once for a versions list read."""
    candidate_list = list(versions)
    if not candidate_list:
        return set()

    held: set[Any] = set()
    created_for_by_version: dict[Any, str] = {}
    for version in candidate_list:
        runtime = runtimes.get(version.id)
        created_for = getattr(runtime, "asked_for", None)
        if created_for and str(created_for) != str(by_environment):
            created_for_by_version[version.id] = str(created_for)

    if created_for_by_version:
        live_creators = {
            str(env_id)
            for env_id in HostedHarnessJob.no_workspace_objects.filter(
                id__in=set(created_for_by_version.values()),
                environment__isnull=True,
            ).values_list("id", flat=True)
        }
        for version_id, creator_id in created_for_by_version.items():
            if creator_id in live_creators:
                held.add(version_id)

    remaining = [version for version in candidate_list if version.id not in held]
    if not remaining:
        return held

    scopes = {
        (version.organization_id, version.agent_definition_id) for version in remaining
    }
    other_lineage: set[Any] = set()
    for organization_id, definition_id in scopes:
        others = (
            HostedHarnessJob.no_workspace_objects.filter(
                organization_id=organization_id,
                environment__isnull=True,
                agent_version__agent_definition_id=definition_id,
            )
            .exclude(id=by_environment)
            .only("id", "agent_version_id", "organization_id")
        )
        for other in others:
            other_lineage.update(_default_lineage(other))

    for version in remaining:
        if version.id in other_lineage:
            held.add(version.id)
    return held


def _discarded_by(runtime: HarnessAgentVersionRuntime, by_environment: Any) -> bool:
    """Record the environment's decision on this head; others may still ask for it.
    Returns whether the payload changed; the caller saves."""
    payload = runtime.agent_payload or {}
    by = list(payload.get("discarded_by") or [])
    if by_environment is None or str(by_environment) in by:
        return False
    runtime.agent_payload = {**payload, "discarded_by": [*by, str(by_environment)]}
    return True


def discard_agent_version(version: AgentVersion, *, by_environment: Any = None) -> None:
    """Set a version aside; it stays stored and numbered, never soft-deleted. A legacy
    version, shared by every environment on it, is kept; so is one another environment
    made, descends from or is still waiting for."""
    from simulate.services.harness_versioning.assembly import legacy_runtime

    with transaction.atomic():
        runtime = _side_row(version.id, lock=True)
        if runtime is None:
            raise HostedHarnessError(
                "version_not_discardable",
                "This agent version can't be discarded",
                status_code=422,
                details={"piece": "agent"},
            )
        if runtime.preflight_status == Status.DISCARDED:
            if _discarded_by(runtime, by_environment):
                runtime.save(update_fields=["agent_payload", "updated_at"])
            return
        if legacy_runtime(runtime):
            raise _version_shared(
                "This older agent version is shared by every environment on this"
                " agent; it can't be discarded"
            )
        if by_environment is not None and _still_waiting(runtime, by_environment):
            raise HostedHarnessError(
                "version_requested_elsewhere",
                "Another environment is still waiting for this version; it can't be"
                " discarded",
                status_code=422,
                details={"piece": "agent"},
            )
        held = Q(agent_version_id=version.id) | Q(
            agent_version__isnull=True, run_test__agent_version_id=version.id
        )
        followed = current_agent_versions([version.agent_definition_id]).get(
            version.agent_definition_id
        )
        if followed is not None and followed.id == version.id:
            held |= Q(
                agent_version__isnull=True,
                run_test__agent_version__isnull=True,
                run_test__agent_definition_id=version.agent_definition_id,
            )
        if HostedHarnessJob.no_workspace_objects.filter(
            held,
            Q(run_test__isnull=True) | Q(run_test__deleted=False),
            environment__isnull=True,
        ).exists():
            raise HostedHarnessError(
                "agent_version_in_use",
                "This agent version is an environment's default; make another one"
                " the default first",
                status_code=422,
                details={"piece": "agent"},
            )
        if by_environment is not None and _held_elsewhere(
            version,
            (runtime.agent_payload or {}).get("created_for_environment"),
            by_environment,
        ):
            raise _version_shared(
                "Another environment made this version or was changed from it; it"
                " can't be discarded"
            )
        runtime.preflight_status = Status.DISCARDED
        _discarded_by(runtime, by_environment)
        runtime.save(update_fields=["preflight_status", "agent_payload", "updated_at"])
        if environment_owned(version.agent_definition_id):
            AgentVersion._base_manager.filter(id=version.id).update(
                status=AgentVersion.StatusChoices.DEPRECATED, updated_at=timezone.now()
            )
    logger.info("harness_agent_version_discarded version=%s", version.id)


# --- agent pin ----------------------------------------------------------------------


def agent_pin_candidate(locked: HostedHarnessJob) -> AgentVersion | None:
    """The version ``fill_agent_pin`` would pin an unpinned environment to, or None."""
    from simulate.services.harness_versioning.backfill import (
        agent_candidate,
        default_models,
    )
    from simulate.services.harness_versioning.versions import versioning_enabled

    if locked.environment_id is not None or locked.agent_version_id is not None:
        return None
    if not versioning_enabled() and locked.environment_version_id is None:
        return None
    # A candidate holding another environment's credential set is passed over.
    version, _ = agent_candidate(default_models(), locked)
    return version


def fill_agent_pin(locked: HostedHarnessJob) -> bool:
    """Pin an environment built without one to its agent version, with a legacy side
    row like the backfill's. Call under the environment's lock; the caller saves.

    Only a version without a side row or with a legacy one is pinned: any other holds
    another environment's credential set, so the newest such version is pinned
    instead, and without one the environment stays unpinned. A legacy row may be
    another environment's too; each reads its own facts from its payload.
    """
    version = agent_pin_candidate(locked)
    if version is None:
        return False
    legacy_side_row(locked, version, Trigger.CREATION)
    locked.agent_version_id = version.id
    logger.info(
        "harness_agent_pin_filled environment=%s agent_version=%s",
        locked.id,
        version.id,
    )
    return True


# --- environment creation -----------------------------------------------------------

# Provider agents one assistant stands for: environments on it share one agent.
_SHARED_CONNECTORS = ("vapi", "retell", "retell_chat")
# The provider columns one shared provider's agents are stored under.
_SHARED_PROVIDER_COLUMNS = {
    "vapi": ("vapi",),
    "retell": ("retell", "retell_chat"),
    "livekit": ("livekit", "livekit_bridge"),
}
# provider, assistant id or LiveKit agent name, agent type, phone number, LiveKit URL
AgentKey = tuple[str, str, str, str, str]


@dataclass(frozen=True)
class SubmittedCredentials:
    """A creation's credentials, resolved; values never reach a repr."""

    secret_set: CredentialSet
    provider_secrets: dict[str, str] = field(repr=False)


@dataclass(frozen=True)
class CreationCheck:
    """The creation's check of them, by name only."""

    report: dict[str, Any]
    # None when the check did not run (an environment built from a connected agent):
    # it has no answer, so it writes nothing.
    required_variable_names: list[str] | None
    required_variable_choices: list[list[str]] | None = None


def environment_owned(definition_id: Any) -> bool:
    """Whether an agent was made by and for environments, rather than connected."""
    return HarnessAgentVersionRuntime._base_manager.filter(
        agent_definition_id=definition_id,
        agent_payload__definition_owner="environment",
    ).exists()


def connected_agent(definition_id: Any) -> bool:
    """Whether an agent was connected on the Agents page, which alone makes its
    versions and moves its production one."""
    return HarnessAgentVersionRuntime._base_manager.filter(
        agent_definition_id=definition_id,
        agent_payload__definition_owner=CONNECTED_OWNER,
    ).exists()


def recording_at_build_enabled() -> bool:
    """Whether a build naming a version with no record checks and records it."""
    from django.conf import settings

    from simulate.services.harness_versioning.versions import versioning_enabled

    return versioning_enabled() and bool(
        getattr(settings, "HARNESS_RECORD_VERSION_AT_BUILD", True)
    )


def recorded_at_build(runtime: HarnessAgentVersionRuntime | None) -> bool:
    """Whether a side row was recorded by the build that first named its version."""
    if runtime is None:
        return False
    return bool((runtime.agent_payload or {}).get(RECORDED_AT_BUILD))


VERSION_UNCHECKED = "unchecked"
VERSION_UNOWNED = "unowned"


def version_build_refusal(
    definition_id: Any, runtime: HarnessAgentVersionRuntime | None
) -> str | None:
    """Why a build naming this version can't build it from here, or None when it can.

    The build preflight and the creation's ``version_not_buildable`` refusal both ask
    this. A version needs a checked runtime. A GitHub or upload version carries its
    own source; any other builds only for an agent connected on the Agents page or
    made by environments, or when a build recorded it while recording is on and the
    agent is still neither (``stamp_recorded_build``'s rule, so the preflight, the
    creation and the stamp agree).
    """
    if runtime is None:
        return VERSION_UNCHECKED
    if runtime.source_kind in (
        HarnessAgentVersionRuntime.SourceKind.GITHUB,
        HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        HarnessAgentVersionRuntime.SourceKind.BUNDLE,
    ):
        return None
    owned = connected_agent(definition_id) or environment_owned(definition_id)
    if recorded_at_build(runtime):
        # As ``stamp_recorded_build`` decides: with recording off, or once the agent
        # is connected or made by environments, a row a build recorded is refused.
        return None if recording_at_build_enabled() and not owned else VERSION_UNOWNED
    if owned:
        return None
    return VERSION_UNOWNED


def named_version_refusal(
    organization_id: Any, workspace: Workspace | None, metadata: Mapping[str, Any]
) -> str:
    """Why a creation naming an agent's version can't build it from here."""
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
        version_id = uuid.UUID(str(metadata.get("agent_version_id") or ""))
    except ValueError:
        return VERSION_UNCHECKED
    runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition_id,
        agent_version_id=version_id,
        agent_version__deleted=False,
        agent_definition__in=AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(workspace, organization_id)
        ),
        agent_definition__organization_id=organization_id,
        agent_definition__deleted=False,
    ).first()
    return version_build_refusal(definition_id, runtime) or VERSION_UNOWNED


# --- versions recorded at build ----------------------------------------------------

# The provider row a Vapi or Retell version's key must be in to be recorded. A
# ``retell_chat`` version is recorded only from a Retell-typed row; the older forms
# store its key on a Vapi-typed row, so a version they made stays unrecordable and
# is refused as unchecked.
_RECORDED_KEY_FAMILIES = {
    "vapi": ProviderType.VAPI,
    "retell": ProviderType.RETELL,
    "retell_chat": ProviderType.RETELL,
}


@dataclass(frozen=True)
class _Recording:
    """An unsaved side row of a version made before versions were recorded, and the
    provider keys its check reads, by alias."""

    runtime: HarnessAgentVersionRuntime
    provider_secrets: dict[str, str] = field(repr=False)


def _recording_target(
    connector: str, snapshot: Mapping[str, Any], own: ProviderCredentials | None
) -> tuple[str, str] | None:
    """The target and LiveKit URL a version's own settings and provider row give
    ``connector``; None when the row lacks what the connector needs."""
    if connector == "livekit":
        if own is None or own.provider_type != ProviderType.LIVEKIT:
            return None
        target = str(own.agent_name or "").strip()
        livekit_url = str(own.server_url or "").strip()
        if not (target and livekit_url and own.get_api_key() and own.get_api_secret()):
            return None
        return target, livekit_url
    if connector == "phone":
        return str(snapshot.get("contact_number") or "").strip(), ""
    return str(snapshot.get("assistant_id") or "").strip(), ""


def _recording(
    definition: AgentDefinition, version: AgentVersion, user: Any = None
) -> _Recording | None:
    """What a build would record for a version with no side row, read from the
    version's own settings snapshot and provider row with the connect rules; None when
    it can't be built from those. Reads only: nothing is written or asked of a
    provider, and nothing raises."""
    from simulate.services.agent_versions import connect_kind, connected_payload
    from simulate.services.harness_versioning.backfill import legacy_source

    snapshot = version.configuration_snapshot or {}
    if not snapshot:
        return None
    provider = str(snapshot.get("provider") or "").strip()
    family = _RECORDED_KEY_FAMILIES.get(provider)
    try:
        own = _own_provider_row(version.id)
        api_key = (
            own.get_api_key()
            if own is not None and family is not None and own.provider_type == family
            else ""
        )
        connector = connect_kind(
            {
                "provider": provider,
                "agent_type": snapshot.get("agent_type"),
                "assistant_id": snapshot.get("assistant_id"),
                "api_key": api_key,
                "contact_number": snapshot.get("contact_number"),
                # Not versioned: the agent's own.
                "websocket_url": definition.websocket_url,
            }
        )
        # The build binds only an agent whose type runs the connector.
        if connector is None or definition.agent_type != _connector_agent_type(
            connector
        ):
            return None
        reached = _recording_target(connector, snapshot, own)
        if reached is None or not reached[0]:
            return None
        target, livekit_url = reached
        # A phone target dials through the platform: no key of its own.
        provider_secrets = {} if connector == "phone" else _row_values(own)
        payload = connected_payload(
            connector,
            target=target,
            inbound=bool(snapshot.get("inbound", definition.inbound)),
            speaks_first=snapshot.get("target_speaks_first"),
            prompt=version.description or "",
            livekit_url=livekit_url,
        )
        payload[RECORDED_AT_BUILD] = True
        payload["source_access"] = {}
        source_kind, source = legacy_source(
            {
                "source": {"kind": "provider"} if family is not None else {},
                "agent": payload,
            }
        )
        secret_set = CredentialSet()
        fingerprints = _fingerprints(
            definition.organization_id, secret_set, provider_secrets
        )
        names = secret_set.names()
        runtime = HarnessAgentVersionRuntime(
            agent_definition=definition,
            organization_id=definition.organization_id,
            workspace_id=definition.workspace_id,
            agent_version=version,
            prompt_hash=_prompt_hash(version.description or ""),
            source_kind=source_kind,
            source=source,
            source_fingerprint=None,
            agent_payload=payload,
            credential_blob=_encode(secret_set),
            credential_set_hash=hashing.credential_set_hash(fingerprints),
            credential_fingerprints=fingerprints,
            credential_names_hash=hashing.credential_names_hash(names),
            credential_names=names,
            required_variable_names=None,
            preflight_status=Status.PENDING,
            parent=None,
            trigger=Trigger.BACKFILL,
            created_by=user,
        )
        # Its own identity: a twin version with the same settings records its own.
        runtime.hash = _runtime_hash(runtime, after=version.id)
    except Exception as exc:  # noqa: BLE001 - nothing of a key may reach the log
        logger.warning(
            "harness_agent_version_not_recordable version=%s error=%s",
            version.id,
            type(exc).__name__,
        )
        return None
    return _Recording(runtime=runtime, provider_secrets=provider_secrets)


def version_recording_plan(
    definition: AgentDefinition, version: AgentVersion, user: Any = None
) -> HarnessAgentVersionRuntime | None:
    """The unsaved side row a build would record for ``version``, which has none: its
    connector, target and provider key names from its own settings and provider row,
    no owner, and the keys left in that row. None when it can't be built from them."""
    recording = _recording(definition, version, user)
    return recording.runtime if recording is not None else None


def recordable_at_build(definition: AgentDefinition, version: AgentVersion) -> bool:
    """Whether a build naming ``version``, which has no side row, would check and
    record it: the build preflight's answer for such a version."""
    return (
        recording_at_build_enabled()
        and not connected_agent(definition.id)
        and not environment_owned(definition.id)
        and version_recording_plan(definition, version) is not None
    )


def _check_recording(
    definition: AgentDefinition, recording: _Recording
) -> tuple[bool, dict[str, Any]]:
    """The version's check, as ``preflight_agent_version`` runs it; names only."""
    try:
        return _run_preflight(
            definition.organization,
            _preflight_payload(
                recording.runtime, CredentialSet(), recording.provider_secrets
            ),
            None,
            workspace_id=definition.workspace_id,
        )
    except Exception as exc:  # noqa: BLE001 - its text may carry a value
        logger.warning(
            "harness_agent_version_preflight_error version=%s error=%s",
            recording.runtime.agent_version_id,
            type(exc).__name__,
        )
        return False, _report([], [], [], "preflight_error")


def _recorded_or_none(
    runtime: HarnessAgentVersionRuntime | None,
) -> HarnessAgentVersionRuntime | None:
    return runtime if recorded_at_build(runtime) else None


def record_version_at_build(
    organization_id: Any,
    workspace_id: Any,
    metadata: Mapping[str, Any],
    user: Any = None,
) -> HarnessAgentVersionRuntime | None:
    """The side row of the version a build names, recorded once the version's check
    passes, for a version made before versions were recorded (by the older agent forms,
    a replay or the model) of an agent neither connected on the Agents page nor made by
    environments. The row marks no owner, and the agent, its versions and their keys
    are left as they are.

    None when the version can't be recorded: the build refuses it as before. A row a
    build recorded already is returned as it is; any other row is never touched. A
    check that does not pass is refused (``version_not_ready``) and nothing is kept,
    so the next build checks again. Asks the provider, so never call it inside a
    transaction.
    """
    if not recording_at_build_enabled():
        return None
    try:
        definition_id = uuid.UUID(str(metadata.get("agent_definition_id") or ""))
        version_id = uuid.UUID(str(metadata.get("agent_version_id") or ""))
    except ValueError:
        return None
    definition = (
        AgentDefinition.no_workspace_objects.select_related("organization")
        .filter(
            id=definition_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            deleted=False,
        )
        .first()
    )
    if definition is None:
        return None
    version = AgentVersion.no_workspace_objects.filter(
        id=version_id, agent_definition=definition, deleted=False
    ).first()
    if version is None:
        return None
    existing = _side_row(version.id)
    if existing is not None:
        return _recorded_or_none(existing)
    if connected_agent(definition.id) or environment_owned(definition.id):
        return None
    if HostedHarnessJob.no_workspace_objects.filter(
        environment__isnull=True,
        deleted=False,
        recorded_build_runtime_id__isnull=True,
        payload__metadata__agent_definition_id=str(definition.id),
        payload__metadata__agent_definition_owner=CONNECTED_OWNER,
    ).exists():
        # An environment already built this agent as a connected agent (its
        # runtime row was removed since); never record it as an older form.
        return None
    recording = _recording(definition, version, user)
    if recording is None:
        return None
    started = time.monotonic()
    passed, report = _check_recording(definition, recording)
    elapsed_ms = int((time.monotonic() - started) * 1000)
    if not passed:
        logger.info(
            "harness_agent_version_not_recorded version=%s definition=%s elapsed_ms=%d",
            version.id,
            definition.id,
            elapsed_ms,
        )
        raise HostedHarnessError(
            "version_not_ready",
            "This version has not passed its check yet",
            status_code=409,
            details={"preflight_status": str(Status.FAILED), "report": report},
        )
    runtime = recording.runtime
    now = timezone.now()
    runtime.preflight_status = Status.PASSED
    runtime.preflight_report = {**report, RECORDED_AT_BUILD: True}
    runtime.preflighted_at = now
    runtime.check_started_at = now
    with transaction.atomic():
        # The definition's lock, as a version made for it takes: a build racing this
        # one waits here and then finds the row this one saved.
        locked = (
            AgentDefinition.no_workspace_objects.select_for_update()
            .filter(id=definition.id, deleted=False)
            .first()
        )
        if locked is None:
            return None
        if not AgentVersion.no_workspace_objects.filter(
            id=version.id, deleted=False
        ).exists():
            return None
        existing = _side_row(version.id)
        if existing is not None:
            return _recorded_or_none(existing)
        if connected_agent(definition.id) or environment_owned(definition.id):
            return None
        try:
            with transaction.atomic():
                runtime.save()
        except IntegrityError:
            # Another build saved the version's row first.
            existing = HarnessAgentVersionRuntime._base_manager.filter(
                agent_version_id=version.id, deleted=False
            ).first()
            return _recorded_or_none(existing)
    logger.info(
        "harness_agent_version_recorded_at_build version=%s definition=%s kind=%s"
        " elapsed_ms=%d",
        version.id,
        definition.id,
        runtime.source_kind,
        elapsed_ms,
    )
    return runtime


def _recorded_build_refused(reason: str) -> HostedHarnessError:
    return HostedHarnessError(
        "version_not_buildable",
        "This agent version can't be built from here",
        status_code=409,
        details={"reason": reason},
    )


def stamp_recorded_build(
    job: HostedHarnessJob, runtime: HarnessAgentVersionRuntime
) -> None:
    """Mark a new job as the build made from ``runtime``, a row recorded at build
    time, inside the job's creation and under the agent's lock, as the record took it:
    the row must still be the version's, carry the marker and be buildable, and the
    agent must still be neither connected nor made by environments. Refused with 409
    ``version_not_buildable`` otherwise. The only writer of the job's provenance."""
    locked = (
        AgentDefinition.no_workspace_objects.select_for_update()
        .filter(id=runtime.agent_definition_id, deleted=False)
        .first()
    )
    version_live = AgentVersion.no_workspace_objects.filter(
        id=runtime.agent_version_id, deleted=False
    ).exists()
    if locked is None or not version_live:
        raise _recorded_build_refused(VERSION_UNCHECKED)
    current = _side_row(runtime.agent_version_id)
    if current is None or current.id != runtime.id or not recorded_at_build(current):
        raise _recorded_build_refused(VERSION_UNCHECKED)
    if not recording_at_build_enabled():
        raise _recorded_build_refused(VERSION_UNOWNED)
    if connected_agent(locked.id) or environment_owned(locked.id):
        raise _recorded_build_refused(VERSION_UNOWNED)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        recorded_build_runtime=current, recorded_build_digest=None
    )
    job.recorded_build_runtime_id = current.id
    job.recorded_build_digest = None


def seal_recorded_build(job: HostedHarnessJob) -> None:
    """Seal a job ``stamp_recorded_build`` marked with the digest of its agent
    settings as they stand once its creation is done (``recorded_build_digest``): a
    later change of them leaves the job reading no value of the row."""
    if job.recorded_build_runtime_id is None:
        return
    payload = (
        HostedHarnessJob.no_workspace_objects.filter(id=job.id)
        .values_list("payload", flat=True)
        .first()
    )
    digest = recorded_build_digest(payload)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        recorded_build_digest=digest
    )
    job.recorded_build_digest = digest
    logger.info(
        "harness_recorded_build_sealed job=%s runtime=%s",
        job.id,
        job.recorded_build_runtime_id,
    )


def agent_definition_owner(job: HostedHarnessJob) -> str:
    """``environment`` for an agent made with the environment, else ``legacy``."""
    metadata = (job.payload or {}).get("metadata") or {}
    return str(metadata.get("agent_definition_owner") or "legacy")


CONNECTED_OWNER = "connected"
POLICY_KEY = "agent_policy"
POLICY_FOLLOW = "follow"
POLICY_PINNED = "pinned"


def bound_environments(definition_id: Any) -> list[HostedHarnessJob]:
    """The live environments that test this agent, oldest first: a build not yet
    linked to a test included, through the version it was made from, in the agent's
    ``workspace_scope_q``."""
    definition = (
        AgentDefinition._base_manager.select_related("workspace")
        .filter(id=definition_id)
        .first()
    )
    if definition is None:
        return []
    organization_id = definition.organization_id
    workspace = scope_workspace(definition.workspace, organization_id)
    return list(
        environment_jobs()
        .filter(owned_by(definition_id))
        .filter(
            Q(run_test__isnull=False) | workspace_scope_q(workspace, organization_id)
        )
        .order_by("created_at")
    )


def environment_policy(environment: HostedHarnessJob) -> str:
    """Whether the environment follows the agent's production version or is pinned.
    Only one that chose to follow does; any other keeps its version and is offered
    a new one, so a production change never moves an environment that didn't ask."""
    policy = ((environment.payload or {}).get("metadata") or {}).get(POLICY_KEY)
    return POLICY_FOLLOW if policy == POLICY_FOLLOW else POLICY_PINNED


ProductionOutcome = Literal["promoted", "has_production", "discarded"]


def _keeps_production(
    version: AgentVersion,
    *,
    only_if_none: bool = False,
    only_from: Any = None,
    once: bool = False,
) -> bool:
    """Whether the agent keeps the production version it has against ``version``,
    under the rules ``make_production`` takes for these flags."""
    Statuses = AgentVersion.StatusChoices
    others = AgentVersion._base_manager.filter(
        agent_definition_id=version.agent_definition_id,
        status=Statuses.ACTIVE,
    ).exclude(id=version.id)
    # A row only a build recorded marks no production of the agent's own. The
    # containment is false, never NULL, for a row without the key: a key lookup
    # would be NULL there, and NOT NULL would drop every ordinary row too.
    recorded = {RECORDED_AT_BUILD: True}
    checked = others.filter(harness_runtime__isnull=False).exclude(
        harness_runtime__agent_payload__contains=recorded
    )
    return (
        (only_if_none and checked.exists())
        or (only_from is not None and others.exclude(id=only_from).exists())
        or (
            once
            and AgentVersion._base_manager.filter(
                id=version.id, status=Statuses.ARCHIVED
            ).exists()
        )
    )


def make_production(
    version: AgentVersion,
    *,
    only_if_none: bool = False,
    only_from: Any = None,
    once: bool = False,
) -> ProductionOutcome:
    """Make a connected agent's version its production one: the active version the
    Agents page shows and the one following environments move to. With
    ``only_if_none`` an agent that already has one keeps it, unless it was made
    before versions were checked and so can't be built, or only a build recorded it
    (a change of the agent is made as on an agent never built); with ``only_from`` only
    while that version is production (or there is none); with ``once`` not when it
    was production before, so a late second activation undoes no choice made since;
    a discarded version never becomes production."""
    Statuses = AgentVersion.StatusChoices
    with transaction.atomic():
        lock_agent_production(version.agent_definition_id)
        if _keeps_production(
            version, only_if_none=only_if_none, only_from=only_from, once=once
        ):
            return "has_production"
        runtime = _side_row(version.id, lock=True)
        if runtime is not None and runtime.preflight_status == Status.DISCARDED:
            return "discarded"
        now = timezone.now()
        AgentVersion._base_manager.filter(
            agent_definition_id=version.agent_definition_id, status=Statuses.ACTIVE
        ).exclude(id=version.id).update(status=Statuses.ARCHIVED, updated_at=now)
        AgentVersion._base_manager.filter(id=version.id).update(
            status=Statuses.ACTIVE,
            activated_at=Coalesce(
                F("activated_at"), Value(now, output_field=DateTimeField())
            ),
            updated_at=now,
        )
    return "promoted"


def becomes_production(
    version: AgentVersion, runtime: HarnessAgentVersionRuntime
) -> bool:
    """Whether activating a connected agent's version makes it production: the agent
    has no production version that can be built, or the version was made from the
    production version, differs from it in its values alone and was never
    production before."""
    if not _keeps_production(version, only_if_none=True):
        return True
    parent = runtime.parent
    return (
        parent is not None
        and values_only(runtime, parent)
        and not _keeps_production(version, only_from=parent.agent_version_id, once=True)
    )


def _activate_production(
    version: AgentVersion,
    *,
    only_if_none: bool = False,
    only_from: Any = None,
    values: bool = False,
    once: bool = False,
) -> list[Any] | ProductionOutcome:
    """A connected agent's passed version becomes production; environments following
    production are moved to it as if they had asked, pinned ones are offered it. A
    ``values`` change raises no rebuild card where only the environment's values
    change, and offers a pinned environment nothing new."""
    from simulate.services.agent_compatibility import (
        CLEAN,
        UNMEASURED,
        environment_compatibility,
        stored_document,
    )
    from simulate.services.harness_versioning.nudges import (
        replace_offer,
        schedule_environment_nudge,
    )

    outcome = make_production(
        version, only_if_none=only_if_none, only_from=only_from, once=once
    )
    if outcome != "promoted":
        return outcome
    document = stored_document(version)
    base_documents: dict[Any, Any] = {}
    runtime = _side_row(version.id)
    following, pinned, offered, quiet = [], [], {}, []
    for environment in bound_environments(version.agent_definition_id):
        if environment.agent_version_id == version.id:
            continue
        if environment_policy(environment) != POLICY_FOLLOW:
            pinned.append(str(environment.id))
            continue
        if values and values_only(runtime, _side_row(environment.agent_version_id)):
            # The code is the one it has: nothing to judge and nothing to rebuild.
            following.append(str(environment.id))
            quiet.append(str(environment.id))
            continue
        fit = environment_compatibility(
            environment, version, document=document, base_documents=base_documents
        )
        # Only a change read as compatible moves a follower; a major change, and
        # one that can't be judged yet, is offered and never applied. A world
        # never built has nothing the move could break.
        if fit["status"] == CLEAN or (
            fit["status"] == UNMEASURED and fit.get("reason") == "environment_not_built"
        ):
            following.append(str(environment.id))
        else:
            offered[str(environment.id)] = (
                "unmeasured" if fit["status"] == UNMEASURED else "major_change"
            )
    with transaction.atomic():
        lock_agent_production(version.agent_definition_id)
        if not AgentVersion._base_manager.filter(
            id=version.id,
            status=AgentVersion.StatusChoices.ACTIVE,
            deleted=False,
        ).exists():
            logger.info(
                "harness_agent_promotion_superseded version=%s definition=%s",
                version.id,
                version.agent_definition_id,
            )
            return []
        if following:
            _request_for(version.id, following, production=True, quiet=quiet)
        _record_activation(version.id, {**dict.fromkeys(pinned, "pinned"), **offered})
    # A pinned environment chose to stay: a values-only change offers it nothing, but
    # an offer it has open must not bring the older values. A follower that could not
    # be moved is still offered the version.
    for environment_id in pinned:
        if not values:
            schedule_environment_nudge(environment_id, version.id, default_moved=False)
        else:
            replace_offer(environment_id, version)
    for environment_id in offered:
        if values:
            replace_offer(environment_id, version)
        schedule_environment_nudge(environment_id, version.id, default_moved=False)
    return _activate(version, following, by_production=following, quiet=quiet)


def production_requests(version_id: Any) -> set[str]:
    """The environments whose latest request for this version was a production move."""
    runtime = _side_row(version_id)
    payload = (runtime.agent_payload or {}) if runtime is not None else {}
    asked = payload.get("requested_at") or {}
    return {
        environment_id
        for environment_id, at in (payload.get(PRODUCTION_REQUESTS_KEY) or {}).items()
        if asked.get(environment_id) == at
    }


def _note_request(
    version_id: Any,
    environment_ids: list[str],
    *,
    waiting: bool,
    production: bool = False,
    quiet: Iterable[str] = (),
) -> None:
    asked_at = timezone.now().isoformat()
    with transaction.atomic():
        runtime = _side_row(version_id, lock=True)
        if runtime is None:
            return
        stored = runtime.agent_payload or {}
        payload = {
            **stored,
            "requested_at": {
                **(stored.get("requested_at") or {}),
                **dict.fromkeys(environment_ids, asked_at),
            },
        }
        if waiting:
            payload["requested_by_environments"] = list(
                dict.fromkeys(
                    [*(stored.get("requested_by_environments") or []), *environment_ids]
                )
            )
        if production:
            payload[PRODUCTION_REQUESTS_KEY] = {
                **(stored.get(PRODUCTION_REQUESTS_KEY) or {}),
                **dict.fromkeys(environment_ids, asked_at),
            }
            payload[QUIET_REQUESTS_KEY] = {
                **(stored.get(QUIET_REQUESTS_KEY) or {}),
                **dict.fromkeys(quiet, asked_at),
            }
        runtime.agent_payload = payload
        runtime.save(update_fields=["agent_payload", "updated_at"])


def _request_for(
    version_id: Any,
    environment_ids: list[str],
    *,
    production: bool = False,
    quiet: Iterable[str] = (),
) -> None:
    """Add environments to the ones waiting for this version, keeping earlier ones."""
    _note_request(
        version_id,
        environment_ids,
        waiting=True,
        production=production,
        quiet=quiet,
    )


def quiet_requests(version_id: Any) -> set[str]:
    """The environments whose latest request for this version was a production move
    that changes only their values."""
    runtime = _side_row(version_id)
    payload = (runtime.agent_payload or {}) if runtime is not None else {}
    asked = payload.get("requested_at") or {}
    return {
        environment_id
        for environment_id, at in (payload.get(QUIET_REQUESTS_KEY) or {}).items()
        if asked.get(environment_id) == at
    }


def moved_quietly(environment: HostedHarnessJob, version_id: Any) -> bool:
    """Whether the environment's latest move to this version is a production move that
    changed only its values, rather than one made by hand since."""
    environment_id = str(environment.id)
    return environment_id in quiet_requests(version_id) and not _moved_by_hand_since(
        environment, _requested_at(version_id).get(environment_id)
    )


def stamp_requested_at(version_id: Any, environment_id: Any) -> None:
    """Record that the environment asked for this version now, with nothing to wait
    for: a follow set by hand stands as the environment's own request, so a later
    return to an earlier production is not read as superseded by it."""
    _note_request(version_id, [str(environment_id)], waiting=False)


def promote_to_production(version: AgentVersion) -> list[Any]:
    """Make a connected agent's checked version production by hand, whether or not
    it was production before: followers move again, so a return to an earlier
    version carries them back. Returns the environments moved."""
    if _side_row(version.id) is None:
        make_production(version)
        return []
    moved = _activate_production(version)
    if moved == "discarded":
        raise HostedHarnessError(
            "version_discarded",
            "This version was discarded; it can't be made production",
            status_code=409,
        )
    assert isinstance(moved, list)
    return moved


def mirror_default_status(version: AgentVersion) -> None:
    """Show an environment-owned agent's latest default as its active version."""
    if not environment_owned(version.agent_definition_id):
        return
    Statuses = AgentVersion.StatusChoices
    with transaction.atomic():
        # One mirror per agent at a time, so a shared agent never has two active.
        lock_agent_production(version.agent_definition_id)
        now = timezone.now()
        AgentVersion._base_manager.filter(
            agent_definition_id=version.agent_definition_id, status=Statuses.ACTIVE
        ).exclude(id=version.id).update(status=Statuses.ARCHIVED, updated_at=now)
        AgentVersion._base_manager.filter(id=version.id).update(
            status=Statuses.ACTIVE,
            activated_at=Coalesce(
                F("activated_at"), Value(now, output_field=DateTimeField())
            ),
            updated_at=now,
        )


def mirror_sealed_default(version: AgentVersion) -> None:
    if not environment_owned(version.agent_definition_id):
        return
    Statuses = AgentVersion.StatusChoices
    versions = AgentVersion._base_manager.filter(
        agent_definition_id=version.agent_definition_id
    )
    with transaction.atomic():
        lock_agent_production(version.agent_definition_id)
        never_shown = (
            versions.filter(id=version.id, status=Statuses.DRAFT)
            .exclude(harness_runtime__preflight_status=Status.FAILED)
            .exists()
        )
        newer_shown = versions.filter(
            status=Statuses.ACTIVE,
            deleted=False,
            version_number__gt=version.version_number,
        ).exists()
        if never_shown and not newer_shown:
            mirror_default_status(version)


def _own_snapshot_facts(
    snapshot: dict[str, Any],
    description: str,
    source_kind: str,
    source: Mapping[str, Any] | None,
    config: Mapping[str, Any] | None = None,
) -> None:
    """The snapshot reads the definition: a version's own prompt, phone number,
    LiveKit agent name and who speaks first are what it stands for. Without one of
    its own it keeps the definition's."""
    if description:
        snapshot["description"] = description
    phone_number = (source or {}).get("phone_number")
    if source_kind == HarnessAgentVersionRuntime.SourceKind.PHONE and phone_number:
        snapshot["contact_number"] = phone_number
    agent_name = (source or {}).get("agent_name")
    if (
        MARKER not in snapshot
        and source_kind == HarnessAgentVersionRuntime.SourceKind.LIVEKIT
        and agent_name
    ):
        snapshot["livekit_agent_name"] = agent_name
    from simulate.services.harness_releases import HTTP_CHAT_CONNECTORS

    if (
        source_kind == HarnessAgentVersionRuntime.SourceKind.PROVIDER
        and (source or {}).get("provider") in HTTP_CHAT_CONNECTORS
    ):
        endpoint_url = (config or {}).get("url")
        if endpoint_url:
            snapshot["websocket_url"] = endpoint_url
        model_name = (config or {}).get("model")
        if model_name:
            snapshot["model"] = model_name
    speaks_first = (config or {}).get("target_speaks_first")
    if isinstance(speaks_first, bool):
        snapshot["target_speaks_first"] = speaks_first


@primary_required
@transaction.atomic
def resnapshot_version(version_id: Any, definition_id: Any = None) -> None:
    """Rebuild a version's snapshot from a fresh read, since the version in hand
    cached its agent and provider row before they were written; never a new version."""
    versions = AgentVersion.no_workspace_objects.using("default")
    if definition_id is None:
        definition_id = (
            versions.filter(pk=version_id)
            .values_list("agent_definition_id", flat=True)
            .first()
        )
    locked = AgentDefinition.no_workspace_objects.select_for_update()
    if not locked.filter(pk=definition_id).exists():
        return
    fresh = (
        versions.select_for_update()
        .filter(pk=version_id, agent_definition_id=definition_id)
        .first()
    )
    if fresh is None:
        return
    snapshot = fresh.create_snapshot(commit_message=fresh.commit_message)
    row = _side_row(fresh.id)
    if (
        row is not None
        and row.preflight_status != Status.LEGACY
        and row.trigger != Trigger.CREATION
    ):
        # A changed version keeps its own prompt and phone number, as when made.
        _own_snapshot_facts(
            snapshot,
            fresh.description,
            row.source_kind,
            row.source,
            (row.agent_payload or {}).get("config"),
        )
    if snapshot != fresh.configuration_snapshot:
        AgentVersion._base_manager.filter(id=fresh.id).update(
            configuration_snapshot=snapshot
        )


def lineage_version_ids(
    environment: HostedHarnessJob, definition_id: Any
) -> set[str] | None:
    """The versions of an environment-owned agent this environment lists and picks:
    its default, those it asked for and those it was offered. ``None`` for any other
    agent."""
    if definition_id is None or not environment_owned(definition_id):
        return None
    # Not the default's lineage: a creation reusing another environment's version
    # would take in that environment's ancestors.
    allowed = (
        {str(environment.agent_version_id)} if environment.agent_version_id else set()
    )
    for (
        version_id,
        requested_by,
        created_for,
        offered_to,
    ) in HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_definition_id=definition_id,
        organization_id=environment.organization_id,
    ).values_list(
        "agent_version_id",
        "agent_payload__requested_by_environments",
        "agent_payload__created_for_environment",
        f"agent_payload__{OFFERED_KEY}",
    ):
        if requested_here(requested_by, created_for, environment.id) or str(
            environment.id
        ) in {str(one) for one in offered_to or []}:
            allowed.add(str(version_id))
    return allowed


def environment_credential_values(
    job: HostedHarnessJob, *, agent_version_id: Any = None
) -> dict[str, str] | None:
    """The values names-only refs of a job no version answers for are read from: its
    own pin's, else its environment's default's. ``None`` without a credential set."""
    version_id = agent_version_id or job.agent_version_id
    if version_id is None and job.environment_id is not None:
        version_id = (
            HostedHarnessJob.no_workspace_objects.filter(
                id=job.environment_id, organization_id=job.organization_id
            )
            .values_list("agent_version_id", flat=True)
            .first()
        )
    if version_id is None:
        return None
    return _version_values(job.organization_id, version_id, job=job)


def _missing_details(alias: str, ref: Any) -> dict[str, str]:
    return {"name": alias, **({"kind": "file"} if is_credential_file_ref(ref) else {})}


def submitted_credentials(
    organization: Any,
    secret_refs: Mapping[str, Mapping[str, Any]],
    secret_values: Mapping[str, str],
    workspace: Any = ANY_WORKSPACE,
) -> SubmittedCredentials:
    """A creation's values, over what its stored refs (staged files, an older client's
    vault refs) hold. A names-only ref without a value is refused."""
    for alias, ref in sorted(secret_refs.items()):
        if is_names_only_ref(ref) and alias not in secret_values:
            raise HostedHarnessError(
                "credential_missing",
                f"A stored value for {alias} is missing; enter it again",
                status_code=422,
                details=_missing_details(alias, ref),
            )
    stored = {
        alias: ref for alias, ref in secret_refs.items() if not is_names_only_ref(ref)
    }
    secret_set, provider_secrets = _resolve_refs(
        organization, stored, secret_values, workspace
    )
    _overlay(secret_set, provider_secrets, secret_values, ())
    return SubmittedCredentials(
        secret_set=secret_set, provider_secrets=provider_secrets
    )


def check_creation_credentials(
    organization: Any,
    payload: Mapping[str, Any],
    submitted: SubmittedCredentials,
    source_analysis: Any,
    workspace: Any = None,
) -> CreationCheck:
    """Check a creation's credentials live, reusing its source scan; refused with 422
    when they fail."""
    from simulate.services.harness_provider import (
        _connector_credential_readiness,
        _scan_required_env_spec,
        scan_parts,
    )

    workspace_id = getattr(workspace, "id", None)

    (
        detected,
        required_files,
        scanned,
        api_keys,
        optional_api_keys,
        nullable_api_keys,
    ) = scan_parts(
        source_analysis
        if isinstance(source_analysis, tuple | list)
        and len(source_analysis) in (3, 4, 5, 6)
        else ([], [], 0, [], [], [])
    )
    prebuild_gate = getattr(source_analysis, "prebuild_gate", None)
    gate_required_envs = list(getattr(source_analysis, "gate_required_envs", ()) or ())
    gate_optional_envs = list(getattr(source_analysis, "gate_optional_envs", ()) or ())
    gate_either_or_groups = [
        list(grp)
        for grp in (getattr(source_analysis, "gate_either_or_groups", ()) or ())
        if isinstance(grp, (list, tuple)) and len(grp) >= 2
    ]
    scan: dict[str, Any] = {
        "detected_connectors": sorted(str(name) for name in detected or []),
        "required_files": sorted(str(name) for name in required_files or []),
        "scanned_files": int(scanned or 0),
        "api_keys": sorted(str(name) for name in api_keys or []),
        "optional_api_keys": sorted(str(name) for name in optional_api_keys or []),
        **(
            {"nullable_api_keys": sorted(str(name) for name in nullable_api_keys)}
            if nullable_api_keys
            else {}
        ),
        **(
            {"gate_required_envs": sorted(str(name) for name in gate_required_envs)}
            if gate_required_envs
            else {}
        ),
        **(
            {"gate_optional_envs": sorted(str(name) for name in gate_optional_envs)}
            if gate_optional_envs
            else {}
        ),
        **(
            {
                "gate_either_or_groups": [
                    sorted(str(name) for name in grp) for grp in gate_either_or_groups
                ]
            }
            if gate_either_or_groups
            else {}
        ),
    }
    preflight_scan = (
        {**scan, "prebuild_gate": dict(prebuild_gate)}
        if isinstance(prebuild_gate, Mapping)
        else scan
    )
    submitted_values = {
        **submitted.secret_set.env,
        **submitted.provider_secrets,
    }
    scan_required_envs, scan_required_choices = _scan_required_env_spec(
        organization, payload, workspace_id=workspace_id
    )
    try:
        passed, report = _run_preflight(
            organization,
            {
                **payload,
                "credential_values": submitted_values,
            },
            scan=preflight_scan,
            workspace_id=workspace_id,
            scan_required_envs=scan_required_envs,
            scan_required_choices=scan_required_choices,
            allow_unchecked_keys=True,
        )
    except Exception as exc:  # noqa: BLE001 - its text may carry a value
        logger.warning("harness_creation_preflight_error error=%s", type(exc).__name__)
        passed, report = False, _report([], [], [], "preflight_error", scan)
    if not passed:
        from simulate.services.agent_version_steps import preflight_failure_message

        raise HostedHarnessError(
            "agent_preflight_failed",
            preflight_failure_message(
                report,
                source_kind=str((payload.get("source") or {}).get("kind") or ""),
            ),
            status_code=422,
            details={
                "attribution": preflight_failure_attribution(report),
                "preflight_report": public_preflight_report(report),
            },
        )
    readiness = _connector_credential_readiness(
        payload,
        scan["detected_connectors"],
        scan["scanned_files"],
        scan["required_files"],
        scan["api_keys"],
        scan["optional_api_keys"],
        scan.get("nullable_api_keys") or (),
        values=submitted_values,
        scan_required_envs=scan_required_envs,
        scan_required_choices=scan_required_choices,
        gate_required_envs=gate_required_envs,
        gate_optional_envs=gate_optional_envs,
        gate_either_or_groups=gate_either_or_groups,
    )
    agent = payload["agent"]
    # A name public config meets (a LiveKit URL) is never asked of the credentials.
    met_by_config = names_met_by_config(agent)
    required = sorted(
        {
            str(item["environment_name"])
            for item in readiness["report"]["requirements"]
            if item.get("required")
        }
        - met_by_config
    )
    model_choices = [
        [name for option in choice.get("options") or () for name in option]
        for choice in readiness["report"].get("credential_choices") or ()
        if choice.get("id") == "model_provider"
    ]
    choices = user_env_choices(
        [names for names in model_choices if not set(names) & set(required)],
        required,
    )
    return CreationCheck(
        report=report,
        required_variable_names=required,
        required_variable_choices=choices or None,
    )


def _connector_agent_type(connector: str) -> str:
    Types = AgentDefinition.AgentTypeChoices
    return (
        Types.TEXT
        if connector in ("retell_chat", "http", "chat_endpoint", "auto", "cua_endpoint")
        else Types.VOICE
    )


def connector_provider(connector: str) -> str:
    """The provider an agent on this connector is stored under."""
    return "retell" if connector == "retell_chat" else connector


def target_identity(
    agent: Mapping[str, Any], authored_direction: str = ""
) -> tuple[str, str, bool | None, bool | None]:
    """A target's assistant id, phone number, inbound (the explicit bool, else its
    call direction, else the authored one) and whether it speaks first."""
    config = agent.get("config") or {}
    explicit_inbound = config.get("inbound")
    direction = (
        str(agent.get("call_direction") or "").strip().lower()
        or str(authored_direction or "").strip().lower()
    )
    if isinstance(explicit_inbound, bool):
        inbound = explicit_inbound
    elif direction in {"inbound", "outbound"}:
        inbound = direction == "inbound"
    else:
        inbound = None
    speaks_first = config.get("target_speaks_first")
    return (
        str(config.get("assistant_id") or config.get("agent_id") or "").strip(),
        str(config.get("phone_number") or "").strip(),
        inbound,
        speaks_first if isinstance(speaks_first, bool) else None,
    )


def lock_agent_production(definition_id: Any) -> None:
    """Serialise every change to which of an agent's versions is production."""
    advisory_xact_lock(f"harness-agent-mirror:{definition_id}")


def advisory_xact_lock(name: str) -> None:
    """Hold a named lock until the current transaction ends."""
    from django.db import connection

    lock_id = int.from_bytes(
        hashlib.sha256(name.encode("utf-8")).digest()[:8], "big", signed=True
    )
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [lock_id])


def _shared_key(payload: Mapping[str, Any]) -> AgentKey | None:
    """What a provider agent environments share is keyed by; ``None`` when each
    environment has its own agent."""
    agent = payload.get("agent") or {}
    connector = str(agent.get("connector") or "")
    if str((payload.get("source") or {}).get("kind") or "") == "remote":
        return None
    if connector == "livekit":
        config = agent.get("config") or {}
        return provider_agent_key(
            "livekit",
            str(config.get("agent_name") or ""),
            _connector_agent_type(connector),
            str(config.get("phone_number") or ""),
            str(config.get("livekit_url") or ""),
        )
    if connector not in _SHARED_CONNECTORS:
        return None
    assistant_id, contact_number, _, _ = target_identity(agent)
    return provider_agent_key(
        connector_provider(connector),
        assistant_id,
        _connector_agent_type(connector),
        contact_number,
    )


def _definition_key(definition: AgentDefinition) -> AgentKey:
    return (
        definition.provider or "",
        definition.assistant_id or "",
        definition.agent_type,
        definition.contact_number or "",
        "",
    )


def _definition_columns(payload: Mapping[str, Any]) -> dict[str, Any]:
    agent = payload.get("agent") or {}
    connector = str(agent.get("connector") or "")
    assistant_id, contact_number, inbound, speaks_first = target_identity(agent)
    return {
        "provider": None if connector == "auto" else connector_provider(connector),
        "assistant_id": assistant_id or None,
        "contact_number": contact_number or None,
        "inbound": True if inbound is None else inbound,
        "target_speaks_first": speaks_first,
        "description": configured_prompt(payload),
    }


def _requested_definition(
    job: HostedHarnessJob, raw_id: Any, connector: str
) -> tuple[AgentDefinition | None, str | None]:
    """The agent a creation names, when it is in the job's ``workspace_scope_q``
    and can run the connector; else why not."""
    try:
        definition_id = uuid.UUID(str(raw_id))
    except (TypeError, ValueError, AttributeError):
        return None, "not_found"
    definition = AgentDefinition.no_workspace_objects.filter(
        workspace_scope_q(job.workspace, job.organization_id),
        id=definition_id,
        organization_id=job.organization_id,
        deleted=False,
    ).first()
    if definition is None:
        return None, "not_found"
    if connector != "auto" and definition.agent_type != _connector_agent_type(
        connector
    ):
        return None, "modality"
    return definition, None


def provider_agent_key(
    provider: str,
    target: str,
    agent_type: str,
    contact_number: str,
    livekit_url: str = "",
) -> AgentKey | None:
    """What one Vapi, Retell or LiveKit agent of a workspace is keyed by, on the
    Agents page and in environment builds alike: the assistant id, or a LiveKit
    agent's name and URL. ``None`` without them."""
    target = str(target or "").strip()
    provider = str(provider or "")
    provider = (
        "livekit" if provider == "livekit_bridge" else connector_provider(provider)
    )
    url = str(livekit_url or "").strip().rstrip("/") if provider == "livekit" else ""
    if provider not in _SHARED_PROVIDER_COLUMNS or not target:
        return None
    if provider == "livekit" and not url:
        return None
    return (
        provider,
        target,
        str(agent_type or ""),
        str(contact_number or "").strip(),
        url,
    )


def lock_provider_agent(
    organization_id: Any, workspace: Workspace | None, key: AgentKey
) -> None:
    """Serialise every making of the agent this key stands for in the workspace's
    ``workspace_scope_q``: no workspace and the default workspace take one lock."""
    provider, target, agent_type, contact_number, url = key
    scope = "default" if workspace is None or workspace.is_default else workspace.pk
    advisory_xact_lock(
        f"harness-agent:{organization_id}:{scope}:{provider}:"
        f"{target}:{agent_type}:{contact_number}" + (f":{url}" if url else "")
    )


def _livekit_agents(organization_id: Any, name: str, url: str):
    """The agents a LiveKit agent name and URL stand for: in a version's settings, or
    on its provider credentials row."""
    from django.db.models import Q

    urls = (url, f"{url}/")
    settings_rows = HarnessAgentVersionRuntime._base_manager.filter(
        organization_id=organization_id,
        agent_payload__config__agent_name=name,
        agent_payload__config__livekit_url__in=urls,
    ).values("agent_definition_id")
    credential_rows = ProviderCredentials._base_manager.filter(
        agent_name=name,
        server_url__in=urls,
        agent_version__isnull=False,
    ).values("agent_version__agent_definition_id")
    return Q(id__in=settings_rows) | Q(id__in=credential_rows)


def lock_provider_identity(
    organization_id: Any,
    workspace_id: Any,
    key: AgentKey,
    *,
    lock: bool = True,
) -> tuple[bool, Workspace | None]:
    """The workspace whose scope this assistant or LiveKit agent is looked up in, and,
    with ``lock``, the lock every making of its agent takes, held until this
    transaction ends. The Agents page and a build both take it through here, so they
    name one lock. False, and no lock, when the workspace is gone."""
    from accounts.models import Workspace

    workspace = (
        Workspace._base_manager.filter(id=workspace_id).first()
        if workspace_id
        else None
    )
    if workspace_id and workspace is None:
        return False, None
    workspace = scope_workspace(workspace, organization_id)
    if lock:
        lock_provider_agent(organization_id, workspace, key)
    return True, workspace


def provider_agent(
    organization_id: Any,
    workspace_id: Any,
    key: AgentKey,
    *,
    lock: bool = True,
    owners: tuple[str, ...] | None = None,
) -> AgentDefinition | None:
    """The agent of this assistant or LiveKit agent in the workspace, connected on the
    Agents page or made by an environment, connected first, then oldest; with ``lock``,
    under a lock no other making of it passes until this transaction commits.
    ``owners`` narrows it to agents of those owners."""
    from django.db.models import Q

    provider, target, agent_type, contact_number, url = key
    found, workspace = lock_provider_identity(
        organization_id, workspace_id, key, lock=lock
    )
    if not found:
        return None
    owned = HarnessAgentVersionRuntime._base_manager.filter(
        organization_id=organization_id,
        agent_payload__definition_owner__in=owners or ("environment", CONNECTED_OWNER),
    ).values("agent_definition_id")
    number = (
        Q(contact_number=contact_number)
        if contact_number
        else Q(contact_number__isnull=True) | Q(contact_number="")
    )
    identity = (
        _livekit_agents(organization_id, target, url)
        if provider == "livekit"
        else Q(assistant_id=target)
    )
    connected = HarnessAgentVersionRuntime._base_manager.filter(
        agent_definition_id=OuterRef("pk"),
        agent_payload__definition_owner=CONNECTED_OWNER,
    )
    candidates = AgentDefinition.no_workspace_objects.filter(
        number,
        identity,
        workspace_scope_q(workspace, organization_id),
        organization_id=organization_id,
        provider__in=_SHARED_PROVIDER_COLUMNS[provider],
        agent_type=agent_type,
        deleted=False,
        id__in=owned,
    )
    if owners is not None and CONNECTED_OWNER not in owners:
        # An agent also connected on the Agents page is a connected one.
        candidates = candidates.filter(~Exists(connected))
    return (
        candidates.alias(_connected=Exists(connected))
        .order_by("-_connected", "created_at")
        .first()
    )


def _shared_definition(
    job: HostedHarnessJob, key: AgentKey, *, environment_only: bool = False
) -> AgentDefinition | None:
    """The agent of this assistant, under a lock no other creation of it, and no
    Agents-page connect of it, passes until this one commits. With
    ``environment_only``, only one made by environments."""
    return provider_agent(
        job.organization_id,
        job.workspace_id,
        key,
        owners=("environment",) if environment_only else None,
    )


def _provider_identifiers(connector: str, config: Mapping[str, Any]):
    """The non-secret target identifiers a version's provider row carries."""
    if connector == "livekit":
        agent_name = str(config.get("agent_name") or "").strip()
        return (
            ProviderCredentialsInput(provider="livekit", livekit_agent_name=agent_name)
            if agent_name
            else None
        )
    assistant_id = target_identity({"config": config})[0]
    if connector not in _SHARED_CONNECTORS or not assistant_id:
        return None
    return ProviderCredentialsInput(
        provider=connector_provider(connector),
        assistant_id=assistant_id,
    )


# The version a creation's admission resolved when it named none: its review
# reads that version, so the bind builds it too. Written by the server only.
ADMITTED_VERSION_KEY = "admitted_agent_version_id"


def _lock_agent(definition_id: Any) -> None:
    """Lock a live agent's row until the transaction ends; 404 when it is gone."""
    if not (
        AgentDefinition._base_manager.select_for_update()
        .filter(id=definition_id, deleted=False)
        .exists()
    ):
        raise HostedHarnessError(
            "agent_not_found", "that agent no longer exists", status_code=404
        )


def version_of(definition_id: Any, version_id: Any) -> AgentVersion:
    """Exactly this version of the agent; 404 when it is not one of its versions."""
    version = AgentVersion.no_workspace_objects.filter(
        id=version_id, agent_definition_id=definition_id
    ).first()
    if version is None:
        raise HostedHarnessError(
            "version_not_found",
            "that version is not one of this agent's",
            status_code=404,
        )
    return version


def _named_version(
    definition: AgentDefinition,
    metadata: dict[str, Any],
    key: str = "agent_version_id",
) -> AgentVersion | None:
    _lock_agent(definition.id)
    requested = metadata.get(key)
    if not requested:
        return None
    return version_of(definition.id, requested)


def _runtime_label(runtime: HarnessAgentVersionRuntime) -> str:
    version = getattr(runtime, "agent_version", None)
    if version is None:
        return "This version"
    return version.version_name or f"v{version.version_number}"


def version_not_ready_message(runtime: HarnessAgentVersionRuntime) -> str:
    """Clear status-specific message when a version isn't ready for production or building."""
    if runtime.preflight_status == Status.PENDING:
        from simulate.services.agent_version_steps import STEP_READING, check_step

        label = _runtime_label(runtime)
        if check_step(runtime) == STEP_READING:
            return (
                f"{label} is still being read, so nothing was built. Build again"
                " once the read finishes; it usually takes a few minutes."
            )
        return (
            f"{label} is still being checked, so nothing was built. Build again"
            " once the check passes."
        )
    if runtime.preflight_status == Status.DISCARDED:
        return "This version was discarded and can't be used."
    from simulate.services.agent_version_steps import check_failure

    failure = check_failure(runtime)
    detail = str((failure or {}).get("message") or "").strip()
    if detail:
        return f"This version failed its check: {detail}"
    return "This version failed its check; fix the issue and retry the check first."


def _require_ready(
    runtime: HarnessAgentVersionRuntime | None, *, job_id: Any = None
) -> None:
    """Refuse a version whose check hasn't passed, or one an environment other than
    ``job_id`` is still reading."""
    from simulate.services.agent_version_steps import STEP_READING, check_step
    from simulate.services.harness_design_review import reading_environment

    if runtime is None:
        return
    if runtime.preflight_status not in (Status.PASSED, Status.LEGACY):
        raise HostedHarnessError(
            "version_not_ready",
            version_not_ready_message(runtime),
            status_code=409,
            details={
                "preflight_status": runtime.preflight_status,
                "check_step": check_step(runtime),
            },
        )
    reader = reading_environment(
        runtime.agent_version_id,
        organization_id=runtime.organization_id,
        workspace_id=runtime.workspace_id,
        exclude_job_id=job_id,
    )
    if reader is not None:
        where = (
            f'the environment "{reader["name"]}"'
            if reader["name"]
            else "another environment in your organization"
        )
        raise HostedHarnessError(
            "version_not_ready",
            f"{_runtime_label(runtime)} is still being read for {where}, so nothing"
            " was built. Build again once the read finishes; it usually takes a few"
            " minutes.",
            status_code=409,
            details={
                "preflight_status": runtime.preflight_status,
                "check_step": STEP_READING,
                "reading_environment": reader,
            },
        )


# How a bound version must be ready, one value per rule a build has: a build naming
# a connected agent, a build held until the version it names passes its check, a
# build reusing one, and a build of an environment's own agent.
READY_NAMED = "named"
READY_HELD = "held"
READY_REUSED = "reused"
READY_ENVIRONMENT = "environment"


@dataclass(frozen=True)
class BoundVersion:
    definition: AgentDefinition
    version: AgentVersion
    runtime: HarnessAgentVersionRuntime | None


def bind_version(
    definition_id: Any,
    version_id: Any,
    *,
    organization_id: Any,
    readiness: str,
    job_id: Any = None,
) -> BoundVersion:
    """The one bind step of a build: exactly ``version_id`` of the agent, never a
    version chosen again here. The agent's row is locked first, and locked again
    where the caller already holds it, which waits on nothing. No runtime row is
    locked here: the version's runtime row is read as it stands, so a bind never
    waits on a second runtime row of the agent. A caller that holds no other
    runtime row of the agent locks that row itself, after the agent's. The version
    is checked as ``readiness`` says:

    - ``named``: what was found about the agent is confirmed, and the version's
      check passed (or it is legacy); a version with no runtime row passes.
    - ``held``: as ``named``, and a check still pending passes too: the build is
      started only once it passes.
    - ``reused``: the version's check passed (or it is legacy); a version with no
      runtime row passes. A version still being read or checked is refused.
    - Under every rule, a version another environment is still reading is refused
      once its check passed; ``job_id`` is the build's own job, never counted.
    - ``environment``: a runtime row whose check passed (or is legacy).

    In ``named`` and ``reused``, a version whose legacy row lists credential names but
    holds no values of its own is refused too."""
    from simulate.services.agent_connect import require_found_check

    definition = (
        AgentDefinition._base_manager.select_for_update()
        .filter(id=definition_id, organization_id=organization_id, deleted=False)
        .first()
    )
    if definition is None:
        raise HostedHarnessError(
            "agent_not_found", "that agent no longer exists", status_code=404
        )
    version = version_of(definition.id, version_id)
    runtime = _side_row(version.id)
    if readiness == READY_ENVIRONMENT:
        if runtime is None:
            raise HostedHarnessError(
                "version_not_buildable",
                "This agent version can't be built from here",
                status_code=409,
            )
        _require_ready(runtime, job_id=job_id)
        # An environment bound to the agent is use of it.
        _touch_agent(definition.id)
        return BoundVersion(definition, version, runtime)
    if readiness in (READY_NAMED, READY_HELD):
        require_found_check(definition)
        if not (
            readiness == READY_HELD
            and runtime is not None
            and runtime.preflight_status == Status.PENDING
        ):
            _require_ready(runtime, job_id=job_id)
    elif readiness == READY_REUSED:
        _require_ready(runtime, job_id=job_id)
    else:
        raise ValueError(f"unknown readiness {readiness!r}")
    names = names_without_values(runtime)
    if names:
        raise HostedHarnessError(
            "credential_missing",
            LEGACY_VERSION_REFUSAL,
            status_code=422,
            details={"names": names},
        )
    # An environment bound to the agent is use of it; recording an older version
    # at build time leaves the agent itself untouched.
    if not recorded_at_build(runtime):
        _touch_agent(definition.id)
    return BoundVersion(definition, version, runtime)


def _bind_environment_agent(
    job: HostedHarnessJob, definition: AgentDefinition, metadata: dict[str, Any]
) -> AgentVersion:
    version = _named_version(definition, metadata)
    if version is None:
        raise HostedHarnessError(
            "version_not_found",
            "that version is not one of this agent's",
            status_code=404,
        )
    # Held until the pin is saved, so a discard of the version waits for it. The
    # agent's row is held already, and this is the only runtime row taken.
    _side_row(version.id, lock=True)
    bound = bind_version(
        definition.id,
        version.id,
        organization_id=job.organization_id,
        readiness=READY_ENVIRONMENT,
        job_id=job.id,
    )
    # An environment bind refuses a version with no runtime row.
    runtime = cast(HarnessAgentVersionRuntime, bound.runtime)
    payload = copy.deepcopy(job.payload)
    apply_agent_version(payload, runtime)
    metadata.update(
        agent_definition_owner="environment",
        agent_definition_id=str(definition.id),
        build_agent_version_id=str(version.id),
    )
    job.agent_version = version
    job.payload = {**payload, "metadata": metadata}
    job.save(update_fields=["agent_version", "payload", "updated_at"])
    logger.info(
        "harness_environment_agent_bound job=%s definition=%s version=%s names=%d",
        job.id,
        definition.id,
        version.id,
        len(payload["agent"]["secret_refs"]),
    )
    return version


def _agent_has_no_version() -> HostedHarnessError:
    return HostedHarnessError(
        "agent_has_no_version",
        "This agent has no version to build from yet",
        status_code=409,
    )


def reused_key_refusal(
    runtime: HarnessAgentVersionRuntime | None, agent: Mapping[str, Any]
) -> HostedHarnessError | None:
    """The refusal of a run that reuses an agent whose version row was recorded at
    build, on any connector whose keys the row holds (Vapi, Retell, LiveKit). A
    reused agent's job is never the build made from that row, so the row lends it no
    key and the run could not reach its target. None for any other row, or for a
    connector that needs none of the row's keys. It names the keys, never values."""
    if runtime is None or not recorded_at_build(runtime):
        return None
    connector = str(agent.get("connector") or "").strip().lower()
    stored_connector = str((runtime.agent_payload or {}).get("connector") or "")
    if connector in ("", "auto") and stored_connector in SETTLED_PROVIDER_CONNECTORS:
        # As the bind settles it: the build runs the connector its version has.
        connector = stored_connector
    needed = sorted(
        set(CONNECTOR_ALIASES.get(connector, ()))
        & set(version_credential_names(runtime))
    )
    if not needed:
        return None
    one = len(needed) == 1
    return HostedHarnessError(
        "provider_credentials_missing",
        f"This agent's {', '.join(needed)} {'is' if one else 'are'} kept for runs"
        " built from its saved version, so this run can't use"
        f" {'it' if one else 'them'} and wasn't started. Start the run from the"
        " agent's version on the Agents page.",
        status_code=422,
        details={"names": needed},
    )


def _bind_connected_agent(
    job: HostedHarnessJob,
    definition: AgentDefinition,
    metadata: dict[str, Any],
    *,
    reused: bool = False,
    version_id: Any = None,
    hold_row: bool = True,
    claimed_version_id: Any = None,
) -> AgentVersion:
    """Pin a new environment to a connected agent's version: the one admission
    matched (``version_id``), else the one the creation names (or the one its
    admission resolved), else production. The environment takes the version's source
    and credential names and writes nothing to the agent; it stays pinned unless the
    creation asks to follow production. A reused agent's version is bound only once
    its check passed (or it is legacy): one still being read or checked, failed or
    discarded is refused. A LiveKit or phone version
    with no stored settings is refused too, named or not and however its agent was
    made. Either way, a version whose legacy row lists credential names but holds no
    values of its own is refused. ``hold_row`` is False where the transaction may
    hold an entry row of the agent it claimed: the bound version's row is then read,
    never waited on. ``claimed_version_id`` names the version whose entry row the
    transaction claimed: the bound version's row is then locked only when it is
    that row."""
    version: AgentVersion | None
    if version_id is not None:
        _lock_agent(definition.id)
        version = version_of(definition.id, version_id)
    else:
        # Never production again once admission resolved it: it may have moved since.
        version = (
            _named_version(definition, metadata)
            or _named_version(definition, metadata, ADMITTED_VERSION_KEY)
            or (
                _production_version(definition.id)
                if reused
                else definition.active_version or definition.latest_version
            )
        )
    if version is None:
        raise _agent_has_no_version()
    if claimed_version_id is not None:
        # Holding the claimed row, the bind never waits on a second one.
        hold_row = str(claimed_version_id) == str(version.id)
    from simulate.services.harness_held_builds import held_version_id

    if reused:
        readiness = READY_REUSED
    elif held_version_id(job) == str(version.id):
        readiness = READY_HELD
    else:
        readiness = READY_NAMED
    return _bind_connected_version(
        job,
        definition.id,
        version,
        metadata,
        readiness=readiness,
        hold_row=hold_row,
    )


def _bind_connected_version(
    job: HostedHarnessJob,
    definition_id: Any,
    version: AgentVersion,
    metadata: dict[str, Any],
    *,
    readiness: str,
    hold_row: bool,
) -> AgentVersion:
    """Bind a connected agent's version through ``bind_version``, its agent's row
    locked already, and write the job: the version's source, its credential names
    and its pin."""
    from simulate.services.hosted_harness_gateway import _effective_connector

    payload = job.payload
    agent = dict(payload.get("agent") or {})
    # Held until the pin is saved, so a discard of the version waits for it; never
    # after an entry claim, so the bind never waits on a second runtime row of the
    # agent while it holds the claimed one.
    runtime = _side_row(version.id, lock=hold_row)
    reused = readiness == READY_REUSED
    # A row a build recorded binds only the build the server made from it. Anything
    # else is told so here (409), or, for an agent reused on its source or key, binds
    # no name of it, as before the row was recorded: its values are withheld at the
    # read either way (``version_values_for``). A reused agent whose connector needs
    # keys the row holds is refused below (``reused_key_refusal``).
    lent = not recorded_at_build(runtime) or built_from(job, runtime)
    if not lent and not reused:
        raise _recorded_build_refused(
            version_build_refusal(definition_id, runtime) or VERSION_UNCHECKED
        )
    # Read as the launch reads it: `auto` with a LiveKit URL is LiveKit.
    connector = _effective_connector(payload, agent.get("secret_refs") or {})
    if runtime is None and connector in CONFIGURED_CONNECTORS:
        from simulate.services.harness_provider import _named_version_unbuildable

        # Nothing stored for the version's worker or number: the request's own
        # settings never stand in for it. Refused as the checks refuse it.
        raise _named_version_unbuildable(version, VERSION_UNCHECKED)
    bound = bind_version(
        definition_id,
        version.id,
        organization_id=job.organization_id,
        readiness=readiness,
        job_id=job.id,
    )
    definition, runtime = bound.definition, bound.runtime
    lent = not recorded_at_build(runtime) or built_from(job, runtime)
    source = dict(payload.get("source") or {})
    if runtime is not None and runtime.source_kind in (
        HarnessAgentVersionRuntime.SourceKind.GITHUB,
        HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
        HarnessAgentVersionRuntime.SourceKind.BUNDLE,
    ):
        access = (runtime.agent_payload or {}).get("source_access") or {}
        source = {
            **source,
            "kind": str(runtime.source_kind),
            **{name: value for name, value in (runtime.source or {}).items() if value},
            **{
                name: access[name]
                for name in ("visibility", "installation_id")
                if access.get(name)
            },
        }
    names = version_credential_names(runtime) if runtime is not None and lent else []
    stored = (runtime.agent_payload or {}) if runtime is not None else {}
    if runtime is not None and lent and runtime.source_kind in CONFIGURED_CONNECTORS:
        # Bind the selected version's block, even if production moved after admission.
        bound_payload = dict(payload)
        apply_agent_version(bound_payload, runtime)
        agent = bound_payload["agent"]
    stored_connector = str(stored.get("connector") or "")
    if (
        str(agent.get("connector") or "auto").strip().lower() == "auto"
        and stored_connector in SETTLED_PROVIDER_CONNECTORS
    ):
        # Settled when the version was checked; the build runs what its version is.
        agent["connector"] = stored_connector
    if reused and not lent:
        # The creation refuses this before anything is written; this is the backstop.
        refusal = reused_key_refusal(runtime, agent)
        if refusal is not None:
            raise refusal
    metadata.update(
        agent_definition_owner=CONNECTED_OWNER,
        agent_definition_id=str(definition.id),
        build_agent_version_id=str(version.id),
    )
    metadata.setdefault(POLICY_KEY, POLICY_PINNED)
    job.agent_version = version
    job.payload = {
        **payload,
        "source": source,
        "agent": {
            **agent,
            "secret_refs": {name: agent_version_secret_ref(name) for name in names},
        },
        "metadata": metadata,
    }
    job.save(update_fields=["agent_version", "payload", "updated_at"])
    logger.info(
        "harness_environment_agent_bound job=%s definition=%s version=%s names=%d",
        job.id,
        definition.id,
        version.id,
        len(names),
    )
    return version


def uses_repository_agent(payload: Mapping[str, Any]) -> bool:
    """Whether a build's agent is its repository's own code (connector ``auto``, or a
    settled voice provider connector with no assistant id), so it shares the
    repository's connected agent. A build that reaches its agent through a connector
    (LiveKit, a phone line, an assistant) keeps an agent of its own, typed for that
    connector. Reuse and binding both decide with this."""
    agent = payload.get("agent") or {}
    connector = str(agent.get("connector") or "auto").strip().lower()
    return connector == "auto" or (
        connector in SETTLED_PROVIDER_CONNECTORS and _shared_key(payload) is None
    )


def _repository_agent_compatible(
    definition: AgentDefinition,
    connector: str,
) -> bool:
    """Whether an existing repository connected agent is compatible with a build's
    connector.

    For ``auto``, any repository connected agent is compatible. For a settled or
    explicit voice provider connector (``vapi`` or ``retell``), the agent's
    production version must already carry that connector — or the agent must be
    ``VOICE`` with matching or unset provider — and that version must hold the
    connector's required provider key. Otherwise reuse and source binding fall
    back to the own-agent path so an incompatible repository agent does not
    overwrite the submitted connector or drop its credentials.
    """
    normalized = str(connector or "auto").strip().lower()
    if normalized not in SETTLED_PROVIDER_CONNECTORS:
        return True
    version = _production_version(definition.id)
    if version is None:
        return False
    runtime = _side_row(version.id)
    if runtime is None:
        return False
    runtime_connector = (
        str((runtime.agent_payload or {}).get("connector") or "auto").strip().lower()
    )
    provider = connector_provider(normalized)
    connector_matches = runtime_connector == normalized or (
        definition.agent_type == AgentDefinition.AgentTypeChoices.VOICE
        and (not definition.provider or definition.provider == provider)
    )
    if not connector_matches:
        return False
    required_aliases = CONNECTOR_ALIASES.get(normalized, ())
    if not required_aliases:
        return True
    try:
        stored = version_values_for(
            values_row(definition.organization_id, version.id),
            version.id,
            job=None,
        )
        present = {alias for alias, value in stored.items() if value}
    except Exception:  # noqa: BLE001 - unreadable credentials fail closed
        logger.warning(
            "harness_repository_agent_credentials_unreadable version=%s",
            version.id,
        )
        return False
    return all(alias in present for alias in required_aliases)


def agent_type_fixed(definition_id: Any, agent_type: str) -> bool:
    """Whether an agent keeps its type against ``agent_type``: a document of another
    type is stored for it, or it has run calls."""
    Types = AgentDefinition.AgentTypeChoices
    stored = AgentVersionSetup.no_workspace_objects.filter(
        agent_version__agent_definition_id=definition_id,
        status=AgentVersionSetup.Status.STORED,
    )
    other = (
        stored.exclude(agent_type=Types.VOICE)
        if agent_type == Types.VOICE
        else stored.filter(agent_type=Types.VOICE)
    )
    return (
        other.exists()
        or CallExecution.all_objects.filter(
            test_execution__agent_definition_id=definition_id
        ).exists()
    )


def set_agent_type(
    definition_id: Any, agent_type: str, version_ids: Iterable[Any] | None = None
) -> None:
    """Give an agent ``agent_type``, with the type in its versions' snapshots (all of
    them, or only ``version_ids``). Only the type key of a snapshot is written."""
    AgentDefinition.no_workspace_objects.filter(id=definition_id).exclude(
        agent_type=agent_type
    ).update(agent_type=agent_type, updated_at=timezone.now())
    versions = AgentVersion.no_workspace_objects.filter(
        agent_definition_id=definition_id
    )
    if version_ids is not None:
        versions = versions.filter(id__in=list(version_ids))
    versions.filter(
        ~Q(configuration_snapshot__agent_type=str(agent_type))
        | Q(configuration_snapshot__agent_type__isnull=True)
    ).update(
        configuration_snapshot=RawSQL(
            "jsonb_set(COALESCE(configuration_snapshot, '{}'::jsonb),"
            " '{agent_type}', %s::jsonb)",
            (json.dumps(str(agent_type)),),
            output_field=JSONField(),
        )
    )


def _set_agent_provider(definition_id: Any, provider: str) -> None:
    """Give an agent with no provider ``provider``, and mirror it on snapshots that
    have none. Only the provider key of a snapshot is written."""
    AgentDefinition.no_workspace_objects.filter(id=definition_id).filter(
        Q(provider__isnull=True) | Q(provider="")
    ).update(provider=provider, updated_at=timezone.now())
    versions = AgentVersion.no_workspace_objects.filter(
        agent_definition_id=definition_id
    )
    versions.filter(
        Q(configuration_snapshot__provider__isnull=True)
        | Q(configuration_snapshot__provider="")
    ).update(
        configuration_snapshot=RawSQL(
            "jsonb_set(COALESCE(configuration_snapshot, '{}'::jsonb),"
            " '{provider}', %s::jsonb)",
            (json.dumps(str(provider)),),
            output_field=JSONField(),
        )
    )


def align_repo_agent_type(definition_id: Any, modality: str) -> bool:
    """Give a repository agent the type its code was authored as, while nothing has
    fixed it yet (``agent_type_fixed``). True when the agent has that type now. A
    provider agent, an environment's own agent, or an agent whose type is fixed
    keeps its type, so a run of another type is refused."""
    Types = AgentDefinition.AgentTypeChoices
    wanted = {"voice": Types.VOICE, "text": Types.TEXT}.get(modality)
    if wanted is None:
        return False
    with transaction.atomic():
        definition = (
            AgentDefinition.no_workspace_objects.select_for_update()
            .filter(id=definition_id, deleted=False)
            .only("id", "agent_type", "provider")
            .first()
        )
        if definition is None:
            return False
        if definition.agent_type == wanted:
            return True
        repository_agent = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=definition.id,
            trigger=Trigger.CONNECT,
            source_kind__in=(
                HarnessAgentVersionRuntime.SourceKind.GITHUB,
                HarnessAgentVersionRuntime.SourceKind.ARCHIVE,
            ),
            agent_payload__definition_owner=CONNECTED_OWNER,
        ).exists()
        if definition.provider or not repository_agent:
            return False
        if agent_type_fixed(definition.id, wanted):
            return False
        set_agent_type(definition.id, wanted)
    logger.info(
        "harness_agent_type_aligned definition=%s from=%s to=%s",
        definition.id,
        definition.agent_type,
        wanted,
    )
    return True


MATCH_NAMED = "named"
MATCH_PROVIDER = "provider"
MATCH_REPOSITORY = "repository"


@dataclass(frozen=True)
class AdmittedMatch:
    """What a creation's admission matched, held in memory until its creation hook
    binds it; never written to the job. ``named``: the connected agent the creation
    names. ``provider``: the agent of the assistant or LiveKit agent ``key`` stands
    for. ``repository``: the connected agent of ``source`` (repository, folder,
    branch and entry), with the default branch admission resolved or warmed."""

    kind: str
    definition_id: Any
    version_id: Any
    key: AgentKey | None = None
    source: Mapping[str, Any] | None = None
    default_branch: Any = None


def named_match(runtime: HarnessAgentVersionRuntime) -> AdmittedMatch:
    """The match of a creation naming a connected agent: the version admission read."""
    return AdmittedMatch(
        kind=MATCH_NAMED,
        definition_id=runtime.agent_definition_id,
        version_id=runtime.agent_version_id,
    )


def reuse_candidate(
    organization_id: Any, workspace_id: Any, payload: Mapping[str, Any]
) -> tuple[AgentDefinition, AdmittedMatch] | None:
    """The connected agent a creation naming no agent reuses because its source or
    assistant already has one, with what it matched on, read from the request as
    submitted. No version is chosen yet. None when it has none, or when the agent
    there was made by environments."""
    from simulate.services.agent_connect import (
        _warm_default_branch,
        build_connect_source,
        existing_connected_agent,
    )
    from simulate.services.agent_version_steps import reading_enabled
    from simulate.services.harness_versioning.versions import versioning_enabled

    metadata = payload.get("metadata") or {}
    if (
        not versioning_enabled()
        or metadata.get("agent_definition_id")
        or metadata.get("adaptation")
    ):
        return None
    key = _shared_key(payload)
    if key is not None:
        found = provider_agent(organization_id, workspace_id, key, lock=False)
        if found is None or environment_owned(found.id):
            return None
        return found, AdmittedMatch(
            kind=MATCH_PROVIDER, definition_id=found.id, version_id=None, key=key
        )
    if not (reading_enabled() and uses_repository_agent(payload)):
        return None
    source = build_connect_source(payload)
    if source is None:
        return None
    # Resolved here, outside any lock, so the bind never asks GitHub.
    default_branch = _warm_default_branch(organization_id, workspace_id, source)
    found_pair = existing_connected_agent(
        organization_id, workspace_id, source, default_branch=default_branch
    )
    if found_pair is None:
        return None
    definition = found_pair[0]
    connector = (
        str((payload.get("agent") or {}).get("connector") or "auto").strip().lower()
    )
    if not _repository_agent_compatible(definition, connector):
        return None
    return definition, AdmittedMatch(
        kind=MATCH_REPOSITORY,
        definition_id=definition.id,
        version_id=None,
        source=source,
        default_branch=default_branch,
    )


def admit_reuse(
    organization_id: Any, workspace_id: Any, payload: Mapping[str, Any]
) -> tuple[AdmittedMatch, HarnessAgentVersionRuntime] | None:
    """The match of a creation naming no agent that reuses a connected agent, and the
    runtime row of the version it builds: production, else the latest. None when
    nothing is reused, when the agent there was made by environments, or when that
    version can't be built from here."""
    candidate = reuse_candidate(organization_id, workspace_id, payload)
    if candidate is None:
        return None
    definition, match = candidate
    version = _production_version(definition.id)
    runtime = _side_row(version.id) if version is not None else None
    if runtime is None or runtime.preflight_status in (
        Status.FAILED,
        Status.DISCARDED,
    ):
        return None
    if version_build_refusal(definition.id, runtime) is not None:
        return None
    return replace(match, version_id=runtime.agent_version_id), runtime


def reused_agent_version(
    organization_id: Any, workspace_id: Any, payload: Mapping[str, Any]
) -> tuple[HarnessAgentVersionRuntime | None, HostedHarnessError | None]:
    """What a creation naming no agent reuses: the version's row when it builds from
    here (``reused_agent_runtime``), and the refusal the bind would answer when the
    agent's production row was recorded at build and holds keys the creation's
    connector needs (``reused_key_refusal``). The bind finds the agent the same way
    but takes any production row, so the refusal is asked of every row it binds."""
    candidate = reuse_candidate(organization_id, workspace_id, payload)
    if candidate is None:
        return None, None
    definition, _match = candidate
    version = _production_version(definition.id)
    runtime = _side_row(version.id) if version is not None else None
    buildable = (
        runtime
        if (
            runtime is not None
            and runtime.preflight_status not in (Status.FAILED, Status.DISCARDED)
            and version_build_refusal(definition.id, runtime) is None
        )
        else None
    )
    # A creation naming a version binds that one, not production: left to the bind.
    named = (payload.get("metadata") or {}).get("agent_version_id")
    agent = payload.get("agent") or {}
    refusal = None if named else reused_key_refusal(runtime, agent)
    return buildable, refusal


def reused_agent_runtime(
    organization_id: Any, workspace_id: Any, payload: Mapping[str, Any]
) -> HarnessAgentVersionRuntime | None:
    """The version a creation naming no agent builds because its source or assistant
    already has a connected agent: production, else the latest. None when it has
    none, or when the agent there was made by environments."""
    admitted = admit_reuse(organization_id, workspace_id, payload)
    return admitted[1] if admitted is not None else None


def reused_agent_definition(
    organization_id: Any, workspace_id: Any, payload: Mapping[str, Any]
) -> AgentDefinition | None:
    """The connected agent a creation naming no agent reuses because its source or
    assistant already has one. None when it has none, or when the agent there was
    made by environments."""
    candidate = reuse_candidate(organization_id, workspace_id, payload)
    return candidate[0] if candidate is not None else None


def _production_version(definition_id: Any) -> AgentVersion | None:
    """An agent's production version, else its latest, in whatever workspace."""
    versions = AgentVersion.no_workspace_objects.filter(
        agent_definition_id=definition_id
    ).order_by("-version_number")
    return (
        versions.filter(status=AgentVersion.StatusChoices.ACTIVE).first()
        or versions.first()
    )


def replacing_parent_choices(
    runtime: Any,
    payload: dict[str, Any] | None,
    *,
    pending: bool,
) -> bool:
    """Return True only when runtime.required_variable_choices holds an inherited parent copy."""
    mark = (payload or {}).get(REQUIRED_NAMES_FROM_PARENT)
    if mark is True:
        return True
    if mark is False:
        return False
    return pending and getattr(runtime, "parent_id", None) is not None


def _write_preflight_pass(
    runtime: HarnessAgentVersionRuntime,
    *,
    report: Mapping[str, Any] | None,
    required_variable_names: Iterable[str] | None = None,
    required_variable_choices: Iterable[Iterable[str]] | None = None,
    only_if_pending: bool = False,
) -> bool:
    """Canonical write path for marking a runtime row's preflight PASSED.

    Preserves reading-owned ``_KEPT_REPORT_KEYS`` and always sets
    ``preflight_status``, ``preflighted_at``, ``preflight_report``, and ``updated_at``
    together.
    """
    now = timezone.now()
    kept = {
        name: value
        for name, value in (runtime.preflight_report or {}).items()
        if name in _KEPT_REPORT_KEYS
    }
    merged_report = (
        {**kept, **(dict(report) if report is not None else {})}
        if (kept or report is not None)
        else None
    )
    finished: dict[str, Any] = {
        "preflight_status": Status.PASSED,
        "preflighted_at": now,
        "preflight_report": merged_report,
        "updated_at": now,
    }
    replacing_parent = replacing_parent_choices(
        runtime,
        runtime.agent_payload,
        pending=True,
    )
    if required_variable_names is not None:
        required, own_payload = merge_required_names(
            getattr(runtime, "required_variable_names", None),
            dict(runtime.agent_payload or {}),
            required_variable_names,
            pending=True,
        )
        finished["required_variable_names"] = required
        if own_payload is not None:
            finished["agent_payload"] = own_payload
    if required_variable_choices or (
        replacing_parent and required_variable_names is not None
    ):
        finished["required_variable_choices"] = merged_choices(
            runtime,
            required_variable_choices or (),
            finished.get(
                "required_variable_names",
                getattr(runtime, "required_variable_names", None),
            ),
            replace=replacing_parent,
        )
    rows = HarnessAgentVersionRuntime.no_workspace_objects.filter(id=runtime.id)
    if only_if_pending:
        rows = rows.filter(preflight_status=Status.PENDING)
    updated = rows.update(**finished)
    if updated:
        runtime.preflight_status = Status.PASSED
        runtime.preflighted_at = now
        runtime.preflight_report = merged_report
        runtime.updated_at = now
        if "required_variable_names" in finished:
            runtime.required_variable_names = finished["required_variable_names"]
        if "required_variable_choices" in finished:
            runtime.required_variable_choices = finished["required_variable_choices"]
        if "agent_payload" in finished:
            runtime.agent_payload = finished["agent_payload"]
        schedule_agent_runtime_update(runtime, state=Status.PASSED)
    return bool(updated)


def _pass_from_creation(version: AgentVersion, check: CreationCheck) -> None:
    """A connected agent's first version made by a build passes on the build's own
    credential check, and is the agent's production version."""
    runtime = _side_row(version.id, lock=True)
    if runtime is None:
        return
    _write_preflight_pass(
        runtime,
        report=check.report,
        required_variable_names=getattr(check, "required_variable_names", None),
        required_variable_choices=check.required_variable_choices,
    )
    make_production(version, only_if_none=True)


def pass_from_probes(
    version: AgentVersion,
    probes: Iterable[Mapping[str, Any]],
) -> HarnessAgentVersionRuntime | None:
    """Mark a pending version PASSED after live resume probes verified every touched input.

    Persists the canonical ``_report`` shape (names, statuses, and closed-set reason
    codes only — never raw probe messages), preserves any parent ``source_scan``, and
    records ``preflighted_at``.
    """
    runtime = _side_row(version.id, lock=True)
    if runtime is None:
        return None
    if runtime.preflight_status != Status.PENDING:
        return cast(HarnessAgentVersionRuntime, runtime)
    probe_items = list(probes)
    report = _report(
        checks=[
            {
                "id": "credentials_valid",
                "label": "Credentials validated",
                "status": "passed",
                "missing": [],
            }
        ],
        missing=[],
        probe=probe_items,
        error=None,
        scan=_parent_scan(runtime),
    )
    _write_preflight_pass(runtime, report=report, only_if_pending=True)
    return cast(HarnessAgentVersionRuntime, runtime)


def _bind_source_agent(
    job: HostedHarnessJob,
    *,
    submitted: SubmittedCredentials,
    check: CreationCheck,
    user: Any,
    repository_id: int | None,
) -> AgentVersion | None:
    """Bind a GitHub build to the connected agent of its source, made here with the
    build's values when there is none. None while readings are off, or for another
    source."""
    from simulate.services.agent_connect import (
        build_connect_source,
        connect_checked_source,
    )
    from simulate.services.agent_version_steps import reading_enabled
    from simulate.services.hosted_harness import _derive_name_from_job

    payload = job.payload
    source = build_connect_source(payload, repository_id)
    if source is None or not reading_enabled():
        return None
    if not uses_repository_agent(payload):
        return None
    connector = (
        str((payload.get("agent") or {}).get("connector") or "auto").strip().lower()
    )
    if connector in SETTLED_PROVIDER_CONNECTORS:
        from simulate.services.agent_connect import (
            _warm_default_branch,
            existing_connected_agent,
        )

        default_branch = _warm_default_branch(
            job.organization_id, job.workspace_id, source
        )
        existing = existing_connected_agent(
            job.organization_id,
            job.workspace_id,
            source,
            default_branch=default_branch,
        )
        if existing is not None and not _repository_agent_compatible(
            existing[0], connector
        ):
            return None
    metadata = dict(payload.get("metadata") or {})
    name = metadata.get("agent_name") or metadata.get("name")
    connected = connect_checked_source(
        organization=job.organization,
        workspace=job.workspace,
        user=user,
        source=source,
        name=str(name or _derive_name_from_job(job)),
        secret_values={**submitted.secret_set.env, **submitted.provider_secrets},
        secret_files=list(submitted.secret_set.files.values()),
        queue_check=False,
        # Made by an environment build rather than connected on its own: its first
        # version passes on the build's credential check without running the
        # standalone reading workflow, so it must not wait on found_check.
        found_checked=True,
        connector=connector,
    )
    if connected.created:
        if getattr(check, "required_variable_names", None) is None:
            raise HostedHarnessError(
                "agent_not_found",
                "The connected agent of this repository was removed; build again",
                status_code=409,
            )
        _pass_from_creation(connected.version, check)
    elif not _repository_agent_compatible(connected.definition, connector):
        return None
    # A found agent's entry row may have been claimed in this transaction just now:
    # holding that row, the bind never waits on a second one. With no claim, the
    # bound version's row is locked, as every other bind locks it.
    return _bind_connected_agent(
        job,
        connected.definition,
        metadata,
        reused=True,
        claimed_version_id=connected.claimed,
    )


def _reused_agent_removed() -> HostedHarnessError:
    return HostedHarnessError(
        "agent_not_found",
        "The agent this build reuses was removed; build again",
        status_code=409,
    )


def reused_credentials_differ(
    organization: Any,
    workspace: Any,
    payload: Mapping[str, Any],
    version_id: Any,
    submitted_values: Mapping[str, str],
    *,
    submitted_files: Iterable[CredentialFile] = (),
) -> bool:
    """Compare submitted credentials against a reused agent version's stored values
    using ``PlatformSecretResolver`` and ``hmac.compare_digest``.

    Values are never logged; only the boolean outcome is logged.
    """
    from simulate.services.harness_credentials import encode_credential_file
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver

    submitted_map: dict[str, str] = {
        str(alias): str(secret_value)
        for alias, secret_value in submitted_values.items()
        if secret_value is not None and str(secret_value) != ""
    }
    for one in submitted_files:
        submitted_map[one.alias] = (
            one.content.decode("utf-8", "replace")
            if one.alias == "GOOGLE_APPLICATION_CREDENTIALS_JSON"
            else encode_credential_file(one.alias, one.content)
        )
    if not submitted_map:
        return False

    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=version_id
        )
        .only("id", "agent_version_id", "credential_names", "credential_blob")
        .first()
    )
    # Build probe_refs exclusively from the saved AgentVersion's stored
    # credentials — NEVER from incoming request payload secret_refs, otherwise
    # an incoming ref would resolve and compare against itself.
    has_blob = bool(runtime is not None and runtime.credential_blob)
    probe_refs: dict[str, Any] = (
        {
            name: agent_version_secret_ref(name)
            for name in version_credential_names(runtime)
        }
        if has_blob and runtime is not None
        else {}
    )

    probe_job = HostedHarnessJob(
        organization=organization,
        workspace=workspace,
        agent_version_id=version_id,
        payload={
            "agent": {
                "secret_refs": probe_refs,
            },
        },
    )
    resolved_secrets: dict[str, str] = {}
    if probe_refs:
        try:
            resolved_secrets = PlatformSecretResolver().resolve(probe_job)
        except Exception:  # noqa: BLE001 - nothing of a value may reach logs
            resolved_secrets = {}
    if not has_blob:
        try:
            provider_stored = version_values_for(None, version_id, job=None)
        except Exception:  # noqa: BLE001 - nothing of a value may reach logs
            provider_stored = {}
        for alias, provider_val in provider_stored.items():
            resolved_secrets.setdefault(alias, provider_val)

    differs = False
    for alias, submitted_val in submitted_map.items():
        existing_val: str | None = (
            resolved_secrets[alias]
            if alias in resolved_secrets
            else resolved_secrets.get(alias.upper())
        )
        if existing_val is None:
            differs = True
            break
        if not hmac.compare_digest(
            submitted_val.encode("utf-8"),
            str(existing_val).encode("utf-8"),
        ):
            differs = True
            break

    logger.info(
        "harness_credential_reuse_guard version=%s differs=%s",
        version_id,
        differs,
    )
    return differs


def fork_reused_version_with_credentials(
    organization: Any,
    *,
    parent_version_id: Any,
    secret_values: Mapping[str, str],
    secret_files: Iterable[CredentialFile] = (),
    user: Any = None,
) -> AgentVersion:
    """Create a non-activated child version of a reused connected agent with the
    submitted credentials overlaid on the parent's set, and run preflight on it.

    Reuses the ``_rerun_credentials_agent`` pattern (``change_credentials(...,
    activate=False)`` + ``preflight_agent_version(..., activate=False)``) so the
    parent version remains untouched.
    """
    parent = (
        AgentVersion.no_workspace_objects.select_related("agent_definition")
        .filter(id=parent_version_id, organization_id=organization.id)
        .first()
    )
    if parent is None:
        raise _reused_agent_removed()
    child = change_credentials(
        None,
        secret_values=secret_values,
        secret_files=secret_files,
        parent=parent,
        user=user,
        activate=False,
    )
    result = preflight_agent_version(child, activate=False)
    if result.status != Status.PASSED:
        raise HostedHarnessError(
            "agent_preflight_failed",
            "The changed credentials didn't pass their check, so nothing was built",
            status_code=422,
            details={
                "attribution": preflight_failure_attribution(result.report),
                "agent_version_id": str(child.id),
                "agent_definition_id": str(parent.agent_definition_id),
                "preflight_report": public_preflight_report(result.report),
            },
        )
    return child


def bind_admitted(
    job: HostedHarnessJob,
    metadata: dict[str, Any],
    match: AdmittedMatch,
    *,
    submitted: SubmittedCredentials | None = None,
    user: Any = None,
) -> AgentVersion:
    """Bind a build reusing a connected agent to exactly the version its admission
    matched, from the match alone, never from the job's payload, which submission
    rewrote. Under the lock a connect or build of the same assistant or source
    takes, then the agent's row. A build whose match no longer stands is refused
    with ``agent_not_found``, and no agent is made in its place: its agent is gone,
    outside the job's workspace or made by environments, no longer the agent of the
    matched assistant, or its source now stands for another agent; its version is
    gone or another agent's; or the entry it names could not be recorded."""
    from simulate.services.agent_connect import (
        claim_admitted_entry,
        connect_lock_name,
    )

    organization_id = job.organization_id
    provider_key: AgentKey | None = None
    if match.kind == MATCH_PROVIDER:
        if match.key is None:
            # A provider match names its assistant; one that doesn't is no match.
            raise _reused_agent_removed()
        provider_key = match.key
        lock_provider_identity(organization_id, job.workspace_id, provider_key)
    elif match.kind == MATCH_REPOSITORY:
        advisory_xact_lock(
            connect_lock_name(organization_id, job.workspace_id, match.source or {})
        )
    else:
        raise ValueError(f"not a reuse match: {match.kind!r}")
    definition = (
        AgentDefinition._base_manager.select_for_update()
        .filter(id=match.definition_id, organization_id=organization_id)
        .first()
    )
    # The scope admission looked the agent up in.
    scope = (
        scope_workspace(job.workspace, organization_id)
        if match.kind == MATCH_PROVIDER
        else job.workspace
    )
    if (
        definition is None
        or definition.deleted
        or not AgentDefinition.no_workspace_objects.filter(
            workspace_scope_q(scope, organization_id), id=definition.id
        ).exists()
        or environment_owned(definition.id)
    ):
        raise _reused_agent_removed()
    if provider_key is not None:
        # After the agent's row is held: a move to another assistant changes it under
        # that lock only, so none commits after this.
        found = provider_agent(
            organization_id, job.workspace_id, provider_key, lock=False
        )
        if found is None or found.id != definition.id:
            raise _reused_agent_removed()
    version = AgentVersion.no_workspace_objects.filter(
        id=match.version_id, agent_definition_id=definition.id
    ).first()
    runtime = _side_row(match.version_id)
    if version is None or (
        runtime is not None and runtime.agent_definition_id != definition.id
    ):
        raise HostedHarnessError(
            "agent_not_found",
            "The agent version this build reuses was removed; build again",
            status_code=409,
        )
    if (
        getattr(settings, "HARNESS_CREDENTIAL_REUSE_GUARD_ENABLED", False)
        and submitted is not None
    ):
        submitted_values = {
            **submitted.secret_set.env,
            **submitted.provider_secrets,
        }
        submitted_files = tuple(submitted.secret_set.files.values())
        if (submitted_values or submitted_files) and reused_credentials_differ(
            job.organization,
            job.workspace,
            job.payload or {},
            version.id,
            submitted_values,
            submitted_files=submitted_files,
        ):
            version = fork_reused_version_with_credentials(
                job.organization,
                parent_version_id=version.id,
                secret_values=submitted_values,
                secret_files=submitted_files,
                user=user,
            )
    hold_row = True
    if match.kind == MATCH_REPOSITORY:
        claimed = claim_admitted_entry(
            organization_id,
            job.workspace_id,
            match.source or {},
            definition.id,
            default_branch=match.default_branch,
        )
        # Holding the claimed row, the bind never waits on a second one.
        hold_row = claimed is None or claimed == version.id
    return _bind_connected_version(
        job,
        definition.id,
        version,
        metadata,
        readiness=READY_REUSED,
        hold_row=hold_row,
    )


def ensure_environment_agent(
    job: HostedHarnessJob,
    *,
    submitted: SubmittedCredentials,
    check: CreationCheck,
    user: Any = None,
    repository_id: int | None = None,
    source_fingerprint: str | None = None,
    agent_reused: bool = False,
    admitted: AdmittedMatch | None = None,
) -> AgentVersion:
    """Make a new environment's agent and its first version, and pin the job to it.

    Inside the creation's transaction. A Vapi or Retell agent is shared by the
    environments on its assistant, and one connected on the Agents page is bound
    instead. A GitHub agent is the connected agent of its repository, folder, entry
    and branch, made here when there is none, while readings are on. Any other agent
    is the environment's own. Its columns are written when it is made, never when it
    is reused. A creation whose admission matched a connected agent (``admitted``)
    binds the version matched; one ``agent_reused`` with no reuse match is refused,
    never bound to an agent looked up again.
    """
    from simulate.services.agent_definition import (
        CredentialsNeedReentry,
        sync_provider_credentials,
    )
    from simulate.services.harness_versioning.backfill import legacy_agent_payload
    from simulate.services.hosted_harness import _derive_name_from_job

    payload = job.payload
    agent = payload.get("agent") or {}
    connector = str(agent.get("connector") or "")
    config = agent.get("config") or {}
    metadata = dict(payload.get("metadata") or {})
    if admitted is not None and admitted.kind != MATCH_NAMED:
        return bind_admitted(job, metadata, admitted, submitted=submitted, user=user)
    if agent_reused:
        # The creation was checked as reusing a connected agent (so its credentials
        # were not), and nothing says which: never make or guess one.
        raise _reused_agent_removed()
    key = _shared_key(payload)
    definition = None
    requested_id = None
    raw_id = metadata.get("agent_definition_id")
    if raw_id:
        found, reason = _requested_definition(job, raw_id, connector)
        if found is not None:
            recorded_for_found = (
                job.recorded_build_runtime_id is not None
                and HarnessAgentVersionRuntime.no_workspace_objects.filter(
                    id=job.recorded_build_runtime_id,
                    agent_definition_id=found.id,
                ).exists()
            )
            if connected_agent(found.id) or recorded_for_found:
                # The version admission read, when it read this agent's.
                version_id = (
                    admitted.version_id
                    if admitted is not None
                    and str(admitted.definition_id) == str(found.id)
                    else None
                )
                return _bind_connected_agent(
                    job, found, metadata, version_id=version_id
                )
            owned = environment_owned(found.id)
            if (
                not owned
                and not AgentVersion.no_workspace_objects.filter(
                    agent_definition_id=found.id
                ).exists()
            ):
                # An agent named with nothing to build from is refused, never
                # replaced by one made here.
                raise _agent_has_no_version()
            if owned and metadata.get("agent_version_id"):
                return _bind_environment_agent(job, found, metadata)
            elif owned and key is not None and key == _definition_key(found):
                definition = found
            else:
                # An agent neither connected nor made by environments is left as
                # it is: the environment gets an agent of its own beside it.
                reason = "environment_owned" if owned else "not_connected"
        if definition is None:
            logger.info(
                "harness_agent_not_bound job=%s reason=%s definition=%s",
                job.id,
                reason,
                getattr(found, "id", None),
            )
            selected = metadata.get("agent_version_id") or metadata.get(
                ADMITTED_VERSION_KEY
            )
            if selected:
                # Admission read and pinned a version of this agent, which can't
                # be bound now (gone, or of another type): build that version or
                # nothing, never an agent made here.
                raise HostedHarnessError(
                    "version_not_readable",
                    "The agent version this build names couldn't be read, so"
                    " nothing was built. Pick the version again, or another"
                    " version, and build again.",
                    status_code=409,
                    details={"agent_version_id": str(selected)},
                )
            requested_id = str(raw_id)
    if definition is None and key is not None:
        # A build that named an agent it can't bind keeps its own credentials, so
        # it never falls back on the assistant's connected agent.
        definition = _shared_definition(
            job, key, environment_only=requested_id is not None
        )
        if (
            definition is not None
            and requested_id is None
            and connected_agent(definition.id)
        ):
            return _bind_connected_agent(job, definition, metadata, reused=True)
    if definition is None and requested_id is None:
        bound = _bind_source_agent(
            job,
            submitted=submitted,
            check=check,
            user=user,
            repository_id=repository_id,
        )
        if bound is not None:
            return bound
    reused_definition = definition is not None
    if definition is None:
        name = metadata.get("agent_name") or metadata.get("name")
        definition = AgentDefinition.no_workspace_objects.create(
            organization=job.organization,
            workspace=job.workspace,
            agent_name=str(name or _derive_name_from_job(job))[:255],
            agent_type=_connector_agent_type(connector),
            **_definition_columns(payload),
        )
    entry = source_entry((payload.get("source") or {}).get("entry")) or source_entry(
        metadata.get("agent_entry")
    )
    version = create_agent_version(
        definition,
        parent=None,
        env=job,
        # GitHub's id for the repository, looked up at creation: kept with how the
        # source is reached, never in the environment's own payload.
        source={**(payload.get("source") or {}), "repository_id": repository_id},
        prompt=configured_prompt(payload) or None,
        agent_payload={
            **legacy_agent_payload(payload),
            "definition_owner": "environment",
            **({"entry": entry} if entry else {}),
        },
        secret_values={**submitted.secret_set.env, **submitted.provider_secrets},
        secret_files=list(submitted.secret_set.files.values()),
        trigger=Trigger.CREATION,
        user=user,
        activate=False,
        source_fingerprint=source_fingerprint,
    )
    runtime = _side_row(version.id, lock=True)
    stored = dict(runtime.agent_payload or {})
    created = stored.get("created_for_environment") == str(job.id)
    requested = list(stored.get("requested_by_environments") or [])
    # Asked for here, so an activation of it never reads as a rerun's.
    stored["requested_by_environments"] = (
        requested if str(job.id) in requested else [*requested, str(job.id)]
    )
    stored["requested_defaults"] = {
        **(stored.get("requested_defaults") or {}),
        str(job.id): None,
    }
    now = timezone.now()
    finished: dict[str, Any] = {"agent_payload": stored, "updated_at": now}
    if runtime.preflight_status == Status.PENDING:
        kept = {
            name: value
            for name, value in (runtime.preflight_report or {}).items()
            if name in _KEPT_REPORT_KEYS
        }
        merged_report = (
            {**kept, **(check.report or {})}
            if (kept or check.report is not None)
            else None
        )
        finished.update(
            preflight_status=Status.PASSED,
            preflighted_at=now,
            preflight_report=merged_report,
        )
    checked_required = getattr(check, "required_variable_names", None)
    if runtime.preflight_status == Status.PENDING and checked_required is not None:
        replacing_parent = replacing_parent_choices(
            runtime,
            stored,
            pending=True,
        )
        # A reading may have listed names already: the check adds its own, never erases.
        required, own_payload = merge_required_names(
            getattr(runtime, "required_variable_names", None),
            stored,
            checked_required,
            pending=True,
        )
        finished["required_variable_names"] = required
        if own_payload is not None:
            stored = own_payload
            finished["agent_payload"] = stored
        if check.required_variable_choices or replacing_parent:
            finished["required_variable_choices"] = merged_choices(
                runtime,
                check.required_variable_choices or (),
                required,
                replace=replacing_parent,
            )
    updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        id=runtime.id
    ).update(**finished)
    if updated and "preflight_status" in finished:
        schedule_agent_runtime_update(runtime, state=finished["preflight_status"])
    row = _own_provider_row(version.id)
    identifiers = _provider_identifiers(connector, config)
    if (
        created
        and identifiers is not None
        and row is not None
        and row.provider_type == _CONNECTOR_PROVIDERS.get(connector)
    ):
        try:
            sync_provider_credentials(version, identifiers)
        except CredentialsNeedReentry as error:
            raise HostedHarnessError(
                "credentials_need_reentry", error.message, status_code=422
            ) from error
        resnapshot_version(version.id)
    mirror_default_status(version)
    metadata.update(
        agent_definition_owner="environment",
        agent_definition_id=str(definition.id),
        build_agent_version_id=str(version.id),
    )
    if requested_id is not None:
        metadata["requested_agent_definition_id"] = requested_id
    names = version_credential_names(runtime)
    job.agent_version = version
    job.payload = {
        **payload,
        "agent": {
            **agent,
            "secret_refs": {name: agent_version_secret_ref(name) for name in names},
        },
        "metadata": metadata,
    }
    job.save(update_fields=["agent_version", "payload", "updated_at"])
    logger.info(
        "harness_environment_agent_created job=%s definition=%s version=%s"
        " reused_definition=%s reused_version=%s names=%d",
        job.id,
        definition.id,
        version.id,
        reused_definition,
        not created,
        len(names),
    )
    return version


def stamp_built_commit(job: HostedHarnessJob, commit_sha: str | None) -> None:
    """Record the commit an environment's build resolved its branch to in the agent
    versions made for it that name the branch alone, so their runs fetch that commit
    rather than the branch's tip. A version that names a commit, or that another
    environment uses, keeps what it names."""
    from django.db.models import Q

    from simulate.services.harness_versioning.versions import versioning_enabled

    source = (job.payload or {}).get("source") or {}
    if (
        not versioning_enabled()
        or not commit_sha
        or job.environment_id is not None
        or not job.agent_version_id
        or source.get("kind") != "github"
    ):
        return
    with transaction.atomic():
        # The lock create_agent_version takes, so no child copies the branch meanwhile.
        definition = (
            AgentDefinition.no_workspace_objects.select_for_update(of=("self",))
            .filter(versions__id=job.agent_version_id)
            .first()
        )
        if definition is None:
            return
        rows = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                Q(agent_payload__created_for_environment=str(job.id))
                | Q(agent_version_id=job.agent_version_id),
                agent_definition_id=definition.id,
                source_kind=HarnessAgentVersionRuntime.SourceKind.GITHUB,
                source__repository__iexact=str(source.get("repository") or ""),
            )
            .exclude(preflight_status=Status.LEGACY)
            .select_for_update()
            .defer("credential_blob")
        )
        ref = source.get("ref") or None
        for runtime in rows:
            facts = runtime.source or {}
            if facts.get("commit_sha") or facts.get("ref") != ref:
                continue
            stored = runtime.agent_payload or {}
            if (
                stored.get("created_for_environment") not in (None, str(job.id))
                or any(
                    str(one) != str(job.id)
                    for one in stored.get("requested_by_environments") or []
                )
                or HostedHarnessJob.no_workspace_objects.filter(
                    agent_version_id=runtime.agent_version_id,
                    environment__isnull=True,
                )
                .exclude(id=job.id)
                .exists()
            ):
                # TODO: fork a version carrying this commit for this environment when
                # another environment shares the row; it keeps the branch until then.
                logger.warning(
                    "harness_agent_commit_not_stamped job=%s version=%s reason=shared",
                    job.id,
                    runtime.agent_version_id,
                )
                continue
            runtime.source = {**facts, "commit_sha": commit_sha}
            runtime.hash = _runtime_hash(runtime)
            try:
                with transaction.atomic():
                    HarnessAgentVersionRuntime.no_workspace_objects.filter(
                        id=runtime.id
                    ).update(
                        source=runtime.source,
                        hash=runtime.hash,
                        updated_at=timezone.now(),
                    )
            except IntegrityError:
                # A live version already names this commit; this one keeps the branch.
                logger.warning(
                    "harness_agent_commit_not_stamped job=%s version=%s",
                    job.id,
                    runtime.agent_version_id,
                )
