"""PostHog product analytics on self-hosted installs.

The hosted service turns PostHog on by setting ``POSTHOG_API_KEY``. A
self-hosted install sends the same events, user identification and API request
events to a Future AGI project kept apart from the hosted one, unless
``FUTURE_AGI_TELEMETRY_DISABLED`` is set. That variable is the one deployment
telemetry already uses, and it turns all of this off: events,
identification and, in the browser, session replay.

On a self-hosted install, where the key comes from:

- ``FUTURE_AGI_TELEMETRY_DISABLED`` set: nothing is sent, whatever else is set.
- ``POSTHOG_API_KEY`` set: the install's own PostHog project, at
  ``POSTHOG_HOST``.
- Otherwise: ``SELF_HOSTED_POSTHOG_KEY`` at ``SELF_HOSTED_POSTHOG_HOST``. While
  that key is empty, nothing is sent.

On the hosted service nothing changes: ``POSTHOG_API_KEY`` alone decides.

Self-hosted events sent through ``PostHogTracker.capture`` carry ``deploy``,
``install_key``, ``version`` and ``deployment_type``; person and group
profile writes (``product_events.set_details``) are sent as on the hosted
service. ``install_key`` is derived one way from the deployment
telemetry instance id. The instance id itself is shown only to admins
(``tfc/capabilities/views.py``), so it is not sent. API request events name the
route pattern (``/tracer/project/{pk}/``), not the requested path, and event
properties go through the same key scrubber as the browser
(``frontend/src/utils/analytics-scrub.js``).
"""

from __future__ import annotations

import hashlib
import os
import re
import threading
from dataclasses import dataclass
from typing import Any

import structlog

logger = structlog.get_logger(__name__)

# The Future AGI project for self-hosted installs. A PostHog project key is
# public by design (browsers send it with every event); it is not the hosted
# service's key. Empty: nothing is sent until it is filled in. The browser
# gets it from the server (browser_analytics_settings, served by
# /api/deployment-info/), so this is the only copy.
SELF_HOSTED_POSTHOG_KEY = ""
SELF_HOSTED_POSTHOG_HOST = "https://us.i.posthog.com"
DEFAULT_POSTHOG_HOST = "https://us.i.posthog.com"

DEPLOY_PROPERTY = "oss"
INSTALL_KEY_LABEL = "futureagi-posthog-install-key-v1"


@dataclass(frozen=True)
class PostHogSettings:
    api_key: str | None
    host: str
    self_hosted: bool


def _env(name: str) -> str | None:
    return (os.getenv(name) or "").strip() or None


def resolve_posthog_settings() -> PostHogSettings:
    """Which PostHog project this process sends to, if any."""
    from tfc.deployment_telemetry.config import (
        is_self_hosted_deployment,
        telemetry_is_disabled,
    )

    env_key = _env("POSTHOG_API_KEY")
    env_host = _env("POSTHOG_HOST") or DEFAULT_POSTHOG_HOST
    try:
        self_hosted = is_self_hosted_deployment()
    except Exception:  # noqa: BLE001 - analytics must never break startup
        logger.debug("posthog_deployment_detection_failed", exc_info=True)
        self_hosted = True
    if not self_hosted:
        return PostHogSettings(env_key, env_host, False)
    if telemetry_is_disabled():
        return PostHogSettings(None, env_host, True)
    if env_key:
        return PostHogSettings(env_key, env_host, True)
    return PostHogSettings(
        SELF_HOSTED_POSTHOG_KEY.strip() or None, SELF_HOSTED_POSTHOG_HOST, True
    )


def install_key(instance_id: Any) -> str:
    """A stable key for one install that does not reveal its instance id."""
    digest = hashlib.sha256(f"{INSTALL_KEY_LABEL}:{instance_id}".encode())
    return digest.hexdigest()[:32]


_install_key_lock = threading.Lock()
# The computed key, once the instance id is known; a missing row is not cached.
_install_key_cache: dict[str, str] = {}


def current_install_key() -> str | None:
    """This install's key, or None while the database cannot say."""
    cached = _install_key_cache.get("key")
    if cached is not None:
        return cached
    try:
        from tfc.deployment_telemetry.models import DeploymentTelemetryState

        # A plain read: deployment telemetry creates the row; an event never
        # takes its lock.
        instance_id = (
            DeploymentTelemetryState.objects.filter(singleton_key=1)
            .values_list("instance_id", flat=True)
            .first()
        )
    except Exception:  # noqa: BLE001 - retried on the next event
        logger.debug("posthog_install_key_unavailable", exc_info=True)
        return None
    if instance_id is None:
        return None
    with _install_key_lock:
        return _install_key_cache.setdefault("key", install_key(instance_id))


def browser_analytics_settings() -> dict[str, Any]:
    """What a self-hosted browser may send to: ``enabled``, ``key``, ``host``.

    Served by the public ``/api/deployment-info/`` so the server's settings
    decide for the browser; the browser sends nothing unless this says so.
    Only a ``phc_`` project key is returned: it is public by design, while
    any other PostHog key (a personal API key) must not reach a browser. The
    hosted service builds its key into the app and gets nothing here.
    """
    settings = resolve_posthog_settings()
    key = settings.api_key or ""
    if not settings.self_hosted or not key.startswith("phc_"):
        return {"enabled": False, "key": "", "host": ""}
    return {"enabled": True, "key": key, "host": settings.host}


def self_hosted_properties() -> dict[str, Any]:
    """Properties every self-hosted event carries."""
    from tfc.deployment_telemetry.config import detect_deployment_type, get_version

    properties: dict[str, Any] = {
        "deploy": DEPLOY_PROPERTY,
        "version": get_version(),
        "deployment_type": detect_deployment_type(),
    }
    key = current_install_key()
    if key is not None:
        properties["install_key"] = key
    return properties


# --- Route patterns ---------------------------------------------------------

_CONVERTER = re.compile(r"<(?:[^<>:]+:)?([^<>:]+)>")
_NAMED_GROUP = re.compile(r"\(\?P<([^>]+)>(?:[^()]|\([^()]*\))*\)")


def route_pattern(resolver_match: Any) -> str | None:
    """The URL pattern a request matched, with ``{name}`` for each parameter.

    ``tracer/project/<uuid:pk>/`` becomes ``/tracer/project/{pk}/``. Regex
    routes lose their anchors and keep their group names. None when the
    request matched no route, so no part of an unmatched path is sent.
    """
    route = getattr(resolver_match, "route", None)
    if not route:
        return None
    pattern = _NAMED_GROUP.sub(lambda m: "{" + m.group(1) + "}", str(route))
    pattern = _CONVERTER.sub(lambda m: "{" + m.group(1) + "}", pattern)
    pattern = pattern.replace("^", "").replace("$", "").replace("\\", "")
    return "/" + pattern.lstrip("/")


# --- Property scrubbing (a port of frontend/src/utils/analytics-scrub.js) ----

_CREDENTIAL_LAST_WORDS = frozenset(
    {
        "key",
        "apikey",
        "secret",
        "secrets",
        "token",
        "password",
        "passwd",
        "passphrase",
        "authorization",
        "bearer",
        "cookie",
        "cookies",
        "headers",
        "credential",
        "credentials",
    }
)
_CREDENTIAL_WORD_SUFFIXES = (
    "token",
    "secret",
    "password",
    "apikey",
    "accesskey",
    "privatekey",
    "secretkey",
)
_CREDENTIAL_WORD_PARTS = ("secret", "password", "authorization", "cookie")
_CREDENTIAL_NAMES = ("api_key", "access_key", "secret_key", "private_key")
_CREDENTIAL_WORDS = frozenset(
    {
        "token",
        "apikey",
        "apikeys",
        "bearer",
        "header",
        "headers",
        "credential",
        "credentials",
        "passphrase",
        "passwd",
    }
)
_DESCRIPTIVE_LAST_WORDS = frozenset(
    {
        "count",
        "counts",
        "cost",
        "costs",
        "limit",
        "limits",
        "used",
        "usage",
        "length",
        "size",
        "total",
        "id",
        "ids",
        "type",
        "types",
        "kind",
        "name",
        "names",
    }
)
_FREE_TEXT_LAST_WORDS = frozenset(
    {
        "statement",
        "prompt",
        "prompts",
        "template",
        "templates",
        "message",
        "messages",
        "content",
        "contents",
        "text",
        "texts",
        "instruction",
        "instructions",
        "requirement",
        "requirements",
        "description",
        "desc",
        "notes",
        "query",
        "search",
        "term",
        "pattern",
        "patterns",
        "objective",
    }
)
_FREE_TEXT_KEYS = frozenset({"use_case", "property_value", "filter_value"})

_CAMEL_LOWER_UPPER = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_ACRONYM = re.compile(r"([A-Z]+)([A-Z][a-z])")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _key_words(key: Any) -> list[str]:
    text = _CAMEL_ACRONYM.sub(r"\1_\2", _CAMEL_LOWER_UPPER.sub(r"\1_\2", str(key)))
    return [word for word in _NON_ALNUM.split(text.lower()) if word]


def is_credential_like_key(key: Any) -> bool:
    words = _key_words(key)
    if not words:
        return False
    last = words[-1]
    if last in _CREDENTIAL_LAST_WORDS:
        return True
    if any(last.endswith(suffix) for suffix in _CREDENTIAL_WORD_SUFFIXES):
        return True
    joined = "_".join(words)
    if any(name in joined for name in _CREDENTIAL_NAMES):
        return True
    if any(part in word for word in words for part in _CREDENTIAL_WORD_PARTS):
        return True
    return last not in _DESCRIPTIVE_LAST_WORDS and any(
        word in _CREDENTIAL_WORDS for word in words
    )


def is_free_text_key(key: Any) -> bool:
    words = _key_words(key)
    return bool(words) and (
        words[-1] in _FREE_TEXT_LAST_WORDS or "_".join(words) in _FREE_TEXT_KEYS
    )


def _is_count_or_flag(value: Any) -> bool:
    return isinstance(value, (bool, int, float))


_CYCLE = object()


def _scrub(value: Any, ancestors: set[int]) -> Any:
    if isinstance(value, (list, tuple)):
        if id(value) in ancestors:
            return _CYCLE
        ancestors.add(id(value))
        # Elements keep their positions; a reference back to an enclosing
        # value becomes None, as the browser makes it undefined.
        result = [
            None if (item := _scrub(element, ancestors)) is _CYCLE else item
            for element in value
        ]
        ancestors.discard(id(value))
        return result
    if isinstance(value, dict):
        if id(value) in ancestors:
            return _CYCLE
        ancestors.add(id(value))
        scrubbed: dict[Any, Any] = {}
        for key, item in value.items():
            if is_free_text_key(key) and not _is_count_or_flag(item):
                continue
            if is_credential_like_key(key) and not isinstance(item, bool):
                continue
            result = _scrub(item, ancestors)
            if result is not _CYCLE:
                scrubbed[key] = result
        ancestors.discard(id(value))
        return scrubbed
    return value


def scrub_properties(value: Any) -> Any:
    """A copy without credential-like or free-text keys, at any depth.

    Same rules as the browser's ``scrubAnalyticsProperties``. The input is
    never modified; a reference back to an enclosing object is dropped.
    """
    result = _scrub(value, set())
    return None if result is _CYCLE else result
