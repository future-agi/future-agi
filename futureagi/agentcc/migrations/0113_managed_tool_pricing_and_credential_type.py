"""Expand AgentccToolCall.credential_type to max_length=32 and add DB check constraints on ManagedToolPriceRate."""

from decimal import Decimal

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("prism", "0112_merge_20261209_1942"),
    ]

    operations = [
        migrations.AlterField(
            model_name="agentcctoolcall",
            name="credential_type",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
        migrations.AddConstraint(
            model_name="managedtoolpricerate",
            constraint=models.CheckConstraint(
                condition=models.Q(upstream_usd_per_unit__gte=Decimal("0.000000")),
                name="agentcc_mtpr_upstream_gte_0",
            ),
        ),
        migrations.AddConstraint(
            model_name="managedtoolpricerate",
            constraint=models.CheckConstraint(
                condition=models.Q(markup_bps__gte=0, markup_bps__lte=50000),
                name="agentcc_mtpr_markup_bps_range",
            ),
        ),
    ]
