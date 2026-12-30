"""The gateway's fallback models are not a person's choice.

A new connected account was saved with the gateway's fallback list as its
``user_models``, so those models stayed on it after the provider's own list was
known. This empties ``user_models`` where it holds a whole fallback list of the
account's provider. The Console has no way to choose models, and a list that
somebody set through the API stays unless it names every one of them.
"""

import structlog
from django.db import migrations
from django.db.models import Case, F, When

logger = structlog.get_logger(__name__)

# Every fallback list a gateway release has had, by the provider names it goes by
# (agentcc-gateway internal/accountpool DefaultModelsForProvider).
FALLBACK_MODELS = (
    (
        ("openai-codex", "codex", "chatgpt"),
        (
            ("gpt-5.3-codex", "gpt-5.2-codex", "gpt-5.4"),
            (
                "gpt-5.3-codex",
                "gpt-5.2-codex",
                "gpt-5.1-codex-max",
                "gpt-5.1-codex-mini",
                "o4-mini",
            ),
        ),
    ),
    (
        ("openai", "openai-oidc"),
        (("gpt-6.2-sol", "gpt-6.1-terra", "gpt-4.1", "gpt-4o", "gpt-4o-mini"),),
    ),
    (
        ("anthropic", "anthropic-oauth"),
        (
            (
                "claude-opus-4-6",
                "claude-sonnet-4-6",
                "claude-haiku-4-5",
                "claude-sonnet-4-5",
            ),
            (
                "claude-opus-5-5",
                "claude-sonnet-5-5",
                "claude-haiku-5-5",
                "claude-sonnet-4-6",
                "claude-sonnet-4-5",
            ),
        ),
    ),
    (
        ("google", "gemini", "google-oauth", "vertex"),
        (
            (
                "gemini-4-neon",
                "gemini-4-hydrogen",
                "gemini-4-carbon",
                "gemini-4-argon",
                "gemini-3-flash",
            ),
        ),
    ),
    (("xai", "grok", "xai-oauth"), (("grok-4.7", "grok-4.6", "grok-4.5"),)),
    # The later list, with kimi-for-coding, holds this one.
    (("kimi", "moonshot", "kimi-oauth"), (("kimi-k3.1-pro", "moonshot-v1-128k"),)),
    (
        ("meta", "llama"),
        (
            (
                "muse-ember",
                "muse-wonder-1.0",
                "llama-4-maverick",
                "llama-4-scout",
                "llama-3.3-70b-instruct",
            ),
        ),
    ),
    (
        ("github-models", "github"),
        (
            (
                "openai/gpt-6.2-sol",
                "openai/gpt-4.1",
                "openai/gpt-4o",
                "meta/llama-4-maverick",
            ),
        ),
    ),
    (
        ("deepseek",),
        (
            (
                "deepseek-v4.1-flash",
                "deepseek-v4-pro",
                "deepseek-chat",
                "deepseek-reasoner",
            ),
        ),
    ),
    (
        ("mistral",),
        (("mistral-large-4-0", "mistral-large-latest", "codestral-latest"),),
    ),
    (("groq",), (("llama-3.3-70b-versatile", "qwen-qwq-32b"),)),
    (
        ("qwen", "dashscope", "alibaba", "qwen-oauth"),
        (("qwen4-max", "qwen4-35b-a3b", "qwen3.8-flash"),),
    ),
    (
        ("openrouter", "openrouter-oauth"),
        (
            (
                "openrouter/auto",
                "anthropic/claude-sonnet-5.5",
                "openai/gpt-6.2-sol",
            ),
        ),
    ),
    (
        ("azure", "azure-entra"),
        (("gpt-6.2-sol", "gpt-4.1", "gpt-4o", "o4-mini"),),
    ),
    (
        ("bedrock", "aws"),
        (
            (
                "anthropic.claude-sonnet-5-5",
                "anthropic.claude-opus-5-5",
                "anthropic.claude-sonnet-4-5-20250929-v1:0",
            ),
        ),
    ),
    (("custom", "custom-oidc"), (("custom/default",),)),
)
_BY_PROVIDER = {name: lists for names, lists in FALLBACK_MODELS for name in names}


def holds_a_fallback_list(user_models, *providers):
    """Whether ``user_models`` names a whole fallback list of these providers."""
    chosen = {m for m in user_models or [] if isinstance(m, str)}
    return any(
        chosen.issuperset(fallback)
        for provider in providers
        for fallback in _BY_PROVIDER.get(str(provider or "").strip().lower(), ())
    )


def clear_fallback_choices(apps, schema_editor):
    records = (
        apps.get_model("prism", "AgentccAccountPoolRecord")
        ._base_manager.using(schema_editor.connection.alias)
        .filter(deleted=False)
    )
    choices = (
        records.exclude(user_models=[])
        .order_by()
        .values_list("provider", "oauth_provider", "user_models")
        .distinct()
    )
    cleared = 0
    for provider, oauth_provider, user_models in list(choices):
        if not isinstance(user_models, list) or not holds_a_fallback_list(
            user_models, provider, oauth_provider
        ):
            continue
        cleared += records.filter(
            provider=provider, oauth_provider=oauth_provider, user_models=user_models
        ).update(
            user_models=[],
            # Until the provider has answered, the saved list is what the
            # account serves, so it stays while nothing was discovered.
            models_list=Case(
                When(discovered_models=[], then=F("models_list")),
                default=F("discovered_models"),
            ),
        )
    if cleared:
        logger.info("account_pool_fallback_choices_cleared", accounts=cleared)


class Migration(migrations.Migration):
    dependencies = [
        ("prism", "0069_upstream_client_secret"),
    ]

    operations = [
        # Which lists were cleared is not kept, and an older version works
        # without them.
        migrations.RunPython(clear_fallback_choices, migrations.RunPython.noop),
    ]
