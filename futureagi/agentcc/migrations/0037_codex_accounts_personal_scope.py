# Enforce personal scope on any previously stored ChatGPT/Codex Connected Account rows.

from django.db import migrations, transaction
from django.db.models import Q

UPDATE_SAFETY = {
    "schema_version": 1,
    "risk_classes": ["data_migration"],
    "tables": ["postgres:agentcc_account_pool_record"],
    "mitigation": (
        "Codex-only rows (provider or oauth_provider in "
        "codex/openai-codex/chatgpt/openai-oidc, or provider=openai with "
        "empty oauth_provider and OAuth auth_type) with non-personal scope "
        "are set to personal in id-keyset batches of 500, one short "
        "transaction per batch, idempotent and resumable; reverse is a noop "
        "and older code reads personal rows normally."
    ),
    "reviewer": "nik13",
    "review": "https://github.com/future-agi/future-agi/pull/12060#discussion_r4952815525",
    "large_volume_rehearsal": True,
}

BATCH_SIZE = 500
CODEX_PROVIDERS = ("codex", "openai-codex", "chatgpt", "openai-oidc")
OAUTH_AUTH_TYPES = ("oauth", "oauth2", "oauth_pkce", "oidc")


def enforce_codex_personal_scope(apps, schema_editor):
    AgentccAccountPoolRecord = apps.get_model("prism", "AgentccAccountPoolRecord")
    codex_q = Q()
    for name in CODEX_PROVIDERS:
        codex_q |= Q(provider__iexact=name) | Q(oauth_provider__iexact=name)
    oauth_q = Q()
    for auth_type in OAUTH_AUTH_TYPES:
        oauth_q |= Q(auth_type__iexact=auth_type)
    codex_q |= Q(provider__iexact="openai", oauth_provider="") & oauth_q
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
