"""Editing, deleting and test-sending one alert channel.

Gateway > Monitoring > Channels edits a channel in place: its name, type, URL
and headers. A URL or header value sent back masked keeps the stored one, and
a rename follows into the rules that notify the channel, as a delete does:
the deleted name leaves every rule in the same write. Send test asks the
gateway to deliver one sample alert through the saved channel and reports
the destination's answer.
"""

import socket
from unittest.mock import MagicMock, patch

import pytest

from agentcc.models import AgentccOrgConfig
from agentcc.services import outbound_settings
from agentcc.services.alert_channels import (
    GATEWAY_CANNOT_TEST,
    GATEWAY_LACKS_CHANNEL,
    GATEWAY_UNREACHABLE,
    channel_test_result,
    edit_alert_channel,
    find_alert_channel,
    send_channel_test,
    without_removed_channels,
)
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.org_config_secrets import (
    OrgConfigSecretMissing,
    OrgConfigSecretTargetChanged,
    mask_org_config_secrets,
)
from agentcc.services.outbound_settings import ENCRYPTED_SENTINEL
from agentcc.services.settings_errors import SettingsRefused
from agentcc.services.url_safety import ALLOW_PRIVATE_PROVIDER_URLS_ENV

TEAMS_URL = (
    "https://contoso.webhook.office.com/webhookb2/"
    "0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0@tenant/IncomingWebhook/abcdef0123456789abcdef"
)
NEW_TEAMS_URL = (
    "https://contoso.webhook.office.com/webhookb2/"
    "11112222-3333-4444-5555-666677778888@tenant/IncomingWebhook/fedcba9876543210fedcba"
)
PUBLIC = "104.18.6.192"


def _alerting():
    return {
        "enabled": True,
        "channels": [
            {
                "name": "teams",
                "type": "webhook",
                "url": TEAMS_URL,
                "headers": {"X-Api-Key": "k-123"},
                "severity_filter": "critical",
            },
            {"name": "audit-log", "type": "log"},
        ],
        "rules": [
            {"name": "errors", "metric": "error_count", "channels": ["teams"]},
            {
                "name": "cost",
                "metric": "cost_total",
                "channels": ["audit-log", "teams"],
            },
            {"name": "latency", "metric": "latency_avg", "channels": ["audit-log"]},
        ],
    }


def _shown(alerting):
    """The channel as a config read shows it."""
    return mask_org_config_secrets("alerting", alerting)["channels"][0]


# ---------------------------------------------------------------------------
# edit_alert_channel: no database
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_rename_keeps_masked_url_and_headers_and_follows_into_rules():
    stored = _alerting()
    shown = _shown(stored)
    assert ENCRYPTED_SENTINEL in shown["url"]
    assert shown["headers"]["X-Api-Key"] == ENCRYPTED_SENTINEL

    edited = edit_alert_channel(
        stored,
        "teams",
        {
            "name": "teams-oncall",
            "type": "webhook",
            "url": shown["url"],
            "headers": shown["headers"],
        },
    )

    channel = edited["channels"][0]
    assert channel["name"] == "teams-oncall"
    assert channel["url"] == TEAMS_URL
    assert channel["headers"] == {"X-Api-Key": "k-123"}
    # A field the form does not edit is kept.
    assert channel["severity_filter"] == "critical"
    assert [r["channels"] for r in edited["rules"]] == [
        ["teams-oncall"],
        ["audit-log", "teams-oncall"],
        ["audit-log"],
    ]
    # The stored section is not changed in place.
    assert stored["channels"][0]["name"] == "teams"


@pytest.mark.unit
def test_replacing_url_and_header_saves_new_values():
    edited = edit_alert_channel(
        _alerting(),
        "teams",
        {
            "name": "teams",
            "type": "webhook",
            "url": NEW_TEAMS_URL,
            "headers": {"X-Api-Key": "k-456", "X-Env": "prod"},
        },
    )
    channel = edited["channels"][0]
    assert channel["url"] == NEW_TEAMS_URL
    assert channel["headers"] == {"X-Api-Key": "k-456", "X-Env": "prod"}
    assert edited["rules"][0]["channels"] == ["teams"]


@pytest.mark.unit
def test_teams_channel_keeps_its_masked_url():
    stored = _alerting()
    stored["channels"][0] = {
        "name": "teams",
        "type": "teams",
        "url": TEAMS_URL,
    }
    shown = _shown(stored)
    assert shown["url"] != TEAMS_URL
    edited = edit_alert_channel(
        stored,
        "teams",
        {"name": "teams", "type": "teams", "url": shown["url"]},
    )
    assert edited["channels"][0] == {
        "name": "teams",
        "type": "teams",
        "url": TEAMS_URL,
    }


@pytest.mark.unit
def test_removing_every_header_drops_them():
    shown = _shown(_alerting())
    edited = edit_alert_channel(
        _alerting(),
        "teams",
        {"name": "teams", "type": "webhook", "url": shown["url"], "headers": {}},
    )
    assert "headers" not in edited["channels"][0]
    assert edited["channels"][0]["url"] == TEAMS_URL


@pytest.mark.unit
def test_masked_header_with_new_url_is_refused():
    # A saved header value is sent only to the address it was saved for.
    shown = _shown(_alerting())
    with pytest.raises(OrgConfigSecretTargetChanged):
        edit_alert_channel(
            _alerting(),
            "teams",
            {
                "name": "teams",
                "type": "webhook",
                "url": NEW_TEAMS_URL,
                "headers": shown["headers"],
            },
        )


@pytest.mark.unit
def test_masked_header_that_was_never_stored_is_refused():
    shown = _shown(_alerting())
    with pytest.raises(OrgConfigSecretMissing):
        edit_alert_channel(
            _alerting(),
            "teams",
            {
                "name": "teams",
                "type": "webhook",
                "url": shown["url"],
                "headers": {"X-Other": ENCRYPTED_SENTINEL},
            },
        )


@pytest.mark.unit
def test_changing_type_with_masked_url_is_refused():
    shown = _shown(_alerting())
    with pytest.raises(OrgConfigSecretTargetChanged):
        edit_alert_channel(
            _alerting(),
            "teams",
            {"name": "teams", "type": "slack", "url": shown["url"]},
        )


@pytest.mark.unit
def test_log_channel_stores_no_url_or_headers():
    edited = edit_alert_channel(
        _alerting(),
        "teams",
        {"name": "teams", "type": "log", "url": "", "headers": {"A": "b"}},
    )
    assert edited["channels"][0] == {
        "name": "teams",
        "severity_filter": "critical",
        "type": "log",
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "changes, message",
    [
        ({"name": "audit-log", "type": "webhook", "url": NEW_TEAMS_URL}, "already has"),
        ({"name": " ", "type": "webhook", "url": NEW_TEAMS_URL}, "name is required"),
        ({"name": "teams", "type": "email", "url": NEW_TEAMS_URL}, "type must be"),
        ({"name": "teams", "type": "webhook", "url": ""}, "url is required"),
        (
            {
                "name": "teams",
                "type": "webhook",
                "url": NEW_TEAMS_URL,
                "enabled": False,
            },
            "only name, type, url and headers",
        ),
    ],
)
def test_invalid_edits_are_refused(changes, message):
    with pytest.raises(SettingsRefused, match=message):
        edit_alert_channel(_alerting(), "teams", changes)


@pytest.mark.unit
def test_missing_and_ambiguous_channels_are_refused():
    with pytest.raises(SettingsRefused, match="no channel named 'gone'"):
        edit_alert_channel(
            _alerting(), "gone", {"name": "gone", "type": "log", "url": ""}
        )
    twice = _alerting()
    twice["channels"].append({"name": "teams", "type": "log"})
    with pytest.raises(SettingsRefused, match="more than one channel"):
        find_alert_channel(twice, "teams")


@pytest.mark.unit
def test_name_keyed_channels_are_renamed_in_place():
    stored = {
        "channels": {
            "first": {"type": "log"},
            "teams": {"type": "webhook", "url": TEAMS_URL},
            "last": {"type": "log"},
        },
        "rules": {"errors": {"metric": "error_count", "channels": ["teams"]}},
    }
    shown = mask_org_config_secrets("alerting", stored)["channels"]["teams"]
    edited = edit_alert_channel(
        stored,
        "teams",
        {"name": "teams-oncall", "type": "webhook", "url": shown["url"]},
    )
    assert list(edited["channels"]) == ["first", "teams-oncall", "last"]
    assert edited["channels"]["teams-oncall"] == {"type": "webhook", "url": TEAMS_URL}
    assert edited["rules"]["errors"]["channels"] == ["teams-oncall"]


@pytest.mark.unit
def test_a_deleted_channel_leaves_every_rule_that_notified_it():
    stored = _alerting()
    saved = {**stored, "channels": [stored["channels"][1]]}

    cleaned = without_removed_channels(stored, saved)

    assert [r["channels"] for r in cleaned["rules"]] == [
        [],
        ["audit-log"],
        ["audit-log"],
    ]
    # Neither the stored section nor the one being saved changes in place.
    assert stored["rules"][0]["channels"] == ["teams"]
    assert saved["rules"][1]["channels"] == ["audit-log", "teams"]


@pytest.mark.unit
def test_a_save_that_deletes_no_channel_keeps_the_rules_as_sent():
    stored = _alerting()
    # A rule naming a channel that never existed is left for validation.
    saved = {
        **stored,
        "rules": [{"name": "x", "metric": "error_count", "channels": ["ghost"]}],
    }
    assert without_removed_channels(stored, saved) is saved
    assert without_removed_channels(None, saved) is saved
    assert without_removed_channels(stored, None) is None


@pytest.mark.unit
def test_name_keyed_channels_and_rules_lose_a_deleted_channel():
    stored = {
        "channels": {
            "teams": {"type": "webhook", "url": TEAMS_URL},
            "audit-log": {"type": "log"},
        },
        "rules": {
            "errors": {"metric": "error_count", "channels": ["teams", "audit-log"]},
        },
    }
    saved = {**stored, "channels": {"audit-log": {"type": "log"}}}

    cleaned = without_removed_channels(stored, saved)

    assert cleaned["rules"]["errors"]["channels"] == ["audit-log"]


@pytest.mark.unit
def test_removing_every_channel_empties_every_rule():
    stored = _alerting()
    saved = {key: value for key, value in stored.items() if key != "channels"}

    cleaned = without_removed_channels(stored, saved)

    assert all(rule["channels"] == [] for rule in cleaned["rules"])


@pytest.mark.unit
def test_channel_test_result_keeps_only_expected_fields():
    assert channel_test_result(
        "teams",
        "webhook",
        {
            "delivered": False,
            "status_code": 400,
            "refused": False,
            "error": "webhook returned 400",
            "response_body": "bad payload",
            "url": "https://leak.example.com/secret",
        },
    ) == {
        "channel": "teams",
        "type": "webhook",
        "delivered": False,
        "status_code": 400,
        "refused": False,
        "error": "webhook returned 400",
        "response_body": "bad payload",
    }
    assert channel_test_result("teams", "webhook", None)["error"]


# ---------------------------------------------------------------------------
# The endpoints
# ---------------------------------------------------------------------------


@pytest.fixture
def public_dns(monkeypatch):
    def fake_getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port or 443))]

    monkeypatch.setattr(outbound_settings, "getaddrinfo", fake_getaddrinfo)


@pytest.fixture
def stored_alerting(organization):
    return AgentccOrgConfig.no_workspace_objects.create(
        organization=organization,
        version=1,
        is_active=True,
        alerting=_alerting(),
    )


def _active(organization):
    return (
        AgentccOrgConfig.no_workspace_objects.filter(
            organization=organization, is_active=True
        )
        .order_by("-version")
        .first()
    )


@pytest.mark.unit
def test_send_channel_test_asks_the_gateway_for_the_org():
    client = MagicMock()
    client.test_alert_channel.return_value = {"delivered": True, "status_code": 202}
    result = send_channel_test(_alerting(), "org-1", "teams", client)
    client.test_alert_channel.assert_called_once_with("org-1", "teams")
    assert result["channel"] == "teams"
    assert result["type"] == "webhook"
    assert result["delivered"] is True
    assert result["status_code"] == 202


@pytest.mark.unit
def test_send_channel_test_refuses_unknown_and_off_channels():
    alerting = _alerting()
    alerting["channels"][1]["enabled"] = False
    client = MagicMock()
    with pytest.raises(SettingsRefused, match="no channel named 'gone'"):
        send_channel_test(alerting, "org-1", "gone", client)
    with pytest.raises(SettingsRefused, match="is off"):
        send_channel_test(alerting, "org-1", "audit-log", client)
    with pytest.raises(SettingsRefused, match="no channel named 'teams'"):
        send_channel_test(None, "org-1", "teams", client)
    client.test_alert_channel.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    "error, expected",
    [
        (
            GatewayClientError("x", status_code=404, error_code="channel_not_found"),
            GATEWAY_LACKS_CHANNEL,
        ),
        (
            GatewayClientError("x", status_code=404, error_code="not_found"),
            GATEWAY_CANNOT_TEST,
        ),
        (GatewayClientError("x", status_code=405), GATEWAY_CANNOT_TEST),
        (GatewayClientError("Cannot connect"), GATEWAY_UNREACHABLE),
        (GatewayClientError("x", status_code=502), GATEWAY_UNREACHABLE),
    ],
)
def test_send_channel_test_explains_gateway_failures(error, expected):
    client = MagicMock()
    client.test_alert_channel.side_effect = error
    result = send_channel_test(_alerting(), "org-1", "teams", client)
    assert result["delivered"] is False
    assert result["error"] == expected


@pytest.mark.django_db
def test_update_alert_channel_endpoint_renames_and_keeps_secrets(
    auth_client, organization, stored_alerting, public_dns
):
    down = MagicMock()
    down.health_check.side_effect = GatewayClientError("down")
    with patch("agentcc.views.gateway.get_gateway_client", return_value=down):
        shown = auth_client.get("/agentcc/gateways/default/config/")
    assert shown.status_code == 200, shown.content
    channel = shown.json()["result"]["alerting"]["channels"][0]
    assert TEAMS_URL not in str(channel)

    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ) as push:
        resp = auth_client.post(
            "/agentcc/gateways/default/update-alert-channel/",
            {
                "name": "teams",
                "channel": {
                    "name": "teams-oncall",
                    "type": "webhook",
                    "url": channel["url"],
                    "headers": channel["headers"],
                },
            },
            format="json",
        )

    assert resp.status_code == 200, resp.content
    assert resp.json()["result"]["gateway_synced"] is True
    push.assert_called_once()
    active = _active(organization)
    assert active.version == 2
    assert active.alerting["channels"][0]["name"] == "teams-oncall"
    assert active.alerting["channels"][0]["url"] == TEAMS_URL
    assert active.alerting["channels"][0]["headers"] == {"X-Api-Key": "k-123"}
    assert active.alerting["rules"][1]["channels"] == ["audit-log", "teams-oncall"]


@pytest.mark.django_db
def test_deleting_a_channel_through_update_config_removes_it_from_rules(
    auth_client, organization, stored_alerting, public_dns
):
    # The Monitoring page deletes a channel by saving the channels without it.
    down = MagicMock()
    down.health_check.side_effect = GatewayClientError("down")
    with patch("agentcc.views.gateway.get_gateway_client", return_value=down):
        shown = auth_client.get("/agentcc/gateways/default/config/")
    channels = shown.json()["result"]["alerting"]["channels"]

    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ) as push:
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"alerting": {"channels": [c for c in channels if c["name"] != "teams"]}},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    push.assert_called_once()
    active = _active(organization)
    assert active.version == 2
    assert [c["name"] for c in active.alerting["channels"]] == ["audit-log"]
    assert [r["channels"] for r in active.alerting["rules"]] == [
        [],
        ["audit-log"],
        ["audit-log"],
    ]


@pytest.mark.django_db
def test_update_config_that_keeps_every_channel_leaves_rules_alone(
    auth_client, organization, stored_alerting, public_dns
):
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/update-config/",
            {"alerting": {"enabled": False}},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    active = _active(organization)
    assert active.version == 2
    assert active.alerting["rules"] == _alerting()["rules"]


@pytest.mark.django_db
def test_update_alert_channel_endpoint_refuses_without_saving(
    auth_client, organization, stored_alerting, public_dns
):
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ) as push:
        resp = auth_client.post(
            "/agentcc/gateways/default/update-alert-channel/",
            {
                "name": "teams",
                "channel": {"name": "audit-log", "type": "log"},
            },
            format="json",
        )

    assert resp.status_code == 400
    assert "already has a channel named 'audit-log'" in resp.content.decode()
    push.assert_not_called()
    assert _active(organization).version == 1


@pytest.mark.django_db
def test_update_alert_channel_endpoint_works_beside_a_stored_unusable_window(
    auth_client, organization, stored_alerting, public_dns
):
    stored_alerting.alerting["rules"][0]["window"] = "59ns"
    stored_alerting.save(update_fields=["alerting"])
    with patch(
        "agentcc.views.gateway.AgentccGatewayViewSet._push_current_config",
        return_value=True,
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/update-alert-channel/",
            {"name": "audit-log", "channel": {"name": "log", "type": "log"}},
            format="json",
        )
    assert resp.status_code == 200, resp.content
    assert _active(organization).alerting["channels"][1]["name"] == "log"


@pytest.mark.django_db
def test_update_alert_channel_endpoint_refuses_private_url(
    auth_client, organization, stored_alerting, monkeypatch
):
    def private(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    monkeypatch.setattr(outbound_settings, "getaddrinfo", private)
    monkeypatch.delenv(ALLOW_PRIVATE_PROVIDER_URLS_ENV, raising=False)
    resp = auth_client.post(
        "/agentcc/gateways/default/update-alert-channel/",
        {
            "name": "teams",
            "channel": {
                "name": "teams",
                "type": "webhook",
                "url": "https://internal.example.com/hook",
            },
        },
        format="json",
    )
    assert resp.status_code == 400
    assert "alerting.channels[0].url" in resp.content.decode()
    assert _active(organization).version == 1


def _gateway(answer=None, error=None):
    client = MagicMock()
    if error is not None:
        client.test_alert_channel.side_effect = error
    else:
        client.test_alert_channel.return_value = answer
    return client


@pytest.mark.django_db
def test_test_alert_channel_reports_delivery(
    auth_client, organization, stored_alerting
):
    client = _gateway(
        {
            "channel": "teams",
            "type": "webhook",
            "delivered": True,
            "status_code": 200,
            "refused": False,
        }
    )
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        resp = auth_client.post(
            "/agentcc/gateways/default/test-alert-channel/",
            {"name": "teams"},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    result = resp.json()["result"]
    assert result["delivered"] is True
    assert result["status_code"] == 200
    client.test_alert_channel.assert_called_once_with(str(organization.id), "teams")


@pytest.mark.django_db
def test_test_alert_channel_reports_destination_error(
    auth_client, organization, stored_alerting
):
    client = _gateway(
        {
            "delivered": False,
            "status_code": 400,
            "refused": False,
            "error": "webhook returned 400",
            "response_body": "Bad payload",
        }
    )
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        resp = auth_client.post(
            "/agentcc/gateways/default/test-alert-channel/",
            {"name": "teams"},
            format="json",
        )

    result = resp.json()["result"]
    assert result["delivered"] is False
    assert result["status_code"] == 400
    assert result["error"] == "webhook returned 400"
    assert result["response_body"] == "Bad payload"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "error, expected",
    [
        (
            GatewayClientError("x", status_code=404, error_code="channel_not_found"),
            "does not hold this channel yet",
        ),
        (
            GatewayClientError("x", status_code=404, error_code="not_found"),
            "cannot send test notifications",
        ),
        (GatewayClientError("Cannot connect"), "could not be reached"),
    ],
)
def test_test_alert_channel_reports_gateway_failures(
    auth_client, organization, stored_alerting, error, expected
):
    with patch(
        "agentcc.views.gateway.get_gateway_client", return_value=_gateway(error=error)
    ):
        resp = auth_client.post(
            "/agentcc/gateways/default/test-alert-channel/",
            {"name": "teams"},
            format="json",
        )

    assert resp.status_code == 200, resp.content
    result = resp.json()["result"]
    assert result["delivered"] is False
    assert expected in result["error"]


@pytest.mark.django_db
def test_test_alert_channel_refuses_unknown_and_off_channels(
    auth_client, organization, stored_alerting
):
    alerting = _alerting()
    alerting["channels"][1]["enabled"] = False
    stored_alerting.alerting = alerting
    stored_alerting.save(update_fields=["alerting"])
    client = _gateway({"delivered": True})
    with patch("agentcc.views.gateway.get_gateway_client", return_value=client):
        missing = auth_client.post(
            "/agentcc/gateways/default/test-alert-channel/",
            {"name": "gone"},
            format="json",
        )
        off = auth_client.post(
            "/agentcc/gateways/default/test-alert-channel/",
            {"name": "audit-log"},
            format="json",
        )

    assert missing.status_code == 400
    assert "no channel named 'gone'" in missing.content.decode()
    assert off.status_code == 400
    assert "is off" in off.content.decode()
    client.test_alert_channel.assert_not_called()
