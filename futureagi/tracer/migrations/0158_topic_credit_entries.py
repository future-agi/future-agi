import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracer", "0157_topics_buildout")]

    operations = [
        migrations.CreateModel(
            name="TopicCreditEntry",
            fields=[
                ("event_id", models.UUIDField(editable=False, primary_key=True, serialize=False)),
                ("occurred_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("credits", models.DecimalField(decimal_places=10, max_digits=22)),
                ("units", models.PositiveIntegerField()),
                ("emitted", models.BooleanField(default=False)),
                ("project", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                              related_name="+", to="tracer.project")),
            ],
            options={
                "db_table": "tracer_topic_credit_entry",
                "indexes": [
                    models.Index(fields=["project", "occurred_at"], name="topic_credit_project_month"),
                ],
            },
        ),
    ]
