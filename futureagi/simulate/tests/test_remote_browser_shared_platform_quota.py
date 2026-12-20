"""Unit tests for shared platform-account semaphore, per-org sub-quota, and Redis fallback."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.services import remote_browser_ops as ops
from simulate.services.remote_browser_ops import (
    DEFAULT_REDIS_FALLBACK_MAX_CONCURRENT,
    PLATFORM_ACCOUNT_KEY,
    RemoteBrowserAccountSemaphore,
    RemoteBrowserCapacityError,
    _is_platform_managed_browser_payload,
    acquire_remote_browser_semaphore_for_job,
    release_remote_browser_semaphore_for_job,
)


class _FakeClock:
    def __init__(self, start: float = 1_700_000_000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class _FakeRedis:
    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.strings: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    def zremrangebyscore(
        self, key: str, min_score: str | float, max_score: float
    ) -> int:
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
        value = self.strings.get(key)
        return value.encode("utf-8") if value is not None else None

    def delete(self, key: str) -> int:
        return 1 if self.strings.pop(key, None) is not None else 0


def _platform_dispatch_payload(
    *, provider: str = "browserbase", parallelism: int = 1
) -> dict:
    return {
        "runtime": {"parallelism": parallelism},
        "agent": {
            "secret_refs": {
                "BROWSERBASE_API_KEY": {
                    "manager": "platform-config",
                    "key": "BROWSERBASE_API_KEY",
                    "purpose": "browser_provider",
                }
            }
        },
        "metadata": {
            "remote_browser": {
                "provider": provider,
                "credential_alias": "BROWSERBASE_API_KEY",
            }
        },
    }


def _byok_dispatch_payload(
    *,
    provider: str = "browserbase",
    project_id: str = "proj-byok",
    parallelism: int = 1,
) -> dict:
    return {
        "runtime": {"parallelism": parallelism},
        "agent": {
            "secret_refs": {
                "BROWSERBASE_API_KEY": {
                    "manager": "platform-vault",
                    "key": "vault-key-1",
                    "purpose": "browser_provider",
                }
            }
        },
        "metadata": {
            "remote_browser": {
                "provider": provider,
                "credential_alias": "BROWSERBASE_API_KEY",
                "project_id": project_id,
            }
        },
    }


def test_platform_managed_browser_shares_account_cap_across_orgs_and_rolls_back():
    redis = _FakeRedis()
    sem = RemoteBrowserAccountSemaphore(
        redis_client=redis,
        max_concurrent=6,
        creates_per_min=60,
        platform_org_max_concurrent=4,
        clock=_FakeClock(),
    )

    job_a = SimpleNamespace(id="job-a1", organization_id="org-a", payload={})
    job_b = SimpleNamespace(id="job-b1", organization_id="org-b", payload={})
    job_c = SimpleNamespace(id="job-c1", organization_id="org-c", payload={})

    assert (
        len(
            acquire_remote_browser_semaphore_for_job(
                _platform_dispatch_payload(parallelism=4), job=job_a, semaphore=sem
            )
        )
        == 4
    )
    assert (
        len(
            acquire_remote_browser_semaphore_for_job(
                _platform_dispatch_payload(parallelism=2), job=job_b, semaphore=sem
            )
        )
        == 2
    )
    assert sem.platform_active_count("browserbase") == 6
    assert sem.active_count("org-a", "browserbase", PLATFORM_ACCOUNT_KEY) == 4
    assert sem.active_count("org-b", "browserbase", PLATFORM_ACCOUNT_KEY) == 2

    # Shared platform cap (6) is full: Org C must fail AND roll back its org sub-quota.
    with pytest.raises(RemoteBrowserCapacityError) as exc_info:
        acquire_remote_browser_semaphore_for_job(
            _platform_dispatch_payload(parallelism=1), job=job_c, semaphore=sem
        )
    assert exc_info.value.reason == "capacity_exceeded"
    assert sem.active_count("org-c", "browserbase", PLATFORM_ACCOUNT_KEY) == 0
    assert sem.platform_active_count("browserbase") == 6

    # Releasing job_a via reverse index frees both shared platform & Org A sub-quota.
    assert release_remote_browser_semaphore_for_job(job_a, semaphore=sem) == 4
    assert sem.platform_active_count("browserbase") == 2
    assert sem.active_count("org-a", "browserbase", PLATFORM_ACCOUNT_KEY) == 0

    # Org C can now acquire cleanly.
    assert (
        len(
            acquire_remote_browser_semaphore_for_job(
                _platform_dispatch_payload(parallelism=2), job=job_c, semaphore=sem
            )
        )
        == 2
    )
    assert sem.platform_active_count("browserbase") == 4


def test_platform_managed_per_org_subquota_prevents_single_org_starvation():
    sem = RemoteBrowserAccountSemaphore(
        use_default_redis=False,
        max_concurrent=10,
        creates_per_min=60,
        platform_org_max_concurrent=3,
        clock=_FakeClock(),
    )

    job_a1 = SimpleNamespace(id="job-a1", organization_id="org-a", payload={})
    job_a2 = SimpleNamespace(id="job-a2", organization_id="org-a", payload={})
    job_b1 = SimpleNamespace(id="job-b1", organization_id="org-b", payload={})

    acquire_remote_browser_semaphore_for_job(
        _platform_dispatch_payload(parallelism=3), job=job_a1, semaphore=sem
    )
    with pytest.raises(RemoteBrowserCapacityError) as exc_info:
        acquire_remote_browser_semaphore_for_job(
            _platform_dispatch_payload(parallelism=1), job=job_a2, semaphore=sem
        )
    assert exc_info.value.reason == "org_subquota_exceeded"
    assert exc_info.value.max_concurrent == 3

    # Another org is not starved and can still acquire from the shared platform account.
    assert (
        len(
            acquire_remote_browser_semaphore_for_job(
                _platform_dispatch_payload(parallelism=3), job=job_b1, semaphore=sem
            )
        )
        == 3
    )
    assert sem.platform_active_count("browserbase") == 6


def test_byok_org_credential_keeps_isolated_per_org_account_semaphore():
    sem = RemoteBrowserAccountSemaphore(
        use_default_redis=False,
        max_concurrent=4,
        creates_per_min=60,
        clock=_FakeClock(),
    )

    job_a = SimpleNamespace(id="job-byok-a", organization_id="org-a", payload={})
    job_b = SimpleNamespace(id="job-byok-b", organization_id="org-b", payload={})

    acquire_remote_browser_semaphore_for_job(
        _byok_dispatch_payload(project_id="proj-a", parallelism=4),
        job=job_a,
        semaphore=sem,
    )
    acquire_remote_browser_semaphore_for_job(
        _byok_dispatch_payload(project_id="proj-b", parallelism=4),
        job=job_b,
        semaphore=sem,
    )

    assert sem.active_count("org-a", "browserbase", "proj-a") == 4
    assert sem.active_count("org-b", "browserbase", "proj-b") == 4
    assert sem.platform_active_count("browserbase") == 0


def test_redis_unavailable_fallback_enforces_conservative_local_limit():
    sem = RemoteBrowserAccountSemaphore(
        use_default_redis=True,
        max_concurrent=100,
        creates_per_min=60,
        clock=_FakeClock(),
    )

    with patch.object(ops, "_resolve_default_redis_client", return_value=None):
        with pytest.raises(RemoteBrowserCapacityError) as exc_info:
            sem.acquire(
                "org-1",
                "browserbase",
                "proj-1",
                job_id="job-too-many",
                slots=DEFAULT_REDIS_FALLBACK_MAX_CONCURRENT + 1,
            )
        assert exc_info.value.reason == "capacity_exceeded"
        assert exc_info.value.max_concurrent == DEFAULT_REDIS_FALLBACK_MAX_CONCURRENT

        leases = sem.acquire(
            "org-1",
            "browserbase",
            "proj-1",
            job_id="job-ok",
            slots=DEFAULT_REDIS_FALLBACK_MAX_CONCURRENT,
        )
        assert len(leases) == DEFAULT_REDIS_FALLBACK_MAX_CONCURRENT


def test_is_platform_managed_browser_payload_distinguishes_platform_vs_byok():
    assert _is_platform_managed_browser_payload(_platform_dispatch_payload()) is True
    assert _is_platform_managed_browser_payload(_byok_dispatch_payload()) is False
    assert (
        _is_platform_managed_browser_payload(
            {
                "metadata": {
                    "remote_browser": {
                        "provider": "remote_cdp",
                        "endpoint": "wss://cdp.example.com/ws",
                    }
                }
            }
        )
        is False
    )
    assert (
        _is_platform_managed_browser_payload(
            {
                "metadata": {
                    "remote_browser": {
                        "provider": "steel",
                    }
                }
            }
        )
        is True
    )
    assert (
        _is_platform_managed_browser_payload(
            {
                "metadata": {
                    "remote_browser": {
                        "provider": "browserbase",
                        "project_id": "customer-proj",
                    }
                }
            }
        )
        is False
    )
