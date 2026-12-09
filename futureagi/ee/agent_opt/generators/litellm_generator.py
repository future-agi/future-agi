import litellm
from typing import Dict, List, Optional

from agentic_eval.core.llm.gemini4_policy import apply_gemini4_policy, is_gemini4
from agentic_eval.core.utils.model_config import ModelConfigs

from ..types import LLMMessage
from ..base.base_generator import BaseGenerator

import structlog

from simulate.utils.llm import litellm_credential_kwargs

logger = structlog.get_logger(__name__)


class LiteLLMGenerator(BaseGenerator):
    """
    A Generator that uses LiteLLM to call any supported language model.
    """

    def __init__(self, model: str, prompt_template: str):
        """
        Initializes the LiteLLMGenerator.

        Args:
            model: The name of the model to use (e.g., "gpt-4o-mini").
            prompt_template: A string template for the prompt, with placeholders
                             in f-string format (e.g., "Summarize this: {text}").
        """
        self.model = model
        self.prompt_template = prompt_template
        # LiteLLM is stateless, so no further setup is needed here.

    def generate(self, prompt_vars: Dict[str, str], **litellm_kwargs) -> str:
        """
        Fills the prompt template and calls the LiteLLM API.

        Args:
            prompt_vars: A dictionary of variables to fill the prompt template.
            litellm_kwargs: Any litellm supported kwargs, including:
                - api_key: Optional saved credentials (a key, or a saved JSON
                           or custom model credential) to use for the request.
                           If provided, detailed errors are shown to user.
                           If not provided (using env keys), generic errors are shown.
                - api_key_provider: The provider the credentials were saved
                           for. They are mapped and pinned to it, and refused
                           before any call when they can't be sent.

        Returns:
            The string content of the model's response.
        """
        prompt = self.prompt_template.format(**prompt_vars)

        response_format = litellm_kwargs.get("response_format")
        if (
            isinstance(response_format, dict)
            and response_format.get("type") == "json_object"
            and "json" not in prompt.lower()
        ):
            prompt = f"{prompt}\n\nRespond with a valid json object."

        messages = [LLMMessage(role="user", content=prompt)]
        messages_for_litellm = [msg.model_dump(exclude_none=True) for msg in messages]

        # Extract the credentials separately so they are never dropped:
        # drop_params=True drops unsupported model params, not authentication.
        api_key = litellm_kwargs.pop("api_key", None)
        api_key_provider = litellm_kwargs.pop("api_key_provider", None)
        user_provided_api_key = api_key is not None
        if user_provided_api_key:
            # Saved credentials are mapped by the provider they were saved for
            # and pinned to it; ones that can't be sent are refused here,
            # before any call.
            request = {
                **litellm_kwargs,
                **litellm_credential_kwargs(self.model, api_key, api_key_provider),
            }
        else:
            request = {**litellm_kwargs, "model": self.model, "api_key": None}

        try:
            # As in LLM.call_llm: Gemini 4 platform calls only. It is served only
            # from global, us or eu, while LiteLLM would otherwise use
            # VERTEXAI_LOCATION or us-central1. Other models keep that
            # deployment-chosen location, a customer key keeps its own routing,
            # and an explicit location wins.
            location = ModelConfigs.get_vertex_location(self.model)
            if location and api_key is None and is_gemini4(self.model):
                request.setdefault("vertex_location", location)
            request = apply_gemini4_policy(
                {
                    "messages": messages_for_litellm,
                    "drop_params": True,
                    **request,
                }
            )

            response = litellm.completion(**request)
            return response.choices[0].message.content
        except Exception as e:
            if user_provided_api_key:
                # User provided their own API key - show them the actual error
                error_msg = f"LLM generation failed: {str(e)}"
                logger.error(error_msg)
                raise RuntimeError(error_msg) from e
            else:
                # Using internal/env keys - show generic error message
                logger.error(
                    f"[FixYourAgent] LLM generation failed (litellmgenerator): {e}"
                )
                raise RuntimeError(
                    "Content generation failed. Please try again later."
                ) from e

    @property
    def model_name(self) -> str:
        return self.model

    def get_prompt_template(self) -> str:
        """Returns the current prompt template."""
        return self.prompt_template

    def set_prompt_template(self, template: str):
        """Updates the prompt template."""
        self.prompt_template = template
