from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pytest

import simulate.services.phone_telephony as phone_telephony_mod
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.phone_telephony import (
    PHONE_CALL_CAP_EXCEEDED,
    PHONE_DESTINATION_NOT_ALLOWED,
    HostedPhoneRoomCleanupError,
    cleanup_hosted_phone_rooms,
    dial_destination_error,
    platform_phone_telephony,
    refuse_disallowed_destination,
    refuse_excessive_dial_calls,
    uses_platform_phone_telephony,
)


def test_alk_phone_uses_existing_agent_definition_telephony(settings, monkeypatch):
    settings.LIVEKIT_URL = "wss://livekit.example.test"
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret"
    settings.LIVEKIT_OUTBOUND_TRUNK_ID = "ST_existing"
    settings.PSTN_CALLER_NUMBER = "+14155550123"
    monkeypatch.setenv("SIP_OUTBOUND_TRUNK_ID", "ST_legacy")
    monkeypatch.setenv("SIP_OUTBOUND_FROM_NUMBER", "+14155550000")

    assert platform_phone_telephony() == {
        "LIVEKIT_URL": "wss://livekit.example.test",
        "LIVEKIT_API_KEY": "test-key",
        "LIVEKIT_API_SECRET": "test-secret",
        "SIP_OUTBOUND_TRUNK_ID": "ST_existing",
        "SIP_OUTBOUND_FROM_NUMBER": "+14155550123",
    }


def test_alk_phone_preserves_legacy_aliases(settings, monkeypatch):
    settings.LIVEKIT_OUTBOUND_TRUNK_ID = ""
    settings.PSTN_CALLER_NUMBER = ""
    monkeypatch.delenv("LIVEKIT_OUTBOUND_TRUNK_ID", raising=False)
    monkeypatch.delenv("PSTN_CALLER_NUMBER", raising=False)
    monkeypatch.setenv("SIP_OUTBOUND_TRUNK_ID", "ST_legacy")
    monkeypatch.setenv("SIP_OUTBOUND_FROM_NUMBER", "+14155550000")

    values = platform_phone_telephony()
    assert values["SIP_OUTBOUND_TRUNK_ID"] == "ST_legacy"
    assert values["SIP_OUTBOUND_FROM_NUMBER"] == "+14155550000"


@pytest.mark.parametrize(
    ("agent", "expected"),
    [
        (
            {
                "connector": "phone",
                "mode": "connect_only",
                "config": {"phone_number": "+14155550123"},
            },
            True,
        ),
        (
            {
                "connector": "vapi",
                "mode": "connect_only",
                "config": {"phone_number": "+14155550123"},
            },
            True,
        ),
        (
            {
                "connector": "retell",
                "mode": "connect_only",
                "config": {"agent_id": "agent-1"},
            },
            False,
        ),
        (
            {
                "connector": "livekit",
                "mode": "connect_only",
                "config": {"phone_number": "+14155550123"},
            },
            True,
        ),
        (
            {
                "connector": "livekit",
                "mode": "connect_only",
                "config": {"agent_name": "lk-agent"},
            },
            False,
        ),
        ({"connector": "auto", "config": {}}, False),
    ],
)
def test_platform_phone_job_detection(agent, expected):
    assert uses_platform_phone_telephony({"agent": agent}) is expected


def test_cancel_cleanup_deletes_only_execution_rooms_and_verifies(
    settings, monkeypatch
):
    settings.LIVEKIT_URL = "wss://livekit.example.test"
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret"
    execution_id = "execution-1"
    job_id = "12345678-1234-1234-1234-123456789abc"
    active_rooms = {
        f"hosted-{execution_id}-case-a",
        "harness-12345678-a1-case-b-s1-invocation-case-b",
        "hosted-another-execution-case-a",
        "harness-87654321-a1-case-c-s1-invocation-case-c",
    }

    requests_seen = []

    def post(url, *, headers, json, timeout, allow_redirects=True):
        assert allow_redirects is False
        requests_seen.append((url, headers, json, timeout))
        if url.endswith("/DeleteRoom"):
            active_rooms.remove(json["room"])
            payload = {}
        else:
            payload = {"rooms": [{"name": name} for name in sorted(active_rooms)]}
        return SimpleNamespace(
            status_code=200,
            content=b"{}",
            json=lambda: payload,
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr("simulate.services.phone_telephony.requests.post", post)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )
    job = SimpleNamespace(
        payload={
            "agent": {
                "connector": "phone",
                "mode": "connect_only",
                "config": {"phone_number": "+14155550123"},
            }
        },
        id=job_id,
        test_execution_id=execution_id,
    )

    result = cleanup_hosted_phone_rooms(job)

    assert result.matched_rooms == (
        "harness-12345678-a1-case-b-s1-invocation-case-b",
        f"hosted-{execution_id}-case-a",
    )
    assert result.deleted_rooms == result.matched_rooms
    assert active_rooms == {
        "hosted-another-execution-case-a",
        "harness-87654321-a1-case-c-s1-invocation-case-c",
    }
    assert [url.rsplit("/", 1)[-1] for url, *_ in requests_seen] == [
        "ListRooms",
        "DeleteRoom",
        "DeleteRoom",
        "ListRooms",
    ]
    assert all(
        request[0].startswith("https://livekit.example.test/")
        and request[1]["Authorization"].startswith("Bearer ")
        and request[3] == 10
        for request in requests_seen
    )
    grants = [
        jwt.decode(
            request[1]["Authorization"].removeprefix("Bearer "),
            "test-secret",
            algorithms=["HS256"],
        )["video"]
        for request in requests_seen
    ]
    assert grants == [
        {"roomList": True},
        {"roomCreate": True},
        {"roomCreate": True},
        {"roomList": True},
    ]


def test_cancel_cleanup_fails_until_room_absence_is_verified(settings, monkeypatch):
    settings.LIVEKIT_URL = "wss://livekit.example.test"
    settings.LIVEKIT_API_KEY = "test-key"
    settings.LIVEKIT_API_SECRET = "test-secret"
    room_name = "hosted-execution-1-case-a"

    def post(url, *, headers, json, timeout, allow_redirects=True):
        assert allow_redirects is False
        del headers, json, timeout
        if url.endswith("/DeleteRoom"):
            raise RuntimeError("LiveKit temporarily unavailable")
        return SimpleNamespace(
            status_code=200,
            content=b"{}",
            json=lambda: {"rooms": [{"name": room_name}]},
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr("simulate.services.phone_telephony.requests.post", post)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.socket.getaddrinfo",
        lambda host, port, *a, **kw: [(2, 1, 6, "", ("93.184.216.34", port or 443))],
    )
    job = SimpleNamespace(
        payload={"agent": {"connector": "phone", "config": {}}},
        id="12345678-1234-1234-1234-123456789abc",
        test_execution_id="execution-1",
    )

    with pytest.raises(HostedPhoneRoomCleanupError, match="rooms still active"):
        cleanup_hosted_phone_rooms(job)


def test_dial_destination_policy_unset_allows_all_and_logs_warning_once(
    settings, monkeypatch
):
    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = []
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = []
    phone_telephony_mod._warn_unset_dial_policy_once.cache_clear()
    warnings: list[str] = []
    monkeypatch.setattr(
        phone_telephony_mod.logger,
        "warning",
        lambda event, **kwargs: warnings.append(event),
    )
    assert dial_destination_error("+88123456789") is None
    assert dial_destination_error("+88123456789") is None
    assert warnings == ["outbound_dial_destination_policy_unset"]
    phone_telephony_mod._warn_unset_dial_policy_once.cache_clear()


@pytest.mark.parametrize(
    ("allowed", "blocked", "number", "expect_allowed"),
    [
        (["+1", "+44", "+91"], ["+1900", "+1876"], "+14155551234", True),
        (["+1", "+44", "+91"], ["+1900", "+1876"], "+447911123456", True),
        (["+1", "+44", "+91"], ["+1900", "+1876"], "+919123456789", True),
        (["+1", "+44", "+91"], ["+1900", "+1876"], "+33123456789", False),
        (["+1", "+44", "+91"], ["+1900", "+1876"], "+88123456789", False),
        (["+1", "+44", "+91"], ["+1900", "+1876"], "+19005551234", False),
        (["+1", "+44", "+91"], ["+1900", "+1876"], "+18765551234", False),
        # Tie-breaking: blocked wins when prefix lengths are equal.
        (["+1900"], ["+1900"], "+19005551234", False),
        # Longest matching prefix wins when allow is more specific than block.
        (["+1876555"], ["+1876"], "+18765551234", True),
        (["+1876555"], ["+1876"], "+18769991234", False),
        # Blocklist-only mode allows unlisted countries and blocks listed ranges.
        ([], ["+1900", "+881"], "+447911123456", True),
        ([], ["+1900", "+881"], "+19005551234", False),
        # Comma-separated strings and whitespace are normalized cleanly.
        ("+1, +44 ", " +1876 ", "+14155551234", True),
        ("+1, +44 ", " +1876 ", "+18765551234", False),
        # Formatted blocklist entries (+1 900, +1-900, 001900) still block cleanly.
        (["+1"], ["+1 900"], "+19005551234", False),
        (["+1"], ["+1-900"], "+19005551234", False),
        (["+1"], ["001900"], "+19005551234", False),
    ],
)
def test_dial_destination_policy_prefix_rules(
    settings, allowed, blocked, number, expect_allowed
):
    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = allowed
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = blocked
    error = dial_destination_error(number)
    if expect_allowed:
        assert error is None
    else:
        assert error is not None


@pytest.mark.parametrize("connector", ["phone", "vapi", "retell", "livekit"])
def test_refuse_disallowed_destination_blocks_all_phone_lanes(settings, connector):
    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1876"]

    payload = {
        "agent": {
            "connector": connector,
            "mode": "connect_only",
            "config": {"phone_number": "+18765551234"},
        }
    }
    with pytest.raises(HostedHarnessError) as excinfo:
        refuse_disallowed_destination(payload)
    assert excinfo.value.code == PHONE_DESTINATION_NOT_ALLOWED
    assert excinfo.value.status_code == 422
    assert excinfo.value.retryable is False


def test_refuse_disallowed_destination_ignores_non_dialing_jobs(settings):
    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1876"]
    for payload in (
        {"agent": {"connector": "retell_chat", "mode": "connect_only", "config": {}}},
        {
            "agent": {
                "connector": "livekit",
                "mode": "connect_only",
                "config": {"agent_name": "lk-agent"},
            }
        },
        {
            "agent": {
                "connector": "vapi",
                "mode": "connect_only",
                "config": {"assistant_id": "asst-1"},
            }
        },
    ):
        refuse_disallowed_destination(payload)


def test_refuse_excessive_dial_calls_enforces_optional_cap(settings):
    phone_payload = {
        "agent": {
            "connector": "phone",
            "mode": "connect_only",
            "config": {"phone_number": "+14155551234"},
        },
        "scenario_count": 5,
        "metadata": {"trials": 3},
    }
    # Unset cap allows any count.
    settings.PLATFORM_DIAL_MAX_CALLS_PER_RUN = None
    refuse_excessive_dial_calls(phone_payload)

    # Cap >= scenarios * trials passes.
    settings.PLATFORM_DIAL_MAX_CALLS_PER_RUN = 15
    refuse_excessive_dial_calls(phone_payload)

    # Cap < scenarios * trials refuses with distinct code.
    settings.PLATFORM_DIAL_MAX_CALLS_PER_RUN = 10
    with pytest.raises(HostedHarnessError) as excinfo:
        refuse_excessive_dial_calls(phone_payload)
    assert excinfo.value.code == PHONE_CALL_CAP_EXCEEDED
    assert excinfo.value.status_code == 422
    assert excinfo.value.retryable is False

    # Manifest length takes precedence for selected runs (already includes trials).
    run_payload = {
        **phone_payload,
        "scenario_count": 12,
        "metadata": {
            "trials": 3,
            "execution_manifest": [{"execution_key": str(i)} for i in range(12)],
        },
    }
    with pytest.raises(HostedHarnessError) as run_exc:
        refuse_excessive_dial_calls(run_payload)
    assert run_exc.value.code == PHONE_CALL_CAP_EXCEEDED
    assert "12 outbound calls" in run_exc.value.message

    # Non-dialing job is unaffected.
    chat_payload = {
        "agent": {"connector": "retell_chat", "mode": "connect_only", "config": {}},
        "scenario_count": 500,
        "metadata": {"trials": 10},
    }
    refuse_excessive_dial_calls(chat_payload)


@pytest.mark.django_db(transaction=True)
def test_ee_voice_prepare_call_enforces_dial_destination_policy(
    settings, organization, workspace
):
    import asyncio

    voice_small = pytest.importorskip("ee.voice.temporal.activities.voice_small")
    from simulate.models import (
        AgentDefinition,
        AgentVersion,
        CallExecution,
        RunTest,
        Scenarios,
        TestExecution,
    )
    from simulate.temporal.types.activities import PrepareCallInput

    agent = AgentDefinition.objects.create(
        agent_name="Classic Phone Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        contact_number="+18765551234",
        inbound=True,
        description="Classic voice agent",
        provider="vapi",
        organization=organization,
        workspace=workspace,
        languages=["en"],
    )
    version = AgentVersion.objects.create(
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
        version_number=1,
        version_name="v1",
        configuration_snapshot={
            "provider": "vapi",
            "contact_number": "1-900-555-1234",
        },
    )
    scenario = Scenarios.objects.create(
        name="Classic Dial Scenario",
        description="Dial policy scenario",
        source="manual",
        scenario_type=Scenarios.ScenarioTypes.SCRIPT,
        organization=organization,
        workspace=workspace,
        agent_definition=agent,
    )
    run_test = RunTest.objects.create(
        name="Classic Dial Policy Test",
        agent_definition=agent,
        organization=organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        agent_definition=agent,
        status=TestExecution.ExecutionStatus.PENDING,
        total_scenarios=1,
        total_calls=1,
    )
    call = CallExecution.objects.create(
        test_execution=execution,
        scenario=scenario,
        agent_version=version,
        phone_number="+19005551234",
        status=CallExecution.CallStatus.PENDING,
        call_metadata={"call_direction": "inbound"},
    )

    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1900", "+1876"]

    with (
        patch("temporalio.activity.info"),
        patch(
            "simulate.services.agent_definition.resolve_api_key_for_version",
            return_value=None,
        ),
    ):
        refused = asyncio.run(
            voice_small.prepare_call(
                PrepareCallInput(call_id=str(call.id), workspace_id=str(workspace.id))
            )
        )

    assert refused.error is not None
    assert "blocked" in refused.error.lower()

    # Allowed destination passes the policy check cleanly.
    version.configuration_snapshot = {
        "provider": "vapi",
        "contact_number": "+14155551234",
    }
    version.save(update_fields=["configuration_snapshot"])

    with (
        patch("temporalio.activity.info"),
        patch(
            "simulate.services.agent_definition.resolve_api_key_for_version",
            return_value=None,
        ),
    ):
        allowed = asyncio.run(
            voice_small.prepare_call(
                PrepareCallInput(call_id=str(call.id), workspace_id=str(workspace.id))
            )
        )

    assert allowed.error is None
    assert allowed.to_number == "+14155551234"
