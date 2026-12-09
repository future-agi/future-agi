import uuid

from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0163_dataset_share"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="DatasetImportSource",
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
                (
                    "dataset",
                    models.ForeignKey(to="model_hub.dataset", on_delete=models.CASCADE),
                ),
                ("name", models.CharField(max_length=200)),
                ("config", models.JSONField()),
                ("window", models.CharField(max_length=8, default="7d")),
                ("on_refresh", models.CharField(max_length=16, default="append")),
                ("paused", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
        ),
        migrations.CreateModel(
            name="DatasetImportJob",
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
                (
                    "dataset",
                    models.ForeignKey(to="model_hub.dataset", on_delete=models.CASCADE),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        to="accounts.workspace", on_delete=models.CASCADE
                    ),
                ),
                (
                    "user",
                    models.ForeignKey(
                        to=settings.AUTH_USER_MODEL, on_delete=models.CASCADE
                    ),
                ),
                (
                    "source",
                    models.ForeignKey(
                        to="model_hub.datasetimportsource",
                        null=True,
                        on_delete=models.SET_NULL,
                    ),
                ),
                ("state", models.CharField(max_length=16, default="preview")),
                ("config", models.JSONField()),
                ("snapshot", models.JSONField(default=list)),
                ("items", models.JSONField(default=list)),
                ("idempotency_key", models.UUIDField(null=True)),
                ("fingerprint", models.CharField(max_length=64, default="")),
                ("total", models.PositiveIntegerField(default=0)),
                ("done", models.PositiveIntegerField(default=0)),
                ("result", models.JSONField(null=True)),
                ("error", models.CharField(max_length=200, null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=["dataset", "idempotency_key"],
                        name="dataset_import_request_unique",
                    )
                ]
            },
        ),
    ]
