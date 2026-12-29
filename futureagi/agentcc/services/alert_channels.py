"""Editing and testing one alert notification channel (Gateway > Monitoring).

A channel is an entry of the org config's ``alerting.channels``, stored as a
list (Settings > Alerting) or as a map keyed by name (older Monitoring
saves). Rules name the channels they notify, so a channel's name is its
identity.

``edit_alert_channel`` changes one channel in place: its name, type, URL and
headers. A URL or header value sent back as a read shows it (with
``ENCRYPTED_SENTINEL``) keeps the stored value, by the same rule as every
other org config save: only while the channel's type and URL stay as stored.
Renaming a channel renames it in every rule that notifies it, so the rules
keep sending to it. ``without_removed_channels`` does the same for a save
that deletes a channel: the name leaves every rule in the same write.

``send_stored_channel_test`` asks the gateway to send one sample alert
through a saved channel, and ``channel_test_result`` reads its answer.
"""

import copy

import structlog

from agentcc.models.org_config import AgentccOrgConfig
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.org_config_secrets import (
    ENCRYPTED_SENTINEL,
    restore_entry_secrets,
)
from agentcc.services.settings_errors import SettingsRefused, log_failure

logger = structlog.get_logger(__name__)

CHANNEL_TYPES = ("webhook", "slack", "teams", "google_chat", "pagerduty", "log")
EDITABLE_FIELDS = frozenset(
    {"name", "type", "url", "headers", "signing_secret", "routing_key"}
)

CHANNEL_NOT_FOUND = (
    "alerting.channels has no channel named '{name}'. Reload the channels and "
    "try again."
)
CHANNEL_NAME_AMBIGUOUS = (
    "alerting.channels has more than one channel named '{name}'. Rename one "
    "in Settings > Alerting before editing it."
)
CHANNEL_NAME_TAKEN = (
    "alerting.channels already has a channel named '{name}'. Choose another name."
)
CHANNEL_OFF = "Channel '{name}' is off, so the gateway does not hold it. Turn it on, then send a test."
GATEWAY_LACKS_CHANNEL = (
    "The gateway does not hold this channel yet: the last config push did not "
    "reach it. Reload the gateway config, then test again."
)
GATEWAY_CANNOT_TEST = (
    "This gateway cannot send test notifications. Upgrade the gateway, then test again."
)
GATEWAY_UNREACHABLE = "The gateway could not be reached, so no test was sent."


def _entries(channels):
    """(key, entry, name) for each channel; key is a list index or map key."""
    if isinstance(channels, list):
        return [
            (index, entry, entry.get("name"))
            for index, entry in enumerate(channels)
            if isinstance(entry, dict)
        ]
    if isinstance(channels, dict):
        return [
            (key, entry, entry.get("name", key))
            for key, entry in channels.items()
            if isinstance(entry, dict)
        ]
    return []


def find_alert_channel(alerting, name):
    """The stored channel named ``name``, or raise SettingsRefused."""
    channels = alerting.get("channels") if isinstance(alerting, dict) else None
    matches = [entry for _, entry, n in _entries(channels) if n == name]
    if not matches:
        raise SettingsRefused(CHANNEL_NOT_FOUND.format(name=name))
    if len(matches) > 1:
        raise SettingsRefused(CHANNEL_NAME_AMBIGUOUS.format(name=name))
    return matches[0]


def _checked_changes(changes):
    unknown = set(changes) - EDITABLE_FIELDS
    if unknown:
        raise SettingsRefused(
            "channel: only name, type, url, headers and delivery credentials "
            "can be edited here."
        )
    name = changes.get("name")
    if not isinstance(name, str) or not name.strip():
        raise SettingsRefused("channel.name is required.")
    kind = changes.get("type", "webhook")
    if kind not in CHANNEL_TYPES:
        raise SettingsRefused(
            "channel.type must be webhook, slack, teams, google_chat, pagerduty or log."
        )
    url = changes.get("url")
    if url is not None and not isinstance(url, str):
        raise SettingsRefused("channel.url must be text.")
    headers = changes.get("headers")
    if headers is not None and (
        not isinstance(headers, dict)
        or not all(
            isinstance(k, str) and k.strip() and isinstance(v, str)
            for k, v in headers.items()
        )
    ):
        raise SettingsRefused("channel.headers must map header names to text.")
    for field in ("signing_secret", "routing_key"):
        value = changes.get(field)
        if value is not None and not isinstance(value, str):
            raise SettingsRefused(f"channel.{field} must be text.")
    if kind != "log" and not (url or "").strip():
        raise SettingsRefused(
            "channel.url is required for a webhook, Slack, Teams, Google Chat "
            "or PagerDuty channel."
        )
    return (
        name.strip(),
        kind,
        (url or "").strip(),
        headers or {},
        changes.get("signing_secret", ""),
        changes.get("routing_key", ""),
    )


def edit_alert_channel(alerting, original_name, changes):
    """``alerting`` with the channel ``original_name`` changed by ``changes``.

    ``alerting`` is the stored section, with its credentials. ``changes``
    holds the channel's new name, type, url and headers, as the edit form
    sends them: a URL or header value holding the sentinel keeps the stored
    value. Fields the form does not edit (``enabled``, ``severity_filter``)
    are kept. A webhook keeps its headers; a Slack, Teams or log channel sends none,
    so it stores none, and a log channel stores no URL.

    Raises SettingsRefused, or OrgConfigSecretMissing (or its subclass) for
    a sentinel with nothing stored to keep or sent with a new type or URL.
    """
    (
        new_name,
        kind,
        url,
        headers,
        signing_secret,
        routing_key,
    ) = _checked_changes(changes)
    section = copy.deepcopy(alerting) if isinstance(alerting, dict) else {}
    channels = section.get("channels")
    entries = _entries(channels)
    matches = [(key, entry) for key, entry, n in entries if n == original_name]
    if not matches:
        raise SettingsRefused(CHANNEL_NOT_FOUND.format(name=original_name))
    if len(matches) > 1:
        raise SettingsRefused(CHANNEL_NAME_AMBIGUOUS.format(name=original_name))
    key, stored = matches[0]
    if new_name != original_name and any(n == new_name for _, _, n in entries):
        raise SettingsRefused(CHANNEL_NAME_TAKEN.format(name=new_name))
    if kind == "pagerduty" and not routing_key and not stored.get("routing_key"):
        raise SettingsRefused("channel.routing_key is required for PagerDuty.")

    updated = {k: v for k, v in stored.items() if k not in EDITABLE_FIELDS}
    updated["type"] = kind
    if kind != "log":
        updated["url"] = url
    if kind == "webhook" and headers:
        updated["headers"] = {k.strip(): v for k, v in headers.items()}
    if kind == "webhook":
        if signing_secret:
            updated["signing_secret"] = signing_secret
        elif "signing_secret" in stored:
            updated["signing_secret"] = ENCRYPTED_SENTINEL
    if kind == "pagerduty":
        if routing_key:
            updated["routing_key"] = routing_key
        elif "routing_key" in stored:
            updated["routing_key"] = ENCRYPTED_SENTINEL
    # Matched to the stored entry it replaces, whatever its new name.
    updated = restore_entry_secrets(
        "alerting", new_name, updated, stored, path=("channels",)
    )

    if isinstance(channels, list):
        updated = {"name": new_name, **updated}
        channels[key] = updated
    elif isinstance(channels, dict):
        if "name" in stored:
            updated = {"name": new_name, **updated}
        section["channels"] = {
            (new_name if k == key else k): (updated if k == key else v)
            for k, v in channels.items()
        }
    if new_name != original_name:
        _rename_in_rules(section, original_name, new_name)
    return section


def _rule_entries(section):
    rules = section.get("rules")
    if isinstance(rules, dict):
        rules = list(rules.values())
    return [
        rule
        for rule in (rules if isinstance(rules, list) else [])
        if isinstance(rule, dict) and isinstance(rule.get("channels"), list)
    ]


def _rename_in_rules(section, old, new):
    for rule in _rule_entries(section):
        rule["channels"] = [new if c == old else c for c in rule["channels"]]


def without_removed_channels(stored, alerting):
    """``alerting`` with each channel ``stored`` held and it does not taken
    out of every rule that notifies it.

    A save that deletes a channel writes the channels without it. Its rules
    would still name it, and the gateway logs ``alert channel not found`` and
    sends those alerts nowhere. Removing the name in the same write keeps the
    rules sending to the channels they have left, as a rename follows into
    the rules (``edit_alert_channel``). ``alerting`` is not changed in place.
    """
    if not isinstance(alerting, dict) or not isinstance(stored, dict):
        return alerting
    kept = {name for _, _, name in _entries(alerting.get("channels"))}
    removed = {name for _, _, name in _entries(stored.get("channels"))} - kept
    if not removed:
        return alerting
    section = copy.deepcopy(alerting)
    for rule in _rule_entries(section):
        rule["channels"] = [c for c in rule["channels"] if c not in removed]
    return section


def stored_channel_is_off(alerting, name):
    """Whether the stored channel ``name`` is switched off (not pushed)."""
    return find_alert_channel(alerting, name).get("enabled") is False


def channel_test_result(name, kind, answer):
    """The gateway's answer to a channel test, with only the expected fields."""
    answer = answer if isinstance(answer, dict) else {}
    status = answer.get("status_code")
    result = {
        "channel": name,
        "type": kind,
        "delivered": answer.get("delivered") is True,
        "status_code": status if isinstance(status, int) else 0,
        "refused": answer.get("refused") is True,
        "error": answer.get("error") if isinstance(answer.get("error"), str) else "",
        "response_body": answer.get("response_body")
        if isinstance(answer.get("response_body"), str)
        else "",
    }
    if not result["delivered"] and not result["error"]:
        result["error"] = "The gateway did not confirm the test was delivered."
    return result


def _gateway_failure_message(error):
    """What a refused or failed channel test request tells the admin."""
    if error.status_code == 404 and error.code == "channel_not_found":
        return GATEWAY_LACKS_CHANNEL
    if error.status_code in (404, 405):
        return GATEWAY_CANNOT_TEST
    return GATEWAY_UNREACHABLE


def send_channel_test(alerting, org_id, name, client):
    """Ask the gateway to send a sample alert through the channel ``name``.

    ``alerting`` is the org's stored alerting section. A channel that is not
    stored, or is off (so never pushed), is refused with SettingsRefused
    before the gateway is asked. A gateway that cannot be reached, does not
    hold the channel or cannot send tests answers undelivered, with a message
    saying why.
    """
    channel = find_alert_channel(alerting, name)
    if channel.get("enabled") is False:
        raise SettingsRefused(CHANNEL_OFF.format(name=name))
    kind = channel.get("type") or "webhook"
    try:
        answer = client.test_alert_channel(str(org_id), name)
    except GatewayClientError as e:
        log_failure(
            logger, "test_alert_channel_gateway_error", e, status_code=e.status_code
        )
        answer = {"delivered": False, "error": _gateway_failure_message(e)}
    return channel_test_result(name, kind, answer)


def send_stored_channel_test(organization, name, client):
    """``send_channel_test`` for the organization's active org config."""
    org_config = AgentccOrgConfig.no_workspace_objects.filter(
        organization=organization, is_active=True, deleted=False
    ).first()
    return send_channel_test(
        org_config.alerting if org_config else None, organization.id, name, client
    )
