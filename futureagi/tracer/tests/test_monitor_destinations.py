"""PagerDuty and Dynatrace alerts, copies of alerts and the anomaly settings,
through the endpoints the alert form calls."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone

from tfc.ee_gating import FeatureUnavailable
from tracer.models.monitor import UserAlertMonitor, mask_delivery_credential
from tracer.utils import monitor as monitor_mod

pytestmark = pytest.mark.django_db

URL = "/tracer/user-alerts/"
ROUTING_KEY = "0123456789abcdef0123456789abcdef"
ENVIRONMENT = "https://abc12345.live.dynatrace.com"
TOKEN = "dt0c01.PUBLIC.SECRETSECRET"
WEBHOOK = "https://hooks.example.com/alerts/secret-path"


@pytest.fixture(autouse=True)
def public_dns():
    """Every host resolves to a public address, with no network."""
    with mock.patch(
        "tfc.utils.webhook_delivery._resolve_pinned_ip", return_value="93.184.216.34"
    ):
        yield


@pytest.fixture
def posted():
    calls = []
    with mock.patch.object(
        monitor_mod,
        "post_webhook",
        side_effect=lambda url, **kwargs: calls.append((url, kwargs)),
    ):
        yield calls


@pytest.fixture
def payload(observe_project):
    def build(**fields):
        # What the form sends for each channel it does not use: an empty value.
        return {
            "name": f"Alert {uuid.uuid4().hex[:6]}",
            "project": str(observe_project.id),
            "metric_type": "count_of_errors",
            "threshold_type": "static",
            "threshold_operator": "greater_than",
            "critical_threshold_value": 10,
            "warning_threshold_value": 5,
            "alert_frequency": 60,
            "filters": {},
            "notification_emails": [],
            "slack_webhook_url": "",
            "slack_notes": "",
            "webhook_url": "",
            "pagerduty_routing_key": "",
            "dynatrace_environment_url": "",
            "dynatrace_api_token": "",
            **fields,
        }

    return build


@pytest.fixture
def create(auth_client, payload):
    def save(**fields):
        body = payload(**fields)
        response = auth_client.post(URL, body, format="json")
        assert response.status_code == 200, response.json()
        return UserAlertMonitor.objects.get(name=body["name"])

    return save


def _fire(monitor):
    now = timezone.now()
    monitor.refresh_from_db()
    monitor_mod._handle_alert_trigger(
        monitor, "too many errors", "critical", now - timedelta(hours=1), now, 12.0, 10
    )


def test_a_pagerduty_alert_is_saved_and_sent(create, posted):
    _fire(create(pagerduty_routing_key=ROUTING_KEY))
    [(url, sent)] = posted
    assert url == "https://events.pagerduty.com/v2/enqueue"
    assert sent["json"]["routing_key"] == ROUTING_KEY


def test_a_dynatrace_alert_is_saved_and_sent(create, posted):
    _fire(
        create(dynatrace_environment_url=ENVIRONMENT + "/", dynatrace_api_token=TOKEN)
    )
    [(url, sent)] = posted
    assert url == f"{ENVIRONMENT}/api/v2/events/ingest"
    assert sent["headers"]["Authorization"] == f"Api-Token {TOKEN}"


@pytest.mark.parametrize(
    "fields, refused",
    [
        ({"dynatrace_environment_url": ENVIRONMENT}, "dynatrace_api_token"),
        ({"dynatrace_api_token": TOKEN}, "dynatrace_environment_url"),
        (
            {
                "dynatrace_environment_url": "http://abc.live.dynatrace.com",
                "dynatrace_api_token": TOKEN,
            },
            "dynatrace_environment_url",
        ),
        (
            {
                "dynatrace_environment_url": "https://user:pw@abc.live.dynatrace.com",
                "dynatrace_api_token": TOKEN,
            },
            "dynatrace_environment_url",
        ),
    ],
)
def test_a_dynatrace_alert_that_could_not_be_sent_is_refused(
    auth_client, payload, fields, refused
):
    response = auth_client.post(URL, payload(**fields), format="json")
    assert response.status_code == 400
    assert refused in str(response.json())
    assert not UserAlertMonitor.objects.exists()


def test_a_dynatrace_address_inside_the_network_is_refused(auth_client, payload):
    from tfc.utils.ssrf_guard import SsrfBlocked

    with mock.patch(
        "tfc.utils.webhook_delivery._resolve_pinned_ip",
        side_effect=SsrfBlocked("private"),
    ):
        response = auth_client.post(
            URL,
            payload(
                dynatrace_environment_url="https://internal.example.com",
                dynatrace_api_token=TOKEN,
            ),
            format="json",
        )
    assert response.status_code == 400
    assert "dynatrace_environment_url" in str(response.json())


def test_an_edit_keeps_the_saved_key_and_never_shows_it(auth_client, create, posted):
    monitor = create(pagerduty_routing_key=ROUTING_KEY)
    details = auth_client.get(f"{URL}{monitor.id}/details/").json()["result"]
    assert details["pagerduty_configured"] is True
    assert ROUTING_KEY not in str(details)

    # The form leaves the key out while its field is empty.
    response = auth_client.patch(
        f"{URL}{monitor.id}/",
        {"name": "Renamed", "critical_threshold_value": 20},
        format="json",
    )
    assert response.status_code == 200, response.json()
    _fire(monitor)
    assert posted[0][1]["json"]["routing_key"] == ROUTING_KEY


def test_a_saved_dynatrace_token_never_goes_to_a_new_address(
    auth_client, create, posted
):
    monitor = create(dynatrace_environment_url=ENVIRONMENT, dynatrace_api_token=TOKEN)
    other = "https://attacker.example.com"
    masked = mask_delivery_credential(TOKEN)
    for change in (
        {"dynatrace_environment_url": other},
        {"dynatrace_environment_url": other, "dynatrace_api_token": masked},
        {"dynatrace_environment_url": other, "dynatrace_api_token": None},
    ):
        response = auth_client.patch(f"{URL}{monitor.id}/", change, format="json")
        assert response.status_code == 400, change
        assert "dynatrace_api_token" in str(response.json())

    response = auth_client.patch(
        f"{URL}{monitor.id}/",
        {"dynatrace_environment_url": other, "dynatrace_api_token": "dt0c01.NEW.KEY"},
        format="json",
    )
    assert response.status_code == 200, response.json()
    _fire(monitor)
    assert posted[0][0].startswith(other)
    assert "NEW" in posted[0][1]["headers"]["Authorization"]


def test_moving_to_another_channel_stops_the_old_one(auth_client, create, posted):
    monitor = create(dynatrace_environment_url=ENVIRONMENT, dynatrace_api_token=TOKEN)
    response = auth_client.patch(
        f"{URL}{monitor.id}/",
        {
            "dynatrace_environment_url": "",
            "dynatrace_api_token": "",
            "pagerduty_routing_key": ROUTING_KEY,
        },
        format="json",
    )
    assert response.status_code == 200, response.json()
    _fire(monitor)
    assert [url for url, _ in posted] == ["https://events.pagerduty.com/v2/enqueue"]


# ── copies ──────────────────────────────────────────────────────────────────


def _copy(auth_client, original, definition):
    name = f"Copy {uuid.uuid4().hex[:6]}"
    response = auth_client.post(
        f"{URL}duplicate/",
        {"id": str(original.id), "name": name, "definition": definition},
        format="json",
    )
    return response, UserAlertMonitor.objects.filter(name=name).first()


def _without(body, *fields):
    return {key: value for key, value in body.items() if key not in fields}


@pytest.mark.parametrize(
    "channel, fields",
    [
        ("webhook_url", {"webhook_url": WEBHOOK}),
        ("pagerduty_routing_key", {"pagerduty_routing_key": ROUTING_KEY}),
        (
            "dynatrace_api_token",
            {"dynatrace_environment_url": ENVIRONMENT, "dynatrace_api_token": TOKEN},
        ),
    ],
)
def test_a_copy_sends_where_the_original_does(
    auth_client, create, payload, posted, channel, fields
):
    original = create(**fields)
    masked = mask_delivery_credential(fields[channel])
    visible = _without(fields, channel)
    # Left out, as the form does it, or repeated masked, as a client may.
    for body in (
        _without(payload(critical_threshold_value=99, **visible), channel),
        payload(critical_threshold_value=99, **visible, **{channel: masked}),
    ):
        response, copy = _copy(auth_client, original, body)
        assert response.status_code == 200, response.json()
        assert fields[channel] not in str(response.json())
        assert copy.critical_threshold_value == 99
        assert getattr(copy, channel) == fields[channel]
        assert copy.threshold_rule == "current"
        posted.clear()
        _fire(copy)
        assert len(posted) == 1


def test_a_copy_moved_to_e_mail_does_not_keep_the_old_destination(
    auth_client, create, payload
):
    original = create(pagerduty_routing_key=ROUTING_KEY)
    response, copy = _copy(
        auth_client, original, payload(notification_emails=["oncall@example.com"])
    )
    assert response.status_code == 200, response.json()
    assert copy.notification_emails == ["oncall@example.com"]
    assert not copy.pagerduty_routing_key


def test_a_copy_for_a_new_dynatrace_address_needs_its_own_token(
    auth_client, create, payload
):
    original = create(dynatrace_environment_url=ENVIRONMENT, dynatrace_api_token=TOKEN)
    body = _without(
        payload(dynatrace_environment_url="https://attacker.example.com"),
        "dynatrace_api_token",
    )
    response, copy = _copy(auth_client, original, body)
    assert response.status_code == 400
    assert "dynatrace_api_token" in str(response.json())
    assert copy is None


def test_a_copy_stays_in_the_original_project_and_is_checked(
    auth_client, create, payload
):
    original = create(webhook_url=WEBHOOK)
    body = payload(project=str(uuid.uuid4()), webhook_url="", is_mute=True)
    response, copy = _copy(auth_client, original, body)
    assert response.status_code == 200, response.json()
    assert copy.project_id == original.project_id
    assert copy.is_mute is False

    response, copy = _copy(auth_client, original, payload(threshold_operator="no"))
    assert response.status_code == 400
    assert copy is None


@pytest.mark.parametrize("definition", [None, {}])
def test_copies_count_against_the_plan(auth_client, create, payload, definition):
    original = create(webhook_url=WEBHOOK)
    body = {"id": str(original.id), "name": "One too many"}
    if definition is not None:
        body["definition"] = payload()
    with mock.patch(
        "tfc.ee_gating.check_ee_can_create",
        side_effect=FeatureUnavailable("monitors", detail="Plan limit."),
    ):
        response = auth_client.post(f"{URL}duplicate/", body, format="json")
    assert response.status_code == 402
    assert UserAlertMonitor.objects.count() == 1


# ── anomaly settings ────────────────────────────────────────────────────────


def _anomaly(create, **fields):
    return create(
        threshold_type="anomaly_detection",
        notification_emails=["oncall@example.com"],
        **fields,
    )


def test_an_anomaly_alert_keeps_its_settings_and_no_levels(
    auth_client, create, payload
):
    monitor = _anomaly(create, anomaly_std_multiplier=2.5, anomaly_history_periods=14)
    assert monitor.anomaly_std_multiplier == 2.5
    assert monitor.anomaly_history_periods == 14
    assert monitor.critical_threshold_value is None
    assert monitor.warning_threshold_value is None

    response = auth_client.post(
        f"{URL}duplicate/", {"id": str(monitor.id), "name": "Same"}, format="json"
    )
    assert response.status_code == 200
    edited, edited_copy = _copy(
        auth_client, monitor, payload(threshold_type="anomaly_detection")
    )
    assert edited.status_code == 200, edited.json()
    for copy in (UserAlertMonitor.objects.get(name="Same"), edited_copy):
        assert (copy.anomaly_std_multiplier, copy.anomaly_history_periods) == (2.5, 14)
        assert copy.last_evaluation_at is None


@pytest.mark.parametrize(
    "field, value",
    [
        ("anomaly_std_multiplier", 0),
        ("anomaly_std_multiplier", 51),
        ("anomaly_history_periods", 2),
        ("anomaly_history_periods", 91),
    ],
)
def test_anomaly_settings_outside_their_range_are_refused(
    auth_client, payload, field, value
):
    body = payload(threshold_type="anomaly_detection", **{field: value})
    response = auth_client.post(URL, body, format="json")
    assert response.status_code == 400
    assert field in str(response.json())


def test_only_the_worker_says_what_a_check_found_and_a_new_rule_learns_again(
    auth_client, create
):
    judged = timezone.now() - timedelta(minutes=5)
    monitor = _anomaly(create, last_evaluation_state="normal")
    assert monitor.last_evaluation_state == ""

    def after(change):
        UserAlertMonitor.objects.filter(pk=monitor.pk).update(
            last_evaluation_state="anomaly", last_evaluation_at=judged
        )
        response = auth_client.patch(f"{URL}{monitor.id}/", change, format="json")
        assert response.status_code == 200, response.json()
        monitor.refresh_from_db()
        return monitor.last_evaluation_state, monitor.last_evaluation_at

    assert after({"name": "Renamed"}) == ("anomaly", judged)
    assert after({"threshold_operator": "greater_than"}) == ("anomaly", judged)
    assert after({"last_evaluation_state": "normal"}) == ("anomaly", judged)
    assert after({"threshold_operator": "less_than"}) == ("", None)
    assert after({"anomaly_std_multiplier": 4}) == ("", None)
    assert after({"alert_frequency": 15}) == ("", None)
    assert after({"metric_type": "span_response_time"}) == ("", None)
