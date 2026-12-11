"""Resolve the platform's existing outbound telephony configuration for ALK.

The hosted runner already uses LIVEKIT_OUTBOUND_TRUNK_ID and
PSTN_CALLER_NUMBER for phone agent definitions. ALK's call runner uses
different wire names; resolve those names here without asking the customer
for another trunk or caller ID.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import jwt
import requests
from django.conf import settings

from tfc.utils.ssrf_guard import (
    BodyTooLarge,
    HostNotResolved,
    SsrfBlocked,
    safe_fetch,
)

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
        connector in {"vapi", "retell"}
        and mode == "connect_only"
        and bool(str(config.get("phone_number") or "").strip())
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
) -> dict[str, Any]:
    from simulate.services.harness_credential_probes import (
        LIVEKIT_MAX_RESPONSE_BYTES,
        livekit_https_origin,
    )

    origin = livekit_https_origin(url)
    try:
        response = safe_fetch(
            f"{origin}/twirp/livekit.RoomService/{method}",
            method="POST",
            timeout=_LIVEKIT_CLEANUP_TIMEOUT_SECONDS,
            total_timeout=_LIVEKIT_CLEANUP_TIMEOUT_SECONDS,
            max_bytes=LIVEKIT_MAX_RESPONSE_BYTES,
            headers={
                "Authorization": (
                    "Bearer "
                    + _livekit_room_token(
                        api_key=api_key,
                        api_secret=api_secret,
                        method=method,
                    )
                ),
                "Content-Type": "application/json",
            },
            body=json.dumps(dict(body)).encode(),
            follow_redirects=False,
        )
    except TimeoutError:
        raise requests.Timeout("LiveKit room request timed out") from None
    except HostNotResolved as exc:
        raise requests.ConnectionError(str(exc)) from None
    except (BodyTooLarge, SsrfBlocked):
        raise
    except ValueError as exc:
        raise requests.ConnectionError(str(exc)) from None
    if response.status_code >= 300:
        answered = requests.Response()
        answered.status_code = response.status_code
        what = "redirected" if response.status_code < 400 else "returned an error"
        raise requests.HTTPError(
            f"LiveKit {what} (HTTP {response.status_code})", response=answered
        )
    payload = json.loads(response.content) if response.content else {}
    if not isinstance(payload, dict):
        raise ValueError("Expected a LiveKit response object.")
    return payload


def cleanup_livekit_rooms(
    *, room_prefixes: tuple[str, ...], url: str, api_key: str, api_secret: str
) -> HostedPhoneRoomCleanup:
    matched: list[str] = []
    deleted: list[str] = []
    deletion_errors: dict[str, Exception] = {}
    response = _livekit_room_request(
        url=url,
        api_key=api_key,
        api_secret=api_secret,
        method="ListRooms",
        body={},
    )
    matched = sorted(
        str(room.get("name") or "")
        for room in response.get("rooms", [])
        if isinstance(room, Mapping)
        and str(room.get("name") or "").startswith(room_prefixes)
    )
    for room_name in matched:
        try:
            _livekit_room_request(
                url=url,
                api_key=api_key,
                api_secret=api_secret,
                method="DeleteRoom",
                body={"room": room_name},
            )
            deleted.append(room_name)
        except SsrfBlocked:
            raise
        except Exception as exc:  # verified below; a concurrent delete is success
            deletion_errors[room_name] = exc

    verification = _livekit_room_request(
        url=url,
        api_key=api_key,
        api_secret=api_secret,
        method="ListRooms",
        body={},
    )
    remaining = sorted(
        str(room.get("name") or "")
        for room in verification.get("rooms", [])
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
