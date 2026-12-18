# The Topics reads of a window's facts (the list's totals, a topic page's
# numbers, the units in scope) read only these columns: covering them lets
# those reads use the index alone instead of the fact rows.

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracer", "0168_savedviewtaborder_revision_db_default")]

    operations = [
        migrations.AddIndex(
            model_name="topicsessionfact",
            index=models.Index(
                fields=["project", "started_at"],
                include=[
                    "id",
                    "unit",
                    "user_id",
                    "outcome",
                    "feeling",
                    "sentiment",
                    "no_tool",
                    "silent_failure",
                    "failure_present",
                    "reading_mode",
                    "metrics",
                    "signals",
                ],
                condition=models.Q(deleted=False),
                name="topic_fact_window_cover_idx",
            ),
        ),
    ]
