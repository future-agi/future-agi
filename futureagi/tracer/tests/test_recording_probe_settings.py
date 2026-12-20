"""Unit and chDB tests for recording candidate probe read-shortening settings."""

from __future__ import annotations

import importlib
import json
from typing import Any

import pytest

from tracer.services import simulation_recordings

_EXPECTED_NEW_OVERFLOW = (
    ("ev_set_overflow", "set_overflow_mode"),
    ("ev_group_by_overflow", "group_by_overflow_mode"),
    ("ev_result_overflow", "result_overflow_mode"),
    ("ev_distinct_overflow", "distinct_overflow_mode"),
)


def _baseline_probe_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        **dict.fromkeys(
            (name for name, _ in simulation_recordings.PROBE_OVERFLOW_SETTINGS),
            "throw",
        ),
        "ev_final": 0,
        "ev_table_filters": "{}",
        "ev_limit": 0,
        "ev_offset": 0,
        "ev_result_filter": "",
    }
    row.update(overrides)
    return row


def test_probe_settings_include_all_read_shortening_server_settings() -> None:
    overflow = dict(simulation_recordings.PROBE_OVERFLOW_SETTINGS)
    for col, setting in _EXPECTED_NEW_OVERFLOW:
        assert overflow.get(col) == setting

    row_settings = dict(simulation_recordings.PROBE_ROW_SETTINGS)
    assert row_settings.get("ev_limit") == "getSetting('limit')"
    assert row_settings.get("ev_offset") == "getSetting('offset')"
    assert (
        row_settings.get("ev_result_filter")
        == "toString(getSetting('additional_result_filter'))"
    )


@pytest.mark.parametrize(
    "column",
    [name for name, _ in _EXPECTED_NEW_OVERFLOW],
)
@pytest.mark.parametrize("mode", ["break", "any", "", "BREAK"])
def test_probe_may_stop_early_rejects_non_throw_for_added_overflow_modes(
    column: str, mode: str
) -> None:
    assert simulation_recordings._probe_may_stop_early(_baseline_probe_row()) is False
    assert (
        simulation_recordings._probe_may_stop_early(
            _baseline_probe_row(**{column: mode})
        )
        is True
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"ev_limit": 1},
        {"ev_limit": "5"},
        {"ev_limit": False},
        {"ev_limit": 0.0},
        {"ev_limit": None},
        {"ev_offset": 1},
        {"ev_offset": "2"},
        {"ev_offset": False},
        {"ev_offset": None},
        {"ev_result_filter": "1 = 0"},
        {"ev_result_filter": " "},
        {"ev_result_filter": None},
    ],
)
def test_probe_rows_hidden_rejects_limit_offset_and_result_filter(
    overrides: dict[str, Any],
) -> None:
    assert simulation_recordings._probe_rows_hidden(_baseline_probe_row()) is False
    assert (
        simulation_recordings._probe_rows_hidden(_baseline_probe_row(**overrides))
        is True
    )


@pytest.mark.parametrize(
    "overrides",
    [
        {"ev_limit": 0},
        {"ev_limit": "0"},
        {"ev_offset": 0},
        {"ev_offset": "0"},
        {"ev_result_filter": ""},
    ],
)
def test_probe_rows_hidden_accepts_zero_limit_offset_and_empty_result_filter(
    overrides: dict[str, Any],
) -> None:
    assert (
        simulation_recordings._probe_rows_hidden(_baseline_probe_row(**overrides))
        is False
    )


def test_probe_checks_fail_closed_when_added_setting_column_is_missing() -> None:
    for column, _ in _EXPECTED_NEW_OVERFLOW:
        row = _baseline_probe_row()
        del row[column]
        with pytest.raises(KeyError):
            simulation_recordings._probe_may_stop_early(row)

    for column in ("ev_limit", "ev_offset", "ev_result_filter"):
        row = _baseline_probe_row()
        del row[column]
        with pytest.raises(KeyError):
            simulation_recordings._probe_rows_hidden(row)


def test_chdb_reads_all_probe_overflow_and_row_settings() -> None:
    chdb = importlib.import_module("chdb")

    session = chdb.session.Session()
    modes = ", ".join(
        f"any(getSetting('{setting}')) AS {name}"
        for name, setting in simulation_recordings.PROBE_OVERFLOW_SETTINGS
    )
    row_settings = ", ".join(
        f"any({expr}) AS {name}"
        for name, expr in simulation_recordings.PROBE_ROW_SETTINGS
    )
    raw = (
        session.query(
            f"SELECT {modes}, {row_settings} FROM system.one",
            "JSONEachRow",
        )
        .bytes()
        .decode("utf-8")
        .strip()
    )
    row = json.loads(raw)
    assert simulation_recordings._probe_may_stop_early(row) is False
    assert simulation_recordings._probe_rows_hidden(row) is False
