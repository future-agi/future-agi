from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0114_account_pool_persistence"),
    ]

    operations = [
        migrations.AlterField(
            model_name="managedtoolpricerate",
            name="markup_bps",
            field=models.IntegerField(
                default=0,
                help_text="Platform markup in basis points (0 = upstream pass-through).",
                validators=[MinValueValidator(0), MaxValueValidator(50000)],
            ),
        ),
    ]
