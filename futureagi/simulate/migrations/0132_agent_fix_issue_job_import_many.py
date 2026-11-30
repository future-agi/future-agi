import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0131_evidence_import_batches_and_review"),
    ]

    operations = [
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
