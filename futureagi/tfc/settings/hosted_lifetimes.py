"""Hosted sandbox lifetime defaults that fit the sandbox provider's limit.

A value an operator sets is always kept as given; the provider-limit check at
preflight refuses it when it does not fit. Only values left unset are derived,
and only when a provider limit is configured.
"""

from collections.abc import Mapping
from typing import NamedTuple

DEFAULT_AUTHORING_MAX_DURATION_SECONDS = 10800
DEFAULT_SANDBOX_TTL_SECONDS = 7200
# The authoring timeout is the authoring duration plus this margin.
AUTHORING_TIMEOUT_MARGIN_SECONDS = 300


class HostedLifetimes(NamedTuple):
    authoring_max_duration_seconds: int
    authoring_timeout_seconds: int
    sandbox_ttl_seconds: int


def _raw(environ: Mapping[str, str], key: str) -> str:
    return (environ.get(key) or "").strip()


def resolve_hosted_lifetimes(environ: Mapping[str, str]) -> HostedLifetimes:
    """Return the effective authoring duration, authoring timeout and sandbox TTL."""
    limit = int(_raw(environ, "ALK_E2B_MAX_TTL_SECONDS") or "0")

    default_needs = (
        DEFAULT_AUTHORING_MAX_DURATION_SECONDS + AUTHORING_TIMEOUT_MARGIN_SECONDS
    )
    authoring_raw = _raw(environ, "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS")
    if authoring_raw:
        authoring = int(authoring_raw)
    elif limit > 0 and default_needs > limit:
        # Split what is left after the timeout margin between authoring and the
        # run itself, so the run keeps a usable window.
        authoring = max(0, (limit - AUTHORING_TIMEOUT_MARGIN_SECONDS) // 2)
    else:
        authoring = DEFAULT_AUTHORING_MAX_DURATION_SECONDS

    timeout_raw = _raw(environ, "ALK_HOSTED_AUTHORING_TIMEOUT")
    if timeout_raw:
        timeout = int(timeout_raw)
    else:
        timeout = authoring + AUTHORING_TIMEOUT_MARGIN_SECONDS

    ttl_raw = _raw(environ, "ALK_HOSTED_SANDBOX_TTL_SECONDS")
    if ttl_raw:
        ttl = int(ttl_raw)
    elif limit > 0:
        ttl = min(DEFAULT_SANDBOX_TTL_SECONDS, limit)
    else:
        ttl = DEFAULT_SANDBOX_TTL_SECONDS

    return HostedLifetimes(authoring, timeout, ttl)
