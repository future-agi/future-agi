from types import SimpleNamespace

import pytest

from simulate.serializers.harness_job import (
    HarnessAgentSerializer,
    HarnessJobCreateSerializer,
    HarnessPreflightSerializer,
)
from simulate.services.harness_provider import _validate_phone_connectivity
from simulate.services.hosted_harness import _target_agent_prompt
from simulate.services.phone_telephony import platform_phone_telephony


@pytest.mark.parametrize(
    "connector,target_key,alias",
    [
        ("vapi", "assistant_id", "VAPI_API_KEY"),
        ("retell", "agent_id", "RETELL_API_KEY"),
    ],
)
@pytest.mark.parametrize("fetch", [False, True])
def test_provider_telephony_allows_fetch_or_prompt_without_source(
    connector, target_key, alias, fetch
):
    config = {"phone_number": "+14155551234"}
    refs = {}
    if fetch:
        config[target_key] = "existing-agent"
        refs[alias] = {
            "manager": "platform-vault",
            "key": "test-ref",
            "purpose": "target_provider",
        }
    else:
        config["target_system_prompt"] = "You book rides."
    serializer = HarnessJobCreateSerializer(
        data={
            "schema_version": "futureagi.harness-job.v1",
            "agent": {
                "connector": connector,
                "mode": "connect_only",
                "config": config,
                "secret_refs": refs,
            },
            "scenario_count": 1,
            "artifacts": {"level": "full"},
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["agent"]["connector"] == (
        connector if fetch else "phone"
    )
    assert serializer.validated_data["source"]["kind"] == "provider"


@pytest.mark.parametrize(
    "connector,target_key", [("vapi", "assistant_id"), ("retell", "agent_id")]
)
@pytest.mark.parametrize(
    "extra,mode",
    [
        ({}, "connect_only"),
        ({"phone_number": "invalid", "target_system_prompt": "prompt"}, "connect_only"),
        ({"sip_trunk_id": "customer-trunk"}, "connect_only"),
        ({}, "provider_import"),
        ({"target_id": "agent"}, "connect_only"),
    ],
)
def test_provider_telephony_rejects_invalid_inputs(connector, target_key, extra, mode):
    config = {"phone_number": "+14155551234", **extra}
    if "target_id" in config:
        config[target_key] = config.pop("target_id")
    serializer = HarnessAgentSerializer(
        data={"connector": connector, "mode": mode, "config": config}
    )
    assert not serializer.is_valid()


def test_vapi_connect_only_accepts_existing_assistant_id():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "vapi",
            "mode": "connect_only",
            "config": {"assistant_id": "assistant-123"},
            "secret_refs": {},
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["mode"] == "connect_only"


def test_phone_connect_only_accepts_number_and_prompt_without_provider_key():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "phone",
            "mode": "connect_only",
            "config": {
                "phone_number": "+14155551234",
                "target_system_prompt": "You help callers book appointments.",
            },
            "secret_refs": {},
        }
    )
    assert serializer.is_valid(), serializer.errors


def test_voice_call_behavior_accepts_only_boolean_values():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "livekit",
            "config": {"inbound": False, "target_speaks_first": True},
        }
    )
    assert serializer.is_valid(), serializer.errors

    for name in ("inbound", "target_speaks_first"):
        serializer = HarnessAgentSerializer(
            data={"connector": "livekit", "config": {name: "false"}}
        )
        assert not serializer.is_valid()
        assert "config" in serializer.errors


def test_phone_connect_only_rejects_invalid_number_or_missing_prompt():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "phone",
            "mode": "connect_only",
            "config": {"phone_number": "5551234"},
        }
    )
    assert not serializer.is_valid()


@pytest.mark.parametrize(
    "overrides,code",
    [
        ({"phone_number": "+01234567"}, "phone_number_invalid"),
        ({"SiP_trunk": ""}, "phone_dialer_config_invalid"),
        ({"LIVEKIT_url": ""}, "phone_dialer_config_invalid"),
        ({"target_system_prompt": " "}, "agent_prompt_missing"),
        ({"target_system_prompt": "p" * 65_537}, "agent_prompt_too_long"),
    ],
)
def test_phone_version_contract_refuses_invalid_settings(overrides, code):
    from simulate.services.connected_agent_config import (
        ConnectionFieldError,
        validate_connection,
    )

    config = {"phone_number": "+14155551234", "target_system_prompt": "p" * 65_536}
    validate_connection("phone", config)
    with pytest.raises(ConnectionFieldError) as error:
        validate_connection("phone", {**config, **overrides})
    assert error.value.code == code


def test_phone_connect_only_rejects_customer_caller_id_override():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "phone",
            "mode": "connect_only",
            "config": {
                "phone_number": "+14155551234",
                "target_system_prompt": "You help callers book appointments.",
                "sip_outbound_from_number": "+14155559999",
            },
        }
    )
    assert not serializer.is_valid()


def test_phone_connect_only_needs_no_repository_or_customer_secret():
    serializer = HarnessJobCreateSerializer(
        data={
            "schema_version": "futureagi.harness-job.v1",
            "agent": {
                "connector": "phone",
                "mode": "connect_only",
                "config": {
                    "phone_number": "+14155551234",
                    "target_system_prompt": "You help callers book appointments.",
                },
                "secret_refs": {},
            },
            "scenario_count": 1,
            "artifacts": {"level": "full"},
        }
    )
    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["source"]["kind"] == "provider"


@pytest.mark.parametrize("connector", ["phone", "vapi", "retell"])
def test_phone_reuses_agent_definition_telephony(monkeypatch, connector):
    monkeypatch.setenv("LIVEKIT_URL", "wss://livekit.example.com")
    monkeypatch.setenv("LIVEKIT_API_KEY", "test-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "test-secret")
    monkeypatch.setenv("LIVEKIT_OUTBOUND_TRUNK_ID", "ST_existing-outbound")
    monkeypatch.setenv("PSTN_CALLER_NUMBER", "+14155550123")
    # The older generic SIP setting may refer to an inbound trunk. The agent
    # definition's known-good outbound trunk must take precedence.
    monkeypatch.setenv("SIP_OUTBOUND_TRUNK_ID", "ST_other-direction")
    values = platform_phone_telephony()
    assert values["SIP_OUTBOUND_TRUNK_ID"] == "ST_existing-outbound"
    assert values["SIP_OUTBOUND_FROM_NUMBER"] == "+14155550123"
    _validate_phone_connectivity(
        {
            "agent": {
                "connector": connector,
                "mode": "connect_only",
                "config": {"phone_number": "+14155551234"},
            }
        }
    )


def test_retell_environment_backed_accepts_repository_lifecycle():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "retell",
            "mode": "environment_backed",
            "config": {"lifecycle_manifest": "config/alk.yaml"},
            "secret_refs": {},
        }
    )
    assert serializer.is_valid(), serializer.errors


def test_retell_chat_connect_only_accepts_agent_and_dynamic_variables():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "retell_chat",
            "mode": "connect_only",
            "config": {
                "agent_id": "chat-agent-123",
                "dynamic_variables": {"customer_name": "Jane", "balance": 124},
            },
            "secret_refs": {},
        }
    )
    assert serializer.is_valid(), serializer.errors


def test_retell_chat_rejects_environment_backed_mode():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "retell_chat",
            "mode": "environment_backed",
            "config": {},
            "secret_refs": {},
        }
    )
    assert not serializer.is_valid()
    assert "mode" in serializer.errors


def test_environment_backed_rejects_existing_target_id():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "vapi",
            "mode": "environment_backed",
            "config": {"assistant_id": "production-agent"},
            "secret_refs": {},
        }
    )
    assert not serializer.is_valid()
    assert "config" in serializer.errors


def test_vapi_provider_import_accepts_source_id_and_safe_routes():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "vapi",
            "mode": "provider_import",
            "config": {
                "assistant_id": "assistant-123",
                "event_path": "/provider/events",
                "tool_path": "/provider/tools",
            },
            "secret_refs": {},
        }
    )
    assert serializer.is_valid(), serializer.errors


def test_retell_provider_import_requires_source_id():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "retell",
            "mode": "provider_import",
            "config": {},
            "secret_refs": {},
        }
    )
    assert not serializer.is_valid()
    assert "config" in serializer.errors


def test_provider_import_rejects_route_traversal():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "vapi",
            "mode": "provider_import",
            "config": {
                "assistant_id": "assistant-123",
                "tool_path": "/provider/../admin",
            },
            "secret_refs": {},
        }
    )
    assert not serializer.is_valid()
    assert "config" in serializer.errors


LIVEKIT_TARGET_REFS = {
    alias: {
        "manager": "platform-vault",
        "key": f"ref-{alias}",
        "purpose": "target_provider",
    }
    for alias in ("LIVEKIT_API_KEY", "LIVEKIT_API_SECRET")
}


def _livekit_job(config=None, mode="connect_only", refs=None):
    return HarnessJobCreateSerializer(
        data={
            "schema_version": "futureagi.harness-job.v1",
            "agent": {
                "connector": "livekit",
                "mode": mode,
                "config": {
                    "agent_name": "returns-agent",
                    "livekit_url": "wss://demo.livekit.cloud",
                    "target_system_prompt": "You handle returns.",
                    **(config or {}),
                },
                "secret_refs": LIVEKIT_TARGET_REFS if refs is None else refs,
            },
            "scenario_count": 1,
            "artifacts": {"level": "full"},
        }
    )


def test_livekit_connect_only_accepts_agent_name_and_prompt_without_source():
    serializer = _livekit_job()

    assert serializer.is_valid(), serializer.errors
    agent = serializer.validated_data["agent"]
    assert agent["connector"] == "livekit"
    assert agent["mode"] == "connect_only"
    assert serializer.validated_data["source"]["kind"] == "provider"


@pytest.mark.parametrize(
    "config,mode,message",
    [
        ({"agent_name": " "}, "connect_only", "agent_name is required"),
        (
            {"target_system_prompt": ""},
            "connect_only",
            "target_system_prompt is required",
        ),
        (
            {"target_system_prompt": "x" * 65537},
            "connect_only",
            "target_system_prompt is required",
        ),
        ({}, "provider_import", "LiveKit targets support connect_only only"),
        ({}, "environment_backed", "LiveKit targets support connect_only only"),
    ],
)
def test_livekit_hosted_target_rejects_incomplete_or_unsupported_input(
    config, mode, message
):
    serializer = _livekit_job(config=config, mode=mode)

    assert not serializer.is_valid()
    assert message in str(serializer.errors)


def test_livekit_hosted_target_requires_the_full_credential_family():
    serializer = _livekit_job(
        refs={"LIVEKIT_API_KEY": LIVEKIT_TARGET_REFS["LIVEKIT_API_KEY"]}
    )

    assert not serializer.is_valid()
    assert "LIVEKIT_API_SECRET" in str(serializer.errors)


def test_livekit_without_a_mode_still_needs_source_code():
    serializer = _livekit_job(mode=None)

    assert not serializer.is_valid()
    assert "hosted agent ID or phone number" in str(serializer.errors)


def _livekit_phone_job(config=None, mode="connect_only", refs=None):
    return HarnessJobCreateSerializer(
        data={
            "schema_version": "futureagi.harness-job.v1",
            "agent": {
                "connector": "livekit",
                "mode": mode,
                "config": {
                    "phone_number": "+14155551234",
                    "target_system_prompt": "You handle returns.",
                    **(config or {}),
                },
                "secret_refs": refs or {},
            },
            "scenario_count": 1,
            "artifacts": {"level": "full"},
        }
    )


def test_livekit_agent_with_a_phone_number_runs_as_a_phone_target():
    serializer = _livekit_phone_job(config={"target_speaks_first": True})

    assert serializer.is_valid(), serializer.errors
    agent = serializer.validated_data["agent"]
    assert agent["connector"] == "phone"
    assert agent["mode"] == "connect_only"
    assert agent["config"] == {
        "phone_number": "+14155551234",
        "target_system_prompt": "You handle returns.",
        "target_speaks_first": True,
    }
    assert agent["secret_refs"] == {}
    assert serializer.validated_data["source"]["kind"] == "provider"


@pytest.mark.parametrize(
    "config,mode,refs,message",
    [
        (
            {"agent_name": "returns-agent"},
            "connect_only",
            None,
            "needs only phone_number and target_system_prompt",
        ),
        (
            {},
            "connect_only",
            LIVEKIT_TARGET_REFS,
            "needs only phone_number and target_system_prompt",
        ),
        (
            {"livekit_url": "wss://demo.livekit.cloud"},
            "connect_only",
            None,
            "platform-owned",
        ),
        ({"phone_number": "5551234"}, "connect_only", None, "E.164"),
        ({"target_system_prompt": ""}, "connect_only", None, "is required"),
        ({}, "provider_import", None, "LiveKit targets support connect_only only"),
        ({}, None, None, "LiveKit targets support connect_only only"),
    ],
)
def test_livekit_agent_with_a_phone_number_rejects_webrtc_inputs(
    config, mode, refs, message
):
    serializer = _livekit_phone_job(config=config, mode=mode, refs=refs)

    assert not serializer.is_valid()
    assert message in str(serializer.errors)


def _authored_job(connector, config):
    return SimpleNamespace(
        payload={"agent": {"connector": connector, "config": config}},
        stage_outputs=[
            {"kind": "contract", "data": {"system_prompt_excerpt": "Excerpt."}}
        ],
    )


@pytest.mark.parametrize("connector", ["phone", "livekit"])
def test_pasted_prompt_wins_over_the_authored_excerpt(connector):
    job = _authored_job(connector, {"target_system_prompt": " Full pasted prompt. "})

    assert _target_agent_prompt(job, {"agent_prompt": "Guest excerpt."}) == (
        "Full pasted prompt."
    )


def test_livekit_built_from_source_keeps_the_authored_prompt():
    job = _authored_job("livekit", {})

    assert _target_agent_prompt(job, {}) == "Excerpt."


ROUTING_CREDENTIALS = {
    "LIVEKIT_URL": "wss://demo.livekit.cloud",
    "LIVEKIT_API_KEY": "APIdemo",
    "LIVEKIT_API_SECRET": "s" * 32,
    "LIVEKIT_AGENT_NAME": "returns-agent",
}


def _livekit_phone_request(serializer_class):
    return serializer_class(
        data={
            "schema_version": "futureagi.harness-job.v1",
            "agent": {
                "connector": "livekit",
                "mode": "connect_only",
                "config": {
                    "phone_number": "+14155551234",
                    "target_system_prompt": "You handle returns.",
                },
            },
            "credential_values": ROUTING_CREDENTIALS,
            "scenario_count": 1,
            "artifacts": {"level": "full"},
        }
    )


def test_preflight_takes_livekit_routing_values_for_a_phone_target_without_keeping_them():
    serializer = _livekit_phone_request(HarnessPreflightSerializer)

    assert serializer.is_valid(), serializer.errors
    agent = serializer.validated_data["agent"]
    assert agent["connector"] == "phone"
    assert agent["secret_refs"] == {}
    assert serializer.validated_data["credential_values"] == ROUTING_CREDENTIALS


def test_build_refuses_livekit_routing_values_for_a_phone_target():
    serializer = _livekit_phone_request(HarnessJobCreateSerializer)

    assert not serializer.is_valid()
    assert list(serializer.errors["agent"]) == ["secret_refs"]
    assert "needs only phone_number and target_system_prompt" in str(
        serializer.errors["agent"]["secret_refs"]
    )


@pytest.mark.parametrize(
    ("connector", "target_key", "key_alias"),
    [
        ("vapi", "assistant_id", "VAPI_API_KEY"),
        ("retell", "agent_id", "RETELL_API_KEY"),
        ("retell_chat", "agent_id", "RETELL_API_KEY"),
    ],
)
@pytest.mark.parametrize("source", [None, {"kind": "provider", "visibility": "public"}])
@pytest.mark.parametrize(
    "serializer_class", [HarnessJobCreateSerializer, HarnessPreflightSerializer]
)
def test_standalone_provider_import_requires_repository_source(
    connector, target_key, key_alias, source, serializer_class
):
    data = {
        "schema_version": "futureagi.harness-job.v1",
        "agent": {
            "connector": connector,
            "mode": "provider_import",
            "config": {target_key: "target-123"},
            "secret_refs": {
                key_alias: {
                    "manager": "platform-vault",
                    "key": "ref-key",
                    "purpose": "target_provider",
                }
            },
        },
        "scenario_count": 1,
        "artifacts": {"level": "full"},
    }
    if source is not None:
        data["source"] = source

    serializer = serializer_class(data=data)
    assert not serializer.is_valid()
    assert "provider_import requires a repository source" in str(
        serializer.errors["source"]
    )


@pytest.mark.parametrize(
    ("connector", "target_key", "key_alias"),
    [
        ("vapi", "assistant_id", "VAPI_API_KEY"),
        ("retell", "agent_id", "RETELL_API_KEY"),
        ("retell_chat", "agent_id", "RETELL_API_KEY"),
    ],
)
def test_standalone_provider_import_with_github_source_is_valid(
    connector, target_key, key_alias
):
    serializer = HarnessJobCreateSerializer(
        data={
            "schema_version": "futureagi.harness-job.v1",
            "source": {
                "kind": "github",
                "repository": "acme/webhooks",
                "ref": "main",
                "visibility": "public",
            },
            "agent": {
                "connector": connector,
                "mode": "provider_import",
                "config": {
                    target_key: "target-123",
                    "tool_path": "/provider/tools",
                    "event_path": "/provider/events",
                    "public_capability": "tools_api",
                },
                "secret_refs": {
                    key_alias: {
                        "manager": "platform-vault",
                        "key": "ref-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "artifacts": {"level": "full"},
        }
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["source"]["kind"] == "github"
    assert serializer.validated_data["agent"]["mode"] == "provider_import"


@pytest.mark.parametrize("context", [{"composition": True}, {"adaptation": True}])
def test_release_provider_import_allows_omitted_source(context):
    serializer = HarnessJobCreateSerializer(
        data={
            "schema_version": "futureagi.harness-job.v1",
            "agent": {
                "connector": "retell_chat",
                "mode": "provider_import",
                "config": {"agent_id": "chat-123"},
                "secret_refs": {
                    "RETELL_API_KEY": {
                        "manager": "platform-vault",
                        "key": "ref-key",
                        "purpose": "target_provider",
                    }
                },
            },
            "scenario_count": 1,
            "artifacts": {"level": "full"},
        },
        context=context,
    )

    assert serializer.is_valid(), serializer.errors
    assert serializer.validated_data["source"] == {
        "kind": "provider",
        "visibility": "public",
    }


def test_provider_import_rejects_invalid_public_capability():
    serializer = HarnessAgentSerializer(
        data={
            "connector": "vapi",
            "mode": "provider_import",
            "config": {
                "assistant_id": "assistant-123",
                "public_capability": "Tools-API!",
            },
            "secret_refs": {},
        }
    )

    assert not serializer.is_valid()
    assert "public_capability" in str(serializer.errors["config"])


@pytest.mark.parametrize(
    ("connector", "key_alias"),
    [("vapi", "VAPI_API_KEY"), ("retell", "RETELL_API_KEY")],
)
def test_environment_backed_requires_repository_and_accepts_github_source(
    connector, key_alias
):
    base = {
        "schema_version": "futureagi.harness-job.v1",
        "agent": {
            "connector": connector,
            "mode": "environment_backed",
            "config": {"lifecycle_manifest": "alk.yaml"},
            "secret_refs": {
                key_alias: {
                    "manager": "platform-vault",
                    "key": "ref-key",
                    "purpose": "target_provider",
                }
            },
        },
        "scenario_count": 1,
        "artifacts": {"level": "full"},
    }
    without_source = HarnessJobCreateSerializer(data=base)
    assert not without_source.is_valid()
    assert "source" in without_source.errors

    with_repo = HarnessJobCreateSerializer(
        data={
            **base,
            "source": {
                "kind": "github",
                "repository": "acme/agent-repo",
                "visibility": "public",
            },
        }
    )
    assert with_repo.is_valid(), with_repo.errors
    assert with_repo.validated_data["source"]["kind"] == "github"
    assert with_repo.validated_data["agent"]["mode"] == "environment_backed"


@pytest.mark.parametrize("connector", ["phone", "vapi", "retell"])
@pytest.mark.parametrize(
    "phone_number",
    ["+447911123456", "+19005551234", "+18765551234"],
    ids=["unsupported_country", "blocked_premium_1900", "blocked_nanp_1876"],
)
def test_validate_phone_connectivity_refuses_disallowed_destinations(
    settings, monkeypatch, connector, phone_number
):
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.phone_telephony import PHONE_DESTINATION_NOT_ALLOWED

    monkeypatch.setenv("LIVEKIT_URL", "wss://livekit.example.com")
    monkeypatch.setenv("LIVEKIT_API_KEY", "test-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "test-secret")
    monkeypatch.setenv("LIVEKIT_OUTBOUND_TRUNK_ID", "ST_existing-outbound")
    monkeypatch.setenv("PSTN_CALLER_NUMBER", "+14155550123")
    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1900", "+1876"]

    with pytest.raises(HostedHarnessError) as excinfo:
        _validate_phone_connectivity(
            {
                "agent": {
                    "connector": connector,
                    "mode": "connect_only",
                    "config": {"phone_number": phone_number},
                },
                "scenario_count": 1,
            }
        )
    assert excinfo.value.code == PHONE_DESTINATION_NOT_ALLOWED
    assert excinfo.value.status_code == 422
    assert excinfo.value.retryable is False


@pytest.mark.parametrize("connector", ["phone", "vapi", "retell"])
def test_validate_phone_connectivity_allows_in_policy_number_and_enforces_call_cap(
    settings, monkeypatch, connector
):
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.phone_telephony import PHONE_CALL_CAP_EXCEEDED

    monkeypatch.setenv("LIVEKIT_URL", "wss://livekit.example.com")
    monkeypatch.setenv("LIVEKIT_API_KEY", "test-key")
    monkeypatch.setenv("LIVEKIT_API_SECRET", "test-secret")
    monkeypatch.setenv("LIVEKIT_OUTBOUND_TRUNK_ID", "ST_existing-outbound")
    monkeypatch.setenv("PSTN_CALLER_NUMBER", "+14155550123")
    settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
    settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1900", "+1876"]
    settings.PLATFORM_DIAL_MAX_CALLS_PER_RUN = 10

    _validate_phone_connectivity(
        {
            "agent": {
                "connector": connector,
                "mode": "connect_only",
                "config": {"phone_number": "+14155551234"},
            },
            "scenario_count": 5,
            "metadata": {"trials": 2},
        }
    )

    with pytest.raises(HostedHarnessError) as excinfo:
        _validate_phone_connectivity(
            {
                "agent": {
                    "connector": connector,
                    "mode": "connect_only",
                    "config": {"phone_number": "+14155551234"},
                },
                "scenario_count": 5,
                "metadata": {"trials": 3},
            }
        )
    assert excinfo.value.code == PHONE_CALL_CAP_EXCEEDED
    assert excinfo.value.status_code == 422


@pytest.mark.django_db
class TestCreateAndPreflightDialPolicyRealConnectivity:
    """Exercise creation and preflight with the REAL _validate_phone_connectivity()."""

    @pytest.fixture
    def real_phone_gates(self, settings, monkeypatch):
        from contextlib import ExitStack
        from unittest.mock import patch

        monkeypatch.setenv("LIVEKIT_URL", "wss://livekit.example.com")
        monkeypatch.setenv("LIVEKIT_API_KEY", "test-key")
        monkeypatch.setenv("LIVEKIT_API_SECRET", "test-secret")
        monkeypatch.setenv("LIVEKIT_OUTBOUND_TRUNK_ID", "ST_existing-outbound")
        monkeypatch.setenv("PSTN_CALLER_NUMBER", "+14155550123")
        settings.PLATFORM_DIAL_ALLOWED_PREFIXES = ["+1"]
        settings.PLATFORM_DIAL_BLOCKED_PREFIXES = ["+1900", "+1876"]

        with ExitStack() as stack:
            stack.enter_context(
                patch(
                    "simulate.services.harness_provider._validate_known_hosted_egress"
                )
            )
            stack.enter_context(
                patch(
                    "simulate.services.harness_agent_changes.validate_github_source",
                    return_value=None,
                )
            )
            stack.enter_context(
                patch(
                    "simulate.services.hosted_harness_gateway.platform_dialer_status",
                    return_value={"available": True, "missing": []},
                )
            )
            stack.enter_context(
                patch("simulate.services.harness_usage.require_harness_run_usage")
            )
            stack.enter_context(
                patch(
                    "simulate.services.harness_usage.require_harness_source_call_usage"
                )
            )
            stack.enter_context(
                patch("simulate.temporal.client.start_hosted_harness_gateway_workflow")
            )
            stack.enter_context(
                patch(
                    "simulate.services.harness_provider._preflight_source_connectors",
                    return_value=([], [], 3),
                )
            )
            stack.enter_context(
                patch(
                    "simulate.services.harness_provider._preflight_credential_probe",
                    return_value=[],
                )
            )
            yield

    @staticmethod
    def _phone_body(phone_number, *, connector="phone", scenario_count=1):
        if connector == "phone":
            return {
                "schema_version": "futureagi.harness-job.v1",
                "agent": {
                    "connector": "phone",
                    "mode": "connect_only",
                    "config": {
                        "phone_number": phone_number,
                        "target_system_prompt": "You help callers.",
                    },
                    "secret_refs": {},
                },
                "scenario_count": scenario_count,
                "artifacts": {"level": "full"},
            }
        return {
            "schema_version": "futureagi.harness-job.v1",
            "agent": {
                "connector": "vapi",
                "mode": "connect_only",
                "config": {
                    "assistant_id": "asst-1",
                    "phone_number": phone_number,
                },
            },
            "credential_values": {"VAPI_API_KEY": "val-vapi-1"},
            "scenario_count": scenario_count,
            "artifacts": {"level": "full"},
        }

    @pytest.mark.parametrize(
        "endpoint",
        ["/simulate/api/harness-jobs/", "/simulate/api/harness-jobs/preflight/"],
    )
    @pytest.mark.parametrize("connector", ["phone", "vapi"])
    @pytest.mark.parametrize(
        "phone_number",
        ["+447911123456", "+18765551234", "+19005551234"],
        ids=["unsupported_country", "blocked_1876", "blocked_1900"],
    )
    def test_create_and_preflight_refuse_disallowed_number_with_distinct_code(
        self,
        auth_client,
        workspace,
        real_phone_gates,
        endpoint,
        connector,
        phone_number,
    ):
        from simulate.services.phone_telephony import PHONE_DESTINATION_NOT_ALLOWED

        headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
        if endpoint.endswith("/harness-jobs/"):
            headers["HTTP_IDEMPOTENCY_KEY"] = f"dial-{connector}-{phone_number}"
        response = auth_client.post(
            endpoint,
            self._phone_body(phone_number, connector=connector),
            format="json",
            **headers,
        )
        assert response.status_code == 422, response.content
        body = response.json()
        assert body["error"] == PHONE_DESTINATION_NOT_ALLOWED
        assert body["retryable"] is False

    @pytest.mark.parametrize(
        "endpoint",
        ["/simulate/api/harness-jobs/", "/simulate/api/harness-jobs/preflight/"],
    )
    def test_create_and_preflight_allow_in_policy_phone_and_non_dialing_jobs(
        self, auth_client, workspace, real_phone_gates, endpoint
    ):
        headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
        if endpoint.endswith("/harness-jobs/"):
            headers["HTTP_IDEMPOTENCY_KEY"] = f"dial-ok-{endpoint}"
        response = auth_client.post(
            endpoint,
            self._phone_body("+14155551234", connector="phone"),
            format="json",
            **headers,
        )
        assert response.status_code in (200, 201, 202), response.content

        # Non-dialing retell_chat job is unaffected by restrictive dial policy.
        chat_headers = {"HTTP_X_WORKSPACE_ID": str(workspace.id)}
        if endpoint.endswith("/harness-jobs/"):
            chat_headers["HTTP_IDEMPOTENCY_KEY"] = f"chat-ok-{endpoint}"
        chat_response = auth_client.post(
            endpoint,
            {
                "schema_version": "futureagi.harness-job.v1",
                "agent": {
                    "connector": "retell_chat",
                    "mode": "connect_only",
                    "config": {"agent_id": "agent-1"},
                },
                "credential_values": {"RETELL_API_KEY": "val-retell-1"},
                "scenario_count": 1,
                "artifacts": {"level": "full"},
            },
            format="json",
            **chat_headers,
        )
        assert chat_response.status_code in (200, 201, 202), chat_response.content

    def test_create_refuses_phone_job_exceeding_max_calls_per_run(
        self, auth_client, workspace, real_phone_gates, settings
    ):
        from simulate.services.phone_telephony import PHONE_CALL_CAP_EXCEEDED

        settings.PLATFORM_DIAL_MAX_CALLS_PER_RUN = 5
        response = auth_client.post(
            "/simulate/api/harness-jobs/",
            self._phone_body("+14155551234", connector="phone", scenario_count=6),
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
            HTTP_IDEMPOTENCY_KEY="dial-cap-exceeded",
        )
        assert response.status_code == 422, response.content
        assert response.json()["error"] == PHONE_CALL_CAP_EXCEEDED
