from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tracer", "0176_topic_reading_verdicts")]

    operations = [
        migrations.AddField(
            model_name="savedsqlquery",
            name="dialect",
            field=models.CharField(
                choices=[("sql", "SQL"), ("atql", "ATQL")],
                db_index=True,
                default="sql",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="sqlexecution",
            name="dialect",
            field=models.CharField(
                choices=[("sql", "SQL"), ("atql", "ATQL")],
                db_index=True,
                default="sql",
                max_length=16,
            ),
        ),
    ]
