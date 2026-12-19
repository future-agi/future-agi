"""Unit tests for naming offending scenarios on bulk tag limit errors."""

from __future__ import annotations

import importlib.util
import sys
import types
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest


def _ensure_futureagi_on_path() -> None:
    repo_futureagi = str(Path(__file__).resolve().parents[2])
    if repo_futureagi not in sys.path:
        sys.path.insert(0, repo_futureagi)


_ensure_futureagi_on_path()


def _import_tags_module():
    existing_django = sys.modules.get("django")
    has_django = (
        getattr(existing_django, "__spec__", None) is not None
        if existing_django is not None
        else importlib.util.find_spec("django") is not None
    )
    if has_django:
        from simulate.services import harness_scenario_tags

        return harness_scenario_tags

    def _mod(name: str, **attrs):
        m = types.ModuleType(name)
        m.__path__ = []  # type: ignore[attr-defined]
        for k, v in attrs.items():
            setattr(m, k, v)
        sys.modules[name] = m
        return m

    if "django" not in sys.modules:
        _mod("django")
        _mod("django.db", transaction=SimpleNamespace(atomic=lambda: nullcontext()))
        _mod("django.db.models", Q=MagicMock(), QuerySet=object)
        _mod("django.http", QueryDict=dict)
        _mod(
            "django.utils", timezone=SimpleNamespace(now=lambda: "2026-12-19T00:00:00Z")
        )
    if "simulate.services.hosted_harness" not in sys.modules:

        class _HostedHarnessError(Exception):
            def __init__(self, code: str, message: str, *, status_code: int = 400):
                super().__init__(message)
                self.code = code
                self.message = message
                self.status_code = status_code

        _mod("simulate")
        _mod(
            "simulate.models",
            HostedHarnessJob=MagicMock(),
            HostedHarnessScenario=MagicMock(),
        )
        _mod("simulate.models.evidence_import", HarnessScenarioLabel=MagicMock())
        _mod("simulate.models.harness_scenario_tags", HarnessScenarioTags=MagicMock())
        _mod("simulate.services")
        _mod("simulate.services.hosted_harness", HostedHarnessError=_HostedHarnessError)

    path = Path(__file__).resolve().parents[1] / "services" / "harness_scenario_tags.py"
    spec = importlib.util.spec_from_file_location(
        "simulate.services.harness_scenario_tags", path
    )
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["simulate.services.harness_scenario_tags"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_change_tags_names_offending_scenario_when_exceeding_max_tags() -> None:
    hst = _import_tags_module()
    env = SimpleNamespace(id="env-1")
    twenty_tags = [f"t{i}" for i in range(hst.MAX_TAGS_PER_SCENARIO)]
    held = {"scen-ok": ["t0"], "scen-full": twenty_tags}

    with (
        patch.object(hst, "require_known_scenarios", MagicMock()),
        patch.object(hst, "hold_environment", MagicMock()),
        patch.object(hst, "tags_by_key", return_value=held),
        patch.object(hst, "_store") as store_mock,
        patch.object(hst.transaction, "atomic", return_value=nullcontext()),
    ):
        with pytest.raises(hst.HostedHarnessError) as exc_info:
            hst.change_tags(env, ["scen-ok", "scen-full"], add=["extra"])

    assert exc_info.value.code == "scenario_tags_invalid"
    assert exc_info.value.status_code == 400
    assert "at most 20 tags" in str(exc_info.value)
    assert "scen-full" in str(exc_info.value)
    assert "scen-ok" not in str(exc_info.value)
    store_mock.assert_not_called()


def test_change_tags_truncates_long_list_of_offending_scenarios() -> None:
    hst = _import_tags_module()
    env = SimpleNamespace(id="env-1")
    twenty_tags = [f"t{i}" for i in range(hst.MAX_TAGS_PER_SCENARIO)]
    keys = [f"scen-{i}" for i in range(7)]
    held = {k: list(twenty_tags) for k in keys}

    with (
        patch.object(hst, "require_known_scenarios", MagicMock()),
        patch.object(hst, "hold_environment", MagicMock()),
        patch.object(hst, "tags_by_key", return_value=held),
        patch.object(hst, "_store") as store_mock,
        patch.object(hst.transaction, "atomic", return_value=nullcontext()),
    ):
        with pytest.raises(hst.HostedHarnessError) as exc_info:
            hst.change_tags(env, keys, add=["extra"])

    msg = str(exc_info.value)
    assert "scen-0" in msg
    assert "scen-4" in msg
    assert "2 more" in msg
    store_mock.assert_not_called()
