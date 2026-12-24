"""Regression tests for scheduled export relative_window lookback handling."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from tracer.models.export_schedule import ExportSchedule
from tracer.services.export_schedule import (
    MAX_LOOKBACK_SECONDS,
    RELATIVE_WINDOW,
    _new_window,
    relativize_schedule_filters,
    split_relative_window,
)

pytestmark = [pytest.mark.unit]

ENCRYPT_PATH = "tracer.serializers.export_schedule.CredentialManager.encrypt"


def _created_at_between(start: str, end: str) -> dict:
    return {
        "column_id": "created_at",
        "filter_config": {
            "filter_type": "datetime",
            "filter_op": "between",
            "filter_value": [start, end],
        },
    }


def test_relativize_caps_range_longer_than_max_lookback():
    options = {
        "filters": [
            _created_at_between(
                "2025-06-01T00:00:00.000Z",
                "2026-12-31T00:00:00.000Z",
            )
        ],
        "attribute_keys": [],
    }

    stored = relativize_schedule_filters(options)

    assert stored["filters"] == []
    assert stored[RELATIVE_WINDOW] == {"lookback_seconds": MAX_LOOKBACK_SECONDS}
    query, lookback = split_relative_window(stored)
    assert query == {"filters": [], "attribute_keys": []}
    assert lookback == timedelta(seconds=MAX_LOOKBACK_SECONDS)


def test_relativize_keeps_exact_lookback_under_max():
    options = {
        "filters": [
            _created_at_between(
                "2026-01-01T00:00:00.000Z",
                "2026-10-28T00:00:00.000Z",
            )
        ],
        "attribute_keys": [],
    }

    stored = relativize_schedule_filters(options)

    assert stored["filters"] == []
    assert stored[RELATIVE_WINDOW] == {"lookback_seconds": 300 * 24 * 3600}


def test_relativize_12m_preset_edge_is_relativized():
    # A 12M preset can exceed 366 days by up to 30 minutes in half-hour
    # offset timezones or across a leap day.
    options = {
        "filters": [
            _created_at_between(
                "2025-12-22T18:00:00.000Z",
                "2026-12-23T18:30:00.000Z",
            )
        ],
        "attribute_keys": [],
    }

    stored = relativize_schedule_filters(options)

    assert stored["filters"] == []
    assert stored[RELATIVE_WINDOW] == {"lookback_seconds": MAX_LOOKBACK_SECONDS}


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("2026-06-01T00:00:00.000Z", "2026-06-01T00:00:00.000Z"),
        ("2026-06-02T00:00:00.000Z", "2026-06-01T00:00:00.000Z"),
    ],
)
def test_relativize_keeps_non_positive_range_as_filter(start, end):
    item = _created_at_between(start, end)
    options = {"filters": [item], "attribute_keys": []}

    stored = relativize_schedule_filters(options)

    assert stored["filters"] == [item]
    assert RELATIVE_WINDOW not in stored


@pytest.mark.django_db
def test_create_schedule_long_range_stores_relative_window(
    auth_client, observe_project
):
    long_filters = {
        "filters": [
            _created_at_between(
                "2025-06-01T00:00:00.000Z",
                "2026-12-31T00:00:00.000Z",
            )
        ],
        "attribute_keys": [],
    }
    payload = {
        "project_id": str(observe_project.id),
        "row_type": "traces",
        "format": "csv",
        "interval": "daily",
        "filters": long_filters,
        "destination": {
            "bucket": "my-bucket",
            "region": "us-east-1",
            "prefix": "",
        },
        "credentials": {
            "aws_access_key_id": "AKIAEXAMPLE",
            "aws_secret_access_key": "secret",
        },
    }

    with patch(ENCRYPT_PATH, return_value=b"encrypted-fixture"):
        create_resp = auth_client.post(
            "/tracer/export-schedules/", payload, format="json"
        )
        assert create_resp.status_code == 201, create_resp.json()
        created = create_resp.json()
        assert created["filters"]["filters"] == []
        assert created["filters"][RELATIVE_WINDOW] == {
            "lookback_seconds": MAX_LOOKBACK_SECONDS
        }

        patch_resp = auth_client.patch(
            f"/tracer/export-schedules/{created['id']}/",
            {"filters": long_filters},
            format="json",
        )
        assert patch_resp.status_code == 200, patch_resp.json()
        updated = patch_resp.json()
        assert updated["filters"]["filters"] == []
        assert updated["filters"][RELATIVE_WINDOW] == {
            "lookback_seconds": MAX_LOOKBACK_SECONDS
        }


@pytest.mark.django_db
def test_new_window_after_long_range_end_has_only_run_window(observe_project, user):
    stored_filters = relativize_schedule_filters(
        {
            "filters": [
                _created_at_between(
                    "2025-06-01T00:00:00.000Z",
                    "2026-12-31T00:00:00.000Z",
                )
            ],
            "attribute_keys": [],
        }
    )
    schedule = ExportSchedule.objects.create(
        project=observe_project,
        created_by=user,
        row_type="traces",
        format="csv",
        filters=stored_filters,
        interval="daily",
        destination={
            "bucket": "my-bucket",
            "region": "us-east-1",
            "prefix": "",
        },
        encrypted_credentials=b"encrypted-fixture",
        enabled=True,
    )

    now = datetime(2027, 2, 1, 12, 0, tzinfo=UTC)
    lower = now - timedelta(days=1)
    options, end = _new_window(schedule, lower, now)

    assert end == now
    created_at_filters = [
        item for item in options["filters"] if item.get("column_id") == "created_at"
    ]
    assert len(created_at_filters) == 1
    assert created_at_filters[0]["filter_config"]["filter_value"] == [
        lower.isoformat(),
        now.isoformat(),
    ]
