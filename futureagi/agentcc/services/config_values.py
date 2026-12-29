"""Values of an organization's config that cannot be right.

Only a value that the gateway reads counts: a custom price or an alert channel does
nothing while its part is off, and is taken then. Only what a save brings in is refused.
A value that worked, or did harm, before the save never holds up a save of something
else; switching its part on is a save that brings it in.
"""

from collections.abc import Iterator, Mapping
from typing import Any

from agentcc.services.config_push import OrgConfigRejected
from agentcc.services.org_config_secrets import alerting_as_pushed

_CHANNELS_WITH_AN_ADDRESS = ("webhook", "slack", "teams", "google_chat", "pagerduty")
# The gateway prices no call by the two batch prices beside these.
_PRICES_PER_TOKEN = (
    "input_per_token",
    "inputPerToken",
    "output_per_token",
    "outputPerToken",
    "cached_input_per_token",
    "cachedInputPerToken",
)


class BadConfigValue(OrgConfigRejected):
    """A section holds a value that the gateway cannot use as it is meant."""

    code = "bad_config_value"

    def __init__(self, path: str, sentence: str) -> None:
        self.param = path
        super().__init__(sentence)


def reject_changed_bad_values(config: Any, stored: Any) -> None:
    """Refuse ``config`` for such a value that ``stored``, the active version or None,
    does not hold. Run it on the version as it is stored, after a masked secret was
    put back: an address that was left blank is a missing one."""
    # A save adds ``enabled: true`` to a cost tracking that has no switch, so the
    # custom prices of such a stored one were there before the save.
    held = {path: price for path, _where, price in _prices(stored, no_switch=True)}
    for path, where, price in _prices(config):
        if _below_zero(price) and held.get(path) != price:
            raise BadConfigValue(path, f"The price of {where} is below zero.")

    channels, before = _live_channels(config), _live_channels(stored)
    without = [(ch["name"], ch["type"]) for _path, ch in before if not ch["url"]]
    for path, ch in channels:
        needs_one = str(ch["type"] or "").lower() in _CHANNELS_WITH_AN_ADDRESS
        if needs_one and not ch["url"] and (ch["name"], ch["type"]) not in without:
            raise BadConfigValue(
                f"{path}.url",
                f'Give the alert channel "{ch["name"] or ""}" a URL, or remove it.',
            )
    for path, ch in channels:
        if (
            str(ch["type"] or "").lower() == "pagerduty"
            and not str(ch.get("routing_key") or ch.get("routingKey") or "").strip()
        ):
            raise BadConfigValue(
                f"{path}.routing_key",
                f'Give the PagerDuty alert channel "{ch["name"] or ""}" a routing key.',
            )
    for _path, ch in channels:
        named = _different_ones(channels, ch["name"])
        if len(named) > max(1, len(_different_ones(before, ch["name"]))):
            raise BadConfigValue(
                f"{named[-1][0]}.name",
                f'Two alert channels have the name "{ch["name"] or ""}", and only one '
                "of them would get alerts. Rename one.",
            )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _below_zero(number: Any) -> bool:
    try:
        return float(number) < 0
    except (TypeError, ValueError):
        return False


def _prices(config: Any, no_switch: bool = False) -> Iterator[tuple[str, str, Any]]:
    """(field path, place in words, value) of each price that the gateway counts calls
    with. ``no_switch`` is what a cost tracking without an ``enabled`` counts as."""
    overrides = _mapping(getattr(config, "model_database", None)).get("overrides")
    for model, override in _mapping(overrides).items():
        for field, price in _mapping(_mapping(override).get("pricing")).items():
            if field in _PRICES_PER_TOKEN:
                path = f"model_database.overrides.{model}.pricing.{field}"
                yield path, f'"{model}" in Model database', price
    costs = _mapping(getattr(config, "cost_tracking", None))
    enabled = costs.get("enabled")
    if not (no_switch if enabled is None else enabled):
        return
    custom = costs.get("custom_pricing") or costs.get("customPricing")
    for model, prices in _mapping(custom).items():
        for field, price in _mapping(prices).items():
            path = f"cost_tracking.custom_pricing.{model}.{field}"
            yield path, f'"{model}" in Budgets > Custom pricing', price


Channels = list[tuple[str, dict[str, Any]]]


def _live_channels(config: Any) -> Channels:
    """(field path, channel) of each channel that is on, as the gateway gets it, from
    both stored shapes: a list, and a map by name. None while alerting is off."""
    alerting = _mapping(getattr(config, "alerting", None))
    if not alerting.get("enabled"):
        return []
    channels = _mapping(alerting_as_pushed(alerting)).get("channels")
    items: list[tuple[str, Any]]
    if isinstance(channels, Mapping):
        # An entry's own name goes before its key (config_push._as_named_entries).
        items = [
            (f"alerting.channels.{key}", {"name": key, **_mapping(channel)})
            for key, channel in channels.items()
        ]
    else:
        items = [
            (f"alerting.channels[{i}]", channel)
            for i, channel in enumerate(channels if isinstance(channels, list) else [])
        ]
    return [
        (
            path,
            {
                "name": channel.get("name"),
                "type": channel.get("type"),
                "url": channel.get("url"),
                "headers": channel.get("headers"),
                "signing_secret": channel.get("signing_secret")
                or channel.get("signingSecret"),
                "routing_key": channel.get("routing_key") or channel.get("routingKey"),
            },
        )
        for path, channel in items
        if isinstance(channel, Mapping) and channel.get("enabled") is not False
    ]


def _different_ones(channels: Channels, name: Any) -> Channels:
    """The channels with this name, an exact repeat left out: it changes nothing."""
    found: Channels = []
    for path, channel in channels:
        if channel["name"] == name and channel not in [ch for _path, ch in found]:
            found.append((path, channel))
    return found
