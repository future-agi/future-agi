from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0182_import_image_slot_claim"),
    ]

    operations = [
        migrations.RenameField(
            model_name="importimageslotclaim",
            old_name="object_key",
            new_name="object_prefix",
        ),
        migrations.AddField(
            model_name="importimageslotclaim",
            name="stored_key",
            field=models.TextField(null=True),
        ),
    ]
