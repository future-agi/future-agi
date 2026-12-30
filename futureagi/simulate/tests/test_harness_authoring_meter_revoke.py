"""When a revoke of an authoring key is confirmed, and how a failure is logged."""

import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from django.utils import timezone

from agentcc.services.gateway_client import GatewayClientError
from simulate.services import harness_authoring_meter as meter

SECRET_BODY = "sensitive upstream response"


def refused(status=None, code=None):
    return GatewayClientError(SECRET_BODY, status_code=status, error_code=code)


NOT_FOUND = refused(404, "key_not_found")
TOMBSTONED = refused(503, "key_not_held_tombstoned")
NOT_BROADCAST = refused(503, "revocation_not_broadcast")
UNAUTHORIZED = refused(401, "unauthorized")
UNAVAILABLE = refused(503)
OTHER_STATUS = refused(502, "key_not_held_tombstoned")
UNREACHABLE = refused()
TRANSPORT = httpx.ReadError(SECRET_BODY)


@pytest.fixture
def revoke(monkeypatch):
    def run(answer, *, expires_in):
        key = SimpleNamespace(
            id=uuid4(),
            expires_at=timezone.now() + expires_in,
            revocation_confirmed_at=None,
            save=Mock(),
        )
        client = Mock()
        client.revoke_key.side_effect = [answer]
        log = Mock()
        monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
        monkeypatch.setattr(meter, "logger", log)
        meter._revoke(key)
        client.revoke_key.assert_called_once_with(meter.key_id(key))
        return key, log

    return run


def assert_confirmed(key, log):
    assert key.revocation_confirmed_at is not None
    key.save.assert_called_once_with(
        update_fields=["revocation_confirmed_at", "updated_at"]
    )
    assert log.mock_calls == []


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"status": "revoked"}, id="revoked"),
        pytest.param(NOT_FOUND, id="not-found"),
        pytest.param(TOMBSTONED, id="tombstoned"),
    ],
)
def test_a_gateway_that_ended_the_key_confirms_the_revoke(revoke, answer):
    assert_confirmed(*revoke(answer, expires_in=timedelta(hours=1)))


@pytest.mark.parametrize(
    ("answer", "level"),
    [
        pytest.param(NOT_BROADCAST, logging.WARNING, id="not-broadcast"),
        pytest.param(UNAUTHORIZED, logging.ERROR, id="unauthorized"),
        pytest.param(UNAVAILABLE, logging.ERROR, id="unavailable"),
        pytest.param(OTHER_STATUS, logging.ERROR, id="other-status"),
        pytest.param(UNREACHABLE, logging.ERROR, id="unreachable"),
        pytest.param(TRANSPORT, logging.ERROR, id="transport"),
    ],
)
def test_a_live_key_stays_unconfirmed_after_a_failed_revoke(revoke, answer, level):
    key, log = revoke(answer, expires_in=timedelta(hours=1))
    assert key.revocation_confirmed_at is None
    key.save.assert_not_called()
    [call] = log.log.call_args_list
    assert call.args[0] == level
    line = call.args[1] % call.args[2:]
    assert line.startswith(f"authoring_meter_revoke_failed key={key.id} ")
    assert SECRET_BODY not in line


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(NOT_BROADCAST, id="not-broadcast"),
        pytest.param(UNREACHABLE, id="unreachable"),
        pytest.param(TRANSPORT, id="transport"),
    ],
)
def test_an_expired_key_needs_no_answer_from_the_gateway(revoke, answer):
    assert_confirmed(*revoke(answer, expires_in=timedelta(seconds=-1)))
