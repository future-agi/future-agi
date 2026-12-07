from collections.abc import Mapping
from typing import Any

from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager

REFLECTION_MODEL_OVERRIDE_NOT_SUPPORTED = (
    "The reflection model must be the optimizer model when that model uses "
    "saved JSON or custom model credentials."
)


def get_credentials_for_model(
    model_name: str, organization_id: Any, workspace_id: Any = None
) -> tuple[str | dict, str | None]:
    """
    Get the API key or config for a given model and organization, and the
    provider those credentials were saved for (None when it is not known).
    """
    model_manager = LiteLLMModelManager(
        model_name=model_name, organization_id=organization_id
    )
    api_key: str | dict = model_manager.get_api_key(
        organization_id=organization_id, workspace_id=workspace_id
    )

    if not api_key:
        raise ValueError(f"API key not found for {model_name}")

    return api_key, model_manager.credential_provider


def get_api_key_for_model(
    model_name: str, organization_id: str, workspace_id: str | None = None
) -> str | dict:
    """
    Get the API key or config for a given model and organization.
    """
    api_key, _provider = get_credentials_for_model(
        model_name=model_name,
        organization_id=organization_id,
        workspace_id=workspace_id,
    )
    return api_key


def litellm_credential_kwargs(
    model: str, api_key: str | dict, provider: str | None
) -> dict[str, Any]:
    """The ``model`` and credential kwargs for a direct ``litellm`` call.

    A plain string key is passed as it is, as before. A saved JSON or custom
    model credential is mapped by its own provider into string kwargs
    (``api_key``, ``api_base``, ``api_version``, AWS or Vertex AI fields) and
    the provider is pinned, so a dict never reaches LiteLLM. Raises
    ``CustomModelCredentialError`` (a ``ValueError``) when the credential
    can't be sent, including when its provider is not known.
    """
    if not isinstance(api_key, Mapping):
        return {"model": model, "api_key": api_key}

    from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.payload_builder import (
        PayloadBuilder,
    )
    from model_hub.utils.custom_model_credentials import (
        PROVIDER_UNKNOWN,
        CustomModelCredentialError,
        normalize_saved_key_config,
    )

    if not provider:
        raise CustomModelCredentialError(PROVIDER_UNKNOWN)

    # A lone saved {"key": ...} becomes a string here; it still goes through
    # the builder so its provider stays pinned on the call.
    credential = normalize_saved_key_config(dict(api_key))
    payload_model = model
    if (
        isinstance(credential, Mapping)
        and provider == "openai"
        and model.startswith("openai/")
    ):
        # The builder adds the "openai/" prefix to an OpenAI credential dict.
        payload_model = model[len("openai/") :]
    payload: dict[str, Any] = {"model": payload_model}
    PayloadBuilder._add_api_key(payload, provider, credential)
    return payload


def reflection_model_for(
    optimizer_config: Mapping[str, Any] | None, optimization_model: str
) -> str:
    """The model GEPA reflects with: the configured one, else the optimizer model."""
    reflection_model: str = (optimizer_config or {}).get(
        "reflection_model", optimization_model
    )
    return reflection_model


def check_optimizer_credentials(
    optimizer_type: str | None,
    optimization_model: str,
    optimizer_config: Mapping[str, Any] | None,
    api_key: str | dict,
    provider: str | None,
) -> None:
    """Refuse, before any model call, credentials GEPA's reflection LM can't use.

    The credentials were looked up for ``optimization_model``; a saved JSON or
    custom model credential carries that model's provider and endpoint, so it
    is not sent under a different reflection model name.
    """
    if (optimizer_type or "").lower() != "gepa":
        return
    reflection_model = reflection_model_for(optimizer_config, optimization_model)
    if isinstance(api_key, Mapping) and reflection_model != optimization_model:
        from model_hub.utils.custom_model_credentials import (
            CustomModelCredentialError,
        )

        raise CustomModelCredentialError(REFLECTION_MODEL_OVERRIDE_NOT_SUPPORTED)
    litellm_credential_kwargs(reflection_model, api_key, provider)
