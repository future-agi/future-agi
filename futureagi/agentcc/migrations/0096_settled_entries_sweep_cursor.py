from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0095_settled_entries_publication_watermark_and_quarantine"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentccsettledentriesfeed",
            name="swept_through_created_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccsettledentriesfeed",
            name="swept_through_entry_id",
            field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="agentccsettledentriesfeed",
            name="last_swept_at",
            field=models.DateTimeField(blank=True, db_index=True, null=True),
        ),
    ]
