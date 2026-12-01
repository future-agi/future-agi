"""PagerDuty Events API v2 client: incident keys and sources."""

from unittest.mock import MagicMock, patch

from integrations.services.pagerduty_service import PagerDutyService

CREDENTIALS = {"routing_key": "R0UTINGKEY0000000000000000000000"}


def _post():
    response = MagicMock(status_code=202)
    response.raise_for_status = MagicMock()
    return patch(
        "integrations.services.pagerduty_service.requests.post",
        return_value=response,
    )


class TestPagerDutyAlerts:
    def test_trigger_and_resolve_use_a_caller_supplied_key_and_source(self):
        service = PagerDutyService()
        with _post() as post:
            triggered = service.trigger_alert(
                CREDENTIALS,
                alert_type="critical",
                summary="x" * 2000,
                severity="critical",
                dedup_key="futureagi-monitor:1",
                source="futureagi-monitors",
            )
            resolved = service.resolve_alert(
                CREDENTIALS, dedup_key="futureagi-monitor:1"
            )

        trigger, resolve = (call.kwargs["json"] for call in post.call_args_list)
        assert trigger["event_action"] == "trigger"
        assert trigger["dedup_key"] == "futureagi-monitor:1"
        assert trigger["payload"]["source"] == "futureagi-monitors"
        assert len(trigger["payload"]["summary"]) == 1024
        assert resolve == {
            "routing_key": CREDENTIALS["routing_key"],
            "event_action": "resolve",
            "dedup_key": "futureagi-monitor:1",
        }
        assert triggered["dedup_key"] == resolved["dedup_key"]

    def test_default_key_and_source_are_unchanged_without_overrides(self):
        service = PagerDutyService()
        with _post() as post:
            triggered = service.trigger_alert(
                CREDENTIALS, "error_rate_spike", "Errors spiked", org_id="org-1"
            )
            resolved = service.resolve_alert(CREDENTIALS, "error_rate_spike", "org-1")

        trigger, resolve = (call.kwargs["json"] for call in post.call_args_list)
        assert trigger["payload"]["source"] == "agentcc-gateway"
        assert len(triggered["dedup_key"]) == 32
        assert trigger["dedup_key"] == resolve["dedup_key"] == resolved["dedup_key"]
