from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0154_project_otlp_forwarding"),
    ]

    operations = [
        migrations.AlterField(
            model_name="savedview",
            name="tab_type",
            field=models.CharField(
                choices=[
                    ("traces", "Traces"),
                    ("spans", "Spans"),
                    ("voice", "Voice"),
                    ("imagine", "Imagine"),
                    ("users", "Users"),
                    ("user_detail", "User Detail"),
                    ("sessions", "Sessions"),
                    ("trace_drawer", "Trace drawer"),
                ],
                max_length=20,
            ),
        ),
    ]
