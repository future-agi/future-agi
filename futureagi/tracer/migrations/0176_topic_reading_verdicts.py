# What people say of the Topics readings: right or wrong, one row per person,
# grouping and session (``tracer.services.topics.verdicts``). One new, empty
# table; no existing row or column changes, and reversing it drops the table.
import uuid

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("tracer", "0175_topic_hour_counts"),
    ]

    operations = [
        migrations.CreateModel(
            name="TopicReadingVerdict",
            fields=[
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("lens", models.CharField(max_length=64)),
                (
                    "verdict",
                    models.CharField(
                        choices=[("right", "Right"), ("wrong", "Wrong")], max_length=8
                    ),
                ),
                ("nothing_broke", models.BooleanField(default=False)),
                ("broke_turn", models.PositiveIntegerField(blank=True, null=True)),
                ("read_at", models.DateTimeField()),
                ("at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "actor",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="topic_reading_verdicts",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "fact",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="verdicts",
                        to="tracer.topicsessionfact",
                    ),
                ),
                (
                    "project",
                    models.ForeignKey(
                        db_constraint=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="topic_reading_verdicts",
                        to="tracer.project",
                    ),
                ),
            ],
            options={
                "db_table": "tracer_topic_reading_verdict",
                "ordering": ["-at"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("fact", "lens", "actor"),
                        name="topic_reading_verdict_unique",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("broke_turn__isnull", True), ("nothing_broke", False)
                            ),
                            models.Q(
                                ("broke_turn__isnull", True),
                                ("nothing_broke", True),
                                ("verdict", "wrong"),
                            ),
                            models.Q(
                                ("broke_turn__isnull", False),
                                ("nothing_broke", False),
                                ("verdict", "wrong"),
                            ),
                            _connector="OR",
                        ),
                        name="topic_reading_verdict_place",
                    ),
                ],
            },
        ),
    ]
