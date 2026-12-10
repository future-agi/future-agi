"""Zero out legacy non-custom 2000-bps markup on deployed ManagedToolPriceRate rows.

Preserves every deliberate admin override (`is_custom_override=True`).
"""

from __future__ import annotations

from django.db import migrations


def zero_non_custom_markup(apps, schema_editor):
    ManagedToolPriceRate = apps.get_model("prism", "ManagedToolPriceRate")
    ManagedToolPriceRate.objects.filter(
        is_custom_override=False,
    ).exclude(markup_bps=0).update(markup_bps=0)


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0115_managed_tool_price_rate_zero_markup_default"),
    ]

    operations = [
        migrations.RunPython(
            zero_non_custom_markup,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
