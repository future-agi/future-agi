"""The job that counts usage is started again when it has ended, and usage that waits
raises an alarm (OME-4351).

The stream is a real one in the test Redis, under a key of its own. The job system
and the billing package are stand-ins: only the state of the job matters here.
"""

import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
import redis
from django.conf import settings
from structlog.testing import capture_logs

from ee.usage.services import usage_counting_check as check
from tfc.temporal.drop_in.decorator import _ACTIVITY_REGISTRY
from tfc.temporal.schedules import ALL_SCHEDULES
from tfc.temporal.schedules.billing import check_usage_counting_activity

# The job closes old database connections around its work, as every job does. Django asks
# an open one for its state then, and an earlier test in the same process may have left one.
pytestmark = [pytest.mark.integration, pytest.mark.django_db]

GROUP = "billing_consumer"
ALARMS = ("usage_counting_job_had_ended", "usage_counting_behind")


@pytest.fixture
def rds():
    """The real test Redis. Unreachable is a failure, never a skip."""
    client = redis.Redis.from_url(settings.REDIS_URL, decode_responses=True)
    client.ping()
    yield client
    client.close()


@pytest.fixture
def counting(rds, monkeypatch):
    """An install that counts usage. ``job`` is the state of the job; ``starts`` and
    ``alarms`` are what the check did."""
    here = SimpleNamespace(
        stream=f"test:usage:{uuid4().hex}",
        job="RUNNING",
        starts=0,
        may_start=True,
        alarms=[],
    )

    def status(workflow_id, timeout_seconds=None):
        assert workflow_id == "usage-consumer-singleton"
        return here.job and {"status_name": here.job}

    def start():
        here.starts += 1
        return here.may_start

    monkeypatch.setattr(settings, "USAGE_EVENTS_ENABLED", True)
    monkeypatch.setitem(
        sys.modules,
        "ee.cloud.billing.consumer",
        SimpleNamespace(CONSUMER_GROUP=GROUP),
    )
    monkeypatch.setattr(check, "_load_usage_consumer_workflow", lambda: object())
    monkeypatch.setattr(check, "get_workflow_status_sync", status)
    monkeypatch.setattr(check, "ensure_usage_consumer_started_sync", start)
    monkeypatch.setattr(check, "get_redis", lambda: rds)
    monkeypatch.setattr(check, "STREAM_KEY", here.stream)
    monkeypatch.setattr(
        check,
        "capture_message",
        lambda name, **kwargs: here.alarms.append((name, kwargs["context"]["billing"])),
    )
    keys = [here.stream, *(f"usage:alarm:{name}" for name in ALARMS)]
    rds.delete(*keys)
    yield here
    rds.delete(*keys)


def _record(rds, stream: str, seconds_ago: int) -> str:
    at = int(time.time() * 1000) - seconds_ago * 1000
    return rds.xadd(stream, {"event_type": "call"}, id=f"{at}-0")


def test_it_runs_every_five_minutes_beside_the_job_and_not_in_its_queue():
    (schedule,) = [s for s in ALL_SCHEDULES if s.schedule_id == "usage-counting-check"]
    assert schedule.interval_seconds == 300
    assert schedule.queue != "default"
    assert _ACTIVITY_REGISTRY[schedule.activity_name]["queue"] == schedule.queue


@pytest.mark.parametrize("state", ["FAILED", "TERMINATED", "TIMED_OUT"])
def test_a_job_that_has_ended_is_started_again_and_reported(counting, state):
    counting.job = state
    assert check_usage_counting_activity()["job"] == state
    assert counting.starts == 1
    assert counting.alarms == [
        ("usage_counting_job_had_ended", {"job": state, "started_again": True})
    ]


def test_the_alarm_says_when_the_job_could_not_be_started(counting):
    counting.job, counting.may_start = "FAILED", False
    check_usage_counting_activity()
    ((_, said),) = counting.alarms
    assert said["started_again"] is False


def test_a_job_that_was_never_started_is_started_without_an_alarm(counting):
    counting.job = None
    check_usage_counting_activity()
    assert (counting.starts, counting.alarms) == (1, [])


def test_a_running_job_is_left_alone_and_an_empty_stream_is_no_alarm(counting):
    looked = {"checked": True, "job": "RUNNING", "waiting_seconds": 0}
    assert check_usage_counting_activity() == looked
    assert (counting.starts, counting.alarms) == (0, [])


def test_usage_that_nobody_reads_raises_the_alarm_although_the_job_runs(counting, rds):
    rds.xgroup_create(counting.stream, GROUP, id="0", mkstream=True)
    # Counted long ago: it stays in the stream and is no longer waiting.
    counted = _record(rds, counting.stream, 9000)
    rds.xreadgroup(GROUP, "worker", {counting.stream: ">"})
    rds.xack(counting.stream, GROUP, counted)
    assert check_usage_counting_activity()["waiting_seconds"] == 0

    _record(rds, counting.stream, 400)
    _record(rds, counting.stream, 10)
    assert 400 <= check_usage_counting_activity()["waiting_seconds"] < 420
    ((name, said),) = counting.alarms
    assert name == "usage_counting_behind"
    assert (said["job"], said["taken"], said["not_read"]) == ("RUNNING", 0, 2)


def test_usage_that_was_read_and_not_counted_raises_the_alarm(counting, rds):
    rds.xgroup_create(counting.stream, GROUP, id="0", mkstream=True)
    _record(rds, counting.stream, 700)
    rds.xreadgroup(GROUP, "worker", {counting.stream: ">"})
    _record(rds, counting.stream, 5)
    assert check_usage_counting_activity()["waiting_seconds"] >= 700
    assert counting.alarms[0][1]["taken"] == 1


def test_usage_waits_also_where_the_job_never_read_anything(counting, rds):
    _record(rds, counting.stream, 500)
    assert check_usage_counting_activity()["waiting_seconds"] >= 500
    assert counting.alarms[0][1]["not_read"] == 1


def test_a_worker_that_died_a_moment_ago_is_no_alarm(counting, rds):
    rds.xgroup_create(counting.stream, GROUP, id="0", mkstream=True)
    _record(rds, counting.stream, 200)
    rds.xreadgroup(GROUP, "worker", {counting.stream: ">"})
    assert check_usage_counting_activity()["waiting_seconds"] >= 200
    assert counting.alarms == []


def test_the_log_has_a_line_each_time_and_the_alert_comes_once_in_a_while(
    counting, rds
):
    _record(rds, counting.stream, 500)
    with capture_logs() as logs:
        for _ in range(3):
            check_usage_counting_activity()
    assert [line["event"] for line in logs].count("usage_counting_behind") == 3
    assert len(counting.alarms) == 1
    assert 0 < rds.ttl("usage:alarm:usage_counting_behind") <= check.ALARM_TTL_S


def test_the_job_is_started_again_while_redis_is_away_and_the_check_fails_loudly(
    counting, monkeypatch
):
    counting.job = "FAILED"
    away = redis.Redis(host="127.0.0.1", port=1)
    monkeypatch.setattr(check, "get_redis", lambda: away)
    with pytest.raises(redis.ConnectionError):
        check_usage_counting_activity()
    assert counting.starts == 1
    assert [name for name, _ in counting.alarms] == ["usage_counting_job_had_ended"]


@pytest.mark.parametrize("off", ["no billing package", "no usage events"])
def test_nothing_happens_where_usage_is_not_counted(counting, monkeypatch, off):
    counting.job = "FAILED"
    if off == "no usage events":
        monkeypatch.setattr(settings, "USAGE_EVENTS_ENABLED", False)
    else:
        monkeypatch.setattr(check, "_load_usage_consumer_workflow", lambda: None)
    assert check_usage_counting_activity() == {"checked": False}
    assert (counting.starts, counting.alarms) == (0, [])
