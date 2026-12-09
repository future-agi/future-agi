from django.db import migrations, models
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Coalesce, Greatest, Now


def record_tenants(apps, schema_editor):
    """Record each claim's tenant from its dataset, where the dataset still
    exists, and bound the leases already granted by now: no attempt of an
    existing claim can start a put after this migration runs."""
    alias = schema_editor.connection.alias
    claims = apps.get_model("model_hub", "ImportImageSlotClaim").objects.using(alias)
    datasets = apps.get_model("model_hub", "Dataset")._base_manager.using(alias)
    claims.filter(organization_id__isnull=True).update(
        organization_id=Subquery(
            datasets.filter(pk=OuterRef("dataset_id")).values("organization_id")[:1]
        )
    )
    claims.filter(lease_granted_until__isnull=True).update(
        lease_granted_until=Greatest(Now(), Coalesce("lease_expires_at", Now()))
    )


UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["index", "data_migration"],
    "tables": ["postgres:model_hub_importimageslotclaim"],
    "mitigation": (
        "Adds two nullable columns with no default to model_hub_importimageslotclaim "
        "(organization_id uuid, lease_granted_until timestamptz) and the index "
        "import_image_slot_claim_org (organization_id, id). RunPython then runs two "
        "UPDATEs on the migration's own connection: organization_id is set from "
        "model_hub_dataset.organization_id (read only, through the claim's "
        "dataset_id) where it is still NULL and the dataset exists, and stays NULL "
        "otherwise; lease_granted_until is set to GREATEST(now(), "
        "COALESCE(lease_expires_at, now())) where it is NULL. Both UPDATEs touch "
        "only rows where the column is NULL, so a rerun changes nothing. The "
        "reverse step leaves the data and the column drops remove both fields and "
        "the index. The claim table is created by 0182 in this same lane, so it "
        "holds one row per imported Hugging Face image slot written since then; "
        "on a deployment without 0182 it is empty when 0184 runs."
    ),
    "reviewer": "fi-security (AI review session)",
    "review": "release/security/reviews/FA-H-PR14-3-MIGRATION-SAFETY-REVIEW-r1-FISEC.json#sha256=e2d30b0a8ef64bbff72730826cbf26b9991d2896bbc32482e2ebf3a971e49452",
    "large_volume_rehearsal": False,
    "rehearsal_reference": "pending OME-533 staging rehearsal",
}


class Migration(migrations.Migration):
    dependencies = [
        ("model_hub", "0183_import_image_slot_attempt_keys"),
    ]

    operations = [
        migrations.AddField(
            model_name="importimageslotclaim",
            name="organization_id",
            field=models.UUIDField(null=True),
        ),
        migrations.AddField(
            model_name="importimageslotclaim",
            name="lease_granted_until",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddIndex(
            model_name="importimageslotclaim",
            index=models.Index(
                fields=["organization_id", "id"], name="import_image_slot_claim_org"
            ),
        ),
        migrations.RunPython(record_tenants, migrations.RunPython.noop),
    ]
