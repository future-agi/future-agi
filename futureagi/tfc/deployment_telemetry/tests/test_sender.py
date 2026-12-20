import os
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.utils import _fire_deployment_telemetry_registration
from tfc.constants.levels import Level
from tfc.constants.roles import OrganizationRoles
from tfc.deployment_telemetry.buffer import prune_expired_windows, store_window
from tfc.deployment_telemetry.config import BUFFER_RETENTION_DAYS
from tfc.deployment_telemetry.event_buffer import store_event
from tfc.deployment_telemetry.models import DeploymentTelemetryState
from tfc.deployment_telemetry.payloads import (
    build_full_registration_payload,
    build_heartbeat_payload,
)
from tfc.deployment_telemetry.sender import (
    FALLBACK_HEARTBEAT_RETRY_SECONDS,
    _flush_buffer,
    _reset_fallback_heartbeat_state,
    attempt_registration,
    compute_previous_utc_window,
    ensure_registration,
    maybe_trigger_fallback_heartbeat,
    run_telemetry_cycle,
)
from tfc.deployment_telemetry.state import get_or_create_telemetry_state
from tfc.deployment_telemetry.transport import TelemetryClient, TelemetryResponse
from tfc.temporal.schedules.deployment_telemetry import (
    DEPLOYMENT_TELEMETRY_SCHEDULES,
)


@pytest.fixture(autouse=True)
def telemetry_buffer_dir(monkeypatch, tmp_path):
    buffer_dir = tmp_path / "deployment-telemetry"
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_BUFFER_DIR", str(buffer_dir))
    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "true")
    return buffer_dir


@pytest.fixture
def telemetry_post():
    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        # Registration queues lifecycle events. Don't race their background sender.
        patch("tfc.deployment_telemetry.events._schedule_flush"),
        patch(
            "tfc.deployment_telemetry.sender.TelemetryClient.post",
            return_value=TelemetryResponse(
                ok=True,
                data={"instance_secret": "test-secret"},
            ),
        ) as post,
    ):
        yield post


@pytest.mark.parametrize(
    ("now", "interval", "expected_start", "expected_end"),
    [
        (
            datetime(2026, 6, 7, 13, 45, tzinfo=UTC),
            6,
            datetime(2026, 6, 7, 6, tzinfo=UTC),
            datetime(2026, 6, 7, 12, tzinfo=UTC),
        ),
        (
            datetime(2026, 6, 7, 0, 1, tzinfo=UTC),
            24,
            datetime(2026, 6, 6, 0, tzinfo=UTC),
            datetime(2026, 6, 7, 0, tzinfo=UTC),
        ),
        (
            datetime(2026, 6, 7, 8, 0, tzinfo=UTC),
            8,
            datetime(2026, 6, 7, 0, tzinfo=UTC),
            datetime(2026, 6, 7, 8, tzinfo=UTC),
        ),
    ],
)
def test_previous_fixed_utc_window(
    now,
    interval,
    expected_start,
    expected_end,
):
    assert compute_previous_utc_window(now, interval) == (
        expected_start,
        expected_end,
    )


def test_schedule_disables_temporal_retries():
    schedule = DEPLOYMENT_TELEMETRY_SCHEDULES[0]
    assert schedule.schedule_id == "deployment-telemetry-heartbeat"
    assert schedule.activity_name == "send_deployment_telemetry_heartbeat"
    assert schedule.jitter_seconds == 1800

    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    assert _ACTIVITY_REGISTRY[schedule.activity_name]["max_retries"] == 0


def test_event_schedule_flushes_without_temporal_retries():
    schedule = DEPLOYMENT_TELEMETRY_SCHEDULES[1]
    assert schedule.schedule_id == "deployment-telemetry-events"
    assert schedule.interval_seconds == 60
    from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY

    assert _ACTIVITY_REGISTRY[schedule.activity_name]["max_retries"] == 0


def test_http_sender_retries_three_times(monkeypatch):
    response = MagicMock(status_code=503)
    with (
        patch(
            "tfc.deployment_telemetry.transport.requests.post",
            return_value=response,
        ) as post,
        patch("tfc.deployment_telemetry.transport.time.sleep"),
    ):
        client = TelemetryClient(base_url="https://example.test")
        result = client.post("/telemetry/register/", {"instance_id": "id"})

    assert result.ok is False
    assert post.call_count == 3


def test_disabled_http_sender_never_posts(monkeypatch):
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("FUTURE_AGI_ANALYTICS", raising=False)
    monkeypatch.delenv("FUTURE_AGI_TELEMETRY_DISABLED", raising=False)
    client = TelemetryClient(base_url="https://example.test")
    monkeypatch.setenv("DO_NOT_TRACK", "1")

    with patch("tfc.deployment_telemetry.transport.requests.post") as post:
        post.return_value.status_code = 200
        result = client.post("/telemetry/register/", {"instance_id": "id"})

    post.assert_not_called()
    assert result.ok is False


def test_heartbeat_post_is_hmac_signed():
    """A client built with a secret signs the body so the receiver can
    authenticate it; an unsigned client sends no signature header."""
    from tfc.deployment_telemetry.transport import (
        SIGNATURE_HEADER,
        compute_signature,
    )

    captured = {}

    def fake_post(url, data, headers, timeout):
        captured["headers"] = headers
        captured["data"] = data
        return MagicMock(status_code=200, json=lambda: {"status": "ok"})

    with patch("tfc.deployment_telemetry.transport.requests.post", fake_post):
        TelemetryClient(secret="s3cret").post("/telemetry/heartbeat/", {"a": 1})

    assert captured["headers"][SIGNATURE_HEADER] == compute_signature(
        "s3cret", captured["data"]
    )

    captured.clear()
    with patch("tfc.deployment_telemetry.transport.requests.post", fake_post):
        TelemetryClient().post("/telemetry/heartbeat/", {"a": 1})
    assert SIGNATURE_HEADER not in captured["headers"]


@pytest.mark.django_db
def test_enabled_registration_sends_users_and_persists_full_state(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", "true")
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    monkeypatch.setenv("FUTURE_AGI_VERSION", "1.2.3")
    User.objects.create_user(
        email="admin@example.com",
        name="Admin",
        password="password",
    )

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.sender.TelemetryClient.post",
            return_value=TelemetryResponse(
                ok=True, data={"instance_secret": "test-secret"}
            ),
        ) as post,
    ):
        assert ensure_registration()[0] is True

    state = DeploymentTelemetryState.objects.get(singleton_key=1)
    assert state.registration_kind == DeploymentTelemetryState.RegistrationKind.FULL
    assert state.registration_status == DeploymentTelemetryState.RegistrationStatus.IDLE
    assert state.registration_metadata["users"] == [
        {"email": "admin@example.com", "domain": "example.com"}
    ]
    assert post.call_args.args[0] == "/telemetry/register/"


@pytest.mark.django_db
def test_disabled_cycle_creates_no_state_and_sends_nothing(
    monkeypatch,
    telemetry_post,
):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")

    assert run_telemetry_cycle() == {"skipped": True, "reason": "disabled"}

    telemetry_post.assert_not_called()
    assert not DeploymentTelemetryState.objects.exists()


@pytest.mark.django_db
def test_enabled_without_users_releases_registration_claim(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.TelemetryClient.post") as post,
    ):
        assert ensure_registration()[0] is False

    state = DeploymentTelemetryState.objects.get(singleton_key=1)
    assert state.registered_at is None
    assert state.registration_status == DeploymentTelemetryState.RegistrationStatus.IDLE
    post.assert_not_called()


@pytest.mark.django_db
def test_opt_out_preserves_full_registration(monkeypatch, telemetry_post):
    User.objects.create_user(email="admin@example.com", name="Admin")
    assert ensure_registration()[0] is True
    telemetry_post.assert_called_once()
    telemetry_post.reset_mock()
    before = DeploymentTelemetryState.objects.values().get(singleton_key=1)
    assert before["registration_kind"] == DeploymentTelemetryState.RegistrationKind.FULL

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    assert ensure_registration() == (False, None)

    telemetry_post.assert_not_called()
    assert DeploymentTelemetryState.objects.values().get(singleton_key=1) == before


@pytest.mark.django_db
def test_registration_transitions_from_disabled_to_full(monkeypatch, telemetry_post):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    User.objects.create_user(email="admin@example.com", name="Admin")
    assert ensure_registration() == (False, None)
    telemetry_post.assert_not_called()
    assert not DeploymentTelemetryState.objects.exists()

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", "true")
    assert ensure_registration()[0] is True

    state = DeploymentTelemetryState.objects.get(singleton_key=1)
    telemetry_post.assert_called_once_with(
        "/telemetry/register/",
        state.registration_metadata,
    )
    assert state.telemetry_disabled is False
    assert state.registration_kind == DeploymentTelemetryState.RegistrationKind.FULL
    assert state.registration_metadata["users"] == [
        {"email": "admin@example.com", "domain": "example.com"}
    ]


@pytest.mark.django_db
def test_fresh_registration_claim_prevents_duplicate_send(
    monkeypatch,
    telemetry_post,
    django_assert_num_queries,
):
    state = get_or_create_telemetry_state()
    state.registration_status = DeploymentTelemetryState.RegistrationStatus.IN_PROGRESS
    state.registration_claimed_at = timezone.now()
    state.save()

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    with django_assert_num_queries(0):
        assert ensure_registration() == (False, None)
    telemetry_post.assert_not_called()

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    assert ensure_registration() == (False, state.instance_id)
    telemetry_post.assert_not_called()
    state.refresh_from_db()
    assert state.registration_status == (
        DeploymentTelemetryState.RegistrationStatus.IN_PROGRESS
    )


@pytest.mark.django_db
def test_stale_registration_claim_is_only_recovered_when_enabled(
    monkeypatch,
    telemetry_post,
    django_assert_num_queries,
):
    User.objects.create_user(email="admin@example.com", name="Admin")
    state = get_or_create_telemetry_state()
    state.registration_status = DeploymentTelemetryState.RegistrationStatus.IN_PROGRESS
    state.registration_claimed_at = timezone.now() - timedelta(minutes=11)
    state.save()

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    with django_assert_num_queries(0):
        assert ensure_registration() == (False, None)
    telemetry_post.assert_not_called()

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    assert ensure_registration() == (True, state.instance_id)
    telemetry_post.assert_called_once()
    state.refresh_from_db()
    assert state.registration_status == DeploymentTelemetryState.RegistrationStatus.IDLE
    assert state.registered_at is not None


@pytest.mark.django_db
def test_successful_heartbeat_updates_window_state(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    state = get_or_create_telemetry_state()
    state.registered_at = timezone.now()
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    # A fully-registered instance holds the HMAC secret issued at
    # registration; without it the sender re-registers before heartbeating.
    state.instance_secret = "test-secret"
    state.save()
    window_start = datetime(2026, 6, 7, 0, tzinfo=UTC)
    window_end = datetime(2026, 6, 7, 6, tzinfo=UTC)
    counts = {
        "traces_count": 1,
        "spans_count": 2,
        "projects_count": 1,
        "eval_logger_count": 1,
        "model_hub_evaluations_count": 1,
        "dataset_eval_runs_count": 0,
        "total_evaluations_count": 2,
        "simulation_runs_count": 1,
        "simulation_calls_count": 3,
        "experiments_count": 1,
        "gateway_requests_count": 4,
        "datasets_count": 1,
        "active_users_count": 1,
    }

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.sender.compute_previous_utc_window",
            return_value=(window_start, window_end),
        ),
        patch(
            "tfc.deployment_telemetry.sender.collect_counts",
            return_value=counts,
        ),
        patch(
            "tfc.deployment_telemetry.sender.TelemetryClient.post",
            return_value=TelemetryResponse(
                ok=True, data={"instance_secret": "test-secret"}
            ),
        ) as post,
    ):
        result = run_telemetry_cycle()

    assert result["sent"] is True
    assert post.call_args.args[0] == "/telemetry/heartbeat/"
    state.refresh_from_db()
    assert state.last_heartbeat_window_start == window_start
    assert state.last_heartbeat_window_end == window_end


@pytest.mark.django_db
def test_shared_local_heartbeat_buffer_flushes_only_current_instance(
    telemetry_buffer_dir,
):
    """A shared default temp directory cannot mix two install heartbeats."""
    state = get_or_create_telemetry_state()
    state.instance_secret = "test-secret"
    state.save(update_fields=["instance_secret"])
    other_instance_id = "00000000-0000-0000-0000-000000000002"
    window_start = datetime(2026, 6, 7, 0, tzinfo=UTC)
    window_end = datetime(2026, 6, 7, 6, tzinfo=UTC)
    current_payload = build_heartbeat_payload(
        state.instance_id,
        window_start,
        window_end,
        {"active_users_count": 1},
    )
    other_payload = build_heartbeat_payload(
        other_instance_id,
        window_start,
        window_end,
        {"active_users_count": 99},
    )
    current_path = store_window(window_start, window_end, current_payload)
    other_path = store_window(window_start, window_end, other_payload)
    assert current_path != other_path

    with patch(
        "tfc.deployment_telemetry.sender.TelemetryClient.post",
        return_value=TelemetryResponse(ok=True),
    ) as post:
        sent_count, flush_complete = _flush_buffer()

    assert (sent_count, flush_complete) == (1, True)
    post.assert_called_once()
    assert post.call_args.args[1]["instance_id"] == str(state.instance_id)
    assert not current_path.exists()
    assert other_path.exists()


@pytest.mark.django_db
def test_failed_heartbeat_is_buffered_and_flushed_later(
    monkeypatch,
    telemetry_buffer_dir,
):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    state = get_or_create_telemetry_state()
    state.registered_at = timezone.now()
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    # A fully-registered instance holds the HMAC secret issued at
    # registration; without it the sender re-registers before heartbeating.
    state.instance_secret = "test-secret"
    state.save()
    window_start = datetime(2026, 6, 7, 0, tzinfo=UTC)
    window_end = datetime(2026, 6, 7, 6, tzinfo=UTC)
    counts = {
        "active_users_count": 1,
        "traces_count": 1,
        "spans_count": 1,
        "projects_count": 1,
        "eval_logger_count": 0,
        "model_hub_evaluations_count": 0,
        "dataset_eval_runs_count": 0,
        "total_evaluations_count": 0,
        "simulation_runs_count": 0,
        "simulation_calls_count": 0,
        "experiments_count": 0,
        "gateway_requests_count": 0,
        "datasets_count": 0,
    }

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.sender.compute_previous_utc_window",
            return_value=(window_start, window_end),
        ),
        patch(
            "tfc.deployment_telemetry.sender.collect_counts",
            return_value=counts,
        ),
        patch(
            "tfc.deployment_telemetry.sender.TelemetryClient.post",
            return_value=TelemetryResponse(ok=False),
        ),
    ):
        first = run_telemetry_cycle()

    assert first["sent"] is False
    assert first["flush_complete"] is False
    assert len(list(telemetry_buffer_dir.glob("*.json"))) == 1

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.sender.compute_previous_utc_window",
            return_value=(window_start, window_end),
        ),
        patch(
            "tfc.deployment_telemetry.sender.collect_counts",
            return_value=counts,
        ),
        patch(
            "tfc.deployment_telemetry.sender.TelemetryClient.post",
            return_value=TelemetryResponse(
                ok=True, data={"instance_secret": "test-secret"}
            ),
        ) as post,
    ):
        second = run_telemetry_cycle()

    assert second["sent_count"] == 1
    assert len(list(telemetry_buffer_dir.glob("*.json"))) == 0
    post.assert_called_once()


@pytest.mark.django_db
def test_flushes_three_buffered_windows_oldest_first(telemetry_buffer_dir):
    state = get_or_create_telemetry_state()
    # The flush path now refuses to run without a signing secret (the receiver
    # would reject every unsigned heartbeat with 401). Mint one before
    # exercising the multi-window flush.
    state.instance_secret = "test-secret"
    state.save(update_fields=["instance_secret"])
    base = datetime(2026, 6, 7, 0, tzinfo=UTC)
    counts = {
        "active_users_count": 0,
        "traces_count": 0,
        "spans_count": 0,
        "projects_count": 0,
        "eval_logger_count": 0,
        "model_hub_evaluations_count": 0,
        "dataset_eval_runs_count": 0,
        "total_evaluations_count": 0,
        "simulation_runs_count": 0,
        "simulation_calls_count": 0,
        "experiments_count": 0,
        "gateway_requests_count": 0,
        "datasets_count": 0,
    }
    expected_starts = []
    for offset in range(3):
        window_start = base + timedelta(hours=6 * offset)
        window_end = window_start + timedelta(hours=6)
        expected_starts.append(window_start.isoformat().replace("+00:00", "Z"))
        store_window(
            window_start,
            window_end,
            build_heartbeat_payload(
                state.instance_id,
                window_start,
                window_end,
                counts,
            ),
        )

    with patch(
        "tfc.deployment_telemetry.sender.TelemetryClient.post",
        return_value=TelemetryResponse(
            ok=True, data={"instance_secret": "test-secret"}
        ),
    ) as post:
        sent_count, flush_complete = _flush_buffer()

    assert sent_count == 3
    assert flush_complete is True
    assert [call.args[1]["window_start"] for call in post.call_args_list] == (
        expected_starts
    )
    assert list(telemetry_buffer_dir.glob("*.json")) == []


def _store_window_and_event(instance_id):
    window = store_window(
        datetime(2026, 6, 7, 0, tzinfo=UTC),
        datetime(2026, 6, 7, 6, tzinfo=UTC),
        {"instance_id": instance_id},
    )
    event = store_event({"instance_id": instance_id, "event_id": str(uuid4())})
    assert window.is_file() and event.is_file()
    return window, event


@pytest.mark.django_db
def test_disabled_cycle_clears_only_its_own_buffers(monkeypatch, telemetry_post):
    instance_id = str(get_or_create_telemetry_state().instance_id)
    window, event = _store_window_and_event(instance_id)
    other_window, other_event = _store_window_and_event(str(uuid4()))

    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "off")
    assert run_telemetry_cycle() == {"skipped": True, "reason": "disabled"}

    telemetry_post.assert_not_called()
    assert not window.exists()
    assert not event.exists()
    assert other_window.is_file()
    assert other_event.is_file()


@pytest.mark.django_db
def test_disabled_cycle_preserves_buffers_without_state(monkeypatch, telemetry_post):
    window, event = _store_window_and_event(str(uuid4()))
    assert not DeploymentTelemetryState.objects.exists()

    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "off")
    assert run_telemetry_cycle() == {"skipped": True, "reason": "disabled"}

    telemetry_post.assert_not_called()
    assert window.is_file()
    assert event.is_file()
    assert not DeploymentTelemetryState.objects.exists()


@pytest.mark.django_db
def test_registration_caps_users_at_500(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", "true")
    state = get_or_create_telemetry_state()
    org = Organization.objects.create(name="Example Org")
    users = [
        User(
            email=f"user-{index}@example.com",
            name=f"User {index}",
            password="",
            organization=org,
            organization_role=OrganizationRoles.ADMIN,
        )
        for index in range(501)
    ]
    User.objects.bulk_create(users)
    OrganizationMembership.objects.bulk_create(
        [
            OrganizationMembership(
                user=user,
                organization=org,
                role=OrganizationRoles.ADMIN,
                level=Level.ADMIN,
                is_active=True,
            )
            for user in User.objects.filter(organization=org)
        ]
    )

    payload = build_full_registration_payload(state.instance_id)

    assert payload is not None
    assert len(payload["users"]) == 500


@pytest.mark.django_db
def test_user_selection_prefers_recent_login(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", "true")
    state = get_or_create_telemetry_state()
    org = Organization.objects.create(name="Example Org")
    older = User.objects.create_user(
        email="older@example.com",
        name="Older",
        password="password",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
    )
    newer = User.objects.create_user(
        email="newer@example.com",
        name="Newer",
        password="password",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
    )
    OrganizationMembership.objects.bulk_create(
        [
            OrganizationMembership(
                user=older,
                organization=org,
                role=OrganizationRoles.ADMIN,
                level=Level.ADMIN,
                is_active=True,
            ),
            OrganizationMembership(
                user=newer,
                organization=org,
                role=OrganizationRoles.ADMIN,
                level=Level.ADMIN,
                is_active=True,
            ),
        ]
    )
    older.last_login = timezone.now()
    older.save(update_fields=["last_login"])
    newer.last_login = timezone.now() - timedelta(days=1)
    newer.save(update_fields=["last_login"])

    payload = build_full_registration_payload(state.instance_id)

    assert payload is not None
    assert [user["email"] for user in payload["users"]] == [
        "older@example.com",
        "newer@example.com",
    ]


@pytest.mark.django_db
def test_registration_excludes_active_non_admin_users(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_SHARE_ADMIN_EMAILS", "true")
    state = get_or_create_telemetry_state()
    org = Organization.objects.create(name="Example Org")
    admin = User.objects.create_user(
        email="admin@example.com",
        name="Admin",
        password="password",
        organization=org,
        organization_role=OrganizationRoles.ADMIN,
    )
    member = User.objects.create_user(
        email="member@example.com",
        name="Member",
        password="password",
        organization=org,
        organization_role=OrganizationRoles.MEMBER,
    )
    OrganizationMembership.objects.bulk_create(
        [
            OrganizationMembership(
                user=admin,
                organization=org,
                role=OrganizationRoles.ADMIN,
                level=Level.ADMIN,
                is_active=True,
            ),
            OrganizationMembership(
                user=member,
                organization=org,
                role=OrganizationRoles.MEMBER,
                level=Level.MEMBER,
                is_active=True,
            ),
        ]
    )

    payload = build_full_registration_payload(state.instance_id)

    assert payload is not None
    assert [user["email"] for user in payload["users"]] == ["admin@example.com"]


def test_cycle_failures_are_silent():
    with patch(
        "tfc.deployment_telemetry.sender._run_telemetry_cycle",
        side_effect=RuntimeError("boom"),
    ):
        assert run_telemetry_cycle() == {
            "sent": False,
            "error": "internal_error",
        }


def test_signup_hook_starts_non_daemon_registration_thread_without_joining():
    with (
        patch(
            "tfc.deployment_telemetry.config.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("threading.Thread") as thread,
    ):
        _fire_deployment_telemetry_registration()

    assert "daemon" not in thread.call_args.kwargs
    thread.return_value.start.assert_called_once()
    thread.return_value.join.assert_not_called()


def test_prune_expired_windows_respects_retention_cap(telemetry_buffer_dir):
    """A window older than BUFFER_RETENTION_DAYS is dropped; a fresh one
    survives. Pins the 30-day cap so a regression that drops the constant
    or inverts the comparison is caught."""
    telemetry_buffer_dir.mkdir(parents=True, exist_ok=True)
    old_window = telemetry_buffer_dir / "old.json"
    fresh_window = telemetry_buffer_dir / "fresh.json"
    old_window.write_text("{}", encoding="utf-8")
    fresh_window.write_text("{}", encoding="utf-8")

    now = datetime.now(UTC)
    old_mtime = (now - timedelta(days=BUFFER_RETENTION_DAYS + 1)).timestamp()
    fresh_mtime = (now - timedelta(days=BUFFER_RETENTION_DAYS - 1)).timestamp()
    os.utime(old_window, (old_mtime, old_mtime))
    os.utime(fresh_window, (fresh_mtime, fresh_mtime))

    removed = prune_expired_windows(now=now)

    assert removed == 1
    assert not old_window.exists()
    assert fresh_window.exists()


def test_ch_counts_queries_use_final_and_is_deleted_predicate():
    """The CH ``spans`` table is a ReplacingMergeTree; correctness depends
    on ``FINAL`` and ``is_deleted = 0`` on every read. Pin the predicates
    against the source so a future SQL edit can't quietly drop one."""
    import inspect

    from tfc.deployment_telemetry import ch_counts

    source = inspect.getsource(ch_counts)
    for fragment in ("FROM spans FINAL", "is_deleted = 0"):
        # 3 = count_spans + count_traces + ingesting_project_ids
        assert source.count(fragment) >= 3, fragment


@pytest.mark.django_db
def test_corrupt_buffer_window_logs_before_delete(telemetry_buffer_dir):
    """A buffered window with a malformed ``instance_id`` is unsendable;
    the flush path drops it but must log first so a later "missing window"
    investigation has a trail."""
    state = get_or_create_telemetry_state()
    state.instance_secret = "test-secret"
    state.save(update_fields=["instance_secret"])

    telemetry_buffer_dir.mkdir(parents=True, exist_ok=True)
    corrupt_window = telemetry_buffer_dir / f"{state.instance_id}_corrupt.json"
    corrupt_window.write_text('{"instance_id": "not-a-uuid"}', encoding="utf-8")

    with patch("tfc.deployment_telemetry.sender.logger.warning") as warning:
        sent_count, flush_complete = _flush_buffer()

    assert sent_count == 0
    assert flush_complete is True
    assert not corrupt_window.exists()
    assert any(
        call.args and call.args[0] == "deployment_telemetry_buffer_corrupt"
        for call in warning.call_args_list
    )


@pytest.mark.django_db
def test_reregistration_signs_the_posted_body(monkeypatch):
    from tfc.deployment_telemetry.transport import SIGNATURE_HEADER, compute_signature

    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")
    User.objects.create_user(
        email="admin@example.com",
        name="Admin",
        password="password",
    )
    state = get_or_create_telemetry_state()
    state.registered_at = timezone.now()
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.MINIMAL_DISABLED
    state.instance_secret = "synthetic-registration-fixture"
    state.save()
    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.transport.requests.post",
            return_value=MagicMock(
                status_code=200,
                json=MagicMock(return_value={"instance_secret": state.instance_secret}),
            ),
        ) as post,
    ):
        ensure_registration()
    post.assert_called_once()
    assert post.call_args.args[0].endswith("/telemetry/register/")
    sent = post.call_args.kwargs
    assert SIGNATURE_HEADER in sent["headers"]
    assert sent["headers"][SIGNATURE_HEADER] == compute_signature(
        state.instance_secret, sent["data"]
    )


@pytest.fixture(autouse=True)
def _drain_telemetry_background_threads():
    from tfc.deployment_telemetry import events as telemetry_events
    from tfc.deployment_telemetry.sender import _fallback_heartbeat_state

    def _join_active() -> None:
        with telemetry_events._flush_thread_lock:
            flush_thread = telemetry_events._flush_thread
        if flush_thread is not None and flush_thread.is_alive():
            flush_thread.join(timeout=10)
        with _fallback_heartbeat_state.lock:
            fallback_thread = _fallback_heartbeat_state.thread
        if fallback_thread is not None and fallback_thread.is_alive():
            fallback_thread.join(timeout=10)
        _reset_fallback_heartbeat_state()

    _join_active()
    yield
    _join_active()


@pytest.mark.parametrize(
    ("env_updates",),
    [
        ({"FUTURE_AGI_TELEMETRY_DISABLED": "true"},),
        ({"DO_NOT_TRACK": "1"},),
        ({"FUTURE_AGI_ANALYTICS": "false"},),
    ],
)
def test_fallback_heartbeat_respects_opt_out_flags(monkeypatch, env_updates):
    _reset_fallback_heartbeat_state()
    for key, val in env_updates.items():
        monkeypatch.setenv(key, val)

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        assert maybe_trigger_fallback_heartbeat() is False

    thread.assert_not_called()


def test_fallback_heartbeat_skips_cloud_deployment():
    _reset_fallback_heartbeat_state()
    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=False,
        ),
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        assert maybe_trigger_fallback_heartbeat() is False

    thread.assert_not_called()


@pytest.mark.django_db
def test_fallback_heartbeat_triggers_for_registered_install_with_no_heartbeat():
    _reset_fallback_heartbeat_state()
    state = get_or_create_telemetry_state()
    state.registered_at = timezone.now() - timedelta(minutes=10)
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    state.instance_secret = "test-secret"
    state.save()

    now = datetime(2026, 6, 7, 13, 0, tzinfo=UTC)
    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.logger.warning") as warning,
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        assert maybe_trigger_fallback_heartbeat(now=now) is True

    thread.assert_called_once()
    assert thread.call_args.kwargs["daemon"] is True
    thread.return_value.start.assert_called_once()
    state.refresh_from_db()
    assert state.last_heartbeat_attempt_at == now
    assert any(
        call.args
        and call.args[0] == "deployment_telemetry_heartbeat_fallback_triggered"
        and call.kwargs.get("reason") == "never_sent"
        and call.kwargs.get("has_secret") is True
        for call in warning.call_args_list
    )


@pytest.mark.django_db
def test_fallback_heartbeat_triggers_when_schedule_overdue():
    _reset_fallback_heartbeat_state()
    now = datetime(2026, 6, 7, 13, 0, tzinfo=UTC)
    state = get_or_create_telemetry_state()
    state.registered_at = now - timedelta(days=2)
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    state.instance_secret = "test-secret"
    state.last_heartbeat_at = now - timedelta(hours=8)
    state.last_heartbeat_window_end = datetime(2026, 6, 7, 6, 0, tzinfo=UTC)
    state.save()

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.logger.warning") as warning,
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        assert maybe_trigger_fallback_heartbeat(now=now) is True

    thread.assert_called_once()
    assert any(
        call.args
        and call.args[0] == "deployment_telemetry_heartbeat_fallback_triggered"
        and call.kwargs.get("reason") == "schedule_overdue"
        for call in warning.call_args_list
    )


@pytest.mark.django_db
def test_fallback_heartbeat_skips_when_current_window_already_sent():
    _reset_fallback_heartbeat_state()
    now = datetime(2026, 6, 7, 13, 0, tzinfo=UTC)
    state = get_or_create_telemetry_state()
    state.registered_at = now - timedelta(days=1)
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    state.instance_secret = "test-secret"
    state.last_heartbeat_at = now - timedelta(hours=1)
    state.last_heartbeat_window_end = datetime(2026, 6, 7, 12, 0, tzinfo=UTC)
    state.save()

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        assert maybe_trigger_fallback_heartbeat(now=now) is False

    thread.assert_not_called()


@pytest.mark.django_db
def test_fallback_heartbeat_skips_while_schedule_within_interval_plus_jitter():
    _reset_fallback_heartbeat_state()
    now = datetime(2026, 6, 7, 12, 10, tzinfo=UTC)
    state = get_or_create_telemetry_state()
    state.registered_at = now - timedelta(days=1)
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    state.instance_secret = "test-secret"
    # Previous heartbeat ran 6h10m ago, still inside 6h + 30m jitter window.
    state.last_heartbeat_at = now - timedelta(hours=6, minutes=10)
    state.last_heartbeat_window_end = datetime(2026, 6, 7, 6, 0, tzinfo=UTC)
    state.save()

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        assert maybe_trigger_fallback_heartbeat(now=now) is False

    thread.assert_not_called()


@pytest.mark.django_db
def test_fallback_heartbeat_rate_limited_in_process_and_across_workers():
    _reset_fallback_heartbeat_state()
    now = datetime(2026, 6, 7, 17, 50, tzinfo=UTC)
    state = get_or_create_telemetry_state()
    state.registered_at = now - timedelta(hours=1)
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    state.instance_secret = "test-secret"
    state.save()

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        thread.return_value.is_alive.return_value = False
        # First attempt in the [06:00, 12:00) window (at 17:50, window_end=12:00).
        assert maybe_trigger_fallback_heartbeat(now=now) is True
        # Second call inside in-process cooldown is suppressed immediately.
        assert maybe_trigger_fallback_heartbeat(now=now + timedelta(minutes=1)) is False
        # Another worker in the same window is suppressed even if it bypasses in-process cooldown.
        _reset_fallback_heartbeat_state()
        assert maybe_trigger_fallback_heartbeat(now=now + timedelta(minutes=5)) is False
        # Right across the next window boundary (18:00, window_end=18:00), DB retry gap still suppresses.
        _reset_fallback_heartbeat_state()
        assert (
            maybe_trigger_fallback_heartbeat(
                now=now + timedelta(seconds=FALLBACK_HEARTBEAT_RETRY_SECONDS - 60)
            )
            is False
        )
        # Once both the next window starts and DB retry gap passes, another worker may run.
        _reset_fallback_heartbeat_state()
        assert (
            maybe_trigger_fallback_heartbeat(
                now=now + timedelta(seconds=FALLBACK_HEARTBEAT_RETRY_SECONDS + 1)
            )
            is True
        )

    assert thread.call_count == 2


@pytest.mark.django_db
@pytest.mark.parametrize("status_code", [400, 401, 403, 422])
def test_fallback_heartbeat_does_not_rerun_same_window_after_4xx_or_auth_failure(
    telemetry_buffer_dir,
    status_code,
):
    _reset_fallback_heartbeat_state()
    now = datetime(2026, 6, 7, 13, 0, tzinfo=UTC)
    state = get_or_create_telemetry_state()
    state.registered_at = now - timedelta(days=2)
    state.registration_kind = DeploymentTelemetryState.RegistrationKind.FULL
    state.instance_secret = "test-secret"
    state.last_heartbeat_at = now - timedelta(hours=8)
    state.last_heartbeat_window_end = datetime(2026, 6, 7, 6, 0, tzinfo=UTC)
    state.save()

    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch(
            "tfc.deployment_telemetry.sender.collect_counts",
            return_value={"active_users_count": 1},
        ),
        patch(
            "tfc.deployment_telemetry.sender.compute_previous_utc_window",
            return_value=(
                datetime(2026, 6, 7, 6, 0, tzinfo=UTC),
                datetime(2026, 6, 7, 12, 0, tzinfo=UTC),
            ),
        ),
        patch(
            "tfc.deployment_telemetry.sender.django_timezone.now",
            return_value=now,
        ),
        patch(
            "tfc.deployment_telemetry.transport.requests.post",
            return_value=MagicMock(status_code=status_code),
        ),
        patch("tfc.deployment_telemetry.transport.time.sleep"),
    ):
        result = run_telemetry_cycle()

    assert result["sent"] is False
    state.refresh_from_db()
    assert state.last_heartbeat_attempt_at == now
    assert state.last_heartbeat_window_end == datetime(2026, 6, 7, 6, 0, tzinfo=UTC)
    if status_code in (400, 422):
        assert list(telemetry_buffer_dir.glob("*.json")) == []
    else:
        assert len(list(telemetry_buffer_dir.glob("*.json"))) == 1

    # Even after FALLBACK_HEARTBEAT_RETRY_SECONDS and across worker processes,
    # the fallback must not re-run the same [06:00, 12:00) window (window_end=12:00).
    with (
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender.threading.Thread") as thread,
    ):
        _reset_fallback_heartbeat_state()
        assert (
            maybe_trigger_fallback_heartbeat(
                now=now + timedelta(seconds=FALLBACK_HEARTBEAT_RETRY_SECONDS + 60)
            )
            is False
        )
        _reset_fallback_heartbeat_state()
        assert maybe_trigger_fallback_heartbeat(now=now + timedelta(hours=3)) is False
        thread.assert_not_called()

        # Once the next UTC window opens (18:00 -> window_end=18:00), a new attempt is allowed.
        _reset_fallback_heartbeat_state()
        next_window_now = datetime(2026, 6, 7, 19, 0, tzinfo=UTC)
        assert maybe_trigger_fallback_heartbeat(now=next_window_now) is True
        thread.assert_called_once()


@pytest.mark.django_db
def test_flush_buffer_logs_unauthorized_warning_on_401(telemetry_buffer_dir):
    state = get_or_create_telemetry_state()
    state.instance_secret = "stale-secret"
    state.save(update_fields=["instance_secret"])
    window_start = datetime(2026, 6, 7, 0, tzinfo=UTC)
    window_end = datetime(2026, 6, 7, 6, tzinfo=UTC)
    payload = build_heartbeat_payload(
        state.instance_id,
        window_start,
        window_end,
        {"active_users_count": 1},
    )
    path = store_window(window_start, window_end, payload)

    with (
        patch(
            "tfc.deployment_telemetry.transport.requests.post",
            return_value=MagicMock(status_code=401),
        ),
        patch("tfc.deployment_telemetry.transport.time.sleep"),
        patch("tfc.deployment_telemetry.sender.logger.warning") as warning,
    ):
        sent_count, flush_complete = _flush_buffer()

    assert (sent_count, flush_complete) == (0, False)
    assert path.exists()
    assert any(
        call.args
        and call.args[0] == "deployment_telemetry_heartbeat_unauthorized"
        and call.kwargs.get("status_code") == 401
        for call in warning.call_args_list
    )


def test_attempt_registration_triggers_fallback_heartbeat_when_full():
    with (
        patch("tfc.deployment_telemetry.sender.close_old_connections"),
        patch(
            "tfc.deployment_telemetry.sender.is_self_hosted_deployment",
            return_value=True,
        ),
        patch("tfc.deployment_telemetry.sender._log_disclosure"),
        patch(
            "tfc.deployment_telemetry.sender.ensure_registration",
            return_value=(True, uuid4()),
        ),
        patch(
            "tfc.deployment_telemetry.sender.maybe_trigger_fallback_heartbeat",
        ) as fallback,
    ):
        assert attempt_registration() is True

    fallback.assert_called_once_with()
