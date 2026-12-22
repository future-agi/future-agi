"""Add Platform provider choice to HarnessCorpusSource for hosted synthetic corpora.

Update safety:
- Choices-only AlterField on existing CharField(max_length=16); zero DDL table rewrite.
- Strictly linear child of 0213_simulation_run_share_link.
"""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("simulate", "0213_simulation_run_share_link"),
    ]

    operations = [
        migrations.AlterField(
            model_name="harnesscorpussource",
            name="provider",
            field=models.CharField(
                choices=[
                    ("s3", "Amazon S3"),
                    ("gcs", "Google Cloud Storage"),
                    ("minio", "MinIO / S3-compatible"),
                    ("hf", "Hugging Face"),
                    ("platform", "Platform"),
                ],
                max_length=16,
            ),
        ),
    ]
