"""Unit tests for transient control-plane poll handling and sandbox provider caching."""

from __future__ import annotations

import sys
import types
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from django.utils import timezone

from simulate.services import hosted_harness_gateway as gateway_mod
from simulate.services.hosted_sandbox import base as sandbox_base
from simulate.services.hosted_sandbox import e2b as e2b_mod
from simulate.services.hosted_sandbox import factory as factory_mod


def _make_fake_e2b_sdk() -> types.ModuleType:
    mod = types.ModuleType("e2b")
    base_err = type("SandboxException", (Exception,), {})
    mod.SandboxException = base_err  # type: ignore[attr-defined]
    mod.SandboxNotFoundException = type("SandboxNotFoundException", (base_err,), {})  # type: ignore[attr-defined]
    mod.SandboxNotRunningException = type("SandboxNotRunningException", (base_err,), {})  # type: ignore[attr-defined]
    mod.FileNotFoundException = type("FileNotFoundException", (base_err,), {})  # type: ignore[attr-defined]
    mod.RateLimitException = type("RateLimitException", (base_err,), {})  # type: ignore[attr-defined]
    mod.ServiceBusyException = type("ServiceBusyException", (base_err,), {})  # type: ignore[attr-defined]
    mod.AuthenticationException = type("AuthenticationException", (Exception,), {})  # type: ignore[attr-defined]
    mod.InvalidArgumentException = type("InvalidArgumentException", (base_err,), {})  # type: ignore[attr-defined]
    mod.TemplateException = type("TemplateException", (base_err,), {})  # type: ignore[attr-defined]
    mod.TimeoutException = type("TimeoutException", (base_err,), {})  # type: ignore[attr-defined]
    mod.NotEnoughSpaceException = type("NotEnoughSpaceException", (base_err,), {})  # type: ignore[attr-defined]
    return mod


def test_e2b_timeout_429_and_5xx_translate_to_retryable_while_404_is_not_found(
    monkeypatch,
) -> None:
    fake_sdk = _make_fake_e2b_sdk()
    monkeypatch.setitem(sys.modules, "e2b", fake_sdk)

    err_429 = e2b_mod._translate_error(fake_sdk.RateLimitException("429: rate limit"))
    assert isinstance(err_429, sandbox_base.SandboxCapacityError)
    assert isinstance(err_429, sandbox_base.SandboxProviderRetryableError)
    assert err_429.status_code == 429

    err_503 = e2b_mod._translate_error(fake_sdk.SandboxException("503: upstream busy"))
    assert isinstance(err_503, sandbox_base.SandboxProviderRetryableError)
    assert err_503.status_code == 503

    err_timeout = e2b_mod._translate_error(fake_sdk.TimeoutException("408: timed out"))
    assert isinstance(err_timeout, sandbox_base.SandboxProviderRetryableError)
    assert err_timeout.status_code == 408

    err_404 = e2b_mod._translate_error(
        fake_sdk.SandboxNotFoundException("404: sandbox gone")
    )
    assert isinstance(err_404, sandbox_base.SandboxNotFoundError)
    assert not isinstance(err_404, sandbox_base.SandboxProviderRetryableError)


def _build_gateway_for_reconcile(monkeypatch, inspect_exc: Exception) -> dict[str, Any]:
    job = SimpleNamespace(
        id="job-1",
        state="RUNNING",
        payload={},
        refresh_from_db=lambda: None,
    )
    attempt = SimpleNamespace(
        id="att-1",
        job=job,
        job_id=job.id,
        provider_ref="sbx-123",
        state="RUNNING",
        cleanup_verified_at=None,
        terminal_event_received=False,
        heartbeat_at=timezone.now() - timedelta(hours=1),
        created_at=timezone.now() - timedelta(hours=1),
        refresh_from_db=lambda: None,
    )

    gateway = object.__new__(gateway_mod.HostedHarnessGateway)
    gateway.client = SimpleNamespace(name="e2b")

    import simulate.services.harness_releases as harness_releases
    import simulate.services.public_benchmark_runtime.e2b_jobs as bench_jobs

    monkeypatch.setattr(harness_releases, "adaptation_settled", lambda _j: False)
    monkeypatch.setattr(harness_releases, "customization_settled", lambda _j: False)
    monkeypatch.setattr(bench_jobs, "benchmark_job_settled", lambda _j: False)
    monkeypatch.setattr(gateway, "_end_seed_wait_unseen", MagicMock())
    monkeypatch.setattr(
        gateway, "_keep_delivered_results", MagicMock(return_value=False)
    )
    monkeypatch.setattr(gateway, "_delete_and_record", MagicMock(return_value=job))
    monkeypatch.setattr(gateway, "_should_retry", MagicMock(return_value=True))
    monkeypatch.setattr(gateway, "inspect", MagicMock(side_effect=inspect_exc))

    return {"gateway": gateway, "attempt": attempt, "job": job}


def test_reconcile_completed_treats_429_capacity_error_as_transient_without_deleting_sandbox(
    monkeypatch,
) -> None:
    ctx = _build_gateway_for_reconcile(
        monkeypatch,
        sandbox_base.SandboxCapacityError("429: too many requests", status_code=429),
    )
    gw = ctx["gateway"]

    result = gw.reconcile_completed(ctx["attempt"])

    assert result is None
    gw._end_seed_wait_unseen.assert_called_once_with(ctx["attempt"], ctx["job"])
    gw._keep_delivered_results.assert_not_called()
    gw._delete_and_record.assert_not_called()


def test_reconcile_completed_treats_5xx_and_timeout_retryable_errors_as_transient(
    monkeypatch,
) -> None:
    for exc in (
        sandbox_base.SandboxProviderRetryableError(
            "503: service unavailable", status_code=503
        ),
        sandbox_base.SandboxProviderRetryableError(
            "408: control-plane timeout", status_code=408
        ),
    ):
        ctx = _build_gateway_for_reconcile(monkeypatch, exc)
        gw = ctx["gateway"]

        result = gw.reconcile_completed(ctx["attempt"])

        assert result is None
        gw._end_seed_wait_unseen.assert_called_once_with(ctx["attempt"], ctx["job"])
        gw._keep_delivered_results.assert_not_called()
        gw._delete_and_record.assert_not_called()


def test_reconcile_completed_still_marks_404_not_found_as_sandbox_disappeared(
    monkeypatch,
) -> None:
    ctx = _build_gateway_for_reconcile(
        monkeypatch,
        sandbox_base.SandboxNotFoundError("404: sandbox gone", status_code=404),
    )
    gw = ctx["gateway"]
    settled_job = SimpleNamespace(id="job-1", state="RETRY_WAIT")
    monkeypatch.setattr(gateway_mod, "forget_attempt_redaction_values", MagicMock())
    record_cleanup_mock = MagicMock(return_value=settled_job)
    monkeypatch.setattr(gateway_mod, "record_cleanup", record_cleanup_mock)
    monkeypatch.setattr(
        gateway_mod, "_release_remote_browser_semaphore_best_effort", MagicMock()
    )

    result = gw.reconcile_completed(ctx["attempt"])

    assert result is settled_job
    gw._keep_delivered_results.assert_called_once()
    loss = gw._keep_delivered_results.call_args.kwargs["loss"]
    assert loss["code"] == "sandbox_disappeared"
    record_cleanup_mock.assert_called_once()


def test_get_sandbox_provider_caches_instance_for_same_config_and_clears_cleanly(
    monkeypatch,
) -> None:
    factory_mod.clear_sandbox_provider_cache()
    created: list[object] = []

    class _FakeE2BProvider:
        def __init__(self) -> None:
            created.append(self)

    monkeypatch.setattr(factory_mod, "E2BSandboxRuntimeProvider", _FakeE2BProvider)
    monkeypatch.setattr(
        factory_mod.settings, "HOSTED_SANDBOX_PROVIDER", "e2b", raising=False
    )
    monkeypatch.setattr(factory_mod.settings, "E2B_API_KEY", "key-1", raising=False)
    monkeypatch.setattr(
        factory_mod.settings, "ALK_E2B_TEMPLATE_REFERENCE", "tpl:b1", raising=False
    )
    monkeypatch.setattr(
        factory_mod.settings, "ALK_E2B_TEMPLATE_BUILD_ID", "b1", raising=False
    )

    first = factory_mod.get_sandbox_provider()
    second = factory_mod.get_sandbox_provider()
    assert first is second
    assert len(created) == 1

    factory_mod.clear_sandbox_provider_cache()
    third = factory_mod.get_sandbox_provider()
    assert third is not first
    assert len(created) == 2
    factory_mod.clear_sandbox_provider_cache()


def test_get_sandbox_provider_invalidates_cache_on_settings_or_class_change(
    monkeypatch,
) -> None:
    factory_mod.clear_sandbox_provider_cache()

    class _FakeE2BOne:
        pass

    class _FakeE2BTwo:
        pass

    monkeypatch.setattr(factory_mod, "E2BSandboxRuntimeProvider", _FakeE2BOne)
    monkeypatch.setattr(
        factory_mod.settings, "HOSTED_SANDBOX_PROVIDER", "e2b", raising=False
    )
    monkeypatch.setattr(factory_mod.settings, "E2B_API_KEY", "key-a", raising=False)
    monkeypatch.setattr(
        factory_mod.settings, "ALK_E2B_TEMPLATE_REFERENCE", "tpl:b1", raising=False
    )
    monkeypatch.setattr(
        factory_mod.settings, "ALK_E2B_TEMPLATE_BUILD_ID", "b1", raising=False
    )

    p1 = factory_mod.get_sandbox_provider()

    # Changing a setting produces a new provider instance without manual cache clear.
    monkeypatch.setattr(factory_mod.settings, "E2B_API_KEY", "key-b", raising=False)
    p2 = factory_mod.get_sandbox_provider()
    assert p2 is not p1

    # Monkeypatching the provider class also misses the cache cleanly.
    monkeypatch.setattr(factory_mod, "E2BSandboxRuntimeProvider", _FakeE2BTwo)
    p3 = factory_mod.get_sandbox_provider()
    assert isinstance(p3, _FakeE2BTwo)
    assert p3 is not p2
    factory_mod.clear_sandbox_provider_cache()
