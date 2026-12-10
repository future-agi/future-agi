"""Unit tests for remote browser account semaphore, budget guard, and orphan sweeper."""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services.hosted_harness_gateway import prepare_dispatch_payload
from simulate.services.remote_browser_ops import (
    DEFAULT_PROVIDER_LIMITS,
    LiveWebBudgetEstimate,
    LiveWebBudgetExceededError,
    RemoteBrowserAccountSemaphore,
    RemoteBrowserCapacityError,
    check_live_web_run_budget,
    provider_semaphore_limits,
    release_remote_browser_semaphore_for_job,
    sweep_orphan_remote_browser_sessions,
)
from simulate.temporal.activities import remote_browser_sweeper


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeRedis:
    """Minimal in-memory Redis mock supporting ZSET, Hash, and string commands."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def zremrangebyscore(self, key: str, min_score: str | float, max_score: float) -> int:
        zset = self.zsets.get(key)
        if not zset:
            return 0
        low = float("-inf") if min_score == "-inf" else float(min_score)
        high = float(max_score)
        to_remove = [m for m, s in zset.items() if low <= s <= high]
        for member in to_remove:
            del zset[member]
        return len(to_remove)

    def zrange(self, key: str, start: int, end: int) -> list[bytes]:
        zset = self.zsets.get(key, {})
        ordered = [m for m, _s in sorted(zset.items(), key=lambda kv: (kv[1], kv[0]))]
        sliced = ordered[start:] if end == -1 else ordered[start : end + 1]
        return [m.encode("utf-8") for m in sliced]

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        zset = self.zsets.setdefault(key, {})
        added = 0
        for member, score in mapping.items():
            if member not in zset:
                added += 1
            zset[str(member)] = float(score)
        return added

    def zrem(self, key: str, *members: str) -> int:
        zset = self.zsets.get(key)
        if not zset:
            return 0
        removed = 0
        for member in members:
            if member in zset:
                del zset[member]
                removed += 1
        return removed

    def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    def hgetall(self, key: str) -> dict[bytes, bytes]:
        return {
            k.encode("utf-8"): v.encode("utf-8")
            for k, v in self.hashes.get(key, {}).items()
        }

    def hset(self, key: str, mapping: dict[str, str]) -> int:
        bucket = self.hashes.setdefault(key, {})
        for k, v in mapping.items():
            bucket[str(k)] = str(v)
        return len(mapping)

    def expire(self, key: str, seconds: int) -> bool:
        self.ttls[key] = int(seconds)
        return True

    def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self.strings[key] = str(value)
        if ex is not None:
            self.ttls[key] = int(ex)
        return True

    def get(self, key: str) -> bytes | None:
        val = self.strings.get(key)
        return val.encode("utf-8") if val is not None else None

    def delete(self, key: str) -> int:
        return 1 if self.strings.pop(key, None) is not None else 0


class _FakeProviderClient:
    def __init__(
        self,
        sessions: list[dict],
        *,
        failing_session_ids: set[str] | None = None,
    ) -> None:
        self._sessions = list(sessions)
        self._failing = set(failing_session_ids or ())
        self.closed: list[str] = []
        self.list_tags: list[str | None] = []

    def list_sessions(self, *, tag: str | None = None) -> list[dict]:
        self.list_tags.append(tag)
        return list(self._sessions)

    def close_session(self, session_id: str) -> None:
        if session_id in self._failing:
            raise RuntimeError(f"provider 500 closing {session_id}")
        self.closed.append(session_id)


def test_provider_semaphore_limits_defaults_and_operator_overrides(monkeypatch):
    assert provider_semaphore_limits("browserbase") == DEFAULT_PROVIDER_LIMITS["browserbase"]
    assert provider_semaphore_limits("steel") == (100, 60)
    assert provider_semaphore_limits("anchor") == (100, 60)
    assert provider_semaphore_limits("remote_cdp") == (32, 600)

    monkeypatch.setenv("ALK_REMOTE_BROWSER_MAX_CONCURRENT_BROWSERBASE", "25")
    monkeypatch.setenv("ALK_REMOTE_BROWSER_CREATES_PER_MIN_BROWSERBASE", "15")
    assert provider_semaphore_limits("browserbase") == (25, 15)


def test_semaphore_100_task_concurrency_simulation_caps_capacity_and_releases():
    clock = _FakeClock()
    fake_redis = _FakeRedis()
    max_concurrent = 10
    sem = RemoteBrowserAccountSemaphore(
        redis_client=fake_redis,
        lease_ttl_s=600,
        max_concurrent=max_concurrent,
        creates_per_min=500,
        clock=clock,
    )

    pending_jobs = [f"job-{i:03d}" for i in range(100)]
    in_flight: list[str] = []
    completed: list[str] = []
    peak_active = 0
    capacity_rejections = 0

    # Wave-based simulation with bursts exceeding max_concurrent every wave.
    while pending_jobs or in_flight:
        burst = pending_jobs[: max_concurrent + 5]
        acquired_this_wave: list[str] = []
        for job_id in burst:
            try:
                leases = sem.acquire(
                    "org-1",
                    "browserbase",
                    "acct-primary",
                    job_id=job_id,
                    slots=1,
                )
                assert leases == [f"{job_id}:0"]
                acquired_this_wave.append(job_id)
                in_flight.append(job_id)
            except RemoteBrowserCapacityError as exc:
                assert exc.retryable is True
                assert exc.code == "remote_browser_capacity_exceeded"
                assert exc.reason == "capacity_exceeded"
                capacity_rejections += 1
            active = sem.active_count("org-1", "browserbase", "acct-primary")
            assert active <= max_concurrent
            peak_active = max(peak_active, active)

        for job_id in acquired_this_wave:
            pending_jobs.remove(job_id)

        # Complete half the in-flight tasks, and verify double-release is idempotent.
        finished = in_flight[: max(1, len(in_flight) // 2)]
        in_flight = in_flight[len(finished) :]
        for job_id in finished:
            assert sem.release("org-1", "browserbase", "acct-primary", job_id=job_id) == 1
            assert sem.release("org-1", "browserbase", "acct-primary", job_id=job_id) == 0
            completed.append(job_id)

    assert len(completed) == 100
    assert peak_active == max_concurrent
    assert capacity_rejections > 0
    assert sem.active_count("org-1", "browserbase", "acct-primary") == 0
    assert "alk:remote_browser:sem:org-1:browserbase:acct-primary" in fake_redis.zsets
    assert "alk:remote_browser:rate:org-1:browserbase:acct-primary" in fake_redis.hashes


def test_semaphore_multithreaded_100_task_burst_never_exceeds_capacity():
    clock = _FakeClock()
    sem = RemoteBrowserAccountSemaphore(
        use_default_redis=False,
        lease_ttl_s=600,
        max_concurrent=12,
        creates_per_min=1000,
        clock=clock,
    )

    def _try_acquire(idx: int) -> bool:
        try:
            sem.acquire("org-mt", "steel", "acct-1", job_id=f"mt-job-{idx}", slots=1)
            return True
        except RemoteBrowserCapacityError:
            return False

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(_try_acquire, range(100)))

    assert sum(1 for ok in results if ok) == 12
    assert sem.active_count("org-mt", "steel", "acct-1") == 12


def test_semaphore_enforces_creation_rate_limit_and_refills():
    clock = _FakeClock()
    sem = RemoteBrowserAccountSemaphore(
        use_default_redis=False,
        lease_ttl_s=600,
        max_concurrent=100,
        creates_per_min=6,
        clock=clock,
    )

    # Acquire and immediately release 6 jobs (consumes 6 create tokens; 0 active).
    for i in range(6):
        sem.acquire("org-r", "browserbase", "acct-r", job_id=f"rate-{i}", slots=1)
        sem.release("org-r", "browserbase", "acct-r", job_id=f"rate-{i}")

    assert sem.active_count("org-r", "browserbase", "acct-r") == 0

    with pytest.raises(RemoteBrowserCapacityError) as exc_info:
        sem.acquire("org-r", "browserbase", "acct-r", job_id="rate-over", slots=1)
    assert exc_info.value.code == "remote_browser_rate_limited"
    assert exc_info.value.reason == "rate_limited"
    assert exc_info.value.retryable is True
    assert exc_info.value.retry_after_s is not None and exc_info.value.retry_after_s > 0

    # At 6/min (0.1 token/s), advancing 10s refills 1 token.
    clock.advance(10.0)
    assert sem.acquire("org-r", "browserbase", "acct-r", job_id="rate-after", slots=1) == [
        "rate-after:0"
    ]


def test_semaphore_auto_expires_stale_leases_after_ttl():
    clock = _FakeClock()
    fake_redis = _FakeRedis()
    sem = RemoteBrowserAccountSemaphore(
        redis_client=fake_redis,
        lease_ttl_s=30,
        max_concurrent=2,
        creates_per_min=60,
        clock=clock,
    )

    sem.acquire("org-ttl", "anchor", "acct-ttl", job_id="crashed-job", slots=2)
    assert sem.active_count("org-ttl", "anchor", "acct-ttl") == 2

    with pytest.raises(RemoteBrowserCapacityError):
        sem.acquire("org-ttl", "anchor", "acct-ttl", job_id="next-job", slots=1)

    # Advance past the 30s lease TTL: crashed leases expire automatically.
    clock.advance(31.0)
    assert sem.active_count("org-ttl", "anchor", "acct-ttl") == 0
    assert sem.acquire("org-ttl", "anchor", "acct-ttl", job_id="next-job", slots=2) == [
        "next-job:0",
        "next-job:1",
    ]


def test_budget_guard_formula_fail_closed_and_confirmation():
    # 1000 tasks * (3/60) hr * $0.12/hr = $6.00 compute
    # 1000 tasks * (2/1024) GB * $0.12/GB = $0.234375 bandwidth
    estimate = check_live_web_run_budget(
        tasks=1000,
        provider="browserbase",
        avg_minutes=3.0,
        hourly_rate_usd=0.12,
        est_mb_per_task=2.0,
        gb_rate_usd=0.12,
        budget_usd=10.0,
    )
    assert isinstance(estimate, LiveWebBudgetEstimate)
    expected = 1000 * (3.0 / 60.0) * 0.12 + 1000 * (2.0 / 1024.0) * 0.12
    assert estimate.estimated_cost_usd == pytest.approx(expected)
    assert estimate.budget_usd == 10.0
    assert estimate.within_budget is True
    assert estimate.tasks == 1000
    assert estimate.provider == "browserbase"

    # Above ceiling without confirmation -> fail-closed typed error.
    with pytest.raises(LiveWebBudgetExceededError) as exc_info:
        check_live_web_run_budget(
            tasks=1000,
            provider="browserbase",
            avg_minutes=3.0,
            hourly_rate_usd=0.12,
            est_mb_per_task=2.0,
            gb_rate_usd=10.0,
            budget_usd=5.0,
            budget_confirmed=False,
        )
    err = exc_info.value
    assert err.retryable is False
    assert err.code == "live_web_budget_exceeded"
    assert err.estimated_cost_usd > 5.0
    assert err.budget_usd == 5.0
    assert err.tasks == 1000
    assert err.provider == "browserbase"

    # Above ceiling WITH confirmation -> succeeds and reports within_budget=False.
    confirmed = check_live_web_run_budget(
        tasks=1000,
        provider="browserbase",
        avg_minutes=3.0,
        hourly_rate_usd=0.12,
        est_mb_per_task=2.0,
        gb_rate_usd=10.0,
        budget_usd=5.0,
        budget_confirmed=True,
    )
    assert confirmed.within_budget is False
    assert confirmed.confirmed is True
    assert confirmed.estimated_cost_usd > 5.0


def test_prepare_dispatch_payload_delegates_budget_and_semaphore_hooks(monkeypatch):
    clock = _FakeClock()
    sem = RemoteBrowserAccountSemaphore(
        use_default_redis=False,
        lease_ttl_s=600,
        max_concurrent=4,
        creates_per_min=60,
        clock=clock,
    )
    monkeypatch.setattr("simulate.services.remote_browser_ops._DEFAULT_SEMAPHORE", sem)

    job = SimpleNamespace(
        id="job-live-1",
        organization_id="org-42",
        organization=SimpleNamespace(live_web_budget_usd=50.0),
        workspace=None,
        scenario_count=2,
        stage_outputs=[],
        payload={},
    )
    payload = {
        "schema_version": "1",
        "scenarios": [{"key": "s1"}, {"key": "s2"}],
        "runtime": {"parallelism": 2},
        "agent": {
            "connector": "http",
            "secret_refs": {
                "BROWSERBASE_API_KEY": {
                    "manager": "platform-vault",
                    "key": "vault-key-1",
                    "version": "1",
                    "purpose": "browser_provider",
                }
            },
        },
        "metadata": {
            "browser_read_only_writes": True,
            "remote_browser": {
                "provider": "browserbase",
                "credential_alias": "BROWSERBASE_API_KEY",
                "project_id": "proj-1",
            },
        },
    }
    job.payload = payload

    with patch(
        "simulate.services.hosted_harness_gateway._offered_eval_catalogue",
        return_value=[],
    ):
        dispatched = prepare_dispatch_payload(payload, {}, job=job)
        assert dispatched["metadata"]["remote_browser"]["provider"] == "browserbase"
        assert sem.active_count("org-42", "browserbase", "proj-1") == 2

        # Release idempotently on job terminal transition.
        assert release_remote_browser_semaphore_for_job(job, semaphore=sem) == 2
        assert release_remote_browser_semaphore_for_job(job, semaphore=sem) == 0
        assert sem.active_count("org-42", "browserbase", "proj-1") == 0

        # Over-budget job fails closed before acquiring semaphore.
        over_budget_job = SimpleNamespace(
            id="job-live-over",
            organization_id="org-42",
            organization=SimpleNamespace(live_web_budget_usd=0.001),
            workspace=None,
            scenario_count=100,
            stage_outputs=[],
            payload=payload,
        )
        with pytest.raises(LiveWebBudgetExceededError):
            prepare_dispatch_payload(payload, {}, job=over_budget_job)
        assert sem.active_count("org-42", "browserbase", "proj-1") == 0


def test_orphan_sweeper_closes_terminal_expired_and_survives_close_errors():
    clock = _FakeClock(start=1_700_010_000.0)
    sem = RemoteBrowserAccountSemaphore(
        use_default_redis=False,
        lease_ttl_s=1800,
        max_concurrent=10,
        creates_per_min=100,
        clock=clock,
    )

    # Acquire leases for both terminal and active jobs.
    sem.acquire("org-s", "browserbase", "acct-s", job_id="job-term-1", slots=2)
    sem.acquire("org-s", "browserbase", "acct-s", job_id="job-active-1", slots=1)
    assert sem.active_count("org-s", "browserbase", "acct-s") == 3

    bb_client = _FakeProviderClient(
        sessions=[
            {
                "session_id": "sess-term-ok",
                "tags": ["alk_job=job-term-1"],
                "created_at": clock.now - 120,
            },
            {
                "session_id": "sess-term-fail",
                "tags": {"alk_job": "job-term-2"},
                "created_at": clock.now - 100,
            },
            {
                "session_id": "sess-active-fresh",
                "tags": {"alk_job": "job-active-1"},
                "created_at": clock.now - 60,
            },
            {
                "session_id": "sess-expired-old",
                "tags": {"alk_job": "job-active-stuck"},
                "created_at": clock.now - 3600,
            },
            {
                "session_id": "sess-untagged",
                "tags": {},
                "created_at": clock.now - 50,
            },
        ],
        failing_session_ids={"sess-term-fail"},
    )
    steel_client = _FakeProviderClient(
        sessions=[
            {
                "id": "steel-term-1",
                "tag": "alk_job=job-term-3",
                "created_at": clock.now - 90,
            }
        ]
    )

    terminal_ids = {"job-term-1", "job-term-2", "job-term-3"}
    summary = sweep_orphan_remote_browser_sessions(
        provider_clients={"browserbase": bb_client, "steel": steel_client},
        is_job_terminal=lambda jid: jid in terminal_ids,
        semaphore=sem,
        max_session_age_s=1800,
        now=clock.now,
    )

    assert summary == {
        "checked_sessions": 6,
        "released_sessions": 4,
        "failed_sessions": 1,
        "skipped_active_sessions": 1,
    }
    assert bb_client.closed == ["sess-term-ok", "sess-expired-old", "sess-untagged"]
    assert steel_client.closed == ["steel-term-1"]
    assert bb_client.list_tags == ["alk_job="]
    # Terminal job's 2 semaphore leases were released; active job's 1 lease remains.
    assert sem.active_count("org-s", "browserbase", "acct-s") == 1


def test_temporal_activity_wrapper_delegates_to_sweeper():
    defn = getattr(
        remote_browser_sweeper.sweep_orphan_remote_browser_sessions,
        "__temporal_activity_definition",
        None,
    )
    assert defn is not None
    assert defn.name == "sweep_orphan_remote_browser_sessions"

    expected = {
        "checked_sessions": 4,
        "released_sessions": 2,
        "failed_sessions": 1,
        "skipped_active_sessions": 1,
    }
    with patch(
        "simulate.services.remote_browser_ops.sweep_orphan_remote_browser_sessions",
        return_value=expected,
    ) as mock_sweep:
        output = asyncio.run(
            remote_browser_sweeper.sweep_orphan_remote_browser_sessions(
                remote_browser_sweeper.SweepOrphanRemoteBrowserSessionsInput(
                    tag_prefix="alk_job=",
                    max_session_age_s=900,
                )
            )
        )

    mock_sweep.assert_called_once_with(tag_prefix="alk_job=", max_session_age_s=900)
    assert output == remote_browser_sweeper.SweepOrphanRemoteBrowserSessionsOutput(
        checked_sessions=4,
        released_sessions=2,
        failed_sessions=1,
        skipped_active_sessions=1,
    )
