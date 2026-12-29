from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from simulate.services import hosted_harness_gateway as gateway_module
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.services.hosted_sandbox import (
    DaytonaSandboxRuntimeProvider,
    E2BSandboxRuntimeProvider,
)


class _Client:
    def __init__(self, **attrs) -> None:
        self.renewed = []
        self.__dict__.update(attrs)

    def get(self, ref, request_timeout=None):
        return SimpleNamespace(id=ref)

    def renew_ttl(self, sandbox, ttl_seconds):
        self.renewed.append((sandbox.id, ttl_seconds))


def _gateway(client, monkeypatch):
    gateway = HostedHarnessGateway.__new__(HostedHarnessGateway)
    gateway.client = client
    manager = MagicMock()
    monkeypatch.setattr(
        gateway_module.HostedHarnessConversationLease,
        "no_workspace_objects",
        manager,
    )
    return gateway, manager


def _lease():
    return SimpleNamespace(id="lease-1", provider_ref="sbx-1", conversation_id="c1")


def test_daytona_reports_no_lease_renewal():
    assert DaytonaSandboxRuntimeProvider.supports_lease_renewal is False
    assert E2BSandboxRuntimeProvider.supports_lease_renewal is True


def test_chat_idle_window_keeps_deadline_when_provider_cannot_renew(monkeypatch):
    client = _Client(supports_lease_renewal=False)
    gateway, manager = _gateway(client, monkeypatch)

    assert gateway._renew_chat_idle_window(_lease()) is True

    manager.filter.assert_not_called()
    assert client.renewed == []


@pytest.mark.django_db
def test_chat_idle_window_still_extends_when_provider_renews(monkeypatch):
    from simulate.models import HostedHarnessConversationLease

    client = _Client(supports_lease_renewal=True)
    gateway, manager = _gateway(client, monkeypatch)
    manager.filter.return_value.exclude.return_value.update.return_value = 1

    assert gateway._renew_chat_idle_window(_lease()) is True

    assert len(client.renewed) == 1
    manager.filter.assert_called_once_with(id="lease-1", provider_ref="sbx-1")
    gone = HostedHarnessConversationLease.State
    manager.filter.return_value.exclude.assert_called_once_with(
        state__in=(gone.EXPIRED, gone.RELEASED)
    )
    update = manager.filter.return_value.exclude.return_value.update
    update.assert_called_once()
    assert "expires_at" in update.call_args.kwargs
