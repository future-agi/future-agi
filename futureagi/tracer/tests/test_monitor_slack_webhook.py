"""Slack destinations on monitor writes, reactivation and best-effort delivery."""

import json
from unittest.mock import Mock

import pytest
from django.core.exceptions import ValidationError

from tracer.models.monitor import UserAlertMonitor
from tracer.utils.monitor import _send_slack_notification

SLACK_PATH = "/services/T000/B000/synthetic-token"
SLACK_URL = "https://hooks.slack.com" + SLACK_PATH
LEGACY_URL = "https://notifications.example.invalid" + SLACK_PATH


@pytest.fixture
def legacy_monitor(user_alert_monitor):
    # Represent a row that predates validation without weakening normal saves.
    UserAlertMonitor.objects.filter(pk=user_alert_monitor.pk).update(
        slack_webhook_url=LEGACY_URL,
    )
    user_alert_monitor.refresh_from_db()
    return user_alert_monitor


@pytest.mark.django_db
@pytest.mark.parametrize(
    "url",
    [
        "http://hooks.slack.com" + SLACK_PATH,
        LEGACY_URL,
        "https://hooks.slack.com.example.invalid" + SLACK_PATH,
        "https://user@hooks.slack.com" + SLACK_PATH,
        "https://hooks.slack.com:8443" + SLACK_PATH,
        "https://hooks.slack.com/services/T000/B000",
        SLACK_URL + "?extra=1",
        SLACK_URL + "#extra",
    ],
)
def test_monitor_patch_refuses_other_destinations(auth_client, user_alert_monitor, url):
    previous = user_alert_monitor.slack_webhook_url
    response = auth_client.patch(
        f"/tracer/user-alerts/{user_alert_monitor.pk}/",
        {"slack_webhook_url": url},
        format="json",
    )
    assert response.status_code == 400
    assert b"slack_webhook_url" in response.content
    user_alert_monitor.refresh_from_db()
    assert user_alert_monitor.slack_webhook_url == previous


@pytest.mark.django_db
def test_unified_create_checks_destination_even_when_disabled(
    auth_client, observe_project, monkeypatch
):
    monkeypatch.setattr("tfc.ee_gating.check_ee_can_create", Mock())
    fields = {
        "kind": "metric",
        "project": str(observe_project.pk),
        "name": "Synthetic metric",
        "metric_type": "count_of_errors",
        "threshold_operator": "greater_than",
        "threshold_type": "static",
        "critical_threshold_value": 1,
        "enabled": False,
    }
    response = auth_client.post(
        "/tracer/alerts/", {**fields, "slack_webhook_url": LEGACY_URL}, format="json"
    )
    monitors = UserAlertMonitor.objects.filter(name=fields["name"])
    assert response.status_code == 400
    assert not monitors.exists()
    gov_url = "https://hooks.slack-gov.com:443" + SLACK_PATH
    response = auth_client.post(
        "/tracer/alerts/", {**fields, "slack_webhook_url": gov_url}, format="json"
    )
    assert response.status_code == 201
    assert monitors.get().slack_webhook_url == gov_url


@pytest.mark.django_db
@pytest.mark.parametrize("replacement", [None, "", SLACK_URL])
def test_legacy_monitor_lifecycle(auth_client, legacy_monitor, replacement):
    url = f"/tracer/alerts/metric/{legacy_monitor.pk}/"
    assert auth_client.patch(url, {"enabled": False}, format="json").status_code == 200
    response = auth_client.patch(url, {"enabled": True}, format="json")
    assert response.status_code == 400
    legacy_monitor.refresh_from_db()
    assert legacy_monitor.is_mute
    assert legacy_monitor.slack_webhook_url == LEGACY_URL
    response = auth_client.patch(
        url, {"enabled": True, "slack_webhook_url": replacement}, format="json"
    )
    assert response.status_code == 200
    legacy_monitor.refresh_from_db()
    assert not legacy_monitor.is_mute
    assert legacy_monitor.slack_webhook_url == replacement


@pytest.mark.django_db
def test_model_create_rejects_other_destinations(user_alert_monitor):
    source = user_alert_monitor
    with pytest.raises(ValidationError):
        UserAlertMonitor.objects.create(
            organization=source.organization,
            workspace=source.workspace,
            project=source.project,
            name="Muted monitor",
            metric_type=source.metric_type,
            threshold_operator=source.threshold_operator,
            slack_webhook_url=LEGACY_URL,
            is_mute=True,
        )
    assert not UserAlertMonitor.objects.filter(name="Muted monitor").exists()


@pytest.mark.django_db
def test_model_checks_effective_partial_writes(legacy_monitor):
    monitor = legacy_monitor
    monitor.is_mute = True
    monitor.slack_webhook_url = None
    monitor.save(update_fields=["is_mute"])
    monitor.is_mute = False
    with pytest.raises(ValidationError):
        monitor.save(update_fields=["is_mute"])
    monitor.slack_webhook_url = LEGACY_URL + "/other"
    with pytest.raises(ValidationError):
        monitor.save(update_fields=["slack_webhook_url"])
    monitor.refresh_from_db()
    assert monitor.is_mute
    assert monitor.slack_webhook_url == LEGACY_URL
    monitor.delete()
    monitor.deleted = False
    monitor.is_mute = False
    with pytest.raises(ValidationError):
        monitor.save(update_fields=["deleted", "is_mute"])
    assert UserAlertMonitor.all_objects.get(pk=monitor.pk).deleted


@pytest.mark.django_db
def test_duplicate_and_bulk_enable_validate_saved_url(auth_client, legacy_monitor):
    response = auth_client.post(
        "/tracer/user-alerts/duplicate/",
        {"id": str(legacy_monitor.pk), "name": "Copy"},
        format="json",
    )
    assert response.status_code == 400
    assert not UserAlertMonitor.objects.filter(name="Copy").exists()
    data = {"ids": [str(legacy_monitor.pk)]}
    route = "/tracer/user-alerts/bulk-mute/"
    assert auth_client.post(route, data, format="json").status_code == 200
    response = auth_client.post(route, {**data, "is_mute": False}, format="json")
    assert response.status_code == 400
    legacy_monitor.refresh_from_db()
    assert legacy_monitor.is_mute
    legacy_monitor.slack_webhook_url = SLACK_URL
    legacy_monitor.save(update_fields=["slack_webhook_url"])
    response = auth_client.post(route, {**data, "is_mute": False}, format="json")
    assert response.status_code == 200
    legacy_monitor.refresh_from_db()
    assert not legacy_monitor.is_mute


@pytest.fixture
def no_dns(monkeypatch):
    lookup = Mock(side_effect=AssertionError("No network in monitor delivery tests"))
    monkeypatch.setattr("socket.getaddrinfo", lookup)
    yield
    lookup.assert_not_called()


@pytest.mark.django_db
def test_dispatch_skips_saved_legacy_destination(legacy_monitor, no_dns, monkeypatch):
    post = Mock()
    monkeypatch.setattr("tracer.utils.monitor.post_webhook", post)
    _send_slack_notification(legacy_monitor, "message", "warning")
    post.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (200, None),
        (204, "unexpected_status"),
        (301, "unexpected_status"),
        (302, "unexpected_status"),
        (303, "unexpected_status"),
        (307, "unexpected_status"),
        (308, "unexpected_status"),
        (404, "client_error"),
        (500, "server_error"),
        (503, "server_error"),
        pytest.param(None, "timeout", id="timeout"),
    ],
)
def test_dispatch_posts_blocks_once_without_redirects(
    user_alert_monitor: UserAlertMonitor,
    status: int | None,
    reason: str | None,
    no_dns: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monitor = user_alert_monitor
    monitor.slack_webhook_url = SLACK_URL
    monitor.slack_notes = "Synthetic notes"
    monkeypatch.setattr(
        "tfc.utils.webhook_delivery._resolve_pinned_ip", lambda host: "192.0.2.1"
    )
    open_pool = Mock()
    monkeypatch.setattr("tfc.utils.webhook_delivery._open_pinned_pool", open_pool)
    pool = open_pool.return_value
    response = pool.request.return_value
    if status is None:
        pool.request.side_effect = TimeoutError(SLACK_URL)
    else:
        response.status = status
        response.data = b"Synthetic response"
        response.headers = {"Location": "https://other.example.invalid/event"}
    logger = Mock()
    monkeypatch.setattr("tracer.utils.monitor.logger", logger)

    _send_slack_notification(monitor, "Synthetic message", "critical")

    open_pool.assert_called_once_with("https", "192.0.2.1", "hooks.slack.com", 443, 30)
    pool.request.assert_called_once()
    args, kwargs = pool.request.call_args
    assert args == ("POST", SLACK_PATH)
    assert kwargs["redirect"] is False
    assert kwargs["retries"] is False
    blocks = json.loads(kwargs["body"])["blocks"]
    assert monitor.name in blocks[0]["text"]["text"]
    assert blocks[1]["text"]["text"] == "Synthetic message"
    assert blocks[-1]["text"]["text"] == "*Notes:*\nSynthetic notes"
    if status == 200:
        logger.info.assert_called_once_with(
            "monitor_slack_sent", monitor_id=str(monitor.id)
        )
        logger.error.assert_not_called()
    else:
        logger.info.assert_not_called()
        logger.error.assert_called_once_with(
            "monitor_slack_failed",
            monitor_id=str(monitor.id),
            error_type="TimeoutError" if status is None else "WebhookRejected",
            status_code=status,
            reason=reason,
        )
    rendered = str(logger.mock_calls)
    assert SLACK_PATH not in rendered
    assert "Synthetic message" not in rendered
    assert "Synthetic response" not in rendered


@pytest.mark.django_db
def test_slack_failure_logs_status_code_without_leaking_url_or_exception_text(
    user_alert_monitor, no_dns, monkeypatch
):
    monitor = user_alert_monitor
    monitor.slack_webhook_url = SLACK_URL

    class _ClientStatusError(Exception):
        status_code = 404

    secret_detail = f"failed posting to {SLACK_URL} with body=secret-payload"
    monkeypatch.setattr(
        "tracer.utils.monitor.post_webhook",
        Mock(side_effect=_ClientStatusError(secret_detail)),
    )
    logger = Mock()
    monkeypatch.setattr("tracer.utils.monitor.logger", logger)

    _send_slack_notification(monitor, "Synthetic message", "critical")

    logger.error.assert_called_once_with(
        "monitor_slack_failed",
        monitor_id=str(monitor.id),
        error_type="_ClientStatusError",
        status_code=404,
        reason="client_error",
    )
    rendered = str(logger.mock_calls)
    assert SLACK_PATH not in rendered
    assert "secret-payload" not in rendered


@pytest.mark.unit
def test_slack_notification_escapes_mrkdwn_in_message_and_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_post = Mock()

    monkeypatch.setattr("tracer.utils.monitor.post_webhook", fake_post)
    monitor = Mock(
        id="00000000-0000-0000-0000-000000000001",
        name="Latency <!channel>",
        slack_webhook_url=SLACK_URL,
        slack_notes="See <https://example.invalid|details> & <!here>",
    )
    _send_slack_notification(
        monitor,
        "Project A & B triggered <!channel> <https://example.invalid|link>",
        "warning",
    )

    fake_post.assert_called_once()
    blocks = fake_post.call_args_list[0].kwargs["json"]["blocks"]
    body_text = blocks[1]["text"]["text"]
    assert "<!channel>" not in body_text
    assert "<https://example.invalid|link>" not in body_text
    assert "&lt;!channel&gt;" in body_text
    assert "&lt;https://example.invalid|link&gt;" in body_text
    assert "Project A &amp; B" in body_text

    notes_text = blocks[3]["text"]["text"]
    assert notes_text.startswith("*Notes:*\n")
    assert "<!here>" not in notes_text
    assert "&lt;!here&gt;" in notes_text
    assert "&lt;https://example.invalid|details&gt; &amp;" in notes_text
