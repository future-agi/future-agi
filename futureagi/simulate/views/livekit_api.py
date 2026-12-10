"""LiveKit agent worker internal API and webhook handler.

Two authentication modes:
1. **Internal API** (agent worker → backend): a per-call token minted at
   dispatch or by phone resolution (``Authorization: Bearer vct1.…``), bound
   to one call and its organization; or the shared ``INTERNAL_API_SECRET``,
   which the call routes accept while ``VOICE_INTERNAL_LEGACY_SECRET`` is on.
   Phone resolution takes ``VOICE_PHONE_RESOLUTION_SECRET``, or the shared
   secret while ``VOICE_PHONE_RESOLUTION_LEGACY_SECRET`` is on.
2. **Webhook** (LiveKit server → backend): JWT-signed by LiveKit using
   API key/secret, verified via ``livekit.api.WebhookReceiver``.
"""

from __future__ import annotations

import inspect
import re
import secrets
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import requests
import structlog
from django.conf import settings
from drf_yasg import openapi
from drf_yasg.utils import swagger_auto_schema
from rest_framework import serializers, status
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from simulate.models import AgentDefinition, AgentVersion
from simulate.models.test_execution import CallTranscript
from simulate.repositories import (
    CallExecutionRepository,
    CallTranscriptRepository,
    PhoneNumberRepository,
)
from simulate.repositories.call_execution import CallBinding
from simulate.services.agent_definition import (
    CredentialsNeedReentry,
    is_masked,
    refuse_moved_secrets,
)
from simulate.services.voice_call_tokens import (
    CALL_TOKEN_PREFIX,
    CallToken,
    CallTokenError,
    call_token_ttl,
    call_tokens_enabled,
    mint_call_token,
    verify_call_token,
)
from simulate.utils.ended_reason import EndedReasonSource, stored_ended_reason_source
from tfc.ee_loader import is_cloud_env
from tfc.utils.api_contracts import validated_request
from tfc.utils.api_serializers import ApiTextErrorResponseSerializer
from tfc.utils.base_viewset import without_workspace
from tfc.utils.general_methods import GeneralMethods
from tracer.models.observability_provider import ProviderChoices
from simulate.views.scoping import run_test_workspace_filter

logger = structlog.get_logger(__name__)

LIVEKIT_WEBHOOK_REQUEST = openapi.Schema(
    type=openapi.TYPE_OBJECT,
    description="LiveKit webhook payload verified against the Authorization JWT.",
)


class LiveKitErrorResponseSerializer(ApiTextErrorResponseSerializer):
    pass


_gm = GeneralMethods()

# What ValidateLiveKitCredentialsView answers on Future AGI Cloud instead of
# probing the customer's LiveKit URL from the backend (T6 #7b).
LIVEKIT_NOT_VERIFIED_ON_CLOUD = (
    "LiveKit credentials not verified on Future AGI Cloud: Future AGI does not "
    "contact customer LiveKit URLs from its servers; connection problems will "
    "show when a run connects."
)


class LiveKitOkResponseSerializer(serializers.Serializer):
    ok = serializers.BooleanField()


class LiveKitTranscriptRowSerializer(serializers.Serializer):
    role = serializers.CharField(required=False)
    content = serializers.CharField(required=False)
    start_time_ms = serializers.IntegerField(required=False)
    end_time_ms = serializers.IntegerField(required=False, default=0)


class LiveKitTranscriptsRequestSerializer(LiveKitTranscriptRowSerializer):
    transcripts = LiveKitTranscriptRowSerializer(many=True, required=False)


class LiveKitTranscriptCreatedResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField(required=False)
    created = serializers.IntegerField(required=False)


class LiveKitCallConfigResponseSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    call_metadata = serializers.DictField(child=serializers.JSONField())
    provider_call_data = serializers.DictField(child=serializers.JSONField())
    status = serializers.CharField()
    ended_reason = serializers.CharField(allow_blank=True)
    duration_seconds = serializers.IntegerField(allow_null=True)


class LiveKitPhoneResolutionResponseSerializer(serializers.Serializer):
    call_id = serializers.UUIDField()
    call_metadata = serializers.DictField(child=serializers.JSONField())
    provider_call_data = serializers.DictField(child=serializers.JSONField())
    status = serializers.CharField()
    # The agent worker's credential for the resolved call's own routes.
    call_token = serializers.CharField(required=False)


class LiveKitCallExecutionUpdateRequestSerializer(serializers.Serializer):
    provider_call_data = serializers.DictField(
        child=serializers.JSONField(), required=False
    )
    started_at = serializers.DateTimeField(required=False)
    completed_at = serializers.DateTimeField(required=False)
    ended_at = serializers.DateTimeField(required=False)
    duration_seconds = serializers.IntegerField(required=False, min_value=0)
    ended_reason = serializers.CharField(required=False, allow_blank=True)
    service_provider_call_id = serializers.CharField(required=False, allow_blank=True)


class LiveKitTemporalSignalRequestSerializer(serializers.Serializer):
    workflow_id = serializers.CharField(required=False, allow_blank=True)
    call_id = serializers.UUIDField(required=False)
    status = serializers.CharField(required=False, default="completed")
    duration_seconds = serializers.IntegerField(required=False, min_value=0, default=0)
    end_reason = serializers.CharField(
        required=False,
        allow_blank=True,
        default="agent_session_closed",
    )


class LiveKitListenerTokenResultSerializer(serializers.Serializer):
    token = serializers.CharField()
    url = serializers.CharField()
    room_name = serializers.CharField()


class LiveKitListenerTokenResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = LiveKitListenerTokenResultSerializer()


class ValidateLiveKitCredentialsRequestSerializer(serializers.Serializer):
    livekit_url = serializers.CharField()
    api_key = serializers.CharField()
    api_secret = serializers.CharField()
    agent_name = serializers.CharField(required=False, allow_blank=True)
    agent_definition_id = serializers.UUIDField(required=False)


class ValidateLiveKitCredentialsResultSerializer(serializers.Serializer):
    valid = serializers.BooleanField()
    error = serializers.CharField(required=False, allow_blank=True)
    # Future AGI Cloud only: the check was not run (skipped), so nothing was
    # verified, and ``message`` says why.
    verified = serializers.BooleanField(required=False)
    skipped = serializers.BooleanField(required=False)
    message = serializers.CharField(required=False, allow_blank=True)


class ValidateLiveKitCredentialsResponseSerializer(serializers.Serializer):
    status = serializers.BooleanField(default=True)
    result = ValidateLiveKitCredentialsResultSerializer()


# ---------------------------------------------------------------------------
# Async-aware DRF APIView base
# ---------------------------------------------------------------------------


class AsyncAPIView(APIView):
    """APIView subclass that correctly awaits async handler methods.

    DRF's ``APIView.dispatch()`` does not await async handlers, causing
    them to return coroutine objects instead of Response instances.
    This override detects async handlers and awaits them.
    """

    async def dispatch(self, request, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        request = self.initialize_request(request, *args, **kwargs)
        self.request = request
        self.headers = self.default_response_headers

        try:
            self.initial(request, *args, **kwargs)
            await self.initial_async(request, *args, **kwargs)

            if request.method.lower() in self.http_method_names:
                handler = getattr(
                    self, request.method.lower(), self.http_method_not_allowed
                )
            else:
                handler = self.http_method_not_allowed

            response = handler(request, *args, **kwargs)
            if inspect.isawaitable(response):
                response = await response

        except Exception as exc:
            response = self.handle_exception(exc)

        self.response = self.finalize_response(request, response, *args, **kwargs)
        return self.response

    async def initial_async(self, request: Request, *args, **kwargs) -> None:
        """Checks that need the database, run after ``initial()``."""
        return None


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

_CALL_TOKEN_REFUSED = "The token is not valid for this call"
_CALL_TOKEN_NOT_ACCEPTED = "A call token is not accepted on this route"
_CALL_TOKEN_SCOPES = ("url", "workflow")


class InternalAPIView(AsyncAPIView):
    """Base view for the agent worker's requests.

    Accepts a per-call token on routes that opt in through
    ``call_token_scope``, ``VOICE_PHONE_RESOLUTION_SECRET`` on routes that
    opt in through ``accepts_phone_resolution_secret``, and the shared
    ``INTERNAL_API_SECRET`` while the setting named by
    ``legacy_secret_setting`` is on. Skips DRF's default
    authentication/permission classes — the agent worker is a service, not a
    user.
    """

    authentication_classes = []
    permission_classes = []
    # How a call token is bound on this route: "url" to the call_id in the
    # path, "workflow" to the workflow stored on the token's call. Any other
    # value, None included, refuses call tokens.
    call_token_scope: str | None = None
    accepts_phone_resolution_secret = False
    # The setting that says whether this route still accepts the shared secret.
    legacy_secret_setting = "VOICE_INTERNAL_LEGACY_SECRET"
    # Per request (DRF builds a view instance per request): what the verified
    # token names, and what is stored on that call.
    voice_call: CallToken | None = None
    voice_call_binding: CallBinding | None = None

    def get_authenticate_header(self, request: Request) -> str:
        return "Bearer"

    def initial(self, request: Request, *args, **kwargs) -> None:
        super().initial(request, *args, **kwargs)
        self.voice_call = None
        self.voice_call_binding = None
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if not auth_header.startswith("Bearer "):
            raise _forbidden("Missing Bearer token")

        token = auth_header[7:]
        if token.startswith(CALL_TOKEN_PREFIX):
            if not call_tokens_enabled():
                raise _forbidden("Invalid token")
            if self.call_token_scope not in _CALL_TOKEN_SCOPES:
                raise _denied(_CALL_TOKEN_NOT_ACCEPTED)
            try:
                self.voice_call = verify_call_token(token)
            except CallTokenError:
                raise _forbidden("Invalid token") from None
            return

        narrow = getattr(settings, "VOICE_PHONE_RESOLUTION_SECRET", "")
        if self.accepts_phone_resolution_secret and _secret_matches(token, narrow):
            logger.info(
                "livekit_api_phone_resolution_secret_accepted",
                route=type(self).__name__,
            )
            return

        # No default: a setting name that does not exist fails loudly.
        if not getattr(settings, self.legacy_secret_setting):
            raise _forbidden("Invalid token")

        secret = settings.INTERNAL_API_SECRET
        if not secret:
            raise _forbidden("INTERNAL_API_SECRET not configured")

        # Compare as UTF-8 bytes: compare_digest refuses non-ASCII str input.
        if not secrets.compare_digest(token.encode("utf-8"), secret.encode("utf-8")):
            raise _forbidden("Invalid token")
        logger.info("livekit_api_legacy_secret_accepted", route=type(self).__name__)

    async def initial_async(self, request: Request, *args, **kwargs) -> None:
        """Bind a call token to its call, that call's organization and the
        call's current dispatch: on "url" routes the call must be the one in
        the path; "workflow" routes check the signalled workflow in their
        handler. A token from an earlier dispatch of the call (a rerun stores a
        new workflow) is refused."""
        if self.voice_call is None:
            return
        call_id = self.voice_call.call_id
        if self.call_token_scope == "url":
            if not _same_id(kwargs.get("call_id"), call_id):
                raise _denied(_CALL_TOKEN_REFUSED)
        elif self.call_token_scope != "workflow":
            raise _denied(_CALL_TOKEN_NOT_ACCEPTED)
        binding = await CallExecutionRepository.get_call_binding(call_id)
        if binding is None or not _same_id(
            binding.organization_id, self.voice_call.organization_id
        ):
            raise _denied(_CALL_TOKEN_REFUSED)
        if binding.workflow_id != self.voice_call.workflow_id:
            raise _denied("The token is from an earlier dispatch of this call")
        self.voice_call_binding = binding


def _secret_matches(token: str, secret: object) -> bool:
    """Constant-time comparison with a configured secret; an empty one never
    matches."""
    if not isinstance(secret, str) or not secret:
        return False
    return secrets.compare_digest(token.encode("utf-8"), secret.encode("utf-8"))


def _forbidden(detail: str):
    from rest_framework.exceptions import AuthenticationFailed

    return AuthenticationFailed(detail)


def _denied(detail: str):
    from rest_framework.exceptions import PermissionDenied

    return PermissionDenied(detail)


def _same_id(left: object, right: object) -> bool:
    """Compare two ids as UUIDs when both parse, otherwise as exact strings."""
    if left is None or right is None:
        return False
    try:
        return uuid.UUID(str(left)) == uuid.UUID(str(right))
    except ValueError:
        return str(left) == str(right)


# ---------------------------------------------------------------------------
# GET /simulate/api/livekit/call-config/<call_id>/
# ---------------------------------------------------------------------------


class CallConfigView(InternalAPIView):
    """Return call config for a given call execution."""

    call_token_scope = "url"

    @swagger_auto_schema(
        responses={
            200: LiveKitCallConfigResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
    )
    async def get(self, request: Request, call_id: str) -> Response:
        config = await CallExecutionRepository.get_call_config(call_id)
        if config is None:
            return _gm.not_found("CallExecution not found")
        return Response(config)


# ---------------------------------------------------------------------------
# POST /simulate/api/livekit/transcripts/<call_id>/
# ---------------------------------------------------------------------------


class TranscriptsView(InternalAPIView):
    """Create transcript row(s) for a call execution."""

    call_token_scope = "url"

    @validated_request(
        request_serializer=LiveKitTranscriptsRequestSerializer,
        responses={
            201: LiveKitTranscriptCreatedResponseSerializer,
            400: LiveKitErrorResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    async def post(self, request: Request, call_id: str) -> Response:
        data = request.validated_data
        if self.voice_call is not None:
            problem = _call_token_transcript_problem(data)
            if problem is not None:
                refused: Response = _gm.bad_request(problem)
                return refused

        # Bulk mode: {"transcripts": [{role, content, start_time_ms}, ...]}
        if "transcripts" in data:
            transcripts = data["transcripts"]
            if not isinstance(transcripts, list) or not transcripts:
                return _gm.bad_request("transcripts must be a non-empty list")
            try:
                count = await CallTranscriptRepository.bulk_create(call_id, transcripts)
            except Exception:
                logger.exception("livekit_api_bulk_transcript_failed", call_id=call_id)
                return _gm.not_found("CallExecution not found")
            return Response({"created": count}, status=status.HTTP_201_CREATED)

        # Single mode: {role, content, start_time_ms}
        for field in ("role", "content", "start_time_ms"):
            if field not in data:
                return _gm.bad_request(f"Missing required field: {field}")
        try:
            result = await CallTranscriptRepository.create(
                call_id=call_id,
                role=data["role"],
                content=data["content"],
                start_time_ms=data["start_time_ms"],
                end_time_ms=data.get("end_time_ms", 0),
            )
        except Exception:
            logger.exception("livekit_api_transcript_failed", call_id=call_id)
            return _gm.not_found("CallExecution not found")
        return Response(result, status=status.HTTP_201_CREATED)


# Bounds on what a call token may write per transcripts request.
_CALL_TOKEN_MAX_TRANSCRIPT_ROWS = 500
_CALL_TOKEN_MAX_TRANSCRIPT_CHARS = 20_000
_TRANSCRIPT_ROLES = frozenset(CallTranscript.SpeakerRole.values)


def _call_token_transcript_problem(data: Any) -> str | None:
    """Why a call token's transcripts request is refused, or None."""
    rows = data["transcripts"] if "transcripts" in data else [data]
    if not isinstance(rows, list):
        return None
    if len(rows) > _CALL_TOKEN_MAX_TRANSCRIPT_ROWS:
        return f"At most {_CALL_TOKEN_MAX_TRANSCRIPT_ROWS} transcript rows per request"
    for row in rows:
        role = row.get("role")
        if role is not None and role not in _TRANSCRIPT_ROLES:
            return f"Unknown transcript role: {role}"
        content = row.get("content")
        if isinstance(content, str) and len(content) > _CALL_TOKEN_MAX_TRANSCRIPT_CHARS:
            return (
                f"Transcript content is limited to "
                f"{_CALL_TOKEN_MAX_TRANSCRIPT_CHARS} characters"
            )
    return None


# ---------------------------------------------------------------------------
# GET /simulate/api/livekit/phone-resolution/<phone_number>/
# ---------------------------------------------------------------------------


class PhoneResolutionView(InternalAPIView):
    """Resolve a phone number to its linked call config."""

    # The worker calls this before it knows which call it serves, so there is
    # no call token to bind. This route takes VOICE_PHONE_RESOLUTION_SECRET,
    # which no other route accepts, or the shared secret while its own
    # VOICE_PHONE_RESOLUTION_LEGACY_SECRET is on (VOICE_INTERNAL_LEGACY_SECRET
    # governs the call routes only). A resolved answer carries a call token
    # for that call, which the worker uses for the call's own routes.
    call_token_scope = None
    accepts_phone_resolution_secret = True
    legacy_secret_setting = "VOICE_PHONE_RESOLUTION_LEGACY_SECRET"

    @swagger_auto_schema(
        responses={
            200: LiveKitPhoneResolutionResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
    )
    async def get(self, request: Request, phone_number: str) -> Response:
        config = await PhoneNumberRepository.resolve_to_call_config(phone_number)
        if config is None:
            return _gm.not_found("No IN_USE phone number found")
        call_token = await _resolved_call_token(config)
        if call_token is not None:
            config = {**config, "call_token": call_token}
        return Response(config)


async def _resolved_call_token(config: dict[str, Any]) -> str | None:
    """A token for the one call a phone number resolved to, minted as at
    dispatch: the call's organization, its stored workflow, and a lifetime
    from its voice settings. None when tokens are off or the call cannot be
    found."""
    call_id = config.get("call_id")
    if not call_id or not call_tokens_enabled():
        return None
    binding = await CallExecutionRepository.get_call_binding(call_id)
    if binding is None:
        return None
    metadata = config.get("call_metadata")
    if not isinstance(metadata, dict):
        metadata = {}
    voice_settings = metadata.get("voice_settings")
    if not isinstance(voice_settings, dict):
        voice_settings = None
    return mint_call_token(
        call_id,
        binding.organization_id,
        call_token_ttl(voice_settings),
        workflow_id=binding.workflow_id,
    )


# ---------------------------------------------------------------------------
# PATCH /simulate/api/livekit/call-execution/<call_id>/
# ---------------------------------------------------------------------------


class CallExecutionUpdateView(InternalAPIView):
    """Update lifecycle fields on a call execution."""

    call_token_scope = "url"

    @validated_request(
        request_serializer=LiveKitCallExecutionUpdateRequestSerializer,
        responses={
            200: LiveKitOkResponseSerializer,
            400: LiveKitErrorResponseSerializer,
            404: LiveKitErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    async def patch(self, request: Request, call_id: str) -> Response:
        data = request.validated_data
        allowed_fields = {
            "provider_call_data",
            "started_at",
            "completed_at",
            "ended_at",
            "duration_seconds",
            "ended_reason",
            "service_provider_call_id",
        }
        kwargs = {k: v for k, v in data.items() if k in allowed_fields}
        if not kwargs:
            return _gm.bad_request("No valid fields provided")
        if self.voice_call is not None:
            await _check_call_token_update(self.voice_call_binding, call_id, kwargs)

        # Only our agent worker holds the internal secret; the reason it sends
        # is the LiveKit session's own end reason.
        updated = await CallExecutionRepository.update_lifecycle(
            call_id,
            **kwargs,
            ended_reason_source=(
                EndedReasonSource.PROVIDER if "ended_reason" in kwargs else None
            ),
        )
        if not updated:
            return _gm.not_found("CallExecution not found")
        return Response({"ok": True})


# What a call token may write: the fields and LiveKit keys the agent worker
# writes, and nothing else. Other provider_call_data buckets and other LiveKit
# keys may only repeat a value already stored (the worker echoes back what
# phone resolution returned).
_CALL_TOKEN_FIELDS = frozenset(
    {
        "provider_call_data",
        "ended_reason",
        "service_provider_call_id",
        "duration_seconds",
        "started_at",
        "ended_at",
        "completed_at",
    }
)
# The longest call duration the worker may report: the longest call the
# workflow monitors plus the closing buffer (a token's longest lifetime).
_MAX_CALL_DURATION_SECONDS = 4 * 60 * 60 + 30 * 60
_DURATION_TOO_LONG = f"duration_seconds is at most {_MAX_CALL_DURATION_SECONDS}"


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_number(value: object) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _is_dict(value: object) -> bool:
    return isinstance(value, dict)


# Usage quantities feed integer cost fields; no real quantity comes near this.
_USAGE_MAX_NUMBER = 1_000_000_000


# Usage is a few levels deep; anything nested deeper is refused.
_USAGE_MAX_DEPTH = 32


def _numbers_bounded(value: object) -> bool:
    """Nesting is at most 32 levels deep, and every number in it is finite and
    at most 1e9 in size. Walked without recursion."""
    pending: list[tuple[object, int]] = [(value, 0)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, dict | list):
            if depth >= _USAGE_MAX_DEPTH:
                return False
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
        elif isinstance(item, int | float) and not isinstance(item, bool):
            # NaN and infinities fail this comparison too.
            if not abs(item) <= _USAGE_MAX_NUMBER:
                return False
    return True


def _is_usage(value: object) -> bool:
    return isinstance(value, dict) and _numbers_bounded(value)


# LiveKit keys the worker reports freely, each with the type it sends.
_CALL_TOKEN_LIVEKIT_KEYS = {
    "recording_offset_ms": _is_int,
    "egress_started_at": _is_number,
    "simulator_metrics": _is_dict,
    "usage": _is_usage,
}


def _unset(value: object) -> bool:
    return value is None or value == ""


def _invalid(detail: str):
    from rest_framework.exceptions import ValidationError

    return ValidationError(detail)


async def _check_call_token_update(
    binding: CallBinding | None, call_id: object, fields: dict[str, Any]
) -> None:
    """Refuse, under a call token, any write the agent worker does not make.

    The lifecycle fields and the free LiveKit keys must have the worker's
    types (400 otherwise). workflow_id, backend_url and every other stored
    LiveKit key keep their value, and no other key or bucket may be added.
    Numbers in usage are bounded.

    room_name, once the dispatch room or unset, may become only the dispatch
    room or this call's SIP room; after that it stays. A SIP room is this
    call's when every SIP caller in it dialled a number the call holds (it is
    the room LiveKit's SIP dispatch rule made) and no other call holds it.
    service_provider_call_id may be set once, while unset or the dispatch
    room, to the call's room or to its SIP room (the bridge room) while
    room_name stays the dispatch room. egress_id may be set once, to an egress
    recording one of the call's rooms. A LiveKit lookup that fails is a 503.
    """
    if binding is None or set(fields) - _CALL_TOKEN_FIELDS:
        raise _denied(_CALL_TOKEN_REFUSED)
    duration = fields.get("duration_seconds")
    if duration is not None and duration > _MAX_CALL_DURATION_SECONDS:
        raise _invalid(_DURATION_TOO_LONG)
    stored = binding.provider_call_data
    stored_livekit = stored.get(ProviderChoices.LIVEKIT)
    if not isinstance(stored_livekit, dict):
        stored_livekit = {}
    data = fields.get("provider_call_data") or {}
    for bucket, value in data.items():
        if bucket == ProviderChoices.LIVEKIT:
            continue
        if bucket not in stored or value != stored[bucket]:
            raise _denied(_CALL_TOKEN_REFUSED)
    livekit = data.get(ProviderChoices.LIVEKIT, {})
    if not isinstance(livekit, dict):
        raise _denied(_CALL_TOKEN_REFUSED)

    dispatch_room = f"call_{call_id}"
    room_name = stored_livekit.get("room_name")
    for key, value in livekit.items():
        has_type = _CALL_TOKEN_LIVEKIT_KEYS.get(key)
        if has_type is not None:
            if not has_type(value):
                raise _invalid(f"provider_call_data.livekit.{key} has the wrong type")
            continue
        if key in stored_livekit and value == stored_livekit[key]:
            continue
        current = stored_livekit.get(key)
        if key == "room_name":
            if not (_unset(current) or current == dispatch_room):
                raise _denied(_CALL_TOKEN_REFUSED)
            if value != dispatch_room:
                await _require_own_sip_room(call_id, value)
            room_name = value
        elif key != "egress_id" or not _unset(current):
            raise _denied(_CALL_TOKEN_REFUSED)

    # The call's room: the one stored or set now, else the dispatch room.
    room_name = room_name or dispatch_room
    old_id = binding.service_provider_call_id
    bridge_room = old_id if old_id.startswith(_SIP_ROOM_PREFIX) else ""
    new_id = fields.get("service_provider_call_id")
    if new_id is not None and new_id != old_id:
        # Set once: the room webhooks find the call by it. The dispatch room
        # counts as unset, since an earlier run finishing late writes it after
        # a rerun cleared the field.
        if old_id and old_id != dispatch_room:
            raise _denied(_CALL_TOKEN_REFUSED)
        if new_id != room_name:
            # The SIP bridge room, bound while room_name stays the dispatch
            # room.
            if room_name != dispatch_room:
                raise _denied(_CALL_TOKEN_REFUSED)
            await _require_own_sip_room(call_id, new_id)
            bridge_room = new_id

    egress_id = livekit.get("egress_id")
    if egress_id is not None and egress_id != stored_livekit.get("egress_id"):
        if not isinstance(egress_id, str) or not egress_id:
            raise _denied(_CALL_TOKEN_REFUSED)
        own_rooms = {room_name, dispatch_room, bridge_room} - {""}
        if await _egress_room(egress_id) not in own_rooms:
            raise _denied("The egress does not record this call's room")


async def _require_own_sip_room(call_id: object, room: object) -> None:
    """Refuse a room unless it is this call's SIP room and no other call's."""
    if not isinstance(room, str) or not await _is_own_sip_room(call_id, room):
        raise _denied("The room is not this call's room")
    if await CallExecutionRepository.room_bound_to_another_call(str(call_id), room):
        raise _denied("The room belongs to another call")


def _livekit_client(lk_api: Any) -> Any:
    http_url = settings.LIVEKIT_URL.replace("wss://", "https://").replace(
        "ws://", "http://"
    )
    return lk_api.LiveKitAPI(
        url=http_url,
        api_key=settings.LIVEKIT_API_KEY,
        api_secret=settings.LIVEKIT_API_SECRET,
    )


class LiveKitUnavailable(APIException):
    """LiveKit could not be asked; the write is not made and may be retried."""

    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_detail = "LiveKit is temporarily unavailable; retry shortly"
    default_code = "livekit_unavailable"
    # DRF answers with Retry-After when the exception names a wait (seconds).
    wait = 5


async def _egress_room(egress_id: str) -> str | None:
    """The room a LiveKit egress records, or None when LiveKit has no such
    egress. Raises LiveKitUnavailable when LiveKit cannot be asked."""
    from tfc.utils.lazy_extras import load_extra

    lk_api = load_extra("livekit.api", "voice")
    try:
        lkapi = _livekit_client(lk_api)
        try:
            response = await lkapi.egress.list_egress(
                lk_api.ListEgressRequest(egress_id=egress_id)
            )
        finally:
            await lkapi.aclose()
    except Exception as exc:
        logger.warning("livekit_api_egress_lookup_failed", egress_id=egress_id)
        raise LiveKitUnavailable() from exc
    for item in response.items:
        if item.egress_id == egress_id:
            return str(item.room_name)
    return None


# Rooms LiveKit's SIP dispatch rule creates for incoming calls.
_SIP_ROOM_PREFIX = "sip_"


async def _is_own_sip_room(call_id: object, room: object) -> bool:
    """Whether a room is a SIP room every SIP caller of which dialled a number
    this call holds, as LiveKit reports it."""
    if not isinstance(room, str) or not room.startswith(_SIP_ROOM_PREFIX):
        return False
    held = await PhoneNumberRepository.numbers_in_use_by(str(call_id))
    numbers = {_e164(number) for number in held} - {""}
    if not numbers:
        return False
    dialled = await _sip_numbers_dialled_in(room)
    return bool(dialled) and all(number in numbers for number in dialled)


async def _sip_numbers_dialled_in(room: str) -> list[str]:
    """The number each SIP participant in a LiveKit room dialled, in E.164
    ("" when it gave none). Raises LiveKitUnavailable when LiveKit cannot be
    asked."""
    from tfc.utils.lazy_extras import load_extra

    lk_api = load_extra("livekit.api", "voice")
    sip_kind = load_extra("livekit.protocol.models", "voice").ParticipantInfo.Kind.SIP
    try:
        lkapi = _livekit_client(lk_api)
        try:
            response = await lkapi.room.list_participants(
                lk_api.ListParticipantsRequest(room=room)
            )
        finally:
            await lkapi.aclose()
    except Exception as exc:
        logger.warning("livekit_api_room_lookup_failed", room=room)
        raise LiveKitUnavailable() from exc
    numbers: list[str] = []
    for participant in response.participants:
        if participant.kind != sip_kind:
            continue
        attributes = participant.attributes
        dialled = attributes.get("sip.trunkPhoneNumber") or ""
        numbers.append(_e164(str(dialled or attributes.get("sip.callTo", ""))))
    return numbers


def _e164(raw: str) -> str:
    """A SIP number (``sip:+1555...@host`` or bare digits) as E.164."""
    number = raw.strip()
    if number.startswith("sip:"):
        number = number[4:]
    number = number.split("@")[0].strip()
    if number and not number.startswith("+"):
        number = f"+{number}"
    return number


# ---------------------------------------------------------------------------
# POST /simulate/api/livekit/temporal-signal/
# ---------------------------------------------------------------------------

_WORKFLOW_NOT_FOUND = "workflow_not_found"
_TEMPORAL_RETRY_AFTER_SECONDS = 5


def _temporal_unavailable(call_id, workflow_id) -> Response:
    """503 with Retry-After: the workflow service could not be reached or refused
    the request. Call only from an ``except`` block; the exception text stays in
    the server log."""
    logger.exception(
        "livekit_api_temporal_signal_failed",
        call_id=call_id,
        workflow_id=workflow_id,
    )
    response: Response = _gm.custom_error_response(
        status.HTTP_503_SERVICE_UNAVAILABLE,
        "The workflow service is temporarily unavailable; retry shortly",
    )
    response["Retry-After"] = str(_TEMPORAL_RETRY_AFTER_SECONDS)
    return response


def _require_own_workflow(binding: CallBinding | None, workflow_id: str) -> None:
    """Under a call token, only the workflow stored on that call is signalled.

    A call dispatched without a workflow has none stored; the worker sends no
    signal for it either, since its dispatch metadata names none.
    """
    if binding is None or not binding.workflow_id:
        raise _denied("The token is not valid for this workflow")
    if binding.workflow_id != workflow_id:
        raise _denied("The token is not valid for this workflow")


class TemporalSignalView(InternalAPIView):
    """Send a call_ended signal to a Temporal workflow."""

    call_token_scope = "workflow"

    @validated_request(
        request_serializer=LiveKitTemporalSignalRequestSerializer,
        responses={
            200: LiveKitOkResponseSerializer,
            400: LiveKitErrorResponseSerializer,
            502: LiveKitErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    async def post(self, request: Request) -> Response:
        data = request.validated_data
        workflow_id = data.get("workflow_id", "")
        call_id = data.get("call_id", "")
        signal_status = data.get("status", "completed")
        duration_seconds = data.get("duration_seconds", 0)
        end_reason = data.get("end_reason", "agent_session_closed")
        # The signalled duration becomes the call's billed length, so it is
        # at most 16200 seconds under either credential (a call token or the
        # shared secret). PATCH duration_seconds has the same bound under a
        # call token.
        if duration_seconds > _MAX_CALL_DURATION_SECONDS:
            refused: Response = _gm.bad_request(_DURATION_TOO_LONG)
            return refused

        if not workflow_id:
            # Construct from call_id as fallback
            from simulate.temporal.constants import (
                CALL_EXECUTION_WORKFLOW_ID_PREFIX,
            )

            if not call_id:
                return _gm.bad_request("workflow_id or call_id required")
            workflow_id = f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id}"
            logger.warning(
                "livekit_api_signal_fallback_workflow_id",
                call_id=call_id,
                workflow_id=workflow_id,
            )
        if self.voice_call is not None:
            _require_own_workflow(self.voice_call_binding, workflow_id)

        from temporalio.service import RPCError, RPCStatusCode

        try:
            from tfc.temporal import get_client

            try:
                client = await get_client()
            except (NotImplementedError, RecursionError):
                # Programming faults, answered below as a 502.
                raise
            except RuntimeError:
                # Client.connect raises RuntimeError when it cannot connect. A
                # RuntimeError after the connect is a fault, answered as a 502.
                return _temporal_unavailable(call_id, workflow_id)
            handle = client.get_workflow_handle(workflow_id=workflow_id)
            await handle.signal(
                "call_ended",
                args=[signal_status, duration_seconds, end_reason],
            )
        except RPCError as e:
            if e.status == RPCStatusCode.NOT_FOUND:
                # The call's workflow has already finished or never existed.
                logger.warning(
                    "livekit_api_temporal_signal_workflow_not_found",
                    call_id=call_id,
                    workflow_id=workflow_id,
                )
                not_found: Response = _gm.custom_error_response(
                    status.HTTP_404_NOT_FOUND,
                    _WORKFLOW_NOT_FOUND,
                    code=_WORKFLOW_NOT_FOUND,
                )
                return not_found
            return _temporal_unavailable(call_id, workflow_id)
        except OSError:
            # Sockets and timeouts raise OSError.
            return _temporal_unavailable(call_id, workflow_id)
        except Exception:
            logger.exception(
                "livekit_api_temporal_signal_failed",
                call_id=call_id,
                workflow_id=workflow_id,
            )
            return _gm.custom_error_response(
                status.HTTP_502_BAD_GATEWAY, "The call_ended signal could not be sent"
            )
        logger.info(
            "livekit_api_temporal_signal_sent",
            call_id=call_id,
            workflow_id=workflow_id,
        )
        return Response({"ok": True})


# ---------------------------------------------------------------------------
# POST /simulate/api/livekit/webhook/
# ---------------------------------------------------------------------------

# Room name pattern: "call_{uuid}"
_ROOM_NAME_RE = re.compile(r"^call_([0-9a-f-]{36})$")


class LiveCallListenerTokenView(APIView):
    """Generate a read-only LiveKit token for live call monitoring.

    GET /simulate/api/livekit/listener-token/<call_id>/

    Returns a JWT that allows the user to join the call's LiveKit room
    as a listener (can subscribe to audio, cannot publish). Used by the
    frontend to let users hear an ongoing call in real-time.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @swagger_auto_schema(
        responses={
            200: LiveKitListenerTokenResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
            500: ApiTextErrorResponseSerializer,
        },
    )
    def get(self, request: Request, call_id: str) -> Response:
        from accounts.utils import get_request_organization
        from tfc.ee_gates import voice_sim_gate_response

        # The request's organization: gated here, and the scope of the lookup.
        user_organization = get_request_organization(request)
        if not user_organization:
            refused: Response = self.gm.not_found("Call not found")
            return refused
        denial = voice_sim_gate_response(user_organization)
        if denial is not None:
            return denial

        from tfc.utils.lazy_extras import load_extra

        _lk_api = load_extra("livekit.api", "voice")
        AccessToken, VideoGrants = _lk_api.AccessToken, _lk_api.VideoGrants

        from simulate.models.test_execution import CallExecution

        # Only a call of a run in the request's organization and workspace,
        # whose agent belongs to that organization; any other call answers
        # exactly as a call that does not exist. A run without an agent has no
        # call to listen to.
        calls = CallExecution.objects.select_related(
            "test_execution__run_test__agent_definition"
        ).filter(
            run_test_workspace_filter(request, "test_execution__run_test"),
            test_execution__run_test__organization=user_organization,
            test_execution__run_test__agent_definition__organization=user_organization,
            test_execution__run_test__deleted=False,
        )
        if getattr(request, "workspace", None) is None:
            calls = without_workspace(calls, request)
        call: CallExecution | None = calls.filter(id=call_id).first()
        if call is None:
            return self.gm.not_found("Call not found")

        # Check call is ongoing
        if call.status != CallExecution.CallStatus.ONGOING:
            return self.gm.bad_request(f"Call is not ongoing (status: {call.status})")

        # The call's own room: its dispatch room, or the SIP room the call was
        # bound to (stored as both its room and its provider call id). Any
        # other stored room is not listened to.
        room_name = f"call_{call.id}"
        provider_data = call.provider_call_data or {}
        lk_data = provider_data.get(ProviderChoices.LIVEKIT, {})
        stored_room = lk_data.get("room_name") if isinstance(lk_data, dict) else None
        if (
            isinstance(stored_room, str)
            and stored_room.startswith(_SIP_ROOM_PREFIX)
            and stored_room == call.service_provider_call_id
        ):
            room_name = stored_room
        elif stored_room and stored_room != room_name:
            unavailable: Response = self.gm.bad_request(
                "Live listening is not available for this call"
            )
            return unavailable

        # Generate listener token (subscribe only, no publish)
        try:
            token = AccessToken(
                settings.LIVEKIT_API_KEY,
                settings.LIVEKIT_API_SECRET,
            )
            token.with_identity(f"listener-{request.user.id}")
            token.with_name(f"{request.user.email} (listener)")
            token.with_grants(
                VideoGrants(
                    room_join=True,
                    room=room_name,
                    can_subscribe=True,
                    can_publish=False,
                    can_publish_data=False,
                )
            )

            return self.gm.success_response(
                {
                    "token": token.to_jwt(),
                    "url": settings.LIVEKIT_URL,
                    "room_name": room_name,
                }
            )
        except Exception:
            logger.exception("listener_token_generation_failed", call_id=call_id)
            return self.gm.internal_server_error_response(
                "Failed to generate listener token. Please try again."
            )


LIVEKIT_URL_REFUSED_MESSAGE = "Use the https or wss URL of a public LiveKit server."
LIVEKIT_CHECK_FAILED_MESSAGE = "Could not validate these LiveKit credentials."
# Twirp answers not_found with HTTP 404 and unavailable with HTTP 503.
LIVEKIT_AGENT_MISSING_STATUSES = frozenset({404, 503})


class LiveKitAgentMissing(Exception):
    """The named agent worker is not registered on the LiveKit server."""


class ValidateLiveKitCredentialsView(APIView):
    """Validate customer-provided LiveKit credentials.

    POST /simulate/api/livekit/validate-credentials/

    Creates a temporary room on the customer's LiveKit server using their
    credentials and immediately deletes it. Returns whether the credentials
    are valid.
    """

    permission_classes = [IsAuthenticated]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.gm = GeneralMethods()

    @validated_request(
        request_serializer=ValidateLiveKitCredentialsRequestSerializer,
        responses={
            200: ValidateLiveKitCredentialsResponseSerializer,
            400: ApiTextErrorResponseSerializer,
            404: ApiTextErrorResponseSerializer,
        },
        reject_unknown_fields=True,
    )
    def post(self, request: Request) -> Response:
        from tfc.ee_gates import voice_sim_gate_response

        denial = voice_sim_gate_response(
            getattr(request, "organization", None) or request.user.organization
        )
        if denial is not None:
            return denial

        # On Future AGI Cloud the URL is the customer's, so a probe from this
        # backend would go wherever it points: private ranges, loopback, cloud
        # metadata, redirect targets. Nothing is built, read or sent; the answer
        # says the credentials were not verified, and saving them never depends
        # on it. A self-hosted install still probes its own LiveKit server.
        if is_cloud_env(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""):
            return self.gm.success_response(
                {
                    "valid": False,
                    "verified": False,
                    "skipped": True,
                    "message": LIVEKIT_NOT_VERIFIED_ON_CLOUD,
                }
            )

        from tfc.utils.lazy_extras import load_extra

        _lk_api = load_extra("livekit.api", "voice")

        data = request.validated_data
        livekit_url = (data.get("livekit_url") or "").strip()
        api_key = (data.get("api_key") or "").strip()
        api_secret = (data.get("api_secret") or "").strip()
        agent_name = (data.get("agent_name") or "").strip()
        agent_definition_id_value = data.get("agent_definition_id")
        agent_definition_id = (
            str(agent_definition_id_value) if agent_definition_id_value else ""
        )

        # When validating an existing agent from the edit form, the api_key
        # and api_secret fields contain MASKED display values (the api_key
        # mask is "abcd...wxyz" / 11 chars from mask_key(); the secret mask
        # is "********"). Sending those verbatim to LiveKit Cloud yields a
        # 401 because they aren't real credentials. Rehydrate any masked
        # field from the stored ProviderCredentials before validating. The
        # url is plaintext on read so it doesn't need this branch.
        #
        # Only the caller's own agent: the organization and soft-delete filter
        # of every other AgentDefinition lookup in simulate (AgentRunsView,
        # StoredAgentView, the agent version views), and the objects manager
        # adds the workspace the request was authenticated into. Another
        # org's agent, one in a workspace the caller is not in, a deleted one
        # and an id that names nothing get the same 404, before any stored
        # credential is read or any request is sent.
        if agent_definition_id and (is_masked(api_key) or is_masked(api_secret)):
            agent = AgentDefinition.objects.filter(
                id=agent_definition_id,
                organization=getattr(request, "organization", None)
                or request.user.organization,
                deleted=False,
            ).first()
            if agent is None:
                return self.gm.not_found("Agent definition not found")
            version = agent.active_version or agent.latest_version
            if version:
                try:
                    creds = version.credentials
                    if is_masked(api_key):
                        api_key = creds.get_api_key()
                    if is_masked(api_secret):
                        api_secret = creds.get_api_secret()
                except AgentVersion.credentials.RelatedObjectDoesNotExist:
                    pass

        if not all([livekit_url, api_key, api_secret]):
            return self.gm.bad_request("All credential fields are required.")

        from simulate.services.harness_credential_probes import (
            LIVEKIT_PROBE_BUDGET_SECONDS,
            LIVEKIT_TOKEN_TTL,
            PROBE_TIMEOUT_SECONDS,
            _livekit_base_url,
            _livekit_call,
        )

        # Only https:// or wss:// hosts that resolve to public addresses are
        # contacted; the API is called over https:// at that host and port.
        try:
            http_url = _livekit_base_url(livekit_url)
        except ValueError:
            logger.info("livekit_validate_credentials_url_refused")
            url_refused: Response = self.gm.success_response(
                {"valid": False, "error": LIVEKIT_URL_REFUSED_MESSAGE}
            )
            return url_refused

        def _validate() -> None:
            # Each call goes to the checked host only: a redirect is not
            # followed and counts as a failed check.
            room_name = f"_validate_creds_{uuid.uuid4().hex[:8]}"
            token = (
                _lk_api.AccessToken(api_key, api_secret)
                .with_ttl(LIVEKIT_TOKEN_TTL)
                .with_grants(
                    _lk_api.VideoGrants(
                        room_create=True, room_admin=True, room=room_name
                    )
                )
                .to_jwt()
            )
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            deadline = time.perf_counter() + LIVEKIT_PROBE_BUDGET_SECONDS
            _livekit_call(
                http_url,
                headers,
                "RoomService",
                "CreateRoom",
                {"name": room_name, "empty_timeout": 5},
                deadline,
            )
            try:
                # If an agent name is given, check that it can be dispatched.
                if agent_name:
                    try:
                        _livekit_call(
                            http_url,
                            headers,
                            "AgentDispatchService",
                            "CreateDispatch",
                            {"agent_name": agent_name, "room": room_name},
                            deadline,
                        )
                    except requests.HTTPError as dispatch_error:
                        answer = dispatch_error.response
                        status_code = answer.status_code if answer is not None else 0
                        if 300 <= status_code < 400:
                            raise
                        if status_code in LIVEKIT_AGENT_MISSING_STATUSES:
                            raise LiveKitAgentMissing() from dispatch_error
                    except (requests.RequestException, ValueError):
                        # Other dispatch errors: the agent may still be valid,
                        # just not available right now.
                        pass
            finally:
                # Delete the room so no dispatched agent session is left behind.
                try:
                    _livekit_call(
                        http_url,
                        headers,
                        "RoomService",
                        "DeleteRoom",
                        {"room": room_name},
                        time.perf_counter() + PROBE_TIMEOUT_SECONDS,
                    )
                except (requests.RequestException, ValueError):
                    logger.info("livekit_validate_credentials_cleanup_failed")

        try:
            _validate()
        except LiveKitAgentMissing:
            message = (
                f"agent_not_found:No agent worker with name '{agent_name}' "
                f"is registered on {http_url}"
            )
            missing: Response = self.gm.success_response(
                {"valid": False, "error": message}
            )
            return missing
        except Exception as exc:
            logger.warning(
                "livekit_validate_credentials_failed",
                error=str(exc),
                url=http_url,
            )
            return self.gm.success_response(
                {"valid": False, "error": LIVEKIT_CHECK_FAILED_MESSAGE}
            )

        return self.gm.success_response({"valid": True})


class LiveKitWebhookView(AsyncAPIView):
    """Receive and process LiveKit server webhooks.

    Handles lifecycle events (room start/finish, participant join/leave,
    egress completion). This is the **reliable** path for updating call
    lifecycle and signaling Temporal — it fires even if the agent worker
    crashes mid-call.

    Auth: JWT-signed by LiveKit server, verified with API key/secret.
    """

    authentication_classes = []
    permission_classes = []

    @swagger_auto_schema(
        request_body=LIVEKIT_WEBHOOK_REQUEST,
        responses={
            200: LiveKitOkResponseSerializer,
            401: LiveKitErrorResponseSerializer,
        },
        runtime_request_validation=True,
    )
    async def post(self, request: Request) -> Response:
        # Verify webhook signature
        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        logger.info(
            "livekit_webhook_debug",
            auth_header=auth_header[:80] if auth_header else "",
            body_len=len(request.body) if hasattr(request, "_request") else -1,
        )
        # LiveKit server sends Authorization: <jwt> (no "Bearer " prefix)
        if auth_header.startswith("Bearer "):
            token = auth_header[7:]
        elif auth_header:
            token = auth_header
        else:
            return _gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                "Missing Authorization header",
                code="not_authenticated",
            )

        # Import OUTSIDE the try below: the except reports a 401 signature
        # failure, and a missing `voice` extra must not masquerade as an
        # auth problem. Return the same clean 402 used by other voice entry
        # points before touching the optional SDK.
        from tfc.ee_gates import voice_sim_oss_gate_response

        denial = voice_sim_oss_gate_response()
        if denial is not None:
            return denial

        from tfc.utils.lazy_extras import load_extra

        _lk_api = load_extra("livekit.api", "voice")
        TokenVerifier, WebhookReceiver = _lk_api.TokenVerifier, _lk_api.WebhookReceiver

        try:
            verifier = TokenVerifier(
                api_key=settings.LIVEKIT_API_KEY,
                api_secret=settings.LIVEKIT_API_SECRET,
            )
            receiver = WebhookReceiver(verifier)
            event = receiver.receive(
                body=request.body.decode("utf-8"),
                auth_token=token,
            )
        except Exception as exc:
            logger.exception(
                "livekit_webhook_verification_failed",
                error_type=type(exc).__name__,
                error_msg=str(exc),
            )
            return _gm.custom_error_response(
                status.HTTP_401_UNAUTHORIZED,
                f"Webhook verification failed: {type(exc).__name__}: {exc}",
                code="not_authenticated",
            )

        event_type = event.event
        room_name = event.room.name if event.room else ""

        logger.info(
            "livekit_webhook_received",
            event_type=event_type,
            room=room_name,
        )

        # Dispatch by event type
        if event_type == "room_started":
            await _handle_room_started(event)
        elif event_type == "room_finished":
            await _handle_room_finished(event)
        elif event_type == "participant_joined":
            _handle_participant_event(event, "joined")
        elif event_type == "participant_left":
            _handle_participant_event(event, "left")
        elif event_type == "egress_ended":
            await _handle_egress_ended(event)

        return Response({"ok": True})


def _extract_call_id(room_name: str) -> str | None:
    """Extract call_id UUID from room name ``call_{uuid}``."""
    match = _ROOM_NAME_RE.match(room_name)
    return match.group(1) if match else None


async def _handle_room_started(event) -> None:
    """Set started_at on the CallExecution if not already set."""
    room_name = event.room.name
    call_id = _extract_call_id(room_name)

    # Fallback for SIP rooms (outbound calls)
    if not call_id:
        call_id = await CallExecutionRepository.get_call_id_by_room_name(room_name)
    if not call_id:
        logger.debug("livekit_webhook_room_started_no_call_id", room=room_name)
        return

    started_at = datetime.fromtimestamp(event.room.creation_time, tz=UTC)
    updated = await CallExecutionRepository.update_lifecycle(
        call_id, started_at=started_at
    )
    if updated:
        logger.info(
            "livekit_webhook_room_started_ok",
            call_id=call_id,
            started_at=started_at.isoformat(),
        )


async def _handle_room_finished(event) -> None:
    """Update lifecycle fields and signal Temporal that the call ended.

    This is the reliable path — fires even if the agent worker crashed.
    Uses the agent worker's ``ended_reason`` if it was written before
    the crash, otherwise defaults to ``"call_completed"``.
    """
    room_name = event.room.name
    call_id = _extract_call_id(room_name)

    # Fallback for SIP rooms (outbound calls) where the room name is
    # auto-generated by the SIP bridge (e.g. ``sip__+1234_xyz``).
    if not call_id:
        call_id = await CallExecutionRepository.get_call_id_by_room_name(room_name)
    if not call_id:
        logger.debug("livekit_webhook_room_finished_no_call_id", room=room_name)
        return

    # Read current state to get ended_reason + workflow_id
    config = await CallExecutionRepository.get_call_config(call_id)
    if not config:
        logger.warning("livekit_webhook_room_finished_no_call", call_id=call_id)
        return

    provider_data = config.get("provider_call_data", {})
    lk_data = provider_data.get(ProviderChoices.LIVEKIT, {})
    workflow_id = lk_data.get("workflow_id", "")

    # Use agent worker's ended_reason if already written, otherwise default
    stored_reason = config.get("ended_reason", "")
    ended_reason = stored_reason or "call_completed"

    # Compute timestamps and duration
    now = datetime.now(tz=UTC)
    started_at = None
    if event.room.creation_time:
        started_at = datetime.fromtimestamp(event.room.creation_time, tz=UTC)

    # Prefer the agent worker's session duration (written to DB before the
    # webhook fires) over room lifetime which includes setup overhead.
    agent_duration = config.get("duration_seconds")
    if agent_duration:
        duration_seconds = int(agent_duration)
    elif started_at:
        duration_seconds = int((now - started_at).total_seconds())
    else:
        duration_seconds = 0

    # Update lifecycle
    update_kwargs = {
        "completed_at": now,
        "ended_at": now,
        "duration_seconds": duration_seconds,
        "ended_reason": ended_reason,
    }
    if started_at:
        update_kwargs["started_at"] = started_at

    # A stored reason is written again with the source its writer recorded for
    # it; a stored reason with none stays hidden on a shared link. The default
    # is our fixed one.
    await CallExecutionRepository.update_lifecycle(
        call_id,
        **update_kwargs,
        ended_reason_source=(
            stored_ended_reason_source(config.get("call_metadata"), stored_reason)
            if stored_reason
            else EndedReasonSource.FIXED
        ),
    )

    logger.info(
        "livekit_webhook_room_finished_ok",
        call_id=call_id,
        duration_seconds=duration_seconds,
        ended_reason=ended_reason,
    )

    # Signal Temporal workflow
    await _signal_temporal(call_id, workflow_id, duration_seconds, ended_reason)


async def _handle_egress_ended(event) -> None:
    """Finalize webhook metadata without exposing raw egress output."""
    egress = event.egress_info
    if not egress:
        return
    event_room = event.room.name if event.room else ""
    if event_room and egress.room_name and event_room != egress.room_name:
        return
    room_name = egress.room_name or event_room
    call_id = _extract_call_id(room_name)
    if not call_id and not room_name.startswith("sip_"):
        return
    if await CallExecutionRepository.update_egress_files(
        call_id, room_name=room_name, egress_id=egress.egress_id
    ):
        logger.info("livekit_webhook_egress_ended_ok", egress_id=egress.egress_id)


def _handle_participant_event(event, action: str) -> None:
    """Log participant join/leave events for debugging."""
    participant = event.participant
    room_name = event.room.name if event.room else ""
    logger.info(
        f"livekit_webhook_participant_{action}",
        room=room_name,
        identity=participant.identity if participant else "",
        kind=str(participant.kind) if participant else "",
    )


async def _signal_temporal(
    call_id: str,
    workflow_id: str,
    duration_seconds: int,
    ended_reason: str,
) -> None:
    """Send call_ended signal to the Temporal workflow."""
    from simulate.models.test_execution import CallExecution

    if not workflow_id:
        from simulate.temporal.constants import CALL_EXECUTION_WORKFLOW_ID_PREFIX

        workflow_id = f"{CALL_EXECUTION_WORKFLOW_ID_PREFIX}-{call_id}"
        logger.warning(
            "livekit_webhook_signal_fallback_workflow_id",
            call_id=call_id,
            workflow_id=workflow_id,
        )

    try:
        from tfc.temporal import get_client

        client = await get_client()
        handle = client.get_workflow_handle(workflow_id=workflow_id)
        await handle.signal(
            "call_ended",
            args=[
                CallExecution.CallStatus.COMPLETED,
                duration_seconds,
                ended_reason,
            ],
        )
        logger.info(
            "livekit_webhook_temporal_signal_sent",
            call_id=call_id,
            workflow_id=workflow_id,
        )
    except Exception:
        logger.exception(
            "livekit_webhook_temporal_signal_failed",
            call_id=call_id,
            workflow_id=workflow_id,
        )
