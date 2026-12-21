"""Regression tests for clamping RL session TTL to ALK_E2B_MAX_TTL_SECONDS."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services import rl_sessions
from simulate.services.hosted_sandbox.e2b import E2BSandboxRuntimeProvider


@pytest.mark.parametrize(
    ("provider_name", "configured_cap", "expected"),
    [
        ("e2b", 0, rl_sessions.MAX_SESSION_SECONDS),
        ("e2b", 12000, 12000),
        ("e2b", 86400, rl_sessions.MAX_SESSION_SECONDS),
        ("daytona", 12000, rl_sessions.MAX_SESSION_SECONDS),
    ],
)
def test_session_ttl_seconds_clamps_to_configured_cap(
    settings, provider_name: str, configured_cap: int, expected: int
):
    settings.HOSTED_SANDBOX_PROVIDER = provider_name
    settings.ALK_E2B_MAX_TTL_SECONDS = configured_cap
    assert rl_sessions._session_ttl_seconds() == expected


def test_clamped_ttl_passes_e2b_resource_validation(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_MAX_TTL_SECONDS = 12000
    settings.ALK_E2B_TEMPLATE_CPU_UNITS = 4
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = 8192
    settings.ALK_E2B_TEMPLATE_DISK_GB = 22
    E2BSandboxRuntimeProvider.validate_requested_resources(
        4,
        8192,
        22,
        rl_sessions._session_ttl_seconds(),
    )
    with pytest.raises(Exception, match="12000 seconds"):
        E2BSandboxRuntimeProvider.validate_requested_resources(
            4,
            8192,
            22,
            rl_sessions.MAX_SESSION_SECONDS,
        )


def test_boot_uses_clamped_ttl_for_sandbox_spec_slot_and_preview(settings):
    settings.HOSTED_SANDBOX_PROVIDER = "e2b"
    settings.ALK_E2B_MAX_TTL_SECONDS = 12000
    captured: dict[str, int] = {}

    class _FakeFs:
        def upload_file(self, *_args, **_kwargs):
            return None

    class _FakeProcess:
        def exec(self, *_args, **_kwargs):
            return SimpleNamespace(exit_code=0, stdout="", stderr="")

        def create_session(self, *_args, **_kwargs):
            return None

        def execute_session_command(self, *_args, **_kwargs):
            return None

    fake_sandbox = SimpleNamespace(id="sbx-1", fs=_FakeFs(), process=_FakeProcess())

    class _FakeProvider:
        name = "e2b"
        create_timeout_seconds = 30
        max_egress_domains = 50

        def create(self, spec, *, timeout):
            captured["spec_ttl"] = spec.ttl_seconds
            return fake_sandbox

        def create_preview_url(self, _sandbox, _port, *, expires_in_seconds):
            captured["preview_ttl"] = expires_in_seconds
            return SimpleNamespace(url="https://example.test", headers={})

    fake_slot = SimpleNamespace(id="slot-1")
    from django.utils import timezone

    now = timezone.now()
    fake_session = SimpleNamespace(
        id="sess-1",
        state=rl_sessions.RlSession.State.STARTING,
        organization_id="org-1",
        organization=SimpleNamespace(id="org-1"),
        workspace_id="ws-1",
        provider_ref="",
        bearer=lambda: "tok",
        locked_version=None,
        environment_release=None,
        suite_release=None,
        created_at=now,
        boot_started_at=now,
    )
    fake_playable = SimpleNamespace(
        built_lock=None,
        lock=None,
        suite_release=None,
        environment_release=None,
        name="env",
        servable=True,
        public_name="env",
    )

    # The session's gateway key is minted per session, with its own metadata.
    def _capture_key(
        *,
        run_id,
        models,
        ttl_seconds,
        organization_id=None,
        workspace_id=None,
        user_id=None,
        extra_metadata=None,
    ):
        captured["key_ttl"] = ttl_seconds
        return None

    def _capture_slot(_slot_id, *, ttl_seconds, **_kwargs):
        captured["slot_ttl"] = ttl_seconds

    class _StopAfterPreview(RuntimeError):
        pass

    starting_state = rl_sessions.RlSession.State.STARTING
    with (
        patch.object(rl_sessions.Playable, "of_session", return_value=fake_playable),
        patch.object(rl_sessions, "_staged_archives", return_value=[]),
        patch.object(rl_sessions, "_wait_until_up", side_effect=_StopAfterPreview),
        patch.object(rl_sessions, "RlSession") as mock_session_cls,
        patch("simulate.models.SandboxSlot") as mock_slot_cls,
        patch(
            "simulate.services.sandbox_ephemeral_key.issue_ephemeral_sandbox_key",
            side_effect=_capture_key,
        ),
        patch.object(
            rl_sessions, "_rl_ephemeral_allowed_models", return_value=["model-a"]
        ),
        patch(
            "simulate.services.hosted_harness_gateway._platform_simulator_material",
            return_value={"AGENTCC_BASE_URL": "https://gateway.example.test"},
        ),
        patch(
            "simulate.services.hosted_harness_gateway._resolved_egress_domains",
            return_value=(),
        ),
        patch(
            "simulate.services.hosted_harness_gateway._validate_resolved_egress_domains",
        ),
        patch(
            "simulate.services.hosted_harness_gateway._alk_source_overlay",
            return_value=None,
        ),
        patch(
            "simulate.services.sandbox_admission.slot_lease_heartbeat",
            return_value=contextlib.nullcontext(),
        ),
        patch(
            "simulate.services.sandbox_admission.acquire_platform_slot",
            return_value=fake_slot,
        ),
        patch(
            "simulate.services.sandbox_admission.activate_slot",
            side_effect=_capture_slot,
        ),
        patch("simulate.services.sandbox_admission.refresh_acquiring_lease"),
        patch("simulate.services.sandbox_ephemeral_key.revoke_ephemeral_sandbox_key"),
    ):
        mock_session_cls.State.STARTING = starting_state
        mock_session_cls.no_workspace_objects.filter.return_value.update.return_value = 1
        mock_slot_cls.no_workspace_objects.filter.return_value.first.return_value = None
        with pytest.raises(_StopAfterPreview):
            rl_sessions._boot(fake_session, _FakeProvider())

    assert captured == {
        "key_ttl": 12000,
        "spec_ttl": 12000,
        "slot_ttl": 12000,
        "preview_ttl": 12000,
    }
