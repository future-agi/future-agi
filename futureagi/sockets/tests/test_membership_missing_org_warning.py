"""MembershipSocketGuard warns once when a DataConsumer has no organization id."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from sockets.consumer import DataConsumer


@pytest.mark.asyncio
async def test_ensure_member_logs_warning_once_when_organization_id_missing(
    monkeypatch,
):
    from unittest.mock import MagicMock

    consumer = DataConsumer()
    consumer.user = SimpleNamespace(id=uuid4())
    consumer.organization_id = None

    warn_mock = MagicMock()
    monkeypatch.setattr("sockets.membership.logger.warning", warn_mock)

    assert await consumer._membership.ensure_member() is False
    assert await consumer._membership.ensure_member() is False
    warn_mock.assert_called_once()
    assert warn_mock.call_args.args[0] == "socket_membership_missing_organization"
