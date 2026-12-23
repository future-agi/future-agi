import django.contrib.postgres.indexes
import django.contrib.postgres.search
from django.db import migrations, models


class Migration(migrations.Migration):
    """The text vector of an entry becomes a stored column, so a search no longer builds it for every
    match. The database fills it while it adds the column, which rewrites `omega_hub_entry` (one row
    per Hub entry) under a lock: one to two and a half milliseconds for each entry. Until it ends, every
    read and write of an entry waits, so a Hub with many thousand entries takes it in quiet hours."""

    dependencies = [("omega_hub", "0002_repair_pre_squash_schema")]

    operations = [
        migrations.AddField(
            model_name="entry",
            name="search_vector",
            field=models.GeneratedField(
                db_persist=True,
                expression=django.contrib.postgres.search.SearchVector(
                    "search_text", config="english"
                ),
                output_field=django.contrib.postgres.search.SearchVectorField(),
            ),
        ),
        migrations.RemoveIndex(model_name="entry", name="omega_hub_entry_fts"),
        migrations.AddIndex(
            model_name="entry",
            index=django.contrib.postgres.indexes.GinIndex(
                fields=["search_vector"], name="omega_hub_entry_search_idx"
            ),
        ),
    ]
