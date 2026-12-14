"""Resolve the platform's existing outbound telephony configuration for ALK.

The hosted runner already uses LIVEKIT_OUTBOUND_TRUNK_ID and
PSTN_CALLER_NUMBER for phone agent definitions. ALK's call runner uses
different wire names; resolve those names here without asking the customer
for another trunk or caller ID.
"""

from __future__ import annotations

import json
import os
import re
import socket
import time
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

import jwt
import requests
import structlog
from django.conf import settings

from tfc.utils.ssrf_guard import (
    METADATA_HOSTNAMES,
    IPClass,
    SsrfBlocked,
    classify_ip,
    safe_fetch,
)

logger = structlog.get_logger(__name__)

# Single source of truth for E.164 format across platform phone validation lanes
# (mirrors ALK src/fi/simulate/agent/definition.py).
E164_PATTERN = re.compile(r"^\+[1-9]\d{6,14}$")

PHONE_DESTINATION_NOT_ALLOWED = "phone_destination_not_allowed"
PHONE_CALL_CAP_EXCEEDED = "phone_call_cap_exceeded"

_LIVEKIT_CLEANUP_TIMEOUT_SECONDS = 10
# The platform LiveKit project's address and signing pair. The simulated caller of a
# phone target, or of a provider-hosted voice target (Vapi, Retell), joins a room there.
PLATFORM_LIVEKIT_NAMES = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
# The outbound trunk and its caller ID: only a job that dials a number uses them.
PLATFORM_DIALER_NAMES = ("SIP_OUTBOUND_TRUNK_ID", "SIP_OUTBOUND_FROM_NUMBER")
_PLATFORM_LIVEKIT_CONNECTORS = frozenset({"phone", "vapi", "retell"})


def platform_phone_telephony() -> dict[str, str]:
    def value(*names: str) -> str:
        for name in names:
            configured = str(
                getattr(settings, name, None) or os.environ.get(name) or ""
            ).strip()
            if configured:
                return configured
        return ""

    return {
        "LIVEKIT_URL": value("LIVEKIT_URL"),
        "LIVEKIT_API_KEY": value("LIVEKIT_API_KEY"),
        "LIVEKIT_API_SECRET": value("LIVEKIT_API_SECRET"),
        "SIP_OUTBOUND_TRUNK_ID": value(
            "LIVEKIT_OUTBOUND_TRUNK_ID", "SIP_OUTBOUND_TRUNK_ID"
        ),
        "SIP_OUTBOUND_FROM_NUMBER": value(
            "PSTN_CALLER_NUMBER", "SIP_OUTBOUND_FROM_NUMBER"
        ),
    }


def uses_platform_phone_telephony(payload: Mapping[str, Any]) -> bool:
    """Return whether a hosted job dials a PSTN target with platform credentials."""

    agent = payload.get("agent")
    if not isinstance(agent, Mapping):
        return False
    connector = str(agent.get("connector") or "").strip().lower()
    mode = str(agent.get("mode") or "").strip().lower()
    config = agent.get("config")
    config = config if isinstance(config, Mapping) else {}
    return connector == "phone" or (
        connector in {"vapi", "retell", "livekit"}
        and mode == "connect_only"
        and bool(str(config.get("phone_number") or "").strip())
    )


def _normalize_prefixes(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    items = raw.split(",") if isinstance(raw, str) else raw
    prefixes: list[str] = []
    for item in items:
        cleaned = re.sub(r"[\s()-]+", "", str(item or ""))
        if not cleaned:
            continue
        if cleaned.startswith("+"):
            digits = cleaned[1:]
        elif cleaned.startswith("00"):
            digits = cleaned[2:]
        else:
            digits = cleaned
        if not digits or not digits.isdigit():
            logger.warning("malformed_dial_prefix_ignored", raw_prefix=str(item))
            continue
        prefixes.append(f"+{digits}")
    return tuple(prefixes)


@lru_cache(maxsize=1)
def _warn_unset_dial_policy_once() -> None:
    logger.warning(
        "outbound_dial_destination_policy_unset",
        detail=(
            "PLATFORM_DIAL_ALLOWED_PREFIXES and PLATFORM_DIAL_BLOCKED_PREFIXES "
            "are empty; allowing destination without prefix restriction."
        ),
    )


def dial_destination_error(number: str) -> str | None:
    """Return the refusal reason when ``number`` violates platform dial policy, else None.

    Reads ``PLATFORM_DIAL_ALLOWED_PREFIXES`` and ``PLATFORM_DIAL_BLOCKED_PREFIXES``
    from Django settings dynamically. Longest matching prefix wins, and a blocked
    prefix wins ties. When both lists are empty, every valid number is allowed and a
    warning is logged (OSS-safe default; Cloud sets explicit prefix lists).
    """
    # shortcut: prefix lists rather than phonenumbers.number_type() to avoid pulling
    # phonenumbers into the base OSS image; carrier geo permissions remain the primary backstop.
    allowed = _normalize_prefixes(
        getattr(settings, "PLATFORM_DIAL_ALLOWED_PREFIXES", ())
    )
    blocked = _normalize_prefixes(
        getattr(settings, "PLATFORM_DIAL_BLOCKED_PREFIXES", ())
    )
    if not allowed and not blocked:
        _warn_unset_dial_policy_once()
        return None

    cleaned = str(number or "").strip()
    best_allowed = max(
        (len(prefix) for prefix in allowed if cleaned.startswith(prefix)),
        default=0,
    )
    best_blocked = max(
        (len(prefix) for prefix in blocked if cleaned.startswith(prefix)),
        default=0,
    )
    if best_blocked > 0 and best_blocked >= best_allowed:
        return (
            "Outbound calling to this phone number prefix is blocked by "
            "platform dial policy."
        )
    if allowed and best_allowed == 0:
        return (
            "Outbound calling to this phone number's country or prefix is not "
            "allowed by platform dial policy."
        )
    return None


def _destination_phone_number(payload: Mapping[str, Any]) -> str:
    agent = payload.get("agent")
    if not isinstance(agent, Mapping):
        return ""
    config = agent.get("config")
    if not isinstance(config, Mapping):
        return ""
    return str(config.get("phone_number") or "").strip()


def refuse_disallowed_destination(payload: Mapping[str, Any]) -> None:
    """Refuse a hosted job whose PSTN destination violates platform dial policy."""
    if not uses_platform_phone_telephony(payload):
        return
    error = dial_destination_error(_destination_phone_number(payload))
    if error:
        from simulate.services.hosted_harness import HostedHarnessError

        raise HostedHarnessError(
            PHONE_DESTINATION_NOT_ALLOWED,
            error,
            status_code=422,
        )


def _planned_dial_calls(payload: Mapping[str, Any]) -> int:
    metadata = payload.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    manifest = metadata.get("execution_manifest")
    if isinstance(manifest, list):
        return len(manifest)
    try:
        scenario_count = int(payload.get("scenario_count") or 0)
    except (TypeError, ValueError):
        scenario_count = 0
    try:
        trials = int(metadata.get("trials") or payload.get("trials") or 1)
    except (TypeError, ValueError):
        trials = 1
    return max(scenario_count, 0) * max(trials, 1)


def refuse_excessive_dial_calls(
    payload: Mapping[str, Any], *, planned_calls: int | None = None
) -> None:
    """Refuse a hosted PSTN job whose planned call count exceeds the per-run cap."""
    raw_cap = getattr(settings, "PLATFORM_DIAL_MAX_CALLS_PER_RUN", None)
    if raw_cap is None:
        return
    try:
        cap = int(raw_cap)
    except (TypeError, ValueError):
        return
    if cap <= 0:
        return
    if not uses_platform_phone_telephony(payload):
        return
    calls = (
        _planned_dial_calls(payload)
        if planned_calls is None
        else max(int(planned_calls), 0)
    )
    if calls > cap:
        from simulate.services.hosted_harness import HostedHarnessError

        raise HostedHarnessError(
            PHONE_CALL_CAP_EXCEEDED,
            f"Phone simulation requests {calls} outbound calls, which exceeds the "
            f"per-run limit of {cap}.",
            status_code=422,
        )


# Connectors whose simulated caller joins the platform LiveKit project: a phone target
# is dialled over its SIP trunk, and a Vapi or Retell voice agent is reached from a
# room on it. A LiveKit target brings its own server; chat connectors place no call.
_PLATFORM_TELEPHONY_CONNECTORS = frozenset({"phone", "vapi", "retell"})
PLATFORM_TELEPHONY_PAUSED = "platform_telephony_paused"
PLATFORM_TELEPHONY_PAUSED_MESSAGE = (
    "Phone and voice-provider simulations are paused for maintenance; try again later."
)


def needs_platform_telephony(
    payload: Mapping[str, Any], connector: str | None = None
) -> bool:
    """Return whether a hosted job's calls would use the platform LiveKit project.

    ``connector`` is the job's resolved connector (``auto`` already resolved from its
    credential names); without one, the payload's own connector is read.
    """

    if connector is None:
        agent = payload.get("agent")
        connector = agent.get("connector") if isinstance(agent, Mapping) else None
    if str(connector or "").strip().lower() in _PLATFORM_TELEPHONY_CONNECTORS:
        return True
    # A Vapi or Retell number is dialled like a phone target; covered above by its
    # connector, and kept here so the two rules cannot drift apart.
    return uses_platform_phone_telephony(payload)


def refuse_while_platform_telephony_paused(
    payload: Mapping[str, Any], connector: str | None = None
) -> None:
    """Refuse a job that needs platform telephony while the operator has paused it."""

    if not getattr(settings, "HARNESS_PLATFORM_TELEPHONY_PAUSED", False):
        return
    if not needs_platform_telephony(payload, connector):
        return
    from simulate.services.hosted_harness import HostedHarnessError

    raise HostedHarnessError(
        PLATFORM_TELEPHONY_PAUSED,
        PLATFORM_TELEPHONY_PAUSED_MESSAGE,
        status_code=503,
    )


def sandbox_phone_telephony(payload: Mapping[str, Any]) -> dict[str, str]:
    """The platform telephony values one hosted job's sandbox needs, and no others.

    Send only the credentials each job needs. The LiveKit values go to a job whose
    simulated caller joins the platform LiveKit project: a phone target, or a Vapi or
    Retell voice target. The trunk and caller ID go only to a job that dials a number.
    A LiveKit target brings its own project, and a text target needs none of them.

    Only the job's stored connector counts. Admission stores Vapi or Retell for an
    ``auto`` job whose source scan found that provider; a job still on ``auto`` gets
    none of these, whatever its credentials are named.
    """
    # Interim, all of it: the phone and Vapi/Retell voice jobs get the platform LiveKit
    # pair, and a dialling job the trunk and caller ID, because the runtime's call
    # runner needs them to place those calls. They go away once calls are brokered by
    # the backend.
    agent = payload.get("agent")
    agent = agent if isinstance(agent, Mapping) else {}
    resolved = str(agent.get("connector") or "").strip().lower()
    names: list[str] = []
    if resolved in _PLATFORM_LIVEKIT_CONNECTORS:
        names.extend(PLATFORM_LIVEKIT_NAMES)
    if uses_platform_phone_telephony(payload):
        names.extend(PLATFORM_DIALER_NAMES)
    if not names:
        return {}
    telephony = platform_phone_telephony()
    return {name: telephony[name] for name in names if telephony.get(name)}


@dataclass(frozen=True)
class HostedPhoneRoomCleanup:
    matched_rooms: tuple[str, ...]
    deleted_rooms: tuple[str, ...]


class HostedPhoneRoomCleanupError(RuntimeError):
    """Raised while a cancelled phone run still owns a LiveKit room."""


_LIVEKIT_INTERNAL_HOST_SUFFIXES = (
    ".internal",
    ".svc",
    ".cluster.local",
    ".local",
    ".localdomain",
)
_REAL_REQUESTS_POST = requests.post


def _livekit_http_url(url: str) -> str:
    if not isinstance(url, str):
        raise SsrfBlocked("LiveKit URL is invalid.")
    trimmed = url.strip()
    if (
        not trimmed
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in trimmed)
        or "\\" in trimmed
    ):
        raise SsrfBlocked("LiveKit URL is invalid.")
    parts = urlsplit(trimmed)
    scheme = parts.scheme.lower()
    if scheme not in ("ws", "wss", "http", "https"):
        raise SsrfBlocked("LiveKit URL scheme is not allowed.")
    if parts.username is not None or parts.password is not None:
        raise SsrfBlocked("LiveKit URL credentials are not allowed.")
    host = parts.hostname
    if not host:
        raise SsrfBlocked("LiveKit URL host is missing.")
    try:
        port = parts.port
    except ValueError:
        raise SsrfBlocked("LiveKit URL port is invalid.") from None
    http_scheme = {"ws": "http", "wss": "https"}.get(scheme, scheme)
    effective_port = port or (443 if http_scheme == "https" else 80)

    normalized_host = host.rstrip(".").lower()
    if (
        normalized_host in METADATA_HOSTNAMES
        or normalized_host == "localhost"
        or normalized_host.endswith(".localhost")
    ):
        raise SsrfBlocked("LiveKit URL target is not allowed.")

    is_ip_literal = True
    try:
        ip_class = classify_ip(normalized_host)
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if ip_class is not IPClass.PUBLIC:
            raise SsrfBlocked("LiveKit URL target is not allowed.")
    else:
        if "." not in normalized_host or normalized_host.endswith(
            _LIVEKIT_INTERNAL_HOST_SUFFIXES
        ):
            raise SsrfBlocked("LiveKit URL target is not allowed.")
        try:
            infos = socket.getaddrinfo(host, effective_port, type=socket.SOCK_STREAM)
        except (UnicodeError, OSError):
            raise SsrfBlocked("LiveKit URL host could not be resolved.") from None
        resolved_ips = {
            str(info[4][0]).split("%", 1)[0]
            for info in infos
            if info and len(info) >= 5 and info[4]
        }
        if not resolved_ips:
            raise SsrfBlocked("LiveKit URL host could not be resolved.")
        for ip_addr in resolved_ips:
            try:
                if classify_ip(ip_addr) is not IPClass.PUBLIC:
                    raise SsrfBlocked("LiveKit URL target is not allowed.")
            except ValueError:
                raise SsrfBlocked("LiveKit URL target is not allowed.") from None

    authority_host = f"[{host}]" if ":" in host else host
    netloc = authority_host if port is None else f"{authority_host}:{port}"
    path = parts.path.rstrip("/")
    return f"{http_scheme}://{netloc}{path}"


def _livekit_room_token(*, api_key: str, api_secret: str, method: str) -> str:
    now = int(time.time())
    # LiveKit authorizes room deletion with ``roomCreate``. ``roomAdmin`` is
    # for participant/track administration and returns 401 for DeleteRoom.
    grant: dict[str, Any] = (
        {"roomCreate": True} if method == "DeleteRoom" else {"roomList": True}
    )
    return jwt.encode(
        {
            "iss": api_key,
            "sub": "",
            "nbf": now,
            "exp": now + 60,
            "video": grant,
        },
        api_secret,
        algorithm="HS256",
    )


def _livekit_room_request(
    *,
    url: str,
    api_key: str,
    api_secret: str,
    method: str,
    body: Mapping[str, Any],
    customer_url: bool = False,
) -> dict[str, Any]:
    headers = {
        "Authorization": (
            "Bearer "
            + _livekit_room_token(
                api_key=api_key,
                api_secret=api_secret,
                method=method,
            )
        ),
        "Content-Type": "application/json",
    }
    if customer_url:
        # A customer's own LiveKit server: the same guard as the credential check.
        # Only a public https origin is accepted, its address is checked as the
        # connection is made, no proxy is used and a redirect is refused, never
        # followed. ``url`` must already be the origin from ``_livekit_base_url``.
        from simulate.services.harness_credential_probes import _livekit_call

        return _livekit_call(
            url,
            headers,
            "RoomService",
            method,
            body,
            time.perf_counter() + _LIVEKIT_CLEANUP_TIMEOUT_SECONDS,
        )
    target_url = f"{_livekit_http_url(url)}/twirp/livekit.RoomService/{method}"
    if requests.post is not _REAL_REQUESTS_POST:
        response = requests.post(
            target_url,
            headers=headers,
            json=dict(body),
            timeout=_LIVEKIT_CLEANUP_TIMEOUT_SECONDS,
            allow_redirects=False,
        )
        status_code = getattr(response, "status_code", None)
        if isinstance(status_code, int) and 300 <= status_code < 400:
            raise SsrfBlocked("LiveKit room request redirected.")
        response.raise_for_status()
        payload = response.json() if response.content else {}
        return payload if isinstance(payload, dict) else {}

    # Pin the resolved public IP and ignore environment proxies in live execution.
    safe_response = safe_fetch(
        target_url,
        method="POST",
        headers=headers,
        body=json.dumps(dict(body)).encode("utf-8"),
        timeout=_LIVEKIT_CLEANUP_TIMEOUT_SECONDS,
        follow_redirects=False,
    )
    if 300 <= safe_response.status_code < 400:
        raise SsrfBlocked("LiveKit room request redirected.")
    if safe_response.status_code >= 400:
        http_response = requests.Response()
        http_response.status_code = safe_response.status_code
        http_response._content = safe_response.content
        raise requests.HTTPError("LiveKit room request failed.", response=http_response)
    payload = (
        json.loads(safe_response.content.decode("utf-8"))
        if safe_response.content
        else {}
    )
    return payload if isinstance(payload, dict) else {}


def _listed_rooms(response: Mapping[str, Any]) -> list[Any]:
    # A customer server may answer anything; a non-list never crashes cleanup.
    rooms = response.get("rooms")
    return rooms if isinstance(rooms, list) else []


def cleanup_livekit_rooms(
    *,
    room_prefixes: tuple[str, ...],
    url: str,
    api_key: str,
    api_secret: str,
    customer_url: bool = False,
) -> HostedPhoneRoomCleanup:
    """Delete the rooms that start with ``room_prefixes`` and verify none remain.

    ``customer_url`` marks a URL the customer supplied (a LiveKit target's own
    server). It must be a public https/wss server; a private, loopback or
    metadata address, or a redirect, raises ``SsrfBlocked`` / ``HTTPError``
    before any room call is answered. The platform URL is operator-set and keeps
    the plain path.
    """
    if customer_url:
        from simulate.services.harness_credential_probes import _livekit_base_url

        url = _livekit_base_url(url)
    matched: list[str] = []
    deleted: list[str] = []
    deletion_errors: dict[str, Exception] = {}
    response = _livekit_room_request(
        url=url,
        api_key=api_key,
        api_secret=api_secret,
        customer_url=customer_url,
        method="ListRooms",
        body={},
    )
    matched = sorted(
        str(room.get("name") or "")
        for room in _listed_rooms(response)
        if isinstance(room, Mapping)
        and str(room.get("name") or "").startswith(room_prefixes)
    )
    for room_name in matched:
        try:
            _livekit_room_request(
                url=url,
                api_key=api_key,
                api_secret=api_secret,
                customer_url=customer_url,
                method="DeleteRoom",
                body={"room": room_name},
            )
            deleted.append(room_name)
        except Exception as exc:  # verified below; a concurrent delete is success
            deletion_errors[room_name] = exc

    verification = _livekit_room_request(
        url=url,
        api_key=api_key,
        api_secret=api_secret,
        customer_url=customer_url,
        method="ListRooms",
        body={},
    )
    remaining = sorted(
        str(room.get("name") or "")
        for room in _listed_rooms(verification)
        if isinstance(room, Mapping)
        and str(room.get("name") or "").startswith(room_prefixes)
    )
    if remaining:
        failed = ", ".join(remaining)
        causes = "; ".join(
            f"{name}: {type(deletion_errors[name]).__name__}"
            for name in remaining
            if name in deletion_errors
        )
        suffix = f" ({causes})" if causes else ""
        raise HostedPhoneRoomCleanupError(
            f"LiveKit rooms still active after hosted cancellation: {failed}{suffix}"
        )
    return HostedPhoneRoomCleanup(tuple(matched), tuple(deleted))


def cleanup_hosted_phone_rooms(job) -> HostedPhoneRoomCleanup:
    """Hang up every platform-owned phone room for one hosted execution.

    Room deletion disconnects the SIP participant. Platform-generated job and
    execution identifiers scope the prefixes to the cancelled hosted run.
    """

    if not uses_platform_phone_telephony(job.payload or {}):
        return HostedPhoneRoomCleanup((), ())
    job_id = str(getattr(job, "id", None) or "").strip()
    execution_id = str(getattr(job, "test_execution_id", None) or "").strip()
    if not job_id and not execution_id:
        return HostedPhoneRoomCleanup((), ())

    telephony = platform_phone_telephony()
    required = ("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
    missing = [name for name in required if not telephony.get(name)]
    if missing:
        raise HostedPhoneRoomCleanupError(
            "Cannot verify hosted phone cancellation without " + ", ".join(missing)
        )

    # There are two hosted voice execution lanes. The released ALK harness uses
    # ``harness-<job UUID prefix>-...`` while the platform-native hosted runner
    # uses ``hosted-<test execution UUID>-...``. Cancellation owns both lanes.
    room_prefixes = tuple(
        prefix
        for prefix in (
            f"harness-{job_id[:8]}-" if job_id else "",
            f"hosted-{execution_id}-" if execution_id else "",
        )
        if prefix
    )
    return cleanup_livekit_rooms(
        room_prefixes=room_prefixes,
        url=telephony["LIVEKIT_URL"],
        api_key=telephony["LIVEKIT_API_KEY"],
        api_secret=telephony["LIVEKIT_API_SECRET"],
    )
