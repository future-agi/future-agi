"""Unit tests for E2E settings workflow routing and isolated backend/worker logging."""

from __future__ import annotations

import importlib.util
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

SETTINGS_E2E_PATH = (
    Path(__file__).resolve().parents[2] / "stack" / "backend" / "settings_e2e.py"
)


@dataclass(frozen=True)
class _FakeFeature:
    id: str
    oss_baseline: bool = False


def _load_settings_e2e(
    monkeypatch: pytest.MonkeyPatch,
    *,
    env: dict[str, str],
    job_payloads: dict[str, dict[str, Any]],
) -> tuple[types.ModuleType, dict[str, list[Any]]]:
    calls: dict[str, list[Any]] = {
        "orig_start": [],
        "orig_cancel": [],
        "orig_running": [],
        "orig_fix": [],
        "fake_start": [],
        "fake_cancel": [],
        "fake_running": [],
        "fake_fix": [],
    }

    for key in (
        "E2E_SKILLS_FIXTURES",
        "HARNESS_GUEST_DRIVER",
        "LIVE_VIEW_BACKEND_LOG_PATH",
        "LIVE_VIEW_WORKER_LOG_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, val in env.items():
        monkeypatch.setenv(key, val)

    # Build isolated stub modules so settings_e2e.py can be imported without Django/DB.
    tfc_mod = types.ModuleType("tfc")
    tfc_cap_mod = types.ModuleType("tfc.capabilities")
    tfc_reg_mod = types.ModuleType("tfc.capabilities.registry")
    tfc_reg_mod.FEATURE_REGISTRY = {"error_feed": _FakeFeature(id="error_feed")}
    tfc_svc_mod = types.ModuleType("tfc.capabilities.service")
    tfc_svc_mod._check_self_hosted_ee = lambda feature, org_id: None
    tfc_settings_pkg = types.ModuleType("tfc.settings")
    tfc_prod_settings = types.ModuleType("tfc.settings.settings")
    tfc_prod_settings.INSTALLED_APPS = []
    tfc_prod_settings.SIMULATE_LIVE_VIEW_ENABLED = False
    tfc_prod_settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    tfc_prod_settings.LOGGING = {
        "version": 1,
        "handlers": {"console": {"class": "logging.StreamHandler"}},
        "loggers": {
            "": {"handlers": ["console"], "level": "INFO"},
            "django": {"handlers": ["console"], "level": "INFO"},
            "django_structlog": {"handlers": ["console"], "level": "INFO"},
        },
    }
    tfc_settings_pkg.settings = tfc_prod_settings

    class _FakeQuerySet:
        def __init__(self, row: dict[str, Any] | None) -> None:
            self._row = row

        def values(self, *fields: str) -> _FakeQuerySet:
            return self

        def values_list(self, field: str, flat: bool = False) -> _FakeQuerySet:
            return _FakeQuerySet(
                {"_flat": self._row.get(field) if self._row else None}
                if self._row
                else None
            )

        def first(self) -> Any:
            if self._row is None:
                return None
            if "_flat" in self._row:
                return self._row["_flat"]
            return self._row

    class _FakeJobManager:
        def filter(self, *, id: str) -> _FakeQuerySet:
            payload = job_payloads.get(str(id))
            if payload is None:
                return _FakeQuerySet(None)
            return _FakeQuerySet({"environment_id": None, "payload": payload})

    class _FakeHostedHarnessJob:
        no_workspace_objects = _FakeJobManager()

    class _FakeAgentFixIssueJob:
        no_workspace_objects = _FakeJobManager()

    sim_mod = types.ModuleType("simulate")
    sim_models_mod = types.ModuleType("simulate.models")
    sim_models_mod.HostedHarnessJob = _FakeHostedHarnessJob
    sim_models_mod.AgentFixIssueJob = _FakeAgentFixIssueJob

    sim_temporal_pkg = types.ModuleType("simulate.temporal")
    sim_temporal_client = types.ModuleType("simulate.temporal.client")

    def _orig_start(
        job_id: str,
        endpoint_base_url: str,
        max_infrastructure_attempts: int,
        initial_backoff_seconds: float,
        max_backoff_seconds: float,
        allow_completed_replay: bool = True,
    ) -> str:
        calls["orig_start"].append(
            (
                job_id,
                endpoint_base_url,
                max_infrastructure_attempts,
                initial_backoff_seconds,
                max_backoff_seconds,
                allow_completed_replay,
            )
        )
        return f"temporal:{job_id}"

    sim_temporal_client.start_hosted_harness_gateway_workflow = _orig_start
    sim_temporal_client.cancel_hosted_harness_gateway_workflow = lambda job_id: calls[
        "orig_cancel"
    ].append(job_id)
    sim_temporal_client.hosted_harness_gateway_workflow_running = lambda job_id: (
        calls["orig_running"].append(job_id) or False
    )
    sim_temporal_client.start_agent_fix_issue_workflow = lambda job_id: (
        calls["orig_fix"].append(job_id) or f"temporal-fix:{job_id}"
    )
    sim_temporal_pkg.client = sim_temporal_client

    sim_testing_pkg = types.ModuleType("simulate.testing")
    sim_fg_pkg = types.ModuleType("simulate.testing.fake_guest")
    sim_fg_driver = types.ModuleType("simulate.testing.fake_guest.driver")

    def _fake_start(
        job_id: str,
        *,
        endpoint_base_url: str,
        allow_completed_replay: bool = True,
    ) -> str:
        calls["fake_start"].append((job_id, endpoint_base_url, allow_completed_replay))
        return f"fake:{job_id}"

    sim_fg_driver.dispatch_fake_guest_workflow = _fake_start
    sim_fg_driver.signal_fake_guest_cancel = lambda job_id: calls["fake_cancel"].append(
        job_id
    )
    sim_fg_driver.is_fake_guest_workflow_running = lambda job_id: (
        calls["fake_running"].append(job_id) or True
    )
    sim_fg_driver.dispatch_fake_agent_fix_issue_workflow = lambda job_id: (
        calls["fake_fix"].append(job_id) or f"fake-fix:{job_id}"
    )

    stubs = {
        "tfc": tfc_mod,
        "tfc.capabilities": tfc_cap_mod,
        "tfc.capabilities.registry": tfc_reg_mod,
        "tfc.capabilities.service": tfc_svc_mod,
        "tfc.settings": tfc_settings_pkg,
        "tfc.settings.settings": tfc_prod_settings,
        "simulate": sim_mod,
        "simulate.models": sim_models_mod,
        "simulate.temporal": sim_temporal_pkg,
        "simulate.temporal.client": sim_temporal_client,
        "simulate.testing": sim_testing_pkg,
        "simulate.testing.fake_guest": sim_fg_pkg,
        "simulate.testing.fake_guest.driver": sim_fg_driver,
    }
    for mod_name, mod_obj in stubs.items():
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)

    spec = importlib.util.spec_from_file_location(
        "test_loaded_settings_e2e", SETTINGS_E2E_PATH
    )
    assert spec is not None and spec.loader is not None
    loaded = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(loaded)
    return loaded, calls


def test_e2e_workflow_wrapper_accepts_positional_args_for_non_fake_and_fake_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _loaded, calls = _load_settings_e2e(
        monkeypatch,
        env={},
        job_payloads={
            "job-plain": {"metadata": {"source": "public_benchmark"}},
            "job-fake": {"metadata": {"fake_guest_script": "voice_vapi_happy.yaml"}},
        },
    )
    client = sys.modules["simulate.temporal.client"]

    # Positional 5-arg call (matching public_benchmarks.py / harness_submit.py / run_groups.py).
    result_plain = client.start_hosted_harness_gateway_workflow(
        "job-plain",
        "http://backend:80",
        3,
        2.0,
        30.0,
    )
    assert result_plain == "temporal:job-plain"
    assert calls["orig_start"][-1] == (
        "job-plain",
        "http://backend:80",
        3,
        2.0,
        30.0,
        True,
    )

    # Positional 6-arg call with explicit allow_completed_replay=False.
    result_no_replay = client.start_hosted_harness_gateway_workflow(
        "job-plain",
        "http://backend:80",
        4,
        1.5,
        15.0,
        False,
    )
    assert result_no_replay == "temporal:job-plain"
    assert calls["orig_start"][-1] == (
        "job-plain",
        "http://backend:80",
        4,
        1.5,
        15.0,
        False,
    )

    # Positional call for fake-guest job routes cleanly to fake_guest driver.
    result_fake = client.start_hosted_harness_gateway_workflow(
        "job-fake",
        "http://backend:80",
        3,
        2.0,
        30.0,
        False,
    )
    assert result_fake == "fake:job-fake"
    assert calls["fake_start"] == [("job-fake", "http://backend:80", False)]


def test_e2e_logging_isolates_backend_and_worker_log_handlers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend_log = tmp_path / "backend.log"
    backend_settings, _ = _load_settings_e2e(
        monkeypatch,
        env={"LIVE_VIEW_BACKEND_LOG_PATH": str(backend_log)},
        job_payloads={},
    )
    assert "e2e_live_view_backend" in backend_settings.LOGGING["handlers"]
    assert "e2e_live_view_worker" not in backend_settings.LOGGING["handlers"]
    assert (
        "e2e_live_view_backend"
        in backend_settings.LOGGING["loggers"]["simulate.testing.fake_guest"][
            "handlers"
        ]
    )

    worker_log = tmp_path / "worker.log"
    worker_settings, _ = _load_settings_e2e(
        monkeypatch,
        env={"LIVE_VIEW_WORKER_LOG_PATH": str(worker_log)},
        job_payloads={},
    )
    assert "e2e_live_view_worker" in worker_settings.LOGGING["handlers"]
    assert "e2e_live_view_backend" not in worker_settings.LOGGING["handlers"]
    assert "e2e_live_view_worker" in worker_settings.LOGGING["loggers"][""]["handlers"]
    assert (
        "e2e_live_view_worker"
        in worker_settings.LOGGING["loggers"]["tfc.temporal"]["handlers"]
    )
    assert (
        "e2e_live_view_worker"
        in worker_settings.LOGGING["loggers"]["simulate.tasks"]["handlers"]
    )
