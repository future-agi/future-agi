"""Duplicating an edited alert keeps the source's real destination; masks never save."""

from unittest.mock import patch

import pytest

from tracer.models.monitor import UserAlertMonitor

pytestmark = [pytest.mark.integration, pytest.mark.api, pytest.mark.requires_ee]

SLACK_URL = "https://hooks.slack.com/services/T000/B000/abcdefgh"
WEBHOOK_URL = "https://example.com/hooks/secret-path-1234"
PD_KEY = "R0123456789abcdef"
DT_URL = "https://env999.live.dynatrace.com"
DT_TOKEN = "dt0c01.PUBLIC.TOKENSECRET554433"
DUPLICATE = "/tracer/user-alerts/duplicate/"


@pytest.fixture(autouse=True)
def public_dns():
    """Every host resolves to a public address, with no network."""
    with patch(
        "tfc.utils.webhook_delivery._resolve_pinned_ip", return_value="93.184.216.34"
    ):
        yield


def _result(response):
    data = response.json()
    return data.get("result", data)


def _details(client, monitor):
    response = client.get(f"/tracer/user-alerts/{monitor.id}/details/")
    assert response.status_code == 200
    return _result(response)


def _set_channel(monitor, **fields):
    defaults = {
        "slack_webhook_url": None,
        "webhook_url": None,
        "pagerduty_routing_key": None,
        "dynatrace_environment_url": None,
        "dynatrace_api_token": None,
    }
    defaults.update(fields)
    for name, value in defaults.items():
        setattr(monitor, name, value)
    monitor.save(update_fields=list(defaults))
    return monitor


def _definition(project, details=None, **overrides):
    """The body the alert form sends: every channel field, unused ones blank."""
    details = details or {}
    body = {
        "name": "ignored",
        "project": str(project.id),
        "metric_type": "count_of_errors",
        "threshold_operator": "greater_than",
        "threshold_type": "static",
        "critical_threshold_value": 25,
        "warning_threshold_value": 5,
        "alert_frequency": 60,
        "notification_emails": [],
        "slack_webhook_url": details.get("slack_webhook_url") or "",
        "slack_notes": "",
        "webhook_url": details.get("webhook_url") or "",
        "pagerduty_routing_key": details.get("pagerduty_routing_key") or "",
        "dynatrace_environment_url": details.get("dynatrace_environment_url") or "",
        "dynatrace_api_token": details.get("dynatrace_api_token") or "",
    }
    body.update(overrides)
    return body


def _duplicate(client, source, definition, name="Copy"):
    return client.post(
        DUPLICATE,
        {"id": str(source.id), "name": name, "definition": definition},
        format="json",
    )


@pytest.mark.parametrize(
    "channel",
    [
        {"slack_webhook_url": SLACK_URL},
        {"webhook_url": WEBHOOK_URL},
        {"pagerduty_routing_key": PD_KEY},
        {"dynatrace_environment_url": DT_URL, "dynatrace_api_token": DT_TOKEN},
    ],
    ids=["slack", "webhook", "pagerduty", "dynatrace"],
)
def test_duplicate_with_definition_keeps_masked_secrets(
    auth_client, user_alert_monitor, observe_project, channel
):
    source = _set_channel(user_alert_monitor, **channel)
    details = _details(auth_client, source)
    secret_field = next(f for f in channel if f != "dynatrace_environment_url")
    assert "****" in details[secret_field]

    response = _duplicate(auth_client, source, _definition(observe_project, details))

    assert response.status_code == 200, response.json()
    result = _result(response)
    copy = UserAlertMonitor.objects.get(id=result["id"])
    assert result["message"] == "Copy duplicated successfully"
    assert copy.name == "Copy"
    assert copy.project_id == source.project_id
    assert copy.critical_threshold_value == 25
    for field, value in channel.items():
        assert getattr(copy, field) == value
    assert "duplicated from" in copy.logs[0]["message"]


@pytest.mark.parametrize(
    "channel, field",
    [
        ({"pagerduty_routing_key": PD_KEY}, "pagerduty_routing_key"),
        (
            {"dynatrace_environment_url": DT_URL, "dynatrace_api_token": DT_TOKEN},
            "dynatrace_api_token",
        ),
    ],
    ids=["pagerduty", "dynatrace"],
)
def test_duplicate_with_definition_blank_secret_keeps_source(
    auth_client, user_alert_monitor, observe_project, channel, field
):
    source = _set_channel(user_alert_monitor, **channel)
    details = _details(auth_client, source)
    definition = _definition(observe_project, details, **{field: ""})

    response = _duplicate(auth_client, source, definition)

    assert response.status_code == 200, response.json()
    copy = UserAlertMonitor.objects.get(id=_result(response)["id"])
    assert getattr(copy, field) == channel[field]


def test_duplicate_with_definition_masked_dynatrace_token_other_host_is_400(
    auth_client, user_alert_monitor, observe_project
):
    source = _set_channel(
        user_alert_monitor,
        dynatrace_environment_url=DT_URL,
        dynatrace_api_token=DT_TOKEN,
    )
    details = _details(auth_client, source)
    definition = _definition(
        observe_project,
        details,
        dynatrace_environment_url="https://other.live.dynatrace.com",
    )

    response = _duplicate(auth_client, source, definition)

    assert response.status_code == 400
    assert "dynatrace_api_token" in str(response.json())
    assert not UserAlertMonitor.objects.filter(name="Copy").exists()


def test_duplicate_with_definition_takes_a_new_destination(
    auth_client, user_alert_monitor, observe_project
):
    source = _set_channel(user_alert_monitor, webhook_url=WEBHOOK_URL)
    new_url = "https://example.com/hooks/other-destination"

    response = _duplicate(
        auth_client, source, _definition(observe_project, webhook_url=new_url)
    )

    assert response.status_code == 200, response.json()
    copy = UserAlertMonitor.objects.get(id=_result(response)["id"])
    assert copy.webhook_url == new_url


def test_duplicate_with_definition_switching_channel_drops_source_secret(
    auth_client, user_alert_monitor, observe_project
):
    source = _set_channel(user_alert_monitor, pagerduty_routing_key=PD_KEY)

    response = _duplicate(
        auth_client,
        source,
        _definition(observe_project, webhook_url=WEBHOOK_URL),
    )

    assert response.status_code == 200, response.json()
    copy = UserAlertMonitor.objects.get(id=_result(response)["id"])
    assert copy.webhook_url == WEBHOOK_URL
    assert not copy.pagerduty_routing_key


def test_duplicate_with_definition_legacy_invalid_slack_is_400(
    auth_client, user_alert_monitor, observe_project
):
    legacy_url = "https://notifications.example.invalid/services/T000/B000/abcd"
    source = _set_channel(user_alert_monitor)
    UserAlertMonitor.objects.filter(pk=source.pk).update(slack_webhook_url=legacy_url)
    source.refresh_from_db()
    details = _details(auth_client, source)

    response = _duplicate(auth_client, source, _definition(observe_project, details))

    assert response.status_code == 400
    assert "slack_webhook_url" in str(response.json())
    assert not UserAlertMonitor.objects.filter(name="Copy").exists()


def test_duplicate_with_definition_ignores_project_and_org_in_body(
    auth_client, user_alert_monitor, observe_project
):
    source = _set_channel(user_alert_monitor, webhook_url=WEBHOOK_URL)
    other_project = "00000000-0000-0000-0000-000000000001"
    definition = _definition(observe_project, _details(auth_client, source))
    definition.update(
        project=other_project,
        organization=other_project,
        workspace=other_project,
    )

    response = _duplicate(auth_client, source, definition)

    assert response.status_code == 200, response.json()
    copy = UserAlertMonitor.objects.get(id=_result(response)["id"])
    assert copy.project_id == source.project_id
    assert copy.organization_id == source.organization_id
    assert copy.workspace_id == source.workspace_id


def test_duplicate_with_definition_checks_the_monitor_limit(
    auth_client, user_alert_monitor, observe_project
):
    from tfc.ee_gating import EEResource, FeatureUnavailable
    from tracer.serializers.monitor import UserAlertMonitorEntitlementResponseSerializer
    from tracer.views.monitor import UserAlertMonitorView

    source = _set_channel(user_alert_monitor, webhook_url=WEBHOOK_URL)
    with patch(
        "tfc.ee_gating.check_ee_can_create",
        side_effect=FeatureUnavailable("monitors", detail="Monitor limit reached."),
    ) as check:
        response = _duplicate(auth_client, source, _definition(observe_project))

    assert response.status_code == 402
    check.assert_called_once()
    assert check.call_args.args[0] == EEResource.MONITORS
    assert not UserAlertMonitor.objects.filter(name="Copy").exists()
    declared = UserAlertMonitorView.duplicate._swagger_auto_schema["post"]["responses"]
    assert declared[402] is UserAlertMonitorEntitlementResponseSerializer
    body = UserAlertMonitorEntitlementResponseSerializer(data=response.json())
    assert body.is_valid(), body.errors


def test_duplicate_without_definition_is_unchanged(auth_client, user_alert_monitor):
    source = _set_channel(user_alert_monitor, pagerduty_routing_key=PD_KEY)

    response = auth_client.post(
        DUPLICATE, {"id": str(source.id), "name": "Plain copy"}, format="json"
    )

    assert response.status_code == 200
    copy = UserAlertMonitor.objects.get(name="Plain copy")
    assert copy.pagerduty_routing_key == PD_KEY


@pytest.mark.parametrize(
    "channel, field",
    [
        ({"webhook_url": WEBHOOK_URL}, "webhook_url"),
        ({"pagerduty_routing_key": PD_KEY}, "pagerduty_routing_key"),
        (
            {"dynatrace_environment_url": DT_URL, "dynatrace_api_token": DT_TOKEN},
            "dynatrace_api_token",
        ),
        ({"slack_webhook_url": SLACK_URL}, "slack_webhook_url"),
    ],
    ids=["webhook", "pagerduty", "dynatrace", "slack"],
)
def test_create_rejects_masked_secret(
    auth_client, user_alert_monitor, observe_project, channel, field
):
    source = _set_channel(user_alert_monitor, **channel)
    details = _details(auth_client, source)
    body = _definition(observe_project, details, name="Masked create")

    response = auth_client.post("/tracer/user-alerts/", body, format="json")

    assert response.status_code == 400
    assert field in str(response.json())
    assert not UserAlertMonitor.objects.filter(name="Masked create").exists()


def test_create_with_non_slack_url_is_400(auth_client, observe_project):
    body = _definition(
        observe_project,
        name="Bad slack",
        slack_webhook_url="https://example.com/services/T000/B000/abcd",
    )

    response = auth_client.post("/tracer/user-alerts/", body, format="json")

    assert response.status_code == 400
    assert "slack_webhook_url" in str(response.json())


def test_create_dynatrace_url_without_token_is_400(auth_client, observe_project):
    body = _definition(
        observe_project, name="No token", dynatrace_environment_url=DT_URL
    )

    response = auth_client.post("/tracer/user-alerts/", body, format="json")

    assert response.status_code == 400
    assert "dynatrace_api_token" in str(response.json())
    assert not UserAlertMonitor.objects.filter(name="No token").exists()


def test_threshold_preview_ignores_masked_destinations(
    auth_client, user_alert_monitor, observe_project
):
    source = _set_channel(user_alert_monitor, slack_webhook_url=SLACK_URL)
    body = _definition(observe_project, _details(auth_client, source), name="Prev")

    with patch("tracer.views.monitor.get_threshold_preview") as preview:
        preview.return_value = {
            "series": [],
            "fired_buckets": [],
            "fire_count": 0,
            "bucket_count": 0,
            "evaluated_count": 0,
            "window_start": "2026-01-01T00:00:00Z",
            "window_end": "2026-01-01T01:00:00Z",
        }
        response = auth_client.post("/tracer/user-alerts/preview/", body, format="json")

    assert response.status_code == 200, response.json()


def test_duplicate_with_definition_rejects_other_workspace_source(
    auth_client, organization, user, observe_project
):
    from tracer.tests.test_monitor import create_other_workspace_project_and_monitor

    _, _, other_monitor = create_other_workspace_project_and_monitor(organization, user)
    UserAlertMonitor.no_workspace_objects.filter(pk=other_monitor.pk).update(
        webhook_url=WEBHOOK_URL
    )
    definition = _definition(
        observe_project, webhook_url="https://example.com/****1234"
    )

    response = _duplicate(auth_client, other_monitor, definition, name="X-ws copy")

    assert response.status_code == 404
    assert not UserAlertMonitor.no_workspace_objects.filter(name="X-ws copy").exists()


def test_duplicate_with_definition_rejects_mask_of_another_alert(
    auth_client, user_alert_monitor, observe_project
):
    source = _set_channel(user_alert_monitor, webhook_url=WEBHOOK_URL)
    other = UserAlertMonitor.objects.create(
        organization=source.organization,
        workspace=source.workspace,
        project=source.project,
        name="Other alert",
        metric_type="count_of_errors",
        threshold_operator="greater_than",
        threshold_type="static",
        critical_threshold_value=1,
        alert_frequency=60,
        webhook_url="https://example.com/hooks/other-secret-9876",
    )
    other_mask = _details(auth_client, other)["webhook_url"]
    assert "****" in other_mask

    response = _duplicate(
        auth_client, source, _definition(observe_project, webhook_url=other_mask)
    )

    assert response.status_code == 400
    assert "webhook_url" in str(response.json())
    assert not UserAlertMonitor.objects.filter(name="Copy").exists()
