"""Unit tests for dataset_service resource limit enforcement."""

from __future__ import annotations

import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from model_hub.services import dataset_service
from tfc.constants.api_calls import APICallStatusChoices

pytestmark = [pytest.mark.unit]


def _install_fake_usage_entries(monkeypatch, handler):
    ee_pkg = ModuleType("ee")
    ee_pkg.__path__ = []
    usage_pkg = ModuleType("ee.usage")
    usage_pkg.__path__ = []
    utils_pkg = ModuleType("ee.usage.utils")
    utils_pkg.__path__ = []
    entries_mod = ModuleType("ee.usage.utils.usage_entries")
    entries_mod.log_and_deduct_cost_for_resource_request = handler

    monkeypatch.setitem(sys.modules, "ee", ee_pkg)
    monkeypatch.setitem(sys.modules, "ee.usage", usage_pkg)
    monkeypatch.setitem(sys.modules, "ee.usage.utils", utils_pkg)
    monkeypatch.setitem(sys.modules, "ee.usage.utils.usage_entries", entries_mod)


def test_check_resource_limit_enforces_usage_entries_limit(monkeypatch):
    call_log = MagicMock()
    call_log.status = APICallStatusChoices.RESOURCE_LIMIT.value
    handler = MagicMock(return_value=call_log)
    _install_fake_usage_entries(monkeypatch, handler)

    org = SimpleNamespace(id="org-1")
    ws = SimpleNamespace(id="ws-1")

    allowed = dataset_service._check_resource_limit(org, ws, "dataset_add")

    assert allowed is False
    handler.assert_called_once_with(
        org,
        api_call_type="dataset_add",
        config={},
        workspace=ws,
    )
    call_log.save.assert_not_called()


def test_check_resource_limit_marks_success_when_allowed(monkeypatch):
    call_log = MagicMock()
    call_log.status = APICallStatusChoices.NOT_STARTED.value
    handler = MagicMock(return_value=call_log)
    _install_fake_usage_entries(monkeypatch, handler)

    org = SimpleNamespace(id="org-1")
    ws = SimpleNamespace(id="ws-1")

    allowed = dataset_service._check_resource_limit(
        org, ws, "row_add", config={"total_rows": 5}
    )

    assert allowed is True
    assert call_log.status == APICallStatusChoices.SUCCESS.value
    call_log.save.assert_called_once_with()


def test_create_dataset_returns_resource_limit_error_when_limit_reached(monkeypatch):
    call_log = MagicMock()
    call_log.status = APICallStatusChoices.RESOURCE_LIMIT.value
    _install_fake_usage_entries(monkeypatch, MagicMock(return_value=call_log))

    result = dataset_service.create_dataset(
        name="Over Limit Dataset",
        columns=[{"name": "input", "data_type": "text"}],
        organization=SimpleNamespace(id="org-1"),
        workspace=SimpleNamespace(id="ws-1"),
        user=SimpleNamespace(id="user-1"),
    )

    assert isinstance(result, dataset_service.ServiceError)
    assert result.code == "RESOURCE_LIMIT"


def test_check_resource_limit_allows_when_ee_usage_is_absent(monkeypatch):
    for mod in (
        "ee.usage.utils.usage_entries",
        "ee.usage.utils",
        "ee.usage",
    ):
        monkeypatch.setitem(sys.modules, mod, None)

    assert (
        dataset_service._check_resource_limit(
            SimpleNamespace(id="org-1"), SimpleNamespace(id="ws-1"), "dataset_add"
        )
        is True
    )
