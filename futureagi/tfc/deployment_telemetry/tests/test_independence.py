"""Deployment telemetry keeps working with every third-party key unset, honours
FUTURE_AGI_TELEMETRY_DISABLED, and never holds up startup or sign-up.

No database needed: the state machine's DB edges are patched out. The
DB-backed behaviour (claims, persistence, buffering) lives in test_sender.py.
"""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest
from django.apps import AppConfig
from django.test import override_settings

from tfc.deployment_telemetry.transport import TelemetryClient, TelemetryResponse

NO_THIRD_PARTY_KEYS = {
    "HUBSPOT_API_TOKEN": "",
    "SLACK_WEBHOOK_CHANNEL": "",
    "ERROR_LOGS_WEBHOOK": "",
}


@pytest.fixture(autouse=True)
def telemetry_opt_out_unset(monkeypatch):
    """Start each test at the default (telemetry on), whatever the runner
    exports: a CI kit may set FUTURE_AGI_TELEMETRY_DISABLED=true. A test that
    needs the opt-out sets it in its body, which runs after this fixture."""
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)


@override_settings(**NO_THIRD_PARTY_KEYS)
def test_signup_hook_registers_without_third_party_keys_and_without_waiting():
    """The first account triggers registration on a background thread even
    though HubSpot, Slack and the analytics keys are all unset, and the
    caller returns while registration is still in flight."""
    from accounts.utils import _fire_deployment_telemetry_registration

    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow_registration():
        entered.set()
        release.wait(timeout=5)
        finished.set()
        return True

    with (
        patch(
            "tfc.deployment_telemetry.config.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.sender.attempt_registration",
            side_effect=slow_registration,
        ) as attempt,
    ):
        _fire_deployment_telemetry_registration()
        assert entered.wait(timeout=5), "registration never started"
        # The hook has returned while registration is still running.
        assert not finished.is_set()
        release.set()
        assert finished.wait(timeout=5)

    attempt.assert_called_once_with()


def test_registration_goes_to_the_configured_url(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_URL", "https://telemetry.example.test/")
    response = MagicMock(status_code=201)
    response.json.return_value = {"instance_secret": "s"}

    with patch(
        "tfc.deployment_telemetry.transport.requests.post", return_value=response
    ) as post:
        result = TelemetryClient().post("/telemetry/register/", {"instance_id": "i"})

    assert result.ok is True
    assert post.call_args.args[0] == (
        "https://telemetry.example.test/telemetry/register/"
    )


def test_opted_out_registration_sends_nothing(monkeypatch):
    """Opt-out sends nothing and never builds the email list, even if a
    registration was claimed before telemetry was disabled."""
    from tfc.deployment_telemetry import sender

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    with (
        patch.object(sender, "is_self_hosted_deployment", return_value=True),
        patch.object(sender, "_claim_registration") as claim,
        patch.object(sender, "build_full_registration_payload") as build_full,
        patch.object(sender.TelemetryClient, "post") as post,
    ):
        assert sender.ensure_registration() == (False, None)

    post.assert_not_called()
    complete.assert_not_called()


@pytest.mark.django_db
def test_opted_out_cycle_clears_buffers_without_collecting_or_posting(monkeypatch):
    from tfc.deployment_telemetry import event_buffer, sender
    from tfc.deployment_telemetry.state import get_or_create_telemetry_state

    instance_id = str(get_or_create_telemetry_state().instance_id)
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    with (
        patch.object(sender, "is_self_hosted_deployment", return_value=True),
        patch.object(sender, "_log_disclosure"),
        patch.object(sender, "clear_buffer") as clear_buffer,
        patch.object(event_buffer, "clear_events") as clear_events,
        patch.object(sender, "collect_counts") as collect_counts,
        patch.object(sender, "store_window") as store_window,
        patch.object(sender, "_flush_buffer") as flush,
        patch.object(sender.TelemetryClient, "post") as post,
    ):
        assert sender.run_telemetry_cycle() == {"skipped": True, "reason": "disabled"}

    clear_buffer.assert_called_once_with(instance_id=instance_id)
    clear_events.assert_called_once_with(instance_id=instance_id)
    collect_counts.assert_not_called()
    store_window.assert_not_called()
    flush.assert_not_called()
    post.assert_not_called()


def test_nothing_runs_at_app_startup():
    """Telemetry is driven by the Temporal schedule and the sign-up hook only.
    A ``ready()`` that phoned home would put a network call on every boot."""
    from tfc.deployment_telemetry.apps import DeploymentTelemetryConfig

    assert DeploymentTelemetryConfig.ready is AppConfig.ready
