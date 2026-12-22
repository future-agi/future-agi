"""Saved service-provider error-rate monitors keep alerting exactly as before.

``service_provider_error_rates`` now measures what its name and the alert pages
say: the share of providers that had at least one ERROR span in the window.
Until this change the query measured the share that had none. Over the same
providers the new value is 1 - the old value, exactly.

Which meaning a row's numbers are in is ``threshold_rule`` (added in 0155):
"earlier" rows were saved before the threshold update and are read on the share
with no errors (``tracer.utils.monitor.counts_error_free_providers``); "current"
rows are read on the share with errors, which is how the alert pages have
described them since 0155.

For each static monitor on that metric marked "earlier", this flips the
operator, replaces each threshold ``v`` with ``1 - v`` and marks the row
"current": ``greater_than v`` becomes ``less_than 1 - v`` and ``less_than v``
becomes ``greater_than 1 - v``, critical and warning alike, so the row fires on
exactly the windows it fired on before. ``1 - v`` is computed on the decimal
digits the number was saved with (0.95 -> 0.05, never 0.050000000000000044), so
converting back gives the saved number exactly.

Every case on that metric:

- Boundaries. ``greater_than 0`` becomes ``less_than 1``; ``less_than 1``
  becomes ``greater_than 0``; ``greater_than 1`` and ``less_than 0`` never fire
  and become ``less_than 0`` and ``greater_than 1``, which never fire either.
- Other operators. ``ComparisonOperatorChoices`` has only greater_than and
  less_than. A row with any other operator never fires (``_compare`` returns
  False) and is left as it is.
- A null warning (or critical) stays null.
- A threshold outside 0..1, one whose 1 - v does not convert back to the saved
  number, or one with more than six decimal places (close to a share like 1/7,
  rounding could make the flipped comparison differ) has no exact conversion.
  Such a row is left exactly as saved, marked "earlier", and is read on the
  share with no errors, so it alerts exactly as before.
- An infinite or not-a-number threshold (PostgreSQL float columns hold
  'Infinity' and 'NaN') has no decimal digits to flip, so it has no exact
  conversion either and is left as saved, marked "earlier".
- percentage_change and anomaly_detection rows are not converted: their bands
  depend on live history, so no stored number converts them. They stay
  "earlier" and are read on the share with no errors, as before.
- Soft-deleted rows are converted too, so a restored monitor alerts as before.
- Rows already marked "current" (saved since 0155) are not touched. Their
  numbers were entered against pages that described the share with errors, so
  they are now read in that meaning. The migration prints how many there are,
  as a count only, so an operator can review them.

When static greater_than or less_than rows have no exact conversion, it prints
how many it left as saved, as one line with the count only.

A converted row is "current", so running this again finds nothing to convert.
A row that a server still on the previous release saves while the update rolls
out gets the database default "earlier" and is read in the old meaning, which
is how it was saved.

Reverse: every static row on that metric marked "current" goes back to the old
meaning and "earlier". A converted row gets its saved operator and numbers back
exactly; a row saved after the update is converted into the old meaning for the
previous release to read. A row with no exact conversion is left as it is,
marked "current", and the reverse prints how many.

Not covered: a threshold edit saved through a server still on the previous
release, after this runs and before the rollout ends, writes old-meaning
numbers onto a converted row; its owner has to save the threshold again. An
alert worker still on the previous release reads a converted row's numbers on
the share with no errors until it is replaced, so a converted monitor can alert
wrongly for the minutes between this migration and the new workers.
"""

import math
from decimal import Decimal

from django.db import migrations, transaction

# The reviewer's GitHub login and the pull-request review-comment URL are
# filled in by the reviewer. scripts/check_update_safety.py refuses this file
# until both are real.
UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:tracer_useralertmonitor"],
    "mitigation": (
        "Touches only static service-provider error-rate monitors marked "
        "'earlier' in tracer_useralertmonitor (one row per user-defined alert; "
        "not a registered high-volume table). Inside the migration's transaction "
        "it locks those rows with SELECT FOR UPDATE, reads them in chunks of 500 "
        "and rewrites operator, critical, warning and threshold_rule with "
        "bulk_update in batches of 500. No schema change and no other table. A "
        "re-run finds nothing, since converted rows are 'current'; the reverse "
        "restores the saved operator and numbers exactly. Rehearse forward and "
        "reverse in the real upgrade/restore run."
    ),
    "reviewer": "",
    "review": "",
    "large_volume_rehearsal": True,
}

PROVIDER_ERROR_RATES = "service_provider_error_rates"
STATIC = "static"
EARLIER = "earlier"
CURRENT = "current"
FLIPPED = {"greater_than": "less_than", "less_than": "greater_than"}
THRESHOLDS = ("critical_threshold_value", "warning_threshold_value")
BATCH_SIZE = 500

# With at most six decimal places a threshold v is never closer to a provider
# share a/n than 1 / (n * 10**6), far wider than float rounding, so a/n op v and
# (n - a)/n flipped-op (1 - v) always agree.
MAX_DECIMAL_PLACES = 6


def _complement(value: float) -> float:
    """1 - value, on the decimal digits the value was saved with."""
    return float(Decimal(1) - Decimal(repr(value)))


def _converts_exactly(value: float | None) -> bool:
    """A share's threshold that flips exactly: in 0..1, at most six decimal
    places, and whose complement converts back to it."""
    if value is None:
        return True
    # Infinity and NaN have no decimal digits to flip, so they never convert.
    if not math.isfinite(value):
        return False
    places = -Decimal(repr(value)).normalize().as_tuple().exponent
    return (
        0 <= value <= 1
        and places <= MAX_DECIMAL_PLACES
        and _complement(_complement(value)) == value
    )


def _convert(apps, schema_editor, from_rule: str, to_rule: str) -> int:
    """Converts the static rows marked ``from_rule`` and returns how many of
    them it left as they were, having no exact conversion."""
    UserAlertMonitor = apps.get_model("tracer", "UserAlertMonitor")
    alias = schema_editor.connection.alias
    # The base manager hides no rows: soft-deleted monitors are converted too.
    monitors = UserAlertMonitor._base_manager.using(alias)
    left = 0
    with transaction.atomic(using=alias):
        rows = (
            monitors.select_for_update()
            .filter(
                metric_type=PROVIDER_ERROR_RATES,
                threshold_type=STATIC,
                threshold_rule=from_rule,
                threshold_operator__in=tuple(FLIPPED),
            )
            .order_by("pk")
        )
        changed = []
        for row in rows.iterator(chunk_size=BATCH_SIZE):
            values = [getattr(row, name) for name in THRESHOLDS]
            if not all(_converts_exactly(value) for value in values):
                left += 1
                continue
            row.threshold_operator = FLIPPED[row.threshold_operator]
            for name, value in zip(THRESHOLDS, values, strict=True):
                setattr(row, name, None if value is None else _complement(value))
            row.threshold_rule = to_rule
            changed.append(row)
            if len(changed) >= BATCH_SIZE:
                monitors.bulk_update(
                    changed, ["threshold_operator", *THRESHOLDS, "threshold_rule"]
                )
                changed = []
        if changed:
            monitors.bulk_update(
                changed, ["threshold_operator", *THRESHOLDS, "threshold_rule"]
            )
    return left


def convert_provider_thresholds(apps, schema_editor) -> None:
    """Old-meaning static rows to the share with errors, marked current."""
    UserAlertMonitor = apps.get_model("tracer", "UserAlertMonitor")
    alias = schema_editor.connection.alias
    # Counted before converting: rows saved since 0155 that now read the share
    # with errors, as their pages described them.
    already_current = (
        UserAlertMonitor._base_manager.using(alias)
        .filter(metric_type=PROVIDER_ERROR_RATES, threshold_rule=CURRENT)
        .count()
    )
    left = _convert(apps, schema_editor, EARLIER, CURRENT)
    if left:
        print(
            "[convert_provider_thresholds] service-provider error-rate monitors "
            f"left unconverted: {left} (they alert as before)"
        )
    if already_current:
        print(
            "[convert_provider_thresholds] service-provider error-rate monitors "
            f"already current, now read on the share with errors: {already_current}"
        )


def restore_provider_thresholds(apps, schema_editor) -> None:
    """Current static rows back to the share with no errors, marked earlier."""
    left = _convert(apps, schema_editor, CURRENT, EARLIER)
    if left:
        print(
            "[restore_provider_thresholds] service-provider error-rate monitors "
            f"left in the current meaning: {left}"
        )


class Migration(migrations.Migration):
    dependencies = [("tracer", "0171_evaltask_failure_reason")]

    operations = [
        migrations.RunPython(convert_provider_thresholds, restore_provider_thresholds),
    ]
