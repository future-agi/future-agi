"""Delivery credentials are accepted on writes, never returned on reads."""

import pytest

from accounts.models.organization import Organization
from tracer.models.monitor import UserAlertMonitor
from tracer.serializers.monitor import (
    UserAlertMonitorDetailSerializer,
    UserAlertMonitorSerializer,
)
from tracer.tests.test_monitor import (
    create_other_workspace_project_and_monitor,
    get_result,
    get_result_rows,
)

SECRETS = {
    "slack_webhook_url": "https://hooks.slack.test/synthetic-secret",
    "webhook_url": "https://receiver.example.test/synthetic-secret",
    "pagerduty_routing_key": "synthetic-routing-key",
}
FLAGS = {
    "slack_webhook_url": "slack_configured",
    "webhook_url": "webhook_configured",
    "pagerduty_routing_key": "pagerduty_configured",
}


def assert_masked(data, configured=True):
    for field, flag in FLAGS.items():
        assert field not in data
        assert data[flag] is configured
    assert data["slack_notes"] == "On-call notes"


@pytest.fixture
def secret_monitor(user_alert_monitor):
    for field, value in SECRETS.items():
        setattr(user_alert_monitor, field, value)
    user_alert_monitor.slack_notes = "On-call notes"
    user_alert_monitor.save()
    return user_alert_monitor


@pytest.mark.django_db
class TestMonitorSecretMasking:
    @pytest.mark.parametrize("serializer_class", [UserAlertMonitorSerializer, UserAlertMonitorDetailSerializer])
    def test_both_serializers_are_write_only_and_flags_are_read_only(self, secret_monitor, serializer_class):
        serializer = serializer_class(secret_monitor)
        assert_masked(serializer.data)
        for field, flag in FLAGS.items():
            assert serializer.fields[field].write_only
            assert serializer.fields[flag].read_only
        for field in SECRETS:
            setattr(secret_monitor, field, "")
        assert_masked(serializer_class(secret_monitor).data, configured=False)

    @pytest.mark.parametrize("suffix", ["", "details/"])
    def test_detail_responses(self, auth_client, secret_monitor, suffix):
        response = auth_client.get(f"/tracer/user-alerts/{secret_monitor.id}/{suffix}")
        assert response.status_code == 200, response.data
        assert_masked(get_result(response))

    def test_list_response(self, auth_client, secret_monitor):
        response = auth_client.get("/tracer/user-alerts/")
        assert response.status_code == 200, response.data
        rows = get_result_rows(response)
        assert len(rows) == 1
        assert_masked(rows[0])

    @pytest.mark.parametrize("mode", ["omitted", "clear", "replace"])
    def test_patch_keeps_clears_or_replaces(self, auth_client, secret_monitor, monkeypatch, mode):
        # URL safety is covered separately; do not resolve a hostname in this test.
        monkeypatch.setattr("tracer.serializers.monitor.validate_webhook_url", lambda value: None)
        changes = {} if mode == "omitted" else {
            field: "" if mode == "clear" else f"{value}-replacement"
            for field, value in SECRETS.items()
        }
        response = auth_client.patch(
            f"/tracer/user-alerts/{secret_monitor.id}/",
            {"name": "Renamed", **changes, "pagerduty_configured": False},
            format="json",
        )
        assert response.status_code == 200, response.data
        secret_monitor.refresh_from_db()
        for field, original in SECRETS.items():
            assert getattr(secret_monitor, field) == changes.get(field, original)
        assert_masked(get_result(response), configured=mode != "clear")

    def test_duplicate_copies_secrets_only_on_server(self, auth_client, secret_monitor):
        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(secret_monitor.id), "name": "Copied alert"}, format="json",
        )
        assert response.status_code == 200, response.data
        result = get_result(response)
        assert not set(SECRETS).intersection(result)
        assert all(value not in str(result) for value in SECRETS.values())
        duplicate = UserAlertMonitor.objects.get(pk=result["id"])
        for field, value in SECRETS.items():
            assert getattr(duplicate, field) == value
        assert duplicate.workspace_id == secret_monitor.workspace_id
        assert duplicate.organization_id == secret_monitor.organization_id
        detail = auth_client.get(f"/tracer/user-alerts/{duplicate.id}/details/")
        assert_masked(get_result(detail))

    @pytest.mark.parametrize("other_org", [False, True], ids=["workspace", "organization"])
    def test_foreign_scope_stays_inaccessible(self, auth_client, organization, user, secret_monitor, other_org):
        scope_org = Organization.objects.create(name="Other organization") if other_org else organization
        _, _, foreign = create_other_workspace_project_and_monitor(scope_org, user)
        for field, value in SECRETS.items():
            setattr(foreign, field, value)
        foreign.save()
        response = auth_client.get("/tracer/user-alerts/")
        assert response.status_code == 200
        assert {str(row["id"]) for row in get_result_rows(response)} == {str(secret_monitor.id)}
        for suffix in ["", "details/"]:
            assert auth_client.get(f"/tracer/user-alerts/{foreign.id}/{suffix}").status_code == 404
        assert auth_client.put(f"/tracer/user-alerts/{foreign.id}/", {}, format="json").status_code == 404
        assert auth_client.patch(f"/tracer/user-alerts/{foreign.id}/", {"pagerduty_routing_key": ""}, format="json").status_code == 404
        assert auth_client.post("/tracer/user-alerts/duplicate/", {"id": str(foreign.id), "name": "Forbidden copy"}, format="json").status_code == 404
        foreign.refresh_from_db()
        assert foreign.pagerduty_routing_key == SECRETS["pagerduty_routing_key"]
