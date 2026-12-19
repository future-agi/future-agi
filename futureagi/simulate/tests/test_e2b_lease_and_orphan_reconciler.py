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


def test_e2b_create_and_renew_bound_lease_only_when_opt_in() -> None:
    from simulate.services.hosted_sandbox.base import SandboxLaunchSpec
    from simulate.services.hosted_sandbox.e2b import (
        E2BSandboxRuntimeProvider,
        clear_sandbox_lease_expiry,
        configured_e2b_lease_ttl,
        effective_e2b_lease_ttl,
        reset_platform_slots,
    )

    assert hasattr(django_settings, "ALK_E2B_LEASE_TTL_SECONDS")
    assert configured_e2b_lease_ttl() == 1800
    assert effective_e2b_lease_ttl(86400) == 1800
    assert effective_e2b_lease_ttl(600) == 600

    seen_timeouts: list[int] = []
    renewed_timeouts: list[int] = []

    class _FakeSandbox:
        def __init__(self, sid: str) -> None:
            self.sandbox_id = sid
            self.commands = SimpleNamespace(
                run=lambda *_a, **_kw: SimpleNamespace(exit_code=0)
            )

        def set_timeout(self, timeout_seconds: int) -> None:
            renewed_timeouts.append(int(timeout_seconds))

        @classmethod
        def create(cls, **kwargs: Any) -> _FakeSandbox:
            seen_timeouts.append(int(kwargs["timeout"]))
            return cls(f"sb-bound-{len(seen_timeouts)}")

    prev = _install_fake_e2b(_FakeSandbox)
    reset_platform_slots()
    try:
        provider = E2BSandboxRuntimeProvider()
        bounded_long_spec = SandboxLaunchSpec(
            cpu_units=4,
            memory_mb=8192,
            disk_gb=10,
            ttl_seconds=86400,
            os_user="svc-control",
            labels={"futureagi.job": "job-long"},
            bounded_lease=True,
        )
        bounded_short_spec = SandboxLaunchSpec(
            cpu_units=4,
            memory_mb=8192,
            disk_gb=10,
            ttl_seconds=600,
            os_user="svc-control",
            labels={"futureagi.job": "job-short"},
            bounded_lease=True,
        )
        sbx = provider.create(bounded_long_spec, timeout=60)
        provider.create(bounded_short_spec, timeout=60)
        with override_settings(ALK_E2B_LEASE_TTL_SECONDS=900):
            assert configured_e2b_lease_ttl() == 900
            provider.create(bounded_long_spec, timeout=60)
        provider.renew_ttl(sbx, 7200, bounded_lease=True)
        provider.renew_ttl(sbx, 7200)
    finally:
        for i in range(1, 4):
            clear_sandbox_lease_expiry(f"sb-bound-{i}")
        reset_platform_slots()
        _restore_modules(prev)

    assert seen_timeouts == [1800, 600, 900]
    assert renewed_timeouts == [1800, 7200]


def test_e2b_non_renewable_callers_preserve_full_ttl() -> None:
    from simulate.services import harness_image_world_sandbox, rl_sessions
    from simulate.services.hosted_sandbox.base import SandboxLaunchSpec
    from simulate.services.hosted_sandbox.e2b import (
        E2BSandboxRuntimeProvider,
        clear_sandbox_lease_expiry,
        reset_platform_slots,
    )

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
            return cls(f"sb-unbounded-{len(seen_timeouts)}")

    prev = _install_fake_e2b(_FakeSandbox)
    reset_platform_slots()
    try:
        with override_settings(HOSTED_SANDBOX_PROVIDER="e2b"):
            rl_ttl = rl_sessions._session_ttl_seconds()
        assert rl_ttl == rl_sessions.MAX_SESSION_SECONDS == 14400

        provider = E2BSandboxRuntimeProvider()
        # Non-renewed callers (rl_sessions 4h, helper_sandbox, image-world inspect)
        # omit bounded_lease (defaults to False) and keep their requested TTL.
        rl_spec = SandboxLaunchSpec(
            cpu_units=4,
            memory_mb=8192,
            disk_gb=10,
            ttl_seconds=rl_ttl,
            os_user="svc-control",
            labels={"futureagi.rl_session": "sess-1"},
        )
        helper_spec = SandboxLaunchSpec(
            cpu_units=4,
            memory_mb=8192,
            disk_gb=10,
            ttl_seconds=3600,
            os_user="svc-control",
            labels={"futureagi.helper": "helper-1"},
        )
        image_world_spec = SandboxLaunchSpec(
            cpu_units=4,
            memory_mb=8192,
            disk_gb=10,
            ttl_seconds=harness_image_world_sandbox.INSPECT_SANDBOX_TTL_SECONDS,
            os_user="svc-control",
            labels={"futureagi.image_world": "img-1"},
        )
        assert rl_spec.bounded_lease is False
        assert helper_spec.bounded_lease is False
        assert image_world_spec.bounded_lease is False

        provider.create(rl_spec, timeout=60)
        provider.create(helper_spec, timeout=60)
        provider.create(image_world_spec, timeout=60)
    finally:
        for i in range(1, 4):
            clear_sandbox_lease_expiry(f"sb-unbounded-{i}")
        reset_platform_slots()
        _restore_modules(prev)

    assert seen_timeouts == [
        14400,
        3600,
        harness_image_world_sandbox.INSPECT_SANDBOX_TTL_SECONDS,
    ]


def test_long_running_attempt_renews_e2b_sandbox_lease_on_inspect_poll(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regression: a 7200s attempt (attempt.expires_at = now + 7200s) MUST renew its
    1800s E2B sandbox lease during inspect() polls based on the sandbox's own lease,
    so E2B never kills the sandbox at T+30 min."""
    from simulate.services.hosted_harness_gateway import HostedHarnessGateway
    from simulate.services.hosted_sandbox.e2b import (
        clear_sandbox_lease_expiry,
        get_sandbox_lease_expiry,
        record_sandbox_lease_expiry,
    )

    sandbox_id = "sb-long-attempt-regression"
    t0 = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    clock = {"now": t0}
    monkeypatch.setattr(
        "simulate.services.hosted_sandbox.orphan_reconciler.timezone.now",
        lambda: clock["now"],
    )

    renew_calls: list[tuple[str, int]] = []
    sandbox = SimpleNamespace(
        id=sandbox_id,
        process=SimpleNamespace(
            get_session_command=lambda *_a, **_kw: SimpleNamespace(
                exit_code=None, status="running"
            )
        ),
    )

    class _FakeE2BClient:
        name = "e2b"
        supports_lease_renewal = True

        def get(self, ref: str, **_kwargs: Any) -> Any:
            assert ref == sandbox_id
            return sandbox

        def renew_ttl(self, sbx: Any, ttl_seconds: int) -> None:
            renew_calls.append((sbx.id, int(ttl_seconds)))

    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = _FakeE2BClient()  # type: ignore[assignment]
    monkeypatch.setattr(gateway, "_entrypoint_command_id", lambda *_a, **_kw: "cmd-1")
    monkeypatch.setattr(gateway, "_sync_offline_control", lambda *_a, **_kw: False)
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *_a, **_kw: False)
    monkeypatch.setattr(gateway, "_sync_build_questions", lambda *_a, **_kw: False)
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *_a, **_kw: None)

    attempt = SimpleNamespace(
        id="att-long-1",
        provider_ref=sandbox_id,
        expires_at=t0 + timedelta(seconds=7200),
        diagnostics_captured_at=None,
        job=None,
    )

    clear_sandbox_lease_expiry(sandbox_id)
    try:
        # Sandbox launched at t0 with bounded 1800s lease while attempt deadline is t0 + 7200s.
        record_sandbox_lease_expiry(sandbox_id, t0 + timedelta(seconds=1800), now=t0)

        # Poll 1 at T+60s: sandbox remaining = 1740s (> 900s margin) -> throttled.
        clock["now"] = t0 + timedelta(seconds=60)
        gateway.inspect(attempt)  # type: ignore[arg-type]
        assert renew_calls == []

        # Poll 2 at T+1000s: sandbox remaining = 800s (<= 900s margin), even though
        # attempt.expires_at is still 6200s away -> MUST renew sandbox lease to 1800s.
        clock["now"] = t0 + timedelta(seconds=1000)
        gateway.inspect(attempt)  # type: ignore[arg-type]
        assert renew_calls == [(sandbox_id, 1800)]
        assert get_sandbox_lease_expiry(sandbox_id) == t0 + timedelta(seconds=2800)

        # Poll 3 at T+1030s: freshly renewed (1770s remaining) -> throttled.
        clock["now"] = t0 + timedelta(seconds=1030)
        gateway.inspect(attempt)  # type: ignore[arg-type]
        assert renew_calls == [(sandbox_id, 1800)]

        # Poll 4 at T+2000s (past the original 30-min TTL!): remaining = 800s -> MUST renew again.
        clock["now"] = t0 + timedelta(seconds=2000)
        gateway.inspect(attempt)  # type: ignore[arg-type]
        assert renew_calls == [(sandbox_id, 1800), (sandbox_id, 1800)]
        assert get_sandbox_lease_expiry(sandbox_id) == t0 + timedelta(seconds=3800)
    finally:
        clear_sandbox_lease_expiry(sandbox_id)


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
    from simulate.services.hosted_sandbox.e2b import clear_sandbox_lease_expiry
    from simulate.services.hosted_sandbox.orphan_reconciler import (
        renew_active_sandbox_lease,
    )

    renewed: list[tuple[str, int]] = []
    ok_provider = SimpleNamespace(
        supports_lease_renewal=True,
        renew_ttl=lambda sbx, ttl: renewed.append((sbx.id, ttl)),
    )
    sbx = SimpleNamespace(id="sb-live-failopen")
    clear_sandbox_lease_expiry(sbx.id)
    try:
        assert renew_active_sandbox_lease(ok_provider, sbx, ttl_seconds=86400) is True
        assert renewed == [("sb-live-failopen", 1800)]

        # Second immediate poll is throttled because lease expiry was recorded.
        assert renew_active_sandbox_lease(ok_provider, sbx, ttl_seconds=86400) is False
        assert renewed == [("sb-live-failopen", 1800)]

        clear_sandbox_lease_expiry(sbx.id)
        failing_provider = SimpleNamespace(
            supports_lease_renewal=True,
            renew_ttl=MagicMock(side_effect=RuntimeError("transient error")),
        )
        assert renew_active_sandbox_lease(failing_provider, sbx) is False

        no_renew_provider = SimpleNamespace(
            supports_lease_renewal=False,
            renew_ttl=MagicMock(),
        )
        assert renew_active_sandbox_lease(no_renew_provider, sbx) is False
        no_renew_provider.renew_ttl.assert_not_called()
    finally:
        clear_sandbox_lease_expiry(sbx.id)


def test_renew_active_sandbox_lease_respects_sandbox_own_lease_and_custom_setting() -> (
    None
):
    from simulate.services.hosted_sandbox.e2b import clear_sandbox_lease_expiry
    from simulate.services.hosted_sandbox.orphan_reconciler import (
        renew_active_sandbox_lease,
    )

    renewed: list[tuple[str, int]] = []
    provider = SimpleNamespace(
        supports_lease_renewal=True,
        renew_ttl=lambda sbx, ttl: renewed.append((sbx.id, ttl)),
    )
    sbx = SimpleNamespace(id="sb-own-lease")
    now = datetime(2026, 12, 19, 12, 0, tzinfo=UTC)
    clear_sandbox_lease_expiry(sbx.id)
    try:
        # Never shortens a sandbox whose own lease already exceeds target TTL.
        assert (
            renew_active_sandbox_lease(
                provider,
                sbx,
                sandbox_lease_expires_at=now + timedelta(seconds=7200),
                now=now,
            )
            is False
        )
        # Throttles while remaining sandbox lease is above the 900s renewal margin.
        assert (
            renew_active_sandbox_lease(
                provider,
                sbx,
                sandbox_lease_expires_at=now + timedelta(seconds=1500),
                now=now,
            )
            is False
        )
        assert renewed == []

        # Renews once sandbox's own lease is within the renewal margin.
        assert (
            renew_active_sandbox_lease(
                provider,
                sbx,
                sandbox_lease_expires_at=now + timedelta(seconds=600),
                now=now,
            )
            is True
        )
        assert renewed == [("sb-own-lease", 1800)]

        # Respects configured ALK_E2B_LEASE_TTL_SECONDS when ttl_seconds is omitted.
        with override_settings(ALK_E2B_LEASE_TTL_SECONDS=3600):
            assert (
                renew_active_sandbox_lease(
                    provider,
                    sbx,
                    sandbox_lease_expires_at=now + timedelta(seconds=1200),
                    now=now,
                )
                is True
            )
        assert renewed == [("sb-own-lease", 1800), ("sb-own-lease", 3600)]
    finally:
        clear_sandbox_lease_expiry(sbx.id)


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
