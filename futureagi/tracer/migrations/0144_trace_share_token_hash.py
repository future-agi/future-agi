"""Store trace bearers as hashes without changing existing URLs on upgrade.

Rollback restores the legacy schema, not the original trace secrets: hashes
cannot be reversed. It deliberately invalidates all original trace URLs by
revoking every trace link (including inactive and soft-deleted rows) and assigning
fresh unique legacy tokens before restoring the token column's NOT NULL rule.
The hash-only constraint is removed first by Django's reverse operation order.
Revocation uses is_active so it survives removal of revoked_at; re-applying this
migration cannot reactivate these links. Non-trace rows are left unchanged.
Owners must explicitly issue new trace shares after rollback.
"""

import hashlib
import secrets

from django.db import migrations, models

import tracer.models.shared_link


def hash_existing_trace_tokens(apps, schema_editor):
    SharedLink = apps.get_model("tracer", "SharedLink")
    # Include inactive and soft-deleted links, outside tenant manager filtering.
    links = SharedLink._base_manager.using(schema_editor.connection.alias)
    for link in links.filter(resource_type="trace").iterator(chunk_size=1000):
        updates = {
            "token_hash": hashlib.sha256(link.token.encode()).hexdigest(),
            "token": None,
        }
        if not link.is_active:
            updates["revoked_at"] = link.updated_at
        links.filter(pk=link.pk).update(**updates)


def revoke_trace_tokens_for_rollback(apps, schema_editor):
    SharedLink = apps.get_model("tracer", "SharedLink")
    links = SharedLink._base_manager.using(schema_editor.connection.alias)
    for link in links.filter(resource_type="trace").iterator(chunk_size=1000):
        token = secrets.token_urlsafe(32)
        while links.filter(token=token).exists():
            token = secrets.token_urlsafe(32)
        links.filter(pk=link.pk).update(token=token, is_active=False)


class Migration(migrations.Migration):
    dependencies = [("tracer", "0143_dynatrace_alert")]

    operations = [
        migrations.AlterField(
            model_name="sharedlink",
            name="token",
            field=models.CharField(
                blank=True,
                db_index=True,
                default=tracer.models.shared_link.generate_share_token,
                max_length=64,
                null=True,
                unique=True,
            ),
        ),
        migrations.AddField(
            model_name="sharedlink",
            name="token_hash",
            field=models.CharField(
                blank=True, editable=False, max_length=64, null=True, unique=True
            ),
        ),
        migrations.AddField(
            model_name="sharedlink",
            name="revoked_at",
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.RunPython(
            hash_existing_trace_tokens, revoke_trace_tokens_for_rollback
        ),
        migrations.AddConstraint(
            model_name="sharedlink",
            constraint=models.CheckConstraint(
                condition=(
                    ~models.Q(resource_type="trace")
                    | (models.Q(token__isnull=True) & models.Q(token_hash__isnull=False))
                ),
                name="trace_share_hash_only",
            ),
        ),
    ]
