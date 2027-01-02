import os
import re
from collections.abc import Iterable
from typing import Any

import structlog
from django.core.exceptions import ValidationError
from django.db.models import BooleanField, Case, F, Q, Value, When

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from agentic_eval.core_evals.run_prompt.available_models import (
    AVAILABLE_MODELS,
    RETIRED_MODELS,
)
from model_hub.models.api_key import ApiKey
from model_hub.models.custom_models import CustomAIModel
from model_hub.services.provider_key_auth import SHORT_CIRCUIT_THRESHOLD
from tfc.middleware.workspace_context import (
    get_current_workspace,
    no_workspace_access_bound,
)

logger = structlog.get_logger(__name__)

_CONFIGURED_API_KEY_Q = Q(key__regex=r"^(?!\s*$).+") | Q(
    config_json__regex=r"^(?!(\s*|{}|null)$).+"
)
_AUTH_REJECTED_API_KEY_Q = Q(
    auth_error_class__regex=r"^(?!\s*$).+",
    auth_failure_count__gte=SHORT_CIRCUIT_THRESHOLD,
)


class UnavailableModelError(ValueError):
    """A model is absent from the runtime catalog and custom models."""

    def __init__(self, model_name=None):
        self.model_name = model_name
        super().__init__(unavailable_model_message(model_name))


class ModelNotInCatalog(UnavailableModelError):
    """The model is neither in the catalog nor one of the organization's
    custom models. Its text is the catalog's own (``unavailable_model_message``);
    callers that need to name the model read ``model_name``. It is an
    ``UnavailableModelError``, so handlers of either name catch it."""

    def __init__(self, model_name):
        super().__init__(model_name)

    def __reduce__(self):
        return type(self), (self.model_name,)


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


def provider_key_error_message(error):
    """User-facing text for a MissingProviderKeyError, from fixed templates.

    A custom model with unusable saved credentials asks for those to be
    updated; any other names the provider key to add in settings.
    """
    if isinstance(error, (InvalidCustomModelKeyError, InvalidProviderKeyError)):
        return error.user_message
    return missing_provider_key_message(error.provider)


_GATEWAY_UNPREFIXED_PROVIDERS = {
    "openai": "openai",
    "anthropic": "anthropic",
}
_GATEWAY_PREFIX_TO_CATALOG_PREFIX = {
    "google": ("gemini", "gemini/"),
    "gemini": ("gemini", "gemini/"),
    "vertex": ("vertex_ai", "vertex_ai/"),
    "vertex_ai": ("vertex_ai", "vertex_ai/"),
}


def resolve_scoped_custom_model(
    organization_id, model_name, workspace_id=None
) -> CustomAIModel | None:
    """Resolve a CustomAIModel strictly within ``workspace_id`` (+ legacy NULL rows).

    Prefers an explicit workspace-scoped row over a legacy ``workspace=None``
    row and never returns a model saved in a sibling workspace. When no
    workspace context is supplied or active in thread-local middleware, falls
    back to organization-level resolution (preferring ``workspace=None`` first).
    """
    if not organization_id or not model_name:
        return None
    effective_ws = workspace_id
    if effective_ws is None:
        from tfc.middleware.workspace_context import get_current_workspace

        current_ws = get_current_workspace()
        effective_ws = getattr(current_ws, "id", current_ws)
    if effective_ws is not None:
        matches = list(
            CustomAIModel.no_workspace_objects.filter(
                Q(workspace_id=effective_ws) | Q(workspace__isnull=True),
                organization_id=organization_id,
                user_model_id=model_name,
                deleted=False,
            )[:2]
        )
        if not matches:
            return None
        for row in matches:
            if row.workspace_id is not None and str(row.workspace_id) == str(
                effective_ws
            ):
                return row
        return matches[0]
    matches = list(
        CustomAIModel.no_workspace_objects.filter(
            organization_id=organization_id,
            user_model_id=model_name,
            deleted=False,
        ).order_by(F("workspace_id").asc(nulls_first=True))[:2]
    )
    return matches[0] if matches else None


RETIRED_MODEL_IDS: frozenset[str] = frozenset(
    {
        "openrouter/openai/o3",
        "openrouter/anthropic/claude-3-haiku",
        "openrouter/google/gemini-pro-1.5",
    }
)
_RETIRED_MODEL_IDS_LOWER: frozenset[str] = frozenset(
    m.lower() for m in RETIRED_MODEL_IDS
)


def openrouter_chat_model_names(models: Iterable[Any]) -> frozenset[str]:
    """Return all ``openrouter/...`` chat model IDs present in ``models``."""
    names: set[str] = set()
    for entry in models:
        if not isinstance(entry, dict):
            continue
        name = entry.get("model_name")
        if (
            isinstance(name, str)
            and name.startswith("openrouter/")
            and entry.get("mode") == "chat"
        ):
            names.add(name)
    return frozenset(names)


def has_openrouter_catalog_route(
    models: Iterable[Any],
    model_name: Any,
    model_mode: Any,
    *,
    provider: str | None = None,
    excluded_providers: Iterable[str] = (),
) -> bool:
    """Return True when ``model_name`` is a non-OpenRouter slash-prefixed chat
    model with an explicit ``openrouter/<model_name>`` chat entry in ``models``
    (or in a precomputed ``openrouter_chat_model_names`` set).
    """
    if not isinstance(model_name, str) or "/" not in model_name:
        return False
    if model_name.startswith("openrouter/"):
        return False
    if provider is not None and str(provider).strip().lower() == "openrouter":
        return False
    if any(str(p).strip().lower() == "openrouter" for p in excluded_providers if p):
        return False
    if model_mode != "chat":
        return False
    target = f"openrouter/{model_name}"
    if isinstance(models, (set, frozenset)):
        return target in models
    return any(
        isinstance(entry, dict)
        and entry.get("model_name") == target
        and entry.get("mode") == "chat"
        for entry in models
    )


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
        bundled = [m for m in AVAILABLE_MODELS if isinstance(m, dict)]
        self.models: list[Any] = [
            m
            for m in bundled
            if str(m.get("model_name") or "").strip().lower()
            not in _RETIRED_MODEL_IDS_LOWER
        ]
        # Rows hidden from new choices (retired ids, and bundled ids an
        # authoritative provider listing no longer has). A saved prompt,
        # experiment or eval that names one still resolves it.
        self._hidden_models: list[Any] = [
            m
            for m in bundled
            if str(m.get("model_name") or "").strip().lower()
            in _RETIRED_MODEL_IDS_LOWER
        ]
        # Not in RETIRED_MODEL_IDS: a customer whose own listing at the provider
        # has one of these is still offered it.
        self._hidden_models.extend(RETIRED_MODELS)
        self.exclude_providers = exclude_providers
        # The provider of the credentials get_api_key last returned.
        self.credential_provider: str | None = None
        # Canonical model name resolved by get_provider / get_api_key when
        # a provider-prefixed gateway alias or OpenRouter fallback is matched.
        self.resolved_model_name: str | None = None
        # The saved provider key entry the last get_api_key call resolved to;
        # None when it used a custom model's credentials.
        self.api_key_entry = None
        if organization_id:
            self._merge_discovered_models(organization_id, workspace_id=workspace_id)
            self._add_custom_models(organization_id, workspace_id=workspace_id)
        self._remove_failed_models()

    def find_hidden_model(self, model_name):
        """The catalog row of an id hidden from new choices (retired, or
        dropped by an authoritative provider listing), or None. Only saved
        references are resolved through it; pickers list ``self.models``."""
        if not isinstance(model_name, str) or not model_name.strip():
            return None
        wanted = model_name.strip().lower()
        for model in self._hidden_models:
            if (
                isinstance(model, dict)
                and str(model.get("model_name") or "").strip().lower() == wanted
            ):
                return model
        return None

    def _excluded_provider_set(self) -> set[str]:
        if not self.exclude_providers:
            return set()
        if isinstance(self.exclude_providers, str):
            return {self.exclude_providers.strip().lower()}
        return {str(p).strip().lower() for p in self.exclude_providers if p}

    def _merge_discovered_models(self, organization_id, workspace_id=None):
        """Merge live discovered provider models and prune stale bundled entries
        for any provider backed by an authoritative synced catalog."""
        try:
            from django.core.exceptions import ImproperlyConfigured
            from django.db import DatabaseError

            from model_hub.services.gateway_provider_keys import (
                get_discovered_models_snapshot,
            )
        except ImportError:
            return

        try:
            discovered, authoritative_providers = get_discovered_models_snapshot(
                organization_id,
                workspace_id=workspace_id,
                exclude_providers=self.exclude_providers,
            )
        except (
            DatabaseError,
            ImproperlyConfigured,
            LookupError,
            OSError,
            RuntimeError,
        ):
            return

        if not discovered and not authoritative_providers:
            return

        existing_by_name = {
            m.get("model_name"): m for m in self.models if isinstance(m, dict)
        }
        # A provider lists "tts-1" where the bundled row is "openai/tts-1". That
        # is one model: it keeps the bundled name and row, which has the voices,
        # and a saved reference to the bare id still resolves.
        listed: list[Any] = []
        for entry in discovered:
            name = entry.get("model_name")
            bundled = existing_by_name.get(f"{entry.get('providers')}/{name}")
            if bundled is not None and name not in existing_by_name:
                self._hidden_models.append({**bundled, "model_name": name})
                entry = {**entry, "model_name": bundled["model_name"]}
            listed.append(entry)
        discovered = listed

        merged: list[Any] = []
        seen: set[str] = set()

        discovered_names = {
            entry.get("model_name") for entry in discovered if isinstance(entry, dict)
        }
        for model in self.models:
            if not isinstance(model, dict):
                continue
            provider = str(model.get("providers") or "").strip().lower()
            if provider in authoritative_providers:
                # Superseded by the provider's own listing: kept only so a
                # saved reference still resolves.
                if model.get("model_name") not in discovered_names:
                    self._hidden_models.append(model)
                continue
            name = model.get("model_name")
            if name:
                seen.add(name)
            merged.append(model)

        for entry in discovered:
            name = entry.get("model_name")
            if not name or name in seen:
                continue
            seen.add(name)
            bundled = existing_by_name.get(name)
            if bundled is not None:
                enriched = {**bundled, **entry}
                for key in (
                    "best_for",
                    "use_case",
                    "cutoff",
                    "rate_limits",
                    "latency",
                ):
                    if bundled.get(key) and key not in entry:
                        enriched[key] = bundled[key]
                if bundled.get("pricing") and not entry.get("pricing"):
                    enriched["pricing"] = bundled["pricing"]
                merged.append(enriched)
            else:
                if entry.get("mode") == "tts":
                    # A dated id ("tts-1-1106") has the voices of its base model.
                    base = re.sub(r"-(?:\d{4}|\d{4}-\d{2}-\d{2})$", "", name)
                    base_row = existing_by_name.get(base) or existing_by_name.get(
                        f"{entry.get('providers')}/{base}"
                    )
                    if base_row is not None:
                        entry = {
                            "supported_voices": base_row.get("supported_voices", []),
                            "supported_formats": base_row.get("supported_formats", []),
                            **entry,
                        }
                merged.append(entry)

        self.models = merged

    def _org_has_provider_credentials(
        self, organization_id, provider: str, workspace_id=None
    ) -> bool:
        if not organization_id or not provider:
            return False
        effective_ws = workspace_id or self._resolve_default_workspace_id(
            organization_id
        )
        if (
            self._find_api_key_entry(organization_id, effective_ws, provider)
            is not None
        ):
            return True
        try:
            from model_hub.services.gateway_provider_keys import (
                lookup_gateway_provider_credential,
            )

            gw_key, gw_cfg = lookup_gateway_provider_credential(
                organization_id, provider, workspace_id=effective_ws
            )
            return bool(gw_key or gw_cfg)
        except (ImportError, OSError, RuntimeError, ValueError):
            return False

    def resolve_model_alias(
        self, model_name, organization_id=None, workspace_id=None
    ) -> tuple[str, str] | None:
        """Resolve ``model_name`` against the catalog, gateway-prefixed aliases
        (e.g. ``openai/gpt-4o-mini``), and OpenRouter slugs.

        Returns ``(provider, canonical_model_name)`` or ``None`` if unmatched.
        """
        if not isinstance(model_name, str) or not model_name.strip():
            return None

        excluded = self._excluded_provider_set()
        org_id = organization_id or self.organization_id
        ws_id = workspace_id or self.workspace_id

        for model in self.models:
            if model_name == model.get("model_name"):
                provider_name = model.get("providers")
                if isinstance(provider_name, str) and provider_name:
                    return provider_name, model_name

        # A saved reference to an id hidden from new choices still resolves.
        hidden = self.find_hidden_model(model_name)
        if hidden is not None:
            provider_name = hidden.get("providers")
            if (
                isinstance(provider_name, str)
                and provider_name
                and provider_name.strip().lower() not in excluded
            ):
                return provider_name, hidden.get("model_name")

        if (
            model_name.startswith("openrouter/")
            and "/" in model_name[len("openrouter/") :]
            and "openrouter" not in excluded
        ):
            return "openrouter", model_name

        if "/" not in model_name:
            return None

        prefix, rest = model_name.split("/", 1)
        prefix_lower = prefix.strip().lower()
        rest = rest.strip()
        if not prefix_lower or not rest:
            return None

        matched_provider: str | None = None
        matched_name: str | None = None

        if prefix_lower in _GATEWAY_UNPREFIXED_PROVIDERS:
            expected = _GATEWAY_UNPREFIXED_PROVIDERS[prefix_lower]
            for model in self.models:
                if (
                    model.get("model_name") == rest
                    and str(model.get("providers") or "").lower() == expected
                ):
                    matched_provider = expected
                    matched_name = rest
                    break
        elif prefix_lower in _GATEWAY_PREFIX_TO_CATALOG_PREFIX:
            expected, cat_prefix = _GATEWAY_PREFIX_TO_CATALOG_PREFIX[prefix_lower]
            candidate = f"{cat_prefix}{rest}"
            for model in self.models:
                if (
                    model.get("model_name") == candidate
                    and str(model.get("providers") or "").lower() == expected
                ):
                    matched_provider = expected
                    matched_name = candidate
                    break

        openrouter_candidate = f"openrouter/{model_name}"
        has_openrouter_catalog = any(
            m.get("model_name") == openrouter_candidate for m in self.models
        )

        if matched_provider and matched_name:
            if (
                org_id
                and "openrouter" not in excluded
                and not self._org_has_provider_credentials(
                    org_id, matched_provider, ws_id
                )
                and self._org_has_provider_credentials(org_id, "openrouter", ws_id)
            ):
                return "openrouter", openrouter_candidate
            return matched_provider, matched_name

        if "openrouter" not in excluded and (
            has_openrouter_catalog
            or (
                org_id
                and self._org_has_provider_credentials(org_id, "openrouter", ws_id)
            )
        ):
            return "openrouter", openrouter_candidate

        return None

    def _add_custom_models(self, organization_id, workspace_id=None):
        effective_ws = workspace_id if workspace_id is not None else self.workspace_id
        if effective_ws is None:
            from tfc.middleware.workspace_context import get_current_workspace

            current_ws = get_current_workspace()
            effective_ws = getattr(current_ws, "id", current_ws)
        qs = CustomAIModel.no_workspace_objects.filter(
            organization=organization_id,
            deleted=False,
        )
        if effective_ws is not None:
            qs = qs.filter(Q(workspace_id=effective_ws) | Q(workspace__isnull=True))
        custom_models = qs.values("user_model_id", "provider")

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
        # Hidden rows answer saved references only; a denied id stays denied.
        self._hidden_models = [
            model
            for model in self._hidden_models
            if model.get("model_name") not in failed_models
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
        self.uses_gateway_provider_key = False
        effective_ws = workspace_id if workspace_id is not None else self.workspace_id
        custom_models = resolve_scoped_custom_model(
            organization_id,
            self.model_name,
            workspace_id=effective_ws,
        )
        if custom_models is not None:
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
            provider = self.get_provider(
                self.model_name,
                organization_id=organization_id,
                workspace_id=workspace_id,
            )

        try:
            credentials = self.get_provider_api_key(
                organization_id, provider, workspace_id
            )
        except MissingProviderKeyError:
            if has_openrouter_catalog_route(
                self.models,
                self.model_name,
                self.model_mode(),
                provider=provider,
                excluded_providers=self._excluded_provider_set(),
            ) and self._org_has_provider_credentials(
                organization_id, "openrouter", workspace_id
            ):
                provider = "openrouter"
                self.resolved_model_name = f"openrouter/{self.model_name}"
                credentials = self.get_provider_api_key(
                    organization_id, provider, workspace_id
                )
            else:
                raise
        self.credential_provider = provider
        return credentials

    def stored_credential_lookup(
        self, organization_id, workspace_id=None, provider=None
    ):
        """``get_api_key``'s stored-credential resolution as an answer instead
        of a raise: ``found`` is False exactly where ``get_api_key`` raises
        ``MissingProviderKeyError`` for a missing key, with the provider it
        looked for and the workspace it looked under. Saved credentials that
        are unusable (``InvalidCustomModelKeyError``,
        ``InvalidProviderKeyError``) still raise."""
        try:
            value = self.get_api_key(organization_id, workspace_id, provider)
        except (InvalidCustomModelKeyError, InvalidProviderKeyError):
            raise
        except MissingProviderKeyError as error:
            looked_under = workspace_id or self._resolve_default_workspace_id(
                organization_id
            )
            return StoredCredentialLookup(False, None, error.provider, looked_under)
        return StoredCredentialLookup(
            True, value, self.credential_provider, workspace_id
        )

    def model_mode(self, model_name=None):
        """The catalog mode ("chat", "tts", ...) of a model, or None."""
        name = self.model_name if model_name is None else model_name
        for model in self.models:
            if isinstance(model, dict) and model.get("model_name") == name:
                return model.get("mode")
        return None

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
            from model_hub.services.gateway_provider_keys import (
                lookup_gateway_provider_credential,
            )

            gw_plain_key, gw_config_json = lookup_gateway_provider_credential(
                organization_id, provider, workspace_id=workspace_id
            )
            if gw_plain_key:
                self.uses_gateway_provider_key = True
                return gw_plain_key
            if gw_config_json:
                self.uses_gateway_provider_key = True
                return gw_config_json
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
        except (Organization.DoesNotExist, ValueError, ValidationError):
            return None
        if not org.ws_enabled:
            return None
        try:
            return Workspace.objects.get(organization=org, is_default=True).id
        except Workspace.DoesNotExist:
            return None

    @classmethod
    def resolve_effective_workspace_id(cls, organization_id, workspace_id=None):
        """Return ``workspace_id`` if given, else the organization's default
        workspace ID when workspace access is not explicitly unbound.

        Matches ``get_provider_api_key`` / ``get_available_providers`` so
        managed-route calls with ``workspace_id=None`` pass a concrete
        workspace ID to ``CloudGatewayRouting`` while keeping unbound-member
        isolation intact.
        """
        if workspace_id:
            return workspace_id
        if not organization_id or no_workspace_access_bound():
            return None
        return cls._resolve_default_workspace_id(organization_id)

    @classmethod
    def _resolve_api_key_provider_states(
        cls, organization_id, workspace_id=None
    ) -> dict[str, tuple[bool, bool]]:
        """Resolve ``provider -> (has_key, is_auth_rejected)`` using the same
        workspace-first, organization-second precedence and row ordering as
        ``_find_api_key_entry`` without fetching or exposing key material.
        """
        if not organization_id:
            return {}

        has_key_expr = Case(
            When(_CONFIGURED_API_KEY_Q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
        is_auth_rejected_expr = Case(
            When(_AUTH_REJECTED_API_KEY_Q, then=Value(True)),
            default=Value(False),
            output_field=BooleanField(),
        )
        key_order = ("-updated_at", "-created_at", "-id")

        if not workspace_id:
            if no_workspace_access_bound():
                return {}
            workspace_id = cls._resolve_default_workspace_id(organization_id)

        if workspace_id:
            workspace = get_current_workspace()
            if workspace is not None and (
                str(workspace.pk) != str(workspace_id)
                or str(workspace.organization_id) != str(organization_id)
            ):
                return {}

            workspace_rows = (
                ApiKey.objects.filter(
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                    workspace__organization_id=organization_id,
                    workspace__is_active=True,
                    workspace__deleted=False,
                )
                .order_by(*key_order)
                .annotate(
                    has_key=has_key_expr,
                    is_auth_rejected=is_auth_rejected_expr,
                )
                .values_list("provider", "has_key", "is_auth_rejected")
            )
            org_rows = (
                ApiKey.no_workspace_objects.filter(
                    organization_id=organization_id,
                    workspace_id__isnull=True,
                    organization__workspaces__pk=workspace_id,
                    organization__workspaces__is_active=True,
                    organization__workspaces__deleted=False,
                )
                .order_by(*key_order)
                .annotate(
                    has_key=has_key_expr,
                    is_auth_rejected=is_auth_rejected_expr,
                )
                .values_list("provider", "has_key", "is_auth_rejected")
            )
            resolved: dict[str, tuple[bool, bool]] = {}
            for provider, has_key, is_auth_rejected in workspace_rows:
                resolved.setdefault(provider, (bool(has_key), bool(is_auth_rejected)))
            for provider, has_key, is_auth_rejected in org_rows:
                resolved.setdefault(provider, (bool(has_key), bool(is_auth_rejected)))
            return resolved

        org_rows = (
            ApiKey.objects.filter(
                organization_id=organization_id,
                workspace_id__isnull=True,
            )
            .order_by(*key_order)
            .annotate(
                has_key=has_key_expr,
                is_auth_rejected=is_auth_rejected_expr,
            )
            .values_list("provider", "has_key", "is_auth_rejected")
        )
        resolved = {}
        for provider, has_key, is_auth_rejected in org_rows:
            resolved.setdefault(provider, (bool(has_key), bool(is_auth_rejected)))
        return resolved

    @classmethod
    def get_available_providers(
        cls,
        organization_id,
        workspace_id=None,
        *,
        exclude_auth_rejected: bool = False,
    ) -> set[str]:
        """Return providers with a configured saved key for this scope.

        Uses the same workspace-first, organization-second precedence and
        active-workspace checks as ``_find_api_key_entry`` without fetching
        or exposing key material.
        """
        resolved = cls._resolve_api_key_provider_states(
            organization_id, workspace_id=workspace_id
        )
        if exclude_auth_rejected:
            return {
                provider
                for provider, (has_key, rejected) in resolved.items()
                if has_key and not rejected
            }
        return {provider for provider, (has_key, _) in resolved.items() if has_key}

    @classmethod
    def get_auth_rejected_providers(
        cls, organization_id, workspace_id=None
    ) -> set[str]:
        """Return providers whose effective configured ApiKey row was
        rejected by the provider (non-empty ``auth_error_class``).

        Follows the same workspace-first, organization-second precedence as
        ``_find_api_key_entry`` so a rejected workspace key shadows a healthy
        organization-level fallback key.
        """
        resolved = cls._resolve_api_key_provider_states(
            organization_id, workspace_id=workspace_id
        )
        return {
            provider
            for provider, (has_key, rejected) in resolved.items()
            if has_key and rejected
        }

    def _find_api_key_entry(self, organization_id, workspace_id, provider):
        """Workspace-scoped key wins if present; falls back to the
        org-level key (workspace unset). Keys can be saved without a
        workspace (e.g. added before a workspace was selected), so a
        strict workspace-only match would miss a key that's clearly
        configured for the org."""
        if not organization_id:
            return None

        key_order = ("-updated_at", "-created_at", "-id")
        fallback_keys = ApiKey.objects.all()
        if workspace_id:
            workspace = get_current_workspace()
            workspace_in_org = (
                workspace is not None
                and str(workspace.pk) == str(workspace_id)
                and str(workspace.organization_id) == str(organization_id)
            )
            if workspace is not None and not workspace_in_org:
                if not Workspace.no_workspace_objects.filter(
                    id=workspace_id, organization_id=organization_id
                ).exists():
                    logger.warning(
                        "provider_key_workspace_outside_organization",
                        organization_id=str(organization_id),
                        workspace_id=str(workspace_id),
                        provider=provider,
                    )
                return None
            entry = (
                ApiKey.objects.filter(
                    organization_id=organization_id,
                    workspace_id=workspace_id,
                    workspace__organization_id=organization_id,
                    workspace__is_active=True,
                    workspace__deleted=False,
                    provider=provider,
                )
                .order_by(*key_order)
                .first()
            )
            if entry is not None:
                return entry
            if (
                not workspace_in_org
                and not Workspace.no_workspace_objects.filter(
                    id=workspace_id, organization_id=organization_id
                ).exists()
            ):
                logger.warning(
                    "provider_key_workspace_outside_organization",
                    organization_id=str(organization_id),
                    workspace_id=str(workspace_id),
                    provider=provider,
                )
                return None

            # Only an active workspace of this organization inherits its key.
            fallback_keys = ApiKey.no_workspace_objects.filter(
                organization__workspaces__pk=workspace_id,
                organization__workspaces__is_active=True,
                organization__workspaces__deleted=False,
            )

        return (
            fallback_keys.filter(
                organization_id=organization_id,
                workspace_id__isnull=True,
                provider=provider,
            )
            .order_by(*key_order)
            .first()
        )

    def get_provider(self, model_name, organization_id=None, workspace_id=None):
        resolved = self.resolve_model_alias(
            model_name,
            organization_id=organization_id,
            workspace_id=workspace_id,
        )
        if resolved is not None:
            provider, canonical_name = resolved
            self.resolved_model_name = canonical_name
            return provider

        try:
            scope = (
                Q(workspace=workspace_id) | Q(workspace__isnull=True)
                if workspace_id is not None
                else Q(workspace__isnull=True)
            )
            custom_models = CustomAIModel.objects.get(
                scope,
                organization=organization_id,
                user_model_id=model_name,
                deleted=False,
            )

            return custom_models.provider

        except CustomAIModel.MultipleObjectsReturned:
            if workspace_id is not None:
                workspace_model = CustomAIModel.objects.filter(
                    organization=organization_id,
                    workspace=workspace_id,
                    user_model_id=model_name,
                    deleted=False,
                ).first()
                if workspace_model is not None:
                    return workspace_model.provider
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
