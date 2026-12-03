import uuid

import django.db.models.deletion
from django.db import migrations, models

UPDATE_SCOPE = (
    "postgres:simulate_test_execution",
    "postgres:tracer_trace_error_group",
)


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0140_simulate_ask_and_eval_result"),
        ("tracer", "0135_eval_put_back"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="evidenceimport",
            name="evidence_import_source_by_kind",
        ),
        migrations.RemoveConstraint(
            model_name="harnessenvironmentversion",
            name="uniq_harness_env_version_hash",
        ),
        migrations.RemoveConstraint(
            model_name="harnesssuiteversion",
            name="uniq_harness_suite_version_hash",
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="check_environment_version",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="simulate.harnessenvironmentversion",
            ),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="check_suite_version",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="simulate.harnesssuiteversion",
            ),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="reproduce_trials",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.AlterField(
            model_name="evidenceimport",
            name="source_kind",
            field=models.CharField(
                choices=[
                    ("session", "Session"),
                    ("call", "Call"),
                    ("trace", "Trace"),
                    ("transcript", "Transcript"),
                    ("dataset", "Dataset rows"),
                    ("error_feed", "Error Feed issue"),
                    ("failing_case", "Failing case"),
                ],
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="reproduction",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="source_issue",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="tracer.traceerrorgroup",
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="source_run",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to="simulate.testexecution",
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="source_scenario_key",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=255
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="source_unit",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=16
            ),
        ),
        migrations.AlterField(
            model_name="evidenceimportcase",
            name="source_id",
            field=models.CharField(max_length=320),
        ),
        migrations.AddField(
            model_name="harnessenvironmentversion",
            name="evidence_import",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="simulate.evidenceimport",
            ),
        ),
        migrations.AlterField(
            model_name="harnessenvironmentversion",
            name="origin",
            field=models.CharField(
                choices=[
                    ("authoring", "Authoring"),
                    ("nudge", "Nudge"),
                    ("manual", "Manual"),
                    ("chat", "Chat"),
                    ("backfill", "Backfill"),
                    ("extend", "Extend"),
                    ("fix", "Fix"),
                    ("evidence_check", "Evidence check"),
                    ("release", "Release"),
                ],
                max_length=24,
            ),
        ),
        migrations.AddField(
            model_name="harnesssuiteversion",
            name="evidence_import",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="simulate.evidenceimport",
            ),
        ),
        migrations.AlterField(
            model_name="harnesssuiteversion",
            name="origin",
            field=models.CharField(
                choices=[
                    ("authoring", "Authoring"),
                    ("nudge", "Nudge"),
                    ("manual", "Manual"),
                    ("chat", "Chat"),
                    ("backfill", "Backfill"),
                    ("extend", "Extend"),
                    ("fix", "Fix"),
                    ("evidence_check", "Evidence check"),
                    ("release", "Release"),
                ],
                max_length=24,
            ),
        ),
        migrations.CreateModel(
            name="EvidenceReproduceRun",
            fields=[
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("deleted", models.BooleanField(db_index=True, default=False)),
                ("deleted_at", models.DateTimeField(blank=True, null=True)),
                (
                    "id",
                    models.UUIDField(
                        default=uuid.uuid4,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "chunk_index",
                    models.PositiveSmallIntegerField(db_default=0, default=0),
                ),
                ("case_ids", models.JSONField(blank=True, db_default=[], default=list)),
                (
                    "evidence_import",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="reproduce_runs",
                        to="simulate.evidenceimport",
                    ),
                ),
                (
                    "run",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="evidence_reproducing",
                        to="simulate.hostedharnessjob",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_evidence_reproduce_run",
                "ordering": ("chunk_index", "created_at"),
            },
        ),
        migrations.AddConstraint(
            model_name="evidenceimport",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("dataset__isnull", True),
                        ("project__isnull", True),
                        ("source_kind__in", ("transcript", "failing_case")),
                    ),
                    models.Q(
                        ("dataset__isnull", False),
                        ("project__isnull", True),
                        ("source_kind", "dataset"),
                    ),
                    models.Q(
                        models.Q(
                            (
                                "source_kind__in",
                                ("transcript", "dataset", "failing_case"),
                            ),
                            _negated=True,
                        ),
                        ("dataset__isnull", True),
                        ("project__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="evidence_import_source_by_kind",
            ),
        ),
        migrations.AddConstraint(
            model_name="harnessenvironmentversion",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("deleted", False),
                    ("evidence_import__isnull", True),
                    ("status", "active"),
                ),
                fields=("job", "hash", "hash_kind"),
                name="uniq_harness_env_version_hash",
            ),
        ),
        migrations.AddConstraint(
            model_name="harnesssuiteversion",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("deleted", False),
                    ("evidence_import__isnull", True),
                    ("status", "active"),
                ),
                fields=("job", "hash", "hash_kind"),
                name="uniq_harness_suite_version_hash",
            ),
        ),
    ]
