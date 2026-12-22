# The Topics list's distinct users read a window's units, their facts' users
# and their topics: these narrow covering indexes let that read (and the
# other window reads of a lens's assignments) read the indexes alone. Built
# concurrently, so neither table's reads or writes wait.

from django.contrib.postgres.operations import AddIndexConcurrently
from django.db import migrations, models


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("tracer", "0171_topic_fact_window_cover_idx")]

    operations = [
        AddIndexConcurrently(
            model_name="topicsessionfact",
            index=models.Index(
                fields=["project", "started_at"],
                include=["id", "user_id"],
                condition=models.Q(deleted=False),
                name="topic_fact_window_users_idx",
            ),
        ),
        AddIndexConcurrently(
            model_name="topicassignment",
            index=models.Index(
                fields=["project", "lens", "started_at"],
                include=["fact", "topic", "sub_topic"],
                condition=models.Q(deleted=False),
                name="topic_asg_window_cover_idx",
            ),
        ),
    ]
