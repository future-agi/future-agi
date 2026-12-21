from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from tfc.deployment_telemetry.config import get_telemetry_buffer_dir
from tfc.deployment_telemetry.event_buffer import (
    load_event,
    pending_events,
    store_event,
)
from tfc.deployment_telemetry.events import (
    build_event,
    flush_events,
    record_event,
    record_request_event,
)
from tfc.deployment_telemetry.transport import compute_signature


@pytest.fixture(autouse=True)
def event_buffer_dir(monkeypatch, tmp_path):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_BUFFER_DIR", str(tmp_path / "telemetry"))
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.is_self_hosted_deployment", lambda: True
    )
    monkeypatch.setenv("FUTURE_AGI_ANALYTICS", "true")
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "false")


def test_event_contract_is_actor_aware_and_content_free():
    raw_org_id = "11111111-2222-3333-4444-555555555555"
    raw_ws_id = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    event = build_event(
        "actor_request_completed",
        instance_id=uuid4(),
        actor_type="agent",
        actor_id="agent-123",
        source="agent",
        organization_id=raw_org_id,
        workspace_id=raw_ws_id,
        properties={"method": "POST", "route": "agent_run", "status_code": 200},
    )

    assert event["actor_type"] == "agent"
    assert event["source"] == "agent"
    assert event["organization_id"].startswith("org:")
    assert event["workspace_id"].startswith("ws:")
    assert raw_org_id not in json.dumps(event)
    assert raw_ws_id not in json.dumps(event)
    assert "prompt" not in json.dumps(event)
    assert "completion" not in json.dumps(event)

    with pytest.raises(ValueError, match="unsupported event properties"):
        build_event(
            "actor_request_completed",
            instance_id=uuid4(),
            actor_type="agent",
            actor_id="agent-123",
            source="agent",
            properties={"request_body": "secret"},
        )


def test_event_outbox_is_durable_and_deduplicated():
    event = build_event(
        "user_logged_in",
        instance_id=uuid4(),
        actor_type="human_user",
        actor_id="user-1",
        source="web",
    )
    first = store_event(event)
    second = store_event(event)

    assert first == second
    assert pending_events() == [first]
    assert load_event(first) == event


def test_event_outbox_isolated_by_instance_id():
    first_instance = uuid4()
    second_instance = uuid4()
    first = store_event(
        build_event(
            "user_logged_in",
            instance_id=first_instance,
            actor_type="human_user",
            actor_id="user-1",
            source="web",
        )
    )
    second = store_event(
        build_event(
            "user_logged_in",
            instance_id=second_instance,
            actor_type="human_user",
            actor_id="user-2",
            source="web",
        )
    )

    assert first != second
    assert pending_events(instance_id=first_instance) == [first]
    assert pending_events(instance_id=second_instance) == [second]


def test_legacy_event_for_same_instance_is_migrated():
    instance_id = uuid4()
    event = build_event(
        "user_logged_in",
        instance_id=instance_id,
        actor_type="human_user",
        actor_id="user-1",
        source="web",
    )
    event_dir = get_telemetry_buffer_dir() / "events"
    event_dir.mkdir(parents=True)
    legacy = event_dir / f"event-{event['event_id']}.json"
    legacy.write_text(json.dumps(event), encoding="utf-8")

    scoped = store_event(event)

    assert scoped.exists()
    assert not legacy.exists()
    assert pending_events(instance_id=instance_id) == [scoped]


def test_event_outbox_supports_concurrent_writers():
    instance_id = uuid4()

    def write(index):
        return store_event(
            build_event(
                "user_logged_in",
                instance_id=instance_id,
                actor_type="human_user",
                actor_id=f"user-{index}",
                source="web",
            )
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(write, range(8)))

    assert len(set(paths)) == 8
    assert len(pending_events()) == 8


@pytest.mark.django_db
def test_event_flush_end_to_end_signs_and_deletes_outbox(monkeypatch):
    instance_id = uuid4()
    secret = "test-secret"
    event = build_event(
        "first_trace_received",
        instance_id=instance_id,
        actor_type="api_key",
        actor_id="key-1",
        source="sdk",
    )

    # Queue through the public API while keeping the DB boundary explicit.
    state = {"instance_id": instance_id, "instance_secret": secret}
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.get_or_create_telemetry_state",
        lambda: SimpleNamespace(instance_id=instance_id),
    )
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.DeploymentTelemetryState.objects.values",
        lambda *args: SimpleNamespace(first=lambda: state),
    )
    with patch("tfc.deployment_telemetry.events._schedule_flush"):
        assert record_event(
            "first_trace_received",
            actor_type="api_key",
            actor_id="key-1",
            source="sdk",
        )

    captured = {}

    def fake_post(url, data, headers, timeout):
        captured.update(url=url, data=data, headers=headers)
        assert headers["X-FAGI-Telemetry-Signature"] == compute_signature(secret, data)
        payload = json.loads(data)
        assert payload["instance_id"] == str(instance_id)
        assert payload["events"][0]["event_name"] == event["event_name"]
        return SimpleNamespace(status_code=202, json=lambda: {"status": "ok"})

    with patch("tfc.deployment_telemetry.transport.requests.post", fake_post):
        assert flush_events() == 1

    assert pending_events() == []
    assert captured["url"].endswith("/telemetry/events/")


@pytest.mark.django_db
def test_shared_local_outbox_flushes_only_the_current_instance(monkeypatch):
    """Two bare-metal installs may share the historical default temp path.

    A flush must sign and delete only the current install's events; the other
    install's durable outbox remains available for its own sender.
    """
    instance_a = uuid4()
    instance_b = uuid4()
    event_a = build_event(
        "user_logged_in",
        instance_id=instance_a,
        actor_type="human_user",
        actor_id="user-a",
        source="web",
    )
    event_b = build_event(
        "user_logged_in",
        instance_id=instance_b,
        actor_type="human_user",
        actor_id="user-b",
        source="web",
    )
    store_event(event_a)
    store_event(event_b)

    state = {"instance_id": instance_a, "instance_secret": "secret-a"}
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.DeploymentTelemetryState.objects.values",
        lambda *args: SimpleNamespace(first=lambda: state),
    )
    captured = []

    def fake_post(url, data, headers, timeout):
        captured.append(json.loads(data))
        return SimpleNamespace(status_code=202, json=lambda: {"status": "ok"})

    with patch("tfc.deployment_telemetry.transport.requests.post", fake_post):
        assert flush_events() == 1

    assert [payload["instance_id"] for payload in captured] == [str(instance_a)]
    assert [event["instance_id"] for event in captured[0]["events"]] == [
        str(instance_a)
    ]
    assert pending_events(instance_id=instance_a) == []
    assert len(pending_events(instance_id=instance_b)) == 1


def test_opt_out_drops_events_without_network(monkeypatch):
    monkeypatch.setenv("FUTURE_AGI_TELEMETRY_DISABLED", "true")
    with patch("tfc.deployment_telemetry.events._store_event") as store:
        assert (
            record_event(
                "user_created",
                actor_type="human_user",
                actor_id="user-1",
                source="system",
            )
            is False
        )
    store.assert_not_called()


def test_request_events_reuse_cached_install_id(monkeypatch):
    state = SimpleNamespace(instance_id=uuid4())
    state_calls = []
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.get_or_create_telemetry_state",
        lambda: state_calls.append(state) or state,
    )
    with patch("tfc.deployment_telemetry.events._schedule_flush"):
        assert record_event(
            "user_logged_in",
            actor_type="human_user",
            actor_id="user-1",
            source="web",
        )
        assert record_event(
            "user_logged_in",
            actor_type="human_user",
            actor_id="user-2",
            source="web",
        )

    assert len(state_calls) == 1


def test_request_event_attributes_api_key_actor_without_request_body():
    request = SimpleNamespace(
        path="/api/agent/run",
        method="POST",
        META={"HTTP_USER_AGENT": "futureagi-cli/1.0"},
        org_api_key=SimpleNamespace(id=42),
        user=SimpleNamespace(is_authenticated=True, id=7),
        organization=SimpleNamespace(id=9),
        workspace=SimpleNamespace(id=11),
        resolver_match=SimpleNamespace(route="api/agent/run"),
    )
    response = SimpleNamespace(status_code=201)
    with patch(
        "tfc.deployment_telemetry.events.record_event", return_value=True
    ) as record:
        assert record_request_event(request, response, 12.5)

    kwargs = record.call_args.kwargs
    assert kwargs["actor_type"] == "api_key"
    assert kwargs["source"] == "cli"
    assert kwargs["properties"]["method"] == "POST"
    assert "body" not in kwargs["properties"]


@pytest.mark.parametrize("status_code", [404, 410])
@pytest.mark.django_db
def test_flush_pauses_six_hours_on_404_and_410_keeping_events_queued(
    monkeypatch, status_code
):
    from tfc.deployment_telemetry.event_buffer import load_backoff
    from tfc.deployment_telemetry.models import DeploymentTelemetryState
    from tfc.deployment_telemetry.transport import TelemetryResponse

    instance_id = uuid4()
    DeploymentTelemetryState.objects.all().delete()
    DeploymentTelemetryState.objects.create(
        instance_id=instance_id,
        instance_secret="secret-for-backoff-test",
    )
    store_event(
        build_event(
            "user_created",
            instance_id=instance_id,
            actor_type="human_user",
            actor_id="user-1",
            source="system",
        )
    )
    now = 1_700_000_000.0
    monkeypatch.setattr("tfc.deployment_telemetry.events.time.time", lambda: now)

    calls = []

    def _fake_post(_self, _path, _payload):
        calls.append(status_code)
        return TelemetryResponse(ok=False, status_code=status_code)

    with patch(
        "tfc.deployment_telemetry.events.TelemetryClient.post", new=_fake_post
    ):
        assert flush_events() == 0
        # Second flush inside the 6-hour pause must make zero network calls.
        assert flush_events() == 0

    assert len(calls) == 1
    assert len(pending_events(instance_id=instance_id)) == 1
    backoff = load_backoff(instance_id)
    assert backoff["next_attempt_at"] == pytest.approx(now + 6 * 3600)
    assert backoff["failures"] == 1


@pytest.mark.django_db
def test_flush_honours_429_retry_after_and_clears_pause_on_success(monkeypatch):
    from tfc.deployment_telemetry.event_buffer import load_backoff
    from tfc.deployment_telemetry.models import DeploymentTelemetryState
    from tfc.deployment_telemetry.transport import TelemetryResponse

    instance_id = uuid4()
    DeploymentTelemetryState.objects.all().delete()
    DeploymentTelemetryState.objects.create(
        instance_id=instance_id,
        instance_secret="secret-for-429-test",
    )
    store_event(
        build_event(
            "user_logged_in",
            instance_id=instance_id,
            actor_type="human_user",
            actor_id="user-1",
            source="web",
        )
    )
    clock = [1_700_000_000.0]
    monkeypatch.setattr("tfc.deployment_telemetry.events.time.time", lambda: clock[0])

    responses = iter(
        [
            TelemetryResponse(ok=False, status_code=429, retry_after=120.0),
            TelemetryResponse(ok=True, status_code=200),
        ]
    )
    with patch(
        "tfc.deployment_telemetry.events.TelemetryClient.post",
        side_effect=lambda *_a, **_k: next(responses),
    ):
        assert flush_events() == 0
        assert load_backoff(instance_id)["next_attempt_at"] == pytest.approx(
            clock[0] + 120.0
        )
        # Still paused at +60s.
        clock[0] += 60.0
        assert flush_events() == 0
        # Resumes after Retry-After elapses and clears the pause on success.
        clock[0] += 61.0
        assert flush_events() == 1

    assert load_backoff(instance_id) == {}
    assert pending_events(instance_id=instance_id) == []


def test_compute_backoff_seconds_scales_by_failure_class():
    from tfc.deployment_telemetry.events import _compute_backoff_seconds

    assert _compute_backoff_seconds(404, 1) == 6 * 3600
    assert _compute_backoff_seconds(410, 1) == 6 * 3600
    assert _compute_backoff_seconds(429, 1, retry_after=45.0) == 45.0
    assert _compute_backoff_seconds(400, 1) == 60.0
    assert _compute_backoff_seconds(400, 2) == 120.0
    assert _compute_backoff_seconds(400, 20) == 6 * 3600
    assert _compute_backoff_seconds(503, 1) == 15.0
    assert _compute_backoff_seconds(503, 2) == 30.0
    assert _compute_backoff_seconds(None, 20) == 15 * 60
