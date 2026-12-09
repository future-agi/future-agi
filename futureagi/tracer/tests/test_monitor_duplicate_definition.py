"""A form duplicate is one validated create, with server-only credential copying."""

import pytest
from django.db.models.signals import post_save

from accounts.models.organization import Organization
from tracer.models.monitor import UserAlertMonitor
from tracer.tests.test_monitor import create_other_workspace_project_and_monitor, get_result
from tracer.tests.test_monitor_secret_masking import SECRETS, secret_monitor  # noqa: F401


def definition(monitor, **changes):
    return {
        "name": "Edited copy",
        "organization": str(monitor.organization_id),
        "project": str(monitor.project_id),
        "metric_type": monitor.metric_type,
        "metric": None,
        "threshold_metric_value": None,
        "threshold_type": monitor.threshold_type,
        "threshold_operator": monitor.threshold_operator,
        "critical_threshold_value": monitor.critical_threshold_value,
        "warning_threshold_value": monitor.warning_threshold_value,
        "alert_frequency": monitor.alert_frequency,
        "notification_emails": [],
        "slack_notes": "Edited notes",
        "filters": {},
        **changes,
    }


def duplicate(client, monitor, payload):
    return client.post(
        "/tracer/user-alerts/duplicate/",
        {"id": str(monitor.id), "name": "Edited copy", "definition": payload},
        format="json",
    )


@pytest.mark.django_db
class TestDuplicateDefinition:
    @pytest.mark.parametrize("mode", ["omitted", "clear", "replace"])
    def test_single_create_has_final_definition_and_credentials(
        self, auth_client, secret_monitor, user, monkeypatch, mode
    ):
        monkeypatch.setattr("tracer.serializers.monitor.validate_webhook_url", lambda value: None)
        changes = {} if mode == "omitted" else {
            key: "" if mode == "clear" else value + "-replacement"
            for key, value in SECRETS.items()
        }
        writes = []

        def record(sender, instance, created, **kwargs):
            writes.append((created, instance.name, instance.alert_frequency,
                           instance.slack_notes, instance.is_mute,
                           {key: getattr(instance, key) for key in SECRETS}))

        post_save.connect(record, sender=UserAlertMonitor)
        try:
            response = duplicate(auth_client, secret_monitor, definition(
                secret_monitor, alert_frequency=120, is_mute=True, **changes
            ))
        finally:
            post_save.disconnect(record, sender=UserAlertMonitor)
        assert response.status_code == 200, response.data
        expected = {key: changes.get(key, value) for key, value in SECRETS.items()}
        assert writes == [(True, "Edited copy", 120, "Edited notes", True, expected)]
        result = get_result(response)
        assert not set(SECRETS).intersection(result)
        assert all(value not in str(result) for value in SECRETS.values())
        copied = UserAlertMonitor.objects.get(pk=result["id"])
        assert copied.created_by == user
        assert copied.workspace_id == copied.project.workspace_id == secret_monitor.workspace_id
        assert copied.organization_id == secret_monitor.organization_id
        secret_monitor.refresh_from_db()
        for key, value in SECRETS.items():
            assert getattr(secret_monitor, key) == value

    @pytest.mark.parametrize("changes", [
        {"critical_threshold_value": None},
        {"critical_threshold_value": "NaN"},
        {"warning_threshold_value": 10},
        {"alert_frequency": 1},
        {"filters": {"observation_type": ["invalid"]}},
        {"webhook_url": "not a URL"},
        {"metric_type": "service_provider_error_rates", "critical_threshold_value": 2},
        {"threshold_rule": "earlier"},
        {"workspace": "00000000-0000-0000-0000-000000000000"},
        {"created_by": "00000000-0000-0000-0000-000000000000"},
        {"name": "Conflicting name"},
    ])
    def test_invalid_definition_never_creates_a_copy(self, auth_client, secret_monitor, changes):
        before = UserAlertMonitor.objects.count()
        response = duplicate(auth_client, secret_monitor, definition(secret_monitor, **changes))
        assert response.status_code == 400, response.data
        assert UserAlertMonitor.objects.count() == before
        assert not UserAlertMonitor.objects.filter(name="Edited copy").exists()

    def test_full_definition_is_required(self, auth_client, secret_monitor):
        before = UserAlertMonitor.objects.count()
        response = duplicate(auth_client, secret_monitor, {})
        assert response.status_code == 400, response.data
        assert UserAlertMonitor.objects.count() == before

    @pytest.mark.parametrize("fresh", [False, True])
    def test_earlier_rule_is_copied_only_in_legacy_mode(self, auth_client, secret_monitor, fresh):
        secret_monitor.threshold_rule = "earlier"
        secret_monitor.save(update_fields=["threshold_rule"])
        body = {"id": str(secret_monitor.id), "name": "Edited copy"}
        if fresh:
            body["definition"] = definition(secret_monitor)
        response = auth_client.post("/tracer/user-alerts/duplicate/", body, format="json")
        assert response.status_code == 200, response.data
        copied = UserAlertMonitor.objects.get(pk=get_result(response)["id"])
        assert copied.threshold_rule == ("current" if fresh else "earlier")
        assert copied.critical_threshold_value == secret_monitor.critical_threshold_value

    @pytest.mark.parametrize("other_org", [False, True])
    def test_foreign_source_and_project_are_refused(
        self, auth_client, secret_monitor, organization, user, other_org
    ):
        org = Organization.objects.create(name="Other") if other_org else organization
        _, project, foreign = create_other_workspace_project_and_monitor(org, user)
        # The request middleware clears the fixture's ambient workspace. Compare
        # the entire table before/after each refusal, not two different scopes.
        def stored_ids():
            return set(UserAlertMonitor._base_manager.values_list("pk", flat=True))

        before = stored_ids()
        assert {foreign.pk, secret_monitor.pk} <= before
        response = duplicate(auth_client, foreign, definition(secret_monitor))
        assert response.status_code == 404, response.data
        assert stored_ids() == before
        response = duplicate(auth_client, secret_monitor, definition(secret_monitor, project=str(project.id)))
        assert response.status_code == 400, response.data
        assert stored_ids() == before

    def test_organization_cannot_be_reassigned(self, auth_client, secret_monitor):
        org = Organization.objects.create(name="Other")
        before = UserAlertMonitor.objects.count()
        response = duplicate(auth_client, secret_monitor, definition(secret_monitor, organization=str(org.id)))
        assert response.status_code == 400, response.data
        assert UserAlertMonitor.objects.count() == before

    def test_experiment_project_is_refused(self, auth_client, secret_monitor, project):
        before = UserAlertMonitor.objects.count()
        response = duplicate(auth_client, secret_monitor, definition(secret_monitor, project=str(project.id)))
        assert response.status_code == 400, response.data
        assert UserAlertMonitor.objects.count() == before

    def test_eval_must_belong_to_definition_project(self, auth_client, secret_monitor, custom_eval_config):
        before = UserAlertMonitor.objects.count()
        response = duplicate(auth_client, secret_monitor, definition(
            secret_monitor, metric_type="evaluation_metrics", metric=str(custom_eval_config.id)
        ))
        assert response.status_code == 400, response.data
        assert UserAlertMonitor.objects.count() == before

    def test_duplicate_name_is_refused(self, auth_client, secret_monitor):
        secret_monitor.name = "Edited copy"
        secret_monitor.save(update_fields=["name"])
        before = UserAlertMonitor.objects.count()
        response = duplicate(auth_client, secret_monitor, definition(secret_monitor))
        assert response.status_code == 400, response.data
        assert UserAlertMonitor.objects.count() == before
