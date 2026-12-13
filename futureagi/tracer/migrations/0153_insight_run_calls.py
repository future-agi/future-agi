# A report over the calls of one simulation run: a nullable key to the run on
# InsightConfig and InsightRun, the "calls" unit, and on each table one check
# that the unit is calls exactly when the run is named.
#
# Depends on tracer and simulate only, no ee app. The key deletes with its run.
#
# Deploying: each key briefly takes a SHARE ROW EXCLUSIVE lock on its parent,
# simulate_test_execution, a busy table. Its lock waits behind long
# transactions and writes queue behind it: run with a short lock_timeout and
# retry, or off-peak. The new check scans the two small Insights tables once;
# every existing row has no run and a unit other than calls, so it holds.
# Rollback: migrate tracer 0152 drops the constraints, the keys and the choice.

import django.db.models.deletion
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["constraint"],
    "tables": [
        "postgres:simulate_test_execution",
        "postgres:tracer_insight_config",
        "postgres:tracer_insight_run",
    ],
    "mitigation": (
        "Each of the two new foreign keys takes SHARE ROW EXCLUSIVE on "
        "simulate_test_execution, blocking its writes until the migration commits. "
        "Both columns are new and empty, so checking each key is quick; the risk is "
        "the lock waiting behind a long transaction while writes pile up behind it. "
        "Deploy with SET lock_timeout = '5s' and retry on timeout, or run it "
        "off-peak. Rolling back to tracer 0152 drops both keys and both checks."
    ),
    "reviewer": "khushalsonawat",
    "review": "https://github.com/future-agi/future-agi/pull/5752#discussion_r4905256422",
    "large_volume_rehearsal": True,
}

UNITS = [
    ("traces", "Traces"),
    ("sessions", "Sessions"),
    ("users", "Users"),
    ("calls", "Calls"),
]


def _check(name):
    return models.CheckConstraint(
        condition=(
            models.Q(("test_execution__isnull", False), ("unit", "calls"))
            | models.Q(
                models.Q(("unit", "calls"), _negated=True),
                ("test_execution__isnull", True),
            )
        ),
        name=name,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0140_simulate_ask_and_eval_result"),
        ("tracer", "0152_traceinvestigationfinding_omega_rca"),
    ]

    operations = [
        migrations.AddField(
            model_name="insightconfig",
            name="test_execution",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="insight_configs",
                to="simulate.testexecution",
            ),
        ),
        migrations.AddField(
            model_name="insightrun",
            name="test_execution",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="insight_runs",
                to="simulate.testexecution",
            ),
        ),
        migrations.AlterField(
            model_name="insightconfig",
            name="unit",
            field=models.CharField(choices=UNITS, max_length=16),
        ),
        migrations.AlterField(
            model_name="insightrun",
            name="unit",
            field=models.CharField(choices=UNITS, max_length=16),
        ),
        migrations.AddConstraint(
            model_name="insightconfig",
            constraint=_check("insight_config_calls_iff_run"),
        ),
        migrations.AddConstraint(
            model_name="insightrun",
            constraint=_check("insight_run_calls_iff_run"),
        ),
    ]
