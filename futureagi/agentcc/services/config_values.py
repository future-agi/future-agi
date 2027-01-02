"""Values of an organization's config that cannot be right.

Only a value that the gateway reads counts: a custom price or an alert channel does
nothing while its part is off, and is taken then. Only what a save brings in is refused.
A value that worked, or did harm, before the save never holds up a save of something
else; switching its part on is a save that brings it in.
"""

import math
import re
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
    previous = {
        key: value for key, _path, value, _valid, _hint in _numeric_values(stored)
    }
    for key, path, value, valid, hint in _numeric_values(config):
        if not valid and (
            key not in previous
            or type(previous[key]) is not type(value)
            or previous[key] != value
        ):
            raise BadConfigValue(path, hint)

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


_DURATION_PART = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)")
_DURATION_NS = {
    "ns": 1,
    "us": 1000,
    "µs": 1000,
    "μs": 1000,
    "ms": 1000000,
    "s": 1000000000,
    "m": 60000000000,
    "h": 3600000000000,
}


def _duration(value):
    if not isinstance(value, str):
        return False
    if value == "0":
        return True
    parts = list(_DURATION_PART.finditer(value))
    if not parts or "".join(part.group() for part in parts) != value:
        return False
    total = sum(float(part[1]) * _DURATION_NS[part[2]] for part in parts)
    return math.isfinite(total) and 0 <= total <= 9223372036854775807


def _number(value):
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (isinstance(value, int) or math.isfinite(value))
    )


def _integer(value, low, high=2147483647):
    return _number(value) and int(value) == value and low <= value <= high


def _numeric_values(config):
    """Stable identity, response path, value, validity and public guidance.

    Use a rule's name as its identity so reordering or removing another rule does
    not make an unchanged legacy threshold block that repair.
    """
    guardrails = _mapping(getattr(config, "guardrails", None))
    for field in ("timeout_ms", "timeoutMs"):
        if field in guardrails and guardrails[field] not in (None, ""):
            value = guardrails[field]
            yield (
                "guardrails.timeout_ms",
                f"guardrails.{field}",
                value,
                _integer(value, 100, 60000),
                "Enter a check timeout from 100 to 60000 ms, as a whole number, or clear it.",
            )
            break
    routing = _mapping(getattr(config, "routing", None))
    for section, alias in (
        ("retry", "retry"),
        ("circuit_breaker", "circuitBreaker"),
        ("failover", "failover"),
    ):
        settings = _mapping(routing.get(section, routing.get(alias)))
        if settings.get("enabled") is False:
            continue
        fields = (
            {
                "max_retries": (
                    "maxRetries",
                    lambda v: _integer(v, 1, 10),
                    "Enter max retries from 1 to 10, as a whole number.",
                ),
                "initial_delay": (
                    "initialDelay",
                    _duration,
                    "Enter a non-negative initial delay such as 500ms or 1s.",
                ),
                "max_delay": (
                    "maxDelay",
                    _duration,
                    "Enter a non-negative max delay such as 30s or 1m.",
                ),
                "multiplier": (
                    "multiplier",
                    lambda v: _number(v) and v >= 1,
                    "Enter a backoff multiplier of at least 1.",
                ),
            }
            if section == "retry"
            else {
                "failure_threshold": (
                    "failureThreshold",
                    lambda v: _integer(v, 1),
                    "Enter a positive whole number for the failure threshold.",
                ),
                "success_threshold": (
                    "successThreshold",
                    lambda v: _integer(v, 1),
                    "Enter a positive whole number for the success threshold.",
                ),
                "cooldown": (
                    "cooldown",
                    _duration,
                    "Enter a non-negative cooldown such as 30s or 1m.",
                ),
            }
            if section == "circuit_breaker"
            else {}
        )
        fields["on_status_codes"] = (
            "onStatusCodes",
            lambda v: (
                isinstance(v, list) and all(_integer(code, 400, 599) for code in v)
            ),
            "Use error status codes from 400 to 599.",
        )
        for field, (older, accepts, hint) in fields.items():
            if field in settings or older in settings:
                value = settings.get(field, settings.get(older))
                if value is not None:
                    path = f"routing.{section}.{field}"
                    yield path, path, value, accepts(value), hint
    alerting = _mapping(getattr(config, "alerting", None))
    if alerting.get("enabled") is False:
        return
    rules = alerting.get("rules", [])
    entries = (
        list(rules.items())
        if isinstance(rules, Mapping)
        else list(enumerate(rules))
        if isinstance(rules, list)
        else []
    )
    for index, rule in entries:
        if (
            not isinstance(rule, Mapping)
            or rule.get("enabled") is False
            or "threshold" not in rule
        ):
            continue
        value = rule["threshold"]
        path = f"alerting.rules[{index}].threshold"
        identity = f"alerting.rules.{rule.get('name', index)}.threshold"
        yield (
            identity,
            path,
            value,
            _number(value) and value >= 0,
            "Enter an alert threshold of 0 or more.",
        )
