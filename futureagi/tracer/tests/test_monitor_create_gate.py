"""Sol 6.2 lens #3482: every monitor-creating write passes one quota gate and
a fresh duplicate definition must name a scoped observe project."""

import pytest

from tfc.ee_gating import FeatureUnavailable
from tracer.models.monitor import UserAlertMonitor
from tracer.tests.test_monitor_duplicate_definition import definition
from tracer.tests.test_monitor_secret_masking import secret_monitor  # noqa: F401


def _create_payload(monitor):
    payload = definition(monitor, name="Gated create")
    payload.pop("organization")
    return payload


def _write(client, monitor, mode):
    if mode == "create":
        return client.post("/tracer/user-alerts/", _create_payload(monitor), format="json")
    body = {"id": str(monitor.id), "name": "Gated copy"}
    if mode == "duplicate-definition":
        body["definition"] = definition(monitor, name="Gated copy")
    return client.post("/tracer/user-alerts/duplicate/", body, format="json")


@pytest.mark.django_db
class TestMonitorCreateGate:
    @pytest.mark.parametrize("mode", ["create", "duplicate-legacy", "duplicate-definition"])
    def test_quota_denial_writes_no_row(self, auth_client, secret_monitor, monkeypatch, mode):
        calls = []

        def deny(resource, *, org_id, current_count):
            calls.append((getattr(resource, "value", resource), org_id, current_count))
            raise FeatureUnavailable("monitors", detail="Monitor limit reached.")

        monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", deny)
        before = UserAlertMonitor.objects.count()
        response = _write(auth_client, secret_monitor, mode)
        assert response.status_code == 402, (response.status_code, getattr(response, "data", None))
        assert UserAlertMonitor.objects.count() == before
        live = UserAlertMonitor.objects.filter(
            organization=secret_monitor.organization, deleted=False
        ).count()
        assert calls == [("monitors", str(secret_monitor.organization_id), live)]

    @pytest.mark.parametrize("mode", ["create", "duplicate-legacy", "duplicate-definition"])
    def test_allowed_gate_still_creates(self, auth_client, secret_monitor, monkeypatch, mode):
        monkeypatch.setattr("tracer.serializers.monitor.validate_webhook_url", lambda value: None)
        calls = []
        monkeypatch.setattr(
            "tfc.ee_gating.check_ee_can_create",
            lambda resource, *, org_id, current_count: calls.append(org_id),
        )
        before = UserAlertMonitor.objects.count()
        response = _write(auth_client, secret_monitor, mode)
        assert response.status_code == 200, response.data
        assert UserAlertMonitor.objects.count() == before + 1
        assert calls == [str(secret_monitor.organization_id)]


@pytest.mark.django_db
class TestDuplicateDefinitionProject:
    @pytest.mark.parametrize("project", ["omitted", None])
    def test_missing_project_is_refused_without_write(self, auth_client, secret_monitor, project):
        payload = definition(secret_monitor, name="Gated copy")
        if project == "omitted":
            payload.pop("project")
        else:
            payload["project"] = project
        before = UserAlertMonitor.objects.count()
        response = auth_client.post(
            "/tracer/user-alerts/duplicate/",
            {"id": str(secret_monitor.id), "name": "Gated copy", "definition": payload},
            format="json",
        )
        assert response.status_code == 400, (response.status_code, getattr(response, "data", None))
        assert "project" in str(response.json())
        assert UserAlertMonitor.objects.count() == before
