from django.db import migrations


class Migration(migrations.Migration):
    """Joins the release branch's account pool migrations with dev's live API
    key index (0031_agentcc_api_key_live_partial_index)."""

    dependencies = [
        ("prism", "0035_account_pool_model_store_db_defaults"),
        ("prism", "0031_agentcc_api_key_live_partial_index"),
    ]

    operations = []
