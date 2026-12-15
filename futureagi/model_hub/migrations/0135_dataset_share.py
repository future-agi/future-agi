from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("model_hub", "0134_provider_key_auth_email_claim")]

    operations = [
        migrations.CreateModel(
            name="DatasetAccessRecord",
            fields=[
                (
                    "dataset",
                    models.OneToOneField(
                        to="model_hub.dataset",
                        primary_key=True,
                        serialize=False,
                        on_delete=models.CASCADE,
                        related_name="access_record",
                    ),
                ),
                (
                    "workspace_level",
                    models.CharField(
                        max_length=20,
                        default="edit_run",
                    ),
                ),
                ("grants", models.JSONField(default=list)),
                ("requests", models.JSONField(default=list)),
            ],
        ),
        migrations.CreateModel(
            name="WorkspaceSharingPolicy",
            fields=[
                (
                    "workspace",
                    models.OneToOneField(
                        to="accounts.workspace",
                        primary_key=True,
                        serialize=False,
                        on_delete=models.CASCADE,
                        related_name="sharing_policy",
                    ),
                ),
                ("public_links", models.BooleanField(default=False)),
                ("max_days", models.PositiveSmallIntegerField(default=30)),
                ("updated_by", models.JSONField(null=True, default=None)),
                ("updated_at", models.DateTimeField(null=True, default=None)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(max_days__gte=1, max_days__lte=30),
                        name="workspace_sharing_max_days_range",
                    )
                ]
            },
        ),
        migrations.CreateModel(
            name="DatasetPublicLink",
            fields=[
                ("link_id", models.UUIDField(primary_key=True, serialize=False)),
                (
                    "dataset",
                    models.ForeignKey(
                        to="model_hub.dataset",
                        on_delete=models.CASCADE,
                    ),
                ),
                ("payload", models.JSONField(default=dict)),
            ],
        ),
    ]
