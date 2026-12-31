"""
Tests for the Redis reconnect in tfc/utils/distributed_state.py.

Redis and the clock are fakes, so no server is needed.
"""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec, module_from_spec
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from redis.exceptions import RedisError


class FakeServer:
    """A Redis server that can be down; counts the clients created for it."""

    def __init__(self):
        self.up = True
        self.data = {}
        self.connects = 0
        self.on_connect = lambda: None

    def from_url(self, url, **kwargs):
        self.connects += 1
        self.on_connect()
        return FakeClient(self)


class FakeClient:
    """The Redis commands the tracker uses; it is also its own pipeline."""

    def __init__(self, server):
        self._server = server

    def _data(self):
        if not self._server.up:
            raise RedisError("connection refused")
        return self._server.data

    def ping(self):
        self._data()
        return True

    def get(self, key):
        return self._data().get(key)

    def set(self, key, value, ex=None, nx=False):
        data = self._data()
        if nx and key in data:
            return None
        data[key] = value
        return True

    def delete(self, key):
        return int(self._data().pop(key, None) is not None)

    def exists(self, key):
        return int(key in self._data())

    def publish(self, channel, message):
        self._data()
        return 1

    def scan_iter(self, pattern, count=None):
        return list(self._data())

    def multi(self):
        self._data()

    def transaction(self, func, *watches, value_from_callable=False):
        return func(self)


@pytest.fixture
def distributed_state():
    """
    A private copy of the module.

    The module connects a tracker to Redis when it runs, so it runs here with a
    fake. The copy is not in sys.modules, so other tests never see it.
    """
    spec = find_spec("tfc.utils.distributed_state")
    module = module_from_spec(spec)
    with patch("redis.from_url", FakeServer().from_url):
        spec.loader.exec_module(module)
    return module


@pytest.fixture
def server(monkeypatch):
    server = FakeServer()
    monkeypatch.setattr("redis.from_url", server.from_url)
    return server


@pytest.fixture
def clock(distributed_state, monkeypatch):
    clock = SimpleNamespace(
        now=100.0,
        time=time.time,
        cooldown=distributed_state.RECONNECT_COOLDOWN_SECONDS,
    )
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(distributed_state, "time", clock)
    return clock


@pytest.fixture
def tracker(distributed_state, server, clock):
    """A tracker created while Redis was down; Redis has recovered since."""
    server.up = False
    tracker = distributed_state.DistributedEvaluationTracker()
    server.up = True
    assert server.connects == 1
    return tracker


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        pytest.param(lambda t: t.get("missing", strict=True), None, id="get"),
        pytest.param(lambda t: t.set("new", "value"), True, id="set"),
        pytest.param(lambda t: t.delete("7"), True, id="delete"),
        pytest.param(lambda t: t.is_running(7), True, id="is_running"),
        pytest.param(lambda t: t.publish("channel", "hi"), 1, id="publish"),
        pytest.param(lambda t: t.is_reachable(), True, id="is_reachable"),
        pytest.param(lambda t: t.mark_running(8), True, id="mark_running"),
        pytest.param(lambda t: t.refresh_running(7), True, id="refresh_running"),
        pytest.param(lambda t: t.request_cancel(7), True, id="request_cancel"),
        pytest.param(
            lambda t: t.mark_completed(7, run_token="A"), True, id="mark_completed"
        ),
        pytest.param(
            lambda t: [info.task_id for info in t.get_all_running()],
            ["7"],
            id="get_all_running",
        ),
        pytest.param(lambda t: t.cleanup_stale(), 1, id="cleanup_stale"),
    ],
)
def test_first_call_after_the_cooldown_reconnects(
    distributed_state, server, clock, tracker, call, expected
):
    entry = distributed_state.RunningTaskInfo(
        task_id="7",
        instance_id=tracker.instance_id,
        started_at="2020-01-01T00:00:00",
        metadata={"run_token": "A"},
    )
    server.data[tracker._get_key("7")] = json.dumps(entry.to_dict())
    clock.now += clock.cooldown

    assert call(tracker) == expected
    assert server.connects == 2


def test_stop_request_reaches_the_run_after_recovery(server, clock, tracker):
    clock.now += clock.cooldown

    assert tracker.mark_running(7, runner_info={"run_token": "A"})
    assert not tracker.should_cancel(7, "A")
    assert tracker.request_cancel(7)
    assert tracker.should_cancel(7, "A")
    assert server.connects == 2


def test_no_attempt_inside_the_cooldown(server, clock, tracker):
    clock.now += clock.cooldown - 1

    with pytest.raises(RedisError):
        tracker.get("missing", strict=True)
    assert not tracker.is_reachable()
    assert server.connects == 1

    clock.now += 1
    assert tracker.get("missing", strict=True) is None
    assert server.connects == 2


def test_strict_reads_raise_while_redis_stays_down(server, clock, tracker):
    server.up = False

    for connects in (2, 3):
        clock.now += clock.cooldown
        # The first read makes the attempt; its failure starts a new cooldown.
        for _ in range(2):
            with pytest.raises(RedisError):
                tracker.get("missing", strict=True)
        assert tracker.get("missing", "default") == "default"
        assert not tracker.is_reachable()
        assert server.connects == connects


def test_flag_cleared_by_hand_does_not_reconnect(distributed_state, server, clock):
    tracker = distributed_state.DistributedEvaluationTracker()
    tracker._redis_available = False
    clock.now += clock.cooldown * 10

    with pytest.raises(RedisError):
        tracker.get("missing", strict=True)
    assert server.connects == 1


def test_successful_reconnect_clears_the_failure(server, clock, tracker):
    clock.now += clock.cooldown
    assert tracker.is_reachable()

    tracker._redis_available = False
    clock.now += clock.cooldown
    with pytest.raises(RedisError):
        tracker.get("missing", strict=True)
    assert server.connects == 2


def test_other_threads_do_not_wait_for_an_attempt(server, clock, tracker):
    clock.now += clock.cooldown
    seen = []
    pool = ThreadPoolExecutor(max_workers=1)

    def call_from_another_thread():
        seen.append(pool.submit(tracker.is_reachable).result(timeout=5))

    server.on_connect = call_from_another_thread
    with pool:
        assert tracker.is_reachable()

    assert seen == [False]
    assert server.connects == 2
