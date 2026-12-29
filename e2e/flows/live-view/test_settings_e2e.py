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
    tfc_prod_settings.MIDDLEWARE = []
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


def test_settings_e2e_import_does_not_touch_simulate_before_apps_ready(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from django.core.exceptions import AppRegistryNotReady

    class _ForbidSimulateImport:
        def find_spec(self, fullname: str, path: Any = None, target: Any = None):
            if fullname == "simulate" or fullname.startswith("simulate."):
                raise AppRegistryNotReady(
                    f"settings_e2e must not import {fullname} before apps are ready"
                )

    for key in (
        "E2E_SKILLS_FIXTURES",
        "HARNESS_GUEST_DRIVER",
        "LIVE_VIEW_BACKEND_LOG_PATH",
        "LIVE_VIEW_WORKER_LOG_PATH",
    ):
        monkeypatch.delenv(key, raising=False)
    for mod_name in list(sys.modules):
        if mod_name == "simulate" or mod_name.startswith("simulate."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)

    tfc_mod = types.ModuleType("tfc")
    tfc_cap_mod = types.ModuleType("tfc.capabilities")
    tfc_reg_mod = types.ModuleType("tfc.capabilities.registry")
    tfc_reg_mod.FEATURE_REGISTRY = {"error_feed": _FakeFeature(id="error_feed")}
    tfc_svc_mod = types.ModuleType("tfc.capabilities.service")
    tfc_svc_mod._check_self_hosted_ee = lambda feature, org_id: None
    tfc_settings_pkg = types.ModuleType("tfc.settings")
    tfc_prod_settings = types.ModuleType("tfc.settings.settings")
    orig_apps = ["simulate"]
    tfc_prod_settings.INSTALLED_APPS = orig_apps
    tfc_prod_settings.MIDDLEWARE = []
    tfc_prod_settings.SIMULATE_LIVE_VIEW_ENABLED = False
    tfc_prod_settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    tfc_prod_settings.LOGGING = {"version": 1, "handlers": {}, "loggers": {}}
    tfc_settings_pkg.settings = tfc_prod_settings
    for mod_name, mod_obj in {
        "tfc": tfc_mod,
        "tfc.capabilities": tfc_cap_mod,
        "tfc.capabilities.registry": tfc_reg_mod,
        "tfc.capabilities.service": tfc_svc_mod,
        "tfc.settings": tfc_settings_pkg,
        "tfc.settings.settings": tfc_prod_settings,
    }.items():
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)

    monkeypatch.setattr(sys, "meta_path", [_ForbidSimulateImport(), *sys.meta_path])

    for driver_value, expect_app in (("", True), ("sandbox", True), ("fake", False)):
        if driver_value:
            monkeypatch.setenv("HARNESS_GUEST_DRIVER", driver_value)
        else:
            monkeypatch.delenv("HARNESS_GUEST_DRIVER", raising=False)
        spec = importlib.util.spec_from_file_location(
            "test_loaded_settings_e2e_lazy", SETTINGS_E2E_PATH
        )
        assert spec is not None and spec.loader is not None
        loaded = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(loaded)
        expected_entry = f"{loaded.__name__}.E2EFakeGuestRoutingConfig"
        assert (expected_entry in loaded.INSTALLED_APPS) is expect_app
        assert orig_apps == ["simulate"]


def test_e2e_workflow_wrapper_accepts_positional_args_for_non_fake_and_fake_callers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded, calls = _load_settings_e2e(
        monkeypatch,
        env={},
        job_payloads={
            "job-plain": {"metadata": {"source": "public_benchmark"}},
            "job-fake": {"metadata": {"fake_guest_script": "voice_vapi_happy.yaml"}},
        },
    )
    app_config = loaded.E2EFakeGuestRoutingConfig(loaded.__name__, loaded)
    app_config.ready()
    # Calling ready() again must remain idempotent and never double-wrap.
    app_config.ready()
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


def test_e2e_logging_skips_unwritable_backend_and_worker_log_paths(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend_log = tmp_path / "unwritable-backend.log"
    worker_log = tmp_path / "unwritable-worker.log"
    orig_open = Path.open

    def _deny_target(self: Path, *args, **kwargs):
        if self in (backend_log, worker_log):
            raise PermissionError(13, "Permission denied", str(self))
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _deny_target)

    settings_mod, _ = _load_settings_e2e(
        monkeypatch,
        env={
            "LIVE_VIEW_BACKEND_LOG_PATH": str(backend_log),
            "LIVE_VIEW_WORKER_LOG_PATH": str(worker_log),
        },
        job_payloads={},
    )
    assert "e2e_live_view_backend" not in settings_mod.LOGGING["handlers"]
    assert "e2e_live_view_worker" not in settings_mod.LOGGING["handlers"]
    for cfg in settings_mod.LOGGING["loggers"].values():
        assert "e2e_live_view_backend" not in cfg.get("handlers", [])
        assert "e2e_live_view_worker" not in cfg.get("handlers", [])


def test_e2e_logging_keeps_writable_worker_handler_when_backend_log_unwritable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    backend_log = tmp_path / "unwritable-backend.log"
    worker_log = tmp_path / "writable-worker.log"
    orig_open = Path.open

    def _deny_backend(self: Path, *args, **kwargs):
        if self == backend_log:
            raise PermissionError(13, "Permission denied", str(self))
        return orig_open(self, *args, **kwargs)

    monkeypatch.setattr(Path, "open", _deny_backend)

    settings_mod, _ = _load_settings_e2e(
        monkeypatch,
        env={
            "LIVE_VIEW_BACKEND_LOG_PATH": str(backend_log),
            "LIVE_VIEW_WORKER_LOG_PATH": str(worker_log),
        },
        job_payloads={},
    )
    assert "e2e_live_view_backend" not in settings_mod.LOGGING["handlers"]
    assert "e2e_live_view_worker" in settings_mod.LOGGING["handlers"]
    assert "e2e_live_view_worker" in settings_mod.LOGGING["loggers"][""]["handlers"]


def test_set_org_live_view_disabled_preserves_other_orgs_global_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed_path = Path(__file__).resolve().parent / "live_view_seed.py"
    spec = importlib.util.spec_from_file_location("test_live_view_seed_flag", seed_path)
    assert spec is not None and spec.loader is not None
    seed_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(seed_mod)

    store: dict[str, Any] = {}

    class _FakeCache:
        def get(self, key: str, default: Any = None) -> Any:
            return store.get(key, default)

        def set(self, key: str, value: Any, timeout: int | None = None) -> None:
            store[key] = value

        def delete(self, key: str) -> None:
            store.pop(key, None)

    django_mod = types.ModuleType("django")
    django_conf_mod = types.ModuleType("django.conf")
    django_conf_mod.settings = types.SimpleNamespace(SIMULATE_LIVE_VIEW_ENABLED=False)
    django_core_mod = types.ModuleType("django.core")
    django_cache_mod = types.ModuleType("django.core.cache")
    django_cache_mod.cache = _FakeCache()
    sim_mod = types.ModuleType("simulate")
    sim_services_mod = types.ModuleType("simulate.services")
    sim_flag_mod = types.ModuleType("simulate.services.live_view_flag")

    def _live_view_enabled(*, org: str | None = None) -> bool:
        if store.get("e2e:live_view_global_disabled"):
            return False
        return not (org and store.get(f"e2e:live_view_disabled_org:{org}"))

    _live_view_enabled.__module__ = "simulate.services.live_view_flag"
    sim_flag_mod.live_view_enabled = _live_view_enabled

    for mod_name, mod_obj in {
        "django": django_mod,
        "django.conf": django_conf_mod,
        "django.core": django_core_mod,
        "django.core.cache": django_cache_mod,
        "simulate": sim_mod,
        "simulate.services": sim_services_mod,
        "simulate.services.live_view_flag": sim_flag_mod,
    }.items():
        monkeypatch.setitem(sys.modules, mod_name, mod_obj)

    # Org B sets global_disabled=True.
    org_b_disable = seed_mod._set_org_live_view_disabled(
        {"organization_id": "org-b", "disabled": True, "global_disabled": True}
    )
    assert org_b_disable["globalDisabled"] is True
    assert store["e2e:live_view_global_disabled"] == "org-b"

    # Org A toggling org-scoped disable on/off without global_disabled MUST NOT clear Org B's global key.
    org_a_disable = seed_mod._set_org_live_view_disabled(
        {"organization_id": "org-a", "disabled": True}
    )
    assert org_a_disable["globalDisabled"] is True
    assert store["e2e:live_view_global_disabled"] == "org-b"

    org_a_restore = seed_mod._set_org_live_view_disabled(
        {"organization_id": "org-a", "disabled": False}
    )
    assert org_a_restore["globalDisabled"] is True
    assert store["e2e:live_view_global_disabled"] == "org-b"

    # Even explicit global_disabled=False from Org A must not clobber Org B's global key.
    org_a_explicit = seed_mod._set_org_live_view_disabled(
        {"organization_id": "org-a", "disabled": False, "global_disabled": False}
    )
    assert org_a_explicit["globalDisabled"] is True
    assert store["e2e:live_view_global_disabled"] == "org-b"

    # Org B restoring itself cleanly clears the global key it set.
    org_b_restore = seed_mod._set_org_live_view_disabled(
        {"organization_id": "org-b", "disabled": False}
    )
    assert org_b_restore["globalDisabled"] is False
    assert "e2e:live_view_global_disabled" not in store


def test_e2e_credential_probe_fixture_only_accepts_synthetic_retell_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loaded, _ = _load_settings_e2e(monkeypatch, env={}, job_payloads={})

    orig_calls: list[dict[str, str]] = []

    class _ProbeResult:
        def __init__(self, **kwargs: Any) -> None:
            self.__dict__.update(kwargs)

    sim_services = types.ModuleType("simulate.services")
    hav_mod = types.ModuleType("simulate.services.harness_agent_versions")

    def _orig_probe(values: dict[str, str]) -> list[Any]:
        orig_calls.append(dict(values))
        return [_ProbeResult(provider="orig", ok=False, rejected=True)]

    hav_mod._probe_values = _orig_probe
    probes_mod = types.ModuleType("simulate.services.harness_credential_probes")
    probes_mod.ProbeResult = _ProbeResult
    target_calls: list[tuple[str, str]] = []

    def _orig_target(connector: str, target_id: str, values: dict[str, str]) -> Any:
        target_calls.append((connector, target_id))
        return _ProbeResult(provider="retell_target", ok=False)

    probes_mod.probe_provider_target = _orig_target

    monkeypatch.setitem(sys.modules, "simulate.services", sim_services)
    monkeypatch.setitem(
        sys.modules, "simulate.services.harness_agent_versions", hav_mod
    )
    monkeypatch.setitem(
        sys.modules, "simulate.services.harness_credential_probes", probes_mod
    )

    mw = loaded.E2ECredentialProbeFixtureMiddleware(lambda req: req)
    # Second initialization stays idempotent and never double-wraps.
    loaded.E2ECredentialProbeFixtureMiddleware(lambda req: req)
    assert mw("ping") == "ping"

    # Synthetic SIM-E2E-068 Retell key succeeds without calling live probes.
    res_fixture = hav_mod._probe_values(
        {"RETELL_API_KEY": "retell-e2e-secret-abc123-4411"}
    )
    assert len(res_fixture) == 1
    assert res_fixture[0].provider == "retell"
    assert res_fixture[0].ok is True
    assert orig_calls == []
    assert (
        probes_mod.probe_provider_target(
            "retell", "agent_1", {"RETELL_API_KEY": "retell-e2e-secret-abc123-4411"}
        )
        is None
    )
    assert target_calls == []

    # Non-fixture Retell keys still run the original probe implementation.
    res_real = hav_mod._probe_values({"RETELL_API_KEY": "not-a-fixture-key"})
    assert len(res_real) == 1
    assert res_real[0].rejected is True
    assert orig_calls == [{"RETELL_API_KEY": "not-a-fixture-key"}]
    target_real = probes_mod.probe_provider_target(
        "retell", "agent_1", {"RETELL_API_KEY": "not-a-fixture-key"}
    )
    assert target_real.ok is False
    assert target_calls == [("retell", "agent_1")]
