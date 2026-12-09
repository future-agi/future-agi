"""A signed-in person with an organization and no membership row gets one.

Two creation paths (the AI-tool invite and the Appsmith admin create) made
active people with ``organization`` set and no organization membership row, so
every permission check that reads the membership refused them. This migration
gives each such (person, organization) pair one active membership:

- only for an active person whose ``organization_id`` is set;
- only when the pair has no membership row in any state (active, inactive,
  removed or soft-deleted), read through the base manager, so a removed member
  is never given access again;
- at the minimal Viewer level (as 0023 and ``ensure_org_membership`` do), except
  Owner for the one person the Appsmith admin create makes: their
  ``organization_role`` is "Owner", nobody invited them, they are the only active
  person of the organization and it has no membership row at all. No other
  ``organization_role`` value is read.

It then links that person's active workspace memberships in the organization's
workspaces whose organization membership is unset to the new row.

Every created membership id and every linked workspace-membership id is
recorded in the plain table ``accounts_org_membership_backfill_0045`` (no Django
model), which stays as the audit record. The reverse is a no-op, as for 0023 and
0041: it deletes no membership and drops no table.
"""

from django.db import migrations

from accounts.services.hard_erase_lifecycle import identity_keys, lifecycle_lock
from tfc.migration_database import executor_alias_scope

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:accounts_org_membership_backfill_0045",
        "postgres:accounts_organization_membership",
        "postgres:accounts_user",
        "postgres:accounts_workspace",
        "postgres:accounts_workspacemembership",
    ],
    "mitigation": (
        "Creates one small audit table, accounts_org_membership_backfill_0045 "
        "(CREATE TABLE IF NOT EXISTS, no Django model). Then reads active "
        "people with an organization in primary-key order in batches of 100 "
        "(keyset on the primary key, never a whole-table statement). For each "
        "person whose (person, organization) pair has no organization "
        "membership row in any state, it inserts one active membership at "
        "Viewer level, or Owner only for an uninvited sole active person with "
        "organization_role Owner in an organization with no membership row; "
        "then it sets the organization membership of that person's active, "
        "non-deleted workspace memberships in that organization whose "
        "organization membership is null, and records every created and "
        "linked id in the audit table. It changes no other row and deletes "
        "nothing. atomic=False; for a batch with a person to serve, the re-read "
        "and the writes run in one short transaction holding the "
        "per-organization and per-person advisory transaction locks the "
        "product's issuance takes; the batch's first reads run before that "
        "transaction. Idempotent and resumable: a served pair has a row and is "
        "skipped, so a re-run, or a run after a stop part-way, writes only what "
        "is still missing. The reverse is a noop; it keeps every row and the "
        "audit table."
    ),
    "reviewer": "",
    "review": "",
    "large_volume_rehearsal": True,
}

BATCH_SIZE = 100
TRACKER = "accounts_org_membership_backfill_0045"
CREATED = "organization_membership"
LINKED = "workspace_membership"
OWNER_ROLE = "Owner"  # OrganizationRoles.OWNER
OWNER_LEVEL = 15  # Level.OWNER
VIEWER_ROLE = "Viewer"  # OrganizationRoles.MEMBER_VIEW_ONLY
VIEWER_LEVEL = 1  # Level.VIEWER

CREATE_TRACKER_SQL = (
    "CREATE TABLE IF NOT EXISTS accounts_org_membership_backfill_0045 ("
    "kind varchar(32) NOT NULL, "
    "row_id uuid NOT NULL, "
    "recorded_at timestamp with time zone NOT NULL DEFAULT now(), "
    "PRIMARY KEY (kind, row_id))"
)
RECORD_SQL = (
    "INSERT INTO accounts_org_membership_backfill_0045 (kind, row_id) VALUES (%s, %s)"
)


def _made_for_its_owner(apps, alias, organization_id):
    """Whether the organization has no membership row in any state and exactly one
    active person; reads at most one membership row and two people."""
    User = apps.get_model("accounts", "User")
    Membership = apps.get_model("accounts", "OrganizationMembership")
    if (
        Membership._base_manager.using(alias)
        .filter(organization_id=organization_id)
        .exists()
    ):
        return False
    active = User._base_manager.using(alias).filter(
        organization_id=organization_id, is_active=True
    )
    return len(active.values_list("pk", flat=True)[:2]) == 1


def _plan(apps, alias, user_ids):
    """Map each person to serve to (organization id, role, level)."""
    User = apps.get_model("accounts", "User")
    Membership = apps.get_model("accounts", "OrganizationMembership")
    people = list(
        User._base_manager.using(alias)
        .filter(pk__in=user_ids, is_active=True, organization_id__isnull=False)
        .order_by("pk")
        .values_list("pk", "organization_id", "organization_role", "invited_by_id")
    )
    if not people:
        return {}
    # _base_manager sees every row: active, inactive, removed and soft-deleted.
    user_ids = [user_id for user_id, _, _, _ in people]
    organization_ids = {organization_id for _, organization_id, _, _ in people}
    held = set(
        Membership._base_manager.using(alias)
        .filter(user_id__in=user_ids, organization_id__in=organization_ids)
        .values_list("user_id", "organization_id")
    )
    plan = {}
    for user_id, organization_id, organization_role, invited_by_id in people:
        if (user_id, organization_id) in held:
            continue
        sole_owner = (
            organization_role == OWNER_ROLE
            and invited_by_id is None
            and _made_for_its_owner(apps, alias, organization_id)
        )
        if sole_owner:
            plan[user_id] = (organization_id, OWNER_ROLE, OWNER_LEVEL)
        else:
            plan[user_id] = (organization_id, VIEWER_ROLE, VIEWER_LEVEL)
    return plan


def _record(cursor, kind, row_ids):
    for row_id in row_ids:
        cursor.execute(RECORD_SQL, [kind, str(row_id)])


def _write(apps, alias, cursor, user_id, organization_id, role, level):
    """Create the membership, link the person's unlinked workspace memberships in
    the organization, and record both; return how many were linked."""
    Membership = apps.get_model("accounts", "OrganizationMembership")
    WorkspaceMembership = apps.get_model("accounts", "WorkspaceMembership")
    membership = Membership._base_manager.using(alias).create(
        user_id=user_id,
        organization_id=organization_id,
        role=role,
        level=level,
        is_active=True,
    )
    linked = list(
        WorkspaceMembership._base_manager.using(alias)
        .filter(
            user_id=user_id,
            workspace__organization_id=organization_id,
            is_active=True,
            deleted=False,
            organization_membership_id__isnull=True,
        )
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    if linked:
        WorkspaceMembership._base_manager.using(alias).filter(
            pk__in=linked, organization_membership_id__isnull=True
        ).update(organization_membership_id=membership.pk)
    _record(cursor, CREATED, [membership.pk])
    _record(cursor, LINKED, linked)
    return len(linked)


def _serve(apps, alias, connection, user_ids):
    plan = _plan(apps, alias, user_ids)
    if not plan:
        return
    keys = identity_keys(
        organizations=sorted({str(o) for o, _, _ in plan.values()}),
        people=list(plan),
    )
    created = owners = linked = changed = 0
    with lifecycle_lock(alias, keys=keys):
        # Re-read under the locks: a pair that gained a row, or a person whose
        # organization, role or state changed, is left as it is now.
        current = _plan(apps, alias, list(plan))
        with connection.cursor() as cursor:
            for user_id, planned in plan.items():
                if current.get(user_id) != planned:
                    changed += 1
                    continue
                linked += _write(apps, alias, cursor, user_id, *planned)
                created += 1
                owners += planned[1] == OWNER_ROLE
    # Counts only: no person, organization or row is named in the output.
    if created:
        print(
            f"  accounts: {created} signed-in people given an organization "
            f"membership ({owners} as Owner); {linked} workspace memberships linked"
        )
    if changed:
        print(
            f"  accounts: {changed} people left as they are: "
            "they changed during this run"
        )


def give_signed_in_people_their_organization_membership(
    apps, schema_editor, *, batch_size=BATCH_SIZE, batches=None
):
    """Serve every active person with an organization in primary-key order,
    ``batch_size`` at a time; ``batches`` stops after that many batches."""
    with executor_alias_scope(schema_editor):
        User = apps.get_model("accounts", "User")
        connection = schema_editor.connection
        alias = connection.alias
        people = (
            User._base_manager.using(alias)
            .filter(is_active=True, organization_id__isnull=False)
            .order_by("pk")
        )
        after = None
        done = 0
        while batches is None or done < batches:
            page = people if after is None else people.filter(pk__gt=after)
            user_ids = list(page.values_list("pk", flat=True)[:batch_size])
            if not user_ids:
                return
            _serve(apps, alias, connection, user_ids)
            after = user_ids[-1]
            done += 1


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("accounts", "0044_service_grant_run_authorization")]
    operations = [
        # The audit table is kept on reverse, like the rows it lists.
        migrations.RunSQL(CREATE_TRACKER_SQL, migrations.RunSQL.noop),
        migrations.RunPython(
            give_signed_in_people_their_organization_membership,
            migrations.RunPython.noop,
        ),
    ]
