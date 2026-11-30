from django.db import migrations, models


def mark_production_datasets(apps, schema_editor):
    """A dataset someone imported as production evidence is production traffic.
    One query: the tag now lives on the dataset, not on each import of it."""
    Dataset = apps.get_model("model_hub", "Dataset")
    EvidenceImport = apps.get_model("simulate", "EvidenceImport")
    Dataset.objects.filter(
        id__in=EvidenceImport.objects.filter(
            source_kind="dataset", declared_production=True
        ).values("dataset_id")
    ).update(is_production=True)


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0129_skill_usage_sdk_language"),
        # The first migration where an evidence import reads a dataset.
        ("simulate", "0110_evidence_import_dataset"),
    ]

    operations = [
        migrations.AddField(
            model_name="dataset",
            name="is_production",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.RunPython(mark_production_datasets, migrations.RunPython.noop),
    ]
