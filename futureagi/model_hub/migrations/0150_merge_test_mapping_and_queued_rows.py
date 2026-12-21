from django.db import migrations


class Migration(migrations.Migration):
    """Join the two 0149 leaves that landed in parallel, so model_hub ends in one migration."""

    dependencies = [
        ("model_hub", "0149_evaltemplateversion_test_mapping"),
        ("model_hub", "0149_runprompter_queued_row_ids"),
    ]

    operations = []
