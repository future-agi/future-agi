from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the nullable peppered hash of each API key secret.

    Schema only and expand-only: no row is read or changed, and secret_key is
    kept. ``manage.py api_secrets backfill`` fills the column after migrate.
    """

    dependencies = [
        ("accounts", "0040_invited_by_and_user_organization_set_null"),
    ]

    operations = [
        migrations.AddField(
            model_name="orgapikey",
            name="secret_hash",
            field=models.CharField(
                blank=True, editable=False, max_length=80, null=True
            ),
        ),
    ]
