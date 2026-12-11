from collections.abc import Mapping
from typing import Any

from agentic_eval.core_evals.run_prompt.litellm_models import LiteLLMModelManager

REFLECTION_MODEL_OVERRIDE_NOT_SUPPORTED = (
    "The reflection model must be the optimizer model when that model uses "
    "saved JSON or custom model credentials."
)
TEACHER_MODEL_OVERRIDE_NOT_SUPPORTED = (
    "The teacher model must be the optimizer model when that model uses "
    "saved JSON or custom model credentials."
)
# Optimizers whose own model calls go to a configurable teacher model.
TEACHER_MODEL_OPTIMIZERS = ("random_search", "bayesian")


def get_credentials_for_model(
    model_name: str, organization_id: Any, workspace_id: Any = None
) -> tuple[str | dict, str | None]:
    """
    Get the API key or config for a given model and organization, and the
    provider those credentials were saved for (None when it is not known).
    """
    model_manager = LiteLLMModelManager(
        model_name=model_name,
        organization_id=organization_id,
        workspace_id=workspace_id,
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
    model: str, api_key: str | Mapping[str, Any] | None, provider: str | None
) -> dict[str, Any]:
    """The ``model`` and credential kwargs for a direct ``litellm`` call.

    Saved credentials are mapped by the provider they were saved for, as
    every other model call maps them. A plain string key is sent as
    ``api_key``. A saved JSON or custom model credential becomes string
    kwargs (``api_key``, ``api_base``, ``api_version``, AWS or Vertex AI
    fields), so a dict never reaches LiteLLM. The provider is pinned on the
    call and a model name for another provider is refused, so the
    credentials only go to their own provider. Raises
    ``CustomModelCredentialError`` (a ``ValueError``) when the credentials
    can't be sent, including when they are blank or their provider is not
    known.
    """
    from agentic_eval.core_evals.run_prompt.runprompt_handlers.utils.payload_builder import (
        PayloadBuilder,
    )
    from model_hub.utils.custom_model_credentials import (
        API_KEY_REQUIRED,
        PROVIDER_UNKNOWN,
        CustomModelCredentialError,
        normalize_saved_key_config,
    )

    if not api_key:
        raise CustomModelCredentialError(API_KEY_REQUIRED)
    if not provider:
        raise CustomModelCredentialError(PROVIDER_UNKNOWN)

    credential: Any = api_key
    if isinstance(api_key, Mapping):
        # A lone saved {"key": ...} becomes a string here; it still goes
        # through the builder so its provider stays pinned on the call.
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


def teacher_model_for(
    optimizer_config: Mapping[str, Any] | None, optimization_model: str
) -> str:
    """The model random or Bayesian search asks for new prompts.

    The configured teacher model, else the optimizer model.
    """
    teacher_model: str = (optimizer_config or {}).get(
        "teacher_model", optimization_model
    )
    return teacher_model


def optimizer_call_model(
    optimizer_type: str | None,
    optimization_model: str,
    optimizer_config: Mapping[str, Any] | None,
) -> str:
    """The model an optimizer's own model calls go to.

    GEPA reflects with its reflection model, random and Bayesian search ask
    their teacher model, and every other optimizer asks the optimizer model.
    """
    optimizer = (optimizer_type or "").lower()
    if optimizer == "gepa":
        return reflection_model_for(optimizer_config, optimization_model)
    if optimizer in TEACHER_MODEL_OPTIMIZERS:
        return teacher_model_for(optimizer_config, optimization_model)
    return optimization_model


def check_optimizer_credentials(
    optimizer_type: str | None,
    optimization_model: str,
    optimizer_config: Mapping[str, Any] | None,
    api_key: str | dict,
    provider: str | None,
) -> None:
    """Refuse, before any model call, credentials the optimizer can't send.

    Every optimizer type is checked. The credentials were looked up for
    ``optimization_model``; a saved JSON or custom model credential carries
    that model's provider and endpoint, so it is not sent under a different
    reflection or teacher model name. The model the optimizer calls is then
    checked as the call maps it: pinned to the credentials' own provider,
    and refused when it names another provider or the provider is not known.
    """
    model = optimizer_call_model(optimizer_type, optimization_model, optimizer_config)
    if isinstance(api_key, Mapping) and model != optimization_model:
        from model_hub.utils.custom_model_credentials import (
            CustomModelCredentialError,
        )

        if (optimizer_type or "").lower() == "gepa":
            raise CustomModelCredentialError(REFLECTION_MODEL_OVERRIDE_NOT_SUPPORTED)
        raise CustomModelCredentialError(TEACHER_MODEL_OVERRIDE_NOT_SUPPORTED)
    litellm_credential_kwargs(model, api_key, provider)
