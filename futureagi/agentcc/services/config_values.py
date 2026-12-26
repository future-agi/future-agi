"""Values of an organization's config that can only be a mistake.

They were saved and pushed as if they worked: a price below zero made calls count too
little or nothing, a check's time limit below zero did nothing, and an alert channel
without an address, or with the name of another one, lost its alerts without a word.

Only what a save introduces or changes is refused. A value that is stored already never
blocks a save of something else.
"""

from collections import Counter
from collections.abc import Iterator, Mapping
from typing import Any

from agentcc.services.config_push import OrgConfigRejected

_CHANNELS_WITH_AN_ADDRESS = ("webhook", "slack")


class BadConfigValue(OrgConfigRejected):
    """A section holds a value that the gateway cannot use as it is meant."""

    code = "bad_config_value"

    def __init__(self, path: str, reason: str) -> None:
        self.param = path
        super().__init__(f"{path} {reason}")


def reject_changed_bad_values(config: Any, stored: Any) -> None:
    """Refuse ``config`` for such a value that ``stored``, the active version or None,
    does not hold. Run it after secrets are encrypted: an address that a save leaves
    blank to keep is the stored one again then."""
    held = dict(_numbers(stored))
    for path, number in _numbers(config):
        if _below_zero(number) and held.get(path) != number:
            raise BadConfigValue(path, "must not be below zero.")

    channels, before = _alert_channels(config), _alert_channels(stored)
    without = {(name, kind) for _path, name, kind, url in before if not url}
    for path, name, kind, url in channels:
        needs_one = kind in _CHANNELS_WITH_AN_ADDRESS
        if needs_one and not url and (name, kind) not in without:
            raise BadConfigValue(
                f"{path}.url", "is missing: the channel has nowhere to send an alert."
            )
    used_before = Counter(name for _path, name, _kind, _url in before)
    used: Counter[Any] = Counter()
    for path, name, _kind, _url in channels:
        used[name] += 1
        if used[name] > max(1, used_before[name]):
            raise BadConfigValue(
                f"{path}.name",
                "is the name of another channel, and only one of them would get alerts.",
            )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _below_zero(number: Any) -> bool:
    try:
        return float(number) < 0
    except (TypeError, ValueError):
        return False


def _numbers(config: Any) -> Iterator[tuple[str, Any]]:
    """(field path, value) of each price and of the checks' time limit."""
    overrides = _mapping(getattr(config, "model_database", None)).get("overrides")
    for model, override in _mapping(overrides).items():
        for field, price in _mapping(_mapping(override).get("pricing")).items():
            yield f"model_database.overrides.{model}.pricing.{field}", price
    costs = _mapping(getattr(config, "cost_tracking", None))
    custom = costs.get("custom_pricing") or costs.get("customPricing")
    for model, prices in _mapping(custom).items():
        for field, price in _mapping(prices).items():
            yield f"cost_tracking.custom_pricing.{model}.{field}", price
    guardrails = _mapping(getattr(config, "guardrails", None))
    limit = guardrails.get("timeout_ms", guardrails.get("timeoutMs"))
    yield "guardrails.timeout_ms", limit


def _alert_channels(config: Any) -> list[tuple[str, Any, str, Any]]:
    """(field path, name, type, address) of each channel that is on, in both stored
    shapes: a list, and a map by name."""
    channels = _mapping(getattr(config, "alerting", None)).get("channels")
    if isinstance(channels, Mapping):
        items = [
            (f"alerting.channels.{name}", name, channel)
            for name, channel in channels.items()
        ]
    else:
        items = [
            (f"alerting.channels[{i}]", _mapping(channel).get("name"), channel)
            for i, channel in enumerate(channels if isinstance(channels, list) else [])
        ]
    return [
        (path, name, str(channel.get("type") or "").lower(), channel.get("url"))
        for path, name, channel in items
        if isinstance(channel, Mapping) and channel.get("enabled") is not False
    ]
