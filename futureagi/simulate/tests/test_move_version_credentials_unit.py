"""Unit tests for move_version credential validation and deferred promotion.

These tests run without a database to exercise the live probe wiring,
validation gates, lock-free probing, and deferred promotion state transitions
directly against the service code.
"""

from __future__ import annotations

import contextlib
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
import requests

from simulate.models import AgentDefinition, AgentVersion, HarnessAgentVersionRuntime
from simulate.services import agent_versions as av
from simulate.services import harness_agent_versions as hav
from simulate.services.harness_credential_probes import (
    LIVEKIT_URL_REFUSED_MESSAGE,
    ProbeResult,
    probe_all,
)
from simulate.services.hosted_harness import HostedHarnessError
from tfc.utils.ssrf_guard import HostNotResolved, SsrfBlocked

PROBES = "simulate.services.harness_agent_versions._probe_values"
Status = HarnessAgentVersionRuntime.PreflightStatus


def _ctx(
    *,
    target_connector: str = "livekit",
    current_provider: str = "vapi",
    current_target: str = "asst_v1",
    target_id: str = "target-2",
    same_platform: bool = False,
    livekit_url: str = "wss://room.example.livekit.cloud",
    cleaned_secrets: dict[str, str] | None = None,
    is_noop: bool = False,
    destination_changed: bool = True,
) -> av._MoveContext:
    return av._MoveContext(
        parent=SimpleNamespace(id=uuid4(), description="Prompt."),
        current_provider=current_provider,
        current_target=current_target,
        target_connector=target_connector,
        target_id=target_id,
        same_platform=same_platform,
        livekit_url=livekit_url,
        cleaned_secrets=dict(cleaned_secrets or {}),
        is_noop=is_noop,
        destination_changed=destination_changed,
    )


def _mock_response(status_code: int, content: bytes = b"{}"):
    return SimpleNamespace(
        status_code=status_code,
        content=content,
        headers={"content-type": "application/json"},
        json=lambda: {},
    )


def test_validate_move_credentials_rejects_livekit_401_via_real_probe():
    ctx = _ctx(
        target_connector="livekit",
        livekit_url="wss://real.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_URL": "wss://real.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-bad-key",
            "LIVEKIT_API_SECRET": "lk-bad-secret",
        },
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.assert_url_host_public",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_credential_probes.safe_fetch",
            return_value=_mock_response(401),
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            av._validate_move_credentials(ctx)

    err = exc_info.value
    assert err.status_code == 422
    assert err.code == "credentials_rejected"
    assert err.details == {
        "invalid": ["LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"]
    }
    assert "lk-bad-key" not in err.message
    assert "lk-bad-secret" not in err.message


def test_validate_move_credentials_accepts_livekit_200_via_real_probe():
    ctx = _ctx(
        target_connector="livekit",
        livekit_url="wss://real.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_URL": "wss://real.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-good-key",
            "LIVEKIT_API_SECRET": "lk-good-secret",
        },
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.assert_url_host_public",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_credential_probes.safe_fetch",
            return_value=_mock_response(200),
        ),
    ):
        assert av._validate_move_credentials(ctx) is True


def test_validate_move_credentials_rejects_same_platform_livekit_reusing_server_url():
    ctx = _ctx(
        current_provider="livekit_bridge",
        target_connector="livekit",
        same_platform=True,
        livekit_url="wss://existing.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_API_KEY": "lk-bad-key",
            "LIVEKIT_API_SECRET": "lk-bad-secret",
        },
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.assert_url_host_public",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_credential_probes.safe_fetch",
            return_value=_mock_response(401),
        ) as fetched,
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            av._validate_move_credentials(ctx)

    assert fetched.call_count == 1
    assert fetched.call_args.args[0].startswith(
        "https://existing.example.livekit.cloud/twirp/livekit.RoomService/ListRooms"
    )
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "credentials_rejected"
    assert exc_info.value.details == {
        "invalid": ["LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"]
    }


def test_validate_move_credentials_rejects_malformed_and_private_livekit_urls():
    bad_scheme_ctx = _ctx(
        target_connector="livekit",
        livekit_url="http://127.0.0.1:7880",
        cleaned_secrets={
            "LIVEKIT_URL": "http://127.0.0.1:7880",
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )
    with pytest.raises(HostedHarnessError) as exc_info:
        av._validate_move_credentials(bad_scheme_ctx)
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "credentials_rejected"
    assert exc_info.value.details == {"invalid": ["LIVEKIT_URL"]}
    assert exc_info.value.message == LIVEKIT_URL_REFUSED_MESSAGE

    private_https_ctx = _ctx(
        target_connector="livekit",
        livekit_url="https://127.0.0.1:7880",
        cleaned_secrets={
            "LIVEKIT_URL": "https://127.0.0.1:7880",
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )
    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.assert_url_host_public",
            side_effect=SsrfBlocked("private ip"),
        ),
    ):
        with pytest.raises(HostedHarnessError) as private_exc:
            av._validate_move_credentials(private_https_ctx)
    assert private_exc.value.status_code == 422
    assert private_exc.value.code == "credentials_rejected"
    assert private_exc.value.message == LIVEKIT_URL_REFUSED_MESSAGE
    assert private_exc.value.details == {
        "invalid": ["LIVEKIT_API_KEY", "LIVEKIT_API_SECRET", "LIVEKIT_URL"]
    }


def test_validate_move_credentials_returns_false_when_livekit_server_unreachable():
    ctx = _ctx(
        target_connector="livekit",
        livekit_url="wss://unreachable.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_URL": "wss://unreachable.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.assert_url_host_public",
            return_value=None,
        ),
        patch(
            "simulate.services.harness_credential_probes.safe_fetch",
            side_effect=HostNotResolved("dns failed"),
        ),
    ):
        assert av._validate_move_credentials(ctx) is False


def test_validate_move_credentials_returns_false_when_livekit_host_does_not_resolve():
    url = "wss://missing.example.livekit.cloud"
    ctx = _ctx(
        target_connector="livekit",
        livekit_url=url,
        cleaned_secrets={
            "LIVEKIT_URL": url,
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "tfc.utils.ssrf_guard.socket.getaddrinfo",
            side_effect=socket.gaierror(socket.EAI_NONAME, "no such host"),
        ) as lookup,
    ):
        assert av._validate_move_credentials(ctx) is False

    lookup.assert_called_once_with("missing.example.livekit.cloud", None)


@pytest.mark.parametrize(
    ("target_connector", "secret_key", "expected_url"),
    [
        ("vapi", "VAPI_API_KEY", "https://api.vapi.ai/assistant?limit=1"),
        ("retell", "RETELL_API_KEY", "https://api.retellai.com/v2/list-agents"),
        ("retell_chat", "RETELL_API_KEY", "https://api.retellai.com/v2/list-agents"),
    ],
)
def test_validate_move_credentials_rejects_vapi_and_retell_401_via_real_probe(
    target_connector, secret_key, expected_url
):
    ctx = _ctx(
        target_connector=target_connector,
        livekit_url="",
        cleaned_secrets={secret_key: "bad-key"},
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.requests.request",
            return_value=_mock_response(401),
        ) as req,
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            av._validate_move_credentials(ctx)

    assert req.call_count == 1
    assert req.call_args.args[1] == expected_url
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "credentials_rejected"
    assert exc_info.value.details == {"invalid": [secret_key]}


def test_validate_move_credentials_returns_false_on_vapi_network_error():
    ctx = _ctx(
        target_connector="vapi",
        livekit_url="",
        cleaned_secrets={"VAPI_API_KEY": "some-key"},
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.requests.request",
            side_effect=requests.ConnectionError("timeout"),
        ),
    ):
        assert av._validate_move_credentials(ctx) is False


@pytest.mark.parametrize(
    ("lookup", "verified"),
    [
        ({"return_value": _mock_response(200)}, True),
        ({"return_value": _mock_response(429)}, False),
        ({"return_value": _mock_response(503)}, False),
        ({"side_effect": requests.ConnectionError("down")}, False),
    ],
)
def test_validate_move_credentials_looks_up_the_target_with_an_accepted_key(
    lookup, verified
):
    ctx = _ctx(
        target_connector="vapi",
        target_id="asst_v2",
        livekit_url="",
        cleaned_secrets={"VAPI_API_KEY": "good-key"},
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.requests.request",
            return_value=_mock_response(200),
        ),
        patch(
            "simulate.services.harness_credential_probes.requests.get", **lookup
        ) as looked_up,
    ):
        assert av._validate_move_credentials(ctx) is verified

    assert looked_up.call_args.args[0] == "https://api.vapi.ai/assistant/asst_v2"


@pytest.mark.parametrize(
    ("target_connector", "secret_key", "label"),
    [
        ("vapi", "VAPI_API_KEY", "Vapi assistant"),
        ("retell", "RETELL_API_KEY", "Retell voice agent"),
        ("retell_chat", "RETELL_API_KEY", "Retell chat agent"),
    ],
)
def test_validate_move_credentials_refuses_a_target_the_key_cannot_reach(
    target_connector, secret_key, label
):
    ctx = _ctx(
        target_connector=target_connector,
        target_id="missing-id",
        livekit_url="",
        cleaned_secrets={secret_key: "good-key"},
    )

    with (
        patch(PROBES, side_effect=probe_all),
        patch(
            "simulate.services.harness_credential_probes.requests.request",
            return_value=_mock_response(200),
        ),
        patch(
            "simulate.services.harness_credential_probes.requests.get",
            return_value=_mock_response(404),
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            av._validate_move_credentials(ctx)

    assert exc_info.value.status_code == 422
    assert exc_info.value.message == (
        f"{label} ID was not found or is not accessible with {secret_key}"
    )


def test_validate_move_credentials_never_reads_parent_secrets_on_destination_change():
    ctx = _ctx(
        target_connector="retell",
        livekit_url="",
        cleaned_secrets={"RETELL_API_KEY": "retell-key"},
        destination_changed=True,
    )
    seen = []

    def fake_probe(values):
        seen.append(dict(values))
        return [
            ProbeResult(
                provider="retell",
                label="Retell",
                aliases=("RETELL_API_KEY",),
                ok=True,
                message="ok",
            )
        ]

    with (
        patch(PROBES, side_effect=fake_probe),
        patch(
            "simulate.services.harness_credential_probes.requests.get",
            return_value=_mock_response(200),
        ),
        patch(
            "simulate.services.agent_versions.stored_version_values",
            side_effect=AssertionError("must not read parent secrets on moved target"),
        ),
    ):
        assert av._validate_move_credentials(ctx) is True

    assert seen == [{"RETELL_API_KEY": "retell-key"}]


def test_validate_move_credentials_skips_masked_placeholders():
    ctx = _ctx(
        target_connector="vapi",
        livekit_url="",
        cleaned_secrets={"VAPI_API_KEY": "********"},
    )
    with patch(PROBES, side_effect=AssertionError("must not probe masked placeholder")):
        assert av._validate_move_credentials(ctx) is True


def test_move_version_stops_before_transaction_when_credentials_rejected():
    definition = SimpleNamespace(id=uuid4(), pk=uuid4())
    pre_ctx = _ctx(
        target_connector="livekit",
        cleaned_secrets={
            "LIVEKIT_URL": "wss://bad.example.livekit.cloud",
            "LIVEKIT_API_KEY": "bad",
            "LIVEKIT_API_SECRET": "bad",
        },
    )

    with (
        patch("simulate.services.agent_versions.environment_owned", return_value=False),
        patch(
            "simulate.services.agent_versions._prepare_move_context",
            return_value=pre_ctx,
        ),
        patch(
            PROBES,
            return_value=[
                ProbeResult(
                    provider="livekit",
                    label="LiveKit",
                    aliases=("LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET"),
                    ok=False,
                    message="rejected",
                    rejected=True,
                )
            ],
        ),
        patch(
            "simulate.services.agent_versions.transaction.atomic",
            side_effect=AssertionError("must not open transaction on rejected creds"),
        ),
        patch(
            "simulate.services.agent_versions.create_agent_version",
            side_effect=AssertionError("must not create version on rejected creds"),
        ),
        patch(
            "simulate.services.agent_versions.make_production",
            side_effect=AssertionError("must not promote on rejected creds"),
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            av.move_version(
                definition,
                provider="livekit_bridge",
                assistant_id="worker-bad",
                secret_values=pre_ctx.cleaned_secrets,
            )

    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "credentials_rejected"


def test_move_version_defers_promotion_and_definition_mutation_when_probe_unverified():
    def_id = uuid4()
    definition = SimpleNamespace(
        id=def_id,
        pk=def_id,
        inbound=True,
        target_speaks_first=False,
    )
    pre_ctx = _ctx(
        target_connector="livekit",
        current_provider="vapi",
        current_target="asst_v1",
        livekit_url="wss://unreachable.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_URL": "wss://unreachable.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )
    created_version = MagicMock(
        pk=uuid4(),
        status=AgentVersion.StatusChoices.DRAFT,
        configuration_snapshot={"_voice_binding": {"format": 1}},
    )
    created_runtime = SimpleNamespace(
        id=uuid4(),
        preflight_status=Status.PENDING,
        agent_payload={"connector": "livekit", "definition_owner": "connected"},
    )

    locked_qs = MagicMock()
    locked_qs.filter.return_value.first.return_value = definition
    runtime_qs = MagicMock()

    with (
        patch("simulate.services.agent_versions.environment_owned", return_value=False),
        patch(
            "simulate.services.agent_versions._prepare_move_context",
            return_value=pre_ctx,
        ),
        patch(
            "simulate.services.agent_versions._validate_move_credentials",
            return_value=False,
        ),
        patch(
            "simulate.services.agent_versions.transaction.atomic",
            return_value=contextlib.nullcontext(),
        ),
        patch.object(
            AgentDefinition.no_workspace_objects,
            "select_for_update",
            return_value=locked_qs,
        ),
        patch(
            "simulate.services.agent_versions.create_agent_version",
            return_value=created_version,
        ),
        patch(
            "simulate.services.agent_versions._runtime",
            return_value=created_runtime,
        ),
        patch.object(
            AgentVersion.no_workspace_objects,
            "get",
            return_value=created_version,
        ),
        patch(
            "simulate.services.agent_versions.apply_move_destination",
            side_effect=AssertionError("must not mutate definition while unverified"),
        ),
        patch(
            "simulate.services.agent_versions.make_production",
            side_effect=AssertionError("must not promote while unverified"),
        ),
        patch.object(
            HarnessAgentVersionRuntime.no_workspace_objects,
            "filter",
            return_value=runtime_qs,
        ),
    ):
        returned = av.move_version(
            definition,
            provider="livekit_bridge",
            assistant_id="worker-pending",
            secret_values=pre_ctx.cleaned_secrets,
        )

    assert returned is created_version
    runtime_qs.update.assert_called_once()
    updated_payload = runtime_qs.update.call_args.kwargs["agent_payload"]
    held = updated_payload[hav.PENDING_MOVE_KEY]
    assert held.pop("requested_at")
    assert held == {
        "target_provider": "livekit_bridge",
        "target_connector": "livekit",
        "target_id": "worker-pending",
        "from_target": "asst_v1",
    }


def test_becomes_production_allows_deferred_move_while_parent_is_production():
    parent_version_id = uuid4()
    version = SimpleNamespace(id=uuid4(), agent_definition_id=uuid4())
    runtime = SimpleNamespace(
        id=uuid4(),
        agent_payload={hav.PENDING_MOVE_KEY: {"target_provider": "livekit_bridge"}},
    )

    with (
        patch.object(
            hav,
            "_replaced_runtime",
            return_value=SimpleNamespace(agent_version_id=parent_version_id),
        ),
        patch.object(
            hav,
            "_keeps_production",
            side_effect=lambda v, **kw: bool(kw.get("only_if_none")),
        ),
        patch.object(hav, "values_only", return_value=False),
    ):
        assert hav.becomes_production(version, runtime) is True


def test_apply_move_destination_updates_definition_and_observability_across_platforms():
    obs = MagicMock(enabled=True, provider="vapi", poll_state={"k": "v"})
    obs_qs = MagicMock()
    obs_qs.filter.return_value.first.return_value = obs
    locked_def = MagicMock(
        provider="vapi",
        assistant_id="asst_1",
        api_key="legacy-key",
        observability_provider_id=uuid4(),
    )

    from tracer.models.observability_provider import ObservabilityProvider

    with patch.object(
        ObservabilityProvider.no_workspace_objects,
        "select_for_update",
        return_value=obs_qs,
    ):
        hav.apply_move_destination(
            locked_def,
            target_provider="livekit_bridge",
            target_connector="livekit",
            target_id="worker-1",
            current_target="asst_1",
            same_platform=False,
        )

    assert obs.enabled is False
    assert obs.poll_state == {}
    assert obs.last_fetched_at is None
    assert locked_def.provider == "livekit_bridge"
    assert locked_def.assistant_id == ""
    assert locked_def.api_key == ""
    assert locked_def.observability_provider is None
    locked_def.save.assert_called_once_with(
        update_fields=[
            "provider",
            "assistant_id",
            "api_key",
            "updated_at",
            "observability_provider",
        ]
    )


def test_apply_move_destination_same_platform_and_vapi_to_retell_observability():
    from tracer.models.observability_provider import ObservabilityProvider

    obs_same = MagicMock(enabled=True, provider="vapi", poll_state={"cursor": "old"})
    obs_same_qs = MagicMock()
    obs_same_qs.filter.return_value.first.return_value = obs_same
    def_same = MagicMock(
        provider="vapi",
        assistant_id="asst_1",
        api_key="legacy",
        observability_provider_id=uuid4(),
    )

    with patch.object(
        ObservabilityProvider.no_workspace_objects,
        "select_for_update",
        return_value=obs_same_qs,
    ):
        hav.apply_move_destination(
            def_same,
            target_provider="vapi",
            target_connector="vapi",
            target_id="asst_2",
            current_target="asst_1",
            same_platform=True,
        )

    assert obs_same.enabled is True
    assert obs_same.poll_state == {}
    assert obs_same.last_fetched_at is None
    obs_same.mark_poll_start.assert_called_once()
    assert def_same.assistant_id == "asst_2"
    assert def_same.api_key == ""

    obs_cross = MagicMock(enabled=True, provider="vapi", poll_state={"cursor": "old"})
    obs_cross_qs = MagicMock()
    obs_cross_qs.filter.return_value.first.return_value = obs_cross
    def_cross = MagicMock(
        provider="vapi",
        assistant_id="asst_1",
        api_key="legacy",
        observability_provider_id=uuid4(),
    )

    with patch.object(
        ObservabilityProvider.no_workspace_objects,
        "select_for_update",
        return_value=obs_cross_qs,
    ):
        hav.apply_move_destination(
            def_cross,
            target_provider="retell",
            target_connector="retell",
            target_id="agent_r2",
            current_target="asst_1",
            same_platform=False,
        )

    assert obs_cross.enabled is False
    assert obs_cross.provider == "retell"
    assert obs_cross.poll_state == {}
    assert obs_cross.last_fetched_at is None
    assert def_cross.provider == "retell"
    assert def_cross.assistant_id == "agent_r2"
    assert def_cross.api_key == ""


def test_move_version_raises_409_when_livekit_url_drifts_before_lock():
    def_id = uuid4()
    definition = SimpleNamespace(id=def_id, pk=def_id)
    pre_ctx = _ctx(
        current_provider="livekit_bridge",
        target_connector="livekit",
        same_platform=True,
        livekit_url="wss://old.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )
    locked_ctx = _ctx(
        current_provider="livekit_bridge",
        target_connector="livekit",
        same_platform=True,
        livekit_url="wss://changed.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_API_KEY": "lk-key",
            "LIVEKIT_API_SECRET": "lk-secret",
        },
    )
    locked_qs = MagicMock()
    locked_qs.filter.return_value.first.return_value = definition

    with (
        patch("simulate.services.agent_versions.environment_owned", return_value=False),
        patch(
            "simulate.services.agent_versions._prepare_move_context",
            side_effect=[pre_ctx, locked_ctx],
        ),
        patch(
            "simulate.services.agent_versions._validate_move_credentials",
            return_value=True,
        ),
        patch(
            "simulate.services.agent_versions.transaction.atomic",
            return_value=contextlib.nullcontext(),
        ),
        patch.object(
            AgentDefinition.no_workspace_objects,
            "select_for_update",
            return_value=locked_qs,
        ),
        patch(
            "simulate.services.agent_versions.create_agent_version",
            side_effect=AssertionError("must not create version after drift"),
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            av.move_version(
                definition,
                provider="livekit_bridge",
                assistant_id="worker-2",
                secret_values=pre_ctx.cleaned_secrets,
            )

    assert exc_info.value.status_code == 409
    assert exc_info.value.code == "credentials_need_reentry"


def test_move_version_clears_stale_pending_move_before_verified_promotion():
    def_id = uuid4()
    definition = SimpleNamespace(
        id=def_id,
        pk=def_id,
        inbound=True,
        target_speaks_first=False,
    )
    pre_ctx = _ctx(
        target_connector="livekit",
        current_provider="vapi",
        current_target="asst_v1",
        livekit_url="wss://valid.example.livekit.cloud",
        cleaned_secrets={
            "LIVEKIT_URL": "wss://valid.example.livekit.cloud",
            "LIVEKIT_API_KEY": "lk-good-key",
            "LIVEKIT_API_SECRET": "lk-good-secret",
        },
    )
    reused_version = MagicMock(
        pk=uuid4(),
        status=AgentVersion.StatusChoices.DRAFT,
        configuration_snapshot={"_voice_binding": {"format": 1}},
    )
    reused_runtime = SimpleNamespace(
        id=uuid4(),
        preflight_status=Status.PENDING,
        agent_payload={
            "connector": "livekit",
            hav.PENDING_MOVE_KEY: {"target_provider": "livekit_bridge"},
        },
    )
    locked_qs = MagicMock()
    locked_qs.filter.return_value.first.return_value = definition
    runtime_qs = MagicMock()

    with (
        patch("simulate.services.agent_versions.environment_owned", return_value=False),
        patch(
            "simulate.services.agent_versions._prepare_move_context",
            return_value=pre_ctx,
        ),
        patch(
            "simulate.services.agent_versions._validate_move_credentials",
            return_value=True,
        ),
        patch(
            "simulate.services.agent_versions.transaction.atomic",
            return_value=contextlib.nullcontext(),
        ),
        patch.object(
            AgentDefinition.no_workspace_objects,
            "select_for_update",
            return_value=locked_qs,
        ),
        patch(
            "simulate.services.agent_versions.create_agent_version",
            return_value=reused_version,
        ),
        patch(
            "simulate.services.agent_versions._runtime",
            return_value=reused_runtime,
        ),
        patch.object(
            AgentVersion.no_workspace_objects,
            "get",
            return_value=reused_version,
        ),
        patch.object(
            HarnessAgentVersionRuntime.no_workspace_objects,
            "filter",
            return_value=runtime_qs,
        ),
        patch("simulate.services.agent_versions.apply_move_destination") as apply_move,
        patch("simulate.services.agent_versions.make_production") as promote,
    ):
        av.move_version(
            definition,
            provider="livekit_bridge",
            assistant_id="worker-ok",
            secret_values=pre_ctx.cleaned_secrets,
        )

    runtime_qs.update.assert_called_once()
    updated = runtime_qs.update.call_args.kwargs["agent_payload"]
    assert hav.PENDING_MOVE_KEY not in updated
    apply_move.assert_called_once()
    promote.assert_called_once_with(reused_version)


def test_activate_agent_version_promotes_passed_deferred_move_draft():
    parent_version_id = uuid4()
    version = SimpleNamespace(id=uuid4(), agent_definition_id=uuid4())
    runtime = SimpleNamespace(
        id=uuid4(),
        parent=SimpleNamespace(agent_version_id=parent_version_id),
        agent_payload={
            "definition_owner": hav.CONNECTED_OWNER,
            "requested_by_environments": [],
            hav.PENDING_MOVE_KEY: {"target_provider": "livekit_bridge"},
        },
    )
    rt_qs = MagicMock()
    rt_qs.defer.return_value.filter.return_value.first.return_value = runtime
    ver_qs = MagicMock()
    ver_qs.exists.return_value = False

    with (
        patch.object(
            HarnessAgentVersionRuntime.no_workspace_objects,
            "select_related",
            return_value=rt_qs,
        ),
        patch.object(AgentVersion._base_manager, "filter", return_value=ver_qs),
        patch.object(hav, "_replaced_runtime", return_value=runtime.parent),
        patch.object(hav, "becomes_production", return_value=True),
        patch.object(hav, "values_only", return_value=False),
        patch.object(
            hav,
            "_activate_production",
            side_effect=["has_production", ["env-1"]],
        ) as activate_prod,
    ):
        moved = hav.activate_agent_version(version)

    assert moved == ["env-1"]
    assert activate_prod.call_count == 2
    assert activate_prod.call_args_list[0].kwargs == {"only_if_none": True}
    assert activate_prod.call_args_list[1].kwargs == {
        "only_from": parent_version_id,
        "once": True,
    }


def test_make_production_applies_and_clears_pending_move_metadata():
    def_id = uuid4()
    version = SimpleNamespace(id=uuid4(), agent_definition_id=def_id)
    locked_def = SimpleNamespace(
        id=def_id,
        provider="vapi",
        assistant_id="asst_v1",
    )
    runtime = SimpleNamespace(
        id=uuid4(),
        preflight_status=Status.PASSED,
        agent_payload={
            "connector": "livekit",
            hav.PENDING_MOVE_KEY: {
                "target_provider": "livekit_bridge",
                "target_connector": "livekit",
                "target_id": "worker-1",
                "from_target": "asst_v1",
            },
        },
    )
    has_key_qs = MagicMock()
    has_key_qs.exists.return_value = True
    clear_qs = MagicMock()
    def_qs = MagicMock()
    def_qs.filter.return_value.first.return_value = locked_def
    ver_qs = MagicMock()

    with (
        patch.object(
            HarnessAgentVersionRuntime.no_workspace_objects,
            "filter",
            side_effect=[has_key_qs, clear_qs],
        ),
        patch(
            "simulate.services.harness_agent_versions.transaction.atomic",
            return_value=contextlib.nullcontext(),
        ),
        patch.object(
            AgentDefinition.no_workspace_objects,
            "select_for_update",
            return_value=def_qs,
        ),
        patch.object(hav, "lock_agent_production"),
        patch.object(hav, "_keeps_production", return_value=False),
        patch.object(hav, "_side_row", return_value=runtime),
        patch.object(AgentVersion._base_manager, "filter", return_value=ver_qs),
        patch.object(hav, "apply_move_destination") as apply_move,
    ):
        outcome = hav.make_production(version)

    assert outcome == "promoted"
    apply_move.assert_called_once_with(
        locked_def,
        target_provider="livekit_bridge",
        target_connector="livekit",
        target_id="worker-1",
        current_target="asst_v1",
        same_platform=False,
    )
    clear_qs.update.assert_called_once()
    assert hav.PENDING_MOVE_KEY not in clear_qs.update.call_args.kwargs["agent_payload"]
