"""One list of the model providers that the platform knows.

Three places name providers, each in its own words: Settings > AI Providers
(``LiteLlmModelProvider``), AI Gateway > Providers (the page's
``byok-presets.js``) and the gateway itself (``provider_presets.go`` and the
default endpoints of ``override.go``). This module maps every one of those names
to one entry. ``agentcc/tests/test_provider_catalog.py`` reads all of them and
fails when one has a provider, a name or an address that is not here.

An entry's ID is the name that the Add provider dialog saves
(``AgentccProviderCredential.provider_name``) where the dialog offers the
provider, and the only name there is otherwise.

The module holds facts only. It imports nothing from Django, reads no keys and
decides nothing about who may use one or who pays. Sign-ins of connected accounts
("claude-code", "openai-codex") are not providers with a key and are not here.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Literal, get_args

# What a person fills in. "aws_bedrock" is a pair of AWS keys and a region,
# "gcp_vertex" a service account, "azure_openai" a key and the address of the
# customer's own resource, "custom" an address and an optional key.
ProviderAuthType = Literal[
    "api_key", "aws_bedrock", "gcp_vertex", "azure_openai", "custom"
]

# Where a provider can be used:
#
# settings    it has a card on Settings > AI Providers
# gateway     the Add provider dialog of AI Gateway > Providers offers it
# console     a key saved in the gateway can serve chat models to the Omega Console
# evals       a saved key can run judge models
# prompts     a saved key can run text models in prompts and Agent Playground
# voice       a saved key can run speech models in Run Prompt
# embeddings  a saved key can run embedding models
ProviderSurface = Literal[
    "settings", "gateway", "console", "evals", "prompts", "voice", "embeddings"
]
PROVIDER_SURFACES: tuple[ProviderSurface, ...] = get_args(ProviderSurface)

# Values that stay in LiteLlmModelProvider for old rows only. No page offers them.
RETIRED_PROVIDER_IDS = frozenset({"palm"})


@dataclass(frozen=True, slots=True)
class CatalogProvider:
    id: str
    label: str
    surfaces: frozenset[ProviderSurface] = frozenset()
    # Every other name of the provider, those of its Settings cards included.
    aliases: tuple[str, ...] = ()
    # The provider's cards on Settings, by LiteLlmModelProvider value. A vendor
    # can have several: LiteLLM has a name for each flavour of an API.
    settings_ids: tuple[str, ...] = ()
    auth_type: ProviderAuthType = "api_key"
    # How the gateway calls the provider. Both are "" when it has no adapter or
    # address for it; base_url alone is "" when the customer must state it.
    base_url: str = ""
    api_format: str = ""
    # The version segment between base_url and an endpoint. "" says that there is
    # none, None that nothing is stated: the adapter builds its own paths, or
    # base_url already has the segment.
    path_prefix: str | None = None
    # The gateway has defaults or an adapter for it, for its config file and the
    # API, but the Add provider dialog does not offer it.
    gateway_config_only: bool = False


def _surfaces(*names: ProviderSurface) -> frozenset[ProviderSurface]:
    return frozenset(names)


_GATEWAY_CHAT = _surfaces("gateway", "console")
_TEXT = _surfaces("evals", "prompts")
_SETTINGS = _surfaces("settings")
_VOICE = _surfaces("voice")
_EMBEDDINGS = _surfaces("embeddings")

_PROVIDERS: tuple[CatalogProvider, ...] = (
    # Model providers.
    CatalogProvider(
        id="openai",
        label="OpenAI",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _VOICE | _EMBEDDINGS,
        aliases=("text-completion-openai",),
        settings_ids=("openai", "text-completion-openai"),
        base_url="https://api.openai.com/v1",
        api_format="openai",
    ),
    CatalogProvider(
        id="anthropic",
        label="Anthropic",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT,
        settings_ids=("anthropic",),
        base_url="https://api.anthropic.com",
        api_format="anthropic",
    ),
    CatalogProvider(
        id="google",
        label="Google (Gemini)",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _EMBEDDINGS,
        aliases=("gemini",),
        settings_ids=("gemini",),
        base_url="https://generativelanguage.googleapis.com",
        api_format="google",
    ),
    CatalogProvider(
        id="vertex",
        label="Google Vertex AI",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _VOICE | _EMBEDDINGS,
        aliases=("vertex_ai",),
        settings_ids=("vertex_ai",),
        auth_type="gcp_vertex",
        api_format="gemini",
    ),
    CatalogProvider(
        id="bedrock",
        label="AWS Bedrock",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _EMBEDDINGS,
        aliases=("aws_bedrock", "aws_bedrock_anthropic"),
        settings_ids=("bedrock",),
        auth_type="aws_bedrock",
        api_format="bedrock",
    ),
    CatalogProvider(
        id="azure",
        label="Azure OpenAI",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _VOICE | _EMBEDDINGS,
        settings_ids=("azure",),
        auth_type="azure_openai",
        api_format="azure",
        path_prefix="",
    ),
    # Inference hosts.
    CatalogProvider(
        id="cerebras",
        label="Cerebras",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT,
        settings_ids=("cerebras",),
        base_url="https://api.cerebras.ai",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="cohere",
        label="Cohere",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _EMBEDDINGS,
        aliases=("cohere_chat",),
        settings_ids=("cohere", "cohere_chat"),
        base_url="https://api.cohere.com/compatibility/v1",
        api_format="openai",
    ),
    CatalogProvider(
        id="deepinfra",
        label="DeepInfra",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT,
        settings_ids=("deepinfra",),
        base_url="https://api.deepinfra.com",
        api_format="openai",
        path_prefix="/v1/openai",
    ),
    CatalogProvider(
        id="deepseek",
        label="DeepSeek",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT,
        settings_ids=("deepseek",),
        base_url="https://api.deepseek.com",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="fireworks",
        label="Fireworks AI",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _EMBEDDINGS,
        aliases=("fireworks_ai", "fireworks_ai-embedding-models"),
        settings_ids=("fireworks_ai", "fireworks_ai-embedding-models"),
        base_url="https://api.fireworks.ai/inference",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="greenpt",
        label="GreenPT",
        surfaces=_GATEWAY_CHAT,
        base_url="https://api.greenpt.ai",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="groq",
        label="Groq",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _VOICE,
        settings_ids=("groq",),
        base_url="https://api.groq.com/openai",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="huggingface",
        label="Hugging Face",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _EMBEDDINGS,
        settings_ids=("huggingface",),
        base_url="https://router.huggingface.co",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="mistral",
        label="Mistral",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _EMBEDDINGS,
        aliases=("codestral", "text-completion-codestral"),
        settings_ids=("mistral", "codestral", "text-completion-codestral"),
        base_url="https://api.mistral.ai",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        # Chat completions are at /chat/completions, without a version segment.
        id="perplexity",
        label="Perplexity",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT,
        settings_ids=("perplexity",),
        base_url="https://api.perplexity.ai",
        api_format="openai",
        path_prefix="",
    ),
    CatalogProvider(
        id="telnyx",
        label="Telnyx",
        surfaces=_GATEWAY_CHAT,
        base_url="https://api.telnyx.com/v2/ai",
        api_format="openai",
        path_prefix="/openai",
    ),
    CatalogProvider(
        id="together",
        label="Together AI",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT | _EMBEDDINGS,
        aliases=("together_ai",),
        settings_ids=("together_ai",),
        base_url="https://api.together.ai",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="xai",
        label="xAI",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT,
        aliases=("x-ai",),
        settings_ids=("xai",),
        base_url="https://api.x.ai",
        api_format="openai",
        path_prefix="/v1",
    ),
    # Speech.
    CatalogProvider(
        id="deepgram",
        label="Deepgram",
        surfaces=_SETTINGS | _surfaces("gateway") | _VOICE,
        settings_ids=("deepgram",),
        base_url="https://api.deepgram.com",
        api_format="deepgram",
    ),
    # Routers.
    CatalogProvider(
        id="api-route",
        label="API Route",
        surfaces=_GATEWAY_CHAT,
        base_url="https://global.api-route.com",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="openrouter",
        label="OpenRouter",
        surfaces=_SETTINGS | _GATEWAY_CHAT | _TEXT,
        settings_ids=("openrouter",),
        base_url="https://openrouter.ai/api",
        api_format="openai",
        path_prefix="/v1",
    ),
    CatalogProvider(
        id="vercel-ai-gateway",
        label="Vercel AI Gateway",
        surfaces=_GATEWAY_CHAT,
        aliases=("vercel",),
        base_url="https://ai-gateway.vercel.sh",
        api_format="openai",
        path_prefix="/v1",
    ),
    # Decision models. They give a verdict, not a chat, so the Console has none.
    CatalogProvider(
        id="typesafe",
        label="TypeSafe",
        surfaces=_SETTINGS | _surfaces("gateway", "evals"),
        settings_ids=("typesafe",),
        base_url="https://api.typesafe.ai",
        api_format="systemone",
    ),
    CatalogProvider(
        id="perplexity-decider",
        label="Perplexity Decider",
        surfaces=_surfaces("gateway"),
        base_url="https://api.perplexity.ai",
        api_format="systemone",
    ),
    CatalogProvider(
        id="custom-systemone",
        label="Custom System One endpoint",
        surfaces=_surfaces("gateway"),
        auth_type="custom",
        api_format="systemone",
    ),
    CatalogProvider(
        id="custom",
        label="Custom / Self-hosted",
        surfaces=_GATEWAY_CHAT,
        auth_type="custom",
        api_format="openai",
    ),
    # On Settings, not in the Add provider dialog.
    CatalogProvider(
        id="ai21",
        label="AI21",
        surfaces=_SETTINGS | _TEXT,
        settings_ids=("ai21",),
    ),
    CatalogProvider(
        id="aleph_alpha",
        label="Aleph Alpha",
        surfaces=_SETTINGS,
        settings_ids=("aleph_alpha",),
    ),
    CatalogProvider(
        id="anyscale",
        label="Anyscale",
        surfaces=_SETTINGS,
        settings_ids=("anyscale",),
        base_url="https://api.endpoints.anyscale.com",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="cartesia",
        label="Cartesia",
        surfaces=_SETTINGS | _VOICE,
        settings_ids=("cartesia",),
        base_url="https://api.cartesia.ai",
        api_format="cartesia",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="cloudflare",
        label="Cloudflare",
        surfaces=_SETTINGS,
        settings_ids=("cloudflare",),
    ),
    CatalogProvider(
        id="databricks",
        label="Databricks",
        surfaces=_SETTINGS | _TEXT | _EMBEDDINGS,
        settings_ids=("databricks",),
    ),
    CatalogProvider(
        id="elevenlabs",
        label="ElevenLabs",
        surfaces=_SETTINGS | _VOICE,
        settings_ids=("elevenlabs",),
    ),
    CatalogProvider(
        id="friendliai",
        label="FriendliAI",
        surfaces=_SETTINGS | _TEXT,
        settings_ids=("friendliai",),
    ),
    CatalogProvider(
        id="hume",
        label="Hume",
        surfaces=_SETTINGS | _VOICE,
        settings_ids=("hume",),
    ),
    CatalogProvider(
        id="inworld",
        label="Inworld",
        surfaces=_SETTINGS | _VOICE,
        settings_ids=("inworld",),
    ),
    CatalogProvider(
        id="lmnt",
        label="LMNT",
        surfaces=_SETTINGS | _VOICE,
        settings_ids=("lmnt",),
    ),
    CatalogProvider(
        id="neuphonic",
        label="Neuphonic",
        surfaces=_SETTINGS | _VOICE,
        settings_ids=("neuphonic",),
    ),
    CatalogProvider(
        id="nlp_cloud",
        label="NLP Cloud",
        surfaces=_SETTINGS,
        settings_ids=("nlp_cloud",),
    ),
    CatalogProvider(
        id="ollama",
        label="Ollama",
        surfaces=_SETTINGS | _TEXT,
        settings_ids=("ollama",),
    ),
    CatalogProvider(
        id="replicate",
        label="Replicate",
        surfaces=_SETTINGS | _TEXT,
        settings_ids=("replicate",),
        base_url="https://api.replicate.com",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="rime",
        label="Rime",
        surfaces=_SETTINGS | _VOICE,
        settings_ids=("rime",),
    ),
    CatalogProvider(
        # Takes the same AWS keys as Bedrock.
        id="sagemaker",
        label="SageMaker",
        surfaces=_SETTINGS,
        settings_ids=("sagemaker",),
        auth_type="aws_bedrock",
    ),
    CatalogProvider(
        id="voyage",
        label="Voyage",
        surfaces=_SETTINGS | _EMBEDDINGS,
        settings_ids=("voyage",),
    ),
    # Known to the gateway only, and offered on no page.
    CatalogProvider(
        id="atlascloud",
        label="Atlas Cloud",
        base_url="https://api.atlascloud.ai",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="devin",
        label="Devin",
        base_url="https://api.devin.ai/v1",
        api_format="openai",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="github-models",
        label="GitHub Models",
        base_url="https://models.inference.ai.azure.com",
        api_format="openai",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="kimi",
        label="Kimi (Moonshot AI)",
        aliases=("moonshot",),
        base_url="https://api.moonshot.ai/v1",
        api_format="openai",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="meta",
        label="Meta Llama",
        aliases=("llama",),
        base_url="https://api.llama.com/v1",
        api_format="openai",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="minimax",
        label="MiniMax",
        base_url="https://api.minimax.io",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="nebius",
        label="Nebius",
        base_url="https://api.studio.nebius.com",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="nodecode",
        label="NodeCode",
        base_url="https://api.nodecode.ai",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="orcarouter",
        label="OrcaRouter",
        base_url="https://api.orcarouter.ai",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="parasail",
        label="Parasail",
        base_url="https://api.parasail.io",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="qwen",
        label="Qwen (DashScope)",
        aliases=("dashscope",),
        base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        api_format="openai",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="sglang_dedicated",
        label="SGLang Dedicated",
        auth_type="custom",
        api_format="openai",
        path_prefix="/v1",
        gateway_config_only=True,
    ),
    CatalogProvider(
        id="twelvelabs",
        label="TwelveLabs",
        base_url="https://api.twelvelabs.io/v1.3",
        api_format="twelvelabs",
        gateway_config_only=True,
    ),
)

# Every entry by its ID, in the order above. Read-only.
PROVIDER_CATALOG: Mapping[str, CatalogProvider] = MappingProxyType(
    {provider.id: provider for provider in _PROVIDERS}
)


def _names() -> dict[str, str]:
    names: dict[str, str] = {}
    for provider in _PROVIDERS:
        for name in (provider.id, *provider.aliases):
            if names.setdefault(name, provider.id) != provider.id or (
                name == provider.id and PROVIDER_CATALOG[name] is not provider
            ):
                raise ValueError(f"Two providers of the catalog are named {name!r}.")
    return names


_CANONICAL_IDS: Mapping[str, str] = MappingProxyType(_names())


def get_provider_catalog() -> tuple[CatalogProvider, ...]:
    """Every provider, in the catalog's order."""
    return _PROVIDERS


def resolve_provider_alias(name: str | None) -> str | None:
    """The catalog ID of a provider, whichever place's name it is given by.

    Case and spaces around the name do not count. None for a name that no entry
    has: a provider that a customer named themselves is not in the catalog, and
    must not be taken for one that is.
    """
    if not isinstance(name, str):
        return None
    return _CANONICAL_IDS.get(name.strip().lower())


def providers_for_surface(surface: ProviderSurface) -> tuple[CatalogProvider, ...]:
    """The providers that can be used on a surface, in the catalog's order."""
    if surface not in PROVIDER_SURFACES:
        raise ValueError(
            f"Unknown surface {surface!r}. Use one of: {', '.join(PROVIDER_SURFACES)}."
        )
    return tuple(provider for provider in _PROVIDERS if surface in provider.surfaces)
