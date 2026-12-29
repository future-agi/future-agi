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


def is_websocket_url(url: Any) -> bool:
    return _text(url).lower().startswith(("ws://", "wss://"))


# How a connected chat agent is talked to. `http` is the default and stores nothing extra, so
# an existing HTTP agent's config, and the digest made from it, stay the same.
CHAT_TRANSPORTS = ("http", "sse", "websocket", "process")
# The connection settings a chat endpoint's config may hold beside its url and model.
CHAT_TRANSPORT_FIELDS = (
    "transport",
    "mode",
    "request_template",
    "response_path",
    "sse",
    "frames",
    "session_path",
    "end_marker",
    "command",
)
PROCESS_NEEDS_CODE = (
    "A process agent runs from its uploaded code in our sandbox. Upload the agent's "
    "folder or connect its GitHub repository instead."
)
_STREAM_MODES = ("delta", "cumulative", "final")
_MAX_TEMPLATE_CHARS = 16_384


class ChatTransportError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def chat_transport_of(config: Any) -> str:
    """The transport a chat endpoint's config names; HTTP when it names none."""
    value = config.get("transport") if isinstance(config, Mapping) else config
    value = _text(value).lower().replace("-", "_") or "http"
    return {"ws": "websocket", "wss": "websocket", "https": "http"}.get(value, value)


def is_chat_url(url: Any, transport: Any = "http") -> bool:
    """Whether `url` fits `transport`: http(s) for HTTP and SSE, ws(s) for WebSocket. A
    process agent has no URL."""
    transport = chat_transport_of(transport)
    if transport == "websocket":
        return is_websocket_url(url)
    if transport in ("http", "sse"):
        return is_http_url(url)
    return False


def is_chat_endpoint(
    provider: Any, agent_type: Any, url: Any, transport: Any = "http"
) -> bool:
    return (
        _text(provider).lower() == "others"
        and _text(agent_type).lower() == "text"
        and is_chat_url(url, transport)
    )


def _match_rule(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, Mapping) or not _text(value.get("path")):
        raise ChatTransportError(field, "needs a path and the values that match it")
    values = value.get("values")
    if not isinstance(values, list) or not values or len(values) > 32:
        raise ChatTransportError(field, "needs one to 32 values to match")
    if any(
        item is not None and type(item) not in (str, int, float, bool)
        for item in values
    ):
        raise ChatTransportError(
            field, "values must be plain strings, numbers or booleans"
        )
    return {"path": _text(value["path"]), "values": list(values)}


def _stream_rules(value: Any, field: str) -> dict[str, Any]:
    """A stream's completion, optional failure and text rules (ALK `HTTPStreamSpec`)."""
    if not isinstance(value, Mapping):
        raise ChatTransportError(field, "must describe completion and text rules")
    rules: dict[str, Any] = {
        "completion": _match_rule(value.get("completion"), f"{field}.completion")
    }
    if value.get("failure") is not None:
        rules["failure"] = _match_rule(value["failure"], f"{field}.failure")
    texts = value.get("text")
    if not isinstance(texts, list) or not 1 <= len(texts) <= 3:
        raise ChatTransportError(f"{field}.text", "needs one to three text rules")
    rules["text"] = []
    for index, rule in enumerate(texts):
        where = f"{field}.text.{index}"
        if not isinstance(rule, Mapping) or rule.get("mode") not in _STREAM_MODES:
            raise ChatTransportError(where, "mode must be delta, cumulative or final")
        if not _text(rule.get("path")):
            raise ChatTransportError(where, "needs the path of the reply text")
        parsed = {"mode": rule["mode"], "path": _text(rule["path"])}
        if rule.get("when") is not None:
            parsed["when"] = _match_rule(rule["when"], f"{where}.when")
        rules["text"].append(parsed)
    if len({rule["mode"] for rule in rules["text"]}) != len(rules["text"]):
        raise ChatTransportError(f"{field}.text", "each text mode can appear once")
    return rules


def _template(value: Any, field: str) -> Any:
    import json

    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                value = json.loads(stripped)
            except ValueError as exc:
                raise ChatTransportError(field, "is not valid JSON") from exc
    if len(json.dumps(value, default=str)) > _MAX_TEMPLATE_CHARS:
        raise ChatTransportError(field, "is too long")
    return value


def chat_transport_config(raw: Any) -> dict[str, Any]:
    """The checked connection settings of a chat endpoint, as its config stores them.

    Plain HTTP with no mapping stores nothing. SSE needs a request template and its stream
    rules. A WebSocket in its own format needs a request template and either frame rules or a
    reply path. A process needs its start command; it runs in persistent mode."""
    if raw in (None, "", {}):
        return {}
    if not isinstance(raw, Mapping):
        raise ChatTransportError("chat_transport", "must be an object")
    transport = chat_transport_of(raw)
    if transport not in CHAT_TRANSPORTS:
        raise ChatTransportError(
            "transport", "must be one of http, sse, websocket or process"
        )
    config: dict[str, Any] = {} if transport == "http" else {"transport": transport}
    template = raw.get("request_template")
    if template not in (None, ""):
        config["request_template"] = _template(template, "request_template")
    if _text(raw.get("response_path")):
        config["response_path"] = _text(raw["response_path"])
    if transport == "sse":
        if "request_template" not in config:
            raise ChatTransportError(
                "request_template", "an SSE agent needs the request body it takes"
            )
        config["sse"] = _stream_rules(raw.get("sse") or raw.get("frames"), "sse")
    elif transport == "websocket":
        if raw.get("frames"):
            config["frames"] = _stream_rules(raw["frames"], "frames")
        if _text(raw.get("session_path")):
            config["session_path"] = _text(raw["session_path"])
        if ("frames" in config or "session_path" in config) and (
            "request_template" not in config
        ):
            raise ChatTransportError(
                "request_template",
                "mapping the agent's frames needs its request format",
            )
        if "request_template" in config and not (
            "frames" in config or "response_path" in config
        ):
            raise ChatTransportError(
                "frames",
                "say how the reply and its end are read from the agent's frames",
            )
    elif transport == "process":
        command = raw.get("command")
        if isinstance(command, str):
            import shlex

            try:
                command = shlex.split(command)
            except ValueError as exc:
                raise ChatTransportError(
                    "command", "is not a valid command line"
                ) from exc
        if (
            not isinstance(command, list)
            or not command
            or not all(
                isinstance(item, str) and item and "\x00" not in item
                for item in command
            )
        ):
            raise ChatTransportError(
                "command", "needs the command that starts the agent"
            )
        mode = _text(raw.get("mode")) or "persistent"
        if mode != "persistent":
            raise ChatTransportError("mode", "a process agent runs in persistent mode")
        config.update(command=command, mode=mode)
        marker = str(raw.get("end_marker") or "")
        if marker:
            if "\n" in marker or "\r" in marker or marker != marker.strip():
                raise ChatTransportError("end_marker", "must be one line")
            config["end_marker"] = marker
        if raw.get("frames"):
            config["frames"] = _stream_rules(raw["frames"], "frames")
    return config


def chat_transport_fields(config: Mapping[str, Any]) -> dict[str, Any]:
    """The connection settings stored in a chat endpoint's config, without the url and model."""
    return {name: config[name] for name in CHAT_TRANSPORT_FIELDS if name in config}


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
