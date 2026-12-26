from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracer", "0158_topic_credit_entries")]

    operations = [
        migrations.AddIndex(
            model_name="topicsessionfact",
            index=models.Index(
                fields=["project", "-read_at"], condition=models.Q(deleted=False),
                name="topic_latest_read_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="topicassignment",
            index=models.Index(
                fields=["project", "lens", "started_at"], condition=models.Q(deleted=False),
                name="topic_asg_window_idx",
            ),
        ),
    ]
