import uuid

import django.core.serializers.json
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        # Only Organization and Workspace are needed from accounts (see 0108).
        ("accounts", "0028_merge_authtoken_scope_and_simulation_agent_key"),
        ("simulate", "0132_merge_readiness_fix_and_locked_version_index"),
    ]

    operations = [
        migrations.AddField(
            model_name="evidenceimport",
            name="goal",
            field=models.CharField(
                choices=[
                    ("reproduce", "Reproduce the failure"),
                    ("preserve", "Keep a success as a regression"),
                    ("variants", "Make variations"),
                ],
                db_default="reproduce",
                default="reproduce",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="starting_data",
            field=models.CharField(
                choices=[
                    ("synthetic", "Make it up"),
                    ("conversation", "Conversation only"),
                    ("blocked", "Keep blocked"),
                ],
                db_default="synthetic",
                default="synthetic",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="suite",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=120
            ),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="tags",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="selection",
            field=models.JSONField(
                blank=True,
                encoder=django.core.serializers.json.DjangoJSONEncoder,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="drafting_stopped_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="drafting_stopped_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("user", "Stop pressed"),
                    ("usage_limit", "Usage limit reached"),
                ],
                max_length=16,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimport",
            name="drafting_batches_done",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AlterField(
            model_name="evidenceimportcase",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending review"),
                    ("queued", "Queued"),
                    ("rejected", "Rejected"),
                    ("merged", "Merged"),
                    ("unavailable", "Unavailable"),
                    ("drafted", "Drafted"),
                    ("blocked", "Blocked"),
                    ("added", "Added to the suite"),
                    ("discarded", "Discarded"),
                    ("duplicate", "Already imported"),
                ],
                default="pending",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="variant",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="variant_of",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="variants",
                to="simulate.evidenceimportcase",
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="merged_into",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="merged",
                to="simulate.evidenceimportcase",
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="source_ref",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=255
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="shows",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", "Not said"),
                    ("failure", "Failure"),
                    ("success", "Success"),
                    ("partial", "Partial evidence"),
                ],
                db_default="",
                default="",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="reason_code",
            field=models.CharField(
                blank=True,
                choices=[
                    ("", "None"),
                    ("no_starting_state", "No starting state"),
                    ("not_drafted", "Not drafted"),
                    ("builder_changed_environment", "Builder changed the environment"),
                    ("drafting_failed", "Drafting failed"),
                    ("timed_out", "Timed out"),
                    ("unreadable_draft", "Unreadable draft"),
                    ("no_version", "No version"),
                ],
                db_default="",
                default="",
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="parts",
            # A case made before batches read its source when its import was
            # created: existing rows get {} ("read"); the next step drops the
            # default, so a new case starts null ("read when its batch drafts").
            field=models.JSONField(blank=True, null=True, default={}),
        ),
        migrations.AlterField(
            model_name="evidenceimportcase",
            name="parts",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="evidenceimportcase",
            name="draft_notes",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.RemoveConstraint(
            model_name="evidenceimportcase",
            name="uniq_evidence_import_case_source",
        ),
        migrations.AddConstraint(
            model_name="evidenceimportcase",
            constraint=models.UniqueConstraint(
                fields=("evidence_import", "source_id", "variant"),
                name="uniq_evidence_import_case_source_variant",
            ),
        ),
        migrations.CreateModel(
            name="HarnessScenarioLabel",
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
                ("scenario_key", models.CharField(max_length=255)),
                (
                    "suite",
                    models.CharField(blank=True, default="", max_length=120),
                ),
                ("tags", models.JSONField(blank=True, default=list)),
                (
                    "environment",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="scenario_labels",
                        to="simulate.hostedharnessjob",
                    ),
                ),
                (
                    "organization",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="accounts.organization",
                    ),
                ),
                (
                    "workspace",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="accounts.workspace",
                    ),
                ),
            ],
            options={
                "db_table": "simulate_harness_scenario_label",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("environment", "scenario_key"),
                        name="uniq_harness_scenario_label",
                    )
                ],
            },
        ),
        # An import holds many jobs, one open at a time: Run Epoch asked again after
        # a job ended makes another.
        migrations.AlterField(
            model_name="agentfixissuejob",
            name="evidence_import",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="issue_jobs",
                to="simulate.evidenceimport",
            ),
        ),
    ]
