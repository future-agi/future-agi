"""Org routing keys the gateway stores but does not run (C153).

The org-config contract accepts five routing keys that no gateway code
enforces at this point in the program:

- ``routing.scheduled``, ``routing.access_groups`` and ``routing.mirror`` have
  no runtime. A new or changed value is refused with 400
  ``unsupported_routing_key`` (``param`` ``routing.<key>``), so no control
  saves a setting that silently does nothing. A value the org's active version
  already holds is saved unchanged, with a warning.
- ``routing.conditional_routes`` and ``routing.default_model`` are enforced
  once G26 (W5) merges. Until then they are stored with a warning.

The same rules hold for the routing of a staged rollout
(``routing.rollout.routing.<key>``), and for every spelling of a key that the
contract reads (``access_groups`` and ``accessGroups``). ``param`` always names
the snake_case spelling.

Removing a key, or clearing it to ``null`` or an empty value, is never
refused. Activating a stored version writes no new value, so it is never
refused either; its response carries the same warnings.

A routing policy is laid over the org's routing at push, so a new policy
version may not set a key with no runtime either
(``check_routing_policy_keys``). Stored policy versions still activate and
sync.
"""

from collections.abc import Mapping
from typing import Any

from agentcc.services.config_push import OrgConfigRejected

UNSUPPORTED_ROUTING_KEY = "unsupported_routing_key"
ROUTING_KEY_IGNORED = "routing_key_ignored"
ROUTING_KEY_NOT_ENFORCED = "routing_key_not_enforced"

# No runtime: refused when new or changed, kept with a warning when held.
UNSUPPORTED_KEYS = ("scheduled", "access_groups", "mirror")
# Enforced from G26 (W5); the W5 integrator drops these warnings.
NOT_ENFORCED_KEYS = ("conditional_routes", "default_model")

# Every spelling the gateway contract reads for each key above.
KEY_SPELLINGS: dict[str, tuple[str, ...]] = {
    "scheduled": ("scheduled",),
    "access_groups": ("access_groups", "accessGroups"),
    "mirror": ("mirror",),
    "conditional_routes": ("conditional_routes", "conditionalRoutes"),
    "default_model": ("default_model", "defaultModel"),
}

IGNORED_MESSAGE = "stored, not supported; ignored"
NOT_ENFORCED_MESSAGE = "stored, not enforced in this release"


class UnsupportedRoutingKey(OrgConfigRejected):
    """A save would store a new or changed value the gateway never runs."""

    code = UNSUPPORTED_ROUTING_KEY

    def __init__(self, param: str, *, in_policy: bool = False):
        self.param = param
        if in_policy:
            rule = "a routing policy cannot set it. Remove it from the policy."
        else:
            rule = (
                "a new or changed value cannot be saved. Remove it, or keep the "
                "value the active version already holds."
            )
        super().__init__(f"{param} is not supported by the gateway, so {rule}")


def check_routing_keys(active: Any, config: Any) -> list[dict[str, str]]:
    """Refuse a new or changed unsupported routing value; return the warnings.

    ``active`` is the org's active version before the save (``None`` when it
    has none) and ``config`` the version about to be saved. Raises
    ``UnsupportedRoutingKey`` for the first such key.
    """
    param = _unsupported_param(_routing(config), stored=_routing(active))
    if param is not None:
        raise UnsupportedRoutingKey(param)
    return routing_key_warnings(config)


def routing_key_warnings(config: Any) -> list[dict[str, str]]:
    """The warnings for the routing keys ``config`` holds, in a fixed order."""
    return _warnings(_routing(config))


def check_routing_policy_keys(policy_config: Any) -> list[dict[str, str]]:
    """Refuse a new routing policy that sets an unsupported key; return the
    warnings.

    ``policy_config`` is the policy's ``config``, which has the shape of an
    org config's ``routing``. Call it only for a version about to be created:
    a stored one may hold such a key, and still activates and syncs.
    """
    param = _unsupported_param(policy_config, stored=None)
    if param is not None:
        raise UnsupportedRoutingKey(param, in_policy=True)
    return routing_policy_key_warnings(policy_config)


def routing_policy_key_warnings(policy_config: Any) -> list[dict[str, str]]:
    """``routing_key_warnings`` for a routing policy's ``config``."""
    return _warnings(policy_config)


def with_rejection_param(response: Any, exc: Exception) -> Any:
    """Add the rejected key's ``param`` to a 400 response for ``exc``.

    The error envelope carries the exception's ``code`` and message; a
    rejection that names one config key (``UnsupportedRoutingKey``) also
    names it as ``param``. An envelope that carries another error's ``code``
    keeps its own answer.
    """
    if isinstance(exc, UnsupportedRoutingKey) and response.data.get("code") != exc.code:
        return response
    param = getattr(exc, "param", None)
    if param:
        response.data["param"] = param
    return response


def _routing(config: Any) -> Any:
    return getattr(config, "routing", None) if config is not None else None


def _sections(routing: Any) -> dict[str, Mapping[str, Any]]:
    """The routing sections of ``routing`` by path: its own, then the one its
    staged rollout replaces it with."""
    if not isinstance(routing, Mapping):
        return {}
    sections: dict[str, Mapping[str, Any]] = {"routing": routing}
    rollout = routing.get("rollout")
    candidate = rollout.get("routing") if isinstance(rollout, Mapping) else None
    if isinstance(candidate, Mapping):
        sections["routing.rollout.routing"] = candidate
    return sections


def _unsupported_param(routing: Any, *, stored: Any) -> str | None:
    """The path of the first unsupported key ``routing`` sets to a value that
    ``stored`` does not hold in the same section; ``None`` when there is none.

    Both spellings are checked when a section has both. The gateway reads only
    one, but the other would take effect once that one is removed. So the value
    it reads must be the one it read before, too: a stored value it did not
    read may not take its place.
    """
    stored_sections = _sections(stored)
    for path, section in _sections(routing).items():
        stored_section = stored_sections.get(path, {})
        for key in UNSUPPORTED_KEYS:
            held = _values(stored_section, key)
            for value in _values(section, key):
                if not any(_json_equal(value, other) for other in held):
                    return f"{path}.{key}"
            read = _read_value(section, key)
            stored_read = _read_value(stored_section, key)
            if not _is_empty(read) and not _json_equal(read, stored_read):
                return f"{path}.{key}"
    return None


def _warnings(routing: Any) -> list[dict[str, str]]:
    warnings = []
    for path, section in _sections(routing).items():
        for key in UNSUPPORTED_KEYS:
            if _values(section, key):
                warnings.append(
                    _warning(ROUTING_KEY_IGNORED, f"{path}.{key}", IGNORED_MESSAGE)
                )
        for key in NOT_ENFORCED_KEYS:
            if _values(section, key):
                warnings.append(
                    _warning(
                        ROUTING_KEY_NOT_ENFORCED, f"{path}.{key}", NOT_ENFORCED_MESSAGE
                    )
                )
    return warnings


def _warning(code: str, param: str, message: str) -> dict[str, str]:
    return {"code": code, "param": param, "message": message}


def _values(section: Mapping[str, Any], key: str) -> list[Any]:
    """The values ``section`` holds for ``key``, one per spelling, without the
    absent and empty ones."""
    values = [section.get(spelling) for spelling in KEY_SPELLINGS[key]]
    return [v for v in values if not _is_empty(v)]


def _read_value(section: Mapping[str, Any], key: str) -> Any:
    """The value the contract reads for ``key``: the first spelling that is
    present, also when its value is empty."""
    for spelling in KEY_SPELLINGS[key]:
        if spelling in section:
            return section[spelling]
    return None


def _is_empty(value: Any) -> bool:
    return value is None or value in ({}, [], "")


def _json_equal(left: Any, right: Any) -> bool:
    """Whether two parsed JSON values are the same, at every depth. Python's
    ``==`` takes ``True`` for ``1`` and ``False`` for ``0``; JSON does not."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and bool(left == right)
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _json_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _json_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    return bool(left == right)
