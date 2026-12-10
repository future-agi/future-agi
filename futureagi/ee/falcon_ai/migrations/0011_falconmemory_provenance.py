"""Record where each workspace memory's text came from, which connector
content an Admin or Owner approved, which messages brought content from
stored records into a chat, and what a conversation's summary was built from.

Additive: five new columns on falcon_ai_falconmemory, four on
falcon_ai_mcpconnector, one on falcon_ai_message and two on
falcon_ai_conversation. Two data steps update existing memory and connector
rows; no row is removed.

- Existing memories are marked for review (needs_review=True) unless a
  person typed them (source "user", saved through the memory API) and their
  writer (created_by, the last account that saved them) is, when this runs,
  an active account with an active Admin or Owner membership of the memory's
  organization. Those are recorded as one clean write by that account, with
  the hash of their current text, so they stay trusted. A memory the
  assistant saved (source "agent" or "init", possibly from content it had
  read), or whose writer is unknown (no created_by, which is what a deleted account
  leaves), inactive, or no longer an active member of the organization stays
  marked. An organization Admin or Owner can approve marked memories (see
  ee.falcon_ai.memory_access). Whether a marked memory holds changes in a
  Falcon chat depends on settings.FALCON_MEMORY_REVIEW_GATE.
- (Separate step: record_connector_approvals.) An existing connector that is
  not deleted is recorded as approved only when all of these hold, when this
  runs:
  - its creator is an active account with an active Admin or Owner
    membership of the connector's organization;
  - its last editor, if one is recorded, is too (last_edited_by is added by
    this migration, so on a released database none is recorded);
  - nothing changed it after it was added: its updated_at and
    last_discovery_at are both no later than created_at plus
    UNCHANGED_AFTER_CREATE (see there for why).
  Its approval is then the hash of its current content, computed by the
  runtime's own ee.falcon_ai.mcp_tools.connector_content_hash (imported, not
  copied, so the two cannot differ), with the last editor (or else the
  creator) as the approver and now as the time. Every other connector gets no
  approval and waits on the review list (mcp-connectors/review/) for an Admin
  or Owner to approve its current content. The review flag of an earlier,
  unreleased draft (needs_admin_review) is checked too, though no existing
  row can carry it.
- Existing messages get stored_content=False; their attachments still count
  through ``files``.
- Existing conversations get clean_summary_sha256="" and
  stored_summary_sha256="": a summary they already have is not clean, and
  holds nothing.

Each data step works in batches of BATCH_SIZE rows, keyed on the primary
key, and touches only rows without a recorded hash, so running it again
changes nothing. Their reverses leave the data as it is (the columns go with
the schema reverse).

Every new NOT NULL column has a database default equal to its Python default,
so pods of the previous release, which insert rows without these columns,
keep working during a rollout and after a rollback (precedent: tracer 0149).
Their memory rows get needs_review=True and no value hash, so they are never
trusted.
"""

import hashlib
from datetime import timedelta

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

BATCH_SIZE = 500

# The connector step approves a connector only if nothing changed it after it
# was added. Before this release edits were not recorded (last_edited_by is
# new here), so any later write may be someone else's edit, a re-pointed
# server or a tool list the server chose later, none of which an Admin
# reviewed. An edit moves updated_at and a discovery moves last_discovery_at
# (checked too, in case a write left updated_at as it was), so both must fall
# within this window after created_at. The window is long enough to add a
# connector and run its first discovery straight after; anything later
# counts as a change, also a save that changed no content.
UNCHANGED_AFTER_CREATE = timedelta(seconds=120)


def _admin_pairs(membership_model, pairs):
    """Of ``pairs`` (organization id, user id), those where the user is an
    active account with an active Admin or Owner membership of that
    organization."""
    from accounts.models.organization_membership import org_admin_q

    if not pairs:
        return set()
    rows = membership_model._base_manager.filter(
        org_admin_q(),
        organization_id__in={org for org, _ in pairs},
        user_id__in={user for _, user in pairs},
        is_active=True,
        deleted=False,
        user__is_active=True,
    ).values_list("organization_id", "user_id")
    return {(str(org), str(user)) for org, user in rows} & pairs


def record_memory_writers(apps, schema_editor):
    """Keep memories an active Admin or Owner typed (source "user") trusted.

    Every other existing memory, the assistant's ("agent", "init") included,
    keeps needs_review=True from the column's default. Rows that already have
    a value hash are left alone.
    """
    memory_model = apps.get_model("falcon_ai", "FalconMemory")
    membership_model = apps.get_model("accounts", "OrganizationMembership")
    rows = (
        memory_model._base_manager.filter(
            value_sha256="", created_by__isnull=False, source="user"
        )
        .only("pk", "organization_id", "created_by_id", "value")
        .order_by("pk")
    )
    last_pk = None
    while True:
        page = rows if last_pk is None else rows.filter(pk__gt=last_pk)
        batch = list(page[:BATCH_SIZE])
        if not batch:
            return
        last_pk = batch[-1].pk
        admins = _admin_pairs(
            membership_model,
            {(str(m.organization_id), str(m.created_by_id)) for m in batch},
        )
        trusted = []
        for memory in batch:
            writer = str(memory.created_by_id)
            if (str(memory.organization_id), writer) not in admins:
                continue
            memory.needs_review = False
            # One clean write by the writer, without the "created" mark: the
            # memory's earlier text history is unknown.
            memory.contributions = [{"by": writer, "clean": True}]
            memory.value_sha256 = hashlib.sha256(
                str(memory.value or "").encode("utf-8")
            ).hexdigest()
            trusted.append(memory)
        if trusted:
            memory_model._base_manager.bulk_update(
                trusted, ["needs_review", "contributions", "value_sha256"]
            )


def _unchanged_since_added(connector):
    """Whether every recorded write to ``connector`` landed within
    UNCHANGED_AFTER_CREATE of its creation."""
    created = connector.created_at
    updated = connector.updated_at
    if created is None or updated is None:
        return False
    limit = created + UNCHANGED_AFTER_CREATE
    discovered = getattr(connector, "last_discovery_at", None)
    return updated <= limit and (discovered is None or discovered <= limit)


def record_connector_approvals(apps, schema_editor):
    """Approve connectors an active Admin or Owner added that nothing changed
    since, at the hash of their current content.

    A recorded last editor must be an active Admin or Owner too. Every other
    connector keeps approved_hash="" and is untrusted. Rows that already have
    an approval, and deleted rows, are left alone.
    """
    from django.utils import timezone

    # The runtime's own hash, so a recorded approval matches what
    # connector_is_trusted recomputes at load. It reads the content fields by
    # name, which the historical model has.
    from ee.falcon_ai.mcp_tools import connector_content_hash

    connector_model = apps.get_model("falcon_ai", "MCPConnector")
    membership_model = apps.get_model("accounts", "OrganizationMembership")
    rows = connector_model._base_manager.filter(
        approved_hash="", deleted=False, created_by__isnull=False
    ).order_by("pk")
    now = timezone.now()
    last_pk = None
    while True:
        page = rows if last_pk is None else rows.filter(pk__gt=last_pk)
        batch = list(page[:BATCH_SIZE])
        if not batch:
            return
        last_pk = batch[-1].pk
        people = set()
        for connector in batch:
            org = str(connector.organization_id)
            people.add((org, str(connector.created_by_id)))
            if connector.last_edited_by_id is not None:
                people.add((org, str(connector.last_edited_by_id)))
        admins = _admin_pairs(membership_model, people)
        approved = []
        for connector in batch:
            org = str(connector.organization_id)
            if (org, str(connector.created_by_id)) not in admins:
                continue
            editor = connector.last_edited_by_id
            if editor is not None and (org, str(editor)) not in admins:
                continue
            if not _unchanged_since_added(connector):
                continue
            # A review flag from an earlier, unreleased draft, if present.
            if getattr(connector, "needs_admin_review", False) is True:
                continue
            connector.approved_hash = connector_content_hash(connector)
            connector.approved_by_id = (
                editor if editor is not None else connector.created_by_id
            )
            connector.approved_at = now
            approved.append(connector)
        if approved:
            connector_model._base_manager.bulk_update(
                approved, ["approved_hash", "approved_by", "approved_at"]
            )


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("accounts", "0039_workspace_allow_production_scenarios"),
        ("falcon_ai", "0010_encrypt_connector_oauth_credentials"),
    ]

    operations = [
        migrations.AddField(
            model_name="falconmemory",
            name="needs_review",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AddField(
            model_name="falconmemory",
            name="contributions",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.AddField(
            model_name="falconmemory",
            name="value_sha256",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
        migrations.AddField(
            model_name="falconmemory",
            name="approved_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="approved_falcon_memories",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="falconmemory",
            name="approved_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="mcpconnector",
            name="last_edited_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="edited_falcon_mcp_connectors",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="message",
            name="stored_content",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="conversation",
            name="clean_summary_sha256",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
        migrations.AddField(
            model_name="conversation",
            name="stored_summary_sha256",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
        migrations.AddField(
            model_name="mcpconnector",
            name="approved_hash",
            field=models.CharField(
                blank=True, db_default="", default="", max_length=64
            ),
        ),
        migrations.AddField(
            model_name="mcpconnector",
            name="approved_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="approved_falcon_mcp_connectors",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="mcpconnector",
            name="approved_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.RunPython(record_memory_writers, migrations.RunPython.noop),
        migrations.RunPython(record_connector_approvals, migrations.RunPython.noop),
    ]
