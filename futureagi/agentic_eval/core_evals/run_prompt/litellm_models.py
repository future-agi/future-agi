import os

from django.db.models import Q

import structlog

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.available_models import AVAILABLE_MODELS
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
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
    def __init__(
        self,
        model_name,
        organization_id=None,
        exclude_providers=None,
        workspace_id=None,
    ):
        if exclude_providers is None:
            exclude_providers = []
        self.model_name = model_name
        self.organization_id = organization_id
        self.workspace_id = workspace_id
        self.models = AVAILABLE_MODELS
        self.exclude_providers = exclude_providers
        # The provider of the credentials get_api_key last returned.
        self.credential_provider: str | None = None
        # The saved provider key entry the last get_api_key call resolved to;
        # None when it used a custom model's credentials.
        self.api_key_entry = None
        # The CustomAIModel row resolved during this manager's lookups, plus a
        # per-instance cache (misses included) so repeated calls don't re-query.
        self.resolved_custom_model = None
        self._custom_model_cache: dict[tuple[str, str, str], object] = {}
        self._custom_model_names: dict[tuple[str, str], set[str]] = {}
        self._remove_failed_models()
        self._catalog_models = list(self.models)
        if organization_id:
            self._add_custom_models(organization_id, workspace_id=workspace_id)
            self._remove_failed_models()

    def _add_custom_models(self, organization_id, workspace_id=None):
        resolved_workspace_id, allowed = self._resolve_workspace_scope(
            organization_id, workspace_id
        )
        if not allowed:
            return

        workspace = get_current_workspace()
        base_models = (
            CustomAIModel.no_workspace_objects.all()
            if workspace is not None
            else CustomAIModel.objects.all()
        )
        if resolved_workspace_id:
            rows = list(
                base_models.filter(
                    Q(
                        organization_id=organization_id,
                        workspace_id=resolved_workspace_id,
                        workspace__organization_id=organization_id,
                        workspace__is_active=True,
                        workspace__deleted=False,
                        deleted=False,
                    )
                    | Q(
                        organization_id=organization_id,
                        workspace_id__isnull=True,
                        organization__workspaces__pk=resolved_workspace_id,
                        organization__workspaces__is_active=True,
                        organization__workspaces__deleted=False,
                        deleted=False,
                    )
                )
                .distinct()
                .values("user_model_id", "provider", "workspace_id")
            )
            # Org-level rows first so workspace-scoped rows take precedence.
            rows.sort(key=lambda r: r["workspace_id"] is not None)
            custom_models = rows
        else:
            custom_models = list(
                base_models.filter(
                    organization_id=organization_id,
                    workspace_id__isnull=True,
                    deleted=False,
                ).values("user_model_id", "provider", "workspace_id")
            )

        scope_key = (str(organization_id), str(resolved_workspace_id or ""))
        self._custom_model_names[scope_key] = {
            m["user_model_id"] for m in custom_models
        }

        # Convert self.models list into dict keyed by model_name
        models_dict = {m["model_name"]: m for m in self.models}

        for model in custom_models:
            # Rename keys and add "mode"
            model_name = model["user_model_id"]
            providers = model["provider"]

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

    def _resolve_workspace_scope(self, organization_id, workspace_id):
        """Return ``(resolved_workspace_id, allowed)`` for a credential lookup.

        An explicit ``workspace_id`` (or ``self.workspace_id``) is honoured as
        given, rejecting any mismatch with an ambient request workspace. When
        no workspace is passed, an ambient workspace of the same organization
        wins; otherwise the organization's default workspace is used unless the
        request is marked ``no_workspace_access``.
        """
        workspace = get_current_workspace()
        effective_workspace_id = workspace_id or self.workspace_id

        if workspace is not None:
            if str(workspace.organization_id) != str(organization_id):
                return None, False
            if effective_workspace_id:
                if str(workspace.pk) != str(effective_workspace_id):
                    return None, False
                return effective_workspace_id, True
            return workspace.pk, True

        from tfc.middleware.workspace_context import no_workspace_access_bound

        if no_workspace_access_bound():
            return None, False

        if not effective_workspace_id:
            effective_workspace_id = self._resolve_default_workspace_id(organization_id)

        return effective_workspace_id, True

    def _query_custom_model(self, organization_id, resolved_workspace_id, target_model):
        cache_key = (
            str(organization_id),
            str(resolved_workspace_id or ""),
            str(target_model),
        )
        if cache_key in self._custom_model_cache:
            return self._custom_model_cache[cache_key]

        scope_key = (str(organization_id), str(resolved_workspace_id or ""))
        known_names = self._custom_model_names.get(scope_key)
        if known_names is not None and target_model not in known_names:
            self._custom_model_cache[cache_key] = None
            return None

        workspace = get_current_workspace()
        base_models = (
            CustomAIModel.no_workspace_objects.all()
            if workspace is not None
            else CustomAIModel.objects.all()
        )
        if resolved_workspace_id:
            matches = list(
                base_models.filter(
                    Q(
                        organization_id=organization_id,
                        workspace_id=resolved_workspace_id,
                        workspace__organization_id=organization_id,
                        workspace__is_active=True,
                        workspace__deleted=False,
                        user_model_id=target_model,
                        deleted=False,
                    )
                    | Q(
                        organization_id=organization_id,
                        workspace_id__isnull=True,
                        organization__workspaces__pk=resolved_workspace_id,
                        organization__workspaces__is_active=True,
                        organization__workspaces__deleted=False,
                        user_model_id=target_model,
                        deleted=False,
                    )
                ).distinct()
            )
            # Prefer workspace-scoped row over org-level fallback.
            matches.sort(key=lambda m: m.workspace_id is None)
            result = matches[0] if matches else None
        else:
            result = base_models.filter(
                organization_id=organization_id,
                workspace_id__isnull=True,
                user_model_id=target_model,
                deleted=False,
            ).first()

        self._custom_model_cache[cache_key] = result
        return result

    def _find_custom_model(self, organization_id, workspace_id, model_name=None):
        """Workspace-scoped custom model wins if present; falls back to an
        org-level custom model (workspace unset) only for an active workspace
        of the same organization."""
        target_model = self.model_name if model_name is None else model_name
        if not organization_id or not target_model:
            return None

        resolved_workspace_id, allowed = self._resolve_workspace_scope(
            organization_id, workspace_id
        )
        if not allowed:
            return None

        return self._query_custom_model(
            organization_id, resolved_workspace_id, target_model
        )

    def get_api_key(self, organization_id, workspace_id=None, provider=None):
        self.api_key_entry = None
        effective_workspace_id = workspace_id or self.workspace_id
        resolved_workspace_id = effective_workspace_id
        allowed = True
        custom_model = None

        if organization_id:
            resolved_workspace_id, allowed = self._resolve_workspace_scope(
                organization_id, effective_workspace_id
            )
            if allowed and self.model_name:
                custom_model = self._query_custom_model(
                    organization_id, resolved_workspace_id, self.model_name
                )

        if custom_model is not None:
            from model_hub.utils.custom_model_credentials import (
                custom_model_credential_error,
            )

            self.resolved_custom_model = custom_model
            credentials = custom_model.actual_json
            error = custom_model_credential_error(custom_model.provider, credentials)
            if error:
                raise InvalidCustomModelKeyError(custom_model.provider, error)
            # Callers that build the provider call themselves (the evaluator)
            # use the provider these credentials were saved for.
            self.credential_provider = custom_model.provider
            return credentials

        if not provider:
            provider_workspace_id = (
                resolved_workspace_id if allowed else effective_workspace_id
            )
            provider = self.get_provider(
                self.model_name,
                organization_id=organization_id,
                workspace_id=provider_workspace_id,
            )

        if not allowed:
            raise MissingProviderKeyError(provider)

        credentials = self.get_provider_api_key(
            organization_id, provider, resolved_workspace_id
        )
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

    @staticmethod
    def _lookup_model_provider(models, model_name):
        for model in models:
            if isinstance(model, dict) and model_name == model.get("model_name"):
                return model.get("providers")
        return None

    def get_provider(self, model_name, organization_id=None, workspace_id=None):
        effective_workspace_id = workspace_id or self.workspace_id
        effective_organization_id = organization_id or self.organization_id

        if effective_organization_id and (
            effective_workspace_id or organization_id is not None
        ):
            custom_model = self._find_custom_model(
                effective_organization_id,
                effective_workspace_id,
                model_name=model_name,
            )
            if custom_model is not None and (
                not self.exclude_providers
                or custom_model.provider not in self.exclude_providers
            ):
                return custom_model.provider

            provider = self._lookup_model_provider(self._catalog_models, model_name)
            if provider is not None:
                return provider

            raise UnavailableModelError(model_name)

        provider = self._lookup_model_provider(self.models, model_name)
        if provider is not None:
            return provider

        custom_model = self._find_custom_model(
            organization_id, workspace_id, model_name=model_name
        )
        if custom_model is not None:
            return custom_model.provider

        raise UnavailableModelError(model_name)

    def get_model_by_provider(self, provider):
        model_name = []
        for model in self.models:
            if provider == model.get("providers"):
                model_name.append(model.get("model_name"))

        return model_name
