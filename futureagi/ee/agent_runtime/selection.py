"""Which loop runs a chat turn or an agent eval.

Read from the settings only: no database, no network, and no import of the Falcon
app, because evals ask on installs that do not have it.

Everything below that parses, checks or logs is cached by its value. Settings
change with a restart, so each value is looked at once, and a typing error is
logged once and not again for every eval.
"""

from __future__ import annotations

import logging
import os
import uuid
from functools import lru_cache
from typing import Any, get_args

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured

from ee.agent_runtime.contracts import EngineChoice, EngineName, Surface

logger = logging.getLogger(__name__)

_DEFAULT_SETTINGS = {"chat": "AGENT_ENGINE_CHAT", "eval": "AGENT_ENGINE_EVAL"}


def _setting(name: str, default: Any = "") -> Any:
    try:
        return getattr(settings, name, default)
    except ImproperlyConfigured:
        return default


@lru_cache(maxsize=32)
def _engine_name(value: str, where: str) -> EngineName | None:
    name = value.strip().lower()
    engines: tuple[EngineName, ...] = get_args(EngineName)
    for known in engines:
        if name == known:
            return known
    logger.warning("agent_engine_bad_value value=%s where=%s", value, where)
    return None


@lru_cache(maxsize=32)
def _overrides(value: str) -> dict[tuple[str, str | None], EngineName]:
    """``<org>=<engine>,<org>:<surface>=<engine>`` by organization and surface.

    A typing error behind an organization puts it on today's loop. Ignored, the entry
    would leave it on the default, which it may have been written to escape.
    """
    found: dict[tuple[str, str | None], EngineName] = {}
    for entry in filter(None, (part.strip() for part in value.split(","))):
        who, _, engine = entry.partition("=")
        organization, colon, surface = who.partition(":")
        surface = surface.strip().lower()
        try:
            organization = str(uuid.UUID(organization.strip()))
        except ValueError:
            organization = ""
        if not organization:
            logger.warning("agent_engine_bad_org_entry entry=%s", entry)
        elif colon and surface not in _DEFAULT_SETTINGS:
            logger.warning("agent_engine_bad_org_entry entry=%s", entry)
            found.setdefault((organization, None), "python")
        else:
            name = _engine_name(engine, "AGENT_ENGINE_ORGS") or "python"
            found[organization, surface or None] = name
    return found


@lru_cache(maxsize=32)
def _installed(node: str, bundle: str) -> bool:
    """Whether both engine files are there. A folder this process may not read
    counts as missing: ``isfile`` does not raise, so no run fails over it."""
    if os.path.isfile(node) and os.path.isfile(bundle):
        return True
    logger.warning("agent_engine_not_installed node=%s bundle=%s", node, bundle)
    return False


def resolve_engine(organization_id: Any, surface: Surface) -> EngineChoice:
    """The loop for one organization. ``reason`` is ``setting`` for an entry of its
    own, ``default`` for what everyone gets."""
    where = _DEFAULT_SETTINGS[surface]
    try:
        organization = str(uuid.UUID(str(organization_id)))
    except ValueError:
        if organization_id is not None:
            logger.warning("agent_engine_bad_organization id=%s", organization_id)
        return EngineChoice()

    overrides = _overrides(str(_setting("AGENT_ENGINE_ORGS") or ""))
    name = overrides.get((organization, surface)) or overrides.get((organization, None))
    reason = "setting" if name else "default"
    if name is None:
        name = _engine_name(str(_setting(where, "python")), where) or "python"

    if name != "omega":
        return EngineChoice(name=name, reason=reason)
    node, bundle = _setting("OMEGA_ENGINE_NODE"), _setting("OMEGA_ENGINE_BUNDLE")
    if not _installed(str(node or ""), str(bundle or "")):
        return EngineChoice(name="python_v2", reason="engine_not_installed")
    look = surface == "eval" and bool(_setting("AGENT_ENGINE_SECOND_LOOK", False))
    return EngineChoice(name="omega", reason=reason, second_look=look)


__all__ = ["resolve_engine"]
