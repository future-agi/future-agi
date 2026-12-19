# Generated manually — see issue #1585

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0138_merge_0135_promptevalconfig_pinned_version_and_0137"),
    ]

    operations = [
        migrations.AddField(
            model_name="dataset",
            name="status",
            field=models.CharField(
                choices=[
                    ("NotStarted", "Not Started"),
                    ("Queued", "Queued"),
                    ("Running", "Running"),
                    ("Completed", "Completed"),
                    ("Editing", "Editing"),
                    ("Inactive", "Inactive"),
                    ("Failed", "Failed"),
                    ("PartialRun", "Partial Run"),
                    ("ExperimentEvaluation", "Experiment Evaluation"),
                    ("Uploading", "Uploading"),
                    ("PartialExtracted", "Partial Extracted"),
                    ("Processing", "Processing"),
                    ("Deleting", "Deleting"),
                    ("PartialCompleted", "Partial Completed"),
                    ("OptimizationEvaluation", "Optimization Evaluation"),
                    ("Error", "Error"),
                    ("Cancelled", "Cancelled"),
                ],
                db_default="Completed",
                default="Completed",
                max_length=50,
            ),
        ),
        migrations.AddField(
            model_name="dataset",
            name="failure_reason",
            field=models.TextField(blank=True, null=True),
        ),
    ]
