"""Unit tests for self-hosted default Omega rollout admission (OME-1655)
and bootstrap Redis 6380 mismatch diagnostic (OME-1628).
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch

import pytest

from omega_rollout import products as p
from omega_rollout.service import seed_selfhost_defaults
from tfc.licensing.types import DeploymentLocation
from tfc.management.commands.bootstrap_install import BootstrapError, wait_tcp

pytestmark = pytest.mark.unit


def test_seed_selfhost_defaults_is_noop_on_cloud():
    with (
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=DeploymentLocation.CLOUD,
        ),
        patch("omega_rollout.models.ProductRollout.objects.get_or_create") as mock_goc,
    ):
        assert seed_selfhost_defaults() == []
        mock_goc.assert_not_called()


def test_seed_selfhost_defaults_respects_opt_out_env(monkeypatch):
    monkeypatch.setenv("OMEGA_SELFHOST_DEFAULT_ADMIT", "false")
    with (
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("omega_rollout.models.ProductRollout.objects.get_or_create") as mock_goc,
    ):
        assert seed_selfhost_defaults() == []
        mock_goc.assert_not_called()


def test_seed_selfhost_defaults_seeds_all_hosted_products_at_ga_and_bumps_epoch(
    monkeypatch,
):
    monkeypatch.delenv("OMEGA_SELFHOST_DEFAULT_ADMIT", raising=False)
    created_calls = []

    def fake_get_or_create(*, product, defaults):
        created_calls.append((product, defaults))
        return MagicMock(product=product), True

    fake_epoch = MagicMock(pk=1)
    with (
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("django.db.transaction.atomic"),
        patch(
            "omega_rollout.models.ProductRollout.objects.get_or_create",
            side_effect=fake_get_or_create,
        ),
        patch(
            "omega_rollout.models.RolloutEpoch.objects.get_or_create",
            return_value=(fake_epoch, False),
        ),
        patch("omega_rollout.models.RolloutEpoch.objects.filter") as mock_epoch_filter,
    ):
        seeded = seed_selfhost_defaults()

    assert seeded == list(p.HOSTED_PRODUCTS)
    for product, defaults in created_calls:
        assert defaults == {"stage": p.S3, "percentage": 100, "paused": False}
    mock_epoch_filter.return_value.update.assert_called_once()


def test_seed_selfhost_defaults_preserves_existing_operator_rows(monkeypatch):
    monkeypatch.delenv("OMEGA_SELFHOST_DEFAULT_ADMIT", raising=False)
    with (
        patch(
            "tfc.capabilities.service.get_deployment_location",
            return_value=DeploymentLocation.SELF_HOSTED,
        ),
        patch("django.db.transaction.atomic"),
        patch(
            "omega_rollout.models.ProductRollout.objects.get_or_create",
            return_value=(MagicMock(), False),
        ),
        patch("omega_rollout.models.RolloutEpoch.objects.filter") as mock_epoch_filter,
    ):
        assert seed_selfhost_defaults() == []
    mock_epoch_filter.return_value.update.assert_not_called()


def test_bootstrap_wait_tcp_diagnoses_redis_6380_vs_6379_mismatch():
    now = [0.0]
    logs: list[str] = []

    def fake_clock():
        return now[0]

    def fake_sleep(seconds):
        now[0] += seconds

    def fake_connect(addr, timeout=None):
        host, port = addr
        if port == 6379:
            return MagicMock()
        raise ConnectionRefusedError("port 6380 refused")

    with (
        patch("socket.create_connection", side_effect=fake_connect),
        pytest.raises(BootstrapError) as exc_info,
    ):
        wait_tcp(
            "Redis",
            "127.0.0.1",
            6380,
            timeout=2,
            log=logs.append,
            clock=fake_clock,
            sleep=fake_sleep,
        )

    assert any("127.0.0.1:6379" in line and "FUTURE_AGI_VERSION" in line for line in logs)
    assert "127.0.0.1:6379" in str(exc_info.value)
    assert "--from-source" in str(exc_info.value)
