"""saved_tags_flag — whether Observe reads and writes the ``saved_tags`` table.

``FI_SAVED_TAGS_ENABLED`` (a Django setting, else the environment variable of
the same name) is OFF by default, as ``FI_TRAJECTORY_STORE_READ_ENABLED`` is
for 040. Turn it on only after ``041_saved_tags.sql`` exists on every
ClickHouse replica the app reads (see deploy/README.md, "Saved tags").

Off:
  * no reader queries or joins ``saved_tags``; every span and trace shows the
    tags it was ingested with, as before 041;
  * both tag endpoints run the Postgres edit, with the request checks they had
    before 041. A trace that exists only in ClickHouse is tagged in its own
    ``traces`` row, which the trace list and the drawer read; a span that
    exists only there can't be tagged (writing its ``spans`` row again would
    count it twice in the rollups fed by that table).

On:
  * point reads (span reader, span detail, trace detail, shared links) read
    the saved tags through ``read_saved_tags_tolerant``: a missing table
    (ClickHouse UNKNOWN_TABLE, code 60) reads as "no saved tags", any other
    error is raised;
  * readers that JOIN the table (trace list, trace tag filter, tag
    suggestions) ask ``saved_tags_joinable()`` and leave the JOIN out while the
    table does not exist (a cached ``system.tables`` probe);
  * a tag edit saves Postgres first and then writes the saved-tags row, so a
    failed ClickHouse write never loses the Postgres edit.
"""

from __future__ import annotations

import os
from typing import Any

import structlog
from django.conf import settings as django_settings
from django.core.exceptions import ImproperlyConfigured

from tracer.services.clickhouse.v2.saved_tags_guard import saved_tags_table_exists

logger = structlog.get_logger(__name__)

SAVED_TAGS_FLAG = "FI_SAVED_TAGS_ENABLED"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in _TRUE_VALUES


def saved_tags_enabled() -> bool:
    """True only when ``FI_SAVED_TAGS_ENABLED`` is set to a true value.

    A Django setting of that name wins (tests set it); without one the process
    environment is read (also when Django is not configured). Any other value
    reads as off."""
    try:
        value = getattr(django_settings, SAVED_TAGS_FLAG, None)
    except ImproperlyConfigured:
        value = None
    if value is None:
        value = os.environ.get(SAVED_TAGS_FLAG)
    return _truthy(value)


def saved_tags_joinable() -> bool:
    """True when the flag is on and the ``saved_tags`` table exists.

    For readers that put the table in a JOIN or CTE, where a missing table
    fails the whole statement. The existence probe is cached per process for
    60 seconds (``saved_tags_table_exists``). A probe that cannot run is
    logged and reads as absent, so the reader keeps its ingested-tags SQL."""
    if not saved_tags_enabled():
        return False
    from tracer.services.clickhouse.v2 import saved_tags_writer

    try:
        return saved_tags_table_exists(saved_tags_writer._get_client())
    except Exception as exc:  # noqa: BLE001 - a failed probe keeps the old SQL
        saved_tags_writer._reset_client()
        logger.warning("saved_tags_probe_failed", error_type=type(exc).__name__)
        return False
