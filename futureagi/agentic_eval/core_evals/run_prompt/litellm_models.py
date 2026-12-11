import os

import structlog
from django.db.models import BooleanField, Case, Q, Value, When

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from tfc.middleware.workspace_context import (
    get_current_workspace,
    no_workspace_access_bound,
)

logger = structlog.get_logger(__name__)

_CONFIGURED_API_KEY_Q = Q(key__regex=r"^(?!\s*$).+") | Q(
    config_json__regex=r"^(?!(\s*|{}|null)$).+"
)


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


def missing_provider_key_message(provider):
    """User-facing text naming the key to add; only a known provider id is
    echoed (a custom model's provider is free text)."""
    from model_hub.models.choices import LiteLlmModelProvider

    known = {choice.value for choice in LiteLlmModelProvider}
    name = provider if provider in known else "this model's provider"
    return f"API key not configured for {name}. Please add your API key in settings."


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


class InvalidProviderKeyError(MissingProviderKeyError):
    """A provider key saved in settings has no usable credentials of its kind.

    Raised before any provider call, so the run never falls back to keys from
    the environment.
    """

    def __init__(self, provider, detail):
        self.provider = provider
        # ``detail`` is one of the fixed credential messages, so the combined
        # text is safe to show to the user.
        self.user_message = f"{detail} Please update this provider's key in settings."
        ValueError.__init__(self, self.user_message)


def provider_key_error_message(error):
    """User-facing text for a MissingProviderKeyError, from fixed templates.

    A custom model with unusable saved credentials asks for those to be
    updated; any other names the provider key to add in settings.
    """
    if isinstance(error, (InvalidCustomModelKeyError, InvalidProviderKeyError)):
        return error.user_message
    return missing_provider_key_message(error.provider)


class LiteLLMModelManager:
    def __init__(self, model_name, organization_id=None, exclude_providers=None):
        if exclude_providers is None:
            exclude_providers = []
        self.model_name = model_name
        self.organization_id = organization_id
        self.models = AVAILABLE_MODELS
        self.exclude_providers = exclude_providers
        # The provider of the credentials get_api_key last returned.
        self.credential_provider: str | None = None
        # The saved provider key entry the last get_api_key call resolved to;
        # None when it used a custom model's credentials.
        self.api_key_entry = None
        if organization_id:
            self._add_custom_models(organization_id)
        self._remove_failed_models()

    def _add_custom_models(self, organization_id):
        custom_models = CustomAIModel.objects.filter(
            organization=organization_id,
        ).values("user_model_id", "provider")

        # Convert self.models list into dict keyed by model_name
        models_dict = {m["model_name"]: m for m in self.models}

        for model in custom_models:
            # Rename keys and add "mode"
            model_name = model.pop("user_model_id")
            providers = model.pop("provider")

            if self.exclude_providers and providers in self.exclude_providers:
                continue

            updated_model = {
                "model_name": model_name,
                "providers": providers,
                "mode": "chat",
            }

            # Update or add the model
            models_dict[model_name] = updated_model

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

    def get_api_key(self, organization_id, workspace_id=None, provider=None):
        self.api_key_entry = None
        try:
            custom_models = CustomAIModel.objects.get(
                organization=organization_id,
                user_model_id=self.model_name,
                deleted=False,
            )
        except CustomAIModel.DoesNotExist:
            pass
        else:
            from model_hub.utils.custom_model_credentials import (
                custom_model_credential_error,
            )

            credentials = custom_models.actual_json
            error = custom_model_credential_error(custom_models.provider, credentials)
            if error:
                raise InvalidCustomModelKeyError(custom_models.provider, error)
            # Callers that build the provider call themselves (the evaluator)
            # use the provider these credentials were saved for.
            self.credential_provider = custom_models.provider
            return credentials
        if not provider:
            provider = self.get_provider(self.model_name)

        credentials = self.get_provider_api_key(organization_id, provider, workspace_id)
        self.credential_provider = provider
        return credentials

    def get_provider_api_key(self, organization_id, provider, workspace_id=None):
        """The key saved under Settings -> AI Providers for ``provider``.

        Unlike get_api_key this never consults custom models, so a model with
        its own transport (Jev's System One API) can't pick up a custom model's
        credentials by name.
        """
        if not workspace_id:
            workspace_id = self._resolve_default_workspace_id(organization_id)

        api_key_entry = self._find_api_key_entry(
            organization_id, workspace_id, provider
        )
        if api_key_entry is None:
            raise MissingProviderKeyError(provider)
        self.api_key_entry = api_key_entry

        if api_key_entry.key:
            from model_hub.utils.custom_model_credentials import (
                plain_key_credential_error,
            )

            # Vertex AI, AWS and Azure keys are JSON; a plain string saved for
            # them is never a usable credential of their own.
            error = plain_key_credential_error(
                api_key_entry.provider or provider, api_key_entry.actual_key
            )
            if error:
                raise InvalidProviderKeyError(provider, error)
            return api_key_entry.actual_key

        if api_key_entry.actual_json:
            from model_hub.utils.custom_model_credentials import (
                custom_model_credential_error,
            )

            # A JSON key must hold its provider's own credentials; otherwise
            # the call would run on whatever the environment provides.
            credentials = api_key_entry.actual_json
            error = custom_model_credential_error(
                api_key_entry.provider or provider, credentials
            )
            if error:
                raise InvalidProviderKeyError(provider, error)
            return credentials

        raise MissingProviderKeyError(provider)

    @staticmethod
    def _resolve_default_workspace_id(organization_id):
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

    @classmethod
    def get_available_providers(cls, organization_id, workspace_id=None) -> set[str]:
        """Return providers with a configured saved key for this scope.

        Uses the same workspace-first, organization-second precedence and
        active-workspace checks as ``_find_api_key_entry`` without fetching
        or exposing key material.
        """
        if not organization_id:
            return set()

        has_key_expr = Case(
            When(_CONFIGURED_API_KEY_Q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )

        if not workspace_id:
            if no_workspace_access_bound():
                return set()
            workspace_id = cls._resolve_default_workspace_id(organization_id)

        if workspace_id:
            workspace = get_current_workspace()
            if workspace is not None and (
                str(workspace.pk) != str(workspace_id)
                or str(workspace.organization_id) != str(organization_id)
            ):
                return set()

            workspace_rows = (
                ApiKey.objects.filter(
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                    workspace__organization_id=organization_id,
                    workspace__is_active=True,
                    workspace__deleted=False,
                )
                .annotate(has_key=has_key_expr)
                .values_list("provider", "has_key")
            )
            org_rows = (
                ApiKey.no_workspace_objects.filter(
                    organization_id=organization_id,
                    workspace_id__isnull=True,
                    organization__workspaces__pk=workspace_id,
                    organization__workspaces__is_active=True,
                    organization__workspaces__deleted=False,
                )
                .annotate(has_key=has_key_expr)
                .values_list("provider", "has_key")
            )
            resolved: dict[str, bool] = {}
            for provider, has_key in workspace_rows:
                resolved.setdefault(provider, bool(has_key))
            for provider, has_key in org_rows:
                resolved.setdefault(provider, bool(has_key))
            return {provider for provider, has_key in resolved.items() if has_key}

        org_rows = (
            ApiKey.objects.filter(
                organization_id=organization_id,
                workspace_id__isnull=True,
            )
            .annotate(has_key=has_key_expr)
            .values_list("provider", "has_key")
        )
        resolved = {}
        for provider, has_key in org_rows:
            resolved.setdefault(provider, bool(has_key))
        return {provider for provider, has_key in resolved.items() if has_key}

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
            raise UnavailableModelError(model_name) from None

    def get_model_by_provider(self, provider):
        model_name = []
        for model in self.models:
            if provider == model.get("providers"):
                model_name.append(model.get("model_name"))

        return model_name
