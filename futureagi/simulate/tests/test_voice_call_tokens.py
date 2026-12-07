"""Per-call credentials for the LiveKit worker routes.

A call token is minted for one call and its organization, at dispatch or when
phone resolution finds the call. The call-scoped routes bind it to the call in
the path, temporal-signal binds it to the workflow stored on the call, and
phone resolution, which runs before the worker knows the call, refuses it. The
shared secret works while the legacy setting is on.
"""

import asyncio
import json
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from django.core import signing
from django.test import RequestFactory, override_settings
from structlog.testing import capture_logs

from simulate.services import voice_call_tokens
from simulate.services.voice_call_tokens import (
    CALL_TOKEN_PREFIX,
    CallTokenError,
    call_token_ttl,
    mint_call_token,
    verify_call_token,
)
from simulate.views.livekit_api import (
    CallConfigView,
    CallExecutionUpdateView,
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


def _token(call_id=CALL_A, org_id=ORG, ttl=600):
    return mint_call_token(call_id, org_id, ttl)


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
    return repo


def _config_request(call_id, bearer):
    return _request("get", f"/simulate/api/livekit/call-config/{call_id}/", bearer)


def _temporal_client():
    handle = MagicMock()
    handle.signal = AsyncMock()
    client = MagicMock()
    client.get_workflow_handle.return_value = handle
    return client


# ============================================================================
# Minting and verifying
# ============================================================================


def test_a_minted_token_verifies_to_its_call_and_organization():
    token = _token()

    assert token.startswith(CALL_TOKEN_PREFIX)
    assert verify_call_token(token) == (CALL_A, ORG)


def test_a_token_is_valid_until_its_expiry():
    with _now_at(1_000_000):
        token = _token(ttl=60)

    with _now_at(1_000_059):
        assert verify_call_token(token) == (CALL_A, ORG)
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

    with patch(REPO, _repo()) as repo:
        response = _send(
            view_class,
            _request(method, path, _token(CALL_A), body),
            call_id=uuid.UUID(CALL_B),
        )

    assert response.status_code == 403
    repo.get_call_config.assert_not_awaited()
    repo.update_lifecycle.assert_not_awaited()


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


def test_a_token_updates_its_own_call():
    body = {
        "provider_call_data": {
            "livekit": {"egress_id": "egress-1", "workflow_id": WORKFLOW}
        },
        "ended_reason": "call_completed",
    }
    path = f"/simulate/api/livekit/call-execution/{CALL_A}/"

    with patch(REPO, _repo()) as repo:
        response = _send(
            CallExecutionUpdateView,
            _request("patch", path, _token(), body),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 200
    repo.update_lifecycle.assert_awaited_once()


@pytest.mark.parametrize(
    "livekit",
    [{"workflow_id": "wf-another-call"}, "replaced"],
)
def test_a_token_keeps_the_workflow_stored_on_its_call(livekit):
    body = {"provider_call_data": {"livekit": livekit}}
    path = f"/simulate/api/livekit/call-execution/{CALL_A}/"

    with patch(REPO, _repo()) as repo:
        response = _send(
            CallExecutionUpdateView,
            _request("patch", path, _token(), body),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 403
    repo.update_lifecycle.assert_not_awaited()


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
        assert verify_call_token(token) == (CALL_A, ORG)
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


def test_the_shared_secret_is_refused_when_the_legacy_setting_is_off():
    with (
        override_settings(VOICE_INTERNAL_LEGACY_SECRET=False),
        patch(REPO, _repo()) as repo,
    ):
        response = _send(
            CallConfigView,
            _config_request(CALL_A, SECRET),
            call_id=uuid.UUID(CALL_A),
        )

    assert response.status_code == 401
    repo.get_call_config.assert_not_awaited()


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


def _livekit_service():
    pytest.importorskip("livekit.api")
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


def test_the_dispatch_carries_the_call_token_and_the_room_does_not():
    from ee.voice.services.types.voice import InboundCallInput

    service = _livekit_service()
    lkapi = _lkapi()

    with (
        patch.object(service, "_create_api", return_value=lkapi),
        patch(ORG_LOOKUP, new_callable=AsyncMock, return_value=ORG),
        _now_at(1_000_000),
    ):
        service.initiate_inbound_call(
            InboundCallInput(
                call_id=CALL_A,
                user_phone_number=PHONE,
                system_prompt="Test.",
                voice_settings={"max_call_duration_in_minutes": 10},
                metadata={"call_token": f"{CALL_TOKEN_PREFIX}from-metadata"},
            )
        )

    dispatch, room = _sent_metadata(lkapi)
    token = dispatch["call_token"]
    with _now_at(1_000_000):
        assert verify_call_token(token) == (CALL_A, ORG)
    payload = signing.loads(
        token[len(CALL_TOKEN_PREFIX) :],
        key=TOKEN_KEY,
        salt=SALT,
    )
    # Ten minutes of call plus the thirty-minute buffer.
    assert payload["exp"] == 1_000_000 + 10 * 60 + 30 * 60
    assert "call_token" not in json.loads(room)
    assert token not in room


def test_the_outbound_dispatch_carries_the_call_token_and_the_room_does_not():
    from ee.voice.services.types.voice import OutboundCallInput

    service = _livekit_service()
    lkapi = _lkapi()
    call = MagicMock()
    call.provider_call_data = {}
    call.asave = AsyncMock(return_value=None)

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
    assert verify_call_token(token) == (CALL_A, ORG)
    assert "call_token" not in json.loads(room)
    assert token not in room
    assert token not in json.dumps(call.provider_call_data)


@pytest.mark.parametrize(
    ("voice_settings", "seconds"),
    [
        ({"max_call_duration_in_minutes": 10}, 10 * 60 + 30 * 60),
        ({"max_call_duration_in_minutes": 100_000}, 4 * 3600 + 30 * 60),
        ({"max_call_duration_in_minutes": 0}, 2 * 3600),
        ({"max_call_duration_in_minutes": "unknown"}, 2 * 3600),
        ({"max_call_duration_in_minutes": ["10"]}, 2 * 3600),
        ({}, 2 * 3600),
        (None, 2 * 3600),
    ],
)
def test_the_call_token_lives_for_the_call_plus_a_buffer(voice_settings, seconds):
    assert call_token_ttl(voice_settings) == seconds
