from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from tfc.deployment_telemetry import events as events_module
from tfc.deployment_telemetry.config import get_telemetry_buffer_dir
from tfc.deployment_telemetry.event_buffer import (
    load_event,
    pending_events,
    prune_events,
    store_event,
)
from tfc.deployment_telemetry.events import (
    build_event,
    flush_events,
    record_event,
    record_event_for_instance,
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


@pytest.mark.django_db
def test_one_installs_pause_does_not_pause_another_sharing_the_dir(monkeypatch):
    from tfc.deployment_telemetry.events import _start_cooldown
    from tfc.deployment_telemetry.transport import TelemetryResponse

    instance_a, instance_b = uuid4(), uuid4()
    store_event(
        build_event(
            "user_logged_in",
            instance_id=instance_b,
            actor_type="human_user",
            actor_id="user-b",
        )
    )
    _start_cooldown(instance_a, TelemetryResponse(ok=False, status_code=404))
    state = {"instance_id": instance_b, "instance_secret": "secret-b"}
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.DeploymentTelemetryState.objects.values",
        lambda *args: SimpleNamespace(first=lambda: state),
    )

    def fake_post(url, data, headers, timeout):
        return SimpleNamespace(status_code=202, json=lambda: {"status": "ok"})

    with patch("tfc.deployment_telemetry.transport.requests.post", fake_post):
        assert flush_events() == 1
    assert _cooldown_file(instance_a).exists()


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


class _Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture
def backoff_env(monkeypatch):
    """One queued event, a registered state, a fake clock and a recording POST."""
    instance_id = uuid4()
    state = {"instance_id": instance_id, "instance_secret": "secret"}
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.DeploymentTelemetryState.objects.values",
        lambda *args: SimpleNamespace(first=lambda: state),
    )
    clock = _Clock()
    monkeypatch.setattr("tfc.deployment_telemetry.events._now", clock)
    # The cooldown cache expires on the same fake clock.
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.time",
        SimpleNamespace(monotonic=lambda: clock.now.timestamp()),
    )
    monkeypatch.setattr("tfc.deployment_telemetry.events._cooldown_cache", None)
    monkeypatch.setattr(
        "tfc.deployment_telemetry.transport.time.sleep", lambda seconds: None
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
    calls = []
    responses = []

    def fake_post(url, data, headers, timeout):
        calls.append(url)
        status, hdrs = responses.pop(0) if len(responses) > 1 else responses[0]
        return SimpleNamespace(
            status_code=status, headers=hdrs, json=lambda: {"status": "ok"}
        )

    with patch("tfc.deployment_telemetry.transport.requests.post", fake_post):
        yield SimpleNamespace(
            clock=clock, calls=calls, responses=responses, instance_id=instance_id
        )


def _cooldown_file(instance_id):
    name = f"events-cooldown-{instance_id}.json"
    return get_telemetry_buffer_dir() / "events" / name


def _cooldown(env):
    return json.loads(_cooldown_file(env.instance_id).read_text("utf-8"))


def _seconds_paused(env):
    until = datetime.fromisoformat(_cooldown(env)["until"])
    return (until - env.clock.now).total_seconds()


@pytest.mark.django_db
def test_404_pauses_events_for_six_hours_and_keeps_outbox(backoff_env):
    backoff_env.responses.append((404, {}))

    assert flush_events() == 0
    assert len(backoff_env.calls) == 1
    assert _seconds_paused(backoff_env) == 6 * 3600
    assert _cooldown(backoff_env)["last_status"] == 404

    backoff_env.clock.advance(3600)
    assert flush_events() == 0
    assert len(backoff_env.calls) == 1
    assert len(pending_events()) == 1

    backoff_env.clock.advance(5 * 3600)
    assert flush_events() == 0
    assert len(backoff_env.calls) == 2


@pytest.mark.django_db
def test_success_clears_cooldown_and_delivers(backoff_env):
    backoff_env.responses.append((410, {}))
    flush_events()
    backoff_env.responses[:] = [(202, {})]
    backoff_env.clock.advance(6 * 3600 + 1)

    assert flush_events() == 1
    assert not _cooldown_file(backoff_env.instance_id).exists()
    assert pending_events() == []


@pytest.mark.django_db
def test_429_honours_retry_after_without_in_request_retry(backoff_env):
    backoff_env.responses.append((429, {"Retry-After": "120"}))

    flush_events()

    assert len(backoff_env.calls) == 1
    assert _seconds_paused(backoff_env) == 120


@pytest.mark.django_db
def test_403_is_not_retried_and_backs_off_exponentially(backoff_env):
    backoff_env.responses.append((403, {}))

    flush_events()
    assert len(backoff_env.calls) == 1
    assert _seconds_paused(backoff_env) == 60
    assert len(pending_events()) == 1

    backoff_env.clock.advance(61)
    flush_events()
    assert len(backoff_env.calls) == 2
    assert _seconds_paused(backoff_env) == 120
    assert _cooldown(backoff_env)["failures"] == 2
    assert len(pending_events()) == 1


@pytest.mark.django_db
@pytest.mark.parametrize("status", [400, 413, 422])
def test_rejected_batch_is_dropped_without_a_pause(backoff_env, monkeypatch, status):
    instance_id = backoff_env.instance_id
    warnings = []
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.logger",
        SimpleNamespace(warning=lambda *a, **kw: warnings.append((a, kw))),
    )
    backoff_env.responses.append((status, {}))
    monkeypatch.setattr(events_module, "EVENT_BATCH_SIZE", 1)
    other = build_event(
        "user_created",
        instance_id=instance_id,
        actor_type="human_user",
        actor_id="user-2",
        source="web",
    )
    store_event(other)
    both = pending_events()
    assert len(both) == 2

    assert flush_events() == 0

    # File order is by random id, so assert on the pair rather than a name.
    remaining = pending_events()
    assert len(remaining) == 1
    assert remaining[0] in both
    assert len(backoff_env.calls) == 1
    # The file only counts the drop; it is not a pause.
    assert _cooldown(backoff_env)["drops"] == 1
    assert _cooldown(backoff_env)["failures"] == 0
    assert _seconds_paused(backoff_env) == 0
    assert len(warnings) == 1
    args, kwargs = warnings[0]
    assert args == ("deployment_telemetry_events_dropped",)
    assert kwargs == {"status_code": status, "count": 1}
    assert "user_" not in repr(warnings)
    assert other["event_id"] not in repr(warnings)

    # Not paused: the next batch goes out on the next flush.
    backoff_env.responses[:] = [(202, {})]
    assert flush_events() == 1
    assert pending_events() == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "seconds"), [(401, 60), (403, 60), (404, 6 * 3600), (410, 6 * 3600)]
)
def test_auth_and_gone_statuses_keep_the_batch(backoff_env, status, seconds):
    backoff_env.responses.append((status, {}))

    flush_events()

    assert len(pending_events()) == 1
    assert _seconds_paused(backoff_env) == seconds


@pytest.mark.django_db
def test_429_keeps_the_batch(backoff_env):
    backoff_env.responses.append((429, {"Retry-After": "90"}))

    flush_events()

    assert len(pending_events()) == 1
    assert _seconds_paused(backoff_env) == 90


@pytest.mark.django_db
def test_5xx_is_retried_in_request_then_backs_off_thirty_seconds(backoff_env):
    backoff_env.responses.append((503, {}))

    flush_events()

    assert len(backoff_env.calls) == 3
    assert _seconds_paused(backoff_env) == 30
    assert len(pending_events()) == 1


@pytest.mark.django_db
def test_cooldown_file_is_honoured_by_a_fresh_flush(backoff_env, monkeypatch):
    _write_cooldown(backoff_env, 90)
    backoff_env.responses.append((202, {}))

    assert flush_events() == 0
    assert backoff_env.calls == []
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events._last_paused_flush",
        backoff_env.clock.now.timestamp(),
    )
    monkeypatch.setattr(events_module, "_flush_thread", None)
    with patch("tfc.deployment_telemetry.events.threading.Thread") as thread:
        record_event_for_instance(
            backoff_env.instance_id,
            "user_created",
            actor_type="system_worker",
            actor_id="x",
        )
    thread.assert_not_called()


def _write_cooldown(env, seconds, status=404, **extra):
    state = {
        "written_at": env.clock.now.isoformat(),
        "until": (env.clock.now + timedelta(seconds=seconds)).isoformat(),
        "failures": 1,
        "last_status": status,
    }
    _cooldown_file(env.instance_id).write_text(
        json.dumps({**state, **extra}), encoding="utf-8"
    )


def test_event_outbox_count_cap_drops_the_oldest(monkeypatch):
    monkeypatch.setattr("tfc.deployment_telemetry.event_buffer.MAX_PENDING_EVENTS", 3)
    instance_id = uuid4()
    base = datetime.now(UTC).timestamp() - 1000
    paths = []
    for index in range(5):
        path = store_event(
            build_event(
                "user_logged_in",
                instance_id=instance_id,
                actor_type="human_user",
                actor_id=f"user-{index}",
            )
        )
        os.utime(path, (base + index, base + index))
        paths.append(path)

    assert prune_events(instance_id=instance_id) == 2

    assert sorted(pending_events(instance_id=instance_id)) == sorted(paths[2:])


@pytest.mark.django_db
def test_prune_runs_while_paused_without_posting(backoff_env):
    (path,) = pending_events()
    old = backoff_env.clock.now.timestamp() - 40 * 86400
    os.utime(path, (old, old))
    _write_cooldown(backoff_env, 3600)
    backoff_env.responses.append((202, {}))

    assert flush_events() == 0

    assert pending_events() == []
    assert backoff_env.calls == []


@pytest.mark.django_db
def test_paused_schedule_starts_one_flush_per_ten_minutes(backoff_env, monkeypatch):
    from tfc.deployment_telemetry import events

    _write_cooldown(backoff_env, 3600)
    monkeypatch.setattr(events, "_last_paused_flush", None)
    ticks = iter([1000.0, 1100.0, 1599.0, 1601.0])
    monkeypatch.setattr(events, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(events, "_events_paused", lambda *args: True)
    monkeypatch.setattr(events, "_flush_thread", None)
    with patch("tfc.deployment_telemetry.events.threading.Thread") as thread:
        thread.return_value.is_alive.return_value = False
        for _ in range(4):
            events._schedule_flush(uuid4())

    assert thread.call_count == 2


@pytest.mark.django_db
def test_a_genuine_pause_ends_one_window_after_it_was_written(backoff_env):
    _write_cooldown(backoff_env, 6 * 3600)
    backoff_env.responses.append((202, {}))

    assert flush_events() == 0
    backoff_env.clock.advance(6 * 3600 - 60)  # the 30s cache has long expired
    assert flush_events() == 0
    assert backoff_env.calls == []
    backoff_env.clock.advance(61)
    assert flush_events() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("written", ["missing", "future", "now"])
def test_cooldown_beyond_its_window_is_expired_not_reclamped(backoff_env, written):
    now = backoff_env.clock.now
    state = {
        "until": (now + timedelta(days=30)).isoformat(),
        "failures": 1,
        "last_status": 404,
    }
    if written != "missing":
        state["written_at"] = (
            now + timedelta(days=30) if written == "future" else now
        ).isoformat()
    _cooldown_file(backoff_env.instance_id).write_text(json.dumps(state), "utf-8")
    backoff_env.responses.append((202, {}))

    assert flush_events() == 1


@pytest.mark.django_db
@pytest.mark.parametrize("garbage", ['{"until": "x"}', "[1]", ""])
def test_corrupt_cooldown_file_is_replaced_by_the_next_failure(backoff_env, garbage):
    _cooldown_file(backoff_env.instance_id).write_text(garbage, "utf-8")
    backoff_env.responses.append((403, {}))

    flush_events()

    assert _cooldown(backoff_env)["failures"] == 1
    assert _seconds_paused(backoff_env) == 60


@pytest.mark.django_db
def test_infinite_failure_count_does_not_abort_the_flush(backoff_env):
    _write_cooldown(backoff_env, 1, failures=float("inf"))
    backoff_env.clock.advance(5)
    backoff_env.responses.append((403, {}))

    flush_events()

    assert _cooldown(backoff_env)["failures"] == 1
    assert _seconds_paused(backoff_env) == 60


@pytest.mark.django_db
@pytest.mark.parametrize("bad", ["corrupt", "infinite"])
def test_drop_replaces_a_bad_cooldown_file_and_returns_cleanly(backoff_env, bad):
    if bad == "corrupt":
        _cooldown_file(backoff_env.instance_id).write_text("{not json", "utf-8")
    else:
        _write_cooldown(backoff_env, 1, failures=float("inf"), drops=float("inf"))
        backoff_env.clock.advance(5)
    backoff_env.responses.append((400, {}))

    assert flush_events() == 0

    # The bad file is gone: a valid record of one drop took its place, with the
    # failure count reset and no pause.
    state = _cooldown(backoff_env)
    assert state["drops"] == 1
    assert state["failures"] == 0
    assert _seconds_paused(backoff_env) == 0
    assert pending_events() == []


def _queue_events(env, count):
    for number in range(count):
        store_event(
            build_event(
                "user_created",
                instance_id=env.instance_id,
                actor_type="human_user",
                actor_id=f"bulk-{number}",
                source="web",
            )
        )


@pytest.mark.django_db
def test_consecutive_drops_are_bounded_then_the_batch_is_kept_and_paused(
    backoff_env, monkeypatch
):
    warnings = []
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.logger",
        SimpleNamespace(warning=lambda *a, **kw: warnings.append((a, kw))),
    )
    monkeypatch.setattr(events_module, "EVENT_BATCH_SIZE", 1)
    _queue_events(backoff_env, 4)  # five events in all
    backoff_env.responses.append((400, {}))

    for dropped in range(1, events_module.MAX_CONSECUTIVE_DROPS + 1):
        assert flush_events() == 0
        assert len(pending_events()) == 5 - dropped
        assert _seconds_paused(backoff_env) == 0
    assert len(backoff_env.calls) == 3

    assert flush_events() == 0
    assert len(backoff_env.calls) == 4
    assert len(pending_events()) == 2  # the fourth batch is kept
    assert _seconds_paused(backoff_env) == 6 * 3600
    assert _cooldown(backoff_env)["last_status"] == 400
    limit = [
        w
        for w in warnings
        if w[0] == ("deployment_telemetry_events_drop_limit_reached",)
    ]
    assert len(limit) == 1
    assert limit[0][1] == {"status_code": 400, "count": 1}

    # Paused: nothing more is posted or deleted.
    assert flush_events() == 0
    assert len(backoff_env.calls) == 4
    assert len(pending_events()) == 2


@pytest.mark.django_db
def test_a_successful_delivery_resets_the_drop_count(backoff_env, monkeypatch):
    monkeypatch.setattr(events_module, "EVENT_BATCH_SIZE", 1)
    _queue_events(backoff_env, 3)  # four events in all
    backoff_env.responses[:] = [(400, {}), (400, {}), (202, {}), (400, {})]

    assert flush_events() == 0
    assert flush_events() == 0
    assert _cooldown(backoff_env)["drops"] == 2
    assert flush_events() == 1
    assert not _cooldown_file(backoff_env.instance_id).exists()
    assert flush_events() == 0

    # Without the reset this would be the fourth drop and would pause instead.
    assert _cooldown(backoff_env)["drops"] == 1
    assert _seconds_paused(backoff_env) == 0
    assert pending_events() == []


@pytest.mark.django_db
def test_each_pause_window_allows_at_most_three_more_drops(backoff_env, monkeypatch):
    monkeypatch.setattr(events_module, "EVENT_BATCH_SIZE", 1)
    _queue_events(backoff_env, 8)  # nine events in all
    backoff_env.responses.append((422, {}))

    for _ in range(4):  # three drops, then the pause
        flush_events()
    assert len(pending_events()) == 6
    assert _seconds_paused(backoff_env) == 6 * 3600

    backoff_env.clock.advance(6 * 3600 + 1)
    for _ in range(4):  # three more drops, then the next pause
        flush_events()
    assert len(backoff_env.calls) == 8
    assert len(pending_events()) == 3
    assert _seconds_paused(backoff_env) == 6 * 3600


@pytest.mark.django_db
def test_cooldown_fifo_is_ignored_without_blocking(backoff_env):
    os.mkfifo(_cooldown_file(backoff_env.instance_id))
    backoff_env.responses.append((202, {}))

    assert flush_events() == 1


@pytest.mark.django_db
def test_stale_cache_does_not_let_another_process_post_after_a_pause(backoff_env):
    from tfc.deployment_telemetry import events

    assert events._events_paused(backoff_env.instance_id) is False  # cached
    _write_cooldown(backoff_env, 3600)  # another process records a pause
    backoff_env.responses.append((202, {}))

    assert flush_events() == 0
    assert backoff_env.calls == []


@pytest.mark.django_db
def test_untrusted_events_dir_means_no_pause_file_is_read_or_written(backoff_env):
    from tfc.deployment_telemetry import events
    from tfc.deployment_telemetry.transport import TelemetryResponse

    path = _cooldown_file(backoff_env.instance_id)
    _write_cooldown(backoff_env, 3600)
    before = path.read_text("utf-8")
    with patch("tfc.deployment_telemetry.events._trusted", return_value=False):
        assert events._events_paused(backoff_env.instance_id, fresh=True) is False
        events._start_cooldown(
            backoff_env.instance_id, TelemetryResponse(ok=False, status_code=400)
        )
        events._clear_cooldown(backoff_env.instance_id)

    assert path.read_text("utf-8") == before
    assert list(path.parent.glob(".*.tmp")) == []


@pytest.mark.django_db
def test_prune_and_cap_run_without_a_signing_secret(backoff_env, monkeypatch):
    monkeypatch.setattr("tfc.deployment_telemetry.event_buffer.MAX_PENDING_EVENTS", 2)
    state = {"instance_id": backoff_env.instance_id, "instance_secret": ""}
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.DeploymentTelemetryState.objects.values",
        lambda *args: SimpleNamespace(first=lambda: state),
    )
    now = datetime.now(UTC).timestamp()
    old = store_event(
        build_event(
            "user_logged_in",
            instance_id=backoff_env.instance_id,
            actor_type="human_user",
            actor_id="old",
        )
    )
    os.utime(old, (now - 40 * 86400, now - 40 * 86400))
    for index in range(3):
        path = store_event(
            build_event(
                "user_logged_in",
                instance_id=backoff_env.instance_id,
                actor_type="human_user",
                actor_id=f"user-{index}",
            )
        )
        os.utime(path, (now - 100 + index, now - 100 + index))
    backoff_env.responses.append((202, {}))

    assert flush_events() == 0

    assert old not in pending_events()
    assert len(pending_events(instance_id=backoff_env.instance_id)) == 2
    assert backoff_env.calls == []


def test_heartbeat_post_ignores_events_cooldown(backoff_env):
    from tfc.deployment_telemetry.events import _start_cooldown
    from tfc.deployment_telemetry.transport import TelemetryClient, TelemetryResponse

    _start_cooldown(uuid4(), TelemetryResponse(ok=False, status_code=404))
    backoff_env.responses.append((202, {}))

    result = TelemetryClient(base_url="https://example.test").post(
        "/telemetry/heartbeat/", {"instance_id": "id"}
    )

    assert result.ok is True
    assert backoff_env.calls == ["https://example.test/telemetry/heartbeat/"]


class _TickingClock(_Clock):
    """A clock that moves on every read, like the real one."""

    def __call__(self):
        self.now += timedelta(microseconds=1)
        return self.now


def _ticking_clock(env, monkeypatch):
    clock = _TickingClock()
    clock.now = env.clock.now
    monkeypatch.setattr("tfc.deployment_telemetry.events._now", clock)
    monkeypatch.setattr(
        "tfc.deployment_telemetry.events.time",
        SimpleNamespace(monotonic=lambda: clock.now.timestamp()),
    )
    return clock


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "headers"),
    [(404, {}), (410, {}), (429, {"Retry-After": str(6 * 3600)})],
)
def test_full_window_pause_holds_when_the_clock_moves_between_reads(
    backoff_env, monkeypatch, status, headers
):
    clock = _ticking_clock(backoff_env, monkeypatch)
    backoff_env.responses.append((status, headers))

    assert flush_events() == 0
    assert len(backoff_env.calls) == 1

    clock.now += timedelta(seconds=31)  # past the in-process cache
    assert flush_events() == 0
    assert len(backoff_env.calls) == 1
    assert len(pending_events()) == 1


@pytest.mark.django_db
def test_drop_limit_pause_holds_when_the_clock_moves_between_reads(
    backoff_env, monkeypatch
):
    clock = _ticking_clock(backoff_env, monkeypatch)
    monkeypatch.setattr(events_module, "EVENT_BATCH_SIZE", 1)
    _queue_events(backoff_env, 4)  # five events in all
    backoff_env.responses.append((400, {}))

    for _ in range(events_module.MAX_CONSECUTIVE_DROPS + 1):
        flush_events()
    assert len(backoff_env.calls) == events_module.MAX_CONSECUTIVE_DROPS + 1
    assert len(pending_events()) == 2

    clock.now += timedelta(seconds=31)
    assert flush_events() == 0
    assert len(backoff_env.calls) == events_module.MAX_CONSECUTIVE_DROPS + 1
    assert len(pending_events()) == 2


@pytest.mark.django_db
def test_capped_5xx_pause_holds_when_the_clock_moves_between_reads(
    backoff_env, monkeypatch
):
    clock = _ticking_clock(backoff_env, monkeypatch)
    # Eight earlier failures, so the next 5xx backoff reaches its one-hour cap.
    events_module._write_cooldown(
        backoff_env.instance_id, seconds=0, failures=8, drops=0, status=503
    )
    backoff_env.responses.append((503, {}))

    assert flush_events() == 0
    posts = len(backoff_env.calls)
    assert posts >= 1

    clock.now += timedelta(seconds=31)
    assert flush_events() == 0
    assert len(backoff_env.calls) == posts
    assert len(pending_events()) == 1
