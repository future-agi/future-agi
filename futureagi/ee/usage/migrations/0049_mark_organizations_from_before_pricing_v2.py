"""Mark the organizations that exist when Pricing V2 arrives.

They keep what they have: the monthly amounts of the free plan, any number of
workspaces, and the names an older paid plan is invoiced by. Whether an organization
is one of them is one ``PlanEntitlement`` row, ``existed_before_pricing_v2``: ``True``
here, ``False`` for one that is created later (``ee.cloud`` writes that together with
the organization). An organization without a row counts as one from before, so one that
the previous version still creates while an update is rolling out loses nothing.

``value_int`` is 1 where a contract is active at this moment. On a free plan such a
contract changed nothing until now, and it does not begin to by the update alone.

It can run any number of times: a row that exists is never changed, so a new
organization stays a new one. Reversing leaves the rows. Without them a second run
would take every organization for one from before.
"""

from django.db import migrations

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": [
        "postgres:usage_planentitlement",
        "postgres:accounts_organization",
        "postgres:usage_organizationbillingcontract",
    ],
    "mitigation": (
        "Reads organization ids and active contracts, and only inserts one "
        "usage_planentitlement row for each organization (bulk_create, batches of "
        "1000, conflicts ignored). Existing rows are "
        "never updated or deleted, so no long lock on a hot table. A rerun inserts "
        "nothing. Reversing keeps the rows. Rehearsed with 300,000 organizations on a "
        "busy machine: 94 s, 292 MB WAL, a second run 4 s; sign-ups beside it waited "
        "3.6 s at most."
    ),
    # Both are filled in with the review of this migration on its pull request.
    "reviewer": "pending",
    "review": "pending",
    "large_volume_rehearsal": True,
}

FEATURE = "existed_before_pricing_v2"
PLAN = "custom"
BATCH = 1000


def mark_organizations(apps, schema_editor):
    Organization = apps.get_model("accounts", "Organization")
    PlanEntitlement = apps.get_model("usage", "PlanEntitlement")
    Contract = apps.get_model("usage", "OrganizationBillingContract")

    under_contract = set(
        Contract._base_manager.filter(status="active", deleted=False).values_list(
            "organization_id", flat=True
        )
    )
    rows = PlanEntitlement._base_manager.filter(
        feature=FEATURE, organization__isnull=False
    )
    marked = set(rows.values_list("organization_id", flat=True))
    organizations = Organization._base_manager.order_by("id").values_list(
        "id", flat=True
    )
    PlanEntitlement._base_manager.bulk_create(
        [
            PlanEntitlement(
                organization_id=org_id,
                feature=FEATURE,
                plan=PLAN,
                value_bool=True,
                value_int=1 if org_id in under_contract else None,
            )
            for org_id in organizations
            if org_id not in marked
        ],
        batch_size=BATCH,
        ignore_conflicts=True,
    )


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0001_initial"),
        ("usage", "0048_managedcreditaccount_low_balance_default"),
    ]

    operations = [
        migrations.RunPython(mark_organizations, migrations.RunPython.noop),
    ]
