"""Saved service-provider error-rate monitors keep alerting exactly as before.

The metric now measures the share of providers that had an error in the
window; it used to measure the share that had none, so the new value is 1 - the
old one. 0172 converts every static monitor on it still marked "earlier": the
operator flips, each threshold v becomes 1 - v and the row is marked "current".
Running it again changes nothing, and reversing it restores the saved operator
and numbers exactly. Rows it cannot convert exactly keep the earlier rule,
which reads them on the share with no errors, and it prints how many.
"""

import importlib
import math
from types import SimpleNamespace

import pytest
from django.apps import apps as django_apps
from django.db import connection

from tracer.models.monitor import UserAlertMonitor
from tracer.utils.monitor import _compare

MODULE = "tracer.migrations.0172_convert_provider_error_rate_thresholds"
PROVIDER = "service_provider_error_rates"
GT, LT = "greater_than", "less_than"
FIELDS = (
    "metric_type",
    "threshold_type",
    "threshold_operator",
    "critical_threshold_value",
    "warning_threshold_value",
    "threshold_rule",
    "deleted",
)

# name: (saved row, (operator, critical, warning) after conversion, or None
# when the row is left exactly as saved).
CASES = {
    "share-error-free-below": (
        {"threshold_operator": LT, "critical": 0.95, "warning": 0.98},
        (GT, 0.05, 0.02),
    ),
    "share-error-free-above": (
        {"threshold_operator": GT, "critical": 0.2, "warning": 0.1},
        (LT, 0.8, 0.9),
    ),
    "boundary-below-0-warn-below-1": (
        {"threshold_operator": LT, "critical": 0.0, "warning": 1.0},
        (GT, 1.0, 0.0),
    ),
    "boundary-above-1-warn-above-0": (
        {"threshold_operator": GT, "critical": 1.0, "warning": 0.0},
        (LT, 0.0, 1.0),
    ),
    "no-warning": (
        {"threshold_operator": GT, "critical": 0.5, "warning": None},
        (LT, 0.5, None),
    ),
    "deleted": (
        {"threshold_operator": LT, "critical": 0.9, "warning": None, "deleted": True},
        (GT, 0.1, None),
    ),
    # A share is at most 1; no exact non-negative conversion.
    "above-one": (
        {"threshold_operator": GT, "critical": 95.0, "warning": None},
        None,
    ),
    # More than six decimal places: rounding could change the flipped answer.
    "third-written-out": (
        {"threshold_operator": GT, "critical": 0.3333333333333333, "warning": None},
        None,
    ),
    "seven-places": (
        {"threshold_operator": LT, "critical": 0.1234567, "warning": None},
        None,
    ),
    "percentage-change": (
        {
            "threshold_type": "percentage_change",
            "threshold_operator": GT,
            "critical": 200.0,
            "warning": 100.0,
        },
        None,
    ),
    "anomaly-detection": (
        {
            "threshold_type": "anomaly_detection",
            "threshold_operator": GT,
            "critical": 0.5,
            "warning": None,
        },
        None,
    ),
    "other-metric": (
        {
            "metric_type": "llm_api_failure_rates",
            "threshold_operator": LT,
            "critical": 0.95,
            "warning": 0.98,
        },
        None,
    ),
}

INF, NAN = math.inf, math.nan

# PostgreSQL float columns hold infinity and not-a-number; none converts.
NON_FINITE = {
    "above-infinity": {"threshold_operator": GT, "critical": INF, "warning": None},
    "below-minus-infinity": {
        "threshold_operator": LT,
        "critical": -INF,
        "warning": None,
    },
    "below-not-a-number": {"threshold_operator": LT, "critical": NAN, "warning": None},
    "warning-not-a-number": {"threshold_operator": LT, "critical": 0.0, "warning": NAN},
}


def _module():
    return importlib.import_module(MODULE)


def _editor():
    return SimpleNamespace(connection=connection)


def _forward():
    _module().convert_provider_thresholds(django_apps, _editor())


def _reverse():
    _module().restore_provider_thresholds(django_apps, _editor())


def _save_rows(owners, rows: dict, rule: str) -> dict:
    organization, workspace, project = owners
    pks = {}
    for name, saved in rows.items():
        pks[name] = UserAlertMonitor._base_manager.create(
            organization_id=organization.id,
            workspace_id=workspace.id,
            project_id=project.id,
            name=name,
            metric_type=saved.get("metric_type", PROVIDER),
            threshold_type=saved.get("threshold_type", "static"),
            threshold_operator=saved["threshold_operator"],
            critical_threshold_value=saved["critical"],
            warning_threshold_value=saved["warning"],
            alert_frequency=60,
            deleted=saved.get("deleted", False),
            threshold_rule=rule,
        ).pk
    return pks


def _snapshot(pks: dict) -> dict:
    rows = UserAlertMonitor._base_manager.in_bulk(list(pks.values()))
    return {
        name: tuple(getattr(rows[pk], field) for field in FIELDS)
        for name, pk in pks.items()
    }


def _same_floats(row) -> tuple:
    return tuple(repr(v) if isinstance(v, float) else v for v in row)


def _static_alert(operator, critical, warning, value):
    """The static check's decision (tracer.utils.monitor._check_static_threshold)."""
    if critical is not None and _compare(value, operator, critical):
        return "critical"
    if warning is not None and _compare(value, operator, warning):
        return "warning"
    return None


@pytest.fixture
def owners(organization, workspace, observe_project):
    return organization, workspace, observe_project


@pytest.mark.django_db
def test_provider_thresholds_convert_once_and_reverse_exactly(owners, capsys):
    pks = _save_rows(owners, {n: saved for n, (saved, _) in CASES.items()}, "earlier")
    saved = _snapshot(pks)

    _forward()
    converted = _snapshot(pks)

    for name, (_, expected) in CASES.items():
        if expected is None:
            assert converted[name] == saved[name], name
            continue
        assert converted[name][:2] == saved[name][:2], name
        assert converted[name][2:5] == expected, name
        assert converted[name][5] == "current", name
        assert converted[name][6] == saved[name][6], name
        # Same alerts: saved numbers on the share with no errors (a of n),
        # converted numbers on the share with errors ((n - a) of n).
        for n in range(1, 21):
            for a in range(n + 1):
                assert _static_alert(*saved[name][2:5], a / n) == _static_alert(
                    *expected, (n - a) / n
                ), (name, a, n)

    output = capsys.readouterr().out
    assert (
        "[convert_provider_thresholds] service-provider error-rate monitors "
        "left unconverted: 3 (they alert as before)"
    ) in output

    # A second run finds nothing left in the old meaning.
    _forward()
    assert _snapshot(pks) == converted

    # Reversing restores the saved operator and numbers exactly.
    _reverse()
    assert _snapshot(pks) == saved


@pytest.mark.django_db
def test_non_finite_thresholds_are_left_as_saved(owners):
    pks = _save_rows(owners, NON_FINITE, "earlier")
    saved = _snapshot(pks)

    _forward()

    after = _snapshot(pks)
    for name in NON_FINITE:
        assert _same_floats(after[name]) == _same_floats(saved[name]), name


@pytest.mark.django_db
def test_rows_already_current_are_not_converted_and_counted(owners, capsys):
    rows = {
        "saved-since-the-rule": {
            "threshold_operator": GT,
            "critical": 0.05,
            "warning": 0.02,
        }
    }
    pks = _save_rows(owners, rows, "current")
    saved = _snapshot(pks)

    _forward()

    assert _snapshot(pks) == saved
    assert (
        "[convert_provider_thresholds] service-provider error-rate monitors "
        "already current, now read on the share with errors: 1"
    ) in capsys.readouterr().out


@pytest.mark.django_db
def test_reverse_converts_current_rows_into_the_old_meaning(owners, capsys):
    rows = {
        "saved-after-the-update": {
            "threshold_operator": GT,
            "critical": 0.05,
            "warning": 0.02,
        },
        **NON_FINITE,
    }
    pks = _save_rows(owners, rows, "current")
    saved = _snapshot(pks)

    _reverse()

    after = _snapshot(pks)
    assert after["saved-after-the-update"][2:6] == (LT, 0.95, 0.98, "earlier")
    for name in NON_FINITE:
        assert _same_floats(after[name]) == _same_floats(saved[name]), name
    assert (
        "[restore_provider_thresholds] service-provider error-rate monitors "
        f"left in the current meaning: {len(NON_FINITE)}"
    ) in capsys.readouterr().out


@pytest.mark.parametrize("value", [INF, -INF, NAN])
def test_non_finite_threshold_has_no_exact_conversion(value):
    assert _module()._converts_exactly(value) is False


def test_conversion_migration_shape():
    module = _module()
    migration = module.Migration
    assert migration.dependencies == [("tracer", "0171_evaltask_failure_reason")]
    [operation] = migration.operations
    assert operation.code is module.convert_provider_thresholds
    assert operation.reverse_code is module.restore_provider_thresholds
    declaration = module.UPDATE_SAFETY
    assert declaration["risk_classes"] == ["data_migration"]
    assert declaration["tables"] == ["postgres:tracer_useralertmonitor"]
    assert declaration["large_volume_rehearsal"] is True
