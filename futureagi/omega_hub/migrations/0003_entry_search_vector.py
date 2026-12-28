import django.contrib.postgres.indexes
import django.contrib.postgres.search
from django.db import migrations, models

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["not_null", "table_rewrite", "index"],
    "tables": ["postgres:omega_hub_entry"],
    "mitigation": (
        "Adds one stored generated tsvector column, drops the old text index and builds a GIN "
        "index on the column. PostgreSQL fills the column while it rewrites omega_hub_entry, one "
        "row per Hub entry, under ACCESS EXCLUSIVE. The three steps are one transaction, so a run "
        "that fails leaves the table as it was and can be started again. Every read and write of a "
        "Hub entry waits until it ends. Measured: 51 s with 50,033 entries (45 s for the column, "
        "6 s for the index), and 25.6 to 48.6 s with 20,002 entries on busy machines, so one to two "
        "and a half milliseconds for each entry. A Hub with many thousand entries takes the update "
        "in quiet hours. The way back removes the column and builds the old index again; it took "
        "13 to 23 s. No text is changed or lost. The table and its indexes grew from 248 MB to "
        "310 MB with 50,033 entries."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/15895#discussion_r5041505424",
    "large_volume_rehearsal": True,
}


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
