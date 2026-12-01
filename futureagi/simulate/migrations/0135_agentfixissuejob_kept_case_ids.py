from django.db import migrations, models


class Migration(migrations.Migration):
    """The cases a Run Epoch kept, so Run Epoch again on the same import re-runs them.

    Jobs from before this keep an empty list: their import's next Run Epoch needs
    new drafts, as before. The database default lets a build from before this
    migration insert jobs during a rollout.
    """

    dependencies = [
        ("simulate", "0133_evidence_import_batches_and_review"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentfixissuejob",
            name="kept_case_ids",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
    ]
