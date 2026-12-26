"""A test-only switch that makes one Topics read fail on purpose, so a
recording can show its error, notice and Retry states.

The switch is locked four ways. ``allowed()`` is True only when all hold:

- the ``TOPICS_FAULT_SWITCH`` setting is on. Production settings hard-code it
  off; only the E2E settings module reads it from the environment;
- ``settings.ENV_TYPE`` is local or test;
- the process environment's ``ENV_TYPE`` names neither production nor
  staging;
- the install is not hosted (``CLOUD_DEPLOYMENT`` names no region).

``manage.py topics_fault`` arms a read through the shared cache for at most
ten minutes, optionally for one project and one Explore view, and the arming
expires by itself. Overview and changes then answer the product's own 503;
an Explore view raises inside its calculation, which answers "could not be
drawn". Every check reads ``allowed()`` first, so a locked install never
reads the cache for this.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from typing import Literal, TypedDict, cast

import structlog
from django.conf import settings
from django.core.cache import cache

from tfc.ee_loader import is_cloud_env

logger = structlog.get_logger(__name__)

Read = Literal["overview", "changes", "explore"]
READS: tuple[Read, ...] = ("overview", "changes", "explore")
MAX_SECONDS = 600
KEY_PREFIX = "topics-fault:v1"
# settings.ENV_TYPE values the switch can open on.
OPEN_ENV_TYPES = ("local", "test")
# os.environ ENV_TYPE values that keep it shut, whatever the settings say.
CLOSED_ENV_TYPES = ("prod", "production", "staging")
EXPLORE = "explore"
LOCKED = (
    "The Topics fault switch is locked. It opens only on the E2E settings "
    "(tfc.settings.e2e) with TOPICS_FAULT_SWITCH=1, ENV_TYPE local or test, "
    "on an install that is not hosted."
)


class Arming(TypedDict):
    """One armed read: the project and Explore view it is limited to (None:
    any), and when it expires (ISO 8601)."""

    project_id: str | None
    view: str | None
    until: str


class InjectedFault(RuntimeError):
    """A failure the fault switch made on purpose."""


def _key(read: Read) -> str:
    return f"{KEY_PREFIX}:{read}"


def _read_name(read: str) -> Read:
    if read not in READS:
        raise ValueError(f"Unknown read “{read}”. Choose one of {', '.join(READS)}.")
    return cast(Read, read)


def allowed() -> bool:
    """Whether the switch may be armed or read here (all four locks open)."""
    if getattr(settings, "TOPICS_FAULT_SWITCH", False) is not True:
        return False
    env_type = str(getattr(settings, "ENV_TYPE", "") or "").strip().lower()
    if env_type not in OPEN_ENV_TYPES:
        return False
    if os.environ.get("ENV_TYPE", "").strip().lower() in CLOSED_ENV_TYPES:
        return False
    return not is_cloud_env(str(getattr(settings, "CLOUD_DEPLOYMENT", "") or ""))


def arm(
    read: str,
    *,
    seconds: int,
    project_id: object | None = None,
    view: str | None = None,
) -> Arming:
    """Makes ``read`` fail for ``seconds`` (1 to 600), for one project and
    one Explore view when they are given. Raises PermissionError while the
    switch is locked and ValueError for a bad read, view or duration."""
    if not allowed():
        raise PermissionError(LOCKED)
    name = _read_name(read)
    if isinstance(seconds, bool) or not 1 <= seconds <= MAX_SECONDS:
        raise ValueError(f"Arm a fault for 1 to {MAX_SECONDS} seconds.")
    if view and name != EXPLORE:
        raise ValueError("Only the explore read takes a view.")
    until = datetime.now(UTC) + timedelta(seconds=seconds)
    arming: Arming = {
        "project_id": str(project_id) if project_id else None,
        "view": view or None,
        "until": until.isoformat(),
    }
    cache.set(_key(name), arming, seconds)
    logger.warning(
        "topics_fault_armed",
        read=name,
        project_id=arming["project_id"],
        view=arming["view"],
        seconds=seconds,
    )
    return arming


def disarm(read: str | None = None) -> list[Read]:
    """Clears one read's arming, or every read's; the reads that were armed."""
    names = list(READS) if read is None else [_read_name(read)]
    cleared: list[Read] = []
    for name in names:
        if cache.get(_key(name)) is not None:
            cleared.append(name)
        cache.delete(_key(name))
    return cleared


def status() -> dict[Read, Arming]:
    """The reads armed now, with their armings."""
    found: dict[Read, Arming] = {}
    for name in READS:
        arming = cache.get(_key(name))
        if isinstance(arming, dict):
            found[name] = cast(Arming, arming)
    return found


def armed(read: str, project_id: object, *, view: str | None = None) -> bool:
    """Whether ``read`` must fail now for this project (and Explore view).
    Always False while the switch is locked; a cache that can't be read
    counts as not armed."""
    if not allowed() or read not in READS:
        return False
    name = cast(Read, read)
    try:
        arming = cache.get(_key(name))
    except Exception:  # noqa: BLE001 - a test switch never fails a read
        logger.warning("topics_fault_unreadable", read=name, exc_info=True)
        return False
    if not isinstance(arming, dict):
        return False
    scoped = arming.get("project_id")
    if scoped and str(scoped) != str(project_id):
        return False
    wanted = arming.get("view")
    if wanted and wanted != view:
        return False
    logger.warning(
        "topics_fault_injected", read=name, project_id=str(project_id), view=view
    )
    return True


def trip(read: str, project_id: object, *, view: str | None = None) -> None:
    """Raises InjectedFault when ``read`` is armed for this project and view."""
    if armed(read, project_id, view=view):
        raise InjectedFault(f"The Topics fault switch failed the {read} read.")
