from django.db import migrations, models
from django.db.models import OuterRef, Subquery
from django.db.models.functions import Coalesce


def seed_last_credit(apps, schema_editor):
    """Existing accounts get the default level of their last top-up or grant."""
    db = schema_editor.connection.alias
    Account = apps.get_model("usage", "ManagedCreditAccount")
    Entry = apps.get_model("usage", "ManagedCreditEntry")

    def last(kind):
        return Subquery(
            Entry.objects.using(db)
            .filter(organization_id=OuterRef("organization_id"), kind=kind)
            .order_by("-created_at", "-id")
            .values("amount_micros")[:1]
        )

    Account.objects.using(db).filter(last_credit_micros__isnull=True).update(
        last_credit_micros=Coalesce(last("topup"), last("grant"))
    )


class Migration(migrations.Migration):
    dependencies = [
        ("usage", "0047_ledgerservicecredential_auto_bind_orgs"),
    ]

    operations = [
        migrations.AddField(
            model_name="managedcreditaccount",
            name="last_credit_micros",
            field=models.BigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="managedcreditaccount",
            name="low_balance_alert_enabled",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.RunPython(seed_last_credit, migrations.RunPython.noop),
    ]
