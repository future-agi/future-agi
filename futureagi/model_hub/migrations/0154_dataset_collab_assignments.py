import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0153_dataset_collab_comments")]

    operations = [
        migrations.CreateModel(
            name="DatasetCollabAssignment",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        primary_key=True,
                        default=uuid.uuid4,
                        editable=False,
                        serialize=False,
                    ),
                ),
                ("example_id", models.UUIDField(null=True, blank=True)),
                ("assignee", models.JSONField()),
                ("assigned_by", models.JSONField()),
                ("note", models.TextField(blank=True, default="")),
                ("due_at", models.DateTimeField(null=True, blank=True)),
                (
                    "status",
                    models.CharField(
                        max_length=4,
                        choices=[("open", "Open"), ("done", "Done")],
                        default="open",
                    ),
                ),
                ("batch_id", models.CharField(max_length=41)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("done_at", models.DateTimeField(null=True, blank=True)),
                ("done_by", models.JSONField(null=True, blank=True)),
                (
                    "dataset",
                    models.ForeignKey(
                        to="model_hub.dataset",
                        on_delete=models.CASCADE,
                    ),
                ),
                (
                    "row",
                    models.ForeignKey(
                        to="model_hub.row",
                        on_delete=models.CASCADE,
                        null=True,
                        blank=True,
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        to="model_hub.experimentrun",
                        on_delete=models.CASCADE,
                        null=True,
                        blank=True,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=(
                            models.Q(
                                run__isnull=True,
                                example_id__isnull=True,
                                row__isnull=False,
                            )
                            | models.Q(run__isnull=False, example_id__isnull=False)
                        ),
                        name="assignment_identity_matches_scope",
                    ),
                    models.UniqueConstraint(
                        fields=["dataset", "row"],
                        condition=models.Q(status="open", run__isnull=True),
                        name="unique_open_dataset_assignment",
                    ),
                    models.UniqueConstraint(
                        fields=["dataset", "example_id", "run"],
                        condition=models.Q(status="open", run__isnull=False),
                        name="unique_open_run_assignment",
                    ),
                ],
            },
        ),
    ]
