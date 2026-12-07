"""Lay active routing policies over an org's saved routing for the gateway."""

import contextlib
import json
from typing import Any

import structlog
from django.core.cache import cache
from pydantic import ValidationError

from agentcc.contracts.gateway_admin import RoutingConfig

logger = structlog.get_logger(__name__)

# Cache counter: routing policies skipped on a non-strict push.
SKIPPED_COUNTER_KEY = "agentcc:routing_policy_skipped"

# One failover behaviour: the gateway combines these when it decides whether
# and how an org fails over, so they always come from a single source.
FAILOVER_GROUP = ("fallback_enabled", "fallback_on_status_codes", "failover", "retry")

# Routing fields keyed by model or group name; these are combined per key.
_PER_KEY_ROUTING_FIELDS = ("model_fallbacks", "model_timeouts", "access_groups")


class RoutingPolicyRejected(ValueError):
    """An active routing policy sets something the gateway contract lacks."""

    def __init__(self, message, paths=()):
        super().__init__(message)
        # Field paths only, safe to log: the message repeats what was typed.
        self.paths = list(paths)


def policy_rank(policy):
    """Sort key: name A before Z ignoring case, then newer version, then id."""
    return (policy.name.casefold(), -policy.version, str(policy.id))


def policy_fields(config, label="This routing policy"):
    """`config` in contract fields; an empty failover-group value is unset."""
    from agentcc.services.config_push import (
        _int64_paths,
        _shown_path,
        _undecodable_paths,
    )

    try:
        fields = RoutingConfig.model_validate(config or {}).model_dump(
            exclude_none=True
        )
    except ValidationError as e:
        paths = [".".join(str(part) for part in error["loc"]) for error in e.errors()]
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}"
            for error in e.errors()
        )
        raise RoutingPolicyRejected(
            f"{label} has settings the gateway cannot apply. {problems}", paths
        ) from e
    # Values the contract takes but the gateway cannot decode ("NaN", 1e999,
    # an integer past int64): the org payload would be refused on every push.
    found = _undecodable_paths(fields)
    bad = {*found["unencodable"], *found["out_of_range"]}
    _int64_paths(RoutingConfig, fields, "", bad)
    for field, value in fields.items():
        try:
            json.dumps(value, allow_nan=False)
        except ValueError:
            bad.add(field)
    if bad:
        paths = sorted({_shown_path(path) for path in bad})
        raise RoutingPolicyRejected(
            f"{label} has values the gateway cannot read: {', '.join(paths)}", paths
        )
    return {
        f: v for f, v in fields.items() if v not in ({}, []) or f not in FAILOVER_GROUP
    }


def merge_routing_policies(policies, saved_routing=None, strict=True):
    """Merge active routing policies, ranked by policy_rank, over saved routing.

    The saved routing ranks last. The failover group comes whole from the top
    layer that sets any of it; model_fallbacks, model_timeouts and access_groups
    combine per key, the higher rank winning; any other field comes whole from
    the top layer that sets it. A policy the contract rejects raises when
    strict and is skipped otherwise.
    """
    layers = []
    for policy in sorted(policies, key=policy_rank):
        label = f"Routing policy {policy.name!r} v{policy.version}"
        try:
            layers.append(policy_fields(policy.config, label))
        except RoutingPolicyRejected as e:
            if strict:
                raise
            # Ids and field paths only: the name and the message repeat
            # what the user typed.
            logger.warning(
                "routing_policy_skipped",
                policy_id=str(policy.id),
                policy_version=policy.version,
                error_locations=e.paths,
            )
            with contextlib.suppress(Exception):
                cache.add(SKIPPED_COUNTER_KEY, 0, None)
                cache.incr(SKIPPED_COUNTER_KEY)
    if saved_routing:
        layers.append(saved_routing)
    merged: dict[str, Any] = {}
    for fields in layers:
        if not any(field in merged for field in FAILOVER_GROUP):
            merged.update((f, v) for f, v in fields.items() if f in FAILOVER_GROUP)
        for field, value in fields.items():
            if field in _PER_KEY_ROUTING_FIELDS:
                merged[field] = {**value, **merged.get(field, {})}
            elif field not in FAILOVER_GROUP:
                merged.setdefault(field, value)
    return merged


def apply_routing_policies(saved_routing, policies):
    """Saved routing with active policies on top; unchanged if none is active."""
    if not policies:
        return saved_routing
    try:
        saved = RoutingConfig.model_validate(saved_routing or {}).model_dump(
            exclude_none=True
        )
    except ValidationError:
        # The payload contract check names the bad saved field.
        return saved_routing
    return merge_routing_policies(policies, saved_routing=saved, strict=False)
