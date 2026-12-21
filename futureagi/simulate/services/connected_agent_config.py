"""The agent-learning-kit contract for LiveKit and phone connect-only jobs."""

from collections.abc import Mapping
from typing import Any

from simulate.services.phone_telephony import E164_PATTERN as _E164

CONFIGURED_CONNECTORS = ("livekit", "phone")
TARGET_SYSTEM_PROMPT_MAX_CHARS = 65_536


CONNECTION_ERRORS = {
    "livekit_phone_number_invalid": "Use the phone connector to reach this number.",
    "livekit_agent_name_missing": "A dispatch agent_name is required for LiveKit.",
    "phone_dialer_config_invalid": (
        "Phone dialer and LiveKit settings are platform-owned; remove them."
    ),
    "phone_number_invalid": "phone_number must be in E.164 format.",
    "agent_prompt_missing": "target_system_prompt is required for this agent.",
    "agent_prompt_too_long": (
        "target_system_prompt is required to be at most "
        f"{TARGET_SYSTEM_PROMPT_MAX_CHARS} characters."
    ),
}

# What a stored version lacks, as a build of it names it.
_VERSION_MISSING = {
    "agent_prompt_missing": "has no prompt (target_system_prompt)",
    "livekit_agent_name_missing": "has no LiveKit dispatch agent name (agent_name)",
}
_CONNECTOR_LABELS = {"livekit": "LiveKit", "phone": "phone"}


class ConnectionFieldError(ValueError):
    def __init__(self, field: str, code: str):
        super().__init__(CONNECTION_ERRORS[code])
        self.field = field
        self.code = code

    def as_harness_error(self):
        from simulate.services.hosted_harness import HostedHarnessError

        return HostedHarnessError(self.code, str(self), details={"field": self.field})


def _text(value: Any) -> str:
    return str(value or "").strip()


def is_http_url(url: Any) -> bool:
    return _text(url).lower().startswith(("http://", "https://"))


def is_chat_endpoint(provider: Any, agent_type: Any, url: Any) -> bool:
    return (
        _text(provider).lower() == "others"
        and _text(agent_type).lower() == "text"
        and is_http_url(url)
    )


def version_label(version) -> str:
    """A version's name as the Agents page shows it; blank when it has none."""
    number = getattr(version, "version_number", None)
    return _text(getattr(version, "version_name", "")) or (
        f"v{number}" if number else ""
    )


def version_refusal(exc: ConnectionFieldError, version, connector: str):
    """The refusal of a build or reading of a stored version: it names the version,
    what it lacks and how to build anyway."""
    from simulate.services.hosted_harness import HostedHarnessError

    label = version_label(version)
    subject = f"Version {label}" if label else "This version"
    if exc.code in _VERSION_MISSING:
        kind = _CONNECTOR_LABELS.get(connector, connector)
        message = (
            f"{subject} {_VERSION_MISSING[exc.code]}, which a {kind} agent "
            "needs to be built. Pick a version that has one, or make the version "
            "that has one production, then build again."
        )
    else:
        message = f"{subject} can't be built: {exc}"
    version_id = getattr(version, "pk", None)
    return HostedHarnessError(
        exc.code,
        message,
        details={
            "field": exc.field,
            **({"agent_version_id": str(version_id)} if version_id else {}),
            **({"version_label": label} if label else {}),
        },
    )


def validate_connection(connector: str, config: Mapping[str, Any]) -> None:
    if connector == "livekit":
        if "phone_number" in config:
            raise ConnectionFieldError("phone_number", "livekit_phone_number_invalid")
        if not _text(config.get("agent_name")):
            raise ConnectionFieldError("agent_name", "livekit_agent_name_missing")
    elif connector == "phone":
        if any(str(key).lower().startswith(("sip_", "livekit_")) for key in config):
            raise ConnectionFieldError("config", "phone_dialer_config_invalid")
        if not _E164.fullmatch(_text(config.get("phone_number"))):
            raise ConnectionFieldError("phone_number", "phone_number_invalid")
    else:
        return
    prompt = _text(config.get("target_system_prompt"))
    if not prompt or len(prompt) > TARGET_SYSTEM_PROMPT_MAX_CHARS:
        raise ConnectionFieldError(
            "target_system_prompt",
            "agent_prompt_too_long" if prompt else "agent_prompt_missing",
        )


def pinned_dispatch_name(version) -> str:
    # The definition's livekit_agent_name isn't a column. Use the selected
    # version's snapshot/credentials, never the display name or a newer version.
    # A version saved before dispatch names had their own field keeps its
    # verified dispatch target in its pinned assistant_id, next to its LiveKit
    # row; without that row the assistant_id is another provider's.
    snapshot = version.configuration_snapshot or {}
    if name := _text(snapshot.get("livekit_agent_name")):
        return name
    from simulate.models import ProviderCredentials

    stored = (
        ProviderCredentials.objects.filter(
            agent_version_id=version.pk, provider_type="livekit"
        )
        .values("agent_name")
        .first()
    )
    if stored is None:
        return ""
    return _text(stored["agent_name"]) or _text(snapshot.get("assistant_id"))


def complete_connection(
    agent,
    *,
    version,
    source,
    description=None,
    inherit_name=True,
    named=False,
):
    """Return the job block without changing stored config. Explicit name edits
    aren't repaired from the old destination; a missing prompt can use the
    version description. Only connect-only jobs have this contract. With
    ``named`` the block is ``version``'s own, and a refusal names that version."""
    connector = agent.get("connector")
    if connector not in CONFIGURED_CONNECTORS or agent.get("mode") != "connect_only":
        return agent
    config = dict(agent.get("config") or {})
    if connector == "livekit" and inherit_name and not _text(config.get("agent_name")):
        name = _text(source.get("agent_name"))
        if not name and version is not None:
            name = pinned_dispatch_name(version)
        config["agent_name"] = name
    if not _text(config.get("target_system_prompt")):
        if description is None and version is not None:
            description = version.description
        config["target_system_prompt"] = _text(description)
    try:
        validate_connection(connector, config)
    except ConnectionFieldError as exc:
        if named and version is not None:
            raise version_refusal(exc, version, connector) from exc
        raise exc.as_harness_error() from exc
    return {**agent, "config": config}


def _runtime_kind(runtime, agent) -> str:
    kind = runtime.source_kind
    if kind == "provider":
        kind = (runtime.source or {}).get("provider") or agent.get("connector")
    return str(kind or "")


def configured_runtime(runtime) -> bool:
    """Whether a version reaches its agent as a LiveKit worker or a phone number."""
    return _runtime_kind(runtime, {}) in CONFIGURED_CONNECTORS


def runtime_connection(runtime, agent, *, hosted=False):
    """Older connected versions predate the explicit mode in the job block. A
    refusal names the runtime's version."""
    kind = _runtime_kind(runtime, agent)
    if kind in CONFIGURED_CONNECTORS and (
        hosted
        or agent.get("mode") == "connect_only"
        or (runtime.agent_payload or {}).get("definition_owner") == "connected"
    ):
        connector = agent.get("connector")
        agent = {
            **agent,
            "connector": kind if connector in (None, "", "auto") else connector,
            "mode": agent.get("mode") or "connect_only",
        }
    if (
        agent.get("connector") not in CONFIGURED_CONNECTORS
        or agent.get("mode") != "connect_only"
    ):
        return agent
    return complete_connection(
        agent, version=runtime.agent_version, source=runtime.source or {}, named=True
    )


_OWN_FIELDS = {"livekit": "agent_name", "phone": "phone_number"}


def _with_stored_fields(runtime, agent: dict[str, Any]) -> dict[str, Any]:
    """``agent`` with the fields it lacks taken from its version's stored settings,
    only those of the version's own connector."""
    kind = _runtime_kind(runtime, agent)
    connector = agent.get("connector")
    if connector in (None, "", "auto"):
        connector = kind
    if kind not in CONFIGURED_CONNECTORS or connector != kind:
        return agent
    stored = (runtime.agent_payload or {}).get("config") or {}
    config = dict(agent.get("config") or {})
    for name in ("target_system_prompt", _OWN_FIELDS[kind]):
        if not _text(config.get(name)) and _text(stored.get(name)):
            config[name] = stored[name]
    return {**agent, "config": config}


def _pinned_runtime(job, *, as_stored=False):
    """The version a stored job was frozen on first, else its pinned one, and what
    that version stores as it stands for this job: a legacy row shared by every
    environment on the version holds the first one's settings, so it reads as
    this job's own instead. With ``as_stored``, the row as it is stored."""
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_versioning.backfill import effective_runtime
    from simulate.services.hosted_harness import frozen_build_pin

    version = frozen_build_pin(job) or (
        getattr(job, "agent_version", None) if job.agent_version_id else None
    )
    if version is None:
        return None, None
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.select_related("agent_version")
        .filter(agent_version_id=version.pk)
        .first()
    )
    return version, runtime if as_stored else effective_runtime(job, runtime)


def refuse_unready_pin(job) -> None:
    """Refuse a stored job pinned to a LiveKit or phone version whose check has not
    passed (or that is not legacy), as a new build of that version is refused."""
    from simulate.services.harness_agent_versions import _require_ready

    _, runtime = _pinned_runtime(job, as_stored=True)
    if runtime is not None and configured_runtime(runtime):
        _require_ready(runtime)


def stored_job_agent(job) -> dict[str, Any] | None:
    """A stored job's agent block as a launch would send it, completed only from
    what its pinned version stores (the version the build was frozen on first);
    refused, naming that version, when it still lacks what a LiveKit or phone
    agent needs. None when the job has none."""
    agent = (job.payload or {}).get("agent")
    if not isinstance(agent, dict):
        return None
    version, runtime = _pinned_runtime(job)
    if runtime is not None:
        # As a new build of the version reads it, an older block without a mode
        # included, and with what the version stores before its description.
        stored: dict[str, Any] = runtime_connection(
            runtime, _with_stored_fields(runtime, agent)
        )
        return stored
    if (
        agent.get("connector") not in CONFIGURED_CONNECTORS
        or agent.get("mode") != "connect_only"
    ):
        return agent
    completed: dict[str, Any] = complete_connection(
        agent, version=version, source={}, named=True
    )
    return completed
