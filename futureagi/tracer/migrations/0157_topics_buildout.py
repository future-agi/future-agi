from django.db import migrations


# The Topics buildout (new settings, topic and review-item columns, the Topic
# facts tables, and choice-only changes to topic edits, alert monitors and
# change markers) runs in 0156_topics_models, right after it creates the
# tables it changes, so no later migration alters a table this branch created
# (deploy/update/UPDATE_SAFETY.md). This migration keeps its place in the
# graph and does nothing.


class Migration(migrations.Migration):
    dependencies = [
        ("tracer", "0156_topics_models"),
    ]

    operations = []
