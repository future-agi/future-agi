"""The t41 Dynatrace destination under the write-only monitor credential rules.

Dynatrace's API token is a delivery credential like the PagerDuty routing key
and both webhook URLs: a fresh-definition duplicate accepts it, monitor reads
never document or return it, and Sentry scrubs it by name. Synthetic values only.
"""

import json

import pytest

from tfc.logging.sentry import _get_before_send
from tracer.models.monitor import UserAlertMonitor
from tracer.serializers.monitor import UserAlertMonitorReadSerializer
from tracer.tests.test_monitor import get_result
from tracer.tests.test_monitor_duplicate_definition import definition, duplicate
from tracer.tests.test_monitor_secret_masking import SECRETS, secret_monitor  # noqa: F401

ENVIRONMENT = "https://tenant.example.test/e/synthetic-environment"
TOKEN = "SYNTH-DYNATRACE-TOKEN-5211"


@pytest.fixture
def allow_destinations(monkeypatch):
    monkeypatch.setattr(
        "tracer.serializers.monitor.validate_webhook_url", lambda *args, **kwargs: None
    )


@pytest.mark.django_db
class TestDynatraceDuplicateDefinition:
    def test_definition_duplicate_saves_a_dynatrace_destination(
        self, auth_client, secret_monitor, allow_destinations
    ):
        response = duplicate(auth_client, secret_monitor, definition(
            secret_monitor,
            slack_webhook_url="",
            webhook_url="",
            pagerduty_routing_key="",
            dynatrace_environment_url=ENVIRONMENT,
            dynatrace_api_token=TOKEN,
        ))
        assert response.status_code == 200, response.data
        result = get_result(response)
        assert TOKEN not in json.dumps(result, default=str)
        copied = UserAlertMonitor.objects.get(pk=result["id"])
        assert copied.dynatrace_environment_url == ENVIRONMENT
        assert copied.dynatrace_api_token == TOKEN
        assert all(not getattr(copied, field) for field in SECRETS)

    def test_definition_duplicate_still_requires_a_dynatrace_token(
        self, auth_client, secret_monitor, allow_destinations
    ):
        before = UserAlertMonitor.objects.count()
        response = duplicate(auth_client, secret_monitor, definition(
            secret_monitor, dynatrace_environment_url=ENVIRONMENT
        ))
        assert response.status_code == 400
        assert "dynatrace_api_token" in json.dumps(response.data, default=str)
        assert UserAlertMonitor.objects.count() == before


@pytest.mark.django_db
def test_documented_monitor_read_omits_the_dynatrace_token():
    fields = set(UserAlertMonitorReadSerializer().fields)
    assert "dynatrace_api_token" not in fields
    assert "dynatrace_environment_url" in fields


def test_sentry_scrubs_the_dynatrace_token_by_name():
    body = {"name": "copy", "dynatrace_api_token": TOKEN}
    event = {
        "request": {"url": "https://app.example.test/elsewhere/", "data": body},
        "extra": {"payload": {"definition": body}},
        "exception": {"values": [{
            "type": "RuntimeError",
            "value": "synthetic failure",
            "stacktrace": {"frames": [{
                "module": "tracer.views.monitor",
                "function": "duplicate",
                "vars": {"data": body},
            }]},
        }]},
    }
    scrubbed = _get_before_send()(event, {})
    assert scrubbed is not None
    assert TOKEN not in json.dumps(scrubbed, default=str)
