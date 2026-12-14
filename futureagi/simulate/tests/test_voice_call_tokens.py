"""Per-call credentials for the LiveKit worker routes.

A call token is minted for one call and its organization, at dispatch or when
phone resolution finds the call. The call-scoped routes bind it to the call in
the path, temporal-signal binds it to the workflow stored on the call, and
phone resolution, which runs before the worker knows the call, refuses it. The
shared secret works while the legacy setting is on.
"""

import asyncio
import dataclasses
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.conf import settings
from django.core import signing
from django.core.exceptions import ImproperlyConfigured
from django.test import RequestFactory, override_settings
from structlog.testing import capture_logs

from simulate.repositories.call_execution import CallBinding
from simulate.services import voice_call_tokens
from simulate.services.voice_call_tokens import (
    CALL_TOKEN_PREFIX,
    MAX_CALL_TOKEN_LENGTH,
    CallTokenError,
    InsecureDispatchUrlError,
    assert_dispatch_url_safe,
    call_token_ttl,
    call_tokens_enabled,
    mint_call_token,
    verify_call_token,
)
from simulate.views.livekit_api import (
    CallConfigView,
    CallExecutionUpdateView,
    LiveKitUnavailable,
    PhoneResolutionView,
    TemporalSignalView,
    TranscriptsView,
)

SECRET = "test-internal-secret"
TOKEN_KEY = "test-voice-call-token-key"
SALT = "voice-call-token"
CALL_A = "00000000-0000-4000-8000-00000000000a"
CALL_B = "00000000-0000-4000-8000-00000000000b"
ORG = "00000000-0000-4000-8000-0000000000aa"
OTHER_ORG = "00000000-0000-4000-8000-0000000000bb"
WORKFLOW = "wf-call-a"
PHONE = "+15551234567"
SIGNAL_PATH = "/simulate/api/livekit/temporal-signal/"
REPO = "simulate.views.livekit_api.CallExecutionRepository"
TRANSCRIPTS = "simulate.views.livekit_api.CallTranscriptRepository"
PHONES = "simulate.views.livekit_api.PhoneNumberRepository"
GET_CLIENT = "tfc.temporal.get_client"
ORG_LOOKUP = "ee.voice.services.livekit.service._call_organization_id"

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("worker_settings")]


@pytest.fixture
def worker_settings():
    with override_settings(
        INTERNAL_API_SECRET=SECRET,
        VOICE_CALL_TOKEN_KEY=TOKEN_KEY,
        VOICE_INTERNAL_LEGACY_SECRET=True,
    ):
        yield


# ============================================================================
# Helpers
# ============================================================================


def _token(call_id=CALL_A, org_id=ORG, ttl=600, workflow_id=WORKFLOW):
    return mint_call_token(call_id, org_id, ttl, workflow_id=workflow_id)


def _now_at(seconds):
    return patch.object(voice_call_tokens, "_now", return_value=seconds)


def _request(method, path, bearer, body=None):
    kwargs = {}
    if body is not None:
        kwargs = {"data": json.dumps(body), "content_type": "application/json"}
    request = getattr(RequestFactory(), method)(path, **kwargs)
    request.META["HTTP_AUTHORIZATION"] = f"Bearer {bearer}"
    return request


def _send(view_class, request, **url_kwargs):
    response = asyncio.run(view_class.as_view()(request, **url_kwargs))
    if hasattr(response, "render"):
        response.render()
    return response


def _repo(binding=(ORG, WORKFLOW)):
    if isinstance(binding, tuple) and not isinstance(binding, CallBinding):
        binding = CallBinding(*binding)
    repo = MagicMock()
    repo.get_call_binding = AsyncMock(return_value=binding)
    repo.get_call_config = AsyncMock(
        return_value={
            "id": CALL_A,
            "call_metadata": {},
            "provider_call_data": {},
            "status": "ongoing",
            "ended_reason": "",
            "duration_seconds": None,
        }
    )
    repo.update_lifecycle = AsyncMock(return_value=True)
    repo.room_bound_to_another_call = AsyncMock(return_value=False)
    return repo


def _config_request(call_id, bearer):
    return _request("get", f"/simulate/api/livekit/call-config/{call_id}/", bearer)


# The four call routes, each with a request it would otherwise serve.
CALL_ROUTES = [
    (
        CallConfigView,
        "get",
        f"/simulate/api/livekit/call-config/{CALL_A}/",
        None,
        {"call_id": uuid.UUID(CALL_A)},
    ),
    (
        TranscriptsView,
        "post",
        f"/simulate/api/livekit/transcripts/{CALL_A}/",
        {"role": "user", "content": "hello", "start_time_ms": 0},
        {"call_id": uuid.UUID(CALL_A)},
    ),
    (
        CallExecutionUpdateView,
        "patch",
        f"/simulate/api/livekit/call-execution/{CALL_A}/",
        {"ended_reason": "call_completed"},
        {"call_id": uuid.UUID(CALL_A)},
    ),
    (TemporalSignalView, "post", SIGNAL_PATH, {"workflow_id": WORKFLOW}, {}),
]


def _temporal_client():
    handle = MagicMock()
    handle.signal = AsyncMock()
    client = MagicMock()
    client.get_workflow_handle.return_value = handle
    return client


# ============================================================================
# Minting and verifying
# ============================================================================


def test_a_minted_token_verifies_to_its_call_organization_and_workflow():
    token = _token()

    assert token.startswith(CALL_TOKEN_PREFIX)
    assert verify_call_token(token) == (CALL_A, ORG, WORKFLOW)
    assert verify_call_token(_token(workflow_id="")).workflow_id == ""


def test_a_token_naming_no_workflow_names_the_empty_workflow():
    payload = {"c": CALL_A, "o": ORG, "exp": 4_000_000_000}
    token = CALL_TOKEN_PREFIX + signing.dumps(payload, key=TOKEN_KEY, salt=SALT)

    assert verify_call_token(token) == (CALL_A, ORG, "")


def test_a_token_is_valid_until_its_expiry():
    with _now_at(1_000_000):
        token = _token(ttl=60)

    with _now_at(1_000_059):
        assert verify_call_token(token)[:2] == (CALL_A, ORG)
    with _now_at(1_000_060), pytest.raises(CallTokenError):
        verify_call_token(token)


@pytest.mark.parametrize("ttl", [0, -1])
def test_minting_needs_a_positive_lifetime(ttl):
    with pytest.raises(ValueError):
        mint_call_token(CALL_A, ORG, ttl)


def _payload(call_id=CALL_A):
    return {"c": call_id, "o": ORG, "exp": 4_000_000_000}


def _tampered():
    token = _token()
    return token[:-1] + ("B" if token[-1] == "A" else "A")


def _another_call_under_the_same_signature():
    _, timestamp, signature = _token()[len(CALL_TOKEN_PREFIX) :].split(":")
    forged = signing.b64_encode(json.dumps(_payload(CALL_B)).encode()).decode()
    return f"{CALL_TOKEN_PREFIX}{forged}:{timestamp}:{signature}"


def _wrong_prefix():
    return "vct2." + _token()[len(CALL_TOKEN_PREFIX) :]


def _unsigned():
    body = signing.b64_encode(json.dumps(_payload()).encode()).decode()
    return CALL_TOKEN_PREFIX + body


def _signed_with_another_key():
    return CALL_TOKEN_PREFIX + signing.dumps(_payload(), key="another", salt=SALT)


def _garbage():
    return CALL_TOKEN_PREFIX + "not-a-token"


@pytest.mark.parametrize(
    "build",
    [
        _tampered,
        _another_call_under_the_same_signature,
        _wrong_prefix,
        _unsigned,
        _signed_with_another_key,
        _garbage,
    ],
)
def test_a_token_that_does_not_verify_is_refused(build):
    with pytest.raises(CallTokenError):
        verify_call_token(build())


# ============================================================================
# Call-scoped routes
# ============================================================================


def test_a_token_opens_its_own_call():
    with patch(REPO, _repo()) as repo:
        response = _send(
            CallConfigView,
            _config_request(CALL_A, _token()),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 200
    assert response.data["id"] == CALL_A
    repo.get_call_binding.assert_awaited_once_with(CALL_A)


@pytest.mark.parametrize(
    ("view_class", "method", "route", "body"),
    [
        (CallConfigView, "get", "call-config", None),
        (
            TranscriptsView,
            "post",
            "transcripts",
            {"role": "user", "content": "hello", "start_time_ms": 0},
        ),
        (
            CallExecutionUpdateView,
            "patch",
            "call-execution",
            {"ended_reason": "call_completed"},
        ),
    ],
)
def test_a_token_for_one_call_is_refused_on_another(view_class, method, route, body):
    path = f"/simulate/api/livekit/{route}/{CALL_B}/"

    with patch(REPO, _repo()) as repo, patch(TRANSCRIPTS) as transcripts:
        transcripts.create = AsyncMock(return_value={"id": str(uuid.uuid4())})
        response = _send(
            view_class,
            _request(method, path, _token(CALL_A), body),
            call_id=uuid.UUID(CALL_B),
        )

    assert response.status_code == 403
    repo.get_call_config.assert_not_awaited()
    repo.update_lifecycle.assert_not_awaited()
    transcripts.create.assert_not_awaited()


@pytest.mark.parametrize("binding", [(OTHER_ORG, WORKFLOW), None])
def test_a_token_is_refused_unless_the_call_belongs_to_its_organization(binding):
    with patch(REPO, _repo(binding=binding)) as repo:
        response = _send(
            CallConfigView,
            _config_request(CALL_A, _token()),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 403
    repo.get_call_config.assert_not_awaited()


def test_an_expired_token_is_refused_before_any_lookup():
    with _now_at(1_000_000):
        token = _token(ttl=60)

    with patch(REPO, _repo()) as repo:
        response = _send(
            CallConfigView,
            _config_request(CALL_A, token),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 401
    assert "Invalid token" in str(response.data)
    repo.get_call_binding.assert_not_awaited()


# ============================================================================
# call-execution writes under a call token
# ============================================================================

ROOM_A = f"call_{CALL_A}"
# A room LiveKit's SIP dispatch rule made for a caller who dialled call A's number.
SIP_ROOM_A = "sip__+15550001111_a1b2"
EGRESS_ROOM = "simulate.views.livekit_api._egress_room"
OWN_SIP_ROOM = "simulate.views.livekit_api._is_own_sip_room"
STORED_LIVEKIT = {
    "workflow_id": WORKFLOW,
    "backend_url": "https://backend.example",
    "room_name": ROOM_A,
    "system_prompt": "Test.",
}
STORED = {"livekit": STORED_LIVEKIT, "analysis_data": {"score": 1}}


def _stored(livekit=None, service_provider_call_id=""):
    data = {**STORED, "livekit": STORED_LIVEKIT if livekit is None else livekit}
    return CallBinding(ORG, WORKFLOW, data, service_provider_call_id)


def _own_sip_room(call_id, room):
    return room == SIP_ROOM_A


def _patch_call(
    body,
    binding=None,
    egress_room=ROOM_A,
    bearer=None,
    room_taken=False,
    own_sip_room=_own_sip_room,
):
    path = f"/simulate/api/livekit/call-execution/{CALL_A}/"
    with (
        patch(REPO, _repo(binding=binding or _stored())) as repo,
        patch(EGRESS_ROOM, new_callable=AsyncMock) as egress,
        patch(OWN_SIP_ROOM, new_callable=AsyncMock, side_effect=own_sip_room),
    ):
        if isinstance(egress_room, Exception):
            egress.side_effect = egress_room
        else:
            egress.return_value = egress_room
        repo.room_bound_to_another_call.return_value = room_taken
        response = _send(
            CallExecutionUpdateView,
            _request("patch", path, bearer or _token(), body),
            call_id=uuid.UUID(CALL_A),
        )
    return response, repo


def _without_room():
    return {k: v for k, v in STORED_LIVEKIT.items() if k != "room_name"}


@pytest.mark.parametrize(
    ("body", "binding", "egress_room"),
    [
        pytest.param(
            {
                "provider_call_data": {
                    "livekit": {
                        "recording_offset_ms": -120,
                        "egress_started_at": 1_700_000_000.5,
                        "egress_id": "EG_a",
                    }
                }
            },
            None,
            ROOM_A,
            id="egress-start",
        ),
        pytest.param(
            {
                "ended_reason": "call_completed",
                "provider_call_data": {
                    "livekit": {"simulator_metrics": {"llm_ttft": 410.5}}
                },
            },
            None,
            ROOM_A,
            id="session-flush",
        ),
        pytest.param(
            {"provider_call_data": STORED, "service_provider_call_id": ROOM_A},
            None,
            ROOM_A,
            id="phone-resolution-write-back",
        ),
        pytest.param(
            {
                "provider_call_data": {
                    **STORED,
                    "livekit": {**STORED_LIVEKIT, "room_name": SIP_ROOM_A},
                },
                "service_provider_call_id": SIP_ROOM_A,
            },
            None,
            ROOM_A,
            id="sip-room-write-back",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"room_name": ROOM_A}}},
            _stored(livekit=_without_room()),
            ROOM_A,
            id="dispatch-room-set",
        ),
        pytest.param(
            {
                "duration_seconds": 4 * 3600 + 30 * 60,
                "started_at": "2026-12-07T10:00:00Z",
                "ended_at": "2026-12-07T10:05:00Z",
                "completed_at": "2026-12-07T10:05:01Z",
            },
            None,
            ROOM_A,
            id="lifecycle-fields",
        ),
        pytest.param(
            {
                "provider_call_data": {
                    "livekit": {
                        "usage": {
                            "llm": {"prompt_tokens": 10},
                            "simulator_metrics": {"llm_ttft": 410.5},
                        }
                    }
                }
            },
            None,
            ROOM_A,
            id="usage",
        ),
        pytest.param(
            {"service_provider_call_id": SIP_ROOM_A},
            None,
            ROOM_A,
            id="bridge-room-bound-with-the-dispatch-room-kept",
        ),
        pytest.param(
            {
                "service_provider_call_id": SIP_ROOM_A,
                "provider_call_data": {"livekit": {"egress_id": "EG_a"}},
            },
            None,
            SIP_ROOM_A,
            id="bridge-room-and-its-egress",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"egress_id": "EG_a"}}},
            _stored(service_provider_call_id=SIP_ROOM_A),
            SIP_ROOM_A,
            id="egress-of-the-bound-bridge-room",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"egress_id": "EG_a"}}},
            _stored(livekit={**STORED_LIVEKIT, "room_name": SIP_ROOM_A}),
            ROOM_A,
            id="egress-of-the-dispatch-room-after-the-sip-room",
        ),
    ],
)
def test_a_token_makes_the_writes_the_worker_makes(body, binding, egress_room):
    response, repo = _patch_call(body, binding, egress_room)

    assert response.status_code == 200
    repo.update_lifecycle.assert_awaited_once()


@pytest.mark.parametrize(
    ("body", "binding", "egress_room"),
    [
        pytest.param(
            {"provider_call_data": {"analysis_data": {"score": 2}}},
            None,
            ROOM_A,
            id="other-bucket-changed",
        ),
        pytest.param(
            {"provider_call_data": {"vapi": {"id": "x"}}},
            None,
            ROOM_A,
            id="other-bucket-added",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": "replaced"}},
            None,
            ROOM_A,
            id="livekit-replaced",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"workflow_id": "wf-other"}}},
            None,
            ROOM_A,
            id="workflow-changed",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"workflow_id": WORKFLOW}}},
            _stored(livekit={}),
            ROOM_A,
            id="workflow-set",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"room_name": "call_other"}}},
            None,
            ROOM_A,
            id="room-changed",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"room_name": "sip__+15559_x"}}},
            None,
            ROOM_A,
            id="another-calls-sip-room",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"room_name": "sip__+15559_x"}}},
            _stored(livekit=_without_room()),
            ROOM_A,
            id="another-calls-sip-room-from-unset",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"room_name": ROOM_A}}},
            _stored(livekit={**STORED_LIVEKIT, "room_name": SIP_ROOM_A}),
            ROOM_A,
            id="room-after-sip-room",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"backend_url": "https://x.example"}}},
            None,
            ROOM_A,
            id="backend-changed",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"system_prompt": "Other."}}},
            None,
            ROOM_A,
            id="stored-key-changed",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"transcript": [{"text": "x"}]}}},
            None,
            ROOM_A,
            id="new-key",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"transcript": None}}},
            None,
            ROOM_A,
            id="new-key-as-none",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"egress_id": "EG_b"}}},
            _stored(livekit={**STORED_LIVEKIT, "egress_id": "EG_a"}),
            ROOM_A,
            id="egress-already-set",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"egress_id": "EG_a"}}},
            None,
            "call_other",
            id="egress-of-another-room",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"egress_id": "EG_a"}}},
            None,
            None,
            id="egress-not-found",
        ),
        pytest.param(
            {"provider_call_data": {"livekit": {"egress_id": "EG_a"}}},
            None,
            SIP_ROOM_A,
            id="egress-of-an-unbound-sip-room",
        ),
        pytest.param(
            # The call's own room, refused only because an id is already set.
            {"service_provider_call_id": ROOM_A},
            _stored(service_provider_call_id="sip__bound_first"),
            ROOM_A,
            id="provider-call-id-already-set",
        ),
        pytest.param(
            {"service_provider_call_id": "sip__+15559_x"},
            None,
            ROOM_A,
            id="unverified-bridge-room",
        ),
    ],
)
def test_a_token_makes_no_other_write(body, binding, egress_room):
    response, repo = _patch_call(body, binding, egress_room)

    assert response.status_code == 403
    repo.update_lifecycle.assert_not_awaited()


# A second SIP room that also passes the own-room check, so only the rules
# on the stored room can refuse it.
SECOND_SIP_ROOM_A = "sip__+15550001111_c3d4"


def _both_sip_rooms_own(call_id, room):
    return room in (SIP_ROOM_A, SECOND_SIP_ROOM_A)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(
            {"provider_call_data": {"livekit": {"room_name": SECOND_SIP_ROOM_A}}},
            id="room-name",
        ),
        pytest.param(
            {"service_provider_call_id": SECOND_SIP_ROOM_A},
            id="bridge-room",
        ),
    ],
)
def test_a_call_bound_to_a_sip_room_binds_no_other(body):
    binding = _stored(livekit={**STORED_LIVEKIT, "room_name": SIP_ROOM_A})

    response, repo = _patch_call(body, binding, own_sip_room=_both_sip_rooms_own)

    assert response.status_code == 403
    repo.update_lifecycle.assert_not_awaited()
    # Refused for the stored room, not because the new room failed its check.
    repo.room_bound_to_another_call.assert_not_awaited()


SIP_WRITE_BACK = {
    "provider_call_data": {
        **STORED,
        "livekit": {**STORED_LIVEKIT, "room_name": SIP_ROOM_A},
    },
    "service_provider_call_id": SIP_ROOM_A,
}


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(SIP_WRITE_BACK, id="room-and-id"),
        pytest.param({"service_provider_call_id": SIP_ROOM_A}, id="id-only"),
    ],
)
def test_a_token_binds_no_sip_room_another_call_holds(body):
    response, repo = _patch_call(body, room_taken=True)

    assert response.status_code == 403
    repo.room_bound_to_another_call.assert_awaited_once_with(CALL_A, SIP_ROOM_A)
    repo.update_lifecycle.assert_not_awaited()


def _livekit_down(call_id, room):
    raise LiveKitUnavailable()


@pytest.mark.parametrize(
    ("body", "lookups"),
    [
        pytest.param(
            {"provider_call_data": {"livekit": {"egress_id": "EG_a"}}},
            {"egress_room": LiveKitUnavailable()},
            id="egress-lookup",
        ),
        pytest.param(
            SIP_WRITE_BACK,
            {"own_sip_room": _livekit_down},
            id="sip-room-lookup",
        ),
    ],
)
def test_a_failed_livekit_lookup_is_a_retryable_503(body, lookups):
    response, repo = _patch_call(body, **lookups)

    assert response.status_code == 503
    assert response["Retry-After"] == "5"
    repo.update_lifecycle.assert_not_awaited()


def _livekit_write(**keys):
    return {"provider_call_data": {"livekit": keys}}


def _nested(levels):
    """A usage value of ``levels`` nested containers, a dict outermost."""
    value: object = 1
    for level in range(levels - 1):
        value = {"x": value} if level % 2 else [value]
    return {"x": value}


@pytest.mark.parametrize(
    ("levels", "bounded"),
    [(1, True), (32, True), (33, False), (10_000, False)],
)
def test_usage_nesting_is_bounded_without_recursion(levels, bounded):
    from simulate.views.livekit_api import _numbers_bounded

    assert _numbers_bounded(_nested(levels)) is bounded


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"duration_seconds": 4 * 3600 + 30 * 60 + 1}, id="too-long"),
        pytest.param(_livekit_write(recording_offset_ms="-120"), id="offset-as-text"),
        pytest.param(_livekit_write(recording_offset_ms=True), id="offset-as-bool"),
        pytest.param(
            _livekit_write(egress_started_at="2026-12-07T10:00:00Z"),
            id="started-as-text",
        ),
        pytest.param(_livekit_write(simulator_metrics=[1]), id="metrics-as-list"),
        pytest.param(_livekit_write(usage="all"), id="usage-as-text"),
        pytest.param(
            _livekit_write(usage={"llm": {"prompt_tokens": 1e300}}),
            id="usage-number-too-large",
        ),
        pytest.param(
            _livekit_write(usage={"tts": [{"characters": 10**10}]}),
            id="usage-nested-number-too-large",
        ),
        pytest.param(
            _livekit_write(usage={"stt": {"seconds": -2_000_000_000}}),
            id="usage-number-too-small",
        ),
        pytest.param(
            _livekit_write(usage=_nested(33)),
            id="usage-nested-too-deep",
        ),
    ],
)
def test_a_token_write_of_the_wrong_type_is_refused_as_invalid(body):
    response, repo = _patch_call(body)

    assert response.status_code == 400
    repo.update_lifecycle.assert_not_awaited()


def test_a_token_writes_usage_up_to_the_bound():
    usage = {
        "llm": {"model": "gpt-4o-mini", "prompt_tokens": 1_000_000_000},
        "tts": {"characters": 12.5, "cached": True},
    }

    response, repo = _patch_call(_livekit_write(usage=usage))

    assert response.status_code == 200
    repo.update_lifecycle.assert_awaited_once()


# ============================================================================
# A token is bound to its dispatch
# ============================================================================

FIRST_RUN_WORKFLOW = "wf-call-a-first-run"


@pytest.mark.parametrize(
    ("view_class", "method", "path", "body", "url_kwargs"), CALL_ROUTES
)
def test_a_token_from_an_earlier_dispatch_is_refused(
    view_class, method, path, body, url_kwargs
):
    # A rerun stored WORKFLOW; the token is the first run's.
    token = _token(workflow_id=FIRST_RUN_WORKFLOW)

    with (
        patch(REPO, _repo()) as repo,
        patch(TRANSCRIPTS) as transcripts,
        patch(GET_CLIENT, new_callable=AsyncMock) as get_client,
    ):
        response = _send(
            view_class,
            _request(method, path, token, body),
            **url_kwargs,
        )

    assert response.status_code == 403
    repo.get_call_config.assert_not_awaited()
    repo.update_lifecycle.assert_not_awaited()
    assert not transcripts.method_calls
    get_client.assert_not_awaited()


def test_a_token_from_an_earlier_dispatch_cannot_claim_the_reruns_egress():
    body = _livekit_write(egress_id="EG_first_run")

    response, repo = _patch_call(body, bearer=_token(workflow_id=FIRST_RUN_WORKFLOW))

    assert response.status_code == 403
    repo.update_lifecycle.assert_not_awaited()


def test_a_late_first_run_finish_leaves_the_rerun_free_to_bind_its_sip_room():
    # The first run's workflow, finishing after the rerun's dispatch cleared
    # the provider call id, stored the dispatch room there.
    binding = _stored(service_provider_call_id=ROOM_A)
    body = {
        "provider_call_data": {
            **STORED,
            "livekit": {**STORED_LIVEKIT, "room_name": SIP_ROOM_A},
        },
        "service_provider_call_id": SIP_ROOM_A,
    }

    response, repo = _patch_call(body, binding)

    assert response.status_code == 200
    repo.update_lifecycle.assert_awaited_once()


# ============================================================================
# The signalled duration
# ============================================================================


@pytest.mark.parametrize("credential", ["call-token", "shared-secret"])
def test_a_signalled_duration_past_the_longest_call_is_refused(credential):
    bearer = _token() if credential == "call-token" else SECRET
    body = {"workflow_id": WORKFLOW, "duration_seconds": 4 * 3600 + 30 * 60 + 1}

    with (
        patch(REPO, _repo()),
        patch(GET_CLIENT, new_callable=AsyncMock) as get_client,
    ):
        response = _send(
            TemporalSignalView, _request("post", SIGNAL_PATH, bearer, body)
        )

    assert response.status_code == 400
    get_client.assert_not_awaited()


def test_a_signalled_duration_at_the_longest_call_is_sent():
    client = _temporal_client()
    body = {"workflow_id": WORKFLOW, "duration_seconds": 4 * 3600 + 30 * 60}

    with (
        patch(REPO, _repo()),
        patch(GET_CLIENT, new_callable=AsyncMock, return_value=client),
    ):
        response = _send(
            TemporalSignalView, _request("post", SIGNAL_PATH, _token(), body)
        )

    assert response.status_code == 200
    handle = client.get_workflow_handle.return_value
    assert handle.signal.await_args.kwargs["args"][1] == 4 * 3600 + 30 * 60


def _fake_livekit(items, error):
    lkapi = MagicMock()
    lkapi.egress.list_egress = AsyncMock(
        return_value=MagicMock(items=items), side_effect=error
    )
    lkapi.aclose = AsyncMock()
    module = MagicMock()
    module.LiveKitAPI.return_value = lkapi
    return module, lkapi


@pytest.mark.parametrize(
    ("items", "error", "room"),
    [
        ([MagicMock(egress_id="EG_a", room_name=ROOM_A)], None, ROOM_A),
        ([MagicMock(egress_id="EG_b", room_name=ROOM_A)], None, None),
        ([], RuntimeError("unreachable"), None),
    ],
)
def test_the_egress_room_is_read_from_livekit(items, error, room):
    from simulate.views.livekit_api import _egress_room

    module, lkapi = _fake_livekit(items, error)
    with (
        override_settings(
            LIVEKIT_URL="wss://livekit.example",
            LIVEKIT_API_KEY="test-key",
            LIVEKIT_API_SECRET="test-secret",
        ),
        patch("tfc.utils.lazy_extras.load_extra", return_value=module),
    ):
        if error is None:
            assert asyncio.run(_egress_room("EG_a")) == room
        else:
            # LiveKit could not be asked: retryable, not a refusal.
            with pytest.raises(LiveKitUnavailable):
                asyncio.run(_egress_room("EG_a"))

    request = lkapi.egress.list_egress.call_args[0][0]
    assert request is module.ListEgressRequest.return_value
    module.ListEgressRequest.assert_called_once_with(egress_id="EG_a")
    lkapi.aclose.assert_awaited_once()


@pytest.mark.parametrize(
    ("room", "numbers", "dialled", "own"),
    [
        (SIP_ROOM_A, ["+15550001111"], ["+15550001111"], True),
        # Stored numbers are read the same way as dialled ones.
        (SIP_ROOM_A, ["15550001111"], ["+15550001111"], True),
        (SIP_ROOM_A, ["+15550001111", "+15550002222"], ["+15550002222"], True),
        (SIP_ROOM_A, ["+15550001111"], ["+15559999999"], False),
        # Every SIP caller in the room must have dialled the call's number.
        (SIP_ROOM_A, ["+15550001111"], ["+15550001111", "+15559999999"], False),
        (SIP_ROOM_A, ["+15550001111"], ["+15550001111", ""], False),
        (SIP_ROOM_A, ["+15550001111"], [], False),
        (SIP_ROOM_A, [], ["+15550001111"], False),
        ("call_other", ["+15550001111"], ["+15550001111"], False),
        (None, ["+15550001111"], ["+15550001111"], False),
    ],
)
def test_a_sip_room_is_the_calls_own_when_its_callers_dialled_the_calls_number(
    room, numbers, dialled, own
):
    from simulate.views.livekit_api import _is_own_sip_room

    with (
        patch(PHONES) as phones,
        patch(
            "simulate.views.livekit_api._sip_numbers_dialled_in",
            new_callable=AsyncMock,
            return_value=dialled,
        ),
    ):
        phones.numbers_in_use_by = AsyncMock(return_value=numbers)
        assert asyncio.run(_is_own_sip_room(uuid.UUID(CALL_A), room)) is own


SIP_KIND = "participant-kind-sip"


def _participant(kind=SIP_KIND, **attributes):
    return MagicMock(kind=kind, attributes=attributes)


@pytest.mark.parametrize(
    ("participants", "error", "numbers"),
    [
        (
            [
                _participant(**{"sip.trunkPhoneNumber": "+15550001111"}),
                _participant(**{"sip.callTo": "sip:15550002222@trunk.example"}),
                _participant(),
                # Not a SIP participant: the agent, whatever it carries.
                _participant("agent", **{"sip.callTo": "+15559999999"}),
            ],
            None,
            ["+15550001111", "+15550002222", ""],
        ),
        ([], RuntimeError("unreachable"), []),
    ],
)
def test_the_numbers_dialled_into_a_room_are_read_from_livekit(
    participants, error, numbers
):
    from simulate.views.livekit_api import _sip_numbers_dialled_in

    lkapi = MagicMock()
    lkapi.room.list_participants = AsyncMock(
        return_value=MagicMock(participants=participants), side_effect=error
    )
    lkapi.aclose = AsyncMock()
    module = MagicMock()
    module.LiveKitAPI.return_value = lkapi
    module.ParticipantInfo.Kind.SIP = SIP_KIND
    with (
        override_settings(
            LIVEKIT_URL="wss://livekit.example",
            LIVEKIT_API_KEY="test-key",
            LIVEKIT_API_SECRET="test-secret",
        ),
        patch("tfc.utils.lazy_extras.load_extra", return_value=module),
    ):
        if error is None:
            assert asyncio.run(_sip_numbers_dialled_in(SIP_ROOM_A)) == numbers
        else:
            # LiveKit could not be asked: retryable, not a refusal.
            with pytest.raises(LiveKitUnavailable):
                asyncio.run(_sip_numbers_dialled_in(SIP_ROOM_A))

    module.ListParticipantsRequest.assert_called_once_with(room=SIP_ROOM_A)
    lkapi.aclose.assert_awaited_once()


def test_the_shared_secret_writes_without_these_limits():
    body = {"duration_seconds": 5, "provider_call_data": {"vapi": {"id": "x"}}}

    response, repo = _patch_call(body, bearer=SECRET)

    assert response.status_code == 200
    repo.get_call_binding.assert_not_awaited()
    repo.update_lifecycle.assert_awaited_once()


# ============================================================================
# temporal-signal
# ============================================================================


def test_a_token_signals_the_workflow_stored_on_its_call():
    client = _temporal_client()
    request = _request("post", SIGNAL_PATH, _token(), {"workflow_id": WORKFLOW})

    with (
        patch(REPO, _repo()),
        patch(GET_CLIENT, new_callable=AsyncMock, return_value=client),
    ):
        response = _send(TemporalSignalView, request)

    assert response.status_code == 200
    client.get_workflow_handle.assert_called_once_with(workflow_id=WORKFLOW)


@pytest.mark.parametrize(
    ("binding", "body"),
    [
        ((ORG, WORKFLOW), {"workflow_id": "wf-another-call"}),
        ((ORG, WORKFLOW), {"call_id": CALL_B}),
        ((ORG, ""), {"workflow_id": WORKFLOW}),
        ((OTHER_ORG, WORKFLOW), {"workflow_id": WORKFLOW}),
        (None, {"workflow_id": WORKFLOW}),
    ],
)
def test_a_token_signals_no_other_workflow(binding, body):
    request = _request("post", SIGNAL_PATH, _token(), body)

    with (
        patch(REPO, _repo(binding=binding)),
        patch(GET_CLIENT, new_callable=AsyncMock) as get_client,
    ):
        response = _send(TemporalSignalView, request)

    assert response.status_code == 403
    get_client.assert_not_awaited()


# ============================================================================
# phone-resolution
# ============================================================================


def test_phone_resolution_refuses_a_call_token():
    path = f"/simulate/api/livekit/phone-resolution/{PHONE}/"

    with patch("simulate.views.livekit_api.PhoneNumberRepository") as phones:
        phones.resolve_to_call_config = AsyncMock(return_value={})
        response = _send(
            PhoneResolutionView,
            _request("get", path, _token()),
            phone_number=PHONE,
        )

    assert response.status_code == 403
    phones.resolve_to_call_config.assert_not_awaited()


def _resolve(config, binding=(ORG, WORKFLOW)):
    path = f"/simulate/api/livekit/phone-resolution/{PHONE}/"
    with (
        patch("simulate.views.livekit_api.PhoneNumberRepository") as phones,
        patch(REPO, _repo(binding=binding)),
    ):
        phones.resolve_to_call_config = AsyncMock(return_value=config)
        return _send(
            PhoneResolutionView,
            _request("get", path, SECRET),
            phone_number=PHONE,
        )


def test_phone_resolution_answers_with_a_token_for_the_resolved_call():
    config = {
        "call_id": CALL_A,
        "call_metadata": {"voice_settings": {"max_call_duration_in_minutes": 10}},
        "provider_call_data": {"livekit": {"workflow_id": WORKFLOW}},
        "status": "ongoing",
    }

    with _now_at(1_000_000):
        response = _resolve(dict(config))
        token = response.data["call_token"]
        assert verify_call_token(token)[:2] == (CALL_A, ORG)
        # The worker then uses it for that call's own routes.
        with patch(REPO, _repo()):
            follow_up = _send(
                CallConfigView,
                _config_request(CALL_A, token),
                call_id=uuid.UUID(CALL_A),
            )

    assert response.status_code == 200
    assert {k: v for k, v in response.data.items() if k != "call_token"} == config
    payload = signing.loads(
        token[len(CALL_TOKEN_PREFIX) :],
        key=TOKEN_KEY,
        salt=SALT,
    )
    assert payload["exp"] == 1_000_000 + 10 * 60 + 30 * 60
    assert follow_up.status_code == 200


def test_phone_resolution_mints_no_token_when_the_call_is_not_found():
    config = {
        "call_id": CALL_A,
        "call_metadata": {},
        "provider_call_data": {},
        "status": "ongoing",
    }

    response = _resolve(dict(config), binding=None)

    assert response.status_code == 200
    assert response.data == config


def test_phone_resolution_mints_no_token_when_nothing_resolves():
    response = _resolve(None)

    assert response.status_code == 404
    assert "call_token" not in response.data


# ============================================================================
# Shared secret
# ============================================================================


def test_the_shared_secret_is_accepted_while_the_legacy_setting_is_on():
    with patch(REPO, _repo()) as repo, capture_logs() as logs:
        response = _send(
            CallConfigView,
            _config_request(CALL_A, SECRET),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 200
    repo.get_call_binding.assert_not_awaited()
    [entry] = [
        one for one in logs if one["event"] == "livekit_api_legacy_secret_accepted"
    ]
    assert entry["log_level"] == "info"
    assert entry["route"] == "CallConfigView"
    assert SECRET not in str(logs)


@pytest.mark.parametrize(
    ("view_class", "method", "path", "body", "url_kwargs"), CALL_ROUTES
)
def test_each_call_route_refuses_the_shared_secret_when_the_setting_is_off(
    view_class, method, path, body, url_kwargs
):
    with (
        override_settings(VOICE_INTERNAL_LEGACY_SECRET=False),
        patch(REPO, _repo()) as repo,
        patch(TRANSCRIPTS) as transcripts,
        patch(GET_CLIENT, new_callable=AsyncMock) as get_client,
    ):
        response = _send(
            view_class,
            _request(method, path, SECRET, body),
            **url_kwargs,
        )

    assert response.status_code == 401
    assert "Invalid token" in str(response.data)
    repo.get_call_config.assert_not_awaited()
    repo.update_lifecycle.assert_not_awaited()
    assert not transcripts.method_calls
    get_client.assert_not_awaited()


def test_phone_resolution_takes_the_shared_secret_when_the_setting_is_off():
    config = {
        "call_id": CALL_A,
        "call_metadata": {},
        "provider_call_data": {},
        "status": "ongoing",
    }
    path = f"/simulate/api/livekit/phone-resolution/{PHONE}/"

    with (
        override_settings(VOICE_INTERNAL_LEGACY_SECRET=False),
        patch(PHONES) as phones,
        patch(REPO, _repo()),
    ):
        phones.resolve_to_call_config = AsyncMock(return_value=config)
        response = _send(
            PhoneResolutionView,
            _request("get", path, SECRET),
            phone_number=PHONE,
        )

    assert response.status_code == 200
    assert verify_call_token(response.data["call_token"]) == (CALL_A, ORG, WORKFLOW)


def test_a_call_token_works_when_the_legacy_setting_is_off():
    with (
        override_settings(VOICE_INTERNAL_LEGACY_SECRET=False),
        patch(REPO, _repo()),
    ):
        response = _send(
            CallConfigView,
            _config_request(CALL_A, _token()),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 200


# ============================================================================
# Dispatch
# ============================================================================


def _skip_without_voice():
    """Skip only when the optional ee.voice package or livekit extra is not
    installed; fail loudly if ee.voice is installed but its import breaks."""
    import importlib
    import importlib.util

    if importlib.util.find_spec("livekit.api") is None:
        pytest.skip("livekit.api extra is not installed")
    if importlib.util.find_spec("ee.voice") is None:
        pytest.skip("ee.voice is not installed (OSS lane)")
    importlib.import_module("ee.voice.services.livekit.service")


def _livekit_service():
    _skip_without_voice()
    from ee.voice.services.livekit.config import LiveKitConfig
    from ee.voice.services.livekit.service import LivekitService

    config = LiveKitConfig(
        url="ws://localhost:7880",
        api_key="test-api-key",
        api_secret="test-api-secret-min-32-characters",
        sip_inbound_trunk_id="trunk-123",
        sip_outbound_trunk_id="trunk-456",
        egress_bucket="livekit-egress",
        s3_access_key="minioadmin",
        s3_secret_key="minioadmin",
        s3_region="us-east-1",
        backend_callback_url="http://localhost:8000",
    )
    with patch(
        "ee.voice.services.livekit.service.LiveKitConfig.from_env",
        return_value=config,
    ):
        return LivekitService()


def _lkapi():
    api = AsyncMock()
    api.room.list_rooms = AsyncMock(return_value=MagicMock(rooms=[]))
    api.room.create_room = AsyncMock(return_value=MagicMock(sid="room-sid"))
    api.room.delete_room = AsyncMock()
    api.agent_dispatch.create_dispatch = AsyncMock(
        return_value=MagicMock(id="dispatch-1")
    )
    api.sip.create_sip_participant = AsyncMock(
        return_value=MagicMock(participant_id="sip-1")
    )
    api.aclose = AsyncMock()
    return api


def _sent_metadata(lkapi):
    dispatch = lkapi.agent_dispatch.create_dispatch.call_args[0][0].metadata
    room = lkapi.room.create_room.call_args[0][0].metadata
    return json.loads(dispatch), room


def _call_from_an_earlier_run():
    """A call row as a first run left it, before a rerun dispatches it."""
    call = MagicMock()
    call.provider_call_data = {
        "livekit": {
            "workflow_id": FIRST_RUN_WORKFLOW,
            "room_name": SIP_ROOM_A,
            "egress_id": "EG_first_run",
            "usage": {"llm": {"prompt_tokens": 10}},
        },
        "analysis_data": {"score": 1},
    }
    call.service_provider_call_id = SIP_ROOM_A
    call.asave = AsyncMock(return_value=None)
    return call


def _assert_the_earlier_run_is_cleared(call):
    stored = call.provider_call_data["livekit"]
    assert stored["workflow_id"] == WORKFLOW
    assert stored["room_name"] == ROOM_A
    assert "egress_id" not in stored
    assert call.service_provider_call_id is None
    # Everything else the earlier run left stays.
    assert stored["usage"] == {"llm": {"prompt_tokens": 10}}
    assert call.provider_call_data["analysis_data"] == {"score": 1}
    call.asave.assert_awaited_once_with(
        update_fields=["provider_call_data", "service_provider_call_id"]
    )


def test_the_dispatch_carries_the_call_token_and_the_room_does_not():
    _skip_without_voice()
    from ee.voice.services.types.voice import InboundCallInput

    service = _livekit_service()
    lkapi = _lkapi()
    call = _call_from_an_earlier_run()

    with (
        patch.object(service, "_create_api", return_value=lkapi),
        patch(ORG_LOOKUP, new_callable=AsyncMock, return_value=ORG),
        patch("simulate.models.test_execution.CallExecution.objects") as objects,
        _now_at(1_000_000),
    ):
        objects.aget = AsyncMock(return_value=call)
        service.initiate_inbound_call(
            InboundCallInput(
                call_id=CALL_A,
                user_phone_number=PHONE,
                system_prompt="Test.",
                voice_settings={"max_call_duration_in_minutes": 10},
                metadata={
                    "call_token": f"{CALL_TOKEN_PREFIX}from-metadata",
                    "workflow_id": WORKFLOW,
                },
            )
        )

    dispatch, room = _sent_metadata(lkapi)
    token = dispatch["call_token"]
    with _now_at(1_000_000):
        assert verify_call_token(token) == (CALL_A, ORG, WORKFLOW)
    _assert_the_earlier_run_is_cleared(call)
    payload = signing.loads(
        token[len(CALL_TOKEN_PREFIX) :],
        key=TOKEN_KEY,
        salt=SALT,
    )
    # Ten minutes of call plus the thirty-minute buffer.
    assert payload["exp"] == 1_000_000 + 10 * 60 + 30 * 60
    assert "call_token" not in json.loads(room)
    assert token not in room
    # The call's room is stored at dispatch, and the token is not.
    assert call.provider_call_data["livekit"]["room_name"] == f"call_{CALL_A}"
    assert token not in json.dumps(call.provider_call_data)


def test_the_outbound_dispatch_carries_the_call_token_and_the_room_does_not():
    _skip_without_voice()
    from ee.voice.services.types.voice import OutboundCallInput

    service = _livekit_service()
    lkapi = _lkapi()
    call = _call_from_an_earlier_run()

    with (
        patch.object(service, "_create_api", return_value=lkapi),
        patch(ORG_LOOKUP, new_callable=AsyncMock, return_value=ORG),
        patch("simulate.models.test_execution.CallExecution.objects") as objects,
    ):
        objects.aget = AsyncMock(return_value=call)
        service.initiate_outbound_call(
            OutboundCallInput(
                call_execution_id=CALL_A,
                system_prompt="Test.",
                phone_number=PHONE,
                provider_phone_id="phone-1",
                metadata={"workflow_id": WORKFLOW},
            )
        )

    dispatch, room = _sent_metadata(lkapi)
    token = dispatch["call_token"]
    assert verify_call_token(token) == (CALL_A, ORG, WORKFLOW)
    _assert_the_earlier_run_is_cleared(call)
    assert "call_token" not in json.loads(room)
    assert token not in room
    assert token not in json.dumps(call.provider_call_data)


def _resolves_to(*addresses):
    return patch.object(
        voice_call_tokens.socket,
        "getaddrinfo",
        return_value=[(2, 1, 6, "", (address, 0)) for address in addresses],
    )


@pytest.mark.parametrize(
    "url", ["wss://lk.example.com", "https://lk.example.com:443/path"]
)
def test_a_tls_livekit_url_passes_without_resolution(url):
    with patch.object(voice_call_tokens.socket, "getaddrinfo") as resolve:
        assert_dispatch_url_safe(url)

    resolve.assert_not_called()


@pytest.mark.parametrize(
    ("url", "address"),
    [
        ("ws://livekit:7880", "172.18.0.5"),
        ("ws://10.0.0.8:7880", "10.0.0.8"),
        ("http://localhost:7880", "127.0.0.1"),
        ("ws://localhost:7880", "::1"),
        ("ws://livekit.internal:7880", "192.168.1.20"),
        ("ws://livekit:7880", "fd12:3456::5"),
        ("ws://livekit:7880", "::ffff:10.0.0.8"),
    ],
)
def test_a_plaintext_livekit_url_to_a_private_address_passes(url, address):
    with _resolves_to(address):
        assert_dispatch_url_safe(url)


@pytest.mark.parametrize(
    ("url", "addresses"),
    [
        ("ws://8.8.8.8:7880", ["8.8.8.8"]),
        ("http://lk.example.com:7880", ["1.1.1.1"]),
        # One public address among private ones is still public.
        ("ws://lk.example.com:7880", ["10.0.0.8", "8.8.8.8"]),
        ("ws://lk.example.com:7880", ["2606:4700:4700::1111"]),
        ("ws://lk.example.com:7880", ["::ffff:8.8.8.8"]),
        # Not public, but not a private network either.
        ("ws://lk.example.com:7880", ["169.254.169.254"]),
        ("ws://lk.example.com:7880", ["100.64.0.1"]),
        ("ws://lk.example.com:7880", ["0.0.0.0"]),
        ("ws://lk.example.com:7880", ["fe80::1"]),
    ],
)
def test_a_plaintext_livekit_url_to_a_public_address_is_refused(url, addresses):
    with _resolves_to(*addresses), pytest.raises(InsecureDispatchUrlError) as caught:
        assert_dispatch_url_safe(url)

    assert "lk.example.com" not in str(caught.value)
    assert "8.8.8.8" not in str(caught.value)


@pytest.mark.parametrize("url", ["", "livekit:7880", "ftp://10.0.0.8", "ws://"])
def test_an_unusable_livekit_url_is_refused(url):
    with pytest.raises(InsecureDispatchUrlError):
        assert_dispatch_url_safe(url)


def test_a_plaintext_livekit_host_that_does_not_resolve_is_refused():
    with (
        patch.object(
            voice_call_tokens.socket, "getaddrinfo", side_effect=OSError("nope")
        ),
        pytest.raises(InsecureDispatchUrlError) as caught,
    ):
        assert_dispatch_url_safe("ws://gone.example.com:7880")

    assert "gone.example.com" not in str(caught.value)


def test_a_dispatch_to_a_public_plaintext_livekit_url_is_refused():
    _skip_without_voice()
    from ee.voice.services.types.voice import InboundCallInput

    service = _livekit_service()
    service.config = dataclasses.replace(service.config, url="ws://203.0.113.9:7880")
    lkapi = _lkapi()
    call = _call_from_an_earlier_run()

    with (
        patch.object(service, "_create_api", return_value=lkapi),
        patch(ORG_LOOKUP, new_callable=AsyncMock, return_value=ORG),
        patch("simulate.models.test_execution.CallExecution.objects") as objects,
        _resolves_to("8.8.8.8"),
        pytest.raises(InsecureDispatchUrlError),
    ):
        objects.aget = AsyncMock(return_value=call)
        service.initiate_inbound_call(
            InboundCallInput(
                call_id=CALL_A,
                user_phone_number=PHONE,
                system_prompt="Test.",
                metadata={"workflow_id": WORKFLOW},
            )
        )

    lkapi.agent_dispatch.create_dispatch.assert_not_awaited()


def test_a_public_plaintext_livekit_url_is_unchanged_while_tokens_are_off():
    _skip_without_voice()
    from ee.voice.services.livekit.service import _dispatch_call_token

    with (
        override_settings(VOICE_CALL_TOKEN_KEY=""),
        _resolves_to("8.8.8.8") as resolve,
    ):
        result = asyncio.run(
            _dispatch_call_token(CALL_A, None, WORKFLOW, "ws://203.0.113.9:7880")
        )

    assert result == {}
    resolve.assert_not_called()


def _connect_resolver(*addresses):
    """A PrivateAddressResolver whose lookups return ``addresses``."""
    resolver = voice_call_tokens.PrivateAddressResolver()
    resolver._resolver = MagicMock(
        resolve=AsyncMock(
            return_value=[
                {"hostname": "lk", "host": address, "port": 7880}
                for address in addresses
            ]
        ),
        close=AsyncMock(),
    )
    return resolver


@pytest.mark.parametrize("addresses", [["172.18.0.5"], ["127.0.0.1", "::1"]])
def test_the_connect_time_lookup_passes_private_addresses(addresses):
    resolver = _connect_resolver(*addresses)

    results = asyncio.run(resolver.resolve("livekit", 7880))

    assert [result["host"] for result in results] == addresses


@pytest.mark.parametrize(
    "addresses", [["8.8.8.8"], ["10.0.0.8", "8.8.8.8"], [], ["not-an-address"]]
)
def test_the_connect_time_lookup_refuses_anything_but_private_addresses(addresses):
    # The name may resolve differently than when the URL was checked: the
    # connection refuses what it would actually connect to.
    resolver = _connect_resolver(*addresses)

    with pytest.raises(InsecureDispatchUrlError) as caught:
        asyncio.run(resolver.resolve("lk.example.com", 7880))

    assert "lk.example.com" not in str(caught.value)


def _client_parts(service):
    """The resolver and redirect traces of the client ``service`` creates,
    checking that closing the client closes its session."""

    async def parts():
        lkapi = service._create_api()
        try:
            session = getattr(lkapi, "_owned_session", None)
            if session is None:
                return lkapi, None, []
            return lkapi, session.connector._resolver, session.trace_configs
        finally:
            await lkapi.aclose()
            if session is not None:
                assert session.closed

    return asyncio.run(parts())


def _refuses_redirects(traces):
    return any(
        voice_call_tokens._refuse_redirect in trace.on_request_redirect
        for trace in traces
    )


def test_a_plaintext_livekit_client_connects_through_the_private_resolver():
    _skip_without_voice()
    from ee.voice.services.livekit.service import _CallTokenLiveKitAPI

    lkapi, resolver, traces = _client_parts(_livekit_service())

    assert isinstance(lkapi, _CallTokenLiveKitAPI)
    assert isinstance(resolver, voice_call_tokens.PrivateAddressResolver)
    assert _refuses_redirects(traces)


def test_a_tls_livekit_client_follows_no_redirect_while_tokens_are_on():
    # An https endpoint that redirects to http would otherwise get the
    # dispatch, token included, sent again in clear text.
    _skip_without_voice()
    from ee.voice.services.livekit.service import _CallTokenLiveKitAPI

    service = _livekit_service()
    service.config = dataclasses.replace(service.config, url="wss://lk.example.com")
    lkapi, resolver, traces = _client_parts(service)

    assert isinstance(lkapi, _CallTokenLiveKitAPI)
    assert not isinstance(resolver, voice_call_tokens.PrivateAddressResolver)
    assert _refuses_redirects(traces)


def test_a_dispatch_whose_host_resolves_public_at_connect_is_never_sent():
    # The URL passed its check, but the name resolves to a public address when
    # the client connects: the request carrying the token never goes out.
    _skip_without_voice()
    from livekit.api import CreateAgentDispatchRequest

    service = _livekit_service()
    service.config = dataclasses.replace(
        service.config, url="ws://livekit.internal:7880"
    )
    lookup = _connect_resolver("8.8.8.8")._resolver
    sent = []

    async def dispatch():
        lkapi = service._create_api()
        lkapi._owned_session.connector._resolver._resolver = lookup
        try:
            await lkapi.agent_dispatch.create_dispatch(
                CreateAgentDispatchRequest(
                    agent_name="agent", room="room", metadata="call-token"
                )
            )
            sent.append(True)
        finally:
            await lkapi.aclose()

    with pytest.raises(InsecureDispatchUrlError) as caught:
        asyncio.run(dispatch())

    assert sent == []
    lookup.resolve.assert_awaited()
    assert "livekit.internal" not in str(caught.value)


def test_a_dispatch_answered_with_a_redirect_is_not_followed():
    # A private LiveKit endpoint, or a proxy in front of it, answers with a
    # redirect to a public address: the request carrying the token is not sent
    # again there.
    _skip_without_voice()
    from aiohttp import web
    from livekit.api import CreateAgentDispatchRequest

    requests_seen = []

    async def redirect(request):
        requests_seen.append(request.path)
        raise web.HTTPTemporaryRedirect("http://8.8.8.8:7880/twirp/elsewhere")

    async def dispatch():
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", redirect)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        service = _livekit_service()
        service.config = dataclasses.replace(
            service.config, url=f"ws://127.0.0.1:{port}"
        )
        lkapi = service._create_api()
        try:
            await lkapi.agent_dispatch.create_dispatch(
                CreateAgentDispatchRequest(
                    agent_name="agent", room="room", metadata="call-token"
                )
            )
        finally:
            await lkapi.aclose()
            await runner.cleanup()

    with pytest.raises(InsecureDispatchUrlError) as caught:
        asyncio.run(dispatch())

    assert len(requests_seen) == 1
    assert "8.8.8.8" not in str(caught.value)


@pytest.mark.parametrize("url", ["wss://lk.example.com", "ws://localhost:7880"])
def test_a_token_free_livekit_client_is_the_plain_client(url):
    _skip_without_voice()
    from ee.voice.services.livekit.service import _CallTokenLiveKitAPI

    service = _livekit_service()
    service.config = dataclasses.replace(service.config, url=url)

    with override_settings(VOICE_CALL_TOKEN_KEY=""):
        lkapi, _, _ = _client_parts(service)

    assert not isinstance(lkapi, _CallTokenLiveKitAPI)


@pytest.mark.parametrize(
    ("voice_settings", "seconds"),
    [
        ({"max_call_duration_in_minutes": 10}, 10 * 60 + 30 * 60),
        ({"max_call_duration_in_minutes": 100_000}, 4 * 3600 + 30 * 60),
        # No usable maximum: the two-hour default.
        ({"max_call_duration_in_minutes": 0}, 2 * 3600),
        ({"max_call_duration_in_minutes": "unknown"}, 2 * 3600),
        ({"max_call_duration_in_minutes": ["10"]}, 2 * 3600),
        ({}, 2 * 3600),
        (None, 2 * 3600),
    ],
)
def test_the_call_token_lives_for_the_call_plus_a_buffer(voice_settings, seconds):
    assert call_token_ttl(voice_settings) == seconds


# ============================================================================
# Token bounds, key rotation and route scopes
# ============================================================================


def test_an_overlong_token_is_refused_before_its_signature_is_checked():
    token = CALL_TOKEN_PREFIX + "a" * MAX_CALL_TOKEN_LENGTH

    with patch.object(voice_call_tokens.signing, "loads") as loads:
        with pytest.raises(CallTokenError):
            verify_call_token(token)

    loads.assert_not_called()


def test_a_token_signed_with_a_listed_earlier_key_still_verifies():
    with override_settings(VOICE_CALL_TOKEN_KEY="earlier-key"):
        token = _token()

    with override_settings(
        VOICE_CALL_TOKEN_KEY="current-key",
        VOICE_CALL_TOKEN_KEY_FALLBACKS=["earlier-key"],
    ):
        assert verify_call_token(token)[:2] == (CALL_A, ORG)
    with (
        override_settings(
            VOICE_CALL_TOKEN_KEY="current-key",
            VOICE_CALL_TOKEN_KEY_FALLBACKS=[],
        ),
        pytest.raises(CallTokenError),
    ):
        verify_call_token(token)


# ============================================================================
# Without VOICE_CALL_TOKEN_KEY, per-call tokens are off
# ============================================================================


def test_an_unset_key_leaves_call_tokens_off():
    token = _token()
    unset = SimpleNamespace(SECRET_KEY="a-secret-key")

    with patch.object(voice_call_tokens, "settings", unset):
        assert call_tokens_enabled() is False
        with pytest.raises(CallTokenError):
            _token()
        with pytest.raises(CallTokenError):
            verify_call_token(token)


def test_without_a_key_no_token_is_minted_and_none_verifies():
    token = _token()

    with override_settings(VOICE_CALL_TOKEN_KEY=""):
        assert call_tokens_enabled() is False
        with pytest.raises(CallTokenError):
            _token()
        with pytest.raises(CallTokenError):
            verify_call_token(token)
        # Not even one signed with SECRET_KEY.
        payload = {"c": CALL_A, "o": ORG, "w": WORKFLOW, "exp": 4_000_000_000}
        signed = signing.dumps(payload, key=settings.SECRET_KEY, salt=SALT)
        with pytest.raises(CallTokenError):
            verify_call_token(CALL_TOKEN_PREFIX + signed)


@pytest.mark.parametrize(
    ("view_class", "method", "path", "body", "url_kwargs"), CALL_ROUTES
)
def test_without_a_key_every_call_route_refuses_a_call_token(
    view_class, method, path, body, url_kwargs
):
    token = _token()

    with (
        override_settings(VOICE_CALL_TOKEN_KEY=""),
        patch(REPO, _repo()) as repo,
        patch(TRANSCRIPTS) as transcripts,
        patch(GET_CLIENT, new_callable=AsyncMock) as get_client,
    ):
        response = _send(
            view_class,
            _request(method, path, token, body),
            **url_kwargs,
        )

    assert response.status_code == 401
    assert "Invalid token" in str(response.data)
    repo.get_call_binding.assert_not_awaited()
    repo.get_call_config.assert_not_awaited()
    repo.update_lifecycle.assert_not_awaited()
    assert not transcripts.method_calls
    get_client.assert_not_awaited()


def test_without_a_key_phone_resolution_answers_without_a_token():
    config = {
        "call_id": CALL_A,
        "call_metadata": {},
        "provider_call_data": {},
        "status": "ongoing",
    }

    with override_settings(VOICE_CALL_TOKEN_KEY=""):
        response = _resolve(dict(config))

    assert response.status_code == 200
    assert response.data == config


@pytest.mark.parametrize("direction", ["inbound", "outbound"])
def test_without_a_key_dispatch_carries_no_token(direction):
    _skip_without_voice()
    from ee.voice.services.types.voice import InboundCallInput, OutboundCallInput

    service = _livekit_service()
    lkapi = _lkapi()
    call = _call_from_an_earlier_run()
    # A token in the workflow's metadata is never passed on.
    metadata = {"workflow_id": WORKFLOW, "call_token": f"{CALL_TOKEN_PREFIX}x"}

    with (
        override_settings(VOICE_CALL_TOKEN_KEY=""),
        patch.object(service, "_create_api", return_value=lkapi),
        patch(ORG_LOOKUP, new_callable=AsyncMock, return_value=ORG) as org_lookup,
        patch("simulate.models.test_execution.CallExecution.objects") as objects,
    ):
        objects.aget = AsyncMock(return_value=call)
        if direction == "inbound":
            service.initiate_inbound_call(
                InboundCallInput(
                    call_id=CALL_A,
                    user_phone_number=PHONE,
                    system_prompt="Test.",
                    metadata=metadata,
                )
            )
        else:
            service.initiate_outbound_call(
                OutboundCallInput(
                    call_execution_id=CALL_A,
                    system_prompt="Test.",
                    phone_number=PHONE,
                    provider_phone_id="phone-1",
                    metadata=metadata,
                )
            )

    # Dispatch goes ahead; the worker uses the shared secret for this call.
    lkapi.agent_dispatch.create_dispatch.assert_awaited_once()
    dispatch, room = _sent_metadata(lkapi)
    assert "call_token" not in dispatch
    assert dispatch["workflow_id"] == WORKFLOW
    assert "call_token" not in json.loads(room)
    org_lookup.assert_not_awaited()


class _UnknownScopeView(CallConfigView):
    call_token_scope = "elsewhere"


def test_a_route_with_an_unknown_scope_refuses_call_tokens():
    with patch(REPO, _repo()) as repo:
        response = _send(
            _UnknownScopeView,
            _config_request(CALL_A, _token()),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 403
    repo.get_call_binding.assert_not_awaited()
    repo.get_call_config.assert_not_awaited()


# ============================================================================
# phone-resolution's own secret
# ============================================================================

PHONE_SECRET = "test-phone-resolution-secret"


def test_the_phone_resolution_secret_opens_phone_resolution_alone():
    config = {
        "call_id": CALL_A,
        "call_metadata": {},
        "provider_call_data": {},
        "status": "ongoing",
    }
    path = f"/simulate/api/livekit/phone-resolution/{PHONE}/"

    with (
        override_settings(
            VOICE_PHONE_RESOLUTION_SECRET=PHONE_SECRET,
            VOICE_INTERNAL_LEGACY_SECRET=False,
        ),
        patch("simulate.views.livekit_api.PhoneNumberRepository") as phones,
        patch(REPO, _repo()),
        capture_logs() as logs,
    ):
        phones.resolve_to_call_config = AsyncMock(return_value=config)
        response = _send(
            PhoneResolutionView,
            _request("get", path, PHONE_SECRET),
            phone_number=PHONE,
        )

    assert response.status_code == 200
    assert verify_call_token(response.data["call_token"]) == (CALL_A, ORG, WORKFLOW)
    [entry] = [
        one
        for one in logs
        if one["event"] == "livekit_api_phone_resolution_secret_accepted"
    ]
    assert entry["route"] == "PhoneResolutionView"
    assert PHONE_SECRET not in str(logs)


def test_phone_resolution_refuses_the_shared_secret_when_its_setting_is_off():
    config = {
        "call_id": CALL_A,
        "call_metadata": {},
        "provider_call_data": {},
        "status": "ongoing",
    }
    path = f"/simulate/api/livekit/phone-resolution/{PHONE}/"

    with (
        override_settings(
            VOICE_PHONE_RESOLUTION_SECRET=PHONE_SECRET,
            VOICE_PHONE_RESOLUTION_LEGACY_SECRET=False,
        ),
        patch(PHONES) as phones,
        patch(REPO, _repo()),
    ):
        phones.resolve_to_call_config = AsyncMock(return_value=config)
        refused = _send(
            PhoneResolutionView,
            _request("get", path, SECRET),
            phone_number=PHONE,
        )
        accepted = _send(
            PhoneResolutionView,
            _request("get", path, PHONE_SECRET),
            phone_number=PHONE,
        )

    assert refused.status_code == 401
    assert accepted.status_code == 200
    phones.resolve_to_call_config.assert_awaited_once()


@pytest.mark.parametrize(
    ("configured", "bearer"),
    [("", ""), (PHONE_SECRET, ""), ("", PHONE_SECRET)],
)
def test_an_empty_phone_resolution_secret_never_matches(configured, bearer):
    path = f"/simulate/api/livekit/phone-resolution/{PHONE}/"

    with (
        override_settings(
            VOICE_PHONE_RESOLUTION_SECRET=configured,
            VOICE_PHONE_RESOLUTION_LEGACY_SECRET=False,
        ),
        patch(PHONES) as phones,
        patch(REPO, _repo()),
    ):
        phones.resolve_to_call_config = AsyncMock(return_value={"call_id": CALL_A})
        response = _send(
            PhoneResolutionView,
            _request("get", path, bearer),
            phone_number=PHONE,
        )

    assert response.status_code == 401
    phones.resolve_to_call_config.assert_not_awaited()


@pytest.mark.parametrize("legacy_on", [True, False])
@pytest.mark.parametrize(
    ("view_class", "method", "path", "body", "url_kwargs"), CALL_ROUTES
)
def test_the_phone_resolution_secret_opens_no_other_route(
    legacy_on, view_class, method, path, body, url_kwargs
):
    with (
        override_settings(
            VOICE_PHONE_RESOLUTION_SECRET=PHONE_SECRET,
            VOICE_INTERNAL_LEGACY_SECRET=legacy_on,
        ),
        patch(REPO, _repo()) as repo,
        patch(GET_CLIENT, new_callable=AsyncMock) as get_client,
    ):
        response = _send(
            view_class,
            _request(method, path, PHONE_SECRET, body),
            **url_kwargs,
        )

    assert response.status_code == 401
    repo.get_call_config.assert_not_awaited()
    repo.update_lifecycle.assert_not_awaited()
    get_client.assert_not_awaited()


# ============================================================================
# transcripts under a call token
# ============================================================================


def _post_transcripts(body, bearer=None):
    path = f"/simulate/api/livekit/transcripts/{CALL_A}/"
    with (
        patch(REPO, _repo()),
        patch(TRANSCRIPTS) as transcripts,
    ):
        transcripts.create = AsyncMock(return_value={"id": str(uuid.uuid4())})
        transcripts.bulk_create = AsyncMock(return_value=1)
        response = _send(
            TranscriptsView,
            _request("post", path, bearer or _token(), body),
            call_id=uuid.UUID(CALL_A),
        )
    return response, transcripts


def _row(role="assistant", content="hello"):
    return {"role": role, "content": content, "start_time_ms": 0}


def test_a_token_writes_a_transcript_row_for_its_own_call():
    response, transcripts = _post_transcripts(_row())

    assert response.status_code == 201
    transcripts.create.assert_awaited_once_with(
        call_id=uuid.UUID(CALL_A),
        role="assistant",
        content="hello",
        start_time_ms=0,
        end_time_ms=0,
    )


def test_a_token_writes_transcripts_within_bounds():
    response, transcripts = _post_transcripts({"transcripts": [_row(), _row("user")]})

    assert response.status_code == 201
    transcripts.bulk_create.assert_awaited_once()


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"transcripts": [_row()] * 501}, id="too-many-rows"),
        pytest.param(_row(content="x" * 20_001), id="too-long"),
        pytest.param({"transcripts": [_row(content="x" * 20_001)]}, id="too-long-row"),
        pytest.param(_row(role="narrator"), id="unknown-role"),
    ],
)
def test_a_token_writes_no_transcripts_out_of_bounds(body):
    response, transcripts = _post_transcripts(body)

    assert response.status_code == 400
    transcripts.create.assert_not_awaited()
    transcripts.bulk_create.assert_not_awaited()


def test_the_shared_secret_writes_transcripts_without_these_bounds():
    response, transcripts = _post_transcripts(
        {"transcripts": [_row(role="narrator")] * 501}, bearer=SECRET
    )

    assert response.status_code == 201
    transcripts.bulk_create.assert_awaited_once()


# ============================================================================
# The settings
# ============================================================================

SWITCHES = ["VOICE_INTERNAL_LEGACY_SECRET", "VOICE_PHONE_RESOLUTION_LEGACY_SECRET"]


@pytest.mark.parametrize("name", SWITCHES)
@pytest.mark.parametrize(
    ("raw", "on"),
    [
        ("true", True),
        (" Yes ", True),
        ("on", True),
        ("1", True),
        ("", True),
        ("false", False),
        ("OFF", False),
        ("no", False),
        ("0", False),
    ],
)
def test_a_legacy_switch_reads_true_or_false(name, raw, on):
    from tfc.settings.settings import _voice_switch

    assert _voice_switch(name, raw) is on


@pytest.mark.parametrize("name", SWITCHES)
@pytest.mark.parametrize("raw", ["enabled", "tru", "2"])
def test_a_legacy_switch_refuses_to_start_on_anything_else(name, raw):
    from tfc.settings.settings import _voice_switch

    with pytest.raises(ImproperlyConfigured, match=name):
        _voice_switch(name, raw)


@pytest.mark.parametrize(
    "name",
    [
        "VOICE_PHONE_RESOLUTION_SECRET",
        "VOICE_CALL_TOKEN_KEY",
        "VOICE_CALL_TOKEN_KEY_FALLBACKS",
    ],
)
def test_a_voice_secret_or_key_must_not_be_the_shared_secret(name):
    from tfc.settings.settings import _not_the_shared_secret

    assert _not_the_shared_secret(name, "narrow", "shared") == "narrow"
    assert _not_the_shared_secret(name, "", "shared") == ""
    assert _not_the_shared_secret(name, "", "") == ""
    assert _not_the_shared_secret(name, " ", " ") == " "
    for value, shared in [
        ("shared", "shared"),
        (" shared", "shared"),
        ("shared\n", " shared "),
    ]:
        with pytest.raises(ImproperlyConfigured, match=f"{name} must differ"):
            _not_the_shared_secret(name, value, shared)


@pytest.mark.parametrize(
    ("legacy_on", "token_key", "starts"),
    [
        (True, "", True),
        (True, "a-key", True),
        (False, "a-key", True),
        (False, "", False),
        (False, "   ", False),
    ],
)
def test_the_legacy_switch_is_off_only_while_call_tokens_are_on(
    legacy_on, token_key, starts
):
    from tfc.settings.settings import _voice_worker_credential

    if starts:
        assert _voice_worker_credential(legacy_on, token_key) is legacy_on
    else:
        with pytest.raises(ImproperlyConfigured, match="VOICE_CALL_TOKEN_KEY"):
            _voice_worker_credential(legacy_on, token_key)


class _MisnamedSwitchView(CallConfigView):
    legacy_secret_setting = "VOICE_INTERNAL_LEGACY_SECERT"


def test_a_route_naming_a_missing_switch_fails_instead_of_defaulting_on():
    with patch(REPO, _repo()) as repo, pytest.raises(AttributeError):
        _send(
            _MisnamedSwitchView,
            _config_request(CALL_A, SECRET),
            call_id=uuid.UUID(CALL_A),
        )

    repo.get_call_config.assert_not_awaited()


# ============================================================================
# Residual follow-up tests
# ============================================================================


def test_room_patch_cannot_switch_to_different_sip_room_after_bridge_bound():
    """Once service_provider_call_id is bound to SIP room A, a later PATCH
    cannot set livekit.room_name to a different SIP room B."""
    sip_room_b = "sip__+15550002222_c3d4"
    binding = _stored(
        livekit=dict(STORED_LIVEKIT),
        service_provider_call_id=SIP_ROOM_A,
    )
    response, repo = _patch_call(
        _livekit_write(room_name=sip_room_b),
        binding=binding,
        own_sip_room=lambda call_id, room: True,
    )
    assert response.status_code == 403
    repo.update_lifecycle.assert_not_awaited()


def test_bridge_room_sid_is_stored_and_enforced_against_recreated_rooms():
    """Binding a SIP room stores its LiveKit room SID, and later egress or room
    updates whose LiveKit room SID differs are refused."""
    with patch(
        "simulate.views.livekit_api._bridge_room_sid_for",
        new_callable=AsyncMock,
        return_value="RM_bridge_1",
    ):
        response, repo = _patch_call(
            {"service_provider_call_id": SIP_ROOM_A},
            own_sip_room=lambda call_id, room: True,
        )
    assert response.status_code == 200
    saved_pdata = repo.update_lifecycle.await_args.kwargs["provider_call_data"]
    assert saved_pdata["livekit"]["bridge_room_sid"] == "RM_bridge_1"

    # Now with bridge_room_sid already stored, an egress recording a recreated
    # room with the same sip_ name but a different SID is refused.
    bound_lk = {
        **STORED_LIVEKIT,
        "bridge_room_sid": "RM_bridge_1",
    }
    binding = _stored(
        livekit=bound_lk,
        service_provider_call_id=SIP_ROOM_A,
    )
    with patch(
        "simulate.views.livekit_api._egress_room_sid",
        new_callable=AsyncMock,
        return_value="RM_recreated_2",
    ):
        denied_response, denied_repo = _patch_call(
            _livekit_write(egress_id="EG_recreated"),
            binding=binding,
            egress_room=SIP_ROOM_A,
        )
    assert denied_response.status_code == 403
    denied_repo.update_lifecycle.assert_not_awaited()


@pytest.mark.parametrize(
    ("stored_bridge_sid", "status_code"),
    [
        pytest.param(None, 200, id="rerun-dispatch-cleared-the-sid"),
        pytest.param("RM_first_run", 403, id="stale-sid-refuses-the-new-room"),
    ],
)
def test_a_rerun_binds_its_own_sip_room_once_dispatch_clears_the_bridge_sid(
    stored_bridge_sid, status_code
):
    """Rerun dispatch clears the earlier run's livekit.bridge_room_sid (with
    egress_id and service_provider_call_id), so the rerun's worker can bind its
    new SIP room. A SID left behind would refuse it."""
    rerun_lk = dict(STORED_LIVEKIT)
    if stored_bridge_sid is not None:
        rerun_lk["bridge_room_sid"] = stored_bridge_sid
    binding = _stored(livekit=rerun_lk, service_provider_call_id="")
    with patch(
        "simulate.views.livekit_api._bridge_room_sid_for",
        new_callable=AsyncMock,
        return_value="RM_rerun",
    ):
        response, repo = _patch_call(
            {"service_provider_call_id": SIP_ROOM_A},
            binding=binding,
            own_sip_room=lambda call_id, room: True,
        )
    assert response.status_code == status_code
    if status_code == 200:
        kwargs = repo.update_lifecycle.await_args.kwargs
        assert kwargs["provider_call_data"]["livekit"]["bridge_room_sid"] == "RM_rerun"
    else:
        repo.update_lifecycle.assert_not_awaited()


@pytest.mark.parametrize(
    "bad_usage",
    [
        pytest.param({"stt": 5}, id="stt-scalar"),
        pytest.param({"llm": "100"}, id="llm-string"),
        pytest.param({"tts": [{"characters": 10}]}, id="tts-list"),
        pytest.param({"models": "gpt-4o"}, id="models-string"),
        pytest.param({"models": {"llm": 42}}, id="models-non-string-value"),
        pytest.param({"stt": {"duration": -5}}, id="stt-negative"),
        pytest.param({"llm": {"prompt_tokens": -1}}, id="llm-negative"),
        pytest.param({"llm": {"prompt_tokens": "500"}}, id="llm-numeric-string"),
        pytest.param({"tts": {"characters": True}}, id="tts-bool-count"),
    ],
)
def test_usage_shape_and_non_negative_numbers_enforced_for_token_and_legacy(bad_usage):
    response, repo = _patch_call(_livekit_write(usage=bad_usage))
    assert response.status_code == 400
    repo.update_lifecycle.assert_not_awaited()

    # Legacy secret callers must also reject malformed usage payloads.
    legacy_response, legacy_repo = _patch_call(
        _livekit_write(usage=bad_usage), bearer=SECRET
    )
    assert legacy_response.status_code == 400
    legacy_repo.update_lifecycle.assert_not_awaited()


def test_unknown_egress_twirp_not_found_returns_403_not_503():
    """LiveKit returning not_found (404) for an unknown egress produces 403
    rather than a retryable 503."""
    from simulate.views.livekit_api import _egress_room

    class _TwirpNotFound(Exception):
        code = "not_found"
        status = 404

    module, _ = _fake_livekit([], _TwirpNotFound("egress not found"))
    with (
        override_settings(
            LIVEKIT_URL="wss://livekit.example",
            LIVEKIT_API_KEY="test-key",
            LIVEKIT_API_SECRET="test-secret",
        ),
        patch("tfc.utils.lazy_extras.load_extra", return_value=module),
    ):
        assert asyncio.run(_egress_room("EG_unknown")) is None

    response, repo = _patch_call(
        _livekit_write(egress_id="EG_unknown"), egress_room=None
    )
    assert response.status_code == 403
    repo.update_lifecycle.assert_not_awaited()


def test_phone_resolution_view_level_tokens_off_guard_returns_401():
    """A vct1 token sent to phone resolution while VOICE_CALL_TOKEN_KEY is unset
    hits the view-level tokens-off guard and returns 401 (before scope 403)."""
    request = _request(
        "post",
        "/simulate/api/livekit/resolve-phone/",
        "vct1.dummy-payload",
        {"phone_number": "+15550001111"},
    )
    with override_settings(VOICE_CALL_TOKEN_KEY=""):
        response = _send(PhoneResolutionView, request)
    assert response.status_code == 401


def test_whitespace_only_call_token_key_disables_tokens_at_runtime():
    with override_settings(VOICE_CALL_TOKEN_KEY="   "):
        assert call_tokens_enabled() is False
        with pytest.raises(CallTokenError):
            verify_call_token("vct1.anything")


def test_token_signed_with_django_secret_key_is_refused_while_call_token_key_is_set():
    payload = {"c": CALL_A, "o": ORG, "w": WORKFLOW}
    wrong_key_token = CALL_TOKEN_PREFIX + signing.dumps(
        payload, key=settings.SECRET_KEY, salt=SALT
    )
    with override_settings(VOICE_CALL_TOKEN_KEY="dedicated-call-signing-key"):
        with pytest.raises(CallTokenError):
            verify_call_token(wrong_key_token)


@pytest.mark.parametrize(
    "name",
    ["VOICE_CALL_TOKEN_KEY", "VOICE_CALL_TOKEN_KEY_FALLBACKS"],
)
def test_call_token_key_must_differ_from_django_secret_key(name):
    from tfc.settings.settings import _not_django_secret_key

    assert (
        _not_django_secret_key(name, "distinct-key", "django-secret") == "distinct-key"
    )
    for bad in ("django-secret", " django-secret ", "django-secret\n"):
        with pytest.raises(
            ImproperlyConfigured, match=f"{name} must differ from SECRET_KEY"
        ):
            _not_django_secret_key(name, bad, "django-secret")


@pytest.mark.parametrize(
    ("legacy_on", "phone_secret", "starts"),
    [
        (True, "", True),
        (True, "phone-secret", True),
        (False, "phone-secret", True),
        (False, "", False),
        (False, "   ", False),
    ],
)
def test_phone_resolution_legacy_switch_requires_phone_resolution_secret(
    legacy_on, phone_secret, starts
):
    from tfc.settings.settings import _voice_phone_resolution_credential

    if starts:
        assert _voice_phone_resolution_credential(legacy_on, phone_secret) is legacy_on
    else:
        with pytest.raises(ImproperlyConfigured, match="VOICE_PHONE_RESOLUTION_SECRET"):
            _voice_phone_resolution_credential(legacy_on, phone_secret)


def test_settings_module_wiring_enforces_voice_env_rules_on_fresh_import():
    """Re-import tfc.settings.settings in isolated subprocesses with patched env
    vars to verify module-level startup checks (not just helper unit tests)."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    base_env = {
        **os.environ,
        "SECRET_KEY": "test-django-secret-key-xyz",
        "INTERNAL_API_SECRET": "test-internal-shared-secret-xyz",
        "VOICE_CALL_TOKEN_KEY": "",
        "VOICE_CALL_TOKEN_KEY_FALLBACKS": "",
        "VOICE_INTERNAL_LEGACY_SECRET": "true",
        "VOICE_PHONE_RESOLUTION_SECRET": "",
        "VOICE_PHONE_RESOLUTION_LEGACY_SECRET": "true",
    }
    futureagi_dir = str(Path(__file__).resolve().parents[2])

    def _run_import(extra_env: dict[str, str], expr: str = "print('OK')"):
        env = {**base_env, **extra_env}
        return subprocess.run(
            [sys.executable, "-c", f"import tfc.settings.settings as s; {expr}"],
            cwd=futureagi_dir,
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    # 1. Whitespace-only VOICE_CALL_TOKEN_KEY is stripped to "" at load.
    res_ws = _run_import(
        {"VOICE_CALL_TOKEN_KEY": "   "},
        "assert s.VOICE_CALL_TOKEN_KEY == '', repr(s.VOICE_CALL_TOKEN_KEY); print('WS_OK')",
    )
    assert res_ws.returncode == 0, res_ws.stderr
    assert "WS_OK" in res_ws.stdout

    # 2. VOICE_INTERNAL_LEGACY_SECRET=false without key refuses startup.
    res_worker = _run_import(
        {"VOICE_INTERNAL_LEGACY_SECRET": "false", "VOICE_CALL_TOKEN_KEY": "  "}
    )
    assert res_worker.returncode != 0
    assert "VOICE_CALL_TOKEN_KEY" in res_worker.stderr

    # 3. VOICE_PHONE_RESOLUTION_LEGACY_SECRET=false without phone secret refuses startup.
    res_phone = _run_import(
        {
            "VOICE_PHONE_RESOLUTION_LEGACY_SECRET": "false",
            "VOICE_PHONE_RESOLUTION_SECRET": "   ",
        }
    )
    assert res_phone.returncode != 0
    assert "VOICE_PHONE_RESOLUTION_SECRET" in res_phone.stderr

    # 4. VOICE_CALL_TOKEN_KEY equal to SECRET_KEY refuses startup.
    res_sep = _run_import({"VOICE_CALL_TOKEN_KEY": "test-django-secret-key-xyz"})
    assert res_sep.returncode != 0
    assert "SECRET_KEY" in res_sep.stderr
