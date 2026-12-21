"""Tests for per-organization eval grading admission fairness and start-clock handling."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.services.eval_grading_fairness import (
    EVAL_FAIRNESS_WAITING_KEY,
    dispatch_eval_grading_with_fairness,
    in_flight_grading_count,
    on_grading_job_finished,
    try_acquire_grading_slot,
)
from simulate.services.scoring_status import (
    EVAL_QUEUED_KEY,
    SCORING_FAIRNESS_WAIT_TIMEOUT,
    SCORING_START_TIMEOUT,
    ScoringInput,
    scoring_due,
)


class _FakeFairnessRedis:
    """Minimal Redis stub implementing ZSET Lua scripts + LIST queue semantics."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.lists: dict[str, list[bytes]] = {}
        self.ttls: dict[str, int] = {}

    def eval(self, script: str, numkeys: int, *args):
        key = str(args[0])
        rest = args[numkeys:]
        if "ZCARD" in script and "ZADD" in script:
            job_id = str(rest[0])
            now = float(rest[1])
            expires_at = float(rest[2])
            limit = int(rest[3])
            key_ttl = int(rest[4])
            zset = self.zsets.setdefault(key, {})
            for member in [m for m, score in zset.items() if score <= now]:
                del zset[member]
            if job_id in zset:
                zset[job_id] = expires_at
                self.ttls[key] = key_ttl
                return [1, b"already_held"]
            if len(zset) >= limit:
                return [0, b"org_capacity"]
            zset[job_id] = expires_at
            self.ttls[key] = key_ttl
            return [1, b"acquired"]
        if "'ZREM'" in script:
            job_id = str(rest[0])
            self.zsets.get(key, {}).pop(job_id, None)
            return 1
        if "ZCARD" in script:
            now = float(rest[0])
            zset = self.zsets.get(key, {})
            for member in [m for m, score in zset.items() if score <= now]:
                del zset[member]
            return len(zset)
        raise NotImplementedError(script)

    def rpush(self, key: str, value: str | bytes) -> int:
        raw = value.encode("utf-8") if isinstance(value, str) else value
        bucket = self.lists.setdefault(str(key), [])
        bucket.append(raw)
        return len(bucket)

    def lpop(self, key: str) -> bytes | None:
        bucket = self.lists.get(str(key))
        if not bucket:
            return None
        return bucket.pop(0)

    def expire(self, key: str, ttl: int) -> bool:
        self.ttls[str(key)] = int(ttl)
        return True


def test_org_a_at_cap_defers_and_does_not_block_org_b(monkeypatch):
    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "2")
    fake_redis = _FakeFairnessRedis()
    dispatched: list[tuple[str, list[str] | None, bool]] = []
    deferred_marks: list[tuple[str, list[str] | None]] = []

    def fake_dispatch(
        call_id, eval_config_ids=None, skip_existing=False, expected_reset=None
    ):
        dispatched.append((str(call_id), eval_config_ids, skip_existing))
        return SimpleNamespace(id=f"task-{call_id}")

    def fake_mark_deferred(call_id, eval_config_ids=None):
        deferred_marks.append((str(call_id), eval_config_ids))

    r1 = dispatch_eval_grading_with_fairness(
        "call-a-1",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=fake_dispatch,
        mark_deferred_fn=fake_mark_deferred,
        redis_client=fake_redis,
    )
    r2 = dispatch_eval_grading_with_fairness(
        "call-a-2",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=fake_dispatch,
        mark_deferred_fn=fake_mark_deferred,
        redis_client=fake_redis,
    )
    r3 = dispatch_eval_grading_with_fairness(
        "call-a-3",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=fake_dispatch,
        mark_deferred_fn=fake_mark_deferred,
        redis_client=fake_redis,
    )

    assert r1["admitted"] is True
    assert r2["admitted"] is True
    assert r3["admitted"] is False
    assert r3["deferred"] is True
    assert deferred_marks == [("call-a-3", ["cfg-1"])]

    # Org B must NOT be blocked by Org A hitting its per-org cap.
    rb1 = dispatch_eval_grading_with_fairness(
        "call-b-1",
        org_id="org-b",
        eval_config_ids=["cfg-2"],
        dispatch_fn=fake_dispatch,
        mark_deferred_fn=fake_mark_deferred,
        redis_client=fake_redis,
    )
    rb2 = dispatch_eval_grading_with_fairness(
        "call-b-2",
        org_id="org-b",
        eval_config_ids=["cfg-2"],
        dispatch_fn=fake_dispatch,
        mark_deferred_fn=fake_mark_deferred,
        redis_client=fake_redis,
    )

    assert rb1["admitted"] is True
    assert rb2["admitted"] is True
    assert [c for c, _, _ in dispatched] == [
        "call-a-1",
        "call-a-2",
        "call-b-1",
        "call-b-2",
    ]


def test_release_admits_deferred_job_and_refreshes_start_clock(monkeypatch):
    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "1")
    fake_redis = _FakeFairnessRedis()
    dispatched: list[str] = []
    admitted_events: list[tuple[str, list[str] | None]] = []

    def fake_dispatch(
        call_id, eval_config_ids=None, skip_existing=False, expected_reset=None
    ):
        dispatched.append(str(call_id))
        return SimpleNamespace(id=f"task-{call_id}")

    def fake_on_admitted(call_id, eval_config_ids=None):
        admitted_events.append((str(call_id), eval_config_ids))

    first = dispatch_eval_grading_with_fairness(
        "call-1",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=fake_dispatch,
        redis_client=fake_redis,
    )
    second = dispatch_eval_grading_with_fairness(
        "call-2",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=fake_dispatch,
        mark_deferred_fn=lambda *a, **kw: None,
        redis_client=fake_redis,
    )
    assert first["admitted"] is True
    assert second["admitted"] is False
    assert dispatched == ["call-1"]

    admitted_count = on_grading_job_finished(
        "org-a",
        "call-1",
        dispatch_fn=fake_dispatch,
        on_admitted_fn=fake_on_admitted,
        redis_client=fake_redis,
    )
    assert admitted_count == 1
    assert dispatched == ["call-1", "call-2"]
    assert admitted_events == [("call-2", ["cfg-1"])]
    assert in_flight_grading_count("org-a", redis_client=fake_redis) == 1


def test_redis_unavailable_fails_open_and_dispatches_immediately(monkeypatch):
    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "1")
    broken_redis = MagicMock()
    broken_redis.eval.side_effect = ConnectionError("redis down")

    admitted, reason = try_acquire_grading_slot(
        "org-a", "call-1", redis_client=broken_redis
    )
    assert admitted is True
    assert reason == "redis_unavailable"

    dispatched: list[str] = []
    res = dispatch_eval_grading_with_fairness(
        "call-2",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=lambda call_id, **kw: dispatched.append(str(call_id)),
        redis_client=broken_redis,
    )
    assert res["admitted"] is True
    assert res["reason"] == "redis_unavailable"
    assert dispatched == ["call-2"]


def test_dispatch_failure_releases_acquired_slot(monkeypatch):
    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "1")
    fake_redis = _FakeFairnessRedis()

    def failing_dispatch(*args, **kwargs):
        raise RuntimeError("broker down")

    with pytest.raises(RuntimeError, match="broker down"):
        dispatch_eval_grading_with_fairness(
            "call-fail-1",
            org_id="org-a",
            eval_config_ids=["cfg-1"],
            dispatch_fn=failing_dispatch,
            redis_client=fake_redis,
        )

    assert in_flight_grading_count("org-a", redis_client=fake_redis) == 0


def test_scoring_due_does_not_start_timeout_while_fairness_waiting():
    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    queued_at = now - SCORING_START_TIMEOUT - timedelta(minutes=15)

    # Without fairness waiting marker, 45m > 30m triggers start_timeout.
    inp_plain = ScoringInput(
        call_status="completed",
        metadata={
            "eval_started": True,
            EVAL_QUEUED_KEY: {"cfg-1": queued_at.isoformat()},
        },
        eval_entries={"cfg-1": {"status": "pending"}},
        csat_scored=False,
        has_csat_value=False,
        anchor=queued_at,
    )
    due_plain = scoring_due(inp_plain, runnable_ids=["cfg-1"], cancelled=False, now=now)
    assert due_plain.evals["cfg-1"][2] == "start_timeout"

    # With fairness waiting marker within safety ceiling, do NOT start_timeout prematurely.
    inp_waiting = ScoringInput(
        call_status="completed",
        metadata={
            "eval_started": True,
            EVAL_QUEUED_KEY: {"cfg-1": queued_at.isoformat()},
            EVAL_FAIRNESS_WAITING_KEY: queued_at.isoformat(),
        },
        eval_entries={"cfg-1": {"status": "pending"}},
        csat_scored=False,
        has_csat_value=False,
        anchor=queued_at,
    )
    due_waiting = scoring_due(
        inp_waiting, runnable_ids=["cfg-1"], cancelled=False, now=now
    )
    assert due_waiting.evals == {}
    assert due_waiting.eval_side is False

    # Cancellation still immediately skips a waiting call.
    due_cancelled = scoring_due(
        inp_waiting, runnable_ids=["cfg-1"], cancelled=True, now=now
    )
    assert due_cancelled.evals["cfg-1"][0] == "skipped"

    # Safety ceiling: once wait exceeds SCORING_FAIRNESS_WAIT_TIMEOUT, start_timeout fires.
    expired_at = now - SCORING_FAIRNESS_WAIT_TIMEOUT - timedelta(minutes=1)
    inp_expired = ScoringInput(
        call_status="completed",
        metadata={
            "eval_started": True,
            EVAL_QUEUED_KEY: {"cfg-1": expired_at.isoformat()},
            EVAL_FAIRNESS_WAITING_KEY: expired_at.isoformat(),
        },
        eval_entries={"cfg-1": {"status": "pending"}},
        csat_scored=False,
        has_csat_value=False,
        anchor=expired_at,
    )
    due_expired = scoring_due(
        inp_expired, runnable_ids=["cfg-1"], cancelled=False, now=now
    )
    assert due_expired.evals["cfg-1"][2] == "start_timeout"


def test_expired_in_flight_leases_do_not_permanently_block_org(monkeypatch):
    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "1")
    monkeypatch.setenv("SIMULATE_EVAL_GRADING_SLOT_TTL_SECONDS", "60")
    fake_redis = _FakeFairnessRedis()

    now_box = [1000.0]
    monkeypatch.setattr(
        "simulate.services.eval_grading_fairness.time.time",
        lambda: now_box[0],
    )

    ok1, _ = try_acquire_grading_slot("org-a", "call-stale", redis_client=fake_redis)
    assert ok1 is True

    ok2, reason2 = try_acquire_grading_slot(
        "org-a", "call-new", redis_client=fake_redis
    )
    assert ok2 is False
    assert reason2 == "org_capacity"

    # Advance past TTL -> stale lease is pruned and new job is admitted.
    now_box[0] += 61.0
    ok3, reason3 = try_acquire_grading_slot(
        "org-a", "call-new", redis_client=fake_redis
    )
    assert ok3 is True
    assert reason3 == "acquired"


def test_test_executor_wires_fairness_dispatch_and_release_hooks():
    import ast
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / "services" / "test_executor.py"
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))

    func_sources = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in {
            "_run_simulate_evaluations_task",
            "run_new_evals_on_call_executions_task",
        }:
            func_sources[node.name] = ast.get_source_segment(source, node) or ""

    assert "on_grading_job_finished" in func_sources["_run_simulate_evaluations_task"]
    assert (
        "dispatch_eval_grading_with_fairness"
        in func_sources["run_new_evals_on_call_executions_task"]
    )


def test_harness_run_evals_dispatch_one_enforces_per_org_fairness_cap(monkeypatch):
    from simulate.services import (
        eval_grading_fairness,
        harness_run_evals,
        test_executor,
    )

    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "1")
    fake_redis = _FakeFairnessRedis()
    monkeypatch.setattr(eval_grading_fairness, "_get_redis_client", lambda: fake_redis)

    deferred_marks = []
    admitted_marks = []
    monkeypatch.setattr(
        eval_grading_fairness,
        "_mark_call_fairness_waiting",
        lambda call_id, cfg_ids=None: deferred_marks.append((call_id, cfg_ids)),
    )

    dispatched = []

    def _fake_apply_async(args=(), kwargs=None):
        dispatched.append((args, kwargs or {}))
        return SimpleNamespace(id=f"task-{args[0]}")

    monkeypatch.setattr(
        test_executor._run_simulate_evaluations_task, "apply_async", _fake_apply_async
    )

    r_a1 = harness_run_evals._dispatch_one("call-a1", ["cfg-1"], org_id="org-a")
    r_a2 = harness_run_evals._dispatch_one("call-a2", ["cfg-1"], org_id="org-a")
    r_b1 = harness_run_evals._dispatch_one("call-b1", ["cfg-2"], org_id="org-b")

    assert r_a1["admitted"] is True
    assert r_a2["admitted"] is False
    assert r_a2["deferred"] is True
    assert r_a2["reason"] == "org_capacity"
    assert r_b1["admitted"] is True

    assert dispatched == [
        (("call-a1",), {"eval_config_ids": ["cfg-1"], "skip_existing": True}),
        (("call-b1",), {"eval_config_ids": ["cfg-2"], "skip_existing": True}),
    ]
    assert deferred_marks == [("call-a2", ["cfg-1"])]

    admitted = on_grading_job_finished(
        "org-a",
        "call-a1",
        on_admitted_fn=lambda call_id, cfg_ids=None: admitted_marks.append(
            (call_id, cfg_ids)
        ),
        redis_client=fake_redis,
    )
    assert admitted == 1
    assert admitted_marks == [("call-a2", ["cfg-1"])]
    assert dispatched[-1] == (
        ("call-a2",),
        {"eval_config_ids": ["cfg-1"], "skip_existing": True},
    )


def test_alk_ingestion_dispatch_evaluations_once_enforces_per_org_fairness_cap(
    monkeypatch,
):
    from simulate.services import (
        alk_simulate_ingestion,
        eval_grading_fairness,
        harness_workers,
    )

    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "1")
    fake_redis = _FakeFairnessRedis()
    monkeypatch.setattr(eval_grading_fairness, "_get_redis_client", lambda: fake_redis)

    deferred_marks = []
    admitted_marks = []
    monkeypatch.setattr(
        eval_grading_fairness,
        "_mark_call_fairness_waiting",
        lambda call_id, cfg_ids=None: deferred_marks.append((call_id, cfg_ids)),
    )
    monkeypatch.setattr(harness_workers, "current_reset_token", lambda _cid: "reset-1")
    monkeypatch.setattr(
        alk_simulate_ingestion,
        "locked_call_metadata_update",
        lambda _cid, claim_fn, **_kw: {"eval_started": True} if claim_fn({}) else None,
    )

    dispatched = []

    def _fake_apply_async(args=(), kwargs=None):
        dispatched.append((args, kwargs or {}))
        return SimpleNamespace(id=f"task-{args[0]}")

    monkeypatch.setattr(
        alk_simulate_ingestion._run_simulate_evaluations_task,
        "apply_async",
        _fake_apply_async,
    )

    def _fake_call(call_id: str, org_id: str):
        return SimpleNamespace(
            id=call_id,
            call_metadata={},
            test_execution=SimpleNamespace(
                run_test=SimpleNamespace(organization_id=org_id)
            ),
        )

    assert (
        alk_simulate_ingestion._dispatch_evaluations_once(
            _fake_call("ing-a1", "org-a"), ["cfg-1"]
        )
        is True
    )
    assert (
        alk_simulate_ingestion._dispatch_evaluations_once(
            _fake_call("ing-a2", "org-a"), ["cfg-1"]
        )
        is True
    )
    assert (
        alk_simulate_ingestion._dispatch_evaluations_once(
            _fake_call("ing-b1", "org-b"), ["cfg-2"]
        )
        is True
    )

    assert dispatched == [
        (("ing-a1", ["cfg-1"]), {"expected_reset": "reset-1"}),
        (("ing-b1", ["cfg-2"]), {"expected_reset": "reset-1"}),
    ]
    assert deferred_marks == [("ing-a2", ["cfg-1"])]

    admitted = on_grading_job_finished(
        "org-a",
        "ing-a1",
        on_admitted_fn=lambda call_id, cfg_ids=None: admitted_marks.append(
            (call_id, cfg_ids)
        ),
        redis_client=fake_redis,
    )
    assert admitted == 1
    assert admitted_marks == [("ing-a2", ["cfg-1"])]
    assert dispatched[-1] == (
        ("ing-a2",),
        {
            "eval_config_ids": ["cfg-1"],
            "skip_existing": False,
            "expected_reset": "reset-1",
        },
    )


def test_deferred_dispatch_failure_rolls_back_slot_and_requeues(monkeypatch):
    class _BrokerError(Exception):
        pass

    monkeypatch.setenv("SIMULATE_EVAL_GRADING_MAX_IN_FLIGHT_PER_ORG", "1")
    fake_redis = _FakeFairnessRedis()
    dispatched: list[str] = []
    admitted_events: list[tuple[str, list[str] | None]] = []

    def ok_dispatch(
        call_id, eval_config_ids=None, skip_existing=False, expected_reset=None
    ):
        dispatched.append(str(call_id))
        return SimpleNamespace(id=f"task-{call_id}")

    def failing_broker_dispatch(*args, **kwargs):
        raise _BrokerError("amqp broker unreachable")

    first = dispatch_eval_grading_with_fairness(
        "call-1",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=ok_dispatch,
        redis_client=fake_redis,
    )
    second = dispatch_eval_grading_with_fairness(
        "call-2",
        org_id="org-a",
        eval_config_ids=["cfg-1"],
        dispatch_fn=ok_dispatch,
        mark_deferred_fn=lambda *a, **kw: None,
        redis_client=fake_redis,
    )
    assert first["admitted"] is True
    assert second["deferred"] is True
    assert in_flight_grading_count("org-a", redis_client=fake_redis) == 1

    # Broker failure during deferred drain must release the slot, skip the
    # admitted hook (keeping waiting state intact), and re-enqueue the call.
    admitted_on_err = on_grading_job_finished(
        "org-a",
        "call-1",
        dispatch_fn=failing_broker_dispatch,
        on_admitted_fn=lambda call_id, cfg_ids=None: admitted_events.append(
            (str(call_id), cfg_ids)
        ),
        redis_client=fake_redis,
    )
    assert admitted_on_err == 0
    assert in_flight_grading_count("org-a", redis_client=fake_redis) == 0
    assert admitted_events == []

    # Once the broker recovers, the re-enqueued deferred call is admitted cleanly.
    admitted_on_retry = on_grading_job_finished(
        "org-a",
        "call-1",
        dispatch_fn=ok_dispatch,
        on_admitted_fn=lambda call_id, cfg_ids=None: admitted_events.append(
            (str(call_id), cfg_ids)
        ),
        redis_client=fake_redis,
    )
    assert admitted_on_retry == 1
    assert dispatched == ["call-1", "call-2"]
    assert admitted_events == [("call-2", ["cfg-1"])]
    assert in_flight_grading_count("org-a", redis_client=fake_redis) == 1
