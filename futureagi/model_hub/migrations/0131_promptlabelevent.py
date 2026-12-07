"""Create the prompt label event table. New table only; no existing rows change."""

import uuid

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0130_evaltemplateversion_choices_multi_choice"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="PromptLabelEvent",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("action", models.CharField(choices=[("add", "Add"), ("move", "Move"), ("remove", "Remove")], max_length=10)),
                ("at", models.DateTimeField(default=django.utils.timezone.now)),
                ("actor_kind", models.CharField(choices=[("user", "User"), ("system_key", "System API key")], default="user", max_length=20)),
                ("actor", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="prompt_label_events", to=settings.AUTH_USER_MODEL)),
                ("label", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="events", to="model_hub.promptlabel")),
                ("moved_from", models.ForeignKey(blank=True, db_constraint=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="model_hub.promptversion")),
                ("version", models.ForeignKey(db_constraint=False, on_delete=django.db.models.deletion.CASCADE, related_name="label_events", to="model_hub.promptversion")),
            ],
            options={"indexes": [models.Index(fields=["version", "at"], name="prompt_label_event_ver_at_idx")]},
        ),
    ]
