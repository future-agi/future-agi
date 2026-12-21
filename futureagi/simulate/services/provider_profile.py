"""A Vapi or Retell agent as its provider holds it: the profile read with the
agent's key, the digest that says whether it changed, and the agent document the
platform maps it into. No model run: the settings are already structured."""

from __future__ import annotations

import copy
import hashlib
import json
import re
import time
from collections.abc import Mapping
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

import requests
import structlog
from django.conf import settings

from simulate.services.hosted_harness import HostedHarnessError

logger = structlog.get_logger(__name__)

VAPI = "vapi"
RETELL = "retell"
PROVIDERS = (VAPI, RETELL)
_BASE_URLS = {VAPI: "https://api.vapi.ai", RETELL: "https://api.retellai.com"}
_TIMEOUT = (5, 30)
READ_DEADLINE_SECONDS = 30
_MAX_BODY_BYTES = 2 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_REDACTED = "[redacted]"
_SECRET_WORDS = frozenset(
    {
        "secret",
        "token",
        "password",
        "passwd",
        "credential",
        "credentials",
        "authorization",
        "apikey",
        "cookie",
        "key",
        "auth",
        "bearer",
        "jwt",
        "signature",
    }
)
_VALUE_MAPS = frozenset({"headers", "query_params", "queryparams"})
_SCHEMA_KEY = "parameters"
_SCHEMA_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions"})
_SCHEMA_SAMPLES = frozenset({"default", "examples", "const"})
_SECRET_PAIRS = (("api", "key"), ("private", "key"), ("access", "key"))
_KEY_WORDS = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
MAIN_UNIT = "main"
SETUP_HASH_PREFIX = "sh1:"
PLATFORM_SDK_VERSION = "platform"
CONNECT_SDK_VERSION = "platform-connect"
_NAME_MAX = 255


def _secret_key(key: str) -> bool:
    """Whether a key names a secret, read word by word so ``maxTokens`` stays and
    ``X-API-Key`` does not."""
    words = [word.lower() for word in _KEY_WORDS.findall(key)]
    if _SECRET_WORDS.intersection(words):
        return True
    return any(pair in zip(words, words[1:], strict=False) for pair in _SECRET_PAIRS)


def _safe(value: Any, key: str = "") -> Any:
    """Provider configuration safe to keep: secrets, header values and URL queries
    removed, the same way agent-learning-kit's provider import keeps a profile."""
    if _secret_key(key):
        return _REDACTED
    if isinstance(value, Mapping):
        if key.lower().replace("_", "") in _VALUE_MAPS:
            return {str(k): _REDACTED for k in value}
        return {
            str(k): (
                _safe_schema(item)
                if k == _SCHEMA_KEY and isinstance(item, Mapping)
                else _safe(item, str(k))
            )
            for k, item in value.items()
        }
    if isinstance(value, list):
        return [_safe(item, key) for item in value]
    if isinstance(value, str) and "://" in value:
        parsed = urlsplit(value)
        if parsed.scheme and parsed.netloc:
            try:
                port = f":{parsed.port}" if parsed.port else ""
            except ValueError:
                port = ""
            return urlunsplit(
                (parsed.scheme, (parsed.hostname or "") + port, parsed.path, "", "")
            )
    return value


def _safe_schema(value: Any, *, secret: bool = False) -> Any:
    if isinstance(value, list):
        return [_safe_schema(item, secret=secret) for item in value]
    if not isinstance(value, Mapping):
        return _REDACTED if secret else _safe(value)
    kept: dict[str, Any] = {}
    for name, item in value.items():
        name = str(name)
        if name in _SCHEMA_MAPS and isinstance(item, Mapping):
            kept[name] = {
                str(prop): _safe_schema(sub, secret=_secret_key(str(prop)))
                for prop, sub in item.items()
            }
        elif name in _SCHEMA_SAMPLES:
            kept[name] = _REDACTED if secret else _safe(item)
        elif _secret_key(name):
            kept[name] = _REDACTED
        else:
            kept[name] = _safe_schema(item)
    return kept


def _unreachable(error: str) -> HostedHarnessError:
    return HostedHarnessError(
        "provider_unreachable",
        "The provider could not be reached; try again",
        status_code=503,
        retryable=True,
        details={"error": error},
    )


def _key_rejected() -> HostedHarnessError:
    return HostedHarnessError(
        "provider_key_rejected",
        "The provider refused the agent's API key; update the key first",
        status_code=422,
    )


def _too_large() -> HostedHarnessError:
    return HostedHarnessError(
        "provider_response_invalid",
        "The provider's answer was too large to read",
        status_code=503,
    )


def _body(response: requests.Response, deadline: float) -> bytes:
    declared = str(response.headers.get("Content-Length") or "")
    if declared.isdigit() and int(declared) > _MAX_BODY_BYTES:
        raise _too_large()
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_content(chunk_size=_CHUNK_BYTES):
        size += len(chunk)
        if size > _MAX_BODY_BYTES:
            raise _too_large()
        if time.monotonic() > deadline:
            raise _unreachable("Timeout")
        chunks.append(chunk)
    return b"".join(chunks)


def _get(url: str, api_key: str, deadline: float) -> dict[str, Any]:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise _unreachable("Timeout")
    response = None
    try:
        response = requests.get(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Accept": "application/json",
                "User-Agent": "futureagi-harness",
            },
            timeout=(min(_TIMEOUT[0], remaining), min(_TIMEOUT[1], remaining)),
            stream=True,
        )
        if response.status_code in (401, 403):
            raise _key_rejected()
        if response.status_code == 404:
            raise HostedHarnessError(
                "provider_agent_not_found",
                "The agent no longer exists at the provider",
                status_code=422,
            )
        if response.status_code == 429:
            raise HostedHarnessError(
                "provider_rate_limited",
                "The provider is limiting requests right now; try again in a minute",
                status_code=503,
                retryable=True,
                details={"status": 429},
            )
        if response.status_code >= 400:
            raise HostedHarnessError(
                "provider_unreachable",
                f"The provider answered {response.status_code}",
                status_code=503,
                retryable=response.status_code >= 500,
                details={"status": response.status_code},
            )
        raw = _body(response, deadline)
    except (UnicodeEncodeError, requests.exceptions.InvalidHeader) as exc:
        raise _key_rejected() from exc
    except requests.RequestException as exc:
        raise _unreachable(type(exc).__name__) from exc
    finally:
        if response is not None:
            response.close()
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise HostedHarnessError(
            "provider_response_invalid",
            "The provider's answer was not JSON",
            status_code=503,
            retryable=True,
        ) from exc
    if not isinstance(body, dict):
        raise HostedHarnessError(
            "provider_response_invalid",
            "The provider's answer was not an object",
            status_code=503,
            retryable=True,
        )
    return body


def _get_part(url: str, api_key: str, deadline: float) -> dict[str, Any]:
    try:
        return _get(url, api_key, deadline)
    except HostedHarnessError as exc:
        status = (exc.details or {}).get("status")
        if (
            exc.code in ("provider_key_rejected", "provider_agent_not_found")
            or status in _ID_REFUSED_STATUSES
        ):
            raise HostedHarnessError(
                "provider_part_unreadable",
                "The provider refused to read a tool, LLM or flow this agent "
                "uses; check it at the provider",
                status_code=422,
            ) from exc
        raise


def _tool_ids(model: Any) -> list[str]:
    if not isinstance(model, Mapping):
        return []
    listed = model.get("toolIds")
    if not isinstance(listed, list):
        return []
    return [item.strip() for item in listed if isinstance(item, str) and item.strip()]


def read_profile(
    provider: str,
    *,
    assistant_id: str,
    api_key: str,
    modality: str,
    deadline_seconds: float = READ_DEADLINE_SECONDS,
) -> dict[str, Any]:
    """The agent's behavioural profile as agent-learning-kit reads it at build
    time: the same endpoints and fields, so both sides see one agent."""
    deadline = time.monotonic() + deadline_seconds
    if provider not in PROVIDERS:
        raise HostedHarnessError(
            "sync_unsupported",
            "Only a Vapi or Retell agent can be synced from its provider",
            status_code=422,
        )
    if not api_key:
        raise HostedHarnessError(
            "provider_key_missing",
            "This agent has no provider API key to read it with",
            status_code=422,
        )
    if not assistant_id:
        raise HostedHarnessError(
            "provider_agent_missing",
            "This agent names no assistant at the provider",
            status_code=422,
        )
    base = str(
        getattr(settings, f"{provider.upper()}_API_BASE_URL", "")
        or _BASE_URLS[provider]
    ).rstrip("/")
    if provider == VAPI:
        assistant = _get(f"{base}/assistant/{assistant_id}", api_key, deadline)
        model = assistant.get("model")
        reusable = [
            _get_part(f"{base}/tool/{tool_id}", api_key, deadline)
            for tool_id in _tool_ids(model)
        ]
        profile = {
            "provider": VAPI,
            "source_target_id": assistant_id,
            "name": assistant.get("name"),
            "first_message": assistant.get("firstMessage"),
            "first_message_mode": assistant.get("firstMessageMode"),
            "model": model,
            "voice": assistant.get("voice"),
            "transcriber": assistant.get("transcriber"),
            "end_call_message": assistant.get("endCallMessage"),
            "end_call_phrases": assistant.get("endCallPhrases"),
            "reusable_tools": reusable,
            "server_url": _mapping(assistant.get("server")).get("url")
            or assistant.get("serverUrl"),
        }
        return cast(dict[str, Any], _safe(profile))
    path = "get-chat-agent" if modality == "chat" else "get-agent"
    agent = _get(f"{base}/{path}/{assistant_id}", api_key, deadline)
    engine = _mapping(agent.get("response_engine"))
    engine_type = str(engine.get("type") or "").strip()
    profile = {
        "provider": RETELL,
        "modality": modality,
        "source_target_id": assistant_id,
        "name": agent.get("agent_name"),
        "voice_id": agent.get("voice_id"),
        "language": agent.get("language"),
        "responsiveness": agent.get("responsiveness"),
        "interruption_sensitivity": agent.get("interruption_sensitivity"),
        "enable_backchannel": agent.get("enable_backchannel"),
        "response_engine_type": engine_type,
    }
    if engine_type == "retell-llm":
        llm_id = str(engine.get("llm_id") or "").strip()
        if not llm_id:
            raise _engine_unsupported("the response engine names no llm_id")
        llm = _get_part(f"{base}/get-retell-llm/{llm_id}", api_key, deadline)
        profile.update(
            {
                "begin_message": llm.get("begin_message"),
                "general_prompt": llm.get("general_prompt"),
                "general_tools": llm.get("general_tools"),
                "states": llm.get("states"),
                "model": llm.get("model"),
            }
        )
    elif engine_type == "conversation-flow":
        flow_id = str(engine.get("conversation_flow_id") or "").strip()
        if not flow_id:
            raise _engine_unsupported("the response engine names no conversation flow")
        profile["conversation_flow"] = _get_part(
            f"{base}/get-conversation-flow/{flow_id}", api_key, deadline
        )
    else:
        engine_label = f"a {engine_type}" if engine_type else "a missing"
        raise _engine_unsupported(
            f"it uses {engine_label} response engine, which can't be read. "
            "Only retell-llm and conversation-flow engines can be synced."
        )
    return cast(dict[str, Any], _safe(profile))


CONNECTOR_PROVIDERS = {"vapi": VAPI, "retell": RETELL, "retell_chat": RETELL}
_PROVIDER_LABELS = {VAPI: ("Vapi", "assistant"), RETELL: ("Retell", "agent")}
_ID_REFUSED_STATUSES = frozenset({400, 404, 422})
_PROFILE_UNREADABLE = frozenset(
    {"retell_response_engine_unsupported", "provider_part_unreadable"}
)


def _modality(connector: str, agent_type: str) -> str:
    return "chat" if connector == "retell_chat" or agent_type != "voice" else "voice"


def reads_at_connect(connector: str, assistant_id: str, api_key: str) -> bool:
    return connector in CONNECTOR_PROVIDERS and bool(assistant_id) and bool(api_key)


def connect_document(
    connector: str, *, assistant_id: str, api_key: str, agent_type: str
) -> dict[str, Any] | None:
    """The agent document of a Vapi or Retell agent about to be connected, read from
    its provider so an ID the provider does not know, or a key it refuses, is
    refused before anything is made. None for any other connector, when the ID or
    the key is missing, for a Retell agent whose response engine can't be read,
    and when a tool, LLM or flow it names is refused (the agent exists, its
    profile just isn't readable). An unreachable provider raises
    ``provider_unreachable``, which the caller can try again."""
    if not reads_at_connect(connector, assistant_id, api_key):
        return None
    provider = CONNECTOR_PROVIDERS[connector]
    modality = _modality(connector, agent_type)
    try:
        profile = read_profile(
            provider, assistant_id=assistant_id, api_key=api_key, modality=modality
        )
    except HostedHarnessError as exc:
        if exc.code in _PROFILE_UNREADABLE:
            logger.info("provider_document_skipped", provider=provider, code=exc.code)
            return None
        refused = _refused(provider, exc)
        if refused is None:
            raise
        raise refused from exc
    return profile_document(provider, assistant_id, profile, modality=modality)


def _refused(provider: str, exc: HostedHarnessError) -> HostedHarnessError | None:
    name, noun = _PROVIDER_LABELS[provider]
    status = (exc.details or {}).get("status")
    if exc.code == "provider_agent_not_found" or status in _ID_REFUSED_STATUSES:
        return HostedHarnessError(
            "provider_agent_not_found",
            f"{name} has no {noun} with this ID; check the ID and try again",
            status_code=422,
        )
    if exc.code == "provider_key_rejected":
        return HostedHarnessError(
            "provider_key_rejected",
            f"{name} refused this API key; check the key and try again",
            status_code=422,
        )
    return None


def profile_for_version(
    version, *, at_build: bool = False, raise_unreadable: bool = False
) -> dict[str, Any] | None:
    """The provider's definition of the agent as a version holds it: the profile its
    stored document carries, else one read now with the version's key. A document
    only connect stored is read again, and at a build the new read takes its place.
    None for a version of anything but a Vapi or Retell agent, or when it can't be
    read and nothing is stored; with ``raise_unreadable`` that failed read raises
    instead."""
    from simulate.models import AgentDefinition, HarnessAgentVersionRuntime
    from simulate.models.agent_setup import AgentVersionSetup
    from simulate.services.agent_definition import resolve_api_key_for_version
    from simulate.services.agent_setup import stored_agent

    document = stored_agent(version.id, with_raw_setup=True) or {}
    stored = (document.get("extension") or {}).get("profile")
    stored = stored if isinstance(stored, dict) and stored else None
    connect_only = (
        stored is not None
        and AgentVersionSetup.no_workspace_objects.filter(
            agent_version_id=version.id,
            status=AgentVersionSetup.Status.STORED,
            sdk_version=CONNECT_SDK_VERSION,
        ).exists()
    )
    if stored is not None and not connect_only:
        return stored
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(agent_version=version)
        .defer("credential_blob", "diff")
        .first()
    )
    if runtime is not None and runtime.source_kind != "provider":
        return stored
    definition = AgentDefinition.no_workspace_objects.filter(
        id=version.agent_definition_id
    ).first()
    source = (runtime.source if runtime is not None else None) or {}
    connector = str(source.get("provider") or getattr(definition, "provider", "") or "")
    provider = CONNECTOR_PROVIDERS.get(connector)
    if provider is None or definition is None:
        return stored
    modality = _modality(connector, definition.agent_type)
    assistant_id = str(source.get("assistant_id") or definition.assistant_id or "")
    try:
        profile = read_profile(
            provider,
            assistant_id=assistant_id,
            api_key=resolve_api_key_for_version(version) or "",
            modality=modality,
        )
    except HostedHarnessError as exc:
        logger.warning(
            "provider_profile_unavailable",
            agent_version_id=str(version.id),
            code=exc.code,
        )
        if not raise_unreadable or stored is not None:
            return stored
        refused = _refused(provider, exc)
        if refused is None:
            raise
        raise refused from exc
    if connect_only and at_build:
        _replace_connect_document(
            version,
            profile_document(provider, assistant_id, profile, modality=modality),
        )
    return profile


def _replace_connect_document(version, document: dict[str, Any]) -> None:
    from simulate.models.agent_setup import AgentVersionSetup
    from simulate.services.agent_setup import AgentStoreError, store_agent

    try:
        outcome = store_agent(
            agent_version_id=version.id,
            agent=document,
            sdk_version=PLATFORM_SDK_VERSION,
            origin=AgentVersionSetup.Origin.READING,
            replace_reading=True,
        )
    except AgentStoreError as exc:
        logger.warning(
            "provider_profile_not_replaced",
            agent_version_id=str(version.id),
            code=exc.code,
        )
        return
    if outcome == "unchanged":
        AgentVersionSetup.no_workspace_objects.filter(
            agent_version_id=version.id, sdk_version=CONNECT_SDK_VERSION
        ).update(sdk_version=PLATFORM_SDK_VERSION)


def profile_bytes_for_version(version) -> bytes | None:
    """``profile_for_version`` as the file agent-learning-kit reads it from."""
    profile = profile_for_version(version)
    if profile is None:
        return None
    return (json.dumps(profile, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _engine_unsupported(detail: str) -> HostedHarnessError:
    return HostedHarnessError(
        "retell_response_engine_unsupported",
        f"This Retell agent can't be synced: {detail}",
        status_code=422,
    )


def profile_digest(profile: Mapping[str, Any]) -> str:
    """What a Sync compares: the profile's content, nothing about when it was read."""
    body = json.dumps(
        profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(body).hexdigest()


def compute_setup_hash(agent: Mapping[str, Any]) -> str:
    """agent-learning-kit's setup hash, so a document the platform maps and one the
    SDK sends for the same agent compare equal."""
    hashed = copy.deepcopy(dict(agent))
    hashed.pop("setup_hash", None)
    hashed.pop("direction_answer", None)
    if isinstance(hashed.get("provider_ref"), dict):
        hashed["provider_ref"].pop("version", None)
    body = json.dumps(
        hashed,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return SETUP_HASH_PREFIX + hashlib.sha256(body).hexdigest()


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _tool(name: str, description: Any, kind: str, parameters: Any, url: Any):
    return {
        "name": str(name)[:_NAME_MAX],
        "description": _text(description),
        "kind": kind,
        "parameters": parameters if isinstance(parameters, Mapping) else None,
        "endpoint": {"url": str(url)} if url else None,
    }


def _vapi_tools(profile: Mapping[str, Any]) -> list[dict[str, Any]]:
    model = _mapping(profile.get("model"))
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in [*(model.get("tools") or []), *(profile.get("reusable_tools") or [])]:
        if not isinstance(raw, Mapping):
            continue
        function = _mapping(raw.get("function"))
        name = _text(function.get("name")) or _text(raw.get("name"))
        kind = str(raw.get("type") or "")
        if not name:
            name = kind or None
        if not name or name in seen:
            continue
        seen.add(name)
        url = _mapping(raw.get("server")).get("url")
        if kind == "function":
            # Vapi calls a function tool without a server of its own at the assistant's.
            url = url or profile.get("server_url")
        found.append(
            _tool(
                name,
                function.get("description") or raw.get("description"),
                "http" if url or kind == "function" else "builtin",
                function.get("parameters"),
                url,
            )
        )
    return found


def _vapi_prompt(profile: Mapping[str, Any]) -> str | None:
    model = _mapping(profile.get("model"))
    parts = [
        str(message.get("content") or "")
        for message in model.get("messages") or []
        if isinstance(message, Mapping) and message.get("role") == "system"
    ]
    return _text("\n\n".join(part for part in parts if part.strip()))


def _retell_tools(raw_tools: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raw_tools or []:
        if not isinstance(raw, Mapping):
            continue
        kind = str(raw.get("type") or "")
        name = _text(raw.get("name")) or kind or None
        if not name or name in seen:
            continue
        seen.add(name)
        url = raw.get("url") if kind == "custom" else None
        found.append(
            _tool(
                name,
                raw.get("description"),
                "http" if url else "builtin",
                raw.get("parameters"),
                url,
            )
        )
    return found


def profile_document(
    provider: str,
    assistant_id: str,
    profile: Mapping[str, Any],
    *,
    modality: str,
) -> dict[str, Any]:
    """The agent document for a provider profile, in the shape the SDK stores for a
    hosted agent, so the compatibility check and the Definition tab read it as
    they read any other."""
    agent_type = "voice" if modality == "voice" else "chat"
    gaps: list[str] = []
    if provider == VAPI:
        tools = _vapi_tools(profile)
        prompt = _vapi_prompt(profile)
        model = _mapping(profile.get("model"))
        voice = _mapping(profile.get("voice"))
        transcriber = _mapping(profile.get("transcriber"))
        units: list[dict[str, Any]] = [
            {
                "id": MAIN_UNIT,
                "shape": "single_prompt",
                "instructions": prompt,
                "tools": [tool["name"] for tool in tools],
                "transitions": [],
            }
        ]
        model_document = (
            {
                "provider": _text(model.get("provider")),
                "name": _text(model.get("model")),
                "temperature": _number(model.get("temperature")),
                "max_tokens": _integer(model.get("maxTokens")),
            }
            if _text(model.get("model"))
            else None
        )
        voice_document = (
            {
                "provider": _text(voice.get("provider")),
                "voice_id": _text(voice.get("voiceId")),
                "language": _text(transcriber.get("language")),
                "speed": _number(voice.get("speed")),
            }
            if _text(voice.get("voiceId"))
            else None
        )
    else:
        engine = str(profile.get("response_engine_type") or "")
        tools = _retell_tools(profile.get("general_tools"))
        units = [
            {
                "id": MAIN_UNIT,
                "shape": "single_prompt" if engine == "retell-llm" else "external",
                "instructions": _text(profile.get("general_prompt")),
                "tools": [tool["name"] for tool in tools],
                "transitions": [],
            }
        ]
        for state in profile.get("states") or []:
            if not isinstance(state, Mapping) or not _text(state.get("name")):
                continue
            state_tools = _retell_tools(state.get("tools"))
            for tool in state_tools:
                if tool["name"] not in {t["name"] for t in tools}:
                    tools.append(tool)
            unit_id = _unit_id(str(state["name"]))
            units.append(
                {
                    "id": unit_id,
                    "shape": "state",
                    "instructions": _text(state.get("state_prompt")),
                    "tools": [tool["name"] for tool in state_tools],
                    "transitions": [
                        _unit_id(str(edge.get("destination_state_name")))
                        for edge in state.get("edges") or []
                        if isinstance(edge, Mapping)
                        and _text(edge.get("destination_state_name"))
                    ],
                }
            )
        if engine == "conversation-flow":
            gaps.append("flow_not_described")
            flow = _mapping(profile.get("conversation_flow"))
            units[0]["instructions"] = _text(flow.get("global_prompt"))
            tools = _retell_tools(flow.get("tools"))
            units[0]["tools"] = [tool["name"] for tool in tools]
        model_document = (
            {
                "provider": None,
                "name": _text(profile.get("model")),
                "temperature": None,
                "max_tokens": None,
            }
            if _text(profile.get("model"))
            else None
        )
        voice_document = (
            {
                "provider": None,
                "voice_id": _text(profile.get("voice_id")),
                "language": _text(profile.get("language")),
                "speed": None,
            }
            if agent_type == "voice" and _text(profile.get("voice_id"))
            else None
        )
    seen: set[str] = set()
    unique_units: list[dict[str, Any]] = []
    for unit in units:
        if unit["id"] not in seen:
            seen.add(unit["id"])
            unique_units.append(unit)
    units = unique_units
    agent = {
        "schema_version": "1.0",
        "type": agent_type,
        "kind": "hosted",
        "name": (_text(profile.get("name")) or assistant_id)[:_NAME_MAX],
        "provider_ref": {"provider": provider, "id": assistant_id, "version": None},
        "behaviour": units,
        "tools": tools,
        "model": model_document,
        "voice": voice_document,
        "telephony": [],
        "supports": [],
        "direction_answer": None,
        "gaps": gaps,
        "instrumentation": "none",
        "extension": {"profile": copy.deepcopy(dict(profile))},
    }
    agent["setup_hash"] = compute_setup_hash(agent)
    return agent


def _unit_id(name: str) -> str:
    cleaned = "".join(
        char if char.isalnum() or char in "_.:-" else "_" for char in name.lower()
    ).strip("_")
    return (cleaned or "state")[:128]


def _number(value: Any) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return value
    return None


def _integer(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None
