"""Trace readers on saved tags: list column, tag filter and trace detail.

Each reader shows (and matches on) the tags saved through Observe when a saved
row exists for the project's trace, and the ingested tags otherwise. A cleared
list is a saved value and shows no tags. A private ClickHouse database gets the
complete v2 schema, so the list and filter SQL and the saved-tags lookups run
against real tables.
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from tracer.services import current_tags
from tracer.services.trajectdb.writers import (
    tags as saved_tags_writer,
)
from tracer.services.trajectdb.writers.tags import (
    ENTITY_TRACE,
    write_saved_tags,
)
from tracer.tests.test_ch25_trace_detail_v2 import (
    _FakeAnalytics,
    _FakeResult,
)

# The saved-tags writer reads its version from the Postgres clock.
pytestmark = pytest.mark.django_db

START = datetime(2026, 11, 1, 12, tzinfo=UTC)
ORGANIZATION_ID = str(uuid4())


def _save(project_id, trace_id, tags, entity_type=ENTITY_TRACE):
    write_saved_tags(
        project_id=project_id,
        entity_type=entity_type,
        entity_id=trace_id,
        tags=tags,
        organization_id=ORGANIZATION_ID,
    )


def _time_filter():
    return {
        "column_id": "created_at",
        "filter_config": {
            "col_type": "SYSTEM_METRIC",
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [
                (START - timedelta(days=1)).isoformat(),
                (START + timedelta(days=1)).isoformat(),
            ],
        },
    }


# --------------------------------------------------------------------------- #
# Trace list column
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Native trace tag filter
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
class _NativeAnalytics:
    """Runs the public API's statements on the private database."""

    def __init__(self, client):
        self.client = client

    def execute_ch_query(self, query, params=None, timeout_ms=None, **_):
        rows, columns = self.client.execute(query, params or {}, with_column_types=True)
        names = [name for name, _type in columns]
        return _FakeResult([dict(zip(names, row, strict=True)) for row in rows])


# --------------------------------------------------------------------------- #
# Trace detail
# --------------------------------------------------------------------------- #
def _patch_withheld_run(stack):
    """Make the recording gate withhold the trace, as a run that keeps no
    recordings does, with no database."""
    gate = SimpleNamespace(withholds_any=True, call_urls=frozenset)
    for target, replacement in (
        ("simulate.utils.recording_visibility.execution_recordings_kept", False),
        ("tracer.services.simulation_recordings.request_organization", None),
    ):
        stack.enter_context(
            patch(target, lambda *args, _value=replacement, **kwargs: _value)
        )
    stack.enter_context(
        patch(
            "tracer.services.simulation_recordings.PageRecordingGate",
            lambda *args, **kwargs: gate,
        )
    )
    stack.enter_context(
        patch(
            "tracer.services.simulation_recordings.recording_lookups",
            lambda: nullcontext(),
        )
    )


class _DetailAnalytics(_FakeAnalytics):
    """Serves the span reads from the fake and the saved-tags reads from the
    private database."""

    def __init__(self, client, **kwargs):
        super().__init__(**kwargs)
        self.client = client

    def execute_ch_query(self, query, params=None, timeout_ms=None, **kwargs):
        if "saved_entity_type" in (params or {}):
            result = self.client.query(query, parameters=params)
            return _FakeResult(list(result.named_results()))
        return super().execute_ch_query(query, params, timeout_ms, **kwargs)


REC_URL = "https://recordings.example.com/call-1/audio.wav"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ('["plain"]', ["plain"]),
        (
            '["plain", {"name": "styled", "color": "#ff0000"}]',
            ["plain", {"name": "styled", "color": "#ff0000"}],
        ),
        ("[]", []),
        (["already", "parsed"], ["already", "parsed"]),
        ("not json", []),
        (None, []),
    ],
)
def test_list_row_tags_are_a_list(raw, expected):
    from tracer.views.trace import _trace_list_row_tags

    # The list grid's Tags cell only shows a list; ClickHouse returns JSON text.
    assert _trace_list_row_tags({"trace_tags": raw}) == expected


# --------------------------------------------------------------------------- #
# Current tag names (the names a tag edit may keep over the caps)
# --------------------------------------------------------------------------- #


def _current(project_id, entity_id, *, entity_type=ENTITY_TRACE, postgres=None):
    return current_tags.current_tag_names(
        entity_type=entity_type,
        project_id=project_id,
        entity_id=entity_id,
        postgres_tags=postgres,
    )


# More tags than the caps allow, and one name longer than the name cap.
OVER_CAP = [f"ingested-{i}" for i in range(saved_tags_writer.MAX_TAGS)] + [
    "x" * (saved_tags_writer.MAX_TAG_NAME + 1)
]
SAVED_TRACE = ["saved", {"name": "styled", "color": "#abc"}]
SAVED_SPAN = ["span-saved"]


def _shown_names(tags):
    return {(tag["name"] if isinstance(tag, dict) else tag).strip() for tag in tags}


