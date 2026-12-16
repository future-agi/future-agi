# Enforce personal scope on any previously stored ChatGPT/Codex Connected Account rows.

from django.db import migrations, transaction
from django.db.models import Q

BATCH_SIZE = 500
CODEX_PROVIDERS = ("codex", "openai-codex", "chatgpt", "openai-oidc")


def enforce_codex_personal_scope(apps, schema_editor):
    AgentccAccountPoolRecord = apps.get_model("prism", "AgentccAccountPoolRecord")
    codex_q = Q()
    for name in CODEX_PROVIDERS:
        codex_q |= Q(provider__iexact=name) | Q(oauth_provider__iexact=name)
    candidates = (
        AgentccAccountPoolRecord._base_manager.filter(codex_q)
        .exclude(scope="personal")
        .order_by("id")
    )
    after = None
    while True:
        page = candidates if after is None else candidates.filter(id__gt=after)
        batch_ids = list(page.values_list("id", flat=True)[:BATCH_SIZE])
        if not batch_ids:
            return
        after = batch_ids[-1]
        with transaction.atomic():
            AgentccAccountPoolRecord._base_manager.filter(id__in=batch_ids).exclude(
                scope="personal"
            ).update(scope="personal")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("prism", "0036_account_pool_model_store_db_defaults"),
    ]

    operations = [
        migrations.RunPython(enforce_codex_personal_scope, migrations.RunPython.noop),
    ]
