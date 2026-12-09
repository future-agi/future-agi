"""Bind trace share links to their issuing project and count bearer rotations.

``trace_project_id`` is backfilled only where Postgres establishes the project:
exactly one project of the link's organization holds a trace row with that id
(soft-deleted rows included). Anything else, notably collector traces that only
ClickHouse holds, stays NULL, and the resolver fails closed for such links
instead of reselecting a project. Rollback drops both columns.
"""

import uuid

from django.db import migrations, models


def backfill_trace_project(apps, schema_editor):
    SharedLink = apps.get_model("tracer", "SharedLink")
    Trace = apps.get_model("tracer", "Trace")
    alias = schema_editor.connection.alias
    # Include inactive and soft-deleted links, outside tenant manager filtering.
    links = SharedLink._base_manager.using(alias)
    traces = Trace._base_manager.using(alias)
    pending = links.filter(resource_type="trace", trace_project_id__isnull=True)
    for link in pending.iterator(chunk_size=1000):
        try:
            trace_id = uuid.UUID(str(link.resource_id))
        except (TypeError, ValueError):
            continue
        project_ids = set(
            traces.filter(
                id=trace_id, project__organization_id=link.organization_id
            ).values_list("project_id", flat=True)[:2]
        )
        if len(project_ids) == 1:
            links.filter(pk=link.pk).update(trace_project_id=project_ids.pop())


class Migration(migrations.Migration):
    dependencies = [("tracer", "0144_trace_share_token_hash")]

    operations = [
        migrations.AddField(
            model_name="sharedlink",
            name="token_revision",
            field=models.PositiveIntegerField(default=1, editable=False),
        ),
        migrations.AddField(
            model_name="sharedlink",
            name="trace_project_id",
            field=models.UUIDField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(backfill_trace_project, migrations.RunPython.noop),
    ]
