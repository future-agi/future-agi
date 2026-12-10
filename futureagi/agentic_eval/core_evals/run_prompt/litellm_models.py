import os

import structlog

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.utils.model_endpoints import (
    assert_model_config_endpoints_allowed,
    refuse_google_credential_other_than_a_service_account_key,
    refuse_platform_values,
    stored_row_as_a_call_takes_it,
    whitelist_model_config,
    without_platform_identity_fields_at_any_depth,
)
from model_hub.utils.model_key import refuse_model_without_its_own_key
from tfc.middleware.workspace_context import get_current_workspace

logger = structlog.get_logger(__name__)


class UnavailableModelError(ValueError):
    """A model is absent from the runtime catalog and custom models."""

    def __init__(self, model_name=None):
        self.model_name = model_name
        super().__init__(unavailable_model_message(model_name))


def unavailable_model_message(model_name=None):
    """User-facing catalog-miss text. Name the model whenever one was given:
    the failing model is often not the one on screen (an eval's saved judge
    model, say, while the user is looking at prompt models)."""
    if isinstance(model_name, str) and model_name.strip():
        subject = f"Model '{model_name}' is"
    else:
        subject = "The selected model is"
    return (
        f"{subject} not available in the current model catalog. "
        "It may be deprecated or retired. Please choose a supported model "
        "from the latest available models list."
    )


class MissingProviderKeyError(ValueError):
    """No key saved under Settings -> AI Providers for a provider."""

    def __init__(self, provider):
        self.provider = provider
        # Fixed, backend-authored text; safe to show to the user.
        self.user_message = missing_provider_key_message(provider)
        super().__init__(self.user_message)


class InvalidCustomModelKeyError(MissingProviderKeyError):
    """A custom model's saved credentials are blank, missing or not a string.

    Raised before any provider call, so the run never falls back to keys from
    the environment.
    """

    def __init__(self, provider, detail):
        self.provider = provider
        # ``detail`` is one of the fixed credential messages, never provider
        # output, so the combined text is safe to show to the user.
        self.user_message = f"{detail} Please update this custom model's credentials."
        ValueError.__init__(self, self.user_message)


def missing_provider_key_message(provider):
    """User-facing text naming the key to add; only a known provider id is
    echoed (a custom model's provider is free text)."""
    from model_hub.models.choices import LiteLlmModelProvider

    known = {choice.value for choice in LiteLlmModelProvider}
    name = provider if provider in known else "this model's provider"
    return f"API key not configured for {name}. Please add your API key in settings."


def provider_key_error_message(exc):
    """Return the safe user-facing message for a provider/custom-model key error."""
    user_message = getattr(exc, "user_message", None)
    if isinstance(user_message, str) and user_message:
        return user_message
    provider = getattr(exc, "provider", None)
    if str(exc):
        return str(exc)
    return missing_provider_key_message(provider)


class ModelNotInCatalog(UnavailableModelError):
    """The model is neither in the catalog nor one of the organization's
    custom models. Its text is the catalog's own (``unavailable_model_message``);
    callers that need to name the model read ``model_name``. It is an
    ``UnavailableModelError``, so handlers of either name catch it."""

    def __init__(self, model_name):
        super().__init__(model_name)

    def __reduce__(self):
        return type(self), (self.model_name,)


class StoredCredentialLookup:
    """Where the stored-credential (BYOK) resolution ended: the credential
    (``found``) or the provider and workspace it looked under. Its repr
    never shows the credential."""

    __slots__ = ("found", "value", "provider", "workspace_id")

    def __init__(self, found, value, provider, workspace_id):
        self.found = found
        self.value = value
        self.provider = provider
        self.workspace_id = workspace_id

    def __repr__(self):
        return (
            f"StoredCredentialLookup(found={self.found!r}, provider={self.provider!r})"
        )


class StoredCredentialIndex:
    """For which models ``stored_credential_lookup`` would find a stored
    credential, so that availability labels match what the runtime does:
    the organization's custom model names, and the providers whose chosen
    ApiKey row (the workspace's row, else the organization row without a
    workspace) has a key or a config. Holds no credential."""

    __slots__ = ("custom_model_names", "providers")

    def __init__(self, custom_model_names, providers):
        self.custom_model_names = frozenset(custom_model_names)
        self.providers = frozenset(providers)

    def covers(self, model_name, provider):
        return model_name in self.custom_model_names or provider in self.providers

    def __repr__(self):
        return (
            f"StoredCredentialIndex(custom_models={len(self.custom_model_names)}, "
            f"providers={sorted(self.providers)!r})"
        )


# Confirmed retired or upstream-absent model IDs hidden from pickers and
# runtime catalog selection across Prompts, Experiments, and Evals.
# Historical pricing remains in ``model_pricing._PRICING_MODELS`` so saved
# traces and cost logs continue to price accurately.
RETIRED_MODEL_IDS: frozenset[str] = frozenset(
    {
        # Retired OpenAI reasoning models (direct)
        "o4-mini",
        "o3-mini",
        "o1",
        "o1-2024-12-17",
        # Retired DeepSeek / Perplexity / Google Gemini 1.5 & expired previews
        "deepseek-coder",
        "perplexity/llama-3.1-70b-instruct",
        "perplexity/llama-3.1-8b-instruct",
        "vertex_ai/gemini-1.5-pro-002",
        "vertex_ai/gemini-1.5-flash-002",
        "vertex_ai/gemini-2.5-flash-preview-05-20",
        "gemini-1.5-pro",
        "gemini-1.5-pro-002",
        "gemini-1.5-flash",
        "gemini-1.5-flash-002",
        # Confirmed absent/retired OpenRouter upstream IDs
        "openrouter/openai/o4-mini",
        "openrouter/anthropic/claude-3-haiku",
        "openrouter/anthropic/claude-3-haiku-20240307",
        "openrouter/anthropic/claude-opus-4",
        "openrouter/anthropic/claude-sonnet-4",
        "openrouter/anthropic/claude-3.7-sonnet",
        "openrouter/google/gemini-2.5-pro",
        "openrouter/google/gemini-2.5-flash",
        "openrouter/google/gemini-2.0-flash-001",
        "openrouter/deepseek/deepseek-r1",
        "openrouter/x-ai/grok-4",
        "openrouter/x-ai/grok-3",
        "openrouter/x-ai/grok-3-mini",
        "openrouter/mistralai/mistral-large-2411",
        "openrouter/mistralai/mistral-medium-3",
        "openrouter/qwen/qwen3-235b-a22b",
    }
)


def _excluded_providers_set(exclude_providers) -> set[str]:
    if not exclude_providers:
        return set()
    if isinstance(exclude_providers, str):
        val = exclude_providers.strip().lower()
        return {val} if val else set()
    return {
        str(p).strip().lower()
        for p in exclude_providers
        if isinstance(p, str) and p.strip()
    }


class LiteLLMModelManager:
    def __init__(self, model_name, organization_id=None, exclude_providers=None):
        if exclude_providers is None:
            exclude_providers = []
        self.model_name = model_name
        self.organization_id = organization_id
        self.models = AVAILABLE_MODELS
        self.exclude_providers = exclude_providers
        self._custom_model_names: set[str] = set()
        # The provider of the credentials get_api_key last returned.
        self.credential_provider: str | None = None
        if organization_id:
            self._add_custom_models(organization_id)
            self._add_gateway_discovered_models(organization_id)
        self._remove_failed_models()

    def _add_gateway_discovered_models(self, organization_id):
        try:
            from model_hub.services.gateway_provider_keys import (
                get_discovered_models_snapshot,
            )

            discovered, authoritative_providers = get_discovered_models_snapshot(
                organization_id,
                exclude_providers=self.exclude_providers,
            )
        except Exception:
            return
        if not discovered:
            return
        base_models = list(self.models)
        if authoritative_providers:
            discovered_by_provider: dict[str, set[str]] = {}
            for entry in discovered:
                prov = str(entry.get("providers") or "").strip().lower()
                discovered_by_provider.setdefault(prov, set()).add(
                    entry["model_name"].lower()
                )
            base_models = [
                m
                for m in base_models
                if (
                    str(m.get("providers") or "").strip().lower()
                    not in authoritative_providers
                    or m.get("model_name", "").lower() in self._custom_model_names
                    or m.get("model_name", "").lower()
                    in discovered_by_provider.get(
                        str(m.get("providers") or "").strip().lower(), set()
                    )
                )
            ]
        existing = {m.get("model_name", "").lower() for m in base_models}
        additions = [
            entry
            for entry in discovered
            if entry["model_name"].lower() not in existing
        ]
        self.models = [*base_models, *additions]

    def _add_custom_models(self, organization_id):
        custom_models = CustomAIModel.objects.filter(
            organization=organization_id,
        ).values("user_model_id", "provider")

        # Convert self.models list into dict keyed by model_name
        models_dict = {m["model_name"]: m for m in self.models}
        excluded = _excluded_providers_set(self.exclude_providers)

        for model in custom_models:
            # Rename keys and add "mode"
            model_name = model.pop("user_model_id")
            providers = model.pop("provider")

            if excluded and str(providers or "").strip().lower() in excluded:
                continue

            updated_model = {
                "model_name": model_name,
                "providers": providers,
                "mode": "chat",
            }

            # Update or add the model
            models_dict[model_name] = updated_model
            self._custom_model_names.add(str(model_name).lower())

        # Convert back to list if needed
        self.models = list(models_dict.values())

    def _remove_failed_models(self):
        """Remove models that are known to fail or be deprecated"""
        failed_models = {
            # Audio preview models that are not yet supported
            # "gpt-4o-audio-preview",
            # "gpt-4o-audio-preview-2024-10-01",
            # Deprecated/unsupported Perplexity models
            "perplexity/codellama-34b-instruct",
            "perplexity/codellama-70b-instruct",
            "perplexity/pplx-7b-chat",
            "perplexity/pplx-70b-chat",
            "perplexity/pplx-7b-online",
            "perplexity/pplx-70b-online",
            "perplexity/llama-2-70b-chat",
            "perplexity/mistral-7b-instruct",
            "perplexity/mixtral-8x7b-instruct",
            "perplexity/sonar-small-chat",
            "perplexity/sonar-small-online",
            "perplexity/sonar-medium-chat",
            "perplexity/sonar-medium-online",
            # OpenAI embedding models
            "text-embedding-3-large",
            "text-embedding-3-small",
            "text-embedding-ada-002",
            # OpenAI moderation models
            "text-moderation-stable",
            "text-moderation-007",
            "text-moderation-latest",
            # OpenAI audio models (keep TTS models available)
            # "whisper-1",  # STT model - keep filtered
            # "tts-1",     # allow
            # "tts-1-hd",  # allow
            # Deprecated OpenAI image generation models
            "256-x-256/dall-e-2",
            "512-x-512/dall-e-2",
            "1024-x-1024/dall-e-2",
            "hd/1024-x-1792/dall-e-3",
            "hd/1792-x-1024/dall-e-3",
            "hd/1024-x-1024/dall-e-3",
            "standard/1024-x-1792/dall-e-3",
            "standard/1792-x-1024/dall-e-3",
            "standard/1024-x-1024/dall-e-3",
            # Deprecated Azure dall-e variants
            "azure/standard/1024-x-1024/dall-e-3",
            "azure/hd/1024-x-1024/dall-e-3",
            "azure/standard/1024-x-1792/dall-e-3",
            "azure/standard/1792-x-1024/dall-e-3",
            "azure/hd/1024-x-1792/dall-e-3",
            "azure/hd/1792-x-1024/dall-e-3",
            "azure/standard/1024-x-1024/dall-e-2",
            # Anthropic legacy models
            "claude-instant-1",
            "claude-2",
            # bedrock - Anthropic regional variants
            "eu.anthropic.claude-3-5-sonnet-20240620-v1:0",
            "eu.anthropic.claude-3-haiku-20240307-v1:0",
            "eu.anthropic.claude-3-opus-20240229-v1:0",
            # Deprecated Perplexity sonar-llama models (retired 2025-02-22)
            "perplexity/llama-3.1-sonar-huge-128k-online",
            "perplexity/llama-3.1-sonar-large-128k-online",
            "perplexity/llama-3.1-sonar-large-128k-chat",
            "perplexity/llama-3.1-sonar-small-128k-chat",
            "perplexity/llama-3.1-sonar-small-128k-online",
            *RETIRED_MODEL_IDS,
        }

        self.models = [
            model for model in self.models if model["model_name"] not in failed_models
        ]

        # Keep chat, audio, and image_generation mode models
        self.models = [
            model
            for model in self.models
            if model.get("mode") in ("chat", "audio", "stt", "tts", "image_generation")
        ]

    def set_api_key(self):
        api_key_name = None
        for model in self.models:
            if self.model_name == model.get("model_name"):
                api_key_name = model.get("api_key_name")
                break

        if api_key_name is None:
            raise ValueError(f"LiteLLMModel {self.model_name} not found")

        api_key = os.environ.get(api_key_name)
        if api_key is None:
            raise ValueError(
                f"API key not found for {model.provider.value}. Please set the {api_key_name} environment variable."
            )

        os.environ[api_key_name] = api_key

    def get_api_key(
        self,
        organization_id,
        workspace_id=None,
        provider=None,
        *,
        allow_managed=False,
        operation=None,
    ):
        """The stored credentials for a provider call. A stored openai,
        azure, bedrock or sagemaker config is cut down to the keys that
        provider needs (``whitelist_model_config``), and a stored base URL
        (openai/azure ``api_base``, a custom model's endpoint) is checked
        against the deployment's address policy, on every call, so rows saved
        before the save-time checks are covered too; EndpointBlocked (a
        ValueError with generic text) when it is refused. A stored key or
        configuration that holds a reference (such as os.environ/... or
        oidc/...) instead of a literal value is refused before anything else
        (ModelConfigurationRefused, raised: never
        treated as no credential), and so is a row that may not be a model's
        Google credential: for any provider, another kind of Google
        credential than a service-account key; for a row stored for Vertex AI
        or asked for as Vertex AI, anything other than a service-account key
        that signs in at Google's own address. Every stored row returned is
        without the
        reserved identity fields at any depth of its structure
        (``without_platform_identity_fields_at_any_depth``), whatever
        provider it was stored under. A row stored for Vertex AI or asked for
        as Vertex AI is returned as an object without a key field, or refused
        the same way when it gives no complete service-account key
        (``stored_row_as_a_call_takes_it``).

        One key: a caller that can carry a managed route passes
        ``allow_managed=True``. When no stored credential exists it then gets
        a ``ManagedRouteBinding`` from ``model_hub.services.model_route`` (or
        that module's typed refusal), never a provider key and never None.
        The binding admits nothing: each completion dispatched with it is
        admitted on its own, at the send. A stored credential always wins
        and is returned exactly as before; without ``allow_managed`` nothing
        changes."""
        lookup = self.stored_credential_lookup(organization_id, workspace_id, provider)
        if lookup.found:
            self.credential_provider = lookup.provider
            return lookup.value
        if not allow_managed:
            raise MissingProviderKeyError(lookup.provider)

        from model_hub.services.model_route import OP_RUN_PROMPT, bind_managed_route

        return bind_managed_route(
            organization_id=organization_id,
            workspace_id=lookup.workspace_id,
            model_name=self.model_name,
            provider=lookup.provider,
            operation=operation or OP_RUN_PROMPT,
            model_mode=self.model_mode(),
        )

    def stored_credential_lookup(
        self, organization_id, workspace_id=None, provider=None
    ):
        """The stored-credential resolution of ``get_api_key``, unchanged:
        the organization's custom model, else the provider's workspace key,
        else its organization key. ``found`` is False where ``get_api_key``
        used to raise "API key not configured"."""
        try:
            custom_models = CustomAIModel.objects.get(
                organization=organization_id,
                user_model_id=self.model_name,
                deleted=False,
            )
            stored = custom_models.actual_json
            refuse_platform_values(stored)
            refuse_google_credential_other_than_a_service_account_key(
                custom_models.provider, stored
            )
            refuse_google_credential_other_than_a_service_account_key(provider, stored)
            # A Vertex model's row is handed on as an object without a key
            # field that gives a service-account key, or is refused.
            stored = stored_row_as_a_call_takes_it(
                stored, custom_models.provider, provider
            )
            key_config = without_platform_identity_fields_at_any_depth(
                whitelist_model_config(custom_models.provider, stored)
            )
            # An alias removed by the whitelist cannot authorize the call.
            # Check before resolving any tenant URL.
            refuse_model_without_its_own_key(custom_models.provider, key_config)
            from model_hub.utils.custom_model_credentials import (
                custom_model_credential_error,
            )

            error = custom_model_credential_error(custom_models.provider, key_config)
            if error:
                raise InvalidCustomModelKeyError(custom_models.provider, error)
            assert_model_config_endpoints_allowed(key_config)
            return StoredCredentialLookup(
                True, key_config, custom_models.provider, workspace_id
            )
        except CustomAIModel.DoesNotExist:
            pass
        if not provider:
            provider = self.get_provider(self.model_name)

        return self._stored_provider_credential_lookup(
            organization_id, provider, workspace_id
        )

    def get_provider_api_key(self, organization_id, provider, workspace_id=None):
        """The key saved under Settings -> AI Providers for ``provider``.

        Unlike get_api_key this never consults custom models, so a model with
        its own transport (Jev's System One API) can't pick up a custom model's
        credentials by name.
        """
        lookup = self._stored_provider_credential_lookup(
            organization_id, provider, workspace_id
        )
        if not lookup.found:
            raise MissingProviderKeyError(provider)
        return lookup.value

    def _stored_provider_credential_lookup(
        self, organization_id, provider, workspace_id=None
    ):
        """Provider-only stored lookup shared by routing and the BYOK accessor."""
        if not workspace_id:
            workspace_id = self._resolve_default_workspace_id(organization_id)

        api_key_entry = self._find_api_key_entry(
            organization_id, workspace_id, provider
        )
        plain_key = None
        stored = None
        if api_key_entry is not None:
            if api_key_entry.key:
                plain_key = api_key_entry.actual_key
            else:
                stored = api_key_entry.actual_json
        else:
            from model_hub.services.gateway_provider_keys import (
                lookup_gateway_provider_credential,
            )

            plain_key, stored = lookup_gateway_provider_credential(
                organization_id, provider, workspace_id=workspace_id
            )

        if plain_key:
            refuse_platform_values(plain_key)
            refuse_google_credential_other_than_a_service_account_key(
                provider, plain_key
            )
            refuse_model_without_its_own_key(provider, plain_key)
            plain_key = stored_row_as_a_call_takes_it(plain_key, provider)
            return StoredCredentialLookup(
                True,
                without_platform_identity_fields_at_any_depth(plain_key),
                provider,
                workspace_id,
            )

        if stored:
            refuse_platform_values(stored)
            refuse_google_credential_other_than_a_service_account_key(provider, stored)
            stored = stored_row_as_a_call_takes_it(stored, provider)
            config_json = without_platform_identity_fields_at_any_depth(
                whitelist_model_config(provider, stored)
            )
            refuse_model_without_its_own_key(provider, config_json)
            assert_model_config_endpoints_allowed(config_json)
            return StoredCredentialLookup(True, config_json, provider, workspace_id)

        return StoredCredentialLookup(False, None, provider, workspace_id)

    def stored_credential_index(self, organization_id, workspace_id=None):
        """``stored_credential_lookup``'s answer for many models at once, for
        model lists: the same custom-model match, the same ApiKey row choice
        (``_find_api_key_entry``, after the same default-workspace
        resolution) and the same non-empty test (``key``, else
        ``actual_json``), plus active AI Gateway BYOK provider credentials.
        Values are only tested, never returned."""
        if not organization_id:
            return StoredCredentialIndex((), ())
        custom_model_names = CustomAIModel.objects.filter(
            organization=organization_id, deleted=False
        ).values_list("user_model_id", flat=True)
        if not workspace_id:
            workspace_id = self._resolve_default_workspace_id(organization_id)
        candidates = set(
            ApiKey.objects.filter(organization_id=organization_id).values_list(
                "provider", flat=True
            )
        )
        providers = set()
        for provider in candidates:
            entry = self._find_api_key_entry(organization_id, workspace_id, provider)
            if entry is not None and (entry.key or entry.actual_json):
                providers.add(provider)
        from model_hub.services.gateway_provider_keys import (
            get_gateway_provider_names,
        )

        providers.update(
            get_gateway_provider_names(organization_id, workspace_id=workspace_id)
        )
        return StoredCredentialIndex(custom_model_names, providers)

    def model_mode(self, model_name=None):
        """The catalog mode ("chat", "tts", ...) of a model, or None."""
        name = self.model_name if model_name is None else model_name
        for model in self.models:
            if model.get("model_name") == name:
                return model.get("mode")
        return None

    def _resolve_default_workspace_id(self, organization_id):
        try:
            org = Organization.objects.get(id=organization_id)
        except Organization.DoesNotExist:
            return None
        if not org.ws_enabled:
            return None
        try:
            return Workspace.objects.get(organization=org, is_default=True).id
        except Workspace.DoesNotExist:
            return None

    def _find_api_key_entry(self, organization_id, workspace_id, provider):
        """Workspace-scoped key wins if present; falls back to the
        org-level key (workspace unset). Keys can be saved without a
        workspace (e.g. added before a workspace was selected), so a
        strict workspace-only match would miss a key that's clearly
        configured for the org."""
        if not organization_id:
            return None

        fallback_keys = ApiKey.objects.all()
        if workspace_id:
            workspace = get_current_workspace()
            if workspace is not None and (
                str(workspace.pk) != str(workspace_id)
                or str(workspace.organization_id) != str(organization_id)
            ):
                return None
            entry = ApiKey.objects.filter(
                organization_id=organization_id,
                workspace_id=workspace_id,
                workspace__organization_id=organization_id,
                workspace__is_active=True,
                workspace__deleted=False,
                provider=provider,
            ).first()
            if entry is not None:
                return entry

            # Only an active workspace of this organization inherits its key.
            fallback_keys = ApiKey.no_workspace_objects.filter(
                organization__workspaces__pk=workspace_id,
                organization__workspaces__is_active=True,
                organization__workspaces__deleted=False,
            )

        return fallback_keys.filter(
            organization_id=organization_id,
            workspace_id__isnull=True,
            provider=provider,
        ).first()

    def get_provider(self, model_name, organization_id=None, workspace_id=None):
        provider = None

        for model in self.models:
            if model_name == model.get("model_name"):
                provider = model.get("providers")
                return provider

        try:
            custom_models = CustomAIModel.objects.get(
                organization=organization_id,
                workspace=workspace_id,
                user_model_id=model_name,
            )

            return custom_models.provider

        except CustomAIModel.MultipleObjectsReturned:
            raise ValueError(
                f"Multiple custom models found for {model_name} for organization {organization_id} and workspace {workspace_id}"
            ) from None

        except CustomAIModel.DoesNotExist:
            raise ModelNotInCatalog(model_name) from None

    def get_model_by_provider(self, provider):
        model_name = []
        for model in self.models:
            if provider == model.get("providers"):
                model_name.append(model.get("model_name"))

        return model_name
