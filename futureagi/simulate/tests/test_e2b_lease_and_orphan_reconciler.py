"""Unit tests for bounded E2B lease TTL, active poll renewal, and orphan sandbox reconciliation."""

from __future__ import annotations

import sys
import types
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from django.conf import settings as django_settings
from django.test import override_settings

if not django_settings.configured:
    django_settings.configure()

_E2B_TEST_SETTINGS: dict[str, Any] = {
    "E2B_API_KEY": "test-key",
    "ALK_E2B_TEMPLATE_REFERENCE": "tmpl:build123",
    "ALK_E2B_TEMPLATE_BUILD_ID": "build123",
    "ALK_E2B_MAX_TTL_SECONDS": 86400,
    "ALK_E2B_LEASE_TTL_SECONDS": 1800,
    "ALK_E2B_TEMPLATE_CPU_UNITS": 4,
    "ALK_E2B_TEMPLATE_MEMORY_MB": 8192,
    "ALK_E2B_TEMPLATE_DISK_GB": 10,
}


@pytest.fixture(autouse=True)
def _e2b_test_settings() -> Iterator[None]:
    with override_settings(**_E2B_TEST_SETTINGS):
        yield


def _install_fake_e2b(sandbox_cls: Any) -> dict[str, Any]:
    prev = sys.modules.get("e2b")
    mod = types.ModuleType("e2b")
    mod.Sandbox = sandbox_cls  # type: ignore[attr-defined]
    sys.modules["e2b"] = mod
    return {"e2b": prev}


def _restore_modules(prev_map: dict[str, Any]) -> None:
    for name, mod in prev_map.items():
        if mod is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = mod


def test_e2b_create_caps_initial_ttl_to_bounded_lease() -> None:
    from simulate.services.hosted_sandbox.base import SandboxLaunchSpec
    from simulate.services.hosted_sandbox.e2b import (
        E2BSandboxRuntimeProvider,
        effective_e2b_lease_ttl,
        reset_platform_slots,
    )

    assert effective_e2b_lease_ttl(86400) == 1800
    assert effective_e2b_lease_ttl(600) == 600

    seen_timeouts: list[int] = []

    class _FakeSandbox:
        def __init__(self, sid: str) -> None:
            self.sandbox_id = sid
            self.commands = SimpleNamespace(
                run=lambda *_a, **_kw: SimpleNamespace(exit_code=0)
            )

        @classmethod
        def create(cls, **kwargs: Any) -> _FakeSandbox:
            seen_timeouts.append(int(kwargs["timeout"]))
            return cls(f"sb-{len(seen_timeouts)}")

    prev = _install_fake_e2b(_FakeSandbox)
    reset_platform_slots()
    try:
        provider = E2BSandboxRuntimeProvider()
        long_spec = SandboxLaunchSpec(
            cpu_units=4,
            memory_mb=8192,
            disk_gb=10,
            ttl_seconds=86400,
            os_user="svc-control",
            labels={"futureagi.job": "job-long"},
        )
        short_spec = SandboxLaunchSpec(
            cpu_units=4,
            memory_mb=8192,
            disk_gb=10,
            ttl_seconds=600,
            os_user="svc-control",
            labels={"futureagi.job": "job-short"},
        )
        provider.create(long_spec, timeout=60)
        provider.create(short_spec, timeout=60)
    finally:
        reset_platform_slots()
        _restore_modules(prev)

    assert seen_timeouts == [1800, 600]


def test_e2b_list_sandboxes_parses_paginator_and_filters_metadata() -> None:
    from simulate.services.hosted_sandbox.e2b import E2BSandboxRuntimeProvider

    class _FakePaginator:
        def __init__(self) -> None:
            self.has_next = False
            self._returned = False

        def next_items(self) -> list[Any]:
            if self._returned:
                return []
            self._returned = True
            return [
                SimpleNamespace(
                    sandbox_id="sb-1",
                    metadata={"futureagi.job": "job-1"},
                    started_at="2026-12-18T10:00:00Z",
                    state="running",
                ),
                SimpleNamespace(
                    sandbox_id="sb-2",
                    metadata={"futureagi.job": "job-2"},
                    started_at=datetime(2026, 12, 18, 10, 5, tzinfo=UTC),
                    state="running",
                ),
                SimpleNamespace(
                    sandbox_id="sb-3",
                    metadata={"other": "tag"},
                    started_at="2026-12-18T09:00:00Z",
                    state="running",
                ),
            ]

    class _FakeSandbox:
        @classmethod
        def list(cls, **_kwargs: Any) -> _FakePaginator:
            return _FakePaginator()

    prev = _install_fake_e2b(_FakeSandbox)
    try:
        provider = E2BSandboxRuntimeProvider()
        found = provider.list_sandboxes(metadata={"futureagi.job": "job-1"})
    finally:
        _restore_modules(prev)

    assert len(found) == 1
    assert found[0].id == "sb-1"
    assert found[0].metadata == {"futureagi.job": "job-1"}
    assert found[0].started_at == datetime(2026, 12, 18, 10, 0, tzinfo=UTC)


def test_renew_active_sandbox_lease_extends_and_fails_open() -> None:
    from simulate.services.hosted_sandbox.orphan_reconciler import (
        renew_active_sandbox_lease,
    )

    renewed: list[tuple[str, int]] = []
    ok_provider = SimpleNamespace(
        supports_lease_renewal=True,
        renew_ttl=lambda sbx, ttl: renewed.append((sbx.id, ttl)),
    )
    sbx = SimpleNamespace(id="sb-live")

    assert renew_active_sandbox_lease(ok_provider, sbx, ttl_seconds=86400) is True
    assert renewed == [("sb-live", 1800)]

    failing_provider = SimpleNamespace(
        supports_lease_renewal=True,
        renew_ttl=MagicMock(side_effect=RuntimeError("transient error")),
    )
    assert renew_active_sandbox_lease(failing_provider, sbx) is False


def test_reconcile_orphaned_sandboxes_deletes_only_stale_tagged_unreferenced() -> None:
    from simulate.services.hosted_sandbox.base import SandboxSummary
    from simulate.services.hosted_sandbox.orphan_reconciler import (
        reconcile_orphaned_sandboxes,
    )

    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    sandboxes = [
        SandboxSummary(
            id="sb-orphan-stale",
            metadata={"futureagi.job": "j1"},
            started_at=now - timedelta(minutes=30),
        ),
        SandboxSummary(
            id="sb-active",
            metadata={"futureagi.job": "j2"},
            started_at=now - timedelta(minutes=30),
        ),
        SandboxSummary(
            id="sb-fresh",
            metadata={"futureagi.job": "j3"},
            started_at=now - timedelta(minutes=2),
        ),
        SandboxSummary(
            id="sb-untagged",
            metadata={"env": "dev"},
            started_at=now - timedelta(minutes=60),
        ),
    ]
    deleted_ids: list[str] = []

    class _Provider:
        def list_sandboxes(self, **_kwargs: Any) -> list[SandboxSummary]:
            return list(sandboxes)

        def get(self, sid: str, request_timeout: int = 15) -> Any:
            return SimpleNamespace(id=sid)

        def delete(self, sbx: Any, *, timeout: int, wait: bool) -> bool:
            assert wait is False
            deleted_ids.append(sbx.id)
            return True

    counts = reconcile_orphaned_sandboxes(
        provider=_Provider(),
        grace_seconds=600,
        now=now,
        active_refs={"sb-active"},
    )
    assert deleted_ids == ["sb-orphan-stale"]
    assert counts["listed"] == 4
    assert counts["orphaned"] == 1
    assert counts["deleted"] == 1
    assert counts["skipped_active"] == 1
    assert counts["skipped_grace"] == 1
    assert counts["skipped_untagged"] == 1
    assert counts["errors"] == 0


def test_reconcile_orphaned_sandboxes_dry_run_and_list_error_fail_open() -> None:
    from simulate.services.hosted_sandbox.base import SandboxSummary
    from simulate.services.hosted_sandbox.orphan_reconciler import (
        reconcile_orphaned_sandboxes,
    )

    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    delete_mock = MagicMock()
    dry_provider = SimpleNamespace(
        list_sandboxes=lambda **_kw: [
            SandboxSummary(
                id="sb-orphan",
                metadata={"futureagi.rl_session": "s1"},
                started_at=now - timedelta(minutes=25),
            )
        ],
        get=MagicMock(),
        delete=delete_mock,
    )
    dry_counts = reconcile_orphaned_sandboxes(
        provider=dry_provider,
        grace_seconds=600,
        dry_run=True,
        now=now,
        active_refs=set(),
    )
    assert dry_counts["orphaned"] == 1
    assert dry_counts["deleted"] == 0
    delete_mock.assert_not_called()

    err_provider = SimpleNamespace(
        list_sandboxes=MagicMock(side_effect=RuntimeError("provider list down")),
    )
    err_counts = reconcile_orphaned_sandboxes(
        provider=err_provider,
        now=now,
        active_refs=set(),
    )
    assert err_counts["errors"] == 1
    assert err_counts["deleted"] == 0


def test_renew_active_sandbox_lease_never_shortens_longer_lease() -> None:
    from simulate.services.hosted_sandbox.orphan_reconciler import (
        renew_active_sandbox_lease,
    )

    renewed: list[tuple[str, int]] = []
    provider = SimpleNamespace(
        supports_lease_renewal=True,
        renew_ttl=lambda sbx, ttl: renewed.append((sbx.id, ttl)),
    )
    sbx = SimpleNamespace(id="sb-long")
    now = datetime.now(UTC)

    assert (
        renew_active_sandbox_lease(
            provider,
            sbx,
            current_expires_at=now + timedelta(seconds=7200),
        )
        is False
    )
    assert renewed == []

    assert (
        renew_active_sandbox_lease(
            provider,
            sbx,
            current_expires_at=now + timedelta(seconds=300),
        )
        is True
    )
    assert renewed == [("sb-long", 1800)]
