# A run's own verdict that grading again replaced is kept in simulate_eval_result,
# next to an ask's answers, under its own origin.
#
# Adds four nullable columns (no backfill, no default to write), two choices
# (no database change) and widens the origin check to one complete row shape
# per origin. An existing ask row has an ask and no replacement id (the column
# is new), so it passes unchanged. Depends on the user model only, no ee app.
#
# Deploying: the new foreign key briefly takes a SHARE ROW EXCLUSIVE lock on
# the user table, which is not busy. The check is dropped and added in one
# transaction; the table is new (0140) and small.
# Rollback: migrate simulate 0157_merge_ready_locks_and_image_world_inspection
# drops the columns after any replaced-verdict rows are deleted (the narrower
# check refuses them).

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0157_merge_ready_locks_and_image_world_inspection"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="simulateevalresult",
            name="replacement_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="simulateevalresult",
            name="replaced_verdict",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="simulateevalresult",
            name="replaced_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="simulateevalresult",
            name="replaced_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="simulateevalresult",
            name="origin",
            field=models.CharField(
                choices=[
                    ("ask", "An ask's answer"),
                    ("replaced_own_score", "The run's own score, replaced"),
                ],
                max_length=32,
            ),
        ),
        migrations.AlterField(
            model_name="simulateevalresult",
            name="state",
            field=models.CharField(
                choices=[
                    ("answered", "Answered"),
                    ("unmeasured", "Unmeasured"),
                    ("not_applicable", "Not applicable"),
                    ("grading_error", "Grading error"),
                    ("infrastructure_error", "Infrastructure error"),
                    ("cancelled", "Cancelled"),
                    ("pending", "Pending"),
                    ("unmapped", "Not mapped"),
                ],
                max_length=32,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="simulateevalresult",
            name="eval_result_origin_names_its_source",
        ),
        migrations.AddConstraint(
            model_name="simulateevalresult",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ask__isnull", False),
                    ("origin", "ask"),
                    ("replacement_id__isnull", True),
                )
                | models.Q(
                    ("ask__isnull", True),
                    ("origin", "replaced_own_score"),
                    ("replaced_at__isnull", False),
                    ("replacement_id__isnull", False),
                ),
                name="eval_result_origin_names_its_source",
            ),
        ),
        migrations.AddConstraint(
            model_name="simulateevalresult",
            constraint=models.UniqueConstraint(
                condition=models.Q(("origin", "replaced_own_score")),
                fields=("replacement_id", "call_execution", "question_key"),
                name="uniq_eval_result_replacement_call_question",
            ),
        ),
    ]
